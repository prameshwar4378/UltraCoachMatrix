"""Streamlined workflow views for Report Card Blueprints, Bulk Setup, and Command Center."""

import json
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from institute_admin.models import AcademicYear, Batch, Course, Subject
from permissions import access_denied_response, feature_required, get_teaching_faculty_users, user_has_features
from super_admin.models import UserProfile

from .exports import assessment_results_bulk_pdf_response
from .forms import CopyBatchAllocationsForm, ReportCardAssessmentForm, ReportCardClassBlueprintForm
from .models import (
    ReportCardAssessment,
    ReportCardClassBlueprint,
    ReportCardGradeRule,
    ReportCardTeacherSubjectAllocation,
)
from .permissions import admin_can_manage_assessment
from .selectors import (
    get_admin_academic_year_for_request,
    get_assessment_readiness,
    get_assessment_subjects,
    get_batch_allocation_map,
    get_class_blueprints_for_institute,
    get_completion_summary,
    get_default_blueprint_for_batch,
    get_generated_results,
)
from .services import (
    STRUCTURE_EDIT_STATUSES,
    _upsert_teacher_allocations_for_subject,
    apply_blueprint_to_assessment,
    bulk_generate_results,
    bulk_open_marks_entry,
    bulk_publish_results,
    copy_batch_allocations,
    create_exam_group_assessments,
    ensure_default_grade_rules,
    open_marks_entry,
    save_assessment_as_blueprint,
    save_blueprint,
    sync_assessment_bulk_structure,
)


def _admin_institute(request):
    profile = getattr(request.user, "profile", None)
    return getattr(profile, "institute", None)


def _admin_assessment_queryset(request):
    institute = _admin_institute(request)
    return (
        ReportCardAssessment.objects.filter(institute=institute, is_deleted=False)
        .select_related("institute", "academic_year", "batch", "exam_group", "blueprint", "created_by")
        .prefetch_related("assessment_subjects", "batch__courses")
        .order_by("-created_at")
    )


def _get_admin_assessment(request, assessment_id):
    return get_object_or_404(_admin_assessment_queryset(request), pk=assessment_id)


def _handle_validation_error(request, error):
    messages_list = []
    if hasattr(error, "message_dict"):
        for items in error.message_dict.values():
            messages_list.extend(items)
    elif hasattr(error, "messages"):
        messages_list.extend(error.messages)
    else:
        messages_list.append(str(error))
    for item in messages_list:
        messages.error(request, item)


def _is_popup_request(request):
    return request.GET.get("popup") == "1" or request.POST.get("popup") == "1"


def _popup_close_response(fallback_url):
    return HttpResponse(
        f"""
        <!doctype html>
        <html>
        <head><title>Saved</title></head>
        <body>
            <script>
                if (window.opener && !window.opener.closed) {{
                    window.opener.location.reload();
                    window.close();
                }} else {{
                    window.location.href = "{fallback_url}";
                }}
            </script>
            <p>Saved successfully. You can close this window.</p>
        </body>
        </html>
        """
    )


def _can_admin_close_marks_entry(user, assessment):
    return admin_can_manage_assessment(user, assessment) and assessment.status in {
        ReportCardAssessment.Status.MARKS_ENTRY_OPEN,
        ReportCardAssessment.Status.MARKS_ENTRY_COMPLETED,
        ReportCardAssessment.Status.GENERATED,
    }


def sibling_assessments_queryset(assessment):
    """Return all active division assessments belonging to the same logical exam."""
    base_qs = (
        ReportCardAssessment.objects.filter(
            institute=assessment.institute,
            is_deleted=False,
        )
        .select_related("academic_year", "batch", "exam_group", "blueprint")
        .prefetch_related("assessment_subjects", "batch__courses")
        .order_by("batch__name", "id")
    )
    if assessment.exam_group_id:
        return base_qs.filter(exam_group_id=assessment.exam_group_id)
    return base_qs.filter(
        academic_year=assessment.academic_year,
        title=assessment.title,
        assessment_date=assessment.assessment_date,
        result_date=assessment.result_date,
    )


def sync_subject_inline_teachers(request, assessment, subject):
    """Sync teachers submitted alongside an assessment subject form when the flag is set."""
    if request.POST.get("sync_teachers_flag") != "1":
        return
    teacher_ids = request.POST.getlist("teachers")
    _upsert_teacher_allocations_for_subject(
        institute=assessment.institute,
        academic_year=assessment.academic_year,
        batch=assessment.batch,
        subject=subject,
        teacher_ids=teacher_ids,
        actor=request.user,
        replace=True,
    )


def _institute_teachers_queryset(institute):
    return get_teaching_faculty_users(institute)


def _blueprints_for_assessment(assessment):
    """Return active blueprints sorted with matching Class (Course) blueprints first."""
    all_bps = list(get_class_blueprints_for_institute(assessment.institute, assessment.academic_year))
    course_ids = set(assessment.batch.courses.values_list("id", flat=True))
    return sorted(
        all_bps,
        key=lambda bp: (
            0 if bp.course_id in course_ids else 1,
            0 if bp.is_default_for_class else 1,
            bp.name.casefold(),
        ),
    )


