"""Encryption at rest for upstream account tokens (Fernet / AES-128-CBC + HMAC).

``GATEWAY_ENCRYPTION_KEY`` holds a urlsafe base64 32-byte key. When it is absent
the key is derived from ``DJANGO_SECRET_KEY`` so a fresh checkout runs without
configuration; that fallback is logged loudly because rotating SECRET_KEY would
then make stored tokens undecryptable.
"""

from __future__ import annotations

import base64
import hashlib
import logging
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings

logger = logging.getLogger(__name__)

_warned = False


@lru_cache(maxsize=1)
def _fernet() -> Fernet:
    raw_key = (getattr(settings, "GATEWAY_ENCRYPTION_KEY", "") or "").strip()
    if raw_key:
        try:
            return Fernet(raw_key.encode("utf-8"))
        except (ValueError, TypeError) as exc:
            raise ValueError(
                "GATEWAY_ENCRYPTION_KEY must be a urlsafe base64 encoded 32-byte key. "
                "Generate one with: python -c \"from cryptography.fernet import Fernet; "
                'print(Fernet.generate_key().decode())"'
            ) from exc

    global _warned
    if not _warned:
        logger.warning(
            "GATEWAY_ENCRYPTION_KEY is not set; deriving the encryption key from "
            "DJANGO_SECRET_KEY. Set GATEWAY_ENCRYPTION_KEY before storing real tokens."
        )
        _warned = True
    derived = hashlib.sha256(settings.SECRET_KEY.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(derived))


def encrypt(plaintext: str) -> str:
    return _fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt(ciphertext: str) -> str:
    """Decrypt a stored token. Raises ``ValueError`` when the key no longer matches."""
    try:
        return _fernet().decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, TypeError) as exc:
        raise ValueError(
            "Stored account token cannot be decrypted with the current "
            "GATEWAY_ENCRYPTION_KEY. Rotate the account token to re-encrypt it."
        ) from exc


def reset_cache() -> None:
    """Drop the cached Fernet instance (used after settings changes in tests)."""
    _fernet.cache_clear()