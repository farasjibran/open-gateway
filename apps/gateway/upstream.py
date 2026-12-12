"""Upstream plumbing: URLs, headers, error classification.

Two dialects, one shape of code. ``build_headers`` decides between the two Anthropic
credential forms (``x-api-key`` for API keys, ``Bearer`` + injected ``anthropic-beta``
for OAuth subscription tokens) and between the two OpenAI credential forms.
"""

from __future__ import annotations

import json
import logging
from functools import lru_cache
from typing import Any, Mapping

import httpx
from django.conf import settings

from . import clientversion
from .models import AuthType, Provider
from .pool import PoolAccount

logger = logging.getLogger(__name__)

#: The Codex CLI names itself in its user agent, and that version is what gates the model
#: catalog: the same token asked with ``client_version=0.0.0`` hides ``gpt-6-luna`` and with
#: ``0.175.0`` lists it. So the version is learned from real traffic, not guessed.
CODEX_USER_AGENT = clientversion.CODEX_USER_AGENT

USER_AGENT = "open-gateway/0.1"

# Body keys small enough to keep in the audit row (never prompts or completions).
AUDIT_TEXT_LIMIT = 255


@lru_cache(maxsize=1)
def _cached_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=httpx.Timeout(**settings.GATEWAY_UPSTREAM_TIMEOUT),
        follow_redirects=False,
        # The pool has to hold every stream that is open at the same time: a relay worker
        # can have a dozen long Claude Code turns streaming at once, and a pool that is too
        # small queues the rest, which looks to the client like a hung request. The
        # keepalive half is smaller because idle sockets to the provider are worth little.
        limits=httpx.Limits(
            max_connections=settings.GATEWAY_UPSTREAM_MAX_CONNECTIONS,
            max_keepalive_connections=settings.GATEWAY_UPSTREAM_MAX_KEEPALIVE,
        ),
    )


def client() -> httpx.AsyncClient:
    """Shared async HTTP client for the relay hot path. Tests replace this symbol."""
    return _cached_client()


def one_shot_client() -> httpx.AsyncClient:
    """Fresh async client for out-of-band calls (probe, health check).

    The shared client above pools connections onto the event loop it was first used on.
    Console buttons and management commands are synchronous, so they drive the coroutine
    with ``asyncio.run`` and therefore a brand new loop per call. Reusing the pooled
    client there would hand a dead loop's sockets to a live one and raise
    ``RuntimeError: Event loop is closed`` on the second click. These calls are rare
    (a handful per account per hour), so a dedicated connection is the cheap correct
    answer. The caller owns it and closes it with ``async with``.
    """
    return httpx.AsyncClient(
        timeout=httpx.Timeout(**settings.GATEWAY_UPSTREAM_TIMEOUT),
        follow_redirects=False,
    )


def reset_client() -> None:
    _cached_client.cache_clear()


def _join(base: str, path: str) -> str:
    return f"{base.rstrip('/')}/{path.lstrip('/')}"


def anthropic_url(account: PoolAccount, path: str = "/v1/messages") -> str:
    base = account.base_url or settings.GATEWAY_ANTHROPIC_BASE_URL
    return _join(base, path)


def openai_url(account: PoolAccount, endpoint: str) -> str:
    """``endpoint`` is ``chat.completions`` or ``responses``.

    A ChatGPT subscription token only speaks the Responses API on the Codex backend,
    so a chat.completions request is translated and always aimed at ``/responses``.
    """
    if account.auth_type == AuthType.CHATGPT_OAUTH:
        base = account.base_url or settings.GATEWAY_CHATGPT_BASE_URL
        return _join(base, "/responses")
    path = "/responses" if endpoint == "responses" else "/chat/completions"
    base = account.base_url or settings.GATEWAY_OPENAI_BASE_URL
    return _join(base, path)


def openai_catalog_url(account: PoolAccount) -> str:
    """Model catalog of an OpenAI-pool account.

    Guessing a model id is not possible on this pool. The Codex backend answers
    ``The 'gpt-5-codex' model is not supported when using Codex with a ChatGPT account``
    for anything the plan does not include, so a subscription account has to be asked.
    An API-key account uses the ordinary ``/v1/models`` listing.
    """
    if account.auth_type == AuthType.CHATGPT_OAUTH:
        base = account.base_url or settings.GATEWAY_CHATGPT_BASE_URL
    else:
        base = account.base_url or settings.GATEWAY_OPENAI_BASE_URL
    return _join(base, "/models")


