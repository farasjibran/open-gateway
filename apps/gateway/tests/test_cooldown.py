"""Cooldown duration resolution and lifecycle."""

from __future__ import annotations

from apps.gateway import cooldown, ratelimit
from apps.gateway.models import Provider


def test_retry_after_header_wins():
    duration = cooldown.resolve_duration({"Retry-After": "120"}, None, now=1000.0)
    assert duration == 120


def test_retry_after_http_date_is_converted_to_a_delta():
    headers = {"retry-after": "Wed, 21 Oct 2015 07:28:00 GMT"}
    duration = cooldown.resolve_duration(headers, None, now=1445412000.0)
    assert duration == 480


def test_retry_after_is_clamped_to_the_configured_ceiling(settings):
    settings.GATEWAY_COOLDOWN_MAX_SECONDS = 3600
    assert cooldown.resolve_duration({"retry-after": "999999"}, None, now=0.0) == 3600


def test_retry_after_is_clamped_to_the_configured_floor(settings):
    settings.GATEWAY_COOLDOWN_MIN_SECONDS = 30
    assert cooldown.resolve_duration({"retry-after": "1"}, None, now=0.0) == 30


def test_rejected_window_reset_is_used_without_retry_after():
    snapshot = {"5h": {"utilization": 1.0, "reset": 1300, "status": "rejected"}}
    assert cooldown.resolve_duration(None, snapshot, now=1000.0) == 300


def test_fallback_is_random_within_the_configured_range(settings):
    settings.GATEWAY_COOLDOWN_FALLBACK_RANGE = (300, 900)
    for _ in range(20):
        assert 300 <= cooldown.resolve_duration(None, None, now=0.0) <= 900


def test_mark_stores_until_and_switched_at():
    until = cooldown.mark("fp_cool_00000001", headers={"retry-after": "60"}, now=1000.0)
    assert until == 1060.0
    assert cooldown.until("fp_cool_00000001") == 1060.0
    assert cooldown.switched_at("fp_cool_00000001") == 1000.0
    assert cooldown.is_cooling("fp_cool_00000001", now=1050.0) is True
    assert cooldown.remaining("fp_cool_00000001", now=1050.0) == 10.0


def test_mark_with_blank_fingerprint_is_a_noop():
    assert cooldown.mark("", now=1000.0) == 1000.0
    assert cooldown.until("") == 0.0


def test_clear_removes_cooldown_but_keeps_switch_history():
    cooldown.mark("fp_cool_00000002", headers={"retry-after": "60"}, now=1000.0)
    cooldown.clear("fp_cool_00000002")
    assert cooldown.until("fp_cool_00000002") == 0.0
    assert cooldown.switched_at("fp_cool_00000002") == 1000.0


def test_cooldown_state_is_fail_open_when_cache_holds_junk():
    from apps.gateway import cache as gateway_cache

    gateway_cache.safe_set(gateway_cache.KEY_COOLDOWN.format(fingerprint="fp_junk_0000001"), "abc")
    assert cooldown.until("fp_junk_0000001") == 0.0
    assert cooldown.is_cooling("fp_junk_0000001") is False


def test_mark_records_the_rate_limit_snapshot_for_the_reset_hint():
    ratelimit.record(
        Provider.ANTHROPIC,
        "fp_cool_00000003",
        {
            "anthropic-ratelimit-unified-5h-utilization": "1.0",
            "anthropic-ratelimit-unified-5h-status": "rejected",
            "anthropic-ratelimit-unified-5h-reset": "1060",
        },
    )
    snapshot = ratelimit.load("fp_cool_00000003")
    until = cooldown.mark("fp_cool_00000003", snapshot=snapshot, now=1000.0)
    assert until == 1060.0