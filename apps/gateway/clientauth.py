"""Client credential verification for the proxy endpoints.

Anthropic SDKs send ``Authorization: Bearer <key>`` or ``x-api-key: <key>``; OpenAI
SDKs always send ``Authorization``. Lookup goes through a 60 second Redis cache because
this runs on every proxied request.

Revocation uses a tombstone: the tombstone is written *before* the cache entry is
dropped, and a read that repopulates the cache re-checks the tombstone after writing.
Without that dance a key revoked mid-flight could stay valid for the remainder of its
cache TTL.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

from django.conf import settings
from django.utils import timezone

from . import cache
from .models import GatewayApiKey
from .tokens import token_hash

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ClientIdentity:
    id: str
    name: str
    owner_email: str
    token_prefix: str
    token_hash: str

    @property
    def label(self) -> str:
        return self.owner_email or self.name


def extract_token(headers) -> str:
    """``Authorization: Bearer`` wins, ``x-api-key`` is the fallback."""
    authorization = (headers.get("Authorization") or "").strip()
    if authorization:
        if authorization.lower().startswith("bearer "):
            return authorization[7:].strip()
        return authorization
    return (headers.get("x-api-key") or "").strip()


def _is_usable(row: GatewayApiKey, now: datetime) -> bool:
    if not row.is_active or row.revoked_at is not None:
        return False
    return row.expires_at is None or row.expires_at > now


def _identity(row: GatewayApiKey) -> ClientIdentity:
    return ClientIdentity(
        id=str(row.id),
        name=row.name,
        owner_email=row.owner_email,
        token_prefix=row.token_prefix,
        token_hash=row.token_hash,
    )


def _payload(identity: ClientIdentity) -> dict:
    return {
        "id": identity.id,
        "name": identity.name,
        "owner_email": identity.owner_email,
        "token_prefix": identity.token_prefix,
    }


def _from_payload(raw_hash: str, payload: dict) -> ClientIdentity | None:
    try:
        return ClientIdentity(
            id=str(payload["id"]),
            name=payload.get("name", ""),
            owner_email=payload.get("owner_email", ""),
            token_prefix=payload.get("token_prefix", ""),
            token_hash=raw_hash,
        )
    except (KeyError, TypeError):
        return None


def _touch(raw_hash: str) -> None:
    """Update ``last_used_at`` at most once per 5 minutes per key."""
    if not cache.safe_add(cache.KEY_TOUCH.format(token_hash=raw_hash), 1, settings.GATEWAY_KEY_TOUCH_SECONDS):
        return
    try:
        GatewayApiKey.objects.filter(token_hash=raw_hash).update(last_used_at=timezone.now())
    except Exception:  # pragma: no cover - audit nicety, never fatal
        logger.debug("last_used_at update failed", exc_info=True)


def authenticate(raw_key: str) -> ClientIdentity | None:
    """Resolve a raw client key to an identity, or ``None`` when it is not usable."""
    raw_key = (raw_key or "").strip()
    if not raw_key:
        return None

    raw_hash = token_hash(raw_key)
    cached = cache.safe_get(cache.KEY_CACHE.format(token_hash=raw_hash))
    if isinstance(cached, dict):
        identity = _from_payload(raw_hash, cached)
        if identity is not None:
            _touch(raw_hash)
            return identity

    try:
        row = GatewayApiKey.objects.get(token_hash=raw_hash)
    except GatewayApiKey.DoesNotExist:
        return None

    if not _is_usable(row, timezone.now()):
        cache.safe_delete(cache.KEY_CACHE.format(token_hash=raw_hash))
        return None

    identity = _identity(row)
    tombstone_key = cache.KEY_TOMBSTONE.format(token_hash=raw_hash)
    if cache.safe_get(tombstone_key):
        # Revoked while this request was reading the DB.
        return None
    cache.safe_set(
        cache.KEY_CACHE.format(token_hash=raw_hash),
        _payload(identity),
        settings.GATEWAY_KEY_CACHE_SECONDS,
    )
    if cache.safe_get(tombstone_key):
        cache.safe_delete(cache.KEY_CACHE.format(token_hash=raw_hash))
        return None

    _touch(raw_hash)
    return identity


def revoke(raw_hash: str) -> None:
    """Tombstone first, then drop the cache entry. Order matters."""
    tombstone_key = cache.KEY_TOMBSTONE.format(token_hash=raw_hash)
    cache.safe_set(tombstone_key, 1, settings.GATEWAY_KEY_CACHE_SECONDS)
    cache.safe_delete(cache.KEY_CACHE.format(token_hash=raw_hash))


def touch_now(raw_hash: str) -> None:
    """Force a ``last_used_at`` write (used right after a successful proxy call)."""
    try:
        GatewayApiKey.objects.filter(token_hash=raw_hash).update(last_used_at=timezone.now())
    except Exception:  # pragma: no cover
        logger.debug("last_used_at update failed", exc_info=True)


def reset_cache(raw_hash: str) -> None:
    """Drop the cached entry without a tombstone (used after editing a key)."""
    cache.safe_delete(cache.KEY_CACHE.format(token_hash=raw_hash))