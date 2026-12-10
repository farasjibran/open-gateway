"""Quota-sharing strategies.

``select_candidates`` always returns the full ordered list of active accounts, not a
single pick: if account #1 answers with a failover error the proxy loop simply moves
to #2. Every strategy shares one contract:

    final_candidates = order_by_strategy(healthy) + cooling_sorted_by_expiry
"""

from __future__ import annotations

import logging
import random
from typing import Sequence

from . import cache, clock, cooldown, ratelimit, session
from .models import Provider, RoutingConfig, RoutingStrategy
from .pool import PoolAccount

logger = logging.getLogger(__name__)

MAX_WEIGHT = 20

#: Last resort when the cached catalog does not know a model id yet. The pools name their
#: models distinctly enough for this to be safe: ``claude-*`` is answered by Anthropic and
#: ``gpt-*`` / ``codex-*`` by OpenAI (Codex included).
MODEL_PREFIXES = (
    ("claude-", Provider.ANTHROPIC),
    ("gpt-", Provider.OPENAI),
    ("codex-", Provider.OPENAI),
    ("o1-", Provider.OPENAI),
    ("o3-", Provider.OPENAI),
    ("o4-", Provider.OPENAI),
)

#: What a caller should hit instead when the model belongs to the other pool.
POOL_SURFACE = {
    Provider.ANTHROPIC: "/api/v1/messages",
    Provider.OPENAI: "/api/v1/chat/completions atau /api/v1/responses",
}
POOL_NAME = {Provider.ANTHROPIC: "Claude", Provider.OPENAI: "ChatGPT"}


def provider_for_model(model: str) -> str | None:
    """Which pool a model id belongs to, or ``None`` when nothing says.

    Both pools are published through one model list, so an OpenAI shaped client can ask for a
    Claude id. Relaying that to a ChatGPT account only earns
    ``The 'claude-...' model is not supported when using Codex with a ChatGPT account``, which
    blames the credential for a routing mistake. Evidence first: the cached model index built
    from the provider catalogs. Then the id prefix, for a model newer than that cache.
    """
    name = (model or "").strip()
    if not name:
        return None
    known = cache.safe_get(cache.KEY_MODEL_OWNERS)
    if isinstance(known, dict):
        owner = known.get(name)
        if owner in Provider.values:
            return str(owner)
    lowered = name.lower()
    for prefix, provider in MODEL_PREFIXES:
        if lowered.startswith(prefix):
            return provider
    return None


def wrong_pool_message(dialect_name: str, model: str, provider: str) -> str:
    """Name the pool that serves this model and the surface that reaches it."""
    return (
        f"Model {model} dilayani pool {POOL_NAME.get(provider, provider)}, sedangkan "
        f"endpoint ini melayani pool {dialect_name}. Kirim model itu ke "
        f"{POOL_SURFACE.get(provider, 'endpoint yang sesuai')}, atau pilih model dengan "
        f"owned_by={provider} dari daftar /api/v1/models."
    )


def active_strategy() -> str:
    """Routing strategy from the singleton row, cached for 60s."""
    cached = cache.safe_get(cache.KEY_ROUTING_CONFIG)
    if isinstance(cached, dict) and cached.get("strategy"):
        return str(cached["strategy"])
    strategy = RoutingConfig.load().strategy
    cache.safe_set(cache.KEY_ROUTING_CONFIG, {"strategy": strategy}, 60)
    return strategy


def set_strategy(strategy: str) -> str:
    if strategy not in RoutingStrategy.values:
        raise ValueError(f"unknown routing strategy: {strategy}")
    config = RoutingConfig.load()
    config.strategy = strategy
    config.save()
    cache.safe_set(cache.KEY_ROUTING_CONFIG, {"strategy": strategy}, 60)
    return strategy


def next_cursor(modulo: int) -> int:
    """Atomic rotation index. Falls back to a random index when Redis is unavailable."""
    if modulo <= 0:
        return 0
    value = cache.safe_incr(cache.KEY_RR_CURSOR)
    if value is None:
        return random.randrange(modulo)
    return (value - 1) % modulo


def _rotate(items: Sequence[PoolAccount], offset: int) -> list[PoolAccount]:
    if not items:
        return []
    offset %= len(items)
    return list(items[offset:]) + list(items[:offset])


def _order_priority(accounts: Sequence[PoolAccount]) -> list[PoolAccount]:
    # ``pool.get_accounts`` already sorts by (priority, created_at); keep it stable.
    return sorted(accounts, key=lambda account: account.priority)


def _order_round_robin(accounts: Sequence[PoolAccount]) -> list[PoolAccount]:
    base = _order_priority(accounts)
    return _rotate(base, next_cursor(len(base)))


