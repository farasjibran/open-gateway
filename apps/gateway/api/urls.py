"""JSON management API routes (see ``docs/05-schema-api-tasks.md`` section 3)."""

from __future__ import annotations

from django.urls import path

from . import accounts, analytics

urlpatterns = [
    path("accounts/", accounts.accounts_collection, name="api-accounts"),
    path("accounts/<uuid:account_id>/", accounts.account_detail, name="api-account-detail"),
    path("accounts/<uuid:account_id>/probe/", accounts.account_probe, name="api-account-probe"),
    path("accounts/<uuid:account_id>/health/", accounts.account_health, name="api-account-health"),
    path("health/", accounts.health_check_pool, name="api-health"),
    path(
        "accounts/<uuid:account_id>/clear-cooldown/",
        accounts.account_clear_cooldown,
        name="api-account-clear-cooldown",
    ),
    path("routing/", accounts.routing_config, name="api-routing"),
    path("client-keys/", accounts.client_keys_collection, name="api-client-keys"),
    path("client-keys/<uuid:key_id>/revoke/", accounts.client_key_revoke, name="api-client-key-revoke"),
    path("client-keys/<uuid:key_id>/delete/", accounts.client_key_delete, name="api-client-key-delete"),
    path("calls/", analytics.calls_collection, name="api-calls"),
    path("calls/<uuid:call_id>/", analytics.call_detail, name="api-call-detail"),
    path("analysis/", analytics.analysis_overview, name="api-analysis"),
    path("analysis/trend-daily/", analytics.analysis_trend_daily, name="api-analysis-trend-daily"),
    path("analysis/trend-hourly/", analytics.analysis_trend_hourly, name="api-analysis-trend-hourly"),
    path(
        "analysis/token-timeline/",
        analytics.analysis_token_timeline,
        name="api-analysis-token-timeline",
    ),
    path("analysis/limit-trend/", analytics.analysis_limit_trend, name="api-analysis-limit-trend"),
    path(
        "analysis/probe-limits/",
        analytics.analysis_probe_limits,
        name="api-analysis-probe-limits",
    ),
]