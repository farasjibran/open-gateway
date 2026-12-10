"""Anthropic-compatible proxy surface.

The proxy endpoints are CSRF-exempt: callers are SDKs and CLI tools authenticating with
an API key, not browsers with a session cookie.
"""

from __future__ import annotations

from django.http import HttpRequest, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from .. import proxy, routing
from ..models import HealthStatus, Provider, UpstreamAccount
from ..providers.anthropic import anthropic_dialect


@csrf_exempt
async def messages(request: HttpRequest) -> JsonResponse:
    """``POST /api/v1/messages``: streaming SSE and non-streaming JSON."""
    return await proxy.handle(request, anthropic_dialect, "messages")


@csrf_exempt
async def count_tokens(request: HttpRequest) -> JsonResponse:
    """``POST /api/v1/messages/count_tokens``: token counting, never streamed."""
    return await proxy.handle(request, anthropic_dialect, "count_tokens")


def health(request: HttpRequest) -> JsonResponse:
    """``GET /api/v1/messages/health``: public, cheap, no credentials required."""
    counts = {
        provider: UpstreamAccount.objects.filter(provider=provider, is_active=True).count()
        for provider in Provider.values
    }
    verified = UpstreamAccount.objects.filter(
        is_active=True, health_status=HealthStatus.HEALTHY
    ).count()
    return JsonResponse(
        {
            "ok": True,
            "service": "open-gateway",
            "configured": sum(counts.values()) > 0,
            # Total, not just the Anthropic pool: a caller reading one number should not
            # be told about half the accounts.
            "accounts": sum(counts.values()),
            "accounts_by_provider": counts,
            "healthy_accounts": verified,
            "strategy": routing.active_strategy(),
            "time": timezone.now().isoformat(),
        }
    )