def anthropic_catalog_url(account: PoolAccount) -> str:
    """``GET /v1/models``: the ids this Claude account may actually be served."""
    base = account.base_url or settings.GATEWAY_ANTHROPIC_BASE_URL
    return _join(base, "/v1/models")


def _merged_beta(incoming_beta: str, required: str) -> str:
    values = [value.strip() for value in (incoming_beta or "").split(",") if value.strip()]
    if required not in values:
        values.append(required)
    return ",".join(values)


def anthropic_headers(account: PoolAccount, incoming: Mapping[str, str]) -> dict[str, str]:
    headers = {
        "content-type": "application/json",
        "anthropic-version": incoming.get("anthropic-version") or settings.GATEWAY_ANTHROPIC_VERSION,
        "user-agent": incoming.get("user-agent") or USER_AGENT,
    }
    accept = incoming.get("accept")
    if accept:
        headers["accept"] = accept

    # Relaying the real CLI is when we learn which client generation is talking to us.
    remember_claude_cli_version(account, headers["user-agent"])

    if account.auth_type == AuthType.OAUTH:
        # Sending an OAuth token in x-api-key, or omitting this beta flag, yields a 401.
        headers["authorization"] = f"Bearer {account.token}"
        headers["anthropic-beta"] = _merged_beta(
            incoming.get("anthropic-beta", ""), "oauth-2025-04-20"
        )
    else:
        headers["x-api-key"] = account.token
        beta = incoming.get("anthropic-beta")
        if beta:
            headers["anthropic-beta"] = beta
    return headers


def codex_client_version(user_agent: str) -> str:
    """``0.175.0`` out of ``codex_cli_rs/0.175.0 (...)``, or empty when it is not the CLI."""
    return clientversion.codex_version(user_agent)


def remember_codex_client_version(account: PoolAccount, version: str) -> None:
    """Keep the version this account's own client reported, for its next catalog call."""
    clientversion.remember_version(account.token_fingerprint, "openai", version)


def codex_client_version_for(account: PoolAccount) -> str:
    """The version to ask the Codex catalog with.

    What the account's own client reported wins, then the newest published release, then
    the configured default. The middle one is what keeps the catalog honest: a hardcoded
    fallback goes stale and a stale version hides the models the plan does include.
    """
    return clientversion.codex_catalog_version(
        clientversion.learned_version(account.token_fingerprint, "openai")
    )


def openai_headers(
    account: PoolAccount, incoming: Mapping[str, str], *, accept_stream: bool = False
) -> dict[str, str]:
    headers = {
        "content-type": "application/json",
        "accept": "text/event-stream" if accept_stream else "application/json",
        "user-agent": incoming.get("user-agent") or USER_AGENT,
        "authorization": f"Bearer {account.token}",
    }
    if account.auth_type == AuthType.CHATGPT_OAUTH:
        beta = settings.GATEWAY_OPENAI_OAUTH_BETA
        if beta:
            headers["openai-beta"] = beta
        account_id = incoming.get("chatgpt-account-id")
        if account_id:
            headers["chatgpt-account-id"] = account_id
        # Relaying the real CLI is when we learn which catalog generation to ask for.
        remember_codex_client_version(account, codex_client_version(headers["user-agent"]))
    return headers


def remember_claude_cli_version(account: PoolAccount, user_agent: str) -> None:
    """Keep the Claude Code version this account's client reported, for the console."""
    clientversion.remember_version(
        account.token_fingerprint,
        "anthropic",
        clientversion.claude_cli_version(user_agent),
    )


