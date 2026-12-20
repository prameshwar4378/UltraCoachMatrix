import re
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from institute_admin.models import AcademicYear, Batch, Course, Subject
from student_parent.models import (
    StudentAcademicSession,
    StudentEnrollment,
    StudentProfile,
)
from super_admin.mobile_auth import create_access_token
from super_admin.models import DynamicRole, Institute, UserAccessProfile, UserProfile
from teacher.class_test_service import get_students_for_class_division
from teacher.models import ClassTest, ClassTestMark, Exam


class ClassTestFeatureTests(TestCase):
    def setUp(self):
        self.today = date(2026, 12, 20)
        self.institute = Institute.objects.create(
            name="Class Test Academy",
            code="cta",
        )
        self.year = AcademicYear.objects.create(
            institute=self.institute,
            name="2026-27",
            start_date=date(2026, 4, 1),
            end_date=date(2027, 3, 31),
            is_active=True,
        )
        self.course_10 = Course.objects.create(
            institute=self.institute,
            academic_year=self.year,
            name="Class 10",
        )
        self.course_9 = Course.objects.create(
            institute=self.institute,
            academic_year=self.year,
            name="Class 9",
        )
        self.subject_math = Subject.objects.create(
            institute=self.institute,
            academic_year=self.year,
            name="Mathematics",
            is_active=True,
        )
        self.subject_sci = Subject.objects.create(
            institute=self.institute,
            academic_year=self.year,
            name="Science",
            is_active=True,
        )
        self.teacher_user = User.objects.create_user(
            username="ct-teacher",
            password="pass",
            first_name="Asha",
            last_name="Teacher",
        )
        UserProfile.objects.create(
            user=self.teacher_user,
            institute=self.institute,
            role=UserProfile.Role.TEACHER,
        )

        self.admin_user = User.objects.create_user(
            username="ct-admin",
            password="pass",
        )
        UserProfile.objects.create(
            user=self.admin_user,
            institute=self.institute,
            role=UserProfile.Role.INSTITUTE_ADMIN,
        )
        UserAccessProfile.objects.create(
            user=self.admin_user,
            is_master_admin=True,
        )

        self.restricted_staff = User.objects.create_user(
            username="ct-restricted",
            password="pass",
        )
        UserProfile.objects.create(
            user=self.restricted_staff,
            institute=self.institute,
            role=UserProfile.Role.INSTITUTE_ADMIN,
        )
        no_exam_role = DynamicRole.objects.create(
            institute=self.institute,
            name="Attendance Only",
            features=["academics.attendance_view"],
        )
        UserAccessProfile.objects.create(
            user=self.restricted_staff,
            is_master_admin=False,
            custom_role=no_exam_role,
        )

        self.batch_a = Batch.objects.create(
            institute=self.institute,
            academic_year=self.year,
            name="Div A",
        )
        self.batch_a.courses.add(self.course_10)
        self.batch_a.teachers.add(self.teacher_user)

        self.batch_unassigned = Batch.objects.create(
            institute=self.institute,
            academic_year=self.year,
            name="Div B",
        )
        self.batch_unassigned.courses.add(self.course_9)

        # Roll "10" vs "2" verifies natural numeric roll sorting ("1", "2", "10").
        self.s1, self.sess1 = self._create_student(
            username="stu10",
            first_name="Tanvi",
            admission="ADM10",
            roll="10",
            batch=self.batch_a,
            course=self.course_10,
        )
        self.s2, self.sess2 = self._create_student(
            username="stu2",
            first_name="Aarav",
            admission="ADM02",
            roll="2",
            batch=self.batch_a,
            course=None,  # Division-level enrollment without explicit M2M course link.
        )
        self.s3, self.sess3 = self._create_student(
            username="stu1",
            first_name="Bhavya",
            admission="ADM01",
            roll="1",
            batch=self.batch_a,
            course=self.course_10,
        )
        # Student in unassigned division.
        self._create_student(
            username="stu99",
            first_name="Other",
            admission="ADM99",
            roll="1",
            batch=self.batch_unassigned,
            course=self.course_9,
        )

    def _create_student(
        self,
        *,
        username,
        first_name,
        admission,
        roll,
        batch,
        course,
    ):
        user = User.objects.create_user(
            username=username,
            password="pass",
            first_name=first_name,
            last_name="Student",
        )
        UserProfile.objects.create(
            user=user,
            institute=self.institute,
            role=UserProfile.Role.STUDENT_PARENT,
        )
        student = StudentProfile.objects.create(
            institute=self.institute,
            academic_year=self.year,
            user=user,
            admission_number=admission,
            roll_number=roll,
            is_active=True,
        )
        session = StudentAcademicSession.objects.create(
            institute=self.institute,
            student=student,
            academic_year=self.year,
            admission_number=admission,
            status=StudentAcademicSession.Status.ACTIVE,
        )
        enrollment = StudentEnrollment.objects.create(
            student=student,
            academic_session=session,
            batch=batch,
            status=StudentEnrollment.Status.ACTIVE,
        )
        if course is not None:
            enrollment.courses.add(course)
        return student, session

    def _teacher_headers(self):
        token = create_access_token(self.teacher_user)
        return {"HTTP_AUTHORIZATION": f"Bearer {token}"}

    def test_model_validation_and_roll_sorted_students(self):
        ordered_sessions = get_students_for_class_division(self.course_10, self.batch_a)
        self.assertEqual(
            [s.admission_number for s in ordered_sessions],
            ["ADM01", "ADM02", "ADM10"],
        )

        ct = ClassTest.objects.create(
            institute=self.institute,
            academic_year=self.year,
            course=self.course_10,
            batch=self.batch_a,
            subject=self.subject_math,
            title="Unit Test 1",
            test_date=self.today,
            max_marks=Decimal("20.00"),
            created_by=self.teacher_user,
        )

        m1 = ClassTestMark(
            class_test=ct,
            academic_session=self.sess3,
            student=self.s3,
            marks_obtained=Decimal("18.50"),
            is_absent=False,
        )
        m1.full_clean()
        m1.save()

        # Absent with NA (marks_obtained=None)
        m_na = ClassTestMark(
            class_test=ct,
            academic_session=self.sess2,
            student=self.s2,
            marks_obtained=None,
            is_absent=True,
        )
        m_na.full_clean()
        m_na.save()
        self.assertEqual(m_na.display_value, "NA")

        # Absent with explicit 0
        m_zero_absent = ClassTestMark(
            class_test=ct,
            academic_session=self.sess1,
            student=self.s1,
            marks_obtained=Decimal("0.00"),
            is_absent=True,
        )
        m_zero_absent.full_clean()
        m_zero_absent.save()
        self.assertEqual(m_zero_absent.display_value, "0 (AB)")

        # Marks exceeding max_marks rejected
        m1.marks_obtained = Decimal("25.00")
        with self.assertRaises(ValidationError):
            m1.full_clean()

        # Positive marks when absent rejected
        m_na.marks_obtained = Decimal("5.00")
        with self.assertRaises(ValidationError):
            m_na.full_clean()

        # Lowering max_marks below existing saved mark rejected
        ct.max_marks = Decimal("15.00")
        with self.assertRaises(ValidationError):
            ct.full_clean()

        # Legacy Exam table stays empty / unaffected
        self.assertEqual(Exam.objects.count(), 0)

    def test_mobile_api_crud_students_preview_and_marks(self):
        # 1. Dashboard reports class_test_count & class_tests quick action
        dash_res = self.client.get(
            "/api/mobile/teacher/dashboard/",
            **self._teacher_headers(),
        )
        self.assertEqual(dash_res.status_code, 200)
        self.assertEqual(dash_res.json()["class_test_count"], 0)
        quick_keys = [q["key"] for q in dash_res.json()["quick_actions"]]
        self.assertIn("class_tests", quick_keys)

        # 2. Live student lookup by Class + Division (sorted by roll number)
        lookup_res = self.client.get(
            f"/api/mobile/teacher/class-tests/students/?course_id={self.course_10.pk}&batch_id={self.batch_a.pk}",
            **self._teacher_headers(),
        )
        self.assertEqual(lookup_res.status_code, 200)
        lookup_payload = lookup_res.json()
        self.assertEqual(lookup_payload["count"], 3)
        self.assertEqual(
            [row["roll_number"] for row in lookup_payload["results"]],
            ["1", "2", "10"],
        )

        # Mismatched division & class -> 400
        bad_pair = self.client.get(
            f"/api/mobile/teacher/class-tests/students/?course_id={self.course_9.pk}&batch_id={self.batch_a.pk}",
            **self._teacher_headers(),
        )
        self.assertEqual(bad_pair.status_code, 400)

        # Unassigned division -> 404
        unassigned_res = self.client.get(
            f"/api/mobile/teacher/class-tests/students/?course_id={self.course_9.pk}&batch_id={self.batch_unassigned.pk}",
            **self._teacher_headers(),
        )
        self.assertEqual(unassigned_res.status_code, 404)

        # 3. Create Class Test via Mobile API (sends default teacher_id, rejects spoofing another teacher)
        spoof_res = self.client.post(
            "/api/mobile/teacher/class-tests/",
            data={
                "title": "Spoof Test",
                "course_id": self.course_10.pk,
                "batch_id": self.batch_a.pk,
                "teacher_id": self.admin_user.pk,
                "max_marks": "25",
            },
            content_type="application/json",
            **self._teacher_headers(),
        )
        self.assertEqual(spoof_res.status_code, 403)

        create_res = self.client.post(
            "/api/mobile/teacher/class-tests/",
            data={
                "title": "Friday Algebra Check",
                "course_id": self.course_10.pk,
                "batch_id": self.batch_a.pk,
                "subject_id": self.subject_math.pk,
                "teacher_id": self.teacher_user.pk,
                "test_date": self.today.isoformat(),
                "max_marks": "25",
                "description": "Linear equations",
            },
            content_type="application/json",
            **self._teacher_headers(),
        )
        self.assertEqual(create_res.status_code, 201)
        created_data = create_res.json()
        test_id = created_data["class_test"]["id"]
        self.assertEqual(created_data["class_test"]["teacher_id"], self.teacher_user.pk)
        self.assertEqual(created_data["class_test"]["teacher_name"], "Asha Teacher")
        self.assertEqual(len(created_data["rows"]), 3)

        # 4. Save marks with numeric, 0 (present), and NA (absent)
        marks_res = self.client.post(
            f"/api/mobile/teacher/class-tests/{test_id}/marks/",
            data={
                "marks": [
                    {"session_id": self.sess3.pk, "marks_obtained": "22.5", "is_absent": False},
                    {"session_id": self.sess2.pk, "marks_obtained": "0", "is_absent": False},
                    {"session_id": self.sess1.pk, "marks_obtained": "NA", "is_absent": True},
                ]
            },
            content_type="application/json",
            **self._teacher_headers(),
        )
        self.assertEqual(marks_res.status_code, 200)
        marks_payload = marks_res.json()
        self.assertEqual(marks_payload["saved_count"], 3)
        ct_info = marks_payload["class_test"]
        self.assertEqual(ct_info["marked_count"], 3)
        self.assertEqual(ct_info["present_count"], 2)
        self.assertEqual(ct_info["absent_count"], 1)
        self.assertTrue(ct_info["is_completed"])
        self.assertEqual(ct_info["highest_mark_display"], "22.5")
        self.assertEqual(ct_info["average_mark_display"], "11.25")

        # Out-of-range marks rejected with 400
        invalid_marks = self.client.post(
            f"/api/mobile/teacher/class-tests/{test_id}/marks/",
            data={
                "marks": [
                    {"session_id": self.sess3.pk, "marks_obtained": "30", "is_absent": False},
                ]
            },
            content_type="application/json",
            **self._teacher_headers(),
        )
        self.assertEqual(invalid_marks.status_code, 400)

        # 5. List & filter Class Tests
        list_res = self.client.get(
            f"/api/mobile/teacher/class-tests/?course_id={self.course_10.pk}&search=Algebra",
            **self._teacher_headers(),
        )
        self.assertEqual(list_res.status_code, 200)
        self.assertEqual(list_res.json()["meta"]["count"], 1)

        # 6. Patch & Delete
        patch_res = self.client.patch(
            f"/api/mobile/teacher/class-tests/{test_id}/",
            data={"title": "Friday Algebra Quiz", "max_marks": "30"},
            content_type="application/json",
            **self._teacher_headers(),
        )
        self.assertEqual(patch_res.status_code, 200)
        self.assertEqual(patch_res.json()["class_test"]["title"], "Friday Algebra Quiz")

        del_res = self.client.delete(
            f"/api/mobile/teacher/class-tests/{test_id}/",
            **self._teacher_headers(),
        )
        self.assertEqual(del_res.status_code, 200)
        self.assertFalse(ClassTest.objects.filter(pk=test_id).exists())

    def test_teacher_web_class_tests_workflow(self):
        self.client.force_login(self.teacher_user)

        # Student JSON lookup used on Class -> Division selection
        lookup_url = reverse("teacher:class_test_students_lookup")
        lookup_res = self.client.get(
            lookup_url,
            {"course_id": self.course_10.pk, "batch_id": self.batch_a.pk},
        )
        self.assertEqual(lookup_res.status_code, 200)
        self.assertEqual(len(lookup_res.json()["students"]), 3)

        # Create Class Test with 1-step marks entry (teacher auto-locked to logged-in teacher even if POST tampers)
        create_res = self.client.post(
            reverse("teacher:class_test_create"),
            data={
                "course": self.course_10.pk,
                "batch": self.batch_a.pk,
                "subject": self.subject_math.pk,
                "teacher": self.admin_user.pk,
                "title": "Web Unit Quiz",
                "test_date": self.today.isoformat(),
                "max_marks": "20",
                "description": "Chapters 1-2",
                "student_ids": [str(self.sess3.pk), str(self.sess2.pk), str(self.sess1.pk)],
                f"mark_{self.sess3.pk}": "19",
                f"mark_{self.sess2.pk}": "0",
                f"absent_{self.sess2.pk}": "on",
                f"mark_{self.sess1.pk}": "NA",
            },
        )
        self.assertEqual(create_res.status_code, 302)
        ct = ClassTest.objects.get(title="Web Unit Quiz")
        self.assertEqual(ct.teacher_id, self.teacher_user.pk)
        self.assertEqual(ct.marks.count(), 3)
        self.assertTrue(ClassTestMark.objects.get(class_test=ct, academic_session=self.sess2).is_absent)
        self.assertIsNone(
            ClassTestMark.objects.get(class_test=ct, academic_session=self.sess1).marks_obtained
        )

        # List page renders separated Class Test without touching Exams and disables Division until Class chosen
        list_res = self.client.get(reverse("teacher:class_tests"))
        self.assertEqual(list_res.status_code, 200)
        self.assertContains(list_res, "Web Unit Quiz")
        self.assertContains(list_res, "--- Select Class First ---")

        create_page = self.client.get(reverse("teacher:class_test_create"))
        self.assertEqual(create_page.status_code, 200)
        self.assertContains(create_page, "--- Select Class First ---")
        self.assertContains(create_page, 'id="id_teacher_locked_display"')
        self.assertContains(create_page, "Asha Teacher")

        # Excel export works with A4 Landscape layout and contains student marks + NA
        export_res = self.client.get(
            reverse("teacher:class_test_export", kwargs={"pk": ct.pk})
        )
        self.assertEqual(export_res.status_code, 200)
        wb = load_workbook(BytesIO(export_res.content))
        ws = wb.active
        self.assertEqual(str(ws.page_setup.paperSize), str(ws.PAPERSIZE_A4))
        self.assertEqual(ws.page_setup.orientation, ws.ORIENTATION_LANDSCAPE)
        self.assertEqual(ws.page_setup.fitToWidth, 1)
        self.assertTrue(ws.sheet_properties.pageSetUpPr.fitToPage)
        self.assertTrue(ws.print_title_rows)
        exported_text = "\n".join(
            str(cell) for row in ws.iter_rows(values_only=True) for cell in row if cell is not None
        )
        self.assertIn("Class Test Academy", exported_text)
        self.assertIn("Web Unit Quiz", exported_text)
        self.assertIn("Bhavya Student", exported_text)
        self.assertIn("NA", exported_text)

        # PDF export renders in A4 Landscape (842 x 595 pt)
        pdf_res = self.client.get(
            reverse("teacher:class_test_export", kwargs={"pk": ct.pk}) + "?format=pdf"
        )
        self.assertEqual(pdf_res.status_code, 200)
        self.assertEqual(pdf_res["Content-Type"], "application/pdf")
        pdf_bytes = pdf_res.content.decode("latin-1", errors="ignore")
        self.assertTrue(pdf_bytes.startswith("%PDF-1.4"))
        self.assertIn("/MediaBox [0 0 842 595]", pdf_bytes)
        self.assertIn("Web Unit Quiz", pdf_bytes)
        self.assertIn("Bhavya Student", pdf_bytes)

        # List page exports (Excel & PDF) also format cleanly in A4 Landscape
        list_excel = self.client.get(reverse("teacher:class_tests") + "?export=excel")
        self.assertEqual(list_excel.status_code, 200)
        list_wb = load_workbook(BytesIO(list_excel.content))
        list_ws = list_wb.active
        self.assertEqual(str(list_ws.page_setup.paperSize), str(list_ws.PAPERSIZE_A4))
        self.assertEqual(list_ws.page_setup.orientation, list_ws.ORIENTATION_LANDSCAPE)
        self.assertEqual(list_ws.page_setup.fitToWidth, 1)

        list_pdf = self.client.get(reverse("teacher:class_tests") + "?export=pdf")
        self.assertEqual(list_pdf.status_code, 200)
        self.assertIn("/MediaBox [0 0 842 595]", list_pdf.content.decode("latin-1", errors="ignore"))

        # Delete POST removes class test
        delete_res = self.client.post(
            reverse("teacher:class_test_delete", kwargs={"pk": ct.pk})
        )
        self.assertEqual(delete_res.status_code, 302)
        self.assertFalse(ClassTest.objects.filter(pk=ct.pk).exists())

    def test_institute_admin_web_and_rbac_permissions(self):
        # Restricted user without exams.setup or exams.marks_entry is blocked with 403
        self.client.force_login(self.restricted_staff)
        denied = self.client.get(reverse("institute_admin:institute_class_tests"))
        self.assertEqual(denied.status_code, 403)

        # Institute admin sees selectable Teacher dropdown with teaching faculty and can assign a teacher
        self.client.force_login(self.admin_user)
        admin_create_page = self.client.get(reverse("institute_admin:institute_class_test_create"))
        self.assertEqual(admin_create_page.status_code, 200)
        self.assertContains(admin_create_page, 'name="teacher"')
        self.assertContains(admin_create_page, "--- Select Teacher ---")
        self.assertContains(admin_create_page, "Asha Teacher")

        create_res = self.client.post(
            reverse("institute_admin:institute_class_test_create"),
            data={
                "course": self.course_9.pk,
                "batch": self.batch_unassigned.pk,
                "subject": self.subject_sci.pk,
                "teacher": self.teacher_user.pk,
                "title": "Admin Supervised Test",
                "test_date": (self.today + timedelta(days=1)).isoformat(),
                "max_marks": "50",
            },
        )
        self.assertEqual(create_res.status_code, 302)
        ct = ClassTest.objects.get(title="Admin Supervised Test")
        self.assertEqual(ct.teacher_id, self.teacher_user.pk)

        marks_res = self.client.get(
            reverse("institute_admin:institute_class_test_marks", kwargs={"pk": ct.pk})
        )
        self.assertEqual(marks_res.status_code, 200)
        self.assertContains(marks_res, "Other Student")

        # Teacher filter dropdown lists only teaching faculty (no duplicate or non-teacher admin creators)
        self.admin_user.first_name = "Asha"
        self.admin_user.last_name = "Teacher"
        self.admin_user.save(update_fields=["first_name", "last_name"])

        ClassTest.objects.create(
            institute=self.institute,
            academic_year=self.year,
            course=self.course_10,
            batch=self.batch_a,
            subject=self.subject_math,
            teacher=None,
            title="Legacy Admin Created Quiz",
            test_date=self.today,
            max_marks=Decimal("25"),
            created_by=self.admin_user,
        )
        ClassTest.objects.create(
            institute=self.institute,
            academic_year=self.year,
            course=self.course_10,
            batch=self.batch_a,
            subject=self.subject_math,
            teacher=None,
            title="Legacy Teacher Created Quiz",
            test_date=self.today,
            max_marks=Decimal("15"),
            created_by=self.teacher_user,
        )
        list_page = self.client.get(reverse("institute_admin:institute_class_tests"))
        self.assertEqual(list_page.status_code, 200)
        self.assertContains(list_page, 'id="filterTeacherSelect"')
        self.assertContains(list_page, "All Teachers")
        select_match = re.search(
            r'<select[^>]*id="filterTeacherSelect"[^>]*>(.*?)</select>',
            list_page.content.decode("utf-8"),
            flags=re.DOTALL,
        )
        self.assertIsNotNone(select_match)
        teacher_select_html = select_match.group(1)
        self.assertEqual(teacher_select_html.count("Asha Teacher"), 1)
        self.assertNotIn(f'value="{self.admin_user.pk}"', teacher_select_html)

        by_teacher = self.client.get(
            reverse("institute_admin:institute_class_tests"),
            {"teacher": str(self.teacher_user.pk)},
        )
        self.assertEqual(by_teacher.status_code, 200)
        self.assertContains(by_teacher, "Admin Supervised Test")
        self.assertContains(by_teacher, "Legacy Teacher Created Quiz")
        self.assertNotContains(by_teacher, "Legacy Admin Created Quiz")

        invalid_teacher_filter = self.client.get(
            reverse("institute_admin:institute_class_tests"),
            {"teacher": "not-an-id"},
        )
        self.assertEqual(invalid_teacher_filter.status_code, 200)
        self.assertNotContains(invalid_teacher_filter, "Admin Supervised Test")

    def test_multipage_pdf_header_first_page_only_and_footer_last_page_only(self):
        # Create 25 students in batch_a to force a multi-page Class Test PDF
        for i in range(11, 36):
            self._create_student(
                username=f"mpstu{i}",
                first_name=f"Multi{i}",
                admission=f"MP{i:03d}",
                roll=str(i),
                batch=self.batch_a,
                course=self.course_10,
            )
        ct = ClassTest.objects.create(
            institute=self.institute,
            academic_year=self.year,
            course=self.course_10,
            batch=self.batch_a,
            subject=self.subject_math,
            teacher=self.teacher_user,
            title="Multi-Page Term Quiz",
            test_date=self.today,
            max_marks=Decimal("20"),
            created_by=self.teacher_user,
        )
        self.client.force_login(self.teacher_user)
        pdf_res = self.client.get(
            reverse("teacher:class_test_export", kwargs={"pk": ct.pk}) + "?format=pdf"
        )
        self.assertEqual(pdf_res.status_code, 200)
        pdf_text_raw = pdf_res.content.decode("latin-1", errors="ignore")
        self.assertEqual(pdf_text_raw.count("/Type /Page "), 2)
        # Header banner renders ONLY on first page; signature footer renders ONLY on last page.
        self.assertEqual(pdf_text_raw.count("Class Test Marks Sheet"), 1)
        self.assertEqual(pdf_text_raw.count("Teacher Signature:"), 1)

        page_streams = re.findall(
            r"(?:^|[\r\n])stream\r?\n(.*?)endstream",
            pdf_text_raw,
            flags=re.DOTALL,
        )
        self.assertEqual(len(page_streams), 2)
        self.assertIn("Class Test Marks Sheet", page_streams[0])
        self.assertNotIn("Teacher Signature:", page_streams[0])
        self.assertNotIn("Class Test Marks Sheet", page_streams[1])
        self.assertIn("Teacher Signature:", page_streams[1])
