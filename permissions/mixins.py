"""Class-based view mixins enforcing Granular Feature Permissions."""

from django.contrib.auth.mixins import AccessMixin

from .decorators import access_denied_response
from .resolvers import (
    get_user_profile,
    user_has_features,
    user_has_institute_panel_access,
    user_is_full_admin,
)


class FeatureRequiredMixin(AccessMixin):
    """CBV mixin that checks granular feature permissions before dispatching."""

    required_features = ()
    require_all_features = False
    master_admin_only = False
    same_institute_required = True

    def get_required_features(self):
        features = self.required_features
        if isinstance(features, str):
            return (features,)
        return tuple(features or ())

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()

        if self.same_institute_required:
            profile = get_user_profile(request.user)
            if (
                not profile
                or not profile.institute_id
                or profile.role in {"SUPER_ADMIN", "STUDENT_PARENT", "UCM_PARTNER"}
                or not user_has_institute_panel_access(request.user)
            ):
                return access_denied_response(request, self.get_required_features())

        if self.master_admin_only:
            if not user_is_full_admin(request.user):
                return access_denied_response(
                    request,
                    message="This action is restricted to Master Admin accounts.",
                )
            return super().dispatch(request, *args, **kwargs)

        features = self.get_required_features()
        if not user_has_features(request.user, features, require_all=self.require_all_features):
            return access_denied_response(request, features)

        return super().dispatch(request, *args, **kwargs)
