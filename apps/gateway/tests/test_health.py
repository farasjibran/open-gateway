"""Real account health: classification, persistence and the pool wrapper."""

from __future__ import annotations

import httpx
import pytest
from django.core.management import call_command

from apps.gateway import clock, cooldown, health, pool, probe
from apps.gateway.models import HealthStatus, Provider, UpstreamAccount


@pytest.mark.parametrize(
    "status,body,expected",
    [
        (200, b"{}", HealthStatus.HEALTHY),
        (201, b"{}", HealthStatus.HEALTHY),
        (401, b'{"error":{"message":"invalid x-api-key"}}', HealthStatus.UNHEALTHY),
        (403, b'{"error":{"message":"forbidden"}}', HealthStatus.UNHEALTHY),
        (429, b'{"error":{"message":"rate limited"}}', HealthStatus.LIMITED),
        (400, b'{"error":{"type":"billing_error","message":"no credit"}}', HealthStatus.LIMITED),
        (400, b'{"error":{"type":"invalid_request_error","message":"bad field"}}', HealthStatus.UNHEALTHY),
        (500, b'{"error":{"message":"boom"}}', HealthStatus.UNHEALTHY),
    ],
)
def test_classify_maps_upstream_answers(status, body, expected):
    verdict, detail = health.classify("anthropic", status, body)
    assert verdict == expected
    assert detail


def test_healthy_account_is_recorded_on_the_row_and_in_the_pool(make_account, upstream_mock):
    account = make_account()
    pool.invalidate()
    cooldown.mark(account.token_fingerprint, headers={"retry-after": "600"})
    upstream_mock.add("/v1/messages", payload={"ok": True})

    result = health.check_single(pool.get_account(str(account.id), force=True))

    assert result.status == HealthStatus.HEALTHY
    assert result.status_code == 200
    assert result.latency_ms >= 0
    account.refresh_from_db()
    assert account.health_status == HealthStatus.HEALTHY
    assert account.health_checked_at is not None
    assert account.health_detail
    # A credential that answers clears the park.
    assert not cooldown.is_cooling(account.token_fingerprint)
    # The pool cache sees the new verdict without a version bump.
    assert pool.get_account(str(account.id)).health_status == HealthStatus.HEALTHY


def test_limited_account_is_marked_and_parked(make_account, upstream_mock, settings):
    account = make_account()
    pool.invalidate()
    reset = "%d" % (clock.now() + 1800)
    upstream_mock.add(
        "/v1/messages",
        status=429,
        payload={"error": {"message": "rate limited"}},
        headers={
            "retry-after": "120",
            # A window header is what makes this a quota wall rather than a bare refusal.
            "anthropic-ratelimit-unified-5h-status": "rejected",
            "anthropic-ratelimit-unified-5h-utilization": "1.0",
            "anthropic-ratelimit-unified-5h-reset": reset,
        },
    )

    result = health.check_single(pool.get_account(str(account.id), force=True))

    assert result.status == HealthStatus.LIMITED
    account.refresh_from_db()
    assert account.health_status == HealthStatus.LIMITED
    assert cooldown.is_cooling(account.token_fingerprint)


def test_a_bare_429_is_not_a_verdict_it_moves_to_the_next_model(make_account, upstream_mock):
    """A 429 with no window header is how this pool refuses a model the token may not use.

    The regression was real: the catalog put a newer Haiku first, that id answered a bare
    429, and a valid account was reported limited and parked.
    """
    account = make_account()
    pool.invalidate()
    upstream_mock.add(
        "/v1/messages",
        status=429,
        payload={"error": {"type": "rate_limit_error", "message": "Error"}},
    )
    upstream_mock.add(
        "/v1/messages",
        payload={"ok": True},
        headers={"anthropic-ratelimit-unified-5h-utilization": "0.12"},
    )

    result = health.check_single(pool.get_account(str(account.id), force=True))

    assert result.status == HealthStatus.HEALTHY
    # The catalog ranks haiku first, so the second candidate is the sonnet entry.
    assert result.model == "claude-sonnet-4-6"
    assert not cooldown.is_cooling(account.token_fingerprint)
    # And the model that answered is remembered for the next check.
    assert probe.preferred_model(pool.get_account(str(account.id), force=True)) == "claude-sonnet-4-6"


