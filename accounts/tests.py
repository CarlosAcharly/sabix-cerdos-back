import os
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from .models import FarmBackup, Payment, Subscription
from .views import stripe_subscription_period_end

User = get_user_model()


@override_settings(REST_FRAMEWORK={
    "DEFAULT_AUTHENTICATION_CLASSES": ["rest_framework_simplejwt.authentication.JWTAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_THROTTLE_CLASSES": [],
})
class AccountApiTests(APITestCase):
    def test_registration_starts_30_day_card_free_trial(self):
        response = self.client.post(
            "/api/auth/register/",
            {
                "email": "farmer@example.com",
                "username": "farmer",
                "password": "SABIX-test-password-2026",
                "password2": "SABIX-test-password-2026",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.data["subscription"]["in_trial"])
        self.assertEqual(response.data["subscription"]["days_remaining"], 30)
        self.assertEqual(Subscription.objects.count(), 1)
        self.assertEqual(response.data["subscription"]["price_amount"], 3000)

    def test_database_rejects_case_insensitive_duplicate_names(self):
        User.objects.create_user(email="first@example.com", username="Farmer", password="test-password")
        with self.assertRaises(IntegrityError), transaction.atomic():
            User.objects.create_user(email="second@example.com", username="farmer", password="test-password")

    def test_backup_endpoint_is_disabled_without_deleting_existing_backups(self):
        user = User.objects.create_user(
            email="owner@example.com",
            username="owner",
            password="test-password-123",
        )
        backup = FarmBackup.objects.create(user=user, revision=1, data={"sows": [{"id": "test"}]})
        self.client.force_authenticate(user=user)
        payload = {"data": {"sows": [], "cycles": [], "events": []}, "expected_revision": 0}

        response = self.client.put("/api/sync/backup/", payload, format="json")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.client.get("/api/sync/backup/").status_code, 404)
        backup.refresh_from_db()
        self.assertEqual(backup.data, {"sows": [{"id": "test"}]})
        self.assertEqual(backup.revision, 1)

    def test_expired_trial_is_not_entitled(self):
        user = User.objects.create_user(
            email="expired@example.com",
            username="expired",
            password="test-password-123",
        )
        subscription = Subscription.objects.create(
            user=user,
            status=Subscription.Status.TRIALING,
            trial_ends_at=timezone.now() - timedelta(seconds=1),
        )
        self.assertFalse(subscription.is_entitled)

    def test_failed_payment_has_no_grace_period(self):
        user = User.objects.create_user(
            email="grace@example.com",
            username="grace",
            password="test-password-123",
        )
        subscription = Subscription.objects.create(
            user=user,
            status=Subscription.Status.PAST_DUE,
            trial_ends_at=timezone.now() - timedelta(days=60),
            period_ends_at=timezone.now() + timedelta(days=2),
        )
        self.assertFalse(subscription.is_entitled)
        self.client.force_authenticate(user=user)
        self.assertFalse(self.client.get("/api/auth/subscription/").data["active"])

    def test_paid_subscription_requires_unexpired_period(self):
        user = User.objects.create_user(
            email="paid@example.com",
            username="paid",
            password="test-password-123",
        )
        subscription = Subscription.objects.create(
            user=user,
            status=Subscription.Status.ACTIVE,
            trial_ends_at=timezone.now() - timedelta(days=30),
            period_ends_at=timezone.now() + timedelta(days=1),
        )
        self.assertTrue(subscription.is_entitled)
        subscription.period_ends_at = timezone.now()
        self.assertFalse(subscription.is_entitled)
        subscription.period_ends_at = None
        self.assertFalse(subscription.is_entitled)

    def test_stripe_period_end_supports_subscription_items(self):
        end = int((timezone.now() + timedelta(days=30)).timestamp())
        self.assertEqual(
            stripe_subscription_period_end({"items": {"data": [{"current_period_end": end}]}}).timestamp(),
            end,
        )

    @patch.dict(os.environ, {"STRIPE_WEBHOOK_SECRET": "whsec_test", "STRIPE_SECRET_KEY": "sk_test_placeholder"})
    @patch("accounts.views.stripe.Webhook.construct_event")
    @patch("accounts.views.stripe.Subscription.retrieve")
    def test_failed_payment_blocks_and_successful_subscription_update_restores_access(self, retrieve, construct_event):
        user = User.objects.create_user(
            email="renewal@example.com",
            username="renewal",
            password="test-password-123",
        )
        Subscription.objects.create(
            user=user,
            status=Subscription.Status.ACTIVE,
            trial_ends_at=timezone.now() - timedelta(days=30),
            period_ends_at=timezone.now() + timedelta(days=1),
            stripe_customer_id="cus_renewal",
            stripe_subscription_id="sub_renewal",
        )
        self.client.force_authenticate(user=user)
        self.assertTrue(self.client.get("/api/auth/subscription/").data["active"])
        construct_event.return_value = {
            "type": "invoice.payment_failed",
            "data": {"object": {"customer": "cus_renewal"}},
        }
        retrieve.return_value = {"id": "sub_renewal", "customer": "cus_renewal", "status": "past_due"}
        self.assertEqual(self.client.post("/api/billing/stripe/webhook/", {}, format="json").status_code, 200)
        self.assertFalse(self.client.get("/api/auth/subscription/").data["active"])

        end = int((timezone.now() + timedelta(days=30)).timestamp())
        construct_event.return_value = {
            "type": "customer.subscription.updated",
            "data": {"object": {
                "id": "sub_renewal",
                "customer": "cus_renewal",
                "status": "active",
                "items": {"data": [{"current_period_end": end}]},
            }},
        }
        retrieve.return_value = construct_event.return_value["data"]["object"]
        self.assertEqual(self.client.post("/api/billing/stripe/webhook/", {}, format="json").status_code, 200)
        self.assertTrue(self.client.get("/api/auth/subscription/").data["active"])

    @patch.dict(os.environ, {"STRIPE_WEBHOOK_SECRET": "whsec_test", "STRIPE_SECRET_KEY": "sk_test_placeholder"})
    @patch("accounts.views.stripe.Webhook.construct_event")
    def test_invoice_before_customer_association_is_retried_and_not_lost(self, construct_event):
        user = User.objects.create_user(email="invoice@example.com", username="invoice", password="test-password")
        subscription = Subscription.objects.create(user=user, trial_ends_at=timezone.now())
        construct_event.return_value = {
            "type": "invoice.paid",
            "data": {"object": {"id": "in_test", "customer": "cus_test", "amount_paid": 3000}},
        }
        with self.assertLogs("accounts.views", level="ERROR"):
            self.assertEqual(self.client.post("/api/billing/stripe/webhook/", {}, format="json").status_code, 503)
        self.assertEqual(Payment.objects.count(), 0)
        subscription.stripe_customer_id = "cus_test"
        subscription.save(update_fields=["stripe_customer_id"])
        self.assertEqual(self.client.post("/api/billing/stripe/webhook/", {}, format="json").status_code, 200)
        self.assertEqual(self.client.post("/api/billing/stripe/webhook/", {}, format="json").status_code, 200)
        self.assertEqual(Payment.objects.filter(user=user, stripe_invoice_id="in_test").count(), 1)

    @patch.dict(os.environ, {"STRIPE_WEBHOOK_SECRET": "whsec_test", "STRIPE_SECRET_KEY": "sk_test_placeholder"})
    @patch("accounts.views.stripe.Webhook.construct_event")
    @patch("accounts.views.stripe.Subscription.retrieve")
    def test_old_subscription_event_uses_current_stripe_state(self, retrieve, construct_event):
        user = User.objects.create_user(email="order@example.com", username="order", password="test-password")
        subscription = Subscription.objects.create(
            user=user, trial_ends_at=timezone.now(), stripe_subscription_id="sub_order",
        )
        retrieve.return_value = {"id": "sub_order", "customer": "cus_order", "status": "canceled"}
        construct_event.return_value = {
            "type": "customer.subscription.updated",
            "data": {"object": {"id": "sub_order", "status": "active"}},
        }
        self.assertEqual(self.client.post("/api/billing/stripe/webhook/", {}, format="json").status_code, 200)
        subscription.refresh_from_db()
        self.assertEqual(subscription.status, Subscription.Status.CANCELED)

    @patch.dict(os.environ, {"STRIPE_WEBHOOK_SECRET": "whsec_test"})
    @patch("accounts.views.stripe.Webhook.construct_event")
    def test_old_checkout_cannot_replace_newer_subscription(self, construct_event):
        user = User.objects.create_user(email="old-checkout@example.com", username="old-checkout", password="test-password")
        subscription = Subscription.objects.create(
            user=user, trial_ends_at=timezone.now(), stripe_subscription_id="sub_new",
            stripe_customer_id="cus_new", stripe_checkout_session_id="cs_new",
        )
        construct_event.return_value = {
            "type": "checkout.session.completed",
            "data": {"object": {
                "id": "cs_old", "subscription": "sub_old", "customer": "cus_old",
                "metadata": {"user_id": str(user.id)},
            }},
        }
        with self.assertLogs("accounts.views", level="WARNING"):
            self.assertEqual(self.client.post("/api/billing/stripe/webhook/", {}, format="json").status_code, 200)
        subscription.refresh_from_db()
        self.assertEqual(subscription.stripe_subscription_id, "sub_new")
        self.assertEqual(subscription.stripe_customer_id, "cus_new")

    @patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_test_placeholder", "STRIPE_PRICE_ID": "price_test"})
    @patch("accounts.views.stripe.Price.retrieve")
    @patch("accounts.views.stripe.checkout.Session.create")
    @patch("accounts.views.stripe.checkout.Session.retrieve")
    def test_repeated_checkout_reuses_open_session(self, retrieve_session, create_session, retrieve_price):
        from types import SimpleNamespace

        user = User.objects.create_user(email="repeat@example.com", username="repeat", password="test-password")
        Subscription.objects.create(
            user=user, status=Subscription.Status.INACTIVE, trial_ends_at=timezone.now() - timedelta(days=1),
        )
        self.client.force_authenticate(user=user)
        retrieve_price.return_value = {
            "active": True, "unit_amount": 3000, "currency": "mxn", "recurring": {"interval": "month"},
        }
        create_session.return_value = SimpleNamespace(id="cs_test", url="https://checkout.stripe.com/test")
        retrieve_session.return_value = SimpleNamespace(status="open", url="https://checkout.stripe.com/test")
        first = self.client.post("/api/billing/checkout/", {}, format="json")
        second = self.client.post("/api/billing/checkout/", {}, format="json")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.data["checkout_url"], first.data["checkout_url"])
        create_session.assert_called_once()

    @patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_test_placeholder", "STRIPE_PRICE_ID": "price_test"})
    @patch("accounts.views.stripe.Price.retrieve")
    @patch("accounts.views.stripe.checkout.Session.create")
    def test_checkout_retry_reuses_key_after_network_failure(self, create_session, retrieve_price):
        from types import SimpleNamespace
        import stripe

        user = User.objects.create_user(email="retry@example.com", username="retry", password="test-password")
        Subscription.objects.create(
            user=user, status=Subscription.Status.INACTIVE, trial_ends_at=timezone.now() - timedelta(days=1),
        )
        self.client.force_authenticate(user=user)
        retrieve_price.return_value = {
            "active": True, "unit_amount": 3000, "currency": "mxn", "recurring": {"interval": "month"},
        }
        create_session.side_effect = [
            stripe.APIConnectionError("test failure"),
            SimpleNamespace(id="cs_retry", url="https://checkout.stripe.com/test"),
        ]
        with self.assertLogs("accounts.views", level="ERROR"):
            self.assertEqual(self.client.post("/api/billing/checkout/", {}, format="json").status_code, 502)
        self.assertEqual(self.client.post("/api/billing/checkout/", {}, format="json").status_code, 200)
        self.assertEqual(
            create_session.call_args_list[0].kwargs["idempotency_key"],
            create_session.call_args_list[1].kwargs["idempotency_key"],
        )

    @patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_test_placeholder", "STRIPE_PRICE_ID": "price_test"})
    @patch("accounts.views.stripe.Price.retrieve")
    @patch("accounts.views.stripe.checkout.Session.create")
    def test_unknown_old_checkout_is_not_recreated_after_idempotency_expires(self, create_session, retrieve_price):
        import uuid

        user = User.objects.create_user(email="old@example.com", username="old", password="test-password")
        Subscription.objects.create(
            user=user, status=Subscription.Status.INACTIVE, trial_ends_at=timezone.now() - timedelta(days=1),
            checkout_attempt_id=uuid.uuid4(), checkout_attempt_created_at=timezone.now() - timedelta(hours=24),
        )
        self.client.force_authenticate(user=user)
        retrieve_price.return_value = {
            "active": True, "unit_amount": 3000, "currency": "mxn", "recurring": {"interval": "month"},
        }
        with self.assertLogs("accounts.views", level="ERROR"):
            self.assertEqual(self.client.post("/api/billing/checkout/", {}, format="json").status_code, 409)
        create_session.assert_not_called()

    @patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_test_placeholder", "STRIPE_PRICE_ID": "price_test"})
    @patch("accounts.views.stripe.Price.retrieve")
    @patch("accounts.views.stripe.checkout.Session.create")
    def test_checkout_rejects_a_price_that_is_not_30_mxn_monthly(
        self,
        create_checkout,
        retrieve_price,
    ):
        user = User.objects.create_user(
            email="checkout@example.com",
            username="checkout",
            password="SABIX-test-password-2026",
        )
        Subscription.objects.create(
            user=user,
            status=Subscription.Status.INACTIVE,
            trial_ends_at=timezone.now() - timedelta(days=1),
        )
        self.client.force_authenticate(user=user)
        retrieve_price.return_value = {
            "active": True,
            "unit_amount": 3000,
            "currency": "mxn",
            "recurring": {"interval": "year"},
        }

        response = self.client.post("/api/billing/checkout/", {}, format="json")

        self.assertEqual(response.status_code, 503)
        self.assertFalse(create_checkout.called)

    @patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_test_placeholder", "STRIPE_PRICE_ID": "price_test"})
    @patch("accounts.views.stripe.checkout.Session.create")
    @patch("accounts.views.stripe.billing_portal.Session.create")
    @patch("accounts.views.stripe.Price.retrieve")
    def test_failed_renewal_opens_portal_without_creating_duplicate_subscription(
        self, retrieve_price, create_portal, create_checkout,
    ):
        user = User.objects.create_user(
            email="pending@example.com",
            username="pending",
            password="test-password-123",
        )
        Subscription.objects.create(
            user=user,
            status=Subscription.Status.PAST_DUE,
            trial_ends_at=timezone.now() - timedelta(days=40),
            stripe_customer_id="cus_test",
            stripe_subscription_id="sub_test",
        )
        self.client.force_authenticate(user=user)
        retrieve_price.return_value = {
            "active": True, "unit_amount": 3000, "currency": "mxn", "recurring": {"interval": "month"},
        }
        create_portal.return_value.url = "https://billing.stripe.com/test"

        response = self.client.post("/api/billing/checkout/", {}, format="json")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["checkout_url"], "https://billing.stripe.com/test")
        create_portal.assert_called_once_with(customer="cus_test")
        create_checkout.assert_not_called()
