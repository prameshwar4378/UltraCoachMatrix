from functools import wraps

from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect

from permissions import (
    access_denied_response,
    user_has_institute_panel_access,
    user_is_full_admin,
)

from .models import UserProfile
from .role_redirects import role_redirect_url


def role_required(*roles, allow_superuser=False):
    def decorator(view_func):
        @wraps(view_func)
        @login_required
        def wrapped(request, *args, **kwargs):
            if allow_superuser and request.user.is_superuser:
                return view_func(request, *args, **kwargs)

            profile = getattr(request.user, "profile", None)
            if profile and profile.role in roles:
                return view_func(request, *args, **kwargs)

            return redirect(role_redirect_url(request.user))

        return wrapped

    return decorator


def institute_admin_required(view_func):
    """Allow active institute panel users (Master Admins, custom dynamic-role staff, and legacy admins/accountants)."""

    @wraps(view_func)
    @login_required
    def wrapped(request, *args, **kwargs):
        if user_has_institute_panel_access(request.user) or user_is_full_admin(request.user):
            profile = getattr(request.user, "profile", None)
            if profile and profile.institute_id:
                return view_func(request, *args, **kwargs)
        profile = getattr(request.user, "profile", None)
        if profile and profile.role in {UserProfile.Role.TEACHER, UserProfile.Role.STUDENT_PARENT, UserProfile.Role.UCM_PARTNER}:
            return redirect(role_redirect_url(request.user))
        return access_denied_response(request)

    return wrapped


teacher_required = role_required(UserProfile.Role.TEACHER)
student_parent_required = role_required(UserProfile.Role.STUDENT_PARENT)
