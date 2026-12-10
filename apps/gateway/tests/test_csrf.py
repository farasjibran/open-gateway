"""Proxy endpoints must work for non-browser clients.

Django's test client disables CSRF checks by default, which is exactly how a
session-less SDK call could pass in tests and fail in production. These tests turn the
checks on.
"""

from __future__ import annotations

import json

import pytest
from django.test import Client

from apps.gateway.tests.conftest import anthropic_message_response, openai_chat_response


@pytest.fixture
def strict_client():
    return Client(enforce_csrf_checks=True)


def test_messages_proxy_is_csrf_exempt(strict_client, client_key, make_account, upstream_mock):
    _, raw_key = client_key
    make_account()
    upstream_mock.add("/v1/messages", payload=anthropic_message_response())

    response = strict_client.post(
        "/api/v1/messages",
        data=json.dumps({"model": "claude-sonnet-4-6", "messages": []}),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw_key}",
    )

    assert response.status_code == 200
    assert response.json()["content"][0]["text"] == "hello"


def test_openai_proxy_is_csrf_exempt(strict_client, client_key, make_account, upstream_mock):
    _, raw_key = client_key
    make_account(provider="openai")
    upstream_mock.add("/v1/chat/completions", payload=openai_chat_response())

    response = strict_client.post(
        "/api/v1/chat/completions",
        data=json.dumps({"model": "gpt-4o-mini", "messages": []}),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw_key}",
    )

    assert response.status_code == 200


def test_management_api_is_csrf_exempt_with_the_admin_token(
    strict_client, db, settings, make_account
):
    settings.GATEWAY_ADMIN_API_TOKEN = "ops-token"
    make_account()

    response = strict_client.post(
        "/admin/api/routing/",
        data=json.dumps({"strategy": "round_robin"}),
        content_type="application/json",
        HTTP_X_ADMIN_TOKEN="ops-token",
    )

    assert response.status_code == 200
    assert response.json()["strategy"] == "round_robin"


def test_console_forms_still_require_csrf(strict_client, db):
    """The operator console keeps real CSRF protection."""
    from django.contrib.auth.models import User

    user = User.objects.create_user("operator", password="pw-for-tests")
    strict_client.force_login(user)
    response = strict_client.post("/routing/", {"strategy": "round_robin"})
    assert response.status_code == 403