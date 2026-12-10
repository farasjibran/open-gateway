"""The OpenAI-compatible relay, including the ChatGPT subscription path."""

from __future__ import annotations

import asyncio
import json

import pytest
from django.test import AsyncClient

from apps.gateway import cooldown, pool
from apps.gateway.models import Provider, ProxyCall
from apps.gateway.tests.conftest import (
    CHATGPT_OAUTH_TOKEN,
    OPENAI_API_TOKEN,
    openai_chat_response,
    openai_chat_sse,
    responses_api_payload,
    responses_api_sse,
)

CHAT_URL = "/api/v1/chat/completions"
RESPONSES_URL = "/api/v1/responses"


def chat_payload(**overrides):
    body = {
        "model": "gpt-4o-mini",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 32,
    }
    body.update(overrides)
    return body


def post(client, auth_header, body, url=CHAT_URL):
    return client.post(
        url, data=json.dumps(body), content_type="application/json", **auth_header
    )


def stream_request(url: str, body: dict, headers: dict[str, str]):
    async def run():
        client = AsyncClient()
        response = await client.post(
            url, data=json.dumps(body), content_type="application/json", headers=headers
        )
        if getattr(response, "streaming", False):
            payload = b"".join([chunk async for chunk in response.streaming_content])
        else:
            payload = response.content
        return response, payload

    return asyncio.run(run())


def test_missing_credentials_returns_an_openai_error(client):
    response = client.post(CHAT_URL, data="{}", content_type="application/json")
    assert response.status_code == 401
    assert response.json()["error"]["type"] == "invalid_request_error"


def test_api_key_account_is_relayed_to_openai(client, auth_header, upstream_mock, make_account):
    make_account(provider="openai", name="openai-direct", raw_token=OPENAI_API_TOKEN)
    upstream_mock.add("/v1/chat/completions", payload=openai_chat_response(prompt=5, completion=7))

    response = post(client, auth_header, chat_payload())

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "hello"

    request = upstream_mock.last_request()
    assert request.url.host == "api.openai.com"
    assert request.headers["authorization"] == f"Bearer {OPENAI_API_TOKEN}"
    assert "openai-beta" not in request.headers
    # passthrough: the body is untouched
    assert upstream_mock.request_body()["messages"][0]["content"] == "hi"

    call = ProxyCall.objects.get()
    assert call.provider == Provider.OPENAI
    assert call.endpoint == "chat.completions"
    assert call.input_tokens == 5
    assert call.output_tokens == 7
    assert call.model == "gpt-4o-mini"


def test_reasoning_effort_is_recorded(client, auth_header, upstream_mock, make_account):
    make_account(provider="openai", raw_token=OPENAI_API_TOKEN)
    upstream_mock.add("/v1/chat/completions", payload=openai_chat_response())

    post(client, auth_header, chat_payload(reasoning_effort="HIGH"))

    assert ProxyCall.objects.get().effort == "high"


def test_chatgpt_account_calls_the_codex_responses_endpoint(
    client, auth_header, upstream_mock, make_account
):
    make_account(provider="openai", name="chatgpt-sub", raw_token=CHATGPT_OAUTH_TOKEN)
    upstream_mock.add("/backend-api/codex/responses", payload=responses_api_payload())

    response = client.post(
        RESPONSES_URL,
        data=json.dumps(
            {"model": "gpt-5-codex", "input": [{"role": "user", "content": "hi"}]}
        ),
        content_type="application/json",
        **auth_header,
    )

    assert response.status_code == 200
    assert response.json()["output"][0]["content"][0]["text"] == "hello from codex"

    request = upstream_mock.last_request()
    assert request.url.host == "chatgpt.com"
    assert request.headers["authorization"] == f"Bearer {CHATGPT_OAUTH_TOKEN}"
    assert "openai-beta" in request.headers

    call = ProxyCall.objects.get()
    assert call.endpoint == "responses"
    assert call.input_tokens == 9
    assert call.output_tokens == 13


