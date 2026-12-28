"""Views for multi-tenant SaaS WhatsApp Bridge dashboard, QR login, templates, and message queue."""

import json

from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from accountant.models import Payment
from permissions import feature_required, user_has_features
from student_parent.models import StudentProfile

from .forms import ManualWhatsAppMessageForm, WhatsAppSettingsForm, WhatsAppTemplateForm
from .models import WhatsAppInstituteSession, WhatsAppMessageLog, WhatsAppMessageTemplate
from .services import (
    BridgeClient,
    TEMPLATE_VARIABLES_BY_PURPOSE,
    build_payment_template_context,
    build_student_template_context,
    ensure_starter_templates,
    get_default_template,
    get_or_create_institute_session,
    normalize_phone,
    render_template_text,
    resolve_student_recipients,
    send_log_entry,
    sync_session_status_from_bridge,
)

WA_VIEW_PERMS = (
    "operations.whatsapp_view",
    "operations.whatsapp_manage",
    "operations.whatsapp_templates",
    "operations.whatsapp_send",
)


def _current_institute(request):
    from institute_admin.views import get_current_institute

    return get_current_institute(request)


@feature_required(*WA_VIEW_PERMS)
def whatsapp_dashboard(request):
    institute = _current_institute(request)
    session = get_or_create_institute_session(institute)
    can_manage = user_has_features(request.user, ("operations.whatsapp_manage",))
    can_templates = user_has_features(request.user, ("operations.whatsapp_templates",))
    can_send = user_has_features(request.user, ("operations.whatsapp_send",))

    if request.method == "POST":
        if not can_manage:
            from permissions import access_denied_response

            return access_denied_response(request, ("operations.whatsapp_manage",))
        form = WhatsAppSettingsForm(request.POST, instance=session)
        if form.is_valid():
            form.save()
            messages.success(request, "WhatsApp Bridge settings saved successfully.")
            return redirect("whatsapp_bridge:dashboard")
    else:
        form = WhatsAppSettingsForm(instance=session)

    # Lightweight health check without wiping session state
    bridge_health = BridgeClient.health()
    bridge_online = bool(bridge_health.get("ok"))
    bridge_auth_error = not bridge_online and bridge_health.get("status_code") == 401
    counts = WhatsAppMessageLog.objects.filter(institute=institute).aggregate(
        total=Count("pk"),
        sent=Count("pk", filter=Q(status=WhatsAppMessageLog.Status.SENT)),
        pending=Count("pk", filter=Q(status=WhatsAppMessageLog.Status.PENDING)),
        failed=Count("pk", filter=Q(status=WhatsAppMessageLog.Status.FAILED)),
    )
    today_local = timezone.localdate()
    today_stats = WhatsAppMessageLog.objects.filter(
        institute=institute,
        created_at__date=today_local,
    ).aggregate(
        sent=Count("pk", filter=Q(status=WhatsAppMessageLog.Status.SENT)),
        pending=Count("pk", filter=Q(status=WhatsAppMessageLog.Status.PENDING)),
        failed=Count("pk", filter=Q(status=WhatsAppMessageLog.Status.FAILED)),
    )
    next_scheduled = (
        WhatsAppMessageLog.objects.filter(
            institute=institute,
            status=WhatsAppMessageLog.Status.PENDING,
            scheduled_for__isnull=False,
        )
        .order_by("scheduled_for")
        .values_list("scheduled_for", flat=True)
        .first()
    )
    template_count = WhatsAppMessageTemplate.objects.filter(institute=institute, is_active=True).count()
    recent_logs = WhatsAppMessageLog.objects.filter(institute=institute).select_related("student", "student__user")[:6]

    return render(
        request,
        "whatsapp_bridge/dashboard.html",
        {
            "active_wa_tab": "settings",
            "session": session,
            "form": form,
            "bridge_online": bridge_online,
            "bridge_auth_error": bridge_auth_error,
            "bridge_error": "" if bridge_online else bridge_health.get("error", "Bridge service offline."),
            "stats": counts,
            "today_stats": today_stats,
            "next_scheduled": next_scheduled,
            "template_count": template_count,
            "recent_logs": recent_logs,
            "can_manage": can_manage,
            "can_templates": can_templates,
            "can_send": can_send,
        },
    )


