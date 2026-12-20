from datetime import date, timedelta

from django.core.cache import cache
from django.db.models import Case, IntegerField, Q, Value, When, prefetch_related_objects
from django.utils import timezone

from institute_admin.models import Notice
from student_parent.full_name import get_student_full_name
from student_parent.models import StudentAcademicSession, StudentEnrollment
from super_admin.models import PlatformNotification, UserProfile

BIRTHDAY_CACHE_TTL = 120
NOTICE_CACHE_TTL = 60


def get_greeting(now=None):
    local_now = timezone.localtime(now) if now else timezone.localtime()
    hour = local_now.hour
    if hour < 12:
        return "Good Morning"
    if hour < 17:
        return "Good Afternoon"
    return "Good Evening"


def _birthday_in_year(dob, year):
    """Return birthday date in `year`, mapping Feb 29 to Feb 28 on non-leap years."""
    try:
        return date(year, dob.month, dob.day)
    except ValueError:
        return date(year, 2, 28)


def _next_birthday_from(dob, today):
    candidate = _birthday_in_year(dob, today.year)
    if candidate < today:
        candidate = _birthday_in_year(dob, today.year + 1)
    return candidate


def _target_month_days(today, upcoming_days):
    """Compute exact (month, day) tuples inside [today, today + upcoming_days] (incl. Feb 29 fallback)."""
    pairs = set()
    for offset in range(upcoming_days + 1):
        day = today + timedelta(days=offset)
        pairs.add((day.month, day.day))
        # On non-leap years, Feb 29 birthdays are celebrated on Feb 28.
        if day.month == 2 and day.day == 28:
            try:
                date(day.year, 2, 29)
            except ValueError:
                pairs.add((2, 29))
    return sorted(pairs)


def _resolve_class_division(session):
    enrollments = [
        enr for enr in session.enrollments.all()
        if enr.status == StudentEnrollment.Status.ACTIVE
    ]
    if not enrollments:
        cls_name = (session.student.current_class or "").strip()
        div_name = (session.student.division or "").strip()
        return cls_name or "-", div_name or "-"

    chosen = enrollments[0]
    course_names = [c.name for c in chosen.courses.all()]
    if not course_names:
        course_names = [c.name for c in chosen.batch.courses.all()]
    cls_name = ", ".join(course_names) if course_names else (session.student.current_class or "-")
    div_name = chosen.batch.name or (session.student.division or "-")
    return cls_name, div_name


def _initials_for_name(name):
    parts = [p for p in str(name or "").split() if p]
    if not parts:
        return "S"
    if len(parts) == 1:
        return parts[0][:2].upper()
    return (parts[0][0] + parts[-1][0]).upper()


