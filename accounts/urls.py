from django.urls import path
from rest_framework_simplejwt.views import TokenObtainPairView

from .views import (
    CancelSubscriptionView,
    CheckoutView,
    LoginView,
    PasswordResetConfirmView,
    PasswordResetRequestView,
    PaymentsView,
    SubscriptionView,
    StripeWebhookView,
)

urlpatterns = [
    path("auth/login/", LoginView.as_view(), name="login"),
    path("auth/password-reset/request/", PasswordResetRequestView.as_view(), name="password-reset-request"),
    path("auth/password-reset/confirm/", PasswordResetConfirmView.as_view(), name="password-reset-confirm"),
    path("auth/subscription/", SubscriptionView.as_view(), name="subscription"),
    path("billing/checkout/", CheckoutView.as_view(), name="checkout"),
    path("billing/cancel/", CancelSubscriptionView.as_view(), name="cancel-subscription"),
    path("billing/payments/", PaymentsView.as_view(), name="payments"),
    path("billing/stripe/webhook/", StripeWebhookView.as_view(), name="stripe-webhook"),
]
