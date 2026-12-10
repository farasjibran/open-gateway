"""Token snapshot materialisation and retention.

Each batch writes one row per active account with the same ``captured_at``: cumulative
call/token load from the audit table, plus the live Redis state (cooldown, switched_at,
quota windows).

Deliberately no DB fallback for the quota fields: falling back to an older row would
draw a flat line in the trend chart and imply the account is idle when the truth is
that Redis is unavailable.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any, Mapping

from django.conf import settings
from django.db.models import Count, Max, OuterRef, Q, Subquery, Sum
from django.utils import timezone

from . import cache, clock, cooldown, ratelimit
from .models import Provider, ProxyCall, TokenSnapshot, UpstreamAccount

logger = logging.getLogger(__name__)

#: At most one stored capture per account per this many seconds, matching the periodic batch
#: cadence. A busy pool must not turn every relayed request into an insert, and the first
#: capture after a restart writes immediately because the throttle key lives in the same
#: cache the restart just emptied.
CAPTURE_INTERVAL_SECONDS = 300


def _load_by_fingerprint(provider: str) -> dict[str, dict[str, Any]]:
    rows = (
        ProxyCall.objects.filter(provider=provider)
        .values("token_fingerprint")
        .annotate(
            calls=Count("id"),
            input_tokens=Sum("input_tokens"),
            output_tokens=Sum("output_tokens"),
            errors=Count("id", filter=~Q(status_code__gte=200, status_code__lt=300)),
            last_used=Max("created_at"),
        )
    )
    return {row["token_fingerprint"]: row for row in rows if row["token_fingerprint"]}


def _quota_fields(provider: str, snapshot: Mapping[str, Any] | None) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for window_key, prefix in ratelimit.active_family(provider, dict(snapshot or {})):
        window = (snapshot or {}).get(window_key)
        if not isinstance(window, dict):
            fields[f"{prefix}_usage_pct"] = None
            fields[f"{prefix}_reset"] = None
            fields[f"{prefix}_status"] = ""
            fields[f"{prefix}_window_minutes"] = None
            continue
        utilization = window.get("utilization")
        fields[f"{prefix}_usage_pct"] = (
            round(float(utilization) * 100, 2) if utilization is not None else None
        )
        fields[f"{prefix}_reset"] = clock.to_datetime(window.get("reset"))
        fields[f"{prefix}_status"] = str(window.get("status", ""))[:32]
        fields[f"{prefix}_window_minutes"] = int(window.get("window_minutes") or 0) or None
    return fields


def build_row(
    account: Any,
    *,
    metrics: Mapping[str, Any] | None = None,
    snapshot: dict[str, Any] | None = None,
    now: float | None = None,
    captured_at=None,
) -> TokenSnapshot:
    """One history row for one account.

    Shared by the periodic batch and by ``remember_capture``, and accepts either an
    ``UpstreamAccount`` or a pool member: everything it stores is denormalised.
    """
    metrics = metrics or {}
    snapshot = ratelimit.load(account.token_fingerprint) if snapshot is None else snapshot
    now = clock.now() if now is None else now
    until = cooldown.until(account.token_fingerprint)
    switched = cooldown.switched_at(account.token_fingerprint)
    return TokenSnapshot(
        captured_at=captured_at or timezone.now(),
        token_fingerprint=account.token_fingerprint,
        provider=account.provider,
        token_label=account.token_label,
        token_email=account.name,
        calls=metrics.get("calls") or 0,
        input_tokens=metrics.get("input_tokens") or 0,
        output_tokens=metrics.get("output_tokens") or 0,
        errors=metrics.get("errors") or 0,
        last_used=metrics.get("last_used"),
        is_cooling=until > now,
        cooldown_until=clock.to_datetime(until) if until > now else None,
        switched_at=clock.to_datetime(switched),
        **_quota_fields(account.provider, snapshot),
    )


def remember_capture(account: Any, snapshot: dict[str, Any] | None, *, now=None) -> bool:
    """Store a quota window that was just measured.

    The live snapshot lives in the cache. Without Redis that cache is per process, and a
    reload throws it away, which is how an account card ends up back at "no unified
    rate-limit data" minutes after a successful probe. Persisting the capture keeps the
    newest numbers on the card, flagged ``stale``, until something measures them again.

    Best effort: a failed write never changes a relay outcome.
    """
    if not snapshot:
        return False
    key = cache.KEY_QUOTA_CAPTURE.format(fingerprint=account.token_fingerprint)
    if not cache.safe_add(key, 1, CAPTURE_INTERVAL_SECONDS):
        return False
    try:
        build_row(account, snapshot=snapshot, now=now).save(force_insert=True)
    except Exception:  # pragma: no cover - bookkeeping throughput only
        logger.warning("quota capture write failed", exc_info=True)
        return False
    return True


def build_rows(*, now: float | None = None, captured_at=None) -> list[TokenSnapshot]:
    """Rows for every active account of every provider, sharing one ``captured_at``."""
    now = clock.now() if now is None else now
    captured_at = captured_at or timezone.now()
    rows: list[TokenSnapshot] = []

    for provider in Provider.values:
        load = _load_by_fingerprint(provider)
        accounts = UpstreamAccount.objects.filter(provider=provider, is_active=True).order_by(
            "priority", "created_at"
        )
        for account in accounts:
            rows.append(
                build_row(
                    account,
                    metrics=load.get(account.token_fingerprint),
                    now=now,
                    captured_at=captured_at,
                )
            )
    return rows


def take_snapshot(*, now: float | None = None) -> int:
    rows = build_rows(now=now)
    if not rows:
        return 0
    TokenSnapshot.objects.bulk_create(rows)
    return len(rows)


def purge(*, retention_days: int | None = None, now=None) -> int:
    """Delete snapshots older than the retention window. ``ProxyCall`` is never purged."""
    retention_days = (
        settings.GATEWAY_SNAPSHOT_RETENTION_DAYS if retention_days is None else retention_days
    )
    cutoff = (now or timezone.now()) - timedelta(days=retention_days)
    deleted, _ = TokenSnapshot.objects.filter(captured_at__lt=cutoff).delete()
    return deleted


def latest_rows(fingerprints: list[str]) -> dict[str, TokenSnapshot]:
    """Most recent stored snapshot per fingerprint (display fallback when Redis is empty)."""
    if not fingerprints:
        return {}
    newest = (
        TokenSnapshot.objects.filter(token_fingerprint=OuterRef("token_fingerprint"))
        .order_by("-captured_at")
        .values("id")[:1]
    )
    rows = TokenSnapshot.objects.filter(token_fingerprint__in=fingerprints).filter(
        id=Subquery(newest)
    )
    return {row.token_fingerprint: row for row in rows}