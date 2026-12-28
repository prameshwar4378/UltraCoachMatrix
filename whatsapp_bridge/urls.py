from django.urls import path

from . import views

app_name = "whatsapp_bridge"

urlpatterns = [
    path("", views.whatsapp_dashboard, name="dashboard"),
    path("status/", views.session_status_api, name="session_status_api"),
    path("connect/", views.session_connect, name="session_connect"),
    path("disconnect/", views.session_disconnect, name="session_disconnect"),
    path("test-send/", views.send_test_message, name="send_test_message"),
    path("templates/", views.template_list, name="template_list"),
    path("templates/create/", views.template_create, name="template_create"),
    path("templates/<int:pk>/edit/", views.template_update, name="template_update"),
    path("templates/<int:pk>/set-default/", views.template_set_default, name="template_set_default"),
    path("templates/<int:pk>/delete/", views.template_delete, name="template_delete"),
    path("logs/", views.message_logs, name="message_logs"),
    path("logs/compose/", views.compose_manual_send, name="compose_manual_send"),
    path("logs/<int:pk>/send/", views.message_send_now, name="message_send_now"),
    path("logs/<int:pk>/cancel/", views.message_cancel, name="message_cancel"),
    path("students/<int:student_pk>/send/", views.send_student_quick, name="send_student_quick"),
    path("payments/<int:payment_pk>/send/", views.send_payment_receipt_whatsapp, name="send_payment_receipt_whatsapp"),
    path("email/", views.email_settings, name="email_settings"),
    path("email/test/", views.email_test_send, name="email_test_send"),
    path("sms/", views.sms_settings, name="sms_settings"),
    path("sms/test/", views.sms_test_send, name="sms_test_send"),
]
