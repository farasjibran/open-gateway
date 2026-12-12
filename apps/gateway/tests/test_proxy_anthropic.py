"""The Anthropic Messages relay: auth, failover, streaming and audit."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from django.test import AsyncClient

from apps.gateway import cooldown, entitlement, pool, ratelimit, routing
from apps.gateway.models import Provider, ProxyCall, UpstreamAccount
from apps.gateway.tests.conftest import (
    ANTHROPIC_API_TOKEN,
    anthropic_message_response,
    anthropic_sse,
)

MESSAGES_URL = "/api/v1/messages"

#: The declaration Anthropic gates model access on for a subscription token. Verified by
#: bisection against ``api.anthropic.com``: a minimal request is answered 200 when it
#: carries this and with a bare 429 when it does not.
CLI_SYSTEM = [
    {
        "type": "text",
        "text": "You are a Claude agent, built on Anthropic's Claude Agent SDK.",
    }
]


def payload(**overrides):
    body = {
        "model": "claude-sonnet-4-6",
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "hi"}],
    }
    body.update(overrides)
    return body


def post(client, auth_header, body=None, url=MESSAGES_URL):
    return client.post(
        url,
        data=json.dumps(body if body is not None else payload()),
        content_type="application/json",
        **auth_header,
    )


def stream_request(url: str, body: dict, headers: dict[str, str]):
    """Exercise an async streaming view and collect the relayed bytes.

    A plain streaming request is answered with ``StreamingHttpResponse``; a rejected
    one comes back as a normal JSON response, so both shapes are handled here.
    """

    async def run():
        client = AsyncClient()
        response = await client.post(
            url, data=json.dumps(body), content_type="application/json", headers=headers
        )
        if getattr(response, "streaming", False):
            body_bytes = b"".join([chunk async for chunk in response.streaming_content])
        else:
            body_bytes = response.content
        return response, body_bytes

    return asyncio.run(run())


def test_missing_credentials_returns_anthropic_error(client):
    response = client.post(
        MESSAGES_URL, data=json.dumps(payload()), content_type="application/json"
    )
    assert response.status_code == 401
    body = response.json()
    assert body["type"] == "error"
    assert body["error"]["type"] == "authentication_error"


def test_invalid_json_body_is_rejected(client, auth_header):
    response = client.post(
        MESSAGES_URL, data="{not json", content_type="application/json", **auth_header
    )
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request_error"


def test_empty_pool_answers_503_and_is_audited(client, auth_header):
    response = post(client, auth_header)
    assert response.status_code == 503
    assert "Belum ada akun" in response.json()["error"]["message"]
    call = ProxyCall.objects.get()
    assert call.status_code == 503
    assert call.provider == Provider.ANTHROPIC
    assert call.client_label == "ci@example.com"
    assert call.token_fingerprint == ""


def test_successful_relay_returns_the_upstream_body_and_audits(client, auth_header, upstream_mock, make_account):
    make_account(name="claude-primary", raw_token=ANTHROPIC_API_TOKEN)
    upstream_mock.add(
        "/v1/messages",
        payload=anthropic_message_response(input_tokens=17, output_tokens=23),
        headers={"content-type": "application/json"},
    )

    response = post(client, auth_header, payload(output_config={"effort": {"type": "HIGH"}}))

    assert response.status_code == 200
    assert response.json()["content"][0]["text"] == "hello"

    call = ProxyCall.objects.get()
    assert call.status_code == 200
    assert call.model == "claude-sonnet-4-6"
    assert call.effort == "high"
    assert call.input_tokens == 17
    assert call.output_tokens == 23
    assert call.stream is False
    assert call.endpoint == "messages"
    assert call.duration_ms >= 0
    assert call.token_label.startswith("sk-ant-api03")
    assert call.account is not None


def test_api_key_account_sends_x_api_key(client, auth_header, upstream_mock, make_account):
    make_account(raw_token=ANTHROPIC_API_TOKEN)
    upstream_mock.add("/v1/messages", payload=anthropic_message_response())
    post(client, auth_header)

    request = upstream_mock.last_request()
    assert request.headers["x-api-key"] == ANTHROPIC_API_TOKEN
    assert "authorization" not in request.headers
    assert request.headers["anthropic-version"] == "2023-06-01"


def test_oauth_account_sends_bearer_and_injects_the_beta_flag(
    client, auth_header, upstream_mock, make_account
):
    make_account(raw_token="sk-ant-oat01-abcdefghijklmnop-0123456789")
    upstream_mock.add("/v1/messages", payload=anthropic_message_response())

    client.post(
        MESSAGES_URL,
        data=json.dumps(payload()),
        content_type="application/json",
        HTTP_ANTHROPIC_BETA="prompt-caching-2024-07-31",
        **auth_header,
    )

    request = upstream_mock.last_request()
    assert request.headers["authorization"].startswith("Bearer sk-ant-oat01")
    assert "x-api-key" not in request.headers
    beta = request.headers["anthropic-beta"]
    assert "oauth-2025-04-20" in beta
    assert "prompt-caching-2024-07-31" in beta


def test_failover_moves_to_the_next_account_and_cools_the_first(
    client, auth_header, upstream_mock, make_account
):
    first = make_account(name="first", priority=10)
    second = make_account(name="second", priority=20)
    pool.invalidate()
    upstream_mock.add(
        "/v1/messages",
        status=429,
        payload={"type": "error", "error": {"type": "rate_limit_error", "message": "slow down"}},
        headers={"retry-after": "45", "anthropic-ratelimit-unified-5h-utilization": "1.0"},
    )
    upstream_mock.add("/v1/messages", payload=anthropic_message_response())

    response = post(client, auth_header)

    assert response.status_code == 200
    assert len(upstream_mock.requests) == 2
    assert cooldown.until(first.token_fingerprint) > 0
    assert cooldown.until(second.token_fingerprint) == 0

    # The 429 still updated the unified rate-limit snapshot for that account.
    snapshot = ratelimit.load(first.token_fingerprint)
    assert snapshot["5h"]["utilization"] == 1.0

    call = ProxyCall.objects.get()
    assert call.token_fingerprint == second.token_fingerprint
    assert call.status_code == 200


def test_cooldown_is_cleared_by_a_successful_call(
    client, auth_header, upstream_mock, make_account
):
    account = make_account()
    cooldown.mark(account.token_fingerprint, headers={"retry-after": "600"})
    upstream_mock.add("/v1/messages", payload=anthropic_message_response())

    post(client, auth_header)

    assert cooldown.until(account.token_fingerprint) == 0.0
    # switch history survives the clear
    assert cooldown.switched_at(account.token_fingerprint) is not None


def test_pool_exhaustion_reports_retry_after(client, auth_header, upstream_mock, make_account):
    make_account(name="only", priority=10)
    upstream_mock.add(
        "/v1/messages",
        status=429,
        payload={"type": "error", "error": {"type": "rate_limit_error", "message": "quota"}},
        headers={"retry-after": "120"},
    )

    response = post(client, auth_header)

    assert response.status_code == 429
    assert response["retry-after"] == "120"
    message = response.json()["error"]["message"]
    assert "Semua 1 akun Claude" in message
    assert response.json()["error"]["type"] == "rate_limit_error"

    call = ProxyCall.objects.get()
    assert call.status_code == 429
    assert "429" in call.error


def test_client_error_is_relayed_without_cooling_the_account(
    client, auth_header, upstream_mock, make_account
):
    account = make_account()
    upstream_mock.add(
        "/v1/messages",
        status=400,
        payload={
            "type": "error",
            "error": {"type": "invalid_request_error", "message": "prompt too long"},
        },
    )

    response = post(client, auth_header)

    assert response.status_code == 400
    assert response.json()["error"]["message"] == "prompt too long"
    assert cooldown.until(account.token_fingerprint) == 0.0
    assert len(upstream_mock.requests) == 1
    assert ProxyCall.objects.get().error == "prompt too long"


def test_upstream_overload_is_not_treated_as_a_account_failure(
    client, auth_header, upstream_mock, make_account
):
    account = make_account()
    upstream_mock.add(
        "/v1/messages",
        status=529,
        payload={"type": "error", "error": {"type": "overloaded_error", "message": "overloaded"}},
    )
    response = post(client, auth_header)
    assert response.status_code == 529
    assert cooldown.until(account.token_fingerprint) == 0.0


def test_billing_400_does_fail_over(client, auth_header, upstream_mock, make_account):
    make_account(name="broke", priority=10)
    make_account(name="healthy", priority=20)
    pool.invalidate()
    upstream_mock.add(
        "/v1/messages",
        status=400,
        payload={"type": "error", "error": {"type": "billing_error", "message": "credit balance"}},
    )
    upstream_mock.add("/v1/messages", payload=anthropic_message_response())

    response = post(client, auth_header)

    assert response.status_code == 200
    assert len(upstream_mock.requests) == 2


def test_network_failure_returns_502(client, auth_header, upstream_mock, make_account):
    make_account()
    upstream_mock.add("/v1/messages", error=httpx.ConnectError("boom"))

    response = post(client, auth_header)

    assert response.status_code == 502
    assert ProxyCall.objects.get().status_code == 502


@pytest.mark.django_db(transaction=True)
def test_streaming_relays_every_byte_and_records_usage(
    client_key, upstream_mock, make_account
):
    _, raw_key = client_key
    make_account()
    chunks = anthropic_sse(input_tokens=31, output_tokens=44)
    upstream_mock.add("/v1/messages", chunks=chunks)

    response, body = stream_request(
        MESSAGES_URL,
        payload(stream=True),
        {"Authorization": f"Bearer {raw_key}"},
    )

    assert response.status_code == 200
    assert body == b"".join(chunks)
    assert response["X-Accel-Buffering"] == "no"
    assert response["Cache-Control"] == "no-cache"

    call = ProxyCall.objects.get()
    assert call.stream is True
    assert call.input_tokens == 31
    assert call.output_tokens == 44


@pytest.mark.django_db(transaction=True)
def test_streaming_fails_over_before_the_first_byte(client_key, upstream_mock, make_account):
    _, raw_key = client_key
    first = make_account(name="first", priority=10)
    make_account(name="second", priority=20)
    pool.invalidate()
    upstream_mock.add(
        "/v1/messages",
        status=429,
        payload={"type": "error", "error": {"type": "rate_limit_error", "message": "quota"}},
        headers={"retry-after": "60"},
    )
    chunks = anthropic_sse()
    upstream_mock.add("/v1/messages", chunks=chunks)

    response, body = stream_request(
        MESSAGES_URL, payload(stream=True), {"Authorization": f"Bearer {raw_key}"}
    )

    assert response.status_code == 200
    assert body == b"".join(chunks)
    assert cooldown.until(first.token_fingerprint) > 0


@pytest.mark.django_db(transaction=True)
def test_streaming_error_after_the_first_byte_is_reported_as_an_sse_event(
    client_key, upstream_mock, make_account
):
    _, raw_key = client_key
    make_account()
    chunks = anthropic_sse()[:2]
    upstream_mock.add(
        "/v1/messages", chunks=chunks, stream_error=httpx.ReadError("connection reset")
    )

    response, body = stream_request(
        MESSAGES_URL, payload(stream=True), {"Authorization": f"Bearer {raw_key}"}
    )

    assert response.status_code == 200
    assert body.startswith(b"".join(chunks))
    assert b"event: error" in body
    call = ProxyCall.objects.get()
    assert call.status_code == 200


@pytest.mark.django_db(transaction=True)
def test_streaming_pool_exhaustion_returns_a_json_error(client_key, upstream_mock, make_account):
    _, raw_key = client_key
    make_account()
    upstream_mock.add(
        "/v1/messages",
        status=429,
        payload={"type": "error", "error": {"type": "rate_limit_error", "message": "quota"}},
        headers={"retry-after": "90"},
    )

    response, body = stream_request(
        MESSAGES_URL, payload(stream=True), {"Authorization": f"Bearer {raw_key}"}
    )

    assert response.status_code == 429
    assert response["retry-after"] == "90"
    assert json.loads(body)["error"]["type"] == "rate_limit_error"


def test_count_tokens_endpoint_is_proxied_and_audited(client, auth_header, upstream_mock, make_account):
    make_account()
    upstream_mock.add("/v1/messages/count_tokens", payload={"input_tokens": 12})

    response = client.post(
        "/api/v1/messages/count_tokens",
        data=json.dumps(payload()),
        content_type="application/json",
        **auth_header,
    )

    assert response.status_code == 200
    assert response.json()["input_tokens"] == 12
    assert ProxyCall.objects.get().endpoint == "count_tokens"


def test_health_endpoint_is_public_and_counts_accounts(client, make_account):
    make_account(provider="anthropic")
    make_account(provider="openai")
    response = client.get("/api/v1/messages/health")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["configured"] is True
    assert body["accounts_by_provider"] == {"anthropic": 1, "openai": 1}
    assert body["accounts"] == 2
    assert body["healthy_accounts"] == 0


def test_effort_is_normalised_and_truncated():
    from apps.gateway.proxy import extract_effort

    assert extract_effort("anthropic", {"output_config": {"effort": " MAX "}}) == "max"
    assert extract_effort("anthropic", {"output_config": {"effort": {"type": "xhigh"}}}) == "xhigh"
    assert extract_effort("anthropic", {}) == ""
    assert extract_effort("anthropic", {"output_config": {"effort": "y" * 40}}) == "y" * 16


@pytest.mark.parametrize("status", [401, 403])
def test_auth_failures_fail_over(client, auth_header, upstream_mock, make_account, status):
    make_account(name="bad", priority=10)
    make_account(name="good", priority=20)
    pool.invalidate()
    upstream_mock.add(
        "/v1/messages",
        status=status,
        payload={"type": "error", "error": {"type": "authentication_error", "message": "nope"}},
    )
    upstream_mock.add("/v1/messages", payload=anthropic_message_response())

    assert post(client, auth_header).status_code == 200
    assert len(upstream_mock.requests) == 2

# --- sticky sessions ------------------------------------------------------


def test_sticky_session_keeps_a_conversation_on_the_same_account(
    client, auth_header, upstream_mock, make_account
):
    """A pinned conversation ignores priority changes; a different one does not."""
    routing.set_strategy("sticky_session")
    pinned = make_account(name="pinned", priority=100, base_url="http://pinned.test")
    other = make_account(name="other", priority=200, base_url="http://other.test")
    pool.invalidate()
    upstream_mock.add("/v1/messages", payload=anthropic_message_response(), repeat=True)

    body = payload(system="You are terse.")
    assert post(client, auth_header, body).status_code == 200
    assert upstream_mock.last_request().url.host == "pinned.test"

    # The pinned account is now the least preferred by priority, and must still serve.
    UpstreamAccount.objects.filter(pk=other.pk).update(priority=1)
    pool.invalidate()
    assert post(client, auth_header, body).status_code == 200
    assert upstream_mock.last_request().url.host == "pinned.test"

    # A different conversation follows the new priority order.
    answer = post(client, auth_header, payload(system="You are terse.", messages=[{"role": "user", "content": "unrelated"}]))
    assert answer.status_code == 200
    assert upstream_mock.last_request().url.host == "other.test"
    assert [request.url.host for request in upstream_mock.requests] == [
        "pinned.test",
        "pinned.test",
        "other.test",
    ]
    assert pinned.token_fingerprint  # silence linters about the unused fixture value


def test_sticky_session_is_not_bound_when_the_relay_fails(
    client, auth_header, upstream_mock, make_account
):
    routing.set_strategy("sticky_session")
    make_account(name="broken", priority=100, base_url="http://broken.test")
    pool.invalidate()
    upstream_mock.add(
        "/v1/messages", status=429, payload={"error": {"message": "rate limited"}}
    )

    assert post(client, auth_header, payload()).status_code == 429

    from apps.gateway import session

    key = session.session_key("anthropic", payload(), {})
    assert session.lookup(Provider.ANTHROPIC, key) == ""


def test_a_failed_over_request_binds_the_account_that_answered(
    client, auth_header, upstream_mock, make_account
):
    routing.set_strategy("sticky_session")
    make_account(name="first", priority=100, base_url="http://first.test")
    second = make_account(name="second", priority=200, base_url="http://second.test")
    pool.invalidate()
    upstream_mock.add(
        "/v1/messages", status=429, payload={"error": {"message": "rate limited"}},
        headers={"retry-after": "600"},
    )
    upstream_mock.add("/v1/messages", payload=anthropic_message_response())

    assert post(client, auth_header, payload()).status_code == 200

    from apps.gateway import session

    key = session.session_key("anthropic", payload(), {})
    assert session.lookup(Provider.ANTHROPIC, key) == str(second.id)


# --- health upgrade on a real success -------------------------------------


def test_successful_relay_clears_an_unhealthy_verdict(
    client, auth_header, upstream_mock, make_account
):
    from apps.gateway.models import HealthStatus, UpstreamAccount

    account = make_account()
    UpstreamAccount.objects.filter(pk=account.pk).update(
        health_status=HealthStatus.UNHEALTHY, health_detail="401 invalid x-api-key"
    )
    pool.invalidate()
    upstream_mock.add("/v1/messages", payload=anthropic_message_response())

    assert post(client, auth_header, payload()).status_code == 200

    account.refresh_from_db()
    assert account.health_status == HealthStatus.HEALTHY


def test_failed_relay_leaves_the_verdict_alone(
    client, auth_header, upstream_mock, make_account
):
    from apps.gateway.models import HealthStatus, UpstreamAccount

    account = make_account()
    UpstreamAccount.objects.filter(pk=account.pk).update(
        health_status=HealthStatus.UNHEALTHY
    )
    pool.invalidate()
    upstream_mock.add("/v1/messages", status=429, payload={"error": {"message": "nope"}})

    assert post(client, auth_header, payload()).status_code == 429
    account.refresh_from_db()
    assert account.health_status == HealthStatus.UNHEALTHY


@pytest.mark.django_db(transaction=True)
def test_usage_is_read_from_a_final_event_without_a_newline(upstream_mock, make_account, client_key):
    """The last SSE event is flushed by ``UsageParser.close``, not by a trailing newline."""
    make_account()
    pool.invalidate()
    upstream_mock.add(
        "/v1/messages",
        chunks=[b'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":7}}'],
    )
    _, raw_key = client_key
    response, relayed = stream_request(
        MESSAGES_URL, payload(stream=True), {"Authorization": f"Bearer {raw_key}"}
    )
    assert response.status_code == 200
    call = ProxyCall.objects.latest("created_at")
    assert call.output_tokens == 7
    assert b"output_tokens" in relayed


def test_a_chatgpt_model_is_never_relayed_to_a_claude_account(
    client, auth_header, upstream_mock, make_account
):
    """The model picks the pool. A wrong pick used to reach the other pool's upstream."""
    make_account(provider="anthropic")

    response = post(client, auth_header, payload(model="gpt-6-luna"))

    assert response.status_code == 400
    message = response.json()["error"]["message"]
    assert "pool ChatGPT" in message
    assert "gpt-6-luna" in message
    # The Claude pool was never asked, so nothing was spent and nothing was blamed upstream.
    assert upstream_mock.requests == []
    assert ProxyCall.objects.get().status_code == 400


