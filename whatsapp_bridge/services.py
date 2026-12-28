"""Multi-tenant WhatsApp Bridge service layer, template engine, and safe background sender."""

import calendar
import datetime
import json
import logging
import random
import re
import threading
import urllib.error
import urllib.request
from decimal import Decimal

from django.conf import settings
from django.db import IntegrityError, close_old_connections, transaction
from django.db.models import Max, Q, Sum
from django.utils import timezone

from .models import WhatsAppInstituteSession, WhatsAppMessageLog, WhatsAppMessageTemplate

logger = logging.getLogger(__name__)

_VAR_PATTERN = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")

TEMPLATE_VARIABLES_BY_PURPOSE = {
    WhatsAppMessageTemplate.Purpose.STUDENT_ADMISSION: (
        ("school_name", "Institute / School Name"),
        ("student_name", "Full Student Name"),
        ("admission_number", "Admission Number"),
        ("class_name", "Class / Course"),
        ("division_name", "Division / Batch"),
        ("academic_year", "Academic Session"),
        ("parent_name", "Parent / Guardian Name"),
        ("joined_on", "Admission Date"),
    ),
    WhatsAppMessageTemplate.Purpose.FEE_RECEIVED: (
        ("school_name", "Institute / School Name"),
        ("student_name", "Full Student Name"),
        ("admission_number", "Admission Number"),
        ("class_name", "Class / Course"),
        ("division_name", "Division / Batch"),
        ("receipt_number", "Receipt Number"),
        ("fee_title", "Fee Head / Title"),
        ("amount_paid", "Amount Paid"),
        ("payment_method", "Payment Mode"),
        ("paid_on", "Payment Date"),
        ("balance_due", "Remaining Due Balance"),
    ),
    WhatsAppMessageTemplate.Purpose.FEE_REMINDER: (
        ("school_name", "Institute / School Name"),
        ("student_name", "Full Student Name"),
        ("admission_number", "Admission Number"),
        ("class_name", "Class / Course"),
        ("division_name", "Division / Batch"),
        ("balance_due", "Pending Due Amount"),
        ("parent_name", "Parent / Guardian Name"),
    ),
    WhatsAppMessageTemplate.Purpose.ATTENDANCE_ABSENT: (
        ("school_name", "Institute / School Name"),
        ("student_name", "Full Student Name"),
        ("class_name", "Class / Course"),
        ("division_name", "Division / Batch"),
        ("date", "Date"),
        ("parent_name", "Parent / Guardian Name"),
    ),
    WhatsAppMessageTemplate.Purpose.BIRTHDAY_WISH: (
        ("school_name", "Institute / School Name"),
        ("student_name", "Full Student Name"),
        ("class_name", "Class / Course"),
        ("division_name", "Division / Batch"),
    ),
    WhatsAppMessageTemplate.Purpose.EXAM_NOTICE: (
        ("school_name", "Institute / School Name"),
        ("student_name", "Full Student Name"),
        ("class_name", "Class / Course"),
        ("division_name", "Division / Batch"),
        ("custom_message", "Notice / Exam Details"),
    ),
    WhatsAppMessageTemplate.Purpose.CUSTOM: (
        ("school_name", "Institute / School Name"),
        ("student_name", "Full Student Name"),
        ("admission_number", "Admission Number"),
        ("class_name", "Class / Course"),
        ("division_name", "Division / Batch"),
        ("parent_name", "Parent / Guardian Name"),
        ("custom_message", "Custom Message"),
    ),
}