def get_school_birthdays(institute, academic_year, *, today=None, upcoming_days=7, use_cache=False):
    """Return birthdays for ALL active students using SQL-side (month, day) filtering."""
    empty = {"today": [], "tomorrow": [], "upcoming": [], "total_week": 0}
    if not institute:
        return empty

    today = today or timezone.localdate()
    cache_key = None
    if use_cache:
        cache_key = f"ucm_home_bdays:{institute.pk}:{getattr(academic_year, 'pk', 0)}:{today.isoformat()}:{upcoming_days}"
        cached = cache.get(cache_key)
        if cached is not None:
            return cached

    month_days = _target_month_days(today, upcoming_days)
    dob_filter = Q()
    for month, day in month_days:
        dob_filter |= Q(student__date_of_birth__month=month, student__date_of_birth__day=day)

    base_qs = (
        StudentAcademicSession.objects.filter(
            institute=institute,
            status=StudentAcademicSession.Status.ACTIVE,
            student__is_active=True,
            student__date_of_birth__isnull=False,
        )
        .filter(dob_filter)
        .select_related("student", "student__user")
        .only(
            "id",
            "admission_number",
            "student__id",
            "student__date_of_birth",
            "student__middle_name",
            "student__father_name",
            "student__current_class",
            "student__division",
            "student__profile_image",
            "student__user__id",
            "student__user__username",
            "student__user__first_name",
            "student__user__last_name",
        )
    )
    if academic_year:
        base_qs = base_qs.filter(academic_year=academic_year)

    matched_sessions = list(base_qs)
    if not matched_sessions:
        if cache_key:
            cache.set(cache_key, empty, BIRTHDAY_CACHE_TTL)
        return empty

    # Only prefetch enrollments/batches/courses for the matched birthday students (tiny set!).
    prefetch_related_objects(
        matched_sessions,
        "enrollments__batch",
        "enrollments__courses",
        "enrollments__batch__courses",
    )
    sessions = matched_sessions

    today_list = []
    tomorrow_list = []
    upcoming_list = []

    for session in sessions:
        student = session.student
        dob = student.date_of_birth
        if not dob:
            continue
        next_bday = _next_birthday_from(dob, today)
        days_away = (next_bday - today).days
        if days_away < 0 or days_away > upcoming_days:
            continue

        full_name = get_student_full_name(student) or student.user.username
        class_label, division_label = _resolve_class_division(session)
        age_turning = next_bday.year - dob.year
        photo_url = ""
        if student.profile_image:
            try:
                photo_url = student.profile_image.url
            except ValueError:
                photo_url = ""

        item = {
            "student_id": student.pk,
            "name": full_name,
            "initials": _initials_for_name(full_name),
            "photo_url": photo_url,
            "admission_number": session.admission_number,
            "birth_date": dob,
            "birthday_date": next_bday,
            "days_away": days_away,
            "age_turning": age_turning if age_turning > 0 else None,
            "class_label": class_label,
            "division_label": division_label,
            "class_division_display": (
                f"{class_label} - {division_label}"
                if division_label and division_label != "-"
                else class_label
            ),
        }
        if days_away == 0:
            today_list.append(item)
        elif days_away == 1:
            tomorrow_list.append(item)
        else:
            upcoming_list.append(item)

    sort_key = lambda row: (
        row["days_away"],
        row["class_label"].lower(),
        row["division_label"].lower(),
        row["name"].lower(),
    )
    today_list.sort(key=sort_key)
    tomorrow_list.sort(key=sort_key)
    upcoming_list.sort(key=sort_key)

    result = {
        "today": today_list,
        "tomorrow": tomorrow_list,
        "upcoming": upcoming_list,
        "total_week": len(today_list) + len(tomorrow_list) + len(upcoming_list),
    }
    if cache_key:
        cache.set(cache_key, result, BIRTHDAY_CACHE_TTL)
    return result


def get_visible_platform_notifications(user, institute, *, now=None, limit=40):
    """Return active developer-managed notifications matching this institute and user role."""
    if not institute or not user or not getattr(user, "is_authenticated", False):
        return []

    now = now or timezone.now()
    profile = getattr(user, "profile", None)
    role = profile.role if profile else None

    role_filter = Q(target_roles=PlatformNotification.TargetRole.ALL)
    if role == UserProfile.Role.TEACHER:
        role_filter |= Q(target_roles=PlatformNotification.TargetRole.TEACHERS)
    else:
        role_filter |= Q(target_roles=PlatformNotification.TargetRole.ADMIN_STAFF)

    qs = (
        PlatformNotification.objects.filter(is_active=True)
        .filter(Q(publish_at__isnull=True) | Q(publish_at__lte=now))
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
        .filter(
            Q(target_institute_type=PlatformNotification.TargetInstituteType.ALL)
            | Q(target_institute_type=institute.institute_type)
        )
        .filter(Q(target_institutes__isnull=True) | Q(target_institutes=institute))
        .filter(role_filter)
        .only(
            "id",
            "title",
            "category",
            "priority",
            "summary",
            "body",
            "attachment",
            "external_url",
            "is_pinned",
            "publish_at",
            "created_at",
        )
        .annotate(
            priority_rank=Case(
                When(priority=PlatformNotification.Priority.URGENT, then=Value(0)),
                When(priority=PlatformNotification.Priority.IMPORTANT, then=Value(1)),
                default=Value(2),
                output_field=IntegerField(),
            )
        )
        .distinct()
        .order_by("-is_pinned", "priority_rank", "-publish_at", "-created_at", "-pk")
    )
    return list(qs[:limit])


