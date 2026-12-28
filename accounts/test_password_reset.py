import re
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from .models import PasswordResetCode

User = get_user_model()


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class PasswordResetTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            email="owner@example.com", username="owner", password="old-password-8392"
        )
        self.request_url = "/api/auth/password-reset/request/"
        self.confirm_url = "/api/auth/password-reset/confirm/"

    def request_code(self, email="owner@example.com"):
        return self.client.post(self.request_url, {"email": email}, format="json")

    def sent_code(self):
        return re.search(r"\b\d{8}\b", mail.outbox[-1].body).group()

    def confirm(self, code, password="new-strong-password-8392"):
        return self.client.post(
            self.confirm_url,
            {"email": self.user.email, "code": code, "password": password, "password2": password},
            format="json",
        )

    def test_reset_changes_password_once_and_invalidates_refresh_tokens(self):
        login = self.client.post(
            "/api/auth/login/",
            {"email": self.user.email, "password": "old-password-8392"},
            format="json",
        )
        self.assertEqual(login.status_code, 200)
        self.assertEqual(self.request_code("OWNER@EXAMPLE.COM").status_code, 200)
        code = self.sent_code()
        self.assertNotIn(code, PasswordResetCode.objects.get(user=self.user).code_hash)
        self.assertEqual(self.confirm(code).status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("new-strong-password-8392"))
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {login.data['access']}")
        self.assertEqual(self.client.get("/api/auth/subscription/").status_code, 401)
        self.client.credentials()
        self.assertEqual(self.confirm(code).status_code, 400)
        refresh = self.client.post("/api/auth/refresh/", {"refresh": login.data["refresh"]}, format="json")
        self.assertEqual(refresh.status_code, 401)
        self.assertEqual(self.client.post(
            "/api/auth/login/",
            {"email": self.user.email, "password": "new-strong-password-8392"},
            format="json",
        ).status_code, 200)

    def test_unknown_email_and_inactive_user_have_same_response(self):
        known = self.request_code()
        unknown = self.request_code("missing@example.com")
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        inactive = self.request_code()
        self.assertEqual(known.data, unknown.data)
        self.assertEqual(known.data, inactive.data)
        self.assertEqual(len(mail.outbox), 1)

    def test_expired_code_and_weak_password_are_rejected(self):
        self.request_code()
        code = self.sent_code()
        self.assertEqual(self.confirm(code, "12345678").status_code, 400)
        reset = PasswordResetCode.objects.get(user=self.user)
        reset.expires_at = timezone.now() - timedelta(seconds=1)
        reset.save(update_fields=["expires_at"])
        self.assertEqual(self.confirm(code).status_code, 400)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("old-password-8392"))

    def test_attempt_limit_cannot_be_reset_by_resending(self):
        self.request_code()
        code = self.sent_code()
        wrong = "00000000" if code != "00000000" else "00000001"
        for _ in range(4):
            self.assertEqual(self.confirm(wrong).status_code, 400)
        reset = PasswordResetCode.objects.get(user=self.user)
        reset.last_sent_at = timezone.now() - timedelta(minutes=2)
        reset.save(update_fields=["last_sent_at"])
        self.request_code()
        new_code = self.sent_code()
        self.assertEqual(self.confirm(wrong).status_code, 400)
        self.assertEqual(self.confirm(new_code).status_code, 400)
        self.request_code()
        self.assertEqual(len(mail.outbox), 2)

    def test_resend_cooldown_and_smtp_failure(self):
        self.request_code()
        original_code = self.sent_code()
        self.request_code()
        self.assertEqual(len(mail.outbox), 1)
        reset = PasswordResetCode.objects.get(user=self.user)
        reset.last_sent_at = timezone.now() - timedelta(minutes=2)
        reset.save(update_fields=["last_sent_at"])
        with patch("accounts.views.send_mail", side_effect=OSError("SMTP unavailable")):
            with self.assertLogs("accounts.views", level="ERROR"):
                response = self.request_code()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.confirm(original_code).status_code, 200)

    def test_new_code_invalidates_previous_code(self):
        with patch("accounts.views.secrets.randbelow", side_effect=[123, 456]):
            self.request_code()
            old_code = self.sent_code()
            self.assertEqual(old_code, "00000123")
            reset = PasswordResetCode.objects.get(user=self.user)
            reset.last_sent_at = timezone.now() - timedelta(minutes=2)
            reset.save(update_fields=["last_sent_at"])
            self.request_code()
            self.assertEqual(self.confirm(old_code).status_code, 400)
            self.assertEqual(self.confirm(self.sent_code()).status_code, 200)

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.smtp.EmailBackend", EMAIL_HOST="")
    def test_missing_smtp_configuration_fails_for_all_addresses(self):
        self.assertEqual(self.request_code().status_code, 503)
        self.assertEqual(self.request_code("missing@example.com").status_code, 503)
