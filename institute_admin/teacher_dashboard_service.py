from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Avg, Count, Q
from django.urls import reverse
from django.utils import timezone

from institute_admin.models import Batch, Notice
from permissions import user_has_features, user_role_display
from student_parent.full_name import get_student_full_name
from student_parent.models import (
    StudentAcademicSession,
    StudentEnrollment,
    StudentHealthRecord,
    StudentHealthSheet,
)
from teacher.models import Attendance, ClassTest, Exam, Homework

_WEEKDAY_KEYS = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)


def _greeting_for_now(now=None):
    local_now = timezone.localtime(now) if now else timezone.localtime()
    hour = local_now.hour
    if hour < 12:
        return "Good morning"
    if hour < 17:
        return "Good afternoon"
    return "Good evening"


def _today_slot_for_batch(batch, weekday_key):
    timetable = batch.weekly_timetable
    if isinstance(timetable, dict):
        slot = timetable.get(weekday_key)
        if isinstance(slot, dict):
            start = str(slot.get("start") or "").strip()
            end = str(slot.get("end") or "").strip()
            if start and end:
                return f"{start} - {end}", True
            if start:
                return f"From {start}", True
    timing = (batch.timing or "").strip()
    if timing:
        return timing, False
    return "Flexible timing", False


def _target_month_days(today, days_ahead=30):
    pairs = set()
    for offset in range(days_ahead + 1):
        day = today + timedelta(days=offset)
        pairs.add((day.month, day.day))
        if day.month == 2 and day.day == 28:
            try:
                date(day.year, 2, 29)
            except ValueError:
                pairs.add((2, 29))
    return sorted(pairs)


def _birthday_in_year(dob, year):
    try:
        return date(year, dob.month, dob.day)
    except ValueError:
        return date(year, 2, 28)


def _next_birthday(dob, today):
    candidate = _birthday_in_year(dob, today.year)
    if candidate < today:
        candidate = _birthday_in_year(dob, today.year + 1)
    return candidate


def _initials(name):
    parts = [p for p in str(name or "").split() if p]
    if not parts:
        return "T"
    if len(parts) == 1:
        return parts[0][:2].upper()
    return (parts[0][0] + parts[-1][0]).upper()


def _resolve_teacher_batches(user, institute, academic_year):
    assigned_qs = (
        Batch.objects.filter(
            institute=institute,
            academic_year=academic_year,
            teachers=user,
            is_active=True,
        )
        .prefetch_related("courses")
        .order_by("name", "pk")
    )
    batches = list(assigned_qs)
    if batches:
        return batches, "My Divisions"

    if user_has_features(user, ("academics.all_divisions_view",)):
        fallback_qs = (
            Batch.objects.filter(
                institute=institute,
                academic_year=academic_year,
                is_active=True,
            )
            .prefetch_related("courses")
            .order_by("name", "pk")
        )
        return list(fallback_qs), "Active Divisions"

    return [], "My Divisions"


