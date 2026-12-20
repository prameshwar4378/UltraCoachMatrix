import re
from datetime import date
from decimal import Decimal
from io import BytesIO

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from accountant.models import FeeInvoice, Payment
from institute_admin.models import AcademicYear, Batch, Course
from permissions.registry import LEGACY_TEACHER_FEATURES
from permissions.resolvers import user_has_institute_panel_access
from permissions.service import save_user_access_profile
from student_parent.health_service import build_student_health_summary
from student_parent.models import (
    StudentAcademicSession,
    StudentEnrollment,
    StudentHealthRecord,
    StudentHealthSheet,
    StudentProfile,
)
from super_admin.models import DynamicRole, Institute, UserAccessProfile, UserProfile


class StudentHealthRecordFeatureTests(TestCase):
    def setUp(self):
        self.today = date(2026, 12, 20)
        self.institute = Institute.objects.create(name="Growth Academy", code="growth-ac")
        self.year = AcademicYear.objects.create(
            institute=self.institute,
            name="2026-27",
            start_date=date(2026, 4, 1),
            end_date=date(2027, 3, 31),
            is_active=True,
        )
        self.prev_year = AcademicYear.objects.create(
            institute=self.institute,
            name="2025-26",
            start_date=date(2025, 4, 1),
            end_date=date(2026, 3, 31),
            is_active=False,
        )
        self.course_5 = Course.objects.create(
            institute=self.institute,
            academic_year=self.year,
            name="Class 5",
            fee_amount=Decimal("10000.00"),
        )
        self.course_6 = Course.objects.create(
            institute=self.institute,
            academic_year=self.year,
            name="Class 6",
            fee_amount=Decimal("12000.00"),
        )
        self.batch_5a = Batch.objects.create(
            institute=self.institute,
            academic_year=self.year,
            name="5A",
        )
        self.batch_5a.courses.add(self.course_5)
        self.batch_6a = Batch.objects.create(
            institute=self.institute,
            academic_year=self.year,
            name="6A",
        )
        self.batch_6a.courses.add(self.course_6)

        self.admin_user = User.objects.create_user(
            username="hw-admin",
            password="pass",
            first_name="Meera",
            last_name="Patil",
        )
        UserProfile.objects.create(
            user=self.admin_user,
            institute=self.institute,
            role=UserProfile.Role.INSTITUTE_ADMIN,
        )
        UserAccessProfile.objects.create(user=self.admin_user, is_master_admin=True)

        # Teacher sharing same full name as admin to verify teacher dropdown has no duplicates
        self.teacher_user = User.objects.create_user(
            username="hw-teacher",
            password="pass",
            first_name="Meera",
            last_name="Patil",
        )
        UserProfile.objects.create(
            user=self.teacher_user,
            institute=self.institute,
            role=UserProfile.Role.TEACHER,
        )
        self.batch_5a.teachers.add(self.teacher_user)

        self.teacher_two = User.objects.create_user(
            username="hw-teacher-2",
            password="pass",
            first_name="Rohan",
            last_name="Kulkarni",
        )
        UserProfile.objects.create(
            user=self.teacher_two,
            institute=self.institute,
            role=UserProfile.Role.TEACHER,
        )
        self.batch_6a.teachers.add(self.teacher_two)

        self.view_only_user = User.objects.create_user(username="hw-viewer", password="pass")
        UserProfile.objects.create(
            user=self.view_only_user,
            institute=self.institute,
            role=UserProfile.Role.INSTITUTE_ADMIN,
        )
        view_role = DynamicRole.objects.create(
            institute=self.institute,
            name="Student Viewer",
            features=["students.view"],
        )
        UserAccessProfile.objects.create(user=self.view_only_user, is_master_admin=False, custom_role=view_role)

        self.other_institute = Institute.objects.create(name="Other School", code="other-sch")
        self.other_year = AcademicYear.objects.create(
            institute=self.other_institute,
            name="2026-27",
            start_date=date(2026, 4, 1),
            end_date=date(2027, 3, 31),
            is_active=True,
        )
        self.other_course = Course.objects.create(
            institute=self.other_institute,
            academic_year=self.other_year,
            name="Class 5",
        )
        self.other_batch = Batch.objects.create(
            institute=self.other_institute,
            academic_year=self.other_year,
            name="O5A",
        )
        self.other_batch.courses.add(self.other_course)

        self.student_1, self.session_1, self.enr_1 = self._make_student(
            "hw_s1", "Aarav", "Sharma", "ADM001", "1", self.course_5, self.batch_5a
        )
        self.student_2, self.session_2, self.enr_2 = self._make_student(
            "hw_s2", "Diya", "Verma", "ADM002", "2", self.course_6, self.batch_6a
        )
        self.other_student, self.other_session, _ = self._make_student(
            "hw_o1",
            "Rohan",
            "Other",
            "OTH001",
            "1",
            self.other_course,
            self.other_batch,
            institute=self.other_institute,
            year=self.other_year,
        )

    def _make_student(
        self,
        username,
        first_name,
        last_name,
        adm_no,
        roll_no,
        course,
        batch,
        *,
        institute=None,
        year=None,
    ):
        inst = institute or self.institute
        yr = year or self.year
        user = User.objects.create_user(
            username=username,
            password="pass",
            first_name=first_name,
            last_name=last_name,
        )
        UserProfile.objects.create(user=user, institute=inst, role=UserProfile.Role.STUDENT_PARENT)
        student = StudentProfile.objects.create(
            institute=inst,
            academic_year=yr,
            user=user,
            admission_number=adm_no,
            roll_number=roll_no,
            is_active=True,
        )
        session = StudentAcademicSession.objects.create(
            institute=inst,
            student=student,
            academic_year=yr,
            admission_number=adm_no,
            status=StudentAcademicSession.Status.ACTIVE,
        )
        enr = StudentEnrollment.objects.create(
            student=student,
            academic_session=session,
            batch=batch,
            status=StudentEnrollment.Status.ACTIVE,
        )
        enr.courses.add(course)
        return student, session, enr

    def test_sheet_and_record_constraints_validation_and_bmi(self):
        sheet1 = StudentHealthSheet.objects.create(
            institute=self.institute,
            academic_year=self.year,
            course=self.course_5,
            batch=self.batch_5a,
            term=StudentHealthSheet.Term.FIRST_TERM,
            record_date=date(2026, 7, 15),
            teacher=self.teacher_user,
            created_by=self.admin_user,
        )
        # Duplicate (course, batch, term) rejected
        with self.assertRaises((ValidationError, IntegrityError)):
            StudentHealthSheet.objects.create(
                institute=self.institute,
                academic_year=self.year,
                course=self.course_5,
                batch=self.batch_5a,
                term=StudentHealthSheet.Term.FIRST_TERM,
                record_date=date(2026, 7, 16),
                teacher=self.teacher_user,
            )

        t1 = StudentHealthRecord.objects.create(
            sheet=sheet1,
            institute=self.institute,
            academic_year=self.year,
            academic_session=self.session_1,
            student=self.student_1,
            term=StudentHealthRecord.Term.FIRST_TERM,
            height_cm=Decimal("140.00"),
            weight_kg=Decimal("35.00"),
            measured_date=sheet1.record_date,
            recorded_by=self.teacher_user,
        )
        self.assertEqual(t1.bmi, Decimal("17.9"))

        t2 = StudentHealthRecord.objects.create(
            institute=self.institute,
            academic_year=self.year,
            academic_session=self.session_1,
            student=self.student_1,
            term=StudentHealthRecord.Term.SECOND_TERM,
            height_cm=Decimal("144.50"),
            weight_kg=Decimal("37.50"),
            measured_date=date(2026, 12, 10),
        )
        summary = build_student_health_summary(self.session_1)
        self.assertEqual(summary["status"], "BOTH")
        self.assertEqual(summary["height_delta_display"], "+4.5 cm")
        self.assertEqual(summary["weight_delta_display"], "+2.5 kg")
        self.assertEqual(summary["latest_bmi"], t2.bmi)

        with self.assertRaises(ValidationError):
            StudentHealthRecord.objects.create(
                institute=self.institute,
                academic_year=self.year,
                academic_session=self.session_2,
                student=self.student_2,
                term=StudentHealthRecord.Term.FIRST_TERM,
                height_cm=Decimal("5.00"),
            )

    def test_existing_student_and_payment_totals_unchanged_without_health_records(self):
        invoice = FeeInvoice.objects.create(
            institute=self.institute,
            student=self.student_1,
            academic_session=self.session_1,
            enrollment=self.enr_1,
            batch=self.batch_5a,
            course=self.course_5,
            title="Tuition Fee",
            amount=Decimal("10000.00"),
            due_date=self.today,
            status=FeeInvoice.Status.UNPAID,
        )
        Payment.objects.create(
            invoice=invoice,
            amount=Decimal("4000.00"),
            paid_on=self.today,
            method=Payment.Method.CASH,
            status=Payment.Status.ACTIVE,
            received_by=self.admin_user,
        )
        self.client.force_login(self.admin_user)
        resp = self.client.get(reverse("institute_admin:student_dashboard", args=[self.student_1.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["total_fee_amount"], Decimal("10000.00"))
        self.assertEqual(resp.context["total_paid_amount"], Decimal("4000.00"))
        self.assertEqual(resp.context["total_due_amount"], Decimal("6000.00"))
        self.assertEqual(resp.context["health_summary"]["status"], "NONE")
        self.assertContains(resp, 'data-tab-target="health"')

    def test_unified_create_lookup_update_filters_and_delete(self):
        self.client.force_login(self.admin_user)
        list_url = reverse("institute_admin:student_health_records")
        create_url = reverse("institute_admin:student_health_create")
        lookup_url = reverse("institute_admin:student_health_students_lookup")

        # 1. Lookup loads students for Class 5 / 5A / Term 1 with no conflict
        look = self.client.get(
            lookup_url,
            {"course_id": self.course_5.pk, "batch_id": self.batch_5a.pk, "term": "TERM_1"},
        )
        self.assertEqual(look.status_code, 200)
        data = look.json()
        self.assertIsNone(data["existing_sheet"])
        self.assertEqual(len(data["students"]), 1)
        self.assertEqual(data["students"][0]["name"], "Aarav Sharma")

        # 2. Single unified form creates sheet + student record atomically with one date & teacher
        resp = self.client.post(
            create_url,
            {
                "course": str(self.course_5.pk),
                "batch": str(self.batch_5a.pk),
                "term": "TERM_1",
                "record_date": "2026-07-20",
                "teacher": str(self.teacher_user.pk),
                "title": "Midyear Check",
                "note": "School hall",
                "student_ids": [str(self.session_1.pk)],
                f"height_{self.session_1.pk}": "138.5",
                f"weight_{self.session_1.pk}": "32.0",
                f"remark_{self.session_1.pk}": "Fit",
            },
        )
        self.assertRedirects(resp, list_url)
        sheet = StudentHealthSheet.objects.get(course=self.course_5, batch=self.batch_5a, term="TERM_1")
        self.assertEqual(sheet.created_by, self.admin_user)
        self.assertEqual(sheet.teacher, self.teacher_user)
        self.assertEqual(sheet.record_date, date(2026, 7, 20))
        rec = StudentHealthRecord.objects.get(academic_session=self.session_1, term="TERM_1")
        self.assertEqual(rec.sheet, sheet)
        self.assertEqual(rec.measured_date, date(2026, 7, 20))
        self.assertEqual(rec.height_cm, Decimal("138.50"))

        # 3. Lookup now flags existing_sheet for duplicate creation warning
        look_dup = self.client.get(
            lookup_url,
            {"course_id": self.course_5.pk, "batch_id": self.batch_5a.pk, "term": "TERM_1"},
        )
        self.assertIsNotNone(look_dup.json()["existing_sheet"])

        # 4. Duplicate POST cleanly rejected without IntegrityError
        dup_post = self.client.post(
            create_url,
            {
                "course": str(self.course_5.pk),
                "batch": str(self.batch_5a.pk),
                "term": "TERM_1",
                "record_date": "2026-07-22",
                "teacher": str(self.teacher_user.pk),
            },
        )
        self.assertEqual(dup_post.status_code, 200)
        self.assertContains(dup_post, "already exists")

        # 5. Create second sheet (Class 6 / 6A / Term 2 / teacher_two)
        self.client.post(
            create_url,
            {
                "course": str(self.course_6.pk),
                "batch": str(self.batch_6a.pk),
                "term": "TERM_2",
                "record_date": "2026-12-10",
                "teacher": str(self.teacher_two.pk),
                "title": "Final Check",
                "student_ids": [str(self.session_2.pk)],
                f"height_{self.session_2.pk}": "148.0",
                f"weight_{self.session_2.pk}": "39.0",
            },
        )

        # 6. Teacher dropdown excludes same-name non-teacher admin (exactly 1 "Meera Patil")
        list_resp = self.client.get(list_url)
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, "--- Select Class First ---")
        dropdown_teachers = list(list_resp.context["teachers"])
        meera_matches = [u for u in dropdown_teachers if u.get_full_name() == "Meera Patil"]
        self.assertEqual(len(meera_matches), 1)
        self.assertEqual(meera_matches[0].pk, self.teacher_user.pk)

        # 7. Filters: class, division, teacher, term
        by_teacher = self.client.get(list_url, {"teacher": self.teacher_user.pk})
        self.assertContains(by_teacher, "Midyear Check")
        self.assertNotContains(by_teacher, "Final Check")

        by_term = self.client.get(list_url, {"term": "TERM_2"})
        self.assertNotContains(by_term, "Midyear Check")
        self.assertContains(by_term, "Final Check")

        by_cls_div = self.client.get(list_url, {"course": self.course_5.pk, "batch": self.batch_5a.pk})
        self.assertContains(by_cls_div, "Midyear Check")
        self.assertNotContains(by_cls_div, "Final Check")

        # 8. Update uses the SAME unified form, preserves created_by, syncs record_date
        edit_url = reverse("institute_admin:student_health_edit", args=[sheet.pk])
        edit_get = self.client.get(edit_url)
        self.assertEqual(edit_get.status_code, 200)
        self.assertContains(edit_get, "Update Height &amp; Weight Record")
        self.assertContains(edit_get, "138.5")

        bad_edit = self.client.post(
            edit_url,
            {
                "course": str(self.course_5.pk),
                "batch": str(self.batch_5a.pk),
                "term": "TERM_1",
                "record_date": "2026-07-25",
                "teacher": str(self.teacher_user.pk),
                "title": "Midyear Check",
                "student_ids": [str(self.session_1.pk)],
                f"height_{self.session_1.pk}": "-10",
                f"weight_{self.session_1.pk}": "33.0",
            },
        )
        self.assertEqual(bad_edit.status_code, 200)
        self.assertContains(bad_edit, "must be between")
        rec.refresh_from_db()
        self.assertEqual(rec.height_cm, Decimal("138.50"))

        ok_edit = self.client.post(
            edit_url,
            {
                "course": str(self.course_5.pk),
                "batch": str(self.batch_5a.pk),
                "term": "TERM_1",
                "record_date": "2026-07-25",
                "teacher": str(self.teacher_user.pk),
                "title": "Midyear Check Updated",
                "student_ids": [str(self.session_1.pk)],
                f"height_{self.session_1.pk}": "141.0",
                f"weight_{self.session_1.pk}": "33.5",
                f"remark_{self.session_1.pk}": "Updated note",
            },
        )
        self.assertRedirects(ok_edit, list_url)
        sheet.refresh_from_db()
        rec.refresh_from_db()
        self.assertEqual(sheet.title, "Midyear Check Updated")
        self.assertEqual(sheet.created_by, self.admin_user)
        self.assertEqual(sheet.record_date, date(2026, 7, 25))
        self.assertEqual(rec.measured_date, date(2026, 7, 25))
        self.assertEqual(rec.height_cm, Decimal("141.00"))

        # 9. Delete sheet removes sheet + linked record, leaves StudentProfile intact
        self.client.post(reverse("institute_admin:student_health_delete", args=[sheet.pk]))
        self.assertFalse(StudentHealthSheet.objects.filter(pk=sheet.pk).exists())
        self.assertFalse(StudentHealthRecord.objects.filter(pk=rec.pk).exists())
        self.assertTrue(StudentProfile.objects.filter(pk=self.student_1.pk).exists())

    def test_teacher_portal_rbac_locking_and_scoping(self):
        # By default teacher WITHOUT health permission is blocked & menu hidden
        self.client.force_login(self.teacher_user)
        t_dash = self.client.get(reverse("teacher:dashboard"))
        self.assertEqual(t_dash.status_code, 200)
        self.assertNotContains(t_dash, reverse("teacher:health_records"))
        self.assertEqual(self.client.get(reverse("teacher:health_records")).status_code, 403)
        self.assertEqual(self.client.get(reverse("teacher:health_record_create")).status_code, 403)

        # Grant health_view ONLY: stays TEACHER & in Teacher Portal, cannot create/edit/delete
        save_user_access_profile(
            institute=self.institute,
            actor=self.admin_user,
            target_user=self.teacher_user,
            is_master_admin=False,
            custom_role=None,
            override_role_features=True,
            granted_features=sorted(LEGACY_TEACHER_FEATURES | {"students.health_view"}),
        )
        self.teacher_user.refresh_from_db()
        self.assertEqual(self.teacher_user.profile.role, UserProfile.Role.TEACHER)
        self.assertFalse(user_has_institute_panel_access(self.teacher_user))
        t_list = self.client.get(reverse("teacher:health_records"))
        self.assertEqual(t_list.status_code, 200)
        self.assertContains(t_list, reverse("teacher:health_records"))
        self.assertEqual(self.client.get(reverse("teacher:health_record_create")).status_code, 403)

        # Grant health_manage: stays TEACHER & in Teacher Portal, teacher field locked to self
        save_user_access_profile(
            institute=self.institute,
            actor=self.admin_user,
            target_user=self.teacher_user,
            is_master_admin=False,
            custom_role=None,
            override_role_features=True,
            granted_features=sorted(LEGACY_TEACHER_FEATURES | {"students.health_view", "students.health_manage"}),
        )
        self.teacher_user.refresh_from_db()
        self.assertEqual(self.teacher_user.profile.role, UserProfile.Role.TEACHER)
        self.assertFalse(user_has_institute_panel_access(self.teacher_user))

        # POST trying to spoof teacher_two still saves teacher_user & created_by=teacher_user
        create_resp = self.client.post(
            reverse("teacher:health_record_create"),
            {
                "course": str(self.course_5.pk),
                "batch": str(self.batch_5a.pk),
                "term": "TERM_1",
                "record_date": "2026-08-01",
                "teacher": str(self.teacher_two.pk),
                "student_ids": [str(self.session_1.pk)],
                f"height_{self.session_1.pk}": "140.0",
                f"weight_{self.session_1.pk}": "34.0",
            },
        )
        self.assertRedirects(create_resp, reverse("teacher:health_records"))
        sheet = StudentHealthSheet.objects.get(course=self.course_5, batch=self.batch_5a, term="TERM_1")
        self.assertEqual(sheet.teacher, self.teacher_user)
        self.assertEqual(sheet.created_by, self.teacher_user)

        # Cannot create/lookup unassigned division (6A)
        denied_lookup = self.client.get(
            reverse("teacher:health_record_students_lookup"),
            {"course_id": self.course_6.pk, "batch_id": self.batch_6a.pk, "term": "TERM_1"},
        )
        self.assertEqual(denied_lookup.status_code, 404)

        # Second unpermitted teacher remains 403
        self.client.force_login(self.teacher_two)
        self.assertEqual(self.client.get(reverse("teacher:health_records")).status_code, 403)

        # Permissions UI shows both keys
        self.client.force_login(self.admin_user)
        perm_page = self.client.get(
            reverse("institute_admin:user_permissions_view", args=[self.teacher_user.pk])
        )
        self.assertEqual(perm_page.status_code, 200)
        self.assertContains(perm_page, "students.health_view")
        self.assertContains(perm_page, "students.health_manage")

        # Institute staff with ONLY students.view gets 403 and no tab on student_dashboard
        self.client.force_login(self.view_only_user)
        self.assertEqual(self.client.get(reverse("institute_admin:student_health_records")).status_code, 403)
        stud_dash = self.client.get(reverse("institute_admin:student_dashboard", args=[self.student_1.pk]))
        self.assertEqual(stud_dash.status_code, 200)
        self.assertNotContains(stud_dash, 'data-tab-target="health"')

    def test_student_dashboard_displays_sheet_teacher_and_individual_update(self):
        sheet = StudentHealthSheet.objects.create(
            institute=self.institute,
            academic_year=self.year,
            course=self.course_5,
            batch=self.batch_5a,
            term=StudentHealthSheet.Term.FIRST_TERM,
            record_date=date(2026, 7, 10),
            teacher=self.teacher_user,
            created_by=self.admin_user,
        )
        StudentHealthRecord.objects.create(
            sheet=sheet,
            institute=self.institute,
            academic_year=self.year,
            academic_session=self.session_1,
            student=self.student_1,
            term=StudentHealthRecord.Term.FIRST_TERM,
            height_cm=Decimal("140.00"),
            weight_kg=Decimal("35.00"),
            measured_date=sheet.record_date,
        )

        prev_session = StudentAcademicSession.objects.create(
            institute=self.institute,
            student=self.student_1,
            academic_year=self.prev_year,
            admission_number="ADM001",
            status=StudentAcademicSession.Status.COMPLETED,
        )
        StudentHealthRecord.objects.create(
            institute=self.institute,
            academic_year=self.prev_year,
            academic_session=prev_session,
            student=self.student_1,
            term=StudentHealthRecord.Term.FIRST_TERM,
            height_cm=Decimal("132.00"),
            weight_kg=Decimal("29.00"),
        )

        self.client.force_login(self.admin_user)
        dash_url = reverse("institute_admin:student_dashboard", args=[self.student_1.pk])
        page = self.client.get(dash_url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "140 cm")
        self.assertContains(page, "Meera Patil")
        self.assertContains(page, "2025-26")

        # Cross-tenant update blocked
        other_update = reverse("institute_admin:student_health_update", args=[self.other_student.pk])
        self.assertEqual(self.client.post(other_update, {"t1_height_cm": "140"}).status_code, 404)

    def test_a4_landscape_excel_and_multipage_pdf_exports(self):
        sheet = StudentHealthSheet.objects.create(
            institute=self.institute,
            academic_year=self.year,
            course=self.course_5,
            batch=self.batch_5a,
            term=StudentHealthSheet.Term.FIRST_TERM,
            title="Annual Checkup",
            record_date=date(2026, 7, 20),
            teacher=self.teacher_user,
            created_by=self.admin_user,
        )
        for idx in range(3, 25):
            student, session, _ = self._make_student(
                f"hw_bulk_{idx}",
                f"Student{idx}",
                "Test",
                f"ADM{idx:03d}",
                str(idx),
                self.course_5,
                self.batch_5a,
            )
            StudentHealthRecord.objects.create(
                sheet=sheet,
                institute=self.institute,
                academic_year=self.year,
                academic_session=session,
                student=student,
                term=StudentHealthRecord.Term.FIRST_TERM,
                height_cm=Decimal("135.00") + Decimal(idx),
                weight_kg=Decimal("30.00") + Decimal(idx) / Decimal("2"),
                measured_date=sheet.record_date,
            )

        self.client.force_login(self.admin_user)
        export_url = reverse("institute_admin:student_health_sheet_export", args=[sheet.pk])

        # Single-sheet Excel A4 Landscape
        xlsx_resp = self.client.get(export_url, {"format": "excel"})
        self.assertEqual(xlsx_resp.status_code, 200)
        wb = load_workbook(BytesIO(xlsx_resp.content))
        ws = wb.active
        self.assertEqual(str(ws.page_setup.paperSize), str(ws.PAPERSIZE_A4))
        self.assertEqual(ws.page_setup.orientation, ws.ORIENTATION_LANDSCAPE)
        self.assertEqual(ws.page_setup.fitToWidth, 1)
        self.assertEqual(ws.oddFooter.left.text or "", "")

        # Single-sheet multi-page PDF: header page 1 only, footer last page only
        pdf_resp = self.client.get(export_url, {"format": "pdf"})
        self.assertEqual(pdf_resp.status_code, 200)
        pdf_raw = pdf_resp.content.decode("latin-1", errors="ignore")
        streams = re.findall(r"(?:^|[\r\n])stream\r?\n(.*?)endstream", pdf_raw, flags=re.DOTALL)
        self.assertGreaterEqual(len(streams), 2)
        self.assertIn("Height & Weight Sheet", streams[0])
        self.assertNotIn("Teacher Signature", streams[0])
        for rest in streams[1:]:
            self.assertNotIn("Height & Weight Sheet", rest)
        self.assertIn("Teacher Signature", streams[-1])
        self.assertIn("Principal / Coordinator", streams[-1])

        # Register summary PDF & Excel also return 200
        list_url = reverse("institute_admin:student_health_records")
        self.assertEqual(self.client.get(list_url, {"export": "excel"}).status_code, 200)
        self.assertEqual(self.client.get(list_url, {"export": "pdf"}).status_code, 200)