def test_round_robin_stays_inside_the_pool_of_the_model(
    client, auth_header, upstream_mock, make_account
):
    make_account(provider="anthropic")
    make_account(provider="anthropic")
    make_account(provider="openai")
    routing.set_strategy(routing.RoutingStrategy.ROUND_ROBIN)
    upstream_mock.add("/v1/messages", payload=anthropic_message_response(), repeat=True)

    for _ in range(4):
        assert post(client, auth_header).status_code == 200

    assert {request.url.host for request in upstream_mock.requests} == {"api.anthropic.com"}


def test_a_bare_429_blames_the_model_and_keeps_the_account_usable(
    client, auth_header, upstream_mock, make_account
):
    """The real case: a Claude Code plan lists a model it then refuses.

    ``GET /v1/models`` for a subscription token advertises ``claude-opus-4-6``; calling it
    answers 429 ``rate_limit_error`` with no ``anthropic-ratelimit-unified-*`` header while the
    same token answers 200 for ``claude-haiku-4-5`` seconds later. Parking the account for that
    used to take the whole pool down for the fallback cooldown and told the client to retry in
    minutes, which is what made every other model look rate limited too.
    """
    account = make_account(name="only")
    pool.invalidate()
    upstream_mock.add(
        "/v1/messages",
        status=429,
        payload={"type": "error", "error": {"type": "rate_limit_error", "message": "Error"}},
        headers={"request-id": "req_011ChtNda153qjpHAXs3nx3v"},
    )

    response = post(client, auth_header, payload(model="claude-opus-4-6"))

    assert response.status_code == 429
    assert cooldown.until(account.token_fingerprint) == 0.0
    assert "retry-after" not in response
    message = response.json()["error"]["message"]
    assert "claude-opus-4-6" in message
    assert "klien pihak ketiga" in message
    assert "extra usage" in message
    assert "retry" not in message.lower()

    # Remembered as refused, so the listing can stop advertising it to this pool.
    assert "claude-opus-4-6" in entitlement.refused(pool.get_accounts("anthropic")[0])


