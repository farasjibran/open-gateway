"""Client credential verification, caching and revocation."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from apps.gateway import accounts as accounts_service
from apps.gateway import cache as gateway_cache
from apps.gateway import clientauth, tokens
from apps.gateway.models import GatewayApiKey


def test_extract_token_prefers_bearer():
    headers = {"Authorization": "Bearer abc123", "x-api-key": "zzz"}
    assert clientauth.extract_token(headers) == "abc123"


def test_extract_token_falls_back_to_x_api_key():
    assert clientauth.extract_token({"x-api-key": "zzz"}) == "zzz"


def test_extract_token_accepts_bare_authorization():
    assert clientauth.extract_token({"Authorization": "raw-key"}) == "raw-key"


def test_authenticate_returns_identity(client_key):
    key, raw_key = client_key
    identity = clientauth.authenticate(raw_key)
    assert identity is not None
    assert identity.id == str(key.id)
    assert identity.label == "ci@example.com"


def test_authenticate_populates_cache(client_key):
    key, raw_key = client_key
    clientauth.authenticate(raw_key)
    cached = gateway_cache.safe_get(gateway_cache.KEY_CACHE.format(token_hash=key.token_hash))
    assert cached["id"] == str(key.id)


def test_authenticate_rejects_unknown_and_empty(db):
    assert clientauth.authenticate("") is None
    assert clientauth.authenticate("nope") is None


def test_authenticate_rejects_disabled_key(client_key):
    key, raw_key = client_key
    key.is_active = False
    key.save(update_fields=["is_active"])
    assert clientauth.authenticate(raw_key) is None


def test_authenticate_rejects_expired_key(client_key):
    key, raw_key = client_key
    key.expires_at = timezone.now() - timedelta(minutes=1)
    key.save(update_fields=["expires_at"])
    assert clientauth.authenticate(raw_key) is None


def test_authenticate_rejects_revoked_key(client_key):
    key, raw_key = client_key
    key.revoked_at = timezone.now()
    key.is_active = False
    key.save(update_fields=["revoked_at", "is_active"])
    assert clientauth.authenticate(raw_key) is None


def test_revoke_beats_a_warm_cache(client_key):
    """A cached key must stop working as soon as it is revoked, not 60s later."""
    key, raw_key = client_key
    assert clientauth.authenticate(raw_key) is not None
    accounts_service.revoke_client_key(key)
    assert clientauth.authenticate(raw_key) is None


def test_tombstone_blocks_repopulation(client_key):
    key, raw_key = client_key
    gateway_cache.safe_set(gateway_cache.KEY_TOMBSTONE.format(token_hash=key.token_hash), 1, 60)
    assert clientauth.authenticate(raw_key) is None
    assert gateway_cache.safe_get(gateway_cache.KEY_CACHE.format(token_hash=key.token_hash)) is None


def test_last_used_is_throttled(client_key):
    key, raw_key = client_key
    clientauth.authenticate(raw_key)
    key.refresh_from_db()
    first = key.last_used_at
    assert first is not None

    GatewayApiKey.objects.filter(pk=key.pk).update(last_used_at=None)
    clientauth.authenticate(raw_key)
    key.refresh_from_db()
    # Second call inside the 5 minute touch window must not write again.
    assert key.last_used_at is None


def test_touch_window_expires(settings, client_key):
    key, raw_key = client_key
    clientauth.authenticate(raw_key)
    gateway_cache.safe_delete(gateway_cache.KEY_TOUCH.format(token_hash=key.token_hash))
    GatewayApiKey.objects.filter(pk=key.pk).update(last_used_at=None)
    clientauth.authenticate(raw_key)
    key.refresh_from_db()
    assert key.last_used_at is not None


def test_create_client_key_never_stores_the_raw_value(db):
    key, raw_key = accounts_service.create_client_key(name="laptop")
    assert key.token_hash == tokens.token_hash(raw_key)
    assert raw_key not in key.token_hash
    assert key.token_prefix == raw_key[:12]


def test_create_client_key_requires_a_name(db):
    with pytest.raises(accounts_service.AccountError, match="Nama key"):
        accounts_service.create_client_key(name="  ")