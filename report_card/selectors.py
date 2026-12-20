"""Read/query helpers for the Report Card Generator app."""

from django.contrib.auth.models import User
from django.db.models import Case, IntegerField, Prefetch, Q, Value, When
from django.utils import timezone

from institute_admin.models import AcademicYear, Batch, Subject
from student_parent.models import StudentAcademicSession, StudentEnrollment

from .models import (
    ReportCardAssessment,
    ReportCardAssessmentSubject,
    ReportCardAssessmentSubjectComponent,
    ReportCardClassBlueprint,
    ReportCardComponentMarkEntry,
    ReportCardExamGroup,
    ReportCardGradeRule,
    ReportCardMarkEntry,
    ReportCardStudentResult,
    ReportCardTeacherSubjectAllocation,
)


def get_teacher_institute(user):
    cached = getattr(user, "_report_card_teacher_institute", _MISSING_INST)
    if cached is not _MISSING_INST:
        return cached
    teacher_profile = getattr(user, "teacher_profile", None)
    if teacher_profile and teacher_profile.institute_id:
        result = teacher_profile.institute
    else:
        assigned_batch = (
            Batch.objects.filter(teachers=user, is_active=True)
            .select_related("institute")
            .order_by("pk")
            .first()
        )
        if assigned_batch:
            result = assigned_batch.institute
        else:
            profile = getattr(user, "profile", None)
            result = profile.institute if (profile and profile.institute_id) else None
    try:
        user._report_card_teacher_institute = result
    except AttributeError:
        pass
    return result


def get_active_academic_year_for_institute(institute):
    if not institute:
        return None

    today = timezone.localdate()
    current_active_year = (
        institute.academic_years.filter(
            is_active=True,
            start_date__lte=today,
            end_date__gte=today,
        )
        .order_by("-start_date", "-pk")
        .first()
    )
    if current_active_year:
        return current_active_year

    return institute.academic_years.filter(is_active=True).order_by("-start_date", "-pk").first()


def get_selected_academic_year(request):
    institute = get_teacher_institute(request.user)
    academic_year = get_active_academic_year_for_institute(institute)
    if academic_year:
        request._report_card_active_academic_year = academic_year
    return academic_year


_MISSING_INST = object()


def get_active_academic_year_for_request(request, institute=None):
    institute = institute or get_teacher_institute(request.user)
    cached = getattr(request, "_report_card_active_academic_year", None)
    if cached and (not institute or cached.institute_id == institute.pk):
        return cached
    academic_year = get_active_academic_year_for_institute(institute)
    if academic_year:
        request._report_card_active_academic_year = academic_year
    return academic_year


def get_admin_academic_year_for_request(request, institute=None):
    """Resolve the session switcher academic year for institute admin views (supports inactive session switch)."""
    institute = institute or get_teacher_institute(request.user)
    if not institute:
        return None
    cached_year = getattr(request, "_selected_academic_year", None)
    if cached_year and cached_year.institute_id == institute.pk:
        return cached_year
    session_year_id = request.session.get("academic_year_id")
    if session_year_id:
        selected = AcademicYear.objects.filter(pk=session_year_id, institute=institute).first()
        if selected:
            return selected
    return get_active_academic_year_for_institute(institute)


def get_teacher_assigned_batches(user, academic_year=None):
    institute = get_teacher_institute(user)
    if not institute:
        return Batch.objects.none()

    batches = (
        Batch.objects.filter(institute=institute, teachers=user, is_active=True)
        .select_related("institute", "academic_year")
        .prefetch_related("courses")
    )
    if academic_year:
        batches = batches.filter(academic_year=academic_year)
    return batches.order_by("academic_year__start_date", "name")


def get_available_subjects(institute, academic_year=None):
    if not institute:
        return Subject.objects.none()

    subjects = Subject.objects.filter(institute=institute, is_active=True).select_related("academic_year")
    if academic_year:
        subjects = subjects.filter(academic_year=academic_year)
    return subjects.order_by("academic_year__start_date", "name")


