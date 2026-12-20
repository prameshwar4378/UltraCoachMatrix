from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.db import connection
from django.urls import reverse
from django.utils import timezone

from institute_admin.models import AcademicYear, Batch, Course
from institute_admin.student_search import (
    _get_cache_version,
    invalidate_student_search_index,
    search_students,
)
from permissions.service import save_user_access_profile
from student_parent.models import (
    GuardianProfile,
    StudentAcademicSession,
    StudentEnrollment,
    StudentProfile,
)
from super_admin.models import (
    Institute,
    InstituteSubscription,
    UserAccessProfile,
    UserProfile,
)


class GlobalStudentSearchTests(TestCase):
    def setUp(self):
        cache.clear()
        self.institute = Institute.objects.create(
            name="Apex Academy",
            code="apex-academy",
            institute_type=Institute.InstituteType.SCHOOL,
            status=Institute.Status.ACTIVE,
        )
        self.other_institute = Institute.objects.create(
            name="Other Academy",
            code="other-academy",
            institute_type=Institute.InstituteType.SCHOOL,
            status=Institute.Status.ACTIVE,
        )
        for inst in (self.institute, self.other_institute):
            InstituteSubscription.objects.create(
                institute=inst,
                plan=InstituteSubscription.Plan.PREMIUM,
                starts_on=date.today() - timedelta(days=5),
                ends_on=date.today() + timedelta(days=360),
            )

        self.year_2026 = AcademicYear.objects.create(
            institute=self.institute,
            name="2026-27",
            start_date=date(2026, 4, 1),
            end_date=date(2027, 3, 31),
            is_active=True,
        )
        self.year_2027 = AcademicYear.objects.create(
            institute=self.institute,
            name="2027-28",
            start_date=date(2027, 4, 1),
            end_date=date(2028, 3, 31),
            is_active=False,
        )
        self.other_year = AcademicYear.objects.create(
            institute=self.other_institute,
            name="2026-27",
            start_date=date(2026, 4, 1),
            end_date=date(2027, 3, 31),
            is_active=True,
        )

        self.course = Course.objects.create(
            institute=self.institute,
            academic_year=self.year_2026,
            name="Std 10",
            fee_amount=Decimal("12000.00"),
            is_active=True,
        )
        self.batch = Batch.objects.create(
            institute=self.institute,
            academic_year=self.year_2026,
            name="Division A",
            is_active=True,
        )
        self.batch.courses.add(self.course)

        self.admin_user = User.objects.create_user(
            username="apex-admin",
            password="Password123!",
            first_name="Admin",
            last_name="User",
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

        self.student_user = User.objects.create_user(
            username="aarav-sharma",
            password="Password123!",
            first_name="Aarav",
            last_name="Sharma",
        )
        UserProfile.objects.create(
            user=self.student_user,
            institute=self.institute,
            role=UserProfile.Role.STUDENT_PARENT,
            phone="9876543210",
        )
        self.student = StudentProfile.objects.create(
            institute=self.institute,
            academic_year=self.year_2026,
            user=self.student_user,
            admission_number="APX-2026-0001",
            middle_name="Rajesh",
            roll_number="12",
            is_active=True,
        )
        self.guardian = GuardianProfile.objects.create(
            student=self.student,
            name="Rajesh Sharma",
            relation="Father",
            phone="9123456789",
            is_primary=True,
        )
        self.session_2026 = StudentAcademicSession.objects.create(
            institute=self.institute,
            student=self.student,
            academic_year=self.year_2026,
            admission_number="APX-2026-0001",
            status=StudentAcademicSession.Status.ACTIVE,
        )
        StudentEnrollment.objects.create(
            student=self.student,
            academic_session=self.session_2026,
            batch=self.batch,
            status=StudentEnrollment.Status.ACTIVE,
        )
        StudentAcademicSession.objects.create(
            institute=self.institute,
            student=self.student,
            academic_year=self.year_2027,
            admission_number="APX-2027-0001",
            status=StudentAcademicSession.Status.ACTIVE,
        )

        # Student in another institute must never leak into search results
        other_user = User.objects.create_user(
            username="other-aarav",
            password="Password123!",
            first_name="Aarav",
            last_name="Other",
        )
        UserProfile.objects.create(
            user=other_user,
            institute=self.other_institute,
            role=UserProfile.Role.STUDENT_PARENT,
        )
        other_student = StudentProfile.objects.create(
            institute=self.other_institute,
            academic_year=self.other_year,
            user=other_user,
            admission_number="OTH-2026-0001",
            is_active=True,
        )
        StudentAcademicSession.objects.create(
            institute=self.other_institute,
            student=other_student,
            academic_year=self.other_year,
            admission_number="OTH-2026-0001",
            status=StudentAcademicSession.Status.ACTIVE,
        )

    def tearDown(self):
        cache.clear()
        super().tearDown()

    def _login_as(self, user):
        self.client.force_login(user)
        session = self.client.session
        session["academic_year_id"] = self.year_2026.pk
        session.save()

    def test_navbar_search_rendered_only_for_permitted_users(self):
        self._login_as(self.admin_user)
        admin_resp = self.client.get(reverse("institute_admin:dashboard"))
        self.assertEqual(admin_resp.status_code, 200)
        self.assertContains(admin_resp, 'id="ucmHeaderStudentSearch"')
        self.assertContains(admin_resp, reverse("institute_admin:student_quick_search"))
        self.assertContains(admin_resp, 'id="ucmMobileStudentSearchToggle"')
        self.assertContains(admin_resp, 'id="ucmMobileStudentSearchClose"')
        self.assertContains(admin_resp, 'bi-arrow-left')

        restricted_staff = User.objects.create_user(username="notices-only", password="Password123!")
        UserProfile.objects.create(
            user=restricted_staff,
            institute=self.institute,
            role=UserProfile.Role.ACCOUNTANT,
        )
        save_user_access_profile(
            institute=self.institute,
            target_user=restricted_staff,
            actor=self.admin_user,
            is_master_admin=False,
            override_role_features=True,
            granted_features=["operations.notices_view"],
        )
        self._login_as(restricted_staff)
        staff_dash = self.client.get(reverse("institute_admin:dashboard"))
        self.assertEqual(staff_dash.status_code, 200)
        self.assertNotContains(staff_dash, 'id="ucmHeaderStudentSearch"')

        forbidden_api = self.client.get(reverse("institute_admin:student_quick_search"), {"q": "Aarav"})
        self.assertEqual(forbidden_api.status_code, 403)

    def test_fee_clerk_receives_only_fee_url_and_no_directory_url(self):
        fee_clerk = User.objects.create_user(username="fee-clerk", password="Password123!")
        UserProfile.objects.create(
            user=fee_clerk,
            institute=self.institute,
            role=UserProfile.Role.ACCOUNTANT,
        )
        save_user_access_profile(
            institute=self.institute,
            target_user=fee_clerk,
            actor=self.admin_user,
            is_master_admin=False,
            override_role_features=True,
            granted_features=["fees.collect"],
        )
        self._login_as(fee_clerk)

        resp = self.client.get(reverse("institute_admin:student_quick_search"), {"q": "Aarav"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Cache-Control"], "private, no-store")
        payload = resp.json()
        self.assertEqual(len(payload["results"]), 1)
        row = payload["results"][0]
        self.assertEqual(row["profile_url"], "")
        self.assertEqual(row["collect_fee_url"], reverse("institute_admin:student_receive_fee", args=[self.student.pk]))
        self.assertEqual(row["primary_url"], row["collect_fee_url"])
        self.assertEqual(payload["view_all_url"], "")

    def test_quick_search_matches_name_middle_skip_roll_guardian_phone_and_cross_tenant_isolation(self):
        self._login_as(self.admin_user)
        url = reverse("institute_admin:student_quick_search")

        for query in ("Aarav Sharma", "APX-2026-0001", "9123456789", "Rajesh", "Division A", "12"):
            resp = self.client.get(url, {"q": query, "academic_year": self.year_2026.pk})
            self.assertEqual(resp.status_code, 200)
            results = resp.json()["results"]
            self.assertEqual(len(results), 1, f"Failed for query={query}")
            self.assertEqual(results[0]["id"], self.student.pk)
            self.assertEqual(results[0]["admission_number"], "APX-2026-0001")
            self.assertIn("Std 10 - Division A", results[0]["class_division"])
            self.assertEqual(results[0]["profile_url"], reverse("institute_admin:student_dashboard", args=[self.student.pk]))
            self.assertEqual(results[0]["collect_fee_url"], reverse("institute_admin:student_receive_fee", args=[self.student.pk]))

        # Other institute query returns 0
        other_resp = self.client.get(url, {"q": "OTH-2026-0001"})
        self.assertEqual(other_resp.status_code, 200)
        self.assertEqual(other_resp.json()["results"], [])

        # Short query returns empty gracefully
        short_resp = self.client.get(url, {"q": "A"})
        self.assertEqual(short_resp.status_code, 200)
        self.assertEqual(short_resp.json()["results"], [])

    def test_indexed_search_handles_1500_students_with_ranking_and_cached_queries(self):
        total_bulk = 1500
        users = [
            User(
                username=f"bulk-stud-{idx:04d}",
                first_name="Bulk",
                last_name=f"Learner {idx:04d}",
            )
            for idx in range(1, total_bulk + 1)
        ]
        User.objects.bulk_create(users)
        created_users = list(User.objects.filter(username__startswith="bulk-stud-").order_by("username"))
        UserProfile.objects.bulk_create(
            [
                UserProfile(
                    user=u,
                    institute=self.institute,
                    role=UserProfile.Role.STUDENT_PARENT,
                )
                for u in created_users
            ]
        )
        profiles = [
            StudentProfile(
                institute=self.institute,
                user=u,
                academic_year=self.year_2026,
                admission_number=f"BULK-2026-{idx:04d}",
                roll_number=str(idx),
                is_active=True,
            )
            for idx, u in enumerate(created_users, start=1)
        ]
        StudentProfile.objects.bulk_create(profiles)
        created_profiles = list(
            StudentProfile.objects.filter(admission_number__startswith="BULK-2026-").order_by("admission_number")
        )
        StudentAcademicSession.objects.bulk_create(
            [
                StudentAcademicSession(
                    institute=self.institute,
                    student=p,
                    academic_year=self.year_2026,
                    admission_number=p.admission_number,
                    status=StudentAcademicSession.Status.ACTIVE,
                )
                for p in created_profiles
            ]
        )

        # Warm the cache with 1,501 students
        warm = search_students(
            self.institute.pk,
            query="BULK-2026-1499",
            academic_year_id=self.year_2026.pk,
            limit=12,
            use_cache=True,
        )
        self.assertEqual(warm["items"][0]["admission_number"], "BULK-2026-1499")

        # Repeated search must use cached index + lightweight count/max fingerprint (<= 2 SQL queries!)
        with CaptureQueriesContext(connection) as ctx:
            hit = search_students(
                self.institute.pk,
                query="BULK-2026-07",
                academic_year_id=self.year_2026.pk,
                limit=12,
                use_cache=True,
            )
        self.assertLessEqual(len(ctx), 2)
        self.assertEqual(len(hit["items"]), 12)
        self.assertGreater(hit["total_matches"], 12)
        self.assertTrue(hit["has_more"])

        # Exact admission match ranks #1 even when partial matches exist
        exact = search_students(
            self.institute.pk,
            query="BULK-2026-0010",
            academic_year_id=self.year_2026.pk,
            limit=12,
            use_cache=True,
        )
        self.assertEqual(exact["items"][0]["admission_number"], "BULK-2026-0010")

    def test_signals_invalidate_index_on_profile_and_guardian_edit_but_ignore_last_login(self):
        v_before = _get_cache_version(self.institute.pk, self.year_2026.pk)

        # Login timestamp update must NOT churn search index
        self.student_user.last_login = timezone.now()
        self.student_user.save(update_fields=["last_login"])
        self.assertEqual(_get_cache_version(self.institute.pk, self.year_2026.pk), v_before)

        # Profile middle name edit MUST invalidate search index
        self.student.middle_name = "Vikram"
        self.student.save(update_fields=["middle_name"])
        v_after_student = _get_cache_version(self.institute.pk, self.year_2026.pk)
        self.assertGreater(v_after_student, v_before)

        # Guardian edit MUST invalidate search index
        self.guardian.name = "Vikramguardian Sharma"
        self.guardian.save(update_fields=["name"])
        self.assertGreater(_get_cache_version(self.institute.pk, self.year_2026.pk), v_after_student)

        updated = search_students(
            self.institute.pk,
            query="Vikramguardian",
            academic_year_id=self.year_2026.pk,
            use_cache=True,
        )
        self.assertEqual(len(updated["items"]), 1)
        self.assertEqual(updated["items"][0]["id"], self.student.pk)
