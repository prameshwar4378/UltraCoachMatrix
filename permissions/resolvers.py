"""Effective feature permission resolvers and query helpers."""

from django.core.exceptions import ObjectDoesNotExist

from .registry import (
    ALL_FEATURE_KEYS,
    FEATURE_LABELS,
    INSTITUTE_PANEL_FEATURE_KEYS,
    LEGACY_ACCOUNTANT_FEATURES,
    LEGACY_TEACHER_FEATURES,
    TEACHER_PORTAL_OPTIONAL_FEATURES,
    expand_implied_features,
    normalize_feature_list,
)


_MISSING = object()


def _perm_cache(user):
    cache = getattr(user, "_ucm_perm_cache", None)
    if cache is None:
        cache = {}
        try:
            setattr(user, "_ucm_perm_cache", cache)
        except AttributeError:
            return None
    return cache


def clear_user_permission_cache(user):
    """Clear per-user memoized permission state after role/access/active updates."""
    if user is None:
        return
    if hasattr(user, "_ucm_perm_cache"):
        delattr(user, "_ucm_perm_cache")


def get_user_profile(user):
    if not user or not getattr(user, "is_authenticated", False):
        return None
    cache = _perm_cache(user)
    if cache is not None and "profile" in cache:
        return cache["profile"]
    profile = _MISSING
    if hasattr(user, "_state") and "profile" in user._state.fields_cache:
        profile = user._state.fields_cache["profile"]
    else:
        try:
            profile = user.profile
        except ObjectDoesNotExist:
            profile = None
        except AttributeError:
            profile = getattr(user, "profile", None)
    if cache is not None:
        cache["profile"] = profile
    return profile


def get_user_access_profile(user):
    if not user or not getattr(user, "is_authenticated", False):
        return None
    cache = _perm_cache(user)
    if cache is not None and "access_profile" in cache:
        return cache["access_profile"]

    access_profile = None
    if hasattr(user, "_state") and "access_profile" in user._state.fields_cache:
        access_profile = user._state.fields_cache["access_profile"]
    elif getattr(user, "pk", None):
        from super_admin.models import UserAccessProfile

        access_profile = (
            UserAccessProfile.objects.select_related("custom_role")
            .filter(user_id=user.pk)
            .first()
        )
        if hasattr(user, "_state") and access_profile is not None:
            user._state.fields_cache["access_profile"] = access_profile
    else:
        try:
            access_profile = user.access_profile
        except ObjectDoesNotExist:
            access_profile = None
        except AttributeError:
            access_profile = getattr(user, "access_profile", None)

    if cache is not None:
        cache["access_profile"] = access_profile
    return access_profile


def user_is_full_admin(user):
    """True when active user has unrestricted full admin privileges (superuser / Master Admin / legacy primary admin)."""
    if not user or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
        return False
    cache = _perm_cache(user)
    if cache is not None and "is_full_admin" in cache:
        return cache["is_full_admin"]

    if getattr(user, "is_superuser", False):
        result = True
    else:
        profile = get_user_profile(user)
        if profile and profile.role == "SUPER_ADMIN":
            result = True
        else:
            access_profile = get_user_access_profile(user)
            if access_profile is not None:
                result = bool(access_profile.is_master_admin)
            else:
                # Zero-lockout fallback for legacy INSTITUTE_ADMIN accounts without UserAccessProfile row yet.
                result = bool(profile and profile.role == "INSTITUTE_ADMIN")

    if cache is not None:
        cache["is_full_admin"] = result
    return result


