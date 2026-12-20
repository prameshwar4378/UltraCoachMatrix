import re
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q

from institute_admin.models import Batch, Course, Subject
from student_parent.models import StudentAcademicSession, StudentEnrollment
from .models import ClassTest, ClassTestMark, format_class_test_number


def student_display_name(student):
    return student.user.get_full_name() or student.user.username


def natural_roll_sort_key(roll_number, admission_number="", name=""):
    roll_text = (roll_number or "").strip()
    adm_key = (admission_number or "").strip().lower()
    name_key = (name or "").strip().lower()
    if not roll_text:
        return (1, (), adm_key, name_key)
    parts = tuple(
        (0, int(chunk)) if chunk.isdigit() else (1, chunk.lower())
        for chunk in re.split(r"(\d+)", roll_text)
        if chunk
    )
    return (0, parts, adm_key, name_key)


ABSENT_TOKENS = {"NA", "N/A", "AB", "ABSENT", "A"}


def get_students_for_class_division(course, batch):
    """Return active StudentAcademicSession records for (course, batch) sorted by roll number."""
    if not batch:
        return []
    sessions = (
        StudentAcademicSession.objects.filter(
            institute_id=batch.institute_id,
            academic_year_id=batch.academic_year_id,
            status=StudentAcademicSession.Status.ACTIVE,
            student__is_active=True,
            enrollments__batch=batch,
            enrollments__status=StudentEnrollment.Status.ACTIVE,
        )
        .select_related("student", "student__user")
    )
    if course:
        sessions = sessions.filter(
            Q(enrollments__courses=course) | Q(enrollments__courses__isnull=True)
        )
    sessions = sessions.distinct()
    return sorted(
        sessions,
        key=lambda session: natural_roll_sort_key(
            session.student.roll_number,
            session.admission_number,
            student_display_name(session.student),
        ),
    )


def get_courses_for_batches(batches):
    """Return distinct Course objects linked to the given Batch queryset."""
    return Course.objects.filter(batches__in=batches).distinct().order_by("name")


def get_subjects_for_batches(batches):
    """Return active Subject objects matching the institute/year of the given Batch queryset."""
    institute_ids = list(batches.values_list("institute_id", flat=True).distinct())
    year_ids = list(batches.values_list("academic_year_id", flat=True).distinct())
    if not institute_ids or not year_ids:
        return Subject.objects.none()
    return Subject.objects.filter(
        institute_id__in=institute_ids,
        academic_year_id__in=year_ids,
        is_active=True,
    ).order_by("name")


def parse_class_test_mark_entry(raw_value, *, is_absent=False, max_marks):
    """Parse user-entered marks / NA / 0 cleanly for Web & Mobile API."""
    raw_text = "" if raw_value is None else str(raw_value).strip()
    upper_token = raw_text.upper()

    if is_absent or upper_token in ABSENT_TOKENS:
        if upper_token in ABSENT_TOKENS or raw_text == "":
            return {"clear": False, "is_absent": True, "marks_obtained": None}
        try:
            numeric = Decimal(raw_text).quantize(Decimal("0.01"))
        except InvalidOperation as exc:
            raise ValidationError("Enter NA or 0 for an absent student.") from exc
        if numeric != Decimal("0"):
            raise ValidationError("Absent students must be marked NA or 0.")
        return {"clear": False, "is_absent": True, "marks_obtained": Decimal("0.00")}

    if raw_text == "":
        return {"clear": True, "is_absent": False, "marks_obtained": None}

    try:
        numeric = Decimal(raw_text).quantize(Decimal("0.01"))
    except InvalidOperation as exc:
        raise ValidationError("Enter a valid number or NA for absent.") from exc

    if numeric < Decimal("0"):
        raise ValidationError("Marks cannot be negative.")
    if numeric > Decimal(str(max_marks)):
        raise ValidationError(
            f"Marks cannot exceed {format_class_test_number(max_marks)}."
        )
    return {"clear": False, "is_absent": False, "marks_obtained": numeric}


