"""Unified upstream rate-limit tracking.

Anthropic subscription tokens (``sk-ant-oat...``) return ``anthropic-ratelimit-unified-*``
headers on every response, for the 5-hour window and the 7-day window. OpenAI returns
``x-ratelimit-*`` for the token and request budgets. Both are normalised into one
snapshot shape and stored in Redis for 8 days so a reset time stays visible after the
window closed:

    {"captured_at": 1733580000.0,
     "5h":     {"utilization": 0.42, "reset": 1733598000.0, "status": "allowed"},
     "weekly": {"utilization": 0.18, "reset": 1734100000.0, "status": "allowed"}}

A response without any of those headers must NOT overwrite the previous snapshot:
plain API keys simply have no unified window data.
"""

from __future__ import annotations

import logging
from typing import Any, Mapping

from . import cache, clock
from .models import AuthType, Provider

logger = logging.getLogger(__name__)

WINDOW_A = "5h"
WINDOW_B = "weekly"
WINDOW_PRIMARY = "primary"
WINDOW_SECONDARY = "secondary"

#: provider -> ordered quota families. An account speaks one dialect only: platform API keys
#: send ``x-ratelimit-*`` for per-minute budgets, ChatGPT subscription tokens send
#: ``x-codex-*`` for the subscription windows (a free plan reports a 30 day window). Each
#: family maps its two windows onto the two stored snapshot columns.
WINDOW_FAMILIES: dict[str, tuple[tuple[tuple[str, str], ...], ...]] = {
    Provider.ANTHROPIC: (((WINDOW_A, "limit_5h"), (WINDOW_B, "limit_weekly")),),
    Provider.OPENAI: (
        (("tokens", "limit_5h"), ("requests", "limit_weekly")),
        ((WINDOW_PRIMARY, "limit_5h"), (WINDOW_SECONDARY, "limit_weekly")),
    ),
}

WINDOW_LABELS: dict[str, str] = {
    WINDOW_A: "5h",
    WINDOW_B: "7d",
    "tokens": "tokens/min",
    "requests": "req/min",
    WINDOW_PRIMARY: "subscription",
    WINDOW_SECONDARY: "burst",
}


def families(provider: str) -> tuple[tuple[tuple[str, str], ...], ...]:
    return WINDOW_FAMILIES.get(provider, ())


def active_family(
    provider: str, snapshot: Mapping[str, Any] | None = None, auth_type: str = ""
) -> tuple[tuple[str, str], ...]:
    """The family describing this account: whatever the snapshot holds, else the auth type."""
    available = families(provider)
    if not available:
        return ()
    for family in available:
        if any(
            isinstance((snapshot or {}).get(window_key), dict) for window_key, _ in family
        ):
            return family
    if snapshot is None and auth_type == AuthType.CHATGPT_OAUTH and len(available) > 1:
        # No live data, but a subscription token can only speak the subscription dialect.
        return available[1]
    return available[0]


def window_keys(provider: str, snapshot: Mapping[str, Any] | None = None) -> list[str]:
    """Windows worth showing: what the snapshot holds, active family first.

    A window the snapshot does not carry is not a window this account has: a free ChatGPT
    plan sends a length of 0 for its second window, and rendering an empty "burst" meter
    for it would invent quota. With no snapshot at all the family is returned as is, so an
    idle account still reports the windows it would have.
    """
    present = [
        key
        for key, value in (snapshot or {}).items()
        if key != "captured_at" and isinstance(value, dict)
    ]
    if not present:
        return [key for key, _ in active_family(provider, snapshot)]
    family = [key for key, _ in active_family(provider, snapshot) if key in present]
    return [*family, *(sorted(key for key in present if key not in family))]


def _headers_map(headers: Mapping[str, str]) -> dict[str, str]:
    return {str(key).lower(): str(value) for key, value in headers.items()}


