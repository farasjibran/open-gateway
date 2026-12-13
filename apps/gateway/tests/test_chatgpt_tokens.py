"""ChatGPT subscription credentials: reading a Codex login and keeping it alive.

The problem these tests guard against is concrete. ``codex login`` revokes whatever is
signed in under the ``CODEX_HOME`` it uses, so logging a second account in kills the
first one with a 401. And the access token itself lives ten days, so a pasted token
dies on its own.

The gateway therefore reads the whole login file, keeps the refresh token, and renews
the access token before the upstream sees a 401.
"""

from __future__ import annotations

import base64
import json
import time

import pytest
from django.contrib.auth import get_user_model

from apps.gateway import accounts as accounts_service
from apps.gateway import chatgpt, cooldown
from apps.gateway.models import AuthType, Provider, UpstreamAccount
from apps.gateway.tests.conftest import CHATGPT_OAUTH_TOKEN, responses_api_payload


@pytest.fixture
def operator_client(client, db):
    """A logged in operator, the way the console tests do it."""
    user = get_user_model().objects.create_user("operator", password="pw-for-tests")
    client.force_login(user)
    return client

#: The issuer path the refresh posts to. The mock transport matches on it.
TOKEN_PATH = "/oauth/token"


def _jwt(claims: dict) -> str:
    """A JWT with the given claims. The signature is not checked by the gateway."""
    def part(payload: dict) -> str:
        raw = json.dumps(payload).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    return f"{part({'alg': 'RS256'})}.{part(claims)}.signature"


def _access_token(
    *,
    expires_in: int = 3600,
    account_id: str = "acct-1",
    email: str = "one@example.com",
    plan: str = "plus",
) -> str:
    now = int(time.time())
    return _jwt(
        {
            "exp": now + expires_in,
            "iat": now,
            "https://api.openai.com/auth": {
                "chatgpt_account_id": account_id,
                "chatgpt_plan_type": plan,
            },
            "https://api.openai.com/profile": {"email": email},
        }
    )


def _auth_json(
    *,
    access_token: str | None = None,
    refresh_token: str = "rt.1.the-refresh-token",
    account_id: str = "acct-1",
) -> str:
    return json.dumps(
        {
            "auth_mode": "chatgpt",
            "tokens": {
                "id_token": _jwt({"https://api.openai.com/auth": {}}),
                "access_token": access_token or _access_token(account_id=account_id),
                "refresh_token": refresh_token,
                "account_id": account_id,
            },
            "last_refresh": "2026-12-10T17:59:17.090294Z",
        }
    )


# --- reading a Codex login -------------------------------------------------


def test_a_codex_login_file_yields_the_tokens_and_the_account():
    login = chatgpt.parse_codex_auth(json.loads(_auth_json()))

    assert login.refresh_token == "rt.1.the-refresh-token"
    assert login.account_id == "acct-1"
    assert login.email == "one@example.com"
    assert login.plan_type == "plus"
    assert login.expires_at is not None


def test_a_file_without_tokens_is_refused_with_a_readable_reason():
    with pytest.raises(chatgpt.ChatGPTAuthError) as caught:
        chatgpt.parse_codex_auth({"auth_mode": "chatgpt"})

    assert "tokens" in str(caught.value)


def test_a_token_that_is_not_a_jwt_still_reads():
    """A subscription token is a JWT, but the gateway must not crash on one that is not."""
    login = chatgpt.parse_codex_auth(
        {"tokens": {"access_token": "not-a-jwt", "refresh_token": "rt"}}
    )

    assert login.access_token == "not-a-jwt"
    assert login.email == ""


def test_the_workspace_id_falls_back_to_the_token_claim():
    """The file's account_id is the workspace; the token claim is the same account."""
    document = json.loads(_auth_json())
    document["tokens"]["account_id"] = ""
    login = chatgpt.parse_codex_auth(document)

    assert login.account_id == "acct-1"


# --- the refresh request ----------------------------------------------------


def test_the_refresh_request_uses_the_shape_the_issuer_expects():
    body = chatgpt.refresh_request_body("rt.1.the-refresh-token")

    assert body == {
        "grant_type": "refresh_token",
        "client_id": "app_EMoamEEZ73f0CkXaXp7hrann",
        "refresh_token": "rt.1.the-refresh-token",
    }


