"""Business logic for the Report Card Generator app."""

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from institute_admin.models import Batch, Subject
from student_parent.models import StudentAcademicSession
from super_admin.models import UserProfile

from .models import (
    ReportCardAssessment,
    ReportCardAssessmentSubject,
    ReportCardAssessmentSubjectComponent,
    ReportCardAuditLog,
    ReportCardClassBlueprint,
    ReportCardClassBlueprintComponent,
    ReportCardClassBlueprintSubject,
    ReportCardComponentMarkEntry,
    ReportCardExamGroup,
    ReportCardGradeRule,
    ReportCardMarkEntry,
    ReportCardStudentResult,
    ReportCardSubjectResult,
    ReportCardTeacherSubjectAllocation,
)
from .selectors import (
    get_assessment_subject_components,
    get_active_student_sessions_for_assessment,
    get_assessment_subjects,
    get_batch_allocation_map,
    get_completion_summary,
    get_default_blueprint_for_batch,
)


EDIT_BLOCKED_STATUSES = {
    ReportCardAssessment.Status.PUBLISHED,
    ReportCardAssessment.Status.LOCKED,
}
STRUCTURE_EDIT_STATUSES = {
    ReportCardAssessment.Status.DRAFT,
    ReportCardAssessment.Status.STRUCTURE_READY,
}
MARKS_EDIT_STATUSES = {
    ReportCardAssessment.Status.MARKS_ENTRY_OPEN,
    ReportCardAssessment.Status.MARKS_ENTRY_COMPLETED,
    ReportCardAssessment.Status.GENERATED,
}
MARKS_CLOSE_STATUSES = {
    ReportCardAssessment.Status.MARKS_ENTRY_OPEN,
    ReportCardAssessment.Status.MARKS_ENTRY_COMPLETED,
    ReportCardAssessment.Status.GENERATED,
}


def _actor_role(actor):
    profile = getattr(actor, "profile", None)
    return getattr(profile, "role", None)


def _actor_institute_id(actor):
    profile = getattr(actor, "profile", None)
    return getattr(profile, "institute_id", None)


def _actor_is_teacher(actor):
    from permissions import user_has_institute_panel_access, user_is_full_admin, user_is_teaching_faculty

    if user_is_full_admin(actor) or user_has_institute_panel_access(actor):
        return False
    return _actor_role(actor) == "TEACHER" or user_is_teaching_faculty(actor)


def _actor_can_admin_manage_marks(actor, assessment):
    if not actor:
        return True
    if getattr(actor, "is_superuser", False):
        return True
    from permissions import user_has_features, user_has_institute_panel_access, user_is_full_admin

    if _actor_institute_id(actor) != assessment.institute_id:
        return False
    if user_is_full_admin(actor):
        return True
    return user_has_institute_panel_access(actor) and user_has_features(
        actor,
        ("exams.setup", "exams.marks_entry", "exams.publish"),
    )


def _enforce_marks_save_permission(assessment_subject, actor):
    if not actor:
        return
    assessment = assessment_subject.assessment
    if _actor_is_teacher(actor):
        allowed = ReportCardTeacherSubjectAllocation.objects.filter(
            institute=assessment.institute,
            academic_year=assessment.academic_year,
            batch=assessment.batch,
            subject=assessment_subject.subject,
            teacher=actor,
            is_active=True,
        ).exists()
        if not allowed:
            raise ValidationError("You can save marks only for your allocated report-card subject.")
        return
    if not _actor_can_admin_manage_marks(actor, assessment):
        raise ValidationError("You do not have permission to save report-card marks.")
TWO_PLACES = Decimal("0.01")


def _quantize(value):
    if value is None:
        return None
    try:
        return Decimal(str(value).strip()).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError):
        raise ValidationError("Enter valid numeric marks.")


def _row_session_from_payload(row, active_sessions):
    session = row.get("academic_session") or active_sessions.get(row.get("academic_session_id"))
    if not session and str(row.get("academic_session_id", "")).isdigit():
        session = active_sessions.get(int(row.get("academic_session_id")))
    if not session or session.pk not in active_sessions:
        raise ValidationError("One or more students are not active in this assessment division.")
    return session


def _component_payload_value(component_marks, component):
    if not isinstance(component_marks, dict):
        raise ValidationError("Invalid component marks payload.")
    raw_component_marks = component_marks.get(component.pk)
    if raw_component_marks is None and str(component.pk) in component_marks:
        raw_component_marks = component_marks.get(str(component.pk))
    return raw_component_marks


def _require_not_published_or_locked(assessment):
    if assessment.status in EDIT_BLOCKED_STATUSES:
        raise ValidationError("Published or locked assessments cannot be changed.")


def _mark_results_stale_after_change(assessment):
    if assessment.status in {
        ReportCardAssessment.Status.STRUCTURE_READY,
        ReportCardAssessment.Status.MARKS_ENTRY_OPEN,
        ReportCardAssessment.Status.MARKS_ENTRY_COMPLETED,
        ReportCardAssessment.Status.GENERATED,
    }:
        ReportCardStudentResult.objects.filter(assessment=assessment).update(is_stale=True)
    if assessment.status == ReportCardAssessment.Status.GENERATED:
        assessment.status = ReportCardAssessment.Status.MARKS_ENTRY_OPEN
        assessment.save(update_fields=["status", "updated_at"])


def _snapshot_student_name(student):
    return student.user.get_full_name() or student.user.username


def write_audit_log(assessment, action, *, actor=None, message="", metadata=None):
    return ReportCardAuditLog.objects.create(
        assessment=assessment,
        actor=actor,
        action=action,
        message=message,
        metadata=metadata or {},
    )


def get_assessment_delete_impact(assessment):
    if not assessment:
        return {
            "subject_count": 0,
            "component_count": 0,
            "mark_entry_count": 0,
            "component_mark_entry_count": 0,
            "generated_result_count": 0,
            "published_result_count": 0,
            "student_count": 0,
            "current_status": "",
            "has_data": False,
        }

    subjects = ReportCardAssessmentSubject.objects.filter(assessment=assessment)
    components = ReportCardAssessmentSubjectComponent.objects.filter(assessment_subject__assessment=assessment)
    mark_entries = ReportCardMarkEntry.objects.filter(assessment_subject__assessment=assessment)
    component_mark_entries = ReportCardComponentMarkEntry.objects.filter(
        component__assessment_subject__assessment=assessment
    )
    results = ReportCardStudentResult.objects.filter(assessment=assessment)
    student_session_ids = set(
        get_active_student_sessions_for_assessment(assessment).values_list("pk", flat=True)
    )
    student_session_ids.update(mark_entries.values_list("academic_session_id", flat=True))
    student_session_ids.update(component_mark_entries.values_list("academic_session_id", flat=True))
    student_session_ids.update(results.values_list("academic_session_id", flat=True))

    impact = {
        "subject_count": subjects.count(),
        "component_count": components.count(),
        "mark_entry_count": mark_entries.count(),
        "component_mark_entry_count": component_mark_entries.count(),
        "generated_result_count": results.count(),
        "published_result_count": results.filter(published_at__isnull=False).count(),
        "student_count": len({pk for pk in student_session_ids if pk}),
        "current_status": assessment.status,
    }
    impact["has_data"] = any(
        impact[key]
        for key in [
            "subject_count",
            "component_count",
            "mark_entry_count",
            "component_mark_entry_count",
            "generated_result_count",
        ]
    )
    return impact


def _clean_delete_reason(reason):
    return (reason or "").strip()


def _assessment_audit_metadata(assessment, *, reason="", impact=None, extra=None):
    metadata = {
        "assessment_id": assessment.pk,
        "assessment_title": assessment.title,
        "institute_id": assessment.institute_id,
        "academic_year_id": assessment.academic_year_id,
        "batch_id": assessment.batch_id,
        "reason": reason,
        "impact": impact if impact is not None else get_assessment_delete_impact(assessment),
    }
    if extra:
        metadata.update(extra)
    return metadata


