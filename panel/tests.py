from datetime import timedelta

from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework_simplejwt.tokens import RefreshToken

from accounts.models import Payment, Subscription

User = get_user_model()


class PanelTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser(
            email="admin@example.com", username="admin", password="secure-test-password"
        )
        cls.staff = User.objects.create_user(
            email="staff@example.com", username="staff", password="secure-test-password", is_staff=True
        )
        cls.user = User.objects.create_user(
            email="farmer@example.com", username="farmer", password="secure-test-password",
            first_name="Ana", last_name="Prueba"
        )
        cls.subscription = Subscription.objects.create(
            user=cls.user, status=Subscription.Status.TRIALING,
            trial_ends_at=timezone.now() - timedelta(days=1),
        )
        Payment.objects.create(
            user=cls.user, stripe_invoice_id="invoice-test", amount=3050, currency="mxn",
            status=Payment.Status.COMPLETED, paid_at=timezone.now(),
        )

    def test_only_superusers_can_open_or_modify_panel(self):
        paths = [
            reverse("panel:dashboard"), reverse("panel:users"), reverse("panel:subscriptions"),
            reverse("panel:payments"), reverse("panel:user_detail", args=[self.user.pk]),
            reverse("panel:user_edit", args=[self.user.pk]),
            reverse("panel:user_status", args=[self.user.pk]) + "?action=deactivate",
        ]
        for path in paths:
            response = self.client.get(path)
            self.assertEqual(response.status_code, 302)
            self.assertTrue(response.url.startswith(reverse("panel:login")))
        for user in (self.user, self.staff):
            self.client.force_login(user)
            for path in paths:
                self.assertEqual(self.client.get(path).status_code, 403)
            response = self.client.post(reverse("panel:user_status", args=[self.user.pk]), {"action": "deactivate"})
            self.assertEqual(response.status_code, 403)
            response = self.client.post(reverse("panel:user_edit", args=[self.user.pk]), {
                "email": "changed@example.com", "username": "changed", "first_name": "", "last_name": "",
            })
            self.assertEqual(response.status_code, 403)
            self.user.refresh_from_db()
            self.assertTrue(self.user.is_active)
            self.assertEqual(self.user.email, "farmer@example.com")
            self.client.logout()

    def test_existing_admin_login_opens_panel_and_responses_are_not_cached(self):
        response = self.client.post(reverse("admin:login") + "?next=/panel/", {
            "username": self.admin.email, "password": "secure-test-password", "next": "/panel/",
        })
        self.assertRedirects(response, reverse("panel:dashboard"))
        response = self.client.get(reverse("panel:dashboard"))
        self.assertIn("no-store", response.headers["Cache-Control"])

    def test_panel_login_csrf_safe_redirect_and_logout(self):
        client = Client(enforce_csrf_checks=True)
        login = reverse("panel:login")
        target = reverse("panel:users")
        response = client.get(target)
        self.assertRedirects(response, f"{login}?next={target}", fetch_redirect_response=False)
        response = client.get(response.url)
        self.assertContains(response, "Panel de administración")
        self.assertIn("no-store", response.headers["Cache-Control"])
        credentials = {"username": " ADMIN@EXAMPLE.COM ", "password": "secure-test-password", "next": target}
        self.assertEqual(client.post(login, credentials).status_code, 403)
        credentials["csrfmiddlewaretoken"] = client.cookies["csrftoken"].value
        response = client.post(login, credentials)
        self.assertRedirects(response, target)
        self.assertEqual(client.get(reverse("panel:logout")).status_code, 405)
        self.assertEqual(client.post(reverse("panel:logout")).status_code, 403)
        response = client.post(reverse("panel:logout"), {"csrfmiddlewaretoken": client.cookies["csrftoken"].value})
        self.assertRedirects(response, login)
        self.assertEqual(client.get(target).status_code, 302)

        response = self.client.post(login, {
            "username": self.admin.email, "password": "secure-test-password", "next": "https://example.invalid/",
        }, REMOTE_ADDR="192.0.2.10")
        self.assertRedirects(response, reverse("panel:dashboard"))

    def test_panel_login_rejects_non_superusers_and_invalid_credentials_generically(self):
        inactive = User.objects.create_superuser(
            email="inactive@example.com", username="inactive", password="secure-test-password", is_active=False
        )
        errors = []
        for index, (email, password) in enumerate([
            (self.user.email, "secure-test-password"),
            (self.staff.email, "secure-test-password"),
            (inactive.email, "secure-test-password"),
            (self.admin.email, "wrong-password"),
        ]):
            response = self.client.post(reverse("panel:login"), {
                "username": email, "password": password,
            }, REMOTE_ADDR=f"192.0.2.{20 + index}")
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("_auth_user_id", self.client.session)
            errors.append(str(response.context["form"].non_field_errors()[0]))
        self.assertEqual(len(set(errors)), 1)

    @override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "panel-login-test"}})
    def test_panel_login_limits_attempts_per_remote_address(self):
        login = reverse("panel:login")
        for _ in range(20):
            self.assertEqual(self.client.post(login, {}, REMOTE_ADDR="192.0.2.50").status_code, 200)
        response = self.client.post(login, {}, REMOTE_ADDR="192.0.2.50")
        self.assertEqual(response.status_code, 429)
        self.assertGreater(int(response.headers["Retry-After"]), 0)
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertContains(response, "Demasiados intentos.", status_code=429)
        self.assertEqual(self.client.post(login, {}, REMOTE_ADDR="192.0.2.51").status_code, 200)

    def test_lists_search_filter_paginate_and_show_subscription_expiry(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("panel:users"), {"q": "Ana"})
        self.assertContains(response, "farmer@example.com")
        self.assertNotContains(response, "staff@example.com")
        response = self.client.get(reverse("panel:subscriptions"), {"status": "trialing", "q": "farmer"})
        self.assertContains(response, "farmer@example.com")
        self.assertContains(response, "No vigente")
        response = self.client.get(reverse("panel:payments"), {"status": "completed", "q": "farmer"})
        self.assertContains(response, "farmer@example.com")
        self.assertContains(response, "30.50 MXN")
        response = self.client.get(reverse("panel:user_detail", args=[self.user.pk]))
        self.assertContains(response, "Ana Prueba")
        self.assertContains(response, "No vigente")
        self.assertContains(response, "30.50 MXN")
        User.objects.bulk_create([
            User(email=f"other-{index}@example.com", username=f"other-{index}", password="!")
            for index in range(26)
        ])
        response = self.client.get(reverse("panel:users"))
        self.assertEqual(len(response.context["page_obj"]), 25)
        self.assertContains(response, "Siguiente")

    def test_basic_edit_normalizes_email_and_never_changes_privileges(self):
        self.client.force_login(self.admin)
        response = self.client.post(reverse("panel:user_edit", args=[self.user.pk]), {
            "email": " Updated@Example.com ", "username": "ranch", "first_name": "Luz", "last_name": "Pérez",
            "is_superuser": "on", "is_staff": "on", "is_active": "",
        })
        self.assertRedirects(response, reverse("panel:user_detail", args=[self.user.pk]))
        self.user.refresh_from_db()
        self.assertEqual((self.user.email, self.user.username, self.user.first_name), ("updated@example.com", "ranch", "Luz"))
        self.assertTrue(self.user.is_active)
        self.assertFalse(self.user.is_staff)
        self.assertFalse(self.user.is_superuser)
        self.assertEqual(LogEntry.objects.filter(user=self.admin, object_id=str(self.user.pk)).count(), 1)

    def test_duplicate_email_and_username_are_rejected_case_insensitively(self):
        self.client.force_login(self.admin)
        url = reverse("panel:user_edit", args=[self.user.pk])
        response = self.client.post(url, {
            "email": "STAFF@example.com", "username": "STAFF", "first_name": "", "last_name": "",
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Este correo ya está registrado.")
        self.assertContains(response, "Este nombre de usuario ya está en uso.")
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "farmer@example.com")

    def test_status_changes_require_post_csrf_and_do_not_change_billing(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.admin)
        url = reverse("panel:user_status", args=[self.user.pk])
        self.assertEqual(client.get(url, {"action": "deactivate"}).status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)
        self.assertEqual(client.post(url, {"action": "deactivate"}).status_code, 403)
        token = client.cookies["csrftoken"].value
        response = client.post(url, {"action": "deactivate", "csrfmiddlewaretoken": token})
        self.assertEqual(response.status_code, 302)
        self.user.refresh_from_db()
        self.subscription.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertEqual(self.subscription.status, Subscription.Status.TRIALING)
        self.assertEqual(Payment.objects.filter(user=self.user).count(), 1)
        self.assertEqual(LogEntry.objects.filter(user=self.admin, object_id=str(self.user.pk)).count(), 1)
        client.post(url, {"action": "deactivate", "csrfmiddlewaretoken": token})
        self.assertEqual(LogEntry.objects.filter(user=self.admin, object_id=str(self.user.pk)).count(), 1)
        client.post(url, {"action": "activate", "csrfmiddlewaretoken": token})
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)
        self.assertEqual(LogEntry.objects.filter(user=self.admin, object_id=str(self.user.pk)).count(), 2)

    def test_status_cannot_change_superusers_or_accept_unknown_action(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(reverse("panel:user_status", args=[self.admin.pk]), {"action": "deactivate"}).status_code, 403)
        self.assertEqual(self.client.post(reverse("panel:user_status", args=[self.user.pk]), {"action": "unexpected"}).status_code, 400)
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.is_active)

    def test_subscriptions_and_payments_are_read_only(self):
        self.client.force_login(self.admin)
        for name in ("panel:subscriptions", "panel:payments"):
            self.assertEqual(self.client.post(reverse(name), {"status": "active"}).status_code, 405)
        self.subscription.refresh_from_db()
        self.assertEqual(self.subscription.status, Subscription.Status.TRIALING)

    def test_disabled_user_cannot_use_an_existing_access_token(self):
        token = str(RefreshToken.for_user(self.user).access_token)
        api_client = Client()
        url = reverse("subscription")
        self.assertEqual(api_client.get(url, HTTP_AUTHORIZATION=f"Bearer {token}").status_code, 200)
        self.client.force_login(self.admin)
        self.client.post(reverse("panel:user_status", args=[self.user.pk]), {"action": "deactivate"})
        self.assertEqual(api_client.get(url, HTTP_AUTHORIZATION=f"Bearer {token}").status_code, 401)

    def test_user_data_is_escaped_in_templates(self):
        self.user.first_name = "<script>alert(1)</script>"
        self.user.save(update_fields=["first_name"])
        self.client.force_login(self.admin)
        response = self.client.get(reverse("panel:user_detail", args=[self.user.pk]))
        self.assertNotContains(response, "<script>alert(1)</script>")
        self.assertContains(response, "&lt;script&gt;alert(1)&lt;/script&gt;", html=False)