def compute_class_test_stats(class_test, student_sessions=None, marks_map=None):
    """Compute counts and score summary for a ClassTest."""
    if student_sessions is None:
        student_sessions = get_students_for_class_division(class_test.course, class_test.batch)
    if marks_map is None:
        marks_map = {
            mark.academic_session_id: mark
            for mark in class_test.marks.all()
        }
    total_students = len(student_sessions)
    session_ids = {session.pk for session in student_sessions}
    relevant_marks = [
        mark
        for session_id, mark in marks_map.items()
        if session_id in session_ids
    ]
    present_scores = [
        mark.marks_obtained
        for mark in relevant_marks
        if not mark.is_absent and mark.marks_obtained is not None
    ]
    absent_count = sum(1 for mark in relevant_marks if mark.is_absent)
    marked_count = len(relevant_marks)
    pending_count = max(total_students - marked_count, 0)
    highest_mark = max(present_scores) if present_scores else None
    average_mark = (
        (sum(present_scores) / Decimal(len(present_scores))).quantize(Decimal("0.01"))
        if present_scores
        else None
    )
    average_percentage = (
        round((float(average_mark) / float(class_test.max_marks)) * 100, 1)
        if average_mark is not None and class_test.max_marks
        else None
    )
    return {
        "total_students": total_students,
        "marked_count": marked_count,
        "present_count": len(present_scores),
        "absent_count": absent_count,
        "pending_count": pending_count,
        "highest_mark": highest_mark,
        "highest_mark_display": format_class_test_number(highest_mark),
        "average_mark": average_mark,
        "average_mark_display": format_class_test_number(average_mark),
        "average_percentage": average_percentage,
        "is_completed": total_students > 0 and pending_count == 0,
    }


def bulk_save_class_test_marks(*, class_test, entries, actor=None):
    """Validate and save marks for a ClassTest atomically."""
    student_sessions = get_students_for_class_division(class_test.course, class_test.batch)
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
            parsed = parse_class_test_mark_entry(
                item.get("marks_obtained", item.get("raw_mark")),
                is_absent=bool(item.get("is_absent")),
                max_marks=class_test.max_marks,
            )
        except ValidationError as exc:
            message = exc.messages[0] if getattr(exc, "messages", None) else str(exc)
            errors.append(f"{student_name}: {message}")
            continue
        remark = str(item.get("remark") or "").strip()[:255]
        parsed_rows.append((session, parsed, remark))

    if errors:
        raise ValidationError(errors)

    saved_count = 0
    with transaction.atomic():
        for session, parsed, remark in parsed_rows:
            if parsed["clear"]:
                ClassTestMark.objects.filter(
                    class_test=class_test,
                    academic_session=session,
                ).delete()
                continue
            ClassTestMark.objects.update_or_create(
                class_test=class_test,
                academic_session=session,
                defaults={
                    "student": session.student,
                    "marks_obtained": parsed["marks_obtained"],
                    "is_absent": parsed["is_absent"],
                    "remark": remark,
                    "entered_by": actor if actor and getattr(actor, "is_authenticated", False) else None,
                },
            )
            saved_count += 1
    return saved_count


def serialize_class_division_options(batches):
    """Build Class -> Division mapping JSON for cascading UI selects."""
    courses = list(get_courses_for_batches(batches))
    batch_list = list(batches.prefetch_related("courses").order_by("name"))
    course_divisions = {}
    for batch in batch_list:
        for course in batch.courses.all():
            course_divisions.setdefault(course.pk, []).append(
                {
                    "id": batch.pk,
                    "name": batch.name,
                    "label": batch.label_with_class,
                }
            )
    return {
        "courses": [{"id": c.pk, "name": c.name} for c in courses],
        "course_divisions": {str(k): v for k, v in course_divisions.items()},
    }
