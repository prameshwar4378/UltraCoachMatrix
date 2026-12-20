from datetime import timedelta
import hashlib
import secrets

from django.conf import settings
from django.contrib.auth.models import User
from django.core import signing
from django.utils import timezone

from .models import MobileRefreshToken
from .subscription_access import institute_access_status


ACCESS_TOKEN_SALT = "ultracoachmatrix.mobile.access"
ACCESS_TOKEN_SECONDS = getattr(settings, "MOBILE_ACCESS_TOKEN_SECONDS", 15 * 60)
REFRESH_TOKEN_DAYS = getattr(settings, "MOBILE_REFRESH_TOKEN_DAYS", 3650)


def hash_token(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_access_token(user):
    profile = getattr(user, "profile", None)
    payload = {
        "user_id": user.pk,
        "username": user.get_username(),
        "role": profile.role if profile else None,
        "institute_id": profile.institute_id if profile else None,
    }
    return signing.dumps(payload, salt=ACCESS_TOKEN_SALT)


def verify_access_token(token, *, check_institute_access=True):
    try:
        payload = signing.loads(token, salt=ACCESS_TOKEN_SALT, max_age=ACCESS_TOKEN_SECONDS)
    except signing.BadSignature:
        return None
    user = (
        User.objects.select_related(
            "profile",
            "profile__institute",
            "profile__institute__subscription",
            "access_profile",
            "access_profile__custom_role",
        )
        .filter(pk=payload.get("user_id"), is_active=True)
        .first()
    )
    if not user:
        return None
    if check_institute_access:
        allowed, _message = institute_access_status(user)
        if not allowed:
            return None
    return user


def create_refresh_token(user):
    raw_token = secrets.token_urlsafe(48)
    MobileRefreshToken.objects.create(
        user=user,
        token_hash=hash_token(raw_token),
        expires_at=timezone.now() + timedelta(days=REFRESH_TOKEN_DAYS),
    )
    return raw_token


def get_active_refresh_token(raw_token, *, check_institute_access=True):
    token_hash = hash_token(raw_token)
    refresh_token = MobileRefreshToken.objects.select_related("user").filter(token_hash=token_hash).first()
    if not refresh_token or not refresh_token.is_active or not refresh_token.user.is_active:
        return None
    if check_institute_access:
        allowed, _message = institute_access_status(refresh_token.user)
        if not allowed:
            return None
    return refresh_token


def revoke_refresh_token(raw_token):
    refresh_token = get_active_refresh_token(raw_token)
    if not refresh_token:
        return False
    refresh_token.revoked_at = timezone.now()
    refresh_token.save(update_fields=["revoked_at"])
    return True


def _cached_bearer_identity(request):
    if hasattr(request, "_cached_bearer_user"):
        return request._cached_bearer_user
    authorization = request.headers.get("Authorization", "")
    if not authorization.startswith("Bearer "):
        request._cached_bearer_user = None
        return None
    token = authorization.removeprefix("Bearer ").strip()
    if not token:
        request._cached_bearer_user = None
        return None
    user = verify_access_token(token, check_institute_access=False)
    request._cached_bearer_user = user
    return user


def bearer_user(request):
    user = _cached_bearer_identity(request)
    if not user:
        return None
    allowed, _message = institute_access_status(user)
    if not allowed:
        return None
    return user


def bearer_identity_user(request):
    return _cached_bearer_identity(request)
