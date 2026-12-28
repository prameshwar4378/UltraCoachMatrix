import json
from datetime import timedelta
from decimal import Decimal
from io import BytesIO

from django.core.exceptions import ValidationError as DjangoValidationError
from django.http import HttpResponse, JsonResponse
from django.db import transaction
from django.db.models import Case, Count, IntegerField, Q, Value, When
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from rest_framework.renderers import BaseRenderer, JSONRenderer
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework import status
from rest_framework.views import APIView

from accountant.models import FeeInvoice, Payment
from institute_admin.fee_labels import (
    format_enrollment_fee_title,
    format_invoice_title_with_class,
)
from institute_admin.models import Course, NoticeRead, Subject
from report_card.models import ReportCardAssessment
from report_card.selectors import get_active_academic_year_for_request, get_teacher_accessible_assessments
from permissions import (
    get_user_access_profile,
    user_effective_feature_set,
    user_has_features,
    user_has_teacher_app_access,
    user_is_full_admin,
    user_is_teaching_faculty,
    user_role_display,
)
from student_parent.health_service import (
    build_student_health_summary,
    get_student_health_history,
    save_student_health_terms,
)
from student_parent.notifications import notify_exam_results_declared
from student_parent.models import StudentAcademicSession, StudentEnrollment, StudentHealthRecord
from ..class_test_service import bulk_save_class_test_marks
from ..models import Attendance, ClassTest, ClassTestMark, Exam, ExamAttempt, ExamQuestion, ExamQuestionAttempt, ExamQuestionOption, ExamResult, Homework, HomeworkAttachment
from ..views import build_pdf_document, pdf_rect, pdf_text, recalculate_exam_attempt, sync_exam_total_marks, teacher_attempt_percentage, teacher_students_for_batches
from .authentication import MobileBearerAuthentication
from .pagination import TeacherMobilePagination
from .permissions import IsTeacherMobileUser, TeacherAccessExceptionMixin
from .responses import api_response, list_response
from .serializers import (
    AcademicYearSerializer,
    AttemptSerializer,
    AttendanceRowSerializer,
    AttendanceSaveSerializer,
    BatchSerializer,
    ClassTestMarkRowWriteSerializer,
    ClassTestMarksSaveSerializer,
    ClassTestSerializer,
    ClassTestUpdateSerializer,
    ClassTestWriteSerializer,
    ExamUpdateSerializer,
    ExamSerializer,
    ExamWriteSerializer,
    HomeworkSerializer,
    HomeworkUpdateSerializer,
    HomeworkWriteSerializer,
    MessageSerializer,
    NoticeSerializer,
    QuestionUpdateSerializer,
    QuestionSerializer,
    QuestionWriteSerializer,
    StudentDetailSerializer,
    StudentSerializer,
    serialize_birthday_reminders,
    serialize_class_test_preview_rows,
    serialize_class_test_rows,
    serialize_today_birthdays,
    serialize_today_notices,
)
from .services import (
    assigned_batches_with_counts,
    attempts_queryset,
    exam_queryset,
    homework_queryset,
    natural_roll_sort_key,
    parse_api_date,
    question_queryset,
    submitted_attempts_queryset,
    teacher_allocated_birthday_enrollments,
    teacher_attempt_or_none,
    teacher_assigned_batches,
    teacher_exam_or_none,
    teacher_homework_or_none,
    teacher_notice_queryset,
    teacher_question_or_none,
    teacher_students_for_batch,
    teacher_today_notice_queryset,
    student_display_name,
    today_date,
)


class TeacherMobileAPIView(TeacherAccessExceptionMixin, APIView):
    authentication_classes = [MobileBearerAuthentication]
    permission_classes = [IsTeacherMobileUser]
    pagination_class = TeacherMobilePagination

    def paginate_queryset(self, queryset):
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(queryset, self.request, view=self)
        return paginator, page

    def paginated_response(self, queryset, serializer_class, **serializer_kwargs):
        paginator, page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = serializer_class(page, many=True, **serializer_kwargs)
            return paginator.get_paginated_response(serializer.data)
        serializer = serializer_class(queryset, many=True, **serializer_kwargs)
        return list_response(serializer.data)


class TeacherPdfRenderer(BaseRenderer):
    media_type = "application/pdf"
    format = "pdf"
    charset = None

    def render(self, data, accepted_media_type=None, renderer_context=None):
        if isinstance(data, (bytes, bytearray)):
            return bytes(data)
        if isinstance(data, str):
            return data.encode("utf-8")
        return json.dumps(data, default=str).encode("utf-8")


class TeacherExcelRenderer(BaseRenderer):
    media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    format = "excel"
    charset = None

    def render(self, data, accepted_media_type=None, renderer_context=None):
        if isinstance(data, (bytes, bytearray)):
            return bytes(data)
        if isinstance(data, str):
            return data.encode("utf-8")
        return json.dumps(data, default=str).encode("utf-8")


class TeacherXlsxRenderer(TeacherExcelRenderer):
    format = "xlsx"


def _forbidden_feature_response(message="You do not have permission to perform this action."):
    return api_response(
        data={"code": "permission_denied"},
        message=message,
        status_code=status.HTTP_403_FORBIDDEN,
    )


TEACHER_DASHBOARD_FEATURES = ("academics.teacher_dashboard_view",)
ALL_DIVISIONS_FEATURES = ("academics.all_divisions_view",)
STUDENT_ROSTER_FEATURES = (
    "academics.division_students_view",
    "students.view",
    "academics.attendance_view",
    "academics.attendance_mark",
    "academics.attendance_update",
    "students.health_view",
    "students.health_create",
    "students.health_edit",
    "students.health_update",
    "students.health_manage",
    "exams.class_test_view",
    "exams.class_test_create",
    "exams.class_test_marks",
)
STUDENT_PROFILE_VIEW_FEATURES = (
    "academics.division_students_view",
    "students.view",
    "students.health_view",
    "students.health_create",
    "students.health_edit",
    "students.health_update",
    "students.health_manage",
)
HEALTH_VIEW_FEATURES = (
    "students.health_view",
    "students.health_create",
    "students.health_edit",
    "students.health_update",
    "students.health_delete",
    "students.health_export",
    "students.health_manage",
)
HEALTH_CREATE_FEATURES = ("students.health_create", "students.health_manage")
HEALTH_EDIT_FEATURES = ("students.health_edit", "students.health_update", "students.health_manage")
ATTENDANCE_VIEW_FEATURES = ("academics.attendance_view", "academics.attendance_mark", "academics.attendance_update")
ATTENDANCE_MARK_FEATURES = ("academics.attendance_mark",)
ATTENDANCE_UPDATE_FEATURES = ("academics.attendance_update",)
HOMEWORK_VIEW_FEATURES = (
    "academics.homework_view",
    "academics.homework_create",
    "academics.homework_edit",
    "academics.homework_update",
    "academics.homework_delete",
    "academics.homework",
)
HOMEWORK_CREATE_FEATURES = ("academics.homework_create", "academics.homework")
HOMEWORK_EDIT_ONLY_FEATURES = ("academics.homework_edit", "academics.homework")
HOMEWORK_UPDATE_ONLY_FEATURES = ("academics.homework_update", "academics.homework")
HOMEWORK_EDIT_FEATURES = ("academics.homework_edit", "academics.homework_update", "academics.homework")
HOMEWORK_DELETE_FEATURES = ("academics.homework_delete", "academics.homework")
NOTICE_VIEW_FEATURES = ("operations.notices_view", "operations.notices_manage")
MESSAGE_SEND_FEATURES = ("operations.teacher_messages_send", "operations.notices_manage")
EXAM_VIEW_FEATURES = (
    "exams.exam_view",
    "exams.exam_create",
    "exams.exam_edit",
    "exams.exam_update",
    "exams.exam_delete",
    "exams.exam_publish",
    "exams.question_view",
    "exams.submission_view",
    "exams.result_view",
    "exams.setup",
    "exams.marks_entry",
    "exams.publish",
)
EXAM_CREATE_FEATURES = ("exams.exam_create", "exams.setup")
EXAM_EDIT_ONLY_FEATURES = ("exams.exam_edit", "exams.setup")
EXAM_UPDATE_ONLY_FEATURES = ("exams.exam_update", "exams.setup")
EXAM_EDIT_FEATURES = ("exams.exam_edit", "exams.exam_update", "exams.setup")
EXAM_DELETE_FEATURES = ("exams.exam_delete", "exams.setup")
EXAM_PUBLISH_FEATURES = ("exams.exam_publish", "exams.publish", "exams.setup")
QUESTION_VIEW_FEATURES = (
    "exams.question_view",
    "exams.question_create",
    "exams.question_edit",
    "exams.question_update",
    "exams.question_delete",
    "exams.exam_view",
    "exams.setup",
)
QUESTION_CREATE_FEATURES = ("exams.question_create", "exams.setup")
QUESTION_EDIT_ONLY_FEATURES = ("exams.question_edit", "exams.setup")
QUESTION_UPDATE_ONLY_FEATURES = ("exams.question_update", "exams.setup")
QUESTION_EDIT_FEATURES = ("exams.question_edit", "exams.question_update", "exams.setup")
QUESTION_DELETE_FEATURES = ("exams.question_delete", "exams.setup")
SUBMISSION_VIEW_FEATURES = (
    "exams.submission_view",
    "exams.submission_edit",
    "exams.submission_update",
    "exams.submission_delete",
    "exams.setup",
    "exams.marks_entry",
    "exams.publish",
)
SUBMISSION_EDIT_FEATURES = ("exams.submission_edit", "exams.marks_entry", "exams.setup")
SUBMISSION_UPDATE_FEATURES = ("exams.submission_update", "exams.marks_entry", "exams.setup")
SUBMISSION_DELETE_FEATURES = ("exams.submission_delete", "exams.setup")
RESULT_VIEW_FEATURES = ("exams.result_view", "exams.result_publish", "exams.result_update", "exams.publish", "exams.marks_entry")
RESULT_PUBLISH_FEATURES = ("exams.result_publish", "exams.publish")
RESULT_UPDATE_FEATURES = ("exams.result_update", "exams.publish")
ATTENDANCE_REPORT_VIEW_FEATURES = (
    "reports.attendance_export",
    "academics.attendance_export",
    "academics.attendance_view",
    "academics.attendance_mark",
    "reports.view",
)
ATTENDANCE_REPORT_EXPORT_FEATURES = ("reports.attendance_export", "academics.attendance_export", "reports.export")
RESULT_REPORT_VIEW_FEATURES = ("reports.results_export", "exams.result_view", "exams.publish", "reports.view")
RESULT_REPORT_EXPORT_FEATURES = ("reports.results_export", "reports.export")
CLASS_TEST_VIEW_FEATURES = (
    "exams.class_test_view",
    "exams.class_test_create",
    "exams.class_test_edit",
    "exams.class_test_update",
    "exams.class_test_marks",
    "exams.class_test_delete",
    "exams.class_test_export",
    "exams.marks_entry",
    "exams.setup",
)
CLASS_TEST_CREATE_FEATURES = ("exams.class_test_create", "exams.setup")
CLASS_TEST_EDIT_FEATURES = ("exams.class_test_edit", "exams.class_test_update", "exams.setup")
CLASS_TEST_DELETE_FEATURES = ("exams.class_test_delete", "exams.setup")
CLASS_TEST_MARKS_FEATURES = ("exams.class_test_marks", "exams.class_test_update", "exams.marks_entry", "exams.setup")
CLASS_TEST_EXPORT_FEATURES = ("exams.class_test_export", "exams.marks_entry", "exams.setup")