def test_the_same_account_serves_another_model_right_after_a_bare_429(
    client, auth_header, upstream_mock, make_account
):
    make_account(name="only")
    pool.invalidate()
    upstream_mock.add(
        "/v1/messages",
        status=429,
        payload={"type": "error", "error": {"type": "rate_limit_error", "message": "Error"}},
    )
    upstream_mock.add("/v1/messages", payload=anthropic_message_response())

    assert post(client, auth_header, payload(model="claude-opus-4-6")).status_code == 429
    second = post(client, auth_header, payload(model="claude-haiku-4-5"))

    assert second.status_code == 200
    assert len(upstream_mock.requests) == 2
    # The model that answered is no longer held against the account.
    assert "claude-haiku-4-5" not in entitlement.refused(pool.get_accounts("anthropic")[0])


@pytest.mark.django_db(transaction=True)
def test_a_bare_429_while_streaming_does_not_park_the_account(
    client_key, upstream_mock, make_account
):
    account = make_account(name="only")
    pool.invalidate()
    upstream_mock.add(
        "/v1/messages",
        status=429,
        payload={"type": "error", "error": {"type": "rate_limit_error", "message": "Error"}},
    )
    _, raw = client_key

    response, body = stream_request(
        MESSAGES_URL,
        payload(model="claude-opus-4-6", stream=True),
        {"authorization": f"Bearer {raw}"},
    )

    assert response.status_code == 429
    assert b"klien pihak ketiga" in body
    assert cooldown.until(account.token_fingerprint) == 0.0