@transaction.atomic
def soft_delete_assessment(assessment, actor, reason):
    assessment = ReportCardAssessment.objects.select_for_update().get(pk=assessment.pk)
    if assessment.is_deleted:
        raise ValidationError("This assessment is already in the recycle bin.")

    impact = get_assessment_delete_impact(assessment)
    clean_reason = _clean_delete_reason(reason)
    if impact["has_data"] and not clean_reason:
        raise ValidationError("A delete reason is required because this assessment already has structure, marks, or results.")
    if assessment.status in {ReportCardAssessment.Status.PUBLISHED, ReportCardAssessment.Status.LOCKED}:
        if len(clean_reason) < 20:
            raise ValidationError("Published or locked assessments require a detailed delete reason.")

    now = timezone.now()
    assessment.is_deleted = True
    assessment.deleted_at = now
    assessment.deleted_by = actor
    assessment.delete_reason = clean_reason
    assessment.save(update_fields=["is_deleted", "deleted_at", "deleted_by", "delete_reason", "updated_at"])
    write_audit_log(
        assessment,
        ReportCardAuditLog.Action.ASSESSMENT_DELETED,
        actor=actor,
        message="Assessment moved to recycle bin.",
        metadata=_assessment_audit_metadata(assessment, reason=clean_reason, impact=impact),
    )
    return assessment


@transaction.atomic
def restore_deleted_assessment(assessment, actor):
    assessment = ReportCardAssessment.objects.select_for_update().get(pk=assessment.pk)
    if not assessment.is_deleted:
        raise ValidationError("Only deleted assessments can be restored.")
    duplicate_exists = ReportCardAssessment.objects.filter(
        institute=assessment.institute,
        academic_year=assessment.academic_year,
        batch=assessment.batch,
        title=assessment.title,
        is_deleted=False,
    ).exclude(pk=assessment.pk).exists()
    if duplicate_exists:
        raise ValidationError("An active assessment with the same name already exists for this class.")

    impact = get_assessment_delete_impact(assessment)
    restore_reason = assessment.delete_reason
    assessment.is_deleted = False
    assessment.deleted_at = None
    assessment.deleted_by = None
    assessment.delete_reason = ""
    assessment.save(update_fields=["is_deleted", "deleted_at", "deleted_by", "delete_reason", "updated_at"])
    write_audit_log(
        assessment,
        ReportCardAuditLog.Action.ASSESSMENT_RESTORED,
        actor=actor,
        message="Assessment restored from recycle bin.",
        metadata=_assessment_audit_metadata(
            assessment,
            reason=restore_reason,
            impact=impact,
            extra={"previous_delete_reason": restore_reason},
        ),
    )
    return assessment


@transaction.atomic
def permanent_delete_assessment(assessment, actor, confirmation_text, reason):
    assessment = ReportCardAssessment.objects.select_for_update().get(pk=assessment.pk)
    if not assessment.is_deleted:
        raise ValidationError("Permanent delete is allowed only from the recycle bin.")
    if (confirmation_text or "").strip() != assessment.title:
        raise ValidationError("Type the exact assessment name to permanently delete this assessment.")
    clean_reason = _clean_delete_reason(reason)
    if not clean_reason:
        raise ValidationError("A permanent delete reason is required.")

    impact = get_assessment_delete_impact(assessment)
    audit_log = write_audit_log(
        assessment,
        ReportCardAuditLog.Action.ASSESSMENT_PERMANENTLY_DELETED,
        actor=actor,
        message="Assessment permanently deleted.",
        metadata=_assessment_audit_metadata(assessment, reason=clean_reason, impact=impact),
    )
    assessment.delete()
    audit_log.assessment = None
    audit_log.save(update_fields=["assessment"])
    return impact


def create_assessment(
    *,
    institute,
    academic_year,
    batch,
    title,
    created_by=None,
    assessment_date=None,
    result_date=None,
    exam_group=None,
    blueprint=None,
    notes="",
):
    assessment = ReportCardAssessment(
        institute=institute,
        academic_year=academic_year,
        batch=batch,
        exam_group=exam_group,
        blueprint=blueprint,
        title=title,
        notes=notes or "",
        assessment_date=assessment_date,
        result_date=result_date,
        created_by=created_by,
    )
    assessment.save()
    write_audit_log(
        assessment,
        ReportCardAuditLog.Action.ASSESSMENT_CREATED,
        actor=created_by,
        message="Assessment created.",
    )
    return assessment


def update_assessment(assessment, *, actor=None, **fields):
    _require_not_published_or_locked(assessment)
    allowed_fields = {
        "academic_year",
        "batch",
        "exam_group",
        "blueprint",
        "title",
        "notes",
        "assessment_date",
        "result_date",
        "status",
    }
    for field, value in fields.items():
        if field in allowed_fields:
            setattr(assessment, field, value)
    assessment.save()
    write_audit_log(
        assessment,
        ReportCardAuditLog.Action.ASSESSMENT_UPDATED,
        actor=actor,
        message="Assessment updated.",
        metadata={key: str(value) for key, value in fields.items() if key in allowed_fields},
    )
    return assessment


def add_assessment_subject(
    assessment,
    *,
    subject,
    max_marks,
    passing_marks,
    weightage=Decimal("100.00"),
    display_order=1,
    is_optional=False,
    include_in_total=True,
    actor=None,
):
    if assessment.status not in STRUCTURE_EDIT_STATUSES:
        raise ValidationError("Assessment structure can only be changed before marks entry opens.")
    assessment_subject = ReportCardAssessmentSubject(
        assessment=assessment,
        subject=subject,
        max_marks=_quantize(max_marks),
        passing_marks=_quantize(passing_marks),
        weightage=_quantize(weightage),
        display_order=display_order,
        is_optional=is_optional,
        include_in_total=include_in_total,
    )
    assessment_subject.save()
    _mark_results_stale_after_change(assessment)
    if assessment.status == ReportCardAssessment.Status.DRAFT:
        assessment.status = ReportCardAssessment.Status.STRUCTURE_READY
        assessment.save(update_fields=["status", "updated_at"])
    write_audit_log(
        assessment,
        ReportCardAuditLog.Action.STRUCTURE_CHANGED,
        actor=actor,
        message=f"Subject added: {assessment_subject.subject_name_snapshot}.",
        metadata={"assessment_subject_id": assessment_subject.pk},
    )
    return assessment_subject


def update_assessment_subject(assessment_subject, *, actor=None, **fields):
    assessment = assessment_subject.assessment
    if assessment.status not in STRUCTURE_EDIT_STATUSES:
        raise ValidationError("Assessment structure can only be changed before marks entry opens.")
    allowed_fields = {
        "subject",
        "max_marks",
        "passing_marks",
        "weightage",
        "display_order",
        "is_optional",
        "include_in_total",
    }
    for field, value in fields.items():
        if field not in allowed_fields:
            continue
        if field in {"max_marks", "passing_marks", "weightage"}:
            value = _quantize(value)
        setattr(assessment_subject, field, value)
    assessment_subject.save()
    _mark_results_stale_after_change(assessment)
    write_audit_log(
        assessment,
        ReportCardAuditLog.Action.STRUCTURE_CHANGED,
        actor=actor,
        message=f"Subject updated: {assessment_subject.subject_name_snapshot}.",
        metadata={"assessment_subject_id": assessment_subject.pk},
    )
    return assessment_subject


def remove_assessment_subject(assessment_subject, *, actor=None):
    assessment = assessment_subject.assessment
    if assessment.status not in STRUCTURE_EDIT_STATUSES:
        raise ValidationError("Assessment structure can only be changed before marks entry opens.")
    subject_name = assessment_subject.subject_name_snapshot
    subject_id = assessment_subject.pk
    assessment_subject.delete()
    _mark_results_stale_after_change(assessment)
    if not assessment.assessment_subjects.exists() and assessment.status == ReportCardAssessment.Status.STRUCTURE_READY:
        assessment.status = ReportCardAssessment.Status.DRAFT
        assessment.save(update_fields=["status", "updated_at"])
    write_audit_log(
        assessment,
        ReportCardAuditLog.Action.STRUCTURE_CHANGED,
        actor=actor,
        message=f"Subject removed: {subject_name}.",
        metadata={"assessment_subject_id": subject_id},
    )
    return assessment


def add_assessment_subject_component(
    assessment_subject,
    *,
    name,
    max_marks,
    passing_marks=Decimal("0.00"),
    weightage=Decimal("100.00"),
    display_order=1,
    include_in_total=True,
    actor=None,
):
    assessment = assessment_subject.assessment
    if assessment.status not in STRUCTURE_EDIT_STATUSES:
        raise ValidationError("Subject columns can only be changed before marks entry opens.")
    component = ReportCardAssessmentSubjectComponent(
        assessment_subject=assessment_subject,
        name=name,
        max_marks=_quantize(max_marks),
        passing_marks=_quantize(passing_marks),
        weightage=_quantize(weightage),
        display_order=display_order,
        include_in_total=include_in_total,
    )
    component.save()
    _mark_results_stale_after_change(assessment)
    write_audit_log(
        assessment,
        ReportCardAuditLog.Action.STRUCTURE_CHANGED,
        actor=actor,
        message=f"Subject column added: {component.name_snapshot}.",
        metadata={"assessment_subject_id": assessment_subject.pk, "component_id": component.pk},
    )
    return component


