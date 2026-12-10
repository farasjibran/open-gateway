"""The operator console: pages, forms, HTMX fragments and empty states."""

from __future__ import annotations

import pytest
from django.contrib.auth.models import User

from apps.gateway import cooldown, pool, routing
from apps.gateway.models import GatewayApiKey, RoutingConfig, TokenSnapshot, UpstreamAccount
from apps.gateway.tests.conftest import ANTHROPIC_API_TOKEN
from apps.gateway.tests.test_tasks import make_call

HTMX = {"HTTP_HX_REQUEST": "true"}

PAGES = [
    "/",
    "/accounts/",
    "/client-keys/",
    "/routing/",
    "/calls/",
    "/analysis/",
]


@pytest.fixture
def operator_client(client, db):
    user = User.objects.create_user("operator", password="pw-for-tests")
    client.force_login(user)
    return client


def test_login_page_is_reachable_anonymously(client, db):
    response = client.get("/login/")
    assert response.status_code == 200
    assert b"Sign in" in response.content


def test_pages_require_authentication(client, db):
    for page in PAGES:
        response = client.get(page)
        assert response.status_code == 302, page
        assert response["Location"].startswith("/login/"), page


@pytest.mark.parametrize("page", PAGES)
def test_pages_render(operator_client, db, page):
    response = operator_client.get(page)
    assert response.status_code == 200
    assert b"open-gateway" in response.content


def test_overview_empty_state(operator_client, db):
    response = operator_client.get("/")
    assert b"No upstream account yet" in response.content
    assert b"Add an account" in response.content


def test_accounts_page_lists_both_providers(operator_client, make_account):
    make_account(name="claude-prod")
    make_account(provider="openai", name="chatgpt-prod")

    anthropic_page = operator_client.get("/accounts/?provider=anthropic")
    assert b"claude-prod" in anthropic_page.content
    assert b"chatgpt-prod" not in anthropic_page.content

    openai_page = operator_client.get("/accounts/?provider=openai")
    assert b"chatgpt-prod" in openai_page.content
    assert b"claude-prod" not in openai_page.content


def test_accounts_page_never_renders_the_raw_token(operator_client, make_account):
    make_account(raw_token=ANTHROPIC_API_TOKEN)
    response = operator_client.get("/accounts/?provider=anthropic")
    assert ANTHROPIC_API_TOKEN.encode() not in response.content


def test_create_account_through_the_form(operator_client, db):
    response = operator_client.post(
        "/accounts/",
        {
            "name": "fresh-account",
            "provider": "anthropic",
            "auth_type": "",
            "raw_token": ANTHROPIC_API_TOKEN,
            "weight": "1",
            "is_active": "on",
            "notes": "created from the console",
            "base_url": "",
        },
    )
    assert response.status_code == 302
    account = UpstreamAccount.objects.get()
    assert account.name == "fresh-account"
    assert account.notes == "created from the console"
    assert account.auth_type == "api_key"
    assert account.is_active is True


def test_create_account_rejects_a_duplicate(operator_client, make_account):
    make_account(raw_token=ANTHROPIC_API_TOKEN)
    response = operator_client.post(
        "/accounts/",
        {
            "name": "dup",
            "provider": "anthropic",
            "raw_token": ANTHROPIC_API_TOKEN,
            "weight": "1",
        },
    )
    assert response.status_code == 200
    assert b"sudah terdaftar" in response.content
    assert UpstreamAccount.objects.count() == 1


def test_account_detail_page(operator_client, make_account):
    account = make_account(name="detail-target")
    response = operator_client.get(f"/accounts/{account.id}/")
    assert response.status_code == 200
    assert b"detail-target" in response.content
    assert b"Live state" in response.content
    assert b"Remove from pool" in response.content


def test_edit_account_through_the_form(operator_client, make_account):
    account = make_account()
    response = operator_client.post(
        f"/accounts/{account.id}/",
        {
            "name": "renamed",
            "priority": "7",
            "weight": "2",
            "notes": "edited",
            "base_url": "",
        },
    )
    assert response.status_code == 302
    account.refresh_from_db()
    assert account.name == "renamed"
    assert account.priority == 7
    assert account.weight == 2
    assert account.is_active is False  # unchecked checkbox


