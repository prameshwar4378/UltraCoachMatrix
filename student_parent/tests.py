from datetime import date
from decimal import Decimal
import json

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.utils import timezone

from institute_admin.models import AcademicYear, Batch, Course, Notice, NoticeRead
from super_admin.mobile_auth import create_access_token
from super_admin.models import Institute, UserProfile
from teacher.models import (
    Attendance,
    Exam,
    ExamAttempt,
    ExamAttemptActivity,
    ExamAttemptUpload,
    ExamQuestion,
    ExamQuestionOption,
    ExamResult,
    Homework,
)

from .models import PushNotification, StudentAcademicSession, StudentDocument, StudentEnrollment, StudentProfile, UserDevice
from .notifications import notify_result_declared


class StudentFullNameTests(TestCase):
    def test_student_get_full_name_includes_middle_name_between_first_and_last(self):
        institute = Institute.objects.create(name="Name Institute", code="name-inst")
        user = User.objects.create_user(
            username="name-student",
            first_name="Krisha",
            last_name="Kulkarni",
        )
        StudentProfile.objects.create(
            institute=institute,
            user=user,
            admission_number="NAME-001",
            middle_name="Ambadas",
            father_name="Rajesh",
        )

        self.assertEqual(user.get_full_name(), "Krisha Ambadas Kulkarni")

    def test_student_get_full_name_falls_back_to_father_name(self):
        institute = Institute.objects.create(name="Father Name Institute", code="father-name-inst")
        user = User.objects.create_user(
            username="father-name-student",
            first_name="Aarav",
            last_name="Sharma",
        )
        StudentProfile.objects.create(
            institute=institute,
            user=user,
            admission_number="NAME-002",
            father_name="Rajesh",
        )

        self.assertEqual(user.get_full_name(), "Aarav Rajesh Sharma")

    def test_non_student_get_full_name_stays_first_and_last_name(self):
        user = User.objects.create_user(
            username="name-teacher",
            first_name="Priya",
            last_name="Deshmukh",
        )

        self.assertEqual(user.get_full_name(), "Priya Deshmukh")