def update_assessment_subject_component(component, *, actor=None, **fields):
    assessment = component.assessment_subject.assessment
    if assessment.status not in STRUCTURE_EDIT_STATUSES:
        raise ValidationError("Subject columns can only be changed before marks entry opens.")
    allowed_fields = {"name", "max_marks", "passing_marks", "weightage", "display_order", "include_in_total"}
    for field, value in fields.items():
        if field not in allowed_fields:
            continue
        if field in {"max_marks", "passing_marks", "weightage"}:
            value = _quantize(value)
        setattr(component, field, value)
    component.save()
    _mark_results_stale_after_change(assessment)
    write_audit_log(
        assessment,
        ReportCardAuditLog.Action.STRUCTURE_CHANGED,
        actor=actor,
        message=f"Subject column updated: {component.name_snapshot}.",
        metadata={"assessment_subject_id": component.assessment_subject_id, "component_id": component.pk},
    )
    return component


def remove_assessment_subject_component(component, *, actor=None):
    assessment = component.assessment_subject.assessment
    if assessment.status not in STRUCTURE_EDIT_STATUSES:
        raise ValidationError("Subject columns can only be changed before marks entry opens.")
    component_name = component.name_snapshot
    component_id = component.pk
    assessment_subject_id = component.assessment_subject_id
    component.delete()
    _mark_results_stale_after_change(assessment)
    write_audit_log(
        assessment,
        ReportCardAuditLog.Action.STRUCTURE_CHANGED,
        actor=actor,
        message=f"Subject column removed: {component_name}.",
        metadata={"assessment_subject_id": assessment_subject_id, "component_id": component_id},
    )
    return assessment


@transaction.atomic
def sync_assessment_subject_components(assessment_subject, component_rows, *, actor=None):
    assessment = assessment_subject.assessment
    if assessment.status not in STRUCTURE_EDIT_STATUSES:
        raise ValidationError("Subject columns can only be changed before marks entry opens.")

    existing_components = {
        component.pk: component
        for component in ReportCardAssessmentSubjectComponent.objects.select_for_update().filter(
            assessment_subject=assessment_subject
        )
    }
    existing_count = len(existing_components)
    incoming_ids = {row.get("id") for row in component_rows if row.get("id")}

    for component in existing_components.values():
        component.name = f"__sync_{component.pk}"
        component.display_order = 100000 + component.pk
        component.save(update_fields=["name", "name_snapshot", "display_order", "updated_at"])

    saved_components = []
    for row in component_rows:
        component = existing_components.get(row.get("id"))
        if component is None:
            component = ReportCardAssessmentSubjectComponent(assessment_subject=assessment_subject)
        component.name = row["name"]
        component.max_marks = _quantize(row["max_marks"])
        component.passing_marks = Decimal("0.00")
        component.weightage = _quantize(row["max_marks"])
        component.display_order = row["display_order"]
        component.include_in_total = row["include_in_total"]
        component.save()
        saved_components.append(component)

    removed_components = [
        component
        for component_id, component in existing_components.items()
        if component_id not in incoming_ids
    ]
    removed_count = len(removed_components)
    for component in removed_components:
        component.delete()

    if component_rows or existing_count:
        _mark_results_stale_after_change(assessment)
        write_audit_log(
            assessment,
            ReportCardAuditLog.Action.STRUCTURE_CHANGED,
            actor=actor,
            message=f"Subject columns synced for {assessment_subject.subject_name_snapshot}.",
            metadata={
                "assessment_subject_id": assessment_subject.pk,
                "column_count": len(saved_components),
                "previous_column_count": existing_count,
                "removed_column_count": removed_count,
            },
        )
    return saved_components


def open_marks_entry(assessment, *, actor=None):
    _require_not_published_or_locked(assessment)
    if not ReportCardAssessmentSubject.objects.filter(assessment_id=assessment.pk).exists():
        raise ValidationError("Add at least one subject before opening marks entry.")
    if assessment.status == ReportCardAssessment.Status.MARKS_ENTRY_OPEN:
        return assessment
    if assessment.status != ReportCardAssessment.Status.STRUCTURE_READY:
        raise ValidationError("Marks entry can only be opened after the assessment structure is ready.")
    assessment.status = ReportCardAssessment.Status.MARKS_ENTRY_OPEN
    assessment.save(update_fields=["status", "updated_at"])
    write_audit_log(
        assessment,
        ReportCardAuditLog.Action.MARKS_ENTRY_OPENED,
        actor=actor,
        message="Marks entry opened.",
    )
    return assessment


@transaction.atomic
def reopen_marks_entry(assessment, *, actor=None, reason="", assessment_subject=None):
    assessment = ReportCardAssessment.objects.select_for_update().get(pk=assessment.pk)
    if assessment.is_deleted:
        raise ValidationError("Deleted assessments cannot be reopened.")
    if not assessment.assessment_subjects.exists():
        raise ValidationError("Add at least one subject before reopening marks entry.")
    if assessment.status == ReportCardAssessment.Status.MARKS_ENTRY_OPEN:
        return assessment
    if assessment.status not in {
        ReportCardAssessment.Status.MARKS_ENTRY_COMPLETED,
        ReportCardAssessment.Status.GENERATED,
        ReportCardAssessment.Status.PUBLISHED,
        ReportCardAssessment.Status.LOCKED,
    }:
        raise ValidationError("Marks entry can be reopened only after marks entry was previously opened.")

    previous_status = assessment.status
    assessment.status = ReportCardAssessment.Status.MARKS_ENTRY_OPEN
    assessment.published_at = None
    assessment.published_by = None
    assessment.locked_at = None
    assessment.locked_by = None
    assessment.save(
        update_fields=[
            "status",
            "published_at",
            "published_by",
            "locked_at",
            "locked_by",
            "updated_at",
        ]
    )
    ReportCardStudentResult.objects.filter(assessment=assessment).update(is_stale=True, published_at=None)
    metadata = {
        "previous_status": previous_status,
        "reason": (reason or "").strip(),
    }
    if assessment_subject:
        metadata["assessment_subject_id"] = assessment_subject.pk
        metadata["subject_name"] = assessment_subject.subject_name_snapshot
    write_audit_log(
        assessment,
        ReportCardAuditLog.Action.MARKS_ENTRY_OPENED,
        actor=actor,
        message="Marks entry reopened.",
        metadata=metadata,
    )
    return assessment


@transaction.atomic
def close_marks_entry_for_structure_edit(assessment, *, actor=None, reason=""):
    if not _actor_can_admin_manage_marks(actor, assessment):
        raise ValidationError("Only institute admin can close report-card marks entry.")
    assessment = ReportCardAssessment.objects.select_for_update().get(pk=assessment.pk)
    if assessment.is_deleted:
        raise ValidationError("Deleted assessments cannot be closed for structure editing.")
    if assessment.status in EDIT_BLOCKED_STATUSES:
        raise ValidationError("Published or locked assessments cannot be closed for structure editing.")
    if assessment.status not in MARKS_CLOSE_STATUSES:
        raise ValidationError("Marks entry can be closed only after marks entry has been opened.")

    previous_status = assessment.status
    assessment.status = ReportCardAssessment.Status.STRUCTURE_READY
    assessment.save(update_fields=["status", "updated_at"])
    ReportCardStudentResult.objects.filter(assessment=assessment).update(is_stale=True, published_at=None)
    write_audit_log(
        assessment,
        ReportCardAuditLog.Action.STRUCTURE_CHANGED,
        actor=actor,
        message="Marks entry closed for structure editing.",
        metadata={
            "previous_status": previous_status,
            "new_status": assessment.status,
            "reason": (reason or "").strip(),
        },
    )
    return assessment