@pytest.mark.django_db(transaction=True)
def test_chat_completions_is_translated_for_a_chatgpt_account(
    client, client_key, upstream_mock, make_account
):
    _, raw_key = client_key
    make_account(provider="openai", name="chatgpt-sub", raw_token=CHATGPT_OAUTH_TOKEN)
    upstream_mock.add("/backend-api/codex/responses", payload=responses_api_payload())

    response = client.post(
        CHAT_URL,
        data=json.dumps(
            chat_payload(
                model="gpt-5-codex",
                messages=[
                    {"role": "system", "content": "be brief"},
                    {"role": "user", "content": "hi"},
                ],
            )
        ),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw_key}",
    )

    assert response.status_code == 200
    body = response.json()
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"]["content"] == "hello from codex"
    assert body["usage"]["prompt_tokens"] == 9

    sent = upstream_mock.request_body()
    assert "messages" not in sent
    assert sent["instructions"] == "be brief"
    assert sent["input"][0]["content"] == [{"type": "input_text", "text": "hi"}]
    assert sent["max_output_tokens"] == 32

    call = ProxyCall.objects.get()
    assert call.endpoint == "chat.completions"
    assert call.provider == Provider.OPENAI


@pytest.mark.django_db(transaction=True)
def test_translated_stream_reaches_the_client_as_chat_chunks(
    client_key, upstream_mock, make_account
):
    _, raw_key = client_key
    make_account(provider="openai", raw_token=CHATGPT_OAUTH_TOKEN)
    upstream_mock.add("/backend-api/codex/responses", chunks=responses_api_sse())

    response, body = stream_request(
        CHAT_URL,
        chat_payload(model="gpt-5-codex", stream=True),
        {"Authorization": f"Bearer {raw_key}"},
    )

    assert response.status_code == 200
    assert b"chat.completion.chunk" in body
    assert b'"content": "hel"' in body
    assert b"data: [DONE]" in body
    assert b"response.output_text.delta" not in body

    call = ProxyCall.objects.get()
    assert call.stream is True
    assert call.input_tokens == 9
    assert call.output_tokens == 13


@pytest.mark.django_db(transaction=True)
def test_api_key_streaming_is_relayed_byte_for_byte(client_key, upstream_mock, make_account):
    _, raw_key = client_key
    make_account(provider="openai", raw_token=OPENAI_API_TOKEN)
    chunks = openai_chat_sse()
    upstream_mock.add("/v1/chat/completions", chunks=chunks)

    response, body = stream_request(
        CHAT_URL, chat_payload(stream=True), {"Authorization": f"Bearer {raw_key}"}
    )

    assert response.status_code == 200
    assert body == b"".join(chunks)
    assert response["X-Accel-Buffering"] == "no"

    call = ProxyCall.objects.get()
    assert call.input_tokens == 3
    assert call.output_tokens == 4


def test_failover_works_across_account_kinds(client, auth_header, upstream_mock, make_account):
    first = make_account(provider="openai", name="direct", priority=10, raw_token=OPENAI_API_TOKEN)
    second = make_account(
        provider="openai", name="subscription", priority=20, raw_token=CHATGPT_OAUTH_TOKEN
    )
    pool.invalidate()
    upstream_mock.add(
        "/v1/chat/completions",
        status=429,
        payload={"error": {"message": "rate limited", "type": "rate_limit_error"}},
        headers={"retry-after": "30"},
    )
    upstream_mock.add("/backend-api/codex/responses", payload=responses_api_payload())

    response = post(client, auth_header, chat_payload(model="gpt-5-codex"))

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "hello from codex"
    assert cooldown.until(first.token_fingerprint) > 0
    assert cooldown.until(second.token_fingerprint) == 0


def test_insufficient_quota_fails_over(client, auth_header, upstream_mock, make_account):
    make_account(provider="openai", name="broke", priority=10, raw_token=f"{OPENAI_API_TOKEN}-a")
    make_account(
        provider="openai", name="healthy", priority=20, raw_token=f"{OPENAI_API_TOKEN}-b"
    )
    pool.invalidate()
    upstream_mock.add(
        "/v1/chat/completions",
        status=400,
        payload={
            "error": {
                "message": "You exceeded your current quota",
                "type": "insufficient_quota",
                "code": "insufficient_quota",
            }
        },
    )
    upstream_mock.add("/v1/chat/completions", payload=openai_chat_response())

    response = post(client, auth_header, chat_payload())

    assert response.status_code == 200
    assert len(upstream_mock.requests) == 2


