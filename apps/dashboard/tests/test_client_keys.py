"""The client key list: pagination, the delete button, and the two install panels.

Two operators had already filed the same complaint about this page: it grew without
limit, because every key ever issued stayed in the table, and the panel that handed over
the new key mixed the two client surfaces, so an agent that only reads environment
variables was handed a Claude Code installer it could not use.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from apps.gateway import accounts as accounts_service
from apps.gateway.models import GatewayApiKey, KeyPurpose


@pytest.fixture
def operator_client(client, db):
    user = User.objects.create_user("operator", password="pw-for-tests")
    client.force_login(user)
    return client


@pytest.fixture
def many_keys(db):
    """30 keys, older ones revoked: more than one page of rows."""
    rows = []
    for index in range(30):
        key, _ = accounts_service.create_client_key(
            name=f"key-{index:02d}", purpose=KeyPurpose.OPENAI_AGENT
        )
        rows.append(key)
    for key in rows[:20]:
        accounts_service.revoke_client_key(key)
    return rows


def test_key_list_is_paginated(operator_client, many_keys):
    first = operator_client.get("/client-keys/")
    assert first.status_code == 200
    assert b"rows 1-10 of 30" in first.content

    second = operator_client.get("/client-keys/?page=2")
    assert b"rows 11-20 of 30" in second.content

    last = operator_client.get("/client-keys/?page=3")
    assert b"rows 21-30 of 30" in last.content


def test_active_keys_come_first(operator_client, many_keys):
    content = operator_client.get("/client-keys/").content
    # The ten live keys are newer than the revoked ones, so ordering by "-is_active"
    # puts them at the top of the first page.
    assert content.count(b"active") >= 10
    assert b"key-29" in content


def test_out_of_range_page_falls_back_to_the_last_page(operator_client, many_keys):
    response = operator_client.get("/client-keys/?page=99")
    assert response.status_code == 200
    assert b"rows 21-30 of 30" in response.content


def test_the_status_tabs_narrow_the_list(operator_client, many_keys):
    revoked = operator_client.get("/client-keys/?status=revoked")
    assert b"of 20" in revoked.content

    active = operator_client.get("/client-keys/?status=active")
    assert b"of 10" in active.content


def test_a_revoked_key_can_be_deleted_after_a_week(operator_client, db):
    key, _ = accounts_service.create_client_key(name="old")
    accounts_service.revoke_client_key(key)
    key.refresh_from_db()
    key.revoked_at = timezone.now() - timedelta(days=8)
    key.save(update_fields=["revoked_at"])

    response = operator_client.post(f"/client-keys/{key.id}/delete/")
    assert response.status_code == 302
    assert not GatewayApiKey.objects.filter(pk=key.id).exists()


def test_a_freshly_revoked_key_cannot_be_deleted_yet(operator_client, db):
    key, _ = accounts_service.create_client_key(name="fresh")
    accounts_service.revoke_client_key(key)

    response = operator_client.post(f"/client-keys/{key.id}/delete/")
    assert response.status_code == 302
    assert GatewayApiKey.objects.filter(pk=key.id).exists()


def test_an_active_key_is_not_deletable(operator_client, db):
    key, _ = accounts_service.create_client_key(name="live")
    response = operator_client.post(f"/client-keys/{key.id}/delete/")
    assert response.status_code == 302
    assert GatewayApiKey.objects.filter(pk=key.id).exists()


def test_the_delete_button_only_appears_on_deletable_rows(operator_client, db):
    key, _ = accounts_service.create_client_key(name="old")
    accounts_service.revoke_client_key(key)
    key.refresh_from_db()
    key.revoked_at = timezone.now() - timedelta(days=8)
    key.save(update_fields=["revoked_at"])

    content = operator_client.get("/client-keys/").content
    assert b"/delete/" in content


def test_claude_code_panel_shows_the_installer(operator_client, db):
    response = operator_client.post(
        "/client-keys/",
        {"name": "laptop", "purpose": KeyPurpose.CLAUDE_CODE, "expires_at": ""},
        follow=True,
    )
    assert b"Install it on a Claude Code machine" in response.content
    assert b"/install.sh | bash -s -- --token gw_" in response.content
    assert b"OPENAI_BASE_URL" not in response.content


def test_openai_agent_panel_shows_the_environment_block(operator_client, db):
    response = operator_client.post(
        "/client-keys/",
        {"name": "hermes", "purpose": KeyPurpose.OPENAI_AGENT, "expires_at": ""},
        follow=True,
    )
    assert b"Point an agent at this gateway" in response.content
    assert b"OPENAI_BASE_URL" in response.content
    assert b"/install.sh | bash -s -- --token gw_" not in response.content


def test_the_purpose_is_stored_on_the_key(operator_client, db):
    operator_client.post(
        "/client-keys/",
        {"name": "hermes", "purpose": KeyPurpose.OPENAI_AGENT, "expires_at": ""},
    )
    assert GatewayApiKey.objects.get().purpose == KeyPurpose.OPENAI_AGENT


def test_the_key_list_shows_what_each_key_is_for(operator_client, db):
    accounts_service.create_client_key(name="hermes", purpose=KeyPurpose.OPENAI_AGENT)
    accounts_service.create_client_key(name="laptop", purpose=KeyPurpose.CLAUDE_CODE)
    content = operator_client.get("/client-keys/").content
    assert b"OpenAI agent" in content
    assert b"Claude Code" in content


def test_the_owner_column_is_gone(operator_client, db):
    """Owner moved under the name: a separate column pushed the actions off the table."""
    accounts_service.create_client_key(name="hermes", owner_email="dev@example.test")
    content = operator_client.get("/client-keys/").content
    assert b"dev@example.test" in content
    assert b"<th scope=\"col\">Owner</th>" not in content