def extract_error_message(provider: str, body: bytes) -> str:
    """Short human-readable error summary for the audit row."""
    try:
        payload = json.loads(body.decode("utf-8", errors="replace"))
    except (ValueError, TypeError):
        return body.decode("utf-8", errors="replace")[:AUDIT_TEXT_LIMIT].strip()
    if not isinstance(payload, dict):
        return ""
    error = payload.get("error")
    if isinstance(error, dict):
        message = error.get("message") or error.get("type") or ""
        return str(message)[:AUDIT_TEXT_LIMIT]
    if isinstance(error, str):
        return error[:AUDIT_TEXT_LIMIT]
    return str(payload.get("message", ""))[:AUDIT_TEXT_LIMIT]


def _error_type(provider: str, body: bytes) -> str:
    try:
        payload = json.loads(body.decode("utf-8", errors="replace"))
    except (ValueError, TypeError):
        return ""
    if not isinstance(payload, dict):
        return ""
    if provider == Provider.OPENAI:
        error = payload.get("error")
        if isinstance(error, dict):
            return str(error.get("code") or error.get("type") or "")
        return ""
    error = payload.get("error")
    if isinstance(error, dict):
        return str(error.get("type") or "")
    return ""


def _mentions_billing(message: str) -> bool:
    lowered = message.lower()
    return any(word in lowered for word in ("billing", "credit", "quota", "insufficient"))


def is_failover_error(provider: str, status: int, body: bytes) -> bool:
    """True when the failure is attached to this account rather than the request itself."""
    if status in (401, 403, 429):
        return True
    if status == 400:
        error_type = _error_type(provider, body).lower()
        if error_type in {
            "billing_error",
            "insufficient_quota",
            "billing_hard_limit_reached",
            "account_deactivated",
        }:
            return True
        return _mentions_billing(extract_error_message(provider, body))
    return False


#: Error codes that name the model as the problem, seen on both dialects.
MODEL_ERROR_CODES = {
    "model_not_supported",
    "model_not_found",
    "model_unavailable",
    "invalid_model",
    "unknown_model",
    "unsupported_model",
    # Anthropic answers a missing model id with this type, never with the code above.
    "not_found_error",
}
MODEL_PROBLEM_WORDS = (
    "not supported",
    "not found",
    "does not exist",
    "no such model",
    "unsupported",
    "unavailable",
    "unknown model",
    "invalid model",
    "does not have access",
)


def is_model_rejection(provider: str, status: int, body: bytes) -> bool:
    """True when upstream refused the *model id* rather than the credential.

    This distinction matters for health checks: ``The 'gpt-5-codex' model is not
    supported when using Codex with a ChatGPT account`` is an HTTP 400 that proves the
    token was accepted, so it must never be read as a dead account.
    """
    if status not in (400, 404, 422):
        return False
    if _error_type(provider, body).lower() in MODEL_ERROR_CODES:
        return True
    message = extract_error_message(provider, body).lower()
    if "model" not in message:
        return False
    if status == 404:
        return True
    return any(word in message for word in MODEL_PROBLEM_WORDS)


def is_third_party_policy(provider: str, status: int, body: bytes) -> bool:
    """True when upstream refused because a third-party app wants a subscription token.

    Anthropic answers ``400 invalid_request_error`` with ``Third-party apps now draw from your
    extra usage, not your plan limits. Add more at claude.ai/settings/usage and keep going.``
    for a Claude subscription token used outside its own client. Once that org has no extra
    usage enabled (the ``overage-status: rejected`` this gateway already captures) the refusal
    is final for that model, so it belongs in the same bucket as a bare 429: a fact about the
    credential and the model, never a dead account.
    """
    if status not in (400, 403, 429):
        return False
    message = extract_error_message(provider, body).lower()
    if "extra usage" not in message:
        return False
    return "third-party" in message or "third party" in message


def upstream_request_body(provider: str, body: dict[str, Any]) -> dict[str, Any]:
    """Body forwarded upstream, unchanged. Kept as a seam for provider quirks."""
    return body


__all__ = [
    "AUDIT_TEXT_LIMIT",
    "USER_AGENT",
    "anthropic_headers",
    "anthropic_catalog_url",
    "anthropic_url",
    "client",
    "extract_error_message",
    "is_failover_error",
    "is_model_rejection",
    "is_third_party_policy",
    "one_shot_client",
    "openai_headers",
    "openai_catalog_url",
    "openai_url",
    "reset_client",
    "upstream_request_body",
]