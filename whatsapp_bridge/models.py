import datetime
import secrets

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import models


def generate_session_key(institute_id=None):
    prefix = f"inst-{institute_id}" if institute_id else "inst"
    return f"{prefix}-{secrets.token_hex(6)}"


class WhatsAppInstituteSession(models.Model):
    class Status(models.TextChoices):
        DISCONNECTED = "DISCONNECTED", "Disconnected"
        QR_PENDING = "QR_PENDING", "Waiting for QR Scan"
        CONNECTING = "CONNECTING", "Connecting"
        CONNECTED = "CONNECTED", "Connected"
        ERROR = "ERROR", "Error"

    class SendMode(models.TextChoices):
        OFF = "OFF", "Off"
        MANUAL = "MANUAL", "Manual (Queue for Approval)"
        AUTO = "AUTO", "Automatic"

    class RecipientPriority(models.TextChoices):
        FATHER_FIRST = "FATHER_FIRST", "Father Mobile First (Fallback Mother / Guardian)"
        MOTHER_FIRST = "MOTHER_FIRST", "Mother Mobile First (Fallback Father / Guardian)"
        BOTH_PARENTS = "BOTH_PARENTS", "Both Parents (Father & Mother)"
        GUARDIAN_FIRST = "GUARDIAN_FIRST", "Primary Guardian First"

    institute = models.OneToOneField(
        "super_admin.Institute",
        on_delete=models.CASCADE,
        related_name="whatsapp_session",
    )
    session_key = models.CharField(max_length=80, unique=True, editable=False)
    is_enabled = models.BooleanField(default=False)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DISCONNECTED)
    connected_phone = models.CharField(max_length=32, blank=True)
    connected_name = models.CharField(max_length=160, blank=True)
    last_qr_data = models.TextField(blank=True)
    last_error = models.TextField(blank=True)
    last_connected_at = models.DateTimeField(null=True, blank=True)
    last_checked_at = models.DateTimeField(null=True, blank=True)

    send_mode_admission = models.CharField(
        max_length=10,
        choices=SendMode.choices,
        default=SendMode.MANUAL,
    )
    send_mode_fee_received = models.CharField(
        max_length=10,
        choices=SendMode.choices,
        default=SendMode.MANUAL,
    )
    send_mode_birthday = models.CharField(
        max_length=10,
        choices=SendMode.choices,
        default=SendMode.OFF,
    )
    birthday_send_time = models.TimeField(default=datetime.time(5, 0))
    birthday_gap_min_seconds = models.PositiveIntegerField(default=120)
    birthday_gap_max_seconds = models.PositiveIntegerField(default=180)
    birthday_daily_cap = models.PositiveIntegerField(default=50)
    recipient_priority = models.CharField(
        max_length=20,
        choices=RecipientPriority.choices,
        default=RecipientPriority.FATHER_FIRST,
    )
    default_country_code = models.CharField(max_length=6, default="91")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "WhatsApp Institute Session"
        verbose_name_plural = "WhatsApp Institute Sessions"

    def __str__(self):
        return f"{self.institute.name} ({self.get_status_display()})"

    def clean(self):
        super().clean()
        errors = {}
        if self.birthday_gap_min_seconds < 30:
            errors["birthday_gap_min_seconds"] = "Minimum gap must be at least 30 seconds."
        if self.birthday_gap_max_seconds > 1800:
            errors["birthday_gap_max_seconds"] = "Maximum gap cannot exceed 1800 seconds (30 minutes)."
        elif self.birthday_gap_max_seconds < self.birthday_gap_min_seconds:
            errors["birthday_gap_max_seconds"] = "Maximum gap must be greater than or equal to minimum gap."
        if not (1 <= self.birthday_daily_cap <= 500):
            errors["birthday_daily_cap"] = "Daily cap must be between 1 and 500 messages."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if not self.session_key:
            self.session_key = generate_session_key(self.institute_id)
        cc = "".join(ch for ch in str(self.default_country_code or "") if ch.isdigit())
        self.default_country_code = cc or "91"
        super().save(*args, **kwargs)