STARTER_TEMPLATES = (
    {
        "name": "Admission Welcome (Default)",
        "purpose": WhatsAppMessageTemplate.Purpose.STUDENT_ADMISSION,
        "is_default": True,
        "body": (
            "Welcome to *{{school_name}}*! 🎓\n\n"
            "Dear {{parent_name}},\n"
            "We are pleased to confirm the admission of *{{student_name}}*.\n\n"
            "• Admission No: {{admission_number}}\n"
            "• Class: {{class_name}} ({{division_name}})\n"
            "• Session: {{academic_year}}\n"
            "• Admission Date: {{joined_on}}\n\n"
            "Thank you for choosing {{school_name}}."
        ),
    },
    {
        "name": "Fee Payment Receipt (Default)",
        "purpose": WhatsAppMessageTemplate.Purpose.FEE_RECEIVED,
        "is_default": True,
        "body": (
            "*{{school_name}} — Fee Receipt* ✅\n\n"
            "Dear Parent,\n"
            "We have received the fee payment for *{{student_name}}* ({{admission_number}}).\n\n"
            "• Receipt No: {{receipt_number}}\n"
            "• Fee Head: {{fee_title}}\n"
            "• Amount Paid: Rs. {{amount_paid}}\n"
            "• Payment Mode: {{payment_method}}\n"
            "• Date: {{paid_on}}\n"
            "• Balance Due: Rs. {{balance_due}}\n\n"
            "Thank you for your timely payment!\n"
            "— {{school_name}}"
        ),
    },
    {
        "name": "Fee Due Reminder",
        "purpose": WhatsAppMessageTemplate.Purpose.FEE_REMINDER,
        "is_default": True,
        "body": (
            "Dear {{parent_name}},\n"
            "This is a gentle reminder from *{{school_name}}* that fees of *Rs. {{balance_due}}* "
            "are pending for *{{student_name}}* ({{class_name}} - {{division_name}}).\n\n"
            "Kindly arrange payment at your earliest convenience. Thank you!"
        ),
    },
    {
        "name": "Absence Alert",
        "purpose": WhatsAppMessageTemplate.Purpose.ATTENDANCE_ABSENT,
        "is_default": True,
        "body": (
            "Dear {{parent_name}},\n"
            "*{{student_name}}* ({{class_name}} - {{division_name}}) was marked *Absent* on {{date}}.\n\n"
            "If this was unplanned, kindly contact the school office.\n"
            "— {{school_name}}"
        ),
    },
    {
        "name": "Student Birthday Wish",
        "purpose": WhatsAppMessageTemplate.Purpose.BIRTHDAY_WISH,
        "is_default": True,
        "body": (
            "Happy Birthday *{{student_name}}*! 🎉🎂\n\n"
            "Wishing you a joyful year ahead filled with learning, success, and happiness.\n"
            "— Warm wishes from *{{school_name}}*"
        ),
    },
    {
        "name": "General / Custom Message",
        "purpose": WhatsAppMessageTemplate.Purpose.CUSTOM,
        "is_default": True,
        "body": (
            "Dear {{parent_name}},\n\n"
            "{{custom_message}}\n\n"
            "Student: {{student_name}} ({{class_name}} - {{division_name}})\n"
            "— {{school_name}}"
        ),
    },
)


def normalize_phone(raw_phone, default_country_code="91"):
    """Normalize phone into digits-only E.164 format (without '+'), returning '' if invalid."""
    digits = "".join(ch for ch in str(raw_phone or "") if ch.isdigit())
    if not digits:
        return ""
    if digits.startswith("00"):
        digits = digits[2:]
    cc = "".join(ch for ch in str(default_country_code or "91") if ch.isdigit()) or "91"
    if len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if len(digits) == 10:
        digits = f"{cc}{digits}"
    if 10 <= len(digits) <= 15:
        return digits
    return ""


def render_template_text(template_body, context):
    """Safe regex substitution for {{var}} placeholders (no template code execution)."""
    safe_ctx = {str(k): ("" if v is None else str(v)) for k, v in (context or {}).items()}
    return _VAR_PATTERN.sub(lambda m: safe_ctx.get(m.group(1), ""), str(template_body or "")).strip()


def get_or_create_institute_session(institute):
    session, _ = WhatsAppInstituteSession.objects.get_or_create(institute=institute)
    ensure_starter_templates(institute)
    return session


def ensure_starter_templates(institute):
    """Idempotently seed default templates for an institute when none exist yet."""
    if not institute:
        return 0
    existing_purposes = set(
        WhatsAppMessageTemplate.objects.filter(institute=institute).values_list("purpose", flat=True)
    )
    created = 0
    for item in STARTER_TEMPLATES:
        if item["purpose"] in existing_purposes:
            continue
        WhatsAppMessageTemplate.objects.create(
            institute=institute,
            name=item["name"],
            purpose=item["purpose"],
            body=item["body"],
            is_default=item["is_default"],
            is_active=True,
        )
        created += 1
    return created


def get_default_template(institute, purpose):
    ensure_starter_templates(institute)
    tpl = (
        WhatsAppMessageTemplate.objects.filter(
            institute=institute,
            purpose=purpose,
            is_active=True,
            is_default=True,
        )
        .order_by("-updated_at")
        .first()
    )
    if tpl:
        return tpl
    return (
        WhatsAppMessageTemplate.objects.filter(
            institute=institute,
            purpose=purpose,
            is_active=True,
        )
        .order_by("-updated_at")
        .first()
    )


def _bridge_config():
    base_url = str(getattr(settings, "WHATSAPP_BRIDGE_URL", "http://127.0.0.1:3100") or "").rstrip("/")
    api_key = str(getattr(settings, "WHATSAPP_BRIDGE_API_KEY", "") or "")
    timeout = float(getattr(settings, "WHATSAPP_BRIDGE_TIMEOUT", 10))
    return base_url, api_key, timeout


