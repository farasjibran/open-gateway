"""Model listing for both client surfaces.

A gateway that pools accounts has to answer "which models can I ask for" from the accounts
it actually holds, and the answer has to come from the provider. One URL serves both
dialects: an Anthropic client appends ``/v1/models`` to a base of ``.../api``, an OpenAI
client appends ``/models`` to ``.../api/v1``, and both land here. The reply satisfies either
reader, carrying ``data[].id`` inside the OpenAI ``object: "list"`` envelope plus the
``has_more`` / ``first_id`` / ``last_id`` pagination fields Anthropic expects.

Every id here is one the provider listed for a credential in the pool: asking Anthropic or
OpenAI with the stored token is the only way to know that an account is entitled to a model,
and it is why this endpoint can be trusted by a client that would otherwise guess. Entries
keep the provider's own ``display_name``, ``created`` and ``created_at``, and each carries
``source`` so a caller can tell a listed model (``catalog``) from one that only appeared in
traffic (``observed``) or in the operator's settings (``default``). The fallbacks are used
only when every catalog fetch fails, so an unreachable provider degrades to a short honest
list instead of an empty one.

The list is also scoped to the pool the caller can actually reach (``calling_pool``). A list
that mixes both pools invites an OpenAI shaped client to request a Claude id that its
endpoint will refuse, so the Claude ids are hidden from it instead. ``?provider=all`` asks for
the whole catalogue.

The merged list is cached for ``GATEWAY_MODEL_INDEX_TTL_SECONDS``; ``?refresh=1`` bypasses
that. A client key is validated when one is sent, but the list itself is public the same way
``/api/v1/messages/health`` is: it names models, not credentials.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any, Sequence

from asgiref.sync import sync_to_async
from django.conf import settings
from django.http import HttpRequest, JsonResponse
from django.views.decorators.http import require_GET

from .. import cache, clientauth, clock, entitlement, pool, probe, upstream
from ..models import Provider

logger = logging.getLogger(__name__)


def _timestamps(entry: dict[str, Any]) -> tuple[int | None, str | None]:
    """``(created, created_at)``, each derived from the other when the provider sent one.

    Summarising a unix second into ISO (or back) is not invention: it is the same instant
    the provider stated, which is what an Anthropic reader expects in one field and an
    OpenAI reader in the other.
    """
    created = entry.get("created")
    created_at = entry.get("created_at")
    if isinstance(created_at, str) and not isinstance(created, int):
        try:
            created = int(datetime.fromisoformat(created_at.replace("Z", "+00:00")).timestamp())
        except ValueError:
            pass
    if isinstance(created, int) and not created_at:
        created_at = clock.to_datetime(created).isoformat()
    return created if isinstance(created, int) else None, created_at


def _shape(model: str, provider: str, *, source: str, entry: dict[str, Any] | None = None) -> dict[str, Any]:
    """One entry in the shape both dialects can read."""
    entry = entry or {}
    created, created_at = _timestamps(entry)
    return {
        "id": model,
        "object": "model",
        "type": "model",
        "display_name": entry.get("display_name") or model,
        "owned_by": entry.get("owned_by") or provider,
        "created": created,
        "created_at": created_at,
        "hidden": bool(entry.get("hidden", False)),
        "source": source,
    }


async def _provider_entries(provider: str, kind: str) -> list[dict[str, Any]]:
    """The catalog entries these accounts can serve to this client class.

    A model is dropped only when *every* account that listed it refused it for this class of
    caller (``entitlement``), so one restricted account never hides a model another account
    can serve, and a refusal Anthropic applies to third-party apps does not hide the model
    from the Claude Code client, which the same subscription covers.
    """
    accounts = await sync_to_async(pool.get_accounts)(provider)
    if not accounts:
        return []
    client = upstream.client()
    timeout = settings.GATEWAY_PROBE_TIMEOUT_SECONDS
    results = await asyncio.gather(
        *(probe.fetch_catalog_entries(account, client, timeout) for account in accounts),
        return_exceptions=True,
    )
    entries: list[dict[str, Any]] = []
    refused: dict[str, set[str]] = {}
    offers: dict[str, set[str]] = {}
    for account, result in zip(accounts, results):
        if isinstance(result, BaseException):
            # One bad credential must not blank the whole listing.
            logger.debug("model catalog failed: %s", result)
            continue
        refused[account.token_fingerprint] = await sync_to_async(entitlement.refused)(
            account, kind
        )
        for entry in result:
            offers.setdefault(entry["id"], set()).add(account.token_fingerprint)
        entries.extend(result)
    return [entry for entry in entries if not _refused_by_every_owner(offers, refused, entry)]


def _refused_by_every_owner(
    offers: dict[str, set[str]], refused: dict[str, set[str]], entry: dict[str, Any]
) -> bool:
    """True when each account that listed this model has refused it."""
    owners = offers.get(entry["id"]) or set()
    if not owners:
        return False
    return all(entry["id"] in refused.get(fingerprint, set()) for fingerprint in owners)


def _fallback_models(provider: str) -> list[tuple[str, str]]:
    """``(model, source)`` for a provider we could not reach: what we have seen, then configured."""
    rows: list[tuple[str, str]] = []
    for account in pool.get_accounts(provider):
        rows.extend((model, "observed") for model in probe.observed_models(account))
        rows.extend((model, "default") for model in probe.configured_models(account))
    return rows


def _scope_name(providers: Sequence[str]) -> str:
    return "-".join(sorted(providers))


def _remember_owners(data: list[dict[str, Any]]) -> None:
    """Accumulate ``{model id: provider}``, which is how routing learns who owns an id."""
    known = cache.safe_get(cache.KEY_MODEL_OWNERS)
    owners = dict(known) if isinstance(known, dict) else {}
    changed = False
    for entry in data:
        model, owner = entry.get("id"), entry.get("owned_by")
        if model and owner in Provider.values and owners.get(model) != owner:
            owners[model] = owner
            changed = True
    if changed:
        cache.safe_set(
            cache.KEY_MODEL_OWNERS, owners, timeout=settings.GATEWAY_MODEL_CATALOG_TTL_SECONDS
        )


async def build_index(
    providers: Sequence[str] | None = None,
    *,
    refresh: bool = False,
    client_class: str = entitlement.THIRD_PARTY_CLASS,
) -> list[dict[str, Any]]:
    """The merged, cached model list for these providers. Catalog first, fallbacks last."""
    providers = list(providers or Provider.values)
    key = cache.KEY_MODEL_INDEX.format(
        scope=f"{_scope_name(providers)}:{client_class}"
    )
    if not refresh:
        cached = cache.safe_get(key)
        if isinstance(cached, list) and cached:
            return cached

    index: dict[str, dict[str, Any]] = {}
    for provider in providers:
        entries = await _provider_entries(provider, client_class)
        for entry in entries:
            index.setdefault(
                entry["id"], _shape(entry["id"], provider, source="catalog", entry=entry)
            )
        if entries:
            continue
        for model, source in await sync_to_async(_fallback_models)(provider):
            index.setdefault(model, _shape(model, provider, source=source))

    data = list(index.values())
    if data:
        cache.safe_set(key, data, timeout=settings.GATEWAY_MODEL_INDEX_TTL_SECONDS)
        _remember_owners(data)
    return data


def calling_pool(request: HttpRequest) -> str | None:
    """Which pool this caller can actually use, or ``None`` for the whole catalogue.

    The list used to hand every pool to every caller, so an OpenAI shaped client (Hermes,
    any OpenAI SDK) picked a Claude id and was refused on the relay. The surfaces cannot be
    told apart by path, since an Anthropic base of ``.../api`` and an OpenAI base of
    ``.../api/v1`` both ask for ``/api/v1/models``. What they do differ in is headers:
    Anthropic clients always send ``anthropic-version`` (and ``x-api-key`` when keyed), while
    OpenAI clients only ever send ``Authorization``. So the header decides, and
    ``?provider=all`` (or ``?provider=anthropic``/``openai``) overrides it.
    """
    asked = (request.GET.get("provider") or "").strip().lower()
    if asked == "all":
        return None
    if asked in Provider.values or asked in Provider.choices:
        return asked
    if request.headers.get("anthropic-version") or request.headers.get("x-api-key"):
        return Provider.ANTHROPIC
    if request.headers.get("authorization"):
        return Provider.OPENAI
    return None


async def _note_unknown_key(request: HttpRequest) -> None:
    """Serve the list anyway, but leave a trace when the caller's key is not ours.

    The list is public by design (it names models, not credentials), so a client that probes
    this endpoint before the operator pasted a real key must not be turned away: gating the
    probe on the key made Hermes report "provider not detected" instead of showing models.
    The relay that follows still answers 401 with a message naming the expected key format,
    and this log line says which key was actually sent.
    """
    raw = clientauth.extract_token(request.headers)
    if not raw:
        return
    if await sync_to_async(clientauth.authenticate)(raw) is not None:
        return
    logger.warning(
        "model list requested with an unknown client key (%s...): gateway keys start with "
        "gw_ and are issued on the Client keys page",
        raw[:8],
    )


async def _calling_class(request: HttpRequest) -> str:
    """Which class of caller this is, for the purpose of what the listing offers.

    The listing is a GET, so there is no body to read the first-party declaration from,
    and the headers are a claim that anyone can make. A caller that claims the CLI class
    therefore only gets it with a key: the listing decides what a caller may see, so the
    claim must be backed by a credential. An unauthenticated caller, or one whose key is
    not ours, is a third party and sees the third party list.
    """
    agent = str(request.headers.get("user-agent") or "").lower()
    app = str(request.headers.get("x-app") or "").lower()
    if not (agent.startswith("claude-cli") or app == "cli"):
        return entitlement.THIRD_PARTY_CLASS
    raw = clientauth.extract_token(request.headers)
    identity = await sync_to_async(clientauth.authenticate)(raw) if raw else None
    if identity is None:
        return entitlement.THIRD_PARTY_CLASS
    return entitlement.CLI_CLASS


@require_GET
async def models(request: HttpRequest) -> JsonResponse:
    """``GET /api/v1/models``: what this caller can serve, on the surface it is using.

    The reply is scoped to one pool by default (see ``calling_pool``), because a list that
    mixes both pools invites a client to request a model its endpoint cannot serve.
    ``?provider=all`` shows everything, which is what the console and a person debugging want.
    """
    await _note_unknown_key(request)

    pool_name = calling_pool(request)
    kind = await _calling_class(request)
    refresh = request.GET.get("refresh") in {"1", "true"}
    if refresh:
        # A refresh re-reads every provider catalog, one request per account. The list
        # itself is public, so without a key this endpoint was a way to make the gateway
        # call upstream as fast as the caller could ask, with the operator's credentials
        # and against the provider's rate limit. A refresh is an operator action, so it
        # needs a key; a plain listing stays public.
        raw = clientauth.extract_token(request.headers)
        identity = await sync_to_async(clientauth.authenticate)(raw) if raw else None
        if identity is None:
            return JsonResponse(
                {
                    "error": {
                        "type": "invalid_request_error",
                        "message": "A refresh needs a client key. The list itself is public.",
                    }
                },
                status=403,
            )
    data = await build_index(
        [pool_name] if pool_name else None,
        refresh=refresh,
        client_class=kind,
    )
    return JsonResponse(
        {
            "object": "list",
            "data": data,
            "has_more": False,
            "first_id": data[0]["id"] if data else None,
            "last_id": data[-1]["id"] if data else None,
        }
    )


@require_GET
async def model_detail(request: HttpRequest, model_id: str) -> JsonResponse:
    """``GET /api/v1/models/{id}``: one model, or a 404 in the Anthropic error shape."""
    await _note_unknown_key(request)

    pool_name = calling_pool(request)
    kind = await _calling_class(request)
    for entry in await build_index([pool_name] if pool_name else None, client_class=kind):
        if entry["id"] == model_id:
            return JsonResponse(entry)
    return JsonResponse(
        {
            "type": "error",
            "error": {
                "type": "not_found_error",
                "message": f"model {model_id} tidak ada di pool gateway ini",
            },
        },
        status=404,
    )