def _build_division_birthdays(institute, academic_year, batch_ids, today, *, days_ahead=30, limit=5):
    if not batch_ids or not institute:
        return []
    month_days = _target_month_days(today, days_ahead=days_ahead)
    dob_filter = Q()
    for month, day in month_days:
        dob_filter |= Q(student__date_of_birth__month=month, student__date_of_birth__day=day)

    sessions = list(
        StudentAcademicSession.objects.filter(
            institute=institute,
            academic_year=academic_year,
            status=StudentAcademicSession.Status.ACTIVE,
            student__is_active=True,
            student__date_of_birth__isnull=False,
            enrollments__batch_id__in=batch_ids,
            enrollments__status=StudentEnrollment.Status.ACTIVE,
        )
        .filter(dob_filter)
        .select_related("student", "student__user")
        .only(
            "id",
            "student__id",
            "student__date_of_birth",
            "student__middle_name",
            "student__father_name",
            "student__current_class",
            "student__division",
            "student__user__id",
            "student__user__username",
            "student__user__first_name",
            "student__user__last_name",
        )
        .distinct()
    )
    if not sessions:
        return []

    batch_map = defaultdict(list)
    session_ids = [s.pk for s in sessions]
    for sid, bname in (
        StudentEnrollment.objects.filter(
            academic_session_id__in=session_ids,
            batch_id__in=batch_ids,
            status=StudentEnrollment.Status.ACTIVE,
        )
        .values_list("academic_session_id", "batch__name")
        .order_by("batch__name")
    ):
        if bname and bname not in batch_map[sid]:
            batch_map[sid].append(bname)

    rows = []
    for session in sessions:
        dob = session.student.date_of_birth
        if not dob:
            continue
        bday = _next_birthday(dob, today)
        days_away = (bday - today).days
        if days_away < 0 or days_away > days_ahead:
            continue
        name = get_student_full_name(session.student) or session.student.user.username
        div_label = ", ".join(batch_map.get(session.pk, ())) or (session.student.division or "-")
        rows.append(
            {
                "name": name,
                "initials": _initials(name),
                "division": div_label,
                "date_display": bday.strftime("%d %b"),
                "days_away": days_away,
                "badge_label": (
                    "Today"
                    if days_away == 0
                    else "Tomorrow"
                    if days_away == 1
                    else f"In {days_away}d"
                ),
            }
        )
    rows.sort(key=lambda r: (r["days_away"], r["name"].lower()))
    return rows[:limit]


def _build_quick_actions(user):
    actions = []
    if user_has_features(
        user,
        ("academics.attendance_mark", "academics.attendance_update", "academics.attendance_view"),
    ):
        actions.append(
            {
                "label": "Mark Attendance",
                "icon": "bi-person-check",
                "url": reverse("institute_admin:attendance_list"),
                "primary": True,
            }
        )
    if user_has_features(user, ("academics.homework_create", "academics.homework")):
        actions.append(
            {
                "label": "Assign Homework",
                "icon": "bi-journal-plus",
                "url": reverse("institute_admin:homework_create"),
                "primary": not actions,
            }
        )
    elif user_has_features(
        user,
        ("academics.homework_view", "academics.homework_edit", "academics.homework_update"),
    ):
        actions.append(
            {
                "label": "Homework",
                "icon": "bi-journal-text",
                "url": reverse("institute_admin:homework_list"),
                "primary": not actions,
            }
        )
    if user_has_features(user, ("exams.class_test_create", "exams.setup", "exams.marks_entry")):
        actions.append(
            {
                "label": "New Class Test",
                "icon": "bi-clipboard2-plus",
                "url": reverse("institute_admin:institute_class_test_create"),
                "primary": False,
            }
        )
    if user_has_features(user, ("students.health_view", "students.health_manage")):
        actions.append(
            {
                "label": "Height & Weight",
                "icon": "bi-activity",
                "url": reverse("institute_admin:student_health_records"),
                "primary": False,
            }
        )
    return actions[:3]


def _build_workspace_links(user):
    links = []
    if user_has_features(user, ("academics.classes_view", "academics.classes_create", "academics.classes_update", "academics.classes")):
        links.extend(
            [
                {
                    "label": "Divisions & Timing",
                    "icon": "bi-layers",
                    "url": reverse("institute_admin:batch_list"),
                },
                {
                    "label": "Classes",
                    "icon": "bi-journals",
                    "url": reverse("institute_admin:course_list"),
                },
                {
                    "label": "Subjects",
                    "icon": "bi-book",
                    "url": reverse("institute_admin:subject_list"),
                },
            ]
        )
    if user_has_features(user, ("operations.notices_view", "operations.notices_manage")):
        links.append(
            {
                "label": "Notices",
                "icon": "bi-megaphone",
                "url": reverse("institute_admin:notice_list"),
            }
        )
    if user_has_features(
        user,
        ("students.view", "students.manage", "students.documents", "students.promotion"),
    ):
        links.append(
            {
                "label": "Students",
                "icon": "bi-person-vcard",
                "url": reverse("institute_admin:student_list"),
            }
        )
    return links[:5]


