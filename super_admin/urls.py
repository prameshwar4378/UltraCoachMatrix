from django.urls import path
from django.views.generic import RedirectView

from . import views

urlpatterns = [
    path("home/", views.app_home, name="app_home"),
    path("home/api/data/", views.app_home_data, name="app_home_data"),
    path("home", RedirectView.as_view(pattern_name="app_home", permanent=False)),
    path("dashboard/", views.role_home, name="dashboard"),
    path("login/", views.RoleLoginView.as_view(), name="login"),
    path("logout/", views.RoleLogoutView.as_view(), name="logout"),
    path("subscription-expired/", views.subscription_expired, name="subscription_expired"),
    path(
        "subscription-expiry/acknowledge/",
        views.acknowledge_subscription_expiry,
        name="acknowledge_subscription_expiry",
    ),
    path("api/auth/login/", views.api_login, name="api_login"),
    path("api/auth/logout/", views.api_logout, name="api_logout"),
    path("api/mobile/auth/login/", views.mobile_login, name="mobile_login"),
    path("api/mobile/auth/refresh/", views.mobile_token_refresh, name="mobile_token_refresh"),
    path("api/mobile/auth/logout/", views.mobile_logout, name="mobile_logout"),
    path("api/mobile/auth/me/", views.mobile_me, name="mobile_me"),
    path("api/mobile/auth/password/", views.mobile_change_password, name="mobile_change_password"),
    path("api/mobile/profile/", views.mobile_profile, name="mobile_profile"),
    path("signup/", views.signup, name="signup"),
]