@transaction.atomic
def bulk_save_subject_marks(assessment_subject, mark_rows, *, actor=None):
    assessment = assessment_subject.assessment
    _enforce_marks_save_permission(assessment_subject, actor)
    if assessment.status not in MARKS_EDIT_STATUSES:
        raise ValidationError("Marks can only be entered after marks entry is opened.")
    if assessment.status in EDIT_BLOCKED_STATUSES:
        raise ValidationError("Published or locked assessments cannot be changed.")

    active_session_ids = list(get_active_student_sessions_for_assessment(assessment).values_list("pk", flat=True))
    active_sessions = {
        session.pk: session
        for session in StudentAcademicSession.objects.filter(pk__in=active_session_ids).select_related(
            "student",
            "student__user",
            "academic_year",
            "institute",
        )
    }
    components = list(get_assessment_subject_components(assessment_subject))
    saved_entries = []
    for row in mark_rows:
        session = _row_session_from_payload(row, active_sessions)

        is_absent = bool(row.get("is_absent", False))
        component_marks = row.get("component_marks") or {}
        raw_marks = row.get("marks_obtained")
        component_total = Decimal("0.00")
        included_component_missing = False
        if components:
            if not is_absent:
                for component in components:
                    raw_component_marks = _component_payload_value(component_marks, component)
                    component_value = None if raw_component_marks in ("", None) else _quantize(raw_component_marks)
                    if component_value is None:
                        if component.include_in_total:
                            included_component_missing = True
                        continue
                    if component_value < 0:
                        raise ValidationError("Marks cannot be less than 0.")
                    if component_value > component.max_marks:
                        raise ValidationError(f"{component.name_snapshot} marks cannot exceed {component.max_marks}.")
                    if component.include_in_total:
                        component_total += component_value
                marks_obtained = None if included_component_missing else component_total
            else:
                marks_obtained = None
        else:
            marks_obtained = None if raw_marks in ("", None) else _quantize(raw_marks)
        if marks_obtained is not None and marks_obtained < 0:
            raise ValidationError("Marks cannot be less than 0.")
        if not is_absent and marks_obtained is not None and marks_obtained > assessment_subject.max_marks:
            raise ValidationError("Marks cannot exceed subject max marks.")

        try:
            with transaction.atomic():
                entry, _created = ReportCardMarkEntry.objects.select_for_update().get_or_create(
                    assessment_subject=assessment_subject,
                    academic_session=session,
                    defaults={
                        "student": session.student,
                        "marks_obtained": marks_obtained,
                        "is_absent": is_absent,
                        "remark": row.get("remark", ""),
                        "entered_by": actor,
                        "updated_by": actor,
                    },
                )
        except IntegrityError:
            entry = ReportCardMarkEntry.objects.select_for_update().get(
                assessment_subject=assessment_subject,
                academic_session=session,
            )
        entry.student = session.student
        entry.marks_obtained = marks_obtained
        entry.is_absent = is_absent
        entry.remark = row.get("remark", "")
        if not entry.entered_by_id:
            entry.entered_by = actor
        entry.updated_by = actor
        entry.save()
        saved_entries.append(entry)

        for component in components:
            raw_component_marks = _component_payload_value(component_marks, component)
            component_marks_obtained = None if is_absent or raw_component_marks in ("", None) else _quantize(raw_component_marks)
            try:
                with transaction.atomic():
                    component_entry, _created = ReportCardComponentMarkEntry.objects.select_for_update().get_or_create(
                        component=component,
                        academic_session=session,
                        defaults={
                            "student": session.student,
                            "marks_obtained": component_marks_obtained,
                            "is_absent": is_absent,
                            "remark": row.get("remark", ""),
                            "entered_by": actor,
                            "updated_by": actor,
                        },
                    )
            except IntegrityError:
                component_entry = ReportCardComponentMarkEntry.objects.select_for_update().get(
                    component=component,
                    academic_session=session,
                )
            component_entry.student = session.student
            component_entry.marks_obtained = component_marks_obtained
            component_entry.is_absent = is_absent
            component_entry.remark = row.get("remark", "")
            if not component_entry.entered_by_id:
                component_entry.entered_by = actor
            component_entry.updated_by = actor
            component_entry.save()

    _mark_results_stale_after_change(assessment)
    summary = validate_marks_completion(assessment)
    if summary["is_complete"]:
        assessment.status = ReportCardAssessment.Status.MARKS_ENTRY_COMPLETED
        assessment.save(update_fields=["status", "updated_at"])
    elif assessment.status == ReportCardAssessment.Status.MARKS_ENTRY_COMPLETED:
        assessment.status = ReportCardAssessment.Status.MARKS_ENTRY_OPEN
        assessment.save(update_fields=["status", "updated_at"])

    write_audit_log(
        assessment,
        ReportCardAuditLog.Action.MARKS_SAVED,
        actor=actor,
        message=f"Saved {len(saved_entries)} mark entries for {assessment_subject.subject_name_snapshot}.",
        metadata={"assessment_subject_id": assessment_subject.pk, "saved_count": len(saved_entries)},
    )
    return saved_entries


def validate_marks_completion(assessment):
    summary = get_completion_summary(assessment)
    required_subjects = [
        item
        for item in summary["subjects"]
        if not item["assessment_subject"].is_optional
    ]
    required_expected = sum(item["expected_mark_count"] for item in required_subjects)
    required_missing = sum(item["missing_mark_count"] for item in required_subjects)
    summary["required_expected_mark_count"] = required_expected
    summary["required_missing_mark_count"] = required_missing
    summary["is_complete"] = required_expected > 0 and required_missing == 0
    return summary


def _matching_grade_rule(assessment, percentage):
    if percentage is None:
        return None
    scoped_rules = ReportCardGradeRule.objects.filter(
        institute=assessment.institute,
        academic_year=assessment.academic_year,
        is_active=True,
        min_percentage__lte=percentage,
        max_percentage__gte=percentage,
    ).order_by("-academic_year_id", "display_order", "-min_percentage")
    default_rules = ReportCardGradeRule.objects.filter(
        institute=assessment.institute,
        academic_year__isnull=True,
        is_active=True,
        min_percentage__lte=percentage,
        max_percentage__gte=percentage,
    ).order_by("display_order", "-min_percentage")
    return scoped_rules.first() or default_rules.first()


def _subject_grade(assessment, percentage):
    grade_rule = _matching_grade_rule(assessment, percentage)
    return grade_rule.grade if grade_rule else "", grade_rule.remark if grade_rule and grade_rule.remark else ""


def _calculate_student_result(assessment, session, subjects, marks_by_subject):
    total_obtained = Decimal("0.00")
    total_max_marks = Decimal("0.00")
    weighted_total = Decimal("0.00")
    total_weightage = Decimal("0.00")
    has_failure = False
    has_missing_required = False
    absent_required_count = 0
    required_count = 0
    subject_results = []

    for subject in subjects:
        entry = marks_by_subject.get(subject.pk)
        subject_components = list(subject.components.all())
        included_components = [component for component in subject_components if component.include_in_total]
        subject_max_marks = (
            sum((component.max_marks for component in included_components), Decimal("0.00"))
            if subject_components
            else subject.max_marks
        )
        is_required = not subject.is_optional
        if is_required:
            required_count += 1

        if not entry:
            if is_required:
                has_missing_required = True
            subject_results.append(
                {
                    "assessment_subject": subject,
                    "academic_session": session,
                    "obtained_marks": Decimal("0.00"),
                    "max_marks": _quantize(subject_max_marks),
                    "percentage": None,
                    "grade": "",
                    "is_absent": False,
                    "remark": "Missing marks" if is_required else "",
                }
            )
            continue

        if entry.is_absent:
            if is_required:
                absent_required_count += 1
                has_failure = True
            subject_results.append(
                {
                    "assessment_subject": subject,
                    "academic_session": session,
                    "obtained_marks": Decimal("0.00"),
                    "max_marks": _quantize(subject_max_marks),
                    "percentage": None,
                    "grade": "AB",
                    "is_absent": True,
                    "remark": entry.remark,
                }
            )
            continue

        if entry.marks_obtained is None:
            if is_required:
                has_missing_required = True
            subject_results.append(
                {
                    "assessment_subject": subject,
                    "academic_session": session,
                    "obtained_marks": Decimal("0.00"),
                    "max_marks": _quantize(subject_max_marks),
                    "percentage": None,
                    "grade": "",
                    "is_absent": False,
                    "remark": "Missing marks" if is_required else "",
                }
            )
            continue

        marks = entry.marks_obtained or Decimal("0.00")
        subject_percentage = None
        if subject_max_marks > 0:
            subject_percentage = _quantize((marks / subject_max_marks) * Decimal("100.00"))
        subject_grade, subject_remark = _subject_grade(assessment, subject_percentage)
        subject_results.append(
            {
                "assessment_subject": subject,
                "academic_session": session,
                "obtained_marks": _quantize(marks),
                "max_marks": _quantize(subject_max_marks),
                "percentage": subject_percentage,
                "grade": subject_grade,
                "is_absent": False,
                "remark": entry.remark or subject_remark,
            }
        )
        if marks < subject.passing_marks:
            has_failure = True
        if subject.include_in_total and subject_max_marks > 0:
            total_obtained += marks
            total_max_marks += subject_max_marks
            weighted_total += (marks / subject_max_marks) * subject.weightage
            total_weightage += subject.weightage

    percentage = None
    if total_weightage > 0:
        percentage = _quantize((weighted_total / total_weightage) * Decimal("100.00"))

    if has_missing_required:
        status = ReportCardStudentResult.ResultStatus.INCOMPLETE
    elif required_count > 0 and absent_required_count == required_count:
        status = ReportCardStudentResult.ResultStatus.ABSENT
    elif has_failure:
        status = ReportCardStudentResult.ResultStatus.FAIL
    else:
        status = ReportCardStudentResult.ResultStatus.PASS

    grade_rule = _matching_grade_rule(assessment, percentage)
    grade = grade_rule.grade if grade_rule else ""
    remark = grade_rule.remark if grade_rule and grade_rule.remark else ""

    return {
        "student": session.student,
        "academic_session": session,
        "total_obtained": _quantize(total_obtained),
        "total_max_marks": _quantize(total_max_marks),
        "weighted_total": _quantize(weighted_total),
        "total_weightage": _quantize(total_weightage),
        "percentage": percentage,
        "grade": grade,
        "result_status": status,
        "remark": remark,
        "subject_results": subject_results,
        "student_name_snapshot": _snapshot_student_name(session.student),
        "admission_number_snapshot": session.admission_number or session.student.admission_number,
    }