def get_recent_school_notices(institute, academic_year, user, *, now=None, limit=4, use_cache=False):
    """Return latest active internal notices published by the school."""
    if not institute:
        return []
    now = now or timezone.now()
    profile = getattr(user, "profile", None)
    role = profile.role if profile else None
    role_bucket = "teacher" if role == UserProfile.Role.TEACHER else "staff"

    cache_key = None
    if use_cache:
        cache_key = f"ucm_home_notices:{institute.pk}:{getattr(academic_year, 'pk', 0)}:{role_bucket}:{limit}"
        cached = cache.get(cache_key)
        if cached is not None:
            return cached

    qs = (
        Notice.objects.filter(institute=institute, is_published=True)
        .filter(Q(publish_at__isnull=True) | Q(publish_at__lte=now))
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
        .only("id", "title", "message", "category", "pin_on_top", "publish_at", "created_at")
        .order_by("-pin_on_top", "-publish_at", "-created_at", "-pk")
    )
    if academic_year:
        qs = qs.filter(Q(academic_year=academic_year) | Q(academic_year__isnull=True))
    if role == UserProfile.Role.TEACHER:
        qs = qs.filter(audience__in=[Notice.Audience.EVERYONE, Notice.Audience.TEACHERS])

    items = list(qs[:limit])
    if cache_key:
        cache.set(cache_key, items, NOTICE_CACHE_TTL)
    return items


def serialize_home_payload(
    *,
    notifications,
    birthdays,
    school_notices,
    subscription_warning=None,
    billing_url="/institute/billing/",
):
    """Serialize /home background JSON payload cleanly."""
    category_tabs = [
        ("ALL", "All"),
        (PlatformNotification.Category.BOARD_NOTIFICATION, "Board"),
        (PlatformNotification.Category.GOV_GR, "Gov GR"),
        (PlatformNotification.Category.PRODUCT_UPDATE, "Updates"),
        (PlatformNotification.Category.MAINTENANCE, "Maintenance"),
        (PlatformNotification.Category.HOLIDAY_ALERT, "Holidays"),
        (PlatformNotification.Category.GENERAL, "General"),
    ]
    available = {n.category for n in notifications}
    tabs = [
        {"code": code, "label": label}
        for code, label in category_tabs
        if code == "ALL" or code in available
    ]

    notif_items = []
    urgent_item = None
    for n in notifications:
        pdf_url = ""
        if n.attachment:
            try:
                pdf_url = n.attachment.url
            except ValueError:
                pdf_url = ""
        entry = {
            "id": n.pk,
            "title": n.title,
            "category": n.category,
            "category_display": n.get_category_display(),
            "priority": n.priority,
            "is_pinned": n.is_pinned,
            "summary": n.summary or "",
            "body": n.body or "",
            "pdf_url": pdf_url,
            "external_url": n.external_url or "",
            "date_display": timezone.localtime(n.display_date).strftime("%d %b %Y") if n.display_date else "",
        }
        notif_items.append(entry)
        if urgent_item is None and n.priority == PlatformNotification.Priority.URGENT:
            urgent_item = entry

    def _ser_bday(row):
        return {
            "name": row["name"],
            "initials": row["initials"],
            "photo_url": row["photo_url"],
            "class_division": row["class_division_display"],
            "date_display": row["birthday_date"].strftime("%d %b"),
            "days_away": row["days_away"],
            "age_turning": row["age_turning"],
        }

    notice_items = [
        {
            "title": s.title,
            "message": (s.message[:140] + "...") if len(s.message or "") > 140 else (s.message or ""),
            "category_display": s.get_category_display(),
            "date_display": timezone.localtime(s.created_at).strftime("%d %b %Y") if s.created_at else "",
        }
        for s in school_notices
    ]

    sub_payload = None
    if subscription_warning:
        sub_payload = {
            "title": subscription_warning.get("title") or "Subscription Renewal Reminder",
            "message": subscription_warning.get("message") or "",
            "billing_url": billing_url,
        }

    return {
        "notifications": notif_items,
        "urgent_notification": urgent_item,
        "category_tabs": tabs,
        "birthdays": {
            "today": [_ser_bday(r) for r in birthdays["today"]],
            "tomorrow": [_ser_bday(r) for r in birthdays["tomorrow"]],
            "upcoming": [_ser_bday(r) for r in birthdays["upcoming"]],
            "total_week": birthdays["total_week"],
        },
        "school_notices": notice_items,
        "subscription_warning": sub_payload,
    }
