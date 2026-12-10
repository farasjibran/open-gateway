"""The JSON management API."""

from __future__ import annotations

import json

import pytest
from django.contrib.auth.models import User

from apps.gateway import cooldown, pool
from apps.gateway.models import UpstreamAccount
from apps.gateway.tests.conftest import ANTHROPIC_API_TOKEN, anthropic_message_response


@pytest.fixture
def admin_client(client, db):
    user = User.objects.create_user("operator", password="pw-for-tests", is_staff=True)
    client.force_login(user)
    return client


def post_json(client, url, payload):
    return client.post(url, data=json.dumps(payload), content_type="application/json")


def test_api_requires_authentication(client, db):
    response = client.get("/admin/api/accounts/")
    assert response.status_code == 401


def test_admin_token_grants_access(client, db, settings):
    settings.GATEWAY_ADMIN_API_TOKEN = "s3cret-token"
    response = client.get("/admin/api/accounts/", HTTP_X_ADMIN_TOKEN="s3cret-token")
    assert response.status_code == 200


def test_wrong_admin_token_is_rejected(client, db, settings):
    settings.GATEWAY_ADMIN_API_TOKEN = "s3cret-token"
    response = client.get("/admin/api/accounts/", HTTP_X_ADMIN_TOKEN="nope")
    assert response.status_code == 401


def test_account_list_never_returns_token_material(admin_client, make_account):
    make_account(name="claude-1")
    response = admin_client.get("/admin/api/accounts/")
    assert response.status_code == 200
    row = response.json()["results"][0]
    assert row["name"] == "claude-1"
    assert set(row) >= {"token_label", "token_fingerprint", "limit_status", "windows", "cooling"}
    serialised = json.dumps(row)
    assert "encrypted_token" not in serialised
    assert ANTHROPIC_API_TOKEN not in serialised


def test_create_account(admin_client, db):
    response = post_json(
        admin_client,
        "/admin/api/accounts/",
        {"name": "new-claude", "raw_token": ANTHROPIC_API_TOKEN, "provider": "anthropic"},
    )
    assert response.status_code == 201
    body = response.json()
    assert body["name"] == "new-claude"
    assert body["auth_type"] == "api_key"
    assert body["is_active"] is True
    assert UpstreamAccount.objects.count() == 1


def test_create_account_detects_oauth_from_prefix(admin_client, db):
    response = post_json(
        admin_client,
        "/admin/api/accounts/",
        {"name": "sub", "raw_token": "sk-ant-oat01-abcdefghijklmnop"},
    )
    assert response.status_code == 201
    assert response.json()["auth_type"] == "oauth"
    assert response.json()["provider"] == "anthropic"


def test_create_account_rejects_a_duplicate_token(admin_client, make_account):
    make_account(raw_token=ANTHROPIC_API_TOKEN)
    response = post_json(
        admin_client, "/admin/api/accounts/", {"name": "dup", "raw_token": ANTHROPIC_API_TOKEN}
    )
    assert response.status_code == 400
    assert "sudah terdaftar" in response.json()["error"]


def test_create_account_rejects_a_missing_token(admin_client, db):
    response = post_json(admin_client, "/admin/api/accounts/", {"name": "x"})
    assert response.status_code == 400


def test_patch_account_updates_fields(admin_client, make_account):
    account = make_account()
    response = admin_client.patch(
        f"/admin/api/accounts/{account.id}/",
        data=json.dumps({"priority": 5, "weight": 4, "is_active": False}),
        content_type="application/json",
    )
    assert response.status_code == 200
    body = response.json()
    assert body["priority"] == 5
    assert body["weight"] == 4
    assert body["is_active"] is False
    account.refresh_from_db()
    assert account.priority == 5


def test_patch_account_rotates_the_token(admin_client, make_account):
    account = make_account()
    old_fingerprint = account.token_fingerprint
    response = admin_client.patch(
        f"/admin/api/accounts/{account.id}/",
        data=json.dumps({"raw_token": "sk-ant-api03-a-brand-new-token"}),
        content_type="application/json",
    )
    assert response.status_code == 200
    account.refresh_from_db()
    assert account.token_fingerprint != old_fingerprint
    assert response.json()["token_fingerprint"] == account.token_fingerprint


def test_delete_account(admin_client, make_account):
    account = make_account()
    response = admin_client.delete(f"/admin/api/accounts/{account.id}/")
    assert response.status_code == 200
    assert UpstreamAccount.objects.count() == 0


