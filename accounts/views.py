import logging
import os
import secrets
import uuid
from datetime import datetime, timedelta, timezone as dt_timezone

import stripe
from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.mail import send_mail
from django.db import IntegrityError, transaction
from django.http import HttpResponse
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.views.decorators.csrf import csrf_exempt
from django.utils.decorators import method_decorator
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken

from .models import PasswordResetCode, Payment, Subscription, User
from .serializers import (
    LoginTokenSerializer,
    PasswordResetConfirmSerializer,
    PasswordResetRequestSerializer,
    PaymentSerializer,
    RegisterSerializer,
    subscription_payload,
)

logger = logging.getLogger(__name__)


class RegisterView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [AnonRateThrottle]

    def post(self, request):
        serializer = RegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            user = serializer.save()
        except IntegrityError:
            data = serializer.validated_data
            if not User.objects.filter(email__iexact=data["email"]).exists() and not User.objects.filter(
                username__iexact=data["username"]
            ).exists():
                raise
            return Response(
                {"detail": "El correo o el nombre de usuario ya está registrado."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        refresh = RefreshToken.for_user(user)
        return Response(
            {
                "user": {
                    "id": user.id,
                    "email": user.email,
                    "username": user.username,
                    "first_name": user.first_name,
                    "last_name": user.last_name,
                },
                "access": str(refresh.access_token),
                "refresh": str(refresh),
                "subscription": subscription_payload(user),
            },
            status=status.HTTP_201_CREATED,
        )


class LoginView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [AnonRateThrottle]

    def post(self, request):
        serializer = LoginTokenSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(serializer.validated_data)


class PasswordResetRequestThrottle(AnonRateThrottle):
    scope = "password_reset_request"
    rate = "5/minute"


class PasswordResetConfirmThrottle(AnonRateThrottle):
    scope = "password_reset_confirm"
    rate = "20/minute"


def password_reset_hash(user, code):
    return salted_hmac(
        "accounts.password_reset",
        f"{user.pk}:{user.password}:{code}",
        algorithm="sha256",
    ).hexdigest()


class PasswordResetRequestView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [PasswordResetRequestThrottle]

    def post(self, request):
        serializer = PasswordResetRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if settings.EMAIL_BACKEND == "django.core.mail.backends.smtp.EmailBackend" and (
            not settings.EMAIL_HOST or not settings.DEFAULT_FROM_EMAIL
        ):
            logger.error("Password reset email is not configured.")
            return Response(
                {"detail": "La recuperación por correo no está configurada. Contacta a soporte."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        generic_response = {
            "detail": "Si el correo está registrado y el envío está disponible, recibirás un código. "
            "Revisa también correo no deseado."
        }
        email = serializer.validated_data["email"].strip().lower()
        try:
            with transaction.atomic():
                user = User.objects.select_for_update().filter(email__iexact=email, is_active=True).first()
                if not user or not user.has_usable_password():
                    return Response(generic_response)
                now = timezone.now()
                reset = PasswordResetCode.objects.filter(user=user).first()
                if reset and (
                    (reset.locked_until and now < reset.locked_until)
                    or now < reset.last_sent_at + timedelta(minutes=1)
                ):
                    return Response(generic_response)
                if not reset:
                    reset = PasswordResetCode(user=user, attempts=0)
                elif reset.locked_until and now >= reset.locked_until:
                    reset.attempts = 0
                    reset.locked_until = None
                code = f"{secrets.randbelow(100_000_000):08d}"
                reset.code_hash = password_reset_hash(user, code)
                reset.expires_at = now + timedelta(minutes=10)
                reset.last_sent_at = now
                reset.save()
                sent = send_mail(
                    "Código para recuperar tu contraseña de SABIX",
                    f"Tu código de verificación es: {code}\n\n"
                    "Vence en 10 minutos y solo se puede usar una vez. "
                    "Si no solicitaste este cambio, ignora este correo.",
                    settings.DEFAULT_FROM_EMAIL or None,
                    [user.email],
                    fail_silently=False,
                )
                if sent != 1:
                    raise OSError("Email backend did not accept the message.")
        except OSError:
            logger.exception("Password reset email delivery failed.")
        return Response(generic_response)


class PasswordResetConfirmView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [PasswordResetConfirmThrottle]

    def post(self, request):
        serializer = PasswordResetConfirmSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        invalid = {"detail": "El código no es válido, venció o está bloqueado. Solicita otro más tarde."}
        with transaction.atomic():
            user = User.objects.select_for_update().filter(
                email__iexact=data["email"].strip().lower(), is_active=True
            ).first()
            reset = PasswordResetCode.objects.filter(user=user).first() if user else None
            now = timezone.now()
            if (
                not user or not reset or not user.has_usable_password()
                or reset.expires_at <= now or (reset.locked_until and reset.locked_until > now)
            ):
                return Response(invalid, status=status.HTTP_400_BAD_REQUEST)
            if not constant_time_compare(reset.code_hash, password_reset_hash(user, data["code"])):
                reset.attempts += 1
                if reset.attempts >= 5:
                    reset.locked_until = now + timedelta(minutes=15)
                    reset.expires_at = now
                reset.save(update_fields=["attempts", "locked_until", "expires_at"])
                return Response(invalid, status=status.HTTP_400_BAD_REQUEST)
            try:
                validate_password(data["password"], user)
            except DjangoValidationError as error:
                return Response({"password": error.messages}, status=status.HTTP_400_BAD_REQUEST)
            user.set_password(data["password"])
            user.save(update_fields=["password"])
            for token in OutstandingToken.objects.filter(user=user):
                BlacklistedToken.objects.get_or_create(token=token)
            reset.delete()
        return Response({"detail": "Contraseña actualizada. Ya puedes iniciar sesión."})


class SubscriptionView(APIView):
    def get(self, request):
        return Response(subscription_payload(request.user))


class CheckoutView(APIView):
    def post(self, request):
        if not os.environ.get("STRIPE_SECRET_KEY") or not os.environ.get("STRIPE_PRICE_ID"):
            return Response(
                {"detail": "Los pagos aún no están configurados en el servidor."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        try:
            stripe.api_key = os.environ["STRIPE_SECRET_KEY"]
            price = stripe.Price.retrieve(os.environ["STRIPE_PRICE_ID"])
            recurring = price.get("recurring") or {}
            if (
                not price.get("active")
                or price.get("unit_amount") != 3000
                or price.get("currency", "").lower() != "mxn"
                or recurring.get("interval") != "month"
                or recurring.get("interval_count", 1) != 1
            ):
                logger.error("Configured Stripe price must be active, monthly, and MXN 30.00.")
                return Response(
                    {"detail": "El precio configurado no coincide con el plan mensual de $30 MXN."},
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
            Subscription.objects.get_or_create(
                user=request.user,
                defaults={"trial_ends_at": request.user.date_joined + timedelta(days=30)},
            )
            # Persist the idempotency key before contacting Stripe, including on network errors.
            with transaction.atomic():
                subscription = Subscription.objects.select_for_update().get(user=request.user)
                if subscription.is_entitled:
                    return Response(
                        {"detail": "Tu prueba o suscripción todavía está activa."},
                        status=status.HTTP_409_CONFLICT,
                    )
                has_existing_subscription = (
                    subscription.stripe_subscription_id
                    and subscription.status != Subscription.Status.CANCELED
                )
                if not has_existing_subscription and not subscription.checkout_attempt_id:
                    subscription.checkout_attempt_id = uuid.uuid4()
                    subscription.checkout_attempt_created_at = timezone.now()
                    subscription.save(update_fields=["checkout_attempt_id", "checkout_attempt_created_at", "updated_at"])

            with transaction.atomic():
                subscription = Subscription.objects.select_for_update().get(user=request.user)
                if subscription.is_entitled:
                    return Response(
                        {"detail": "Tu prueba o suscripción todavía está activa."},
                        status=status.HTTP_409_CONFLICT,
                    )
                if subscription.stripe_subscription_id and subscription.status != Subscription.Status.CANCELED:
                    if not subscription.stripe_customer_id:
                        return Response(
                            {"detail": "No se encontró el cliente de Stripe. Contacta a soporte."},
                            status=status.HTTP_409_CONFLICT,
                        )
                    portal = stripe.billing_portal.Session.create(customer=subscription.stripe_customer_id)
                    return Response({"checkout_url": portal.url})
                if subscription.stripe_checkout_session_id:
                    existing = stripe.checkout.Session.retrieve(subscription.stripe_checkout_session_id)
                    if existing.status == "open" and existing.url:
                        return Response({"checkout_url": existing.url})
                    completed_canceled_subscription = (
                        existing.status == "complete"
                        and subscription.status == Subscription.Status.CANCELED
                        and existing.subscription == subscription.stripe_subscription_id
                    )
                    if existing.status != "expired" and not completed_canceled_subscription:
                        return Response(
                            {"detail": "Tu pago está en proceso. Espera y actualiza tu suscripción."},
                            status=status.HTTP_409_CONFLICT,
                        )
                    subscription.checkout_attempt_id = None
                    subscription.checkout_attempt_created_at = None
                    subscription.stripe_checkout_session_id = ""
                    subscription.save(update_fields=[
                        "checkout_attempt_id", "checkout_attempt_created_at",
                        "stripe_checkout_session_id", "updated_at",
                    ])
                    return Response(
                        {"detail": "La sesión de pago anterior terminó. Intenta iniciar el pago de nuevo."},
                        status=status.HTTP_409_CONFLICT,
                    )
                if (
                    not subscription.checkout_attempt_created_at
                    or subscription.checkout_attempt_created_at <= timezone.now() - timedelta(hours=23)
                ):
                    logger.error("Checkout attempt requires reconciliation for user %s.", request.user.pk)
                    return Response(
                        {"detail": "No se pudo confirmar una sesión de pago anterior. Contacta a soporte."},
                        status=status.HTTP_409_CONFLICT,
                    )
                session = stripe.checkout.Session.create(
                    mode="subscription",
                    customer=subscription.stripe_customer_id or None,
                    customer_email=None if subscription.stripe_customer_id else request.user.email,
                    line_items=[{"price": os.environ["STRIPE_PRICE_ID"], "quantity": 1}],
                    success_url=os.environ.get("APP_SUCCESS_URL", "sabix://account?payment=success"),
                    cancel_url=os.environ.get("APP_CANCEL_URL", "sabix://account?payment=cancelled"),
                    client_reference_id=str(request.user.id),
                    metadata={"user_id": str(request.user.id)},
                    subscription_data={"metadata": {"user_id": str(request.user.id)}},
                    idempotency_key=f"subscription-checkout-{subscription.checkout_attempt_id}",
                )
                subscription.stripe_checkout_session_id = session.id
                subscription.save(update_fields=["stripe_checkout_session_id", "updated_at"])
        except stripe.StripeError:
            logger.exception("Stripe checkout session creation failed.")
            return Response(
                {"detail": "No fue posible iniciar el pago. Intenta de nuevo más tarde."},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        return Response({"checkout_url": session.url})


class PaymentsView(APIView):
    def get(self, request):
        payments = Payment.objects.filter(user=request.user).order_by("-paid_at")
        return Response(PaymentSerializer(payments, many=True).data)


class CancelSubscriptionView(APIView):
    def post(self, request):
        if not os.environ.get("STRIPE_SECRET_KEY"):
            return Response({"detail": "Los pagos aún no están configurados en el servidor."}, status=503)
        try:
            with transaction.atomic():
                subscription = Subscription.objects.select_for_update().filter(user=request.user).first()
                if not subscription or not subscription.stripe_subscription_id:
                    return Response({"detail": "No hay una suscripción de pago activa."}, status=400)
                stripe.api_key = os.environ["STRIPE_SECRET_KEY"]
                stripe_subscription = stripe.Subscription.modify(
                    subscription.stripe_subscription_id,
                    cancel_at_period_end=True,
                )
                subscription.cancel_at_period_end = bool(stripe_subscription.cancel_at_period_end)
                subscription.period_ends_at = stripe_subscription_period_end(stripe_subscription)
                subscription.save(update_fields=["cancel_at_period_end", "period_ends_at", "updated_at"])
        except stripe.StripeError:
            logger.exception("Stripe subscription cancellation failed.")
            return Response({"detail": "No se pudo programar la cancelación."}, status=502)
        return Response(subscription_payload(request.user))


def stripe_datetime(timestamp):
    if not timestamp:
        return None
    return datetime.fromtimestamp(timestamp, tz=dt_timezone.utc)


def stripe_subscription_period_end(subscription):
    timestamp = subscription.get("current_period_end")
    if not timestamp:
        items = subscription.get("items", {}).get("data", [])
        ends = [item["current_period_end"] for item in items if item.get("current_period_end")]
        timestamp = min(ends) if ends else None
    return stripe_datetime(timestamp)


@method_decorator(csrf_exempt, name="dispatch")
class StripeWebhookView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = []

    def post(self, request):
        webhook_secret = os.environ.get("STRIPE_WEBHOOK_SECRET")
        if not webhook_secret:
            return HttpResponse(status=503)
        try:
            event = stripe.Webhook.construct_event(
                request.body,
                request.headers.get("Stripe-Signature", ""),
                webhook_secret,
            )
        except (ValueError, stripe.SignatureVerificationError):
            return HttpResponse(status=400)

        event_type = event["type"]
        obj = event["data"]["object"]
        try:
            if event_type == "checkout.session.completed":
                self._checkout_completed(obj)
            elif event_type in ("customer.subscription.created", "customer.subscription.updated", "customer.subscription.deleted"):
                self._subscription_updated(obj)
            elif event_type in ("invoice.paid", "invoice.payment_succeeded"):
                self._invoice_paid(obj)
            elif event_type == "invoice.payment_failed":
                self._invoice_failed(obj)
        except (PendingStripeWebhook, stripe.StripeError):
            logger.exception("Stripe webhook %s could not be reconciled; requesting retry.", event_type)
            return HttpResponse(status=503)
        return HttpResponse(status=200)

    def _user_from_metadata(self, metadata, customer_id=None):
        user_id = (metadata or {}).get("user_id")
        if user_id:
            from .models import User

            return User.objects.filter(pk=user_id).first()
        if customer_id:
            subscription = Subscription.objects.filter(
                stripe_customer_id=customer_id
            ).select_related("user").first()
            return subscription.user if subscription else None
        return None

    def _checkout_completed(self, checkout):
        with transaction.atomic():
            subscription = Subscription.objects.select_for_update().filter(
                user_id=checkout.get("metadata", {}).get("user_id")
            ).first()
            if not subscription:
                raise PendingStripeWebhook("Checkout has no matching user subscription.")
            subscription_id = checkout.get("subscription")
            if not subscription_id or not checkout.get("customer"):
                raise PendingStripeWebhook("Checkout is missing the customer or subscription.")
            if subscription.stripe_subscription_id and subscription.stripe_subscription_id != subscription_id:
                if not subscription.stripe_checkout_session_id:
                    raise PendingStripeWebhook("Waiting for checkout session association.")
                if checkout.get("id") != subscription.stripe_checkout_session_id:
                    logger.warning("Ignoring checkout for an older or unrecognized subscription.")
                    return
            subscription.stripe_customer_id = checkout["customer"]
            subscription.stripe_subscription_id = subscription_id
            subscription.save(update_fields=["stripe_customer_id", "stripe_subscription_id", "updated_at"])

    def _subscription_updated(self, payload):
        subscription_id = payload.get("id")
        if not subscription_id or not os.environ.get("STRIPE_SECRET_KEY"):
            raise PendingStripeWebhook("Subscription ID or Stripe API key is missing.")
        with transaction.atomic():
            existing = Subscription.objects.select_for_update().filter(stripe_subscription_id=subscription_id).first()
            if not existing:
                user = self._user_from_metadata(payload.get("metadata"), payload.get("customer"))
                if not user:
                    raise PendingStripeWebhook("Subscription has no matching user.")
                existing = Subscription.objects.select_for_update().filter(user=user).first()
                if not existing:
                    raise PendingStripeWebhook("User has no local subscription.")
                if existing.stripe_subscription_id and existing.stripe_subscription_id != subscription_id:
                    if existing.status == Subscription.Status.CANCELED:
                        raise PendingStripeWebhook("Waiting for checkout to associate the new subscription.")
                    logger.warning("Ignoring an event for a different subscription.")
                    return
            stripe.api_key = os.environ["STRIPE_SECRET_KEY"]
            current = stripe.Subscription.retrieve(subscription_id)
            self._apply_subscription(existing, current)

    def _apply_subscription(self, existing, payload):
        stripe_status = payload.get("status")
        status_map = {
            "active": Subscription.Status.ACTIVE,
            "trialing": Subscription.Status.TRIALING,
            "past_due": Subscription.Status.PAST_DUE,
            "canceled": Subscription.Status.CANCELED,
            "unpaid": Subscription.Status.INACTIVE,
            "incomplete_expired": Subscription.Status.INACTIVE,
        }
        existing.status = status_map.get(stripe_status, Subscription.Status.INACTIVE)
        existing.stripe_customer_id = payload.get("customer") or existing.stripe_customer_id
        existing.stripe_subscription_id = payload.get("id")
        existing.period_ends_at = stripe_subscription_period_end(payload)
        existing.cancel_at_period_end = bool(payload.get("cancel_at_period_end"))
        existing.save()

    def _invoice_paid(self, invoice):
        subscription = Subscription.objects.filter(
            stripe_customer_id=invoice.get("customer")
        ).select_related("user").first()
        if not subscription:
            raise PendingStripeWebhook("Invoice customer is not yet associated with a user.")
        lines = invoice.get("lines", {}).get("data", [])
        period = lines[0].get("period", {}) if lines else {}
        Payment.objects.update_or_create(
            stripe_invoice_id=invoice["id"],
            defaults={
                "user": subscription.user,
                "amount": invoice.get("amount_paid", 0),
                "currency": invoice.get("currency", "mxn"),
                "status": Payment.Status.COMPLETED,
                "paid_at": stripe_datetime(invoice.get("status_transitions", {}).get("paid_at")),
                "period_start": stripe_datetime(period.get("start")),
                "period_end": stripe_datetime(period.get("end")),
            },
        )

    def _invoice_failed(self, invoice):
        subscription = Subscription.objects.filter(
            stripe_customer_id=invoice.get("customer")
        ).first()
        if not subscription or not subscription.stripe_subscription_id:
            raise PendingStripeWebhook("Invoice customer is not yet associated with a subscription.")
        self._subscription_updated({"id": subscription.stripe_subscription_id})


class PendingStripeWebhook(Exception):
    pass
