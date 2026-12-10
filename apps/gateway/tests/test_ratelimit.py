"""Unified rate-limit parsing, storage and derived status."""

from __future__ import annotations

from apps.gateway import ratelimit
from apps.gateway.models import Provider


def anthropic_headers(usage: str = "0.42", reset: str = "", status: str = "allowed") -> dict[str, str]:
    headers = {
        "anthropic-ratelimit-unified-5h-utilization": usage,
        "anthropic-ratelimit-unified-5h-status": status,
        "anthropic-ratelimit-unified-7d-utilization": "0.10",
        "anthropic-ratelimit-unified-7d-status": "allowed",
    }
    if reset:
        headers["anthropic-ratelimit-unified-5h-reset"] = reset
    return headers


def test_parse_anthropic_reads_both_windows():
    snapshot = ratelimit.parse_anthropic(anthropic_headers(reset="1733598000"))
    assert snapshot is not None
    assert snapshot["5h"]["utilization"] == 0.42
    assert snapshot["5h"]["reset"] == 1733598000.0
    assert snapshot["weekly"]["utilization"] == 0.1


def test_parse_anthropic_returns_none_without_headers():
    assert ratelimit.parse_anthropic({"content-type": "application/json"}) is None


def test_parse_anthropic_accepts_percentage_values():
    snapshot = ratelimit.parse_anthropic(anthropic_headers(usage="42"))
    assert snapshot["5h"]["utilization"] == 0.42


def test_parse_openai_derives_utilization_from_remaining():
    snapshot = ratelimit.parse_openai(
        {
            "x-ratelimit-limit-tokens": "1000",
            "x-ratelimit-remaining-tokens": "250",
            "x-ratelimit-reset-tokens": "6m0s",
            "x-ratelimit-limit-requests": "100",
            "x-ratelimit-remaining-requests": "100",
        }
    )
    assert snapshot["tokens"]["utilization"] == 0.75
    assert snapshot["requests"]["utilization"] == 0.0
    assert snapshot["tokens"]["reset"] is not None


def test_parse_openai_marks_rejected_when_exhausted():
    snapshot = ratelimit.parse_openai(
        {"x-ratelimit-limit-requests": "10", "x-ratelimit-remaining-requests": "0"}
    )
    assert snapshot["requests"]["status"] == "rejected"


def test_parse_openai_ignores_responses_without_limit_headers():
    assert ratelimit.parse_openai({"x-ratelimit-remaining-requests": "5"}) is None


def test_record_does_not_overwrite_with_an_empty_snapshot():
    ratelimit.record(Provider.ANTHROPIC, "fp1234567890123", anthropic_headers(usage="0.5"))
    ratelimit.record(Provider.ANTHROPIC, "fp1234567890123", {"content-type": "application/json"})
    snapshot = ratelimit.load("fp1234567890123")
    assert snapshot["5h"]["utilization"] == 0.5


def test_record_ignores_blank_fingerprint():
    assert ratelimit.record(Provider.ANTHROPIC, "", anthropic_headers()) is None


def test_window_rolls_over_after_reset():
    fingerprint = "fp_rollover_0001"
    ratelimit.record(
        Provider.ANTHROPIC, fingerprint, anthropic_headers(usage="0.9", reset="1000")
    )
    snapshot = ratelimit.load(fingerprint)
    # Reset in the past: the window no longer binds.
    assert ratelimit.effective_utilization(snapshot["5h"], now=2000.0) == 0.0
    assert ratelimit.window_is_open(snapshot["5h"], now=2000.0) is False
    assert ratelimit.effective_utilization(snapshot["5h"], now=900.0) == 0.9


def test_max_utilization_uses_the_most_binding_window():
    fingerprint = "fp_binding_00001"
    ratelimit.record(
        Provider.ANTHROPIC,
        fingerprint,
        {
            "anthropic-ratelimit-unified-5h-utilization": "0.30",
            "anthropic-ratelimit-unified-7d-utilization": "0.85",
        },
    )
    assert ratelimit.max_utilization(ratelimit.load(fingerprint), now=1.0) == 0.85


