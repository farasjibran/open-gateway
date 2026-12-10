"""ChatGPT subscription quota: the ``x-codex-*`` headers of the Codex backend.

The regression: a healthy free account showed no quota at all, because the OpenAI pool was
only parsed for ``x-ratelimit-*`` (platform API keys). The Codex backend reports a monthly
window instead, in ``x-codex-primary-*``, and the window length is what the console should
label, not the column position the value happens to be stored in.
"""

from __future__ import annotations

import json

import pytest

from apps.gateway import clock, ratelimit
from apps.gateway.models import Provider, TokenSnapshot
from apps.gateway.tests.conftest import CHATGPT_OAUTH_TOKEN

FREE_PLAN_HEADERS = {
    "x-codex-active-limit": "premium",
    "x-codex-plan-type": "free",
    "x-codex-primary-used-percent": "90",
    "x-codex-primary-window-minutes": "43200",
    "x-codex-primary-reset-after-seconds": "1775084",
    "x-codex-primary-reset-at": "1798681429",
    "x-codex-secondary-used-percent": "0",
    "x-codex-secondary-window-minutes": "0",
    "x-codex-secondary-reset-at": "",
    "x-codex-credits-has-credits": "False",
}


def test_a_free_plan_reports_one_monthly_window():
    snapshot = ratelimit.parse(Provider.OPENAI, FREE_PLAN_HEADERS)

    primary = snapshot["primary"]
    assert primary["utilization"] == 0.9
    assert primary["window_minutes"] == 43200  # 30 days
    assert primary["reset"] == 1798681429.0
    # The plan has no second window: a length of 0 with no usage means "does not exist".
    assert "secondary" not in snapshot
    assert ratelimit.window_keys(Provider.OPENAI, snapshot) == ["primary"]
    # And the console will not invent a meter for the window that does not exist.
    assert ratelimit.window_state(snapshot, "secondary", clock.now()) is None


def test_the_window_is_labelled_by_its_real_length():
    snapshot = ratelimit.parse(Provider.OPENAI, FREE_PLAN_HEADERS)

    state = ratelimit.window_state(snapshot, "primary", clock.now())

    assert state["label"] == "30d"
    assert state["usage_pct"] == 90.0
    assert state["remaining_pct"] == 10.0
    assert state["window_minutes"] == 43200
    assert state["open"] is True


@pytest.mark.parametrize(
    "minutes,expected",
    [(43200, "30d"), (10080, "7d"), (1440, "1d"), (300, "5h"), (60, "1h"), (90, "90m")],
)
def test_window_labels_read_as_durations(minutes, expected):
    window = {"utilization": 0.1, "reset": None, "window_minutes": minutes}
    assert ratelimit.window_label("primary", window) == expected


def test_a_window_without_a_length_keeps_the_static_label():
    snapshot = ratelimit.parse(Provider.OPENAI, {"x-codex-primary-used-percent": "42"})

    state = ratelimit.window_state(snapshot, "primary", clock.now())

    assert state["label"] == "subscription"
    assert state["usage_pct"] == 42.0


def test_a_paid_plan_keeps_both_windows():
    headers = {
        "x-codex-primary-used-percent": "20",
        "x-codex-primary-window-minutes": "300",
        "x-codex-secondary-used-percent": "65",
        "x-codex-secondary-window-minutes": "10080",
    }
    snapshot = ratelimit.parse(Provider.OPENAI, headers)

    keys = ratelimit.window_keys(Provider.OPENAI, snapshot)
    labels = [
        ratelimit.window_state(snapshot, key, clock.now())["label"] for key in keys
    ]
    assert keys == ["primary", "secondary"]
    assert labels == ["5h", "7d"]
    assert ratelimit.max_utilization(snapshot, clock.now()) == 0.65
    assert ratelimit.derive_status(Provider.OPENAI, snapshot, clock.now()) == "ok"


def test_a_used_up_window_reads_as_a_limit():
    headers = dict(FREE_PLAN_HEADERS)
    headers["x-codex-primary-used-percent"] = "100"

    snapshot = ratelimit.parse(Provider.OPENAI, headers)

    assert snapshot["primary"]["status"] == "rejected"
    assert ratelimit.derive_status(Provider.OPENAI, snapshot, clock.now()) == "limit"


