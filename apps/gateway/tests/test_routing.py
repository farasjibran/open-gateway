"""Quota-sharing strategies."""

from __future__ import annotations

import pytest

from apps.gateway import cache as gateway_cache
from apps.gateway import cooldown, pool, ratelimit, routing, session
from apps.gateway.models import Provider, RoutingConfig, RoutingStrategy


@pytest.fixture
def accounts(make_account):
    first = make_account(name="a1", priority=10, weight=1)
    second = make_account(name="a2", priority=20, weight=3)
    third = make_account(name="a3", priority=30, weight=1)
    pool.invalidate()
    return [first, second, third]


def names(candidates):
    return [account.name for account in candidates]


def test_default_strategy_is_priority_failover(db):
    assert RoutingConfig.load().strategy == RoutingStrategy.PRIORITY_FAILOVER
    assert routing.active_strategy() == RoutingStrategy.PRIORITY_FAILOVER


def test_priority_order_follows_the_priority_column(accounts):
    candidates = routing.select_candidates(Provider.ANTHROPIC, strategy="priority_failover")
    assert names(candidates) == ["a1", "a2", "a3"]


def test_cooling_accounts_move_behind_healthy_ones(accounts):
    cooldown.mark(accounts[0].token_fingerprint, headers={"retry-after": "600"})
    candidates = routing.select_candidates(Provider.ANTHROPIC, strategy="priority_failover")
    assert names(candidates) == ["a2", "a3", "a1"]


def test_cooling_accounts_are_ordered_by_expiry(accounts):
    cooldown.mark(accounts[0].token_fingerprint, headers={"retry-after": "600"})
    cooldown.mark(accounts[1].token_fingerprint, headers={"retry-after": "60"})
    candidates = routing.select_candidates(Provider.ANTHROPIC, strategy="priority_failover")
    assert names(candidates) == ["a3", "a2", "a1"]


def test_all_cooling_still_returns_every_candidate(accounts):
    for account in accounts:
        cooldown.mark(account.token_fingerprint, headers={"retry-after": "120"})
    candidates = routing.select_candidates(Provider.ANTHROPIC, strategy="priority_failover")
    assert len(candidates) == 3


def test_round_robin_rotates_the_starting_account(accounts):
    seen = set()
    for _ in range(6):
        candidates = routing.select_candidates(Provider.ANTHROPIC, strategy="round_robin")
        assert sorted(names(candidates)) == ["a1", "a2", "a3"]
        seen.add(names(candidates)[0])
    assert seen == {"a1", "a2", "a3"}


def test_round_robin_counter_is_shared_through_the_cache(accounts):
    routing.select_candidates(Provider.ANTHROPIC, strategy="round_robin")
    first_cursor = gateway_cache.safe_get(gateway_cache.KEY_RR_CURSOR)
    routing.select_candidates(Provider.ANTHROPIC, strategy="round_robin")
    assert gateway_cache.safe_get(gateway_cache.KEY_RR_CURSOR) == first_cursor + 1


def test_weighted_round_robin_repeats_heavy_accounts_without_duplicating_them(accounts):
    starts = []
    for _ in range(5):
        candidates = routing.select_candidates(Provider.ANTHROPIC, strategy="weighted_round_robin")
        assert sorted(names(candidates)) == ["a1", "a2", "a3"]
        starts.append(names(candidates)[0])
    # weight 3 for a2 means it leads most slots, but everyone still appears.
    assert starts.count("a2") >= 2
    assert set(starts) == {"a1", "a2", "a3"}


def test_weight_is_capped(accounts):
    accounts[0].weight = 100
    accounts[0].save(update_fields=["weight"])
    pool.invalidate()
    candidates = routing.select_candidates(Provider.ANTHROPIC, strategy="weighted_round_robin")
    assert sorted(names(candidates)) == ["a1", "a2", "a3"]


def test_least_utilization_puts_the_most_pressured_account_last(accounts):
    ratelimit.record(
        Provider.ANTHROPIC,
        accounts[0].token_fingerprint,
        {"anthropic-ratelimit-unified-5h-utilization": "0.95"},
    )
    ratelimit.record(
        Provider.ANTHROPIC,
        accounts[1].token_fingerprint,
        {"anthropic-ratelimit-unified-5h-utilization": "0.10"},
    )
    candidates = routing.select_candidates(Provider.ANTHROPIC, strategy="least_utilization")
    assert names(candidates)[-1] == "a1"
    assert names(candidates)[0] in {"a2", "a3"}


def test_least_utilization_falls_back_to_rotation_without_limit_data(accounts):
    seen = set()
    for _ in range(4):
        candidates = routing.select_candidates(Provider.ANTHROPIC, strategy="least_utilization")
        seen.add(names(candidates)[0])
    assert len(seen) > 1


def test_select_candidates_skips_inactive_accounts(accounts):
    accounts[0].is_active = False
    accounts[0].save(update_fields=["is_active"])
    pool.invalidate()
    candidates = routing.select_candidates(Provider.ANTHROPIC, strategy="priority_failover")
    assert names(candidates) == ["a2", "a3"]


def test_provider_pools_do_not_mix(make_account):
    make_account(provider="anthropic", name="claude")
    make_account(provider="openai", name="gpt")
    pool.invalidate()
    assert names(routing.select_candidates(Provider.ANTHROPIC)) == ["claude"]
    assert names(routing.select_candidates(Provider.OPENAI)) == ["gpt"]


