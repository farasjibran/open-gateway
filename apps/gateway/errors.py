"""Error payloads in the two upstream dialects the gateway speaks.

Clients (Claude Code CLI, Anthropic SDK, OpenAI SDK) parse these shapes, so a gateway
generated error must look exactly like an upstream error of the same family.
"""

from __future__ import annotations

import json
from typing import Any

from django.http import JsonResponse

ANTHROPIC_ERROR_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    413: "request_too_large",
    429: "rate_limit_error",
    500: "api_error",
    502: "api_error",
    503: "overloaded_error",
    529: "overloaded_error",
}


def anthropic_type_for(status: int) -> str:
    return ANTHROPIC_ERROR_TYPES.get(status, "api_error")


def anthropic_payload(error_type: str, message: str) -> dict[str, Any]:
    return {"type": "error", "error": {"type": error_type, "message": message}}


def anthropic_response(
    status: int, message: str, *, error_type: str | None = None, retry_after: int | None = None
) -> JsonResponse:
    response = JsonResponse(
        anthropic_payload(error_type or anthropic_type_for(status), message), status=status
    )
    if retry_after is not None:
        response["retry-after"] = str(max(1, int(retry_after)))
    return response


def anthropic_sse_error(message: str, *, error_type: str = "api_error") -> bytes:
    body = json.dumps(anthropic_payload(error_type, message))
    return f"event: error\ndata: {body}\n\n".encode()


def openai_payload(
    message: str, *, error_type: str = "invalid_request_error", code: str | None = None
) -> dict[str, Any]:
    return {"error": {"message": message, "type": error_type, "param": None, "code": code}}


def openai_response(
    status: int,
    message: str,
    *,
    error_type: str | None = None,
    code: str | None = None,
    retry_after: int | None = None,
) -> JsonResponse:
    if error_type is None:
        error_type = "rate_limit_error" if status == 429 else "invalid_request_error"
        if status >= 500:
            error_type = "server_error"
    response = JsonResponse(openai_payload(message, error_type=error_type, code=code), status=status)
    if retry_after is not None:
        response["retry-after"] = str(max(1, int(retry_after)))
    return response


def openai_sse_error(message: str, *, error_type: str = "server_error", code: str | None = None) -> bytes:
    chunk = json.dumps(openai_payload(message, error_type=error_type, code=code))
    return f"data: {chunk}\n\ndata: [DONE]\n\n".encode()


def parse_json(body: bytes) -> dict[str, Any]:
    try:
        parsed = json.loads(body.decode("utf-8", errors="replace"))
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}