def get_teacher_report_card_allocations(user, academic_year=None):
    institute = get_teacher_institute(user)
    if not user or not institute:
        return ReportCardTeacherSubjectAllocation.objects.none()

    allocations = (
        ReportCardTeacherSubjectAllocation.objects.filter(
            institute=institute,
            teacher=user,
            is_active=True,
        )
        .select_related("institute", "academic_year", "batch", "subject", "teacher")
    )
    if academic_year:
        allocations = allocations.filter(academic_year=academic_year)
    return allocations.order_by("academic_year__start_date", "batch__name", "subject__name")


def teacher_has_subject_allocation(user, assessment_subject):
    if not user or not assessment_subject:
        return False
    assessment = assessment_subject.assessment
    return get_teacher_report_card_allocations(user, academic_year=assessment.academic_year).filter(
        institute=assessment.institute,
        batch=assessment.batch,
        subject=assessment_subject.subject,
    ).exists()


def get_teacher_allocated_batches(user, academic_year=None):
    allocations = get_teacher_report_card_allocations(user, academic_year=academic_year)
    return (
        Batch.objects.filter(report_card_teacher_subject_allocations__in=allocations, is_active=True)
        .select_related("institute", "academic_year")
        .distinct()
        .order_by("academic_year__start_date", "name")
    )


def get_teacher_allocated_subjects(user, batch=None, academic_year=None):
    allocations = get_teacher_report_card_allocations(user, academic_year=academic_year)
    if batch:
        allocations = allocations.filter(batch=batch)
    return (
        Subject.objects.filter(report_card_teacher_subject_allocations__in=allocations, is_active=True)
        .select_related("institute", "academic_year")
        .distinct()
        .order_by("academic_year__start_date", "name")
    )


def get_teacher_accessible_assessment_subjects(user, assessment):
    if not user or not assessment:
        return ReportCardAssessmentSubject.objects.none()
    if assessment.is_deleted:
        return ReportCardAssessmentSubject.objects.none()
    allocations = get_teacher_report_card_allocations(user, academic_year=assessment.academic_year).filter(
        institute=assessment.institute,
        batch=assessment.batch,
    )
    return (
        ReportCardAssessmentSubject.objects.filter(
            assessment=assessment,
            subject__in=allocations.values("subject"),
        )
        .select_related("assessment", "subject")
        .prefetch_related("components")
        .order_by("display_order", "subject_name_snapshot", "id")
    )


def get_teacher_accessible_assessments(user, academic_year=None):
    allocations = get_teacher_report_card_allocations(user, academic_year=academic_year)
    if not allocations.exists():
        return ReportCardAssessment.objects.none()

    allocation_scope = Q()
    for institute_id, academic_year_id, batch_id, subject_id in allocations.values_list(
        "institute_id",
        "academic_year_id",
        "batch_id",
        "subject_id",
    ).distinct():
        allocation_scope |= Q(
            institute_id=institute_id,
            academic_year_id=academic_year_id,
            batch_id=batch_id,
            assessment_subjects__subject_id=subject_id,
        )
    if not allocation_scope:
        return ReportCardAssessment.objects.none()

    assessments = (
        ReportCardAssessment.objects.filter(allocation_scope, is_deleted=False)
        .select_related("institute", "academic_year", "batch", "created_by")
        .prefetch_related(
            Prefetch(
                "assessment_subjects",
                queryset=ReportCardAssessmentSubject.objects.select_related("subject").order_by(
                    "display_order",
                    "subject_name_snapshot",
                    "id",
                ).prefetch_related("components"),
            )
        )
        .distinct()
    )
    if academic_year:
        assessments = assessments.filter(academic_year=academic_year)
    return assessments.order_by("-created_at", "title")


def get_assessments_for_teacher(user, academic_year=None):
    institute = get_teacher_institute(user)
    if not institute:
        return ReportCardAssessment.objects.none()

    assigned_batches = get_teacher_assigned_batches(user, academic_year=academic_year)
    assessments = (
        ReportCardAssessment.objects.filter(institute=institute, batch__in=assigned_batches, is_deleted=False)
        .select_related("institute", "academic_year", "batch", "created_by")
        .prefetch_related(
            Prefetch(
                "assessment_subjects",
                queryset=ReportCardAssessmentSubject.objects.select_related("subject").order_by(
                    "display_order",
                    "subject_name_snapshot",
                    "id",
                ).prefetch_related("components"),
            )
        )
    )
    if academic_year:
        assessments = assessments.filter(academic_year=academic_year)
    return assessments.order_by("-created_at", "title")