class TeacherDashboardAPI(TeacherMobileAPIView):
    def get(self, request):
        active_year = get_active_academic_year_for_request(request)
        batches = teacher_assigned_batches(request)
        today = today_date()
        week_end = today + timedelta(days=7)

        access_profile = get_user_access_profile(request.user)
        custom_role = getattr(access_profile, "custom_role", None) if access_profile else None
        can_dashboard = user_has_features(request.user, TEACHER_DASHBOARD_FEATURES)
        can_students = user_has_features(request.user, ("academics.division_students_view", "students.view"))
        can_attendance = user_has_features(request.user, ATTENDANCE_VIEW_FEATURES)
        can_homework = user_has_features(request.user, HOMEWORK_VIEW_FEATURES)
        can_exams = user_has_features(request.user, EXAM_VIEW_FEATURES)
        can_class_tests = user_has_features(request.user, CLASS_TEST_VIEW_FEATURES)
        can_submissions = user_has_features(request.user, SUBMISSION_VIEW_FEATURES)
        can_results = user_has_features(request.user, RESULT_VIEW_FEATURES)
        can_report_cards = user_has_features(
            request.user,
            ("exams.report_card_view", "exams.report_card_marks", "exams.marks_entry", "exams.publish"),
        )
        can_notices = user_has_features(request.user, NOTICE_VIEW_FEATURES)

        students_qs = teacher_students_for_batches(batches) if (can_dashboard and can_students) else StudentAcademicSession.objects.none()
        homework_qs = Homework.objects.filter(batch__in=batches) if can_homework else Homework.objects.none()
        exam_qs = exam_queryset(request) if (can_exams or can_submissions or can_results) else Exam.objects.none()
        class_test_count = ClassTest.objects.filter(batch__in=batches).count() if can_class_tests else 0
        today_attendance = (
            Attendance.objects.filter(batch__in=batches, date=today)
            if (can_dashboard and can_attendance)
            else Attendance.objects.none()
        )
        present_today = today_attendance.filter(status=Attendance.Status.PRESENT).count() if (can_dashboard and can_attendance) else 0
        marked_count = today_attendance.count() if can_attendance else 0
        if not can_dashboard and can_attendance:
            marked_badge_count = Attendance.objects.filter(batch__in=batches, date=today).count()
        else:
            marked_badge_count = marked_count
        attempts_qs = ExamAttempt.objects.filter(exam__in=exam_qs) if (can_dashboard and (can_submissions or can_results)) else ExamAttempt.objects.none()
        submitted_attempts = attempts_qs.filter(submitted_at__isnull=False)
        report_card_qs = (
            get_teacher_accessible_assessments(request.user, academic_year=active_year)
            if can_report_cards
            else ReportCardAssessment.objects.none()
        )
        local_today = timezone.localdate()
        if can_dashboard and can_students:
            allocated_birthday_enrollments = list(
                teacher_allocated_birthday_enrollments(request, batches=batches)
            )
            today_birthday_enrollments = [
                enrollment
                for enrollment in allocated_birthday_enrollments
                if enrollment.student.date_of_birth.month == local_today.month
                and enrollment.student.date_of_birth.day == local_today.day
            ]
            today_birthdays = serialize_today_birthdays(
                today_birthday_enrollments,
                request=request,
            )
            birthday_reminders = serialize_birthday_reminders(
                allocated_birthday_enrollments,
            )
        else:
            today_birthdays = []
            birthday_reminders = []

        if can_dashboard and can_notices:
            today_notice_list = list(teacher_today_notice_queryset(request, active_year=active_year))
            today_notice_read_ids = (
                set(
                    NoticeRead.objects.filter(
                        user=request.user,
                        notice_id__in=[notice.pk for notice in today_notice_list],
                    ).values_list("notice_id", flat=True)
                )
                if today_notice_list
                else set()
            )
            today_notices = serialize_today_notices(
                today_notice_list,
                assigned_batches=batches,
                read_ids=today_notice_read_ids,
            )
        else:
            today_notices = []

        report_card_status_counts = (
            {
                status_value: report_card_qs.filter(status=status_value).count()
                for status_value, _status_label in ReportCardAssessment.Status.choices
            }
            if can_report_cards
            else {status_value: 0 for status_value, _status_label in ReportCardAssessment.Status.choices}
        )

        quick_actions = []
        if can_attendance:
            quick_actions.append(
                {
                    "key": "attendance",
                    "label": "Attendance",
                    "endpoint": "/api/mobile/teacher/attendance/",
                    "badge_count": marked_badge_count,
                }
            )
        if can_homework:
            quick_actions.append(
                {
                    "key": "homework",
                    "label": "Homework",
                    "endpoint": "/api/mobile/teacher/assignments/",
                    "badge_count": homework_qs.count(),
                }
            )
        if can_exams:
            quick_actions.append(
                {
                    "key": "online_exams",
                    "label": "Online Exams",
                    "endpoint": "/api/mobile/teacher/exams/",
                    "badge_count": exam_qs.count(),
                }
            )
        if can_report_cards:
            quick_actions.append(
                {
                    "key": "report_cards",
                    "label": "Report Cards",
                    "endpoint": "/api/mobile/report-cards/teacher/assessments/",
                    "badge_count": report_card_status_counts.get(ReportCardAssessment.Status.MARKS_ENTRY_OPEN, 0),
                }
            )
        if can_class_tests:
            quick_actions.append(
                {
                    "key": "class_tests",
                    "label": "Class Tests",
                    "endpoint": "/api/mobile/teacher/class-tests/",
                    "badge_count": class_test_count,
                }
            )

        is_master = user_is_full_admin(request.user)
        custom_role_name = (
            custom_role.name
            if custom_role
            and custom_role.is_active
            and not is_master
            and not (access_profile and access_profile.override_role_features)
            else None
        )
        payload = {
            "permissions": sorted(user_effective_feature_set(request.user)),
            "teacher_app_access": user_has_teacher_app_access(request.user),
            "role_display": user_role_display(request.user),
            "is_master_admin": is_master,
            "is_teaching_faculty": user_is_teaching_faculty(request.user),
            "custom_role_name": custom_role_name,
            "batch_count": batches.count(),
            "student_count": students_qs.count(),
            "homework_count": homework_qs.count() if can_dashboard and can_homework else 0,
            "exam_count": exam_qs.count() if can_dashboard and can_exams else 0,
            "class_test_count": class_test_count if can_dashboard and can_class_tests else 0,
            "today_attendance_count": marked_count,
            "present_today": present_today,
            "absent_today": today_attendance.filter(status=Attendance.Status.ABSENT).count() if (can_dashboard and can_attendance) else 0,
            "late_today": today_attendance.filter(status=Attendance.Status.LATE).count() if (can_dashboard and can_attendance) else 0,
            "attendance_rate": round((present_today / marked_count) * 100, 1) if marked_count else 0,
            "open_homework_count": homework_qs.filter(Q(due_date__isnull=True) | Q(due_date__gte=today)).count() if (can_dashboard and can_homework) else 0,
            "due_soon_homework_count": homework_qs.filter(due_date__range=(today, week_end)).count() if (can_dashboard and can_homework) else 0,
            "overdue_homework_count": homework_qs.filter(due_date__lt=today).count() if (can_dashboard and can_homework) else 0,
            "published_exam_count": exam_qs.filter(is_published=True).count() if (can_dashboard and can_exams) else 0,
            "draft_exam_count": exam_qs.filter(is_published=False).count() if (can_dashboard and can_exams) else 0,
            "upcoming_exam_count": exam_qs.filter(exam_date__gte=today).count() if (can_dashboard and can_exams) else 0,
            "submitted_attempt_count": submitted_attempts.count() if (can_dashboard and can_submissions) else 0,
            "pending_submission_count": attempts_qs.filter(submitted_at__isnull=True).count() if (can_dashboard and can_submissions) else 0,
            "result_count": submitted_attempts.count() if (can_dashboard and can_results) else 0,
            "assigned_batches": BatchSerializer(assigned_batches_with_counts(request), many=True).data,
            "recent_homework": HomeworkSerializer(homework_queryset(request)[:6], many=True).data if (can_dashboard and can_homework) else [],
            "recent_exams": ExamSerializer(exam_qs.order_by("exam_date")[:6], many=True).data if (can_dashboard and can_exams) else [],
            "recent_results": AttemptSerializer(submitted_attempts_queryset(request)[:6], many=True).data if (can_dashboard and can_results) else [],
            "report_card_count": report_card_qs.count() if can_dashboard and can_report_cards else 0,
            "report_card_marks_entry_open_count": report_card_status_counts.get(ReportCardAssessment.Status.MARKS_ENTRY_OPEN, 0) if (can_dashboard and can_report_cards) else 0,
            "report_card_marks_entry_completed_count": report_card_status_counts.get(ReportCardAssessment.Status.MARKS_ENTRY_COMPLETED, 0) if (can_dashboard and can_report_cards) else 0,
            "report_card_status_counts": report_card_status_counts,
            "recent_report_cards": (
                [
                    {
                        "id": assessment.pk,
                        "title": assessment.title,
                        "academic_year": assessment.academic_year_name_snapshot,
                        "batch_name": assessment.batch_name_snapshot,
                        "status": assessment.status,
                        "status_label": assessment.get_status_display(),
                        "assessment_date": assessment.assessment_date.isoformat() if assessment.assessment_date else None,
                        "result_date": assessment.result_date.isoformat() if assessment.result_date else None,
                        "endpoint": f"/api/mobile/report-cards/teacher/assessments/{assessment.pk}/",
                    }
                    for assessment in report_card_qs.order_by("-updated_at", "-id")[:6]
                ]
                if (can_dashboard and can_report_cards)
                else []
            ),
            "academic_year_id": active_year.pk if active_year else None,
            "today_birthdays": today_birthdays,
            "birthday_reminders": birthday_reminders,
            "today_notices": today_notices,
            "quick_actions": quick_actions,
        }
        return api_response(payload)


class TeacherAcademicYearsAPI(TeacherMobileAPIView):
    def get(self, request):
        profile = getattr(request.user, "profile", None)
        if not profile or not profile.institute_id:
            return list_response([])
        year_filters = {"batches__is_active": True}
        if not user_has_features(request.user, ALL_DIVISIONS_FEATURES):
            year_filters["batches__teachers"] = request.user
        years = (
            profile.institute.academic_years.filter(**year_filters)
            .distinct()
            .order_by("-start_date", "-id")
        )
        return list_response(AcademicYearSerializer(years, many=True).data)


class TeacherClassesAPI(TeacherMobileAPIView):
    def get(self, request):
        batches = assigned_batches_with_counts(request)
        search = (request.query_params.get("search") or "").strip()
        if search:
            batches = batches.filter(
                Q(name__icontains=search)
                | Q(courses__name__icontains=search)
            ).distinct()
        course_id = request.query_params.get("course_id")
        if course_id:
            batches = batches.filter(courses__pk=course_id)
        subjects = Subject.objects.filter(
            institute_id__in=batches.values_list("institute_id", flat=True),
            academic_year_id__in=batches.values_list("academic_year_id", flat=True),
            is_active=True,
        ).order_by("name")
        subjects_by_year = {}
        for subject in subjects:
            subjects_by_year.setdefault(subject.academic_year_id, []).append(subject)
        return self.paginated_response(
            batches,
            BatchSerializer,
            context={"subjects_by_year": subjects_by_year},
        )


class TeacherClassStudentsAPI(TeacherMobileAPIView):
    def get(self, request, batch_id):
        if not user_has_features(request.user, STUDENT_ROSTER_FEATURES):
            return _forbidden_feature_response("You do not have permission to view division students.")
        batch = teacher_assigned_batches(request).filter(pk=batch_id).first()
        if not batch:
            return api_response(message="Division not found.", status_code=status.HTTP_404_NOT_FOUND)
        sessions = teacher_students_for_batch(request, batch)
        search = (request.query_params.get("search") or "").strip()
        if search:
            sessions = sessions.filter(
                Q(admission_number__icontains=search)
                | Q(student__admission_number__icontains=search)
                | Q(student__user__first_name__icontains=search)
                | Q(student__user__last_name__icontains=search)
                | Q(student__user__username__icontains=search)
            )
        course_id = request.query_params.get("course_id")
        if course_id:
            sessions = sessions.filter(enrollments__courses__pk=course_id).distinct()
        sorted_sessions = sorted(
            sessions,
            key=lambda session: natural_roll_sort_key(
                session.student.roll_number,
                session.admission_number,
                student_display_name(session.student),
            ),
        )
        return self.paginated_response(
            sorted_sessions,
            StudentSerializer,
            context={"batch": batch, "request": request},
        )


def _student_fee_summary_payload(session):
    invoices = (
        session.fee_invoices.exclude(status=FeeInvoice.Status.CANCELLED)
        .select_related("category", "course", "batch", "enrollment", "enrollment__batch")
        .prefetch_related("payments", "batch__courses", "enrollment__courses", "enrollment__batch__courses")
        .order_by("-due_date", "-pk")
    )
    enrollments = (
        session.enrollments.exclude(status=StudentEnrollment.Status.CANCELLED)
        .select_related("batch")
        .prefetch_related("courses", "batch__courses")
    )

    raw_paid_amount = Decimal("0.00")
    excess_credit = Decimal("0.00")
    enrollment_invoice_totals = {}
    enrollment_paid_totals = {}
    enrollment_due_dates = {}
    rows = []

    for invoice in invoices:
        paid_amount = sum(
            (p.amount for p in invoice.payments.all() if p.status == Payment.Status.ACTIVE),
            Decimal("0.00"),
        )
        raw_paid_amount += paid_amount
        if invoice.enrollment_id:
            eid = invoice.enrollment_id
            enrollment_invoice_totals[eid] = enrollment_invoice_totals.get(eid, Decimal("0.00")) + invoice.amount
            enrollment_paid_totals[eid] = enrollment_paid_totals.get(eid, Decimal("0.00")) + paid_amount
            if invoice.due_date and (
                eid not in enrollment_due_dates or invoice.due_date > enrollment_due_dates[eid]
            ):
                enrollment_due_dates[eid] = invoice.due_date
            continue

        display_paid = min(paid_amount, invoice.amount)
        if paid_amount > invoice.amount:
            excess_credit += paid_amount - invoice.amount
        category_name = invoice.category.name if invoice.category_id else "General"
        rows.append(
            {
                "id": invoice.pk,
                "title": format_invoice_title_with_class(invoice) or category_name,
                "category": category_name,
                "amount": invoice.amount,
                "paid_amount": display_paid,
                "due_amount": max(invoice.amount - display_paid, Decimal("0.00")),
                "due_date": invoice.due_date,
                "status": "PAID" if display_paid >= invoice.amount else ("PARTIAL" if display_paid > 0 else "UNPAID"),
            }
        )

    for enrollment in enrollments:
        invoiced_total = enrollment_invoice_totals.get(enrollment.pk, Decimal("0.00"))
        fee_amount = max(Decimal(enrollment.total_course_fee), invoiced_total)
        paid_amount = enrollment_paid_totals.get(enrollment.pk, Decimal("0.00"))
        if fee_amount <= 0 and paid_amount <= 0:
            continue
        display_paid = min(paid_amount, fee_amount)
        if paid_amount > fee_amount:
            excess_credit += paid_amount - fee_amount
        rows.append(
            {
                "id": -enrollment.pk,
                "title": format_enrollment_fee_title(enrollment, suffix="Tuition Fee") if enrollment.batch_id else "Enrollment Fee",
                "category": "Tuition",
                "amount": fee_amount,
                "paid_amount": display_paid,
                "due_amount": max(fee_amount - display_paid, Decimal("0.00")),
                "due_date": enrollment_due_dates.get(enrollment.pk) or enrollment.enrolled_on,
                "status": "PAID" if display_paid >= fee_amount else ("PARTIAL" if display_paid > 0 else "UNPAID"),
            }
        )

    for row in rows:
        if excess_credit <= 0:
            break
        if row["due_amount"] <= 0:
            continue
        credit = min(row["due_amount"], excess_credit)
        row["paid_amount"] += credit
        row["due_amount"] -= credit
        excess_credit -= credit

    for row in rows:
        if row["due_amount"] <= 0:
            row["due_amount"] = Decimal("0.00")
            row["status"] = "PAID"
        elif row["paid_amount"] > 0:
            row["status"] = "PARTIAL"
        else:
            row["status"] = "UNPAID"

    rows.sort(key=lambda item: (item["due_date"] is None, item["due_date"], item["title"]), reverse=True)

    total_fee = sum((row["amount"] for row in rows), Decimal("0.00"))
    total_paid = min(raw_paid_amount, total_fee)
    overpaid = max(raw_paid_amount - total_fee, Decimal("0.00"))
    total_due = max(total_fee - total_paid, Decimal("0.00"))

    if total_fee <= 0 and raw_paid_amount <= 0:
        fee_status = "NO_DUES"
    elif total_due <= 0:
        fee_status = "PAID"
    elif total_paid > 0:
        fee_status = "PARTIAL"
    else:
        fee_status = "UNPAID"

    active_payments_qs = (
        Payment.objects.filter(
            invoice__academic_session=session,
            status=Payment.Status.ACTIVE,
        )
        .select_related(
            "invoice",
            "invoice__category",
            "invoice__course",
            "invoice__batch",
            "invoice__enrollment",
            "invoice__enrollment__batch",
        )
        .prefetch_related(
            "invoice__batch__courses",
            "invoice__enrollment__courses",
            "invoice__enrollment__batch__courses",
        )
        .order_by("-paid_on", "-pk")
    )
    active_payment_count = active_payments_qs.count()
    recent_payments = [
        {
            "id": payment.pk,
            "amount": float(payment.amount),
            "paid_on": payment.paid_on.isoformat() if payment.paid_on else "",
            "method": payment.get_method_display() if payment.method else "",
            "receipt_number": payment.receipt_number,
            "invoice_title": format_invoice_title_with_class(payment.invoice)
            or (payment.invoice.category.name if payment.invoice.category_id else "Fee Payment"),
            "note": payment.note,
        }
        for payment in active_payments_qs[:6]
    ]

    return {
        "total_fee_amount": float(total_fee),
        "total_paid_amount": float(total_paid),
        "total_due_amount": float(total_due),
        "overpaid_amount": float(overpaid),
        "status": fee_status,
        "invoice_count": len(rows),
        "active_payment_count": active_payment_count,
        "items": [
            {
                "id": row["id"],
                "title": row["title"],
                "category": row["category"],
                "amount": float(row["amount"]),
                "paid_amount": float(row["paid_amount"]),
                "due_amount": float(row["due_amount"]),
                "due_date": row["due_date"].isoformat() if row["due_date"] else "",
                "status": row["status"],
            }
            for row in rows
        ],
        "recent_payments": recent_payments,
    }