def test_model_not_found_is_relayed_without_failover(client, auth_header, upstream_mock, make_account):
    account = make_account(provider="openai", raw_token=OPENAI_API_TOKEN)
    upstream_mock.add(
        "/v1/chat/completions",
        status=404,
        payload={"error": {"message": "model not found", "type": "invalid_request_error"}},
    )

    response = post(client, auth_header, chat_payload(model="nope"))

    assert response.status_code == 404
    assert response.json()["error"]["message"] == "model not found"
    assert len(upstream_mock.requests) == 1
    assert cooldown.until(account.token_fingerprint) == 0.0


def test_empty_openai_pool_answers_503(client, auth_header, make_account):
    make_account(provider="anthropic")
    pool.invalidate()
    response = post(client, auth_header, chat_payload())
    assert response.status_code == 503
    assert "ChatGPT" in response.json()["error"]["message"]

def test_a_claude_model_is_never_relayed_to_a_chatgpt_account(
    client, auth_header, upstream_mock, make_account
):
    make_account(provider="openai", raw_token=CHATGPT_OAUTH_TOKEN)

    response = post(client, auth_header, chat_payload(model="claude-sonnet-5-5"))

    assert response.status_code == 400
    assert "pool Claude" in response.json()["error"]["message"]
    assert upstream_mock.requests == []


def test_the_codex_backend_always_receives_store_false(
    client, auth_header, upstream_mock, make_account
):
    """The Codex backend keeps no state: ``store`` must be false, even if the client thinks otherwise."""
    make_account(provider="openai", raw_token=CHATGPT_OAUTH_TOKEN)
    upstream_mock.add("/backend-api/codex/responses", payload=responses_api_payload())

    response = post(
        client,
        auth_header,
        {"model": "gpt-6-luna", "input": "hi", "store": True},
        url=RESPONSES_URL,
    )

    assert response.status_code == 200
    assert upstream_mock.request_body()["store"] is False


def test_a_translated_chat_request_also_forces_store_false(
    client, auth_header, upstream_mock, make_account
):
    make_account(provider="openai", raw_token=CHATGPT_OAUTH_TOKEN)
    upstream_mock.add("/backend-api/codex/responses", payload=responses_api_payload())

    response = post(client, auth_header, chat_payload(model="gpt-6-luna", store=True))

    assert response.status_code == 200
    assert upstream_mock.request_body()["store"] is False


CODEX_SSE = [
    b'data: {"type":"response.created","response":{"id":"resp_9","created_at":1796900000,"model":"gpt-6-luna"}}\n\n',
    b'data: {"type":"response.output_text.delta","delta":"hi"}\n\n',
    b'data: {"type":"response.completed","response":{"id":"resp_9","created_at":1796900000,'
    b'"model":"gpt-6-luna","status":"completed","output":[{"type":"message","role":"assistant",'
    b'"content":[{"type":"output_text","text":"hi there"}]}],'
    b'"usage":{"input_tokens":9,"output_tokens":5,"total_tokens":14}}}\n\n',
]


def test_a_non_streaming_chat_client_gets_json_out_of_a_codex_stream(
    client, auth_header, upstream_mock, make_account
):
    """Codex only streams, so a plain request is folded back into one document."""
    make_account(provider="openai", raw_token=CHATGPT_OAUTH_TOKEN)
    upstream_mock.add("/backend-api/codex/responses", chunks=CODEX_SSE)

    response = post(client, auth_header, chat_payload(model="gpt-6-luna"))

    assert response.status_code == 200
    assert upstream_mock.request_body()["stream"] is True
    body = response.json()
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"]["content"] == "hi there"


def test_a_non_streaming_responses_client_gets_the_whole_object(
    client, auth_header, upstream_mock, make_account
):
    make_account(provider="openai", raw_token=CHATGPT_OAUTH_TOKEN)
    upstream_mock.add("/backend-api/codex/responses", chunks=CODEX_SSE)

    response = post(
        client, auth_header, {"model": "gpt-6-luna", "input": "hi"}, url=RESPONSES_URL
    )

    assert response.status_code == 200
    assert response.json()["id"] == "resp_9"
    # The shorthand string input is rewritten, because Codex refuses it.
    assert isinstance(upstream_mock.request_body()["input"], list)