def get_assessment_subjects(assessment):
    if not assessment:
        return ReportCardAssessmentSubject.objects.none()
    return (
        ReportCardAssessmentSubject.objects.filter(assessment=assessment)
        .select_related("assessment", "subject")
        .prefetch_related("components")
        .order_by("display_order", "subject_name_snapshot", "id")
    )


def get_assessment_subject_components(assessment_subject):
    if not assessment_subject:
        return ReportCardAssessmentSubjectComponent.objects.none()
    return ReportCardAssessmentSubjectComponent.objects.filter(assessment_subject=assessment_subject).order_by(
        "display_order",
        "name_snapshot",
        "id",
    )


def get_active_student_sessions_for_assessment(assessment):
    if not assessment:
        return StudentAcademicSession.objects.none()

    return (
        StudentAcademicSession.objects.filter(
            institute=assessment.institute,
            academic_year=assessment.academic_year,
            enrollments__batch=assessment.batch,
            enrollments__status=StudentEnrollment.Status.ACTIVE,
            status=StudentAcademicSession.Status.ACTIVE,
            student__is_active=True,
        )
        .select_related("student", "student__user", "academic_year", "institute")
        .distinct()
        .annotate(
            roll_missing=Case(
                When(student__roll_number="", then=Value(1)),
                default=Value(0),
                output_field=IntegerField(),
            )
        )
        .order_by(
            "roll_missing",
            "student__roll_number",
            "admission_number",
            "student__user__first_name",
            "student__user__username",
        )
    )


def get_marks_grid(assessment_subject):
    if not assessment_subject:
        return []

    sessions = list(get_active_student_sessions_for_assessment(assessment_subject.assessment))
    components = list(get_assessment_subject_components(assessment_subject))
    mark_entries = {
        entry.academic_session_id: entry
        for entry in ReportCardMarkEntry.objects.filter(
            assessment_subject=assessment_subject,
            academic_session__in=sessions,
        ).select_related("student", "student__user", "academic_session", "entered_by", "updated_by")
    }
    component_entries = {}
    if components:
        component_ids = [component.pk for component in components]
        for entry in ReportCardComponentMarkEntry.objects.filter(
            component_id__in=component_ids,
            academic_session__in=sessions,
        ).select_related("component", "student", "student__user", "academic_session"):
            component_entries.setdefault(entry.academic_session_id, {})[entry.component_id] = entry

    rows = []
    for session in sessions:
        student = session.student
        try:
            student_name = student.user.get_full_name() or student.user.username
        except User.DoesNotExist:
            student_name = session.admission_number or student.admission_number or "Student"
        rows.append(
            {
                "academic_session": session,
                "student": student,
                "student_name": student_name,
                "admission_number": session.admission_number or student.admission_number,
                "roll_number": student.roll_number or "",
                "mark_entry": mark_entries.get(session.pk),
                "component_entries": component_entries.get(session.pk, {}),
            }
        )
    return rows