def test_a_refresh_posts_json_to_the_issuer(upstream_mock):
    upstream_mock.add(TOKEN_PATH, payload={"access_token": _access_token()})

    async def run():
        return await chatgpt.refresh_access_token("rt.1.the-refresh-token")

    result = asyncio_run(run())

    assert result.access_token
    request = upstream_mock.last_request()
    assert request.method == "POST"
    assert request.headers["content-type"] == "application/json"
    assert json.loads(request.content.decode())["grant_type"] == "refresh_token"


def test_a_refusal_names_the_reason_without_echoing_the_token(upstream_mock):
    upstream_mock.add(
        TOKEN_PATH,
        status=400,
        payload={
            "error": {
                "message": "Invalid refresh token.",
                "code": "refresh_token_invalidated",
            }
        },
    )

    async def run():
        return await chatgpt.refresh_access_token("rt.1.the-refresh-token")

    with pytest.raises(chatgpt.ChatGPTAuthError) as caught:
        asyncio_run(run())

    detail = str(caught.value)
    assert "Invalid refresh token." in detail
    assert "rt.1.the-refresh-token" not in detail


def test_a_revoked_grant_is_recognised_as_final():
    assert chatgpt.is_revoked("refresh_token_invalidated")
    assert chatgpt.is_revoked("invalid_grant")
    assert not chatgpt.is_revoked("could not reach the issuer")


# --- the account row --------------------------------------------------------


def test_adding_an_account_stores_the_refresh_token_encrypted(db, make_account):
    account = accounts_service.create_account(
        name="chatgpt-one",
        raw_token=CHATGPT_OAUTH_TOKEN,
        provider=Provider.OPENAI,
        auth_type=AuthType.CHATGPT_OAUTH,
        refresh_token="rt.1.the-refresh-token",
    )

    assert account.encrypted_refresh_token
    assert "rt.1.the-refresh-token" not in account.encrypted_refresh_token
    assert account.encrypted_refresh_token != "rt.1.the-refresh-token"


def test_the_account_row_records_what_the_token_says_about_the_account(db):
    account = accounts_service.create_account(
        name="chatgpt-one",
        raw_token=_access_token(account_id="acct-9", email="two@example.com", plan="pro"),
        provider=Provider.OPENAI,
        auth_type=AuthType.CHATGPT_OAUTH,
    )

    assert account.chatgpt_account_id == "acct-9"
    assert account.chatgpt_email == "two@example.com"
    assert account.chatgpt_plan_type == "pro"
    assert account.token_expires_at is not None


def test_an_anthropic_account_records_no_chatgpt_metadata(db, make_account):
    account = make_account(provider="anthropic")

    assert account.chatgpt_email == ""
    assert account.chatgpt_account_id == ""
    assert account.token_expires_at is None


def test_rotating_the_token_replaces_the_refresh_token(db, make_account):
    account = make_account(provider="openai", raw_token=CHATGPT_OAUTH_TOKEN)
    accounts_service.update_account(account, refresh_token="rt.1.a-new-one")

    account.refresh_from_db()
    assert accounts_service.stored_refresh_token(account) == "rt.1.a-new-one"


# --- the relay --------------------------------------------------------------


def test_a_401_refreshes_the_token_and_retries(client, auth_header, upstream_mock, make_account):
    """The 401 of an expired access token is answered with a refresh, not a park."""
    accounts_service.create_account(
        name="chatgpt-one",
        raw_token=CHATGPT_OAUTH_TOKEN,
        provider=Provider.OPENAI,
        auth_type=AuthType.CHATGPT_OAUTH,
        refresh_token="rt.1.the-refresh-token",
    )
    fresh_token = _access_token()
    upstream_mock.add(
        "/backend-api/codex/responses",
        status=401,
        payload={"error": {"message": "Could not parse your authentication token."}},
    )
    upstream_mock.add(TOKEN_PATH, payload={"access_token": fresh_token})
    upstream_mock.add("/backend-api/codex/responses", payload=responses_api_payload())

    response = client.post(
        "/api/v1/responses",
        data=json.dumps({"model": "gpt-5-codex", "input": [{"role": "user", "content": "hi"}]}),
        content_type="application/json",
        **auth_header,
    )

    assert response.status_code == 200
    assert response.json()["output"][0]["content"][0]["text"] == "hello from codex"

    # The retry carried the refreshed token, not the expired one.
    relayed = [r for r in upstream_mock.requests if r.url.path.endswith("/codex/responses")]
    assert relayed[-1].headers["authorization"] == f"Bearer {fresh_token}"


