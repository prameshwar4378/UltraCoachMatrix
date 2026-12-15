from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from super_admin.models import Institute, UserProfile


class ApiV1EndpointTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.institute = Institute.objects.create(
            name="API Institute",
            code="api-inst",
            status=Institute.Status.ACTIVE,
        )
        self.user = User.objects.create_user(
            username="api_admin",
            password="Password123!",
            email="api@example.com",
            first_name="API",
            last_name="Admin",
        )
        self.profile = UserProfile.objects.create(
            user=self.user,
            institute=self.institute,
            role=UserProfile.Role.INSTITUTE_ADMIN,
        )

    def test_health_check_returns_ok(self):
        response = self.client.get(reverse("api_v1:health_check"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")

    def test_login_returns_token_and_user(self):
        response = self.client.post(
            reverse("api_v1:api_token_login"),
            {"username": "api_admin", "password": "Password123!"},
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("access", data)
        self.assertIn("user", data)
        self.assertEqual(data["user"]["username"], "api_admin")

    def test_authenticated_me_profile_returns_user_data(self):
        login_resp = self.client.post(
            reverse("api_v1:api_token_login"),
            {"username": "api_admin", "password": "Password123!"},
        )
        token = login_resp.json()["access"]
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

        response = self.client.get(reverse("api_v1:current_user_profile"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["username"], "api_admin")