def get_completion_summary(assessment, assessment_subjects=None):
    if not assessment:
        return {
            "assessment": None,
            "student_count": 0,
            "subject_count": 0,
            "expected_mark_count": 0,
            "entered_mark_count": 0,
            "missing_mark_count": 0,
            "absent_mark_count": 0,
            "is_complete": False,
            "subjects": [],
        }

    sessions = list(get_active_student_sessions_for_assessment(assessment))
    session_ids = [session.pk for session in sessions]
    subjects = list(assessment_subjects) if assessment_subjects is not None else list(get_assessment_subjects(assessment))
    subject_ids = [subject.pk for subject in subjects]
    components_by_subject = {
        subject.pk: list(subject.components.all())
        for subject in subjects
    }

    mark_entries = ReportCardMarkEntry.objects.filter(
        assessment_subject_id__in=subject_ids,
        academic_session_id__in=session_ids,
    )
    component_entries = ReportCardComponentMarkEntry.objects.filter(
        component__assessment_subject_id__in=subject_ids,
        academic_session_id__in=session_ids,
    )
    entered_by_subject = {}
    absent_by_subject = {}
    for subject_id, session_id, is_absent, marks_obtained in mark_entries.values_list(
        "assessment_subject_id",
        "academic_session_id",
        "is_absent",
        "marks_obtained",
    ):
        if is_absent or marks_obtained is not None:
            entered_by_subject.setdefault(subject_id, set()).add(session_id)
        if is_absent:
            absent_by_subject[subject_id] = absent_by_subject.get(subject_id, 0) + 1
    component_entered_by_subject = {}
    component_absent_by_subject = {}
    for subject_id, component_id, session_id, is_absent, marks_obtained in component_entries.values_list(
        "component__assessment_subject_id",
        "component_id",
        "academic_session_id",
        "is_absent",
        "marks_obtained",
    ):
        if is_absent or marks_obtained is not None:
            component_entered_by_subject.setdefault(subject_id, set()).add((session_id, component_id))
        if is_absent:
            component_absent_by_subject[subject_id] = component_absent_by_subject.get(subject_id, 0) + 1

    subject_summaries = []
    entered_total = 0
    absent_total = 0
    for subject in subjects:
        components = components_by_subject.get(subject.pk, [])
        if components:
            expected_count = len(session_ids) * len(components)
            entered_count = len(component_entered_by_subject.get(subject.pk, set()))
            absent_count = component_absent_by_subject.get(subject.pk, 0)
        else:
            expected_count = len(session_ids)
            entered_count = len(entered_by_subject.get(subject.pk, set()))
            absent_count = absent_by_subject.get(subject.pk, 0)
        missing_count = max(expected_count - entered_count, 0)
        entered_total += entered_count
        absent_total += absent_count
        subject_summaries.append(
            {
                "assessment_subject": subject,
                "expected_mark_count": expected_count,
                "entered_mark_count": entered_count,
                "missing_mark_count": missing_count,
                "absent_mark_count": absent_count,
                "is_complete": missing_count == 0,
            }
        )

    expected_total = sum(item["expected_mark_count"] for item in subject_summaries)
    missing_total = max(expected_total - entered_total, 0)
    return {
        "assessment": assessment,
        "student_count": len(session_ids),
        "subject_count": len(subjects),
        "expected_mark_count": expected_total,
        "entered_mark_count": entered_total,
        "missing_mark_count": missing_total,
        "absent_mark_count": absent_total,
        "is_complete": expected_total > 0 and missing_total == 0,
        "subjects": subject_summaries,
    }


def get_generated_results(assessment):
    if not assessment:
        return ReportCardStudentResult.objects.none()
    return (
        ReportCardStudentResult.objects.filter(assessment=assessment)
        .select_related("assessment", "student", "student__user", "academic_session")
        .order_by("rank", "-percentage", "admission_number_snapshot")
    )


def get_published_results_for_student(student, academic_session=None):
    if not student:
        return ReportCardStudentResult.objects.none()

    results = (
        ReportCardStudentResult.objects.filter(
            student=student,
            assessment__status__in=[
                ReportCardAssessment.Status.PUBLISHED,
                ReportCardAssessment.Status.LOCKED,
            ],
            assessment__is_deleted=False,
            is_stale=False,
        )
        .select_related("assessment", "assessment__academic_year", "assessment__batch", "academic_session")
        .order_by("-published_at", "-generated_at", "assessment__title")
    )
    if academic_session:
        results = results.filter(academic_session=academic_session)
    return results


def get_deleted_assessments_for_admin(institute, academic_year=None):
    if not institute:
        return ReportCardAssessment.objects.none()

    assessments = (
        ReportCardAssessment.objects.filter(institute=institute, is_deleted=True)
        .select_related("institute", "academic_year", "batch", "created_by", "deleted_by")
        .prefetch_related("assessment_subjects")
        .order_by("-deleted_at", "-updated_at", "title")
    )
    if academic_year:
        assessments = assessments.filter(academic_year=academic_year)
    return assessments


