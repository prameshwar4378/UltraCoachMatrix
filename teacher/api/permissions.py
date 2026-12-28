from rest_framework import exceptions
from rest_framework.permissions import BasePermission

from permissions import user_has_teacher_app_access


class IsTeacherMobileUser(BasePermission):
    message = "You do not have Teacher Android App access enabled for this account."

    def has_permission(self, request, view):
        user = request.user
        profile = getattr(user, "profile", None)
        return bool(
            user
            and user.is_authenticated
            and user.is_active
            and profile
            and profile.institute_id
            and user_has_teacher_app_access(user)
        )


class TeacherAccessExceptionMixin:
    """Attach explicit revocation metadata to Teacher App 403 permission failures."""

    def handle_exception(self, exc):
        response = super().handle_exception(exc)
        if isinstance(exc, exceptions.PermissionDenied) and isinstance(getattr(response, "data", None), dict):
            if "code" not in response.data:
                detail = str(response.data.get("detail") or IsTeacherMobileUser.message)
                response.data = {
                    **response.data,
                    "message": detail,
                    "code": "teacher_app_access_revoked",
                }
        return response
