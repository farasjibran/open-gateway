"""The public model listing, which must reflect the provider, not our guesses.

The bug behind these tests: the list was assembled from the settings defaults plus whatever
had been probed, so a client received ids like ``claude-haiku-4-5`` that no credential in the
pool was necessarily entitled to, all stamped with the same ``created`` second. A model id is
only worth advertising if the provider listed it for a key we hold.
"""

from __future__ import annotations

from apps.gateway import cache, entitlement, pool
from apps.gateway.models import Provider, ProxyCall
from apps.gateway.tests.conftest import CHATGPT_OAUTH_TOKEN

LIST_URL = "/api/v1/models"


def ids(response) -> list[str]:
    return [entry["id"] for entry in response.json()["data"]]


def entry(response, model: str) -> dict:
    return next(item for item in response.json()["data"] if item["id"] == model)


def test_the_list_comes_from_the_provider_catalogs(client, make_account, upstream_mock):
    make_account(provider="anthropic")
    make_account(provider="openai")

    response = client.get(LIST_URL)

    assert response.status_code == 200
    body = response.json()
    assert body["object"] == "list"
    assert body["has_more"] is False
    assert body["first_id"] == body["data"][0]["id"]
    assert body["last_id"] == body["data"][-1]["id"]

    # Both provider catalogs were asked with the stored token.
    asked = {(request.url.host, request.url.path) for request in upstream_mock.requests}
    assert ("api.anthropic.com", "/v1/models") in asked
    assert ("api.openai.com", "/v1/models") in asked

    models = ids(response)
    assert "claude-haiku-4-5" in models
    assert "gpt-5-mini" in models
    # Dropped: deprecated on Anthropic, an embedding model on OpenAI.
    assert "claude-3-haiku-20240307" not in models
    assert "text-embedding-3-small" not in models
    assert entry(response, "claude-haiku-4-5")["owned_by"] == "anthropic"
    assert entry(response, "gpt-5-mini")["owned_by"] == "openai"
    assert {item["source"] for item in body["data"]} == {"catalog"}


def test_a_configured_default_is_not_advertised_when_the_catalog_answers(
    client, make_account, upstream_mock, settings
):
    """A settings guess is not evidence: an account may not be entitled to it."""
    settings.GATEWAY_PROBE_MODEL_ANTHROPIC = "claude-not-in-any-catalog"
    make_account(provider="anthropic")

    response = client.get(LIST_URL)

    assert "claude-not-in-any-catalog" not in ids(response)


def test_anthropic_metadata_survives_the_round_trip(client, make_account, upstream_mock):
    make_account(provider="anthropic")
    upstream_mock.add(
        "/v1/models",
        method="GET",
        payload={
            "data": [
                {
                    "id": "claude-haiku-4-5",
                    "display_name": "Claude Haiku 4.5",
                    "created_at": "2026-01-02T03:04:05Z",
                }
            ]
        },
        repeat=True,
    )

    anthropic = entry(client.get(LIST_URL), "claude-haiku-4-5")

    assert anthropic["display_name"] == "Claude Haiku 4.5"
    assert anthropic["created_at"] == "2026-01-02T03:04:05Z"
    # Derived from the provider's own instant, so an OpenAI reader gets a number too.
    assert anthropic["created"] == 1767323045


def test_openai_metadata_survives_the_round_trip(client, make_account, upstream_mock):
    make_account(provider="openai")
    upstream_mock.add(
        "/v1/models",
        method="GET",
        payload={"data": [{"id": "gpt-5-mini", "created": 1767223445, "owned_by": "system"}]},
        repeat=True,
    )

    openai = entry(client.get(LIST_URL), "gpt-5-mini")

    assert openai["created"] == 1767223445
    assert openai["created_at"].startswith("2025-12-31T23:24:05")
    assert openai["owned_by"] == "system"


def test_an_unreachable_catalog_falls_back_to_observed_and_configured(
    client, make_account, upstream_mock, settings
):
    """A provider outage degrades to a short honest list, and says where each id came from."""
    settings.GATEWAY_PROBE_MODEL_OPENAI = "gpt-4o-mini"
    account = make_account(provider="openai")
    ProxyCall.objects.create(
        provider=Provider.OPENAI,
        endpoint="chat_completions",
        model="gpt-served-earlier",
        status_code=200,
        token_fingerprint=account.token_fingerprint,
    )
    upstream_mock.add("/v1/models", method="GET", status=500)

    body = client.get(LIST_URL).json()
    assert ids(client.get(LIST_URL)) == ["gpt-served-earlier", "gpt-4o-mini"]
    assert entry(client.get(LIST_URL), "gpt-served-earlier")["source"] == "observed"
    assert entry(client.get(LIST_URL), "gpt-4o-mini")["source"] == "default"
    # No provider timestamp exists for either, so none is invented.
    assert {item["created"] for item in body["data"]} == {None}