@transaction.atomic
def generate_assessment_results(assessment, *, actor=None, require_complete=True):
    _require_not_published_or_locked(assessment)
    if require_complete:
        summary = validate_marks_completion(assessment)
        if not summary["is_complete"]:
            raise ValidationError("Required subject marks are incomplete.")

    assessment = ReportCardAssessment.objects.select_for_update().get(pk=assessment.pk)
    subjects = list(get_assessment_subjects(assessment))
    sessions = list(get_active_student_sessions_for_assessment(assessment))
    entries = ReportCardMarkEntry.objects.filter(
        assessment_subject__assessment=assessment,
        academic_session__in=sessions,
    ).select_related("assessment_subject")

    marks_by_session = {}
    for entry in entries:
        marks_by_session.setdefault(entry.academic_session_id, {})[entry.assessment_subject_id] = entry

    calculated = [
        _calculate_student_result(assessment, session, subjects, marks_by_session.get(session.pk, {}))
        for session in sessions
    ]
    rankable = sorted(
        [item for item in calculated if item["percentage"] is not None and item["result_status"] == ReportCardStudentResult.ResultStatus.PASS],
        key=lambda item: (item["percentage"], item["total_obtained"]),
        reverse=True,
    )
    previous_score = None
    previous_rank = 0
    for position, item in enumerate(rankable, start=1):
        score = (item["percentage"], item["total_obtained"])
        if score != previous_score:
            previous_rank = position
            previous_score = score
        item["rank"] = previous_rank

    generated_results = []
    now = timezone.now()
    for item in calculated:
        result, _created = ReportCardStudentResult.objects.update_or_create(
            assessment=assessment,
            academic_session=item["academic_session"],
            defaults={
                "student": item["student"],
                "total_obtained": item["total_obtained"],
                "total_max_marks": item["total_max_marks"],
                "weighted_total": item["weighted_total"],
                "total_weightage": item["total_weightage"],
                "percentage": item["percentage"],
                "grade": item["grade"],
                "rank": item.get("rank"),
                "result_status": item["result_status"],
                "remark": item["remark"],
                "is_stale": False,
                "student_name_snapshot": item["student_name_snapshot"],
                "admission_number_snapshot": item["admission_number_snapshot"],
                "generated_at": now,
            },
        )
        generated_results.append(result)
        for subject_item in item["subject_results"]:
            ReportCardSubjectResult.objects.update_or_create(
                result=result,
                assessment_subject=subject_item["assessment_subject"],
                defaults={
                    "academic_session": subject_item["academic_session"],
                    "obtained_marks": subject_item["obtained_marks"],
                    "max_marks": subject_item["max_marks"],
                    "percentage": subject_item["percentage"],
                    "grade": subject_item["grade"],
                    "is_absent": subject_item["is_absent"],
                    "remark": subject_item["remark"],
                },
            )

    assessment.status = ReportCardAssessment.Status.GENERATED
    assessment.save(update_fields=["status", "updated_at"])
    write_audit_log(
        assessment,
        ReportCardAuditLog.Action.RESULTS_GENERATED,
        actor=actor,
        message=f"Generated {len(generated_results)} student results.",
        metadata={"generated_count": len(generated_results)},
    )
    return generated_results


@transaction.atomic
def publish_assessment_results(assessment, *, actor=None):
    assessment = ReportCardAssessment.objects.select_for_update().get(pk=assessment.pk)
    if assessment.status not in {ReportCardAssessment.Status.GENERATED, ReportCardAssessment.Status.PUBLISHED}:
        raise ValidationError("Only generated assessments can be published.")
    if assessment.student_results.filter(is_stale=True).exists():
        raise ValidationError("Regenerate stale results before publishing.")
    now = timezone.now()
    assessment.status = ReportCardAssessment.Status.PUBLISHED
    assessment.published_at = now
    assessment.published_by = actor
    assessment.save(update_fields=["status", "published_at", "published_by", "updated_at"])
    ReportCardStudentResult.objects.filter(assessment=assessment).update(published_at=now)
    write_audit_log(
        assessment,
        ReportCardAuditLog.Action.RESULTS_PUBLISHED,
        actor=actor,
        message="Results published.",
    )
    return assessment


@transaction.atomic
def lock_assessment(assessment, *, actor=None):
    assessment = ReportCardAssessment.objects.select_for_update().get(pk=assessment.pk)
    if assessment.status not in {ReportCardAssessment.Status.PUBLISHED, ReportCardAssessment.Status.LOCKED}:
        raise ValidationError("Only published assessments can be locked.")
    now = timezone.now()
    assessment.status = ReportCardAssessment.Status.LOCKED
    assessment.locked_at = now
    assessment.locked_by = actor
    assessment.save(update_fields=["status", "locked_at", "locked_by", "updated_at"])
    write_audit_log(
        assessment,
        ReportCardAuditLog.Action.ASSESSMENT_LOCKED,
        actor=actor,
        message="Assessment locked.",
    )
    return assessment


@transaction.atomic
def unlock_assessment_for_admin(assessment, *, actor=None, target_status=ReportCardAssessment.Status.GENERATED):
    assessment = ReportCardAssessment.objects.select_for_update().get(pk=assessment.pk)
    if assessment.status != ReportCardAssessment.Status.LOCKED:
        raise ValidationError("Only locked assessments can be unlocked.")
    if target_status not in {
        ReportCardAssessment.Status.STRUCTURE_READY,
        ReportCardAssessment.Status.GENERATED,
        ReportCardAssessment.Status.MARKS_ENTRY_OPEN,
        ReportCardAssessment.Status.MARKS_ENTRY_COMPLETED,
    }:
        raise ValidationError("Invalid unlock target status.")
    assessment.status = target_status
    assessment.published_at = None
    assessment.published_by = None
    assessment.locked_at = None
    assessment.locked_by = None
    assessment.save(update_fields=["status", "published_at", "published_by", "locked_at", "locked_by", "updated_at"])
    result_updates = {"published_at": None}
    if target_status != ReportCardAssessment.Status.GENERATED:
        result_updates["is_stale"] = True
    ReportCardStudentResult.objects.filter(assessment=assessment).update(**result_updates)
    write_audit_log(
        assessment,
        ReportCardAuditLog.Action.ASSESSMENT_UNLOCKED,
        actor=actor,
        message=f"Assessment unlocked to {target_status}.",
    )
    return assessment


DEFAULT_GRADE_SCALE = (
    ("A1", Decimal("90.00"), Decimal("100.00"), "Outstanding", 1),
    ("A2", Decimal("80.00"), Decimal("89.99"), "Excellent", 2),
    ("B1", Decimal("70.00"), Decimal("79.99"), "Very Good", 3),
    ("B2", Decimal("60.00"), Decimal("69.99"), "Good", 4),
    ("C1", Decimal("50.00"), Decimal("59.99"), "Satisfactory", 5),
    ("C2", Decimal("40.00"), Decimal("49.99"), "Needs Improvement", 6),
    ("F", Decimal("0.00"), Decimal("39.99"), "Fail", 7),
)