def _utilization(raw: str | None) -> float | None:
    if raw is None:
        return None
    try:
        value = float(str(raw).strip())
    except ValueError:
        return None
    if value > 1.0:
        # Some deployments report percent instead of a 0..1 fraction.
        value = value / 100.0
    return max(0.0, min(1.0, value))


def _window(utilization: float | None, reset: float | None, status: str) -> dict[str, Any] | None:
    if utilization is None and reset is None and not status:
        return None
    return {
        "utilization": utilization if utilization is not None else 0.0,
        "reset": reset,
        "status": status,
    }


def parse_anthropic(headers: Mapping[str, str]) -> dict[str, Any] | None:
    """Parse ``anthropic-ratelimit-unified-*``. Returns None when no header is present."""
    hdrs = _headers_map(headers)
    snapshot: dict[str, Any] = {"captured_at": clock.now()}
    found = False
    for window_key, header_suffix in ((WINDOW_A, "5h"), (WINDOW_B, "7d")):
        prefix = f"anthropic-ratelimit-unified-{header_suffix}"
        utilization = _utilization(hdrs.get(f"{prefix}-utilization"))
        reset = clock.parse_epoch(hdrs.get(f"{prefix}-reset"))
        status = hdrs.get(f"{prefix}-status", "").strip()
        window = _window(utilization, reset, status)
        if window is None:
            continue
        found = True
        snapshot[window_key] = window
    # Extra usage: what a subscription token spends once the plan windows are full, and what
    # a third-party client is told to top up. It is a plan fact, not a window, so it is stored
    # as flat strings: every window reader treats a dict value as a meter and would render a
    # meter for it (``window_keys``, ``max_utilization``, ``is_stale``).
    overage_status = hdrs.get("anthropic-ratelimit-unified-overage-status", "").strip()
    overage_reason = hdrs.get(
        "anthropic-ratelimit-unified-overage-disabled-reason", ""
    ).strip()
    if overage_status or overage_reason:
        found = True
        snapshot["overage_status"] = overage_status
        snapshot["overage_reason"] = overage_reason
    return snapshot if found else None


def overage_label(snapshot: Mapping[str, Any] | None) -> str:
    """``rejected (org_level_disabled)`` when upstream said extra usage is off, else ``""``.

    Worth surfacing: with extra usage disabled, a subscription token can serve only what its
    plan covers, and a third-party client asking for a bigger model gets a refusal that looks
    like a rate limit until this line is on screen.
    """
    status = str((snapshot or {}).get("overage_status") or "").strip()
    reason = str((snapshot or {}).get("overage_reason") or "").strip()
    if not status and not reason:
        return ""
    return f"{status} ({reason})" if reason else status


def parse_openai(headers: Mapping[str, str]) -> dict[str, Any] | None:
    """Parse ``x-ratelimit-{limit,remaining,reset}-{requests,tokens}``."""
    hdrs = _headers_map(headers)
    snapshot: dict[str, Any] = {"captured_at": clock.now()}
    found = False
    for window_key in ("tokens", "requests"):
        try:
            limit = float(hdrs.get(f"x-ratelimit-limit-{window_key}", ""))
            remaining = float(hdrs.get(f"x-ratelimit-remaining-{window_key}", ""))
        except ValueError:
            continue
        if limit <= 0:
            continue
        utilization = _utilization(str(max(0.0, (limit - remaining) / limit)))
        reset_seconds = clock.parse_duration_seconds(hdrs.get(f"x-ratelimit-reset-{window_key}"))
        reset = clock.now() + reset_seconds if reset_seconds else None
        status = "rejected" if remaining <= 0 else ""
        found = True
        snapshot[window_key] = _window(utilization, reset, status)
    return snapshot if found else None


def _int(value: str | None) -> int:
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return 0


