import logging
import math
from functools import wraps

from django.contrib import messages
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import LoginView
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse_lazy
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe
from rest_framework.throttling import SimpleRateThrottle

from accounts.models import Payment, Subscription

from .forms import PanelAuthenticationForm, UserProfileForm

User = get_user_model()
logger = logging.getLogger(__name__)
PAGE_SIZE = 25


class PanelLoginThrottle(SimpleRateThrottle):
    rate = "20/minute"
    cache_format = "panel_login_%(ident)s"

    def get_cache_key(self, request, view):
        return self.cache_format % {"ident": request.META["REMOTE_ADDR"]}


class PanelLoginView(LoginView):
    template_name = "panel/login.html"
    authentication_form = PanelAuthenticationForm
    next_page = reverse_lazy("panel:dashboard")

    @method_decorator(never_cache)
    def dispatch(self, request, *args, **kwargs):
        if request.method == "POST":
            throttle = PanelLoginThrottle()
            if not throttle.allow_request(request, self):
                context = self.get_context_data(form=self.get_form(), rate_limited=True)
                response = render(request, self.template_name, context, status=429)
                wait = throttle.wait()
                if wait is not None:
                    response["Retry-After"] = str(max(1, math.ceil(wait)))
                return response
        return super().dispatch(request, *args, **kwargs)


def superuser_required(view):
    @never_cache
    @login_required(login_url="panel:login")
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_active or not request.user.is_superuser:
            raise PermissionDenied
        return view(request, *args, **kwargs)

    return wrapped


def search_users(queryset, query):
    if query:
        queryset = queryset.filter(
            Q(email__icontains=query)
            | Q(username__icontains=query)
            | Q(first_name__icontains=query)
            | Q(last_name__icontains=query)
        )
    return queryset


def log_change(actor, user, message):
    LogEntry.objects.log_actions(actor.pk, [user], CHANGE, message, single_object=True)


@superuser_required
@require_safe
def dashboard(request):
    return render(request, "panel/dashboard.html", {
        "user_count": User.objects.count(),
        "active_users": User.objects.filter(is_active=True).count(),
        "trial_count": Subscription.objects.filter(status=Subscription.Status.TRIALING).count(),
        "active_subscriptions": Subscription.objects.filter(status=Subscription.Status.ACTIVE).count(),
        "past_due": Subscription.objects.filter(status=Subscription.Status.PAST_DUE).count(),
    })


@superuser_required
@require_safe
def user_list(request):
    query = request.GET.get("q", "").strip()
    status = request.GET.get("status", "")
    users = search_users(User.objects.select_related("subscription").order_by("-date_joined", "-pk"), query)
    if status == "active":
        users = users.filter(is_active=True)
    elif status == "inactive":
        users = users.filter(is_active=False)
    return render(request, "panel/user_list.html", {
        "page_obj": Paginator(users, PAGE_SIZE).get_page(request.GET.get("page")),
        "query": query,
        "status": status,
    })


@superuser_required
@require_safe
def user_detail(request, user_id):
    user = get_object_or_404(User.objects.select_related("subscription"), pk=user_id)
    payments = user.payments.order_by("-paid_at", "-pk")[:10]
    return render(request, "panel/user_detail.html", {"account": user, "payments": payments})


@superuser_required
@require_http_methods(["GET", "POST"])
def user_edit(request, user_id):
    user = get_object_or_404(User, pk=user_id)
    form = UserProfileForm(request.POST if request.method == "POST" else None, instance=user)
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                if form.changed_data:
                    user = form.save(commit=False)
                    user.save(update_fields=form.changed_data)
                    log_change(request.user, user, "Datos básicos actualizados: " + ", ".join(form.changed_data))
        except IntegrityError:
            logger.exception("No se pudieron guardar los datos del usuario %s.", user_id)
            form.add_error(None, "No se pudieron guardar los datos. Comprueba que el correo y el usuario no estén en uso.")
        else:
            messages.success(request, "Datos del usuario actualizados.")
            return redirect("panel:user_detail", user_id=user.pk)
    return render(request, "panel/user_edit.html", {"account": user, "form": form})


@superuser_required
@require_http_methods(["GET", "POST"])
def user_status(request, user_id):
    user = get_object_or_404(User, pk=user_id)
    if user.is_superuser:
        raise PermissionDenied
    action = request.POST.get("action") if request.method == "POST" else request.GET.get("action")
    if action not in ("activate", "deactivate"):
        return HttpResponseBadRequest("Acción no válida.")
    if request.method == "POST":
        with transaction.atomic():
            user = get_object_or_404(User.objects.select_for_update(), pk=user_id)
            if user.is_superuser:
                raise PermissionDenied
            desired_state = action == "activate"
            if user.is_active != desired_state:
                user.is_active = desired_state
                user.save(update_fields=["is_active"])
                log_change(request.user, user, "Usuario activado." if desired_state else "Usuario desactivado.")
        messages.success(request, "Estado del usuario actualizado.")
        return redirect("panel:user_detail", user_id=user.pk)
    return render(request, "panel/user_status.html", {"account": user, "action": action})


@superuser_required
@require_safe
def subscription_list(request):
    query = request.GET.get("q", "").strip()
    status = request.GET.get("status", "")
    subscriptions = Subscription.objects.select_related("user").order_by("-created_at", "-pk")
    if query:
        subscriptions = subscriptions.filter(
            Q(user__email__icontains=query) | Q(user__username__icontains=query)
        )
    if status:
        subscriptions = subscriptions.filter(status=status)
    return render(request, "panel/subscription_list.html", {
        "page_obj": Paginator(subscriptions, PAGE_SIZE).get_page(request.GET.get("page")),
        "query": query,
        "status": status,
        "statuses": Subscription.Status.choices,
    })


@superuser_required
@require_safe
def payment_list(request):
    query = request.GET.get("q", "").strip()
    status = request.GET.get("status", "")
    payments = Payment.objects.select_related("user").order_by("-paid_at", "-pk")
    if query:
        payments = payments.filter(Q(user__email__icontains=query) | Q(user__username__icontains=query))
    if status:
        payments = payments.filter(status=status)
    return render(request, "panel/payment_list.html", {
        "page_obj": Paginator(payments, PAGE_SIZE).get_page(request.GET.get("page")),
        "query": query,
        "status": status,
        "statuses": Payment.Status.choices,
    })
