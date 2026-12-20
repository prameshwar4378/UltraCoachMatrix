import re
from collections import defaultdict

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.db.models import Count, Exists, Max, OuterRef, Q, Value
from django.db.models.functions import Concat

from student_parent.models import (
    GuardianProfile,
    StudentAcademicSession,
    StudentEnrollment,
    StudentProfile,
)

from .lookup_cache import get_cached_batch_course_data


_SPACE_RE = re.compile(r"\s+")

_STATUS_LABELS = dict(StudentAcademicSession.Status.choices)


def _search_cache_timeout():
    return int(getattr(settings, "STUDENT_SEARCH_CACHE_TIMEOUT", getattr(settings, "LOOKUP_CACHE_TIMEOUT", 180)))


def _max_index_rows():
    return int(getattr(settings, "STUDENT_SEARCH_INDEX_MAX_ROWS", 35000))


def _version_key(institute_id, academic_year_id=None):
    return f"student-search-ver:v1:{institute_id}:{academic_year_id or 'all'}"


def _index_cache_key(institute_id, academic_year_id=None, version=1):
    return f"student-search-idx:v1:{institute_id}:{academic_year_id or 'all'}:v{version}"


def _get_cache_version(institute_id, academic_year_id=None):
    version = cache.get(_version_key(institute_id, academic_year_id))
    return int(version) if version else 1


def invalidate_student_search_index(institute_id, academic_year_id=None):
    """Bump index version keys without touching student models or database schema."""
    if not institute_id:
        return
    keys = [_version_key(institute_id, None)]
    if academic_year_id:
        keys.append(_version_key(institute_id, academic_year_id))
    for key in keys:
        try:
            cache.incr(key)
        except Exception:
            current = cache.get(key) or 1
            cache.set(key, int(current) + 1, timeout=_search_cache_timeout() * 4)


def _scope_fingerprint(institute_id, academic_year_id=None):
    session_qs = StudentAcademicSession.objects.filter(institute_id=institute_id)
    enrollment_qs = StudentEnrollment.objects.filter(academic_session__institute_id=institute_id)
    if academic_year_id:
        session_qs = session_qs.filter(academic_year_id=academic_year_id)
        enrollment_qs = enrollment_qs.filter(academic_session__academic_year_id=academic_year_id)
    s_stats = session_qs.aggregate(total=Count("pk"), max_pk=Max("pk"))
    e_stats = enrollment_qs.aggregate(total=Count("pk"), max_pk=Max("pk"))
    return (
        int(s_stats.get("total") or 0),
        int(s_stats.get("max_pk") or 0),
        int(e_stats.get("total") or 0),
        int(e_stats.get("max_pk") or 0),
    )


def _format_full_name(first_name, middle_name, father_name, last_name, username):
    first = (first_name or "").strip()
    middle = (middle_name or father_name or "").strip()
    last = (last_name or "").strip()
    full_name = " ".join(part for part in (first, middle, last) if part)
    if not full_name:
        full_name = " ".join(part for part in (first, last) if part)
    return full_name or (username or "").strip()


def _format_class_division(batch_names, courses_by_batch, current_class, division, admission_class):
    labels = []
    seen = set()
    for batch_id, batch_name in batch_names:
        course_names = [
            str(course.get("name") or "").strip()
            for course in courses_by_batch.get(str(batch_id), [])
            if str(course.get("name") or "").strip()
        ]
        if course_names and batch_name:
            label = f"{', '.join(course_names)} - {batch_name}"
        else:
            label = batch_name or ", ".join(course_names)
        if label and label not in seen:
            seen.add(label)
            labels.append(label)
    if labels:
        return ", ".join(labels)
    fallback_parts = [p.strip() for p in (current_class or admission_class, division) if p and p.strip()]
    return " - ".join(fallback_parts)