class WhatsAppMessageTemplate(models.Model):
    class Purpose(models.TextChoices):
        STUDENT_ADMISSION = "STUDENT_ADMISSION", "Student Admission"
        FEE_RECEIVED = "FEE_RECEIVED", "Fee Received"
        FEE_REMINDER = "FEE_REMINDER", "Fee Reminder"
        ATTENDANCE_ABSENT = "ATTENDANCE_ABSENT", "Attendance Absent Alert"
        BIRTHDAY_WISH = "BIRTHDAY_WISH", "Birthday Wish"
        EXAM_NOTICE = "EXAM_NOTICE", "Exam / Result Notice"
        CUSTOM = "CUSTOM", "Custom / General"

    institute = models.ForeignKey(
        "super_admin.Institute",
        on_delete=models.CASCADE,
        related_name="whatsapp_templates",
    )
    name = models.CharField(max_length=120)
    purpose = models.CharField(max_length=32, choices=Purpose.choices)
    body = models.TextField()
    is_active = models.BooleanField(default=True)
    is_default = models.BooleanField(default=False)
    created_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_whatsapp_templates",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["purpose", "-is_default", "name"]
        indexes = [
            models.Index(fields=["institute", "purpose", "is_active"], name="wa_tpl_inst_purp_act_idx"),
        ]

    def __str__(self):
        return f"{self.institute.name} - {self.name} ({self.get_purpose_display()})"

    def clean(self):
        super().clean()
        if not (self.name or "").strip():
            raise ValidationError({"name": "Template name is required."})
        if not (self.body or "").strip():
            raise ValidationError({"body": "Message body is required."})

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)
        if self.is_default:
            WhatsAppMessageTemplate.objects.filter(
                institute_id=self.institute_id,
                purpose=self.purpose,
                is_default=True,
            ).exclude(pk=self.pk).update(is_default=False)


class WhatsAppMessageLog(models.Model):
    class TriggerMode(models.TextChoices):
        AUTO = "AUTO", "Automatic"
        MANUAL = "MANUAL", "Manual"

    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending Manual Send"
        SENT = "SENT", "Sent"
        FAILED = "FAILED", "Failed"
        CANCELLED = "CANCELLED", "Cancelled"

    institute = models.ForeignKey(
        "super_admin.Institute",
        on_delete=models.CASCADE,
        related_name="whatsapp_logs",
    )
    template = models.ForeignKey(
        WhatsAppMessageTemplate,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="message_logs",
    )
    student = models.ForeignKey(
        "student_parent.StudentProfile",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="whatsapp_logs",
    )
    payment = models.ForeignKey(
        "accountant.Payment",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="whatsapp_logs",
    )
    purpose = models.CharField(
        max_length=32,
        choices=WhatsAppMessageTemplate.Purpose.choices,
        default=WhatsAppMessageTemplate.Purpose.CUSTOM,
    )
    recipient_phone = models.CharField(max_length=32)
    recipient_name = models.CharField(max_length=160, blank=True)
    rendered_body = models.TextField()
    trigger_mode = models.CharField(max_length=10, choices=TriggerMode.choices, default=TriggerMode.MANUAL)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    provider_message_id = models.CharField(max_length=120, blank=True)
    error_message = models.TextField(blank=True)
    attempt_count = models.PositiveIntegerField(default=0)
    scheduled_for = models.DateTimeField(null=True, blank=True)
    dedupe_key = models.CharField(max_length=160, null=True, blank=True, unique=True)
    created_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="sent_whatsapp_logs",
    )
    sent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["institute", "status", "-created_at"], name="wa_log_inst_stat_dt_idx"),
            models.Index(fields=["institute", "purpose", "-created_at"], name="wa_log_inst_purp_dt_idx"),
            models.Index(fields=["status", "scheduled_for"], name="wa_log_stat_sched_idx"),
        ]

    def __str__(self):
        return f"[{self.status}] {self.recipient_phone} ({self.get_purpose_display()})"