def build_teacher_role_dashboard_context(request, institute, academic_year, today=None):
    """Build classroom-focused, insight-rich, zero-finance context for Teacher-role users on /institute/."""
    user = request.user
    now = timezone.now()
    today = today or timezone.localdate()
    week_end = today + timedelta(days=7)
    two_week_end = today + timedelta(days=14)
    weekday_key = _WEEKDAY_KEYS[today.weekday()]

    teacher_profile = getattr(user, "teacher_profile", None)
    batches, division_scope_label = _resolve_teacher_batches(user, institute, academic_year)
    batch_ids = [b.pk for b in batches]

    can_attendance = user_has_features(
        user,
        ("academics.attendance_view", "academics.attendance_mark", "academics.attendance_update"),
    )
    can_homework = user_has_features(
        user,
        ("academics.homework_view", "academics.homework_create", "academics.homework_edit", "academics.homework_update", "academics.homework_delete", "academics.homework"),
    )
    can_students = user_has_features(
        user,
        ("students.view", "students.manage", "students.documents", "students.promotion"),
    )
    can_class_tests = user_has_features(
        user,
        ("exams.class_test_view", "exams.class_test_create", "exams.class_test_edit", "exams.class_test_marks", "exams.setup", "exams.marks_entry"),
    )
    can_exams = user_has_features(
        user,
        ("exams.exam_view", "exams.exam_create", "exams.exam_edit", "exams.exam_update", "exams.setup", "exams.marks_entry"),
    )
    can_health = user_has_features(user, ("students.health_view", "students.health_manage"))
    can_notices = user_has_features(
        user,
        ("operations.notices_view", "operations.notices_create", "operations.notices_edit", "operations.notices_delete", "operations.notices_manage"),
    )
    can_divisions = user_has_features(
        user,
        ("academics.classes_view", "academics.classes_create", "academics.classes_update", "academics.classes_delete", "academics.classes"),
    )

    # 1. Student counts per division + unique total
    student_count_by_batch = {}
    unique_student_count = 0
    if batch_ids:
        active_enr = StudentEnrollment.objects.filter(
            batch_id__in=batch_ids,
            status=StudentEnrollment.Status.ACTIVE,
            academic_session__status=StudentAcademicSession.Status.ACTIVE,
            student__is_active=True,
        )
        for row in active_enr.values("batch_id").annotate(cnt=Count("academic_session_id", distinct=True)):
            student_count_by_batch[row["batch_id"]] = row["cnt"]
        unique_student_count = active_enr.values("academic_session_id").distinct().count()

    # 2. Overall attendance + today's attendance + last 6 ACTUAL recorded sessions (never dead empty bars!)
    att_today_by_batch = {}
    today_present = 0
    today_absent = 0
    today_late = 0
    today_marked = 0
    overall_att = {"total": 0, "present": 0, "absent": 0, "late": 0}
    overall_rate = 0.0
    recent_sessions = []
    absent_watchlist = []
    last_session_date = None

    if batch_ids:
        att_all_qs = Attendance.objects.filter(batch_id__in=batch_ids)
        ov_agg = att_all_qs.aggregate(
            total=Count("pk"),
            present=Count("pk", filter=Q(status=Attendance.Status.PRESENT)),
            absent=Count("pk", filter=Q(status=Attendance.Status.ABSENT)),
            late=Count("pk", filter=Q(status=Attendance.Status.LATE)),
        )
        overall_att = {k: ov_agg[k] or 0 for k in overall_att}
        overall_rate = round((overall_att["present"] / overall_att["total"]) * 100, 1) if overall_att["total"] else 0.0

        for row in (
            att_all_qs.filter(date=today)
            .values("batch_id")
            .annotate(
                total=Count("pk"),
                present=Count("pk", filter=Q(status=Attendance.Status.PRESENT)),
                absent=Count("pk", filter=Q(status=Attendance.Status.ABSENT)),
                late=Count("pk", filter=Q(status=Attendance.Status.LATE)),
            )
        ):
            att_today_by_batch[row["batch_id"]] = row
            today_marked += row["total"]
            today_present += row["present"]
            today_late += row["late"]
            today_absent += row["absent"]

        # Actual last 6 recorded dates (real insight: e.g. Dec 16, Dec 15, Dec 13!)
        session_rows = list(
            att_all_qs.values("date")
            .annotate(
                total=Count("pk"),
                present=Count("pk", filter=Q(status=Attendance.Status.PRESENT)),
                absent=Count("pk", filter=Q(status=Attendance.Status.ABSENT)),
                late=Count("pk", filter=Q(status=Attendance.Status.LATE)),
            )
            .order_by("-date")[:6]
        )
        for idx, row in enumerate(session_rows):
            total = row["total"] or 0
            p = row["present"] or 0
            a = row["absent"] or 0
            late = row["late"] or 0
            p_pct = round((p / total) * 100, 1) if total else 0
            a_pct = round((a / total) * 100, 1) if total else 0
            l_pct = max(0, round(100 - p_pct - a_pct, 1)) if late else 0
            if idx == 0:
                last_session_date = row["date"]
            recent_sessions.append(
                {
                    "date": row["date"],
                    "day_short": row["date"].strftime("%a"),
                    "date_label": "Today" if row["date"] == today else row["date"].strftime("%d %b"),
                    "total": total,
                    "present": p,
                    "absent": a,
                    "late": late,
                    "rate": p_pct,
                    "p_pct": p_pct,
                    "a_pct": a_pct,
                    "l_pct": l_pct,
                    "is_today": row["date"] == today,
                    "is_latest": idx == 0,
                }
            )

        # Aggregate repeat absentees (Postgres GROUP BY safe)
        absent_qs = (
            att_all_qs.filter(status=Attendance.Status.ABSENT)
            .values(
                "student_id",
                "student__user__first_name",
                "student__user__last_name",
                "student__user__username",
                "batch__name",
            )
            .annotate(absent_count=Count("pk"))
            .order_by("-absent_count", "student__user__first_name", "student_id")[:5]
        )
        for row in absent_qs:
            fname = f"{row['student__user__first_name'] or ''} {row['student__user__last_name'] or ''}".strip()
            name = fname or row["student__user__username"]
            absent_watchlist.append(
                {
                    "student_id": row["student_id"],
                    "name": name,
                    "initials": _initials(name),
                    "division": row["batch__name"] or "-",
                    "absent_count": row["absent_count"],
                    "url": (
                        reverse("institute_admin:student_dashboard", args=[row["student_id"]])
                        if can_students
                        else ""
                    ),
                }
            )

    # Ring gauge shows OVERALL recorded attendance % if today isn't marked yet (no depressing 0%!)
    today_rate = round((today_present / today_marked) * 100, 1) if today_marked else 0.0
    gauge_rate = today_rate if today_marked else overall_rate
    gauge_label = "Today" if today_marked else "Overall Avg"
    ring_circumference = 251.2  # 2 * pi * 40
    ring_dash_offset = round(ring_circumference * (1 - (gauge_rate / 100.0)), 1) if (today_marked or overall_att["total"]) else ring_circumference
    latest_session = recent_sessions[0] if recent_sessions else None

    # 3. Division cards (adaptive layout for 1, 2, or 3+ divisions!)
    division_cards = []
    unmarked_divisions_count = 0
    for batch in batches:
        student_total = student_count_by_batch.get(batch.pk, 0)
        att = att_today_by_batch.get(batch.pk, {})
        marked = att.get("total", 0)
        present = att.get("present", 0)
        absent = att.get("absent", 0)
        late = att.get("late", 0)
        is_marked = marked > 0
        if not is_marked:
            unmarked_divisions_count += 1
        slot_label, _has_slot = _today_slot_for_batch(batch, weekday_key)
        courses = [c.name for c in batch.courses.all()]
        coverage_pct = min(round((marked / student_total) * 100), 100) if student_total else (100 if is_marked else 0)
        present_pct = round((present / marked) * 100) if marked else 0
        division_cards.append(
            {
                "id": batch.pk,
                "name": batch.name,
                "class_names": ", ".join(courses) if courses else "Assigned Division",
                "slot_label": slot_label,
                "student_count": student_total,
                "is_marked": is_marked,
                "marked_count": marked,
                "present_count": present,
                "absent_count": absent,
                "late_count": late,
                "coverage_pct": coverage_pct,
                "present_pct": present_pct,
                "attendance_url": (
                    f"{reverse('institute_admin:attendance_list')}?batch={batch.pk}"
                    if can_attendance
                    else ""
                ),
                "homework_url": (
                    f"{reverse('institute_admin:homework_list')}?batch={batch.pk}"
                    if can_homework
                    else ""
                ),
                "students_url": (
                    f"{reverse('institute_admin:student_list')}?batch={batch.pk}"
                    if can_students
                    else ""
                ),
            }
        )

    # 4. Homework stats & timeline
    hw_stats = {"total": 0, "overdue": 0, "due_soon": 0}
    homework_timeline = []
    if batch_ids:
        hw_qs = Homework.objects.filter(batch_id__in=batch_ids)
        hw_agg = hw_qs.aggregate(
            total=Count("pk"),
            overdue=Count("pk", filter=Q(due_date__lt=today)),
            due_soon=Count("pk", filter=Q(due_date__range=(today, week_end))),
        )
        hw_stats = {k: hw_agg[k] or 0 for k in hw_stats}
        for hw in (
            hw_qs.filter(due_date__lte=two_week_end)
            .select_related("batch", "subject")
            .order_by("due_date", "-created_at")[:5]
        ):
            is_overdue = bool(hw.due_date and hw.due_date < today)
            homework_timeline.append(
                {
                    "kind": "HW",
                    "kind_label": "Homework",
                    "tone": "amber" if not is_overdue else "rose",
                    "title": hw.title,
                    "meta": f"{hw.batch.name}" + (f" · {hw.subject.name}" if hw.subject_id else ""),
                    "date": hw.due_date,
                    "date_badge": (
                        "Overdue"
                        if is_overdue
                        else "Today"
                        if hw.due_date == today
                        else hw.due_date.strftime("%d %b")
                    ),
                    "url": reverse("institute_admin:homework_list") if can_homework else "",
                }
            )

    # 5. Exams (upcoming + draft count)
    exam_stats = {"total": 0, "upcoming": 0, "draft": 0}
    exam_timeline = []
    if batch_ids:
        exam_qs = Exam.objects.filter(batch_id__in=batch_ids)
        ex_agg = exam_qs.aggregate(
            total=Count("pk"),
            upcoming=Count("pk", filter=Q(exam_date__gte=today)),
            draft=Count("pk", filter=Q(is_published=False)),
        )
        exam_stats = {k: ex_agg[k] or 0 for k in exam_stats}
        for exam in (
            exam_qs.filter(exam_date__gte=today, exam_date__lte=two_week_end)
            .select_related("batch", "subject")
            .order_by("exam_date", "pk")[:4]
        ):
            exam_timeline.append(
                {
                    "kind": "EXAM",
                    "kind_label": "Exam",
                    "tone": "indigo",
                    "title": exam.title,
                    "meta": f"{exam.batch.name}" + (f" · {exam.subject.name}" if exam.subject_id else "") + f" · {exam.total_marks}m",
                    "date": exam.exam_date,
                    "date_badge": "Today" if exam.exam_date == today else exam.exam_date.strftime("%d %b"),
                    "url": reverse("institute_admin:institute_exams") if can_exams else "",
                }
            )

    upcoming_timeline = sorted(
        [*exam_timeline, *homework_timeline],
        key=lambda item: (item["date"] or today, 0 if item["kind"] == "EXAM" else 1),
    )[:6]

    # 6. Class tests
    class_test_rows = []
    pending_class_tests = 0
    if can_class_tests or batch_ids:
        ct_filter = Q(institute=institute, academic_year=academic_year)
        if batch_ids:
            ct_filter &= Q(batch_id__in=batch_ids) | Q(teacher=user) | Q(created_by=user)
        else:
            ct_filter &= Q(teacher=user) | Q(created_by=user)
        ct_qs = (
            ClassTest.objects.filter(ct_filter)
            .select_related("course", "batch", "subject")
            .annotate(
                marked_count=Count("marks", filter=Q(marks__is_absent=True) | Q(marks__marks_obtained__isnull=False)),
                avg_marks=Avg("marks__marks_obtained", filter=Q(marks__is_absent=False, marks__marks_obtained__isnull=False)),
            )
            .order_by("-test_date", "-pk")
        )
        for test in ct_qs[:4]:
            expected = student_count_by_batch.get(test.batch_id, 0)
            marked = test.marked_count or 0
            is_complete = expected > 0 and marked >= expected
            if not is_complete:
                pending_class_tests += 1
            pct = min(round((marked / expected) * 100), 100) if expected else (100 if marked else 0)
            avg_val = None
            if test.avg_marks is not None:
                avg_val = f"{Decimal(str(test.avg_marks)):.1f}".rstrip("0").rstrip(".")
            class_test_rows.append(
                {
                    "title": test.title,
                    "class_div": f"{test.course.name} · {test.batch.name}",
                    "subject": test.subject.name if test.subject_id else "General",
                    "test_date": test.test_date,
                    "max_marks": test.max_marks_display,
                    "marked": marked,
                    "expected": expected,
                    "progress_pct": pct,
                    "is_complete": is_complete,
                    "avg_marks": avg_val,
                    "url": (
                        reverse("institute_admin:institute_class_test_marks", args=[test.pk])
                        if can_class_tests
                        else ""
                    ),
                }
            )

    # 7. Health summary (only if authorized)
    health_summary = None
    if can_health:
        sheet_qs = StudentHealthSheet.objects.filter(
            institute=institute,
            academic_year=academic_year,
        )
        if batch_ids:
            sheet_qs = sheet_qs.filter(Q(batch_id__in=batch_ids) | Q(teacher=user) | Q(created_by=user))
        term_counts = sheet_qs.aggregate(
            total=Count("pk"),
            term1=Count("pk", filter=Q(term=StudentHealthRecord.Term.FIRST_TERM)),
            term2=Count("pk", filter=Q(term=StudentHealthRecord.Term.SECOND_TERM)),
        )
        health_summary = {
            "total": term_counts["total"] or 0,
            "term1": term_counts["term1"] or 0,
            "term2": term_counts["term2"] or 0,
            "url": reverse("institute_admin:student_health_records"),
        }

    # 8. Focused action queue (concise, zero duplicate noise!)
    action_items = []
    if unmarked_divisions_count > 0:
        action_items.append(
            {
                "tone": "amber",
                "icon": "bi-calendar-check",
                "title": f"Mark today's attendance ({unmarked_divisions_count} division{'s' if unmarked_divisions_count != 1 else ''})",
                "cta": "Mark",
                "url": reverse("institute_admin:attendance_list") if can_attendance else "",
            }
        )
    if hw_stats["overdue"] > 0:
        action_items.append(
            {
                "tone": "rose",
                "icon": "bi-journal-x",
                "title": f"Review {hw_stats['overdue']} overdue homework item{'s' if hw_stats['overdue'] != 1 else ''}",
                "cta": "Review",
                "url": reverse("institute_admin:homework_list") if can_homework else "",
            }
        )
    if pending_class_tests > 0 and can_class_tests:
        action_items.append(
            {
                "tone": "indigo",
                "icon": "bi-pencil-square",
                "title": f"Finish marks for {pending_class_tests} class test{'s' if pending_class_tests != 1 else ''}",
                "cta": "Enter",
                "url": reverse("institute_admin:institute_class_tests"),
            }
        )
    if exam_stats["draft"] > 0 and can_exams:
        action_items.append(
            {
                "tone": "sky",
                "icon": "bi-file-earmark-text",
                "title": f"{exam_stats['draft']} draft exam{'s' if exam_stats['draft'] != 1 else ''} awaiting publish",
                "cta": "Open",
                "url": reverse("institute_admin:institute_exams"),
            }
        )

    # 9. Notices
    recent_notices = list(
        Notice.objects.filter(
            institute=institute,
            is_published=True,
            audience__in=[Notice.Audience.EVERYONE, Notice.Audience.TEACHERS],
        )
        .filter(Q(academic_year=academic_year) | Q(academic_year__isnull=True))
        .filter(Q(publish_at__isnull=True) | Q(publish_at__lte=now))
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gte=now))
        .only("id", "title", "message", "category", "priority", "pin_on_top", "created_at")
        .order_by("-pin_on_top", "-publish_at", "-created_at", "-pk")[:4]
    )

    # 10. Birthdays in next 30 days (surfaces Krisha Chavan TODAY!)
    upcoming_birthdays = _build_division_birthdays(
        institute,
        academic_year,
        batch_ids,
        today,
        days_ahead=30,
        limit=5,
    )
    spotlight_birthday = upcoming_birthdays[0] if upcoming_birthdays else None

    display_name = (user.first_name or user.get_full_name() or user.username).strip()
    total_pending_actions = len(action_items)

    return {
        "is_teacher_dashboard": True,
        "institute": institute,
        "selected_academic_year": academic_year,
        "today": today,
        "weekday_label": today.strftime("%A"),
        "greeting": _greeting_for_now(now),
        "teacher_display_name": display_name,
        "teacher_role_label": user_role_display(user),
        "teacher_employee_id": (teacher_profile.employee_id if teacher_profile else "") or "",
        "teacher_specialization": (teacher_profile.specialization if teacher_profile else "") or "",
        "division_scope_label": division_scope_label,
        "division_count": len(batches),
        "unique_student_count": unique_student_count,
        "today_marked_count": today_marked,
        "today_present_count": today_present,
        "today_absent_count": today_absent,
        "today_late_count": today_late,
        "unmarked_divisions_count": unmarked_divisions_count,
        "overall_att": overall_att,
        "overall_rate": overall_rate,
        "gauge_rate": gauge_rate,
        "gauge_label": gauge_label,
        "ring_circumference": ring_circumference,
        "ring_dash_offset": ring_dash_offset,
        "recent_sessions": recent_sessions,
        "latest_session": latest_session,
        "last_session_date": last_session_date,
        "absent_watchlist": absent_watchlist,
        "hw_stats": hw_stats,
        "exam_stats": exam_stats,
        "pending_class_tests": pending_class_tests,
        "total_pending_actions": total_pending_actions,
        "quick_actions": _build_quick_actions(user),
        "workspace_links": _build_workspace_links(user),
        "division_cards": division_cards,
        "action_items": action_items,
        "upcoming_timeline": upcoming_timeline,
        "class_test_rows": class_test_rows,
        "class_test_count": len(class_test_rows),
        "health_summary": health_summary,
        "recent_notices": recent_notices,
        "upcoming_birthdays": upcoming_birthdays,
        "spotlight_birthday": spotlight_birthday,
        "can_attendance": can_attendance,
        "can_homework": can_homework,
        "can_class_tests": can_class_tests,
        "can_exams": can_exams,
        "can_health": can_health,
        "can_notices": can_notices,
        "can_divisions": can_divisions,
        "can_students": can_students,
    }
