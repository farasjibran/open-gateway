"""Audit rows, quota snapshots, probing and retention."""

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
from django.core.management import call_command
from django.utils import timezone

from apps.gateway import audit, cooldown, probe, ratelimit, snapshots
from apps.gateway.models import Provider, ProxyCall, TokenSnapshot
from apps.gateway.tests.conftest import ANTHROPIC_API_TOKEN, CHATGPT_OAUTH_TOKEN


def make_call(account, *, status_code=200, input_tokens=10, output_tokens=20, created_at=None, error=""):
    call = ProxyCall.objects.create(
        provider=account.provider,
        account=account,
        token_fingerprint=account.token_fingerprint,
        token_label=account.token_label,
        endpoint="messages",
        model="claude-sonnet-4-6",
        effort="high",
        stream=False,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        status_code=status_code,
        duration_ms=120,
        error=error,
    )
    if created_at is not None:
        ProxyCall.objects.filter(pk=call.pk).update(created_at=created_at)
        call.refresh_from_db()
    return call


def test_audit_payload_truncates_and_carries_no_secrets():
    payload = audit.build_payload(
        provider="anthropic",
        client_key_id=None,
        client_label="x" * 400,
        account_id=None,
        token_fingerprint="f" * 40,
        token_label="l" * 40,
        endpoint="messages",
        model="m" * 200,
        effort="e" * 40,
        stream=True,
        input_tokens=1,
        output_tokens=2,
        status_code=200,
        duration_ms=5,
        error="z" * 400,
    )
    assert len(payload["client_label"]) == 254
    assert len(payload["token_fingerprint"]) == 16
    assert len(payload["token_label"]) == 32
    assert len(payload["model"]) == 100
    assert len(payload["effort"]) == 16
    assert len(payload["error"]) == 255
    assert "raw_token" not in payload
    assert set(payload) == {
        "provider",
        "client_key_id",
        "client_label",
        "account_id",
        "token_fingerprint",
        "token_label",
        "endpoint",
        "model",
        "effort",
        "stream",
        "input_tokens",
        "output_tokens",
        "status_code",
        "duration_ms",
        "error",
    }


def test_audit_record_persists_a_row(db):
    audit.record(
        audit.build_payload(
            provider="anthropic",
            client_key_id=None,
            client_label="bot",
            account_id=None,
            token_fingerprint="abc1234567890123",
            token_label="sk-…abcd",
            endpoint="messages",
            model="claude-sonnet-4-6",
            effort="",
            stream=False,
            input_tokens=1,
            output_tokens=2,
            status_code=200,
            duration_ms=9,
            error="",
        )
    )
    call = ProxyCall.objects.get()
    assert call.client_label == "bot"
    assert call.status_code == 200


def test_audit_failure_never_raises(db, monkeypatch):
    def explode(**kwargs):
        raise RuntimeError("database is on fire")

    monkeypatch.setattr(ProxyCall.objects, "create", explode)
    audit.record({"bad": "payload"})  # must not raise


def test_snapshot_creates_one_row_per_active_account(make_account):
    anthropic_account = make_account(name="claude")
    openai_account = make_account(provider="openai", name="gpt")
    make_account(name="disabled", is_active=False)
    make_call(anthropic_account, status_code=200, input_tokens=100, output_tokens=200)
    make_call(anthropic_account, status_code=429, input_tokens=0, output_tokens=0, error="HTTP 429")

    rows = snapshots.build_rows()

    assert len(rows) == 2
    by_fingerprint = {row.token_fingerprint: row for row in rows}
    claude_row = by_fingerprint[anthropic_account.token_fingerprint]
    assert claude_row.calls == 2
    assert claude_row.input_tokens == 100
    assert claude_row.output_tokens == 200
    assert claude_row.errors == 1
    assert claude_row.provider == Provider.ANTHROPIC
    idle = by_fingerprint[openai_account.token_fingerprint]
    assert idle.calls == 0
    assert idle.errors == 0