def build_admin_assessment_list_context(request):
    institute = _admin_institute(request)
    assessments = _admin_assessment_queryset(request)
    current_academic_year = get_admin_academic_year_for_request(request)
    batches = (
        institute.batches.filter(is_active=True)
        .select_related("academic_year")
        .prefetch_related("courses")
        .order_by("academic_year__start_date", "name")
        if institute
        else Batch.objects.none()
    )

    filter_batch = (request.GET.get("batch") or "").strip()
    filter_status = (request.GET.get("status") or "").strip()
    search_query = (request.GET.get("q") or "").strip()

    if current_academic_year:
        assessments = assessments.filter(academic_year=current_academic_year)
        batches = batches.filter(academic_year=current_academic_year)

    summary_queryset = assessments
    summary = {
        "total": summary_queryset.count(),
        "draft": summary_queryset.filter(status=ReportCardAssessment.Status.DRAFT).count(),
        "marks_entry_open": summary_queryset.filter(status=ReportCardAssessment.Status.MARKS_ENTRY_OPEN).count(),
        "published": summary_queryset.filter(status=ReportCardAssessment.Status.PUBLISHED).count(),
    }

    if filter_batch:
        assessments = assessments.filter(batch_id=filter_batch)
    if filter_status in dict(ReportCardAssessment.Status.choices):
        assessments = assessments.filter(status=filter_status)
    if search_query:
        assessments = assessments.filter(
            Q(title__icontains=search_query)
            | Q(batch_name_snapshot__icontains=search_query)
            | Q(academic_year_name_snapshot__icontains=search_query)
        )

    grouped_assessments = []
    grouped_by_key = {}
    for assessment in assessments:
        if assessment.exam_group_id:
            group_key = ("exam_group", assessment.exam_group_id)
        else:
            group_key = (
                "legacy",
                assessment.title,
                assessment.academic_year_id,
                assessment.assessment_date,
                assessment.result_date,
                assessment.status,
                assessment.created_at.date(),
            )
        row = grouped_by_key.get(group_key)
        if not row:
            row = {
                "assessment": assessment,
                "assessments": [],
                "batch_names": [],
                "batch_count": 0,
                "subject_count": 0,
                "ready_open_count": 0,
                "open_count": 0,
                "generated_count": 0,
                "published_count": 0,
                "warning_count": 0,
                "completion_sum": 0.0,
            }
            grouped_by_key[group_key] = row
            grouped_assessments.append(row)

        readiness = get_assessment_readiness(assessment)
        row["assessments"].append(assessment)
        batch_name = assessment.batch_name_snapshot or getattr(assessment.batch, "name", "")
        if batch_name and batch_name not in row["batch_names"]:
            row["batch_names"].append(batch_name)
        row["batch_count"] = len(row["batch_names"])
        row["subject_count"] += readiness["subject_count"]
        if readiness["can_open_marks_entry"] and readiness["unallocated_subject_count"] == 0:
            row["ready_open_count"] += 1
        if assessment.status == ReportCardAssessment.Status.MARKS_ENTRY_OPEN:
            row["open_count"] += 1
        if assessment.status == ReportCardAssessment.Status.GENERATED:
            row["generated_count"] += 1
        if assessment.status in {ReportCardAssessment.Status.PUBLISHED, ReportCardAssessment.Status.LOCKED}:
            row["published_count"] += 1
        if readiness["unallocated_subject_count"] > 0 or readiness["subject_count"] == 0:
            row["warning_count"] += 1
        row["completion_sum"] += readiness["completion_pct"]

    for row in grouped_assessments:
        count = len(row["assessments"]) or 1
        row["avg_completion_pct"] = round(row["completion_sum"] / count, 1)

    blueprint_count = get_class_blueprints_for_institute(institute, current_academic_year).count() if institute else 0
    has_grade_rules = (
        ReportCardGradeRule.objects.filter(
            institute=institute,
            academic_year=current_academic_year,
            is_active=True,
        ).exists()
        if institute and current_academic_year
        else False
    )

    return {
        "institute": institute,
        "assessments": assessments,
        "assessment_rows": grouped_assessments,
        "batches": batches,
        "filter_batch": filter_batch,
        "filter_status": filter_status,
        "search_query": search_query,
        "status_choices": ReportCardAssessment.Status.choices,
        "summary": summary,
        "blueprint_count": blueprint_count,
        "has_grade_rules": has_grade_rules,
        "academic_year": current_academic_year,
    }


def handle_admin_assessment_create(request):
    institute = _admin_institute(request)
    academic_year = get_admin_academic_year_for_request(request)
    form = ReportCardAssessmentForm(request.POST or None, institute=institute, academic_year=academic_year)

    batch_blueprints_preview = {}
    if institute:
        for batch in form.fields["batches"].queryset:
            bp = get_default_blueprint_for_batch(batch, institute=institute, academic_year=academic_year)
            if bp:
                batch_blueprints_preview[str(batch.pk)] = {
                    "name": bp.name,
                    "subject_count": bp.subjects.count(),
                }

    if request.method == "POST" and form.is_valid():
        selected_batches = list(form.cleaned_data.get("batches") or [])
        if not selected_batches and form.cleaned_data.get("batch"):
            selected_batches = [form.cleaned_data["batch"]]
        try:
            outcome = create_exam_group_assessments(
                institute=form.effective_institute,
                academic_year=form.cleaned_data["academic_year"],
                batches=selected_batches,
                title=form.cleaned_data["title"],
                assessment_date=form.cleaned_data.get("assessment_date"),
                result_date=form.cleaned_data.get("result_date"),
                notes=form.cleaned_data.get("notes", ""),
                created_by=request.user,
                auto_apply_blueprints=bool(form.cleaned_data.get("auto_apply_blueprints")),
                open_immediately=bool(form.cleaned_data.get("open_immediately")),
                auto_create_grade_rules=bool(form.cleaned_data.get("auto_create_grade_rules")),
            )
            created_list = outcome["assessments"]
            parts = [f"Created report card exam for {len(created_list)} division(s)."]
            if outcome["blueprints_applied"]:
                parts.append(f"Auto-applied Class Blueprints to {outcome['blueprints_applied']} division(s).")
            if outcome["opened_count"]:
                parts.append(f"Marks entry opened for {outcome['opened_count']} division(s).")
            if outcome["default_grades_created"]:
                parts.append("Standard grading scale initialized.")
            messages.success(request, " ".join(parts))

            for skip in outcome["skipped_open"]:
                messages.warning(
                    request,
                    f"{skip['assessment'].batch_name_snapshot}: could not auto-open marks entry ({skip['reason']})",
                )

            target_url = (
                reverse("report_card_admin:assessment_classes", args=[created_list[0].pk])
                if len(created_list) > 1
                else reverse("report_card_admin:assessment_detail", args=[created_list[0].pk])
            )
            if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                return JsonResponse({"ok": True, "redirect": target_url})
            if _is_popup_request(request):
                return _popup_close_response(reverse("report_card_admin:assessment_list"))
            return redirect(target_url)
        except ValidationError as error:
            _handle_validation_error(request, error)

    return render(
        request,
        "report_card/institute_admin/assessment_form.html",
        {
            "form": form,
            "page_title": "Create Report Card Assessment",
            "cancel_url": "report_card_admin:assessment_list",
            "academic_year": academic_year,
            "is_popup": _is_popup_request(request),
            "batch_blueprints_map": batch_blueprints_preview,
            "batch_blueprints_json": json.dumps(batch_blueprints_preview),
            "blueprint_count": len(batch_blueprints_preview),
        },
    )


