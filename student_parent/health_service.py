from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils.dateparse import parse_date

from student_parent.full_name import get_student_full_name
from student_parent.models import (
    StudentEnrollment,
    StudentHealthRecord,
    StudentHealthSheet,
    format_health_metric,
)
from teacher.class_test_service import (
    get_courses_for_batches,
    get_students_for_class_division,
    serialize_class_division_options,
)

TERM_CHOICES = tuple(StudentHealthRecord.Term.choices)
VALID_TERM_VALUES = frozenset(StudentHealthRecord.Term.values)


def student_display_name(student):
    return get_student_full_name(student) or student.user.username


def format_signed_delta(value, unit=""):
    if value is None:
        return ""
    number_text = format_health_metric(abs(value))
    if value > 0:
        prefix = "+"
    elif value < 0:
        prefix = "-"
    else:
        prefix = ""
    core = f"{prefix}{number_text}"
    return f"{core} {unit}".strip() if unit else core


def parse_health_decimal(raw_value, *, field_label, min_value, max_value):
    """Parse an optional decimal measurement (cm or kg) with range checks."""
    text = "" if raw_value is None else str(raw_value).strip()
    if text == "":
        return None
    try:
        value = Decimal(text)
    except InvalidOperation as exc:
        raise ValidationError(f"{field_label}: enter a valid number.") from exc
    if not value.is_finite():
        raise ValidationError(f"{field_label}: enter a valid number.")
    value = value.quantize(Decimal("0.01"))
    if value < min_value or value > max_value:
        raise ValidationError(
            f"{field_label}: must be between {format_health_metric(min_value)} and {format_health_metric(max_value)}."
        )
    return value


def parse_optional_date(raw_value, *, field_label="Date"):
    text = "" if raw_value is None else str(raw_value).strip()
    if text == "":
        return None
    parsed = parse_date(text)
    if parsed is None:
        raise ValidationError(f"{field_label}: enter a valid date (YYYY-MM-DD).")
    return parsed


def compute_health_sheet_stats(sheet, student_sessions=None, records_map=None):
    """Compute roster completion and mean height/weight stats for a StudentHealthSheet."""
    if student_sessions is None:
        student_sessions = get_students_for_class_division(sheet.course, sheet.batch)
    if records_map is None:
        records_map = {
            rec.academic_session_id: rec
            for rec in sheet.records.all()
        }
    total_students = len(student_sessions)
    session_ids = {s.pk for s in student_sessions}
    relevant = [
        rec
        for sid, rec in records_map.items()
        if sid in session_ids and rec.has_measurement
    ]
    heights = [rec.height_cm for rec in relevant if rec.height_cm is not None]
    weights = [rec.weight_kg for rec in relevant if rec.weight_kg is not None]
    recorded_count = len(relevant)
    pending_count = max(total_students - recorded_count, 0)
    avg_height = (
        (sum(heights) / Decimal(len(heights))).quantize(Decimal("0.1"))
        if heights
        else None
    )
    avg_weight = (
        (sum(weights) / Decimal(len(weights))).quantize(Decimal("0.1"))
        if weights
        else None
    )
    return {
        "total_students": total_students,
        "recorded_count": recorded_count,
        "pending_count": pending_count,
        "avg_height": avg_height,
        "avg_height_display": format_health_metric(avg_height, "cm") if avg_height is not None else "-",
        "avg_weight": avg_weight,
        "avg_weight_display": format_health_metric(avg_weight, "kg") if avg_weight is not None else "-",
        "is_completed": total_students > 0 and pending_count == 0,
    }


def _parse_row_measurement(raw_height, raw_weight, raw_remark):
    height_cm = parse_health_decimal(
        raw_height,
        field_label="Height (cm)",
        min_value=StudentHealthRecord.MIN_HEIGHT_CM,
        max_value=StudentHealthRecord.MAX_HEIGHT_CM,
    )
    weight_kg = parse_health_decimal(
        raw_weight,
        field_label="Weight (kg)",
        min_value=StudentHealthRecord.MIN_WEIGHT_KG,
        max_value=StudentHealthRecord.MAX_WEIGHT_KG,
    )
    remark = str(raw_remark or "").strip()[:255]
    return {
        "height_cm": height_cm,
        "weight_kg": weight_kg,
        "remark": remark,
        "is_empty": height_cm is None and weight_kg is None and remark == "",
    }


