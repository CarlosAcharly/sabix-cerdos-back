from django.urls import path
from django.contrib.auth.views import LogoutView

from . import views

app_name = "panel"

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("login/", views.PanelLoginView.as_view(), name="login"),
    path("logout/", LogoutView.as_view(next_page="panel:login"), name="logout"),
    path("usuarios/", views.user_list, name="users"),
    path("usuarios/<int:user_id>/", views.user_detail, name="user_detail"),
    path("usuarios/<int:user_id>/editar/", views.user_edit, name="user_edit"),
    path("usuarios/<int:user_id>/estado/", views.user_status, name="user_status"),
    path("suscripciones/", views.subscription_list, name="subscriptions"),
    path("pagos/", views.payment_list, name="payments"),
]