def test_delete_account_through_the_form(operator_client, make_account):
    account = make_account()
    response = operator_client.post(f"/accounts/{account.id}/delete/")
    assert response.status_code == 302
    assert UpstreamAccount.objects.count() == 0


def test_probe_button_returns_a_fragment(operator_client, make_account, upstream_mock):
    account = make_account()
    upstream_mock.add(
        "/v1/messages",
        payload={"id": "msg_1"},
        headers={"anthropic-ratelimit-unified-5h-utilization": "0.91"},
    )
    response = operator_client.post(f"/accounts/{account.id}/probe/", **HTMX)
    assert response.status_code == 200
    assert b"<html" not in response.content
    assert b"meter" in response.content
    assert b"91.0%" in response.content
    # The fragment itself reports the outcome; nothing is deferred to a later page load.
    assert b"Probe ok, snapshot limit diperbarui." in response.content


def test_probe_failure_is_reported_in_the_fragment(operator_client, make_account, upstream_mock):
    account = make_account()
    upstream_mock.add(
        "/v1/messages",
        status=401,
        payload={"type": "error", "error": {"type": "authentication_error", "message": "revoked"}},
    )
    response = operator_client.post(f"/accounts/{account.id}/probe/", **HTMX)
    assert response.status_code == 200
    assert b"Probe gagal: HTTP 401" in response.content
    assert b"cooling" in response.content


def test_probe_without_htmx_redirects_back(operator_client, make_account, upstream_mock):
    account = make_account()
    upstream_mock.add("/v1/messages", payload={"id": "msg_1"})
    response = operator_client.post(f"/accounts/{account.id}/probe/")
    assert response.status_code == 302
    assert response["Location"] == f"/accounts/{account.id}/"


def test_clear_cooldown_button(operator_client, make_account):
    account = make_account()
    cooldown.mark(account.token_fingerprint, headers={"retry-after": "600"})
    response = operator_client.post(f"/accounts/{account.id}/clear-cooldown/", **HTMX)
    assert response.status_code == 200
    assert cooldown.until(account.token_fingerprint) == 0.0
    assert b"direset" in response.content


def test_create_client_key_shows_the_value_once(operator_client, db):
    response = operator_client.post(
        "/client-keys/",
        {"name": "laptop", "owner_email": "dev@example.test", "expires_at": ""},
        follow=True,
    )
    assert response.status_code == 200
    assert b"Copy this key now" in response.content
    key = GatewayApiKey.objects.get()
    assert key.is_active is True
    # The panel also hands over the one line installer, with the key already filled in.
    assert b"/install.sh | bash -s -- --token gw_" in response.content
    assert b"/install.ps1" in response.content

    followup = operator_client.get("/client-keys/")
    assert b"Copy this key now" not in followup.content


def test_creating_a_client_key_redirects_before_showing_the_value(operator_client, db):
    """Post/redirect/get. Rendering the POST made a refresh re-submit and mint a second key."""
    created = operator_client.post(
        "/client-keys/",
        {"name": "once", "owner_email": "", "expires_at": ""},
    )

    assert created.status_code == 302
    assert created.url == "/client-keys/"
    # The raw value rides a short lived signed cookie, never the URL.
    assert "gw_new_key" in created.cookies

    # The redirect target shows it exactly once, then the cookie is spent.
    shown = operator_client.get("/client-keys/")
    assert b"Copy this key now" in shown.content
    assert b"gw_new_key" not in operator_client.cookies or not operator_client.cookies["gw_new_key"].value

    again = operator_client.get("/client-keys/")
    assert b"Copy this key now" not in again.content
    assert GatewayApiKey.objects.count() == 1