def build_admin_assessment_classes_context(request, assessment):
    siblings = list(sibling_assessments_queryset(assessment))
    division_rows = []
    ready_open_count = 0
    open_count = 0
    ready_generate_count = 0
    published_count = 0
    missing_teachers_divisions = 0
    total_completion = 0.0

    for item in siblings:
        readiness = get_assessment_readiness(item)
        default_bp = get_default_blueprint_for_batch(item.batch, institute=item.institute, academic_year=item.academic_year)
        if readiness["can_open_marks_entry"] and readiness["unallocated_subject_count"] == 0:
            ready_open_count += 1
        if item.status == ReportCardAssessment.Status.MARKS_ENTRY_OPEN:
            open_count += 1
        if readiness["can_generate_results"]:
            ready_generate_count += 1
        if item.status in {ReportCardAssessment.Status.PUBLISHED, ReportCardAssessment.Status.LOCKED}:
            published_count += 1
        if readiness["unallocated_subject_count"] > 0:
            missing_teachers_divisions += 1
        total_completion += readiness["completion_pct"]
        division_rows.append(
            {
                "assessment": item,
                "readiness": readiness,
                "default_blueprint": default_bp,
                "course_label": item.batch.class_names_label,
            }
        )

    has_grade_rules = ReportCardGradeRule.objects.filter(
        institute=assessment.institute,
        academic_year=assessment.academic_year,
        is_active=True,
    ).exists()

    return {
        "assessment": assessment,
        "class_assessments": siblings,
        "division_rows": division_rows,
        "blueprints": _blueprints_for_assessment(assessment),
        "has_grade_rules": has_grade_rules,
        "group_stats": {
            "total_divisions": len(siblings),
            "ready_open_count": ready_open_count,
            "open_count": open_count,
            "ready_generate_count": ready_generate_count,
            "published_count": published_count,
            "missing_teachers_divisions": missing_teachers_divisions,
            "avg_completion_pct": round(total_completion / len(siblings), 1) if siblings else 0.0,
        },
    }


def build_admin_assessment_detail_context(request, assessment):
    subjects = list(get_assessment_subjects(assessment))
    summary = get_completion_summary(assessment)
    results = get_generated_results(assessment)
    readiness = get_assessment_readiness(assessment)
    alloc_map = get_batch_allocation_map(assessment.institute, assessment.academic_year, assessment.batch)
    subject_rows = [
        {
            "subject": s,
            "teachers": [alloc.teacher.get_full_name() or alloc.teacher.username for alloc in alloc_map.get(s.subject_id, [])],
        }
        for s in subjects
    ]
    return {
        "assessment": assessment,
        "can_reopen_marks_entry": assessment.status in {
            ReportCardAssessment.Status.MARKS_ENTRY_COMPLETED,
            ReportCardAssessment.Status.GENERATED,
            ReportCardAssessment.Status.PUBLISHED,
            ReportCardAssessment.Status.LOCKED,
        },
        "can_close_marks_entry": _can_admin_close_marks_entry(request.user, assessment),
        "subjects": subjects,
        "subject_rows": subject_rows,
        "summary": summary,
        "results": results,
        "readiness": readiness,
        "available_blueprints": _blueprints_for_assessment(assessment),
        "sibling_count": sibling_assessments_queryset(assessment).count(),
        "total_weightage": sum((s.weightage for s in subjects if s.include_in_total), Decimal("0.00")),
    }