def test_a_429_with_quota_headers_still_parks_the_account(
    client, auth_header, upstream_mock, make_account
):
    """The other side of the rule: real quota data is a verdict, and it is honoured."""
    account = make_account(name="only")
    pool.invalidate()
    upstream_mock.add(
        "/v1/messages",
        status=429,
        payload={"type": "error", "error": {"type": "rate_limit_error", "message": "slow down"}},
        headers={
            "anthropic-ratelimit-unified-5h-status": "rejected",
            "anthropic-ratelimit-unified-5h-utilization": "1.0",
        },
    )

    response = post(client, auth_header)

    assert response.status_code == 429
    assert cooldown.until(account.token_fingerprint) > 0
    assert "Semua 1 akun Claude" in response.json()["error"]["message"]
    assert entitlement.refused(pool.get_accounts("anthropic")[0]) == set()


def test_the_third_party_policy_400_is_a_model_refusal_not_a_bad_request(
    client, auth_header, upstream_mock, make_account
):
    """The message Hermes showed: subscription tokens are for Claude Code itself.

    Anthropic answers 400 ``invalid_request_error`` with "Third-party apps now draw from your
    extra usage, not your plan limits." A generic 400 looks like a broken request body, so the
    gateway answers with the real cause, stops advertising the model for that client class, and
    leaves the account usable.
    """
    account = make_account(name="only")
    pool.invalidate()
    upstream_mock.add(
        "/v1/messages",
        status=400,
        payload={
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "message": (
                    "Third-party apps now draw from your extra usage, not your plan limits. "
                    "Add more at claude.ai/settings/usage and keep going."
                ),
            },
        },
    )
    headers = {**auth_header, "user-agent": "hermes-gateway/1.0"}

    response = client.post(
        MESSAGES_URL,
        data=json.dumps(payload(model="claude-sonnet-5-5")),
        content_type="application/json",
        **headers,
    )

    assert response.status_code == 400
    assert "retry-after" not in response
    message = response.json()["error"]["message"]
    assert "claude-sonnet-5-5" in message
    assert "klien pihak ketiga" in message
    assert "extra usage" in message
    assert cooldown.until(account.token_fingerprint) == 0.0

    account_row = pool.get_accounts("anthropic")[0]
    assert "claude-sonnet-5-5" in entitlement.refused(account_row, entitlement.THIRD_PARTY_CLASS)
    # The Claude Code client class keeps the model: the same subscription covers it there.
    assert entitlement.refused(account_row, entitlement.CLI_CLASS) == set()