def get_result_subject_rows(result):
    if not result:
        return []

    assessment_subjects = list(get_assessment_subjects(result.assessment))
    stored_subject_results = {
        subject_result.assessment_subject_id: subject_result
        for subject_result in result.subject_results.select_related("assessment_subject")
    }
    entries = {
        entry.assessment_subject_id: entry
        for entry in ReportCardMarkEntry.objects.filter(
            assessment_subject__assessment=result.assessment,
            academic_session=result.academic_session,
        ).select_related("assessment_subject")
    }
    component_entries = {}
    for entry in ReportCardComponentMarkEntry.objects.filter(
        component__assessment_subject__assessment=result.assessment,
        academic_session=result.academic_session,
    ).select_related("component"):
        component_entries.setdefault(entry.component.assessment_subject_id, []).append(entry)
    return [
        {
            "assessment_subject": assessment_subject,
            "mark_entry": entries.get(assessment_subject.pk),
            "subject_result": stored_subject_results.get(assessment_subject.pk),
            "component_entries": sorted(
                component_entries.get(assessment_subject.pk, []),
                key=lambda entry: (entry.component.display_order, entry.component.name_snapshot, entry.component_id),
            ),
        }
        for assessment_subject in assessment_subjects
    ]


def get_class_blueprints_for_institute(institute, academic_year=None, *, active_only=True):
    """Return class subject blueprints scoped to an institute (and optional year)."""
    if not institute:
        return ReportCardClassBlueprint.objects.none()
    queryset = (
        ReportCardClassBlueprint.objects.filter(institute=institute)
        .select_related("institute", "academic_year", "course", "created_by")
        .prefetch_related(
            "subjects__subject",
            "subjects__default_teacher",
            "subjects__components",
        )
        .order_by("course__name", "name", "-updated_at")
    )
    if academic_year:
        queryset = queryset.filter(academic_year=academic_year)
    if active_only:
        queryset = queryset.filter(is_active=True)
    return queryset


def get_default_blueprint_for_batch(batch, *, institute=None, academic_year=None):
    """Return the most appropriate active class blueprint for a division (batch)."""
    if not batch:
        return None
    scope_institute = institute or batch.institute
    scope_year = academic_year or batch.academic_year
    course_ids = list(batch.courses.filter(is_active=True).order_by("id").values_list("id", flat=True))
    if not course_ids:
        return None
    queryset = (
        ReportCardClassBlueprint.objects.filter(
            institute=scope_institute,
            academic_year=scope_year,
            course_id__in=course_ids,
            is_active=True,
        )
        .prefetch_related("subjects__subject", "subjects__default_teacher", "subjects__components")
        .order_by("-is_default_for_class", "-updated_at", "id")
    )
    return queryset.first()


def get_batch_allocation_map(institute, academic_year, batch):
    """Return {subject_id: [ReportCardTeacherSubjectAllocation, ...]} for a batch."""
    if not (institute and academic_year and batch):
        return {}
    mapping = {}
    allocations = (
        ReportCardTeacherSubjectAllocation.objects.filter(
            institute=institute,
            academic_year=academic_year,
            batch=batch,
            is_active=True,
            teacher__is_active=True,
        )
        .select_related("teacher", "subject")
        .order_by("teacher__first_name", "teacher__last_name", "teacher__username")
    )
    for alloc in allocations:
        mapping.setdefault(alloc.subject_id, []).append(alloc)
    return mapping