def build_admin_assessment_structure_context(request, assessment):
    subjects = list(get_assessment_subjects(assessment))
    alloc_map = get_batch_allocation_map(assessment.institute, assessment.academic_year, assessment.batch)
    unallocated_subjects = [
        subject for subject in subjects if not alloc_map.get(subject.subject_id)
    ]
    can_edit = admin_can_manage_assessment(request.user, assessment) and assessment.status in STRUCTURE_EDIT_STATUSES
    can_open_marks = (
        admin_can_manage_assessment(request.user, assessment)
        and assessment.status == ReportCardAssessment.Status.STRUCTURE_READY
        and bool(subjects)
        and not unallocated_subjects
    )
    admin_warnings = []
    if not subjects:
        admin_warnings.append("Add at least one subject before opening marks entry. Use Bulk Setup or a Class Blueprint to configure faster.")
    if unallocated_subjects:
        names = ", ".join(subject.subject_name_snapshot for subject in unallocated_subjects)
        admin_warnings.append(f"Teacher allocation is missing for: {names}. Assign teachers before opening marks entry.")
    if subjects and assessment.status == ReportCardAssessment.Status.DRAFT:
        admin_warnings.append("Save at least one subject to make the assessment structure ready.")

    subject_rows = [
        {
            "subject": s,
            "teachers": [alloc.teacher.get_full_name() or alloc.teacher.username for alloc in alloc_map.get(s.subject_id, [])],
        }
        for s in subjects
    ]
    summary = {
        "subject_count": len(subjects),
        "total_marks": sum((subject.max_marks for subject in subjects if subject.include_in_total), Decimal("0.00")),
        "total_weightage": sum((subject.weightage for subject in subjects if subject.include_in_total), Decimal("0.00")),
        "included_subject_count": sum(1 for subject in subjects if subject.include_in_total),
        "optional_subject_count": sum(1 for subject in subjects if subject.is_optional),
    }
    return {
        "assessment": assessment,
        "subjects": subjects,
        "subject_rows": subject_rows,
        "can_edit": can_edit,
        "can_open_marks": can_open_marks,
        "can_close_marks_entry": _can_admin_close_marks_entry(request.user, assessment),
        "admin_warnings": admin_warnings,
        "summary": summary,
        "readiness": get_assessment_readiness(assessment),
        "available_blueprints": _blueprints_for_assessment(assessment),
        "default_blueprint": get_default_blueprint_for_batch(
            assessment.batch,
            institute=assessment.institute,
            academic_year=assessment.academic_year,
        ),
        "admin_mode": True,
        "base_template": "institute_admin/base.html",
    }


def _parse_bulk_structure_json(raw_json):
    try:
        rows = json.loads(raw_json or "[]")
    except json.JSONDecodeError as error:
        raise ValidationError("Submitted subject configuration is invalid.") from error
    if not isinstance(rows, list):
        raise ValidationError("Submitted subject configuration is invalid.")
    return rows


def _merge_posted_matrix_rows(initial_rows, raw_json):
    """Restore posted matrix selections and edits after a validation error reload."""
    if not raw_json:
        return initial_rows
    try:
        posted = json.loads(raw_json)
    except json.JSONDecodeError:
        return initial_rows
    if not isinstance(posted, list):
        return initial_rows
    by_subj = {}
    for row in posted:
        if isinstance(row, dict) and row.get("subject_id") is not None:
            by_subj[str(row["subject_id"])] = row
    if not by_subj:
        return initial_rows
    merged = []
    for base in initial_rows:
        p_row = by_subj.get(str(base["subject_id"]))
        if p_row:
            updated = dict(base)
            updated["selected"] = True
            updated["passing_marks"] = str(p_row.get("passing_marks", updated.get("passing_marks", "33")))
            updated["weightage"] = str(p_row.get("weightage", updated.get("weightage", "100")))
            updated["is_optional"] = bool(p_row.get("is_optional", False))
            updated["include_in_total"] = bool(p_row.get("include_in_total", True))
            if "default_teacher_id" in p_row:
                updated["default_teacher_id"] = p_row.get("default_teacher_id") or ""
            if "teacher_ids" in p_row:
                updated["teacher_ids"] = p_row.get("teacher_ids") or []
            if isinstance(p_row.get("components"), list) and p_row["components"]:
                updated["components"] = p_row["components"]
            merged.append(updated)
        else:
            un = dict(base)
            un["selected"] = False
            merged.append(un)
    return merged


