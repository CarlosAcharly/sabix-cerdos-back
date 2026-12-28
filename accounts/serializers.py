from datetime import timedelta
from math import ceil

from django.contrib.auth.password_validation import validate_password
from django.db import transaction
from django.utils import timezone
from rest_framework import serializers
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer

from .models import Payment, Subscription, User


def subscription_payload(user):
    subscription, _ = Subscription.objects.get_or_create(
        user=user,
        defaults={
            "trial_ends_at": user.date_joined + timedelta(days=30),
            "status": Subscription.Status.TRIALING,
        },
    )
    now = timezone.now()
    in_trial = subscription.status == Subscription.Status.TRIALING and now < subscription.trial_ends_at
    active = subscription.is_entitled
    if subscription.status == Subscription.Status.TRIALING and not in_trial:
        changed = Subscription.objects.filter(
            pk=subscription.pk, status=Subscription.Status.TRIALING, trial_ends_at__lte=now
        ).update(status=Subscription.Status.INACTIVE, updated_at=now)
        if changed:
            subscription.status = Subscription.Status.INACTIVE
        else:
            subscription.refresh_from_db()
            return subscription_payload(user)
    end_date = subscription.trial_ends_at if subscription.status == Subscription.Status.TRIALING else subscription.period_ends_at
    days_left = max(0, ceil((end_date - now).total_seconds() / 86_400)) if end_date else 0
    return {
        "active": active,
        "status": subscription.status,
        "trial_ends_at": subscription.trial_ends_at.isoformat(),
        "period_ends_at": subscription.period_ends_at.isoformat() if subscription.period_ends_at else None,
        "days_remaining": days_left,
        "in_trial": in_trial,
        "cancel_at_period_end": subscription.cancel_at_period_end,
        "price_amount": 3000,
        "currency": "MXN",
    }


class RegisterSerializer(serializers.Serializer):
    email = serializers.EmailField()
    username = serializers.CharField(max_length=150)
    password = serializers.CharField(write_only=True, min_length=8)
    password2 = serializers.CharField(write_only=True)
    first_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    last_name = serializers.CharField(max_length=150, required=False, allow_blank=True)

    def validate_email(self, value):
        normalized = value.strip().lower()
        if User.objects.filter(email__iexact=normalized).exists():
            raise serializers.ValidationError("Este correo ya está registrado.")
        return normalized

    def validate_username(self, value):
        username = value.strip()
        if User.objects.filter(username__iexact=username).exists():
            raise serializers.ValidationError("Este nombre de usuario ya está en uso.")
        return username

    def validate(self, attrs):
        if attrs["password"] != attrs["password2"]:
            raise serializers.ValidationError({"password2": "Las contraseñas no coinciden."})
        validate_password(attrs["password"])
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        validated_data.pop("password2")
        password = validated_data.pop("password")
        user = User.objects.create_user(password=password, **validated_data)
        Subscription.objects.create(
            user=user,
            status=Subscription.Status.TRIALING,
            trial_ends_at=user.date_joined + timedelta(days=30),
        )
        return user


class LoginTokenSerializer(TokenObtainPairSerializer):
    username_field = User.USERNAME_FIELD

    def validate(self, attrs):
        attrs[self.username_field] = attrs[self.username_field].strip().lower()
        result = super().validate(attrs)
        result["user"] = {
            "id": self.user.id,
            "email": self.user.email,
            "username": self.user.username,
            "first_name": self.user.first_name,
            "last_name": self.user.last_name,
        }
        result["subscription"] = subscription_payload(self.user)
        return result


class PasswordResetRequestSerializer(serializers.Serializer):
    email = serializers.EmailField()


class PasswordResetConfirmSerializer(serializers.Serializer):
    email = serializers.EmailField()
    code = serializers.RegexField(r"^[0-9]{8}$")
    password = serializers.CharField(write_only=True, min_length=8, trim_whitespace=False)
    password2 = serializers.CharField(write_only=True, trim_whitespace=False)

    def validate(self, attrs):
        if attrs["password"] != attrs["password2"]:
            raise serializers.ValidationError({"password2": "Las contraseñas no coinciden."})
        return attrs


class PaymentSerializer(serializers.ModelSerializer):
    class Meta:
        model = Payment
        fields = ["amount", "currency", "status", "paid_at", "period_start", "period_end"]