def test_snapshot_materialises_live_quota_state(make_account):
    account = make_account()
    ratelimit.record(
        Provider.ANTHROPIC,
        account.token_fingerprint,
        {
            "anthropic-ratelimit-unified-5h-utilization": "0.42",
            "anthropic-ratelimit-unified-5h-status": "allowed",
            "anthropic-ratelimit-unified-7d-utilization": "0.18",
        },
    )
    cooldown.mark(account.token_fingerprint, headers={"retry-after": "600"})

    row = snapshots.build_rows()[0]

    assert row.limit_5h_usage_pct == 42.0
    assert row.limit_weekly_usage_pct == 18.0
    assert row.limit_5h_status == "allowed"
    assert row.is_cooling is True
    assert row.cooldown_until is not None
    assert row.switched_at is not None


def test_snapshot_maps_openai_windows_to_the_second_pair(make_account):
    account = make_account(provider="openai", raw_token=f"{CHATGPT_OAUTH_TOKEN}-snap")
    ratelimit.record(
        Provider.OPENAI,
        account.token_fingerprint,
        {
            "x-ratelimit-limit-tokens": "1000",
            "x-ratelimit-remaining-tokens": "400",
            "x-ratelimit-limit-requests": "100",
            "x-ratelimit-remaining-requests": "50",
        },
    )
    row = snapshots.build_rows()[0]
    assert row.limit_5h_usage_pct == 60.0
    assert row.limit_weekly_usage_pct == 50.0


def test_take_snapshot_bulk_creates_with_one_timestamp(make_account):
    make_account()
    make_account(provider="openai")
    created = snapshots.take_snapshot()
    assert created == 2
    stamps = set(TokenSnapshot.objects.values_list("captured_at", flat=True))
    assert len(stamps) == 1


def test_take_snapshot_without_accounts_writes_nothing(db):
    assert snapshots.take_snapshot() == 0


def test_purge_only_removes_rows_past_retention(make_account):
    account = make_account()
    old = TokenSnapshot.objects.create(
        captured_at=timezone.now() - timedelta(days=30),
        token_fingerprint=account.token_fingerprint,
        provider=Provider.ANTHROPIC,
    )
    fresh = TokenSnapshot.objects.create(
        captured_at=timezone.now(), token_fingerprint=account.token_fingerprint
    )
    deleted = snapshots.purge(retention_days=14)
    assert deleted == 1
    assert not TokenSnapshot.objects.filter(pk=old.pk).exists()
    assert TokenSnapshot.objects.filter(pk=fresh.pk).exists()
    # audit rows are never purged
    make_call(account)
    snapshots.purge(retention_days=0)
    assert ProxyCall.objects.count() == 1


def test_latest_rows_picks_the_newest_per_account(make_account):
    account = make_account()
    TokenSnapshot.objects.create(
        captured_at=timezone.now() - timedelta(hours=2),
        token_fingerprint=account.token_fingerprint,
    )
    newest = TokenSnapshot.objects.create(
        captured_at=timezone.now(),
        token_fingerprint=account.token_fingerprint,
    )
    latest = snapshots.latest_rows([account.token_fingerprint])
    assert latest[account.token_fingerprint].pk == newest.pk


def test_needs_probe_when_snapshot_missing_or_stale(make_account):
    account = make_account()
    assert probe.needs_probe(account.token_fingerprint) is True

    ratelimit.record(
        Provider.ANTHROPIC,
        account.token_fingerprint,
        {"anthropic-ratelimit-unified-5h-utilization": "0.1", "anthropic-ratelimit-unified-5h-reset": "9999999999"},
    )
    assert probe.needs_probe(account.token_fingerprint) is False

    ratelimit.record(
        Provider.ANTHROPIC,
        account.token_fingerprint,
        {"anthropic-ratelimit-unified-5h-utilization": "0.1", "anthropic-ratelimit-unified-5h-reset": "1000"},
    )
    assert probe.needs_probe(account.token_fingerprint) is True


@pytest.mark.django_db(transaction=True)
def test_probe_uses_a_one_token_request(make_account, upstream_mock):
    account = make_account(raw_token=ANTHROPIC_API_TOKEN)
    upstream_mock.add(
        "/v1/messages",
        payload={"id": "msg_1"},
        headers={"anthropic-ratelimit-unified-5h-utilization": "0.33"},
    )

    summary = probe.probe_pool(only_missing=True)

    assert summary["ok"] == 1
    sent = upstream_mock.request_body()
    assert sent["max_tokens"] == 1
    assert sent["model"] == "claude-haiku-4-5"
    assert sent["messages"] == [{"role": "user", "content": "."}]
    assert ratelimit.load(account.token_fingerprint)["5h"]["utilization"] == 0.33