def test_a_401_that_cannot_be_refreshed_pauses_the_account(
    client, auth_header, upstream_mock, make_account
):
    """A refresh the issuer refuses is final, so the account is parked as before."""
    accounts_service.create_account(
        name="chatgpt-one",
        raw_token=CHATGPT_OAUTH_TOKEN,
        provider=Provider.OPENAI,
        auth_type=AuthType.CHATGPT_OAUTH,
        refresh_token="rt.1.revoked",
    )
    upstream_mock.add(
        "/backend-api/codex/responses",
        status=401,
        payload={"error": {"message": "Could not parse your authentication token."}},
        repeat=True,
    )
    upstream_mock.add(
        TOKEN_PATH,
        status=400,
        payload={"error": {"message": "revoked", "code": "refresh_token_invalidated"}},
        repeat=True,
    )
    response = client.post(
        "/api/v1/responses",
        data=json.dumps({"model": "gpt-5-codex", "input": [{"role": "user", "content": "hi"}]}),
        content_type="application/json",
        **auth_header,
    )

    assert response.status_code == 401
    account = UpstreamAccount.objects.get()
    assert cooldown.until(account.token_fingerprint) > 0


def test_a_refresh_that_succeeds_but_the_new_token_is_refused_parks_the_account(
    client, auth_header, upstream_mock, make_account
):
    """One refresh, one retry. A second 401 is final, so the retry must not loop."""
    accounts_service.create_account(
        name="chatgpt-one",
        raw_token=CHATGPT_OAUTH_TOKEN,
        provider=Provider.OPENAI,
        auth_type=AuthType.CHATGPT_OAUTH,
        refresh_token="rt.1.the-refresh-token",
    )
    upstream_mock.add(
        "/backend-api/codex/responses",
        status=401,
        payload={"error": {"message": "Could not parse your authentication token."}},
        repeat=True,
    )
    upstream_mock.add(TOKEN_PATH, payload={"access_token": _access_token()}, repeat=True)

    response = client.post(
        "/api/v1/responses",
        data=json.dumps({"model": "gpt-5-codex", "input": [{"role": "user", "content": "hi"}]}),
        content_type="application/json",
        **auth_header,
    )

    assert response.status_code == 401
    # Exactly one refresh, not one per attempt.
    assert len([r for r in upstream_mock.requests if r.url.path == TOKEN_PATH]) == 1
    account = UpstreamAccount.objects.get()
    assert cooldown.until(account.token_fingerprint) > 0


def test_an_account_without_a_refresh_token_is_not_retried(
    client, auth_header, upstream_mock, make_account
):
    """Without a refresh token a 401 is final, so there is nothing to retry."""
    make_account(provider="openai", name="chatgpt-one", raw_token=CHATGPT_OAUTH_TOKEN)
    upstream_mock.add(
        "/backend-api/codex/responses",
        status=401,
        payload={"error": {"message": "Could not parse your authentication token."}},
        repeat=True,
    )

    response = client.post(
        "/api/v1/responses",
        data=json.dumps({"model": "gpt-5-codex", "input": [{"role": "user", "content": "hi"}]}),
        content_type="application/json",
        **auth_header,
    )

    assert response.status_code == 401
    token_requests = [r for r in upstream_mock.requests if r.url.path == TOKEN_PATH]
    assert not token_requests


def test_an_anthropic_401_is_never_refreshed(client, auth_header, upstream_mock, make_account):
    """Only the ChatGPT pool has a refresh token. A Claude 401 is a dead credential."""
    make_account(provider="anthropic", raw_token="sk-ant-oat01-abcdefghijklmnop-0123456789")
    upstream_mock.add(
        "/v1/messages",
        status=401,
        payload={"error": {"type": "authentication_error", "message": "invalid"}},
        repeat=True,
    )

    response = client.post(
        "/api/v1/messages",
        data=json.dumps({"model": "claude-haiku-4-5", "max_tokens": 16, "messages": []}),
        content_type="application/json",
        **auth_header,
    )

    assert response.status_code == 401
    assert not [r for r in upstream_mock.requests if r.url.path == TOKEN_PATH]


# --- the scheduled refresh --------------------------------------------------