def _serialize_health_term_record(record):
    if not record or not record.has_measurement:
        return None
    measured_date = record.measured_date or (
        record.sheet.record_date if record.sheet_id else None
    )
    if record.sheet_id:
        recorded_by = record.sheet.teacher_display_name
    elif record.recorded_by_id:
        recorded_by = record.recorded_by.get_full_name() or record.recorded_by.username
    else:
        recorded_by = ""
    if recorded_by == "-":
        recorded_by = ""
    return {
        "term": record.term,
        "term_label": record.get_term_display(),
        "height_cm": float(record.height_cm) if record.height_cm is not None else None,
        "height_display": record.height_display,
        "weight_kg": float(record.weight_kg) if record.weight_kg is not None else None,
        "weight_display": record.weight_display,
        "bmi": float(record.bmi) if record.bmi is not None else None,
        "bmi_display": record.bmi_display,
        "measured_date": measured_date.isoformat() if measured_date else "",
        "recorded_by": recorded_by,
        "remark": (record.remark or "").strip(),
    }


def _student_health_summary_payload(session, *, can_manage=False):
    summary = build_student_health_summary(session)
    term_1 = summary["term_1"]
    term_2 = summary["term_2"]
    latest_height_rec = (
        term_2
        if term_2 and term_2.height_cm is not None
        else (term_1 if term_1 and term_1.height_cm is not None else None)
    )
    latest_weight_rec = (
        term_2
        if term_2 and term_2.weight_kg is not None
        else (term_1 if term_1 and term_1.weight_kg is not None else None)
    )
    history = get_student_health_history(session.student, exclude_session_id=session.pk)
    return {
        "can_view": True,
        "can_manage": bool(can_manage),
        "status": summary["status"],
        "status_label": summary["status_label"],
        "recorded_terms_count": (1 if summary["t1_recorded"] else 0) + (1 if summary["t2_recorded"] else 0),
        "latest_height_cm": float(latest_height_rec.height_cm) if latest_height_rec else None,
        "latest_height_display": latest_height_rec.height_display if latest_height_rec else "",
        "latest_height_term_label": latest_height_rec.get_term_display() if latest_height_rec else "",
        "latest_weight_kg": float(latest_weight_rec.weight_kg) if latest_weight_rec else None,
        "latest_weight_display": latest_weight_rec.weight_display if latest_weight_rec else "",
        "latest_weight_term_label": latest_weight_rec.get_term_display() if latest_weight_rec else "",
        "latest_bmi": float(summary["latest_bmi"]) if summary["latest_bmi"] is not None else None,
        "latest_bmi_display": summary["latest_bmi_display"],
        "latest_term_label": summary["latest_term_label"],
        "height_delta": float(summary["height_delta"]) if summary["height_delta"] is not None else None,
        "height_delta_display": summary["height_delta_display"],
        "weight_delta": float(summary["weight_delta"]) if summary["weight_delta"] is not None else None,
        "weight_delta_display": summary["weight_delta_display"],
        "term_1": _serialize_health_term_record(term_1),
        "term_2": _serialize_health_term_record(term_2),
        "history": [
            {
                "academic_year": item["academic_year"].name if item["academic_year"] else "",
                "status": hs["status"],
                "status_label": hs["status_label"],
                "height_delta_display": hs["height_delta_display"],
                "weight_delta_display": hs["weight_delta_display"],
                "latest_bmi_display": hs["latest_bmi_display"],
                "term_1": _serialize_health_term_record(hs["term_1"]),
                "term_2": _serialize_health_term_record(hs["term_2"]),
            }
            for item in history
            for hs in (item["summary"],)
        ],
    }


class TeacherClassStudentDetailAPI(TeacherMobileAPIView):
    def get(self, request, batch_id, session_id):
        if not user_has_features(request.user, STUDENT_PROFILE_VIEW_FEATURES):
            return _forbidden_feature_response("You do not have permission to view student profiles.")
        batch = teacher_assigned_batches(request).filter(pk=batch_id).first()
        if not batch:
            return api_response(message="Division not found.", status_code=status.HTTP_404_NOT_FOUND)
        session = (
            teacher_students_for_batch(request, batch)
            .filter(pk=session_id)
            .select_related("student", "student__user", "student__user__profile", "academic_year")
            .prefetch_related(
                "student__guardians",
                "student__documents",
                "enrollments__batch",
                "enrollments__courses",
            )
            .first()
        )
        if not session:
            return api_response(message="Student not found.", status_code=status.HTTP_404_NOT_FOUND)
        can_view_academics = user_has_features(request.user, ("students.profile_academic_view",))
        can_view_parents = user_has_features(request.user, ("students.profile_parent_view",))
        can_view_contact = user_has_features(request.user, ("students.profile_contact_view",))
        can_view_fees = user_has_features(request.user, ("students.profile_fees_view",))
        if can_view_academics:
            attendance = Attendance.objects.filter(batch=batch, academic_session=session)
            attendance_total = attendance.count()
            present = attendance.filter(status=Attendance.Status.PRESENT).count()
            exams = Exam.objects.filter(batch=batch)
            attempts = ExamAttempt.objects.filter(exam__in=exams, academic_session=session)
            submitted = attempts.filter(submitted_at__isnull=False)
            homework = Homework.objects.filter(batch=batch)
            summary = {
                "attendance_total": attendance_total,
                "present": present,
                "absent": attendance.filter(status=Attendance.Status.ABSENT).count(),
                "late": attendance.filter(status=Attendance.Status.LATE).count(),
                "attendance_rate": round((present / attendance_total) * 100, 1) if attendance_total else 0,
                "homework_count": homework.count(),
                "exam_count": exams.count(),
                "attempt_count": attempts.count(),
                "submitted_attempt_count": submitted.count(),
                "average_percentage": _attempts_summary(submitted)["average_percentage"],
            }
        else:
            summary = {}
        fee_summary = _student_fee_summary_payload(session) if can_view_fees else {}
        can_view_health = (get_user_access_profile(request.user) is None) or user_has_features(
            request.user,
            HEALTH_VIEW_FEATURES,
        )
        can_manage_health = user_has_features(request.user, (*HEALTH_CREATE_FEATURES, *HEALTH_EDIT_FEATURES))
        health_summary = (
            _student_health_summary_payload(session, can_manage=can_manage_health)
            if can_view_health
            else {"can_view": False, "can_manage": False, "status": "HIDDEN", "status_label": "Hidden"}
        )
        return api_response(
            StudentDetailSerializer(
                session,
                context={
                    "batch": batch,
                    "summary": summary,
                    "fee_summary": fee_summary,
                    "health_summary": health_summary,
                    "can_view_academics": can_view_academics,
                    "can_view_parents": can_view_parents,
                    "can_view_contact": can_view_contact,
                    "can_view_fees": can_view_fees,
                    "request": request,
                },
            ).data
        )


