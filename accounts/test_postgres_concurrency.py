import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import close_old_connections, connections
from django.test import TransactionTestCase, override_settings, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.test import APIClient

from .models import Subscription


@skipUnlessDBFeature("has_select_for_update")
@override_settings(REST_FRAMEWORK={
    "DEFAULT_AUTHENTICATION_CLASSES": ["rest_framework_simplejwt.authentication.JWTAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_THROTTLE_CLASSES": [],
})
class CheckoutConcurrencyTests(TransactionTestCase):
    @patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_test_placeholder", "STRIPE_PRICE_ID": "price_test"})
    @patch("accounts.views.stripe.checkout.Session.retrieve")
    @patch("accounts.views.stripe.checkout.Session.create")
    @patch("accounts.views.stripe.Price.retrieve")
    @patch("rest_framework.throttling.SimpleRateThrottle.allow_request", return_value=True)
    def test_simultaneous_requests_share_one_checkout(self, _throttle, price, create, retrieve):
        user = get_user_model().objects.create_user(
            email="concurrent@example.com", username="concurrent", password="test-password",
        )
        Subscription.objects.create(
            user=user, status=Subscription.Status.INACTIVE, trial_ends_at=timezone.now() - timedelta(days=1),
        )
        price.return_value = {
            "active": True, "unit_amount": 3000, "currency": "mxn", "recurring": {"interval": "month"},
        }
        create.return_value = SimpleNamespace(id="cs_shared", url="https://checkout.stripe.com/test")
        retrieve.return_value = SimpleNamespace(status="open", url="https://checkout.stripe.com/test")
        barrier = Barrier(2)

        def request_checkout():
            close_old_connections()
            try:
                client = APIClient()
                client.force_authenticate(user=user)
                barrier.wait(timeout=10)
                response = client.post("/api/billing/checkout/", {}, format="json")
                return response.status_code, response.data
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: request_checkout(), range(2)))
        self.assertEqual([status for status, _ in results], [200, 200])
        self.assertEqual(results[0][1]["checkout_url"], results[1][1]["checkout_url"])
        create.assert_called_once()
