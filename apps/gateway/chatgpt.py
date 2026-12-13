"""ChatGPT subscription credentials: reading a Codex login and keeping it alive.

A ChatGPT subscription is reached through the Codex OAuth flow, not through an API key.
``codex login`` writes ``~/.codex/auth.json`` with an access token, a refresh token and
the workspace id. Two facts about that flow shape everything here.

**The access token is short lived.** The one in a real ``auth.json`` carries
``iat``/``exp`` ten days apart. Pasting that token into the pool therefore means the
account dies ten days later, with a 401 nobody can explain.

**A second login revokes the first.** ``codex login`` calls ``logout_with_revoke``
before it opens the browser (``codex-rs/cli/src/login.rs``), and the revoke posts the
current refresh token to ``https://auth.openai.com/oauth/revoke``. So logging a second
account in on the same ``CODEX_HOME`` kills the first one. The fix is a separate
``CODEX_HOME`` per account, which is why this module can read a login from any
directory, not only from ``~/.codex``.

What this module does:

* read a Codex login file and pull the access token, the refresh token, the workspace
  id, the plan type and the email out of it,
* refresh the access token with the refresh token, in the same shape the Codex CLI uses
  (``grant_type=refresh_token``, ``client_id``, JSON body, ``POST /oauth/token``),
* refresh proactively, before the access token expires, so an idle account does not die.

The refresh token is as sensitive as the access token: it can mint a new access token.
It is therefore stored encrypted, next to the access token, and never leaves the
process except in the request to the issuer.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from django.conf import settings

from . import upstream

logger = logging.getLogger(__name__)

#: The OAuth client the Codex CLI registers. The issuer rejects a refresh from any other
#: client id, so this is not a preference: it is the contract of the flow.
CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"

#: Where the refresh happens, and where a login can be revoked.
TOKEN_URL = "https://auth.openai.com/oauth/token"
REVOKE_URL = "https://auth.openai.com/oauth/revoke"

#: The claims the ChatGPT token carries, namespaced by the issuer.
AUTH_CLAIM = "https://api.openai.com/auth"
PROFILE_CLAIM = "https://api.openai.com/profile"

#: How long before the expiry an access token is refreshed proactively. The Codex CLI
#: uses the same five minute window (``CHATGPT_ACCESS_TOKEN_REFRESH_WINDOW_MINUTES``).
REFRESH_WINDOW_SECONDS = 5 * 60

#: The default Codex home. Every other home is a separate account, so a login in one of
#: them cannot revoke the accounts in the others.
DEFAULT_CODEX_HOME = "~/.codex"


class ChatGPTAuthError(ValueError):
    """Raised for a login file or a refresh answer the gateway cannot use."""


@dataclass(slots=True)
class CodexLogin:
    """One ChatGPT subscription login, as read from a Codex auth file."""

    access_token: str
    refresh_token: str = ""
    account_id: str = ""
    email: str = ""
    plan_type: str = ""
    expires_at: float | None = None

    def needs_refresh(self, now: float, window: float = REFRESH_WINDOW_SECONDS) -> bool:
        """True when the access token is expired, or expires within ``window`` seconds."""
        if self.expires_at is None:
            return False
        return self.expires_at - now <= window


def _decode_jwt_claims(token: str) -> dict[str, Any]:
    """The claim set of a JWT, without verifying the signature.

    The signature is the issuer's business. We only read claims that the issuer itself
    put in the token it just handed us, and only to describe the account to the operator.
    """
    parts = token.split(".")
    if len(parts) < 2:
        return {}
    payload = parts[1]
    payload += "=" * (-len(payload) % 4)
    try:
        raw = base64.urlsafe_b64decode(payload.encode("ascii"))
    except (binascii.Error, ValueError, UnicodeEncodeError):
        return {}
    try:
        claims = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return {}
    return claims if isinstance(claims, dict) else {}


def describe_access_token(access_token: str) -> dict[str, Any]:
    """What the access token says about the account: id, email, plan, expiry.

    Returns an empty mapping for a token that is not a JWT. A subscription token is
    always one, but the gateway must not crash on a token that is not.
    """
    claims = _decode_jwt_claims(access_token)
    if not claims:
        return {}
    auth = claims.get(AUTH_CLAIM)
    auth = auth if isinstance(auth, dict) else {}
    profile = claims.get(PROFILE_CLAIM)
    profile = profile if isinstance(profile, dict) else {}

    expires_at = claims.get("exp")
    try:
        expires_at = float(expires_at) if expires_at is not None else None
    except (TypeError, ValueError):
        expires_at = None

    return {
        "account_id": str(auth.get("chatgpt_account_id") or ""),
        "email": str(profile.get("email") or ""),
        "plan_type": str(auth.get("chatgpt_plan_type") or ""),
        "expires_at": expires_at,
    }


def parse_codex_auth(document: Mapping[str, Any]) -> CodexLogin:
    """Read one Codex login out of a parsed ``auth.json``.

    The file keeps the tokens under ``tokens``; the workspace id is the account the
    subscription is billed to, and it is not always the one the token was issued for.
    """
    tokens = document.get("tokens")
    if not isinstance(tokens, Mapping):
        raise ChatGPTAuthError(
            "File auth.json ini tidak punya blok 'tokens'. "
            "Isi file itu hasil dari `codex login`, bukan file lain."
        )
    access_token = str(tokens.get("access_token") or "").strip()
    if not access_token:
        raise ChatGPTAuthError("File auth.json ini tidak punya access_token.")

    described = describe_access_token(access_token)
    return CodexLogin(
        access_token=access_token,
        refresh_token=str(tokens.get("refresh_token") or "").strip(),
        account_id=str(tokens.get("account_id") or "").strip() or described.get("account_id", ""),
        email=described.get("email", ""),
        plan_type=described.get("plan_type", ""),
        expires_at=described.get("expires_at"),
    )


def read_codex_auth(path: str | os.PathLike[str]) -> CodexLogin:
    """Read a Codex login file from disk."""
    file = Path(path).expanduser()
    try:
        document = json.loads(file.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ChatGPTAuthError(
            f"File {file} tidak ada. Jalankan `codex login` di CODEX_HOME itu dulu."
        ) from exc
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise ChatGPTAuthError(f"File {file} tidak bisa dibaca: {exc}") from exc
    if not isinstance(document, Mapping):
        raise ChatGPTAuthError(f"File {file} bukan JSON object.")
    return parse_codex_auth(document)


def codex_home_for(name: str) -> Path:
    """The Codex home that belongs to one account.

    Each account needs its own home, because ``codex login`` revokes whatever is logged
    in under the home it uses. A name that is not a plain directory name is refused, so
    the path cannot escape the base directory.
    """
    base = Path(settings.GATEWAY_CHATGPT_CODEX_HOMES).expanduser()
    cleaned = "".join(char for char in name if char.isalnum() or char in "-_.").strip(".")
    if not cleaned:
        raise ChatGPTAuthError("Nama akun untuk CODEX_HOME tidak boleh kosong.")
    return base / cleaned


def refresh_request_body(refresh_token: str, client_id: str = CLIENT_ID) -> dict[str, str]:
    """The body of a refresh request, in the shape the issuer accepts.

    The Codex CLI sends this as JSON, not as a form (``codex-rs/login/src/oauth/client.rs``
    uses ``TokenEncoding::Json``), and names the grant ``refresh_token``.
    """
    return {
        "grant_type": "refresh_token",
        "client_id": client_id,
        "refresh_token": refresh_token,
    }


@dataclass(slots=True)
class RefreshResult:
    """What a refresh returned."""

    access_token: str
    refresh_token: str = ""
    account_id: str = ""
    email: str = ""
    plan_type: str = ""
    expires_at: float | None = None

    @property
    def rotated(self) -> bool:
        """True when the issuer handed back a different refresh token.

        The issuer rotates the refresh token on every refresh. Keeping the new one and
        dropping the old is what keeps the next refresh possible.
        """
        return bool(self.refresh_token)


async def refresh_access_token(
    refresh_token: str,
    *,
    client: httpx.AsyncClient | None = None,
    token_url: str | None = None,
    client_id: str = CLIENT_ID,
    timeout: float | None = None,
) -> RefreshResult:
    """Exchange a refresh token for a fresh access token.

    Raises ``ChatGPTAuthError`` when the issuer refuses. The refusal is not always the
    end of the road: a token that was revoked because the operator logged out cannot be
    refreshed, but a token that merely expired can.

    The client defaults to the shared one-shot client, so a caller outside the request
    path does not reuse a pooled client's sockets on a different event loop.
    """
    if not refresh_token:
        raise ChatGPTAuthError("Akun ini tidak punya refresh_token, jadi tidak bisa disegarkan.")
    timeout = timeout if timeout is not None else float(settings.GATEWAY_CHATGPT_TIMEOUT_SECONDS)
    url = token_url or settings.GATEWAY_CHATGPT_TOKEN_URL

    if client is None:
        async with upstream.one_shot_client() as owned:
            return await _post_refresh(
                owned, url, refresh_token, client_id, timeout
            )
    return await _post_refresh(client, url, refresh_token, client_id, timeout)


async def _post_refresh(
    client: httpx.AsyncClient,
    url: str,
    refresh_token: str,
    client_id: str,
    timeout: float,
) -> RefreshResult:
    """The refresh exchange itself, against a client the caller owns."""
    try:
        response = await client.post(
            url,
            json=refresh_request_body(refresh_token, client_id),
            headers={"content-type": "application/json"},
            timeout=timeout,
        )
    except httpx.HTTPError as exc:
        raise ChatGPTAuthError(
            f"Tidak bisa menghubungi {url}: {exc.__class__.__name__}"
        ) from exc

    if response.status_code != 200:
        raise ChatGPTAuthError(_refresh_error_detail(response))

    try:
        payload = response.json()
    except ValueError as exc:
        raise ChatGPTAuthError("Issuer mengembalikan body yang bukan JSON.") from exc
    if not isinstance(payload, Mapping):
        raise ChatGPTAuthError("Issuer mengembalikan JSON yang bukan object.")

    access_token = str(payload.get("access_token") or "").strip()
    if not access_token:
        raise ChatGPTAuthError("Issuer tidak mengembalikan access_token.")

    described = describe_access_token(access_token)
    return RefreshResult(
        access_token=access_token,
        refresh_token=str(payload.get("refresh_token") or "").strip(),
        account_id=described.get("account_id", ""),
        email=described.get("email", ""),
        plan_type=described.get("plan_type", ""),
        expires_at=described.get("expires_at"),
    )


def _refresh_error_detail(response: httpx.Response) -> str:
    """One line about why the issuer refused, without echoing the token back."""
    detail = ""
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, Mapping):
        error = payload.get("error")
        if isinstance(error, Mapping):
            detail = str(error.get("message") or error.get("code") or "")
        elif isinstance(error, str):
            detail = error
        if not detail:
            detail = str(payload.get("message") or "")
    if not detail:
        detail = response.text[:200]
    return f"Refresh token ditolak issuer (HTTP {response.status_code}): {detail.strip()}"


def is_revoked(detail: str) -> bool:
    """True when a refusal says the grant is gone for good.

    The issuer names the reason in the error code: a revoked or reused refresh token
    needs a fresh login, while an expired access token is what a refresh fixes.
    """
    lowered = detail.lower()
    return any(
        marker in lowered
        for marker in (
            "refresh_token_invalidated",
            "refresh_token_reused",
            "refresh_token_expired",
            "invalid_grant",
            "revoked",
            "already used",
        )
    )


__all__ = [
    "AUTH_CLAIM",
    "CLIENT_ID",
    "ChatGPTAuthError",
    "CodexLogin",
    "DEFAULT_CODEX_HOME",
    "PROFILE_CLAIM",
    "REFRESH_WINDOW_SECONDS",
    "REVOKE_URL",
    "RefreshResult",
    "TOKEN_URL",
    "codex_home_for",
    "describe_access_token",
    "is_revoked",
    "parse_codex_auth",
    "read_codex_auth",
    "refresh_access_token",
    "refresh_request_body",
]