@pytest.mark.django_db(transaction=True)
def test_probe_marks_a_failing_account_as_cooling(make_account, upstream_mock):
    account = make_account()
    upstream_mock.add(
        "/v1/messages",
        status=401,
        payload={"type": "error", "error": {"type": "authentication_error", "message": "revoked"}},
    )

    summary = probe.probe_pool(only_missing=True)

    assert summary["failed"] == 1
    assert cooldown.until(account.token_fingerprint) > 0


@pytest.mark.django_db(transaction=True)
def test_probe_is_skipped_for_a_fresh_snapshot(make_account, upstream_mock):
    account = make_account()
    ratelimit.record(
        Provider.ANTHROPIC,
        account.token_fingerprint,
        {"anthropic-ratelimit-unified-5h-utilization": "0.1", "anthropic-ratelimit-unified-5h-reset": "9999999999"},
    )
    summary = probe.probe_pool(only_missing=True)
    assert summary["probed"] == 0
    assert upstream_mock.requests == []


@pytest.mark.django_db(transaction=True)
def test_probe_survives_a_network_error(make_account, upstream_mock):
    make_account()
    upstream_mock.add("/v1/messages", error=httpx.ConnectError("down"))
    summary = probe.probe_pool(only_missing=True)
    assert summary["failed"] == 1
    assert summary["results"][0]["status_code"] == 0


@pytest.mark.django_db(transaction=True)
def test_probe_requests_the_codex_responses_endpoint_for_chatgpt(make_account, upstream_mock):
    make_account(provider="openai", raw_token=f"{CHATGPT_OAUTH_TOKEN}-probe")
    upstream_mock.add("/backend-api/codex/responses", payload={"id": "resp_1"})

    summary = probe.probe_pool(provider=Provider.OPENAI, only_missing=True)

    assert summary["ok"] == 1
    # The Codex catalog marks which models a person may pick; the probe takes that one,
    # not the first entry and never a guessed id.
    assert summary["results"][0]["model"] == "gpt-5.6-luna"
    assert [request.url.path for request in upstream_mock.requests] == [
        "/backend-api/codex/models",
        "/backend-api/codex/responses",
    ]
    sent = upstream_mock.request_body()
    # A non-streamed request and anything below 16 output tokens are refused outright.
    assert sent["stream"] is True
    assert sent["max_output_tokens"] == probe.CHATGPT_MIN_OUTPUT_TOKENS >= 16
    assert sent["store"] is False
    assert sent["model"] == "gpt-5.6-luna"


def test_snapshot_command_writes_rows(db, make_account):
    make_account()
    call_command("snapshot_tokens", verbosity=0)
    assert TokenSnapshot.objects.count() == 1


def test_snapshot_command_honours_the_enabled_flag(db, make_account, settings):
    settings.GATEWAY_SNAPSHOT_ENABLED = False
    make_account()
    call_command("snapshot_tokens", verbosity=0)
    assert TokenSnapshot.objects.count() == 0


def test_purge_command_removes_old_rows(db):
    TokenSnapshot.objects.create(
        captured_at=timezone.now() - timedelta(days=60), token_fingerprint="old"
    )
    call_command("purge_snapshots", "--days", "7", verbosity=0)
    assert TokenSnapshot.objects.count() == 0


@pytest.mark.django_db(transaction=True)
def test_probe_command_reports_ok_count(db, make_account, upstream_mock, capsys):
    make_account()
    upstream_mock.add("/v1/messages", payload={"id": "msg_1"})
    call_command("probe_tokens", "--all", verbosity=0)
    output = capsys.readouterr().out
    assert "probed=1 ok=1 failed=0" in output


@pytest.mark.parametrize(
    ("provider", "payload", "expected"),
    [
        ("anthropic", {"usage": {"input_tokens": 3, "output_tokens": 4}}, (3, 4)),
        ("openai", {"usage": {"prompt_tokens": 5, "completion_tokens": 6}}, (5, 6)),
        ("openai", {"usage": {"input_tokens": 7, "output_tokens": 8}}, (7, 8)),
        ("anthropic", {}, (None, None)),
    ],
)
def test_usage_from_json(provider, payload, expected):
    from apps.gateway.streaming import usage_from_json

    assert usage_from_json(provider, payload) == expected