def get_assessment_readiness(assessment):
    """Compute actionable readiness diagnostics and workflow pipeline step for an assessment."""
    if not assessment:
        return {}

    subjects = list(get_assessment_subjects(assessment))
    subject_count = len(subjects)
    included_subjects = [item for item in subjects if item.include_in_total]
    alloc_map = get_batch_allocation_map(assessment.institute, assessment.academic_year, assessment.batch)
    unallocated_subjects = []
    allocated_teacher_ids = set()
    for item in subjects:
        item_allocs = alloc_map.get(item.subject_id, [])
        if not item_allocs:
            unallocated_subjects.append(
                {
                    "assessment_subject_id": item.pk,
                    "subject_id": item.subject_id,
                    "subject_name": item.subject_name_snapshot or item.subject.name,
                }
            )
        else:
            for alloc in item_allocs:
                allocated_teacher_ids.add(alloc.teacher_id)

    active_students_qs = get_active_student_sessions_for_assessment(assessment)
    active_student_count = active_students_qs.count()
    grade_rule_count = ReportCardGradeRule.objects.filter(
        institute=assessment.institute,
        academic_year=assessment.academic_year,
        is_active=True,
    ).count()

    results_qs = get_generated_results(assessment)
    generated_result_count = results_qs.count()
    stale_result_count = results_qs.filter(is_stale=True).count()
    expected_entries = subject_count * active_student_count
    entered_entries = (
        ReportCardMarkEntry.objects.filter(
            assessment_subject__assessment=assessment,
            academic_session__in=active_students_qs,
        )
        .filter(Q(marks_obtained__isnull=False) | Q(is_absent=True))
        .count()
        if expected_entries
        else 0
    )
    completion_pct = round((entered_entries / expected_entries) * 100, 1) if expected_entries else 0.0

    blockers = []
    warnings = []
    if subject_count == 0:
        blockers.append("No subjects configured yet. Add subjects or apply a Class Blueprint.")
    elif not included_subjects:
        blockers.append("At least one subject must count toward the total.")

    if active_student_count == 0:
        warnings.append("No active students are enrolled in this division for this academic year.")
    if unallocated_subjects:
        names = ", ".join(item["subject_name"] for item in unallocated_subjects[:4])
        if len(unallocated_subjects) > 4:
            names = f"{names} (+{len(unallocated_subjects) - 4} more)"
        warnings.append(f"Teachers not yet allocated for: {names}.")
    if grade_rule_count == 0:
        warnings.append("No active grade rules found for this academic year (grades will remain blank).")
    if stale_result_count > 0:
        warnings.append(f"{stale_result_count} student result(s) need regeneration after mark edits.")

    if assessment.status in {
        ReportCardAssessment.Status.DRAFT,
        ReportCardAssessment.Status.STRUCTURE_READY,
    }:
        pipeline_step = 1
        pipeline_label = "1. Setup Subjects & Teachers"
    elif assessment.status == ReportCardAssessment.Status.MARKS_ENTRY_OPEN:
        pipeline_step = 2
        pipeline_label = "2. Marks Entry Open"
    elif assessment.status == ReportCardAssessment.Status.MARKS_ENTRY_COMPLETED:
        pipeline_step = 3
        pipeline_label = "3. Ready for Results"
    else:
        pipeline_step = 4
        if assessment.status == ReportCardAssessment.Status.LOCKED:
            pipeline_label = "4. Locked Final"
        elif assessment.status == ReportCardAssessment.Status.PUBLISHED:
            pipeline_label = "4. Published to Students"
        else:
            pipeline_label = "4. Results Generated"

    return {
        "subject_count": subject_count,
        "subjects_in_total_count": len(included_subjects),
        "unallocated_subjects": unallocated_subjects,
        "unallocated_subject_count": len(unallocated_subjects),
        "allocated_teacher_count": len(allocated_teacher_ids),
        "active_student_count": active_student_count,
        "grade_rule_count": grade_rule_count,
        "has_grade_rules": grade_rule_count > 0,
        "expected_entries": expected_entries,
        "entered_entries": entered_entries,
        "completion_pct": completion_pct,
        "generated_result_count": generated_result_count,
        "stale_result_count": stale_result_count,
        "can_open_marks_entry": assessment.status
        in {
            ReportCardAssessment.Status.DRAFT,
            ReportCardAssessment.Status.STRUCTURE_READY,
        }
        and subject_count > 0,
        "can_reopen_marks_entry": assessment.status
        in {
            ReportCardAssessment.Status.MARKS_ENTRY_COMPLETED,
            ReportCardAssessment.Status.GENERATED,
        },
        "can_generate_results": assessment.status
        in {
            ReportCardAssessment.Status.MARKS_ENTRY_OPEN,
            ReportCardAssessment.Status.MARKS_ENTRY_COMPLETED,
            ReportCardAssessment.Status.GENERATED,
        }
        and subject_count > 0
        and active_student_count > 0,
        "can_publish_results": assessment.status
        in {
            ReportCardAssessment.Status.GENERATED,
            ReportCardAssessment.Status.PUBLISHED,
        }
        and generated_result_count > 0
        and stale_result_count == 0,
        "blockers": blockers,
        "warnings": warnings,
        "pipeline_step": pipeline_step,
        "pipeline_label": pipeline_label,
    }


