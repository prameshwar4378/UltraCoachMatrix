from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accountant.models import FeeInvoice
from institute_admin.models import AcademicYear, Batch, Course, Notice, Subject
from permissions.service import save_user_access_profile
from student_parent.models import (
    StudentAcademicSession,
    StudentEnrollment,
    StudentProfile,
)
from super_admin.models import DynamicRole, Institute, InstituteSubscription, UserProfile
from teacher.models import Attendance, ClassTest, ClassTestMark, Exam, Homework, TeacherProfile


class TeacherRoleDashboardTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        self.institute = Institute.objects.create(
            name="Emerald Public School",
            code="EPS",
            status=Institute.Status.ACTIVE,
        )
        InstituteSubscription.objects.update_or_create(
            institute=self.institute,
            defaults={
                "plan": InstituteSubscription.Plan.PREMIUM,
                "starts_on": self.today - timedelta(days=30),
                "ends_on": self.today + timedelta(days=330),
            },
        )
        self.year = AcademicYear.objects.create(
            institute=self.institute,
            name="2026-27",
            start_date=self.today - timedelta(days=90),
            end_date=self.today + timedelta(days=270),
            is_active=True,
        )
        self.course = Course.objects.create(
            institute=self.institute,
            academic_year=self.year,
            name="Class 5",
            fee_amount=Decimal("25000.00"),
        )
        self.subject = Subject.objects.create(
            institute=self.institute,
            academic_year=self.year,
            name="Science",
        )
        self.batch_assigned = Batch.objects.create(
            institute=self.institute,
            academic_year=self.year,
            name="5-A",
            timing="08:00 AM - 01:00 PM",
            is_active=True,
        )
        self.batch_assigned.courses.add(self.course)
        self.batch_other = Batch.objects.create(
            institute=self.institute,
            academic_year=self.year,
            name="5-B",
            timing="08:00 AM - 01:00 PM",
            is_active=True,
        )
        self.batch_other.courses.add(self.course)

        # Master Admin
        self.admin = User.objects.create_user(
            username="eps_admin",
            password="password123",
            first_name="Admin",
            last_name="Owner",
        )
        UserProfile.objects.create(
            user=self.admin,
            institute=self.institute,
            role=UserProfile.Role.INSTITUTE_ADMIN,
        )

        # Teacher role with extra institute-panel permissions (including fees.*), just like `ramesh`
        self.teacher_role = DynamicRole.objects.create(
            institute=self.institute,
            name="Teacher",
            features=[
                "academics.is_teacher",
                "academics.attendance_view",
                "academics.attendance_mark",
                "academics.homework_view",
                "academics.homework_create",
                "academics.classes_view",
                "fees.view",
                "fees.collect",
            ],
            is_active=True,
        )
        self.teacher = User.objects.create_user(
            username="eps_teacher",
            password="password123",
            first_name="Rameshwar",
            last_name="Pawar",
        )
        UserProfile.objects.create(
            user=self.teacher,
            institute=self.institute,
            role=UserProfile.Role.TEACHER,
        )
        TeacherProfile.objects.create(
            institute=self.institute,
            user=self.teacher,
            employee_id="EMP004",
            specialization="Science",
        )
        save_user_access_profile(
            institute=self.institute,
            target_user=self.teacher,
            actor=self.admin,
            custom_role=self.teacher_role,
            is_master_admin=False,
            override_role_features=False,
            job_title="Teacher",
        )
        self.batch_assigned.teachers.add(self.teacher)

        # Student in assigned batch with fee invoice (must NOT leak to teacher dashboard!)
        self.stu_user = User.objects.create_user(
            username="stu_eps_1",
            password="password123",
            first_name="Aarav",
            last_name="Sharma",
        )
        self.student = StudentProfile.objects.create(
            institute=self.institute,
            academic_year=self.year,
            user=self.stu_user,
            admission_number="EPS001",
            date_of_birth=date(2015, self.today.month, self.today.day),
            is_active=True,
        )
        self.stu_session = StudentAcademicSession.objects.create(
            student=self.student,
            institute=self.institute,
            academic_year=self.year,
            admission_number="EPS001",
            status=StudentAcademicSession.Status.ACTIVE,
        )
        StudentEnrollment.objects.create(
            student=self.student,
            academic_session=self.stu_session,
            batch=self.batch_assigned,
            status=StudentEnrollment.Status.ACTIVE,
        )
        FeeInvoice.objects.create(
            institute=self.institute,
            student=self.student,
            academic_session=self.stu_session,
            title="Annual Tuition Fee",
            amount=Decimal("987654.00"),
            due_date=self.today + timedelta(days=5),
        )

        # Student in OTHER batch (must NOT count in teacher's division!)
        other_user = User.objects.create_user(
            username="stu_eps_2",
            password="password123",
            first_name="Other",
            last_name="Kid",
        )
        other_student = StudentProfile.objects.create(
            institute=self.institute,
            academic_year=self.year,
            user=other_user,
            admission_number="EPS002",
            is_active=True,
        )
        other_session = StudentAcademicSession.objects.create(
            student=other_student,
            institute=self.institute,
            academic_year=self.year,
            admission_number="EPS002",
            status=StudentAcademicSession.Status.ACTIVE,
        )
        StudentEnrollment.objects.create(
            student=other_student,
            academic_session=other_session,
            batch=self.batch_other,
            status=StudentEnrollment.Status.ACTIVE,
        )

        # Academic records
        Homework.objects.create(
            batch=self.batch_assigned,
            course=self.course,
            subject=self.subject,
            title="Chapter 4 Worksheet",
            due_date=self.today + timedelta(days=2),
            created_by=self.teacher,
        )
        Exam.objects.create(
            academic_year=self.year,
            batch=self.batch_assigned,
            course=self.course,
            subject=self.subject,
            title="Unit Test 1",
            exam_date=self.today + timedelta(days=4),
            total_marks=50,
            is_published=True,
            created_by=self.teacher,
        )
        ct = ClassTest.objects.create(
            institute=self.institute,
            academic_year=self.year,
            course=self.course,
            batch=self.batch_assigned,
            subject=self.subject,
            teacher=self.teacher,
            title="Quick Quiz",
            test_date=self.today,
            max_marks=Decimal("20"),
            created_by=self.teacher,
        )
        ClassTestMark.objects.create(
            class_test=ct,
            student=self.student,
            academic_session=self.stu_session,
            marks_obtained=Decimal("18"),
            entered_by=self.teacher,
        )
        Notice.objects.create(
            institute=self.institute,
            academic_year=self.year,
            title="Staff Meeting Tomorrow",
            message="All teachers assemble at 3 PM.",
            audience=Notice.Audience.TEACHERS,
            is_published=True,
        )
        Notice.objects.create(
            institute=self.institute,
            academic_year=self.year,
            title="Parents Fee Reminder",
            message="Should stay hidden on teacher dashboard.",
            audience=Notice.Audience.STUDENTS_PARENTS,
            is_published=True,
        )

    def test_teacher_with_fees_permission_gets_dedicated_zero_finance_dashboard(self):
        self.client.force_login(self.teacher)
        resp = self.client.get(reverse("institute_admin:dashboard"))
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "institute_admin/teacher_dashboard.html")

        # Must NOT leak any school finance data or admin finance cards
        self.assertNotContains(resp, "Collection Overview")
        self.assertNotContains(resp, "Pending Fee Follow-Up")
        self.assertNotContains(resp, "TODAY COLLECTION")
        self.assertNotContains(resp, "PENDING DUE")
        self.assertNotContains(resp, "987654")
        self.assertNotIn("invoice_amount", resp.context)
        self.assertNotIn("due_invoice_rows", resp.context)

        # Must contain focused teaching information scoped to assigned division 5-A
        self.assertContains(resp, "Rameshwar")
        self.assertContains(resp, "5-A")
        self.assertNotContains(resp, "5-B")
        self.assertEqual(resp.context["unique_student_count"], 1)
        self.assertContains(resp, "Chapter 4 Worksheet")
        self.assertContains(resp, "Unit Test 1")
        self.assertNotContains(resp, "Recent Class Tests")
        self.assertNotContains(resp, "Quick Quiz")
        self.assertContains(resp, "Aarav Sharma")  # Today's birthday in 5-A
        self.assertContains(resp, "Staff Meeting Tomorrow")
        self.assertNotContains(resp, "Parents Fee Reminder")
        self.assertIsNone(resp.context["health_summary"])

        # Mark attendance -> status flips to Marked 100%
        Attendance.objects.create(
            student=self.student,
            academic_session=self.stu_session,
            batch=self.batch_assigned,
            date=self.today,
            status=Attendance.Status.PRESENT,
            marked_by=self.teacher,
        )
        resp2 = self.client.get(reverse("institute_admin:dashboard"))
        self.assertEqual(resp2.context["today_present_count"], 1)
        self.assertEqual(resp2.context["unmarked_divisions_count"], 0)
        self.assertContains(resp2, "Marked 100%")

    def test_teacher_health_strip_only_shown_with_health_permission(self):
        save_user_access_profile(
            institute=self.institute,
            target_user=self.teacher,
            actor=self.admin,
            custom_role=self.teacher_role,
            is_master_admin=False,
            override_role_features=True,
            granted_features=[
                "academics.is_teacher",
                "academics.attendance_view",
                "academics.classes_view",
                "students.health_view",
            ],
            job_title="Teacher",
        )
        self.client.force_login(self.teacher)
        resp = self.client.get(reverse("institute_admin:dashboard"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Height &amp; Weight Records")
        # Quick actions must NOT link to unauthorized homework_create
        urls = [a["url"] for a in resp.context["quick_actions"]]
        self.assertNotIn(reverse("institute_admin:homework_create"), urls)
        # No 403 on any quick action link
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 200)

    def test_master_admin_keeps_existing_finance_dashboard(self):
        self.client.force_login(self.admin)
        resp = self.client.get(reverse("institute_admin:dashboard"))
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "institute_admin/dashboard.html")
        self.assertContains(resp, "Collection Overview")
        self.assertContains(resp, "Pending Fee Follow-Up")
