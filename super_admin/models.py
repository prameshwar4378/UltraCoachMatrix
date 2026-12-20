from decimal import Decimal

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.validators import FileExtensionValidator, MinValueValidator
from django.db import models
from django.utils import timezone

from .media_utils import institute_logo_upload_path


class Institute(models.Model):
    class InstituteType(models.TextChoices):
        COACHING_CLASSES = "COACHING_CLASSES", "Coaching Classes"
        SCHOOL = "SCHOOL", "School"

    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending approval"
        TRIAL = "TRIAL", "Trial"
        ACTIVE = "ACTIVE", "Active"
        SUSPENDED = "SUSPENDED", "Suspended"
        EXPIRED = "EXPIRED", "Expired"
        CANCELLED = "CANCELLED", "Cancelled"

    name = models.CharField(max_length=160)
    code = models.SlugField(max_length=40, unique=True)
    institute_type = models.CharField(
        max_length=20,
        choices=InstituteType.choices,
        default=InstituteType.COACHING_CLASSES,
    )
    owner_name = models.CharField(max_length=120, blank=True)
    phone = models.CharField(max_length=20, blank=True)
    email = models.EmailField(blank=True)
    logo = models.ImageField(upload_to=institute_logo_upload_path, blank=True)
    address = models.TextField(blank=True)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.TRIAL,
        help_text="Use Active or Trial to allow access. Suspended and Cancelled block access.",
    )
    internal_notes = models.TextField(blank=True)
    left_school_login_active = models.BooleanField(
        default=True,
        help_text="Keep student/parent login active when student status is Left School.",
    )
    passed_out_login_active = models.BooleanField(
        default=True,
        help_text="Keep student/parent login active when student status is Passed Out.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "Institute account"
        verbose_name_plural = "Institute accounts"

    def __str__(self):
        return self.name


class InstituteSubscription(models.Model):
    class Plan(models.TextChoices):
        FREE_TRIAL = "FREE_TRIAL", "Free Trial"
        PREMIUM = "PREMIUM", "Premium"

    institute = models.OneToOneField(
        Institute,
        on_delete=models.CASCADE,
        related_name="subscription",
    )
    plan = models.CharField(
        max_length=20,
        choices=Plan.choices,
        default=Plan.FREE_TRIAL,
        help_text="Choose Free Trial for trial access or Premium for paid access.",
    )
    starts_on = models.DateField(
        null=True,
        blank=True,
        verbose_name="Access start date",
        help_text="The school can use the software from this date.",
    )
    ends_on = models.DateField(
        null=True,
        blank=True,
        verbose_name="Access expiry date",
        help_text="Access is blocked automatically after this date.",
    )
    notes = models.TextField(
        blank=True,
        help_text="Optional internal notes about renewal or subscription.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["institute__name"]
        verbose_name = "Software subscription"
        verbose_name_plural = "Software subscriptions"

    def __str__(self):
        return f"{self.institute} - {self.get_plan_display()}"

    def clean(self):
        super().clean()
        if self.starts_on and self.ends_on and self.ends_on < self.starts_on:
            raise ValidationError({"ends_on": "Expiry date cannot be before the start date."})

    @property
    def expiry_date(self):
        return self.ends_on

    @property
    def is_expired(self):
        return bool(self.expiry_date and self.expiry_date < timezone.localdate())

    @property
    def is_active(self):
        today = timezone.localdate()
        return (
            (not self.starts_on or self.starts_on <= today)
            and (not self.ends_on or self.ends_on >= today)
        )


class SubscriptionPayment(models.Model):
    class Method(models.TextChoices):
        CASH = "CASH", "Cash"
        UPI = "UPI", "UPI"
        CARD = "CARD", "Card"
        BANK_TRANSFER = "BANK_TRANSFER", "Bank transfer"
        OTHER = "OTHER", "Other"

    institute = models.ForeignKey(
        Institute,
        on_delete=models.CASCADE,
        related_name="subscription_payments",
    )
    amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    paid_on = models.DateField(default=timezone.localdate)
    method = models.CharField(max_length=30, choices=Method.choices)
    transaction_id = models.CharField(max_length=120, blank=True)
    notes = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-paid_on", "-pk"]
        verbose_name = "Subscription payment"
        verbose_name_plural = "Subscription payment history"

    def __str__(self):
        return f"{self.institute} - {self.amount}"


class UserProfile(models.Model):
    class Role(models.TextChoices):
        SUPER_ADMIN = "SUPER_ADMIN", "Super Admin"
        INSTITUTE_ADMIN = "INSTITUTE_ADMIN", "Institute Admin"
        TEACHER = "TEACHER", "Teacher"
        ACCOUNTANT = "ACCOUNTANT", "Accountant"
        STUDENT_PARENT = "STUDENT_PARENT", "Student/Parent"
        UCM_PARTNER = "UCM_PARTNER", "UCM Partner"

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="profile")
    institute = models.ForeignKey(
        Institute,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="user_profiles",
    )
    role = models.CharField(max_length=30, choices=Role.choices)
    phone = models.CharField(max_length=20, blank=True)
    onboarding_completed_at = models.DateTimeField(default=timezone.now, null=True, blank=True)

    class Meta:
        ordering = ["user__username"]
        indexes = [
            models.Index(fields=["institute", "role"], name="profile_inst_role_idx"),
        ]

    def __str__(self):
        return f"{self.user.username} - {self.get_role_display()}"

    @property
    def effective_role_display(self):
        from permissions import user_role_display

        return user_role_display(self.user)


class InstituteRegistration(UserProfile):
    class Meta:
        proxy = True
        verbose_name = "Institute registration"
        verbose_name_plural = "Institute registrations"


class DynamicRole(models.Model):
    """Reusable, institute-scoped permission template holding granular feature keys."""

    institute = models.ForeignKey(
        Institute,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="dynamic_roles",
    )
    name = models.CharField(max_length=120)
    description = models.TextField(blank=True)
    features = models.JSONField(default=list, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["institute", "name"], name="rbac_role_inst_name_uniq"),
        ]
        indexes = [
            models.Index(fields=["institute", "is_active", "name"], name="rbac_role_inst_act_idx"),
        ]

    def __str__(self):
        return self.name

    def clean(self):
        from permissions.registry import normalize_feature_list

        super().clean()
        self.name = (self.name or "").strip()
        if not self.name:
            raise ValidationError({"name": "Role name is required."})
        qs = DynamicRole.objects.filter(institute_id=self.institute_id, name__iexact=self.name)
        if self.pk:
            qs = qs.exclude(pk=self.pk)
        if qs.exists():
            raise ValidationError({"name": f"A role named '{self.name}' already exists."})
        self.features = normalize_feature_list(self.features)

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)


