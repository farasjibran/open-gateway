from __future__ import annotations

from django.urls import path
from django.contrib.auth import views as auth_views

from . import views

urlpatterns = [
    path(
        "login/",
        auth_views.LoginView.as_view(
            template_name="dashboard/login.html", redirect_authenticated_user=True
        ),
        name="login",
    ),
    path("logout/", auth_views.LogoutView.as_view(next_page="login"), name="logout"),
    path("", views.overview, name="console-overview"),
    path("accounts/", views.account_list, name="console-accounts"),
    path("accounts/<uuid:account_id>/", views.account_detail, name="console-account-detail"),
    path("accounts/<uuid:account_id>/edit/", views.account_detail, name="console-account-edit"),
    path("accounts/<uuid:account_id>/delete/", views.account_delete, name="console-account-delete"),
    path("accounts/<uuid:account_id>/probe/", views.account_probe, name="console-account-probe"),
    path(
        "accounts/<uuid:account_id>/health/",
        views.account_health_check,
        name="console-account-health",
    ),
    path("accounts/health/", views.accounts_health_check, name="console-accounts-health"),
    path(
        "accounts/<uuid:account_id>/refresh-token/",
        views.account_refresh_token,
        name="console-account-refresh-token",
    ),
    path(
        "accounts/<uuid:account_id>/clear-cooldown/",
        views.account_clear_cooldown,
        name="console-account-clear-cooldown",
    ),
    path("client-keys/", views.client_keys, name="console-client-keys"),
    path(
        "client-keys/<uuid:key_id>/revoke/",
        views.client_key_revoke,
        name="console-client-key-revoke",
    ),
    path(
        "client-keys/<uuid:key_id>/delete/",
        views.client_key_delete,
        name="console-client-key-delete",
    ),
    path("routing/", views.routing_config, name="console-routing"),
    path("calls/", views.call_history, name="console-calls"),
    path("calls/<uuid:call_id>/", views.call_detail, name="console-call-detail"),
    path("analysis/", views.analysis_dashboard, name="console-analysis"),
    path(
        "analysis/probe-limits/",
        views.analysis_probe_limits,
        name="console-analysis-probe-limits",
    ),
]