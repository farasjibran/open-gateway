"""Shared helpers for the JSON management API.

The API accepts a Django session (the console) or an ``X-Admin-Token`` header matching
``GATEWAY_ADMIN_API_TOKEN`` (automation). Token callers are CSRF-exempt by definition;
session callers authenticate through Django's normal session cookie.
"""

from __future__ import annotations

import hmac
import json
from functools import wraps
from typing import Any, Callable

from django.conf import settings
from django.http import HttpRequest, JsonResponse

from .. import clientversion, cooldown, ratelimit
from ..clock import now as clock_now
from ..models import GatewayApiKey, UpstreamAccount


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def _token_ok(request: HttpRequest) -> bool:
    expected = settings.GATEWAY_ADMIN_API_TOKEN
    if not expected:
        return False
    supplied = (request.headers.get("X-Admin-Token") or "").strip()
    if not supplied and settings.DEBUG:
        # ``?token=`` is a development convenience only: a URL ends up in access logs,
        # proxy logs and shell history, and this token can create accounts.
        supplied = (request.GET.get("token") or "").strip()
    return bool(supplied) and hmac.compare_digest(supplied, expected)


def api_login_required(view: Callable) -> Callable:
    @wraps(view)
    def wrapper(request: HttpRequest, *args, **kwargs):
        user = getattr(request, "user", None)
        if (user is not None and user.is_authenticated) or _token_ok(request):
            return view(request, *args, **kwargs)
        return JsonResponse({"error": "Authentication required."}, status=401)

    return wrapper


def parse_body(request: HttpRequest) -> dict[str, Any]:
    raw = request.body or b""
    if not raw:
        return {}
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ApiError("Body harus JSON yang valid.") from exc
    if not isinstance(parsed, dict):
        raise ApiError("Body harus berupa objek JSON.")
    return parsed


def as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def as_int(value: Any, field: str) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ApiError(f"{field} harus berupa angka.") from exc


def account_payload(account: UpstreamAccount) -> dict[str, Any]:
    """Account representation. Contains no token material beyond ``token_label``."""
    now = clock_now()
    snapshot = ratelimit.load(account.token_fingerprint)
    until = cooldown.until(account.token_fingerprint)
    switched = cooldown.switched_at(account.token_fingerprint)
    windows = {
        key: ratelimit.window_state(snapshot, key, now)
        for key in ratelimit.window_keys(account.provider, snapshot)
    }
    return {
        "id": str(account.id),
        "provider": account.provider,
        "name": account.name,
        "auth_type": account.auth_type,
        "token_fingerprint": account.token_fingerprint,
        "token_label": account.token_label,
        "priority": account.priority,
        "weight": account.weight,
        "is_active": account.is_active,
        "base_url": account.base_url,
        "notes": account.notes,
        "created_at": account.created_at.isoformat(),
        "updated_at": account.updated_at.isoformat(),
        "limit_status": ratelimit.derive_status(account.provider, snapshot, now),
        "windows": windows,
        "cooling": until > now,
        "cooldown_until": (
            cooldown.clock.to_datetime(until).isoformat() if until > now else None
        ),
        "switched_at": (
            cooldown.clock.to_datetime(switched).isoformat() if switched else None
        ),
        "health_status": account.health_status,
        "health_checked_at": (
            account.health_checked_at.isoformat() if account.health_checked_at else None
        ),
        "health_latency_ms": account.health_latency_ms,
        "health_detail": account.health_detail,
        # Which client generation talks to this account. The Codex catalog is gated by it.
        "cli_version": clientversion.version_for(
            account.token_fingerprint, account.provider, account.auth_type
        ),
    }


def client_key_payload(key: GatewayApiKey) -> dict[str, Any]:
    return {
        "id": str(key.id),
        "name": key.name,
        "owner_email": key.owner_email,
        "token_prefix": key.token_prefix,
        "purpose": key.purpose,
        "is_active": key.is_active,
        "expires_at": key.expires_at.isoformat() if key.expires_at else None,
        "revoked_at": key.revoked_at.isoformat() if key.revoked_at else None,
        "last_used_at": key.last_used_at.isoformat() if key.last_used_at else None,
        "created_at": key.created_at.isoformat(),
    }


def call_payload(call) -> dict[str, Any]:
    return {
        "id": str(call.id),
        "provider": call.provider,
        "client_key_id": str(call.client_key_id) if call.client_key_id else None,
        "client_label": call.client_label,
        "account_id": str(call.account_id) if call.account_id else None,
        "token_fingerprint": call.token_fingerprint,
        "token_label": call.token_label,
        "endpoint": call.endpoint,
        "model": call.model,
        "effort": call.effort,
        "stream": call.stream,
        "input_tokens": call.input_tokens,
        "output_tokens": call.output_tokens,
        "status_code": call.status_code,
        "duration_ms": call.duration_ms,
        "error": call.error,
        "created_at": call.created_at.isoformat(),
    }