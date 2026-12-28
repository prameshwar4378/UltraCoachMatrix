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
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from permissions import get_teaching_faculty_users, user_is_full_admin, user_is_teaching_faculty
from .api.services import student_display_name
from .class_test_service import (
    bulk_save_class_test_marks,
    compute_class_test_stats,
    get_courses_for_batches,
    get_students_for_class_division,
    get_subjects_for_batches,
    serialize_class_division_options,
)
from .forms import ClassTestForm
from .models import ClassTest, format_class_test_number


def _portal_urls(portal):
    if portal == "institute_admin":
        return {
            "portal": portal,
            "base_template": "institute_admin/base.html",
            "dashboard_url_name": "institute_admin:dashboard",
            "list_url_name": "institute_admin:institute_class_tests",
            "create_url_name": "institute_admin:institute_class_test_create",
            "update_url_name": "institute_admin:institute_class_test_update",
            "delete_url_name": "institute_admin:institute_class_test_delete",
            "marks_url_name": "institute_admin:institute_class_test_marks",
            "export_url_name": "institute_admin:institute_class_test_export",
            "students_lookup_url_name": "institute_admin:institute_class_test_students_lookup",
            "portal_title": "Class Tests",
        }
    return {
        "portal": portal,
        "base_template": "teacher_base.html",
        "dashboard_url_name": "teacher:dashboard",
        "list_url_name": "teacher:class_tests",
        "create_url_name": "teacher:class_test_create",
        "update_url_name": "teacher:class_test_update",
        "delete_url_name": "teacher:class_test_delete",
        "marks_url_name": "teacher:class_test_marks",
        "export_url_name": "teacher:class_test_export",
        "students_lookup_url_name": "teacher:class_test_students_lookup",
        "portal_title": "Class Tests",
    }


def _is_teacher_locked_user(user, *, portal):
    if portal == "teacher":
        return True
    if user_is_full_admin(user):
        return False
    profile = getattr(user, "profile", None)
    return bool(user_is_teaching_faculty(user) or (profile and profile.role == "TEACHER"))


def _scoped_class_tests(batches):
    return (
        ClassTest.objects.filter(batch__in=batches)
        .select_related("academic_year", "course", "batch", "subject", "teacher", "created_by")
        .prefetch_related("marks", "batch__courses")
        .order_by("-test_date", "-created_at", "-id")
    )


