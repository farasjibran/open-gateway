"""One base URL for every client.

Hermes probes a base URL, then appends the path of the compatibility mode it detected. Given
``http://localhost:8000/api/v1`` it appended ``/v1/messages`` and got a 404 that looked like a
broken gateway. These tests pin the normalisation that makes any of those bases work, and
prove that a plain console path is left alone.
"""

from __future__ import annotations

import pytest

from apps.gateway.middleware import canonical_path

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        # Anthropic's own convention appended to every base a person might have typed.
        ("/v1/messages", "/api/v1/messages"),
        ("/api/v1/messages", None),
        ("/api/v1/v1/messages", "/api/v1/messages"),
        ("/v1/v1/messages", "/api/v1/messages"),
        ("/api/messages", "/api/v1/messages"),
        ("/messages", "/api/v1/messages"),
        # OpenAI's convention, with or without the version the SDK expects in the base.
        ("/chat/completions", "/api/v1/chat/completions"),
        ("/v1/chat/completions", "/api/v1/chat/completions"),
        ("/api/chat/completions", "/api/v1/chat/completions"),
        ("/api/v1/v1/chat/completions", "/api/v1/chat/completions"),
        ("/responses", "/api/v1/responses"),
        ("/v1/models", "/api/v1/models"),
        ("/api/v1/models/claude-haiku-4-5", None),
        ("/v1/models/claude-haiku-4-5", "/api/v1/models/claude-haiku-4-5"),
        ("/api/v1/v1/models/claude-haiku-4-5", "/api/v1/models/claude-haiku-4-5"),
    ],
)
def test_any_base_url_reaches_the_canonical_path(given, expected):
    assert canonical_path(given) == expected


@pytest.mark.parametrize(
    "path",
    ["/accounts/", "/client-keys/", "/api/v1/nonsense", "/health", "/install.sh", "/admin/x"],
)
def test_other_paths_are_left_alone(path):
    assert canonical_path(path) is None


@pytest.mark.parametrize(
    "url",
    [
        "/api/v1/messages",
        "/v1/messages",
        "/api/v1/v1/messages",
        "/messages",
    ],
)
def test_every_message_spelling_reaches_the_relay(client, url):
    """A 404 would be a routing bug; the relay answers an auth error."""
    response = client.post(url, data="{}", content_type="application/json")

    assert response.status_code == 401
    assert response.json()["type"] == "error"


@pytest.mark.parametrize("url", ["/chat/completions", "/v1/chat/completions", "/api/chat/completions"])
def test_every_completion_spelling_reaches_the_relay(client, url):
    response = client.post(url, data="{}", content_type="application/json")

    assert response.status_code == 401
    assert response.json()["error"]["type"] == "invalid_request_error"


def test_a_model_lookup_works_from_the_bare_suffix(client, make_account, upstream_mock):
    make_account(provider="anthropic")

    response = client.get("/models/claude-haiku-4-5")

    assert response.status_code == 200
    assert response.json()["id"] == "claude-haiku-4-5"