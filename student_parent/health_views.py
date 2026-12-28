import json
from io import BytesIO

from django.contrib import messages
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.http import url_has_allowed_host_and_scheme
from openpyxl import Workbook
from openpyxl.styles import PatternFill
from openpyxl.utils import get_column_letter

from permissions import get_teaching_faculty_users, user_is_full_admin, user_is_teaching_faculty
from student_parent.health_service import (
    TERM_CHOICES,
    VALID_TERM_VALUES,
    build_student_health_summary,
    bulk_save_health_sheet_records,
    compute_health_sheet_stats,
    get_courses_for_batches,
    get_students_for_class_division,
    save_student_health_terms,
    serialize_class_division_options,
    student_display_name,
)
from student_parent.models import (
    StudentAcademicSession,
    StudentEnrollment,
    StudentHealthRecord,
    StudentHealthSheet,
)
from teacher.class_test_views import (
    _configure_landscape_a4_sheet,
    _export_styles,
    _paginate_pdf_rows,
)


def _health_portal_urls(portal):
    if portal == "institute_admin":
        return {
            "portal": "institute_admin",
            "base_template": "institute_admin/base.html",
            "dashboard_url_name": "institute_admin:dashboard",
            "list_url_name": "institute_admin:student_health_records",
            "create_url_name": "institute_admin:student_health_create",
            "edit_url_name": "institute_admin:student_health_edit",
            "delete_url_name": "institute_admin:student_health_delete",
            "export_url_name": "institute_admin:student_health_sheet_export",
            "students_lookup_url_name": "institute_admin:student_health_students_lookup",
            "student_update_url_name": "institute_admin:student_health_update",
        }
    return {
        "portal": "teacher",
        "base_template": "teacher_base.html",
        "dashboard_url_name": "teacher:dashboard",
        "list_url_name": "teacher:health_records",
        "create_url_name": "teacher:health_record_create",
        "edit_url_name": "teacher:health_record_edit",
        "delete_url_name": "teacher:health_record_delete",
        "export_url_name": "teacher:health_record_sheet_export",
        "students_lookup_url_name": "teacher:health_record_students_lookup",
        "student_update_url_name": "teacher:health_record_student_update",
    }


def _is_teacher_locked_user(user, *, portal):
    if portal == "teacher":
        return True
    if user_is_full_admin(user):
        return False
    profile = getattr(user, "profile", None)
    return bool(user_is_teaching_faculty(user) or (profile and profile.role == "TEACHER"))


def _resolve_institute(batches, selected_year, user):
    first_batch = batches.first()
    if first_batch:
        return first_batch.institute
    if selected_year and getattr(selected_year, "institute", None):
        return selected_year.institute
    return getattr(getattr(user, "profile", None), "institute", None)


def _scoped_health_sheets(batches):
    return (
        StudentHealthSheet.objects.filter(batch__in=batches)
        .select_related("academic_year", "course", "batch", "teacher", "created_by")
        .prefetch_related("records", "batch__courses")
        .order_by("-record_date", "-created_at", "-pk")
    )


def _faculty_users_for_scope(institute, selected_year, *, extra_user_ids=()):
    faculty_qs = get_teaching_faculty_users(institute) if institute else User.objects.none()
    if selected_year and faculty_qs.exists():
        faculty_qs = faculty_qs.filter(
            Q(assigned_batches__academic_year=selected_year)
            | Q(assigned_batches__isnull=True)
        ).distinct()
    extra_ids = [uid for uid in extra_user_ids if uid]
    if faculty_qs.exists() or extra_ids:
        return (
            User.objects.filter(
                Q(pk__in=faculty_qs.values_list("pk", flat=True)) | Q(pk__in=extra_ids)
            )
            .distinct()
            .order_by("first_name", "last_name", "username")
        )
    return User.objects.none()