def test_every_console_form_redirects_after_a_successful_post(
    operator_client, make_account, db, settings
):
    """Guard for the whole console: a 200 on a mutation makes the browser re-submit on F5."""
    account = make_account()
    forms = [
        ("/client-keys/", {"name": "prg", "owner_email": "", "expires_at": ""}),
        (f"/accounts/{account.id}/clear-cooldown/", {}),
        ("/routing/", {"strategy": "round_robin"}),
    ]
    for path, data in forms:
        response = operator_client.post(path, data)
        assert response.status_code == 302, f"{path} answered {response.status_code}"

    # These two walk the pool, so it is emptied out to keep the test off the network.
    settings.GATEWAY_HEALTH_ENABLED = False
    UpstreamAccount.objects.update(is_active=False)
    pool.invalidate()
    for path, data in (
        ("/accounts/health/", {"provider": "anthropic"}),
        ("/analysis/probe-limits/", {}),
    ):
        response = operator_client.post(path, data)
        assert response.status_code == 302, f"{path} answered {response.status_code}"


def test_revoke_client_key(operator_client, client_key):
    key, _ = client_key
    response = operator_client.post(f"/client-keys/{key.id}/revoke/")
    assert response.status_code == 302
    key.refresh_from_db()
    assert key.is_active is False


def test_routing_page_and_strategy_change(operator_client, db):
    response = operator_client.post("/routing/", {"strategy": "round_robin"})
    assert response.status_code == 302
    assert RoutingConfig.load().strategy == "round_robin"

    page = operator_client.get("/routing/")
    assert b"Round robin" in page.content


def test_routing_page_shows_the_effective_order(operator_client, make_account):
    make_account(name="first-in-line", priority=1)
    pool.invalidate()
    response = operator_client.get("/routing/")
    assert b"first-in-line" in response.content
    # The health column reports the verified verdict, not "not cooling".
    assert b"unknown" in response.content
    assert b"badge-ok\">healthy" not in response.content


def test_calls_page_empty_state(operator_client, db):
    response = operator_client.get("/calls/")
    assert b"No call matches these filters" in response.content


def test_calls_page_lists_rows_and_filters(operator_client, make_account):
    account = make_account()
    make_call(account, status_code=200)
    make_call(account, status_code=500, error="upstream exploded")

    page = operator_client.get("/calls/")
    assert b"claude-sonnet-4-6" in page.content

    failed = operator_client.get("/calls/?status=error")
    assert b"upstream exploded" in failed.content
    # One row survives the filter: exactly one 500 badge, and no 200 badge at all.
    assert failed.content.count(b">500<") == 1
    assert failed.content.count(b">200<") == 0


def test_calls_filter_request_returns_only_the_table(operator_client, make_account):
    account = make_account()
    make_call(account)
    response = operator_client.get("/calls/?status=ok", **HTMX)
    assert response.status_code == 200
    assert b"<html" not in response.content
    assert b"data-table" in response.content


def test_calls_period_select_reflects_the_active_period(operator_client, db):
    response = operator_client.get("/calls/?days=7")
    content = response.content.decode()
    assert 'value="7" selected' in content
    assert 'value="30" selected' not in content


def test_call_detail_modal_fragment_and_page(operator_client, make_account):
    account = make_account()
    call = make_call(account)
    fragment = operator_client.get(f"/calls/{call.id}/", **HTMX)
    assert fragment.status_code == 200
    assert b"<dialog" not in fragment.content
    assert b"Call detail" in fragment.content

    page = operator_client.get(f"/calls/{call.id}/")
    assert page.status_code == 200
    assert b"Call detail" in page.content


def test_analysis_shell_declares_lazy_placeholders(operator_client, db):
    response = operator_client.get("/analysis/")
    assert b'id="chart-trend_daily"' in response.content
    assert b"loading chart" in response.content
    assert b'hx-trigger="load"' in response.content


def test_analysis_trend_daily_section_renders_svg(operator_client, make_account):
    account = make_account()
    make_call(account, output_tokens=500)

    response = operator_client.get("/analysis/?section=trend_daily&days=7", **HTMX)

    assert response.status_code == 200
    assert b"<svg" in response.content
    assert b"role=\"img\"" in response.content
    assert b"Numbers behind this chart" in response.content


