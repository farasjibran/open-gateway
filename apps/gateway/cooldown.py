"""Per-account health cooldown.

When an account answers with a failover error (429, 401, 403, or a 400 billing/credit
rejection) it is parked for a while so the next request does not waste a round trip on
it. Cooldown is advisory: a cooling account is still a candidate, just ordered after
every healthy one.
"""

from __future__ import annotations

import logging
import random
from typing import Any, Mapping

from django.conf import settings

from . import cache, clock, ratelimit

logger = logging.getLogger(__name__)


def _clamp(seconds: float) -> float:
    minimum = float(settings.GATEWAY_COOLDOWN_MIN_SECONDS)
    maximum = float(settings.GATEWAY_COOLDOWN_MAX_SECONDS)
    return max(minimum, min(maximum, seconds))


def _retry_after_seconds(headers: Mapping[str, str], now: float) -> float | None:
    raw = None
    for key, value in headers.items():
        if str(key).lower() == "retry-after":
            raw = str(value)
            break
    if not raw:
        return None
    text = raw.strip()
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    absolute = clock.parse_epoch(text)
    if absolute is None:
        return None
    return max(0.0, absolute - now)


def resolve_duration(
    headers: Mapping[str, str] | None,
    snapshot: Mapping[str, Any] | None,
    now: float | None = None,
) -> float:
    """Cooldown duration in seconds: retry-after, then rejected window reset, then fallback."""
    now = clock.now() if now is None else now
    if headers:
        from_header = _retry_after_seconds(headers, now)
        if from_header:
            return _clamp(from_header)

    reset = ratelimit.rejected_reset(snapshot, now)
    if reset is not None:
        return _clamp(reset - now)

    low, high = settings.GATEWAY_COOLDOWN_FALLBACK_RANGE
    return _clamp(random.uniform(float(low), float(high)))


def mark(
    fingerprint: str,
    *,
    headers: Mapping[str, str] | None = None,
    snapshot: Mapping[str, Any] | None = None,
    now: float | None = None,
) -> float:
    """Park an account. Returns the epoch at which the cooldown expires."""
    now = clock.now() if now is None else now
    if not fingerprint:
        return now
    # A 429 often carries no retry-after; the snapshot already on record knows when the
    # rejected window rolls over, and that is a far better wait than a random fallback.
    duration = resolve_duration(headers, snapshot or ratelimit.load(fingerprint), now)
    until = now + duration
    cache.safe_set(
        cache.KEY_COOLDOWN.format(fingerprint=fingerprint), until, timeout=int(duration)
    )
    cache.safe_set(
        cache.KEY_SWITCHED_AT.format(fingerprint=fingerprint), now, timeout=cache.SWITCHED_AT_TTL
    )
    logger.info("account %s cooling down for %.0fs", fingerprint, duration)
    return until


def clear(fingerprint: str) -> None:
    """Drop the cooldown after a successful request. ``switched_at`` is history: keep it."""
    if not fingerprint:
        return
    cache.safe_delete(cache.KEY_COOLDOWN.format(fingerprint=fingerprint))


def until(fingerprint: str) -> float:
    """Epoch when the cooldown ends; ``0.0`` when the account is healthy."""
    if not fingerprint:
        return 0.0
    value = cache.safe_get(cache.KEY_COOLDOWN.format(fingerprint=fingerprint))
    if value is None:
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def is_cooling(fingerprint: str, now: float | None = None) -> bool:
    now = clock.now() if now is None else now
    return until(fingerprint) > now


def switched_at(fingerprint: str) -> float | None:
    if not fingerprint:
        return None
    value = cache.safe_get(cache.KEY_SWITCHED_AT.format(fingerprint=fingerprint))
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def remaining(fingerprint: str, now: float | None = None) -> float:
    """Seconds still left in the cooldown, floored at 0."""
    now = clock.now() if now is None else now
    return max(0.0, until(fingerprint) - now)