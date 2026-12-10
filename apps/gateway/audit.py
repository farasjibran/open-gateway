"""Audit row writing.

Every proxied call produces exactly one ``ProxyCall`` row: metadata only, no prompt or
completion text. Claude Code resends the whole conversation on every turn, so storing
bodies would balloon the table by gigabytes for no analytical value.

Writing is best-effort in both layers: the hand-off to a worker thread may fail (then
the write happens synchronously), and the insert itself may fail (then it is logged and
the client response is unaffected).
"""

from __future__ import annotations

import logging
import threading
from typing import Any

from django.conf import settings
from django.db import close_old_connections

from .models import ProxyCall

logger = logging.getLogger(__name__)

ERROR_LIMIT = 255


def build_payload(
    *,
    provider: str,
    client_key_id: str | None,
    client_label: str,
    account_id: str | None,
    token_fingerprint: str,
    token_label: str,
    endpoint: str,
    model: str,
    effort: str,
    stream: bool,
    input_tokens: int | None,
    output_tokens: int | None,
    status_code: int,
    duration_ms: int,
    error: str,
) -> dict[str, Any]:
    """Everything the audit row needs. Contains no secrets by construction."""
    return {
        "provider": provider,
        "client_key_id": client_key_id,
        "client_label": (client_label or "")[:254],
        "account_id": account_id,
        "token_fingerprint": (token_fingerprint or "")[:16],
        "token_label": (token_label or "")[:32],
        "endpoint": (endpoint or "messages")[:20],
        "model": (model or "")[:100],
        "effort": (effort or "")[:16],
        "stream": bool(stream),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "status_code": int(status_code or 0),
        "duration_ms": max(0, int(duration_ms or 0)),
        "error": (error or "")[:ERROR_LIMIT],
    }


def record(payload: dict[str, Any]) -> None:
    """Synchronous insert. Never raises."""
    try:
        ProxyCall.objects.create(**payload)
    except Exception:
        logger.warning("audit write failed", exc_info=True)


def _worker(payload: dict[str, Any]) -> None:
    try:
        close_old_connections()
        record(payload)
    finally:
        close_old_connections()


def emit(payload: dict[str, Any]) -> None:
    """Hand the row to a worker thread, falling back to a synchronous write."""
    if not settings.GATEWAY_AUDIT_ASYNC:
        record(payload)
        return
    try:
        thread = threading.Thread(target=_worker, args=(payload,), daemon=True, name="gateway-audit")
        thread.start()
    except Exception:
        logger.warning("audit hand-off failed; writing synchronously", exc_info=True)
        record(payload)