def user_active_feature_set(user):
    """Resolve the stored/canonical feature set for a user according to DynamicRole, override, or legacy fallback."""
    if not user or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
        return set()
    cache = _perm_cache(user)
    if cache is not None and "active_features" in cache:
        return set(cache["active_features"])

    if user_is_full_admin(user):
        result = frozenset(ALL_FEATURE_KEYS)
    else:
        access_profile = get_user_access_profile(user)
        if access_profile is not None:
            if access_profile.override_role_features or access_profile.custom_role_id is None:
                result = frozenset(normalize_feature_list(access_profile.granted_features))
            else:
                custom_role = access_profile.custom_role
                if not custom_role or not custom_role.is_active:
                    result = frozenset()
                else:
                    result = frozenset(normalize_feature_list(custom_role.features))
        else:
            # Zero-lockout legacy fallback when UserAccessProfile does not exist yet
            profile = get_user_profile(user)
            if not profile:
                result = frozenset()
            elif profile.role == "ACCOUNTANT":
                result = frozenset(LEGACY_ACCOUNTANT_FEATURES)
            elif profile.role == "TEACHER":
                result = frozenset(LEGACY_TEACHER_FEATURES)
            else:
                result = frozenset()

    if cache is not None:
        cache["active_features"] = result
    return set(result)


def user_effective_feature_set(user):
    """Resolve active feature set with downward legacy bundle & action-to-view implications applied."""
    if not user or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
        return set()
    cache = _perm_cache(user)
    if cache is not None and "effective_features" in cache:
        return set(cache["effective_features"])

    if user_is_full_admin(user):
        result = frozenset(ALL_FEATURE_KEYS)
    else:
        result = frozenset(expand_implied_features(user_active_feature_set(user)))

    if cache is not None:
        cache["effective_features"] = result
    return set(result)


def user_has_features(user, required_features, require_all=False):
    """Check whether user holds any (default) or all required features via effective permission resolution."""
    if not user or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
        return False

    if isinstance(required_features, str):
        required = [required_features]
    else:
        required = [f for f in (required_features or ()) if f]

    if not required:
        return user_is_full_admin(user) or bool(user_effective_feature_set(user))

    if user_is_full_admin(user):
        return True

    effective = user_effective_feature_set(user)
    if require_all:
        return all(feature in effective for feature in required)
    return any(feature in effective for feature in required)


def user_is_teaching_faculty(user):
    """True ONLY if 'academics.is_teacher' is explicitly assigned (never auto-true for Master Admins)."""
    if not user or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
        return False
    cache = _perm_cache(user)
    if cache is not None and "is_teaching_faculty" in cache:
        return cache["is_teaching_faculty"]

    access_profile = get_user_access_profile(user)
    if access_profile is not None:
        if access_profile.override_role_features or access_profile.custom_role_id is None or access_profile.is_master_admin:
            explicit_features = normalize_feature_list(access_profile.granted_features)
            if access_profile.is_master_admin and access_profile.custom_role and not access_profile.override_role_features:
                if access_profile.custom_role.is_active:
                    explicit_features = list(
                        set(explicit_features) | set(normalize_feature_list(access_profile.custom_role.features))
                    )
            result = "academics.is_teacher" in explicit_features
        else:
            custom_role = access_profile.custom_role
            if not custom_role or not custom_role.is_active:
                result = False
            else:
                result = "academics.is_teacher" in normalize_feature_list(custom_role.features)
    else:
        # Zero-lockout fallback: only legacy TEACHER role counts as teaching faculty (never INSTITUTE_ADMIN).
        profile = get_user_profile(user)
        result = bool(profile and profile.role == "TEACHER")

    if cache is not None:
        cache["is_teaching_faculty"] = result
    return result


def user_has_teacher_app_access(user):
    """True when user is allowed to sign in and operate in the Teacher Android App."""
    if not user or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
        return False
    profile = get_user_profile(user)
    if not profile or not profile.institute_id:
        return False
    if profile.role in {"SUPER_ADMIN", "STUDENT_PARENT", "UCM_PARTNER"}:
        return False
    if user_is_full_admin(user):
        return True
    access_profile = get_user_access_profile(user)
    if access_profile is None:
        return profile.role == "TEACHER"
    effective = user_effective_feature_set(user)
    return "academics.teacher_app_access" in effective