def test_the_scheduled_refresh_renews_a_token_that_is_about_to_expire(db, make_account):
    from datetime import UTC, datetime, timedelta

    from apps.gateway.management.commands.refresh_chatgpt_tokens import _needs_refresh

    account = accounts_service.create_account(
        name="chatgpt-one",
        raw_token=CHATGPT_OAUTH_TOKEN,
        provider=Provider.OPENAI,
        auth_type=AuthType.CHATGPT_OAUTH,
        refresh_token="rt.1.the-refresh-token",
    )
    # A token that expired an hour ago is due for a refresh.
    account.token_expires_at = datetime.now(UTC) - timedelta(hours=1)
    account.save(update_fields=["token_expires_at"])

    assert _needs_refresh(account, time.time())


def test_the_scheduled_refresh_leaves_a_healthy_token_alone(db, make_account):
    from apps.gateway.management.commands.refresh_chatgpt_tokens import _needs_refresh

    account = accounts_service.create_account(
        name="chatgpt-one",
        raw_token=_access_token(expires_in=3600),
        provider=Provider.OPENAI,
        auth_type=AuthType.CHATGPT_OAUTH,
        refresh_token="rt.1.the-refresh-token",
    )

    assert not _needs_refresh(account, time.time())


def test_a_token_with_an_unknown_expiry_is_refreshed(db, make_account):
    """A token that is not a JWT has no known expiry, so it is renewed to find out."""
    from apps.gateway.management.commands.refresh_chatgpt_tokens import _needs_refresh

    account = accounts_service.create_account(
        name="chatgpt-one",
        raw_token=CHATGPT_OAUTH_TOKEN,
        provider=Provider.OPENAI,
        auth_type=AuthType.CHATGPT_OAUTH,
        refresh_token="rt.1.the-refresh-token",
    )

    assert _needs_refresh(account, time.time())


def test_an_account_without_a_refresh_token_is_never_scheduled(db, make_account):
    from apps.gateway.management.commands.refresh_chatgpt_tokens import _needs_refresh

    account = make_account(provider="openai", name="chatgpt-one", raw_token=CHATGPT_OAUTH_TOKEN)

    assert not _needs_refresh(account, time.time())


# --- the console ------------------------------------------------------------


def test_the_console_accepts_a_pasted_codex_login(operator_client, db):
    """The whole auth.json is pasted, so the refresh token comes with it."""
    response = operator_client.post(
        "/accounts/",
        data={
            "provider": "openai",
            "name": "chatgpt-one",
            "auth_type": "chatgpt_oauth",
            "codex_auth_json": _auth_json(),
            "weight": "1",
            "priority": "100",
            "is_active": "on",
        },
    )

    assert response.status_code == 302
    account = UpstreamAccount.objects.get()
    assert accounts_service.stored_refresh_token(account) == "rt.1.the-refresh-token"
    assert account.chatgpt_email == "one@example.com"


def test_the_console_refuses_a_pasted_file_that_is_not_a_codex_login(operator_client, db):
    response = operator_client.post(
        "/accounts/",
        data={
            "provider": "openai",
            "name": "chatgpt-one",
            "codex_auth_json": json.dumps({"not": "a login"}),
            "weight": "1",
        },
    )

    assert response.status_code == 200
    assert not UpstreamAccount.objects.exists()


def test_the_console_explains_the_per_account_codex_home(operator_client):
    """The reason a second login kills the first account has to be written down."""
    response = operator_client.get("/accounts/?provider=openai")

    assert response.status_code == 200
    assert b"CODEX_HOME" in response.content


def test_the_pool_drops_the_old_fingerprint_after_a_refresh(db, make_account):
    """The token changed, so the fingerprint changed. The stale cooldown must not survive."""
    account = accounts_service.create_account(
        name="chatgpt-one",
        raw_token=CHATGPT_OAUTH_TOKEN,
        provider=Provider.OPENAI,
        auth_type=AuthType.CHATGPT_OAUTH,
        refresh_token="rt.1.the-refresh-token",
    )
    old_fingerprint = account.token_fingerprint
    cooldown.mark(old_fingerprint)

    accounts_service.store_refreshed_token(account, _access_token(), refresh_token="rt.1.next")

    assert account.token_fingerprint != old_fingerprint
    assert cooldown.until(old_fingerprint) == 0


def asyncio_run(coro):
    """Run a coroutine from a synchronous test."""
    import asyncio

    return asyncio.run(coro)