@feature_required("exams.report_card_setup", "exams.setup")
def admin_assessment_bulk_setup(request, assessment_id):
    """Unified one-screen matrix editor for subjects, marks columns, custom weightage, and teachers."""
    assessment = _get_admin_assessment(request, assessment_id)
    if not admin_can_manage_assessment(request.user, assessment):
        messages.error(request, "You cannot change this assessment structure.")
        return redirect("report_card_admin:assessment_detail", assessment_id=assessment.pk)

    can_edit = assessment.status in STRUCTURE_EDIT_STATUSES
    all_subjects = list(
        Subject.objects.filter(
            institute=assessment.institute,
            academic_year=assessment.academic_year,
            is_active=True,
        ).order_by("name")
    )
    teachers = [
        {"id": user.pk, "name": user.get_full_name() or user.username}
        for user in _institute_teachers_queryset(assessment.institute)
    ]
    alloc_map = get_batch_allocation_map(assessment.institute, assessment.academic_year, assessment.batch)
    existing_subjects = {s.subject_id: s for s in get_assessment_subjects(assessment)}
    sibling_editable = [
        item
        for item in sibling_assessments_queryset(assessment)
        if item.pk != assessment.pk and item.status in STRUCTURE_EDIT_STATUSES
    ]

    if request.method == "POST":
        if not can_edit:
            messages.error(request, "Close marks entry first before editing structure.")
            return redirect("report_card_admin:assessment_structure", assessment_id=assessment.pk)

        raw_json = request.POST.get("bulk_rows_json")
        intent = (request.POST.get("submit_intent") or "save").strip()
        replicate_ids = [
            int(pk)
            for pk in request.POST.getlist("replicate_to")
            if pk.isdigit()
        ]
        replicate_targets = [s for s in sibling_editable if s.pk in replicate_ids]

        try:
            subject_rows = _parse_bulk_structure_json(raw_json)
            outcome = sync_assessment_bulk_structure(
                assessment,
                subject_rows,
                actor=request.user,
                sync_allocations=True,
                replicate_to_assessments=replicate_targets,
            )
            assessment.refresh_from_db()
            msg = f"Saved {len(outcome['subjects'])} subject(s), weightages, and teacher allocations."
            if outcome["replicated_ids"]:
                msg += f" Also applied to {len(outcome['replicated_ids'])} sibling division(s)."
            messages.success(request, msg)

            if intent == "save_and_open":
                readiness = get_assessment_readiness(assessment)
                if readiness["unallocated_subject_count"] > 0:
                    missing = ", ".join(item["subject_name"] for item in readiness["unallocated_subjects"])
                    messages.warning(
                        request,
                        f"Structure saved! Assign teacher(s) for {missing} before opening marks entry.",
                    )
                    return redirect("report_card_admin:assessment_bulk_setup", assessment_id=assessment.pk)
                open_marks_entry(assessment, actor=request.user)
                messages.success(request, "Marks entry is now OPEN for assigned teachers (Web & Android)!")
                return redirect("report_card_admin:assessment_detail", assessment_id=assessment.pk)

            return redirect("report_card_admin:assessment_structure", assessment_id=assessment.pk)
        except (ValidationError, ValueError, InvalidOperation) as error:
            if isinstance(error, ValidationError):
                _handle_validation_error(request, error)
            else:
                messages.error(request, str(error))

    initial_rows = []
    ordered_subjects = list(existing_subjects.values())
    used_ids = set(existing_subjects.keys())
    for item in sorted(ordered_subjects, key=lambda obj: (obj.display_order, obj.id)):
        comps = [
            {
                "id": comp.pk,
                "name": comp.name_snapshot or comp.name,
                "max_marks": str(comp.max_marks),
                "display_order": comp.display_order,
                "include_in_total": comp.include_in_total,
            }
            for comp in item.components.all().order_by("display_order", "id")
        ]
        if not comps:
            comps = [
                {
                    "id": None,
                    "name": "Theory Exam",
                    "max_marks": str(item.max_marks),
                    "display_order": 1,
                    "include_in_total": True,
                }
            ]
        initial_rows.append(
            {
                "selected": True,
                "subject_id": item.subject_id,
                "subject_name": item.subject_name_snapshot or item.subject.name,
                "passing_marks": str(item.passing_marks),
                "weightage": str(item.weightage),
                "is_optional": item.is_optional,
                "include_in_total": item.include_in_total,
                "teacher_ids": [alloc.teacher_id for alloc in alloc_map.get(item.subject_id, [])],
                "components": comps,
            }
        )
    for subj in all_subjects:
        if subj.pk in used_ids:
            continue
        initial_rows.append(
            {
                "selected": False,
                "subject_id": subj.pk,
                "subject_name": subj.name,
                "passing_marks": "33",
                "weightage": "100",
                "is_optional": False,
                "include_in_total": True,
                "teacher_ids": [alloc.teacher_id for alloc in alloc_map.get(subj.pk, [])],
                "components": [
                    {
                        "id": None,
                        "name": "Theory Exam",
                        "max_marks": "100",
                        "display_order": 1,
                        "include_in_total": True,
                    }
                ],
            }
        )

    if request.method == "POST":
        initial_rows = _merge_posted_matrix_rows(initial_rows, request.POST.get("bulk_rows_json"))

    return render(
        request,
        "report_card/institute_admin/assessment_bulk_setup.html",
        {
            "assessment": assessment,
            "can_edit": can_edit,
            "matrix_readonly": not can_edit,
            "all_subjects": all_subjects,
            "teachers_list": teachers,
            "initial_rows": initial_rows,
            "teachers_json": json.dumps(teachers),
            "initial_rows_json": json.dumps(initial_rows),
            "academic_year": assessment.academic_year,
            "quick_add_url": reverse("report_card_admin:quick_add_subject"),
            "available_blueprints": _blueprints_for_assessment(assessment),
            "sibling_editable": sibling_editable,
            "readiness": get_assessment_readiness(assessment),
        },
    )


@feature_required("exams.report_card_setup", "exams.setup")
@require_POST
def admin_assessment_apply_blueprint(request, assessment_id):
    assessment = _get_admin_assessment(request, assessment_id)
    if not admin_can_manage_assessment(request.user, assessment):
        messages.error(request, "You cannot modify this assessment.")
        return redirect("report_card_admin:assessment_detail", assessment_id=assessment.pk)

    blueprint_id = request.POST.get("blueprint_id")
    replace_existing = request.POST.get("replace_existing") == "1"
    sync_teachers = request.POST.get("sync_default_teachers", "1") == "1"
    scope = (request.POST.get("scope") or "single").strip()
    next_url = request.POST.get("next") or reverse(
        "report_card_admin:assessment_structure",
        args=[assessment.pk],
    )

    if scope == "auto_group":
        siblings = list(sibling_assessments_queryset(assessment))
        applied_count = 0
        skipped = []
        for item in siblings:
            if item.status not in STRUCTURE_EDIT_STATUSES:
                skipped.append(f"{item.batch_name_snapshot}: marks entry already opened")
                continue
            bp = get_default_blueprint_for_batch(item.batch, institute=item.institute, academic_year=item.academic_year)
            if not bp:
                skipped.append(f"{item.batch_name_snapshot}: no default Class Blueprint set")
                continue
            try:
                apply_blueprint_to_assessment(
                    item,
                    bp,
                    actor=request.user,
                    replace_existing=replace_existing,
                    sync_default_teachers=sync_teachers,
                )
                applied_count += 1
            except ValidationError as error:
                skipped.append(f"{item.batch_name_snapshot}: {'; '.join(error.messages)}")
        if applied_count:
            messages.success(request, f"Applied matching Class Blueprints to {applied_count} division(s).")
        for msg_text in skipped[:5]:
            messages.warning(request, msg_text)
        return redirect(next_url)

    blueprint = get_object_or_404(
        ReportCardClassBlueprint,
        pk=blueprint_id,
        institute=assessment.institute,
        academic_year=assessment.academic_year,
    )
    try:
        apply_blueprint_to_assessment(
            assessment,
            blueprint,
            actor=request.user,
            replace_existing=replace_existing,
            sync_default_teachers=sync_teachers,
        )
        messages.success(request, f"Applied Class Blueprint '{blueprint.name}' to {assessment.batch_name_snapshot}.")
    except ValidationError as error:
        _handle_validation_error(request, error)
    return redirect(next_url)


