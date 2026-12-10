"""Endpoints must work when Django serves them through ASGI.

A sync view running under ASGI executes inside asgiref's thread-sensitive executor. Any
nested ``sync_to_async`` in that call path raises
``RuntimeError: You cannot submit onto CurrentThreadExecutor from its own thread``, and
the plain test client never exercises that path. These tests drive the real ASGI stack.
"""

from __future__ import annotations

import asyncio

import pytest
from django.test import AsyncClient

from apps.gateway.tests.conftest import anthropic_message_response

pytestmark = pytest.mark.django_db(transaction=True)


def asgi_post(url: str, headers: dict[str, str]):
    async def run():
        client = AsyncClient()
        return await client.post(url, data="{}", content_type="application/json", headers=headers)

    return asyncio.run(run())


def test_probe_limits_over_asgi(settings, make_account, upstream_mock):
    settings.GATEWAY_ADMIN_API_TOKEN = "asgi-token"
    make_account()
    upstream_mock.add("/v1/messages", payload=anthropic_message_response())

    response = asgi_post(
        "/admin/api/analysis/probe-limits/", {"X-Admin-Token": "asgi-token"}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["probed"] == 1
    assert body["snapshot_rows"] == 1


def test_account_probe_over_asgi(settings, make_account, upstream_mock):
    account = make_account()
    settings.GATEWAY_ADMIN_API_TOKEN = "asgi-token"
    upstream_mock.add("/v1/messages", payload=anthropic_message_response())

    response = asgi_post(
        f"/admin/api/accounts/{account.id}/probe/", {"X-Admin-Token": "asgi-token"}
    )

    assert response.status_code == 200
    assert response.json()["results"][0]["ok"] is True