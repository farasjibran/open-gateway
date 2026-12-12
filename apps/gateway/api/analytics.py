"""``/admin/api/calls`` and ``/admin/api/analysis``."""

from __future__ import annotations

import logging

from django.http import HttpRequest, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from .. import analysis, probe
from ..models import Provider, ProxyCall
from .utils import api_login_required, call_payload

logger = logging.getLogger(__name__)


def _error(message: str, status: int = 400) -> JsonResponse:
    return JsonResponse({"error": message}, status=status)


def _period_and_filters(request: HttpRequest):
    period = analysis.resolve_period(request.GET.get("days"), request.GET.get("date_end"))
    filters = analysis.filters_from_params(request.GET)
    return period, filters


@require_http_methods(["GET"])
@api_login_required
def calls_collection(request: HttpRequest) -> JsonResponse:
    period = analysis.resolve_period(request.GET.get("days"), request.GET.get("date_end"))
    filters = analysis.filters_from_params(request.GET)
    qs = analysis.call_queryset(period, **filters)
    page = analysis.paginate(qs, request.GET.get("page"))
    return JsonResponse(
        {
            "results": [call_payload(row) for row in page["rows"]],
            "page": page["page"],
            "pages": page["pages"],
            "total": page["total"],
            "page_size": page["page_size"],
        }
    )


@require_http_methods(["GET"])
@api_login_required
def call_detail(request: HttpRequest, call_id: str) -> JsonResponse:
    try:
        call = ProxyCall.objects.get(pk=call_id)
    except (ProxyCall.DoesNotExist, ValueError):
        return _error("Call tidak ditemukan.", status=404)
    return JsonResponse(call_payload(call))


def _account_rows_payload(rows) -> list[dict]:
    payload = []
    for row in rows:
        payload.append(
            {
                "id": row["id"],
                "provider": row["provider"],
                "name": row["name"],
                "token_label": row["token_label"],
                "token_fingerprint": row["token_fingerprint"],
                "priority": row["priority"],
                "weight": row["weight"],
                "calls": row["calls"],
                "input_tokens": row["input_tokens"],
                "output_tokens": row["output_tokens"],
                "errors": row["errors"],
                "error_rate": row["error_rate"],
                "last_used": row["last_used"].isoformat() if row["last_used"] else None,
                "cooling": row["cooling"],
                "cooldown_until": (
                    row["cooldown_until"].isoformat() if row["cooldown_until"] else None
                ),
                "cooldown_remaining_s": row["cooldown_remaining_s"],
                "switched_at": row["switched_at"].isoformat() if row["switched_at"] else None,
                "limit_status": row["limit_status"],
                "limit_stale": row["limit_stale"],
                "utilization": round(row["utilization"], 4),
                "windows": [
                    {
                        "key": window["key"],
                        "label": window["label"],
                        "usage_pct": window["usage_pct"],
                        "remaining_pct": window["remaining_pct"],
                        "reset": window["reset"].isoformat() if window["reset"] else None,
                        "status": window["status"],
                        "stale": window["stale"],
                    }
                    for window in row["windows"]
                ],
            }
        )
    return payload


@require_http_methods(["GET"])
@api_login_required
def analysis_overview(request: HttpRequest) -> JsonResponse:
    period, filters = _period_and_filters(request)
    data = analysis.dashboard(period, **filters)
    return JsonResponse(
        {
            "period": {
                "days": period.days,
                "date_end": period.date_end.isoformat(),
                "start": period.start.isoformat(),
                "end": period.end.isoformat(),
                "label": period.label,
            },
            "totals": data["totals"],
            "accounts_active": data["accounts_active"],
            "per_account": _account_rows_payload(data["accounts"]),
            "per_model": data["models"],
            "per_effort": data["efforts"],
            "per_client": data["clients"],
        }
    )


@require_http_methods(["GET"])
@api_login_required
def analysis_trend_daily(request: HttpRequest) -> JsonResponse:
    period, filters = _period_and_filters(request)
    qs = analysis.call_queryset(period, **filters)
    return JsonResponse({"points": analysis.trend_daily(qs)})


@require_http_methods(["GET"])
@api_login_required
def analysis_trend_hourly(request: HttpRequest) -> JsonResponse:
    period, filters = _period_and_filters(request)
    return JsonResponse(analysis.trend_hourly(period, **filters))


@require_http_methods(["GET"])
@api_login_required
def analysis_token_timeline(request: HttpRequest) -> JsonResponse:
    period, filters = _period_and_filters(request)
    qs = analysis.call_queryset(period, **filters)
    return JsonResponse(analysis.token_timeline(qs))


@require_http_methods(["GET"])
@api_login_required
def analysis_limit_trend(request: HttpRequest) -> JsonResponse:
    period = analysis.resolve_period(request.GET.get("days"), request.GET.get("date_end"))
    provider = analysis.filters_from_params(request.GET)["provider"]
    return JsonResponse(analysis.limit_trend(period, provider=provider))


@csrf_exempt
@require_http_methods(["POST"])
@api_login_required
def analysis_probe_limits(request: HttpRequest) -> JsonResponse:
    """Force-refresh every account's quota window, then materialise a snapshot.

    ``csrf_exempt`` like the other write endpoints, so the token caller reaches it. The
    session caller still has to pass the CSRF check, which ``api_login_required`` does per
    caller.
    """
    from .. import snapshots

    summary = probe.probe_pool(only_missing=False)
    created = snapshots.take_snapshot()
    summary["snapshot_rows"] = created
    return JsonResponse(summary)


__all__ = [
    "Provider",
    "analysis_limit_trend",
    "analysis_overview",
    "analysis_probe_limits",
    "analysis_token_timeline",
    "analysis_trend_daily",
    "analysis_trend_hourly",
    "call_detail",
    "calls_collection",
]