def _build_student_search_index(institute_id, academic_year_id=None):
    """Build compact searchable tuples via flat values queries (zero model hydration)."""
    session_qs = StudentAcademicSession.objects.filter(institute_id=institute_id)
    if academic_year_id:
        session_qs = session_qs.filter(academic_year_id=academic_year_id)

    rows = list(
        session_qs.values_list(
            "pk",
            "student_id",
            "admission_number",
            "status",
            "student__roll_number",
            "student__is_active",
            "student__user__first_name",
            "student__middle_name",
            "student__user__last_name",
            "student__user__username",
            "student__user__email",
            "student__user__profile__phone",
            "student__father_name",
            "student__father_mobile_number",
            "student__mother_name",
            "student__mother_mobile_number",
            "student__current_class",
            "student__division",
            "student__admission_class",
        ).order_by(
            "admission_number",
            "student__user__first_name",
            "student__user__username",
            "pk",
        )
    )
    if not rows:
        return []

    enroll_qs = (
        StudentEnrollment.objects.filter(academic_session__institute_id=institute_id)
        .exclude(status=StudentEnrollment.Status.CANCELLED)
    )
    if academic_year_id:
        enroll_qs = enroll_qs.filter(academic_session__academic_year_id=academic_year_id)

    session_batches = defaultdict(list)
    for sess_id, batch_id, batch_name in enroll_qs.values_list(
        "academic_session_id", "batch_id", "batch__name"
    ):
        if batch_id:
            session_batches[sess_id].append((batch_id, (batch_name or "").strip()))

    courses_by_batch = get_cached_batch_course_data(institute_id, academic_year_id)

    guardian_map = defaultdict(list)
    for stud_id, g_name, g_phone, is_primary in GuardianProfile.objects.filter(
        student__institute_id=institute_id
    ).values_list("student_id", "name", "phone", "is_primary").order_by("-is_primary", "pk"):
        guardian_map[stud_id].append(((g_name or "").strip(), (g_phone or "").strip()))

    entries = []
    for (
        session_id,
        student_id,
        admission_number,
        status,
        roll_number,
        student_is_active,
        first_name,
        middle_name,
        last_name,
        username,
        email,
        user_phone,
        father_name,
        father_mobile,
        mother_name,
        mother_mobile,
        current_class,
        division,
        admission_class,
    ) in rows:
        adm = (admission_number or "").strip()
        roll = (roll_number or "").strip()
        uname = (username or "").strip()
        full_name = _format_full_name(first_name, middle_name, father_name, last_name, uname)
        first_last = " ".join(p for p in ((first_name or "").strip(), (last_name or "").strip()) if p)

        batches_for_session = session_batches.get(session_id, [])
        batch_ids = tuple(b_id for b_id, _b_name in batches_for_session)
        course_ids_list = []
        for b_id, _b_name in batches_for_session:
            for c_item in courses_by_batch.get(str(b_id), []):
                try:
                    cid = int(c_item["id"])
                except (KeyError, TypeError, ValueError):
                    continue
                if cid not in course_ids_list:
                    course_ids_list.append(cid)
        course_ids = tuple(course_ids_list)

        class_div = _format_class_division(
            batches_for_session,
            courses_by_batch,
            current_class,
            division,
            admission_class,
        )

        guardians = guardian_map.get(student_id, [])
        primary_guardian_name = guardians[0][0] if guardians else (father_name or mother_name or "").strip()
        primary_phone = (
            (user_phone or "").strip()
            or (guardians[0][1] if guardians and guardians[0][1] else "")
            or (father_mobile or mother_mobile or "").strip()
        )
        all_phones = " ".join(
            p
            for p in (
                [(user_phone or "").strip(), (father_mobile or "").strip(), (mother_mobile or "").strip()]
                + [g_phone for _gn, g_phone in guardians if g_phone]
            )
            if p
        ).lower()

        guardian_search = " ".join(g_name for g_name, _gp in guardians if g_name)
        is_row_active = bool(status == StudentAcademicSession.Status.ACTIVE and student_is_active)

        haystack_parts = [
            adm,
            roll,
            full_name,
            first_last,
            uname,
            (email or "").strip(),
            all_phones,
            (father_name or "").strip(),
            (mother_name or "").strip(),
            guardian_search,
            class_div,
        ]
        haystack_lc = " ".join(part for part in haystack_parts if part).lower()

        entries.append(
            (
                student_id,               # 0
                session_id,               # 1
                adm,                      # 2
                full_name,                # 3
                uname,                    # 4
                roll,                     # 5
                primary_phone,            # 6
                primary_guardian_name,    # 7
                class_div,                # 8
                status,                   # 9
                is_row_active,            # 10
                batch_ids,                # 11
                course_ids,               # 12
                adm.lower(),              # 13
                roll.lower(),             # 14
                full_name.lower(),        # 15
                uname.lower(),            # 16
                all_phones,               # 17
                haystack_lc,              # 18
            )
        )
    return entries