@transaction.atomic
def ensure_default_grade_rules(institute, academic_year, *, actor=None):
    """Create standard school grade rules if none exist for the institute & academic year."""
    if not (institute and academic_year):
        return [], 0
    if ReportCardGradeRule.objects.filter(institute=institute, academic_year=academic_year).exists():
        return [], 0
    created_rules = []
    for grade, min_pct, max_pct, remark, order in DEFAULT_GRADE_SCALE:
        rule = ReportCardGradeRule.objects.create(
            institute=institute,
            academic_year=academic_year,
            grade=grade,
            min_percentage=min_pct,
            max_percentage=max_pct,
            remark=remark,
            display_order=order,
            is_active=True,
        )
        created_rules.append(rule)
    return created_rules, len(created_rules)


def _normalize_component_rows_payload(component_rows, fallback_max_marks=Decimal("100.00")):
    """Normalize component payload dicts and return (rows, included_total)."""
    if not component_rows:
        max_val = _quantize(fallback_max_marks or Decimal("100.00"))
        if max_val <= 0:
            raise ValidationError("Max marks must be greater than 0.")
        rows = [
            {
                "id": None,
                "name": "Marks",
                "max_marks": max_val,
                "display_order": 1,
                "include_in_total": True,
            }
        ]
        return rows, max_val

    normalized = []
    seen_names = set()
    included_total = Decimal("0.00")
    for idx, raw in enumerate(component_rows, start=1):
        name = (raw.get("name") or "").strip()
        if not name:
            raise ValidationError("Every marks column must have a name.")
        lower_name = name.casefold()
        if lower_name in seen_names:
            raise ValidationError(f"Duplicate marks column name '{name}'.")
        seen_names.add(lower_name)
        max_val = _quantize(raw.get("max_marks"))
        if max_val is None or max_val <= 0:
            raise ValidationError(f"Column '{name}' max marks must be greater than 0.")
        include_in_total = bool(raw.get("include_in_total", True))
        if include_in_total:
            included_total += max_val
        normalized.append(
            {
                "id": raw.get("id") or None,
                "name": name,
                "max_marks": max_val,
                "display_order": int(raw.get("display_order") or idx),
                "include_in_total": include_in_total,
            }
        )
    if included_total <= 0:
        raise ValidationError("At least one marks column must count toward the total.")
    return normalized, _quantize(included_total)


def _upsert_teacher_allocations_for_subject(*, institute, academic_year, batch, subject, teacher_ids, actor=None, replace=True):
    """Synchronize active teacher allocations for a single (batch, subject) pair."""
    desired_ids = {int(tid) for tid in (teacher_ids or []) if tid}
    if desired_ids:
        from permissions import get_teaching_faculty_users

        valid_teachers = {
            user.pk: user
            for user in get_teaching_faculty_users(institute).filter(pk__in=desired_ids)
        }
        invalid_ids = desired_ids - set(valid_teachers)
        if invalid_ids:
            raise ValidationError("One or more selected teachers do not belong to this institute.")
    else:
        valid_teachers = {}

    if replace:
        ReportCardTeacherSubjectAllocation.objects.filter(
            institute=institute,
            academic_year=academic_year,
            batch=batch,
            subject=subject,
        ).exclude(teacher_id__in=desired_ids).delete()

    saved = []
    for teacher_id in desired_ids:
        alloc, _ = ReportCardTeacherSubjectAllocation.objects.update_or_create(
            institute=institute,
            academic_year=academic_year,
            batch=batch,
            subject=subject,
            teacher=valid_teachers[teacher_id],
            defaults={"is_active": True, "created_by": actor},
        )
        saved.append(alloc)
    return saved


@transaction.atomic
def save_blueprint(
    *,
    institute,
    academic_year,
    name,
    course=None,
    description="",
    is_default_for_class=False,
    is_active=True,
    actor=None,
    blueprint=None,
    subject_rows=None,
):
    """Create or update a Class Subject & Mark Weightage Blueprint with optional subjects/components."""
    if blueprint is None:
        blueprint = ReportCardClassBlueprint(
            institute=institute,
            academic_year=academic_year,
            created_by=actor,
        )
    blueprint.course = course
    blueprint.name = (name or "").strip() or (f"{course.name} Subject Scheme" if course else "")
    blueprint.description = (description or "").strip()
    blueprint.is_default_for_class = bool(is_default_for_class)
    blueprint.is_active = bool(is_active)
    blueprint.save()

    if blueprint.is_default_for_class and blueprint.course_id and blueprint.is_active:
        ReportCardClassBlueprint.objects.filter(
            institute=blueprint.institute,
            academic_year=blueprint.academic_year,
            course=blueprint.course,
        ).exclude(pk=blueprint.pk).update(is_default_for_class=False)

    if subject_rows is not None:
        if not subject_rows:
            raise ValidationError("Add at least one subject to the blueprint.")
        subject_lookup = {
            s.pk: s
            for s in Subject.objects.filter(
                institute=blueprint.institute,
                academic_year=blueprint.academic_year,
            )
        }
        from permissions import get_teaching_faculty_users

        teacher_lookup = {
            u.pk: u
            for u in get_teaching_faculty_users(blueprint.institute)
        }
        existing_subjects = {item.subject_id: item for item in blueprint.subjects.all()}
        incoming_subject_ids = set()
        has_included_subject = False

        for order_idx, row in enumerate(subject_rows, start=1):
            subj_obj = row.get("subject")
            subj_id = subj_obj.pk if hasattr(subj_obj, "pk") else int(row.get("subject_id") or subj_obj)
            subject = subject_lookup.get(subj_id)
            if not subject:
                raise ValidationError("Selected subject does not belong to this institute and academic year.")
            if subj_id in incoming_subject_ids:
                raise ValidationError(f"Duplicate subject '{subject.name}' in blueprint.")
            incoming_subject_ids.add(subj_id)

            components, component_total = _normalize_component_rows_payload(
                row.get("components"),
                fallback_max_marks=row.get("max_marks") or Decimal("100.00"),
            )
            passing_marks = _quantize(row.get("passing_marks") if row.get("passing_marks") not in (None, "") else Decimal("0.00"))
            if passing_marks < 0 or passing_marks > component_total:
                raise ValidationError(f"{subject.name}: passing marks must be between 0 and {component_total}.")

            raw_weightage = row.get("weightage")
            weightage = _quantize(raw_weightage) if raw_weightage not in (None, "") else component_total
            if weightage is None or weightage <= 0:
                raise ValidationError(f"{subject.name}: weightage must be greater than 0.")

            teacher_id = row.get("default_teacher_id") or (row["default_teacher"].pk if row.get("default_teacher") else None)
            default_teacher = teacher_lookup.get(int(teacher_id)) if teacher_id else None
            if teacher_id and not default_teacher:
                raise ValidationError(f"{subject.name}: selected default teacher is invalid for this institute.")

            include_in_total = bool(row.get("include_in_total", True))
            if include_in_total:
                has_included_subject = True

            bp_subject = existing_subjects.get(subj_id) or ReportCardClassBlueprintSubject(
                blueprint=blueprint,
                subject=subject,
            )
            bp_subject.default_teacher = default_teacher
            bp_subject.max_marks = component_total
            bp_subject.passing_marks = passing_marks
            bp_subject.weightage = weightage
            bp_subject.display_order = int(row.get("display_order") or order_idx)
            bp_subject.is_optional = bool(row.get("is_optional", False))
            bp_subject.include_in_total = include_in_total
            bp_subject.save()

            bp_subject.components.all().delete()
            for comp in components:
                ReportCardClassBlueprintComponent.objects.create(
                    blueprint_subject=bp_subject,
                    name=comp["name"],
                    max_marks=comp["max_marks"],
                    passing_marks=Decimal("0.00"),
                    weightage=comp["max_marks"],
                    display_order=comp["display_order"],
                    include_in_total=comp["include_in_total"],
                )

        if not has_included_subject:
            raise ValidationError("At least one subject in the blueprint must count toward the total.")

        blueprint.subjects.exclude(subject_id__in=incoming_subject_ids).delete()

    return blueprint


