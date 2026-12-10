"""Anthropic Messages API dialect: ``POST /v1/messages``."""

from __future__ import annotations

from typing import Any, Mapping

from .. import errors
from ..models import Provider
from ..pool import PoolAccount
from ..proxy import StreamTransform
from ..upstream import anthropic_headers, anthropic_url

PATHS = {"messages": "/v1/messages", "count_tokens": "/v1/messages/count_tokens"}


class AnthropicDialect:
    provider = Provider.ANTHROPIC
    name = "Claude"

    def url(self, account: PoolAccount, endpoint: str) -> str:
        return anthropic_url(account, PATHS.get(endpoint, PATHS["messages"]))

    def request_headers(
        self, account: PoolAccount, incoming: Mapping[str, str], *, stream: bool
    ) -> dict[str, str]:
        return anthropic_headers(account, incoming)

    def adapt_request(
        self, body: dict[str, Any], account: PoolAccount, endpoint: str
    ) -> dict[str, Any]:
        # The body is forwarded untouched: Claude Code sends fields this gateway
        # knows nothing about and stripping them would change behaviour.
        return body

    def adapt_response(self, body: bytes, account: PoolAccount, endpoint: str) -> bytes:
        return body

    def stream_transform(self, account: PoolAccount, endpoint: str) -> StreamTransform | None:
        # Anthropic SSE is relayed byte for byte; usage is read by the audit parser.
        return None

    def requires_stream(self, account: PoolAccount, endpoint: str) -> bool:
        return False

    def collect_stream(
        self, body: bytes, account: PoolAccount, endpoint: str
    ) -> bytes | None:
        return None

    def error(
        self,
        status: int,
        message: str,
        *,
        error_type: str | None = None,
        retry_after: int | None = None,
    ):
        return errors.anthropic_response(
            status, message, error_type=error_type, retry_after=retry_after
        )

    def sse_error(self, message: str, *, error_type: str = "api_error") -> bytes:
        return errors.anthropic_sse_error(message, error_type=error_type)


anthropic_dialect = AnthropicDialect()