def test_analysis_trend_daily_empty_state(operator_client, db):
    response = operator_client.get("/analysis/?section=trend_daily&days=7", **HTMX)
    assert b"Nothing to plot for this period" in response.content


def test_analysis_hourly_refuses_wide_ranges(operator_client, db):
    response = operator_client.get("/analysis/?section=trend_hourly&days=30", **HTMX)
    assert b"maksimal 7 hari" in response.content


def test_analysis_token_timeline_section(operator_client, make_account):
    account = make_account()
    make_call(account, status_code=200)
    make_call(account, status_code=500)

    response = operator_client.get("/analysis/?section=token_timeline&days=7", **HTMX)

    assert b"<svg" in response.content
    assert b"Account lanes over time" in response.content


def test_analysis_limit_trend_section(operator_client, make_account):
    from django.utils import timezone

    account = make_account()
    TokenSnapshot.objects.create(
        captured_at=timezone.now(),
        token_fingerprint=account.token_fingerprint,
        provider=account.provider,
        token_email=account.name,
        limit_5h_usage_pct=61.0,
    )

    response = operator_client.get("/analysis/?section=limit_trend&days=7", **HTMX)

    assert b"<svg" in response.content
    assert b"Peak quota utilization per account" in response.content


def test_analysis_unknown_section(operator_client, db):
    response = operator_client.get("/analysis/?section=nope", **HTMX)
    assert b"Unknown chart" in response.content


@pytest.mark.django_db(transaction=True)
def test_probe_limits_button_materialises_a_snapshot(operator_client, make_account, upstream_mock):
    make_account()
    upstream_mock.add("/v1/messages", payload={"id": "msg_1"})

    response = operator_client.post("/analysis/probe-limits/")

    assert response.status_code == 302
    assert TokenSnapshot.objects.count() == 1


def test_theme_toggle_and_health_indicator_are_wired(operator_client, db):
    response = operator_client.get("/")
    content = response.content
    assert b"data-theme-toggle" in content
    assert b"data-health-url" in content


def test_logout_requires_post(operator_client, db):
    assert operator_client.get("/logout/").status_code == 405
    response = operator_client.post("/logout/")
    assert response.status_code == 302


def test_strategy_label_is_rendered_on_the_overview(operator_client, make_account):
    make_account()
    routing.set_strategy("least_utilization")
    response = operator_client.get("/")
    assert b"Least utilization" in response.content
    assert b"pool state" in response.content.lower()

# --- add-account form scoping and guidance --------------------------------


def test_add_account_form_has_no_provider_select(operator_client, db):
    """The provider is decided by the tab, so a second control cannot disagree."""
    content = operator_client.get("/accounts/?provider=anthropic").content
    assert b'id="id_provider"' not in content
    assert b'name="provider" value="anthropic"' in content


def test_credential_types_are_scoped_to_the_active_tab(operator_client, db):
    anthropic = operator_client.get("/accounts/?provider=anthropic").content
    assert b"Claude subscription token" in anthropic
    assert b"ChatGPT subscription token" not in anthropic

    openai = operator_client.get("/accounts/?provider=openai").content
    assert b"ChatGPT subscription token" in openai
    assert b"Claude subscription token" not in openai


def test_token_from_the_other_pool_is_refused_by_the_form(operator_client, db):
    from apps.gateway.tests.conftest import CHATGPT_OAUTH_TOKEN

    response = operator_client.post(
        "/accounts/",
        {
            "name": "crossed",
            "provider": "anthropic",
            "auth_type": "",
            "raw_token": CHATGPT_OAUTH_TOKEN,
            "weight": "1",
        },
    )
    assert response.status_code == 200
    assert b"hanya berlaku" in response.content
    assert not UpstreamAccount.objects.exists()


def test_a_forged_credential_type_is_refused(operator_client, db):
    response = operator_client.post(
        "/accounts/",
        {
            "name": "forged",
            "provider": "anthropic",
            "auth_type": "chatgpt_oauth",
            "raw_token": ANTHROPIC_API_TOKEN,
            "weight": "1",
        },
    )
    assert response.status_code == 200
    assert b"Select a valid choice" in response.content
    assert not UpstreamAccount.objects.exists()