@transaction.atomic
def save_assessment_as_blueprint(assessment, *, name="", course=None, is_default_for_class=False, actor=None):
    """Snapshot an existing division assessment's subjects, weightages, columns, and teachers as a Class Blueprint."""
    subjects = list(get_assessment_subjects(assessment))
    if not subjects:
        raise ValidationError("Configure at least one subject before saving as a Class Blueprint.")

    target_course = course or assessment.batch.courses.filter(is_active=True).order_by("id").first()
    alloc_map = get_batch_allocation_map(assessment.institute, assessment.academic_year, assessment.batch)
    resolved_name = (name or "").strip() or (
        f"{target_course.name} - {assessment.title}" if target_course else f"{assessment.batch.name} - {assessment.title}"
    )

    subject_rows = []
    for order_idx, item in enumerate(subjects, start=1):
        item_allocs = alloc_map.get(item.subject_id, [])
        default_teacher = item_allocs[0].teacher if item_allocs else None
        components = [
            {
                "name": comp.name_snapshot or comp.name,
                "max_marks": comp.max_marks,
                "display_order": comp.display_order,
                "include_in_total": comp.include_in_total,
            }
            for comp in item.components.all().order_by("display_order", "id")
        ]
        subject_rows.append(
            {
                "subject": item.subject,
                "default_teacher": default_teacher,
                "max_marks": item.max_marks,
                "passing_marks": item.passing_marks,
                "weightage": item.weightage,
                "display_order": item.display_order or order_idx,
                "is_optional": item.is_optional,
                "include_in_total": item.include_in_total,
                "components": components,
            }
        )

    existing_bp = ReportCardClassBlueprint.objects.filter(
        institute=assessment.institute,
        academic_year=assessment.academic_year,
        name=resolved_name,
    ).first()

    blueprint = save_blueprint(
        institute=assessment.institute,
        academic_year=assessment.academic_year,
        name=resolved_name,
        course=target_course,
        description=f"Saved from {assessment.title} ({assessment.batch.name}).",
        is_default_for_class=is_default_for_class,
        is_active=True,
        actor=actor,
        blueprint=existing_bp,
        subject_rows=subject_rows,
    )
    if assessment.status not in EDIT_BLOCKED_STATUSES and assessment.blueprint_id != blueprint.pk:
        assessment.blueprint = blueprint
        assessment.save(update_fields=["blueprint", "updated_at"])
    return blueprint


@transaction.atomic
def apply_blueprint_to_assessment(
    assessment,
    blueprint,
    *,
    actor=None,
    replace_existing=False,
    sync_default_teachers=True,
):
    """Apply a Class Subject Blueprint onto a division assessment while structure is editable."""
    if assessment.status not in STRUCTURE_EDIT_STATUSES:
        raise ValidationError("Structure can only be updated before marks entry opens.")
    if blueprint.institute_id != assessment.institute_id or blueprint.academic_year_id != assessment.academic_year_id:
        raise ValidationError("Selected blueprint belongs to a different institute or academic year.")

    bp_subjects = list(
        blueprint.subjects.select_related("subject", "default_teacher")
        .prefetch_related("components")
        .order_by("display_order", "id")
    )
    if not bp_subjects:
        raise ValidationError("Selected Class Blueprint has no subjects configured.")

    if replace_existing:
        if ReportCardMarkEntry.objects.filter(assessment_subject__assessment=assessment).exists():
            raise ValidationError("Existing subjects with entered marks cannot be replaced.")
        bp_subject_ids = {item.subject_id for item in bp_subjects}
        assessment.assessment_subjects.exclude(subject_id__in=bp_subject_ids).delete()

    existing_map = {item.subject_id: item for item in assessment.assessment_subjects.all()}
    for item in bp_subjects:
        subj = existing_map.get(item.subject_id)
        if subj is None:
            subj = add_assessment_subject(
                assessment,
                subject=item.subject,
                max_marks=item.max_marks,
                passing_marks=item.passing_marks,
                weightage=item.weightage,
                display_order=item.display_order,
                is_optional=item.is_optional,
                include_in_total=item.include_in_total,
                actor=actor,
            )
        else:
            subj = update_assessment_subject(
                subj,
                max_marks=item.max_marks,
                passing_marks=item.passing_marks,
                weightage=item.weightage,
                display_order=item.display_order,
                is_optional=item.is_optional,
                include_in_total=item.include_in_total,
                actor=actor,
            )

        comp_rows = [
            {
                "id": None,
                "name": comp.name,
                "max_marks": comp.max_marks,
                "display_order": comp.display_order,
                "include_in_total": comp.include_in_total,
            }
            for comp in item.components.all().order_by("display_order", "id")
        ]
        if not comp_rows:
            comp_rows = [
                {
                    "id": None,
                    "name": "Marks",
                    "max_marks": item.max_marks,
                    "display_order": 1,
                    "include_in_total": True,
                }
            ]
        sync_assessment_subject_components(subj, comp_rows, actor=actor)

        if sync_default_teachers and item.default_teacher_id:
            has_existing = ReportCardTeacherSubjectAllocation.objects.filter(
                institute=assessment.institute,
                academic_year=assessment.academic_year,
                batch=assessment.batch,
                subject=item.subject,
                is_active=True,
            ).exists()
            if not has_existing:
                _upsert_teacher_allocations_for_subject(
                    institute=assessment.institute,
                    academic_year=assessment.academic_year,
                    batch=assessment.batch,
                    subject=item.subject,
                    teacher_ids=[item.default_teacher_id],
                    actor=actor,
                    replace=False,
                )

    assessment.blueprint = blueprint
    if assessment.status == ReportCardAssessment.Status.DRAFT and ReportCardAssessmentSubject.objects.filter(assessment_id=assessment.pk).exists():
        assessment.status = ReportCardAssessment.Status.STRUCTURE_READY
    assessment.save(update_fields=["blueprint", "status", "updated_at"])
    if hasattr(assessment, "_prefetched_objects_cache"):
        assessment._prefetched_objects_cache.pop("assessment_subjects", None)

    write_audit_log(
        assessment,
        ReportCardAuditLog.Action.BLUEPRINT_APPLIED,
        actor=actor,
        message=f"Applied Class Blueprint '{blueprint.name}'.",
        metadata={"blueprint_id": blueprint.pk, "subject_count": len(bp_subjects)},
    )
    return assessment