def test_claude_code_is_a_different_client_class_than_an_agent(client, upstream_mock, make_account, client_key):
    """A refusal is held against the caller class, so the CLI keeps its full list.

    The class comes from the declaration in the body, which is the fact Anthropic itself
    gates model access on. The headers alone do not make a caller the first party.
    """
    make_account(name="only")
    pool.invalidate()
    _, raw = client_key
    upstream_mock.add(
        "/v1/messages",
        status=429,
        payload={"type": "error", "error": {"type": "rate_limit_error", "message": "Error"}},
    )

    client.post(
        MESSAGES_URL,
        data=json.dumps(payload(model="claude-opus-4-6", system=CLI_SYSTEM)),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw}",
        HTTP_USER_AGENT="claude-cli/2.0.30 (external, cli)",
        HTTP_X_APP="cli",
    )

    account_row = pool.get_accounts("anthropic")[0]
    assert "claude-opus-4-6" in entitlement.refused(account_row, entitlement.CLI_CLASS)
    assert entitlement.refused(account_row, entitlement.THIRD_PARTY_CLASS) == set()


def test_a_caller_that_only_claims_to_be_claude_code_is_a_third_party(
    client, upstream_mock, make_account, client_key
):
    """The headers are a claim, and a claim can be made by anyone.

    Without the declaration the caller is a third party, so its refusal is remembered
    against the third party class and the real Claude Code keeps the model.
    """
    make_account(name="only")
    pool.invalidate()
    _, raw = client_key
    upstream_mock.add(
        "/v1/messages",
        status=429,
        payload={"type": "error", "error": {"type": "rate_limit_error", "message": "Error"}},
    )

    client.post(
        MESSAGES_URL,
        data=json.dumps(payload(model="claude-opus-4-6")),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw}",
        HTTP_USER_AGENT="claude-cli/2.0.30 (external, cli)",
        HTTP_X_APP="cli",
    )

    account_row = pool.get_accounts("anthropic")[0]
    assert "claude-opus-4-6" in entitlement.refused(account_row, entitlement.THIRD_PARTY_CLASS)
    assert entitlement.refused(account_row, entitlement.CLI_CLASS) == set()