def class_test_list_view(request, *, batches_fn, selected_year_fn, portal):
    urls = _portal_urls(portal)
    batches = batches_fn(request).prefetch_related("courses")
    selected_year = selected_year_fn(request)
    courses = get_courses_for_batches(batches)
    subjects = get_subjects_for_batches(batches)

    base_qs = _scoped_class_tests(batches)
    tests_qs = base_qs

    first_batch = batches.first()
    institute = (
        first_batch.institute
        if first_batch
        else getattr(getattr(request.user, "profile", None), "institute", None)
    )
    faculty_qs = get_teaching_faculty_users(institute) if institute else User.objects.none()
    if selected_year and faculty_qs.exists():
        faculty_qs = faculty_qs.filter(
            Q(assigned_batches__academic_year=selected_year)
            | Q(assigned_batches__isnull=True)
        ).distinct()
    test_teacher_ids = set(
        base_qs.filter(teacher__isnull=False).values_list("teacher_id", flat=True)
    )
    if faculty_qs.exists() or test_teacher_ids:
        teachers = (
            User.objects.filter(
                Q(pk__in=faculty_qs.values_list("pk", flat=True)) | Q(pk__in=test_teacher_ids)
            )
            .distinct()
            .order_by("first_name", "last_name", "username")
        )
    else:
        teachers = User.objects.none()

    course_filter = request.GET.get("course", "").strip()
    batch_filter = request.GET.get("batch", "").strip()
    subject_filter = request.GET.get("subject", "").strip()
    teacher_filter = request.GET.get("teacher", "").strip()
    status_filter = request.GET.get("status", "").strip()
    search_query = request.GET.get("search", "").strip()

    if course_filter:
        tests_qs = tests_qs.filter(course_id=course_filter)
    if batch_filter:
        tests_qs = tests_qs.filter(batch_id=batch_filter)
    if subject_filter:
        tests_qs = tests_qs.filter(subject_id=subject_filter)
    if teacher_filter:
        try:
            teacher_id = int(teacher_filter)
        except (TypeError, ValueError):
            tests_qs = tests_qs.none()
        else:
            tests_qs = tests_qs.filter(
                Q(teacher_id=teacher_id) | Q(teacher__isnull=True, created_by_id=teacher_id)
            )
    if search_query:
        tests_qs = tests_qs.filter(
            Q(title__icontains=search_query)
            | Q(description__icontains=search_query)
            | Q(course__name__icontains=search_query)
            | Q(batch__name__icontains=search_query)
            | Q(subject__name__icontains=search_query)
            | Q(teacher__first_name__icontains=search_query)
            | Q(teacher__last_name__icontains=search_query)
            | Q(teacher__username__icontains=search_query)
        )

    sessions_cache = {}
    stats_by_id = {}
    completed_count = 0
    pending_count = 0
    total_marks_entered = 0

    for test in base_qs:
        pair = (test.course_id, test.batch_id)
        if pair not in sessions_cache:
            sessions_cache[pair] = get_students_for_class_division(test.course, test.batch)
        stats = compute_class_test_stats(test, student_sessions=sessions_cache[pair])
        stats_by_id[test.pk] = stats
        if stats["is_completed"]:
            completed_count += 1
        else:
            pending_count += 1
        total_marks_entered += stats["marked_count"]

    filtered_rows = []
    for test in tests_qs:
        stats = stats_by_id.get(test.pk)
        if stats is None:
            pair = (test.course_id, test.batch_id)
            if pair not in sessions_cache:
                sessions_cache[pair] = get_students_for_class_division(test.course, test.batch)
            stats = compute_class_test_stats(test, student_sessions=sessions_cache[pair])
        if status_filter == "completed" and not stats["is_completed"]:
            continue
        if status_filter == "pending" and stats["is_completed"]:
            continue
        filtered_rows.append({"test": test, "stats": stats})

    export_format = request.GET.get("export", "").strip().lower()
    if export_format in {"excel", "xlsx", "pdf"}:
        from permissions import access_denied_response, user_has_features

        required_export = ("exams.class_test_export", "exams.setup", "exams.marks_entry")
        if not user_has_features(request.user, required_export):
            return access_denied_response(request, required_export)
        first_test = filtered_rows[0]["test"] if filtered_rows else base_qs.first()
        institute = first_test.institute if first_test else getattr(getattr(request.user, "profile", None), "institute", None)
        stamp = timezone.localtime().strftime("%Y%m%d_%H%M")
        if export_format == "pdf":
            response = HttpResponse(
                build_class_test_list_pdf(filtered_rows, institute=institute, selected_year=selected_year),
                content_type="application/pdf",
            )
            response["Content-Disposition"] = f'attachment; filename="class_tests_summary_{stamp}.pdf"'
            return response
        response = HttpResponse(
            build_class_test_list_excel(filtered_rows, institute=institute, selected_year=selected_year),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        response["Content-Disposition"] = f'attachment; filename="class_tests_summary_{stamp}.xlsx"'
        return response

    paginator = Paginator(filtered_rows, 20)
    page_obj = paginator.get_page(request.GET.get("page"))

    context = {
        **urls,
        "selected_academic_year": selected_year,
        "courses": courses,
        "batches": batches,
        "subjects": subjects,
        "teachers": teachers,
        "course_filter": course_filter,
        "batch_filter": batch_filter,
        "subject_filter": subject_filter,
        "teacher_filter": teacher_filter,
        "status_filter": status_filter,
        "search_query": search_query,
        "page_obj": page_obj,
        "test_rows": page_obj.object_list,
        "total_tests": len(stats_by_id),
        "completed_tests": completed_count,
        "pending_tests": pending_count,
        "total_marks_entered": total_marks_entered,
        "cascade_json": json.dumps(serialize_class_division_options(batches)),
    }
    return render(request, "teacher/class_tests.html", context)


def class_test_students_lookup_view(request, *, batches_fn):
    batches = batches_fn(request).prefetch_related("courses")
    course_id = request.GET.get("course_id", "").strip()
    batch_id = request.GET.get("batch_id", "").strip()
    if not batch_id:
        return JsonResponse({"students": []})
    batch = batches.filter(pk=batch_id).first()
    if not batch:
        return JsonResponse({"students": [], "error": "Division not found."}, status=404)
    course = None
    if course_id:
        course = batch.courses.filter(pk=course_id).first()
        if batch.courses.exists() and not course:
            return JsonResponse({"students": [], "error": "Class and division do not match."}, status=400)
    sessions = get_students_for_class_division(course, batch)
    return JsonResponse(
        {
            "students": [
                {
                    "session_id": session.pk,
                    "student_id": session.student_id,
                    "name": student_display_name(session.student),
                    "roll_number": session.student.roll_number or "",
                    "admission_number": session.admission_number,
                }
                for session in sessions
            ]
        }
    )


def _extract_posted_mark_entries(post_data):
    entries = []
    for session_id in post_data.getlist("student_ids"):
        entries.append(
            {
                "session_id": session_id,
                "marks_obtained": post_data.get(f"mark_{session_id}", ""),
                "is_absent": post_data.get(f"absent_{session_id}") in {"1", "true", "on", "yes"},
                "remark": post_data.get(f"remark_{session_id}", ""),
            }
        )
    return entries


def _build_posted_rows_preview(sessions, post_data):
    rows = []
    for session in sessions:
        sid = str(session.pk)
        is_absent = post_data.get(f"absent_{sid}") in {"1", "true", "on", "yes"}
        raw_mark = post_data.get(f"mark_{sid}", "")
        remark = post_data.get(f"remark_{sid}", "")
        rows.append(
            {
                "session_id": session.pk,
                "student_id": session.student_id,
                "name": student_display_name(session.student),
                "roll_number": session.student.roll_number or "",
                "admission_number": session.admission_number,
                "raw_mark": "NA" if (is_absent and not raw_mark.strip()) else raw_mark,
                "is_absent": is_absent,
                "remark": remark,
            }
        )
    return rows


def class_test_create_view(request, *, batches_fn, selected_year_fn, portal):
    urls = _portal_urls(portal)
    batches = batches_fn(request).prefetch_related("courses")
    selected_year = selected_year_fn(request)
    is_teacher_locked = _is_teacher_locked_user(request.user, portal=portal)
    initial = {}
    if request.method == "GET":
        initial["test_date"] = timezone.localdate()
        if request.GET.get("course"):
            initial["course"] = request.GET.get("course")
        if request.GET.get("batch"):
            initial["batch"] = request.GET.get("batch")
        if is_teacher_locked:
            initial["teacher"] = request.user.pk
    form = ClassTestForm(
        request.POST or None,
        initial=initial,
        batches=batches,
        user=request.user,
        is_teacher_locked=is_teacher_locked,
    )
    posted_rows = []

    if request.method == "POST":
        if form.is_valid():
            entries = _extract_posted_mark_entries(request.POST)
            try:
                with transaction.atomic():
                    class_test = form.save(commit=False)
                    class_test.institute = class_test.batch.institute
                    class_test.academic_year = class_test.batch.academic_year
                    class_test.created_by = request.user
                    if is_teacher_locked:
                        class_test.teacher = request.user
                    class_test.save()
                    if entries:
                        bulk_save_class_test_marks(
                            class_test=class_test,
                            entries=entries,
                            actor=request.user,
                        )
            except ValidationError as exc:
                for message in getattr(exc, "messages", [str(exc)]):
                    form.add_error(None, message)
                course = form.cleaned_data.get("course")
                batch = form.cleaned_data.get("batch")
                if batch:
                    posted_rows = _build_posted_rows_preview(
                        get_students_for_class_division(course, batch),
                        request.POST,
                    )
            else:
                messages.success(request, f'Class test "{class_test.title}" saved successfully.')
                if request.POST.get("submit_action") == "save_and_marks":
                    return redirect(urls["marks_url_name"], pk=class_test.pk)
                return redirect(urls["list_url_name"])
        else:
            batch_id = request.POST.get("batch")
            course_id = request.POST.get("course")
            batch = batches.filter(pk=batch_id).first() if batch_id else None
            course = batch.courses.filter(pk=course_id).first() if (batch and course_id) else None
            if batch:
                posted_rows = _build_posted_rows_preview(
                    get_students_for_class_division(course, batch),
                    request.POST,
                )

    context = {
        **urls,
        "form": form,
        "is_edit": False,
        "is_teacher_locked": is_teacher_locked,
        "locked_teacher_id": request.user.pk,
        "locked_teacher_name": request.user.get_full_name() or request.user.username,
        "selected_academic_year": selected_year,
        "cascade_json": json.dumps(serialize_class_division_options(batches)),
        "students_lookup_url": reverse(urls["students_lookup_url_name"]),
        "posted_rows_json": json.dumps(posted_rows),
        "title": "New Class Test",
        "subtitle": "Select class and division to load students, set test details, and enter marks.",
        "button_text": "Save Class Test",
    }
    return render(request, "teacher/class_test_form.html", context)


def class_test_update_view(request, pk, *, batches_fn, portal):
    urls = _portal_urls(portal)
    batches = batches_fn(request).prefetch_related("courses")
    class_test = get_object_or_404(_scoped_class_tests(batches), pk=pk)
    is_teacher_locked = _is_teacher_locked_user(request.user, portal=portal)
    locked_teacher = class_test.teacher or request.user
    form = ClassTestForm(
        request.POST or None,
        instance=class_test,
        batches=batches,
        user=request.user,
        is_teacher_locked=is_teacher_locked,
    )
    if request.method == "POST" and form.is_valid():
        try:
            updated = form.save(commit=False)
            updated.institute = updated.batch.institute
            updated.academic_year = updated.batch.academic_year
            if is_teacher_locked:
                updated.teacher = locked_teacher
            updated.save()
        except ValidationError as exc:
            for message in getattr(exc, "messages", [str(exc)]):
                form.add_error(None, message)
        else:
            messages.success(request, f'Class test "{updated.title}" updated.')
            return redirect(urls["marks_url_name"], pk=updated.pk)

    context = {
        **urls,
        "form": form,
        "class_test": class_test,
        "is_edit": True,
        "is_teacher_locked": is_teacher_locked,
        "locked_teacher_id": locked_teacher.pk,
        "locked_teacher_name": locked_teacher.get_full_name() or locked_teacher.username,
        "selected_academic_year": class_test.academic_year,
        "cascade_json": json.dumps(serialize_class_division_options(batches)),
        "students_lookup_url": reverse(urls["students_lookup_url_name"]),
        "posted_rows_json": "[]",
        "title": "Edit Class Test",
        "subtitle": "Update class test metadata and maximum marks.",
        "button_text": "Update Class Test",
    }
    return render(request, "teacher/class_test_form.html", context)


def class_test_delete_view(request, pk, *, batches_fn, portal):
    urls = _portal_urls(portal)
    if request.method != "POST":
        return redirect(urls["list_url_name"])
    batches = batches_fn(request)
    class_test = get_object_or_404(_scoped_class_tests(batches), pk=pk)
    title = class_test.title
    class_test.delete()
    messages.success(request, f'Class test "{title}" deleted.')
    return redirect(urls["list_url_name"])


def class_test_marks_view(request, pk, *, batches_fn, portal):
    urls = _portal_urls(portal)
    batches = batches_fn(request)
    class_test = get_object_or_404(_scoped_class_tests(batches), pk=pk)
    sessions = get_students_for_class_division(class_test.course, class_test.batch)
    mark_errors = []
    posted_override = False

    if request.method == "POST":
        entries = _extract_posted_mark_entries(request.POST)
        try:
            saved_count = bulk_save_class_test_marks(
                class_test=class_test,
                entries=entries,
                actor=request.user,
            )
        except ValidationError as exc:
            mark_errors = list(getattr(exc, "messages", [str(exc)]))
            posted_override = True
        else:
            messages.success(request, f"Saved marks for {saved_count} student(s).")
            return redirect(urls["marks_url_name"], pk=class_test.pk)

    marks_map = {
        mark.academic_session_id: mark
        for mark in class_test.marks.select_related("entered_by").all()
    }
    stats = compute_class_test_stats(class_test, student_sessions=sessions, marks_map=marks_map)

    student_rows = []
    for session in sessions:
        sid = str(session.pk)
        mark = marks_map.get(session.pk)
        if posted_override:
            is_absent = request.POST.get(f"absent_{sid}") in {"1", "true", "on", "yes"}
            raw_mark = request.POST.get(f"mark_{sid}", "")
            remark = request.POST.get(f"remark_{sid}", "")
        else:
            is_absent = mark.is_absent if mark else False
            if mark and mark.is_absent and mark.marks_obtained is None:
                raw_mark = "NA"
            elif mark and mark.marks_obtained is not None:
                raw_mark = format_class_test_number(mark.marks_obtained)
            else:
                raw_mark = ""
            remark = mark.remark if mark else ""
        student_rows.append(
            {
                "session": session,
                "student": session.student,
                "name": student_display_name(session.student),
                "roll_number": session.student.roll_number or "-",
                "admission_number": session.admission_number,
                "raw_mark": raw_mark,
                "is_absent": is_absent,
                "is_entered": mark is not None,
                "remark": remark,
            }
        )

    context = {
        **urls,
        "class_test": class_test,
        "stats": stats,
        "student_rows": student_rows,
        "mark_errors": mark_errors,
    }
    return render(request, "teacher/class_test_marks.html", context)


def _configure_landscape_a4_sheet(ws, *, header_row_idx, last_col_idx, last_data_row_idx, footer_label):
    """Apply consistent A4 Landscape print setup, headers, footers, and sheet view settings."""
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.page_margins.left = 0.35
    ws.page_margins.right = 0.35
    ws.page_margins.top = 0.45
    ws.page_margins.bottom = 0.50
    ws.page_margins.header = 0.22
    ws.page_margins.footer = 0.22
    ws.print_title_rows = f"{header_row_idx}:{header_row_idx}"
    # Keep header rows (1..header_row_idx-1) on page 1 and signature footer only after the last data row.
    if ws.views.sheetView:
        ws.views.sheetView[0].showGridLines = True
    ws.freeze_panes = f"A{header_row_idx + 1}"
    ws.auto_filter.ref = (
        f"A{header_row_idx}:{get_column_letter(last_col_idx)}{max(header_row_idx, last_data_row_idx)}"
    )


def _paginate_pdf_rows(
    items,
    *,
    first_with_footer,
    first_no_footer,
    cont_with_footer,
    cont_no_footer,
):
    """Split items across PDF pages cleanly so header is page-1-only and footer is last-page-only."""
    total = len(items)
    if total <= first_with_footer:
        return [list(items)]

    first_take = first_no_footer if total > first_no_footer else first_with_footer
    chunks = [list(items[:first_take])]
    idx = first_take
    while idx < total:
        remaining = total - idx
        if remaining <= cont_with_footer:
            chunks.append(list(items[idx:]))
            break
        take = cont_no_footer if remaining > cont_no_footer else cont_with_footer
        chunks.append(list(items[idx : idx + take]))
        idx += take
    return chunks


def _export_styles():
    thin = Side(style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    header_border = Border(
        left=Side(style="thin", color="1E293B"),
        right=Side(style="thin", color="1E293B"),
        top=Side(style="thin", color="1E293B"),
        bottom=Side(style="medium", color="0F172A"),
    )
    return {
        "border": border,
        "header_border": header_border,
        "banner_fill": PatternFill("solid", fgColor="1E3A8A"),
        "sub_fill": PatternFill("solid", fgColor="EFF6FF"),
        "meta_fill": PatternFill("solid", fgColor="F8FAFC"),
        "table_header_fill": PatternFill("solid", fgColor="0F172A"),
        "zebra_fill": PatternFill("solid", fgColor="F8FAFC"),
        "white_fill": PatternFill("solid", fgColor="FFFFFF"),
        "present_fill": PatternFill("solid", fgColor="DCFCE7"),
        "absent_fill": PatternFill("solid", fgColor="FEE2E2"),
        "pending_fill": PatternFill("solid", fgColor="F1F5F9"),
        "banner_font": Font(size=15, bold=True, color="FFFFFF"),
        "sub_font": Font(size=10, bold=True, color="1E293B"),
        "meta_lbl_font": Font(size=8, bold=True, color="64748B"),
        "meta_val_font": Font(size=10, bold=True, color="0F172A"),
        "kpi_val_font": Font(size=12, bold=True, color="0F172A"),
        "table_header_font": Font(size=10, bold=True, color="FFFFFF"),
        "body_font": Font(size=10, color="0F172A"),
        "bold_font": Font(size=10, bold=True, color="0F172A"),
        "present_font": Font(size=10, bold=True, color="166534"),
        "absent_font": Font(size=10, bold=True, color="991B1B"),
        "pending_font": Font(size=10, bold=True, color="475569"),
        "center": Alignment(horizontal="center", vertical="center", wrap_text=True),
        "left": Alignment(horizontal="left", vertical="center", wrap_text=True),
        "right": Alignment(horizontal="right", vertical="center", wrap_text=True),
    }


def build_class_test_excel(class_test, sessions, marks_map, stats):
    """Build a print-ready A4 Landscape Excel workbook for a single ClassTest."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Class Test Marks"
    st = _export_styles()

    institute_name = getattr(class_test.institute, "name", "UltraCoachMatrix")
    session_name = getattr(class_test.academic_year, "name", "-")
    generated_at = timezone.localtime().strftime("%d-%m-%Y %I:%M %p")
    headers = [
        "Sr. No.",
        "Roll No.",
        "Admission No.",
        "Student Name",
        "Status",
        "Marks Obtained",
        "Out Of",
        "Percentage",
        "Remark",
    ]
    last_col = len(headers)

    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=last_col)
    c1 = ws.cell(1, 1, f"{institute_name} — CLASS TEST MARKS SHEET")
    c1.fill = st["banner_fill"]
    c1.font = st["banner_font"]
    c1.alignment = st["center"]
    ws.row_dimensions[1].height = 28

    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=last_col)
    teacher_name = class_test.teacher_display_name or "-"
    c2 = ws.cell(
        2,
        1,
        f"Test: {class_test.title}   |   Teacher: {teacher_name}   |   Session: {session_name}   |   Generated: {generated_at}",
    )
    c2.fill = st["sub_fill"]
    c2.font = st["sub_font"]
    c2.alignment = st["center"]
    ws.row_dimensions[2].height = 20

    meta_pairs = [
        ("CLASS", class_test.course.name, 1, 2),
        ("DIVISION", class_test.batch.name, 3, 4),
        ("SUBJECT", class_test.subject.name if class_test.subject_id else "-", 5, 6),
        ("TEST DATE", class_test.test_date.strftime("%d-%m-%Y"), 7, 7),
        ("OUT OF MARKS", class_test.max_marks_display, 8, 9),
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
        ("TOTAL STUDENTS", stats["total_students"], "EEF2FF", 1, 1),
        ("PRESENT", stats["present_count"], "DCFCE7", 2, 2),
        ("ABSENT (NA / 0)", stats["absent_count"], "FEE2E2", 3, 3),
        ("PENDING", stats["pending_count"], "FEF3C7", 4, 5),
        ("HIGHEST SCORE", stats["highest_mark_display"], "E0F2FE", 6, 7),
        (
            "CLASS AVERAGE",
            f"{stats['average_mark_display']} ({stats['average_percentage']}%)"
            if stats["average_percentage"] is not None
            else stats["average_mark_display"],
            "F1F5F9",
            8,
            9,
        ),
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

    max_marks_num = float(class_test.max_marks) if class_test.max_marks else 0.0
    row_cursor = header_row_idx + 1
    for sr_no, session in enumerate(sessions, start=1):
        mark = marks_map.get(session.pk)
        if not mark:
            status_text = "Pending"
            mark_val = "-"
            pct_val = "-"
            status_fill = st["pending_fill"]
            status_font = st["pending_font"]
        elif mark.is_absent:
            status_text = "Absent"
            mark_val = mark.display_value
            pct_val = "-"
            status_fill = st["absent_fill"]
            status_font = st["absent_font"]
        else:
            status_text = "Present"
            mark_val = float(mark.marks_obtained) if mark.marks_obtained is not None else 0.0
            pct_val = f"{round((mark_val / max_marks_num) * 100, 1)}%" if max_marks_num > 0 else "-"
            status_fill = st["present_fill"]
            status_font = st["present_font"]

        row_values = [
            sr_no,
            session.student.roll_number or "-",
            session.admission_number,
            student_display_name(session.student),
            status_text,
            mark_val,
            max_marks_num,
            pct_val,
            mark.remark if mark else "",
        ]
        zebra = st["zebra_fill"] if sr_no % 2 == 0 else st["white_fill"]
        ws.row_dimensions[row_cursor].height = 20
        for col_idx, val in enumerate(row_values, start=1):
            cell = ws.cell(row_cursor, col_idx, val)
            cell.border = st["border"]
            cell.fill = zebra
            cell.font = st["bold_font"] if col_idx in {4, 6} else st["body_font"]
            if col_idx in {1, 2, 5, 6, 7, 8}:
                cell.alignment = st["center"]
            else:
                cell.alignment = st["left"]
            if col_idx in {6, 7} and isinstance(val, (int, float)):
                cell.number_format = "0.##"
            if col_idx == 5:
                cell.fill = status_fill
                cell.font = status_font
        row_cursor += 1

    last_data_row_idx = max(header_row_idx, row_cursor - 1)
    sign_row = last_data_row_idx + 2
    ws.row_dimensions[sign_row].height = 22
    ws.merge_cells(start_row=sign_row, start_column=1, end_row=sign_row, end_column=4)
    ws.cell(sign_row, 1, "Subject Teacher Signature: _______________________").font = st["meta_val_font"]
    ws.merge_cells(start_row=sign_row, start_column=6, end_row=sign_row, end_column=last_col)
    right_sig = ws.cell(sign_row, 6, "Principal / Coordinator Signature: _______________________")
    right_sig.font = st["meta_val_font"]
    right_sig.alignment = st["right"]

    widths = [9, 11, 18, 28, 12, 16, 11, 13, 28]
    for idx, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = width

    _configure_landscape_a4_sheet(
        ws,
        header_row_idx=header_row_idx,
        last_col_idx=last_col,
        last_data_row_idx=last_data_row_idx,
        footer_label=f"{institute_name} | {class_test.title} ({class_test.course.name} - {class_test.batch.name})",
    )

    output = BytesIO()
    wb.save(output)
    output.seek(0)
    return output.getvalue()


def build_class_test_pdf(class_test, sessions, marks_map, stats):
    """Build an A4 Landscape (842x595pt) PDF sheet for a single ClassTest."""
    from .views import build_pdf_document, pdf_rect, pdf_text

    width, height = 842, 595
    institute_name = getattr(class_test.institute, "name", "UltraCoachMatrix")
    subject_name = class_test.subject.name if class_test.subject_id else "-"
    headers = ["Sr", "Roll", "Admission No", "Student Name", "Status", "Marks", "Out Of", "%", "Remark"]
    col_widths = [30, 44, 92, 182, 68, 74, 52, 52, 192]  # sum = 786 within x=28..814
    chunks = _paginate_pdf_rows(
        sessions,
        first_with_footer=18,
        first_no_footer=20,
        cont_with_footer=22,
        cont_no_footer=24,
    )
    total_pages = len(chunks)
    pages = []

    max_marks_num = float(class_test.max_marks) if class_test.max_marks else 0.0
    avg_text = (
        f"{stats['average_mark_display']} ({stats['average_percentage']}%)"
        if stats["average_percentage"] is not None
        else stats["average_mark_display"]
    )
    summary = [
        ("TOTAL", stats["total_students"]),
        ("PRESENT", stats["present_count"]),
        ("ABSENT (NA/0)", stats["absent_count"]),
        ("PENDING", stats["pending_count"]),
        ("HIGHEST", stats["highest_mark_display"]),
        ("AVERAGE", avg_text),
    ]

    sr_no = 0
    for page_num, chunk in enumerate(chunks, start=1):
        is_first_page = page_num == 1
        is_last_page = page_num == total_pages
        stream = ""

        if is_first_page:
            stream += pdf_rect(0, 540, width, 55, "0.118 0.227 0.541")
            stream += pdf_text(28, 570, f"{institute_name} - Class Test Marks Sheet"[:85], 15, "F2", "1 1 1")
            teacher_name = class_test.teacher_display_name or "-"
            meta_line = (
                f"{class_test.title} | Teacher: {teacher_name} | Class: {class_test.course.name} | "
                f"Division: {class_test.batch.name} | Subject: {subject_name} | Date: {class_test.test_date.strftime('%d-%m-%Y')} | Out of {class_test.max_marks_display}"
            )
            stream += pdf_text(28, 550, meta_line[:118], 8.5, "F1", "0.90 0.94 1")
            stream += pdf_text(742, 550, f"Page {page_num} of {total_pages}", 8.5, "F2", "1 1 1")

            x = 28
            for label, value in summary:
                stream += pdf_rect(x, 496, 124, 34, "0.94 0.96 0.99")
                stream += pdf_text(x + 8, 518, label, 7, "F2", "0.39 0.45 0.55")
                stream += pdf_text(x + 8, 503, str(value)[:16], 11, "F2", "0.06 0.09 0.16")
                x += 132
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
            mark = marks_map.get(session.pk)
            if not mark:
                status_text, mark_text, pct_text = "Pending", "-", "-"
                status_color = "0.39 0.45 0.55"
            elif mark.is_absent:
                status_text, mark_text, pct_text = "Absent", mark.display_value, "-"
                status_color = "0.70 0.11 0.11"
            else:
                status_text = "Present"
                mark_text = mark.display_value
                pct_val = (
                    round((float(mark.marks_obtained) / max_marks_num) * 100, 1)
                    if max_marks_num > 0 and mark.marks_obtained is not None
                    else 0
                )
                pct_text = f"{pct_val}%"
                status_color = "0.08 0.45 0.24"

            if offset % 2 == 1:
                stream += pdf_rect(28, y - 5, sum(col_widths), 20, "0.973 0.980 0.988")
            stream += pdf_rect(28, y - 5, sum(col_widths), 0.5, "0.85 0.89 0.93")

            row_vals = [
                str(sr_no),
                (session.student.roll_number or "-")[:8],
                session.admission_number[:16],
                student_display_name(session.student)[:31],
                status_text,
                str(mark_text)[:12],
                str(class_test.max_marks_display)[:8],
                pct_text[:8],
                ((mark.remark if mark else "") or "")[:34],
            ]
            rx = 28
            for col_i, (val, cw) in enumerate(zip(row_vals, col_widths)):
                color = status_color if col_i == 4 else "0.06 0.09 0.16"
                font = "F2" if col_i in {3, 4, 5} else "F1"
                stream += pdf_text(rx + 4, y, val, 8.2, font, color)
                rx += cw
            y -= 21

        if is_last_page:
            stream += pdf_rect(28, 36, 786, 0.6, "0.80 0.84 0.90")
            stream += pdf_text(28, 22, "Teacher Signature: ____________________", 8, "F1", "0.35 0.42 0.50")
            stream += pdf_text(335, 22, f"Generated: {timezone.localtime().strftime('%d-%m-%Y %I:%M %p')}", 7.5, "F1", "0.45 0.50 0.58")
            stream += pdf_text(612, 22, "Principal / Coordinator: ____________________", 8, "F1", "0.35 0.42 0.50")
        pages.append(stream)

    return build_pdf_document(pages, width=width, height=height)


def build_class_test_list_excel(test_rows, *, institute=None, selected_year=None):
    """Build an A4 Landscape Excel summary of filtered Class Tests."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Class Tests Summary"
    st = _export_styles()

    institute_name = getattr(institute, "name", "UltraCoachMatrix") if institute else "UltraCoachMatrix"
    year_name = getattr(selected_year, "name", "-") if selected_year else "-"
    generated_at = timezone.localtime().strftime("%d-%m-%Y %I:%M %p")
    headers = [
        "Sr. No.",
        "Test Name",
        "Class",
        "Division",
        "Subject",
        "Date",
        "Out Of",
        "Marked",
        "Present",
        "Absent (NA/0)",
        "Highest",
        "Average",
    ]
    last_col = len(headers)

    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=last_col)
    c1 = ws.cell(1, 1, f"{institute_name} — CLASS TESTS REGISTER SUMMARY")
    c1.fill = st["banner_fill"]
    c1.font = st["banner_font"]
    c1.alignment = st["center"]
    ws.row_dimensions[1].height = 28

    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=last_col)
    c2 = ws.cell(2, 1, f"Academic Session: {year_name}   |   Total Tests: {len(test_rows)}   |   Generated: {generated_at}")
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
        cell.alignment = st["left"] if col_idx in {2, 3, 4, 5} else st["center"]
        cell.border = st["header_border"]

    row_cursor = header_row_idx + 1
    for sr_no, item in enumerate(test_rows, start=1):
        test = item["test"]
        stats = item["stats"]
        avg_val = (
            f"{stats['average_mark_display']} ({stats['average_percentage']}%)"
            if stats["average_percentage"] is not None
            else stats["average_mark_display"]
        )
        row_values = [
            sr_no,
            test.title,
            test.course.name,
            test.batch.name,
            test.subject.name if test.subject_id else "-",
            test.test_date.strftime("%d-%m-%Y"),
            float(test.max_marks),
            f"{stats['marked_count']}/{stats['total_students']}",
            stats["present_count"],
            stats["absent_count"],
            stats["highest_mark_display"],
            avg_val,
        ]
        zebra = st["zebra_fill"] if sr_no % 2 == 0 else st["white_fill"]
        ws.row_dimensions[row_cursor].height = 20
        for col_idx, val in enumerate(row_values, start=1):
            cell = ws.cell(row_cursor, col_idx, val)
            cell.border = st["border"]
            cell.fill = zebra
            cell.font = st["bold_font"] if col_idx == 2 else st["body_font"]
            cell.alignment = st["left"] if col_idx in {2, 3, 4, 5} else st["center"]
            if col_idx == 7:
                cell.number_format = "0.##"
        row_cursor += 1

    last_data_row_idx = max(header_row_idx, row_cursor - 1)
    widths = [8, 28, 16, 16, 18, 13, 10, 12, 10, 13, 11, 18]
    for idx, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = width

    _configure_landscape_a4_sheet(
        ws,
        header_row_idx=header_row_idx,
        last_col_idx=last_col,
        last_data_row_idx=last_data_row_idx,
        footer_label=f"{institute_name} | Class Tests Summary ({year_name})",
    )

    output = BytesIO()
    wb.save(output)
    output.seek(0)
    return output.getvalue()