def test_missing_account_returns_404(admin_client, db):
    response = admin_client.get("/admin/api/accounts/00000000-0000-0000-0000-000000000000/")
    assert response.status_code == 404


def test_probe_endpoint_refreshes_the_snapshot(admin_client, make_account, upstream_mock):
    account = make_account()
    upstream_mock.add(
        "/v1/messages",
        payload={"id": "msg_1"},
        headers={"anthropic-ratelimit-unified-5h-utilization": "0.61"},
    )
    response = admin_client.post(f"/admin/api/accounts/{account.id}/probe/")
    assert response.status_code == 200
    assert response.json()["results"][0]["ok"] is True
    assert response.json()["results"][0]["limit_status"] == "ok"


def test_clear_cooldown_endpoint(admin_client, make_account):
    account = make_account()
    cooldown.mark(account.token_fingerprint, headers={"retry-after": "600"})
    response = admin_client.post(f"/admin/api/accounts/{account.id}/clear-cooldown/")
    assert response.status_code == 200
    assert cooldown.until(account.token_fingerprint) == 0.0


def test_routing_get_and_patch(admin_client, make_account):
    make_account()
    pool.invalidate()
    response = admin_client.get("/admin/api/routing/")
    assert response.status_code == 200
    body = response.json()
    assert body["strategy"] == "priority_failover"
    assert body["effective"][0]["name"] == "account-1"
    assert {item["value"] for item in body["strategies"]} == {
        "priority_failover",
        "round_robin",
        "weighted_round_robin",
        "least_utilization",
        "sticky_session",
    }

    patched = admin_client.patch(
        "/admin/api/routing/",
        data=json.dumps({"strategy": "least_utilization"}),
        content_type="application/json",
    )
    assert patched.status_code == 200
    assert admin_client.get("/admin/api/routing/").json()["strategy"] == "least_utilization"


def test_routing_rejects_an_unknown_strategy(admin_client, db):
    response = admin_client.patch(
        "/admin/api/routing/", data=json.dumps({"strategy": "chaos"}), content_type="application/json"
    )
    assert response.status_code == 400


def test_client_key_creation_shows_the_raw_key_once(admin_client, db):
    response = post_json(
        admin_client, "/admin/api/client-keys/", {"name": "laptop", "owner_email": "a@b.test"}
    )
    assert response.status_code == 201
    body = response.json()
    raw_key = body.pop("raw_key")
    assert raw_key.startswith("gw_")
    assert body["token_prefix"] == raw_key[:12]

    listing = admin_client.get("/admin/api/client-keys/").json()["results"][0]
    assert "raw_key" not in listing


def test_client_key_revocation(admin_client, client_key):
    key, _ = client_key
    response = admin_client.post(f"/admin/api/client-keys/{key.id}/revoke/")
    assert response.status_code == 200
    key.refresh_from_db()
    assert key.is_active is False
    assert key.revoked_at is not None


def test_call_history_and_detail(admin_client, make_account):
    from apps.gateway.tests.test_tasks import make_call

    account = make_account()
    call = make_call(account)

    listing = admin_client.get("/admin/api/calls/")
    assert listing.status_code == 200
    assert listing.json()["total"] == 1
    assert listing.json()["results"][0]["id"] == str(call.id)

    detail = admin_client.get(f"/admin/api/calls/{call.id}/")
    assert detail.status_code == 200
    assert detail.json()["token_fingerprint"] == account.token_fingerprint


def test_call_history_filters(admin_client, make_account):
    from apps.gateway.tests.test_tasks import make_call

    account = make_account()
    make_call(account, status_code=200)
    make_call(account, status_code=500, error="boom")

    ok_only = admin_client.get("/admin/api/calls/?status=ok").json()
    assert ok_only["total"] == 1
    failed = admin_client.get("/admin/api/calls/?status=error").json()
    assert failed["total"] == 1
    searched = admin_client.get("/admin/api/calls/?q=boom").json()
    assert searched["total"] == 1


def test_analysis_overview(admin_client, make_account):
    from apps.gateway.tests.test_tasks import make_call

    account = make_account()
    make_call(account, input_tokens=100, output_tokens=200)

    response = admin_client.get("/admin/api/analysis/?days=7")
    assert response.status_code == 200
    body = response.json()
    assert body["totals"]["calls"] == 1
    assert body["totals"]["input_tokens"] == 100
    assert body["per_account"][0]["calls"] == 1
    assert body["per_model"][0]["model"] == "claude-sonnet-4-6"
    assert body["per_effort"][0]["effort"] == "high"
    assert body["accounts_active"] == 1


