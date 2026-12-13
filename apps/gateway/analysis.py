"""Call history aggregation and dashboard analysis.

Every figure here comes from the audit table or from live Redis state. Nothing is
estimated: an account with no calls shows zero, and a quota window that has already
rolled over is reported as reset rather than carried forward.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from datetime import time as dtime
from typing import Any
from uuid import UUID

from django.db.models import Count, Max, Q, QuerySet, Sum
from django.db.models.functions import TruncDate, TruncHour
from django.utils import timezone

from . import clientversion, clock, cooldown, ratelimit, snapshots
from .models import ProxyCall, TokenSnapshot, UpstreamAccount

PERIOD_CHOICES = (1, 7, 14, 30, 90)
DEFAULT_PERIOD_DAYS = 30
MAX_HOURLY_DAYS = 7
TIMELINE_CAP = 500
PAGE_SIZE = 25
TOP_CLIENTS = 15


@dataclass(frozen=True, slots=True)
class Period:
    days: int
    date_end: date
    start: datetime
    end: datetime

    @property
    def label(self) -> str:
        return f"{self.start:%d %b %Y} - {(self.end - timedelta(seconds=1)):%d %b %Y}"


def resolve_period(days: int | str | None = None, date_end: date | str | None = None) -> Period:
    """Inclusive day range: ``date_end - (days - 1)`` up to the end of ``date_end``."""
    try:
        days_int = int(days) if days not in (None, "") else DEFAULT_PERIOD_DAYS
    except (TypeError, ValueError):
        days_int = DEFAULT_PERIOD_DAYS
    if days_int not in PERIOD_CHOICES:
        days_int = DEFAULT_PERIOD_DAYS

    if isinstance(date_end, str) and date_end:
        try:
            end_date = datetime.strptime(date_end, "%Y-%m-%d").date()
        except ValueError:
            end_date = timezone.localdate()
    elif isinstance(date_end, date):
        end_date = date_end
    else:
        end_date = timezone.localdate()

    start_date = end_date - timedelta(days=days_int - 1)
    tz = timezone.get_current_timezone()
    start = timezone.make_aware(datetime.combine(start_date, dtime.min), tz)
    end = timezone.make_aware(datetime.combine(end_date + timedelta(days=1), dtime.min), tz)
    return Period(days=days_int, date_end=end_date, start=start, end=end)


def parse_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def call_queryset(
    period: Period,
    *,
    provider: str | None = None,
    client: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    token: str | None = None,
    status: str | None = None,
    query: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
) -> QuerySet[ProxyCall]:
    """Shared filter set for the history table and the analysis aggregates."""
    qs = ProxyCall.objects.filter(
        created_at__gte=start or period.start, created_at__lt=end or period.end
    )
    if provider:
        qs = qs.filter(provider=provider)
    if client:
        matches = Q(client_label__icontains=client)
        try:
            matches |= Q(client_key_id=UUID(client))
        except (ValueError, AttributeError, TypeError):
            pass
        qs = qs.filter(matches)
    if model:
        qs = qs.filter(model__icontains=model)
    if effort:
        if effort == "default":
            qs = qs.filter(effort="")
        else:
            qs = qs.filter(effort=effort)
    if token:
        qs = qs.filter(token_fingerprint=token)
    if status == "ok":
        qs = qs.filter(status_code__gte=200, status_code__lt=300)
    elif status == "error":
        qs = qs.exclude(status_code__gte=200, status_code__lt=300)
    if query:
        qs = qs.filter(Q(error__icontains=query) | Q(model__icontains=query))
    return qs


def _filter_value(value: Any) -> str:
    return str(value).strip() if value not in (None, "") else ""


def filters_from_params(params: Any, *, provider: str | None = None) -> dict[str, Any]:
    """Read the shared filter set from a Django ``QueryDict`` or a plain dict."""
    getter = params.get if hasattr(params, "get") else lambda key, default=None: default
    return {
        "provider": provider or _filter_value(getter("provider")) or None,
        "client": _filter_value(getter("client")) or None,
        "model": _filter_value(getter("model")) or None,
        "effort": _filter_value(getter("effort")) or None,
        "token": _filter_value(getter("token")) or None,
        "status": _filter_value(getter("status")) or None,
        "query": _filter_value(getter("q")) or None,
    }


def totals(qs: QuerySet[ProxyCall]) -> dict[str, Any]:
    aggregate = qs.aggregate(
        calls=Count("id"),
        clients=Count("client_label", distinct=True),
        input_tokens=Sum("input_tokens"),
        output_tokens=Sum("output_tokens"),
        errors=Count("id", filter=~Q(status_code__gte=200, status_code__lt=300)),
    )
    return {
        "calls": aggregate["calls"] or 0,
        "clients": aggregate["clients"] or 0,
        "input_tokens": aggregate["input_tokens"] or 0,
        "output_tokens": aggregate["output_tokens"] or 0,
        "errors": aggregate["errors"] or 0,
    }


def per_model(qs: QuerySet[ProxyCall], limit: int = 50) -> list[dict[str, Any]]:
    rows = (
        qs.values("model")
        .annotate(
            calls=Count("id"),
            input_tokens=Sum("input_tokens"),
            output_tokens=Sum("output_tokens"),
        )
        .order_by("-calls")[:limit]
    )
    return [
        {
            "model": row["model"] or "(tidak disebutkan)",
            "calls": row["calls"],
            "input_tokens": row["input_tokens"] or 0,
            "output_tokens": row["output_tokens"] or 0,
        }
        for row in rows
    ]


def per_effort(qs: QuerySet[ProxyCall]) -> list[dict[str, Any]]:
    rows = (
        qs.values("effort")
        .annotate(
            calls=Count("id"),
            input_tokens=Sum("input_tokens"),
            output_tokens=Sum("output_tokens"),
        )
        .order_by("-calls")
    )
    return [
        {
            "effort": row["effort"] or "default",
            "calls": row["calls"],
            "input_tokens": row["input_tokens"] or 0,
            "output_tokens": row["output_tokens"] or 0,
        }
        for row in rows
    ]


def per_client(qs: QuerySet[ProxyCall], limit: int = TOP_CLIENTS) -> list[dict[str, Any]]:
    rows = (
        qs.values("client_label")
        .annotate(
            calls=Count("id"),
            input_tokens=Sum("input_tokens"),
            output_tokens=Sum("output_tokens"),
        )
        .order_by("-calls")[:limit]
    )
    return [
        {
            "client": row["client_label"] or "(tanpa label)",
            "calls": row["calls"],
            "input_tokens": row["input_tokens"] or 0,
            "output_tokens": row["output_tokens"] or 0,
        }
        for row in rows
    ]


def per_call_load(qs: QuerySet[ProxyCall]) -> dict[str, dict[str, Any]]:
    rows = (
        qs.values("token_fingerprint")
        .annotate(
            calls=Count("id"),
            input_tokens=Sum("input_tokens"),
            output_tokens=Sum("output_tokens"),
            errors=Count("id", filter=~Q(status_code__gte=200, status_code__lt=300)),
            last_used=Max("created_at"),
        )
    )
    return {row["token_fingerprint"]: row for row in rows if row["token_fingerprint"]}


def _snapshot_from_row(
    row: TokenSnapshot, provider: str, auth_type: str = ""
) -> dict[str, Any]:
    """Rebuild a snapshot-shaped dict from a stored row (display fallback only)."""
    provider_snapshot: dict[str, Any] = {"captured_at": clock.to_epoch(row.captured_at)}
    for window_key, prefix in ratelimit.active_family(provider, None, auth_type):
        usage = getattr(row, f"{prefix}_usage_pct", None)
        if usage is None and not getattr(row, f"{prefix}_status", ""):
            continue
        provider_snapshot[window_key] = {
            "utilization": (usage or 0) / 100.0,
            "reset": clock.to_epoch(getattr(row, f"{prefix}_reset", None)),
            "status": getattr(row, f"{prefix}_status", "") or "",
            "window_minutes": getattr(row, f"{prefix}_window_minutes", None) or 0,
        }
    return provider_snapshot


def account_rows(
    period: Period, *, provider: str | None = None, **filters: Any
) -> list[dict[str, Any]]:
    """Per-account panel: period load plus live quota/cooldown state.

    Includes active accounts with zero calls so an idle backup account is still visible,
    and falls back to the newest stored snapshot when Redis has nothing (flagged stale).
    """
    qs = call_queryset(period, provider=provider, **filters)
    load = per_call_load(qs)
    now = clock.now()

    accounts = UpstreamAccount.objects.filter(is_active=True)
    if provider:
        accounts = accounts.filter(provider=provider)
    accounts = list(accounts.order_by("provider", "priority", "created_at"))

    fallback = snapshots.latest_rows([account.token_fingerprint for account in accounts])
    rows: list[dict[str, Any]] = []

    for account in accounts:
        fingerprint = account.token_fingerprint
        metrics = load.get(fingerprint, {})
        live = ratelimit.load(fingerprint)
        stale = False
        if live is None:
            stored = fallback.get(fingerprint)
            if stored is not None:
                live = _snapshot_from_row(stored, account.provider, account.auth_type)
                stale = True

        until = cooldown.until(fingerprint)
        switched = cooldown.switched_at(fingerprint)
        calls = metrics.get("calls") or 0
        errors = metrics.get("errors") or 0
        windows = [
            state
            for state in (
                ratelimit.window_state(live, key, now)
                for key in ratelimit.window_keys(account.provider, live)
            )
            if state is not None
        ]

        rows.append(
            {
                "account": account,
                "id": str(account.id),
                "provider": account.provider,
                "name": account.name,
                "token_label": account.token_label,
                "token_fingerprint": fingerprint,
                # What the ChatGPT token says about the account it belongs to. Two
                # subscriptions in one pool look identical without it.
                "chatgpt_email": account.chatgpt_email,
                "chatgpt_plan_type": account.chatgpt_plan_type,
                "chatgpt_account_id": account.chatgpt_account_id,
                "token_expires_at": account.token_expires_at,
                "has_refresh_token": bool(account.encrypted_refresh_token),
                "priority": account.priority,
                "weight": account.weight,
                "notes": account.notes,
                "calls": calls,
                "input_tokens": metrics.get("input_tokens") or 0,
                "output_tokens": metrics.get("output_tokens") or 0,
                "errors": errors,
                "error_rate": round(errors * 100.0 / calls, 1) if calls else 0.0,
                "last_used": metrics.get("last_used"),
                "cooling": until > now,
                "cooldown_until": clock.to_datetime(until) if until > now else None,
                "cooldown_remaining_s": int(max(0, until - now)),
                "switched_at": clock.to_datetime(switched),
                "windows": windows,
                "limit_status": ratelimit.derive_status(account.provider, live, now),
                "limit_stale": stale,
                "utilization": ratelimit.max_utilization(live, now),
                "health_status": account.health_status,
                "health_checked_at": account.health_checked_at,
                "health_latency_ms": account.health_latency_ms,
                "health_detail": account.health_detail,
                # Which client generation is actually talking to this account. The Codex
                # catalog is gated by it, so a stale version hides models.
                "cli_version": clientversion.version_for(
                    fingerprint, account.provider, account.auth_type
                ),
            }
        )
    return rows


def trend_daily(qs: QuerySet[ProxyCall]) -> list[dict[str, Any]]:
    rows = (
        qs.annotate(bucket=TruncDate("created_at"))
        .values("bucket")
        .annotate(calls=Count("id"), output_tokens=Sum("output_tokens"))
        .order_by("bucket")
    )
    return [
        {
            "date": row["bucket"].isoformat() if row["bucket"] else "",
            "calls": row["calls"],
            "output_tokens": row["output_tokens"] or 0,
        }
        for row in rows
        if row["bucket"]
    ]


def trend_hourly(period: Period, **filters: Any) -> dict[str, Any]:
    """Hourly buckets, capped at ``MAX_HOURLY_DAYS`` so the chart stays readable."""
    if period.days > MAX_HOURLY_DAYS:
        return {
            "notice": "too_wide",
            "message": f"Tren per jam hanya tersedia untuk rentang maksimal {MAX_HOURLY_DAYS} hari.",
            "points": [],
        }
    qs = call_queryset(period, **filters)
    rows = (
        qs.annotate(bucket=TruncHour("created_at"))
        .values("bucket")
        .annotate(calls=Count("id"), output_tokens=Sum("output_tokens"))
        .order_by("bucket")
    )
    return {
        "notice": "",
        "message": "",
        "points": [
            {
                "hour": row["bucket"].isoformat() if row["bucket"] else "",
                "calls": row["calls"],
                "output_tokens": row["output_tokens"] or 0,
            }
            for row in rows
            if row["bucket"]
        ],
    }


def token_timeline(qs: QuerySet[ProxyCall], limit: int = TIMELINE_CAP) -> dict[str, Any]:
    """Last ``limit`` calls in chronological order, one lane per account.

    Lanes are labelled with the account name: an operator reads "claude-pro-2" far faster
    than "sk-ant-oat02...bbbb", and the token label stays available in the table.
    """
    recent = list(
        qs.exclude(token_fingerprint="")
        .order_by("-created_at")
        .values("created_at", "token_fingerprint", "token_label", "status_code", "model")[:limit]
    )
    recent.reverse()

    names = dict(
        UpstreamAccount.objects.filter(
            token_fingerprint__in={row["token_fingerprint"] for row in recent}
        ).values_list("token_fingerprint", "name")
    )

    lanes: list[dict[str, Any]] = []
    lane_index: dict[str, int] = {}
    points: list[dict[str, Any]] = []
    for row in recent:
        fingerprint = row["token_fingerprint"]
        if fingerprint not in lane_index:
            lane_index[fingerprint] = len(lanes)
            lanes.append(
                {
                    "fingerprint": fingerprint,
                    "label": names.get(fingerprint) or row["token_label"] or fingerprint,
                    "hue": (len(lanes) * 137) % 360,
                }
            )
        points.append(
            {
                "at": row["created_at"].isoformat(),
                "lane": lane_index[fingerprint],
                "fingerprint": fingerprint,
                "ok": 200 <= (row["status_code"] or 0) < 300,
                "model": row["model"],
            }
        )
    return {"lanes": lanes, "points": points, "capped": len(recent) >= limit}


def limit_trend(period: Period, *, provider: str | None = None) -> dict[str, Any]:
    """Peak quota utilization per account, read from ``token_snapshot``."""
    qs = TokenSnapshot.objects.filter(
        captured_at__gte=period.start, captured_at__lt=period.end
    )
    if provider:
        qs = qs.filter(provider=provider)
    bucket = TruncHour("captured_at") if period.days <= MAX_HOURLY_DAYS else TruncDate("captured_at")
    rows = (
        qs.annotate(bucket=bucket)
        .values("bucket", "token_fingerprint", "token_email", "provider")
        .annotate(
            peak_5h=Max("limit_5h_usage_pct"),
            peak_weekly=Max("limit_weekly_usage_pct"),
        )
        .order_by("bucket")
    )
    series: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not row["bucket"]:
            continue
        key = row["token_fingerprint"]
        entry = series.setdefault(
            key,
            {
                "fingerprint": key,
                "label": row["token_email"] or key,
                "provider": row["provider"],
                "points": [],
            },
        )
        entry["points"].append(
            {
                "at": row["bucket"].isoformat(),
                "peak_5h": row["peak_5h"],
                "peak_weekly": row["peak_weekly"],
            }
        )
    return {"series": list(series.values()), "bucketed": "hour" if period.days <= MAX_HOURLY_DAYS else "day"}


def dashboard(period: Period, **filters: Any) -> dict[str, Any]:
    """Everything the analysis shell renders before the charts are lazy-loaded."""
    qs = call_queryset(period, **filters)
    return {
        "period": period,
        "totals": totals(qs),
        "accounts_active": UpstreamAccount.objects.filter(is_active=True).count(),
        "accounts": account_rows(period, **filters),
        "models": per_model(qs),
        "efforts": per_effort(qs),
        "clients": per_client(qs),
    }


def available_models(limit: int = 40) -> list[str]:
    rows = (
        ProxyCall.objects.exclude(model="")
        .values_list("model", flat=True)
        .order_by("model")
        .distinct()[:limit]
    )
    return list(rows)


def available_efforts() -> list[str]:
    rows = (
        ProxyCall.objects.values_list("effort", flat=True).order_by("effort").distinct()[:20]
    )
    return [value for value in rows]


def available_tokens(limit: int = 100) -> list[dict[str, str]]:
    """Distinct fingerprints seen in the audit table, labelled for the filter dropdown."""
    seen: dict[str, str] = {}
    for fingerprint, label, name in (
        UpstreamAccount.objects.filter(is_active=True)
        .values_list("token_fingerprint", "token_label", "name")
        .order_by("name")
    ):
        seen[fingerprint] = f"{name} ({label})"
    for fingerprint, label in (
        ProxyCall.objects.exclude(token_fingerprint="")
        .values_list("token_fingerprint", "token_label")
        .order_by("-created_at")[:limit]
    ):
        seen.setdefault(fingerprint, label or fingerprint)
    return [{"fingerprint": fingerprint, "label": label} for fingerprint, label in seen.items()]


def paginate(qs: QuerySet[ProxyCall], page: int | None = None) -> dict[str, Any]:
    """One page of call history, newest first."""
    page = max(1, parse_int(page) or 1)
    total = qs.count()
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, pages)
    offset = (page - 1) * PAGE_SIZE
    rows = list(qs.order_by("-created_at")[offset : offset + PAGE_SIZE])
    return {
        "rows": rows,
        "page": page,
        "pages": pages,
        "total": total,
        "page_size": PAGE_SIZE,
        "has_previous": page > 1,
        "has_next": page < pages,
        "start_index": offset + 1 if total else 0,
        "end_index": min(offset + PAGE_SIZE, total),
        "page_range": list(range(max(1, page - 2), min(pages, page + 2) + 1)),
    }