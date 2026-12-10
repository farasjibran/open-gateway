"""The active upstream account pool.

Two requirements pull in opposite directions: the proxy hot path must not query the
DB and decrypt tokens on every request, and plaintext tokens must never be written to
Redis. The compromise is a per-process cache of decrypted accounts plus a shared
version counter in Redis. Every CRUD change bumps the counter, so each worker notices
the change on its next request and reloads from the DB.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, replace

from django.conf import settings

from . import cache, crypto
from .models import HealthStatus, Provider, UpstreamAccount

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PoolAccount:
    """A pool member with its token decrypted. Never serialise this to Redis."""

    id: str
    provider: str
    name: str
    auth_type: str
    token: str
    token_fingerprint: str
    token_label: str
    priority: int
    weight: int
    base_url: str
    health_status: str = HealthStatus.UNKNOWN


_local: dict[str, tuple[int, float, list[PoolAccount]]] = {}
_lock = threading.Lock()


def current_version() -> int:
    value = cache.safe_get(cache.KEY_POOL_VERSION)
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def invalidate(provider: str | None = None) -> None:
    """Bump the shared pool version so every worker reloads. Call from all CRUD paths."""
    with _lock:
        if provider is None:
            _local.clear()
        else:
            _local.pop(provider, None)
    cache.safe_incr(cache.KEY_POOL_VERSION)


def _build(row: UpstreamAccount) -> PoolAccount | None:
    try:
        token = crypto.decrypt(row.encrypted_token)
    except ValueError:
        logger.error(
            "skipping account %s: stored token cannot be decrypted with the current key", row.id
        )
        return None
    return PoolAccount(
        id=str(row.id),
        provider=row.provider,
        name=row.name,
        auth_type=row.auth_type,
        token=token,
        token_fingerprint=row.token_fingerprint,
        token_label=row.token_label,
        priority=row.priority,
        weight=row.weight,
        base_url=row.base_url,
        health_status=row.health_status,
    )


def get_accounts(provider: str, *, force: bool = False) -> list[PoolAccount]:
    """All active accounts for a provider, ordered by ``(priority, created_at)``."""
    ttl = settings.GATEWAY_POOL_CACHE_SECONDS
    version = current_version()
    now = time.monotonic()

    if not force:
        with _lock:
            entry = _local.get(provider)
        if entry and entry[0] == version and entry[1] > now:
            return entry[2]

    rows = list(
        UpstreamAccount.objects.filter(provider=provider, is_active=True)
        .order_by("priority", "created_at")
        .iterator()
    )
    accounts = [account for row in rows if (account := _build(row)) is not None]

    with _lock:
        _local[provider] = (version, now + ttl, accounts)
    return accounts


def get_account(account_id: str, *, force: bool = False) -> PoolAccount | None:
    for provider in (Provider.ANTHROPIC, Provider.OPENAI):
        for account in get_accounts(provider, force=force):
            if account.id == str(account_id):
                return account
    return None


def update_health(provider: str, account_id: str, status: str) -> None:
    """Refresh one cached account's health in place.

    Bumping the shared version instead would make every worker reload and decrypt the
    whole pool, which is far more work than the value of one badge.
    """
    if not provider or not account_id:
        return
    with _lock:
        entry = _local.get(provider)
        if not entry:
            return
        version, expires_at, accounts = entry
        replaced = [
            replace(account, health_status=status) if account.id == account_id else account
            for account in accounts
        ]
        _local[provider] = (version, expires_at, replaced)


def reset_local_cache() -> None:
    """Test helper: drop the in-process cache without touching the shared counter."""
    with _lock:
        _local.clear()