"""Account and client-key management, shared by the console views and the JSON API.

Every mutation that can change what the proxy sees ends with an explicit cache
invalidation: the account pool version and the routing config are cached, so CRUD that
forgets to bump them leaves a worker serving a stale pool.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from asgiref.sync import sync_to_async
from django.db import transaction
from django.utils import timezone

from . import chatgpt, clientauth, clock, cooldown, crypto, pool, ratelimit, tokens
from .models import AuthType, GatewayApiKey, HealthStatus, KeyPurpose, Provider, UpstreamAccount

logger = logging.getLogger(__name__)


class AccountError(ValueError):
    """Raised for input a form or API call should show back to the operator."""


#: Credential kinds that can only ever belong to one provider. ``api_key`` is deliberately
#: absent: ``sk-...`` is valid on both sides, so the pool the operator chose wins.
PROVIDER_LOCKED_AUTH_TYPES = {
    AuthType.OAUTH: Provider.ANTHROPIC,
    AuthType.CHATGPT_OAUTH: Provider.OPENAI,
}


def validate_pair(provider: str, auth_type: str) -> None:
    """Reject a credential kind that cannot exist in the chosen pool."""
    expected = PROVIDER_LOCKED_AUTH_TYPES.get(auth_type)
    if expected is None or expected == provider:
        return
    raise AccountError(
        f"Kredensial {AuthType(auth_type).label} hanya berlaku untuk pool "
        f"{Provider(expected).label}, bukan {Provider(provider).label}. "
        "Pindah tab provider lalu tambahkan ulang."
    )


def create_client_key(
    *, name: str, owner_email: str = "", expires_at=None, purpose: str = KeyPurpose.BOTH
) -> tuple[GatewayApiKey, str]:
    """Create a key. The raw value is returned once and never stored."""
    name = (name or "").strip()
    if not name:
        raise AccountError("Nama key wajib diisi.")
    if purpose not in KeyPurpose.values:
        purpose = KeyPurpose.BOTH
    raw_key, prefix, raw_hash = tokens.generate_client_key()
    key = GatewayApiKey.objects.create(
        name=name,
        owner_email=(owner_email or "").strip(),
        token_prefix=prefix,
        token_hash=raw_hash,
        purpose=purpose,
        expires_at=expires_at,
    )
    return key, raw_key


def revoke_client_key(key: GatewayApiKey) -> GatewayApiKey:
    key.is_active = False
    key.revoked_at = timezone.now()
    key.save(update_fields=["is_active", "revoked_at"])
    clientauth.revoke(key.token_hash)
    return key


def delete_client_key(key: GatewayApiKey) -> None:
    """Remove a revoked key row for good.

    Revoking keeps the row so the audit trail still says which credential was used when.
    A key that was revoked days ago has no reason to stay: it only makes the issued key
    list longer. The tombstone is written before the row goes, so a cached copy of the key
    cannot outlive it either.
    """
    clientauth.revoke(key.token_hash)
    key.delete()


#: How long a revoked key has to sit before it can be deleted outright. The row is the only
#: record that a credential existed, so the window keeps the audit trail readable for a
#: while before the operator is allowed to erase it.
DELETE_AFTER_DAYS = 3


def deletable_since(key: GatewayApiKey, now=None) -> datetime | None:
    """When this key becomes deletable, or ``None`` while it may not be deleted."""
    now = now or timezone.now()
    if key.is_active:
        return None
    revoked = key.revoked_at or key.created_at
    if revoked is None:
        return None
    return revoked + timedelta(days=DELETE_AFTER_DAYS)


def can_delete(key: GatewayApiKey, now=None) -> bool:
    """True when the key is revoked and old enough to be erased."""
    if key.is_active:
        return False
    moment = deletable_since(key, now)
    if moment is None:
        return False
    return moment <= (now or timezone.now())


#: How many rows one page of issued keys holds. Small on purpose: the list is mostly
#: revoked rows, and a page of 25 of them pushes the live keys off the screen.
KEY_PAGE_SIZE = 10


def paginate_keys(qs, page: int | None = None, page_size: int = KEY_PAGE_SIZE) -> dict:
    """One page of issued keys.

    Active keys come first, then the most recent ones. The list used to render every key
    the operator ever made, which made the page a wall of revoked rows that pushed the
    live ones off the screen.
    """
    try:
        page = max(1, int(page or 1))
    except (TypeError, ValueError):
        page = 1
    total = qs.count()
    pages = max(1, (total + page_size - 1) // page_size)
    page = min(page, pages)
    offset = (page - 1) * page_size
    rows = list(qs.order_by("-is_active", "-created_at")[offset : offset + page_size])
    return {
        "rows": rows,
        "page": page,
        "pages": pages,
        "total": total,
        "page_size": page_size,
        "has_previous": page > 1,
        "has_next": page < pages,
        "start_index": offset + 1 if total else 0,
        "end_index": min(offset + page_size, total),
        "page_range": list(range(max(1, page - 2), min(pages, page + 2) + 1)),
    }


def filter_keys(qs, status: str | None = None):
    """Narrow the key list to one status.

    ``all`` is the default: the list is called issued keys, and a revoked key is still one
    the operator issued. The tabs narrow it, they do not hide half of it.
    """
    choice = (status or "all").strip().lower()
    if choice == "all":
        return qs
    if choice == "revoked":
        return qs.filter(is_active=False)
    if choice == "active":
        return qs.filter(is_active=True)
    return qs


def _resolve_provider(provider: str | None, auth_type: str) -> str:
    if provider:
        if provider not in Provider.values:
            raise AccountError(f"Provider tidak dikenal: {provider}")
        return provider
    return tokens.default_provider_for_auth_type(auth_type)


def _describe_chatgpt(provider: str, auth_type: str, raw_token: str) -> dict[str, Any]:
    """What a ChatGPT token says about its account, for the account row.

    Only the ChatGPT pool has anything to describe: an Anthropic key carries no account
    id, no email and no plan, so those columns stay empty for it.
    """
    if provider != Provider.OPENAI or auth_type != AuthType.CHATGPT_OAUTH:
        return {}
    described = chatgpt.describe_access_token(raw_token)
    return {
        "chatgpt_account_id": described.get("account_id", ""),
        "chatgpt_email": described.get("email", ""),
        "chatgpt_plan_type": described.get("plan_type", ""),
        "token_expires_at": clock.to_datetime(described.get("expires_at")),
    }


def stored_refresh_token(account: UpstreamAccount) -> str:
    """The stored refresh token, decrypted. Empty when the account has none."""
    if not account.encrypted_refresh_token:
        return ""
    try:
        return crypto.decrypt(account.encrypted_refresh_token)
    except ValueError:
        logger.warning(
            "account %s: refresh token cannot be decrypted with the current key", account.id
        )
        return ""


def store_refreshed_token(
    account: UpstreamAccount,
    access_token: str,
    *,
    refresh_token: str = "",
    account_id: str = "",
    email: str = "",
    plan_type: str = "",
    expires_at: float | None = None,
) -> None:
    """Write a refreshed access token back onto the account row.

    The fingerprint changes with the token, and the fingerprint is what the pool, the
    cooldown, the rate-limit snapshot and the audit rows are keyed by. So the old
    fingerprint's state is dropped and the new one takes its place: a stale cooldown on a
    fingerprint nobody uses any more would keep the account parked forever.
    """
    old_fingerprint = account.token_fingerprint
    new_fingerprint = tokens.fingerprint(access_token)
    described = chatgpt.describe_access_token(access_token)

    account.encrypted_token = crypto.encrypt(access_token)
    account.token_fingerprint = new_fingerprint
    account.token_label = tokens.label(access_token)
    account.token_expires_at = clock.to_datetime(expires_at)
    if refresh_token:
        account.encrypted_refresh_token = crypto.encrypt(refresh_token)
    # The caller's values win, the new token's own claims are the fallback: a token that
    # names a different workspace means the account moved.
    account.chatgpt_account_id = account_id or described.get("account_id", "")
    account.chatgpt_email = email or described.get("email", "")
    account.chatgpt_plan_type = plan_type or described.get("plan_type", "")
    account.health_status = HealthStatus.UNKNOWN
    account.health_detail = ""
    account.save(
        update_fields=[
            "encrypted_token",
            "token_fingerprint",
            "token_label",
            "token_expires_at",
            "encrypted_refresh_token",
            "chatgpt_account_id",
            "chatgpt_email",
            "chatgpt_plan_type",
            "health_status",
            "health_detail",
            "updated_at",
        ]
    )
    if old_fingerprint and old_fingerprint != new_fingerprint:
        cooldown.clear(old_fingerprint)
        ratelimit.clear(old_fingerprint)
    pool.invalidate(account.provider)


async def refresh_account_token(account: UpstreamAccount) -> UpstreamAccount:
    """Refresh one account's access token from its stored refresh token.

    The database work is handed to the thread executor: the ORM is synchronous, and this
    runs inside the request's event loop. The HTTP call to the issuer stays on the loop,
    because it is a real async client.

    Raises ``AccountError`` when the account cannot be refreshed, which is the signal
    that the credential needs a fresh login rather than a retry.
    """
    refresh_token = await sync_to_async(stored_refresh_token)(account)
    if not refresh_token:
        raise AccountError(
            "Akun ini tidak punya refresh_token, jadi token access-nya tidak bisa diperpanjang. "
            "Login ulang di Codex lalu tempel ulang auth.json-nya."
        )
    try:
        result = await chatgpt.refresh_access_token(refresh_token)
    except chatgpt.ChatGPTAuthError as exc:
        raise AccountError(str(exc)) from exc

    await sync_to_async(store_refreshed_token)(
        account,
        result.access_token,
        refresh_token=result.refresh_token or refresh_token,
        account_id=result.account_id,
        email=result.email,
        plan_type=result.plan_type,
        expires_at=result.expires_at,
    )
    return account


def create_account(
    *,
    name: str,
    raw_token: str,
    provider: str | None = None,
    auth_type: str | None = None,
    priority: int | None = None,
    weight: int = 1,
    is_active: bool = True,
    notes: str = "",
    base_url: str = "",
    refresh_token: str = "",
) -> UpstreamAccount:
    name = (name or "").strip()
    raw_token = (raw_token or "").strip()
    refresh_token = (refresh_token or "").strip()
    if not name:
        raise AccountError("Nama akun wajib diisi.")
    if not raw_token:
        raise AccountError("Token akun wajib diisi.")
    if len(raw_token) < 8:
        raise AccountError("Token terlalu pendek untuk kredensial yang valid.")

    auth_type = auth_type or tokens.detect_auth_type(raw_token)
    if auth_type not in AuthType.values:
        raise AccountError(f"auth_type tidak dikenal: {auth_type}")
    provider = _resolve_provider(provider, auth_type)
    validate_pair(provider, auth_type)

    fingerprint = tokens.fingerprint(raw_token)
    if UpstreamAccount.objects.filter(token_fingerprint=fingerprint).exists():
        raise AccountError("Token ini sudah terdaftar di pool (fingerprint sama).")

    if weight < 1:
        raise AccountError("weight minimal 1.")
    if priority is None:
        last = UpstreamAccount.objects.filter(provider=provider).order_by("-priority").first()
        priority = (last.priority + 10) if last else 100

    described = _describe_chatgpt(provider, auth_type, raw_token)

    with transaction.atomic():
        account = UpstreamAccount.objects.create(
            provider=provider,
            name=name,
            auth_type=auth_type,
            encrypted_token=crypto.encrypt(raw_token),
            token_fingerprint=fingerprint,
            token_label=tokens.label(raw_token),
            priority=priority,
            weight=weight,
            is_active=is_active,
            notes=notes or "",
            base_url=(base_url or "").strip(),
            encrypted_refresh_token=crypto.encrypt(refresh_token) if refresh_token else "",
            **described,
        )
    pool.invalidate(provider)
    return account


def update_account(account: UpstreamAccount, **fields: Any) -> UpstreamAccount:
    """Update editable fields; ``raw_token`` rotates the credential."""
    raw_token = (fields.pop("raw_token", "") or "").strip()
    refresh_token = (fields.pop("refresh_token", "") or "").strip()
    changed: list[str] = []

    if raw_token:
        fingerprint = tokens.fingerprint(raw_token)
        if UpstreamAccount.objects.filter(token_fingerprint=fingerprint).exclude(
            pk=account.pk
        ).exists():
            raise AccountError("Token ini sudah dipakai akun lain (fingerprint sama).")
        detected = tokens.detect_auth_type(raw_token)
        validate_pair(account.provider, detected)
        account.encrypted_token = crypto.encrypt(raw_token)
        account.token_fingerprint = fingerprint
        account.token_label = tokens.label(raw_token)
        if "auth_type" not in fields or not fields["auth_type"]:
            fields["auth_type"] = detected
        account.health_status = HealthStatus.UNKNOWN
        account.health_detail = ""
        changed += ["encrypted_token", "token_fingerprint", "token_label", "health_status", "health_detail"]
        for field, value in _describe_chatgpt(account.provider, detected, raw_token).items():
            setattr(account, field, value)
            changed.append(field)
        cooldown.clear(fingerprint)

    if refresh_token:
        account.encrypted_refresh_token = crypto.encrypt(refresh_token)
        changed.append("encrypted_refresh_token")

    for field in ("name", "priority", "weight", "is_active", "notes", "base_url", "auth_type"):
        if field not in fields or fields[field] is None:
            continue
        value = fields[field]
        if field == "name":
            value = str(value).strip()
            if not value:
                raise AccountError("Nama akun wajib diisi.")
        if field == "weight":
            value = int(value)
            if value < 1:
                raise AccountError("weight minimal 1.")
        if field == "priority":
            value = int(value)
        if field == "auth_type" and value not in AuthType.values:
            raise AccountError(f"auth_type tidak dikenal: {value}")
        if field == "auth_type":
            validate_pair(account.provider, value)
        setattr(account, field, value)
        changed.append(field)

    if changed:
        account.save(update_fields=sorted(set(changed)))
    pool.invalidate(account.provider)
    if raw_token:
        # A rotated token may have moved the account between providers.
        pool.invalidate()
    return account


def delete_account(account: UpstreamAccount) -> None:
    """Delete the account. Audit rows and snapshots survive via ``token_fingerprint``."""
    provider = account.provider
    fingerprint = account.token_fingerprint
    account.delete()
    cooldown.clear(fingerprint)
    pool.invalidate(provider)


def clear_account_cooldown(account: UpstreamAccount) -> None:
    cooldown.clear(account.token_fingerprint)


def seed_from_environment() -> int:
    """Import ``LLM_PROXY_ANTHROPIC_KEYS`` / ``..._EMAILS`` when the pool is still empty."""
    import os

    raw_keys = os.environ.get("LLM_PROXY_ANTHROPIC_KEYS", "")
    labels = [
        item.strip()
        for item in os.environ.get("LLM_PROXY_ANTHROPIC_KEY_EMAILS", "").replace("\n", ",").split(",")
    ]
    candidates = [item.strip() for item in raw_keys.replace("\n", ",").split(",") if item.strip()]
    created = 0
    seen: set[str] = set()
    for index, candidate in enumerate(candidates):
        fingerprint = tokens.fingerprint(candidate)
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        if UpstreamAccount.objects.filter(token_fingerprint=fingerprint).exists():
            continue
        label = labels[index] if index < len(labels) and labels[index] else f"claude-{index + 1}"
        create_account(
            name=label,
            raw_token=candidate,
            provider=Provider.ANTHROPIC,
            priority=100 + index * 10,
        )
        created += 1
    return created