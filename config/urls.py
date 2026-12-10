"""URL routing for Open Gateway.

One canonical relay surface, ``/api/v1/*``, plus a health path, the installer scripts and the
operator console. Every other base URL form (``/v1``, ``/api``, ``/api/v1/v1``, or the bare
suffix) is normalised onto this surface by ``apps.gateway.middleware.RelayPathAliases`` before
routing, so a client works with whatever base URL it was given. See that module for why a
rewrite beats listing the same view four times.
"""

from django.contrib import admin
from django.urls import include, path

from apps.gateway.views import anthropic_proxy, install, models, openai_proxy

urlpatterns = [
    # The management API must be registered before "admin/" or Django admin's
    # catch-all would swallow it.
    path("admin/api/", include("apps.gateway.api.urls")),
    path("admin/", admin.site.urls),
    # Probes and uptime monitors ask for a root health path, and the operator console has
    # its own health page. Answer both instead of logging a 404 every few seconds.
    path("health", anthropic_proxy.health, name="service-health"),
    path("healthz", anthropic_proxy.health, name="service-healthz"),
    # One command installs Claude Code pointed at this gateway.
    path("install.sh", install.script, name="install-script"),
    path("install.ps1", install.powershell, name="install-script-powershell"),
    path("api/v1/models", models.models, name="proxy-models"),
    path("api/v1/models/<str:model_id>", models.model_detail, name="proxy-model"),
    path("api/v1/messages/health", anthropic_proxy.health, name="proxy-messages-health"),
    path("api/v1/messages", anthropic_proxy.messages, name="proxy-messages"),
    path(
        "api/v1/messages/count_tokens",
        anthropic_proxy.count_tokens,
        name="proxy-count-tokens",
    ),
    path(
        "api/v1/chat/completions",
        openai_proxy.chat_completions,
        name="proxy-chat-completions",
    ),
    path("api/v1/responses", openai_proxy.responses, name="proxy-responses"),
    path("", include("apps.dashboard.urls")),
]