def test_add_account_panel_documents_how_to_get_a_token(operator_client, db):
    anthropic = operator_client.get("/accounts/?provider=anthropic").content
    assert b"How to get a token" in anthropic
    assert b"claude setup-token" in anthropic
    assert b"console.anthropic.com" in anthropic

    openai = operator_client.get("/accounts/?provider=openai").content
    assert b"codex login" in openai
    assert b"platform.openai.com" in openai


# --- health ----------------------------------------------------------------


def test_account_row_shows_an_unverified_badge(operator_client, make_account):
    make_account()
    content = operator_client.get("/accounts/?provider=anthropic").content
    assert b"badge badge-neutral" in content
    assert b"unknown" in content


def test_health_button_returns_a_fragment(operator_client, make_account, upstream_mock):
    account = make_account()
    pool.invalidate()
    upstream_mock.add("/v1/messages", payload={"ok": True})

    response = operator_client.post(
        f"/accounts/{account.id}/health/", HTTP_HX_REQUEST="true"
    )

    assert response.status_code == 200
    body = response.content
    assert b"badge-ok" in body
    assert b"Sehat." in body
    account.refresh_from_db()
    assert account.health_status == "healthy"


def test_health_button_reports_a_dead_credential(operator_client, make_account, upstream_mock):
    account = make_account()
    pool.invalidate()
    upstream_mock.add(
        "/v1/messages", status=401, payload={"error": {"message": "invalid x-api-key"}}
    )

    response = operator_client.post(
        f"/accounts/{account.id}/health/", HTTP_HX_REQUEST="true"
    )

    assert b"badge-fail" in response.content
    assert b"Tidak sehat" in response.content


def test_health_button_without_htmx_redirects(operator_client, make_account, upstream_mock):
    account = make_account()
    pool.invalidate()
    upstream_mock.add("/v1/messages", payload={"ok": True})

    response = operator_client.post(f"/accounts/{account.id}/health/")

    assert response.status_code == 302
    assert response["Location"] == f"/accounts/{account.id}/"


def test_pool_health_button_checks_every_account(
    operator_client, make_account, upstream_mock
):
    make_account(name="one")
    make_account(name="two")
    pool.invalidate()
    upstream_mock.add("/v1/messages", payload={"ok": True}, repeat=True)

    response = operator_client.post("/accounts/health/", {"provider": "anthropic"}, follow=True)

    assert response.status_code == 200
    assert b"2 sehat" in response.content
    assert UpstreamAccount.objects.filter(health_status="healthy").count() == 2


# --- client key expiry -----------------------------------------------------


def test_client_key_expiry_is_a_date_input(operator_client, db):
    content = operator_client.get("/client-keys/").content
    assert b'type="date"' in content
    assert b"expires_at_0" not in content


def test_client_key_expiry_is_stored_at_the_end_of_the_day(operator_client, db):
    response = operator_client.post(
        "/client-keys/",
        {"name": "dated", "owner_email": "", "expires_at": "2030-01-31"},
    )
    assert response.status_code == 302
    key = GatewayApiKey.objects.get(name="dated")
    assert key.expires_at.year == 2030
    assert key.expires_at.month == 1
    assert key.expires_at.day == 31
    assert key.expires_at.hour == 23


def test_client_key_expiry_in_the_past_is_rejected(operator_client, db):
    response = operator_client.post(
        "/client-keys/",
        {"name": "stale", "owner_email": "", "expires_at": "2001-01-01"},
    )
    assert response.status_code == 200
    assert b"sudah lewat" in response.content
    assert not GatewayApiKey.objects.exists()


def test_client_key_without_an_expiry_stays_open(operator_client, db):
    operator_client.post("/client-keys/", {"name": "forever", "owner_email": ""})
    assert GatewayApiKey.objects.get(name="forever").expires_at is None