@feature_required(*WA_VIEW_PERMS)
@require_GET
def session_status_api(request):
    institute = _current_institute(request)
    session = get_or_create_institute_session(institute)
    result = sync_session_status_from_bridge(session, start_if_missing=False)
    return JsonResponse(
        {
            "ok": bool(result.get("ok")),
            "offline": bool(result.get("offline")),
            "status": session.status,
            "status_display": session.get_status_display(),
            "connected_phone": session.connected_phone,
            "connected_name": session.connected_name,
            "last_connected_at": (
                timezone.localtime(session.last_connected_at).strftime("%d %b %Y, %H:%M")
                if session.last_connected_at
                else ""
            ),
            "last_checked_at": (
                timezone.localtime(session.last_checked_at).strftime("%d %b %Y, %H:%M")
                if session.last_checked_at
                else ""
            ),
            "qr": session.last_qr_data if session.status == WhatsAppInstituteSession.Status.QR_PENDING else "",
            "error": session.last_error,
        }
    )


@feature_required("operations.whatsapp_manage")
@require_POST
def session_connect(request):
    institute = _current_institute(request)
    session = get_or_create_institute_session(institute)
    result = sync_session_status_from_bridge(session, start_if_missing=True)
    if result.get("ok"):
        if session.status == WhatsAppInstituteSession.Status.CONNECTED:
            messages.success(request, "WhatsApp is already connected for this institute.")
        else:
            messages.info(request, "Session started. Scan the QR code with this institute's WhatsApp mobile app.")
    else:
        messages.warning(request, result.get("error") or "Could not start WhatsApp Bridge session.")
    return redirect("whatsapp_bridge:dashboard")


@feature_required("operations.whatsapp_manage")
@require_POST
def session_disconnect(request):
    institute = _current_institute(request)
    session = get_or_create_institute_session(institute)
    result = BridgeClient.logout_session(session.session_key)
    session.status = WhatsAppInstituteSession.Status.DISCONNECTED
    session.connected_phone = ""
    session.connected_name = ""
    session.last_qr_data = ""
    session.last_error = "" if result.get("ok") else str(result.get("error") or "")
    session.save(
        update_fields=[
            "status",
            "connected_phone",
            "connected_name",
            "last_qr_data",
            "last_error",
            "updated_at",
        ]
    )
    if result.get("ok"):
        messages.success(request, "WhatsApp account disconnected for this institute.")
    else:
        messages.warning(request, f"Session cleared locally. Bridge note: {result.get('error')}")
    return redirect("whatsapp_bridge:dashboard")


@feature_required("operations.whatsapp_send")
@require_POST
def send_test_message(request):
    institute = _current_institute(request)
    session = get_or_create_institute_session(institute)
    phone = normalize_phone(request.POST.get("test_phone"), session.default_country_code)
    custom_text = (request.POST.get("test_message") or "").strip() or (
        f"Hello from {institute.name}! Your UltraCoachMatrix WhatsApp Bridge test message succeeded."
    )
    if not phone:
        messages.error(request, "Enter a valid 10–15 digit WhatsApp phone number.")
        return redirect("whatsapp_bridge:dashboard")
    if not session.is_enabled:
        messages.warning(request, "Enable WhatsApp Bridge in settings before sending messages.")
        return redirect("whatsapp_bridge:dashboard")

    log = WhatsAppMessageLog.objects.create(
        institute=institute,
        purpose=WhatsAppMessageTemplate.Purpose.CUSTOM,
        recipient_phone=phone,
        recipient_name="Test Recipient",
        rendered_body=custom_text,
        trigger_mode=WhatsAppMessageLog.TriggerMode.MANUAL,
        status=WhatsAppMessageLog.Status.PENDING,
        created_by=request.user,
    )
    updated = send_log_entry(log.pk)
    if updated and updated.status == WhatsAppMessageLog.Status.SENT:
        messages.success(request, f"Test message sent to +{phone}.")
    else:
        messages.error(request, f"Test message failed: {updated.error_message if updated else 'Unknown error'}")
    return redirect("whatsapp_bridge:dashboard")