def _load_or_build_index(institute_id, academic_year_id=None, use_cache=True):
    fingerprint = _scope_fingerprint(institute_id, academic_year_id)
    if fingerprint[0] > _max_index_rows():
        return None  # Fallback to direct pruned SQL for extreme >35k-student single-session tenants

    if not use_cache:
        return _build_student_search_index(institute_id, academic_year_id)

    version = _get_cache_version(institute_id, academic_year_id)
    cache_key = _index_cache_key(institute_id, academic_year_id, version)
    cached_payload = cache.get(cache_key)
    if cached_payload and cached_payload.get("fingerprint") == fingerprint:
        return cached_payload["entries"]

    entries = _build_student_search_index(institute_id, academic_year_id)
    cache.set(
        cache_key,
        {"fingerprint": fingerprint, "entries": entries},
        timeout=_search_cache_timeout(),
    )
    return entries


def _entry_to_result(entry):
    student_id = entry[0]
    session_id = entry[1]
    adm = entry[2]
    full_name = entry[3]
    uname = entry[4]
    roll = entry[5]
    phone = entry[6]
    guardian_name = entry[7]
    class_div = entry[8]
    status = entry[9]
    is_row_active = entry[10]

    meta_parts = [f"Admission: {adm}", f"Username: {uname}"]
    if phone:
        meta_parts.append(f"Phone: {phone}")

    return {
        "id": student_id,
        "student_id": student_id,
        "session_id": session_id,
        "text": f"{adm} - {full_name}",
        "name": full_name,
        "admission_number": adm,
        "roll_number": roll,
        "username": uname,
        "phone": phone,
        "guardian_name": guardian_name,
        "class_division": class_div,
        "status": status,
        "status_label": _STATUS_LABELS.get(status, status) if is_row_active else (_STATUS_LABELS.get(status, "Inactive")),
        "is_active": is_row_active,
        "meta": " | ".join(meta_parts),
    }