class InstituteEmailConfig(models.Model):
    """Per-institute custom SMTP email configuration (falls back to platform defaults when disabled)."""

    institute = models.OneToOneField(
        "super_admin.Institute",
        on_delete=models.CASCADE,
        related_name="email_config",
    )
    is_enabled = models.BooleanField(default=False)
    sender_name = models.CharField(max_length=120, blank=True)
    from_email = models.EmailField(blank=True)
    reply_to_email = models.EmailField(blank=True)
    smtp_host = models.CharField(max_length=160, default="smtp.gmail.com", blank=True)
    smtp_port = models.PositiveIntegerField(default=587)
    use_tls = models.BooleanField(default=True)
    use_ssl = models.BooleanField(default=False)
    smtp_username = models.CharField(max_length=160, blank=True)
    smtp_password = models.CharField(max_length=255, blank=True)

    send_student_welcome = models.BooleanField(default=True)
    send_payment_receipt = models.BooleanField(default=True)

    last_test_status = models.CharField(max_length=16, blank=True)
    last_test_error = models.TextField(blank=True)
    last_tested_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Institute Email Configuration"
        verbose_name_plural = "Institute Email Configurations"

    def __str__(self):
        state = "Enabled" if self.is_enabled else "Disabled"
        return f"{self.institute.name} Email ({state})"

    def clean(self):
        super().clean()
        if self.use_tls and self.use_ssl:
            raise ValidationError("Enable either TLS (port 587) or SSL (port 465), not both.")
        if self.is_enabled and not (self.smtp_host or "").strip():
            raise ValidationError({"smtp_host": "SMTP host is required when custom email is enabled."})
        if self.is_enabled and not (self.from_email or "").strip():
            raise ValidationError({"from_email": "From email address is required when custom email is enabled."})

    def formatted_from_email(self):
        addr = (self.from_email or "").strip()
        name = (self.sender_name or self.institute.name or "").strip()
        if name and addr:
            return f"{name} <{addr}>"
        return addr


class InstituteSmsConfig(models.Model):
    """Per-institute Text SMS gateway & DLT configuration."""

    class Provider(models.TextChoices):
        MSG91 = "MSG91", "MSG91"
        TEXTLOCAL = "TEXTLOCAL", "Textlocal"
        TWILIO = "TWILIO", "Twilio"
        CUSTOM_HTTP = "CUSTOM_HTTP", "Custom HTTP Gateway"

    class SendMode(models.TextChoices):
        OFF = "OFF", "Off"
        MANUAL = "MANUAL", "Manual"
        AUTO = "AUTO", "Automatic"

    institute = models.OneToOneField(
        "super_admin.Institute",
        on_delete=models.CASCADE,
        related_name="sms_config",
    )
    is_enabled = models.BooleanField(default=False)
    provider = models.CharField(max_length=20, choices=Provider.choices, default=Provider.MSG91)
    sender_id = models.CharField(max_length=20, blank=True)
    dlt_entity_id = models.CharField(max_length=64, blank=True)
    api_url = models.CharField(max_length=255, blank=True)
    api_key = models.CharField(max_length=255, blank=True)
    api_secret = models.CharField(max_length=255, blank=True)
    default_country_code = models.CharField(max_length=6, default="91")

    send_mode_admission = models.CharField(max_length=10, choices=SendMode.choices, default=SendMode.MANUAL)
    send_mode_fee_received = models.CharField(max_length=10, choices=SendMode.choices, default=SendMode.MANUAL)
    dlt_template_admission = models.CharField(max_length=80, blank=True)
    dlt_template_fee_received = models.CharField(max_length=80, blank=True)

    last_test_status = models.CharField(max_length=16, blank=True)
    last_test_error = models.TextField(blank=True)
    last_tested_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Institute SMS Configuration"
        verbose_name_plural = "Institute SMS Configurations"

    def __str__(self):
        state = "Enabled" if self.is_enabled else "Disabled"
        return f"{self.institute.name} SMS ({self.get_provider_display()} - {state})"

    def clean(self):
        super().clean()
        if self.is_enabled and not (self.sender_id or "").strip():
            raise ValidationError({"sender_id": "Sender ID is required when SMS is enabled."})
        if self.is_enabled and self.provider == self.Provider.CUSTOM_HTTP and not (self.api_url or "").strip():
            raise ValidationError({"api_url": "API endpoint URL is required for Custom HTTP Gateway."})

    def save(self, *args, **kwargs):
        cc = "".join(ch for ch in str(self.default_country_code or "") if ch.isdigit())
        self.default_country_code = cc or "91"
        super().save(*args, **kwargs)


