from django.urls import reverse_lazy

from permissions import (
    INSTITUTE_PANEL_FEATURE_KEYS,
    get_user_access_profile,
    user_effective_feature_set,
    user_has_institute_panel_access,
    user_has_teacher_app_access,
    user_is_full_admin,
    user_is_teaching_faculty,
)

from .models import UserProfile


def role_redirect_url(user):
    profile = getattr(user, "profile", None)
    role = profile.role if profile else None

    if user.is_superuser or role == UserProfile.Role.SUPER_ADMIN:
        return reverse_lazy("admin:index")
    if role == UserProfile.Role.STUDENT_PARENT:
        return reverse_lazy("student_parent:download_app")
    if user_is_full_admin(user):
        if role == UserProfile.Role.INSTITUTE_ADMIN and profile and not profile.onboarding_completed_at:
            return reverse_lazy("institute_admin:software_tour")
        return reverse_lazy("institute_admin:dashboard")

    access_profile = get_user_access_profile(user)
    effective = user_effective_feature_set(user)
    has_panel_features = bool(effective & INSTITUTE_PANEL_FEATURE_KEYS)
    if not has_panel_features and (
        (access_profile is None and role == UserProfile.Role.TEACHER)
        or user_is_teaching_faculty(user)
        or user_has_teacher_app_access(user)
    ):
        return reverse_lazy("teacher:dashboard")

    if user_has_institute_panel_access(user):
        if role == UserProfile.Role.INSTITUTE_ADMIN and profile and not profile.onboarding_completed_at:
            return reverse_lazy("institute_admin:software_tour")
        return reverse_lazy("institute_admin:dashboard")
    if access_profile is None and role == UserProfile.Role.TEACHER:
        return reverse_lazy("teacher:dashboard")
    if role == UserProfile.Role.INSTITUTE_ADMIN and profile and not profile.onboarding_completed_at:
        return reverse_lazy("institute_admin:software_tour")
    return reverse_lazy("institute_admin:dashboard")
