"""Model catalogs: each pool is asked which model ids it may serve, never guessed.

The regression behind these tests is a real one: the probe used to send a hardcoded
``gpt-5-codex`` and a Claude default of ``claude-haiku-4-5``. Both are refusals for an
account that is entitled to something else, and the Codex backend answers them with
``The 'gpt-5-codex' model is not supported when using Codex with a ChatGPT account``.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from apps.gateway import cooldown, health, pool, probe, upstream
from apps.gateway.models import AuthType, HealthStatus, Provider, ProxyCall
from apps.gateway.tests.conftest import CHATGPT_OAUTH_TOKEN


def chatgpt_account(make_account, **kwargs):
    return make_account(provider="openai", raw_token=CHATGPT_OAUTH_TOKEN, **kwargs)


def catalog_of(account) -> list[str]:
    """Fetch a catalog the way the probe does, from synchronous test code."""
    return asyncio.run(probe.fetch_catalog(account, upstream.one_shot_client(), 5.0))


def test_anthropic_catalog_puts_haiku_first_and_skips_deprecated(make_account, upstream_mock):
    account = make_account(provider="anthropic")

    models = catalog_of(pool.get_account(str(account.id), force=True))

    # The fixture answers sonnet, haiku and a deprecated haiku.
    assert models == ["claude-haiku-4-5", "claude-sonnet-4-6"]
    assert upstream_mock.requests[-1].url.path == "/v1/models"


def test_openai_catalog_drops_models_that_cannot_chat(make_account, upstream_mock):
    account = make_account(provider="openai")

    models = catalog_of(pool.get_account(str(account.id), force=True))

    assert models == ["gpt-4o-mini", "gpt-5-mini"]
    assert "text-embedding-3-small" not in models


def test_chatgpt_catalog_prefers_the_model_a_person_may_pick(make_account, upstream_mock):
    account = chatgpt_account(make_account)

    models = catalog_of(pool.get_account(str(account.id), force=True))

    # The catalog lists gpt-reserve first, but marks it "hide": internal orchestration.
    assert models == ["gpt-5.6-luna", "gpt-reserve"]
    request = upstream_mock.requests[-1]
    assert request.url.path == "/backend-api/codex/models"
    assert request.url.params["client_version"]


def test_catalog_is_read_once_and_then_served_from_cache(make_account, upstream_mock):
    account = chatgpt_account(make_account)
    member = pool.get_account(str(account.id), force=True)

    first = catalog_of(member)
    second = catalog_of(member)

    assert first == second == probe.catalog_models(member)
    assert [request.url.path for request in upstream_mock.requests].count(
        "/backend-api/codex/models"
    ) == 1


def test_a_broken_catalog_does_not_break_the_probe(make_account, upstream_mock):
    account = make_account(provider="anthropic")
    pool.invalidate()
    upstream_mock.add("/v1/models", method="GET", status=500)
    upstream_mock.add("/v1/messages", payload={"ok": True})

    result = probe.probe_single(pool.get_account(str(account.id), force=True))

    # Without a catalog the configured default is the fallback, and it still works.
    assert result.ok
    assert result.model == "claude-haiku-4-5"


def test_candidates_are_ordered_observed_then_catalog_then_configured(
    make_account, upstream_mock
):
    account = make_account(provider="anthropic")
    ProxyCall.objects.create(
        client_label="ci",
        account=account,
        provider=Provider.ANTHROPIC,
        token_fingerprint=account.token_fingerprint,
        endpoint="messages",
        model="claude-opus-4-5",
        status_code=200,
    )
    member = pool.get_account(str(account.id), force=True)
    catalog_of(member)

    models = probe.probe_models(member)

    assert models[:3] == ["claude-opus-4-5", "claude-haiku-4-5", "claude-sonnet-4-6"]
    assert set(models) == {
        "claude-opus-4-5",
        "claude-haiku-4-5",
        "claude-sonnet-4-6",
        "claude-haiku-4-5",
    }


def test_probe_sends_a_pickable_codex_model_with_a_valid_payload(make_account, upstream_mock):
    account = chatgpt_account(make_account)
    pool.invalidate()
    upstream_mock.add("/backend-api/codex/responses", payload={"id": "resp_1"})

    result = probe.probe_single(pool.get_account(str(account.id), force=True))

    assert result.ok
    assert result.model == "gpt-5.6-luna"
    sent = upstream_mock.request_body()
    assert sent["model"] == "gpt-5.6-luna"
    # The endpoint refuses a non-streamed request and anything below 16 output tokens.
    assert sent["stream"] is True
    assert sent["max_output_tokens"] == probe.CHATGPT_MIN_OUTPUT_TOKENS >= 16


def test_health_retries_the_next_candidate_after_a_model_rejection(make_account, upstream_mock):
    account = make_account(provider="anthropic")
    pool.invalidate()
    rejected = {"error": {"type": "not_found_error", "message": "model: claude-haiku-4-5"}}
    upstream_mock.add("/v1/messages", status=400, payload=rejected)
    upstream_mock.add("/v1/messages", payload={"ok": True})

    result = health.check_single(pool.get_account(str(account.id), force=True))

    assert result.status == HealthStatus.HEALTHY
    assert result.model == "claude-sonnet-4-6"
    assert [request.url.path for request in upstream_mock.requests] == [
        "/v1/models",
        "/v1/messages",
        "/v1/messages",
    ]


def test_every_candidate_rejected_is_a_misconfiguration_not_a_dead_token(
    make_account, upstream_mock
):
    account = chatgpt_account(make_account)
    pool.invalidate()
    cooldown.clear(account.token_fingerprint)
    rejected = {
        "detail": "The 'x' model is not supported when using Codex with a ChatGPT account.",
        "error": {"type": "invalid_request_error", "code": "model_not_found", "message": "not supported"},
    }
    upstream_mock.add("/backend-api/codex/responses", status=400, payload=rejected, repeat=True)

    result = health.check_single(pool.get_account(str(account.id), force=True))

    assert result.status == HealthStatus.MISCONFIGURED
    # The credential was accepted; only the model was refused. Nothing to park.
    assert not cooldown.is_cooling(account.token_fingerprint)
    account.refresh_from_db()
    assert account.health_status == HealthStatus.MISCONFIGURED
    assert "gpt-5.6-luna" in account.health_detail


def test_an_openai_api_key_account_reads_its_own_catalog(make_account, upstream_mock):
    account = make_account(provider="openai", raw_token="sk-proj-catalog-key-0123456789")
    assert account.auth_type == AuthType.API_KEY
    pool.invalidate()
    upstream_mock.add("/v1/chat/completions", payload={"ok": True})

    result = probe.probe_single(pool.get_account(str(account.id), force=True))

    assert result.ok
    assert result.model == "gpt-4o-mini"
    assert [request.url.path for request in upstream_mock.requests] == [
        "/v1/models",
        "/v1/chat/completions",
    ]


def test_the_catalog_asks_with_the_version_the_cli_reported(make_account, upstream_mock, settings):
    """The Codex catalog is version gated, so a stale number hides the current models."""
    settings.GATEWAY_CHATGPT_CLIENT_VERSION = "1.0.0"
    account = chatgpt_account(make_account)
    account = pool.get_account(str(account.id), force=True)

    # Nothing learned yet: the configured default is the cold start answer.
    assert probe._catalog_request(account)[2]["client_version"] == "1.0.0"

    upstream.remember_codex_client_version(account, "0.175.0")

    assert probe._catalog_request(account)[2]["client_version"] == "0.175.0"


def test_real_traffic_teaches_the_client_version(make_account, upstream_mock, client, auth_header):
    """Relaying the real CLI is free evidence: it names its own version every request."""
    make_account(provider="openai", raw_token=CHATGPT_OAUTH_TOKEN)
    upstream_mock.add("/backend-api/codex/responses", payload={"id": "resp_1"})

    response = client.post(
        "/api/v1/responses",
        data=json.dumps({"model": "gpt-5.6-luna", "input": "hi"}),
        content_type="application/json",
        HTTP_USER_AGENT="codex_cli_rs/0.175.0 (Mac OS 15.0; arm64)",
        **auth_header,
    )

    assert response.status_code == 200
    account = pool.get_accounts("openai", force=True)[0]
    assert upstream.codex_client_version_for(account) == "0.175.0"


def test_the_user_agent_parser_ignores_anything_that_is_not_the_cli():
    assert upstream.codex_client_version("codex_cli_rs/0.175.0 (Mac OS)") == "0.175.0"
    assert upstream.codex_client_version("open-gateway/0.1") == ""
    assert upstream.codex_client_version("") == ""
