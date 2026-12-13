"""``/admin/api/accounts``, ``/admin/api/client-keys`` and ``/admin/api/routing``."""

from __future__ import annotations

import logging
from datetime import datetime

from django.http import HttpRequest, JsonResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from .. import accounts, health, pool, probe, routing
from ..models import GatewayApiKey, KeyPurpose, Provider, RoutingStrategy, UpstreamAccount
from .utils import (
    ApiError,
    account_payload,
    api_login_required,
    as_bool,
    as_int,
    client_key_payload,
    parse_body,
)

logger = logging.getLogger(__name__)


def _error(message: str, status: int = 400) -> JsonResponse:
    return JsonResponse({"error": message}, status=status)


def _expires_at(value) -> datetime | None:
    if not value:
        return None
    parsed = parse_datetime(str(value))
    if parsed is None:
        try:
            parsed = datetime.fromisoformat(str(value))
        except ValueError as exc:
            raise ApiError("expires_at harus tanggal ISO 8601.") from exc
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
    return parsed


@csrf_exempt
@api_login_required
@require_http_methods(["GET", "POST"])
def accounts_collection(request: HttpRequest) -> JsonResponse:
    if request.method == "GET":
        provider = request.GET.get("provider")
        qs = UpstreamAccount.objects.all()
        if provider:
            if provider not in Provider.values:
                return _error(f"provider tidak dikenal: {provider}")
            qs = qs.filter(provider=provider)
        active = request.GET.get("is_active")
        if active is not None:
            qs = qs.filter(is_active=as_bool(active, True))
        return JsonResponse({"results": [account_payload(row) for row in qs]})

    try:
        body = parse_body(request)
        account = accounts.create_account(
            name=body.get("name", ""),
            raw_token=body.get("raw_token", ""),
            provider=body.get("provider") or None,
            auth_type=body.get("auth_type") or None,
            priority=as_int(body.get("priority"), "priority"),
            weight=as_int(body.get("weight"), "weight") or 1,
            is_active=as_bool(body.get("is_active"), True),
            notes=body.get("notes", ""),
            base_url=body.get("base_url", ""),
            refresh_token=body.get("refresh_token", ""),
        )
    except (ApiError, accounts.AccountError) as exc:
        return _error(str(exc))

    payload = account_payload(account)
    if as_bool(body.get("test_on_save"), False):
        fresh = pool.get_account(str(account.id), force=True)
        if fresh is not None:
            payload = {**account_payload(account), "probe": [probe.probe_single(fresh).as_dict()]}
    return JsonResponse(payload, status=201)


@csrf_exempt
@api_login_required
@require_http_methods(["GET", "PATCH", "POST", "DELETE"])
def account_detail(request: HttpRequest, account_id: str) -> JsonResponse:
    try:
        account = UpstreamAccount.objects.get(pk=account_id)
    except (UpstreamAccount.DoesNotExist, ValueError):
        return _error("Akun tidak ditemukan.", status=404)

    if request.method == "GET":
        return JsonResponse(account_payload(account))

    if request.method == "DELETE":
        accounts.delete_account(account)
        return JsonResponse({"deleted": True, "id": account_id})

    try:
        body = parse_body(request)
        if request.method == "POST":
            # POST accepted as an alias for PATCH so HTML-less clients stay simple.
            body = body or {}
        updated = accounts.update_account(
            account,
            name=body.get("name"),
            priority=as_int(body.get("priority"), "priority"),
            weight=as_int(body.get("weight"), "weight"),
            is_active=body.get("is_active") if "is_active" in body else None,
            notes=body.get("notes"),
            base_url=body.get("base_url"),
            auth_type=body.get("auth_type"),
            raw_token=body.get("raw_token", ""),
            refresh_token=body.get("refresh_token", ""),
        )
    except (ApiError, accounts.AccountError) as exc:
        return _error(str(exc))
    return JsonResponse(account_payload(updated))


@csrf_exempt
@api_login_required
@require_http_methods(["POST"])
def account_probe(request: HttpRequest, account_id: str) -> JsonResponse:
    try:
        account = pool.get_account(account_id)
    except (UpstreamAccount.DoesNotExist, ValueError):
        return _error("Akun tidak ditemukan.", status=404)
    if account is None:
        return _error("Akun tidak aktif atau tokennya tidak bisa didekripsi.", status=404)
    return JsonResponse({"results": [probe.probe_single(account).as_dict()]})


@csrf_exempt
@api_login_required
@require_http_methods(["POST"])
def account_health(request: HttpRequest, account_id: str) -> JsonResponse:
    """Real health check for one account: one minimal request to its upstream."""
    account = pool.get_account(account_id, force=True)
    if account is None:
        return _error("Akun tidak aktif atau tokennya tidak bisa didekripsi.", status=404)
    return JsonResponse({"results": [health.check_single(account).as_dict()]})