@transaction.atomic
def sync_assessment_bulk_structure(
    assessment,
    subject_rows,
    *,
    actor=None,
    sync_allocations=True,
    replicate_to_assessments=None,
):
    """Save multiple subjects, mark columns, custom weightages, and inline teacher allocations at once."""
    if assessment.status not in STRUCTURE_EDIT_STATUSES:
        raise ValidationError("Structure can only be updated before marks entry opens.")
    if not subject_rows:
        raise ValidationError("Add at least one subject before saving.")

    subject_lookup = {
        s.pk: s
        for s in Subject.objects.filter(
            institute=assessment.institute,
            academic_year=assessment.academic_year,
        )
    }
    existing_map = {item.subject_id: item for item in assessment.assessment_subjects.all()}
    incoming_subject_ids = set()
    has_included_subject = False
    prepared_rows = []

    for order_idx, row in enumerate(subject_rows, start=1):
        subj_obj = row.get("subject")
        subj_id = subj_obj.pk if hasattr(subj_obj, "pk") else int(row.get("subject_id") or subj_obj)
        subject = subject_lookup.get(subj_id)
        if not subject:
            raise ValidationError("Selected subject does not belong to this institute and academic year.")
        if subj_id in incoming_subject_ids:
            raise ValidationError(f"Duplicate subject '{subject.name}'. Keep each subject once per division.")
        incoming_subject_ids.add(subj_id)

        components, component_total = _normalize_component_rows_payload(
            row.get("components"),
            fallback_max_marks=row.get("max_marks") or Decimal("100.00"),
        )
        passing_marks = _quantize(row.get("passing_marks") if row.get("passing_marks") not in (None, "") else Decimal("0.00"))
        if passing_marks < 0 or passing_marks > component_total:
            raise ValidationError(f"{subject.name}: passing marks cannot exceed total marks ({component_total}).")

        raw_weightage = row.get("weightage")
        weightage = _quantize(raw_weightage) if raw_weightage not in (None, "") else component_total
        if weightage is None or weightage <= 0:
            raise ValidationError(f"{subject.name}: weightage must be greater than 0.")

        include_in_total = bool(row.get("include_in_total", True))
        if include_in_total:
            has_included_subject = True

        prepared_rows.append(
            {
                "subject": subject,
                "max_marks": component_total,
                "passing_marks": passing_marks,
                "weightage": weightage,
                "display_order": int(row.get("display_order") or order_idx),
                "is_optional": bool(row.get("is_optional", False)),
                "include_in_total": include_in_total,
                "components": components,
                "has_teacher_ids": "teacher_ids" in row,
                "teacher_ids": row.get("teacher_ids") or [],
            }
        )

    if not has_included_subject:
        raise ValidationError("At least one subject must count toward the total.")

    for old_subj_id, old_item in list(existing_map.items()):
        if old_subj_id not in incoming_subject_ids:
            remove_assessment_subject(old_item, actor=actor)

    saved_subjects = []
    for item in prepared_rows:
        subject = item["subject"]
        existing = existing_map.get(subject.pk)
        if existing is None:
            assess_subj = add_assessment_subject(
                assessment,
                subject=subject,
                max_marks=item["max_marks"],
                passing_marks=item["passing_marks"],
                weightage=item["weightage"],
                display_order=item["display_order"],
                is_optional=item["is_optional"],
                include_in_total=item["include_in_total"],
                actor=actor,
            )
        else:
            assess_subj = update_assessment_subject(
                existing,
                max_marks=item["max_marks"],
                passing_marks=item["passing_marks"],
                weightage=item["weightage"],
                display_order=item["display_order"],
                is_optional=item["is_optional"],
                include_in_total=item["include_in_total"],
                actor=actor,
            )
        sync_assessment_subject_components(assess_subj, item["components"], actor=actor)
        if sync_allocations and item["has_teacher_ids"]:
            _upsert_teacher_allocations_for_subject(
                institute=assessment.institute,
                academic_year=assessment.academic_year,
                batch=assessment.batch,
                subject=subject,
                teacher_ids=item["teacher_ids"],
                actor=actor,
                replace=True,
            )
        saved_subjects.append(assess_subj)

    if assessment.status == ReportCardAssessment.Status.DRAFT and saved_subjects:
        assessment.status = ReportCardAssessment.Status.STRUCTURE_READY
        assessment.save(update_fields=["status", "updated_at"])
    if hasattr(assessment, "_prefetched_objects_cache"):
        assessment._prefetched_objects_cache.pop("assessment_subjects", None)

    write_audit_log(
        assessment,
        ReportCardAuditLog.Action.BULK_STRUCTURE_SAVED,
        actor=actor,
        message=f"Saved bulk structure with {len(saved_subjects)} subject(s).",
        metadata={"subject_count": len(saved_subjects)},
    )

    replicated_ids = []
    skipped_siblings = []
    for sibling in replicate_to_assessments or []:
        if sibling.pk == assessment.pk:
            continue
        if sibling.status not in STRUCTURE_EDIT_STATUSES:
            skipped_siblings.append({"assessment": sibling, "reason": "Marks entry already opened."})
            continue
        sibling_rows = [
            {
                "subject": row["subject"],
                "max_marks": row["max_marks"],
                "passing_marks": row["passing_marks"],
                "weightage": row["weightage"],
                "display_order": row["display_order"],
                "is_optional": row["is_optional"],
                "include_in_total": row["include_in_total"],
                "components": [
                    {
                        "id": None,
                        "name": comp["name"],
                        "max_marks": comp["max_marks"],
                        "display_order": comp["display_order"],
                        "include_in_total": comp["include_in_total"],
                    }
                    for comp in row["components"]
                ],
            }
            for row in prepared_rows
        ]
        sync_assessment_bulk_structure(
            sibling,
            sibling_rows,
            actor=actor,
            sync_allocations=False,
            replicate_to_assessments=None,
        )
        replicated_ids.append(sibling.pk)

    return {
        "subjects": saved_subjects,
        "replicated_ids": replicated_ids,
        "skipped": skipped_siblings,
    }


@transaction.atomic
def copy_batch_allocations(*, source_batch, target_batches, institute, academic_year, actor=None, replace_target=False):
    """Copy active subject-teacher allocations from source division to target division(s)."""
    source_allocs = list(
        ReportCardTeacherSubjectAllocation.objects.filter(
            institute=institute,
            academic_year=academic_year,
            batch=source_batch,
            is_active=True,
            teacher__is_active=True,
        ).select_related("subject", "teacher")
    )
    if not source_allocs:
        raise ValidationError(f"'{source_batch.name}' has no active teacher allocations to copy.")

    copied_count = 0
    for target_batch in target_batches:
        if target_batch.pk == source_batch.pk:
            continue
        if target_batch.institute_id != institute.pk or target_batch.academic_year_id != academic_year.pk:
            raise ValidationError(f"Division '{target_batch.name}' belongs to a different academic scope.")
        if replace_target:
            ReportCardTeacherSubjectAllocation.objects.filter(
                institute=institute,
                academic_year=academic_year,
                batch=target_batch,
            ).delete()
        for src in source_allocs:
            _, created = ReportCardTeacherSubjectAllocation.objects.update_or_create(
                institute=institute,
                academic_year=academic_year,
                batch=target_batch,
                subject=src.subject,
                teacher=src.teacher,
                defaults={"is_active": True, "created_by": actor},
            )
            if created:
                copied_count += 1
    return copied_count


@transaction.atomic
def create_exam_group_assessments(
    *,
    institute,
    academic_year,
    batches,
    title,
    assessment_date=None,
    result_date=None,
    notes="",
    created_by=None,
    auto_apply_blueprints=True,
    blueprint_map=None,
    open_immediately=False,
    auto_create_grade_rules=False,
):
    """Create a multi-division exam group, optionally apply Class Blueprints, default grade rules, and open marks entry."""
    clean_title = (title or "").strip()
    if not clean_title:
        raise ValidationError("Assessment title is required.")
    batch_list = list(batches)
    if not batch_list:
        raise ValidationError("Select at least one division.")

    exam_group = ReportCardExamGroup.objects.create(
        institute=institute,
        academic_year=academic_year,
        title=clean_title,
        assessment_date=assessment_date,
        result_date=result_date,
        description=(notes or "").strip(),
        created_by=created_by,
    )

    created_grades_count = 0
    if auto_create_grade_rules:
        _, created_grades_count = ensure_default_grade_rules(institute, academic_year, actor=created_by)

    assessments = []
    blueprints_applied = 0
    opened_count = 0
    skipped_open = []
    blueprint_map = blueprint_map or {}

    for batch in batch_list:
        assessment = create_assessment(
            institute=institute,
            academic_year=academic_year,
            batch=batch,
            title=clean_title,
            created_by=created_by,
            assessment_date=assessment_date,
            result_date=result_date,
            exam_group=exam_group,
            notes=notes,
        )
        blueprint = blueprint_map.get(batch.pk)
        if blueprint is None and auto_apply_blueprints:
            blueprint = get_default_blueprint_for_batch(batch, institute=institute, academic_year=academic_year)
        if blueprint is not None and blueprint.subjects.exists():
            apply_blueprint_to_assessment(assessment, blueprint, actor=created_by, sync_default_teachers=True)
            blueprints_applied += 1
        if open_immediately:
            try:
                open_marks_entry(assessment, actor=created_by)
                opened_count += 1
            except ValidationError as exc:
                skipped_open.append({"assessment": assessment, "reason": "; ".join(exc.messages)})
        assessments.append(assessment)

    return {
        "exam_group": exam_group,
        "assessments": assessments,
        "blueprints_applied": blueprints_applied,
        "opened_count": opened_count,
        "skipped_open": skipped_open,
        "default_grades_created": created_grades_count,
    }


def bulk_open_marks_entry(assessments, *, actor=None):
    opened = []
    skipped = []
    for assessment in assessments:
        try:
            open_marks_entry(assessment, actor=actor)
            opened.append(assessment)
        except ValidationError as exc:
            skipped.append({"assessment": assessment, "reason": "; ".join(exc.messages)})
    return opened, skipped


def bulk_generate_results(assessments, *, actor=None, require_complete=True):
    generated = []
    skipped = []
    for assessment in assessments:
        try:
            generate_assessment_results(assessment, actor=actor, require_complete=require_complete)
            generated.append(assessment)
        except ValidationError as exc:
            skipped.append({"assessment": assessment, "reason": "; ".join(exc.messages)})
    return generated, skipped


def bulk_publish_results(assessments, *, actor=None):
    published = []
    skipped = []
    for assessment in assessments:
        try:
            publish_assessment_results(assessment, actor=actor)
            published.append(assessment)
        except ValidationError as exc:
            skipped.append({"assessment": assessment, "reason": "; ".join(exc.messages)})
    return published, skipped