def test_set_strategy_rejects_unknown_values(db):
    with pytest.raises(ValueError):
        routing.set_strategy("nope")


def test_set_strategy_persists_and_refreshes_the_cache(db):
    routing.set_strategy(RoutingStrategy.ROUND_ROBIN)
    assert RoutingConfig.load().strategy == RoutingStrategy.ROUND_ROBIN
    assert routing.active_strategy() == RoutingStrategy.ROUND_ROBIN


def test_describe_reports_position_and_utilization(accounts):
    ratelimit.record(
        Provider.ANTHROPIC,
        accounts[1].token_fingerprint,
        {"anthropic-ratelimit-unified-5h-utilization": "0.55"},
    )
    rows = routing.describe(
        routing.select_candidates(Provider.ANTHROPIC, strategy="priority_failover")
    )
    assert [row["index"] for row in rows] == [0, 1, 2]
    assert rows[1]["utilization"] == 0.55
    assert all(row["cooling"] is False for row in rows)


def test_pool_cache_is_invalidated_by_crud(accounts, make_account):
    before = len(pool.get_accounts(Provider.ANTHROPIC))
    make_account(name="a4")
    after = len(pool.get_accounts(Provider.ANTHROPIC))
    assert after == before + 1

def test_weighted_cycle_spreads_the_light_account_instead_of_clumping_it(
    make_account,
):
    """Exact shares, but the light account is not parked at the end of the cycle."""
    heavy = make_account(name="heavy", priority=10, weight=10)
    light = make_account(name="light", priority=10, weight=1)
    pool.invalidate()

    picks = [
        names(routing.select_candidates(Provider.ANTHROPIC, strategy="weighted_round_robin"))[0]
        for _ in range(11)
    ]
    assert picks.count("heavy") == 10
    assert picks.count("light") == 1
    # A contiguous slot layout puts the single light turn at the very end (index 10).
    assert picks.index("light") < 10


def test_weights_stay_exact_over_a_full_cycle(make_account):
    first = make_account(name="w1", priority=10, weight=3)
    second = make_account(name="w2", priority=10, weight=2)
    pool.invalidate()
    cycle = [
        account.id for account in routing._weighted_slots(pool.get_accounts(Provider.ANTHROPIC))
    ]
    assert cycle.count(str(first.id)) == 3
    assert cycle.count(str(second.id)) == 2
    # 3:2 interleaves instead of clumping: heavy, light, heavy, light, heavy.
    assert cycle == [str(first.id), str(second.id)] * 2 + [str(first.id)]


def test_sticky_puts_the_pinned_account_first(accounts):
    pinned = accounts[2]
    key = "c" + "a" * 24
    session.bind(Provider.ANTHROPIC, key, str(pinned.id))

    order = names(
        routing.select_candidates(
            Provider.ANTHROPIC, strategy="sticky_session", session_key=key
        )
    )
    assert order == ["a3", "a1", "a2"]


def test_sticky_without_a_key_falls_back_to_priority(accounts):
    order = names(routing.select_candidates(Provider.ANTHROPIC, strategy="sticky_session"))
    assert order == ["a1", "a2", "a3"]


def test_sticky_ignores_a_pin_that_is_cooling(accounts):
    pinned = accounts[2]
    key = "c" + "b" * 24
    session.bind(Provider.ANTHROPIC, key, str(pinned.id))
    cooldown.mark(pinned.token_fingerprint, headers={"retry-after": "600"})

    order = names(
        routing.select_candidates(
            Provider.ANTHROPIC, strategy="sticky_session", session_key=key
        )
    )
    assert order[0] == "a1"
    assert order[-1] == "a3"


def test_sticky_does_not_leak_across_providers(accounts, make_account):
    openai_account = make_account(provider="openai", name="o1", priority=10)
    pool.invalidate()
    key = "c" + "c" * 24
    session.bind(Provider.OPENAI, key, str(openai_account.id))

    order = names(
        routing.select_candidates(
            Provider.ANTHROPIC, strategy="sticky_session", session_key=key
        )
    )
    assert order == ["a1", "a2", "a3"]


def test_sticky_ignores_a_pin_that_left_the_pool(accounts):
    key = "c" + "d" * 24
    session.bind(Provider.ANTHROPIC, key, "00000000-0000-0000-0000-000000000000")
    order = names(
        routing.select_candidates(
            Provider.ANTHROPIC, strategy="sticky_session", session_key=key
        )
    )
    assert order == ["a1", "a2", "a3"]


def test_the_model_id_decides_the_pool():
    assert routing.provider_for_model("claude-sonnet-5-5") == "anthropic"
    assert routing.provider_for_model("gpt-6-luna") == "openai"
    assert routing.provider_for_model("codex-auto-review") == "openai"


def test_an_unknown_id_makes_no_claim():
    assert routing.provider_for_model("") is None
    assert routing.provider_for_model("mystery-model") is None


def test_the_catalog_beats_the_prefix():
    """A provider's own listing is evidence; the prefix is only the fallback."""
    from apps.gateway import cache

    cache.safe_set(cache.KEY_MODEL_OWNERS, {"claude-x": "openai"})

    assert routing.provider_for_model("claude-x") == "openai"