def _sql_fallback_search(
    institute_id,
    *,
    query,
    academic_year_id=None,
    batch_id=None,
    course_id=None,
    status_filter="",
    allowed_batch_ids=None,
    limit=20,
):
    sessions = StudentAcademicSession.objects.filter(institute_id=institute_id)
    if academic_year_id:
        sessions = sessions.filter(academic_year_id=academic_year_id)
    if batch_id:
        sessions = sessions.filter(enrollments__batch_id=batch_id)
    if course_id:
        sessions = sessions.filter(enrollments__courses__id=course_id)
    if allowed_batch_ids is not None:
        if not allowed_batch_ids:
            return {"items": [], "total_matches": 0, "has_more": False}
        sessions = sessions.filter(enrollments__batch_id__in=allowed_batch_ids)
    if status_filter == "active":
        sessions = sessions.filter(status=StudentAcademicSession.Status.ACTIVE, student__is_active=True)
    elif status_filter == "inactive":
        sessions = sessions.exclude(status=StudentAcademicSession.Status.ACTIVE, student__is_active=True)

    sessions = sessions.annotate(
        student_full_name=Concat("student__user__first_name", Value(" "), "student__user__last_name"),
        student_full_name_with_middle=Concat(
            "student__user__first_name",
            Value(" "),
            "student__middle_name",
            Value(" "),
            "student__user__last_name",
        ),
    )

    def _token_q(tok):
        guardian_exists = Exists(
            GuardianProfile.objects.filter(student_id=OuterRef("student_id")).filter(
                Q(name__icontains=tok) | Q(phone__icontains=tok)
            )
        )
        return (
            Q(admission_number__icontains=tok)
            | Q(student__roll_number__icontains=tok)
            | Q(student__user__first_name__icontains=tok)
            | Q(student__middle_name__icontains=tok)
            | Q(student__user__last_name__icontains=tok)
            | Q(student__user__username__icontains=tok)
            | Q(student__user__email__icontains=tok)
            | Q(student__user__profile__phone__icontains=tok)
            | Q(student__father_name__icontains=tok)
            | Q(student__father_mobile_number__icontains=tok)
            | Q(student__mother_name__icontains=tok)
            | Q(student__mother_mobile_number__icontains=tok)
            | guardian_exists
        )

    search_filter = (
        _token_q(query)
        | Q(student_full_name__icontains=query)
        | Q(student_full_name_with_middle__icontains=query)
    )
    tokens = [tok for tok in _SPACE_RE.split(query) if tok]
    if len(tokens) > 1:
        combined = Q()
        for tok in tokens:
            combined &= _token_q(tok)
        search_filter |= combined

    matched_qs = (
        sessions.filter(search_filter)
        .distinct()
        .order_by("admission_number", "student__user__first_name", "student__user__username", "pk")
    )

    rows = list(
        matched_qs.values_list(
            "pk",
            "student_id",
            "admission_number",
            "status",
            "student__roll_number",
            "student__is_active",
            "student__user__first_name",
            "student__middle_name",
            "student__user__last_name",
            "student__user__username",
            "student__user__profile__phone",
            "student__father_name",
            "student__father_mobile_number",
            "student__mother_mobile_number",
            "student__current_class",
            "student__division",
            "student__admission_class",
        )[: limit + 1]
    )
    has_more = len(rows) > limit
    rows = rows[:limit]
    session_ids = [r[0] for r in rows]
    student_ids = [r[1] for r in rows]

    session_batches = defaultdict(list)
    if session_ids:
        for sess_id, b_id, b_name in (
            StudentEnrollment.objects.filter(academic_session_id__in=session_ids)
            .exclude(status=StudentEnrollment.Status.CANCELLED)
            .values_list("academic_session_id", "batch_id", "batch__name")
        ):
            if b_id:
                session_batches[sess_id].append((b_id, (b_name or "").strip()))

    courses_by_batch = get_cached_batch_course_data(institute_id, academic_year_id)
    guardian_map = {}
    if student_ids:
        for s_id, g_name, g_phone in (
            GuardianProfile.objects.filter(student_id__in=student_ids)
            .values_list("student_id", "name", "phone")
            .order_by("-is_primary", "pk")
        ):
            guardian_map.setdefault(s_id, ((g_name or "").strip(), (g_phone or "").strip()))

    items = []
    for (
        sess_id,
        stud_id,
        adm,
        status,
        roll,
        stud_active,
        fn,
        mn,
        ln,
        uname,
        uphone,
        fname,
        fphone,
        mphone,
        ccls,
        div,
        acls,
    ) in rows:
        full_name = _format_full_name(fn, mn, fname, ln, uname)
        g_name, g_phone = guardian_map.get(stud_id, ("", ""))
        phone = (uphone or "").strip() or g_phone or (fphone or mphone or "").strip()
        class_div = _format_class_division(session_batches.get(sess_id, []), courses_by_batch, ccls, div, acls)
        is_row_active = bool(status == StudentAcademicSession.Status.ACTIVE and stud_active)
        meta_parts = [f"Admission: {adm}", f"Username: {uname}"]
        if phone:
            meta_parts.append(f"Phone: {phone}")
        items.append(
            {
                "id": stud_id,
                "student_id": stud_id,
                "session_id": sess_id,
                "text": f"{adm} - {full_name}",
                "name": full_name,
                "admission_number": adm,
                "roll_number": (roll or "").strip(),
                "username": uname,
                "phone": phone,
                "guardian_name": g_name or (fname or "").strip(),
                "class_division": class_div,
                "status": status,
                "status_label": _STATUS_LABELS.get(status, status),
                "is_active": is_row_active,
                "meta": " | ".join(meta_parts),
            }
        )
    return {
        "items": items,
        "total_matches": len(items) + (1 if has_more else 0),
        "has_more": has_more,
    }