class UserAccessProfile(models.Model):
    """Additive per-user RBAC linkage storing Master Admin flag, DynamicRole, and feature overrides."""

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="access_profile")
    is_master_admin = models.BooleanField(default=False)
    custom_role = models.ForeignKey(
        DynamicRole,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="user_profiles",
    )
    override_role_features = models.BooleanField(default=False)
    granted_features = models.JSONField(default=list, blank=True)
    job_title = models.CharField(max_length=120, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["user__username"]
        indexes = [
            models.Index(fields=["is_master_admin"], name="rbac_uap_master_idx"),
        ]

    def __str__(self):
        return f"{self.user.username} ({self.get_role_display()})"

    def clean(self):
        from permissions.registry import normalize_feature_list

        super().clean()
        self.job_title = (self.job_title or "").strip()
        self.granted_features = normalize_feature_list(self.granted_features)
        if self.custom_role_id and self.custom_role.institute_id:
            profile = getattr(self.user, "profile", None)
            if profile and profile.institute_id and profile.institute_id != self.custom_role.institute_id:
                raise ValidationError({"custom_role": "Selected role belongs to another school."})

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    @property
    def is_full_admin(self):
        from permissions.resolvers import user_is_full_admin

        return user_is_full_admin(self.user)

    def active_feature_set(self):
        from permissions.resolvers import user_active_feature_set

        return user_active_feature_set(self.user)

    def has_feature(self, key):
        from permissions.resolvers import user_has_features

        return user_has_features(self.user, (key,))

    def has_any_feature(self, *keys):
        from permissions.resolvers import user_has_features

        return user_has_features(self.user, keys, require_all=False)

    @property
    def is_teaching_faculty(self):
        from permissions.resolvers import user_is_teaching_faculty

        return user_is_teaching_faculty(self.user)

    def get_role_display(self):
        from permissions.resolvers import user_role_display

        return user_role_display(self.user)


class RoleAuditLog(models.Model):
    """Audit trail recording every Dynamic Role and User Permission change."""

    class Action(models.TextChoices):
        ROLE_CREATED = "ROLE_CREATED", "Role Created"
        ROLE_UPDATED = "ROLE_UPDATED", "Role Updated"
        ROLE_CLONED = "ROLE_CLONED", "Role Cloned"
        ROLE_STATUS_TOGGLED = "ROLE_STATUS_TOGGLED", "Role Status Toggled"
        ROLE_DELETED = "ROLE_DELETED", "Role Deleted"
        USER_ACCESS_UPDATED = "USER_ACCESS_UPDATED", "User Access Updated"
        USER_STATUS_TOGGLED = "USER_STATUS_TOGGLED", "User Status Toggled"

    institute = models.ForeignKey(
        Institute,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="role_audit_logs",
    )
    actor = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="performed_role_audit_logs",
    )
    target_user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="target_role_audit_logs",
    )
    role = models.ForeignKey(
        DynamicRole,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="audit_logs",
    )
    action = models.CharField(max_length=40, choices=Action.choices)
    summary = models.CharField(max_length=255)
    details = models.JSONField(default=dict, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["institute", "-created_at"], name="rbac_audit_inst_time_idx"),
            models.Index(fields=["action", "-created_at"], name="rbac_audit_act_time_idx"),
        ]

    def __str__(self):
        return f"{self.get_action_display()}: {self.summary}"