@feature_required("exams.report_card_setup", "exams.setup")
@require_POST
def admin_assessment_save_blueprint(request, assessment_id):
    assessment = _get_admin_assessment(request, assessment_id)
    if not admin_can_manage_assessment(request.user, assessment):
        messages.error(request, "You cannot save a blueprint from this assessment.")
        return redirect("report_card_admin:assessment_detail", assessment_id=assessment.pk)

    name = (request.POST.get("blueprint_name") or "").strip()
    course_id = request.POST.get("course_id") or ""
    course = (
        Course.objects.filter(
            pk=course_id,
            institute=assessment.institute,
            academic_year=assessment.academic_year,
        ).first()
        if course_id.isdigit()
        else None
    )
    is_default = request.POST.get("is_default_for_class") == "1"
    next_url = request.POST.get("next") or reverse(
        "report_card_admin:assessment_structure",
        args=[assessment.pk],
    )
    try:
        bp = save_assessment_as_blueprint(
            assessment,
            name=name,
            course=course,
            is_default_for_class=is_default,
            actor=request.user,
        )
        messages.success(request, f"Saved reusable Class Blueprint '{bp.name}'.")
    except ValidationError as error:
        _handle_validation_error(request, error)
    return redirect(next_url)


@feature_required("exams.report_card_setup", "exams.report_card_publish", "exams.setup", "exams.publish")
@require_POST
def admin_assessment_group_action(request, assessment_id):
    assessment = _get_admin_assessment(request, assessment_id)
    action = (request.POST.get("action") or "").strip()
    if action in {"generate_all", "publish_all"} and not user_has_features(request.user, ("exams.report_card_publish", "exams.publish")):
        return access_denied_response(request, ("exams.report_card_publish", "exams.publish"))
    if action in {"apply_default_grades", "open_single", "open_all"} and not user_has_features(request.user, ("exams.report_card_setup", "exams.setup")):
        return access_denied_response(request, ("exams.report_card_setup", "exams.setup"))
    siblings = [item for item in sibling_assessments_queryset(assessment) if admin_can_manage_assessment(request.user, item)]
    next_url = request.POST.get("next") or reverse("report_card_admin:assessment_classes", args=[assessment.pk])

    if action == "apply_default_grades":
        _, created_count = ensure_default_grade_rules(assessment.institute, assessment.academic_year, actor=request.user)
        if created_count:
            messages.success(request, f"Created {created_count} standard grade rules for {assessment.academic_year}.")
        else:
            messages.info(request, "Grade rules already exist for this academic year.")
        return redirect(next_url)

    if action == "open_single":
        target_id = request.POST.get("target_assessment_id")
        target = next((item for item in siblings if str(item.pk) == str(target_id)), None)
        if not target:
            messages.error(request, "Division assessment not found.")
            return redirect(next_url)
        readiness = get_assessment_readiness(target)
        if readiness["unallocated_subject_count"] > 0:
            names = ", ".join(s["subject_name"] for s in readiness["unallocated_subjects"])
            messages.warning(request, f"{target.batch_name_snapshot}: assign teacher(s) for {names} first.")
            return redirect("report_card_admin:assessment_bulk_setup", assessment_id=target.pk)
        try:
            open_marks_entry(target, actor=request.user)
            messages.success(request, f"Marks entry opened for {target.batch_name_snapshot}.")
        except ValidationError as error:
            _handle_validation_error(request, error)
        return redirect(next_url)

    if action == "open_all":
        ready_items = []
        skipped_msgs = []
        for item in siblings:
            readiness = get_assessment_readiness(item)
            if not readiness["can_open_marks_entry"]:
                continue
            if readiness["unallocated_subject_count"] > 0:
                names = ", ".join(s["subject_name"] for s in readiness["unallocated_subjects"])
                skipped_msgs.append(f"{item.batch_name_snapshot}: assign teacher(s) for {names}.")
                continue
            ready_items.append(item)
        opened, skipped = bulk_open_marks_entry(ready_items, actor=request.user)
        if opened:
            messages.success(request, f"Marks entry opened for {len(opened)} division(s).")
        for s in skipped:
            skipped_msgs.append(f"{s['assessment'].batch_name_snapshot}: {s['reason']}")
        for msg_text in skipped_msgs[:6]:
            messages.warning(request, msg_text)
        if not opened and not skipped_msgs:
            messages.info(request, "No divisions were waiting to open marks entry.")
        return redirect(next_url)

    if action == "generate_all":
        require_complete = request.POST.get("allow_incomplete") != "1"
        eligible = [item for item in siblings if get_assessment_readiness(item)["can_generate_results"]]
        generated, skipped = bulk_generate_results(eligible, actor=request.user, require_complete=require_complete)
        if generated:
            messages.success(request, f"Generated report card results for {len(generated)} division(s).")
        for s in skipped[:6]:
            messages.warning(request, f"{s['assessment'].batch_name_snapshot}: {s['reason']}")
        if not generated and not skipped:
            messages.info(request, "No divisions are ready for result generation yet.")
        return redirect(next_url)

    if action == "publish_all":
        eligible = [item for item in siblings if get_assessment_readiness(item)["can_publish_results"]]
        published, skipped = bulk_publish_results(eligible, actor=request.user)
        if published:
            messages.success(request, f"Published report cards for {len(published)} division(s).")
        for s in skipped[:6]:
            messages.warning(request, f"{s['assessment'].batch_name_snapshot}: {s['reason']}")
        if not published and not skipped:
            messages.info(request, "Generate results first before publishing.")
        return redirect(next_url)

    messages.error(request, "Unknown group action.")
    return redirect(next_url)


