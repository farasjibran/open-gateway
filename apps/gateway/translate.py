"""OpenAI Chat Completions <-> Responses API translation.

A ChatGPT subscription token only works against the Responses API on the Codex
backend. So that an OpenAI SDK client pointed at ``/api/v1/chat/completions`` still
works when the router picks such an account, the request is translated on the way out
and the response (streaming or not) is translated back.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

logger = logging.getLogger(__name__)

DONE = b"data: [DONE]\n\n"


def _flatten_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and part.get("type") in {"text", "input_text", "output_text"}:
                parts.append(str(part.get("text", "")))
        return "".join(parts)
    if content is None:
        return ""
    return str(content)


def _content_parts(content: Any) -> list[dict[str, Any]]:
    """Chat Completions content (text and image parts) as Responses input parts."""
    if isinstance(content, str):
        return [{"type": "input_text", "text": content}] if content else []
    if not isinstance(content, list):
        text = _flatten_text(content)
        return [{"type": "input_text", "text": text}] if text else []
    parts: list[dict[str, Any]] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        part_type = part.get("type")
        if part_type in {"text", "input_text"}:
            text = str(part.get("text", ""))
            if text:
                parts.append({"type": "input_text", "text": text})
        elif part_type == "image_url":
            url = part.get("image_url")
            url = url.get("url", "") if isinstance(url, dict) else str(url or "")
            if url:
                parts.append({"type": "input_image", "image_url": url})
    return parts


def _tool(tool: Any) -> dict[str, Any] | None:
    if not isinstance(tool, dict) or tool.get("type") != "function":
        return None
    function = tool.get("function") or {}
    name = function.get("name")
    if not name:
        return None
    return {
        "type": "function",
        "name": name,
        "description": function.get("description", ""),
        "parameters": function.get("parameters") or {"type": "object", "properties": {}},
        "strict": bool(function.get("strict", False)),
    }


def _tool_choice(choice: Any) -> Any:
    if isinstance(choice, dict) and choice.get("type") == "function":
        function = choice.get("function") or {}
        name = function.get("name") or choice.get("name")
        if name:
            return {"type": "function", "name": name}
    return choice


def to_responses_request(body: dict[str, Any]) -> dict[str, Any]:
    """Chat Completions request body -> Responses API request body."""
    instructions: list[str] = []
    items: list[dict[str, Any]] = []

    for message in body.get("messages") or []:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role in {"system", "developer"}:
            text = _flatten_text(message.get("content"))
            if text:
                instructions.append(text)
            continue
        if role == "tool":
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": message.get("tool_call_id") or "",
                    "output": _flatten_text(message.get("content")),
                }
            )
            continue
        if role == "assistant":
            parts = [
                {"type": "output_text", "text": part["text"]}
                for part in _content_parts(message.get("content"))
                if part["type"] == "input_text"
            ]
            if parts:
                items.append({"role": "assistant", "content": parts})
            for call in message.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                function = call.get("function") or {}
                items.append(
                    {
                        "type": "function_call",
                        "call_id": call.get("id") or "",
                        "name": function.get("name") or "",
                        "arguments": function.get("arguments") or "{}",
                    }
                )
            continue
        content = _content_parts(message.get("content"))
        if content:
            items.append({"role": "user", "content": content})

    payload: dict[str, Any] = {"input": items}
    if instructions:
        payload["instructions"] = "\n\n".join(instructions)
    if body.get("model"):
        payload["model"] = body["model"]
    max_tokens = body.get("max_completion_tokens") or body.get("max_tokens")
    if max_tokens:
        payload["max_output_tokens"] = max_tokens
    for key in ("temperature", "top_p", "parallel_tool_calls", "stream", "metadata"):
        if body.get(key) is not None:
            payload[key] = body[key]
    if body.get("tool_choice") is not None:
        payload["tool_choice"] = _tool_choice(body["tool_choice"])
    tools = [tool for tool in (_tool(item) for item in body.get("tools") or []) if tool]
    if tools:
        payload["tools"] = tools
    return payload


def _output_text(response: dict[str, Any]) -> str:
    chunks: list[str] = []
    for item in response.get("output") or []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for part in item.get("content") or []:
            if isinstance(part, dict) and part.get("type") == "output_text":
                chunks.append(str(part.get("text", "")))
    return "".join(chunks)


def _tool_calls(response: dict[str, Any]) -> list[dict[str, Any]]:
    calls = []
    for item in response.get("output") or []:
        if not isinstance(item, dict) or item.get("type") != "function_call":
            continue
        calls.append(
            {
                "id": item.get("call_id") or item.get("id") or "",
                "type": "function",
                "function": {
                    "name": item.get("name") or "",
                    "arguments": item.get("arguments") or "{}",
                },
            }
        )
    return calls


def _usage(response: dict[str, Any]) -> dict[str, int] | None:
    usage = response.get("usage")
    if not isinstance(usage, dict):
        return None
    prompt = int(usage.get("input_tokens") or 0)
    completion = int(usage.get("output_tokens") or 0)
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": int(usage.get("total_tokens") or prompt + completion),
    }


def responses_to_chat_completion(response: dict[str, Any]) -> dict[str, Any]:
    """Responses API response body -> Chat Completions response body."""
    tool_calls = _tool_calls(response)
    if tool_calls:
        finish_reason = "tool_calls"
    elif response.get("status") == "incomplete":
        finish_reason = "length"
    else:
        finish_reason = "stop"

    message: dict[str, Any] = {"role": "assistant", "content": _output_text(response) or None}
    if tool_calls:
        message["tool_calls"] = tool_calls

    payload: dict[str, Any] = {
        "id": response.get("id") or f"chatcmpl-{int(time.time())}",
        "object": "chat.completion",
        "created": int(response.get("created_at") or time.time()),
        "model": response.get("model") or "",
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason, "logprobs": None}],
    }
    usage = _usage(response)
    if usage:
        payload["usage"] = usage
    return payload


class ResponsesStreamTranslator:
    """SSE byte filter: Responses events in, Chat Completions chunks out."""

    def __init__(self) -> None:
        self._buffer = ""
        self._id = f"chatcmpl-{int(time.time())}"
        self._created = int(time.time())
        self._model = ""
        self._started = False
        self._finish_reason: str | None = None
        self._tool_index = -1
        self._call_index: dict[str, int] = {}
        self.input_tokens: int | None = None
        self.output_tokens: int | None = None
        self.error_message = ""
        self.done = False

    def feed(self, chunk: bytes) -> bytes:
        try:
            self._buffer += chunk.decode("utf-8", errors="replace")
        except Exception:  # pragma: no cover
            return b""
        out: list[bytes] = []
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            out.extend(self._handle_line(line))
        return b"".join(out)

    def close(self) -> bytes:
        out: list[bytes] = []
        if self._buffer:
            out.extend(self._handle_line(self._buffer))
            self._buffer = ""
        if not self.done:
            out.append(self._chunk({}, finish_reason=self._finish_reason or "stop"))
            out.append(DONE)
            self.done = True
        return b"".join(out)

    # -- internals ---------------------------------------------------------
    def _chunk(self, delta: dict[str, Any], finish_reason: str | None = None) -> bytes:
        payload = {
            "id": self._id,
            "object": "chat.completion.chunk",
            "created": self._created,
            "model": self._model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason, "logprobs": None}],
        }
        return f"data: {json.dumps(payload)}\n\n".encode()

    def _start(self) -> list[bytes]:
        if self._started:
            return []
        self._started = True
        return [self._chunk({"role": "assistant", "content": ""})]

    def _handle_line(self, line: str) -> list[bytes]:
        line = line.strip()
        if not line.startswith("data:"):
            return []
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            return []
        try:
            event = json.loads(payload)
        except ValueError:
            return []
        if not isinstance(event, dict):
            return []
        try:
            return self._handle_event(event)
        except Exception:  # pragma: no cover - defensive
            logger.debug("stream translation skipped an event", exc_info=True)
            return []

    def _handle_event(self, event: dict[str, Any]) -> list[bytes]:
        event_type = event.get("type") or ""
        out: list[bytes] = []

        if event_type == "response.created":
            response = event.get("response") or {}
            self._id = response.get("id") or self._id
            self._created = int(response.get("created_at") or self._created)
            self._model = response.get("model") or self._model
            return self._start()

        if event_type == "response.output_text.delta":
            delta = event.get("delta")
            if not delta:
                return []
            out.extend(self._start())
            out.append(self._chunk({"content": str(delta)}))
            return out

        if event_type == "response.output_item.added":
            item = event.get("item") or {}
            if item.get("type") == "function_call":
                self._tool_index += 1
                call_id = item.get("call_id") or item.get("id") or ""
                self._call_index[call_id] = self._tool_index
                out.extend(self._start())
                out.append(
                    self._chunk(
                        {
                            "tool_calls": [
                                {
                                    "index": self._tool_index,
                                    "id": call_id,
                                    "type": "function",
                                    "function": {"name": item.get("name") or "", "arguments": ""},
                                }
                            ]
                        }
                    )
                )
            return out

        if event_type == "response.function_call_arguments.delta":
            index = self._call_index.get(event.get("item_id") or "", self._tool_index)
            out.extend(self._start())
            out.append(
                self._chunk(
                    {
                        "tool_calls": [
                            {
                                "index": max(index, 0),
                                "function": {"arguments": str(event.get("delta") or "")},
                            }
                        ]
                    }
                )
            )
            return out

        if event_type == "response.completed":
            response = event.get("response") or {}
            usage = _usage(response)
            if usage:
                self.input_tokens = usage["prompt_tokens"]
                self.output_tokens = usage["completion_tokens"]
            self._finish_reason = "tool_calls" if _tool_calls(response) else "stop"
            out.extend(self._start())
            out.append(self._chunk({}, finish_reason=self._finish_reason))
            if usage:
                out.append(self._usage_chunk(usage))
            out.append(DONE)
            self.done = True
            return out

        if event_type in {"error", "response.failed"}:
            error = event.get("error") or (event.get("response") or {}).get("error") or {}
            message = str(error.get("message") or "upstream error") if isinstance(error, dict) else "upstream error"
            self.error_message = message[:255]
            out.extend(self._start())
            out.append(self._chunk({"content": ""}, finish_reason="stop"))
            out.append(f"data: {json.dumps({'error': {'message': message, 'type': 'server_error'}})}\n\n".encode())
            out.append(DONE)
            self.done = True
            return out

        return out

    def _usage_chunk(self, usage: dict[str, int]) -> bytes:
        payload = {
            "id": self._id,
            "object": "chat.completion.chunk",
            "created": self._created,
            "model": self._model,
            "choices": [],
            "usage": usage,
        }
        return f"data: {json.dumps(payload)}\n\n".encode()