@feature_required(*WA_VIEW_PERMS)
def template_list(request):
    institute = _current_institute(request)
    ensure_starter_templates(institute)
    purpose_filter = (request.GET.get("purpose") or "").strip()
    templates_qs = WhatsAppMessageTemplate.objects.filter(institute=institute)
    if purpose_filter in dict(WhatsAppMessageTemplate.Purpose.choices):
        templates_qs = templates_qs.filter(purpose=purpose_filter)
    return render(
        request,
        "whatsapp_bridge/templates.html",
        {
            "active_wa_tab": "templates",
            "templates": templates_qs,
            "purpose_choices": WhatsAppMessageTemplate.Purpose.choices,
            "purpose_filter": purpose_filter,
            "can_manage": user_has_features(request.user, ("operations.whatsapp_manage",)),
            "can_templates": user_has_features(request.user, ("operations.whatsapp_templates",)),
            "can_send": user_has_features(request.user, ("operations.whatsapp_send",)),
        },
    )


def _variables_json():
    return json.dumps(
        {
            purpose: [{"key": k, "label": label} for k, label in items]
            for purpose, items in TEMPLATE_VARIABLES_BY_PURPOSE.items()
        }
    )


@feature_required("operations.whatsapp_templates")
def template_create(request):
    institute = _current_institute(request)
    if request.method == "POST":
        form = WhatsAppTemplateForm(request.POST)
        if form.is_valid():
            tpl = form.save(commit=False)
            tpl.institute = institute
            tpl.created_by = request.user
            tpl.save()
            messages.success(request, f"Template '{tpl.name}' created.")
            return redirect("whatsapp_bridge:template_list")
    else:
        initial = {}
        preset_purpose = (request.GET.get("purpose") or "").strip()
        if preset_purpose in dict(WhatsAppMessageTemplate.Purpose.choices):
            initial["purpose"] = preset_purpose
        form = WhatsAppTemplateForm(initial=initial)

    return render(
        request,
        "whatsapp_bridge/template_form.html",
        {
            "active_wa_tab": "templates",
            "form": form,
            "page_title": "Create WhatsApp Template",
            "submit_label": "Save Template",
            "variables_json": _variables_json(),
            "institute": institute,
        },
    )


@feature_required("operations.whatsapp_templates")
def template_update(request, pk):
    institute = _current_institute(request)
    tpl = get_object_or_404(WhatsAppMessageTemplate, pk=pk, institute=institute)
    if request.method == "POST":
        form = WhatsAppTemplateForm(request.POST, instance=tpl)
        if form.is_valid():
            form.save()
            messages.success(request, f"Template '{tpl.name}' updated.")
            return redirect("whatsapp_bridge:template_list")
    else:
        form = WhatsAppTemplateForm(instance=tpl)

    return render(
        request,
        "whatsapp_bridge/template_form.html",
        {
            "active_wa_tab": "templates",
            "form": form,
            "tpl": tpl,
            "page_title": f"Edit Template: {tpl.name}",
            "submit_label": "Update Template",
            "variables_json": _variables_json(),
            "institute": institute,
        },
    )


@feature_required("operations.whatsapp_templates")
@require_POST
def template_set_default(request, pk):
    institute = _current_institute(request)
    tpl = get_object_or_404(WhatsAppMessageTemplate, pk=pk, institute=institute)
    tpl.is_active = True
    tpl.is_default = True
    tpl.save()
    messages.success(request, f"'{tpl.name}' is now the default for {tpl.get_purpose_display()}.")
    return redirect("whatsapp_bridge:template_list")


@feature_required("operations.whatsapp_templates")
@require_POST
def template_delete(request, pk):
    institute = _current_institute(request)
    tpl = get_object_or_404(WhatsAppMessageTemplate, pk=pk, institute=institute)
    name = tpl.name
    tpl.delete()
    messages.success(request, f"Template '{name}' deleted.")
    return redirect("whatsapp_bridge:template_list")


