"""The management API must not let a page on another site write to the gateway.

The bug behind these tests: the API accepts a Django session (the console) or an
``X-Admin-Token`` header (automation), and the views were marked ``csrf_exempt`` so the
token caller was not turned away by Django's CSRF check. That exemption covered the
session caller too, so the operator's session cookie became a way to write without a CSRF
token: another site could make the operator's browser create accounts, change the routing
strategy or mint client keys.
"""

from __future__ import annotations

import json

import pytest
from django.contrib.auth.models import User
from django.test import Client


@pytest.fixture
def strict_client():
    """A client that enforces CSRF, which Django's own test client does not."""
    return Client(enforce_csrf_checks=True)


@pytest.fixture
def operator(strict_client, db):
    user = User.objects.create_user("operator", password="pw-for-tests")
    strict_client.force_login(user)
    return strict_client


def test_a_session_write_without_a_csrf_token_is_refused(operator, db):
    """The console's own cookie must not be enough to write."""
    response = operator.post(
        "/admin/api/client-keys/",
        data=json.dumps({"name": "cross-site"}),
        content_type="application/json",
    )

    assert response.status_code == 403


def test_a_session_write_without_a_csrf_token_cannot_change_the_routing(operator, db):
    response = operator.post(
        "/admin/api/routing/",
        data=json.dumps({"strategy": "round_robin"}),
        content_type="application/json",
    )

    assert response.status_code == 403


def test_the_admin_token_still_writes_without_a_csrf_token(strict_client, db, settings):
    """The token is a header the browser never sends on its own, so it stays exempt."""
    settings.GATEWAY_ADMIN_API_TOKEN = "ops-token"

    response = strict_client.post(
        "/admin/api/routing/",
        data=json.dumps({"strategy": "round_robin"}),
        content_type="application/json",
        HTTP_X_ADMIN_TOKEN="ops-token",
    )

    assert response.status_code == 200
    assert response.json()["strategy"] == "round_robin"


def test_a_session_read_is_still_allowed(strict_client, db):
    """CSRF protects writes. A read with a cookie is not a cross-site write."""
    user = User.objects.create_user("operator", password="pw-for-tests")
    strict_client.force_login(user)

    assert strict_client.get("/admin/api/accounts/").status_code == 200


def test_an_anonymous_write_is_refused(strict_client, db):
    response = strict_client.post(
        "/admin/api/accounts/",
        data=json.dumps({"name": "x", "raw_token": "sk-ant-oat01-abcdefghijklmnop-0123456789"}),
        content_type="application/json",
    )

    assert response.status_code == 401


def test_a_session_write_with_a_csrf_token_is_allowed(operator, db):
    """The console keeps working: it sends the token with every form."""
    operator.get("/routing/")
    token = operator.cookies["csrftoken"].value
    response = operator.post(
        "/admin/api/routing/",
        data=json.dumps({"strategy": "round_robin"}),
        content_type="application/json",
        HTTP_X_CSRFTOKEN=token,
    )

    assert response.status_code == 200