def test_the_list_is_cached_and_refresh_bypasses_it(
    client, make_account, upstream_mock, client_key
):
    make_account(provider="anthropic")
    _, raw_key = client_key

    assert client.get(LIST_URL).status_code == 200
    first = len(upstream_mock.requests)
    client.get(LIST_URL)
    assert len(upstream_mock.requests) == first
    scope = "-".join(sorted(Provider.values)) + ":third_party"
    assert cache.safe_get(cache.KEY_MODEL_INDEX.format(scope=scope))

    client.get(f"{LIST_URL}?refresh=1", HTTP_X_API_KEY=raw_key)
    assert len(upstream_mock.requests) > first


def test_a_refresh_needs_a_key_because_it_costs_an_upstream_call(
    client, make_account, upstream_mock
):
    """The list is public, but a refresh re-reads every catalog: that must not be free.

    Without a key this endpoint was a way to make the gateway call upstream as fast as the
    caller could ask, with the operator's credentials and against the provider's rate limit.
    """
    make_account(provider="anthropic")

    response = client.get(f"{LIST_URL}?refresh=1")

    assert response.status_code == 403
    assert upstream_mock.requests == []

    # The listing itself stays public: a client that probes before the key is pasted
    # must still see the models.
    assert client.get(LIST_URL).status_code == 200


def test_a_probe_with_an_unknown_key_still_sees_the_list(client, make_account, upstream_mock, client_key):
    """Hermes probes the endpoint before a real key is pasted and calls a 401 "not detected"."""
    make_account(provider="anthropic")
    _, raw_key = client_key

    assert client.get(LIST_URL, HTTP_AUTHORIZATION=f"Bearer {raw_key}").status_code == 200
    # A key that is not ours is not a reason to hide a public list.
    assert client.get(LIST_URL, headers={"x-api-key": "sk-not-a-gateway-key"}).status_code == 200

def test_the_relay_refuses_an_unknown_key_and_names_the_format(client, db):
    response = client.post(
        "/api/v1/messages",
        data="{}",
        content_type="application/json",
        HTTP_AUTHORIZATION="Bearer sk-not-a-gateway-key",
    )

    assert response.status_code == 401
    assert "gw_" in response.json()["error"]["message"]


def test_one_model_can_be_read_on_its_own(client, make_account, upstream_mock):
    make_account(provider="anthropic")

    found = client.get("/api/v1/models/claude-haiku-4-5")
    assert found.status_code == 200
    assert found.json()["id"] == "claude-haiku-4-5"

    missing = client.get("/api/v1/models/claude-does-not-exist")
    assert missing.status_code == 404
    assert missing.json()["error"]["type"] == "not_found_error"


def test_the_root_level_base_url_also_answers(client, make_account, upstream_mock):
    """A client configured with the bare host asks for /v1/models, which used to be a 404."""
    make_account(provider="anthropic")

    response = client.get("/v1/models")

    assert response.status_code == 200
    assert ids(response) == ids(client.get(LIST_URL))


def test_the_root_level_messages_path_is_a_proxy_not_a_404(client):
    """A 404 here would be a routing bug; an auth error proves the relay was reached."""
    response = client.post("/v1/messages", data="{}", content_type="application/json")

    assert response.status_code == 401
    assert response.json()["type"] == "error"


def test_the_codex_internal_models_are_not_advertised(client, make_account, upstream_mock):
    """``visibility: hide`` marks an internal model: servable, but not a choice to offer."""
    make_account(provider="openai", raw_token=CHATGPT_OAUTH_TOKEN)

    # The fixture catalog lists gpt-reserve as hidden and gpt-5.6-luna as pickable.
    assert ids(client.get(LIST_URL)) == ["gpt-5.6-luna"]


def test_an_openai_client_is_not_offered_the_claude_pool(client, make_account, upstream_mock, auth_header):
    """The Hermes case: an OpenAI shaped client must never be handed a Claude id."""
    make_account(provider="anthropic")
    make_account(provider="openai")

    response = client.get(LIST_URL, **auth_header)

    models = ids(response)
    assert "claude-haiku-4-5" not in models
    assert "gpt-5-mini" in models