def _weighted_slots(accounts: Sequence[PoolAccount]) -> list[PoolAccount]:
    """Interleaved weight slots (smooth weighted round robin).

    A contiguous layout (``[A, A, A, B]``) hands A three requests in a row, which for a
    single client looks exactly like a pool of one. This picks, for every slot ``k``, the
    account with the highest ``weight * (k + 1) - placed * total``, which is the closed
    form of the classic smooth WRR: weights stay exact and the picks are spread out.
    """
    weights = {
        account.id: max(1, min(MAX_WEIGHT, account.weight or 1)) for account in accounts
    }
    total = sum(weights.values())
    placed = dict.fromkeys(weights, 0)
    slots: list[PoolAccount] = []
    for index in range(total):
        best: PoolAccount | None = None
        best_score = 0.0
        for account in accounts:
            score = weights[account.id] * (index + 1) - placed[account.id] * total
            if best is None or score > best_score:
                best, best_score = account, float(score)
        if best is None:  # pragma: no cover - accounts is never empty here
            break
        slots.append(best)
        placed[best.id] += 1
    return slots


def _order_weighted(accounts: Sequence[PoolAccount]) -> list[PoolAccount]:
    """Smooth weighted rotation: the expanded cycle starts at the shared cursor."""
    base = _order_priority(accounts)
    slots = _weighted_slots(base)
    if not slots:
        return []
    rotated = _rotate(slots, next_cursor(len(slots)))
    ordered: list[PoolAccount] = []
    seen: set[str] = set()
    for account in rotated:
        if account.id in seen:
            continue
        seen.add(account.id)
        ordered.append(account)
    # Slots are truncated by dedupe, so nothing is dropped while every weight >= 1.
    return ordered


def _order_sticky(
    accounts: Sequence[PoolAccount], session_key: str, provider: str
) -> list[PoolAccount]:
    """Pinned account first, everything else in priority order as fallback."""
    base = _order_priority(accounts)
    if not session_key:
        return base
    pinned = session.lookup(provider, session_key)
    if not pinned:
        return base
    remainder = [account for account in base if account.id != pinned]
    for account in base:
        if account.id == pinned:
            return [account, *remainder]
    # The pinned account left the pool or is cooling: fall through and rebind on success.
    return base


def _order_least_utilization(accounts: Sequence[PoolAccount], now: float) -> list[PoolAccount]:
    base = _order_round_robin(accounts)  # rotation provides a stable, fair tie-break
    scores = {
        account.id: ratelimit.max_utilization(ratelimit.load(account.token_fingerprint), now)
        for account in base
    }
    return sorted(base, key=lambda account: scores[account.id])


def _split(
    accounts: Sequence[PoolAccount], now: float
) -> tuple[list[PoolAccount], list[tuple[float, PoolAccount]]]:
    healthy: list[PoolAccount] = []
    cooling: list[tuple[float, PoolAccount]] = []
    for account in accounts:
        expiry = cooldown.until(account.token_fingerprint)
        if expiry > now:
            cooling.append((expiry, account))
        else:
            healthy.append(account)
    cooling.sort(key=lambda item: item[0])
    return healthy, cooling


def select_candidates(
    provider: str,
    accounts: Sequence[PoolAccount] | None = None,
    *,
    now: float | None = None,
    strategy: str | None = None,
    session_key: str = "",
) -> list[PoolAccount]:
    """Order every active account of a provider for this request."""
    from . import pool  # local import keeps the module import graph acyclic

    now = clock.now() if now is None else now
    strategy = strategy or active_strategy()
    if accounts is None:
        accounts = pool.get_accounts(provider)
    if not accounts:
        return []

    healthy, cooling = _split(accounts, now)

    if strategy == RoutingStrategy.ROUND_ROBIN:
        ordered_healthy = _order_round_robin(healthy)
    elif strategy == RoutingStrategy.WEIGHTED_ROUND_ROBIN:
        ordered_healthy = _order_weighted(healthy)
    elif strategy == RoutingStrategy.LEAST_UTILIZATION:
        ordered_healthy = _order_least_utilization(healthy, now)
    elif strategy == RoutingStrategy.STICKY_SESSION:
        ordered_healthy = _order_sticky(healthy, session_key, provider)
    else:
        ordered_healthy = _order_priority(healthy)

    return ordered_healthy + [account for _, account in cooling]


def describe(accounts: Sequence[PoolAccount], now: float | None = None) -> list[dict]:
    """Diagnostic view of the current ordering (used by tests and the routing page)."""
    now = clock.now() if now is None else now
    rows = []
    for index, account in enumerate(accounts):
        rows.append(
            {
                "index": index,
                "account": account,
                "cooling": cooldown.until(account.token_fingerprint) > now,
                "utilization": ratelimit.max_utilization(
                    ratelimit.load(account.token_fingerprint), now
                ),
            }
        )
    return rows


def providers() -> list[str]:
    return Provider.values


__all__ = [
    "active_strategy",
    "set_strategy",
    "select_candidates",
    "next_cursor",
    "describe",
    "providers",
]