def parse_codex(headers: Mapping[str, str]) -> dict[str, Any] | None:
    """Parse ``x-codex-*``, the ChatGPT subscription quota headers.

    A free plan reports a single window: ``primary`` with
    ``x-codex-primary-window-minutes: 43200`` (30 days) and the reset epoch in
    ``x-codex-primary-reset-at``. A paid plan adds ``secondary``, and a plan without one
    sends a window length of 0, which is why that window is skipped.
    """
    hdrs = _headers_map(headers)
    snapshot: dict[str, Any] = {"captured_at": clock.now()}
    found = False
    for window_key, prefix in (
        (WINDOW_PRIMARY, "primary"),
        (WINDOW_SECONDARY, "secondary"),
    ):
        minutes = _int(hdrs.get(f"x-codex-{prefix}-window-minutes"))
        utilization = _utilization(hdrs.get(f"x-codex-{prefix}-used-percent"))
        # A plan without this window sends a length of 0. Keep it only if upstream also
        # recorded usage against it, which is the one case where the length is a lie.
        if minutes <= 0 and not utilization:
            continue
        reset = clock.parse_epoch(hdrs.get(f"x-codex-{prefix}-reset-at"))
        if reset is None:
            seconds = clock.parse_duration_seconds(
                hdrs.get(f"x-codex-{prefix}-reset-after-seconds")
            )
            reset = clock.now() + seconds if seconds else None
        status = "rejected" if (utilization or 0.0) >= 1.0 else ""
        window = _window(utilization, reset, status)
        if window is None:
            continue
        window["window_minutes"] = minutes
        snapshot[window_key] = window
        found = True
    return snapshot if found else None


#: Header families that carry quota data. Anything starting with one of these is a quota
#: statement about the account, not a refusal of the request that was just sent.
QUOTA_HEADER_PREFIXES = ("anthropic-ratelimit-", "x-ratelimit-", "x-codex-")


def has_quota_evidence(headers: Mapping[str, str]) -> bool:
    """True when the response itself is a quota verdict, or names its own wait.

    A 429 with none of these headers says nothing about the account's windows. Anthropic
    answers exactly that way for a model the subscription plan does not include, and the
    account stays perfectly usable for the models it does include: parking it would take the
    whole pool offline and hand the client a retry-after that was never upstream's.
    """
    lowered = {str(key).lower() for key in headers}
    if "retry-after" in lowered:
        return True
    return any(key.startswith(QUOTA_HEADER_PREFIXES) for key in lowered)


def parse(provider: str, headers: Mapping[str, str]) -> dict[str, Any] | None:
    if provider == Provider.OPENAI:
        # A subscription token speaks x-codex-*, a platform key x-ratelimit-*.
        return parse_codex(headers) or parse_openai(headers)
    return parse_anthropic(headers)


def snapshot_key(fingerprint: str) -> str:
    return cache.KEY_RATELIMIT.format(fingerprint=fingerprint)


def record(provider: str, fingerprint: str, headers: Mapping[str, str]) -> dict[str, Any] | None:
    """Best-effort capture. Never raises, never overwrites with an empty snapshot."""
    if not fingerprint:
        return None
    snapshot = parse(provider, headers)
    if not snapshot:
        return None
    cache.safe_set(snapshot_key(fingerprint), snapshot, cache.RATELIMIT_TTL)
    return snapshot


def load(fingerprint: str) -> dict[str, Any] | None:
    if not fingerprint:
        return None
    snapshot = cache.safe_get(snapshot_key(fingerprint))
    return snapshot if isinstance(snapshot, dict) else None


def clear(fingerprint: str) -> None:
    """Drop the live snapshot of one fingerprint.

    Used when a credential is replaced: the quota of the old token says nothing about
    the new one, and a stale meter on the console reads as a wrong number.
    """
    if not fingerprint:
        return
    cache.safe_delete(snapshot_key(fingerprint))


def window_is_open(window: Mapping[str, Any] | None, now: float) -> bool:
    """A window whose reset time has passed has rolled over: it no longer binds."""
    if not window:
        return False
    reset = window.get("reset")
    if reset is None:
        return True
    return float(reset) > now