def test_platform_headers_keep_their_own_dialect():
    snapshot = ratelimit.parse(
        Provider.OPENAI,
        {
            "x-ratelimit-limit-tokens": "1000",
            "x-ratelimit-remaining-tokens": "270",
            "x-ratelimit-reset-tokens": "6m0s",
            "x-ratelimit-limit-requests": "100",
            "x-ratelimit-remaining-requests": "91",
        },
    )

    assert ratelimit.window_keys(Provider.OPENAI, snapshot) == ["tokens", "requests"]
    assert ratelimit.window_state(snapshot, "tokens", clock.now())["label"] == "tokens/min"
    assert ratelimit.window_state(snapshot, "tokens", clock.now())["usage_pct"] == 73.0


def test_the_family_follows_the_snapshot_then_the_auth_type():
    codex = ratelimit.parse(Provider.OPENAI, FREE_PLAN_HEADERS)
    platform = ratelimit.parse(
        Provider.OPENAI, {"x-ratelimit-limit-requests": "100", "x-ratelimit-remaining-requests": "91"}
    )

    assert [key for key, _ in ratelimit.active_family(Provider.OPENAI, codex)] == [
        "primary",
        "secondary",
    ]
    assert [key for key, _ in ratelimit.active_family(Provider.OPENAI, platform)] == [
        "tokens",
        "requests",
    ]
    # No live data at all: fall back to what this credential can possibly speak.
    assert [key for key, _ in ratelimit.active_family(Provider.OPENAI, None, "chatgpt_oauth")] == [
        "primary",
        "secondary",
    ]
    assert [key for key, _ in ratelimit.active_family(Provider.OPENAI, None, "api_key")] == [
        "tokens",
        "requests",
    ]


@pytest.mark.django_db(transaction=True)
def test_a_relayed_call_persists_the_quota_window(client, auth_header, upstream_mock, make_account):
    """Real traffic is a quota measurement, so it must be stored, not only cached."""
    from apps.gateway.tests.conftest import responses_api_payload

    make_account(provider="openai", name="free-plan", raw_token=CHATGPT_OAUTH_TOKEN)
    upstream_mock.add(
        "/backend-api/codex/responses",
        payload=responses_api_payload(),
        headers=FREE_PLAN_HEADERS,
    )

    response = client.post(
        "/api/v1/responses",
        data=json.dumps({"model": "gpt-5.6-luna", "input": "hi"}),
        content_type="application/json",
        **auth_header,
    )

    assert response.status_code == 200
    row = TokenSnapshot.objects.get()
    assert row.limit_5h_usage_pct == 90.0
    assert row.limit_5h_window_minutes == 43200


@pytest.mark.django_db
def test_a_capture_survives_a_cache_wipe(make_account, upstream_mock):
    """The card must keep the numbers after a restart, marked stale, instead of "no data"."""
    from apps.gateway import analysis, cache, pool, probe

    account = make_account(provider="openai", raw_token=CHATGPT_OAUTH_TOKEN)
    pool.invalidate()
    upstream_mock.add(
        "/backend-api/codex/responses", payload={"id": "resp_1"}, headers=FREE_PLAN_HEADERS
    )
    probe.probe_single(pool.get_account(str(account.id), force=True))

    cache.clear_all()  # a reload drops the whole LocMem cache
    pool.reset_local_cache()
    row = [r for r in analysis.account_rows(analysis.resolve_period(30), provider="openai") if r["id"] == str(account.id)][0]

    assert [window["label"] for window in row["windows"]] == ["30d"]
    assert row["windows"][0]["usage_pct"] == 90.0
    assert row["limit_stale"] is True


@pytest.mark.django_db
def test_captures_are_throttled_per_account(make_account):
    """One insert per account per interval: a busy pool must not write per request."""
    from apps.gateway import snapshots

    account = make_account(provider="openai")
    snapshot = ratelimit.parse(Provider.OPENAI, FREE_PLAN_HEADERS)

    assert snapshots.remember_capture(account, snapshot) is True
    assert snapshots.remember_capture(account, snapshot) is False
    assert snapshots.remember_capture(account, None) is False
    assert TokenSnapshot.objects.count() == 1