def test_a_caller_that_claims_to_be_claude_code_cannot_hide_a_model_from_it(
    client, upstream_mock, make_account, client_key
):
    """A header is a claim, and a claim can be made by anyone.

    The client class decides which models the listing offers to whom. So a caller that
    declares itself Claude Code in its own headers would, if its refusal were recorded
    against the CLI class, hide the model from the real Claude Code, which the
    subscription does cover. Anthropic states the caller's class itself when it applies
    the third-party policy, and that statement is the one that is recorded.
    """
    make_account(name="only")
    pool.invalidate()
    _, raw = client_key
    upstream_mock.add(
        "/v1/messages",
        status=400,
        payload={
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "message": "Third-party apps now draw from your extra usage, not your plan limits.",
            },
        },
    )

    client.post(
        MESSAGES_URL,
        data=json.dumps(payload(model="claude-opus-4-6")),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw}",
        HTTP_USER_AGENT="claude-cli/2.0.30 (external, cli)",
        HTTP_X_APP="cli",
    )

    account_row = pool.get_accounts("anthropic")[0]
    # The provider named the caller a third party, so the refusal lands there.
    assert "claude-opus-4-6" in entitlement.refused(account_row, entitlement.THIRD_PARTY_CLASS)
    # And the CLI class, which the real Claude Code reads, is untouched.
    assert entitlement.refused(account_row, entitlement.CLI_CLASS) == set()


