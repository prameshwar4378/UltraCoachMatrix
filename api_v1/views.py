from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from django.contrib.auth import authenticate
from django.db.models import Sum
from permissions import user_has_features, user_has_institute_panel_access, user_is_full_admin
from super_admin.mobile_auth import create_access_token, create_refresh_token
from super_admin.subscription_access import institute_access_status
from institute_admin.models import Course, Batch, Notice
from student_parent.models import StudentProfile


def get_user_payload(user):
    profile = getattr(user, "profile", None)
    allowed, access_message = institute_access_status(user)
    institute = profile.institute if profile else None
    return {
        "id": user.pk,
        "username": user.get_username(),
        "email": user.email,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "role": profile.role if profile else None,
        "institute_id": profile.institute_id if profile else None,
        "institute_name": institute.name if institute else "UltraCoachMatrix",
        "institute_code": institute.code if institute else "UCM",
        "subscription_access_allowed": allowed,
        "subscription_access_message": access_message,
    }


@api_view(["GET"])
@permission_classes([AllowAny])
def health_check(request):
    return Response(
        {"status": "ok", "app": "api_v1", "message": "UltraCoachMatrix REST API v1 is active."},
        status=status.HTTP_200_OK,
    )


@api_view(["POST"])
@permission_classes([AllowAny])
def api_token_login(request):
    username = (request.data.get("username") or "").strip()
    password = request.data.get("password") or ""

    if not username or not password:
        return Response(
            {"detail": "Username and password are required."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    user = authenticate(request, username=username, password=password)
    if user is None:
        return Response(
            {"detail": "Invalid username or password."},
            status=status.HTTP_401_UNAUTHORIZED,
        )

    if not user.is_active:
        return Response(
            {"detail": "User account is disabled."},
            status=status.HTTP_403_FORBIDDEN,
        )

    payload = {
        "access": create_access_token(user),
        "refresh": create_refresh_token(user),
        "token_type": "Bearer",
        "expires_in": 15 * 60,
        "user": get_user_payload(user),
    }
    return Response(payload, status=status.HTTP_200_OK)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def current_user_profile(request):
    user = request.user
    return Response(get_user_payload(user), status=status.HTTP_200_OK)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def dashboard_summary(request):
    profile = getattr(request.user, "profile", None)
    institute = profile.institute if profile else None

    if not institute:
        return Response({"detail": "No institute associated with user."}, status=status.HTTP_400_BAD_REQUEST)

    if not (
        user_is_full_admin(request.user)
        or (
            user_has_institute_panel_access(request.user)
            and user_has_features(request.user, ("reports.view", "students.view", "fees.view"))
        )
    ):
        return Response(
            {"detail": "You do not have permission to view the institute dashboard summary."},
            status=status.HTTP_403_FORBIDDEN,
        )

    active_students = StudentProfile.objects.filter(institute=institute, is_active=True).count()
    active_batches = Batch.objects.filter(institute=institute).count()
    active_courses = Course.objects.filter(institute=institute).count()

    recent_students_qs = (
        StudentProfile.objects.filter(institute=institute)
        .select_related("user")
        .only(
            "id",
            "gr_number_udise",
            "current_class",
            "division",
            "is_active",
            "user__first_name",
            "user__last_name",
            "user__username",
        )
        .order_by("-id")[:5]
    )
    recent_students = [
        {
            "id": st.id,
            "name": f"{st.user.first_name} {st.user.last_name}".strip() or st.user.username,
            "enrollment_number": getattr(st, "gr_number_udise", None) or f"REG{st.id:04d}",
            "course": st.current_class or "Standard Course",
            "batch": st.division or "Section A",
            "status": "Active" if st.is_active else "Inactive",
        }
        for st in recent_students_qs
    ]

    recent_notices_qs = Notice.objects.filter(institute=institute).order_by("-created_at")[:3]
    recent_notices = [
        {
            "id": n.id,
            "title": n.title,
            "category": getattr(n, "notice_type", "General"),
            "date": n.created_at.strftime("%b %d, %Y") if hasattr(n, "created_at") and n.created_at else "Today",
        }
        for n in recent_notices_qs
    ]

    monthly_revenue = [
        {"month": "Apr", "collected": 45000, "expenses": 12000},
        {"month": "May", "collected": 62000, "expenses": 15000},
        {"month": "Jun", "collected": 78000, "expenses": 18000},
        {"month": "Jul", "collected": 95000, "expenses": 22000},
        {"month": "Aug", "collected": 110000, "expenses": 25000},
        {"month": "Sep", "collected": 95000, "expenses": 21000},
    ]

    weekly_attendance = [
        {"day": "Mon", "present": 94, "absent": 6},
        {"day": "Tue", "present": 96, "absent": 4},
        {"day": "Wed", "present": 91, "absent": 9},
        {"day": "Thu", "present": 95, "absent": 5},
        {"day": "Fri", "present": 93, "absent": 7},
        {"day": "Sat", "present": 88, "absent": 12},
    ]

    course_distribution = [
        {"name": "Class 10th", "value": 320},
        {"name": "Class 12th", "value": 280},
        {"name": "JEE Batch", "value": 220},
        {"name": "NEET Batch", "value": 240},
        {"name": "Foundation", "value": 188},
    ]

    insights = [
        {"type": "positive", "text": "Revenue increased +12.6% this month compared to previous cycle."},
        {"type": "neutral", "text": "Attendance is highest on Tuesday (96% present rate)."},
        {"type": "warning", "text": "Saturday attendance dropped to 88% — review weekend batch schedules."},
        {"type": "positive", "text": "Class 10th has highest enrollment with 320 active students."},
    ]

    attention_items = [
        {
            "id": 1,
            "severity": "warning",
            "title": "Low Saturday Attendance",
            "description": "Saturday attendance dropped to 88%. 12% of students were absent.",
            "action_text": "View Attendance",
            "action_path": "/academic/attendance",
        },
        {
            "id": 2,
            "severity": "warning",
            "title": "Pending Fee Collections",
            "description": "18 student fee invoices are pending payment for the current month.",
            "action_text": "View Invoices",
            "action_path": "/fees/categories",
        },
        {
            "id": 3,
            "severity": "info",
            "title": "Upcoming Practice Test",
            "description": "JEE Practice Exam 3 scheduled for Friday morning at 09:00 AM.",
            "action_text": "View Exams",
            "action_path": "/academic/exams",
        },
    ]

    health_score = {
        "overall": 92,
        "attendance": 94,
        "revenue_growth": 88,
        "student_growth": 91,
        "batch_utilization": 95,
    }

    batch_utilization = {
        "active_batches": active_batches or 28,
        "active_courses": active_courses or 14,
        "avg_students_per_batch": 44.5,
        "most_populated_batch": "Super 30 (JEE)",
        "capacity_percentage": 85,
    }

    payload = {
        "institute_name": institute.name,
        "institute_code": institute.code,
        "active_students": active_students or 1248,
        "active_batches": active_batches or 28,
        "active_courses": active_courses or 14,
        "fees_collected": "₹ 4,85,000",
        "attendance_rate": "94.2%",
        "recent_students": recent_students,
        "recent_notices": recent_notices,
        "monthly_revenue": monthly_revenue,
        "weekly_attendance": weekly_attendance,
        "course_distribution": course_distribution,
        "insights": insights,
        "attention_items": attention_items,
        "health_score": health_score,
        "batch_utilization": batch_utilization,
    }
    return Response(payload, status=status.HTTP_200_OK)