def bulk_save_health_sheet_records(*, sheet, entries, actor=None):
    """Validate and atomically save all student measurements belonging to a StudentHealthSheet."""
    student_sessions = get_students_for_class_division(sheet.course, sheet.batch)
    sessions_by_id = {session.pk: session for session in student_sessions}

    parsed_rows = []
    errors = []
    for item in entries:
        try:
            session_id = int(item.get("session_id") or 0)
        except (TypeError, ValueError):
            continue
        session = sessions_by_id.get(session_id)
        if not session:
            errors.append(f"Invalid student row ({session_id}) for this division.")
            continue
        student_name = student_display_name(session.student)
        try:
            parsed = _parse_row_measurement(
                item.get("height_cm"),
                item.get("weight_kg"),
                item.get("remark"),
            )
        except ValidationError as exc:
            for msg in exc.messages:
                errors.append(f"{student_name}: {msg}")
            continue
        parsed_rows.append((session, parsed))

    if errors:
        raise ValidationError(errors)

    saved_count = 0
    cleared_count = 0
    recorder = sheet.teacher or (actor if actor and getattr(actor, "is_authenticated", False) else None)
    with transaction.atomic():
        for session, parsed in parsed_rows:
            if parsed["is_empty"]:
                deleted, _ = StudentHealthRecord.objects.filter(
                    academic_session=session,
                    term=sheet.term,
                ).delete()
                if deleted:
                    cleared_count += 1
                continue
            StudentHealthRecord.objects.update_or_create(
                academic_session=session,
                term=sheet.term,
                defaults={
                    "sheet": sheet,
                    "institute": sheet.institute,
                    "academic_year": sheet.academic_year,
                    "student": session.student,
                    "height_cm": parsed["height_cm"],
                    "weight_kg": parsed["weight_kg"],
                    "measured_date": sheet.record_date,
                    "remark": parsed["remark"],
                    "recorded_by": recorder,
                },
            )
            saved_count += 1
    return {"saved_count": saved_count, "cleared_count": cleared_count}


def build_student_health_summary(student_session, records_map=None):
    """Build Term 1, Term 2, delta, latest BMI, and completion status for one session."""
    if records_map is None:
        records_map = {
            rec.term: rec
            for rec in StudentHealthRecord.objects.filter(
                academic_session=student_session
            ).select_related("recorded_by", "sheet", "sheet__teacher", "sheet__created_by")
        }

    term_1 = records_map.get(StudentHealthRecord.Term.FIRST_TERM)
    term_2 = records_map.get(StudentHealthRecord.Term.SECOND_TERM)

    t1_done = bool(term_1 and term_1.has_measurement)
    t2_done = bool(term_2 and term_2.has_measurement)

    height_delta = None
    if term_1 and term_2 and term_1.height_cm is not None and term_2.height_cm is not None:
        height_delta = (term_2.height_cm - term_1.height_cm).quantize(Decimal("0.01"))

    weight_delta = None
    if term_1 and term_2 and term_1.weight_kg is not None and term_2.weight_kg is not None:
        weight_delta = (term_2.weight_kg - term_1.weight_kg).quantize(Decimal("0.01"))

    if t1_done and t2_done:
        status = "BOTH"
        status_label = "Both Complete"
    elif t1_done:
        status = "TERM_1"
        status_label = "Term 1 Only"
    elif t2_done:
        status = "TERM_2"
        status_label = "Term 2 Only"
    else:
        status = "NONE"
        status_label = "Pending"

    latest_bmi = None
    latest_term_label = ""
    if term_2 and term_2.bmi is not None:
        latest_bmi = term_2.bmi
        latest_term_label = "Second Term"
    elif term_1 and term_1.bmi is not None:
        latest_bmi = term_1.bmi
        latest_term_label = "First Term"

    return {
        "term_1": term_1,
        "term_2": term_2,
        "t1_recorded": t1_done,
        "t2_recorded": t2_done,
        "height_delta": height_delta,
        "weight_delta": weight_delta,
        "height_delta_display": format_signed_delta(height_delta, "cm"),
        "weight_delta_display": format_signed_delta(weight_delta, "kg"),
        "latest_bmi": latest_bmi,
        "latest_bmi_display": format_health_metric(latest_bmi) if latest_bmi is not None else "",
        "latest_term_label": latest_term_label,
        "status": status,
        "status_label": status_label,
        "is_complete": status == "BOTH",
    }


def _find_matching_sheet(student_session, term):
    enrollment = (
        student_session.enrollments.filter(status=StudentEnrollment.Status.ACTIVE)
        .select_related("batch")
        .prefetch_related("courses", "batch__courses")
        .first()
    )
    if not enrollment:
        return None
    course_ids = list(enrollment.courses.values_list("pk", flat=True))
    if not course_ids:
        course_ids = list(enrollment.batch.courses.values_list("pk", flat=True))
    if not course_ids:
        return None
    return StudentHealthSheet.objects.filter(
        batch_id=enrollment.batch_id,
        course_id__in=course_ids,
        term=term,
    ).first()