def get_assessment_analytics(assessment):
    """Compute quick management analytics: pass rate, class average, toppers, grades, and subject breakdown."""
    from decimal import Decimal

    if not assessment:
        return {}

    subjects = list(get_assessment_subjects(assessment))
    results = list(get_generated_results(assessment).prefetch_related("subject_results"))
    total_results = len(results)

    percentages = [r.percentage for r in results if r.percentage is not None]
    pass_count = sum(1 for r in results if r.result_status == "PASS")
    fail_count = sum(1 for r in results if r.result_status == "FAIL")
    absent_result_count = sum(1 for r in results if r.result_status == "ABSENT")
    incomplete_count = sum(1 for r in results if r.result_status == "INCOMPLETE")

    avg_percentage = round(float(sum(percentages) / len(percentages)), 2) if percentages else 0.0
    highest_percentage = float(max(percentages)) if percentages else 0.0
    lowest_percentage = float(min(percentages)) if percentages else 0.0
    pass_rate = round((pass_count / total_results) * 100, 1) if total_results else 0.0

    grade_counts = {}
    for r in results:
        label = (r.grade or "").strip() or "Unassigned"
        grade_counts[label] = grade_counts.get(label, 0) + 1
    grade_distribution = [
        {
            "grade": label,
            "count": count,
            "pct": round((count / total_results) * 100, 1) if total_results else 0.0,
        }
        for label, count in sorted(grade_counts.items(), key=lambda pair: (-pair[1], pair[0]))
    ]

    top_performers = sorted(
        [r for r in results if r.percentage is not None],
        key=lambda r: (
            r.rank if r.rank is not None else 999999,
            -(r.percentage or Decimal("0.00")),
            r.student_name_snapshot,
        ),
    )[:3]

    total_included_weightage = sum((s.weightage for s in subjects if s.include_in_total), Decimal("0.00"))
    has_custom_weightage = any(s.weightage != s.max_marks for s in subjects)

    subject_result_map = {}
    for r in results:
        for sr in r.subject_results.all():
            subject_result_map.setdefault(sr.assessment_subject_id, []).append(sr)

    subject_analytics = []
    for subj in subjects:
        sr_list = subject_result_map.get(subj.pk, [])
        appeared = [sr for sr in sr_list if not sr.is_absent and sr.percentage is not None]
        absent = sum(1 for sr in sr_list if sr.is_absent)
        passed = sum(1 for sr in appeared if sr.obtained_marks >= subj.passing_marks)
        failed = len(appeared) - passed if appeared else 0
        obtained_vals = [sr.obtained_marks for sr in appeared]
        avg_marks = round(float(sum(obtained_vals) / len(obtained_vals)), 2) if obtained_vals else 0.0
        highest_marks = float(max(obtained_vals)) if obtained_vals else 0.0
        subj_pass_rate = round((passed / len(appeared)) * 100, 1) if appeared else 0.0
        weight_share_pct = (
            round(float((subj.weightage / total_included_weightage) * 100), 1)
            if (subj.include_in_total and total_included_weightage > 0)
            else 0.0
        )
        subject_analytics.append(
            {
                "subject": subj,
                "subject_name": subj.subject_name_snapshot or subj.subject.name,
                "max_marks": subj.max_marks,
                "passing_marks": subj.passing_marks,
                "weightage": subj.weightage,
                "weight_share_pct": weight_share_pct,
                "is_custom_weight": subj.weightage != subj.max_marks,
                "include_in_total": subj.include_in_total,
                "appeared_count": len(appeared),
                "absent_count": absent,
                "passed_count": passed,
                "failed_count": max(failed, 0),
                "pass_rate": subj_pass_rate,
                "avg_marks": avg_marks,
                "highest_marks": highest_marks,
            }
        )

    return {
        "total_results": total_results,
        "pass_count": pass_count,
        "fail_count": fail_count,
        "absent_count": absent_result_count,
        "incomplete_count": incomplete_count,
        "pass_rate": pass_rate,
        "avg_percentage": avg_percentage,
        "highest_percentage": highest_percentage,
        "lowest_percentage": lowest_percentage,
        "grade_distribution": grade_distribution,
        "top_performers": top_performers,
        "subject_analytics": subject_analytics,
        "has_custom_weightage": has_custom_weightage,
        "total_weightage": total_included_weightage,
    }