def _safe_next_url(request, raw_next, fallback_url):
    candidate = str(raw_next or "").strip()
    if candidate and url_has_allowed_host_and_scheme(
        url=candidate,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return candidate
    return fallback_url


def _pdf_safe(text, limit=None):
    cleaned = str(text if text is not None else "-")
    replacements = {
        "\u2014": "-",
        "\u2013": "-",
        "\u2022": "-",
        "\u00b7": "|",
        "\u2192": "->",
        "\u0394": "Diff",
    }
    for src, dst in replacements.items():
        cleaned = cleaned.replace(src, dst)
    cleaned = cleaned.encode("latin-1", "replace").decode("latin-1")
    return cleaned[:limit] if limit is not None else cleaned


def _division_options_for_template(batches):
    options = []
    for batch in batches.prefetch_related("courses").order_by("name"):
        course_ids = [str(c.pk) for c in batch.courses.all()]
        options.append(
            {
                "id": batch.pk,
                "name": batch.name,
                "label": batch.label_with_class,
                "course_ids": ",".join(course_ids),
            }
        )
    return options


def _extract_posted_health_entries(post_data):
    entries = []
    for session_id in post_data.getlist("student_ids"):
        entries.append(
            {
                "session_id": session_id,
                "height_cm": post_data.get(f"height_{session_id}", ""),
                "weight_kg": post_data.get(f"weight_{session_id}", ""),
                "remark": post_data.get(f"remark_{session_id}", ""),
            }
        )
    return entries


def _build_sheet_student_rows(sessions, *, records_map=None, post_data=None):
    records_map = records_map or {}
    rows = []
    for session in sessions:
        sid = session.pk
        if post_data is not None:
            height_val = post_data.get(f"height_{sid}", "")
            weight_val = post_data.get(f"weight_{sid}", "")
            remark_val = post_data.get(f"remark_{sid}", "")
        else:
            rec = records_map.get(sid)
            height_val = rec.height_number_display if rec and rec.height_cm is not None else ""
            weight_val = rec.weight_number_display if rec and rec.weight_kg is not None else ""
            remark_val = rec.remark if rec else ""
        rows.append(
            {
                "session_id": sid,
                "student_id": session.student_id,
                "name": student_display_name(session.student),
                "roll_number": session.student.roll_number or "",
                "admission_number": session.admission_number,
                "height_cm": height_val,
                "weight_kg": weight_val,
                "remark": remark_val,
            }
        )
    return rows


# ---------------------------------------------------------------------------
# A4 Landscape Excel & PDF Builders (Header Page 1 Only, Footer Last Page Only)
# ---------------------------------------------------------------------------

def build_health_sheet_excel(sheet, sessions, records_map, stats):
    """Build a print-ready A4 Landscape Excel sheet for a single StudentHealthSheet."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Height & Weight Sheet"
    st = _export_styles()

    institute_name = getattr(sheet.institute, "name", "UltraCoachMatrix")
    session_name = getattr(sheet.academic_year, "name", "-")
    generated_at = timezone.localtime().strftime("%d-%m-%Y %I:%M %p")
    headers = [
        "Sr. No.",
        "Roll No.",
        "Admission No.",
        "Student Name",
        "Height (cm)",
        "Weight (kg)",
        "BMI",
        "Status",
        "Remark",
    ]
    last_col = len(headers)

    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=last_col)
    c1 = ws.cell(1, 1, f"{institute_name} - STUDENT HEIGHT & WEIGHT SHEET")
    c1.fill = st["banner_fill"]
    c1.font = st["banner_font"]
    c1.alignment = st["center"]
    ws.row_dimensions[1].height = 28

    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=last_col)
    c2 = ws.cell(
        2,
        1,
        f"{sheet.display_title}   |   Teacher: {sheet.teacher_display_name}   |   Session: {session_name}   |   Generated: {generated_at}",
    )
    c2.fill = st["sub_fill"]
    c2.font = st["sub_font"]
    c2.alignment = st["center"]
    ws.row_dimensions[2].height = 20

    meta_pairs = [
        ("CLASS", sheet.course.name, 1, 2),
        ("DIVISION", sheet.batch.name, 3, 4),
        ("TERM", sheet.get_term_display(), 5, 6),
        ("DATE", sheet.record_date.strftime("%d-%m-%Y"), 7, 7),
        ("CREATED BY", sheet.created_by_display_name, 8, 9),
    ]
    ws.row_dimensions[4].height = 24
    for label, value, start_c, end_c in meta_pairs:
        if end_c > start_c:
            ws.merge_cells(start_row=4, start_column=start_c, end_row=4, end_column=end_c)
        for col_i in range(start_c, end_c + 1):
            ws.cell(4, col_i).fill = st["meta_fill"]
            ws.cell(4, col_i).border = st["border"]
        cell = ws.cell(4, start_c, f"{label}: {value}")
        cell.font = st["meta_val_font"]
        cell.alignment = st["center"]

    kpis = [
        ("TOTAL STUDENTS", stats["total_students"], "EEF2FF", 1, 2),
        ("RECORDED", stats["recorded_count"], "DCFCE7", 3, 3),
        ("PENDING", stats["pending_count"], "FEF3C7", 4, 4),
        ("AVG HEIGHT", stats["avg_height_display"], "E0F2FE", 5, 6),
        ("AVG WEIGHT", stats["avg_weight_display"], "CCFBF1", 7, 9),
    ]
    ws.row_dimensions[6].height = 17
    ws.row_dimensions[7].height = 22
    for label, value, fill_hex, start_c, end_c in kpis:
        fill = PatternFill("solid", fgColor=fill_hex)
        if end_c > start_c:
            ws.merge_cells(start_row=6, start_column=start_c, end_row=6, end_column=end_c)
            ws.merge_cells(start_row=7, start_column=start_c, end_row=7, end_column=end_c)
        for r in (6, 7):
            for col_i in range(start_c, end_c + 1):
                ws.cell(r, col_i).fill = fill
                ws.cell(r, col_i).border = st["border"]
        lbl_cell = ws.cell(6, start_c, label)
        lbl_cell.font = st["meta_lbl_font"]
        lbl_cell.alignment = st["center"]
        val_cell = ws.cell(7, start_c, value)
        val_cell.font = st["kpi_val_font"]
        val_cell.alignment = st["center"]

    header_row_idx = 9
    ws.row_dimensions[header_row_idx].height = 24
    for col_idx, heading in enumerate(headers, start=1):
        cell = ws.cell(header_row_idx, col_idx, heading)
        cell.fill = st["table_header_fill"]
        cell.font = st["table_header_font"]
        cell.alignment = st["left"] if col_idx in {3, 4, 9} else st["center"]
        cell.border = st["header_border"]

    row_cursor = header_row_idx + 1
    for sr_no, session in enumerate(sessions, start=1):
        rec = records_map.get(session.pk)
        is_done = bool(rec and rec.has_measurement)
        status_text = "Recorded" if is_done else "Pending"
        status_fill = st["present_fill"] if is_done else st["pending_fill"]
        status_font = st["present_font"] if is_done else st["pending_font"]
        row_values = [
            sr_no,
            session.student.roll_number or "-",
            session.admission_number,
            student_display_name(session.student),
            float(rec.height_cm) if rec and rec.height_cm is not None else "-",
            float(rec.weight_kg) if rec and rec.weight_kg is not None else "-",
            float(rec.bmi) if rec and rec.bmi is not None else "-",
            status_text,
            rec.remark if rec and rec.remark else "",
        ]
        zebra = st["zebra_fill"] if sr_no % 2 == 0 else st["white_fill"]
        ws.row_dimensions[row_cursor].height = 20
        for col_idx, val in enumerate(row_values, start=1):
            cell = ws.cell(row_cursor, col_idx, val)
            cell.border = st["border"]
            cell.fill = zebra
            cell.font = st["bold_font"] if col_idx == 4 else st["body_font"]
            cell.alignment = st["left"] if col_idx in {3, 4, 9} else st["center"]
            if col_idx in {5, 6, 7} and isinstance(val, (int, float)):
                cell.number_format = "0.##"
            if col_idx == 8:
                cell.fill = status_fill
                cell.font = status_font
        row_cursor += 1

    last_data_row_idx = max(header_row_idx, row_cursor - 1)
    sign_row = last_data_row_idx + 2
    ws.row_dimensions[sign_row].height = 22
    ws.merge_cells(start_row=sign_row, start_column=1, end_row=sign_row, end_column=4)
    ws.cell(sign_row, 1, "Teacher Signature: _______________________").font = st["meta_val_font"]
    ws.merge_cells(start_row=sign_row, start_column=6, end_row=sign_row, end_column=last_col)
    right_sig = ws.cell(sign_row, 6, "Principal / Coordinator Signature: _______________________")
    right_sig.font = st["meta_val_font"]
    right_sig.alignment = st["right"]

    widths = [9, 11, 18, 28, 14, 14, 11, 13, 30]
    for idx, col_width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = col_width

    _configure_landscape_a4_sheet(
        ws,
        header_row_idx=header_row_idx,
        last_col_idx=last_col,
        last_data_row_idx=last_data_row_idx,
        footer_label=f"{institute_name} | {sheet.display_title} ({sheet.course.name} - {sheet.batch.name})",
    )

    output = BytesIO()
    wb.save(output)
    output.seek(0)
    return output.getvalue()


def build_health_sheet_pdf(sheet, sessions, records_map, stats):
    """Build an A4 Landscape (842x595pt) PDF sheet for a single StudentHealthSheet."""
    from teacher.views import build_pdf_document, pdf_rect, pdf_text

    width, height = 842, 595
    institute_name = _pdf_safe(getattr(sheet.institute, "name", "UltraCoachMatrix"), 70)
    headers = ["Sr", "Roll", "Admission No", "Student Name", "Height (cm)", "Weight (kg)", "BMI", "Status", "Remark"]
    col_widths = [30, 44, 92, 186, 70, 70, 52, 68, 174]  # sum = 786
    chunks = _paginate_pdf_rows(
        sessions,
        first_with_footer=18,
        first_no_footer=20,
        cont_with_footer=22,
        cont_no_footer=24,
    )
    total_pages = len(chunks)
    pages = []

    summary = [
        ("TOTAL", stats["total_students"]),
        ("RECORDED", stats["recorded_count"]),
        ("PENDING", stats["pending_count"]),
        ("AVG HEIGHT", stats["avg_height_display"]),
        ("AVG WEIGHT", stats["avg_weight_display"]),
    ]

    sr_no = 0
    for page_num, chunk in enumerate(chunks, start=1):
        is_first_page = page_num == 1
        is_last_page = page_num == total_pages
        stream = ""

        if is_first_page:
            stream += pdf_rect(0, 540, width, 55, "0.059 0.463 0.431")
            stream += pdf_text(28, 570, _pdf_safe(f"{institute_name} - Height & Weight Sheet", 85), 15, "F2", "1 1 1")
            meta_line = (
                f"{sheet.display_title} | Teacher: {sheet.teacher_display_name} | "
                f"Class: {sheet.course.name} | Div: {sheet.batch.name} | Term: {sheet.get_term_display()} | "
                f"Date: {sheet.record_date.strftime('%d-%m-%Y')}"
            )
            stream += pdf_text(28, 550, _pdf_safe(meta_line, 118), 8.3, "F1", "0.88 0.98 0.97")
            stream += pdf_text(742, 550, f"Page {page_num} of {total_pages}", 8.5, "F2", "1 1 1")

            x = 28
            for label, value in summary:
                stream += pdf_rect(x, 496, 150, 34, "0.94 0.96 0.99")
                stream += pdf_text(x + 8, 518, label, 7, "F2", "0.39 0.45 0.55")
                stream += pdf_text(x + 8, 503, _pdf_safe(value, 18), 11, "F2", "0.06 0.09 0.16")
                x += 159
            y = 466
        else:
            stream += pdf_text(742, 572, f"Page {page_num} of {total_pages}", 8, "F2", "0.45 0.50 0.58")
            y = 550

        stream += pdf_rect(28, y - 6, sum(col_widths), 22, "0.059 0.090 0.165")
        hx = 28
        for heading, cw in zip(headers, col_widths):
            stream += pdf_text(hx + 4, y + 1, heading, 8, "F2", "1 1 1")
            hx += cw

        y -= 23
        for offset, session in enumerate(chunk):
            sr_no += 1
            rec = records_map.get(session.pk)
            is_done = bool(rec and rec.has_measurement)
            status_text = "Recorded" if is_done else "Pending"
            status_color = "0.08 0.45 0.24" if is_done else "0.57 0.25 0.05"

            if offset % 2 == 1:
                stream += pdf_rect(28, y - 5, sum(col_widths), 20, "0.973 0.980 0.988")
            stream += pdf_rect(28, y - 5, sum(col_widths), 0.5, "0.85 0.89 0.93")

            row_vals = [
                str(sr_no),
                _pdf_safe(session.student.roll_number or "-", 8),
                _pdf_safe(session.admission_number, 16),
                _pdf_safe(student_display_name(session.student), 32),
                rec.height_number_display if rec and rec.height_cm is not None else "-",
                rec.weight_number_display if rec and rec.weight_kg is not None else "-",
                rec.bmi_display if rec and rec.bmi is not None else "-",
                status_text,
                _pdf_safe(rec.remark if rec and rec.remark else "", 32),
            ]
            rx = 28
            for col_i, (val, cw) in enumerate(zip(row_vals, col_widths)):
                color = status_color if col_i == 7 else "0.06 0.09 0.16"
                font = "F2" if col_i in {3, 7} else "F1"
                stream += pdf_text(rx + 4, y, val, 8.1, font, color)
                rx += cw
            y -= 21

        if is_last_page:
            stream += pdf_rect(28, 36, 786, 0.6, "0.80 0.84 0.90")
            stream += pdf_text(28, 22, "Teacher Signature: ____________________", 8, "F1", "0.35 0.42 0.50")
            stream += pdf_text(
                332,
                22,
                f"Generated: {timezone.localtime().strftime('%d-%m-%Y %I:%M %p')}",
                7.5,
                "F1",
                "0.45 0.50 0.58",
            )
            stream += pdf_text(612, 22, "Principal / Coordinator: ____________________", 8, "F1", "0.35 0.42 0.50")
        pages.append(stream)

    return build_pdf_document(pages, width=width, height=height)


def build_health_sheet_list_excel(sheet_rows, *, institute=None, selected_year=None):
    """Build an A4 Landscape Excel summary of filtered StudentHealthSheet records."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Height & Weight Register"
    st = _export_styles()

    institute_name = getattr(institute, "name", "UltraCoachMatrix") if institute else "UltraCoachMatrix"
    year_name = getattr(selected_year, "name", "-") if selected_year else "-"
    generated_at = timezone.localtime().strftime("%d-%m-%Y %I:%M %p")
    headers = [
        "Sr. No.",
        "Title",
        "Term",
        "Class",
        "Division",
        "Teacher",
        "Date",
        "Recorded",
        "Avg Height",
        "Avg Weight",
        "Status",
    ]
    last_col = len(headers)

    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=last_col)
    c1 = ws.cell(1, 1, f"{institute_name} - HEIGHT & WEIGHT REGISTER SUMMARY")
    c1.fill = st["banner_fill"]
    c1.font = st["banner_font"]
    c1.alignment = st["center"]
    ws.row_dimensions[1].height = 28

    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=last_col)
    c2 = ws.cell(2, 1, f"Academic Session: {year_name}   |   Total Records: {len(sheet_rows)}   |   Generated: {generated_at}")
    c2.fill = st["sub_fill"]
    c2.font = st["sub_font"]
    c2.alignment = st["center"]
    ws.row_dimensions[2].height = 20

    header_row_idx = 4
    ws.row_dimensions[header_row_idx].height = 24
    for col_idx, heading in enumerate(headers, start=1):
        cell = ws.cell(header_row_idx, col_idx, heading)
        cell.fill = st["table_header_fill"]
        cell.font = st["table_header_font"]
        cell.alignment = st["left"] if col_idx in {2, 4, 5, 6} else st["center"]
        cell.border = st["header_border"]

    row_cursor = header_row_idx + 1
    for sr_no, item in enumerate(sheet_rows, start=1):
        sheet = item["sheet"]
        stats = item["stats"]
        status_text = "Completed" if stats["is_completed"] else "Pending"
        row_values = [
            sr_no,
            sheet.display_title,
            sheet.get_term_display(),
            sheet.course.name,
            sheet.batch.name,
            sheet.teacher_display_name,
            sheet.record_date.strftime("%d-%m-%Y"),
            f"{stats['recorded_count']}/{stats['total_students']}",
            stats["avg_height_display"],
            stats["avg_weight_display"],
            status_text,
        ]
        zebra = st["zebra_fill"] if sr_no % 2 == 0 else st["white_fill"]
        ws.row_dimensions[row_cursor].height = 20
        for col_idx, val in enumerate(row_values, start=1):
            cell = ws.cell(row_cursor, col_idx, val)
            cell.border = st["border"]
            cell.fill = zebra
            cell.font = st["bold_font"] if col_idx == 2 else st["body_font"]
            cell.alignment = st["left"] if col_idx in {2, 4, 5, 6} else st["center"]
            if col_idx == 11:
                cell.fill = st["present_fill"] if stats["is_completed"] else st["pending_fill"]
                cell.font = st["present_font"] if stats["is_completed"] else st["pending_font"]
        row_cursor += 1

    last_data_row_idx = max(header_row_idx, row_cursor - 1)
    widths = [8, 26, 13, 14, 14, 22, 13, 12, 13, 13, 12]
    for idx, col_width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = col_width

    _configure_landscape_a4_sheet(
        ws,
        header_row_idx=header_row_idx,
        last_col_idx=last_col,
        last_data_row_idx=last_data_row_idx,
        footer_label=f"{institute_name} | Height & Weight Summary ({year_name})",
    )

    output = BytesIO()
    wb.save(output)
    output.seek(0)
    return output.getvalue()