@feature_required(*WA_VIEW_PERMS)
def message_logs(request):
    institute = _current_institute(request)
    session = get_or_create_institute_session(institute)
    status_filter = (request.GET.get("status") or "").strip()
    purpose_filter = (request.GET.get("purpose") or "").strip()
    search = (request.GET.get("q") or "").strip()

    logs_qs = (
        WhatsAppMessageLog.objects.filter(institute=institute)
        .select_related("student", "student__user", "template", "payment")
        .order_by("-created_at", "-pk")
    )
    if status_filter in dict(WhatsAppMessageLog.Status.choices):
        logs_qs = logs_qs.filter(status=status_filter)
    if purpose_filter in dict(WhatsAppMessageTemplate.Purpose.choices):
        logs_qs = logs_qs.filter(purpose=purpose_filter)
    if search:
        logs_qs = logs_qs.filter(
            Q(recipient_phone__icontains=search)
            | Q(recipient_name__icontains=search)
            | Q(rendered_body__icontains=search)
            | Q(student__admission_number__icontains=search)
        )

    counts = WhatsAppMessageLog.objects.filter(institute=institute).aggregate(
        total=Count("pk"),
        sent=Count("pk", filter=Q(status=WhatsAppMessageLog.Status.SENT)),
        pending=Count("pk", filter=Q(status=WhatsAppMessageLog.Status.PENDING)),
        failed=Count("pk", filter=Q(status=WhatsAppMessageLog.Status.FAILED)),
    )
    page_obj = Paginator(logs_qs, 25).get_page(request.GET.get("page"))

    return render(
        request,
        "whatsapp_bridge/logs.html",
        {
            "active_wa_tab": "logs",
            "session": session,
            "page_obj": page_obj,
            "stats": counts,
            "status_choices": WhatsAppMessageLog.Status.choices,
            "purpose_choices": WhatsAppMessageTemplate.Purpose.choices,
            "status_filter": status_filter,
            "purpose_filter": purpose_filter,
            "search": search,
            "compose_form": ManualWhatsAppMessageForm(),
            "can_manage": user_has_features(request.user, ("operations.whatsapp_manage",)),
            "can_templates": user_has_features(request.user, ("operations.whatsapp_templates",)),
            "can_send": user_has_features(request.user, ("operations.whatsapp_send",)),
        },
    )


@feature_required("operations.whatsapp_send")
@require_POST
def message_send_now(request, pk):
    institute = _current_institute(request)
    log = get_object_or_404(WhatsAppMessageLog, pk=pk, institute=institute)
    if log.status == WhatsAppMessageLog.Status.SENT:
        messages.info(request, "This message has already been sent.")
        return redirect("whatsapp_bridge:message_logs")
    if log.status == WhatsAppMessageLog.Status.CANCELLED:
        log.status = WhatsAppMessageLog.Status.PENDING
        log.save(update_fields=["status", "updated_at"])

    updated = send_log_entry(log.pk)
    if updated and updated.status == WhatsAppMessageLog.Status.SENT:
        messages.success(request, f"Message sent to +{updated.recipient_phone}.")
    else:
        messages.error(request, f"Send failed: {updated.error_message if updated else 'Unknown error'}")
    return redirect("whatsapp_bridge:message_logs")


@feature_required("operations.whatsapp_send")
@require_POST
def message_cancel(request, pk):
    institute = _current_institute(request)
    log = get_object_or_404(WhatsAppMessageLog, pk=pk, institute=institute)
    if log.status == WhatsAppMessageLog.Status.SENT:
        messages.warning(request, "Already-sent messages cannot be cancelled.")
    else:
        log.status = WhatsAppMessageLog.Status.CANCELLED
        log.save(update_fields=["status", "updated_at"])
        messages.success(request, "Queued message cancelled.")
    return redirect("whatsapp_bridge:message_logs")


