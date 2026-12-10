"""Token accounting while a response streams past.

``UsageParser`` consumes the relayed bytes on the fly and extracts token counts so the
audit row can be written even when the client disconnects mid-stream. It is fail-safe
by contract: a malformed chunk must never break the relay.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from .models import Provider

logger = logging.getLogger(__name__)


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class UsageParser:
    """Incremental usage reader for Anthropic SSE and OpenAI SSE streams."""

    def __init__(self, provider: str = Provider.ANTHROPIC) -> None:
        self.provider = provider
        self.input_tokens: int | None = None
        self.output_tokens: int | None = None
        self.error_message: str = ""
        self._buffer = ""

    def feed(self, chunk: bytes) -> None:
        try:
            self._buffer += chunk.decode("utf-8", errors="replace")
        except Exception:  # pragma: no cover - decode is already lossy
            return
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            self._handle_line(line)

    def close(self) -> None:
        if self._buffer:
            self._handle_line(self._buffer)
            self._buffer = ""

    def _handle_line(self, line: str) -> None:
        line = line.strip()
        if not line.startswith("data:"):
            return
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            return
        try:
            event = json.loads(payload)
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        try:
            if self.provider == Provider.OPENAI:
                self._handle_openai(event)
            else:
                self._handle_anthropic(event)
        except Exception:  # pragma: no cover - defensive: shape surprises
            logger.debug("usage parser skipped an event", exc_info=True)

    def _handle_anthropic(self, event: dict[str, Any]) -> None:
        event_type = event.get("type")
        if event_type == "message_start":
            usage = (event.get("message") or {}).get("usage") or {}
            self.input_tokens = _int(usage.get("input_tokens")) or self.input_tokens
            self.output_tokens = _int(usage.get("output_tokens")) or self.output_tokens
        elif event_type == "message_delta":
            usage = event.get("usage") or {}
            output = _int(usage.get("output_tokens"))
            if output is not None:
                self.output_tokens = output
            input_tokens = _int(usage.get("input_tokens"))
            if input_tokens is not None:
                self.input_tokens = input_tokens
        elif event_type == "error":
            error = event.get("error") or {}
            message = error.get("message") if isinstance(error, dict) else None
            if message:
                self.error_message = str(message)[:255]

    def _handle_openai(self, event: dict[str, Any]) -> None:
        usage = event.get("usage")
        if isinstance(usage, dict):
            self._apply_openai_usage(usage)
        event_type = event.get("type")
        if event_type == "response.completed":
            response = event.get("response") or {}
            if isinstance(response.get("usage"), dict):
                self._apply_openai_usage(response["usage"])
        elif event_type in {"error", "response.failed"}:
            error = event.get("error") or (event.get("response") or {}).get("error") or {}
            message = error.get("message") if isinstance(error, dict) else None
            if message:
                self.error_message = str(message)[:255]

    def _apply_openai_usage(self, usage: dict[str, Any]) -> None:
        prompt = _int(usage.get("prompt_tokens"))
        completion = _int(usage.get("completion_tokens"))
        # Responses API names them differently.
        prompt = _int(usage.get("input_tokens")) if prompt is None else prompt
        completion = _int(usage.get("output_tokens")) if completion is None else completion
        if prompt is not None:
            self.input_tokens = prompt
        if completion is not None:
            self.output_tokens = completion


def usage_from_json(provider: str, body: dict[str, Any]) -> tuple[int | None, int | None]:
    """Token counts from a non-streaming response body."""
    usage = body.get("usage")
    if not isinstance(usage, dict):
        return None, None
    if provider == Provider.OPENAI:
        prompt = _int(usage.get("prompt_tokens"))
        completion = _int(usage.get("completion_tokens"))
        if prompt is None:
            prompt = _int(usage.get("input_tokens"))
        if completion is None:
            completion = _int(usage.get("output_tokens"))
        return prompt, completion
    return _int(usage.get("input_tokens")), _int(usage.get("output_tokens"))