def build_health_sheet_list_pdf(sheet_rows, *, institute=None, selected_year=None):
    """Build an A4 Landscape (842x595pt) PDF summary of filtered StudentHealthSheet records."""
    from teacher.views import build_pdf_document, pdf_rect, pdf_text

    width, height = 842, 595
    institute_name = _pdf_safe(getattr(institute, "name", "UltraCoachMatrix") if institute else "UltraCoachMatrix", 70)
    year_name = _pdf_safe(getattr(selected_year, "name", "-") if selected_year else "-", 24)
    headers = ["Sr", "Title", "Term", "Class", "Division", "Teacher", "Date", "Recorded", "Avg Ht", "Avg Wt", "Status"]
    col_widths = [26, 138, 66, 72, 68, 114, 66, 58, 56, 56, 66]  # sum = 786
    chunks = _paginate_pdf_rows(
        sheet_rows,
        first_with_footer=20,
        first_no_footer=22,
        cont_with_footer=22,
        cont_no_footer=24,
    )
    total_pages = len(chunks)
    pages = []

    sr_no = 0
    for page_num, chunk in enumerate(chunks, start=1):
        is_first_page = page_num == 1
        is_last_page = page_num == total_pages
        stream = ""

        if is_first_page:
            stream += pdf_rect(0, 540, width, 55, "0.059 0.463 0.431")
            stream += pdf_text(28, 570, _pdf_safe(f"{institute_name} - Height & Weight Register Summary", 85), 15, "F2", "1 1 1")
            stream += pdf_text(
                28,
                550,
                _pdf_safe(
                    f"Academic Session: {year_name} | Total Records: {len(sheet_rows)} | Generated: {timezone.localtime().strftime('%d-%m-%Y %I:%M %p')}",
                    118,
                ),
                8.5,
                "F1",
                "0.88 0.98 0.97",
            )
            stream += pdf_text(742, 550, f"Page {page_num} of {total_pages}", 8.5, "F2", "1 1 1")
            y = 504
        else:
            stream += pdf_text(742, 572, f"Page {page_num} of {total_pages}", 8, "F2", "0.45 0.50 0.58")
            y = 550

        stream += pdf_rect(28, y - 6, sum(col_widths), 22, "0.059 0.090 0.165")
        hx = 28
        for heading, cw in zip(headers, col_widths):
            stream += pdf_text(hx + 3, y + 1, heading, 7.8, "F2", "1 1 1")
            hx += cw

        y -= 23
        for offset, item in enumerate(chunk):
            sr_no += 1
            sheet = item["sheet"]
            stats = item["stats"]
            if offset % 2 == 1:
                stream += pdf_rect(28, y - 5, sum(col_widths), 20, "0.973 0.980 0.988")
            stream += pdf_rect(28, y - 5, sum(col_widths), 0.5, "0.85 0.89 0.93")
            status_text = "Completed" if stats["is_completed"] else "Pending"
            status_color = "0.08 0.45 0.24" if stats["is_completed"] else "0.57 0.25 0.05"
            vals = [
                str(sr_no),
                _pdf_safe(sheet.display_title, 24),
                _pdf_safe(sheet.get_term_display(), 11),
                _pdf_safe(sheet.course.name, 12),
                _pdf_safe(sheet.batch.name, 12),
                _pdf_safe(sheet.teacher_display_name, 20),
                sheet.record_date.strftime("%d-%m-%Y"),
                f"{stats['recorded_count']}/{stats['total_students']}",
                _pdf_safe(stats["avg_height_display"], 10),
                _pdf_safe(stats["avg_weight_display"], 10),
                status_text,
            ]
            rx = 28
            for col_i, (val, cw) in enumerate(zip(vals, col_widths)):
                color = status_color if col_i == 10 else "0.06 0.09 0.16"
                stream += pdf_text(rx + 3, y, val, 8.0, "F2" if col_i in {1, 10} else "F1", color)
                rx += cw
            y -= 21

        if is_last_page:
            stream += pdf_rect(28, 36, 786, 0.6, "0.80 0.84 0.90")
            stream += pdf_text(28, 22, _pdf_safe(f"{institute_name} | Height & Weight Register (A4 Landscape)", 90), 8, "F1", "0.45 0.50 0.58")
        pages.append(stream)

    return build_pdf_document(pages, width=width, height=height)


