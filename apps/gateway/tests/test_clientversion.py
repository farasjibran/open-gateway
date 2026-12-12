"""The CLI version the gateway asks the Codex catalog with.

The Codex catalog is gated by the client generation it is asked with: asked with a stale
number, the same token gets a list without the models the plan does include
(``gpt-6-luna`` stayed hidden for every version below 1.0.0). So the version matters, and
it used to be a hardcoded default that went stale silently.

These tests cover the three sources, in the order they are preferred: what the account's
own client reported, then the newest published release, then the configured default.
"""

from __future__ import annotations

import httpx
import pytest

from apps.gateway import cache, clientversion, upstream


def test_the_version_is_read_out_of_the_codex_user_agent():
    assert clientversion.codex_version("codex_cli_rs/0.177.3 (Mac OS 15.0; arm64)") == "0.177.3"
    assert clientversion.codex_version("open-gateway/0.1") == ""
    assert clientversion.codex_version("") == ""


def test_the_claude_code_version_is_read_out_of_its_user_agent():
    assert clientversion.claude_cli_version("claude-cli/2.1.346 (external, cli)") == "2.1.346"
    assert clientversion.claude_cli_version("hermes/1.0") == ""


def test_only_a_plain_version_is_accepted():
    assert clientversion.is_version("1.0.0")
    assert not clientversion.is_version("1.0")
    assert not clientversion.is_version("v1.0.0")
    assert not clientversion.is_version("")
    assert not clientversion.is_version("1.0.0-beta")


def test_the_published_release_is_looked_up_and_remembered(monkeypatch, settings):
    """The fallback used to be a constant, so an idle pool sat on a stale number."""
    settings.GATEWAY_CLI_VERSION_TTL_SECONDS = 3600

    def fake_get(url, **kwargs):
        package = "codex" if "openai" in url else "claude"
        version = "0.177.3" if package == "codex" else "2.1.346"
        return httpx.Response(200, json={"version": version})

    monkeypatch.setattr(clientversion.httpx, "get", fake_get)

    found = clientversion.refresh_published_versions()

    assert found[clientversion.CODEX_PACKAGE] == "0.177.3"
    assert clientversion.published_version(clientversion.CODEX_PACKAGE) == "0.177.3"
    assert clientversion.published_version(clientversion.CLAUDE_CODE_PACKAGE) == "2.1.346"


def test_a_failed_lookup_keeps_the_configured_default(monkeypatch, settings):
    """A gateway that cannot reach the registry must keep serving, not refuse."""
    settings.GATEWAY_CHATGPT_CLIENT_VERSION = "1.0.0"

    def fake_get(url, **kwargs):
        raise httpx.ConnectError("no network")

    monkeypatch.setattr(clientversion.httpx, "get", fake_get)

    assert clientversion.refresh_published_versions() == {}
    assert clientversion.codex_catalog_version() == "1.0.0"


def test_the_learned_version_wins_over_the_published_one(monkeypatch, settings):
    """What the account's own client reported is the generation it was asked about."""
    settings.GATEWAY_CHATGPT_CLIENT_VERSION = "1.0.0"
    cache.safe_set(
        clientversion.published_key(clientversion.CODEX_PACKAGE),
        "0.177.3",
        timeout=3600,
    )

    assert clientversion.codex_catalog_version("0.175.0") == "0.175.0"


def test_the_published_release_wins_over_the_configured_default(monkeypatch, settings):
    settings.GATEWAY_CHATGPT_CLIENT_VERSION = "1.0.0"
    cache.safe_set(
        clientversion.published_key(clientversion.CODEX_PACKAGE),
        "0.177.3",
        timeout=3600,
    )

    assert clientversion.codex_catalog_version() == "0.177.3"


def test_real_traffic_teaches_the_version(make_account, upstream_mock, client, auth_header):
    """Relaying the real CLI is free evidence: it names its own version every request."""
    from apps.gateway.tests.conftest import CHATGPT_OAUTH_TOKEN

    make_account(provider="openai", raw_token=CHATGPT_OAUTH_TOKEN)
    upstream_mock.add("/backend-api/codex/responses", payload={"id": "resp_1"})

    client.post(
        "/api/v1/responses",
        data='{"model": "gpt-5.6-luna", "input": "hi"}',
        content_type="application/json",
        HTTP_USER_AGENT="codex_cli_rs/0.175.0 (Mac OS 15.0; arm64)",
        **auth_header,
    )

    from apps.gateway import pool

    account = pool.get_accounts("openai", force=True)[0]
    assert upstream.codex_client_version_for(account) == "0.175.0"


def test_the_claude_code_version_is_recorded_from_traffic(make_account, upstream_mock, client, auth_header):
    from apps.gateway import pool

    make_account()
    upstream_mock.add("/v1/messages", payload={"id": "msg_1"})

    client.post(
        "/api/v1/messages",
        data='{"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]}',
        content_type="application/json",
        HTTP_USER_AGENT="claude-cli/2.1.346 (external, cli)",
        **auth_header,
    )

    account = pool.get_accounts("anthropic", force=True)[0]
    assert clientversion.learned_version(account.token_fingerprint, "anthropic") == "2.1.346"


def test_an_api_key_account_has_no_cli_version(make_account):
    """An OpenAI API key is not served by the Codex CLI, so it has no version to show."""
    from apps.gateway import pool

    make_account(provider="openai")
    account = pool.get_accounts("openai", force=True)[0]

    assert clientversion.version_for(account.token_fingerprint, "openai", "api_key") == ""