def save_student_health_terms(*, student_session, term_payloads, actor=None):
    """Validate and save one or both terms for a single student (e.g. from Student Dashboard modal)."""
    parsed_terms = {}
    errors = []
    for term, payload in term_payloads.items():
        if term not in VALID_TERM_VALUES:
            errors.append(f"Invalid term: {term}")
            continue
        term_label = dict(TERM_CHOICES).get(term, term)
        try:
            height_cm = parse_health_decimal(
                payload.get("height_cm"),
                field_label="Height (cm)",
                min_value=StudentHealthRecord.MIN_HEIGHT_CM,
                max_value=StudentHealthRecord.MAX_HEIGHT_CM,
            )
            weight_kg = parse_health_decimal(
                payload.get("weight_kg"),
                field_label="Weight (kg)",
                min_value=StudentHealthRecord.MIN_WEIGHT_KG,
                max_value=StudentHealthRecord.MAX_WEIGHT_KG,
            )
            measured_date = parse_optional_date(payload.get("measured_date"), field_label="Date")
            remark = str(payload.get("remark") or "").strip()[:255]
            parsed_terms[term] = {
                "height_cm": height_cm,
                "weight_kg": weight_kg,
                "measured_date": measured_date,
                "remark": remark,
                "is_empty": height_cm is None and weight_kg is None and remark == "",
            }
        except ValidationError as exc:
            for msg in exc.messages:
                errors.append(f"{term_label} - {msg}")

    if errors:
        raise ValidationError(errors)

    saved_count = 0
    cleared_count = 0
    recorder = actor if actor and getattr(actor, "is_authenticated", False) else None
    with transaction.atomic():
        for term, parsed in parsed_terms.items():
            if parsed["is_empty"]:
                deleted, _ = StudentHealthRecord.objects.filter(
                    academic_session=student_session,
                    term=term,
                ).delete()
                if deleted:
                    cleared_count += 1
                continue
            existing = StudentHealthRecord.objects.filter(
                academic_session=student_session,
                term=term,
            ).first()
            sheet = (existing.sheet if existing and existing.sheet_id else None) or _find_matching_sheet(
                student_session, term
            )
            StudentHealthRecord.objects.update_or_create(
                academic_session=student_session,
                term=term,
                defaults={
                    "sheet": sheet,
                    "institute": student_session.institute,
                    "academic_year": student_session.academic_year,
                    "student": student_session.student,
                    "height_cm": parsed["height_cm"],
                    "weight_kg": parsed["weight_kg"],
                    "measured_date": parsed["measured_date"] or (sheet.record_date if sheet else None),
                    "remark": parsed["remark"],
                    "recorded_by": recorder,
                },
            )
            saved_count += 1
    return {"saved_count": saved_count, "cleared_count": cleared_count}


def get_student_health_history(student, *, exclude_session_id=None):
    """Return prior academic session summaries for a student (read-only)."""
    qs = (
        StudentHealthRecord.objects.filter(student=student)
        .select_related("academic_session", "academic_year", "recorded_by", "sheet", "sheet__teacher", "sheet__created_by")
        .order_by("-academic_year__start_date", "term")
    )
    if exclude_session_id:
        qs = qs.exclude(academic_session_id=exclude_session_id)
    grouped = {}
    for rec in qs:
        key = rec.academic_session_id
        if key not in grouped:
            grouped[key] = {
                "academic_session": rec.academic_session,
                "academic_year": rec.academic_year,
                "records_map": {},
            }
        grouped[key]["records_map"][rec.term] = rec
    history = []
    for item in grouped.values():
        summary = build_student_health_summary(item["academic_session"], item["records_map"])
        history.append(
            {
                "academic_session": item["academic_session"],
                "academic_year": item["academic_year"],
                "summary": summary,
            }
        )
    return history


__all__ = [
    "TERM_CHOICES",
    "VALID_TERM_VALUES",
    "build_student_health_summary",
    "bulk_save_health_sheet_records",
    "compute_health_sheet_stats",
    "format_signed_delta",
    "get_courses_for_batches",
    "get_student_health_history",
    "get_students_for_class_division",
    "parse_health_decimal",
    "parse_optional_date",
    "save_student_health_terms",
    "serialize_class_division_options",
    "student_display_name",
]