@feature_required("operations.whatsapp_send")
@require_POST
def compose_manual_send(request):
    institute = _current_institute(request)
    session = get_or_create_institute_session(institute)
    form = ManualWhatsAppMessageForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Please enter a valid phone number and message text.")
        return redirect("whatsapp_bridge:message_logs")

    phone = normalize_phone(form.cleaned_data["phone"], session.default_country_code)
    if not phone:
        messages.error(request, "Phone number must contain 10–15 valid digits.")
        return redirect("whatsapp_bridge:message_logs")

    log = WhatsAppMessageLog.objects.create(
        institute=institute,
        purpose=form.cleaned_data["purpose"],
        recipient_phone=phone,
        recipient_name=(form.cleaned_data.get("recipient_name") or "").strip(),
        rendered_body=form.cleaned_data["message"].strip(),
        trigger_mode=WhatsAppMessageLog.TriggerMode.MANUAL,
        status=WhatsAppMessageLog.Status.PENDING,
        created_by=request.user,
    )
    updated = send_log_entry(log.pk)
    if updated and updated.status == WhatsAppMessageLog.Status.SENT:
        messages.success(request, f"Message sent to +{phone}.")
    else:
        messages.error(request, f"Queued but send failed: {updated.error_message if updated else 'Unknown error'}")
    return redirect("whatsapp_bridge:message_logs")


@feature_required("operations.whatsapp_send")
@require_POST
def send_student_quick(request, student_pk):
    institute = _current_institute(request)
    session = get_or_create_institute_session(institute)
    student = get_object_or_404(
        StudentProfile.objects.select_related("user", "institute").prefetch_related("guardians"),
        pk=student_pk,
        institute=institute,
    )
    purpose = (request.POST.get("purpose") or WhatsAppMessageTemplate.Purpose.STUDENT_ADMISSION).strip()
    if purpose not in dict(WhatsAppMessageTemplate.Purpose.choices):
        purpose = WhatsAppMessageTemplate.Purpose.CUSTOM
    custom_text = (request.POST.get("custom_message") or "").strip()

    template = get_default_template(institute, purpose)
    if custom_text and (not template or purpose == WhatsAppMessageTemplate.Purpose.CUSTOM):
        rendered = custom_text
    elif template:
        ctx = build_student_template_context(student, custom_message=custom_text)
        rendered = render_template_text(template.body, ctx)
    else:
        rendered = custom_text

    if not rendered:
        messages.error(request, "No template or message text found to send.")
        return redirect("institute_admin:student_dashboard", pk=student.pk)

    recipients = resolve_student_recipients(
        student,
        priority=session.recipient_priority,
        default_country_code=session.default_country_code,
    )
    if not recipients:
        messages.error(request, "No valid parent/guardian phone number is saved for this student.")
        return redirect("institute_admin:student_dashboard", pk=student.pk)

    sent_count = 0
    last_err = ""
    for phone, name in recipients:
        log = WhatsAppMessageLog.objects.create(
            institute=institute,
            template=template,
            student=student,
            purpose=purpose,
            recipient_phone=phone,
            recipient_name=name,
            rendered_body=rendered,
            trigger_mode=WhatsAppMessageLog.TriggerMode.MANUAL,
            status=WhatsAppMessageLog.Status.PENDING,
            created_by=request.user,
        )
        res = send_log_entry(log.pk)
        if res and res.status == WhatsAppMessageLog.Status.SENT:
            sent_count += 1
        elif res:
            last_err = res.error_message

    if sent_count:
        messages.success(request, f"WhatsApp message sent to {sent_count} recipient(s).")
    else:
        messages.error(request, f"WhatsApp send failed: {last_err or 'Check WhatsApp Bridge connection.'}")
    next_url = request.POST.get("next") or ""
    if next_url.startswith("/"):
        return redirect(next_url)
    return redirect("institute_admin:student_dashboard", pk=student.pk)