@feature_required("exams.report_card_publish", "exams.publish")
def admin_results_bulk_pdf_download(request, assessment_id):
    assessment = _get_admin_assessment(request, assessment_id)
    results = list(get_generated_results(assessment).order_by("rank", "student_name_snapshot"))
    if not results:
        messages.warning(request, "Generate results first before downloading division PDFs.")
        return redirect("report_card_admin:results_preview", assessment_id=assessment.pk)
    download = request.GET.get("preview") != "1"
    return assessment_results_bulk_pdf_response(assessment, results, download=download)


@feature_required("exams.report_card_setup", "exams.setup")
def admin_blueprint_list(request):
    institute = _admin_institute(request)
    academic_year = get_admin_academic_year_for_request(request)
    blueprints = list(get_class_blueprints_for_institute(institute, academic_year, active_only=False))
    rows = []
    for bp in blueprints:
        subjects = list(bp.subjects.all())
        rows.append(
            {
                "blueprint": bp,
                "subject_count": len(subjects),
                "total_max_marks": sum((s.max_marks for s in subjects if s.include_in_total), Decimal("0.00")),
                "total_weightage": sum((s.weightage for s in subjects if s.include_in_total), Decimal("0.00")),
                "subjects": subjects,
            }
        )
    courses = (
        Course.objects.filter(institute=institute, academic_year=academic_year, is_active=True).order_by("name")
        if institute and academic_year
        else Course.objects.none()
    )

    return render(
        request,
        "report_card/institute_admin/blueprint_list.html",
        {
            "rows": rows,
            "academic_year": academic_year,
            "courses": courses,
        },
    )


def _render_blueprint_form(request, form, *, blueprint=None, page_title="Create Class Subject Blueprint"):
    institute = _admin_institute(request)
    academic_year = getattr(blueprint, "academic_year", None) or get_admin_academic_year_for_request(request)
    all_subjects = list(
        Subject.objects.filter(
            institute=institute,
            academic_year=academic_year,
            is_active=True,
        ).order_by("name")
    ) if (institute and academic_year) else []
    teachers = [
        {"id": user.pk, "name": user.get_full_name() or user.username}
        for user in _institute_teachers_queryset(institute)
    ]

    existing_map = {}
    if blueprint:
        for item in blueprint.subjects.select_related("subject", "default_teacher").prefetch_related("components"):
            existing_map[item.subject_id] = item

    initial_rows = []
    used_ids = set()
    if blueprint:
        for item in sorted(existing_map.values(), key=lambda x: (x.display_order, x.id)):
            used_ids.add(item.subject_id)
            comps = [
                {
                    "name": comp.name,
                    "max_marks": str(comp.max_marks),
                    "display_order": comp.display_order,
                    "include_in_total": comp.include_in_total,
                }
                for comp in item.components.all().order_by("display_order", "id")
            ] or [{"name": "Theory Exam", "max_marks": str(item.max_marks), "display_order": 1, "include_in_total": True}]
            initial_rows.append(
                {
                    "selected": True,
                    "subject_id": item.subject_id,
                    "subject_name": item.subject.name,
                    "default_teacher_id": item.default_teacher_id or "",
                    "passing_marks": str(item.passing_marks),
                    "weightage": str(item.weightage),
                    "is_optional": item.is_optional,
                    "include_in_total": item.include_in_total,
                    "components": comps,
                }
            )
    for subj in all_subjects:
        if subj.pk in used_ids:
            continue
        initial_rows.append(
            {
                "selected": False,
                "subject_id": subj.pk,
                "subject_name": subj.name,
                "default_teacher_id": "",
                "passing_marks": "33",
                "weightage": "100",
                "is_optional": False,
                "include_in_total": True,
                "components": [
                    {
                        "name": "Theory Exam",
                        "max_marks": "100",
                        "display_order": 1,
                        "include_in_total": True,
                    }
                ],
            }
        )

    if request.method == "POST":
        initial_rows = _merge_posted_matrix_rows(initial_rows, request.POST.get("subjects_json"))

    return render(
        request,
        "report_card/institute_admin/blueprint_form.html",
        {
            "form": form,
            "blueprint": blueprint,
            "page_title": page_title,
            "academic_year": academic_year,
            "all_subjects": all_subjects,
            "teachers_list": teachers,
            "initial_rows": initial_rows,
            "teachers_json": json.dumps(teachers),
            "initial_rows_json": json.dumps(initial_rows),
            "quick_add_url": reverse("report_card_admin:quick_add_subject"),
        },
    )


@feature_required("exams.report_card_setup", "exams.setup")
def admin_blueprint_create(request):
    institute = _admin_institute(request)
    academic_year = get_admin_academic_year_for_request(request)
    form = ReportCardClassBlueprintForm(request.POST or None, institute=institute, academic_year=academic_year)
    if request.method == "POST" and form.is_valid():
        try:
            subject_rows = _parse_bulk_structure_json(request.POST.get("subjects_json"))
            blueprint = save_blueprint(
                institute=institute,
                academic_year=form.cleaned_data["academic_year"],
                course=form.cleaned_data.get("course"),
                name=form.cleaned_data.get("name"),
                description=form.cleaned_data.get("description"),
                is_default_for_class=bool(form.cleaned_data.get("is_default_for_class")),
                is_active=bool(form.cleaned_data.get("is_active")),
                actor=request.user,
                subject_rows=subject_rows,
            )
            messages.success(request, f"Class Blueprint '{blueprint.name}' saved.")
            return redirect("report_card_admin:blueprint_list")
        except (ValidationError, ValueError, InvalidOperation) as error:
            if isinstance(error, ValidationError):
                _handle_validation_error(request, error)
            else:
                messages.error(request, str(error))
    return _render_blueprint_form(request, form, page_title="Create Class Subject Blueprint")


