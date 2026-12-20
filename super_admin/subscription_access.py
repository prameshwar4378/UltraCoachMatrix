from .models import Institute, UserProfile


def institute_access_status(user):
    if not user or not user.is_authenticated or user.is_superuser:
        return True, ""

    cached = getattr(user, "_ucm_institute_access_status", None)
    if cached is not None:
        return cached

    if hasattr(user, "_state") and "profile" in user._state.fields_cache:
        profile = user._state.fields_cache["profile"]
    elif getattr(user, "pk", None):
        profile = (
            UserProfile.objects.select_related("institute", "institute__subscription")
            .filter(user_id=user.pk)
            .first()
        )
        if hasattr(user, "_state") and profile is not None:
            user._state.fields_cache["profile"] = profile
    else:
        profile = getattr(user, "profile", None)

    if not profile or profile.role == UserProfile.Role.SUPER_ADMIN or not profile.institute_id:
        result = (True, "")
    else:
        institute = profile.institute
        if institute.status not in {Institute.Status.ACTIVE, Institute.Status.TRIAL}:
            result = (False, "This institute account is not active.")
        else:
            subscription = getattr(institute, "subscription", None)
            if subscription and not subscription.is_active:
                result = (False, "Your software subscription has expired.")
            else:
                result = (True, "")

    try:
        user._ucm_institute_access_status = result
    except AttributeError:
        pass
    return result