def test_the_bare_429_message_reports_the_extra_usage_state_when_known(
    client, auth_header, upstream_mock, make_account
):
    account = make_account(name="only")
    pool.invalidate()
    ratelimit.record(
        "anthropic",
        account.token_fingerprint,
        {"anthropic-ratelimit-unified-overage-status": "rejected",
         "anthropic-ratelimit-unified-overage-disabled-reason": "org_level_disabled"},
    )
    upstream_mock.add(
        "/v1/messages",
        status=429,
        payload={"type": "error", "error": {"type": "rate_limit_error", "message": "Error"}},
    )

    response = post(client, auth_header, payload(model="claude-opus-4-6"))

    assert "Extra usage akun ini: rejected (org_level_disabled)." in response.json()["error"]["message"]


def test_an_api_key_account_keeps_the_plain_model_message(
    client, auth_header, upstream_mock, make_account
):
    """An API key is not governed by the subscription policy, so do not blame one."""
    make_account(name="api", raw_token=f"{ANTHROPIC_API_TOKEN}-plain")
    pool.invalidate()
    upstream_mock.add(
        "/v1/messages",
        status=429,
        payload={"type": "error", "error": {"type": "rate_limit_error", "message": "Error"}},
    )

    response = post(client, auth_header, payload(model="claude-opus-4-6"))

    message = response.json()["error"]["message"]
    assert "bukan limit akun" in message
    assert "klien pihak ketiga" not in message
    assert cooldown.until(pool.get_accounts("anthropic")[0].token_fingerprint) == 0.0