def search_students(
    institute_id,
    *,
    query,
    academic_year_id=None,
    batch_id=None,
    course_id=None,
    status_filter="",
    allowed_batch_ids=None,
    limit=20,
    min_length=2,
    use_cache=None,
):
    q_raw = (query or "").strip()
    if len(q_raw) < min_length or not institute_id:
        return {"items": [], "total_matches": 0, "has_more": False}

    effective_use_cache = (not connection.in_atomic_block) if use_cache is None else bool(use_cache)
    index_entries = _load_or_build_index(institute_id, academic_year_id, use_cache=effective_use_cache)
    if index_entries is None:
        return _sql_fallback_search(
            institute_id,
            query=q_raw,
            academic_year_id=academic_year_id,
            batch_id=batch_id,
            course_id=course_id,
            status_filter=status_filter,
            allowed_batch_ids=allowed_batch_ids,
            limit=limit,
        )

    q_lc = q_raw.lower()
    tokens = [tok for tok in _SPACE_RE.split(q_lc) if tok]
    if not tokens:
        return {"items": [], "total_matches": 0, "has_more": False}

    batch_int = None
    if batch_id not in (None, ""):
        try:
            batch_int = int(batch_id)
        except (TypeError, ValueError):
            return {"items": [], "total_matches": 0, "has_more": False}

    course_int = None
    if course_id not in (None, ""):
        try:
            course_int = int(course_id)
        except (TypeError, ValueError):
            return {"items": [], "total_matches": 0, "has_more": False}

    allowed_set = set(allowed_batch_ids) if allowed_batch_ids is not None else None
    first_token = tokens[0]

    matches = []
    for entry in index_entries:
        if batch_int is not None and batch_int not in entry[11]:
            continue
        if course_int is not None and course_int not in entry[12]:
            continue
        if allowed_set is not None and not allowed_set.intersection(entry[11]):
            continue
        if status_filter == "active" and not entry[10]:
            continue
        if status_filter == "inactive" and entry[10]:
            continue

        hay = entry[18]
        matched = True
        for tok in tokens:
            if tok not in hay:
                matched = False
                break
        if not matched:
            continue

        adm_lc = entry[13]
        roll_lc = entry[14]
        name_lc = entry[15]
        phones_lc = entry[17]

        if adm_lc == q_lc or (roll_lc and roll_lc == q_lc):
            rank = 0
        elif adm_lc.startswith(q_lc) or (roll_lc and roll_lc.startswith(q_lc)):
            rank = 1
        elif name_lc.startswith(q_lc) or f" {first_token}" in f" {name_lc}":
            rank = 2
        elif q_lc in phones_lc:
            rank = 3
        else:
            rank = 4

        matches.append(((rank, 0 if entry[10] else 1, adm_lc, name_lc, entry[0]), entry))

    total_matches = len(matches)
    if not total_matches:
        return {"items": [], "total_matches": 0, "has_more": False}

    matches.sort(key=lambda pair: pair[0])
    top = matches[:limit]
    return {
        "items": [_entry_to_result(entry) for _sort_key, entry in top],
        "total_matches": total_matches,
        "has_more": total_matches > limit,
    }