@csrf_exempt
@api_login_required
@require_http_methods(["GET", "POST"])
def health_check_pool(request: HttpRequest) -> JsonResponse:
    """Check every account whose last verdict is stale (or all of them with ``all=true``)."""
    try:
        body = parse_body(request) if request.method == "POST" else {}
    except ApiError as exc:
        return _error(str(exc))
    provider = str(body.get("provider") or request.GET.get("provider") or "").strip()
    if provider and provider not in Provider.values:
        return _error(f"provider tidak dikenal: {provider}")
    stale_only = not as_bool(body.get("all") or request.GET.get("all"), False)
    return JsonResponse(health.check_pool(provider or None, stale_only=stale_only))


@csrf_exempt
@api_login_required
@require_http_methods(["POST"])
def account_clear_cooldown(request: HttpRequest, account_id: str) -> JsonResponse:
    try:
        account = UpstreamAccount.objects.get(pk=account_id)
    except (UpstreamAccount.DoesNotExist, ValueError):
        return _error("Akun tidak ditemukan.", status=404)
    accounts.clear_account_cooldown(account)
    return JsonResponse({"cleared": True, "id": account_id, "account": account_payload(account)})


@csrf_exempt
@api_login_required
@require_http_methods(["GET", "PATCH", "POST"])
def routing_config(request: HttpRequest) -> JsonResponse:
    if request.method == "GET":
        return JsonResponse(
            {
                "strategy": routing.active_strategy(),
                "strategies": [{"value": value, "label": label} for value, label in RoutingStrategy.choices],
                "effective": [
                    {
                        "index": row["index"],
                        "id": str(row["account"].id),
                        "provider": row["account"].provider,
                        "name": row["account"].name,
                        "cooling": row["cooling"],
                        "utilization": round(row["utilization"], 4),
                    }
                    for row in routing.describe(
                        routing.select_candidates(request.GET.get("provider") or Provider.ANTHROPIC)
                    )
                ],
            }
        )
    try:
        body = parse_body(request)
        strategy = routing.set_strategy(str(body.get("strategy", "")))
    except (ApiError, ValueError) as exc:
        return _error(str(exc))
    return JsonResponse({"strategy": strategy})


@csrf_exempt
@api_login_required
@require_http_methods(["GET", "POST"])
def client_keys_collection(request: HttpRequest) -> JsonResponse:
    if request.method == "GET":
        qs = GatewayApiKey.objects.all()
        active = request.GET.get("is_active")
        if active is not None:
            qs = qs.filter(is_active=as_bool(active, True))
        return JsonResponse({"results": [client_key_payload(row) for row in qs]})

    try:
        body = parse_body(request)
        key, raw_key = accounts.create_client_key(
            name=body.get("name", ""),
            owner_email=body.get("owner_email", ""),
            expires_at=_expires_at(body.get("expires_at")),
            purpose=body.get("purpose") or KeyPurpose.BOTH,
        )
    except (ApiError, accounts.AccountError) as exc:
        return _error(str(exc))
    payload = client_key_payload(key)
    # The only moment the raw key exists outside the client: show it once.
    payload["raw_key"] = raw_key
    return JsonResponse(payload, status=201)


@csrf_exempt
@api_login_required
@require_http_methods(["POST"])
def client_key_revoke(request: HttpRequest, key_id: str) -> JsonResponse:
    try:
        key = GatewayApiKey.objects.get(pk=key_id)
    except (GatewayApiKey.DoesNotExist, ValueError):
        return _error("Key tidak ditemukan.", status=404)
    accounts.revoke_client_key(key)
    return JsonResponse(client_key_payload(key))


@csrf_exempt
@api_login_required
@require_http_methods(["POST", "DELETE"])
def client_key_delete(request: HttpRequest, key_id: str) -> JsonResponse:
    """Erase a revoked key once it is old enough."""
    try:
        key = GatewayApiKey.objects.get(pk=key_id)
    except (GatewayApiKey.DoesNotExist, ValueError):
        return _error("Key tidak ditemukan.", status=404)
    if key.is_active:
        return _error("Key yang masih aktif dicabut dulu sebelum dihapus.", status=409)
    if not accounts.can_delete(key):
        moment = accounts.deletable_since(key)
        wait = f" ({moment.isoformat()})" if moment else ""
        return _error(f"Key ini baru bisa dihapus{wait}.", status=409)
    accounts.delete_client_key(key)
    return JsonResponse({"deleted": True, "id": key_id})


__all__ = [
    "account_clear_cooldown",
    "account_detail",
    "account_health",
    "account_probe",
    "accounts_collection",
    "client_key_delete",
    "client_key_revoke",
    "client_keys_collection",
    "health_check_pool",
    "routing_config",
]