def test_every_model_refused_with_a_bare_429_is_limited_but_not_parked(make_account, upstream_mock):
    account = make_account()
    pool.invalidate()
    upstream_mock.add(
        "/v1/messages",
        status=429,
        payload={"error": {"message": "Error"}},
        repeat=True,
    )

    result = health.check_single(pool.get_account(str(account.id), force=True))

    assert result.status == HealthStatus.LIMITED
    # Nothing was learned about a window, so parking would be a guess.
    assert not cooldown.is_cooling(account.token_fingerprint)
    assert "tanpa header kuota" in result.detail


def test_network_failure_is_unhealthy_without_a_status_code(make_account, upstream_mock):
    account = make_account()
    pool.invalidate()
    upstream_mock.add("/v1/messages", error=httpx.ConnectError("no route"))

    result = health.check_single(pool.get_account(str(account.id), force=True))

    assert result.status == HealthStatus.UNHEALTHY
    assert result.status_code == 0
    assert "ConnectError" in result.detail


def test_probe_request_is_the_cheapest_one(make_account, upstream_mock):
    account = make_account()
    pool.invalidate()
    upstream_mock.add("/v1/messages", payload={"ok": True})

    health.check_single(pool.get_account(str(account.id), force=True))

    body = upstream_mock.request_body()
    assert body["max_tokens"] == 1
    assert body["messages"] == [{"role": "user", "content": "."}]


def test_mark_healthy_upgrades_only_when_needed(make_account):
    account = make_account()
    UpstreamAccount.objects.filter(pk=account.pk).update(
        health_status=HealthStatus.UNHEALTHY, health_detail="401 invalid x-api-key"
    )
    health.mark_healthy(account.token_fingerprint)
    account.refresh_from_db()
    assert account.health_status == HealthStatus.HEALTHY


def test_stale_rows_are_selected_for_the_next_run(make_account, settings):
    account = make_account()
    assert health.is_stale(UpstreamAccount.objects.get(pk=account.pk))
    UpstreamAccount.objects.filter(pk=account.pk).update(
        health_status=HealthStatus.HEALTHY,
        health_checked_at=UpstreamAccount.objects.get(pk=account.pk).created_at,
    )
    settings.GATEWAY_HEALTH_STALE_SECONDS = 0
    assert health.is_stale(UpstreamAccount.objects.get(pk=account.pk))
    settings.GATEWAY_HEALTH_STALE_SECONDS = 3600
    assert not health.is_stale(UpstreamAccount.objects.get(pk=account.pk))


def test_check_pool_writes_one_verdict_per_account(make_account, upstream_mock):
    first = make_account(name="one")
    second = make_account(name="two")
    pool.invalidate()
    upstream_mock.add("/v1/messages", payload={"ok": True}, repeat=True)

    summary = health.check_pool(stale_only=False)

    assert summary["checked"] == 2
    assert summary["healthy"] == 2
    assert {row["health_status"] for row in summary["results"]} == {HealthStatus.HEALTHY}
    assert UpstreamAccount.objects.filter(health_status=HealthStatus.HEALTHY).count() == 2
    assert {first.token_fingerprint, second.token_fingerprint} == {
        row["token_fingerprint"] for row in summary["results"]
    }


def test_check_pool_cost_nothing_when_the_pool_is_empty(db):
    summary = health.check_pool(stale_only=False)
    assert summary["checked"] == 0
    assert summary["results"] == []


def test_check_pool_can_be_switched_off(make_account, settings):
    make_account()
    settings.GATEWAY_HEALTH_ENABLED = False
    summary = health.check_pool()
    assert summary["disabled"] is True
    assert summary["checked"] == 0


def test_command_reports_each_account(make_account, upstream_mock, capsys):
    make_account(name="solo")
    pool.invalidate()
    upstream_mock.add("/v1/messages", payload={"ok": True})

    call_command("check_health", "--all")

    out = capsys.readouterr().out
    assert "solo" in out
    assert "healthy" in out
    assert "checked=1 healthy=1" in out


def test_command_respects_the_disabled_switch(settings, capsys):
    settings.GATEWAY_HEALTH_ENABLED = False
    call_command("check_health")
    assert "disabled" in capsys.readouterr().out


def test_health_check_of_an_unknown_provider_is_empty(db):
    summary = health.check_pool(Provider.OPENAI, stale_only=False)
    assert summary["checked"] == 0