def user_has_institute_panel_access(user):
    """True if active user belongs to an institute and should be able to enter the institute web workspace."""
    if not user or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
        return False
    profile = get_user_profile(user)
    if not profile or not profile.institute_id:
        return False
    if profile.role in {"SUPER_ADMIN", "STUDENT_PARENT", "UCM_PARTNER"}:
        return False
    if user_is_full_admin(user):
        return True
    effective = user_effective_feature_set(user)
    if not effective:
        return False
    teacher_scope = LEGACY_TEACHER_FEATURES | TEACHER_PORTAL_OPTIONAL_FEATURES
    # Pure teacher accounts (only teacher features + optional per-teacher modules) stay in teacher portal.
    if profile.role == "TEACHER" and effective.issubset(teacher_scope):
        access_profile = get_user_access_profile(user)
        if not access_profile or not access_profile.custom_role_id:
            return False
    return bool(effective & INSTITUTE_PANEL_FEATURE_KEYS) or profile.role in {"INSTITUTE_ADMIN", "ACCOUNTANT"}


def user_role_display(user):
    """Return friendly role/job title label without relying on hardcoded enum text."""
    if not user:
        return "User"
    access_profile = get_user_access_profile(user)
    profile = get_user_profile(user)
    if access_profile:
        if (access_profile.job_title or "").strip():
            return access_profile.job_title.strip()
        if user_is_full_admin(user):
            return "Master Admin"
        if access_profile.custom_role_id and access_profile.custom_role:
            return access_profile.custom_role.name
        if access_profile.override_role_features:
            return "Custom Access"
    if getattr(user, "is_superuser", False):
        return "Master Admin"
    if profile:
        if profile.role == "INSTITUTE_ADMIN":
            return "Master Admin"
        return profile.get_role_display()
    return "User"


def get_teaching_faculty_user_ids(institute, *, include_inactive=False):
    """Return User PKs in the institute that explicitly hold academics.is_teacher."""
    if not institute:
        return []
    from super_admin.models import UserProfile

    profiles = (
        UserProfile.objects.filter(institute=institute)
        .exclude(role__in=[UserProfile.Role.STUDENT_PARENT, UserProfile.Role.SUPER_ADMIN, UserProfile.Role.UCM_PARTNER])
        .select_related("user", "user__access_profile", "user__access_profile__custom_role")
        .order_by("user__first_name", "user__last_name", "user__username")
    )
    if not include_inactive:
        profiles = profiles.filter(user__is_active=True)
        return [p.user_id for p in profiles if user_is_teaching_faculty(p.user)]

    ids = []
    for p in profiles:
        u = p.user
        access_profile = get_user_access_profile(u)
        if access_profile is not None:
            if access_profile.override_role_features or access_profile.custom_role_id is None or access_profile.is_master_admin:
                feats = set(normalize_feature_list(access_profile.granted_features))
                if access_profile.is_master_admin and access_profile.custom_role and not access_profile.override_role_features:
                    if access_profile.custom_role.is_active:
                        feats |= set(normalize_feature_list(access_profile.custom_role.features))
                if "academics.is_teacher" in feats:
                    ids.append(u.pk)
            elif access_profile.custom_role and access_profile.custom_role.is_active:
                if "academics.is_teacher" in normalize_feature_list(access_profile.custom_role.features):
                    ids.append(u.pk)
        elif p.role == UserProfile.Role.TEACHER:
            ids.append(u.pk)
    return ids


def get_teaching_faculty_users(institute):
    """Return active User queryset filtered strictly to users with academics.is_teacher."""
    from django.contrib.auth.models import User

    ids = get_teaching_faculty_user_ids(institute, include_inactive=False)
    if not ids:
        return User.objects.none()
    return User.objects.filter(pk__in=ids, is_active=True).order_by("first_name", "last_name", "username")


def get_teaching_faculty_profiles(institute):
    """Return UserProfile queryset filtered strictly to users with academics.is_teacher."""
    from super_admin.models import UserProfile

    ids = get_teaching_faculty_user_ids(institute, include_inactive=False)
    if not ids:
        return UserProfile.objects.none()
    return (
        UserProfile.objects.filter(institute=institute, user_id__in=ids)
        .select_related("user")
        .order_by("user__first_name", "user__last_name", "user__username")
    )


def describe_required_features(features):
    if isinstance(features, str):
        features = [features]
    return [FEATURE_LABELS.get(f, f) for f in (features or ())]