@feature_required("operations.whatsapp_send")
@require_POST
def send_payment_receipt_whatsapp(request, payment_pk):
    institute = _current_institute(request)
    session = get_or_create_institute_session(institute)
    payment = get_object_or_404(
        Payment.objects.select_related(
            "invoice",
            "invoice__student",
            "invoice__student__user",
            "invoice__student__institute",
            "invoice__academic_session",
            "invoice__academic_session__academic_year",
        ).prefetch_related("invoice__student__guardians"),
        pk=payment_pk,
        invoice__student__institute=institute,
    )
    student = payment.invoice.student
    template = get_default_template(institute, WhatsAppMessageTemplate.Purpose.FEE_RECEIVED)
    if not template:
        messages.error(request, "Create a Fee Received WhatsApp template first.")
        return redirect("institute_admin:payment_receipt", pk=payment.pk)

    ctx = build_payment_template_context(payment)
    rendered = render_template_text(template.body, ctx)
    recipients = resolve_student_recipients(
        student,
        priority=session.recipient_priority,
        default_country_code=session.default_country_code,
    )
    if not recipients:
        messages.error(request, "No valid parent/guardian phone number is saved for this student.")
        return redirect("institute_admin:payment_receipt", pk=payment.pk)

    sent_count = 0
    last_err = ""
    for phone, name in recipients:
        log = WhatsAppMessageLog.objects.create(
            institute=institute,
            template=template,
            student=student,
            payment=payment,
            purpose=WhatsAppMessageTemplate.Purpose.FEE_RECEIVED,
            recipient_phone=phone,
            recipient_name=name,
            rendered_body=rendered,
            trigger_mode=WhatsAppMessageLog.TriggerMode.MANUAL,
            status=WhatsAppMessageLog.Status.PENDING,
            created_by=request.user,
        )
        res = send_log_entry(log.pk)
        if res and res.status == WhatsAppMessageLog.Status.SENT:
            sent_count += 1
        elif res:
            last_err = res.error_message

    if sent_count:
        messages.success(request, f"Fee receipt sent on WhatsApp to {sent_count} recipient(s).")
    else:
        messages.error(request, f"WhatsApp send failed: {last_err or 'Check WhatsApp Bridge connection.'}")
    return redirect("institute_admin:payment_receipt", pk=payment.pk)


