"""Sticky sessions: keep one conversation on one upstream account.

Prompt caches are per account. A conversation that bounces between pool members pays
full input price on every turn, so the ``sticky_session`` strategy pins a conversation
to the account that served it first. The affinity key is the cacheable prefix, system
prompt plus the first user turn, which is exactly what the upstream caches. An explicit
``x-gateway-session`` header wins over the derived key so a client can pin a session
itself.

Binding happens after a *successful* relay, never before, so a broken account cannot
capture a conversation. A failover therefore rebinds on the account that answered.
"""

from __future__ import annotations

import hashlib
import logging
from typing import Any, Mapping

from django.conf import settings

from . import cache

logger = logging.getLogger(__name__)

SESSION_HEADERS = ("x-gateway-session", "x-session-id")
#: Enough characters of the first user turn to separate two conversations cheaply.
PREFIX_CHARS = 400


def _text_of(content: Any) -> str:
    """Flatten every content shape the two dialects accept into plain text."""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        for key in ("text", "content", "input_text", "output_text"):
            value = content.get(key)
            if isinstance(value, str):
                return value
        return ""
    if isinstance(content, list):
        return " ".join(part for part in (_text_of(item) for item in content) if part)
    return ""


def _system_text(body: Mapping[str, Any]) -> str:
    return _text_of(body.get("system")) or _text_of(body.get("instructions"))


def _first_user_text(body: Mapping[str, Any]) -> str:
    messages = body.get("messages") or body.get("input")
    if not isinstance(messages, list):
        return ""
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "").lower()
        if role in {"user", "human"}:
            text = _text_of(message.get("content") or message.get("text"))
            if text:
                return text
    return ""


def session_key(provider: str, body: Mapping[str, Any], headers: Mapping[str, str]) -> str:
    """Affinity key for one request. ``""`` means "not a conversation", so no pinning."""
    try:
        for name in SESSION_HEADERS:
            value = (headers.get(name) or "").strip() if headers else ""
            if value:
                digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]
                return f"h{digest}"
        if not isinstance(body, Mapping):
            return ""
        # Without a first user turn there is no conversation to follow, and hashing the
        # model alone would pin every unrelated request to the same account.
        first_turn = _first_user_text(body)
        if not first_turn:
            return ""
        prefix = " ".join(
            part
            for part in (
                str(body.get("model") or ""),
                _system_text(body)[:PREFIX_CHARS],
                first_turn[:PREFIX_CHARS],
            )
            if part
        )
        if not prefix:
            return ""
        digest = hashlib.sha256(prefix.encode("utf-8")).hexdigest()[:24]
        return f"c{digest}"
    except Exception:  # pragma: no cover - never fail a request over an affinity key
        logger.debug("session key derivation failed", exc_info=True)
        return ""


def _cache_key(provider: str, key: str) -> str:
    return cache.KEY_STICKY.format(provider=provider, key=key)


def bind(provider: str, key: str, account_id: str, *, ttl: int | None = None) -> None:
    if not provider or not key or not account_id:
        return
    timeout = int(ttl if ttl is not None else settings.GATEWAY_STICKY_TTL_SECONDS)
    cache.safe_set(_cache_key(provider, key), str(account_id), timeout)


def lookup(provider: str, key: str) -> str:
    """Account id currently pinned to this session, ``""`` when unknown."""
    if not provider or not key:
        return ""
    value = cache.safe_get(_cache_key(provider, key))
    return str(value) if value else ""


def release(provider: str, key: str) -> None:
    if not provider or not key:
        return
    cache.safe_delete(_cache_key(provider, key))