def build_class_test_list_pdf(test_rows, *, institute=None, selected_year=None):
    """Build an A4 Landscape (842x595pt) PDF summary of filtered Class Tests."""
    from .views import build_pdf_document, pdf_rect, pdf_text

    width, height = 842, 595
    institute_name = getattr(institute, "name", "UltraCoachMatrix") if institute else "UltraCoachMatrix"
    year_name = getattr(selected_year, "name", "-") if selected_year else "-"
    headers = ["Sr", "Test Name", "Class", "Division", "Subject", "Date", "Max", "Marked", "Absent", "Average"]
    col_widths = [28, 178, 86, 86, 100, 68, 44, 60, 48, 88]  # sum = 786
    chunks = _paginate_pdf_rows(
        test_rows,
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
            stream += pdf_rect(0, 540, width, 55, "0.118 0.227 0.541")
            stream += pdf_text(28, 570, f"{institute_name} - Class Tests Register Summary"[:85], 15, "F2", "1 1 1")
            stream += pdf_text(
                28,
                550,
                f"Academic Session: {year_name} | Total Tests: {len(test_rows)} | Generated: {timezone.localtime().strftime('%d-%m-%Y %I:%M %p')}",
                8.5,
                "F1",
                "0.90 0.94 1",
            )
            stream += pdf_text(742, 550, f"Page {page_num} of {total_pages}", 8.5, "F2", "1 1 1")
            y = 504
        else:
            stream += pdf_text(742, 572, f"Page {page_num} of {total_pages}", 8, "F2", "0.45 0.50 0.58")
            y = 550

        stream += pdf_rect(28, y - 6, sum(col_widths), 22, "0.059 0.090 0.165")
        hx = 28
        for heading, cw in zip(headers, col_widths):
            stream += pdf_text(hx + 4, y + 1, heading, 8, "F2", "1 1 1")
            hx += cw

        y -= 23
        for offset, item in enumerate(chunk):
            sr_no += 1
            test = item["test"]
            stats = item["stats"]
            if offset % 2 == 1:
                stream += pdf_rect(28, y - 5, sum(col_widths), 20, "0.973 0.980 0.988")
            stream += pdf_rect(28, y - 5, sum(col_widths), 0.5, "0.85 0.89 0.93")
            avg_text = (
                f"{stats['average_mark_display']} ({stats['average_percentage']}%)"
                if stats["average_percentage"] is not None
                else stats["average_mark_display"]
            )
            vals = [
                str(sr_no),
                test.title[:30],
                test.course.name[:14],
                test.batch.name[:14],
                (test.subject.name if test.subject_id else "-")[:16],
                test.test_date.strftime("%d-%m-%Y"),
                str(test.max_marks_display),
                f"{stats['marked_count']}/{stats['total_students']}",
                str(stats["absent_count"]),
                avg_text[:15],
            ]
            rx = 28
            for col_i, (val, cw) in enumerate(zip(vals, col_widths)):
                stream += pdf_text(rx + 4, y, val, 8.2, "F2" if col_i == 1 else "F1", "0.06 0.09 0.16")
                rx += cw
            y -= 21

        if is_last_page:
            stream += pdf_rect(28, 36, 786, 0.6, "0.80 0.84 0.90")
            stream += pdf_text(28, 22, f"{institute_name} | Class Tests Register (A4 Landscape)", 8, "F1", "0.45 0.50 0.58")
        pages.append(stream)

    return build_pdf_document(pages, width=width, height=height)


def class_test_export_view(request, pk, *, batches_fn):
    batches = batches_fn(request)
    class_test = get_object_or_404(_scoped_class_tests(batches), pk=pk)
    sessions = get_students_for_class_division(class_test.course, class_test.batch)
    marks_map = {mark.academic_session_id: mark for mark in class_test.marks.all()}
    stats = compute_class_test_stats(class_test, student_sessions=sessions, marks_map=marks_map)

    safe_title = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in class_test.title)[:40] or "class_test"
    file_format = request.GET.get("format", "excel").strip().lower()
    if file_format == "pdf":
        response = HttpResponse(
            build_class_test_pdf(class_test, sessions, marks_map, stats),
            content_type="application/pdf",
        )
        response["Content-Disposition"] = f'attachment; filename="{safe_title}_marks.pdf"'
        return response

    response = HttpResponse(
        build_class_test_excel(class_test, sessions, marks_map, stats),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = f'attachment; filename="{safe_title}_marks.xlsx"'
    return response
