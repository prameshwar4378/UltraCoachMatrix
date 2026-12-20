from django.utils import timezone

from permissions import user_active_feature_set, user_is_full_admin, user_is_teaching_faculty, user_role_display

from .models import InstituteSubscription
from .subscription_warning import subscription_expiry_warning


def subscription_context(request):
    is_auth = getattr(request.user, "is_authenticated", False)
    user_pk = getattr(request.user, "pk", None) if is_auth else None
    cached = getattr(request, "_subscription_context", None)
    if cached is not None and cached[0] == user_pk:
        return cached[1]

    active_features = user_active_feature_set(request.user) if is_auth else set()
    is_full_admin = user_is_full_admin(request.user) if is_auth else False
    warning = subscription_expiry_warning(request)
    if warning is not None:
        warning["is_institute_admin"] = bool(is_full_admin or "admin.settings" in active_features)
    profile = (
        request.user.profile
        if is_auth
        and hasattr(request.user, "profile")
        and request.user.profile.institute_id
        else None
    )
    institute = profile.institute if profile else None
    subscription = (
        getattr(institute, "subscription", None)
        if institute
        else None
    )
    days_remaining = (
        max((subscription.ends_on - timezone.localdate()).days, 0)
        if subscription and subscription.ends_on
        else None
    )
    context = {
        "subscription_expiry_warning": warning,
        "current_subscription": subscription,
        "current_school": institute,
        "current_school_user": profile,
        "ucm_active_features": active_features,
        "ucm_is_full_admin": is_full_admin,
        "ucm_is_teaching_faculty": user_is_teaching_faculty(request.user) if is_auth else False,
        "ucm_role_display": user_role_display(request.user) if is_auth else "",
        "is_trial_active": bool(
            subscription
            and subscription.plan == InstituteSubscription.Plan.FREE_TRIAL
            and subscription.is_active
        ),
        "trial_days_remaining": days_remaining,
    }
    request._subscription_context = (user_pk, context)
    return context