@feature_required("exams.report_card_setup", "exams.setup")
def admin_blueprint_update(request, blueprint_id):
    institute = _admin_institute(request)
    blueprint = get_object_or_404(ReportCardClassBlueprint, pk=blueprint_id, institute=institute)
    form = ReportCardClassBlueprintForm(
        request.POST or None,
        instance=blueprint,
        institute=institute,
        academic_year=blueprint.academic_year,
    )
    if request.method == "POST" and form.is_valid():
        try:
            subject_rows = _parse_bulk_structure_json(request.POST.get("subjects_json"))
            save_blueprint(
                institute=institute,
                academic_year=form.cleaned_data["academic_year"],
                course=form.cleaned_data.get("course"),
                name=form.cleaned_data.get("name"),
                description=form.cleaned_data.get("description"),
                is_default_for_class=bool(form.cleaned_data.get("is_default_for_class")),
                is_active=bool(form.cleaned_data.get("is_active")),
                actor=request.user,
                blueprint=blueprint,
                subject_rows=subject_rows,
            )
            messages.success(request, f"Class Blueprint '{blueprint.name}' updated.")
            return redirect("report_card_admin:blueprint_list")
        except (ValidationError, ValueError, InvalidOperation) as error:
            if isinstance(error, ValidationError):
                _handle_validation_error(request, error)
            else:
                messages.error(request, str(error))
    return _render_blueprint_form(
        request,
        form,
        blueprint=blueprint,
        page_title=f"Edit Blueprint: {blueprint.name}",
    )


@feature_required("exams.report_card_setup", "exams.setup")
@require_POST
def admin_blueprint_delete(request, blueprint_id):
    institute = _admin_institute(request)
    blueprint = get_object_or_404(ReportCardClassBlueprint, pk=blueprint_id, institute=institute)
    name = blueprint.name
    blueprint.delete()
    messages.success(request, f"Class Blueprint '{name}' removed.")
    return redirect("report_card_admin:blueprint_list")


@feature_required("exams.report_card_setup", "exams.setup")
@require_POST
def admin_quick_add_subject(request):
    """Create or reactivate an active-session Subject inline from Blueprint Builder or Bulk Setup."""
    institute = _admin_institute(request)
    if not institute:
        return JsonResponse({"ok": False, "error": "Institute profile not found."}, status=400)

    year_id = (request.POST.get("academic_year_id") or "").strip()
    academic_year = None
    if year_id.isdigit():
        academic_year = AcademicYear.objects.filter(pk=int(year_id), institute=institute).first()
    if academic_year is None:
        academic_year = get_admin_academic_year_for_request(request)
    if not academic_year:
        return JsonResponse({"ok": False, "error": "No academic session selected."}, status=400)

    raw_name = (request.POST.get("name") or "").strip()
    if not raw_name:
        return JsonResponse({"ok": False, "error": "Enter a subject name first."}, status=400)

    existing = Subject.objects.filter(
        institute=institute,
        academic_year=academic_year,
        name__iexact=raw_name,
    ).first()
    if existing:
        created = False
        if not existing.is_active:
            existing.is_active = True
            existing.save(update_fields=["is_active"])
        subject = existing
    else:
        subject = Subject.objects.create(
            institute=institute,
            academic_year=academic_year,
            name=raw_name,
            is_active=True,
        )
        created = True

    return JsonResponse(
        {
            "ok": True,
            "created": created,
            "subject": {
                "id": subject.pk,
                "name": subject.name,
            },
        }
    )


@feature_required("exams.report_card_setup", "exams.setup")
def allocation_copy(request):
    """Copy teacher-subject allocations cleanly from one division to sibling division(s)."""
    institute = _admin_institute(request)
    academic_year = get_admin_academic_year_for_request(request)
    form = CopyBatchAllocationsForm(request.POST or None, institute=institute, academic_year=academic_year)

    allocation_counts = {}
    division_summaries = []
    if institute and academic_year:
        active_allocs = (
            ReportCardTeacherSubjectAllocation.objects.filter(
                institute=institute,
                academic_year=academic_year,
                is_active=True,
                teacher__is_active=True,
            )
            .select_related("batch", "subject", "teacher")
            .order_by("batch__name", "subject__name")
        )
        by_batch = {}
        for alloc in active_allocs:
            by_batch.setdefault(alloc.batch_id, []).append(alloc)
        allocation_counts = {bid: len(items) for bid, items in by_batch.items()}
        form.fields["source_batch"].label_from_instance = lambda b: f"{b.label_with_class} ({allocation_counts.get(b.pk, 0)} mapped)"
        form.fields["target_batches"].label_from_instance = lambda b: f"{b.label_with_class} ({allocation_counts.get(b.pk, 0)} mapped)"
        for batch_obj in form.fields["source_batch"].queryset:
            mapped = by_batch.get(batch_obj.pk, [])
            if mapped:
                division_summaries.append(
                    {
                        "batch": batch_obj,
                        "count": len(mapped),
                        "subjects": [f"{m.subject.name}: {m.teacher.get_full_name() or m.teacher.username}" for m in mapped[:6]],
                    }
                )

    if request.method == "POST" and form.is_valid():
        try:
            copied_count = copy_batch_allocations(
                source_batch=form.cleaned_data["source_batch"],
                target_batches=form.cleaned_data["target_batches"],
                institute=institute,
                academic_year=academic_year,
                actor=request.user,
                replace_target=bool(form.cleaned_data.get("replace_target")),
            )
            messages.success(
                request,
                f"Copied teacher subject allocations ({copied_count} new mapping(s) added).",
            )
            return redirect("report_card_admin:allocation_list")
        except ValidationError as error:
            _handle_validation_error(request, error)

    return render(
        request,
        "report_card/institute_admin/allocation_copy.html",
        {
            "form": form,
            "academic_year": academic_year,
            "division_summaries": division_summaries,
        },
    )