# ---------------------------------------------------------------------------
# Dual-Portal Views (Exact Mirror of Class Tests)
# ---------------------------------------------------------------------------

def health_record_list_view(request, *, batches_fn, selected_year_fn, portal, can_manage=True):
    urls = _health_portal_urls(portal)
    batches = batches_fn(request).prefetch_related("courses")
    selected_year = selected_year_fn(request)
    courses = get_courses_for_batches(batches)
    division_options = _division_options_for_template(batches)
    institute = _resolve_institute(batches, selected_year, request.user)

    base_qs = _scoped_health_sheets(batches)
    sheets_qs = base_qs

    sheet_teacher_ids = set(
        base_qs.filter(teacher__isnull=False).values_list("teacher_id", flat=True)
    )
    teachers = _faculty_users_for_scope(institute, selected_year, extra_user_ids=sheet_teacher_ids)

    course_filter = request.GET.get("course", "").strip()
    batch_filter = request.GET.get("batch", "").strip()
    teacher_filter = request.GET.get("teacher", "").strip()
    term_filter = request.GET.get("term", "").strip().upper()
    status_filter = request.GET.get("status", "").strip().lower()
    search_query = request.GET.get("search", "").strip()

    if not course_filter:
        batch_filter = ""
    if term_filter not in VALID_TERM_VALUES:
        term_filter = ""

    if course_filter:
        sheets_qs = sheets_qs.filter(course_id=course_filter) if course_filter.isdigit() else sheets_qs.none()
    if batch_filter:
        sheets_qs = sheets_qs.filter(batch_id=batch_filter) if batch_filter.isdigit() else sheets_qs.none()
    if term_filter:
        sheets_qs = sheets_qs.filter(term=term_filter)
    if teacher_filter:
        try:
            teacher_id = int(teacher_filter)
        except (TypeError, ValueError):
            sheets_qs = sheets_qs.none()
        else:
            sheets_qs = sheets_qs.filter(
                Q(teacher_id=teacher_id) | Q(teacher__isnull=True, created_by_id=teacher_id)
            )
    if search_query:
        sheets_qs = sheets_qs.filter(
            Q(title__icontains=search_query)
            | Q(note__icontains=search_query)
            | Q(course__name__icontains=search_query)
            | Q(batch__name__icontains=search_query)
            | Q(teacher__first_name__icontains=search_query)
            | Q(teacher__last_name__icontains=search_query)
            | Q(teacher__username__icontains=search_query)
            | Q(created_by__first_name__icontains=search_query)
            | Q(created_by__last_name__icontains=search_query)
            | Q(records__student__user__first_name__icontains=search_query)
            | Q(records__student__user__last_name__icontains=search_query)
            | Q(records__academic_session__admission_number__icontains=search_query)
        ).distinct()

    sessions_cache = {}
    stats_by_id = {}
    completed_count = 0
    pending_count = 0
    total_entries_saved = 0

    for sheet in base_qs:
        pair = (sheet.course_id, sheet.batch_id)
        if pair not in sessions_cache:
            sessions_cache[pair] = get_students_for_class_division(sheet.course, sheet.batch)
        stats = compute_health_sheet_stats(sheet, student_sessions=sessions_cache[pair])
        stats_by_id[sheet.pk] = stats
        if stats["is_completed"]:
            completed_count += 1
        else:
            pending_count += 1
        total_entries_saved += stats["recorded_count"]

    filtered_rows = []
    for sheet in sheets_qs:
        stats = stats_by_id.get(sheet.pk)
        if stats is None:
            pair = (sheet.course_id, sheet.batch_id)
            if pair not in sessions_cache:
                sessions_cache[pair] = get_students_for_class_division(sheet.course, sheet.batch)
            stats = compute_health_sheet_stats(sheet, student_sessions=sessions_cache[pair])
        if status_filter == "completed" and not stats["is_completed"]:
            continue
        if status_filter == "pending" and stats["is_completed"]:
            continue
        filtered_rows.append({"sheet": sheet, "stats": stats})

    export_format = request.GET.get("export", "").strip().lower()
    if export_format in {"excel", "xlsx", "pdf"}:
        stamp = timezone.localtime().strftime("%Y%m%d_%H%M")
        if export_format == "pdf":
            response = HttpResponse(
                build_health_sheet_list_pdf(filtered_rows, institute=institute, selected_year=selected_year),
                content_type="application/pdf",
            )
            response["Content-Disposition"] = f'attachment; filename="height_weight_register_{stamp}.pdf"'
            return response
        response = HttpResponse(
            build_health_sheet_list_excel(filtered_rows, institute=institute, selected_year=selected_year),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        response["Content-Disposition"] = f'attachment; filename="height_weight_register_{stamp}.xlsx"'
        return response

    paginator = Paginator(filtered_rows, 20)
    page_obj = paginator.get_page(request.GET.get("page"))

    context = {
        **urls,
        "selected_year": selected_year,
        "courses": courses,
        "division_options": division_options,
        "teachers": teachers,
        "term_choices": TERM_CHOICES,
        "course_filter": course_filter,
        "batch_filter": batch_filter,
        "teacher_filter": teacher_filter,
        "term_filter": term_filter,
        "status_filter": status_filter,
        "search_query": search_query,
        "page_obj": page_obj,
        "sheet_rows": page_obj.object_list,
        "total_sheets": len(stats_by_id),
        "completed_sheets": completed_count,
        "pending_sheets": pending_count,
        "total_entries_saved": total_entries_saved,
        "can_manage": can_manage,
    }
    return render(request, "student_parent/health_records_list.html", context)


def health_students_lookup_view(request, *, batches_fn, portal):
    urls = _health_portal_urls(portal)
    batches = batches_fn(request).prefetch_related("courses")
    course_id = request.GET.get("course_id", "").strip()
    batch_id = request.GET.get("batch_id", "").strip()
    term = request.GET.get("term", "").strip().upper()
    sheet_id = request.GET.get("sheet_id", "").strip()

    if not course_id or not batch_id or term not in VALID_TERM_VALUES:
        return JsonResponse({"students": [], "existing_sheet": None})
    if not course_id.isdigit() or not batch_id.isdigit():
        return JsonResponse({"students": [], "error": "Invalid class or division."}, status=400)

    batch = batches.filter(pk=batch_id).first()
    if not batch:
        return JsonResponse({"students": [], "error": "Division not found."}, status=404)
    course = batch.courses.filter(pk=course_id).first()
    if batch.courses.exists() and not course:
        return JsonResponse({"students": [], "error": "Class and division do not match."}, status=400)

    existing_qs = StudentHealthSheet.objects.filter(course_id=course_id, batch_id=batch_id, term=term)
    if sheet_id.isdigit():
        existing_qs = existing_qs.exclude(pk=int(sheet_id))
    existing_sheet = existing_qs.select_related("teacher", "created_by").first()
    existing_payload = None
    if existing_sheet:
        existing_payload = {
            "id": existing_sheet.pk,
            "title": existing_sheet.display_title,
            "record_date": existing_sheet.record_date.strftime("%d-%m-%Y"),
            "teacher_name": existing_sheet.teacher_display_name,
            "edit_url": reverse(urls["edit_url_name"], args=[existing_sheet.pk]),
        }

    sessions = get_students_for_class_division(course, batch)
    existing_records = {
        rec.academic_session_id: rec
        for rec in StudentHealthRecord.objects.filter(
            academic_session_id__in=[s.pk for s in sessions],
            term=term,
        )
    }
    students_payload = []
    for session in sessions:
        rec = existing_records.get(session.pk)
        students_payload.append(
            {
                "session_id": session.pk,
                "student_id": session.student_id,
                "name": student_display_name(session.student),
                "roll_number": session.student.roll_number or "",
                "admission_number": session.admission_number,
                "height_cm": rec.height_number_display if rec and rec.height_cm is not None else "",
                "weight_kg": rec.weight_number_display if rec and rec.weight_kg is not None else "",
                "remark": rec.remark if rec else "",
            }
        )
    return JsonResponse({"students": students_payload, "existing_sheet": existing_payload})


def _render_health_sheet_form(
    request,
    *,
    urls,
    batches,
    selected_year,
    portal,
    sheet=None,
    form_values=None,
    form_errors=None,
    posted_rows=None,
    existing_conflict=None,
):
    is_edit = sheet is not None
    is_teacher_locked = _is_teacher_locked_user(request.user, portal=portal)
    institute = _resolve_institute(batches, selected_year, request.user)
    courses = get_courses_for_batches(batches)
    division_options = _division_options_for_template(batches)
    extra_ids = [sheet.teacher_id] if (sheet and sheet.teacher_id) else []
    teachers = _faculty_users_for_scope(institute, selected_year, extra_user_ids=extra_ids)

    locked_teacher = (sheet.teacher or sheet.created_by or request.user) if is_edit else request.user
    locked_teacher_name = locked_teacher.get_full_name() or locked_teacher.username

    if form_values is None:
        if is_edit:
            form_values = {
                "course": str(sheet.course_id),
                "batch": str(sheet.batch_id),
                "term": sheet.term,
                "record_date": sheet.record_date.isoformat(),
                "teacher": str(sheet.teacher_id or ""),
                "title": sheet.title,
                "note": sheet.note,
            }
        else:
            form_values = {
                "course": request.GET.get("course", "").strip(),
                "batch": request.GET.get("batch", "").strip(),
                "term": request.GET.get("term", "").strip().upper(),
                "record_date": timezone.localdate().isoformat(),
                "teacher": str(request.user.pk) if is_teacher_locked else "",
                "title": "",
                "note": "",
            }

    if posted_rows is None:
        if is_edit:
            sessions = get_students_for_class_division(sheet.course, sheet.batch)
            records_map = {
                rec.academic_session_id: rec
                for rec in StudentHealthRecord.objects.filter(
                    academic_session_id__in=[s.pk for s in sessions],
                    term=sheet.term,
                )
            }
            initial_rows = _build_sheet_student_rows(sessions, records_map=records_map)
        else:
            initial_rows = []
    else:
        initial_rows = posted_rows

    context = {
        **urls,
        "sheet": sheet,
        "is_edit": is_edit,
        "is_teacher_locked": is_teacher_locked,
        "locked_teacher_id": locked_teacher.pk,
        "locked_teacher_name": locked_teacher_name,
        "selected_year": selected_year,
        "courses": courses,
        "division_options": division_options,
        "teachers": teachers,
        "term_choices": TERM_CHOICES,
        "form_values": form_values,
        "form_errors": form_errors or [],
        "existing_conflict": existing_conflict,
        "initial_rows_json": json.dumps(initial_rows),
        "students_lookup_url": reverse(urls["students_lookup_url_name"]),
        "min_height": int(StudentHealthRecord.MIN_HEIGHT_CM),
        "max_height": int(StudentHealthRecord.MAX_HEIGHT_CM),
        "min_weight": int(StudentHealthRecord.MIN_WEIGHT_KG),
        "max_weight": int(StudentHealthRecord.MAX_WEIGHT_KG),
        "title": "Update Height & Weight Record" if is_edit else "New Height & Weight Record",
        "subtitle": (
            f"Update measurements for {sheet.course.name} - {sheet.batch.name} ({sheet.get_term_display()})."
            if is_edit
            else "Select Class, Division, and Term to load students, set date once, and save all measurements in one form."
        ),
        "button_text": "Update Record" if is_edit else "Save Record",
    }
    return render(request, "student_parent/health_record_form.html", context)


def _validate_and_resolve_sheet_header(request, *, batches, portal, current_sheet=None):
    is_teacher_locked = _is_teacher_locked_user(request.user, portal=portal)
    institute = _resolve_institute(batches, None, request.user)
    course_id = request.POST.get("course", "").strip()
    batch_id = request.POST.get("batch", "").strip()
    term = request.POST.get("term", "").strip().upper()
    raw_date = request.POST.get("record_date", "").strip()
    raw_teacher = request.POST.get("teacher", "").strip()
    title = request.POST.get("title", "").strip()[:120]
    note = request.POST.get("note", "").strip()

    form_values = {
        "course": course_id,
        "batch": batch_id,
        "term": term,
        "record_date": raw_date,
        "teacher": str(request.user.pk) if is_teacher_locked else raw_teacher,
        "title": title,
        "note": note,
    }
    errors = []
    batch = batches.filter(pk=batch_id).first() if batch_id.isdigit() else None
    if not batch:
        errors.append("Please select a valid Division.")
    course = batch.courses.filter(pk=course_id).first() if (batch and course_id.isdigit()) else None
    if batch and not course:
        if not course_id.isdigit():
            errors.append("Please select a valid Class.")
        elif batch.courses.exists():
            errors.append("Selected Division does not belong to the chosen Class.")
        else:
            errors.append("Please select a valid Class.")
    if term not in VALID_TERM_VALUES:
        errors.append("Please select First Term or Second Term.")
    record_date = parse_date(raw_date) if raw_date else None
    if not record_date:
        errors.append("Please select a valid Date.")

    teacher_user = None
    if is_teacher_locked:
        teacher_user = current_sheet.teacher if (current_sheet and current_sheet.teacher_id) else request.user
        if portal == "teacher" and not current_sheet:
            teacher_user = request.user
    elif raw_teacher:
        if raw_teacher.isdigit():
            allowed_faculty = _faculty_users_for_scope(
                batch.institute if batch else institute,
                batch.academic_year if batch else None,
                extra_user_ids=[current_sheet.teacher_id] if (current_sheet and current_sheet.teacher_id) else [],
            )
            teacher_user = allowed_faculty.filter(pk=int(raw_teacher)).first()
            if not teacher_user:
                errors.append("Selected teacher is not valid for this institute.")
        else:
            errors.append("Selected teacher is invalid.")
    else:
        errors.append("Please select the Teacher for this record.")

    existing_conflict = None
    if course and batch and term in VALID_TERM_VALUES:
        conflict_qs = StudentHealthSheet.objects.filter(course=course, batch=batch, term=term)
        if current_sheet:
            conflict_qs = conflict_qs.exclude(pk=current_sheet.pk)
        existing_conflict = conflict_qs.first()
        if existing_conflict:
            errors.append(
                f"A {dict(TERM_CHOICES)[term]} record already exists for {course.name} - {batch.name}. Open it to update."
            )

    cleaned = {
        "course": course,
        "batch": batch,
        "term": term,
        "record_date": record_date,
        "teacher": teacher_user,
        "title": title,
        "note": note,
    }
    return cleaned, form_values, errors, existing_conflict


def health_sheet_create_view(request, *, batches_fn, selected_year_fn, portal):
    urls = _health_portal_urls(portal)
    batches = batches_fn(request).prefetch_related("courses")
    selected_year = selected_year_fn(request)

    if request.method == "POST":
        cleaned, form_values, errors, existing_conflict = _validate_and_resolve_sheet_header(
            request,
            batches=batches,
            portal=portal,
            current_sheet=None,
        )
        entries = _extract_posted_health_entries(request.POST)
        posted_rows = []
        if cleaned["batch"] and cleaned["course"]:
            posted_rows = _build_sheet_student_rows(
                get_students_for_class_division(cleaned["course"], cleaned["batch"]),
                post_data=request.POST,
            )

        if not errors:
            try:
                with transaction.atomic():
                    sheet = StudentHealthSheet.objects.create(
                        institute=cleaned["batch"].institute,
                        academic_year=cleaned["batch"].academic_year,
                        course=cleaned["course"],
                        batch=cleaned["batch"],
                        term=cleaned["term"],
                        title=cleaned["title"],
                        record_date=cleaned["record_date"],
                        teacher=cleaned["teacher"],
                        created_by=request.user,
                        note=cleaned["note"],
                    )
                    if entries:
                        bulk_save_health_sheet_records(
                            sheet=sheet,
                            entries=entries,
                            actor=request.user,
                        )
            except ValidationError as exc:
                errors.extend(list(exc.messages))
            else:
                messages.success(
                    request,
                    f"Saved {sheet.get_term_display()} Height & Weight record for {sheet.course.name} - {sheet.batch.name}.",
                )
                return redirect(urls["list_url_name"])

        return _render_health_sheet_form(
            request,
            urls=urls,
            batches=batches,
            selected_year=selected_year,
            portal=portal,
            form_values=form_values,
            form_errors=errors,
            posted_rows=posted_rows,
            existing_conflict=existing_conflict,
        )

    return _render_health_sheet_form(
        request,
        urls=urls,
        batches=batches,
        selected_year=selected_year,
        portal=portal,
    )


def health_sheet_update_view(request, pk, *, batches_fn, selected_year_fn, portal):
    urls = _health_portal_urls(portal)
    batches = batches_fn(request).prefetch_related("courses")
    selected_year = selected_year_fn(request)
    sheet = get_object_or_404(_scoped_health_sheets(batches), pk=pk)

    if request.method == "POST":
        cleaned, form_values, errors, existing_conflict = _validate_and_resolve_sheet_header(
            request,
            batches=batches,
            portal=portal,
            current_sheet=sheet,
        )
        entries = _extract_posted_health_entries(request.POST)
        posted_rows = []
        if cleaned["batch"] and cleaned["course"]:
            posted_rows = _build_sheet_student_rows(
                get_students_for_class_division(cleaned["course"], cleaned["batch"]),
                post_data=request.POST,
            )

        if not errors:
            try:
                with transaction.atomic():
                    sheet.course = cleaned["course"]
                    sheet.batch = cleaned["batch"]
                    sheet.institute = cleaned["batch"].institute
                    sheet.academic_year = cleaned["batch"].academic_year
                    sheet.term = cleaned["term"]
                    sheet.title = cleaned["title"]
                    sheet.record_date = cleaned["record_date"]
                    sheet.teacher = cleaned["teacher"]
                    sheet.note = cleaned["note"]
                    sheet.save()
                    if entries:
                        bulk_save_health_sheet_records(
                            sheet=sheet,
                            entries=entries,
                            actor=request.user,
                        )
            except ValidationError as exc:
                errors.extend(list(exc.messages))
            else:
                messages.success(
                    request,
                    f"Updated {sheet.get_term_display()} Height & Weight record for {sheet.course.name} - {sheet.batch.name}.",
                )
                return redirect(urls["list_url_name"])

        return _render_health_sheet_form(
            request,
            urls=urls,
            batches=batches,
            selected_year=selected_year,
            portal=portal,
            sheet=sheet,
            form_values=form_values,
            form_errors=errors,
            posted_rows=posted_rows,
            existing_conflict=existing_conflict,
        )

    return _render_health_sheet_form(
        request,
        urls=urls,
        batches=batches,
        selected_year=selected_year,
        portal=portal,
        sheet=sheet,
    )


def health_sheet_delete_view(request, pk, *, batches_fn, portal):
    urls = _health_portal_urls(portal)
    batches = batches_fn(request)
    sheet = get_object_or_404(_scoped_health_sheets(batches), pk=pk)
    label = f"{sheet.course.name} - {sheet.batch.name} ({sheet.get_term_display()})"
    sheet.delete()
    messages.success(request, f'Deleted Height & Weight record "{label}".')
    return redirect(urls["list_url_name"])


def health_sheet_export_view(request, pk, *, batches_fn):
    batches = batches_fn(request)
    sheet = get_object_or_404(_scoped_health_sheets(batches), pk=pk)
    sessions = get_students_for_class_division(sheet.course, sheet.batch)
    records_map = {rec.academic_session_id: rec for rec in sheet.records.all()}
    stats = compute_health_sheet_stats(sheet, student_sessions=sessions, records_map=records_map)

    safe_label = "".join(
        ch if ch.isalnum() or ch in "-_" else "_"
        for ch in f"{sheet.course.name}_{sheet.batch.name}_{sheet.term}"
    )[:50] or "health_sheet"
    file_format = request.GET.get("format", "excel").strip().lower()
    if file_format == "pdf":
        response = HttpResponse(
            build_health_sheet_pdf(sheet, sessions, records_map, stats),
            content_type="application/pdf",
        )
        response["Content-Disposition"] = f'attachment; filename="{safe_label}_height_weight.pdf"'
        return response

    response = HttpResponse(
        build_health_sheet_excel(sheet, sessions, records_map, stats),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = f'attachment; filename="{safe_label}_height_weight.xlsx"'
    return response


def health_record_student_update_view(request, student_pk, *, batches_fn, selected_year_fn, portal):
    """Individual student quick-update endpoint (used by Student Dashboard modal)."""
    urls = _health_portal_urls(portal)
    batches = batches_fn(request)
    selected_year = selected_year_fn(request)
    allowed_batch_ids = list(batches.values_list("pk", flat=True))
    institute = _resolve_institute(batches, selected_year, request.user)

    session_qs = StudentAcademicSession.objects.select_related(
        "student", "student__user", "academic_year", "institute"
    ).filter(student_id=student_pk)
    if institute:
        session_qs = session_qs.filter(institute=institute)
    if selected_year:
        session_qs = session_qs.filter(academic_year=selected_year)
    if portal == "teacher":
        session_qs = session_qs.filter(
            enrollments__batch_id__in=allowed_batch_ids,
            enrollments__status=StudentEnrollment.Status.ACTIVE,
        ).distinct()

    student_session = get_object_or_404(session_qs)
    fallback_url = reverse(urls["list_url_name"])
    next_url = _safe_next_url(request, request.POST.get("next") or request.GET.get("next"), fallback_url)
    is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"

    if request.method == "POST":
        term_payloads = {
            StudentHealthRecord.Term.FIRST_TERM: {
                "height_cm": request.POST.get("t1_height_cm", ""),
                "weight_kg": request.POST.get("t1_weight_kg", ""),
                "measured_date": request.POST.get("t1_measured_date", ""),
                "remark": request.POST.get("t1_remark", ""),
            },
            StudentHealthRecord.Term.SECOND_TERM: {
                "height_cm": request.POST.get("t2_height_cm", ""),
                "weight_kg": request.POST.get("t2_weight_kg", ""),
                "measured_date": request.POST.get("t2_measured_date", ""),
                "remark": request.POST.get("t2_remark", ""),
            },
        }
        try:
            save_student_health_terms(
                student_session=student_session,
                term_payloads=term_payloads,
                actor=request.user,
            )
        except ValidationError as exc:
            error_list = list(exc.messages)
            if is_ajax:
                return JsonResponse({"ok": False, "errors": error_list}, status=400)
            for err in error_list:
                messages.error(request, err)
            return redirect(next_url)

        success_msg = f"Updated height & weight records for {student_display_name(student_session.student)}."
        if is_ajax:
            summary = build_student_health_summary(student_session)
            return JsonResponse({"ok": True, "message": success_msg, "status": summary["status_label"]})
        messages.success(request, success_msg)
        return redirect(next_url)

    return redirect(next_url)