class MobileHomeworkPlannerTests(TestCase):
    def setUp(self):
        self.institute = Institute.objects.create(name="Demo Institute", code="demo")
        self.user = User.objects.create_user(
            username="student",
            password="password",
            first_name="Demo",
            last_name="Student",
        )
        UserProfile.objects.create(
            user=self.user,
            institute=self.institute,
            role=UserProfile.Role.STUDENT_PARENT,
        )
        self.student = StudentProfile.objects.create(
            institute=self.institute,
            user=self.user,
            admission_number="ADM-001",
        )
        self.academic_year = AcademicYear.objects.create(
            institute=self.institute,
            name="2026-27",
            start_date=date(2026, 4, 1),
            end_date=date(2027, 3, 31),
        )
        self.math = Course.objects.create(
            institute=self.institute,
            academic_year=self.academic_year,
            name="Mathematics",
            fee_amount=Decimal("1000.00"),
        )
        self.science = Course.objects.create(
            institute=self.institute,
            academic_year=self.academic_year,
            name="Science",
            fee_amount=Decimal("1000.00"),
        )
        self.batch = Batch.objects.create(
            institute=self.institute,
            academic_year=self.academic_year,
            name="Morning",
        )
        self.batch.courses.add(self.math, self.science)
        self.session = StudentAcademicSession.objects.create(
            institute=self.institute,
            student=self.student,
            academic_year=self.academic_year,
            admission_number="ADM-001",
        )
        enrollment = StudentEnrollment.objects.create(
            student=self.student,
            academic_session=self.session,
            batch=self.batch,
        )
        enrollment.courses.add(self.math, self.science)
        Homework.objects.create(
            batch=self.batch,
            course=self.math,
            title="Algebra practice",
            instructions="Complete exercise 4A.",
            due_date=date(2026, 6, 1),
        )
        Homework.objects.create(
            batch=self.batch,
            course=self.science,
            title="Lab reading",
            instructions="Read chapter 2.",
            due_date=date(2026, 6, 2),
        )
        Attendance.objects.create(
            academic_session=self.session,
            batch=self.batch,
            date=date(2026, 5, 29),
            status=Attendance.Status.PRESENT,
            note="On time",
        )
        Attendance.objects.create(
            academic_session=self.session,
            batch=self.batch,
            date=date(2026, 5, 30),
            status=Attendance.Status.LATE,
            note="Traffic",
        )
        Attendance.objects.create(
            academic_session=self.session,
            batch=self.batch,
            date=date(2026, 5, 31),
            status=Attendance.Status.ABSENT,
            note="Leave",
        )
        self.notice = Notice.objects.create(
            institute=self.institute,
            title="Exam circular",
            message="<p>Math exam starts next week.</p>",
            audience=Notice.Audience.STUDENTS_PARENTS,
            category=Notice.Category.EXAM,
            priority=Notice.Priority.IMPORTANT,
            pin_on_top=True,
        )
        self.batch_notice = Notice.objects.create(
            institute=self.institute,
            title="Batch timing update",
            message="Morning batch starts at 8 AM.",
            audience=Notice.Audience.STUDENTS_PARENTS,
            category=Notice.Category.GENERAL,
            priority=Notice.Priority.NORMAL,
        )
        self.batch_notice.target_batches.add(self.batch)

    def auth_headers(self):
        return {"HTTP_AUTHORIZATION": f"Bearer {create_access_token(self.user)}"}

    def test_mobile_homework_planner_groups_subject_wise_with_batch(self):
        response = self.client.get("/api/mobile/homework/", **self.auth_headers())

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["summary"]["homework_count"], 2)
        self.assertEqual(data["summary"]["subject_count"], 2)
        math_group = next(group for group in data["subject_wise"] if group["name"] == "Mathematics")
        self.assertEqual(math_group["items"][0]["batch"]["name"], "Morning")
        self.assertEqual(math_group["items"][0]["title"], "Algebra practice")
        self.assertIn("/api/mobile/homework/document/download/", data["document_download_url"])

    def test_mobile_homework_defaults_to_one_active_academic_session(self):
        next_year = AcademicYear.objects.create(
            institute=self.institute,
            name="2027-28",
            start_date=date(2027, 4, 1),
            end_date=date(2028, 3, 31),
        )
        next_course = Course.objects.create(
            institute=self.institute,
            academic_year=next_year,
            name="Mathematics",
            fee_amount=Decimal("1000.00"),
        )
        next_batch = Batch.objects.create(
            institute=self.institute,
            academic_year=next_year,
            name="Evening",
        )
        next_batch.courses.add(next_course)
        next_session = StudentAcademicSession.objects.create(
            institute=self.institute,
            student=self.student,
            academic_year=next_year,
            admission_number="ADM-001-27",
        )
        next_enrollment = StudentEnrollment.objects.create(
            student=self.student,
            academic_session=next_session,
            batch=next_batch,
        )
        next_enrollment.courses.add(next_course)
        Homework.objects.create(
            batch=next_batch,
            course=next_course,
            title="Next session homework",
            instructions="Do not mix with old session homework.",
            due_date=date(2027, 6, 1),
        )

        default_response = self.client.get("/api/mobile/homework/", **self.auth_headers())
        selected_response = self.client.get(
            f"/api/mobile/homework/?academic_session_id={self.session.pk}",
            **self.auth_headers(),
        )

        default_titles = [item["title"] for item in default_response.json()["homework"]]
        selected_titles = [item["title"] for item in selected_response.json()["homework"]]
        self.assertEqual(default_titles, ["Next session homework"])
        self.assertEqual(set(selected_titles), {"Algebra practice", "Lab reading"})

    def test_mobile_homework_document_download_returns_html(self):
        response = self.client.get(
            "/api/mobile/homework/document/download/",
            **self.auth_headers(),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/html")
        self.assertIn("homework-planner-ADM-001.html", response["Content-Disposition"])
        html = response.content.decode()
        self.assertIn("Homework Planner", html)
        self.assertIn("Algebra practice", html)

    def test_known_student_document_url_is_tenant_protected(self):
        other_institute = Institute.objects.create(name="Other Institute", code="other-demo")
        other_user = User.objects.create_user(username="other-student", password="password")
        UserProfile.objects.create(
            user=other_user,
            institute=other_institute,
            role=UserProfile.Role.STUDENT_PARENT,
        )
        StudentProfile.objects.create(
            institute=other_institute,
            user=other_user,
            admission_number="OTH-001",
        )
        document = StudentDocument.objects.create(
            student=self.student,
            title="Aadhaar",
            document_type=StudentDocument.DocumentType.AADHAAR,
            file=SimpleUploadedFile("aadhaar.txt", b"private-id", content_type="text/plain"),
        )

        blocked = self.client.get(document.file.url, HTTP_AUTHORIZATION=f"Bearer {create_access_token(other_user)}")
        allowed = self.client.get(document.file.url, **self.auth_headers())

        self.assertEqual(blocked.status_code, 404)
        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(b"".join(allowed.streaming_content), b"private-id")

    def test_mobile_attendance_returns_summary_and_records(self):
        response = self.client.get(
            "/api/mobile/attendance/?date_from=2026-05-01&date_to=2026-05-31",
            **self.auth_headers(),
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["summary"]["total_count"], 3)
        self.assertEqual(data["summary"]["present_count"], 1)
        self.assertEqual(data["summary"]["late_count"], 1)
        self.assertEqual(data["summary"]["absent_count"], 1)
        self.assertEqual(data["summary"]["attendance_rate"], 66.7)
        self.assertEqual(data["records"][0]["status"], Attendance.Status.ABSENT)
        self.assertEqual(data["batch_wise"][0]["name"], "Morning")

    def test_mobile_attendance_supports_status_filter(self):
        response = self.client.get(
            "/api/mobile/attendance/?date_from=2026-05-01&date_to=2026-05-31&status=LATE",
            **self.auth_headers(),
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["summary"]["total_count"], 1)
        self.assertEqual(data["records"][0]["note"], "Traffic")

    def test_mobile_attendance_requires_valid_token(self):
        response = self.client.get("/api/mobile/attendance/")

        self.assertEqual(response.status_code, 401)

    def test_mobile_bootstrap_returns_compact_dashboard_payload(self):
        for index in range(10):
            Homework.objects.create(
                batch=self.batch,
                course=self.math,
                title=f"Extra homework {index}",
                instructions="Short dashboard item.",
                due_date=date(2026, 6, 10),
            )

        response = self.client.get(
            "/api/mobile/bootstrap/",
            **self.auth_headers(),
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(
            set(data),
            {
                "profile",
                "dashboard_summary",
                "recent_attendance",
                "fee_summary",
                "recent_homework",
                "notices",
                "upcoming_exams",
            },
        )
        self.assertEqual(data["profile"]["active_session"]["id"], self.session.pk)
        self.assertEqual(data["recent_homework"]["summary"]["homework_count"], 12)
        self.assertLessEqual(len(data["recent_homework"]["homework"]), 8)
        self.assertLessEqual(len(data["recent_attendance"]["records"]), 10)
        self.assertLessEqual(len(data["notices"]["notices"]), 8)
        self.assertLessEqual(len(data["upcoming_exams"]["exams"]), 8)
        self.assertLess(len(response.content), 150 * 1024)

    def test_mobile_bootstrap_requires_valid_token(self):
        response = self.client.get("/api/mobile/bootstrap/")

        self.assertEqual(response.status_code, 401)

    def test_student_exam_list_shows_result_pending_when_teacher_hides_results(self):
        exam = Exam.objects.create(
            academic_year=self.academic_year,
            batch=self.batch,
            course=self.math,
            title="Hidden Result Exam",
            exam_date=date(2026, 6, 10),
            total_marks=10,
            is_published=True,
            show_result_after_submit=False,
        )
        ExamAttempt.objects.create(
            exam=exam,
            academic_session=self.session,
            student=self.student,
            submitted_at=timezone.now(),
            score=8,
            total_marks=10,
        )
        self.client.login(username="student", password="password")

        response = self.client.get(f"/student/exams/?academic_session_id={self.session.pk}")

        self.assertContains(response, "Result pending")
        self.assertNotContains(response, ">Result</a>")

    def test_mobile_exam_api_lists_starts_and_submits_attempt_with_activity(self):
        exam = Exam.objects.create(
            academic_year=self.academic_year,
            batch=self.batch,
            course=self.math,
            title="Mobile MCQ Exam",
            exam_date=date(2026, 6, 11),
            total_marks=1,
            duration_minutes=30,
            is_published=True,
            show_result_after_submit=False,
        )
        question = ExamQuestion.objects.create(exam=exam, text="2 + 2 equals?", marks=1, order=1)
        ExamQuestionOption.objects.create(question=question, text="3", order=1)
        correct_option = ExamQuestionOption.objects.create(question=question, text="4", order=2, is_correct=True)
        ExamQuestionOption.objects.create(question=question, text="5", order=3)
        ExamQuestionOption.objects.create(question=question, text="6", order=4)

        listing = self.client.get(
            f"/api/mobile/exams/?academic_session_id={self.session.pk}",
            **self.auth_headers(),
        )

        self.assertEqual(listing.status_code, 200)
        listing_data = listing.json()
        self.assertEqual(listing_data["summary"]["exam_count"], 1)
        self.assertEqual(listing_data["exams"][0]["title"], "Mobile MCQ Exam")
        self.assertTrue(listing_data["exams"][0]["allow_rough_work_uploads"])

        started = self.client.post(
            f"/api/mobile/exams/{exam.pk}/start/",
            data={},
            content_type="application/json",
            **self.auth_headers(),
        )

        self.assertEqual(started.status_code, 200)
        start_data = started.json()
        attempt_id = start_data["attempt"]["id"]
        self.assertEqual(start_data["questions"][0]["options"][1]["text"], "4")
        self.assertNotIn("is_correct", start_data["questions"][0]["options"][1])

        upload = self.client.post(
            f"/api/mobile/exam-attempts/{attempt_id}/rough-work/",
            data={
                "question_id": str(question.pk),
                "image": SimpleUploadedFile("rough.png", b"rough-work", content_type="image/png"),
            },
            **self.auth_headers(),
        )

        self.assertEqual(upload.status_code, 201)
        upload_data = upload.json()
        upload_id = upload_data["id"]
        self.assertEqual(upload_data["question_id"], question.pk)
        self.assertTrue(upload_data["image_url"])
        self.assertEqual(ExamAttemptUpload.objects.filter(attempt_id=attempt_id, question=question).count(), 1)

        resumed = self.client.post(
            f"/api/mobile/exams/{exam.pk}/start/",
            data={},
            content_type="application/json",
            **self.auth_headers(),
        )
        self.assertEqual(resumed.status_code, 200)
        self.assertEqual(resumed.json()["questions"][0]["rough_work_uploads"][0]["id"], upload_id)

        delete_response = self.client.delete(
            f"/api/mobile/exam-attempts/{attempt_id}/rough-work/{upload_id}/",
            **self.auth_headers(),
        )
        self.assertEqual(delete_response.status_code, 200)
        self.assertFalse(ExamAttemptUpload.objects.filter(pk=upload_id).exists())

        second_upload = self.client.post(
            f"/api/mobile/exam-attempts/{attempt_id}/rough-work/",
            data={
                "question_id": str(question.pk),
                "image": SimpleUploadedFile("rough-again.png", b"rough-work", content_type="image/png"),
            },
            **self.auth_headers(),
        )

        self.assertEqual(second_upload.status_code, 201)
        second_upload_id = second_upload.json()["id"]

        submitted = self.client.post(
            f"/api/mobile/exam-attempts/{attempt_id}/submit/",
            data=json.dumps(
                {
                    "answers": [
                        {"question_id": question.pk, "option_id": correct_option.pk},
                    ],
                    "activities": [
                        {
                            "event_type": "app_backgrounded",
                            "detail": "Student left exam screen",
                            "occurred_at": timezone.now().isoformat(),
                        }
                    ],
                }
            ),
            content_type="application/json",
            **self.auth_headers(),
        )

        self.assertEqual(submitted.status_code, 200)
        submit_data = submitted.json()
        self.assertEqual(submit_data["attempt"]["score"], "1")
        self.assertFalse(submit_data["attempt"]["can_view_result"])
        self.assertEqual(ExamAttemptActivity.objects.filter(attempt_id=attempt_id).count(), 1)

        blocked_delete = self.client.delete(
            f"/api/mobile/exam-attempts/{attempt_id}/rough-work/{second_upload_id}/",
            **self.auth_headers(),
        )
        self.assertEqual(blocked_delete.status_code, 400)
        self.assertTrue(ExamAttemptUpload.objects.filter(pk=second_upload_id).exists())

        hidden_result = self.client.get(
            f"/api/mobile/exam-attempts/{attempt_id}/result/",
            **self.auth_headers(),
        )
        self.assertEqual(hidden_result.status_code, 403)

        exam.show_result_after_submit = True
        exam.save(update_fields=["show_result_after_submit"])
        published_result = self.client.get(
            f"/api/mobile/exam-attempts/{attempt_id}/result/",
            **self.auth_headers(),
        )

        self.assertEqual(published_result.status_code, 200)
        result_data = published_result.json()
        self.assertEqual(result_data["attempt"]["score"], "1.00")
        self.assertEqual(result_data["questions"][0]["selected_option_id"], correct_option.pk)
        self.assertEqual(result_data["questions"][0]["correct_option_id"], correct_option.pk)
        self.assertTrue(result_data["questions"][0]["is_correct"])

    def test_mobile_exam_rough_work_upload_respects_exam_setting(self):
        exam = Exam.objects.create(
            academic_year=self.academic_year,
            batch=self.batch,
            course=self.math,
            title="No Upload Exam",
            exam_date=date(2026, 6, 11),
            total_marks=1,
            duration_minutes=30,
            is_published=True,
            allow_rough_work_uploads=False,
        )
        ExamQuestion.objects.create(exam=exam, text="Question", marks=1, order=1)

        started = self.client.post(
            f"/api/mobile/exams/{exam.pk}/start/",
            data={},
            content_type="application/json",
            **self.auth_headers(),
        )
        attempt_id = started.json()["attempt"]["id"]

        upload = self.client.post(
            f"/api/mobile/exam-attempts/{attempt_id}/rough-work/",
            data={"image": SimpleUploadedFile("rough.png", b"rough-work", content_type="image/png")},
            **self.auth_headers(),
        )

        self.assertEqual(upload.status_code, 403)
        self.assertFalse(ExamAttemptUpload.objects.filter(attempt_id=attempt_id).exists())

    def test_mobile_exam_start_is_csrf_exempt_for_token_auth(self):
        exam = Exam.objects.create(
            academic_year=self.academic_year,
            batch=self.batch,
            course=self.math,
            title="CSRF Safe Exam",
            exam_date=date(2026, 6, 12),
            total_marks=0,
            duration_minutes=30,
            is_published=True,
        )
        csrf_client = Client(enforce_csrf_checks=True)

        response = csrf_client.post(
            f"/api/mobile/exams/{exam.pk}/start/",
            data={},
            content_type="application/json",
            **self.auth_headers(),
        )

        self.assertEqual(response.status_code, 200)

    def test_mobile_exam_start_uses_exam_year_even_when_student_has_newer_session(self):
        next_year = AcademicYear.objects.create(
            institute=self.institute,
            name="2027-28",
            start_date=date(2027, 4, 1),
            end_date=date(2028, 3, 31),
        )
        next_course = Course.objects.create(
            institute=self.institute,
            academic_year=next_year,
            name="Advanced Mathematics",
            fee_amount=Decimal("1000.00"),
        )
        next_batch = Batch.objects.create(
            institute=self.institute,
            academic_year=next_year,
            name="Evening",
        )
        next_batch.courses.add(next_course)
        next_session = StudentAcademicSession.objects.create(
            institute=self.institute,
            student=self.student,
            academic_year=next_year,
            admission_number="ADM-002",
        )
        StudentEnrollment.objects.create(
            student=self.student,
            academic_session=next_session,
            batch=next_batch,
        )
        exam = Exam.objects.create(
            academic_year=self.academic_year,
            batch=self.batch,
            course=self.math,
            title="Older Session Exam",
            exam_date=date(2026, 6, 13),
            total_marks=0,
            duration_minutes=30,
            is_published=True,
        )

        response = self.client.post(
            f"/api/mobile/exams/{exam.pk}/start/",
            data=json.dumps({"academic_session_id": self.session.pk}),
            content_type="application/json",
            **self.auth_headers(),
        )

        self.assertEqual(response.status_code, 200)
        attempt = ExamAttempt.objects.get(exam=exam, student=self.student)
        self.assertEqual(attempt.academic_session, self.session)

    def test_mobile_notices_returns_targeted_active_notices(self):
        response = self.client.get("/api/mobile/notices/", **self.auth_headers())

        self.assertEqual(response.status_code, 200)
        data = response.json()
        titles = [notice["title"] for notice in data["notices"]]
        self.assertIn("Exam circular", titles)
        self.assertIn("Batch timing update", titles)
        self.assertEqual(data["summary"]["total_count"], 2)
        self.assertEqual(data["summary"]["unread_count"], 2)
        self.assertEqual(data["notices"][0]["message"], "Math exam starts next week.")

    def test_mobile_notice_mark_read_updates_unread_count(self):
        response = self.client.post(
            f"/api/mobile/notices/{self.notice.pk}/read/",
            **self.auth_headers(),
        )

        self.assertEqual(response.status_code, 200)
        listing = self.client.get("/api/mobile/notices/", **self.auth_headers())
        data = listing.json()
        read_notice = next(notice for notice in data["notices"] if notice["id"] == self.notice.pk)
        self.assertTrue(read_notice["is_read"])
        self.assertEqual(data["summary"]["unread_count"], 1)

    def test_mobile_notice_detail_uses_selected_academic_session(self):
        next_year = AcademicYear.objects.create(
            institute=self.institute,
            name="2027-28",
            start_date=date(2027, 4, 1),
            end_date=date(2028, 3, 31),
        )
        next_session = StudentAcademicSession.objects.create(
            institute=self.institute,
            student=self.student,
            academic_year=next_year,
            admission_number="ADM-001-N",
        )
        next_notice = Notice.objects.create(
            institute=self.institute,
            academic_year=next_year,
            title="Next session notice",
            message="Visible only in next session.",
            audience=Notice.Audience.STUDENTS_PARENTS,
        )

        blocked = self.client.get(
            f"/api/mobile/notices/{next_notice.pk}/?academic_session_id={self.session.pk}",
            **self.auth_headers(),
        )
        allowed = self.client.get(
            f"/api/mobile/notices/{next_notice.pk}/?academic_session_id={next_session.pk}",
            **self.auth_headers(),
        )

        self.assertEqual(blocked.status_code, 404)
        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(allowed.json()["notice"]["id"], next_notice.pk)

    def test_mobile_notice_mark_read_uses_selected_academic_session(self):
        next_year = AcademicYear.objects.create(
            institute=self.institute,
            name="2027-28",
            start_date=date(2027, 4, 1),
            end_date=date(2028, 3, 31),
        )
        next_session = StudentAcademicSession.objects.create(
            institute=self.institute,
            student=self.student,
            academic_year=next_year,
            admission_number="ADM-001-N",
        )
        next_notice = Notice.objects.create(
            institute=self.institute,
            academic_year=next_year,
            title="Next session notice",
            message="Visible only in next session.",
            audience=Notice.Audience.STUDENTS_PARENTS,
        )

        blocked = self.client.post(
            f"/api/mobile/notices/{next_notice.pk}/read/?academic_session_id={self.session.pk}",
            **self.auth_headers(),
        )
        allowed = self.client.post(
            f"/api/mobile/notices/{next_notice.pk}/read/?academic_session_id={next_session.pk}",
            **self.auth_headers(),
        )

        self.assertEqual(blocked.status_code, 404)
        self.assertEqual(allowed.status_code, 200)
        self.assertTrue(
            NoticeRead.objects.filter(
                notice=next_notice,
                user=self.user,
            ).exists()
        )

    def test_student_portal_and_mobile_apis_expose_division_with_class(self):
        exam = Exam.objects.create(
            academic_year=self.academic_year,
            batch=self.batch,
            course=self.math,
            title="Division Label Exam",
            exam_date=date(2026, 6, 12),
            total_marks=20,
            is_published=True,
        )
        expected_display = self.batch.label_with_class
        expected_class_name = self.batch.class_names_label

        self.client.login(username="student", password="password")
        web_response = self.client.get(f"/student/exams/?academic_session_id={self.session.pk}")
        self.assertContains(web_response, "<th>Division</th>", html=True)
        self.assertContains(web_response, expected_display)

        homework_data = self.client.get("/api/mobile/homework/", **self.auth_headers()).json()
        self.assertEqual(homework_data["batch_wise"][0]["name"], "Morning")
        self.assertEqual(homework_data["batch_wise"][0]["display_name"], expected_display)
        self.assertEqual(homework_data["batch_wise"][0]["class_name"], expected_class_name)

        attendance_data = self.client.get(
            "/api/mobile/attendance/?date_from=2026-05-01&date_to=2026-05-31",
            **self.auth_headers(),
        ).json()
        self.assertEqual(attendance_data["batch_wise"][0]["name"], "Morning")
        self.assertEqual(attendance_data["batch_wise"][0]["display_name"], expected_display)

        exams_data = self.client.get("/api/mobile/exams/", **self.auth_headers()).json()
        exam_item = next(item for item in exams_data["exams"] if item["id"] == exam.pk)
        self.assertEqual(exam_item["batch"]["name"], "Morning")
        self.assertEqual(exam_item["batch"]["display_name"], expected_display)

        fees_data = self.client.get("/api/mobile/fees/", **self.auth_headers()).json()
        self.assertEqual(fees_data["batch_wise"][0]["name"], "Morning")
        self.assertEqual(fees_data["batch_wise"][0]["display_name"], expected_display)

        profile_data = self.client.get("/api/mobile/profile/", **self.auth_headers()).json()
        self.assertEqual(profile_data["enrollments"][0]["batch"]["name"], "Morning")
        self.assertEqual(profile_data["enrollments"][0]["batch"]["display_name"], expected_display)

        download_response = self.client.get("/api/mobile/homework/document/download/", **self.auth_headers())
        self.assertEqual(download_response.status_code, 200)
        self.assertContains(download_response, f"<strong>Division:</strong> {expected_display}")

    def test_mobile_profile_auto_selects_today_date_range_session_over_future_session(self):
        today = date.today()
        future_year = AcademicYear.objects.create(
            institute=self.institute,
            name="Future Session",
            start_date=today.replace(year=today.year + 1),
            end_date=today.replace(year=today.year + 2),
            is_active=True,
        )
        future_session = StudentAcademicSession.objects.create(
            institute=self.institute,
            student=self.student,
            academic_year=future_year,
            admission_number="ADM-FUTURE",
        )
        self.academic_year.is_active = False
        self.academic_year.start_date = today.replace(month=1, day=1)
        self.academic_year.end_date = today.replace(month=12, day=31)
        self.academic_year.save(update_fields=["is_active", "start_date", "end_date"])

        default_resp = self.client.get("/api/mobile/profile/", **self.auth_headers())
        self.assertEqual(default_resp.status_code, 200)
        self.assertEqual(default_resp.json()["active_session"]["id"], self.session.pk)

        switched_resp = self.client.get(
            f"/api/mobile/profile/?academic_session_id={future_session.pk}",
            **self.auth_headers(),
        )
        self.assertEqual(switched_resp.status_code, 200)
        self.assertEqual(switched_resp.json()["active_session"]["id"], future_session.pk)


class MobilePushNotificationTests(TestCase):
    def setUp(self):
        self.institute = Institute.objects.create(name="Demo Institute", code="demo")
        self.user = User.objects.create_user(
            username="student",
            password="password",
            first_name="Demo",
            last_name="Student",
        )
        UserProfile.objects.create(
            user=self.user,
            institute=self.institute,
            role=UserProfile.Role.STUDENT_PARENT,
        )
        self.student = StudentProfile.objects.create(
            institute=self.institute,
            user=self.user,
            admission_number="ADM-002",
        )
        self.academic_year = AcademicYear.objects.create(
            institute=self.institute,
            name="2026-27",
            start_date=date(2026, 4, 1),
            end_date=date(2027, 3, 31),
        )
        self.batch = Batch.objects.create(
            institute=self.institute,
            academic_year=self.academic_year,
            name="Morning",
        )

    def auth_headers(self):
        return {"HTTP_AUTHORIZATION": f"Bearer {create_access_token(self.user)}"}

    def test_mobile_register_device_stores_token_for_authenticated_user(self):
        response = self.client.post(
            "/api/mobile/devices/register/",
            data='{"token":"fcm-token-1","platform":"ANDROID","device_id":"device-1"}',
            content_type="application/json",
            **self.auth_headers(),
        )

        self.assertEqual(response.status_code, 200)
        device = UserDevice.objects.get(token="fcm-token-1")
        self.assertEqual(device.user, self.user)
        self.assertEqual(device.platform, UserDevice.Platform.ANDROID)
        self.assertTrue(device.is_active)

    def test_mobile_notice_detail_returns_full_authorized_message(self):
        notice = Notice.objects.create(
            institute=self.institute,
            title="Detailed notice",
            message="Full notice body " * 500,
            is_published=True,
            push_to_app=True,
        )

        response = self.client.get(
            f"/api/mobile/notices/{notice.pk}/",
            **self.auth_headers(),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["notice"]["message"], notice.message.strip())

    def test_notification_log_is_created_for_particular_result_student(self):
        exam = Exam.objects.create(batch=self.batch, title="Unit Test", exam_date=date(2026, 6, 1))
        academic_session = StudentAcademicSession.objects.create(
            institute=self.institute,
            student=self.student,
            academic_year=self.academic_year,
            admission_number=self.student.admission_number,
        )
        attempt = ExamAttempt.objects.create(
            exam=exam,
            academic_session=academic_session,
            student=self.student,
            submitted_at=timezone.now(),
            score="88.00",
            total_marks="100.00",
        )
        result = ExamResult.objects.create(exam=exam, student=self.student, marks_obtained="88.00")

        notification = notify_result_declared(result)

        self.assertEqual(notification.user, self.user)
        self.assertEqual(notification.notification_type, PushNotification.NotificationType.RESULT_DECLARED)
        self.assertEqual(notification.status, PushNotification.Status.SKIPPED)
        self.assertEqual(notification.data["route"], "results")
        self.assertEqual(notification.data["action"], "OPEN_RESULTS")
        self.assertEqual(notification.data["attempt_id"], str(attempt.pk))
        self.assertEqual(notification.data["title"], "Result declared")
        self.assertIn("88.00", notification.data["body"])
        self.assertEqual(notification.data["notification_id"], str(notification.pk))
        self.assertEqual(PushNotification.objects.count(), 1)

    def test_notification_feed_tracks_read_state(self):
        notification = PushNotification.objects.create(
            user=self.user,
            notification_type=PushNotification.NotificationType.NOTICE,
            title="New notice",
            body="Please read this notice.",
            data={"type": "NOTICE", "notice_id": "77"},
            status=PushNotification.Status.SENT,
        )

        response = self.client.get(
            "/api/mobile/notifications/",
            **self.auth_headers(),
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["summary"]["unread_count"], 1)
        self.assertFalse(payload["notifications"][0]["is_read"])
        self.assertIsNone(payload["notifications"][0]["read_at"])

        read_response = self.client.post(
            "/api/mobile/notifications/read/",
            data=json.dumps({"notification_id": notification.pk}),
            content_type="application/json",
            **self.auth_headers(),
        )

        self.assertEqual(read_response.status_code, 200)
        notification.refresh_from_db()
        self.assertIsNotNone(notification.read_at)

    def test_system_notice_payload_can_mark_notification_read(self):
        notification = PushNotification.objects.create(
            user=self.user,
            notification_type=PushNotification.NotificationType.NOTICE,
            title="System notice",
            body="Opened from Android.",
            data={"type": "NOTICE", "notice_id": "81"},
            status=PushNotification.Status.SENT,
        )

        response = self.client.post(
            "/api/mobile/notifications/read/",
            data=json.dumps({"type": "NOTICE", "notice_id": "81"}),
            content_type="application/json",
            **self.auth_headers(),
        )

        self.assertEqual(response.status_code, 200)
        notification.refresh_from_db()
        self.assertIsNotNone(notification.read_at)