class MobileRefreshToken(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="mobile_refresh_tokens")
    token_hash = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.user.username} mobile refresh token"

    @property
    def is_active(self):
        return self.revoked_at is None and self.expires_at > timezone.now()


class PlatformNotification(models.Model):
    """Developer-managed official notifications (Board, Gov GR, Updates) shown on /home."""

    class Category(models.TextChoices):
        BOARD_NOTIFICATION = "BOARD_NOTIFICATION", "Board Notification"
        GOV_GR = "GOV_GR", "Gov GR / Circular"
        PRODUCT_UPDATE = "PRODUCT_UPDATE", "Software Update"
        MAINTENANCE = "MAINTENANCE", "Maintenance"
        HOLIDAY_ALERT = "HOLIDAY_ALERT", "Holiday / Event"
        GENERAL = "GENERAL", "General"

    class Priority(models.TextChoices):
        NORMAL = "NORMAL", "Normal"
        IMPORTANT = "IMPORTANT", "Important"
        URGENT = "URGENT", "Urgent"

    class TargetInstituteType(models.TextChoices):
        ALL = "ALL", "All Institutes"
        SCHOOL = "SCHOOL", "Schools Only"
        COACHING_CLASSES = "COACHING_CLASSES", "Coaching Classes Only"

    class TargetRole(models.TextChoices):
        ALL = "ALL", "Everyone (Admins, Staff & Teachers)"
        ADMIN_STAFF = "ADMIN_STAFF", "Admins & Staff Only"
        TEACHERS = "TEACHERS", "Teachers Only"

    title = models.CharField(max_length=180)
    category = models.CharField(
        max_length=32,
        choices=Category.choices,
        default=Category.GENERAL,
    )
    priority = models.CharField(
        max_length=16,
        choices=Priority.choices,
        default=Priority.NORMAL,
    )
    summary = models.CharField(
        max_length=280,
        blank=True,
        help_text="Short teaser line shown directly on the /home notification card.",
    )
    body = models.TextField(
        blank=True,
        help_text="Optional full text shown when the user clicks Read Details.",
    )
    attachment = models.FileField(
        upload_to="platform_notifications/%Y/%m/",
        blank=True,
        validators=[FileExtensionValidator(allowed_extensions=["pdf", "png", "jpg", "jpeg", "webp"])],
        help_text="Optional PDF circular / Gov GR document or image.",
    )
    external_url = models.URLField(
        max_length=500,
        blank=True,
        help_text="Optional official government or board portal link.",
    )
    target_institutes = models.ManyToManyField(
        Institute,
        blank=True,
        related_name="platform_notifications",
        help_text="Leave empty to show to all institutes matching the selected type.",
    )
    target_institute_type = models.CharField(
        max_length=20,
        choices=TargetInstituteType.choices,
        default=TargetInstituteType.ALL,
    )
    target_roles = models.CharField(
        max_length=20,
        choices=TargetRole.choices,
        default=TargetRole.ALL,
    )
    is_pinned = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    publish_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_platform_notifications",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-is_pinned", "-publish_at", "-created_at", "-pk"]
        verbose_name = "Platform Notification"
        verbose_name_plural = "Platform Notifications"
        indexes = [
            models.Index(fields=["is_active", "is_pinned", "category"], name="pnotif_act_pin_cat_idx"),
            models.Index(fields=["publish_at", "expires_at"], name="pnotif_schedule_idx"),
        ]

    def __str__(self):
        return f"[{self.get_category_display()}] {self.title}"

    def clean(self):
        super().clean()
        if self.publish_at and self.expires_at and self.expires_at <= self.publish_at:
            raise ValidationError({"expires_at": "Expiry time must be after publish time."})

    def is_visible_to(self, user, institute=None, *, now=None):
        """True if this active notification should be visible to `user` at `institute`."""
        now = now or timezone.now()
        if not self.is_active:
            return False
        if self.publish_at and self.publish_at > now:
            return False
        if self.expires_at and self.expires_at <= now:
            return False
        if not user or not getattr(user, "is_authenticated", False):
            return False

        profile = getattr(user, "profile", None)
        if getattr(user, "is_superuser", False) or (profile and profile.role == UserProfile.Role.SUPER_ADMIN):
            return True

        inst = institute or (profile.institute if profile and profile.institute_id else None)
        if not inst:
            return False

        if self.target_institute_type != self.TargetInstituteType.ALL:
            if inst.institute_type != self.target_institute_type:
                return False

        if self.target_institutes.exists() and not self.target_institutes.filter(pk=inst.pk).exists():
            return False

        role = profile.role if profile else None
        if self.target_roles == self.TargetRole.TEACHERS and role != UserProfile.Role.TEACHER:
            return False
        if self.target_roles == self.TargetRole.ADMIN_STAFF and role == UserProfile.Role.TEACHER:
            return False
        return True

    @property
    def display_date(self):
        return self.publish_at or self.created_at
