"""Fail-open wrappers around the Django cache.

Every non-critical layer of the gateway (auth cache, cooldown, rate-limit snapshot,
routing cursor, pool version) reads state through these helpers. If Redis is down
the gateway must keep relaying traffic, so each helper degrades to a safe default
instead of raising.
"""

from __future__ import annotations

import logging
from typing import Any

from django.core.cache import cache

logger = logging.getLogger(__name__)

# --- Key names -------------------------------------------------------------
# Client key auth
KEY_CACHE = "gw:key:{token_hash}"
KEY_TOMBSTONE = "gw:key_tomb:{token_hash}"
KEY_TOUCH = "gw:key_touch:{token_hash}"
# Account pool
KEY_POOL_VERSION = "gw:pool:version"
# Cooldown / rate limit (shared with the naming used in docs/03)
KEY_COOLDOWN = "llm_proxy:cooldown:{fingerprint}"
KEY_SWITCHED_AT = "llm_proxy:switched_at:{fingerprint}"
KEY_RATELIMIT = "llm_proxy:ratelimit:{fingerprint}"
# Routing
KEY_RR_CURSOR = "gw:rr:cursor"
KEY_ROUTING_CONFIG = "gw:routing:config"
KEY_STICKY = "gw:sticky:{provider}:{key}"
# Account model catalog (ChatGPT pool)
KEY_PROBE_CATALOG = "gw:probe:catalog:{fingerprint}"
# Last probe model that answered for this account
KEY_PROBE_MODEL = "gw:probe:model:{fingerprint}"
# Codex client version seen from this account's real traffic (gates its model catalog)
KEY_CHATGPT_VERSION = "gw:chatgpt:version:{fingerprint}"
# Claude Code version seen from this account's real traffic (shown in the console)
KEY_CLAUDE_VERSION = "gw:claude:version:{fingerprint}"
# Newest published release of a CLI package, looked up in the npm registry
KEY_CLI_LATEST = "gw:cli:latest:{package}"
# Merged model list the public ``/api/v1/models`` answers with, per requested scope
KEY_MODEL_INDEX = "gw:models:index:{scope}"
# Which pool owns a model id, accumulated from every catalog read (used by routing)
KEY_MODEL_OWNERS = "gw:models:owners"
# Models one account refused while its quota was not the reason (a bare 429), per client class
KEY_MODEL_REFUSED = "gw:models:refused:{fingerprint}:{client_class}"
# Throttle for persisting a measured quota window
KEY_QUOTA_CAPTURE = "gw:quota:capture:{fingerprint}"

RATELIMIT_TTL = 8 * 24 * 60 * 60  # 8 days: longer than the weekly window
SWITCHED_AT_TTL = 8 * 24 * 60 * 60
KEY_TOUCH_TTL = 300


def safe_get(key: str, default: Any = None) -> Any:
    try:
        value = cache.get(key, default)
    except Exception:  # pragma: no cover - Redis outage path
        logger.debug("cache get failed for %s", key, exc_info=True)
        return default
    return default if value is None else value


def safe_set(key: str, value: Any, timeout: int | None = None) -> bool:
    try:
        cache.set(key, value, timeout)
    except Exception:  # pragma: no cover - Redis outage path
        logger.debug("cache set failed for %s", key, exc_info=True)
        return False
    return True


def safe_add(key: str, value: Any, timeout: int | None = None) -> bool:
    """Atomic ``set if absent``. Returns True only when this call created the key."""
    try:
        return bool(cache.add(key, value, timeout))
    except Exception:  # pragma: no cover - Redis outage path
        logger.debug("cache add failed for %s", key, exc_info=True)
        return False


def safe_delete(*keys: str) -> None:
    try:
        cache.delete_many(list(keys))
    except Exception:  # pragma: no cover - Redis outage path
        logger.debug("cache delete failed", exc_info=True)


def safe_incr(key: str) -> int | None:
    """Increment a counter, initialising it on first use. ``None`` when unavailable."""
    try:
        try:
            return int(cache.incr(key))
        except ValueError:
            cache.set(key, 1, None)
            return 1
    except Exception:  # pragma: no cover - Redis outage path
        logger.debug("cache incr failed for %s", key, exc_info=True)
        return None


def clear_all() -> None:
    try:
        cache.clear()
    except Exception:  # pragma: no cover - Redis outage path
        logger.debug("cache clear failed", exc_info=True)