from django.urls import path
from . import views

app_name = "api_v1"

urlpatterns = [
    path("health/", views.health_check, name="health_check"),
    path("auth/login/", views.api_token_login, name="api_token_login"),
    path("auth/me/", views.current_user_profile, name="current_user_profile"),
    path("dashboard/summary/", views.dashboard_summary, name="dashboard_summary"),
]