def test_derive_status_thresholds():
    limit = {"5h": {"utilization": 1.0, "reset": None, "status": "rejected"}}
    warning = {"5h": {"utilization": 0.95, "reset": None, "status": "allowed"}}
    warning_flag = {"5h": {"utilization": 0.10, "reset": None, "status": "allowed_warning"}}
    healthy = {"5h": {"utilization": 0.10, "reset": None, "status": "allowed"}}
    assert ratelimit.derive_status(Provider.ANTHROPIC, limit, 1.0) == "limit"
    assert ratelimit.derive_status(Provider.ANTHROPIC, warning, 1.0) == "warning"
    assert ratelimit.derive_status(Provider.ANTHROPIC, warning_flag, 1.0) == "warning"
    assert ratelimit.derive_status(Provider.ANTHROPIC, healthy, 1.0) == "ok"
    assert ratelimit.derive_status(Provider.ANTHROPIC, None, 1.0) == ""


def test_derive_status_ignores_rolled_over_windows():
    snapshot = {
        "5h": {"utilization": 1.0, "reset": 100, "status": "rejected"},
        "weekly": {"utilization": 0.2, "reset": None, "status": "allowed"},
    }
    assert ratelimit.derive_status(Provider.ANTHROPIC, snapshot, now=500) == "ok"


def test_rejected_reset_picks_the_earliest_future_window():
    snapshot = {
        "5h": {"utilization": 1.0, "reset": 900, "status": "rejected"},
        "weekly": {"utilization": 1.0, "reset": 800, "status": "rejected"},
    }
    assert ratelimit.rejected_reset(snapshot, now=100) == 800
    assert ratelimit.rejected_reset(snapshot, now=1000) is None


def test_window_state_reports_percentages():
    snapshot = {"5h": {"utilization": 0.25, "reset": 500, "status": "allowed"}}
    state = ratelimit.window_state(snapshot, "5h", now=100)
    assert state["usage_pct"] == 25.0
    assert state["remaining_pct"] == 75.0
    assert state["open"] is True
    assert state["stale"] is False


def test_is_stale_when_every_window_closed():
    snapshot = {"5h": {"utilization": 0.5, "reset": 100, "status": "allowed"}}
    assert ratelimit.is_stale(snapshot, now=200) is True
    assert ratelimit.is_stale(snapshot, now=50) is False
    assert ratelimit.is_stale(None, now=50) is True

def test_a_bare_429_carries_no_quota_evidence():
    """Anthropic answers a plan-restricted model with 429 and no unified header at all."""
    assert ratelimit.has_quota_evidence({"request-id": "req_1"}) is False
    assert ratelimit.has_quota_evidence({"content-type": "application/json"}) is False
    assert ratelimit.has_quota_evidence({}) is False


def test_quota_headers_and_retry_after_are_evidence():
    assert ratelimit.has_quota_evidence({"anthropic-ratelimit-unified-5h-status": "allowed"})
    assert ratelimit.has_quota_evidence({"X-RateLimit-Remaining-Requests": "0"})
    assert ratelimit.has_quota_evidence({"x-codex-primary-used-percent": "90"})
    assert ratelimit.has_quota_evidence({"Retry-After": "30"})


def test_anthropic_overage_headers_are_captured_and_do_not_become_a_window():
    snapshot = ratelimit.parse_anthropic(
        {
            "anthropic-ratelimit-unified-5h-status": "allowed",
            "anthropic-ratelimit-unified-5h-utilization": "0.1",
            "anthropic-ratelimit-unified-overage-status": "rejected",
            "anthropic-ratelimit-unified-overage-disabled-reason": "org_level_disabled",
        }
    )
    assert snapshot["overage_status"] == "rejected"
    assert snapshot["overage_reason"] == "org_level_disabled"
    assert ratelimit.overage_label(snapshot) == "rejected (org_level_disabled)"
    # A window reader must not mistake the plan fact for a meter.
    assert ratelimit.window_keys("anthropic", snapshot) == ["5h"]


def test_overage_alone_is_still_a_snapshot():
    snapshot = ratelimit.parse_anthropic(
        {"anthropic-ratelimit-unified-overage-status": "rejected"}
    )
    assert snapshot is not None
    assert ratelimit.overage_label(snapshot) == "rejected"
    assert ratelimit.overage_label({}) == ""


def test_no_anthropic_header_still_means_no_snapshot():
    assert ratelimit.parse_anthropic({"request-id": "req_1"}) is None
    assert ratelimit.parse_anthropic({}) is None