@feature_required("admin.settings", *WA_VIEW_PERMS)
def email_settings(request):
    from django.core.exceptions import ValidationError

    from .forms import InstituteEmailConfigForm
    from .models import InstituteEmailConfig

    institute = _current_institute(request)
    config, _ = InstituteEmailConfig.objects.get_or_create(
        institute=institute,
        defaults={
            "sender_name": institute.name,
            "from_email": getattr(institute, "email", "") or "",
        },
    )
    can_manage = user_has_features(request.user, ("admin.settings", "operations.whatsapp_manage"))

    if request.method == "POST":
        if not can_manage:
            from permissions import access_denied_response

            return access_denied_response(request, ("admin.settings", "operations.whatsapp_manage"))
        form = InstituteEmailConfigForm(request.POST, instance=config)
        if form.is_valid():
            try:
                form.save()
                messages.success(request, "Email (SMTP) settings saved successfully.")
                return redirect("whatsapp_bridge:email_settings")
            except ValidationError as exc:
                form.add_error(None, "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc))
    else:
        form = InstituteEmailConfigForm(instance=config)

    return render(
        request,
        "whatsapp_bridge/email_settings.html",
        {
            "config": config,
            "form": form,
            "has_saved_password": bool(config.smtp_password),
            "can_manage": can_manage,
        },
    )


@feature_required("admin.settings", "operations.whatsapp_manage")
@require_POST
def email_test_send(request):
    from django.core.mail import EmailMessage, get_connection
    from django.core.validators import validate_email
    from django.core.exceptions import ValidationError
    from django.utils import timezone

    from .models import InstituteEmailConfig

    institute = _current_institute(request)
    config = InstituteEmailConfig.objects.filter(institute=institute).first()
    test_to = (request.POST.get("test_email") or "").strip()
    try:
        validate_email(test_to)
    except ValidationError:
        messages.error(request, "Enter a valid recipient email address.")
        return redirect("whatsapp_bridge:email_settings")

    if not config or not (config.smtp_host or "").strip() or not (config.from_email or "").strip():
        messages.error(request, "Save your SMTP Host and From Email before sending a test email.")
        return redirect("whatsapp_bridge:email_settings")

    try:
        conn = get_connection(
            backend="django.core.mail.backends.smtp.EmailBackend",
            host=config.smtp_host.strip(),
            port=config.smtp_port or 587,
            username=config.smtp_username or "",
            password=config.smtp_password or "",
            use_tls=bool(config.use_tls),
            use_ssl=bool(config.use_ssl),
            timeout=10,
            fail_silently=False,
        )
        email = EmailMessage(
            subject=f"Test Email - {institute.name}",
            body=(
                f"Hello,\n\n"
                f"Your custom email configuration for {institute.name} is working properly.\n\n"
                f"Sent from UltraCoachMatrix."
            ),
            from_email=config.formatted_from_email(),
            to=[test_to],
            reply_to=[config.reply_to_email] if config.reply_to_email else None,
            connection=conn,
        )
        email.send(fail_silently=False)
        config.last_test_status = "SUCCESS"
        config.last_test_error = ""
        config.last_tested_at = timezone.now()
        config.save(update_fields=["last_test_status", "last_test_error", "last_tested_at", "updated_at"])
        messages.success(request, f"Test email sent successfully to {test_to}.")
    except Exception as exc:
        config.last_test_status = "FAILED"
        config.last_test_error = str(exc)
        config.last_tested_at = timezone.now()
        config.save(update_fields=["last_test_status", "last_test_error", "last_tested_at", "updated_at"])
        messages.error(request, f"Test email failed: {exc}")

    return redirect("whatsapp_bridge:email_settings")


@feature_required("admin.settings", *WA_VIEW_PERMS)
def sms_settings(request):
    from django.core.exceptions import ValidationError

    from .forms import InstituteSmsConfigForm
    from .models import InstituteSmsConfig

    institute = _current_institute(request)
    config, _ = InstituteSmsConfig.objects.get_or_create(institute=institute)
    can_manage = user_has_features(request.user, ("admin.settings", "operations.whatsapp_manage"))

    if request.method == "POST":
        if not can_manage:
            from permissions import access_denied_response

            return access_denied_response(request, ("admin.settings", "operations.whatsapp_manage"))
        form = InstituteSmsConfigForm(request.POST, instance=config)
        if form.is_valid():
            try:
                form.save()
                messages.success(request, "Text SMS settings saved successfully.")
                return redirect("whatsapp_bridge:sms_settings")
            except ValidationError as exc:
                form.add_error(None, "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc))
    else:
        form = InstituteSmsConfigForm(instance=config)

    return render(
        request,
        "whatsapp_bridge/sms_settings.html",
        {
            "config": config,
            "form": form,
            "has_saved_key": bool(config.api_key),
            "has_saved_secret": bool(config.api_secret),
            "can_manage": can_manage,
        },
    )


@feature_required("admin.settings", "operations.whatsapp_manage")
@require_POST
def sms_test_send(request):
    from django.utils import timezone

    from .models import InstituteSmsConfig
    from .sms_service import send_sms_via_config

    institute = _current_institute(request)
    config = InstituteSmsConfig.objects.filter(institute=institute).first()
    test_phone = (request.POST.get("test_phone") or "").strip()
    test_text = (request.POST.get("test_message") or "").strip() or (
        f"Test SMS from {institute.name}. Your SMS settings are working."
    )
    if not config:
        messages.error(request, "Save your SMS gateway settings before sending a test SMS.")
        return redirect("whatsapp_bridge:sms_settings")

    result = send_sms_via_config(config, test_phone, test_text)
    config.last_tested_at = timezone.now()
    if result.get("ok"):
        config.last_test_status = "SUCCESS"
        config.last_test_error = ""
        messages.success(request, f"Test SMS sent successfully to {test_phone}.")
    else:
        config.last_test_status = "FAILED"
        config.last_test_error = str(result.get("error") or "Unknown error")
        messages.error(request, f"Test SMS failed: {config.last_test_error}")
    config.save(update_fields=["last_test_status", "last_test_error", "last_tested_at", "updated_at"])
    return redirect("whatsapp_bridge:sms_settings")