def test_an_anthropic_client_is_not_offered_the_chatgpt_pool(client, make_account, upstream_mock):
    make_account(provider="anthropic")
    make_account(provider="openai")

    response = client.get(LIST_URL, HTTP_ANTHROPIC_VERSION="2023-06-01")

    models = ids(response)
    assert "claude-haiku-4-5" in models
    assert "gpt-5-mini" not in models
    # Only the pool that was asked is read from upstream.
    assert {request.url.host for request in upstream_mock.requests} == {"api.anthropic.com"}


def test_the_whole_catalogue_is_one_query_away(client, make_account, upstream_mock, auth_header):
    make_account(provider="anthropic")
    make_account(provider="openai")

    scoped = ids(client.get(LIST_URL, **auth_header))
    everything = ids(client.get(f"{LIST_URL}?provider=all", **auth_header))

    assert "claude-haiku-4-5" not in scoped
    assert "claude-haiku-4-5" in everything
    assert set(scoped) < set(everything)


def test_a_model_every_account_refused_is_no_longer_advertised(
    client, make_account, upstream_mock, client_key
):
    """The catalog lists models a plan does not include; a bare 429 is the evidence that settles it.

    Advertising ``claude-opus-4-6`` to a plan that refuses it is how a client ends up choosing
    a model that cannot work, then reporting the gateway as rate limited.
    """
    make_account(provider="anthropic")
    pool.invalidate()
    account = pool.get_accounts("anthropic")[0]
    entitlement.remember(account, "claude-sonnet-4-6")
    _, raw_key = client_key

    models = ids(
        client.get(
            f"{LIST_URL}?provider=anthropic&refresh=1",
            HTTP_AUTHORIZATION=f"Bearer {raw_key}",
        )
    )

    assert "claude-sonnet-4-6" not in models
    assert "claude-haiku-4-5" in models


def test_one_restricted_account_does_not_hide_a_model_another_can_serve(
    client, make_account, upstream_mock, client_key
):
    make_account(provider="anthropic", name="restricted")
    make_account(provider="anthropic", name="full")
    pool.invalidate()
    restricted = pool.get_accounts("anthropic")[0]
    entitlement.remember(restricted, "claude-sonnet-4-6")
    _, raw_key = client_key

    models = ids(
        client.get(
            f"{LIST_URL}?provider=anthropic&refresh=1",
            HTTP_AUTHORIZATION=f"Bearer {raw_key}",
        )
    )

    assert "claude-sonnet-4-6" in models


def test_a_refused_model_comes_back_once_it_answers(
    client, make_account, upstream_mock, client_key
):
    make_account(provider="anthropic")
    pool.invalidate()
    account = pool.get_accounts("anthropic")[0]
    entitlement.remember(account, "claude-sonnet-4-6")
    entitlement.admit(account, "claude-sonnet-4-6")
    _, raw_key = client_key

    models = ids(
        client.get(
            f"{LIST_URL}?provider=anthropic&refresh=1",
            HTTP_AUTHORIZATION=f"Bearer {raw_key}",
        )
    )

    assert "claude-sonnet-4-6" in models


def test_a_model_refused_for_third_party_callers_stays_visible_to_claude_code(
    client, make_account, upstream_mock, client_key
):
    """The refusal Anthropic applies to a proxied agent does not apply to its own client."""
    make_account(provider="anthropic")
    pool.invalidate()
    account = pool.get_accounts("anthropic")[0]
    entitlement.remember(account, "claude-sonnet-4-6")
    _, raw_key = client_key
    auth = {"HTTP_X_API_KEY": raw_key}

    agent = ids(client.get(f"{LIST_URL}?provider=anthropic&refresh=1", **auth))
    cli = ids(
        client.get(
            f"{LIST_URL}?provider=anthropic&refresh=1",
            HTTP_USER_AGENT="claude-cli/2.0.30 (external, cli)",
            HTTP_X_APP="cli",
            **auth,
        )
    )

    assert "claude-sonnet-4-6" not in agent
    assert "claude-sonnet-4-6" in cli


def test_claiming_the_cli_headers_without_a_key_does_not_unlock_the_list(
    client, make_account, upstream_mock, client_key
):
    """The listing decides what a caller may see, so the claim needs a credential.

    The headers are a claim anyone can make. Without a key the caller is a third party,
    so it must not be offered the models the third party class was refused.
    """
    make_account(provider="anthropic")
    pool.invalidate()
    account = pool.get_accounts("anthropic")[0]
    entitlement.remember(account, "claude-sonnet-4-6")

    claimed = ids(
        client.get(
            f"{LIST_URL}?provider=anthropic",
            HTTP_USER_AGENT="claude-cli/2.0.30 (external, cli)",
            HTTP_X_APP="cli",
        )
    )

    assert "claude-sonnet-4-6" not in claimed
