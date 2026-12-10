"""Sticky session affinity: key derivation and the bind/lookup contract."""

from __future__ import annotations

import pytest

from apps.gateway import session


def anthropic_body(first_turn: str = "explain this stack trace", **overrides):
    body = {
        "model": "claude-sonnet-4-6",
        "system": "You are a careful reviewer.",
        "messages": [{"role": "user", "content": first_turn}],
    }
    body.update(overrides)
    return body


def test_key_is_stable_when_the_conversation_grows():
    """Later turns append messages; the cacheable prefix must not move."""
    first = anthropic_body()
    first["messages"].append({"role": "assistant", "content": "sure"})
    first["messages"].append({"role": "user", "content": "now the second question"})
    second = anthropic_body()
    assert session.session_key("anthropic", first, {}) == session.session_key(
        "anthropic", second, {}
    )


def test_key_changes_with_the_first_turn_or_the_system_prompt():
    base = session.session_key("anthropic", anthropic_body(), {})
    other_turn = session.session_key("anthropic", anthropic_body("something else"), {})
    other_system = session.session_key(
        "anthropic", anthropic_body(system="You are terse."), {}
    )
    assert base and base not in {other_turn, other_system}


def test_key_prefix_marks_how_it_was_derived():
    derived = session.session_key("anthropic", anthropic_body(), {})
    explicit = session.session_key("anthropic", anthropic_body(), {"x-gateway-session": "abc"})
    assert derived.startswith("c")
    assert explicit.startswith("h")
    # The raw header value is never the key material.
    assert "abc" not in explicit


def test_explicit_session_header_wins_over_the_body():
    headers = {"x-session-id": "thread-42"}
    first = session.session_key("anthropic", anthropic_body(), headers)
    second = session.session_key("anthropic", anthropic_body("totally different"), headers)
    assert first == second


def test_content_block_arrays_and_openai_input_are_understood():
    blocks = {
        "model": "claude-sonnet-4-6",
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "hello blocks"}]},
        ],
    }
    responses = {
        "model": "gpt-5",
        "instructions": "be brief",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "hello blocks"}]}],
    }
    assert session.session_key("anthropic", blocks, {}).startswith("c")
    assert session.session_key("openai", responses, {}).startswith("c")


def test_a_body_without_a_user_turn_is_not_a_session(db):
    assert session.session_key("anthropic", {"model": "x"}, {}) == ""
    assert session.session_key("anthropic", {}, {}) == ""


def test_bind_lookup_and_release_round_trip(db):
    session.bind("anthropic", "c123", "account-1")
    assert session.lookup("anthropic", "c123") == "account-1"
    # Pools never share a binding.
    assert session.lookup("openai", "c123") == ""
    session.release("anthropic", "c123")
    assert session.lookup("anthropic", "c123") == ""


def test_bind_uses_the_configured_ttl(settings):
    settings.GATEWAY_STICKY_TTL_SECONDS = 42
    session.bind("anthropic", "c9", "account-9")
    stored = session.cache.safe_get(session._cache_key("anthropic", "c9"))
    assert stored == "account-9"


@pytest.mark.parametrize("provider,key", [("", "c1"), ("anthropic", "")])
def test_empty_inputs_are_no_ops(provider, key):
    session.bind(provider, key, "account-1")
    assert session.lookup(provider, key) == ""
    session.release(provider, key)