class TeacherClassStudentHealthAPI(TeacherMobileAPIView):
    def post(self, request, batch_id, session_id):
        if not user_has_features(request.user, (*HEALTH_CREATE_FEATURES, *HEALTH_EDIT_FEATURES)):
            return _forbidden_feature_response(
                "You do not have permission to record or edit Student Height & Weight records."
            )
        batch = teacher_assigned_batches(request).filter(pk=batch_id).first()
        if not batch:
            return api_response(message="Division not found.", status_code=status.HTTP_404_NOT_FOUND)
        session = (
            teacher_students_for_batch(request, batch)
            .filter(pk=session_id)
            .select_related("student", "student__user", "academic_year", "institute")
            .first()
        )
        if not session:
            return api_response(message="Student not found.", status_code=status.HTTP_404_NOT_FOUND)

        data = request.data if isinstance(request.data, dict) else {}
        term_payloads = {}
        term_key_map = (
            ("term_1", StudentHealthRecord.Term.FIRST_TERM),
            ("term_2", StudentHealthRecord.Term.SECOND_TERM),
            (StudentHealthRecord.Term.FIRST_TERM, StudentHealthRecord.Term.FIRST_TERM),
            (StudentHealthRecord.Term.SECOND_TERM, StudentHealthRecord.Term.SECOND_TERM),
        )
        for key, term_value in term_key_map:
            raw_term = data.get(key)
            if isinstance(raw_term, dict):
                term_payloads[term_value] = {
                    "height_cm": raw_term.get("height_cm"),
                    "weight_kg": raw_term.get("weight_kg"),
                    "measured_date": raw_term.get("measured_date"),
                    "remark": raw_term.get("remark"),
                }

        if not term_payloads:
            return api_response(
                message="Provide Term 1 or Term 2 height and weight measurements.",
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        existing_terms = {
            record.term
            for record in StudentHealthRecord.objects.filter(
                academic_session=session,
                term__in=list(term_payloads.keys()),
            )
            if record.has_measurement
        }
        for term_key in term_payloads:
            if term_key in existing_terms:
                if not user_has_features(request.user, HEALTH_EDIT_FEATURES):
                    return _forbidden_feature_response(
                        "You do not have permission to edit existing Height & Weight records."
                    )
            elif not user_has_features(request.user, HEALTH_CREATE_FEATURES):
                return _forbidden_feature_response(
                    "You do not have permission to create new Height & Weight records."
                )

        try:
            save_result = save_student_health_terms(
                student_session=session,
                term_payloads=term_payloads,
                actor=request.user,
            )
        except DjangoValidationError as exc:
            error_messages = list(exc.messages)
            return api_response(
                data={"errors": error_messages},
                message=error_messages[0] if error_messages else "Unable to update height and weight.",
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        health_summary = _student_health_summary_payload(session, can_manage=True)
        return api_response(
            {
                "health_summary": health_summary,
                **save_result,
            },
            message=f"Updated height & weight records for {student_display_name(session.student)}.",
        )

    def patch(self, request, batch_id, session_id):
        return self.post(request, batch_id, session_id)


class TeacherAttendanceAPI(TeacherMobileAPIView):
    def get(self, request):
        if not user_has_features(request.user, ATTENDANCE_VIEW_FEATURES):
            return _forbidden_feature_response("You do not have permission to view attendance.")
        selected_date = parse_api_date(request.query_params.get("date"), today_date())
        batch_id = request.query_params.get("class_id") or request.query_params.get("batch_id")
        records = Attendance.objects.filter(
            batch__in=teacher_assigned_batches(request),
            date=selected_date,
        ).select_related("academic_session", "student", "student__user", "batch")
        if batch_id:
            records = records.filter(batch_id=batch_id)
        attendance_status = request.query_params.get("status", "")
        if attendance_status in Attendance.Status.values:
            records = records.filter(status=attendance_status)
        search = (request.query_params.get("search") or "").strip()
        if search:
            records = records.filter(
                Q(academic_session__admission_number__icontains=search)
                | Q(student__admission_number__icontains=search)
                | Q(student__user__first_name__icontains=search)
                | Q(student__user__last_name__icontains=search)
                | Q(student__user__username__icontains=search)
            )
        counts = records.aggregate(
            total=Count("pk"),
            present=Count("pk", filter=Q(status=Attendance.Status.PRESENT)),
            absent=Count("pk", filter=Q(status=Attendance.Status.ABSENT)),
            late=Count("pk", filter=Q(status=Attendance.Status.LATE)),
        )
        total = counts["total"]
        sorted_records = sorted(
            records,
            key=lambda record: (
                (record.batch.name or "").strip().lower(),
                natural_roll_sort_key(
                    record.student.roll_number,
                    record.academic_session.admission_number,
                    student_display_name(record.student),
                ),
            ),
        )
        paginator, page = self.paginate_queryset(sorted_records)
        serializer = AttendanceRowSerializer(page if page is not None else sorted_records, many=True)
        meta = {}
        if page is not None:
            meta = {
                "count": paginator.page.paginator.count,
                "page": paginator.page.number,
                "page_size": paginator.get_page_size(request),
                "total_pages": paginator.page.paginator.num_pages,
                "next": paginator.get_next_link(),
                "previous": paginator.get_previous_link(),
            }
        return api_response(
            {
                "total": total,
                "present": counts["present"],
                "absent": counts["absent"],
                "late": counts["late"],
                "rate": round((counts["present"] / total) * 100, 1) if total else 0,
                "can_mark": user_has_features(request.user, ATTENDANCE_MARK_FEATURES),
                "can_update": user_has_features(request.user, ATTENDANCE_UPDATE_FEATURES),
                "rows": serializer.data,
                "meta": meta,
            }
        )

    def post(self, request):
        if not user_has_features(request.user, (*ATTENDANCE_MARK_FEATURES, *ATTENDANCE_UPDATE_FEATURES)):
            return _forbidden_feature_response("You do not have permission to mark or update attendance.")
        serializer = AttendanceSaveSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        batch = teacher_assigned_batches(request).filter(pk=serializer.validated_data["batch_id"]).first()
        if not batch:
            return api_response(message="Division not found.", status_code=status.HTTP_404_NOT_FOUND)
        attendance_date = serializer.validated_data["date"]
        existing_by_session = {
            record.academic_session_id: record
            for record in Attendance.objects.filter(batch=batch, date=attendance_date)
        }
        sessions = {
            session.pk: session
            for session in teacher_students_for_batch(request, batch)
        }
        sessions_by_student = {
            session.student_id: session
            for session in sessions.values()
        }
        can_mark = user_has_features(request.user, ATTENDANCE_MARK_FEATURES)
        can_update = user_has_features(request.user, ATTENDANCE_UPDATE_FEATURES)
        for row in serializer.validated_data["rows"]:
            session = sessions.get(row.get("academic_session_id")) or sessions_by_student.get(row.get("student_id"))
            if not session:
                continue
            existing_record = existing_by_session.get(session.pk)
            if existing_record is not None:
                changed = (
                    existing_record.status != row["status"]
                    or (existing_record.note or "") != (row.get("note", "") or "")
                )
                if changed and not can_update:
                    return _forbidden_feature_response(
                        "You do not have permission to update already-marked attendance records."
                    )
            elif not can_mark:
                return _forbidden_feature_response(
                    "You do not have permission to mark new attendance records."
                )
        saved = 0
        skipped = 0
        for row in serializer.validated_data["rows"]:
            session = sessions.get(row.get("academic_session_id")) or sessions_by_student.get(row.get("student_id"))
            if not session:
                skipped += 1
                continue
            Attendance.objects.update_or_create(
                academic_session=session,
                batch=batch,
                date=attendance_date,
                defaults={
                    "student": session.student,
                    "status": row["status"],
                    "note": row.get("note", ""),
                    "marked_by": request.user,
                },
            )
            saved += 1
        return api_response({"saved_count": saved, "skipped_count": skipped}, message="Attendance saved.")


class TeacherAssignmentsAPI(TeacherMobileAPIView):
    parser_classes = [JSONParser, FormParser, MultiPartParser]

    def get(self, request):
        if not user_has_features(request.user, HOMEWORK_VIEW_FEATURES):
            return _forbidden_feature_response("You do not have permission to view homework.")
        homework = homework_queryset(request)
        class_id = request.query_params.get("class_id") or request.query_params.get("batch_id")
        if class_id:
            homework = homework.filter(batch_id=class_id)
        course_id = request.query_params.get("course_id")
        if course_id:
            homework = homework.filter(course_id=course_id)
        subject_id = request.query_params.get("subject_id")
        if subject_id:
            homework = homework.filter(subject_id=subject_id)
        search = (request.query_params.get("search") or "").strip()
        if search:
            homework = homework.filter(
                Q(title__icontains=search)
                | Q(instructions__icontains=search)
                | Q(batch__name__icontains=search)
                | Q(course__name__icontains=search)
                | Q(subject__name__icontains=search)
            )
        due_from = parse_api_date(request.query_params.get("due_from"))
        if due_from:
            homework = homework.filter(due_date__gte=due_from)
        due_to = parse_api_date(request.query_params.get("due_to"))
        if due_to:
            homework = homework.filter(due_date__lte=due_to)
        homework_status = (request.query_params.get("status") or "").lower()
        today = today_date()
        if homework_status == "overdue":
            homework = homework.filter(due_date__lt=today)
        elif homework_status == "due_soon":
            homework = homework.filter(due_date__range=(today, today + timedelta(days=7)))
        elif homework_status == "open":
            homework = homework.filter(Q(due_date__isnull=True) | Q(due_date__gte=today))
        elif homework_status == "no_due":
            homework = homework.filter(due_date__isnull=True)
        return self.paginated_response(
            homework.prefetch_related("attachments").order_by("-created_at"),
            HomeworkSerializer,
            context={"request": request},
        )

    def post(self, request):
        if not user_has_features(request.user, HOMEWORK_CREATE_FEATURES):
            return _forbidden_feature_response("You do not have permission to create homework.")
        serializer = HomeworkWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        batch = teacher_assigned_batches(request).filter(pk=data["batch_id"]).first()
        if not batch:
            return api_response(message="Division not found.", status_code=status.HTTP_404_NOT_FOUND)
        course, subject, error = _resolve_batch_course_subject(batch, data)
        if error:
            return error
        homework = Homework.objects.create(
            batch=batch,
            course=course,
            subject=subject,
            title=(data.get("title") or "Homework").strip() or "Homework",
            instructions=data.get("instructions", ""),
            due_date=data.get("due_date"),
            created_by=request.user,
        )
        _save_homework_attachments(homework, request)
        return api_response(
            {"assignment": HomeworkSerializer(homework, context={"request": request}).data},
            message="Homework created.",
            status_code=status.HTTP_201_CREATED,
        )


class TeacherAssignmentDetailAPI(TeacherMobileAPIView):
    parser_classes = [JSONParser, FormParser, MultiPartParser]

    def put(self, request, assignment_id):
        return self._update(request, assignment_id)

    def patch(self, request, assignment_id):
        return self._update(request, assignment_id)

    def delete(self, request, assignment_id):
        if not user_has_features(request.user, HOMEWORK_DELETE_FEATURES):
            return _forbidden_feature_response("You do not have permission to delete homework.")
        homework = teacher_homework_or_none(request, assignment_id)
        if not homework:
            return api_response(message="Homework not found.", status_code=status.HTTP_404_NOT_FOUND)
        homework.delete()
        return api_response(message="Homework deleted.")

    def _update(self, request, assignment_id):
        if not user_has_features(request.user, HOMEWORK_EDIT_FEATURES):
            return _forbidden_feature_response("You do not have permission to edit or update homework.")
        homework = teacher_homework_or_none(request, assignment_id)
        if not homework:
            return api_response(message="Homework not found.", status_code=status.HTTP_404_NOT_FOUND)
        serializer = HomeworkUpdateSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        requested_title = data["title"].strip() or homework.title if "title" in data else homework.title
        edited_details = (
            ("title" in data and requested_title != homework.title)
            or ("instructions" in data and data["instructions"] != homework.instructions)
            or ("due_date" in data and data["due_date"] != homework.due_date)
        )
        updated_targeting_or_files = (
            ("batch_id" in data and data["batch_id"] != homework.batch_id)
            or ("course_id" in data and data["course_id"] != homework.course_id)
            or ("subject_id" in data and data["subject_id"] != homework.subject_id)
            or bool(data.get("remove_attachment_ids"))
            or bool(request.FILES)
        )
        if edited_details and not user_has_features(request.user, HOMEWORK_EDIT_ONLY_FEATURES):
            return _forbidden_feature_response(
                "You do not have permission to edit homework title, due date, or instructions."
            )
        if updated_targeting_or_files and not user_has_features(request.user, HOMEWORK_UPDATE_ONLY_FEATURES):
            return _forbidden_feature_response(
                "You do not have permission to update homework attachments or division/subject targeting."
            )
        if "batch_id" in data:
            batch = teacher_assigned_batches(request).filter(pk=data["batch_id"]).first()
            if not batch:
                return api_response(message="Division not found.", status_code=status.HTTP_404_NOT_FOUND)
            course, subject, error = _resolve_batch_course_subject(
                batch,
                data,
                default_course=homework.course,
                default_subject=homework.subject,
            )
            if error:
                return error
            homework.batch = batch
            homework.course = course
            homework.subject = subject
        elif "course_id" in data or "subject_id" in data:
            course, subject, error = _resolve_batch_course_subject(
                homework.batch,
                data,
                default_course=homework.course,
                default_subject=homework.subject,
            )
            if error:
                return error
            homework.course = course
            homework.subject = subject
        if "title" in data:
            homework.title = data["title"].strip() or homework.title
        if "instructions" in data:
            homework.instructions = data["instructions"]
        if "due_date" in data:
            homework.due_date = data["due_date"]
        homework.save()
        _delete_homework_attachments(homework, request, data.get("remove_attachment_ids"))
        _save_homework_attachments(homework, request)
        return api_response(
            {"assignment": HomeworkSerializer(homework, context={"request": request}).data},
            message="Homework updated.",
        )


def _save_homework_attachments(homework, request):
    files = request.FILES.getlist("files")
    for uploaded_file in files:
        HomeworkAttachment.objects.create(homework=homework, file=uploaded_file)
    _clear_homework_attachment_cache(homework)


def _delete_homework_attachments(homework, request, validated_ids=None):
    raw_ids = []
    if validated_ids is not None:
        raw_ids = validated_ids
    if hasattr(request.data, "getlist"):
        raw_ids = raw_ids or request.data.getlist("remove_attachment_ids")
        if not raw_ids:
            raw_ids = request.data.getlist("remove_attachment_ids[]")
    if not raw_ids:
        value = request.data.get("remove_attachment_ids") if hasattr(request, "data") else None
        if isinstance(value, list):
            raw_ids = value
        elif value:
            raw_ids = str(value).split(",")
    attachment_ids = []
    for raw_id in raw_ids:
        if isinstance(raw_id, (list, tuple)):
            raw_values = raw_id
        else:
            raw_values = [raw_id]
        for raw_value in raw_values:
            try:
                attachment_ids.append(int(raw_value))
            except (TypeError, ValueError):
                continue
    if attachment_ids:
        homework.attachments.filter(pk__in=attachment_ids).delete()
        _clear_homework_attachment_cache(homework)


def _clear_homework_attachment_cache(homework):
    if hasattr(homework, "_prefetched_objects_cache"):
        homework._prefetched_objects_cache.pop("attachments", None)


class TeacherNoticesAPI(TeacherMobileAPIView):
    def get(self, request):
        if not user_has_features(request.user, NOTICE_VIEW_FEATURES):
            return _forbidden_feature_response("You do not have permission to view notices.")
        notices = teacher_notice_queryset(request)
        read_ids = set(
            NoticeRead.objects.filter(
                user=request.user,
                notice__in=notices,
            ).values_list("notice_id", flat=True)
        )
        category = (request.query_params.get("category") or "").strip().upper()
        if category:
            notices = notices.filter(category=category)
        priority = (request.query_params.get("priority") or "").strip().upper()
        if priority:
            notices = notices.filter(priority=priority)
        read_filter = (request.query_params.get("read") or "").strip().lower()
        if read_filter in {"false", "0", "unread"}:
            notices = notices.exclude(pk__in=read_ids)
        elif read_filter in {"true", "1", "read"}:
            notices = notices.filter(pk__in=read_ids)
        search = (request.query_params.get("search") or "").strip()
        if search:
            notices = notices.filter(
                Q(title__icontains=search)
                | Q(message__icontains=search)
                | Q(category__icontains=search)
                | Q(priority__icontains=search)
            )
        return self.paginated_response(notices, NoticeSerializer, context={"read_ids": read_ids})


class TeacherNoticeReadAPI(TeacherMobileAPIView):
    def post(self, request, notice_id):
        if not user_has_features(request.user, NOTICE_VIEW_FEATURES):
            return _forbidden_feature_response("You do not have permission to view notices.")
        notice = teacher_notice_queryset(request).filter(pk=notice_id).first()
        if not notice:
            return api_response(message="Notice not found.", status_code=status.HTTP_404_NOT_FOUND)
        receipt, _created = NoticeRead.objects.get_or_create(notice=notice, user=request.user)
        return api_response(
            {"notice_id": notice.pk, "read_at": receipt.read_at},
            message="Notice marked as read.",
        )


class TeacherMessagesAPI(TeacherMobileAPIView):
    def post(self, request):
        if not user_has_features(request.user, MESSAGE_SEND_FEATURES):
            return _forbidden_feature_response("You do not have permission to send messages to students.")
        serializer = MessageSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        batch_id = serializer.validated_data.get("batch_id")
        if batch_id and not teacher_assigned_batches(request).filter(pk=batch_id).exists():
            return api_response(message="Division not found.", status_code=status.HTTP_404_NOT_FOUND)
        recipient_id = serializer.validated_data.get("recipient_id")
        if recipient_id and not teacher_students_for_batches(teacher_assigned_batches(request)).filter(student_id=recipient_id).exists():
            return api_response(message="Student not found.", status_code=status.HTTP_404_NOT_FOUND)
        return api_response(
            {"message": serializer.validated_data},
            message="Message accepted.",
            status_code=status.HTTP_202_ACCEPTED,
        )


class TeacherExamsAPI(TeacherMobileAPIView):
    def get(self, request):
        if not user_has_features(request.user, EXAM_VIEW_FEATURES):
            return _forbidden_feature_response("You do not have permission to view exams.")
        exams = exam_queryset(request)
        class_id = request.query_params.get("class_id") or request.query_params.get("batch_id")
        if class_id:
            exams = exams.filter(batch_id=class_id)
        course_id = request.query_params.get("course_id")
        if course_id:
            exams = exams.filter(course_id=course_id)
        subject_id = request.query_params.get("subject_id")
        if subject_id:
            exams = exams.filter(subject_id=subject_id)
        search = (request.query_params.get("search") or "").strip()
        if search:
            exams = exams.filter(
                Q(title__icontains=search)
                | Q(instructions__icontains=search)
                | Q(batch__name__icontains=search)
                | Q(course__name__icontains=search)
                | Q(subject__name__icontains=search)
            )
        exam_status = (request.query_params.get("status") or "").lower()
        today = today_date()
        if exam_status == "draft":
            exams = exams.filter(is_published=False)
        elif exam_status == "published":
            exams = exams.filter(is_published=True)
        elif exam_status == "upcoming":
            exams = exams.filter(exam_date__gte=today)
        elif exam_status == "past":
            exams = exams.filter(exam_date__lt=today)
        date_from = parse_api_date(request.query_params.get("date_from"))
        if date_from:
            exams = exams.filter(exam_date__gte=date_from)
        date_to = parse_api_date(request.query_params.get("date_to"))
        if date_to:
            exams = exams.filter(exam_date__lte=date_to)
        exams = exams.annotate(
            question_count=Count("questions", distinct=True),
            submission_count=Count("attempts", filter=Q(attempts__submitted_at__isnull=False), distinct=True),
            result_count=Count("attempts", filter=Q(attempts__submitted_at__isnull=False), distinct=True),
        )
        return self.paginated_response(exams.order_by("-exam_date"), ExamSerializer)

    def post(self, request):
        if not user_has_features(request.user, EXAM_CREATE_FEATURES):
            return _forbidden_feature_response("You do not have permission to create exams.")
        serializer = ExamWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        if data.get("is_published") and not user_has_features(request.user, EXAM_PUBLISH_FEATURES):
            return _forbidden_feature_response("You do not have permission to publish exams.")
        batch = teacher_assigned_batches(request).filter(pk=data["batch_id"]).first()
        if not batch:
            return api_response(message="Division not found.", status_code=status.HTTP_404_NOT_FOUND)
        course, subject, error = _resolve_exam_relations(batch, data)
        if error:
            return error
        exam = Exam.objects.create(
            academic_year=batch.academic_year,
            batch=batch,
            course=course,
            subject=subject,
            title=data["title"],
            exam_date=data["exam_date"],
            duration_minutes=data["duration_minutes"],
            instructions=data.get("instructions", ""),
            allow_rough_work_uploads=data.get("allow_rough_work_uploads", True),
            is_published=data.get("is_published", False),
            show_result_after_submit=data.get("show_result_after_submit", True),
            created_by=request.user,
        )
        return api_response(
            {"exam": ExamSerializer(exam).data},
            message="Exam created.",
            status_code=status.HTTP_201_CREATED,
        )


class TeacherExamDetailAPI(TeacherMobileAPIView):
    def put(self, request, exam_id):
        return self._update(request, exam_id)

    def patch(self, request, exam_id):
        return self._update(request, exam_id)

    def delete(self, request, exam_id):
        if not user_has_features(request.user, EXAM_DELETE_FEATURES):
            return _forbidden_feature_response("You do not have permission to delete exams.")
        exam = teacher_exam_or_none(request, exam_id)
        if not exam:
            return api_response(message="Exam not found.", status_code=status.HTTP_404_NOT_FOUND)
        exam.delete()
        return api_response(message="Exam deleted.")

    def _update(self, request, exam_id):
        if not user_has_features(request.user, EXAM_EDIT_FEATURES):
            return _forbidden_feature_response("You do not have permission to edit or update exams.")
        exam = teacher_exam_or_none(request, exam_id)
        if not exam:
            return api_response(message="Exam not found.", status_code=status.HTTP_404_NOT_FOUND)
        serializer = ExamUpdateSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        edited_details = (
            ("title" in data and data["title"] != exam.title)
            or ("exam_date" in data and data["exam_date"] != exam.exam_date)
            or ("duration_minutes" in data and data["duration_minutes"] != exam.duration_minutes)
            or ("instructions" in data and data["instructions"] != exam.instructions)
        )
        updated_settings = (
            ("batch_id" in data and data["batch_id"] != exam.batch_id)
            or ("course_id" in data and data["course_id"] != exam.course_id)
            or ("subject_id" in data and data["subject_id"] != exam.subject_id)
            or (
                "allow_rough_work_uploads" in data
                and data["allow_rough_work_uploads"] != exam.allow_rough_work_uploads
            )
        )
        if edited_details and not user_has_features(request.user, EXAM_EDIT_ONLY_FEATURES):
            return _forbidden_feature_response(
                "You do not have permission to edit exam title, date, duration, or instructions."
            )
        if updated_settings and not user_has_features(request.user, EXAM_UPDATE_ONLY_FEATURES):
            return _forbidden_feature_response(
                "You do not have permission to update exam division/subject mapping or rough work settings."
            )
        if (
            "is_published" in data
            and data["is_published"] != exam.is_published
            and not user_has_features(request.user, EXAM_PUBLISH_FEATURES)
        ):
            return _forbidden_feature_response("You do not have permission to change exam publish status.")
        if "show_result_after_submit" in data and data["show_result_after_submit"] != exam.show_result_after_submit:
            if data["show_result_after_submit"] and not user_has_features(request.user, RESULT_PUBLISH_FEATURES):
                return _forbidden_feature_response("You do not have permission to publish exam results.")
            if not data["show_result_after_submit"] and not user_has_features(request.user, RESULT_UPDATE_FEATURES):
                return _forbidden_feature_response("You do not have permission to hide exam results.")
        batch = exam.batch
        batch_changed = False
        if "batch_id" in data:
            batch = teacher_assigned_batches(request).filter(pk=data["batch_id"]).first()
            if not batch:
                return api_response(message="Division not found.", status_code=status.HTTP_404_NOT_FOUND)
            batch_changed = batch.pk != exam.batch_id
        course, subject, error = _resolve_exam_relations(batch, data, exam=exam, batch_changed=batch_changed)
        if error:
            return error
        for field in (
            "title",
            "exam_date",
            "duration_minutes",
            "instructions",
            "allow_rough_work_uploads",
            "is_published",
            "show_result_after_submit",
        ):
            if field in data:
                setattr(exam, field, data[field])
        exam.batch = batch
        exam.academic_year = batch.academic_year
        exam.course = course
        exam.subject = subject
        exam.save()
        return api_response({"exam": ExamSerializer(exam).data}, message="Exam updated.")


class TeacherExamPublishAPI(TeacherMobileAPIView):
    def post(self, request, exam_id):
        if not user_has_features(request.user, EXAM_PUBLISH_FEATURES):
            return _forbidden_feature_response("You do not have permission to publish exams.")
        exam = teacher_exam_or_none(request, exam_id)
        if not exam:
            return api_response(message="Exam not found.", status_code=status.HTTP_404_NOT_FOUND)
        if not exam.is_published:
            exam.is_published = True
            exam.save(update_fields=["is_published"])
        return api_response({"exam": ExamSerializer(exam).data}, message="Exam published.")


class TeacherQuestionsAPI(TeacherMobileAPIView):
    parser_classes = [JSONParser, FormParser, MultiPartParser]

    def get(self, request):
        if not user_has_features(request.user, QUESTION_VIEW_FEATURES):
            return _forbidden_feature_response("You do not have permission to view exam questions.")
        questions = question_queryset(request)
        exam_id = request.query_params.get("exam_id")
        if exam_id:
            questions = questions.filter(exam_id=exam_id)
        search = (request.query_params.get("search") or "").strip()
        if search:
            questions = questions.filter(
                Q(text__icontains=search)
                | Q(exam__title__icontains=search)
            )
        questions = questions.order_by("exam__title", "order")
        return self.paginated_response(questions, QuestionSerializer, context={"request": request})

    def post(self, request):
        if not user_has_features(request.user, QUESTION_CREATE_FEATURES):
            return _forbidden_feature_response("You do not have permission to add exam questions.")
        serializer = QuestionWriteSerializer(data=_question_payload_data(request))
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        image = request.FILES.get("image")
        if not data.get("text") and not image:
            return api_response(message="Question text or image is required.", status_code=status.HTTP_400_BAD_REQUEST)
        exam = teacher_exam_or_none(request, data.get("exam_id"))
        if not exam:
            return api_response(message="Exam not found.", status_code=status.HTTP_404_NOT_FOUND)
        with transaction.atomic():
            question = ExamQuestion.objects.create(
                exam=exam,
                text=data.get("text", ""),
                image=image,
                marks=data["marks"],
                order=data.get("order") or (exam.questions.count() + 1),
            )
            _replace_question_options(question, data["options"])
            sync_exam_total_marks(exam)
        return api_response(
            {"question": QuestionSerializer(question, context={"request": request}).data},
            message="Question created.",
            status_code=status.HTTP_201_CREATED,
        )


class TeacherQuestionDetailAPI(TeacherMobileAPIView):
    parser_classes = [JSONParser, FormParser, MultiPartParser]

    def put(self, request, question_id):
        return self._update(request, question_id)

    def patch(self, request, question_id):
        return self._update(request, question_id)

    def delete(self, request, question_id):
        if not user_has_features(request.user, QUESTION_DELETE_FEATURES):
            return _forbidden_feature_response("You do not have permission to delete exam questions.")
        question = teacher_question_or_none(request, question_id)
        if not question:
            return api_response(message="Question not found.", status_code=status.HTTP_404_NOT_FOUND)
        exam = question.exam
        question.delete()
        sync_exam_total_marks(exam)
        return api_response(message="Question deleted.")

    def _update(self, request, question_id):
        if not user_has_features(request.user, QUESTION_EDIT_FEATURES):
            return _forbidden_feature_response("You do not have permission to edit or update exam questions.")
        question = teacher_question_or_none(request, question_id)
        if not question:
            return api_response(message="Question not found.", status_code=status.HTTP_404_NOT_FOUND)
        serializer = QuestionUpdateSerializer(data=_question_payload_data(request), partial=True)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        image = request.FILES.get("image")
        existing_options = list(question.options.order_by("order", "pk"))
        options_sent = "options" in data
        option_text_changed = options_sent and (
            [opt["text"] for opt in data["options"]] != [opt.text for opt in existing_options]
        )
        option_answer_or_order_changed = options_sent and (
            [bool(opt.get("is_correct", False)) for opt in data["options"]]
            != [bool(opt.is_correct) for opt in existing_options]
            or [opt.get("order") or idx for idx, opt in enumerate(data["options"], start=1)]
            != [opt.order for opt in existing_options]
        )
        edited_content = (
            ("text" in data and data["text"] != question.text)
            or bool(image)
            or (bool(data.get("remove_image")) and bool(question.image))
            or option_text_changed
        )
        updated_scoring = (
            ("marks" in data and data["marks"] != question.marks)
            or ("order" in data and data["order"] != question.order)
            or ("exam_id" in data and data["exam_id"] != question.exam_id)
            or option_answer_or_order_changed
        )
        if edited_content and not user_has_features(request.user, QUESTION_EDIT_ONLY_FEATURES):
            return _forbidden_feature_response(
                "You do not have permission to edit question text, image, or option labels."
            )
        if updated_scoring and not user_has_features(request.user, QUESTION_UPDATE_ONLY_FEATURES):
            return _forbidden_feature_response(
                "You do not have permission to update question marks, order, or correct answer."
            )
        if "text" in data and not data.get("text") and not (image or question.image):
            return api_response(message="Question text or image is required.", status_code=status.HTTP_400_BAD_REQUEST)
        exam = question.exam
        if "exam_id" in data:
            exam = teacher_exam_or_none(request, data["exam_id"])
            if not exam:
                return api_response(message="Exam not found.", status_code=status.HTTP_404_NOT_FOUND)
        with transaction.atomic():
            old_exam = question.exam
            if "text" in data:
                question.text = data["text"]
            if data.get("remove_image") and question.image:
                question.image.delete(save=False)
                question.image = ""
            if image:
                if question.image:
                    question.image.delete(save=False)
                question.image = image
            if "marks" in data:
                question.marks = data["marks"]
            if "order" in data:
                question.order = data["order"]
            question.exam = exam
            question.save()
            if "options" in data:
                _replace_question_options(question, data["options"])
            sync_exam_total_marks(exam)
            if old_exam.pk != exam.pk:
                sync_exam_total_marks(old_exam)
        return api_response({"question": QuestionSerializer(question, context={"request": request}).data}, message="Question updated.")


class TeacherSubmissionsAPI(TeacherMobileAPIView):
    def get(self, request):
        if not user_has_features(request.user, SUBMISSION_VIEW_FEATURES):
            return _forbidden_feature_response("You do not have permission to view submissions.")
        attempts = _filter_attempts(request, attempts_queryset(request))
        return _attempts_paginated_response(self, attempts.order_by("-started_at"))


class TeacherSubmissionForceSubmitAPI(TeacherMobileAPIView):
    def post(self, request, attempt_id):
        if not user_has_features(request.user, SUBMISSION_UPDATE_FEATURES):
            return _forbidden_feature_response("You do not have permission to force submit attempts.")
        attempt = teacher_attempt_or_none(request, attempt_id)
        if not attempt:
            return api_response(message="Submission not found.", status_code=status.HTTP_404_NOT_FOUND)
        if not attempt.is_submitted:
            attempt.submitted_at = timezone.now()
            attempt.save(update_fields=["submitted_at"])
        recalculate_exam_attempt(attempt)
        return api_response({"submission": AttemptSerializer(attempt).data}, message="Submission force submitted.")


class TeacherSubmissionResetAPI(TeacherMobileAPIView):
    def post(self, request, attempt_id):
        if not user_has_features(request.user, SUBMISSION_DELETE_FEATURES):
            return _forbidden_feature_response("You do not have permission to reset submissions.")
        attempt = teacher_attempt_or_none(request, attempt_id)
        if not attempt:
            return api_response(message="Submission not found.", status_code=status.HTTP_404_NOT_FOUND)
        exam_id = attempt.exam_id
        student_id = attempt.student_id
        ExamResult.objects.filter(exam_id=exam_id, student_id=student_id).delete()
        attempt.delete()
        return api_response(message="Submission reset.")


class TeacherSubmissionReviewAPI(TeacherMobileAPIView):
    def get(self, request, attempt_id):
        if not user_has_features(request.user, SUBMISSION_VIEW_FEATURES):
            return _forbidden_feature_response("You do not have permission to review submissions.")
        attempt = _teacher_review_attempt(request, attempt_id)
        if not attempt:
            return api_response(message="Submission not found.", status_code=status.HTTP_404_NOT_FOUND)
        recalculate_exam_attempt(attempt)
        attempt.refresh_from_db()
        return api_response(_attempt_review_payload(request, attempt))

    def patch(self, request, attempt_id):
        if not user_has_features(request.user, SUBMISSION_EDIT_FEATURES):
            return _forbidden_feature_response("You do not have permission to edit student answers.")
        attempt = _teacher_review_attempt(request, attempt_id)
        if not attempt:
            return api_response(message="Submission not found.", status_code=status.HTTP_404_NOT_FOUND)
        answers = request.data.get("answers", [])
        if not isinstance(answers, list):
            return api_response(message="Answers must be a list.", status_code=status.HTTP_400_BAD_REQUEST)
        questions = {question.pk: question for question in attempt.exam.questions.prefetch_related("options")}
        with transaction.atomic():
            for answer in answers:
                if not isinstance(answer, dict):
                    continue
                question_id = answer.get("question_id")
                try:
                    question_id = int(question_id)
                except (TypeError, ValueError):
                    continue
                question = questions.get(question_id)
                if not question:
                    continue
                option_id = answer.get("option_id")
                selected_option = None
                if option_id not in (None, "", 0, "0"):
                    selected_option = question.options.filter(pk=option_id).first()
                    if not selected_option:
                        return api_response(
                            message="Selected option does not belong to the question.",
                            status_code=status.HTTP_400_BAD_REQUEST,
                        )
                ExamQuestionAttempt.objects.update_or_create(
                    attempt=attempt,
                    question=question,
                    defaults={"selected_option": selected_option},
                )
            recalculate_exam_attempt(attempt)
        attempt.refresh_from_db()
        return api_response(_attempt_review_payload(request, attempt), message="Student answers updated.")


class TeacherResultsAPI(TeacherMobileAPIView):
    def get(self, request):
        if not user_has_features(request.user, RESULT_VIEW_FEATURES):
            return _forbidden_feature_response("You do not have permission to view exam results.")
        attempts = _filter_attempts(request, submitted_attempts_queryset(request))
        return _attempts_paginated_response(
            self,
            attempts.order_by(
                "exam__batch__name",
                "student__roll_number",
                "academic_session__admission_number",
                "student__user__first_name",
                "student__user__last_name",
                "-submitted_at",
            ),
            extra_summary={"not_attempted": _result_not_attempted_count(request)},
        )


class TeacherResultPublishAPI(TeacherMobileAPIView):
    def post(self, request, exam_id):
        if not user_has_features(request.user, RESULT_PUBLISH_FEATURES):
            return _forbidden_feature_response("You do not have permission to publish exam results.")
        exam = teacher_exam_or_none(request, exam_id)
        if not exam:
            return api_response(message="Exam not found.", status_code=status.HTTP_404_NOT_FOUND)
        if not exam.show_result_after_submit:
            exam.show_result_after_submit = True
            exam.save(update_fields=["show_result_after_submit"])
            transaction.on_commit(lambda exam_id=exam.pk: notify_exam_results_declared(exam_id))
        return api_response({"exam": ExamSerializer(exam).data}, message="Results published.")


class TeacherResultHideAPI(TeacherMobileAPIView):
    def post(self, request, exam_id):
        if not user_has_features(request.user, RESULT_UPDATE_FEATURES):
            return _forbidden_feature_response("You do not have permission to hide or update result visibility.")
        exam = teacher_exam_or_none(request, exam_id)
        if not exam:
            return api_response(message="Exam not found.", status_code=status.HTTP_404_NOT_FOUND)
        if exam.show_result_after_submit:
            exam.show_result_after_submit = False
            exam.save(update_fields=["show_result_after_submit"])
        return api_response({"exam": ExamSerializer(exam).data}, message="Results hidden.")


class TeacherAttendanceReportAPI(TeacherMobileAPIView):
    renderer_classes = [JSONRenderer, TeacherPdfRenderer, TeacherExcelRenderer, TeacherXlsxRenderer]

    def get(self, request):
        if not user_has_features(request.user, ATTENDANCE_REPORT_VIEW_FEATURES):
            return _forbidden_feature_response("You do not have permission to view attendance reports.")
        can_export = user_has_features(request.user, ATTENDANCE_REPORT_EXPORT_FEATURES)
        export_format = (request.query_params.get("format") or "").strip().lower()
        if export_format in {"pdf", "excel", "xlsx"} and not can_export:
            return _forbidden_feature_response("You do not have permission to export attendance reports.")
        records = _filter_attendance_report(request)
        counts = records.aggregate(
            total=Count("pk"),
            present=Count("pk", filter=Q(status=Attendance.Status.PRESENT)),
            absent=Count("pk", filter=Q(status=Attendance.Status.ABSENT)),
            late=Count("pk", filter=Q(status=Attendance.Status.LATE)),
        )
        total = counts["total"]
        payload = {
            "report_type": "attendance",
            "filters": _report_filters_payload(request),
            "summary": {
                "total": total,
                "present": counts["present"],
                "absent": counts["absent"],
                "late": counts["late"],
                "rate": round((counts["present"] / total) * 100, 1) if total else 0,
            },
            "class_summaries": _attendance_class_summaries(records),
            "student_summaries": _attendance_student_summaries(records),
            "export_hooks": _export_hooks(request, "attendance") if can_export else {},
        }
        export_response = _report_export_response(request, payload)
        if export_response:
            return export_response
        return api_response(payload)


class TeacherResultReportAPI(TeacherMobileAPIView):
    renderer_classes = [JSONRenderer, TeacherPdfRenderer, TeacherExcelRenderer, TeacherXlsxRenderer]

    def get(self, request):
        if not user_has_features(request.user, RESULT_REPORT_VIEW_FEATURES):
            return _forbidden_feature_response("You do not have permission to view result reports.")
        can_export = user_has_features(request.user, RESULT_REPORT_EXPORT_FEATURES)
        export_format = (request.query_params.get("format") or "").strip().lower()
        if export_format in {"pdf", "excel", "xlsx"} and not can_export:
            return _forbidden_feature_response("You do not have permission to export result reports.")
        attempts = _filter_result_report_attempts(request)
        student_summaries = _result_student_summaries(request, attempts)
        payload = {
            "report_type": "results",
            "metadata": _report_metadata_payload(request, "results"),
            "filters": _report_filters_payload(request),
            "summary": _result_report_summary(student_summaries),
            "class_summaries": _result_class_summaries(student_summaries),
            "student_summaries": _public_result_student_rows(student_summaries),
            "export_hooks": _export_hooks(request, "results") if can_export else {},
        }
        export_response = _report_export_response(request, payload)
        if export_response:
            return export_response
        return api_response(payload)


def _resolve_exam_relations(batch, data, *, exam=None, batch_changed=False):
    course = exam.course if exam and not batch_changed and "course_id" not in data else None
    subject = exam.subject if exam and not batch_changed and "subject_id" not in data else None
    course, subject, error = _resolve_batch_course_subject(
        batch,
        data,
        default_course=course,
        default_subject=subject,
    )
    if error:
        return None, None, error
    return course, subject, None


def _filter_attempts(request, attempts):
    exam_id = request.query_params.get("exam_id")
    if exam_id:
        attempts = attempts.filter(exam_id=exam_id)
    class_id = request.query_params.get("class_id") or request.query_params.get("batch_id")
    if class_id:
        attempts = attempts.filter(exam__batch_id=class_id)
    student_id = request.query_params.get("student_id")
    if student_id:
        attempts = attempts.filter(student_id=student_id)
    status_filter = (request.query_params.get("status") or "").lower()
    if status_filter in {"submitted", "completed"}:
        attempts = attempts.filter(submitted_at__isnull=False)
    elif status_filter in {"in_progress", "pending"}:
        attempts = attempts.filter(submitted_at__isnull=True)
    search = (request.query_params.get("search") or "").strip()
    if search:
        attempts = attempts.filter(
            Q(exam__title__icontains=search)
            | Q(academic_session__admission_number__icontains=search)
            | Q(student__admission_number__icontains=search)
            | Q(student__roll_number__icontains=search)
            | Q(student__user__first_name__icontains=search)
            | Q(student__user__last_name__icontains=search)
            | Q(student__user__username__icontains=search)
        )
    return attempts


def _filter_result_report_attempts(request):
    attempts = attempts_queryset(request)
    exam_id = request.query_params.get("exam_id")
    if exam_id:
        attempts = attempts.filter(exam_id=exam_id)
    class_id = request.query_params.get("class_id") or request.query_params.get("batch_id")
    if class_id:
        attempts = attempts.filter(exam__batch_id=class_id)
    student_id = request.query_params.get("student_id")
    if student_id:
        attempts = attempts.filter(student_id=student_id)
    date_from = parse_api_date(request.query_params.get("date_from"))
    if date_from:
        attempts = attempts.filter(exam__exam_date__gte=date_from)
    date_to = parse_api_date(request.query_params.get("date_to"))
    if date_to:
        attempts = attempts.filter(exam__exam_date__lte=date_to)
    search = (request.query_params.get("search") or "").strip()
    if search:
        attempts = attempts.filter(
            Q(exam__title__icontains=search)
            | Q(academic_session__admission_number__icontains=search)
            | Q(student__admission_number__icontains=search)
            | Q(student__roll_number__icontains=search)
            | Q(student__user__first_name__icontains=search)
            | Q(student__user__last_name__icontains=search)
            | Q(student__user__username__icontains=search)
        )
    return attempts


def _filter_attendance_report(request):
    date_from = parse_api_date(request.query_params.get("date_from"))
    date_to = parse_api_date(request.query_params.get("date_to"))
    selected_date = parse_api_date(request.query_params.get("date"))
    records = Attendance.objects.filter(
        batch__in=teacher_assigned_batches(request),
    ).select_related("academic_session", "student", "student__user", "batch")
    if date_from:
        records = records.filter(date__gte=date_from)
    if date_to:
        records = records.filter(date__lte=date_to)
    if selected_date and not date_from and not date_to:
        records = records.filter(date=selected_date)
    if not (date_from or date_to or selected_date):
        records = records.filter(date=today_date())
    class_id = request.query_params.get("class_id") or request.query_params.get("batch_id")
    if class_id:
        records = records.filter(batch_id=class_id)
    status_filter = request.query_params.get("status", "")
    if status_filter in Attendance.Status.values:
        records = records.filter(status=status_filter)
    search = (request.query_params.get("search") or "").strip()
    if search:
        records = records.filter(
            Q(academic_session__admission_number__icontains=search)
            | Q(student__admission_number__icontains=search)
            | Q(student__roll_number__icontains=search)
            | Q(student__user__first_name__icontains=search)
            | Q(student__user__last_name__icontains=search)
            | Q(student__user__username__icontains=search)
        )
    return records


def _attendance_class_summaries(records):
    return [
        {
            "class_id": row["batch_id"],
            "class_name": row["batch__name"],
            "total": row["total"],
            "present": row["present"],
            "absent": row["absent"],
            "late": row["late"],
            "rate": round((row["present"] / row["total"]) * 100, 1) if row["total"] else 0,
        }
        for row in records.values("batch_id", "batch__name")
        .annotate(
            total=Count("pk"),
            present=Count("pk", filter=Q(status=Attendance.Status.PRESENT)),
            absent=Count("pk", filter=Q(status=Attendance.Status.ABSENT)),
            late=Count("pk", filter=Q(status=Attendance.Status.LATE)),
        )
        .order_by("batch__name")
    ]


def _attendance_student_summaries(records):
    summaries = {}
    for record in records.order_by("batch__name", "student__roll_number", "academic_session__admission_number"):
        key = (record.student_id, record.batch_id)
        item = summaries.setdefault(
            key,
            {
                "student_id": record.student_id,
                "student_name": student_display_name(record.student),
                "roll_number": record.student.roll_number or "",
                "admission_number": record.academic_session.admission_number or record.student.admission_number,
                "class_name": record.batch.name,
                "total": 0,
                "present": 0,
                "absent": 0,
                "late": 0,
                "rate": 0,
            },
        )
        item["total"] += 1
        if record.status == Attendance.Status.PRESENT:
            item["present"] += 1
        elif record.status == Attendance.Status.ABSENT:
            item["absent"] += 1
        elif record.status == Attendance.Status.LATE:
            item["late"] += 1
    for item in summaries.values():
        item["rate"] = round((item["present"] / item["total"]) * 100, 1) if item["total"] else 0
    return sorted(summaries.values(), key=_attendance_row_sort_key)


def _attendance_row_sort_key(row):
    roll_number = str(row.get("roll_number") or "")
    roll_digits = "".join(ch for ch in roll_number if ch.isdigit())
    roll_value = int(roll_digits) if roll_digits else 10**9
    return (
        row.get("class_name") or "",
        roll_value,
        roll_number,
        row.get("admission_number") or "",
        row.get("student_name") or "",
    )


def _result_class_summaries(student_rows):
    summaries = {}
    for row in student_rows:
        item = summaries.setdefault(
            row["class_id"],
            {
                "class_id": row["class_id"],
                "class_name": row["class_name"],
                "total": 0,
                "submitted": 0,
                "_score": 0,
                "_marks": 0,
                "average_percentage": 0,
            },
        )
        item["total"] += 1
        item["submitted"] += 1 if row["status"] == "submitted" else 0
        item["_score"] += row.get("_score", 0)
        item["_marks"] += row.get("_marks", 0)
    rows = []
    for item in summaries.values():
        item["average_percentage"] = _percentage_from_totals(item.pop("_score"), item.pop("_marks"))
        rows.append(item)
    return sorted(rows, key=lambda row: row["class_name"])


def _result_student_summaries(request, attempts):
    batches = _result_report_batches(request)
    enrollments = StudentEnrollment.objects.filter(
        batch__in=batches,
        status=StudentEnrollment.Status.ACTIVE,
        academic_session__status=StudentAcademicSession.Status.ACTIVE,
        student__is_active=True,
    ).select_related(
        "batch",
        "academic_session",
        "student",
        "student__user",
    ).distinct()
    student_id = request.query_params.get("student_id")
    if student_id:
        enrollments = enrollments.filter(student_id=student_id)
    search = (request.query_params.get("search") or "").strip()
    if search:
        enrollments = enrollments.filter(
            Q(academic_session__admission_number__icontains=search)
            | Q(student__admission_number__icontains=search)
            | Q(student__roll_number__icontains=search)
            | Q(student__user__first_name__icontains=search)
            | Q(student__user__last_name__icontains=search)
            | Q(student__user__username__icontains=search)
        )
    attempts_by_scope = {}
    for attempt in attempts.select_related("exam", "exam__batch", "academic_session", "student", "student__user"):
        key = (attempt.student_id, attempt.exam.batch_id, attempt.academic_session_id)
        attempts_by_scope.setdefault(key, []).append(attempt)
    question_counts, exam_question_counts = _result_report_question_counts(request, batches)
    rows = []
    seen = set()
    for enrollment in enrollments:
        key = (enrollment.student_id, enrollment.batch_id, enrollment.academic_session_id)
        if key in seen:
            continue
        seen.add(key)
        student = enrollment.student
        session = enrollment.academic_session
        scoped_attempts = attempts_by_scope.get(key, [])
        row = _empty_result_student_row(enrollment, question_counts.get(enrollment.batch_id, 0))
        for attempt in scoped_attempts:
            correct = int(attempt.correct_count or 0)
            wrong = int(attempt.wrong_count or 0)
            row["unattempted_questions"] -= exam_question_counts.get(attempt.exam_id, 0)
            row["total"] += 1
            row["submitted"] += 1 if attempt.is_submitted else 0
            row["attempted_questions"] += correct + wrong
            row["unattempted_questions"] += int(attempt.unattempted_count or 0)
            row["correct_count"] += correct
            row["wrong_count"] += wrong
            row["_score"] += float(attempt.score or 0)
            row["_marks"] += float(attempt.total_marks or 0)
        if scoped_attempts:
            row["status"] = "submitted" if row["submitted"] else "in_progress"
            row["unattempted_questions"] = max(row["unattempted_questions"], 0)
        row["student_name"] = student_display_name(student)
        row["admission_number"] = session.admission_number or student.admission_number
        row["percentage"] = _percentage_from_totals(row["_score"], row["_marks"])
        row["average_percentage"] = row["percentage"]
        rows.append(row)
    return sorted(rows, key=_result_row_sort_key)


def _result_report_batches(request):
    batches = teacher_assigned_batches(request)
    exam_id = request.query_params.get("exam_id")
    if exam_id:
        exam = teacher_exam_or_none(request, exam_id)
        if not exam:
            return batches.none()
        return batches.filter(pk=exam.batch_id)
    class_id = request.query_params.get("class_id") or request.query_params.get("batch_id")
    if class_id:
        batches = batches.filter(pk=class_id)
    return batches


def _result_report_question_counts(request, batches):
    exams = Exam.objects.filter(batch__in=batches)
    exam_id = request.query_params.get("exam_id")
    if exam_id:
        exams = exams.filter(pk=exam_id)
    date_from = parse_api_date(request.query_params.get("date_from"))
    if date_from:
        exams = exams.filter(exam_date__gte=date_from)
    date_to = parse_api_date(request.query_params.get("date_to"))
    if date_to:
        exams = exams.filter(exam_date__lte=date_to)
    batch_counts = {}
    exam_counts = {}
    for row in exams.values("pk").annotate(question_count=Count("questions")):
        exam_counts[row["pk"]] = row["question_count"]
    for row in exams.values("batch_id").annotate(question_count=Count("questions")):
        batch_counts[row["batch_id"]] = row["question_count"]
    return batch_counts, exam_counts


def _empty_result_student_row(enrollment, question_count):
    student = enrollment.student
    return {
        "student_id": student.pk,
        "student_name": student_display_name(student),
        "roll_number": student.roll_number or "",
        "admission_number": enrollment.academic_session.admission_number or student.admission_number,
        "class_id": enrollment.batch_id,
        "class_name": enrollment.batch.name,
        "status": "not_attempted",
        "total": 0,
        "submitted": 0,
        "attempted_questions": 0,
        "unattempted_questions": question_count,
        "correct_count": 0,
        "wrong_count": 0,
        "_score": 0,
        "_marks": 0,
        "percentage": 0,
        "average_percentage": 0,
    }


def _result_row_sort_key(row):
    roll_number = str(row.get("roll_number") or "")
    roll_digits = "".join(ch for ch in roll_number if ch.isdigit())
    roll_value = int(roll_digits) if roll_digits else 10**9
    return (
        row.get("class_name") or "",
        roll_value,
        roll_number,
        row.get("admission_number") or "",
        row.get("student_name") or "",
    )


def _result_report_summary(student_rows):
    total = len(student_rows)
    submitted = sum(1 for row in student_rows if row["status"] == "submitted")
    in_progress = sum(1 for row in student_rows if row["status"] == "in_progress")
    not_attempted = sum(1 for row in student_rows if row["status"] == "not_attempted")
    score = sum(row.get("_score", 0) for row in student_rows)
    marks = sum(row.get("_marks", 0) for row in student_rows)
    return {
        "total": total,
        "submitted": submitted,
        "in_progress": in_progress,
        "not_attempted": not_attempted,
        "average_percentage": _percentage_from_totals(score, marks),
    }


def _public_result_student_rows(student_rows):
    return [
        {key: value for key, value in row.items() if key not in {"_score", "_marks"}}
        for row in student_rows
    ]


def _percentage_from_totals(score, marks):
    return round((float(score or 0) / float(marks or 0)) * 100, 1) if marks else 0


def _report_filters_payload(request):
    allowed = ("class_id", "batch_id", "student_id", "exam_id", "status", "search", "date", "date_from", "date_to")
    return {key: request.query_params.get(key) for key in allowed if request.query_params.get(key)}


def _export_hooks(request, report_type):
    if report_type == "results" and not request.query_params.get("exam_id"):
        return {}
    hooks = {}
    for export_format, label in (("pdf", "PDF"), ("excel", "Excel")):
        params = request.query_params.copy()
        params["format"] = export_format
        hooks[export_format] = {
            "label": label,
            "method": "GET",
            "url": request.build_absolute_uri(f"{request.path}?{params.urlencode()}"),
            "filename": f"teacher-{report_type}-report.{ 'xlsx' if export_format == 'excel' else 'pdf' }",
            "requires_auth": True,
        }
    return hooks


def _report_export_response(request, payload):
    export_format = (request.query_params.get("format") or "").strip().lower()
    if export_format not in {"pdf", "excel", "xlsx"}:
        return None
    report_type = payload["report_type"]
    if report_type == "results" and not request.query_params.get("exam_id"):
        return JsonResponse(
            {"detail": "Select one exam before exporting the result report."},
            status=400,
        )
    extension = "xlsx" if export_format in {"excel", "xlsx"} else "pdf"
    filename = f"teacher-{report_type}-report.{extension}"
    if extension == "xlsx":
        content = _build_report_workbook(payload)
        content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    else:
        content = _build_report_pdf(payload)
        content_type = "application/pdf"
    response = HttpResponse(content, content_type=content_type)
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["X-Export-Filename"] = filename
    return response


def _report_metadata_payload(request, report_type):
    user = request.user
    profile = getattr(user, "profile", None)
    institute = getattr(profile, "institute", None)
    teacher_name = user.get_full_name() or user.username
    exam_id = request.query_params.get("exam_id")
    selected_exam = teacher_exam_or_none(request, exam_id) if exam_id else None
    exam_label = selected_exam.title if selected_exam else "All Exams"
    exam_date = selected_exam.exam_date.isoformat() if selected_exam else "All Dates"
    report_state = "Total Result Report" if report_type == "results" else "Total Attendance Report"
    return {
        "institute_name": getattr(institute, "name", "") or "Institute",
        "institute_address": getattr(institute, "address", "") or "",
        "institute_phone": getattr(institute, "phone", "") or "",
        "institute_email": getattr(institute, "email", "") or "",
        "teacher_name": teacher_name,
        "exam_name": exam_label,
        "exam_date": exam_date,
        "report_state": report_state,
    }


def _build_report_workbook(payload):
    workbook = Workbook()
    summary = workbook.active
    summary.title = "Summary"
    _write_report_summary_sheet(summary, payload)
    class_sheet = workbook.create_sheet("Division Summary")
    _write_sheet(class_sheet, _summary_headers(payload["report_type"], class_rows=True), payload["class_summaries"])
    student_sheet = workbook.create_sheet("Student Summary")
    _write_sheet(student_sheet, _summary_headers(payload["report_type"], class_rows=False), payload["student_summaries"])
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


def _write_sheet(sheet, headers, rows):
    sheet.freeze_panes = "A2"
    sheet.append(headers)
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="111827")
        cell.alignment = Alignment(horizontal="center")
        cell.border = Border(bottom=Side(style="thin", color="CBD5E1"))
    for row in rows:
        if isinstance(row, dict):
            sheet.append([row.get(_header_key(header), "") for header in headers])
        else:
            sheet.append(list(row))
    for data_row in sheet.iter_rows(min_row=2):
        for cell in data_row:
            cell.border = Border(bottom=Side(style="thin", color="E5E7EB"))
            cell.alignment = Alignment(vertical="center")
    for index, header in enumerate(headers, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = max(14, len(header) + 2)


def _write_report_summary_sheet(sheet, payload):
    title = _report_title(payload)
    generated_at = timezone.now().strftime("%d-%m-%Y %I:%M %p")
    metadata = payload.get("metadata") or {}
    sheet.merge_cells("A1:D1")
    if payload["report_type"] == "results":
        sheet["A1"] = metadata.get("institute_name") or "Institute"
    else:
        sheet["A1"] = f"Teacher {title}"
    sheet["A1"].font = Font(bold=True, size=16, color="FFFFFF")
    sheet["A1"].fill = PatternFill("solid", fgColor="111827")
    sheet["A1"].alignment = Alignment(horizontal="center")
    if payload["report_type"] == "results":
        sheet.merge_cells("A2:D2")
        sheet["A2"] = f"Teacher {title} | {metadata.get('report_state', 'Total Result Report')}"
        sheet["A2"].font = Font(bold=True, size=13, color="111827")
        sheet["A2"].fill = PatternFill("solid", fgColor="EDE9FE")
        sheet["A2"].alignment = Alignment(horizontal="center")
        sheet["A3"] = "Generated"
        sheet["B3"] = generated_at
        sheet["A3"].font = Font(bold=True)
    else:
        sheet["A2"] = "Generated"
        sheet["B2"] = generated_at
        sheet["A2"].font = Font(bold=True)
    detail_rows = (
        [
            ("Report Header", "School Details"),
            ("Institute", metadata.get("institute_name", "")),
            ("Address", metadata.get("institute_address", "")),
            ("Phone", metadata.get("institute_phone", "")),
            ("Email", metadata.get("institute_email", "")),
            ("Teacher", metadata.get("teacher_name", "")),
            ("Exam", metadata.get("exam_name", "")),
            ("Exam Date", metadata.get("exam_date", "")),
            ("Report State", metadata.get("report_state", "")),
        ]
        if payload["report_type"] == "results"
        else []
    )
    for label, value in detail_rows:
        if value:
            sheet.append([label, value])

    sheet.append([])
    _write_summary_section(sheet, "Overall Totals", _summary_rows(payload["summary"]))
    sheet.append([])
    _write_summary_section(sheet, "Applied Filters", _filter_rows(payload["filters"]))
    sheet.append([])
    sheet.append(["Included Sheets", "Division Summary", "Student Summary"])

    for row in sheet.iter_rows():
        for cell in row:
            cell.alignment = Alignment(vertical="center")
            cell.border = Border(bottom=Side(style="thin", color="E5E7EB"))
    for column, width in {"A": 24, "B": 24, "C": 24, "D": 24}.items():
        sheet.column_dimensions[column].width = width


def _write_summary_section(sheet, title, rows):
    start_row = sheet.max_row + 1
    sheet.merge_cells(start_row=start_row, start_column=1, end_row=start_row, end_column=2)
    title_cell = sheet.cell(row=start_row, column=1, value=title)
    title_cell.font = Font(bold=True, color="FFFFFF")
    title_cell.fill = PatternFill("solid", fgColor="0F766E")
    sheet.append(["Metric", "Value"])
    for cell in sheet[sheet.max_row]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="334155")
    for label, value in rows:
        sheet.append([label, value])


def _summary_rows(summary):
    return [(key.replace("_", " ").title(), value) for key, value in summary.items()]


def _filter_rows(filters):
    if not filters:
        return [("Filters", "None")]
    return [(key.replace("_", " ").title(), value) for key, value in filters.items()]


def _report_title(payload):
    return "Attendance Report" if payload["report_type"] == "attendance" else "Result Report"


def _summary_headers(report_type, *, class_rows):
    if report_type == "attendance":
        if class_rows:
            return ["Division Name", "Total", "Present", "Absent", "Late", "Rate"]
        return ["Roll Number", "Student Name", "Admission Number", "Division Name", "Total", "Present", "Absent", "Late", "Rate"]
    if class_rows:
        return ["Division Name", "Total", "Submitted", "Average Percentage"]
    return [
        "Roll Number",
        "Admission Number",
        "Student Name",
        "Division Name",
        "Status",
        "Attempted Questions",
        "Unattempted Questions",
        "Correct Count",
        "Wrong Count",
        "Percentage",
    ]


def _header_key(header):
    key = header.lower().replace(" ", "_")
    return "class_name" if key == "division_name" else key


def _build_report_pdf(payload):
    title = _report_title(payload)
    metadata = payload.get("metadata") or {}
    width = 842
    height = 595
    rows = payload["student_summaries"] or payload["class_summaries"]
    chunks = [rows[index:index + 16] for index in range(0, len(rows), 16)] or [[]]
    pages = []
    if payload["report_type"] == "attendance":
        pages.append(_build_attendance_pdf_cover(payload, title, width, height))
    for page_number, chunk in enumerate(chunks, start=1):
        display_page = page_number + (1 if payload["report_type"] == "attendance" else 0)
        total_pages = len(chunks) + (1 if payload["report_type"] == "attendance" else 0)
        stream = pdf_rect(0, 525, width, 70, "0.278 0.333 0.412")
        stream += pdf_text(30, 572, metadata.get("institute_name") or "Institute", 18, "F2", "1 1 1")
        stream += pdf_text(30, 554, f"Teacher {title} | {metadata.get('report_state', '')}", 10, "F2", "0.93 0.96 1")
        stream += pdf_text(
            30,
            538,
            f"Teacher: {metadata.get('teacher_name', '-')} | Exam: {metadata.get('exam_name', '-')} | Exam Date: {metadata.get('exam_date', '-')}",
            8,
            "F1",
            "1 1 1",
        )
        stream += pdf_text(730, 552, f"Page {display_page}/{total_pages}", 8, "F1", "1 1 1")
        summary_items = list(payload["summary"].items())[:4]
        for index, (key, value) in enumerate(summary_items):
            x = 30 + (index * 150)
            stream += pdf_rect(x, 502, 136, 31, "0.95 0.97 1")
            stream += pdf_text(x + 7, 520, key.replace("_", " ").title(), 7, "F1", "0.39 0.45 0.55")
            stream += pdf_text(x + 7, 507, str(value), 11, "F2", "0.06 0.09 0.16")
        headers = _pdf_headers(payload["report_type"])
        widths = _pdf_widths(payload["report_type"])
        y = 470
        stream += pdf_rect(30, y - 6, sum(widths), 22, "0.06 0.09 0.16")
        x = 30
        for header, col_width in zip(headers, widths):
            stream += pdf_text(x + 4, y, header, 7, "F2", "1 1 1")
            x += col_width
        y -= 25
        for row in chunk:
            stream += pdf_rect(30, y - 5, sum(widths), 20, "0.98 0.99 1")
            values = _pdf_row_values(payload["report_type"], row)
            x = 30
            for value, col_width in zip(values, widths):
                stream += pdf_text(x + 4, y, str(value)[:28], 6.5, "F1", "0.06 0.09 0.16")
                x += col_width
            y -= 22
        stream += pdf_text(30, 28, "UltraCoachMatrix teacher mobile export", 8, "F1", "0.39 0.45 0.55")
        pages.append(stream)
    return build_pdf_document(pages, width=width, height=height)


def _build_attendance_pdf_cover(payload, title, width, height):
    generated_at = timezone.now().strftime("%d-%m-%Y %I:%M %p")
    summary = payload["summary"]
    stream = pdf_rect(0, 520, width, 75, "0.06 0.09 0.16")
    stream += pdf_text(34, 565, f"Teacher {title}", 22, "F2", "1 1 1")
    stream += pdf_text(34, 545, f"Generated {generated_at}", 9, "F1", "0.86 0.91 0.98")
    stream += pdf_text(730, 545, "Page 1", 9, "F1", "0.86 0.91 0.98")

    cards = [
        ("Total Records", summary.get("total", 0), "0.91 0.95 1"),
        ("Present", summary.get("present", 0), "0.88 0.98 0.92"),
        ("Absent", summary.get("absent", 0), "1 0.91 0.92"),
        ("Late", summary.get("late", 0), "1 0.96 0.86"),
        ("Attendance Rate", f"{summary.get('rate', 0)}%", "0.9 0.98 1"),
    ]
    for index, (label, value, color) in enumerate(cards):
        x = 34 + (index * 154)
        stream += pdf_rect(x, 438, 138, 58, color)
        stream += pdf_text(x + 10, 475, label, 8, "F1", "0.39 0.45 0.55")
        stream += pdf_text(x + 10, 452, str(value), 18, "F2", "0.06 0.09 0.16")

    stream += pdf_text(34, 400, "Applied Filters", 14, "F2", "0.06 0.09 0.16")
    filter_rows = _filter_rows(payload["filters"])
    y = 372
    for index, (label, value) in enumerate(filter_rows[:10]):
        x = 34 if index < 5 else 430
        row_y = y - ((index % 5) * 36)
        stream += pdf_rect(x, row_y - 8, 350, 26, "0.98 0.99 1")
        stream += pdf_text(x + 10, row_y + 6, label, 8, "F2", "0.39 0.45 0.55")
        stream += pdf_text(x + 135, row_y + 6, str(value)[:32], 8, "F1", "0.06 0.09 0.16")

    stream += pdf_text(34, 150, "Report Sections", 14, "F2", "0.06 0.09 0.16")
    stream += pdf_text(34, 127, "1. Overall attendance totals for the selected date range and filters.", 9, "F1", "0.22 0.27 0.35")
    stream += pdf_text(34, 108, "2. Division-wise summary with present, absent, late and attendance rate.", 9, "F1", "0.22 0.27 0.35")
    stream += pdf_text(34, 89, "3. Student-wise summary for the exported records.", 9, "F1", "0.22 0.27 0.35")
    stream += pdf_text(34, 36, "UltraCoachMatrix teacher mobile export", 8, "F1", "0.39 0.45 0.55")
    return stream


def _pdf_headers(report_type):
    if report_type == "attendance":
        return ["Roll", "Student", "Admission", "Division", "Present", "Absent", "Rate"]
    return ["Roll", "Student", "Division", "Attempted", "Unattempted", "Correct", "Wrong", "%"]


def _pdf_widths(report_type):
    if report_type == "attendance":
        return [55, 135, 90, 130, 65, 65, 60]
    return [60, 150, 130, 80, 90, 70, 70, 55]


def _pdf_row_values(report_type, row):
    if report_type == "attendance":
        return [
            row.get("roll_number", ""),
            row.get("student_name") or row.get("class_name", ""),
            row.get("admission_number", ""),
            row.get("class_name", ""),
            row.get("present", ""),
            row.get("absent", ""),
            f"{row.get('rate', 0)}%",
        ]
    return [
        row.get("roll_number", ""),
        row.get("student_name") or row.get("class_name", ""),
        row.get("class_name", ""),
        row.get("attempted_questions", ""),
        row.get("unattempted_questions", ""),
        row.get("correct_count", ""),
        row.get("wrong_count", ""),
        f"{row.get('percentage', 0)}%",
    ]


def _attempts_paginated_response(view, attempts, *, extra_summary=None):
    summary = _attempts_summary(attempts)
    if extra_summary:
        summary.update(extra_summary)
    paginator, page = view.paginate_queryset(attempts)
    serializer = AttemptSerializer(page if page is not None else attempts, many=True)
    meta = {}
    if page is not None:
        meta = {
            "count": paginator.page.paginator.count,
            "page": paginator.page.number,
            "page_size": paginator.get_page_size(view.request),
            "total_pages": paginator.page.paginator.num_pages,
            "next": paginator.get_next_link(),
            "previous": paginator.get_previous_link(),
        }
    return api_response({"summary": summary, "results": serializer.data, "meta": meta})


def _teacher_review_attempt(request, attempt_id):
    base_attempt = teacher_attempt_or_none(request, attempt_id)
    if not base_attempt:
        return None
    return (
        ExamAttempt.objects.select_related("exam", "student", "student__user", "academic_session")
        .prefetch_related("exam__questions__options", "question_attempts__selected_option", "uploads")
        .filter(pk=base_attempt.pk)
        .first()
    )


def _attempt_review_payload(request, attempt):
    answer_map = {
        answer.question_id: answer
        for answer in attempt.question_attempts.select_related("selected_option")
    }
    uploads_by_question = {}
    unlinked_uploads = []
    for upload in attempt.uploads.all():
        row = _rough_upload_payload(request, upload)
        if upload.question_id:
            uploads_by_question.setdefault(upload.question_id, []).append(row)
        else:
            unlinked_uploads.append(row)
    return {
        "attempt": AttemptSerializer(attempt).data,
        "questions": [
            _review_question_payload(
                request,
                question,
                answer_map.get(question.pk),
                uploads_by_question.get(question.pk, []),
            )
            for question in attempt.exam.questions.all()
        ],
        "unlinked_uploads": unlinked_uploads,
    }


def _review_question_payload(request, question, answer, uploads):
    correct_option = question.correct_option
    selected_option = answer.selected_option if answer else None
    image_url = question.image.url if question.image else ""
    if image_url:
        image_url = request.build_absolute_uri(image_url)
    return {
        "id": question.pk,
        "order": question.order,
        "text": question.text,
        "marks": question.marks,
        "image_url": image_url,
        "selected_option_id": selected_option.pk if selected_option else None,
        "correct_option_id": correct_option.pk if correct_option else None,
        "is_correct": bool(answer and answer.is_correct),
        "marks_awarded": float(answer.marks_awarded) if answer else 0,
        "options": [
            {"id": option.pk, "text": option.text, "order": option.order, "is_correct": option.is_correct}
            for option in question.options.all()
        ],
        "rough_work_uploads": uploads,
    }


def _rough_upload_payload(request, upload):
    url = upload.image.url if upload.image else ""
    if url:
        url = request.build_absolute_uri(url)
    return {
        "id": upload.pk,
        "question_id": upload.question_id,
        "image_url": url,
        "uploaded_at": upload.uploaded_at.isoformat() if upload.uploaded_at else "",
    }


def _attempts_summary(attempts):
    total = attempts.count()
    submitted = attempts.filter(submitted_at__isnull=False).count()
    in_progress = total - submitted
    scores = [
        teacher_attempt_percentage(attempt)
        for attempt in attempts.filter(submitted_at__isnull=False)
    ]
    average = round(sum(scores) / len(scores), 1) if scores else 0
    return {
        "total": total,
        "submitted": submitted,
        "in_progress": in_progress,
        "average_percentage": average,
    }


def _result_not_attempted_count(request):
    batches = teacher_assigned_batches(request)
    exams = exam_queryset(request)
    exam_id = request.query_params.get("exam_id")
    if exam_id:
        exams = exams.filter(pk=exam_id)
        batches = batches.filter(pk__in=exams.values("batch_id"))
    class_id = request.query_params.get("class_id") or request.query_params.get("batch_id")
    if class_id:
        batches = batches.filter(pk=class_id)
        exams = exams.filter(batch_id=class_id)
    student_id = request.query_params.get("student_id")
    enrollments = StudentEnrollment.objects.filter(
        batch__in=batches,
        status=StudentEnrollment.Status.ACTIVE,
        academic_session__status=StudentAcademicSession.Status.ACTIVE,
        student__is_active=True,
    ).select_related("student", "student__user", "academic_session", "batch")
    if student_id:
        enrollments = enrollments.filter(student_id=student_id)
    search = (request.query_params.get("search") or "").strip()
    if search:
        enrollments = enrollments.filter(
            Q(academic_session__admission_number__icontains=search)
            | Q(student__admission_number__icontains=search)
            | Q(student__roll_number__icontains=search)
            | Q(student__user__first_name__icontains=search)
            | Q(student__user__last_name__icontains=search)
            | Q(student__user__username__icontains=search)
        )
    exam_ids_by_batch = {}
    for exam in exams.values("pk", "batch_id"):
        exam_ids_by_batch.setdefault(exam["batch_id"], []).append(exam["pk"])
    submitted_pairs = set(
        ExamAttempt.objects.filter(
            exam__in=exams,
            submitted_at__isnull=False,
        ).values_list("student_id", "exam_id")
    )
    not_attempted = 0
    seen = set()
    for enrollment in enrollments:
        key = (enrollment.student_id, enrollment.batch_id)
        if key in seen:
            continue
        seen.add(key)
        for scoped_exam_id in exam_ids_by_batch.get(enrollment.batch_id, []):
            if (enrollment.student_id, scoped_exam_id) not in submitted_pairs:
                not_attempted += 1
    return not_attempted


def _resolve_batch_course_subject(batch, data, *, default_course=None, default_subject=None):
    course = default_course
    subject = default_subject
    if data.get("course_id"):
        course = Course.objects.filter(
            pk=data["course_id"],
            institute=batch.institute,
            academic_year=batch.academic_year,
        ).first()
        if not course:
            return None, None, api_response(message="Class not found for this division.", status_code=status.HTTP_400_BAD_REQUEST)
    elif "course_id" in data:
        course = None
    if data.get("subject_id"):
        subject = Subject.objects.filter(
            pk=data["subject_id"],
            institute=batch.institute,
            academic_year=batch.academic_year,
        ).first()
        if not subject:
            return None, None, api_response(message="Subject not found for this division.", status_code=status.HTTP_400_BAD_REQUEST)
    elif "subject_id" in data:
        subject = None
    return course, subject, None


def _replace_question_options(question, options):
    question.options.all().delete()
    ExamQuestionOption.objects.bulk_create(
        [
            ExamQuestionOption(
                question=question,
                text=option["text"],
                is_correct=option.get("is_correct", False),
                order=option.get("order") or index,
            )
            for index, option in enumerate(options, start=1)
        ]
    )


def _question_payload_data(request):
    data = {key: request.data.get(key) for key in request.data.keys()}
    options = data.get("options")
    if isinstance(options, str):
        try:
            data["options"] = json.loads(options)
        except json.JSONDecodeError:
            data["options"] = []
    remove_image = data.get("remove_image")
    if isinstance(remove_image, str):
        data["remove_image"] = remove_image.lower() in {"1", "true", "yes", "on"}
    return data


def _class_test_queryset(request):
    batches = teacher_assigned_batches(request)
    return (
        ClassTest.objects.filter(batch__in=batches)
        .select_related("academic_year", "course", "batch", "subject", "teacher", "created_by")
        .prefetch_related("marks", "batch__courses")
        .order_by("-test_date", "-created_at", "-id")
    )


def _resolve_class_test_relations(batch, course_id, subject_id):
    course = Course.objects.filter(
        pk=course_id,
        institute=batch.institute,
        academic_year=batch.academic_year,
    ).first()
    if not course:
        return None, None, api_response(
            message="Selected class was not found in this academic session.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    if batch.courses.exists() and not batch.courses.filter(pk=course.pk).exists():
        return None, None, api_response(
            message="Selected division does not belong to the selected class.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    subject = None
    if subject_id:
        subject = Subject.objects.filter(
            pk=subject_id,
            institute=batch.institute,
            academic_year=batch.academic_year,
        ).first()
        if not subject:
            return None, None, api_response(
                message="Selected subject was not found in this academic session.",
                status_code=status.HTTP_400_BAD_REQUEST,
            )
    return course, subject, None


class TeacherClassTestStudentsAPI(TeacherMobileAPIView):
    def get(self, request):
        if not user_has_features(request.user, CLASS_TEST_VIEW_FEATURES):
            return _forbidden_feature_response("You do not have permission to view class test students.")
        batch_id = request.query_params.get("batch_id") or request.query_params.get("class_id")
        course_id = request.query_params.get("course_id")
        if not batch_id or not course_id:
            return api_response(
                message="Both Class (course_id) and Division (batch_id) are required.",
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        batch = teacher_assigned_batches(request).prefetch_related("courses").filter(pk=batch_id).first()
        if not batch:
            return api_response(message="Assigned division not found.", status_code=status.HTTP_404_NOT_FOUND)
        course, _subject, error = _resolve_class_test_relations(batch, course_id, None)
        if error:
            return error
        rows = serialize_class_test_preview_rows(course, batch, request=request)
        return api_response({"count": len(rows), "results": rows, "students": rows})


class TeacherClassTestsAPI(TeacherMobileAPIView):
    def get(self, request):
        if not user_has_features(request.user, CLASS_TEST_VIEW_FEATURES):
            return _forbidden_feature_response("You do not have permission to view class tests.")
        tests = _class_test_queryset(request)
        course_id = request.query_params.get("course_id")
        if course_id:
            tests = tests.filter(course_id=course_id)
        batch_id = request.query_params.get("class_id") or request.query_params.get("batch_id")
        if batch_id:
            tests = tests.filter(batch_id=batch_id)
        subject_id = request.query_params.get("subject_id")
        if subject_id:
            tests = tests.filter(subject_id=subject_id)
        date_from = parse_api_date(request.query_params.get("date_from"))
        if date_from:
            tests = tests.filter(test_date__gte=date_from)
        date_to = parse_api_date(request.query_params.get("date_to"))
        if date_to:
            tests = tests.filter(test_date__lte=date_to)
        search = (request.query_params.get("search") or "").strip()
        if search:
            tests = tests.filter(
                Q(title__icontains=search)
                | Q(description__icontains=search)
                | Q(course__name__icontains=search)
                | Q(batch__name__icontains=search)
                | Q(subject__name__icontains=search)
            )
        context = {}
        return self.paginated_response(tests, ClassTestSerializer, context=context)

    def post(self, request):
        if not user_has_features(request.user, CLASS_TEST_CREATE_FEATURES):
            return _forbidden_feature_response("You do not have permission to create class tests.")
        payload_data = dict(request.data)
        if not payload_data.get("batch_id") and payload_data.get("class_id"):
            payload_data["batch_id"] = payload_data["class_id"]
        serializer = ClassTestWriteSerializer(data=payload_data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        batch = teacher_assigned_batches(request).prefetch_related("courses").filter(pk=data["batch_id"]).first()
        if not batch:
            return api_response(message="Assigned division not found.", status_code=status.HTTP_404_NOT_FOUND)
        course, subject, error = _resolve_class_test_relations(
            batch,
            data["course_id"],
            data.get("subject_id"),
        )
        if error:
            return error
        requested_teacher_id = data.get("teacher_id")
        if requested_teacher_id and requested_teacher_id != request.user.pk:
            return api_response(
                message="Logged-in teacher can only create class tests assigned to themselves.",
                status_code=status.HTTP_403_FORBIDDEN,
            )
        try:
            class_test = ClassTest.objects.create(
                institute=batch.institute,
                academic_year=batch.academic_year,
                course=course,
                batch=batch,
                subject=subject,
                teacher=request.user,
                title=data["title"],
                test_date=data.get("test_date") or timezone.localdate(),
                max_marks=data["max_marks"],
                description=data.get("description", ""),
                created_by=request.user,
            )
        except DjangoValidationError as exc:
            message = "; ".join(exc.messages) if getattr(exc, "messages", None) else str(exc)
            return api_response(message=message, status_code=status.HTTP_400_BAD_REQUEST)
        return api_response(
            {
                "class_test": ClassTestSerializer(class_test).data,
                "rows": serialize_class_test_rows(class_test, request=request),
            },
            message="Class test created.",
            status_code=status.HTTP_201_CREATED,
        )


class TeacherClassTestDetailAPI(TeacherMobileAPIView):
    def get(self, request, test_id):
        if not user_has_features(request.user, CLASS_TEST_VIEW_FEATURES):
            return _forbidden_feature_response("You do not have permission to view class test details.")
        class_test = _class_test_queryset(request).filter(pk=test_id).first()
        if not class_test:
            return api_response(message="Class test not found.", status_code=status.HTTP_404_NOT_FOUND)
        return api_response(
            {
                "class_test": ClassTestSerializer(class_test).data,
                "rows": serialize_class_test_rows(class_test, request=request),
            }
        )

    def put(self, request, test_id):
        return self._update(request, test_id)

    def patch(self, request, test_id):
        return self._update(request, test_id)

    def delete(self, request, test_id):
        if not user_has_features(request.user, CLASS_TEST_DELETE_FEATURES):
            return _forbidden_feature_response("You do not have permission to delete class tests.")
        class_test = _class_test_queryset(request).filter(pk=test_id).first()
        if not class_test:
            return api_response(message="Class test not found.", status_code=status.HTTP_404_NOT_FOUND)
        class_test.delete()
        return api_response(message="Class test deleted.")

    def _update(self, request, test_id):
        if not user_has_features(request.user, CLASS_TEST_EDIT_FEATURES):
            return _forbidden_feature_response("You do not have permission to edit or update class tests.")
        class_test = _class_test_queryset(request).filter(pk=test_id).first()
        if not class_test:
            return api_response(message="Class test not found.", status_code=status.HTTP_404_NOT_FOUND)
        payload_data = dict(request.data)
        if not payload_data.get("batch_id") and payload_data.get("class_id"):
            payload_data["batch_id"] = payload_data["class_id"]
        serializer = ClassTestUpdateSerializer(data=payload_data, partial=True)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        batch = class_test.batch
        if "batch_id" in data:
            batch = teacher_assigned_batches(request).prefetch_related("courses").filter(pk=data["batch_id"]).first()
            if not batch:
                return api_response(message="Assigned division not found.", status_code=status.HTTP_404_NOT_FOUND)
        course_id = data.get("course_id", class_test.course_id)
        subject_id = data.get("subject_id", class_test.subject_id) if "subject_id" in data else class_test.subject_id
        course, subject, error = _resolve_class_test_relations(batch, course_id, subject_id)
        if error:
            return error

        class_test.batch = batch
        class_test.institute = batch.institute
        class_test.academic_year = batch.academic_year
        class_test.course = course
        class_test.subject = subject
        requested_teacher_id = data.get("teacher_id")
        if requested_teacher_id and requested_teacher_id != (class_test.teacher_id or request.user.pk):
            return api_response(
                message="Logged-in teacher cannot reassign class test to another teacher.",
                status_code=status.HTTP_403_FORBIDDEN,
            )
        if not class_test.teacher_id:
            class_test.teacher = request.user
        for field in ("title", "test_date", "max_marks", "description"):
            if field in data:
                setattr(class_test, field, data[field])
        try:
            class_test.save()
        except DjangoValidationError as exc:
            message = "; ".join(exc.messages) if getattr(exc, "messages", None) else str(exc)
            return api_response(message=message, status_code=status.HTTP_400_BAD_REQUEST)
        return api_response(
            {
                "class_test": ClassTestSerializer(class_test).data,
                "rows": serialize_class_test_rows(class_test, request=request),
            },
            message="Class test updated.",
        )


class TeacherClassTestMarksAPI(TeacherMobileAPIView):
    def post(self, request, test_id):
        return self._save(request, test_id)

    def put(self, request, test_id):
        return self._save(request, test_id)

    def _save(self, request, test_id):
        if not user_has_features(request.user, CLASS_TEST_MARKS_FEATURES):
            return _forbidden_feature_response("You do not have permission to enter or update class test marks.")
        class_test = _class_test_queryset(request).filter(pk=test_id).first()
        if not class_test:
            return api_response(message="Class test not found.", status_code=status.HTTP_404_NOT_FOUND)
        serializer = ClassTestMarksSaveSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            saved_count = bulk_save_class_test_marks(
                class_test=class_test,
                entries=serializer.validated_data["marks"],
                actor=request.user,
            )
        except DjangoValidationError as exc:
            message = "; ".join(exc.messages) if getattr(exc, "messages", None) else str(exc)
            return api_response(message=message, status_code=status.HTTP_400_BAD_REQUEST)
        class_test.refresh_from_db()
        class_test = _class_test_queryset(request).get(pk=class_test.pk)
        return api_response(
            {
                "saved_count": saved_count,
                "class_test": ClassTestSerializer(class_test).data,
                "rows": serialize_class_test_rows(class_test, request=request),
            },
            message=f"Saved marks for {saved_count} student(s).",
        )


class TeacherClassTestExportAPI(TeacherMobileAPIView):
    renderer_classes = [JSONRenderer, TeacherPdfRenderer, TeacherExcelRenderer, TeacherXlsxRenderer]

    def get(self, request, test_id):
        if not user_has_features(request.user, CLASS_TEST_EXPORT_FEATURES):
            return _forbidden_feature_response("You do not have permission to export class tests.")
        class_test = _class_test_queryset(request).filter(pk=test_id).first()
        if not class_test:
            return api_response(message="Class test not found.", status_code=status.HTTP_404_NOT_FOUND)
        from ..class_test_service import compute_class_test_stats, get_students_for_class_division
        from ..class_test_views import build_class_test_excel, build_class_test_pdf

        sessions = get_students_for_class_division(class_test.course, class_test.batch)
        marks_map = {mark.academic_session_id: mark for mark in class_test.marks.all()}
        stats = compute_class_test_stats(class_test, student_sessions=sessions, marks_map=marks_map)
        safe_title = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in class_test.title)[:40] or "class_test"
        file_format = (request.query_params.get("format") or "excel").strip().lower()
        if file_format == "pdf":
            response = HttpResponse(
                build_class_test_pdf(class_test, sessions, marks_map, stats),
                content_type="application/pdf",
            )
            response["Content-Disposition"] = f'attachment; filename="{safe_title}_marks.pdf"'
            return response
        response = HttpResponse(
            build_class_test_excel(class_test, sessions, marks_map, stats),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        response["Content-Disposition"] = f'attachment; filename="{safe_title}_marks.xlsx"'
        return response