def effective_utilization(window: Mapping[str, Any] | None, now: float) -> float:
    """Utilization for routing purposes: 0.0 once the window has reset."""
    if not window or not window_is_open(window, now):
        return 0.0
    value = window.get("utilization")
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return 0.0


def max_utilization(snapshot: Mapping[str, Any] | None, now: float) -> float:
    """The most binding window of an account. Used by ``least_utilization``."""
    if not snapshot:
        return 0.0
    scores = [
        effective_utilization(value, now)
        for key, value in snapshot.items()
        if key != "captured_at" and isinstance(value, dict)
    ]
    return max(scores, default=0.0)


def is_stale(snapshot: Mapping[str, Any] | None, now: float) -> bool:
    """True when every window in the snapshot has already rolled over."""
    if not snapshot:
        return True
    windows = [value for key, value in snapshot.items() if key != "captured_at" and isinstance(value, dict)]
    if not windows:
        return True
    return not any(window_is_open(window, now) for window in windows)


def _duration_label(minutes: int) -> str:
    if minutes % 1440 == 0:
        return f"{minutes // 1440}d"
    if minutes % 60 == 0:
        return f"{minutes // 60}h"
    return f"{minutes}m"


def window_label(key: str, window: Mapping[str, Any] | None) -> str:
    """Label a window by its real length when upstream reported one.

    A free ChatGPT plan reports 43200 minutes, and calling that "5h" because it happens to
    be the first OpenAI column would be a lie. The static label stays as the fallback.
    """
    minutes = _int((window or {}).get("window_minutes"))
    if minutes > 0:
        return _duration_label(minutes)
    return WINDOW_LABELS.get(key, key)


def window_state(snapshot: Mapping[str, Any] | None, key: str, now: float) -> dict[str, Any] | None:
    """Presentation view of one window: percentage, remaining, reset, badge status."""
    if not snapshot:
        return None
    window = snapshot.get(key)
    if not isinstance(window, dict):
        return None
    open_now = window_is_open(window, now)
    utilization = effective_utilization(window, now)
    return {
        "key": key,
        "label": window_label(key, window),
        "window_minutes": _int(window.get("window_minutes")) or None,
        "usage_pct": round(utilization * 100, 1),
        "remaining_pct": round((1.0 - utilization) * 100, 1),
        "reset": clock.to_datetime(window.get("reset")),
        "reset_epoch": window.get("reset"),
        "status": window.get("status", ""),
        "open": open_now,
        "stale": not open_now,
    }


def derive_status(provider: str, snapshot: Mapping[str, Any] | None, now: float) -> str:
    """``limit`` / ``warning`` / ``ok`` / ``""`` (no unified data available)."""
    if not snapshot:
        return ""
    states = [
        window_state(snapshot, key, now) for key, _ in active_family(provider, snapshot)
    ]
    states = [state for state in states if state is not None]
    if not states:
        return ""
    for state in states:
        if not state["open"]:
            continue
        if state["status"] == "rejected" or state["usage_pct"] >= 100:
            return "limit"
    for state in states:
        if not state["open"]:
            continue
        if state["status"] == "allowed_warning" or state["usage_pct"] >= 90:
            return "warning"
    return "ok"


def rejected_reset(snapshot: Mapping[str, Any] | None, now: float) -> float | None:
    """Earliest reset among windows currently reporting ``rejected``."""
    if not snapshot:
        return None
    candidate: float | None = None
    for value in snapshot.values():
        if not isinstance(value, dict):
            continue
        if value.get("status") != "rejected":
            continue
        reset = value.get("reset")
        if reset is None:
            continue
        try:
            reset_float = float(reset)
        except (TypeError, ValueError):
            continue
        if reset_float <= now:
            continue
        candidate = reset_float if candidate is None else min(candidate, reset_float)
    return candidate