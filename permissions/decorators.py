"""Route/View access decorators enforcing Dynamic Roles & Granular Feature Permissions."""

from functools import wraps

from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import render

from .resolvers import (
    describe_required_features,
    get_user_profile,
    user_has_features,
    user_has_institute_panel_access,
    user_is_full_admin,
)


def _wants_json(request):
    if request.path_info.startswith("/api/"):
        return True
    accept = (request.headers.get("Accept") or "").lower()
    if "application/json" in accept and "text/html" not in accept:
        return True
    return False


def access_denied_response(request, required_features=(), *, message=None):
    """Return a clean HTTP 403 JSON or HTML Access Denied response."""
    detail = message or "You do not have permission to access this feature."
    if _wants_json(request):
        return JsonResponse(
            {
                "detail": detail,
                "code": "permission_denied",
                "required_features": list(required_features) if required_features else [],
            },
            status=403,
        )

    profile = get_user_profile(request.user)
    fallback_url = "/"
    if request.user.is_authenticated:
        if profile and profile.role == "TEACHER" and not user_has_features(request.user, ("students.view", "fees.view")):
            fallback_url = "/teacher/"
        elif profile and profile.institute_id:
            fallback_url = "/institute/"

    return render(
        request,
        "403_access_denied.html",
        {
            "detail": detail,
            "required_feature_labels": describe_required_features(required_features),
            "fallback_url": fallback_url,
        },
        status=403,
    )


def feature_required(*features, require_all=False, same_institute_required=True):
    """Guard a view by one or more granular feature keys, returning HTTP 403 if unauthorized."""

    def decorator(view_func):
        @wraps(view_func)
        @login_required
        def wrapped(request, *args, **kwargs):
            user = request.user
            if not getattr(user, "is_active", False):
                return access_denied_response(request, features)

            if same_institute_required:
                profile = get_user_profile(user)
                if (
                    not profile
                    or not profile.institute_id
                    or profile.role in {"SUPER_ADMIN", "STUDENT_PARENT", "UCM_PARTNER"}
                    or not user_has_institute_panel_access(user)
                ):
                    return access_denied_response(
                        request,
                        features,
                        message="Only authorized institute users can access this page.",
                    )

            if user_has_features(user, features, require_all=require_all):
                return view_func(request, *args, **kwargs)

            return access_denied_response(request, features)

        return wrapped

    return decorator


def master_admin_required(view_func):
    """Restrict a view strictly to active Superusers or institute Master Admins."""

    @wraps(view_func)
    @login_required
    def wrapped(request, *args, **kwargs):
        if user_is_full_admin(request.user):
            return view_func(request, *args, **kwargs)
        return access_denied_response(
            request,
            message="This action is restricted to Master Admin accounts.",
        )

    return wrapped
