from django.contrib import admin

from .models import (
    InstituteEmailConfig,
    InstituteSmsConfig,
    WhatsAppInstituteSession,
    WhatsAppMessageLog,
    WhatsAppMessageTemplate,
)


@admin.register(InstituteSmsConfig)
class InstituteSmsConfigAdmin(admin.ModelAdmin):
    list_display = ("institute", "provider", "is_enabled", "sender_id", "last_test_status", "updated_at")
    list_filter = ("provider", "is_enabled", "last_test_status")
    search_fields = ("institute__name", "sender_id", "dlt_entity_id")
    exclude = ("api_key", "api_secret")


@admin.register(InstituteEmailConfig)
class InstituteEmailConfigAdmin(admin.ModelAdmin):
    list_display = ("institute", "is_enabled", "from_email", "smtp_host", "smtp_port", "last_test_status", "updated_at")
    list_filter = ("is_enabled", "last_test_status")
    search_fields = ("institute__name", "from_email", "smtp_host")
    exclude = ("smtp_password",)


@admin.register(WhatsAppInstituteSession)
class WhatsAppInstituteSessionAdmin(admin.ModelAdmin):
    list_display = (
        "institute",
        "is_enabled",
        "status",
        "connected_phone",
        "send_mode_admission",
        "send_mode_fee_received",
        "send_mode_birthday",
        "birthday_send_time",
        "updated_at",
    )
    list_filter = ("status", "is_enabled", "send_mode_admission", "send_mode_fee_received", "send_mode_birthday")
    search_fields = ("institute__name", "session_key", "connected_phone")
    readonly_fields = ("session_key", "last_qr_data", "last_connected_at", "last_checked_at")


@admin.register(WhatsAppMessageTemplate)
class WhatsAppMessageTemplateAdmin(admin.ModelAdmin):
    list_display = ("institute", "name", "purpose", "is_default", "is_active", "updated_at")
    list_filter = ("purpose", "is_default", "is_active")
    search_fields = ("institute__name", "name", "body")


@admin.register(WhatsAppMessageLog)
class WhatsAppMessageLogAdmin(admin.ModelAdmin):
    list_display = (
        "institute",
        "purpose",
        "recipient_phone",
        "recipient_name",
        "trigger_mode",
        "status",
        "scheduled_for",
        "attempt_count",
        "sent_at",
    )
    list_filter = ("status", "trigger_mode", "purpose")
    search_fields = ("institute__name", "recipient_phone", "recipient_name", "rendered_body")
    readonly_fields = ("provider_message_id", "dedupe_key", "created_at", "updated_at")
