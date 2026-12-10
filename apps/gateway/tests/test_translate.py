"""Chat Completions <-> Responses API translation."""

from __future__ import annotations

import json

from apps.gateway import translate


def chat_request(**overrides):
    body = {
        "model": "gpt-5-codex",
        "messages": [
            {"role": "system", "content": "be brief"},
            {"role": "user", "content": "ping"},
            {"role": "assistant", "content": "pong"},
            {"role": "user", "content": [{"type": "text", "text": "again"}]},
        ],
        "max_tokens": 128,
        "temperature": 0.2,
        "stream": True,
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "lookup",
                    "description": "look something up",
                    "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
                },
            },
            {"type": "not_a_function"},
        ],
        "tool_choice": {"type": "function", "function": {"name": "lookup"}},
    }
    body.update(overrides)
    return body


def test_system_messages_become_instructions():
    payload = translate.to_responses_request(chat_request())
    assert payload["instructions"] == "be brief"


def test_messages_become_input_items():
    payload = translate.to_responses_request(chat_request())
    roles = [item.get("role") for item in payload["input"] if item.get("type") is None]
    assert roles == ["user", "assistant", "user"]
    assert payload["input"][0]["content"] == [{"type": "input_text", "text": "ping"}]
    assert payload["input"][1]["content"] == [{"type": "output_text", "text": "pong"}]


def test_max_tokens_and_sampling_are_mapped():
    payload = translate.to_responses_request(chat_request())
    assert payload["max_output_tokens"] == 128
    assert payload["temperature"] == 0.2
    assert payload["stream"] is True


def test_max_completion_tokens_takes_precedence():
    payload = translate.to_responses_request(
        chat_request(max_tokens=1, max_completion_tokens=999)
    )
    assert payload["max_output_tokens"] == 999


def test_tools_are_converted_and_non_function_tools_dropped():
    payload = translate.to_responses_request(chat_request())
    assert len(payload["tools"]) == 1
    tool = payload["tools"][0]
    assert tool["type"] == "function"
    assert tool["name"] == "lookup"
    assert tool["parameters"]["properties"]["q"]["type"] == "string"
    assert payload["tool_choice"] == {"type": "function", "name": "lookup"}


def test_tool_messages_become_function_call_output():
    payload = translate.to_responses_request(
        chat_request(
            messages=[
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {"id": "call_1", "function": {"name": "lookup", "arguments": '{"q":"x"}'}}
                    ],
                },
                {"role": "tool", "tool_call_id": "call_1", "content": "42"},
            ],
            tools=None,
            tool_choice=None,
        )
    )
    assert payload["input"][0]["type"] == "function_call"
    assert payload["input"][0]["call_id"] == "call_1"
    assert payload["input"][1] == {
        "type": "function_call_output",
        "call_id": "call_1",
        "output": "42",
    }


def test_image_parts_survive_the_round_trip():
    payload = translate.to_responses_request(
        chat_request(
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "what is this"},
                        {"type": "image_url", "image_url": {"url": "https://example.test/a.png"}},
                    ],
                }
            ],
            tools=None,
            tool_choice=None,
        )
    )
    assert payload["input"][0]["content"][0] == {"type": "input_text", "text": "what is this"}
    assert payload["input"][0]["content"][1] == {
        "type": "input_image",
        "image_url": "https://example.test/a.png",
    }


def test_responses_body_becomes_a_chat_completion():
    body = {
        "id": "resp_1",
        "created_at": 1733580000,
        "model": "gpt-5-codex",
        "status": "completed",
        "output": [
            {
                "type": "message",
                "content": [
                    {"type": "output_text", "text": "hello "},
                    {"type": "output_text", "text": "world"},
                ],
            }
        ],
        "usage": {"input_tokens": 9, "output_tokens": 13, "total_tokens": 22},
    }
    result = translate.responses_to_chat_completion(body)
    assert result["object"] == "chat.completion"
    assert result["id"] == "resp_1"
    assert result["created"] == 1733580000
    assert result["choices"][0]["message"]["content"] == "hello world"
    assert result["choices"][0]["finish_reason"] == "stop"
    assert result["usage"] == {"prompt_tokens": 9, "completion_tokens": 13, "total_tokens": 22}


def test_function_calls_become_tool_calls_with_a_tool_finish_reason():
    body = {
        "id": "resp_2",
        "status": "completed",
        "output": [
            {
                "type": "function_call",
                "call_id": "call_9",
                "name": "lookup",
                "arguments": '{"q":"x"}',
            }
        ],
    }
    result = translate.responses_to_chat_completion(body)
    message = result["choices"][0]["message"]
    assert result["choices"][0]["finish_reason"] == "tool_calls"
    assert message["content"] is None
    assert message["tool_calls"][0]["id"] == "call_9"
    assert message["tool_calls"][0]["function"]["name"] == "lookup"


def test_incomplete_response_reports_a_length_finish_reason():
    result = translate.responses_to_chat_completion({"status": "incomplete", "output": []})
    assert result["choices"][0]["finish_reason"] == "length"


def sse(*events) -> bytes:
    return b"".join(
        f"data: {json.dumps({'type': name, **payload})}\n\n".encode() for name, payload in events
    )


def test_stream_translation_emits_chat_chunks_and_done():
    translator = translate.ResponsesStreamTranslator()
    out = translator.feed(
        sse(
            ("response.created", {"response": {"id": "resp_1", "model": "gpt-5-codex"}}),
            ("response.output_text.delta", {"delta": "he"}),
            ("response.output_text.delta", {"delta": "llo"}),
            ("response.completed", {"response": {"usage": {"input_tokens": 3, "output_tokens": 4}}}),
        )
    )
    assert b"data: [DONE]" in out
    assert out.count(b"chat.completion.chunk") >= 4
    assert b'"content": "he"' in out
    assert b'"finish_reason": "stop"' in out
    assert translator.input_tokens == 3
    assert translator.output_tokens == 4


def test_stream_translation_handles_partial_chunks():
    translator = translate.ResponsesStreamTranslator()
    frame = sse(("response.output_text.delta", {"delta": "x"}))
    first = translator.feed(frame[:20])
    second = translator.feed(frame[20:])
    assert b'"content": "x"' in (first + second)
    assert translator.feed(b"") == b""


def test_stream_translation_reports_tool_calls():
    translator = translate.ResponsesStreamTranslator()
    out = translator.feed(
        sse(
            ("response.output_item.added", {"item": {"type": "function_call", "call_id": "c1", "name": "lookup"}}),
            ("response.function_call_arguments.delta", {"item_id": "c1", "delta": '{"q"'}),
            ("response.function_call_arguments.delta", {"item_id": "c1", "delta": ':"x"}'}),
            ("response.completed", {"response": {"output": [{"type": "function_call"}]}}),
        )
    )
    assert b'"tool_calls"' in out
    assert b'"name": "lookup"' in out
    assert b"finish_reason" in out and b'"tool_calls"' in out


def test_stream_translation_surfaces_upstream_failure():
    translator = translate.ResponsesStreamTranslator()
    out = translator.feed(sse(("response.failed", {"response": {"error": {"message": "boom"}}})))
    assert b"boom" in out
    assert translator.error_message == "boom"
    assert b"data: [DONE]" in out


def test_stream_close_flushes_a_pending_finish():
    translator = translate.ResponsesStreamTranslator()
    translator.feed(sse(("response.output_text.delta", {"delta": "x"})))
    tail = translator.close()
    assert b"[DONE]" in tail
    # Closing twice must not emit a second DONE frame.
    assert translator.close() == b""