class BridgeClient:
    """Thin stdlib HTTP client communicating with the isolated multi-session Node.js sidecar."""

    @staticmethod
    def _request(method, path, payload=None, *, timeout=None):
        base_url, api_key, default_timeout = _bridge_config()
        if not base_url:
            return {"ok": False, "offline": True, "error": "WHATSAPP_BRIDGE_URL is not configured."}

        url = f"{base_url}{path}"
        headers = {"Accept": "application/json"}
        if api_key:
            headers["X-Bridge-Key"] = api_key
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
        try:
            with urllib.request.urlopen(req, timeout=timeout or default_timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                parsed = json.loads(raw) if raw else {}
                parsed.setdefault("ok", 200 <= resp.status < 300)
                return parsed
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
            try:
                err_data = json.loads(raw) if raw else {}
            except Exception:
                err_data = {}
            return {
                "ok": False,
                "status_code": exc.code,
                "error": err_data.get("error") or err_data.get("message") or f"Bridge HTTP {exc.code}",
            }
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return {
                "ok": False,
                "offline": True,
                "error": f"WhatsApp Bridge service is unreachable ({exc}). Start the sidecar service and retry.",
            }
        except Exception as exc:
            logger.exception("Unexpected WhatsApp bridge client error on %s %s", method, path)
            return {"ok": False, "error": str(exc)}

    @classmethod
    def health(cls):
        return cls._request("GET", "/health", timeout=3)

    @classmethod
    def start_session(cls, session_key):
        return cls._request("POST", f"/sessions/{session_key}/start", payload={}, timeout=15)

    @classmethod
    def session_status(cls, session_key):
        return cls._request("GET", f"/sessions/{session_key}/status", timeout=6)

    @classmethod
    def logout_session(cls, session_key):
        return cls._request("POST", f"/sessions/{session_key}/logout", payload={}, timeout=10)

    @classmethod
    def send_text(cls, session_key, to_phone, message):
        return cls._request(
            "POST",
            f"/sessions/{session_key}/send",
            payload={"to": to_phone, "message": message},
            timeout=15,
        )


def sync_session_status_from_bridge(session, *, start_if_missing=False):
    """Pull live session state/QR from sidecar and persist on WhatsAppInstituteSession."""
    result = (
        BridgeClient.start_session(session.session_key)
        if start_if_missing
        else BridgeClient.session_status(session.session_key)
    )
    now = timezone.now()
    session.last_checked_at = now

    if result.get("ok"):
        raw_status = str(result.get("status") or "").upper()
        valid_statuses = {choice for choice, _ in WhatsAppInstituteSession.Status.choices}
        if raw_status in valid_statuses:
            session.status = raw_status
        session.connected_phone = str(result.get("phone") or "").strip()[:32]
        session.connected_name = str(result.get("name") or "").strip()[:160]
        if session.status == WhatsAppInstituteSession.Status.CONNECTED:
            session.last_qr_data = ""
            session.last_error = ""
            if not session.last_connected_at:
                session.last_connected_at = now
        elif result.get("qr"):
            session.last_qr_data = str(result.get("qr"))
            session.last_error = ""
        elif result.get("lastError"):
            session.last_error = str(result.get("lastError"))
    else:
        session.last_error = str(result.get("error") or "Unable to reach WhatsApp Bridge.")
        if result.get("offline"):
            # Do not wipe previous connected_phone metadata; surface offline error cleanly
            pass
        else:
            session.status = WhatsAppInstituteSession.Status.ERROR

    session.save(
        update_fields=[
            "status",
            "connected_phone",
            "connected_name",
            "last_qr_data",
            "last_error",
            "last_connected_at",
            "last_checked_at",
            "updated_at",
        ]
    )
    return result


def resolve_student_recipients(student, priority="FATHER_FIRST", default_country_code="91"):
    """Return deduplicated list of (normalized_phone, recipient_name) tuples for a student."""
    father_phone = normalize_phone(student.father_mobile_number, default_country_code)
    mother_phone = normalize_phone(student.mother_mobile_number, default_country_code)
    emergency_phone = normalize_phone(student.emergency_contact_number, default_country_code)

    father_label = student.father_name.strip() or "Father"
    mother_label = student.mother_name.strip() or "Mother"

    guardian_entries = []
    for g in student.guardians.all().order_by("-is_primary", "pk"):
        gp = normalize_phone(g.phone, default_country_code)
        if gp:
            guardian_entries.append((gp, g.name.strip() or g.relation or "Guardian"))

    candidates = []
    if priority == WhatsAppInstituteSession.RecipientPriority.MOTHER_FIRST:
        if mother_phone:
            candidates.append((mother_phone, mother_label))
        elif father_phone:
            candidates.append((father_phone, father_label))
        elif guardian_entries:
            candidates.append(guardian_entries[0])
    elif priority == WhatsAppInstituteSession.RecipientPriority.BOTH_PARENTS:
        if father_phone:
            candidates.append((father_phone, father_label))
        if mother_phone:
            candidates.append((mother_phone, mother_label))
        if not candidates and guardian_entries:
            candidates.append(guardian_entries[0])
    elif priority == WhatsAppInstituteSession.RecipientPriority.GUARDIAN_FIRST:
        if guardian_entries:
            candidates.append(guardian_entries[0])
        elif father_phone:
            candidates.append((father_phone, father_label))
        elif mother_phone:
            candidates.append((mother_phone, mother_label))
    else:  # FATHER_FIRST
        if father_phone:
            candidates.append((father_phone, father_label))
        elif mother_phone:
            candidates.append((mother_phone, mother_label))
        elif guardian_entries:
            candidates.append(guardian_entries[0])

    if not candidates and emergency_phone:
        candidates.append((emergency_phone, "Parent / Guardian"))

    deduped = []
    seen = set()
    for phone, name in candidates:
        if phone and phone not in seen:
            seen.add(phone)
            deduped.append((phone, name))
    return deduped


def _student_class_division(student, academic_session=None):
    class_name = student.current_class or student.admission_class or "-"
    division_name = student.division or "-"
    enrollment = None
    if academic_session is not None:
        enrollment = (
            academic_session.enrollments.exclude(status="CANCELLED")
            .select_related("batch")
            .prefetch_related("courses")
            .first()
        )
    if enrollment:
        if enrollment.batch_id:
            division_name = enrollment.batch.name
        course_names = [c.name for c in enrollment.courses.all()]
        if course_names:
            class_name = ", ".join(course_names)
    return class_name, division_name


def _student_balance_due(student, academic_session=None):
    from accountant.models import FeeInvoice, Payment

    invoices = FeeInvoice.objects.filter(student=student)
    if academic_session is not None:
        invoices = invoices.filter(academic_session=academic_session)
    billed = invoices.aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
    paid = Payment.objects.filter(
        invoice__in=invoices,
        status=Payment.Status.ACTIVE,
    ).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
    due = billed - paid
    return max(due, Decimal("0.00"))


def build_student_template_context(student, *, academic_session=None, custom_message=""):
    student_name = student.user.get_full_name() or student.user.username
    if academic_session is None:
        academic_session = (
            student.academic_sessions.select_related("academic_year")
            .order_by("-academic_year__start_date", "-pk")
            .first()
        )
    class_name, division_name = _student_class_division(student, academic_session)
    parent_name = (
        student.father_name.strip()
        or student.mother_name.strip()
        or "Parent"
    )
    balance_due = _student_balance_due(student, academic_session)
    return {
        "school_name": student.institute.name,
        "student_name": student_name,
        "admission_number": (academic_session.admission_number if academic_session else student.admission_number) or "-",
        "class_name": class_name,
        "division_name": division_name,
        "academic_year": academic_session.academic_year.name if academic_session and academic_session.academic_year_id else "-",
        "parent_name": parent_name,
        "joined_on": (student.joined_on.strftime("%d %b %Y") if student.joined_on else timezone.localdate().strftime("%d %b %Y")),
        "balance_due": f"{balance_due:,.2f}",
        "date": timezone.localdate().strftime("%d %b %Y"),
        "custom_message": custom_message,
    }


def build_payment_template_context(payment):
    invoice = payment.invoice
    student = invoice.student
    academic_session = invoice.academic_session
    ctx = build_student_template_context(student, academic_session=academic_session)
    ctx.update(
        {
            "receipt_number": payment.receipt_number or f"PAY-{payment.pk}",
            "fee_title": invoice.title,
            "amount_paid": f"{payment.amount:,.2f}",
            "payment_method": payment.get_method_display(),
            "paid_on": payment.paid_on.strftime("%d %b %Y") if payment.paid_on else timezone.localdate().strftime("%d %b %Y"),
        }
    )
    return ctx


def send_log_entry(
    log_id,
    *,
    keep_pending_on_offline=False,
    max_offline_retries=3,
    retry_gap_seconds=None,
):
    """Send a single WhatsAppMessageLog entry via the institute's isolated session."""
    close_old_connections()
    try:
        log = (
            WhatsAppMessageLog.objects.select_related("institute", "institute__whatsapp_session")
            .filter(pk=log_id)
            .first()
        )
        if not log or log.status in {WhatsAppMessageLog.Status.SENT, WhatsAppMessageLog.Status.CANCELLED}:
            return log

        session = getattr(log.institute, "whatsapp_session", None)
        if not session:
            session = get_or_create_institute_session(log.institute)

        log.attempt_count = (log.attempt_count or 0) + 1
        if not session.is_enabled:
            log.status = WhatsAppMessageLog.Status.FAILED
            log.error_message = "WhatsApp Bridge is disabled for this institute."
            log.save(update_fields=["status", "error_message", "attempt_count", "updated_at"])
            return log

        result = BridgeClient.send_text(session.session_key, log.recipient_phone, log.rendered_body)
        if result.get("ok"):
            log.status = WhatsAppMessageLog.Status.SENT
            log.provider_message_id = str(result.get("messageId") or "")[:120]
            log.error_message = ""
            log.sent_at = timezone.now()
            if session.status != WhatsAppInstituteSession.Status.CONNECTED:
                session.status = WhatsAppInstituteSession.Status.CONNECTED
                session.save(update_fields=["status", "updated_at"])
        elif keep_pending_on_offline and result.get("offline") and log.attempt_count < max_offline_retries:
            log.status = WhatsAppMessageLog.Status.PENDING
            log.error_message = str(result.get("error") or "WhatsApp service temporarily unavailable.")
            delay = int(retry_gap_seconds or 180)
            log.scheduled_for = timezone.now() + datetime.timedelta(seconds=delay)
            log.save(
                update_fields=["status", "error_message", "attempt_count", "scheduled_for", "updated_at"]
            )
            return log
        else:
            log.status = WhatsAppMessageLog.Status.FAILED
            log.error_message = str(result.get("error") or "Message could not be delivered.")
        log.save(
            update_fields=[
                "status",
                "provider_message_id",
                "error_message",
                "attempt_count",
                "sent_at",
                "updated_at",
            ]
        )
        return log
    except Exception:
        logger.exception("Failed sending WhatsAppMessageLog #%s", log_id)
        return None
    finally:
        close_old_connections()


def _dispatch_send_async(log_id):
    if getattr(settings, "WHATSAPP_RUN_SYNC", False):
        return send_log_entry(log_id)
    thread = threading.Thread(
        target=send_log_entry,
        args=(log_id,),
        name=f"ucm-whatsapp-send-{log_id}",
        daemon=True,
    )
    thread.start()
    return None


def _queue_or_send_event(
    *,
    institute,
    student,
    payment=None,
    purpose,
    send_mode,
    context,
    dedupe_prefix,
):
    session = getattr(institute, "whatsapp_session", None)
    if not session or not session.is_enabled or send_mode == WhatsAppInstituteSession.SendMode.OFF:
        return []

    template = get_default_template(institute, purpose)
    if not template:
        return []

    recipients = resolve_student_recipients(
        student,
        priority=session.recipient_priority,
        default_country_code=session.default_country_code,
    )
    if not recipients:
        logger.info("WhatsApp skipped (%s): no valid phone for student #%s", purpose, student.pk)
        return []

    rendered = render_template_text(template.body, context)
    is_auto = send_mode == WhatsAppInstituteSession.SendMode.AUTO
    created_logs = []
    for phone, name in recipients:
        dedupe_key = f"{dedupe_prefix}:{phone}" if dedupe_prefix else None
        try:
            with transaction.atomic():
                log = WhatsAppMessageLog.objects.create(
                    institute=institute,
                    template=template,
                    student=student,
                    payment=payment,
                    purpose=purpose,
                    recipient_phone=phone,
                    recipient_name=name,
                    rendered_body=rendered,
                    trigger_mode=(
                        WhatsAppMessageLog.TriggerMode.AUTO if is_auto else WhatsAppMessageLog.TriggerMode.MANUAL
                    ),
                    status=WhatsAppMessageLog.Status.PENDING,
                    dedupe_key=dedupe_key,
                )
        except IntegrityError:
            # Already queued/sent via dedupe_key — skip duplicate send safely
            continue
        created_logs.append(log)
        if is_auto:
            _dispatch_send_async(log.pk)
    return created_logs


def handle_student_admission_whatsapp(student_id):
    """Safely queue/send Student Admission WhatsApp message after commit."""
    try:
        from student_parent.models import StudentProfile

        student = (
            StudentProfile.objects.select_related("user", "institute", "institute__whatsapp_session")
            .prefetch_related("guardians")
            .filter(pk=student_id)
            .first()
        )
        if not student:
            return []
        session = getattr(student.institute, "whatsapp_session", None)
        if not session or not session.is_enabled:
            return []
        context = build_student_template_context(student)
        return _queue_or_send_event(
            institute=student.institute,
            student=student,
            purpose=WhatsAppMessageTemplate.Purpose.STUDENT_ADMISSION,
            send_mode=session.send_mode_admission,
            context=context,
            dedupe_prefix=f"wa:adm:{student.pk}",
        )
    except Exception:
        logger.exception("WhatsApp admission hook failed for student #%s", student_id)
        return []


def handle_payment_received_whatsapp(payment_id):
    """Safely queue/send Fee Received WhatsApp message after commit."""
    try:
        from accountant.models import Payment

        payment = (
            Payment.objects.select_related(
                "invoice",
                "invoice__student",
                "invoice__student__user",
                "invoice__student__institute",
                "invoice__student__institute__whatsapp_session",
                "invoice__academic_session",
                "invoice__academic_session__academic_year",
            )
            .prefetch_related("invoice__student__guardians")
            .filter(pk=payment_id, status=Payment.Status.ACTIVE)
            .first()
        )
        if not payment:
            return []
        institute = payment.invoice.student.institute
        session = getattr(institute, "whatsapp_session", None)
        if not session or not session.is_enabled:
            return []
        context = build_payment_template_context(payment)
        return _queue_or_send_event(
            institute=institute,
            student=payment.invoice.student,
            payment=payment,
            purpose=WhatsAppMessageTemplate.Purpose.FEE_RECEIVED,
            send_mode=session.send_mode_fee_received,
            context=context,
            dedupe_prefix=f"wa:pay:{payment.pk}",
        )
    except Exception:
        logger.exception("WhatsApp payment hook failed for payment #%s", payment_id)
        return []


def get_active_birthday_templates(institute):
    """Return all active BIRTHDAY_WISH templates for rotation (default first)."""
    ensure_starter_templates(institute)
    return list(
        WhatsAppMessageTemplate.objects.filter(
            institute=institute,
            purpose=WhatsAppMessageTemplate.Purpose.BIRTHDAY_WISH,
            is_active=True,
        ).order_by("-is_default", "pk")
    )


def _birthday_students_for_date(institute, target_date):
    from student_parent.models import StudentProfile

    dob_filter = Q(date_of_birth__month=target_date.month, date_of_birth__day=target_date.day)
    if target_date.month == 2 and target_date.day == 28 and not calendar.isleap(target_date.year):
        dob_filter |= Q(date_of_birth__month=2, date_of_birth__day=29)
    return (
        StudentProfile.objects.filter(
            institute=institute,
            is_active=True,
            date_of_birth__isnull=False,
        )
        .filter(dob_filter)
        .select_related("user", "institute")
        .prefetch_related("guardians")
        .order_by("pk")
    )


BIRTHDAY_RANDOM_GAP_MIN_SECONDS = 120
BIRTHDAY_RANDOM_GAP_MAX_SECONDS = 180


def _safe_gap_bounds(_session=None):
    """Fixed server-managed random gap (2–3 minutes) between automatic birthday wishes."""
    return BIRTHDAY_RANDOM_GAP_MIN_SECONDS, BIRTHDAY_RANDOM_GAP_MAX_SECONDS


def queue_birthday_wishes_for_institute(
    session,
    *,
    target_date=None,
    now=None,
    force=False,
    dry_run=False,
):
    """Queue today's birthday wishes for one institute with staggered random anti-ban gaps."""
    now_utc = now or timezone.now()
    local_now = timezone.localtime(now_utc)
    effective_date = target_date or local_now.date()

    if not session.is_enabled or session.send_mode_birthday == WhatsAppInstituteSession.SendMode.OFF:
        return {"queued": 0, "skipped_cap": 0, "skipped_existing": 0, "skipped_window": False, "plan": []}

    if not force and target_date is None:
        if local_now.time() < session.birthday_send_time:
            return {"queued": 0, "skipped_cap": 0, "skipped_existing": 0, "skipped_window": True, "plan": []}
        if local_now.hour >= 18:
            return {"queued": 0, "skipped_cap": 0, "skipped_existing": 0, "skipped_window": True, "plan": []}

    institute = session.institute
    templates = get_active_birthday_templates(institute)
    if not templates:
        return {"queued": 0, "skipped_cap": 0, "skipped_existing": 0, "skipped_window": False, "plan": []}

    is_auto = session.send_mode_birthday == WhatsAppInstituteSession.SendMode.AUTO
    dedupe_day_prefix = f"wa:bday:{institute.pk}:{effective_date.isoformat()}:"
    already_count = WhatsAppMessageLog.objects.filter(
        institute=institute,
        dedupe_key__startswith=dedupe_day_prefix,
    ).count()
    daily_cap = max(1, min(500, int(session.birthday_daily_cap or 50)))
    remaining_cap = max(0, daily_cap - already_count)

    gap_min, gap_max = _safe_gap_bounds(session)
    local_start = timezone.make_aware(
        datetime.datetime.combine(effective_date, session.birthday_send_time),
        local_now.tzinfo,
    )
    cursor_dt = max(now_utc, local_start) if is_auto else None

    if is_auto:
        latest_sched = (
            WhatsAppMessageLog.objects.filter(
                institute=institute,
                purpose=WhatsAppMessageTemplate.Purpose.BIRTHDAY_WISH,
                trigger_mode=WhatsAppMessageLog.TriggerMode.AUTO,
                status=WhatsAppMessageLog.Status.PENDING,
                scheduled_for__isnull=False,
            ).aggregate(mx=Max("scheduled_for"))["mx"]
        )
        if latest_sched and latest_sched >= cursor_dt:
            cursor_dt = latest_sched + datetime.timedelta(seconds=random.randint(gap_min, gap_max))
        else:
            last_sent = (
                WhatsAppMessageLog.objects.filter(
                    institute=institute,
                    purpose=WhatsAppMessageTemplate.Purpose.BIRTHDAY_WISH,
                    trigger_mode=WhatsAppMessageLog.TriggerMode.AUTO,
                    status=WhatsAppMessageLog.Status.SENT,
                    sent_at__isnull=False,
                ).aggregate(mx=Max("sent_at"))["mx"]
            )
            if last_sent:
                min_next = last_sent + datetime.timedelta(seconds=random.randint(gap_min, gap_max))
                if min_next > cursor_dt:
                    cursor_dt = min_next

    existing_keys = set(
        WhatsAppMessageLog.objects.filter(
            institute=institute,
            dedupe_key__startswith=dedupe_day_prefix,
        ).values_list("dedupe_key", flat=True)
    )

    queued = 0
    skipped_cap = 0
    skipped_existing = 0
    plan = []

    for student in _birthday_students_for_date(institute, effective_date):
        recipients = resolve_student_recipients(
            student,
            priority=session.recipient_priority,
            default_country_code=session.default_country_code,
        )
        if not recipients:
            continue
        ctx = build_student_template_context(student)
        ctx["date"] = effective_date.strftime("%d %b %Y")
        for phone, name in recipients:
            dedupe_key = f"{dedupe_day_prefix}{student.pk}:{phone}"
            if dedupe_key in existing_keys:
                skipped_existing += 1
                continue
            if remaining_cap <= 0:
                skipped_cap += 1
                continue

            tpl = templates[(already_count + queued) % len(templates)]
            rendered = render_template_text(tpl.body, ctx)
            scheduled_at = cursor_dt if is_auto else None

            if dry_run:
                plan.append(
                    {
                        "institute_id": institute.pk,
                        "student_id": student.pk,
                        "student_name": ctx.get("student_name", ""),
                        "phone": phone,
                        "template_name": tpl.name,
                        "scheduled_for": scheduled_at,
                    }
                )
                queued += 1
                remaining_cap -= 1
                existing_keys.add(dedupe_key)
                if is_auto:
                    cursor_dt = cursor_dt + datetime.timedelta(seconds=random.randint(gap_min, gap_max))
                continue

            try:
                with transaction.atomic():
                    WhatsAppMessageLog.objects.create(
                        institute=institute,
                        template=tpl,
                        student=student,
                        purpose=WhatsAppMessageTemplate.Purpose.BIRTHDAY_WISH,
                        recipient_phone=phone,
                        recipient_name=name,
                        rendered_body=rendered,
                        trigger_mode=(
                            WhatsAppMessageLog.TriggerMode.AUTO
                            if is_auto
                            else WhatsAppMessageLog.TriggerMode.MANUAL
                        ),
                        status=WhatsAppMessageLog.Status.PENDING,
                        scheduled_for=scheduled_at,
                        dedupe_key=dedupe_key,
                    )
            except IntegrityError:
                skipped_existing += 1
                existing_keys.add(dedupe_key)
                continue

            plan.append(
                {
                    "institute_id": institute.pk,
                    "student_id": student.pk,
                    "student_name": ctx.get("student_name", ""),
                    "phone": phone,
                    "template_name": tpl.name,
                    "scheduled_for": scheduled_at,
                }
            )
            queued += 1
            remaining_cap -= 1
            existing_keys.add(dedupe_key)
            if is_auto:
                cursor_dt = cursor_dt + datetime.timedelta(seconds=random.randint(gap_min, gap_max))

    return {
        "queued": queued,
        "skipped_cap": skipped_cap,
        "skipped_existing": skipped_existing,
        "skipped_window": False,
        "plan": plan,
    }


def queue_due_birthday_wishes(*, target_date=None, now=None, institute_id=None, force=False, dry_run=False):
    """Queue daily birthday wishes across all eligible institutes independently."""
    sessions_qs = (
        WhatsAppInstituteSession.objects.select_related("institute")
        .filter(is_enabled=True)
        .exclude(send_mode_birthday=WhatsAppInstituteSession.SendMode.OFF)
        .order_by("institute_id")
    )
    if institute_id is not None:
        sessions_qs = sessions_qs.filter(institute_id=institute_id)

    summary = {
        "institutes_checked": 0,
        "queued": 0,
        "skipped_cap": 0,
        "skipped_existing": 0,
        "errors": 0,
        "plan": [],
    }
    for session in sessions_qs:
        summary["institutes_checked"] += 1
        try:
            res = queue_birthday_wishes_for_institute(
                session,
                target_date=target_date,
                now=now,
                force=force,
                dry_run=dry_run,
            )
            summary["queued"] += res["queued"]
            summary["skipped_cap"] += res["skipped_cap"]
            summary["skipped_existing"] += res["skipped_existing"]
            summary["plan"].extend(res["plan"])
        except Exception:
            summary["errors"] += 1
            logger.exception("Birthday wish queue failed for institute #%s", session.institute_id)
    return summary


def dispatch_scheduled_whatsapp_messages(*, now=None, institute_id=None, dry_run=False):
    """Send at most 1 due scheduled AUTO message per institute while enforcing min anti-ban gap."""
    now_utc = now or timezone.now()
    today_local = timezone.localtime(now_utc).date()

    pending_qs = (
        WhatsAppMessageLog.objects.select_related("institute", "institute__whatsapp_session")
        .filter(
            trigger_mode=WhatsAppMessageLog.TriggerMode.AUTO,
            status=WhatsAppMessageLog.Status.PENDING,
            scheduled_for__isnull=False,
        )
        .order_by("scheduled_for", "pk")
    )
    if institute_id is not None:
        pending_qs = pending_qs.filter(institute_id=institute_id)

    summary = {
        "checked": 0,
        "sent": 0,
        "retried_offline": 0,
        "failed": 0,
        "expired": 0,
        "throttled": 0,
        "would_send": [],
    }

    # First expire stale birthday wishes from previous days so outages never cause late-night floods
    stale_bday_qs = pending_qs.filter(purpose=WhatsAppMessageTemplate.Purpose.BIRTHDAY_WISH)
    for stale_log in stale_bday_qs:
        if timezone.localtime(stale_log.scheduled_for).date() < today_local:
            summary["expired"] += 1
            if not dry_run:
                WhatsAppMessageLog.objects.filter(
                    pk=stale_log.pk,
                    status=WhatsAppMessageLog.Status.PENDING,
                ).update(
                    status=WhatsAppMessageLog.Status.CANCELLED,
                    error_message="Expired after birthday date ended to prevent late messages.",
                    updated_at=timezone.now(),
                )

    due_qs = pending_qs.filter(scheduled_for__lte=now_utc)
    seen_institutes = set()
    for log in due_qs:
        if log.institute_id in seen_institutes:
            continue
        if (
            log.purpose == WhatsAppMessageTemplate.Purpose.BIRTHDAY_WISH
            and timezone.localtime(log.scheduled_for).date() < today_local
        ):
            continue

        seen_institutes.add(log.institute_id)
        summary["checked"] += 1
        session = getattr(log.institute, "whatsapp_session", None)
        if not session or not session.is_enabled:
            continue

        gap_min, gap_max = _safe_gap_bounds(session)
        if log.purpose == WhatsAppMessageTemplate.Purpose.BIRTHDAY_WISH:
            last_sent = (
                WhatsAppMessageLog.objects.filter(
                    institute_id=log.institute_id,
                    purpose=WhatsAppMessageTemplate.Purpose.BIRTHDAY_WISH,
                    trigger_mode=WhatsAppMessageLog.TriggerMode.AUTO,
                    status=WhatsAppMessageLog.Status.SENT,
                    sent_at__isnull=False,
                ).aggregate(mx=Max("sent_at"))["mx"]
            )
            if last_sent and (now_utc - last_sent).total_seconds() < gap_min:
                summary["throttled"] += 1
                continue

        if dry_run:
            summary["would_send"].append(
                {
                    "log_id": log.pk,
                    "institute_id": log.institute_id,
                    "phone": log.recipient_phone,
                    "scheduled_for": log.scheduled_for,
                }
            )
            continue

        # Short atomic lease prevents two concurrent workers from claiming the same scheduled message
        lease_until = now_utc + datetime.timedelta(seconds=120)
        claimed = WhatsAppMessageLog.objects.filter(
            pk=log.pk,
            status=WhatsAppMessageLog.Status.PENDING,
            scheduled_for__lte=now_utc,
        ).update(scheduled_for=lease_until, updated_at=now_utc)
        if not claimed:
            continue

        updated = send_log_entry(
            log.pk,
            keep_pending_on_offline=True,
            max_offline_retries=3,
            retry_gap_seconds=random.randint(gap_min, gap_max),
        )
        if updated and updated.status == WhatsAppMessageLog.Status.SENT:
            summary["sent"] += 1
            if log.purpose == WhatsAppMessageTemplate.Purpose.BIRTHDAY_WISH:
                # Re-space any overdue birthday wishes for this institute in FIFO order with fresh random gaps
                cursor = (updated.sent_at or timezone.now()) + datetime.timedelta(
                    seconds=random.randint(gap_min, gap_max)
                )
                overdue_logs = list(
                    WhatsAppMessageLog.objects.filter(
                        institute_id=log.institute_id,
                        purpose=WhatsAppMessageTemplate.Purpose.BIRTHDAY_WISH,
                        trigger_mode=WhatsAppMessageLog.TriggerMode.AUTO,
                        status=WhatsAppMessageLog.Status.PENDING,
                        scheduled_for__isnull=False,
                        scheduled_for__lte=now_utc,
                    ).order_by("scheduled_for", "pk")
                )
                for overdue in overdue_logs:
                    if overdue.scheduled_for < cursor:
                        overdue.scheduled_for = cursor
                        overdue.save(update_fields=["scheduled_for", "updated_at"])
                    cursor = overdue.scheduled_for + datetime.timedelta(
                        seconds=random.randint(gap_min, gap_max)
                    )
        elif updated and updated.status == WhatsAppMessageLog.Status.PENDING:
            summary["retried_offline"] += 1
        else:
            summary["failed"] += 1

    return summary