def test_analysis_trend_endpoints(admin_client, make_account):
    from apps.gateway.tests.test_tasks import make_call

    account = make_account()
    make_call(account)

    assert admin_client.get("/admin/api/analysis/trend-daily/").status_code == 200
    hourly = admin_client.get("/admin/api/analysis/trend-hourly/?days=1").json()
    assert hourly["notice"] == ""
    too_wide = admin_client.get("/admin/api/analysis/trend-hourly/?days=30").json()
    assert too_wide["notice"] == "too_wide"
    timeline = admin_client.get("/admin/api/analysis/token-timeline/").json()
    assert len(timeline["lanes"]) == 1
    assert admin_client.get("/admin/api/analysis/limit-trend/").status_code == 200


@pytest.mark.django_db(transaction=True)
def test_probe_limits_endpoint(admin_client, make_account, upstream_mock):
    make_account()
    upstream_mock.add("/v1/messages", payload={"id": "msg_1"})

    response = admin_client.post("/admin/api/analysis/probe-limits/")

    assert response.status_code == 200
    body = response.json()
    assert body["probed"] == 1
    assert body["snapshot_rows"] == 1


def test_invalid_json_body_returns_400(admin_client, db):
    response = admin_client.post(
        "/admin/api/accounts/", data="{nope", content_type="application/json"
    )
    assert response.status_code == 400

def test_credential_type_from_the_other_pool_is_rejected(admin_client):
    from apps.gateway.tests.conftest import CHATGPT_OAUTH_TOKEN

    response = post_json(
        admin_client,
        "/admin/api/accounts/",
        {"name": "crossed", "raw_token": CHATGPT_OAUTH_TOKEN, "provider": "anthropic"},
    )
    assert response.status_code == 400
    assert "hanya berlaku" in response.json()["error"]
    assert not UpstreamAccount.objects.exists()


def test_api_account_health_check(admin_client, make_account, upstream_mock):
    account = make_account()
    pool.invalidate()
    upstream_mock.add("/v1/messages", payload={"ok": True})

    response = admin_client.post(f"/admin/api/accounts/{account.id}/health/")

    assert response.status_code == 200
    row = response.json()["results"][0]
    assert row["health_status"] == "healthy"
    assert row["status_code"] == 200
    assert row["latency_ms"] >= 0
    account.refresh_from_db()
    assert account.health_status == "healthy"


def test_api_account_health_check_reports_a_dead_credential(
    admin_client, make_account, upstream_mock
):
    account = make_account()
    pool.invalidate()
    upstream_mock.add(
        "/v1/messages", status=401, payload={"error": {"message": "invalid x-api-key"}}
    )

    response = admin_client.post(f"/admin/api/accounts/{account.id}/health/")

    assert response.json()["results"][0]["health_status"] == "unhealthy"


def test_api_account_health_check_404s_for_a_missing_account(admin_client, db):
    response = admin_client.post(
        "/admin/api/accounts/00000000-0000-0000-0000-000000000000/health/"
    )
    assert response.status_code == 404


def test_api_health_endpoint_checks_the_whole_pool(admin_client, make_account, upstream_mock):
    make_account(name="one")
    make_account(name="two")
    pool.invalidate()
    upstream_mock.add("/v1/messages", payload={"ok": True}, repeat=True)

    response = post_json(admin_client, "/admin/api/health/", {"all": True})

    body = response.json()
    assert body["checked"] == 2
    assert body["healthy"] == 2
    assert UpstreamAccount.objects.filter(health_status="healthy").count() == 2


def test_api_health_endpoint_rejects_an_unknown_provider(admin_client, db):
    response = post_json(admin_client, "/admin/api/health/", {"provider": "gemini"})
    assert response.status_code == 400
    assert "tidak dikenal" in response.json()["error"]


def test_account_payload_carries_the_health_fields(admin_client, make_account):
    account = make_account()
    response = admin_client.get(f"/admin/api/accounts/{account.id}/")
    body = response.json()
    assert body["health_status"] == "unknown"
    assert body["health_checked_at"] is None
    assert body["health_latency_ms"] is None
