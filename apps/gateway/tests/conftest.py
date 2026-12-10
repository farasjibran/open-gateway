"""Shared fixtures: isolated cache state, fast audit writes and a mocked upstream."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx
import pytest

from apps.gateway import accounts as accounts_service
from apps.gateway import cache as gateway_cache
from apps.gateway import crypto, pool, upstream

ANTHROPIC_OAUTH_TOKEN = "sk-ant-oat01-abcdefghijklmnop-0123456789"
ANTHROPIC_API_TOKEN = "sk-ant-api03-abcdefghijklmnop-0123456789"
OPENAI_API_TOKEN = "sk-proj-abcdefghijklmnopqrstuvwxyz0123456789"
CHATGPT_OAUTH_TOKEN = "eyJhbGciOiJIUzI1NiJ9.chatgpt-oauth-payload.signature"


@pytest.fixture(autouse=True)
def gateway_state(settings):
    """Deterministic cache and audit behaviour, with no cross-test bleed."""
    settings.GATEWAY_AUDIT_ASYNC = False
    settings.GATEWAY_POOL_CACHE_SECONDS = 30
    settings.GATEWAY_ENCRYPTION_KEY = ""
    settings.GATEWAY_COOLDOWN_MIN_SECONDS = 10
    settings.GATEWAY_COOLDOWN_MAX_SECONDS = 86400
    settings.GATEWAY_COOLDOWN_FALLBACK_RANGE = (300, 900)
    # Keep authentication fast: password hashing is not what these tests check.
    settings.PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
    gateway_cache.clear_all()
    crypto.reset_cache()
    pool.reset_local_cache()
    upstream.reset_client()
    yield
    gateway_cache.clear_all()
    pool.reset_local_cache()
    crypto.reset_cache()
    upstream.reset_client()


@pytest.fixture
def make_account(db) -> Callable[..., Any]:
    """Create an upstream account straight through the service layer."""

    counter = {"value": 0}

    def _make(
        *,
        provider: str = "anthropic",
        name: str | None = None,
        raw_token: str | None = None,
        **kwargs: Any,
    ):
        counter["value"] += 1
        suffix = counter["value"]
        if raw_token is None:
            raw_token = {
                "anthropic": f"{ANTHROPIC_OAUTH_TOKEN}-{suffix}",
                "openai": f"{OPENAI_API_TOKEN}-{suffix}",
            }[provider]
        return accounts_service.create_account(
            name=name or f"account-{suffix}",
            raw_token=raw_token,
            provider=provider,
            **kwargs,
        )

    return _make


@pytest.fixture
def client_key(db) -> tuple[Any, str]:
    key, raw_key = accounts_service.create_client_key(
        name="ci-bot", owner_email="ci@example.com"
    )
    return key, raw_key


@pytest.fixture
def auth_header(client_key) -> dict[str, str]:
    _, raw_key = client_key
    return {"HTTP_AUTHORIZATION": f"Bearer {raw_key}"}


@dataclass
class Route:
    """One scripted upstream response."""

    path: str
    method: str = "POST"
    status: int = 200
    payload: dict[str, Any] | None = None
    body: bytes | None = None
    headers: dict[str, str] = field(default_factory=dict)
    chunks: list[bytes] | None = None
    stream_error: Exception | None = None
    error: Exception | None = None
    repeat: bool = False
    hits: int = 0


class UpstreamMock:
    """Deterministic httpx transport. Routes are consumed in order, once each."""

    #: Model catalogs are a normal part of a probe, so they answer without being scripted.
    #: A test that needs a specific list registers its own route, which wins because
    #: scripted routes are matched first.
    CATALOG_PATHS = ("/v1/models", "/models", "/backend-api/codex/models")

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.routes: list[Route] = []
        self.requests: list[httpx.Request] = []
        self.transport = httpx.MockTransport(self.handler)
        self.client = httpx.AsyncClient(transport=self.transport)
        monkeypatch.setattr(upstream, "client", lambda: self.client)
        # Out-of-band calls (probe, health check) get their own client in production, so
        # they get a fresh one here too, over the same scripted routes.
        monkeypatch.setattr(
            upstream,
            "one_shot_client",
            lambda: httpx.AsyncClient(transport=self.transport),
        )

    def add(
        self,
        path: str,
        *,
        method: str = "POST",
        status: int = 200,
        payload: dict[str, Any] | None = None,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        chunks: list[bytes] | None = None,
        stream_error: Exception | None = None,
        error: Exception | None = None,
        repeat: bool = False,
    ) -> Route:
        route = Route(
            path=path,
            method=method,
            status=status,
            payload=payload,
            body=body,
            headers=headers or {},
            chunks=chunks,
            stream_error=stream_error,
            error=error,
            repeat=repeat,
        )
        self.routes.append(route)
        return route

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        for index, route in enumerate(self.routes):
            if route.method != request.method or route.path != request.url.path:
                continue
            route.hits += 1
            if not route.repeat:
                self.routes.pop(index)
            if route.error is not None:
                raise route.error
            headers = {"content-type": "application/json", **route.headers}
            if route.chunks is not None:
                if route.stream_error is not None:
                    return httpx.Response(
                        route.status,
                        headers=headers,
                        content=_failing_stream(route.chunks, route.stream_error),
                    )
                return httpx.Response(
                    route.status, headers=headers, content=_async_stream(route.chunks)
                )
            content = route.body
            if content is None:
                content = json.dumps(route.payload or {}).encode()
            return httpx.Response(route.status, headers=headers, content=content)
        if request.method == "GET" and request.url.path in self.CATALOG_PATHS:
            return httpx.Response(200, json=_catalog_payload(request))
        raise AssertionError(f"unexpected upstream call: {request.method} {request.url}")

    def last_request(self) -> httpx.Request:
        assert self.requests, "no upstream request recorded"
        return self.requests[-1]

    def request_body(self, index: int = -1) -> dict[str, Any]:
        return json.loads(self.requests[index].content.decode("utf-8"))


@pytest.fixture
def upstream_mock(monkeypatch) -> UpstreamMock:
    return UpstreamMock(monkeypatch)


def _catalog_payload(request: httpx.Request) -> dict[str, Any]:
    """Plausible model listing per provider, deliberately unsorted so ranking is visible."""
    if request.url.path.endswith("/codex/models"):
        return {
            "models": [
                {"slug": "gpt-reserve", "visibility": "hide", "priority": 1},
                {"slug": "gpt-5.6-luna", "visibility": "list", "priority": 3},
            ]
        }
    if request.url.host == "api.openai.com":
        return {
            "object": "list",
            "data": [
                {"id": "gpt-4o-mini"},
                {"id": "text-embedding-3-small"},
                {"id": "gpt-5-mini"},
            ],
        }
    if request.url.host == "api.anthropic.com":
        return {
            "data": [
                {"id": "claude-sonnet-4-6"},
                {"id": "claude-haiku-4-5"},
                {"id": "claude-3-haiku-20240307", "deprecated": True},
            ],
            "has_more": False,
        }
    return {"data": [{"id": "test-model"}]}


async def _async_stream(chunks: list[bytes]):
    for chunk in chunks:
        yield chunk


async def _failing_stream(chunks: list[bytes], error: Exception):
    for chunk in chunks:
        yield chunk
    raise error


def anthropic_message_response(*, input_tokens: int = 11, output_tokens: int = 22) -> dict[str, Any]:
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-4-6",
        "content": [{"type": "text", "text": "hello"}],
        "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
    }


def anthropic_sse(
    *, input_tokens: int = 11, output_tokens: int = 22, text: str = "hi"
) -> list[bytes]:
    events = [
        (
            "message_start",
            {
                "type": "message_start",
                "message": {"usage": {"input_tokens": input_tokens, "output_tokens": 0}},
            },
        ),
        ("content_block_delta", {"type": "content_block_delta", "delta": {"text": text}}),
        ("message_delta", {"type": "message_delta", "usage": {"output_tokens": output_tokens}}),
        ("message_stop", {"type": "message_stop"}),
    ]
    return [f"event: {name}\ndata: {json.dumps(payload)}\n\n".encode() for name, payload in events]


def openai_chat_response(*, prompt: int = 5, completion: int = 7) -> dict[str, Any]:
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 1733580000,
        "model": "gpt-4o-mini",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "hello"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": 12},
    }


def openai_chat_sse() -> list[bytes]:
    chunk = {
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "created": 1733580000,
        "model": "gpt-4o-mini",
        "choices": [{"index": 0, "delta": {"content": "hi"}, "finish_reason": None}],
    }
    final = {
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "created": 1733580000,
        "model": "gpt-4o-mini",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
    }
    return [
        f"data: {json.dumps(chunk)}\n\n".encode(),
        f"data: {json.dumps(final)}\n\n".encode(),
        b"data: [DONE]\n\n",
    ]


def responses_api_payload() -> dict[str, Any]:
    return {
        "id": "resp_1",
        "object": "response",
        "created_at": 1733580000,
        "model": "gpt-5-codex",
        "status": "completed",
        "output": [
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "hello from codex"}],
            }
        ],
        "usage": {"input_tokens": 9, "output_tokens": 13, "total_tokens": 22},
    }


def responses_api_sse() -> list[bytes]:
    events = [
        ("response.created", {"response": {"id": "resp_1", "created_at": 1733580000, "model": "gpt-5-codex"}}),
        ("response.output_text.delta", {"delta": "hel"}),
        ("response.output_text.delta", {"delta": "lo"}),
        (
            "response.completed",
            {"response": {"usage": {"input_tokens": 9, "output_tokens": 13, "total_tokens": 22}}},
        ),
    ]
    return [f"data: {json.dumps({'type': name, **payload})}\n\n".encode() for name, payload in events]
