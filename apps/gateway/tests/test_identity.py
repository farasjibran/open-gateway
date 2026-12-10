"""Token identity and encryption at rest."""

from __future__ import annotations

import pytest

from apps.gateway import crypto, tokens
from apps.gateway.models import AuthType


def test_fingerprint_is_stable_sha256_prefix():
    raw = "sk-ant-oat01-exampletoken-0000"
    assert tokens.fingerprint(raw) == tokens.fingerprint(raw)
    assert len(tokens.fingerprint(raw)) == 16
    assert tokens.fingerprint(raw) != tokens.fingerprint(raw + "x")


def test_label_keeps_only_head_and_tail():
    raw = "sk-ant-oat01-abcdefghijklmnop"
    label = tokens.label(raw)
    assert label.startswith("sk-ant-oat01")
    assert label.endswith(raw[-4:])
    assert len(label) < len(raw)


def test_label_of_short_token_does_not_leak_middle():
    assert tokens.label("abc") == "…"
    assert "abc" not in tokens.label("abcdefghij")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("sk-ant-oat01-xyz", AuthType.OAUTH),
        ("sk-ant-api03-xyz", AuthType.API_KEY),
        ("sk-proj-abc", AuthType.API_KEY),
        ("eyJhbGciOiJIUzI1NiJ9.payload.sig", AuthType.CHATGPT_OAUTH),
    ],
)
def test_detect_auth_type(raw, expected):
    assert tokens.detect_auth_type(raw) == expected


def test_generated_client_key_is_hashed_not_stored():
    raw, prefix, digest = tokens.generate_client_key()
    assert raw.startswith(tokens.CLIENT_KEY_PREFIX)
    assert prefix == raw[:12]
    assert digest == tokens.token_hash(raw)
    assert raw not in digest


def test_encrypt_decrypt_round_trip():
    raw = "sk-ant-api03-secret-value"
    ciphertext = crypto.encrypt(raw)
    assert raw not in ciphertext
    assert crypto.decrypt(ciphertext) == raw


def test_decrypt_with_a_different_key_fails(settings):
    ciphertext = crypto.encrypt("sk-ant-api03-secret-value")
    settings.GATEWAY_ENCRYPTION_KEY = ""
    settings.SECRET_KEY = "a-completely-different-secret-key"
    crypto.reset_cache()
    with pytest.raises(ValueError, match="cannot be decrypted"):
        crypto.decrypt(ciphertext)


def test_invalid_encryption_key_is_reported(settings):
    settings.GATEWAY_ENCRYPTION_KEY = "not-a-valid-fernet-key"
    crypto.reset_cache()
    with pytest.raises(ValueError, match="GATEWAY_ENCRYPTION_KEY"):
        crypto.encrypt("x")
    crypto.reset_cache()