"""
URL configuration for UltraCoachMatrix project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.0/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.conf import settings
from django.conf.urls.static import static
from django.urls import include, path
from django.views.generic import RedirectView
from institute_admin import views as institute_admin_views
from student_parent import views as student_parent_views
from super_admin.private_media import private_media
from super_admin import views as super_admin_views
from super_admin import urls as super_admin_urls
from Website import urls as website_urls
urlpatterns = [
    path(
        f"{settings.MEDIA_URL.strip('/')}/<path:path>",
        private_media,
        name="private_media",
    ),
    path('api/mobile/bootstrap/', student_parent_views.mobile_bootstrap, name='mobile_bootstrap'),
    path('api/mobile/attendance/', student_parent_views.mobile_attendance, name='mobile_attendance'),
    path('api/mobile/homework/', student_parent_views.mobile_homework_planner, name='mobile_homework_planner'),
    path('api/mobile/exams/', student_parent_views.mobile_exams, name='mobile_exams'),
    path('api/mobile/exams/<int:pk>/start/', student_parent_views.mobile_exam_start, name='mobile_exam_start'),
    path('api/mobile/exam-attempts/<int:attempt_id>/submit/', student_parent_views.mobile_exam_submit, name='mobile_exam_submit'),
    path('api/mobile/exam-attempts/<int:attempt_id>/rough-work/', student_parent_views.mobile_exam_rough_work_upload, name='mobile_exam_rough_work_upload'),
    path('api/mobile/exam-attempts/<int:attempt_id>/rough-work/<int:upload_id>/', student_parent_views.mobile_exam_rough_work_delete, name='mobile_exam_rough_work_delete'),
    path('api/mobile/exam-attempts/<int:attempt_id>/result/', student_parent_views.mobile_exam_result, name='mobile_exam_result'),
    path('api/mobile/notices/', student_parent_views.mobile_notices, name='mobile_notices'),
    path('api/mobile/notices/<int:notice_id>/', student_parent_views.mobile_notice_detail, name='mobile_notice_detail'),
    path('api/mobile/notices/<int:notice_id>/read/', student_parent_views.mobile_notice_mark_read, name='mobile_notice_mark_read'),
    path('api/mobile/devices/register/', student_parent_views.mobile_register_device, name='mobile_register_device'),
    path('api/mobile/devices/unregister/', student_parent_views.mobile_unregister_device, name='mobile_unregister_device'),
    path('api/mobile/notifications/', student_parent_views.mobile_notifications, name='mobile_notifications'),
    path('api/mobile/notifications/read/', student_parent_views.mobile_notification_mark_read, name='mobile_notification_mark_read'),
    path('api/mobile/push/status/', student_parent_views.mobile_push_status, name='mobile_push_status'),
    path(
        'api/mobile/homework/document/download/',
        student_parent_views.mobile_homework_document_download,
        name='mobile_homework_document_download',
    ),
    path('api/mobile/report-cards/', include('report_card.api_urls')),
    path('api/mobile/teacher/', include('teacher.api.urls')),
    path('api/partner/', include('UCMPartner.urls')),
    path('dashboard/', super_admin_views.role_home, name='school_dashboard'),
    path(
        'institute/profile/',
        institute_admin_views.institute_profile,
        name='institute_profile',
    ),
    path(
        'institute/billing/',
        institute_admin_views.subscription_billing,
        name='subscription_billing',
    ),
    path(
        'institute/security/',
        institute_admin_views.security_settings,
        name='security_settings',
    ),
    path(
        'institute/help/',
        institute_admin_views.help_support,
        name='help_support',
    ),
    path(
        'institute/tasks/',
        RedirectView.as_view(pattern_name='institute_admin:dashboard', permanent=False),
        name='proxy_adjustment_panel',
    ),
    path(
        'institute/planner/',
        RedirectView.as_view(pattern_name='institute_admin:dashboard', permanent=False),
        name='timetable_builder',
    ),
    path(
        'institute/setup/',
        RedirectView.as_view(pattern_name='institute_admin:dashboard', permanent=False),
        name='timetable_list',
    ),
    path(
        'institute/planner/alternate/',
        RedirectView.as_view(pattern_name='institute_admin:dashboard', permanent=False),
        name='timetable_builder_template_2',
    ),
    path('institute/report-card-grade-rules/', include('report_card.admin_urls')),
    path('institute/whatsapp/', include('whatsapp_bridge.urls')),
    path('institute/', include('institute_admin.urls')),
    path('teacher/report-cards/', include('report_card.urls')),
    path('student/report-cards/', include('report_card.student_urls')),
    path('teacher/', include('teacher.urls')),
    path('student/', include('student_parent.urls')),
    path('', include('accountant.urls')),
    path('', include(super_admin_urls)),
    path('', include(website_urls)),
    path('api/v1/', include('api_v1.urls')),
    path('admin/', admin.site.urls),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
