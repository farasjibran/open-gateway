"""OpenAI dialect: ``/v1/chat/completions`` and ``/v1/responses``.

Two account kinds behave differently on the wire:

* ``api_key``  straight passthrough to ``api.openai.com``.
* ``chatgpt_oauth``  a ChatGPT subscription token, which only speaks the Responses API
  on the Codex backend. ``/responses`` passes through; ``/chat/completions`` is
  translated in both directions (see ``translate.py``).
"""

from __future__ import annotations

import json
from typing import Any, Mapping

from .. import errors, translate
from ..models import AuthType, Provider
from ..pool import PoolAccount
from ..proxy import StreamTransform
from ..upstream import openai_headers, openai_url


def _needs_translation(account: PoolAccount, endpoint: str) -> bool:
    return account.auth_type == AuthType.CHATGPT_OAUTH and endpoint == "chat.completions"


def codex_input(value: Any) -> Any:
    """The Codex backend only accepts a list of items, never the shorthand string.

    ``{"input": "hi"}`` is valid for the OpenAI Responses API, and is what a small SDK or a
    hand written client sends, but the Codex backend answers ``{"detail":"Input must be a
    list"}``.
    """
    if isinstance(value, str):
        return [{"role": "user", "content": [{"type": "input_text", "text": value}]}]
    return value


def _completed_response(body: bytes) -> dict[str, Any] | None:
    """The last complete response object carried by an SSE stream, or ``None``."""
    completed: dict[str, Any] | None = None
    for line in body.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            event = json.loads(payload)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") not in {"response.completed", "response.done"}:
            continue
        response = event.get("response")
        if isinstance(response, dict):
            completed = response
    return completed


class OpenAIDialect:
    provider = Provider.OPENAI
    name = "ChatGPT"

    def url(self, account: PoolAccount, endpoint: str) -> str:
        return openai_url(account, endpoint)

    def request_headers(
        self, account: PoolAccount, incoming: Mapping[str, str], *, stream: bool
    ) -> dict[str, str]:
        return openai_headers(account, incoming, accept_stream=stream)

    def adapt_request(
        self, body: dict[str, Any], account: PoolAccount, endpoint: str
    ) -> dict[str, Any]:
        if _needs_translation(account, endpoint):
            body = translate.to_responses_request(body)
        if account.auth_type == AuthType.CHATGPT_OAUTH:
            # The Codex backend keeps no conversation state and refuses anything but
            # ``store: false``: a body that omits the field (or an OpenAI client that sets
            # ``store: true``) is answered ``{"detail":"Store must be set to false"}``.
            # Forced after translation, because the translator has its own key allowlist.
            body = {**body, "store": False, "stream": True}
            if "input" in body:
                body["input"] = codex_input(body["input"])
        return body

    def adapt_response(self, body: bytes, account: PoolAccount, endpoint: str) -> bytes:
        if not _needs_translation(account, endpoint) or not body:
            return body
        try:
            parsed = json.loads(body.decode("utf-8", errors="replace"))
        except ValueError:
            return body
        if not isinstance(parsed, dict):
            return body
        return json.dumps(translate.responses_to_chat_completion(parsed)).encode("utf-8")

    def stream_transform(self, account: PoolAccount, endpoint: str) -> StreamTransform | None:
        if _needs_translation(account, endpoint):
            return translate.ResponsesStreamTranslator()
        return None

    def requires_stream(self, account: PoolAccount, endpoint: str) -> bool:
        """The Codex backend refuses a non streamed request outright."""
        return account.auth_type == AuthType.CHATGPT_OAUTH

    def collect_stream(
        self, body: bytes, account: PoolAccount, endpoint: str
    ) -> bytes | None:
        """Fold a Codex SSE stream back into one JSON document for a non streaming client.

        ``{"detail":"Stream must be set to true"}`` is what a Codex account answers a plain
        request, so ``adapt_request`` always asks for a stream and this reassembles it. The
        terminal ``response.completed`` event already carries the whole response object, so
        nothing has to be accumulated by hand.
        """
        if not self.requires_stream(account, endpoint):
            return None
        response = _completed_response(body)
        if response is None:
            return None
        if _needs_translation(account, endpoint):
            return json.dumps(translate.responses_to_chat_completion(response)).encode("utf-8")
        return json.dumps(response).encode("utf-8")

    def error(
        self,
        status: int,
        message: str,
        *,
        error_type: str | None = None,
        retry_after: int | None = None,
    ):
        return errors.openai_response(
            status, message, error_type=error_type, retry_after=retry_after
        )

    def sse_error(self, message: str, *, error_type: str = "server_error") -> bytes:
        return errors.openai_sse_error(message, error_type=error_type)


openai_dialect = OpenAIDialect()