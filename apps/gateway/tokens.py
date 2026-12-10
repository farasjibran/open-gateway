"""Token identity helpers.

Raw upstream tokens never leave this module's callers: everything that is logged,
cached in Redis, sent to the audit table or rendered in the UI uses one of the two
derived identifiers below.
"""

from __future__ import annotations

import hashlib
import secrets

from .models import AuthType, Provider

CLIENT_KEY_PREFIX = "gw_"


def fingerprint(raw_token: str) -> str:
    """Stable 16-char identifier for a token: ``sha256(raw)[:16]``."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()[:16]


def token_hash(raw_token: str) -> str:
    """Full sha256 hex digest, used as the client API key lookup key."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def label(raw_token: str) -> str:
    """Display-safe token label: first 12 and last 4 characters."""
    if len(raw_token) <= 16:
        return "…" + raw_token[-4:] if len(raw_token) > 4 else "…"
    return f"{raw_token[:12]}…{raw_token[-4:]}"


def detect_auth_type(raw_token: str) -> str:
    """Infer the credential kind from its prefix."""
    token = raw_token.strip()
    if token.startswith("sk-ant-oat"):
        return AuthType.OAUTH
    if token.startswith("sk-ant-api"):
        return AuthType.API_KEY
    if token.startswith("sk-"):
        return AuthType.API_KEY
    if token.startswith("ey") or "." in token:
        # JWT-shaped ChatGPT subscription access token.
        return AuthType.CHATGPT_OAUTH
    return AuthType.API_KEY


def default_provider_for_auth_type(auth_type: str) -> str:
    if auth_type == AuthType.CHATGPT_OAUTH:
        return Provider.OPENAI
    return Provider.ANTHROPIC


def generate_client_key() -> tuple[str, str, str]:
    """Return ``(raw_key, prefix, sha256_hash)`` for a newly issued client key."""
    raw = CLIENT_KEY_PREFIX + secrets.token_urlsafe(32)
    return raw, raw[:12], token_hash(raw)