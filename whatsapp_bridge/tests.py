import datetime
from datetime import date, timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accountant.models import FeeInvoice, Payment
from institute_admin.models import AcademicYear, Batch, Course
from student_parent.models import (
    GuardianProfile,
    StudentAcademicSession,
    StudentEnrollment,
    StudentProfile,
)
from super_admin.models import Institute, InstituteSubscription, UserAccessProfile, UserProfile

from .forms import WhatsAppSettingsForm
from .models import WhatsAppInstituteSession, WhatsAppMessageLog, WhatsAppMessageTemplate
from .services import (
    dispatch_scheduled_whatsapp_messages,
    get_or_create_institute_session,
    handle_payment_received_whatsapp,
    handle_student_admission_whatsapp,
    normalize_phone,
    queue_due_birthday_wishes,
    render_template_text,
)


class WhatsAppBridgeTests(TestCase):
    def setUp(self):
        today = date.today()
        self.inst_a = Institute.objects.create(name="Alpha Academy", code="ALP", status=Institute.Status.ACTIVE)
        self.inst_b = Institute.objects.create(name="Beta Academy", code="BET", status=Institute.Status.ACTIVE)
        for inst in (self.inst_a, self.inst_b):
            InstituteSubscription.objects.update_or_create(
                institute=inst,
                defaults={
                    "plan": InstituteSubscription.Plan.PREMIUM,
                    "starts_on": today - timedelta(days=5),
                    "ends_on": today + timedelta(days=360),
                },
            )
        self.year_a = AcademicYear.objects.create(
            institute=self.inst_a,
            name="2026-27",
            start_date=today - timedelta(days=30),
            end_date=today + timedelta(days=300),
            is_active=True,
        )
        self.course_a = Course.objects.create(
            institute=self.inst_a,
            academic_year=self.year_a,
            name="Class 5",
            fee_amount=Decimal("10000.00"),
            is_active=True,
        )
        self.batch_a = Batch.objects.create(
            institute=self.inst_a,
            academic_year=self.year_a,
            name="Div A",
            is_active=True,
        )
        self.batch_a.courses.add(self.course_a)

        self.admin_a = User.objects.create_user(username="wa_admin_a", password="Password123!")
        UserProfile.objects.create(user=self.admin_a, institute=self.inst_a, role=UserProfile.Role.INSTITUTE_ADMIN)
        UserAccessProfile.objects.create(user=self.admin_a, is_master_admin=True)

        self.admin_b = User.objects.create_user(username="wa_admin_b", password="Password123!")
        UserProfile.objects.create(user=self.admin_b, institute=self.inst_b, role=UserProfile.Role.INSTITUTE_ADMIN)
        UserAccessProfile.objects.create(user=self.admin_b, is_master_admin=True)

        self.viewer_a = User.objects.create_user(username="wa_viewer_a", password="Password123!")
        UserProfile.objects.create(user=self.viewer_a, institute=self.inst_a, role=UserProfile.Role.INSTITUTE_ADMIN)
        UserAccessProfile.objects.create(
            user=self.viewer_a,
            is_master_admin=False,
            override_role_features=True,
            granted_features=["operations.whatsapp_view"],
        )

        self.stud_user = User.objects.create_user(
            username="wa_stud_1",
            password="Password123!",
            first_name="Aarav",
            last_name="Sharma",
        )
        UserProfile.objects.create(user=self.stud_user, institute=self.inst_a, role=UserProfile.Role.STUDENT_PARENT)
        self.student = StudentProfile.objects.create(
            user=self.stud_user,
            institute=self.inst_a,
            academic_year=self.year_a,
            admission_number="ADM-WA-1",
            father_name="Rajesh Sharma",
            father_mobile_number="9876543210",
            mother_name="Meena Sharma",
            mother_mobile_number="9123456789",
            current_class="Class 5",
            division="Div A",
            joined_on=today,
            is_active=True,
        )
        GuardianProfile.objects.create(
            student=self.student,
            name="Rajesh Sharma",
            relation="Father",
            phone="9876543210",
            is_primary=True,
        )
        self.stud_session = StudentAcademicSession.objects.create(
            student=self.student,
            institute=self.inst_a,
            academic_year=self.year_a,
            admission_number="ADM-WA-1",
            status=StudentAcademicSession.Status.ACTIVE,
        )
        self.enrollment = StudentEnrollment.objects.create(
            student=self.student,
            academic_session=self.stud_session,
            batch=self.batch_a,
            status=StudentEnrollment.Status.ACTIVE,
        )
        self.enrollment.courses.add(self.course_a)
        self.invoice = FeeInvoice.objects.create(
            institute=self.inst_a,
            student=self.student,
            academic_session=self.stud_session,
            enrollment=self.enrollment,
            batch=self.batch_a,
            title="Tuition Fee Term 1",
            amount=Decimal("10000.00"),
            due_date=today,
        )
        self.payment = Payment.objects.create(
            invoice=self.invoice,
            amount=Decimal("4000.00"),
            paid_on=today,
            method=Payment.Method.UPI,
            receipt_number="RCP-WA-001",
            received_by=self.admin_a,
        )

    def test_phone_normalization_and_safe_template_render(self):
        self.assertEqual(normalize_phone("9876543210", "91"), "919876543210")
        self.assertEqual(normalize_phone("+91 98765-43210", "91"), "919876543210")
        self.assertEqual(normalize_phone("09876543210", "91"), "919876543210")
        self.assertEqual(normalize_phone("12345", "91"), "")
        rendered = render_template_text(
            "Hello {{student_name}} from {{school_name}} {{missing}} {% if 1 %}x{% endif %}",
            {"student_name": "Aarav", "school_name": "Alpha Academy"},
        )
        self.assertEqual(rendered, "Hello Aarav from Alpha Academy  {% if 1 %}x{% endif %}")

    def test_per_institute_session_isolation_and_template_defaults(self):
        sess_a = get_or_create_institute_session(self.inst_a)
        sess_b = get_or_create_institute_session(self.inst_b)
        self.assertNotEqual(sess_a.session_key, sess_b.session_key)

        tpl_b = WhatsAppMessageTemplate.objects.create(
            institute=self.inst_b,
            name="Beta Custom Admission",
            purpose=WhatsAppMessageTemplate.Purpose.STUDENT_ADMISSION,
            body="Welcome Beta {{student_name}}",
            is_default=True,
        )
        self.assertTrue(
            WhatsAppMessageTemplate.objects.filter(
                institute=self.inst_a,
                purpose=WhatsAppMessageTemplate.Purpose.STUDENT_ADMISSION,
                is_default=True,
            ).exists()
        )

        # Admin A cannot edit/delete Admin B's template
        self.client.force_login(self.admin_a)
        self.assertEqual(
            self.client.get(reverse("whatsapp_bridge:template_update", args=[tpl_b.pk])).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(reverse("whatsapp_bridge:template_delete", args=[tpl_b.pk])).status_code,
            404,
        )

    @patch("whatsapp_bridge.services.BridgeClient.send_text")
    def test_admission_and_fee_auto_manual_off_and_dedupe(self, mock_send):
        mock_send.return_value = {"ok": True, "messageId": "MSG-123"}
        sess = get_or_create_institute_session(self.inst_a)

        # Disabled -> zero logs
        self.assertEqual(handle_student_admission_whatsapp(self.student.pk), [])
        self.assertEqual(WhatsAppMessageLog.objects.count(), 0)

        # Enabled + MANUAL -> queues PENDING without calling bridge
        sess.is_enabled = True
        sess.send_mode_admission = WhatsAppInstituteSession.SendMode.MANUAL
        sess.send_mode_fee_received = WhatsAppInstituteSession.SendMode.AUTO
        sess.save()

        adm_logs = handle_student_admission_whatsapp(self.student.pk)
        self.assertEqual(len(adm_logs), 1)
        self.assertEqual(adm_logs[0].status, WhatsAppMessageLog.Status.PENDING)
        self.assertEqual(adm_logs[0].trigger_mode, WhatsAppMessageLog.TriggerMode.MANUAL)
        mock_send.assert_not_called()

        # Dedupe prevents duplicate queue on retry
        self.assertEqual(handle_student_admission_whatsapp(self.student.pk), [])
        self.assertEqual(WhatsAppMessageLog.objects.count(), 1)

        # Fee AUTO -> sends immediately via bridge & records SENT
        pay_logs = handle_payment_received_whatsapp(self.payment.pk)
        self.assertEqual(len(pay_logs), 1)
        pay_logs[0].refresh_from_db()
        self.assertEqual(pay_logs[0].status, WhatsAppMessageLog.Status.SENT)
        self.assertEqual(pay_logs[0].provider_message_id, "MSG-123")
        self.assertIn("4,000.00", pay_logs[0].rendered_body)
        self.assertIn("6,000.00", pay_logs[0].rendered_body)
        self.assertIn("RCP-WA-001", pay_logs[0].rendered_body)
        mock_send.assert_called_once()
        # Verify strictly uses Alpha Academy's isolated session_key
        self.assertEqual(mock_send.call_args[0][0], sess.session_key)

    @patch("whatsapp_bridge.services.BridgeClient.send_text")
    def test_bridge_offline_records_failed_without_crashing(self, mock_send):
        mock_send.return_value = {"ok": False, "offline": True, "error": "Connection refused"}
        sess = get_or_create_institute_session(self.inst_a)
        sess.is_enabled = True
        sess.send_mode_admission = WhatsAppInstituteSession.SendMode.AUTO
        sess.save()

        logs = handle_student_admission_whatsapp(self.student.pk)
        self.assertEqual(len(logs), 1)
        logs[0].refresh_from_db()
        self.assertEqual(logs[0].status, WhatsAppMessageLog.Status.FAILED)
        self.assertIn("Connection refused", logs[0].error_message)

    @patch("whatsapp_bridge.services.BridgeClient.health", return_value={"ok": False, "error": "Offline"})
    def test_rbac_guards_on_whatsapp_views(self, _mock_health):
        self.client.force_login(self.viewer_a)
        # Viewer can access dashboard, templates list, and logs list
        self.assertEqual(self.client.get(reverse("whatsapp_bridge:dashboard")).status_code, 200)
        self.assertEqual(self.client.get(reverse("whatsapp_bridge:template_list")).status_code, 200)
        self.assertEqual(self.client.get(reverse("whatsapp_bridge:message_logs")).status_code, 200)
        # Viewer cannot modify settings, connect/disconnect, create templates, or send messages
        self.assertEqual(self.client.post(reverse("whatsapp_bridge:dashboard"), {"is_enabled": "on"}).status_code, 403)
        self.assertEqual(self.client.post(reverse("whatsapp_bridge:session_connect")).status_code, 403)
        self.assertEqual(self.client.get(reverse("whatsapp_bridge:template_create")).status_code, 403)
        self.assertEqual(
            self.client.post(reverse("whatsapp_bridge:send_student_quick", args=[self.student.pk])).status_code,
            403,
        )

        # Master admin can access everything including student dashboard & receipt pages
        self.client.force_login(self.admin_a)
        self.assertEqual(self.client.get(reverse("whatsapp_bridge:template_create")).status_code, 200)
        self.assertEqual(self.client.get(reverse("institute_admin:student_dashboard", args=[self.student.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse("institute_admin:payment_receipt", args=[self.payment.pk])).status_code, 200)

    def _make_bday_student(self, idx, *, institute=None, dob, phone, is_active=True):
        inst = institute or self.inst_a
        user = User.objects.create_user(
            username=f"bday_u_{inst.pk}_{idx}",
            password="Password123!",
            first_name=f"Student{idx}",
            last_name="Test",
        )
        UserProfile.objects.create(user=user, institute=inst, role=UserProfile.Role.STUDENT_PARENT)
        return StudentProfile.objects.create(
            user=user,
            institute=inst,
            academic_year=self.year_a if inst == self.inst_a else None,
            admission_number=f"BD-{inst.pk}-{idx}",
            father_name=f"Parent {idx}",
            father_mobile_number=phone,
            date_of_birth=dob,
            current_class="Class 5",
            division="Div A",
            joined_on=date.today(),
            is_active=is_active,
        )

    def test_birthday_queue_defaults_window_rotation_cap_leap_and_dedupe(self):
        sess = get_or_create_institute_session(self.inst_a)
        self.assertEqual(sess.send_mode_birthday, WhatsAppInstituteSession.SendMode.OFF)
        self.assertEqual(sess.birthday_send_time, datetime.time(5, 0))
        self.assertEqual(sess.birthday_gap_min_seconds, 120)
        self.assertEqual(sess.birthday_gap_max_seconds, 180)
        self.assertEqual(sess.birthday_daily_cap, 50)

        tz = timezone.get_current_timezone()
        target = date(2026, 2, 28)
        morning_early = timezone.make_aware(datetime.datetime(2026, 2, 28, 4, 55), tz)
        morning_ok = timezone.make_aware(datetime.datetime(2026, 2, 28, 5, 0), tz)
        evening_late = timezone.make_aware(datetime.datetime(2026, 2, 28, 19, 0), tz)

        # Create 5 matching students (including leap-day Feb 29), 1 inactive, 1 wrong date
        for i in range(1, 5):
            self._make_bday_student(i, dob=date(2015, 2, 28), phone=f"980000000{i}")
        self._make_bday_student(5, dob=date(2016, 2, 29), phone="9800000005")
        self._make_bday_student(6, dob=date(2015, 2, 28), phone="9800000006", is_active=False)
        self._make_bday_student(7, dob=date(2015, 3, 1), phone="9800000007")

        # Second active birthday template for rotation
        WhatsAppMessageTemplate.objects.create(
            institute=self.inst_a,
            name="Birthday Wish Alt",
            purpose=WhatsAppMessageTemplate.Purpose.BIRTHDAY_WISH,
            body="Warm Birthday Wishes {{student_name}}!",
            is_active=True,
            is_default=False,
        )

        # Default OFF queues nothing
        res_off = queue_due_birthday_wishes(now=morning_ok)
        self.assertEqual(res_off["queued"], 0)

        sess.is_enabled = True
        sess.send_mode_birthday = WhatsAppInstituteSession.SendMode.AUTO
        sess.birthday_daily_cap = 4
        sess.save()

        # Before 05:00 and after 18:00 -> skipped
        self.assertEqual(queue_due_birthday_wishes(now=morning_early)["queued"], 0)
        self.assertEqual(queue_due_birthday_wishes(now=evening_late)["queued"], 0)

        # At 05:00 -> queues 4 (cap=4 of 5 matching), skips 1 for cap, rotates templates, random 120-180s gap
        res = queue_due_birthday_wishes(now=morning_ok)
        self.assertEqual(res["queued"], 4)
        self.assertEqual(res["skipped_cap"], 1)

        logs = list(
            WhatsAppMessageLog.objects.filter(
                institute=self.inst_a,
                purpose=WhatsAppMessageTemplate.Purpose.BIRTHDAY_WISH,
            ).order_by("scheduled_for", "pk")
        )
        self.assertEqual(len(logs), 4)
        self.assertEqual(logs[0].scheduled_for, morning_ok)
        for prev, curr in zip(logs, logs[1:]):
            gap = (curr.scheduled_for - prev.scheduled_for).total_seconds()
            self.assertGreaterEqual(gap, 120)
            self.assertLessEqual(gap, 180)
        self.assertEqual(len({log.template_id for log in logs}), 2)

        # Re-running at 05:05 does not duplicate already queued wishes
        morning_later = timezone.make_aware(datetime.datetime(2026, 2, 28, 5, 5), tz)
        res_dup = queue_due_birthday_wishes(now=morning_later)
        self.assertEqual(res_dup["queued"], 0)
        self.assertEqual(res_dup["skipped_existing"], 4)
        self.assertEqual(res_dup["skipped_cap"], 1)

        # Increasing cap queues the leap-day 5th student staggered AFTER log[3]
        sess.birthday_daily_cap = 10
        sess.save()
        res_more = queue_due_birthday_wishes(now=morning_later)
        self.assertEqual(res_more["queued"], 1)
        fifth = WhatsAppMessageLog.objects.get(recipient_phone="919800000005")
        extra_gap = (fifth.scheduled_for - logs[-1].scheduled_for).total_seconds()
        self.assertGreaterEqual(extra_gap, 120)
        self.assertLessEqual(extra_gap, 180)

        # Dry-run management command exits cleanly without creating rows
        out = StringIO()
        call_command("queue_birthday_wishes", "--date", target.isoformat(), "--dry-run", stdout=out)
        self.assertIn("[DRY RUN]", out.getvalue())

    @patch("whatsapp_bridge.services.BridgeClient.send_text")
    def test_dispatcher_per_institute_gap_expiry_and_offline_retry(self, mock_send):
        sess_a = get_or_create_institute_session(self.inst_a)
        sess_b = get_or_create_institute_session(self.inst_b)
        for sess in (sess_a, sess_b):
            sess.is_enabled = True
            sess.send_mode_birthday = WhatsAppInstituteSession.SendMode.AUTO
            sess.birthday_gap_min_seconds = 120
            sess.birthday_gap_max_seconds = 180
            sess.save()

        tz = timezone.get_current_timezone()
        now_dt = timezone.make_aware(datetime.datetime(2026, 6, 10, 5, 15), tz)
        yesterday_dt = timezone.make_aware(datetime.datetime(2026, 6, 9, 5, 5), tz)

        stale = WhatsAppMessageLog.objects.create(
            institute=self.inst_a,
            purpose=WhatsAppMessageTemplate.Purpose.BIRTHDAY_WISH,
            recipient_phone="919700000000",
            rendered_body="Late wish",
            trigger_mode=WhatsAppMessageLog.TriggerMode.AUTO,
            status=WhatsAppMessageLog.Status.PENDING,
            scheduled_for=yesterday_dt,
        )
        a1 = WhatsAppMessageLog.objects.create(
            institute=self.inst_a,
            purpose=WhatsAppMessageTemplate.Purpose.BIRTHDAY_WISH,
            recipient_phone="919700000001",
            rendered_body="Wish A1",
            trigger_mode=WhatsAppMessageLog.TriggerMode.AUTO,
            status=WhatsAppMessageLog.Status.PENDING,
            scheduled_for=now_dt - timedelta(minutes=10),
        )
        a2 = WhatsAppMessageLog.objects.create(
            institute=self.inst_a,
            purpose=WhatsAppMessageTemplate.Purpose.BIRTHDAY_WISH,
            recipient_phone="919700000002",
            rendered_body="Wish A2",
            trigger_mode=WhatsAppMessageLog.TriggerMode.AUTO,
            status=WhatsAppMessageLog.Status.PENDING,
            scheduled_for=now_dt - timedelta(minutes=7),
        )
        a3 = WhatsAppMessageLog.objects.create(
            institute=self.inst_a,
            purpose=WhatsAppMessageTemplate.Purpose.BIRTHDAY_WISH,
            recipient_phone="919700000003",
            rendered_body="Wish A3",
            trigger_mode=WhatsAppMessageLog.TriggerMode.AUTO,
            status=WhatsAppMessageLog.Status.PENDING,
            scheduled_for=now_dt - timedelta(minutes=4),
        )
        b1 = WhatsAppMessageLog.objects.create(
            institute=self.inst_b,
            purpose=WhatsAppMessageTemplate.Purpose.BIRTHDAY_WISH,
            recipient_phone="919700000011",
            rendered_body="Wish B1",
            trigger_mode=WhatsAppMessageLog.TriggerMode.AUTO,
            status=WhatsAppMessageLog.Status.PENDING,
            scheduled_for=now_dt - timedelta(minutes=5),
        )

        # First run: expires stale, sends 1 for inst A (a1) + 1 for inst B (b1), re-spaces a2 & a3
        mock_send.return_value = {"ok": True, "messageId": "BDAY-OK"}
        res1 = dispatch_scheduled_whatsapp_messages(now=now_dt)
        self.assertEqual(res1["expired"], 1)
        self.assertEqual(res1["sent"], 2)
        stale.refresh_from_db()
        a1.refresh_from_db()
        a2.refresh_from_db()
        a3.refresh_from_db()
        b1.refresh_from_db()
        self.assertEqual(stale.status, WhatsAppMessageLog.Status.CANCELLED)
        self.assertEqual(a1.status, WhatsAppMessageLog.Status.SENT)
        self.assertEqual(b1.status, WhatsAppMessageLog.Status.SENT)
        self.assertEqual(a2.status, WhatsAppMessageLog.Status.PENDING)
        self.assertGreaterEqual((a2.scheduled_for - a1.sent_at).total_seconds(), 120)
        self.assertGreaterEqual((a3.scheduled_for - a2.scheduled_for).total_seconds(), 120)

        # Even if a2 is forced due 30s later, runtime min-gap check throttles it
        a2.scheduled_for = now_dt
        a2.save(update_fields=["scheduled_for"])
        res2 = dispatch_scheduled_whatsapp_messages(now=now_dt + timedelta(seconds=30))
        self.assertEqual(res2["throttled"], 1)
        self.assertEqual(res2["sent"], 0)

        # Offline bridge keeps PENDING and schedules retry until max retries (3)
        mock_send.return_value = {"ok": False, "offline": True, "error": "Bridge down"}
        later = a1.sent_at + timedelta(seconds=200)
        a2.scheduled_for = later - timedelta(seconds=10)
        a2.save(update_fields=["scheduled_for"])
        res3 = dispatch_scheduled_whatsapp_messages(now=later, institute_id=self.inst_a.pk)
        self.assertEqual(res3["retried_offline"], 1)
        a2.refresh_from_db()
        self.assertEqual(a2.status, WhatsAppMessageLog.Status.PENDING)
        self.assertEqual(a2.attempt_count, 1)
        self.assertGreater(a2.scheduled_for, timezone.now() - timedelta(seconds=1))

        # 3rd offline attempt flips to FAILED cleanly
        a2.attempt_count = 2
        a2.scheduled_for = later
        a2.save(update_fields=["attempt_count", "scheduled_for"])
        res4 = dispatch_scheduled_whatsapp_messages(now=later, institute_id=self.inst_a.pk)
        self.assertEqual(res4["failed"], 1)
        a2.refresh_from_db()
        self.assertEqual(a2.status, WhatsAppMessageLog.Status.FAILED)

        # Dispatcher dry-run works cleanly
        out = StringIO()
        call_command("dispatch_scheduled_whatsapp", "--dry-run", stdout=out)
        self.assertIn("[DRY RUN]", out.getvalue())

    def test_settings_form_validates_birthday_gaps_and_ui_renders(self):
        sess = get_or_create_institute_session(self.inst_a)
        self.assertNotIn("birthday_gap_min_seconds", WhatsAppSettingsForm.base_fields)
        self.assertNotIn("birthday_gap_max_seconds", WhatsAppSettingsForm.base_fields)

        bad_form = WhatsAppSettingsForm(
            data={
                "is_enabled": "on",
                "send_mode_admission": "MANUAL",
                "send_mode_fee_received": "MANUAL",
                "send_mode_birthday": "AUTO",
                "birthday_send_time": "05:00",
                "birthday_daily_cap": "999",
                "recipient_priority": "FATHER_FIRST",
                "default_country_code": "91",
            },
            instance=sess,
        )
        self.assertFalse(bad_form.is_valid())
        self.assertIn("birthday_daily_cap", bad_form.errors)

        # Tampered gap POST fields are ignored and stay fixed at 120–180s
        good_form = WhatsAppSettingsForm(
            data={
                "is_enabled": "on",
                "send_mode_admission": "AUTO",
                "send_mode_fee_received": "AUTO",
                "send_mode_birthday": "AUTO",
                "birthday_send_time": "05:30",
                "birthday_gap_min_seconds": "5",
                "birthday_gap_max_seconds": "10",
                "birthday_daily_cap": "25",
                "recipient_priority": "FATHER_FIRST",
                "default_country_code": "91",
            },
            instance=sess,
        )
        self.assertTrue(good_form.is_valid(), good_form.errors)
        good_form.save()
        sess.refresh_from_db()
        self.assertEqual(sess.send_mode_birthday, WhatsAppInstituteSession.SendMode.AUTO)
        self.assertEqual(sess.birthday_send_time, datetime.time(5, 30))
        self.assertEqual(sess.birthday_gap_min_seconds, 120)
        self.assertEqual(sess.birthday_gap_max_seconds, 180)
        self.assertEqual(sess.birthday_daily_cap, 25)

        self.client.force_login(self.admin_a)
        dash = self.client.get(reverse("whatsapp_bridge:dashboard"))
        self.assertEqual(dash.status_code, 200)
        self.assertContains(dash, "Daily Birthday Wishes")
        self.assertContains(dash, "05:30")
        self.assertNotContains(dash, "Min Gap")
        self.assertNotContains(dash, "Max Gap")

        WhatsAppMessageLog.objects.create(
            institute=self.inst_a,
            purpose=WhatsAppMessageTemplate.Purpose.BIRTHDAY_WISH,
            recipient_phone="919800009999",
            rendered_body="Happy Birthday!",
            trigger_mode=WhatsAppMessageLog.TriggerMode.AUTO,
            status=WhatsAppMessageLog.Status.PENDING,
            scheduled_for=timezone.now() + timedelta(minutes=10),
        )
        logs_resp = self.client.get(reverse("whatsapp_bridge:message_logs"))
        self.assertEqual(logs_resp.status_code, 200)
        self.assertContains(logs_resp, "Scheduled:")
