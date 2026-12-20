from datetime import date, timedelta

from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from institute_admin.models import AcademicYear, Batch, Course, Notice
from student_parent.models import StudentAcademicSession, StudentEnrollment, StudentProfile
from super_admin.home_service import get_school_birthdays
from super_admin.models import Institute, PlatformNotification, UserAccessProfile, UserProfile


class AppHomeTests(TestCase):
    def setUp(self):
        cache.clear()
        self.today = timezone.localdate()
        self.now = timezone.now()

        self.school = Institute.objects.create(
            name="Sunrise Public School",
            code="sunrise-ps",
            institute_type=Institute.InstituteType.SCHOOL,
        )
        self.year = AcademicYear.objects.create(
            institute=self.school,
            name="2026-27",
            start_date=date(2026, 4, 1),
            end_date=date(2027, 3, 31),
            is_active=True,
        )
        self.course_5 = Course.objects.create(
            institute=self.school, academic_year=self.year, name="Class 5"
        )
        self.course_6 = Course.objects.create(
            institute=self.school, academic_year=self.year, name="Class 6"
        )
        self.batch_5a = Batch.objects.create(
            institute=self.school, academic_year=self.year, name="5A"
        )
        self.batch_5a.courses.add(self.course_5)
        self.batch_6a = Batch.objects.create(
            institute=self.school, academic_year=self.year, name="6A"
        )
        self.batch_6a.courses.add(self.course_6)

        self.other_school = Institute.objects.create(
            name="Coaching Hub",
            code="coach-hub",
            institute_type=Institute.InstituteType.COACHING_CLASSES,
        )
        self.other_year = AcademicYear.objects.create(
            institute=self.other_school,
            name="2026-27",
            start_date=date(2026, 4, 1),
            end_date=date(2027, 3, 31),
            is_active=True,
        )

        self.admin_user = User.objects.create_user(
            username="home-admin", password="pass", first_name="Priya", last_name="Admin"
        )
        UserProfile.objects.create(
            user=self.admin_user, institute=self.school, role=UserProfile.Role.INSTITUTE_ADMIN
        )
        UserAccessProfile.objects.create(user=self.admin_user, is_master_admin=True)

        self.teacher_user = User.objects.create_user(
            username="home-teacher", password="pass", first_name="Amit", last_name="Sir"
        )
        UserProfile.objects.create(
            user=self.teacher_user, institute=self.school, role=UserProfile.Role.TEACHER
        )
        self.batch_5a.teachers.add(self.teacher_user)

        self.superuser = User.objects.create_superuser(
            username="dev-super", email="dev@example.com", password="pass"
        )

    def _make_student(self, username, first_name, last_name, adm_no, dob, course, batch, *, inst=None, yr=None, is_active=True):
        inst = inst or self.school
        yr = yr or self.year
        user = User.objects.create_user(
            username=username, password="pass", first_name=first_name, last_name=last_name
        )
        UserProfile.objects.create(user=user, institute=inst, role=UserProfile.Role.STUDENT_PARENT)
        student = StudentProfile.objects.create(
            institute=inst,
            academic_year=yr,
            user=user,
            admission_number=adm_no,
            date_of_birth=dob,
            is_active=is_active,
        )
        session = StudentAcademicSession.objects.create(
            institute=inst,
            student=student,
            academic_year=yr,
            admission_number=adm_no,
            status=StudentAcademicSession.Status.ACTIVE,
        )
        if batch:
            enr = StudentEnrollment.objects.create(
                student=student,
                academic_session=session,
                batch=batch,
                status=StudentEnrollment.Status.ACTIVE,
            )
            if course:
                enr.courses.add(course)
        return student

    def test_route_url_lightweight_shell_and_website_home_button(self):
        # /app/home must NOT exist
        self.assertEqual(self.client.get("/app/home").status_code, 404)
        self.assertEqual(self.client.get("/app/home/").status_code, 404)

        # Unauthenticated redirects to login on /home/ and returns 401 on JSON API
        self.assertEqual(self.client.get("/home/").status_code, 302)
        self.assertEqual(self.client.get(reverse("app_home_data")).status_code, 401)

        self.client.force_login(self.admin_user)
        no_slash = self.client.get("/home")
        self.assertEqual(no_slash.status_code, 302)
        self.assertTrue(no_slash["Location"].endswith("/home/"))

        resp = self.client.get("/home/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Sunrise Public School")
        self.assertContains(resp, "Open Dashboard")
        self.assertContains(resp, reverse("institute_admin:dashboard"))
        self.assertContains(resp, 'data-api-url="/home/api/data/"')
        self.assertContains(resp, "ucm-home.css")
        self.assertContains(resp, "ucm-home.js")
        # Zero sidebar, search bar, or render-blocking external CDN stylesheets
        self.assertNotContains(resp, 'id="sidebar-nav"')
        self.assertNotContains(resp, "ucmHeaderStudentSearch")
        self.assertNotContains(resp, 'type="search"')
        self.assertNotContains(resp, "fonts.googleapis.com")
        self.assertNotContains(resp, "cdn.jsdelivr.net")

        # Public website navbar shows Home button linking to /home/ (not /dashboard/)
        site_resp = self.client.get(reverse("index"))
        self.assertEqual(site_resp.status_code, 200)
        self.assertContains(site_resp, 'href="/home/" class="nav-btn dashboard-btn"')
        self.assertContains(site_resp, '<span class="dashboard-label">Home</span>')
        self.assertContains(site_resp, 'href="/home/" class="mobile-action-btn dashboard"')
        self.assertNotContains(site_resp, 'href="/dashboard/"')

    def test_login_redirects_school_users_to_home_only(self):
        login_url = reverse("login")

        r_admin = self.client.post(login_url, {"username": "home-admin", "password": "pass"})
        self.assertEqual(r_admin.status_code, 302)
        self.assertEqual(r_admin["Location"], "/home/")

        self.client.logout()
        r_teacher = self.client.post(login_url, {"username": "home-teacher", "password": "pass"})
        self.assertEqual(r_teacher.status_code, 302)
        self.assertEqual(r_teacher["Location"], "/home/")
        home_t = self.client.get("/home/")
        self.assertEqual(home_t.status_code, 200)
        self.assertContains(home_t, reverse("teacher:dashboard"))

        self.client.logout()
        r_super = self.client.post(login_url, {"username": "dev-super", "password": "pass"})
        self.assertEqual(r_super.status_code, 302)
        self.assertEqual(r_super["Location"], reverse("admin:index"))

    def test_api_notifications_targeting_schedule_and_developer_panel(self):
        pdf = SimpleUploadedFile("gr.pdf", b"%PDF-1.4\n%test\n", content_type="application/pdf")
        n_all = PlatformNotification.objects.create(
            title="SSC Board Circular 2026",
            category=PlatformNotification.Category.BOARD_NOTIFICATION,
            priority=PlatformNotification.Priority.URGENT,
            summary="Important SSC timetable notice.",
            body="Detailed circular text for schools.",
            attachment=pdf,
            external_url="https://mahahsscboard.in",
            is_pinned=True,
            is_active=True,
            created_by=self.superuser,
        )
        PlatformNotification.objects.create(
            title="Admin Billing GR",
            category=PlatformNotification.Category.GOV_GR,
            target_roles=PlatformNotification.TargetRole.ADMIN_STAFF,
            is_active=True,
        )
        PlatformNotification.objects.create(
            title="Teacher Training Update",
            category=PlatformNotification.Category.PRODUCT_UPDATE,
            target_roles=PlatformNotification.TargetRole.TEACHERS,
            is_active=True,
        )
        PlatformNotification.objects.create(
            title="Coaching Only Notice",
            target_institute_type=PlatformNotification.TargetInstituteType.COACHING_CLASSES,
            is_active=True,
        )
        targeted_other = PlatformNotification.objects.create(
            title="Other Institute Private",
            is_active=True,
        )
        targeted_other.target_institutes.add(self.other_school)
        PlatformNotification.objects.create(
            title="Expired Notice",
            is_active=True,
            expires_at=self.now - timedelta(hours=1),
        )
        PlatformNotification.objects.create(
            title="Future Notice",
            is_active=True,
            publish_at=self.now + timedelta(days=2),
        )
        Notice.objects.create(
            institute=self.school,
            academic_year=self.year,
            title="Staff Meeting Tomorrow",
            message="Please gather in Hall A at 9 AM.",
            is_published=True,
        )

        data_url = reverse("app_home_data")

        self.client.force_login(self.admin_user)
        r_admin = self.client.get(data_url)
        self.assertEqual(r_admin.status_code, 200)
        admin_data = r_admin.json()
        admin_titles = [n["title"] for n in admin_data["notifications"]]
        self.assertIn("SSC Board Circular 2026", admin_titles)
        self.assertIn("Admin Billing GR", admin_titles)
        self.assertNotIn("Teacher Training Update", admin_titles)
        self.assertNotIn("Coaching Only Notice", admin_titles)
        self.assertNotIn("Other Institute Private", admin_titles)
        self.assertNotIn("Expired Notice", admin_titles)
        self.assertNotIn("Future Notice", admin_titles)
        self.assertEqual(admin_data["urgent_notification"]["title"], "SSC Board Circular 2026")
        self.assertTrue(admin_data["urgent_notification"]["pdf_url"])
        self.assertEqual(admin_data["school_notices"][0]["title"], "Staff Meeting Tomorrow")

        # Private media serves PDF to allowed user
        media_ok = self.client.get(n_all.attachment.url)
        self.assertEqual(media_ok.status_code, 200)
        media_ok.close()

        # Teacher sees broadcast + teacher-only, NOT admin-only
        self.client.force_login(self.teacher_user)
        r_teacher = self.client.get(data_url)
        self.assertEqual(r_teacher.status_code, 200)
        teacher_titles = [n["title"] for n in r_teacher.json()["notifications"]]
        self.assertIn("SSC Board Circular 2026", teacher_titles)
        self.assertIn("Teacher Training Update", teacher_titles)
        self.assertNotIn("Admin Billing GR", teacher_titles)

        # Developer panel (/admin/) lists PlatformNotification
        self.client.force_login(self.superuser)
        admin_list = self.client.get(reverse("admin:super_admin_platformnotification_changelist"))
        self.assertEqual(admin_list.status_code, 200)
        self.assertContains(admin_list, "SSC Board Circular 2026")

        if n_all.attachment:
            n_all.attachment.delete(save=False)

    def test_api_birthdays_all_students_sql_filter_wrap_and_leap_year(self):
        today_dob = date(2015, self.today.month, self.today.day)
        tom = self.today + timedelta(days=1)
        tom_dob = date(2014, tom.month, tom.day)
        soon = self.today + timedelta(days=4)
        soon_dob = date(2016, soon.month, soon.day)
        far = self.today + timedelta(days=15)
        far_dob = date(2015, far.month, far.day)

        self._make_student("bd1", "Aarav", "Today", "ADM01", today_dob, self.course_5, self.batch_5a)
        # Class 6 / 6A student (teacher assigned ONLY to 5A must STILL see 6A birthday)
        self._make_student("bd2", "Diya", "Tomorrow", "ADM02", tom_dob, self.course_6, self.batch_6a)
        self._make_student("bd3", "Kabir", "Soon", "ADM03", soon_dob, self.course_6, self.batch_6a)
        self._make_student("bd4", "Far", "Later", "ADM04", far_dob, self.course_5, self.batch_5a)
        self._make_student("bd5", "Inactive", "Kid", "ADM05", today_dob, self.course_5, self.batch_5a, is_active=False)
        self._make_student("bd6", "Other", "School", "OTH01", today_dob, None, None, inst=self.other_school, yr=self.other_year)

        self.client.force_login(self.teacher_user)
        resp = self.client.get(reverse("app_home_data"))
        self.assertEqual(resp.status_code, 200)
        bd = resp.json()["birthdays"]
        self.assertEqual([r["name"] for r in bd["today"]], ["Aarav Today"])
        self.assertEqual([r["name"] for r in bd["tomorrow"]], ["Diya Tomorrow"])
        self.assertEqual(bd["tomorrow"][0]["class_division"], "Class 6 - 6A")
        self.assertEqual([r["name"] for r in bd["upcoming"]], ["Kabir Soon"])
        self.assertEqual(bd["total_week"], 3)

        # Year-end wrap-around (Dec 30 -> Jan 2)
        self._make_student("bd_jan", "Jan", "Kid", "ADM07", date(2016, 1, 2), self.course_5, self.batch_5a)
        wrap = get_school_birthdays(self.school, self.year, today=date(2026, 12, 30), upcoming_days=7)
        self.assertTrue(any(row["name"] == "Jan Kid" for row in wrap["upcoming"]))

        # Leap year (Feb 29 celebrated on Feb 28 in non-leap year 2027)
        self._make_student("bd_leap", "Leap", "Kid", "ADM08", date(2016, 2, 29), self.course_5, self.batch_5a)
        leap = get_school_birthdays(self.school, self.year, today=date(2027, 2, 28), upcoming_days=7)
        self.assertTrue(any(row["name"] == "Leap Kid" for row in leap["today"]))

        # Cache bypass via ?refresh=1 reflects newly added birthday immediately
        self._make_student("bd_new", "Fresh", "Today", "ADM09", today_dob, self.course_5, self.batch_5a)
        refreshed = self.client.get(reverse("app_home_data") + "?refresh=1").json()["birthdays"]
        self.assertIn("Fresh Today", [r["name"] for r in refreshed["today"]])
