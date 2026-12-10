"""Active limit probe.

An idle backup account receives no traffic, so its Redis rate-limit snapshot can be
missing or past its reset time. The probe sends the cheapest possible request and reads
the unified rate-limit headers off the response.

Choosing the model is the delicate part, and guessing it does not work. The Codex backend
answers ``The 'gpt-5-codex' model is not supported when using Codex with a ChatGPT
account`` for every id an account is not entitled to, and a Claude account without Haiku
does the same thing. So candidates are ordered by evidence: models this account already
answered with, then the models the provider's own catalog lists for this account
(``GET /v1/models`` on Anthropic, ``GET /models`` on OpenAI and on the Codex backend),
then the ``GATEWAY_PROBE_MODEL_*`` settings as a last resort. Upstream refusing a model
id is a configuration smell, never proof that the credential is dead.

The Anthropic side also needs the cheap model for a second reason: an OAuth subscription
token driven from outside the Claude Code CLI can be answered with a bare ``429`` and no
``anthropic-ratelimit-unified-*`` headers when the request asks for Opus/Sonnet. The 5h and
7d windows are per account, not per model, so the numbers from the cheap model apply to
every model.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

import httpx
from django.conf import settings

from . import cache, clock, cooldown, ratelimit, snapshots, upstream
from .models import AuthType, Provider, ProxyCall
from .pool import PoolAccount, get_accounts

logger = logging.getLogger(__name__)

PROBE_BODY = {"messages": [{"role": "user", "content": "."}]}
#: Used when an operator blanks the matching ``GATEWAY_PROBE_MODEL_*`` setting.
FALLBACK_ANTHROPIC_MODEL = "claude-haiku-4-5"
FALLBACK_OPENAI_MODEL = "gpt-4o-mini"
#: The settings hold a list, so a comma or a newline separates candidates.
MODEL_SEPARATOR = re.compile(r"[,\n]+")
#: The Codex endpoint refuses anything smaller than this and only answers a stream.
CHATGPT_MIN_OUTPUT_TOKENS = 16
#: A probe walks at most this many candidate models before it reports back.
MODEL_LIMIT = 4
#: Reported when neither the catalog nor the settings name a model to probe with.
NO_MODEL_DETAIL = (
    "tidak ada model probe yang bisa dicoba: catalog akun tidak menyebut model apa pun "
    "dan GATEWAY_PROBE_MODEL_* kosong"
)
#: One catalog page holds every model a pool realistically serves.
CATALOG_LIMIT = 100
#: A probe wants the cheapest model of the family, so these tokens sort to the front.
CATALOG_PREFERRED = {
    Provider.ANTHROPIC: ("haiku",),
    Provider.OPENAI: ("nano", "mini"),
}
#: OpenAI's listing mixes in models that cannot answer a chat request.
NON_CHAT_MARKERS = (
    "embedding",
    "tts",
    "whisper",
    "dall-e",
    "moderation",
    "audio",
    "realtime",
    "transcribe",
    "image",
    "search",
    "sora",
    "computer-use",
)


@dataclass(slots=True)
class ProbeResult:
    account_id: str
    account_name: str
    fingerprint: str
    provider: str
    ok: bool
    status_code: int
    detail: str
    model: str = ""
    snapshot: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "account_id": self.account_id,
            "account_name": self.account_name,
            "token_fingerprint": self.fingerprint,
            "provider": self.provider,
            "ok": self.ok,
            "status_code": self.status_code,
            "model": self.model,
            "detail": self.detail,
            "limit_status": ratelimit.derive_status(
                self.provider, self.snapshot, clock.now()
            ),
        }


def needs_probe(fingerprint: str, now: float | None = None) -> bool:
    """True when the snapshot is missing or every window in it has already rolled over."""
    now = clock.now() if now is None else now
    snapshot = ratelimit.load(fingerprint)
    return snapshot is None or ratelimit.is_stale(snapshot, now)


def _split_models(value: str) -> list[str]:
    return [item.strip() for item in MODEL_SEPARATOR.split(value or "") if item.strip()]


def _dedupe(values: Iterable[str]) -> list[str]:
    seen: dict[str, None] = {}
    for value in values:
        if value:
            seen.setdefault(str(value), None)
    return list(seen)


def is_chatgpt(account: PoolAccount) -> bool:
    return (
        account.provider == Provider.OPENAI and account.auth_type == AuthType.CHATGPT_OAUTH
    )


def catalog_key(account: PoolAccount) -> str:
    return cache.KEY_PROBE_CATALOG.format(fingerprint=account.token_fingerprint)


def configured_models(account: PoolAccount) -> list[str]:
    """Probe models from settings, in the order the operator listed them.

    A ChatGPT account may leave this empty on purpose: its model list comes from the
    account's own catalog, and inventing an id only buys a rejected request.
    """
    if account.provider == Provider.OPENAI:
        if is_chatgpt(account):
            return _split_models(settings.GATEWAY_PROBE_MODEL_CHATGPT)
        return _split_models(settings.GATEWAY_PROBE_MODEL_OPENAI) or [FALLBACK_OPENAI_MODEL]
    return _split_models(settings.GATEWAY_PROBE_MODEL_ANTHROPIC) or [FALLBACK_ANTHROPIC_MODEL]


def observed_models(account: PoolAccount, limit: int = 3) -> list[str]:
    """Models this account has already answered with, newest first.

    Evidence beats a guess: an id upstream accepted for this very account a minute ago
    is a better probe candidate than any default we could ship. Reads the database on
    the calling thread, so never call it from inside a coroutine.
    """
    if not account.token_fingerprint:
        return []
    rows = (
        ProxyCall.objects.filter(
            provider=account.provider,
            token_fingerprint=account.token_fingerprint,
            status_code__lt=400,
        )
        .exclude(model="")
        .order_by("-created_at")
        .values_list("model", flat=True)[:100]
    )
    seen: dict[str, None] = {}
    for model in rows:
        seen.setdefault(model, None)
        if len(seen) >= limit:
            break
    return list(seen)


def probe_models(account: PoolAccount) -> list[str]:
    """Candidate probe models, best evidence first.

    The model that answered last time, then the ones this account already served, then
    the ones its catalog lists, then whatever the operator configured. Capped, because a
    catalog can hold hundreds of ids and a check that never ends is worse than no check.

    A subscription token is probed with the cheap model first. Anthropic refuses the larger
    models for those tokens whenever the caller is not the Claude Code client itself, so
    starting from last traffic buys a bare 429 that says nothing about the account, and the
    quota windows are per account rather than per model: the cheap id reports the same
    numbers. An operator who names a model explicitly keeps it first, because that is a
    deliberate instruction rather than a guess.
    """
    models = _dedupe(
        (
            preferred_model(account),
            *observed_models(account),
            *catalog_models(account),
            *configured_models(account),
        )
    )
    if (
        account.provider == Provider.ANTHROPIC
        and account.auth_type == AuthType.OAUTH
        and not _split_models(settings.GATEWAY_PROBE_MODEL_ANTHROPIC)
    ):
        models = _dedupe((FALLBACK_ANTHROPIC_MODEL, *models))
    return models[:MODEL_LIMIT]


def preferred_model(account: PoolAccount) -> str:
    """The model that answered for this account the last time a probe ran."""
    value = cache.safe_get(cache.KEY_PROBE_MODEL.format(fingerprint=account.token_fingerprint))
    return str(value) if value else ""


def remember_model(account: PoolAccount, model: str) -> None:
    """Pin the model that answered, so the next check costs one request."""
    if not model:
        return
    cache.safe_set(
        cache.KEY_PROBE_MODEL.format(fingerprint=account.token_fingerprint),
        model,
        timeout=settings.GATEWAY_MODEL_CATALOG_TTL_SECONDS,
    )


def catalog_models(account: PoolAccount) -> list[str]:
    """Models this account may serve, from the cache only.

    ``fetch_catalog`` fills this during a probe, so a cache read here never blocks
    routing and costs nothing while the pool is busy.
    """
    value = cache.safe_get(catalog_key(account))
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if item]


def _rank_catalog(account: PoolAccount, models: list[str]) -> list[str]:
    """Put the cheap family first, keeping the provider's order inside each group.

    The Codex catalog is left alone: it already orders by its own priority and marks
    which models a person may pick, so second-guessing it only gets in the way.
    """
    if is_chatgpt(account):
        return models
    preferred = CATALOG_PREFERRED.get(account.provider, ())
    if not preferred:
        return models
    cheap = [
        model for model in models if any(token in model.lower() for token in preferred)
    ]
    return [*cheap, *(model for model in models if model not in cheap)]


def _clean_catalog(account: PoolAccount, groups: Sequence[list[str]]) -> list[str]:
    """Drop what cannot chat, then rank each group on its own."""
    ranked: list[str] = []
    for group in groups:
        if account.provider == Provider.OPENAI and not is_chatgpt(account):
            group = [
                model
                for model in group
                if not any(marker in model.lower() for marker in NON_CHAT_MARKERS)
            ]
        ranked.extend(_rank_catalog(account, group))
    return _dedupe(ranked)


def _catalog_request(account: PoolAccount) -> tuple[str, dict[str, str], dict[str, Any]]:
    """``(url, headers, params)`` for the provider's own model listing."""
    if account.provider == Provider.OPENAI:
        params: dict[str, Any] = {}
        if is_chatgpt(account):
            # Required, and it decides the answer: the same token asked with a stale version
            # gets a catalog without the current models (``gpt-6-luna`` first appeared once
            # the CLI reached 1.0.0). So it is the version the account's own client reported.
            params["client_version"] = upstream.codex_client_version_for(account)
        return (
            upstream.openai_catalog_url(account),
            upstream.openai_headers(account, {}, accept_stream=False),
            params,
        )
    return (
        upstream.anthropic_catalog_url(account),
        upstream.anthropic_headers(account, {}),
        {"limit": CATALOG_LIMIT},
    )


def _parse_catalog(account: PoolAccount, payload: dict[str, Any]) -> list[str]:
    """Read a model list into ranked groups.

    Anthropic and OpenAI list ``data[].id``; the Codex catalog lists ``models[].slug`` and
    marks each entry with ``visibility``. Only ``list`` entries are the models a person is
    meant to pick, so a free ChatGPT account gets its own model first and the internal
    orchestration ones only as a fallback.
    """
    entries = payload.get("models")
    key = "slug"
    if not isinstance(entries, list):
        entries = payload.get("data")
        key = "id"
    if not isinstance(entries, list):
        return []
    visible: list[str] = []
    hidden: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("deprecated") is True:
            continue
        value = entry.get(key)
        if not value:
            continue
        if entry.get("visibility") == "hide":
            hidden.append(str(value))
        else:
            visible.append(str(value))
    return _clean_catalog(account, [visible, hidden])


async def fetch_catalog(
    account: PoolAccount, client: httpx.AsyncClient, timeout: float
) -> list[str]:
    """Ask the provider which models this account may serve. Returns ``[]`` on any failure.

    A cached list is returned as is, so a warm pool costs no extra request.
    """
    cached = catalog_models(account)
    if cached:
        return cached
    url, headers, params = _catalog_request(account)
    try:
        response = await client.get(url, headers=headers, params=params, timeout=timeout)
    except httpx.HTTPError as exc:
        logger.debug("catalog fetch failed: %s", exc.__class__.__name__)
        return []
    if response.status_code != 200:
        logger.debug("catalog fetch answered HTTP %s", response.status_code)
        return []
    try:
        payload = response.json()
    except ValueError:
        return []
    if not isinstance(payload, dict):
        return []
    models = _parse_catalog(account, payload)
    if models:
        cache.safe_set(
            catalog_key(account), models, timeout=settings.GATEWAY_MODEL_CATALOG_TTL_SECONDS
        )
    return models


def _catalog_entry(provider: str, raw: dict[str, Any], *, hidden: bool) -> dict[str, Any] | None:
    """One provider entry in our own shape, keeping whatever metadata it carried."""
    model = raw.get("slug") or raw.get("id")
    if not model:
        return None
    created = raw.get("created")
    created_at = raw.get("created_at")
    return {
        "id": str(model),
        "display_name": str(raw.get("display_name") or raw.get("name") or model),
        "created": int(created) if isinstance(created, (int, float)) else None,
        "created_at": created_at if isinstance(created_at, str) else None,
        "owned_by": str(raw.get("owned_by") or provider),
        "hidden": hidden,
    }


def _parse_catalog_entries(account: PoolAccount, payload: dict[str, Any]) -> list[dict[str, Any]]:
    """The provider's catalog as a person would see it: what it lists for this account.

    Same reading rules as ``_parse_catalog``: Anthropic and OpenAI list ``data[].id``, the
    Codex catalog lists ``models[].slug`` and marks the entries a person may pick with
    ``visibility``. Hidden entries (``gpt-reserve``, ``codex-auto-review``, and an account's
    other internal models) are dropped here even though an explicit request for one may still
    be served: they are not choices to advertise to a model picker.
    """
    entries = payload.get("models")
    if not isinstance(entries, list):
        entries = payload.get("data")
    if not isinstance(entries, list):
        return []

    is_plain_openai = account.provider == Provider.OPENAI and not is_chatgpt(account)
    visible: list[dict[str, Any]] = []
    for raw in entries:
        if not isinstance(raw, dict) or raw.get("deprecated") is True:
            continue
        entry = _catalog_entry(account.provider, raw, hidden=raw.get("visibility") == "hide")
        if entry is None or entry["hidden"]:
            continue
        if is_plain_openai and any(
            marker in entry["id"].lower() for marker in NON_CHAT_MARKERS
        ):
            continue
        visible.append(entry)
    return visible


async def fetch_catalog_entries(
    account: PoolAccount, client: httpx.AsyncClient, timeout: float
) -> list[dict[str, Any]]:
    """The provider's model list with its own metadata. ``[]`` on any failure.

    This is what the public model listing answers with, so it reads the provider instead
    of our configured defaults: a model id is only worth advertising if the credential in
    the pool is entitled to it. The id list it returns also refreshes the probe catalog,
    so asking for models makes the next health check better informed.
    """
    url, headers, params = _catalog_request(account)
    try:
        response = await client.get(url, headers=headers, params=params, timeout=timeout)
    except httpx.HTTPError as exc:
        logger.debug("catalog entries failed: %s", exc.__class__.__name__)
        return []
    if response.status_code != 200:
        logger.debug("catalog entries answered HTTP %s", response.status_code)
        return []
    try:
        payload = response.json()
    except ValueError:
        return []
    if not isinstance(payload, dict):
        return []

    entries = _parse_catalog_entries(account, payload)
    ids = _clean_catalog(account, [[entry["id"] for entry in entries]])
    if ids:
        cache.safe_set(
            catalog_key(account), ids, timeout=settings.GATEWAY_MODEL_CATALOG_TTL_SECONDS
        )
    return entries

def probe_request(
    account: PoolAccount, model: str | None = None
) -> tuple[str, dict[str, Any], dict[str, str]]:
    """``(url, body, headers)`` for the cheapest request that returns limit headers."""
    if model is None:
        model = (configured_models(account) or [None])[0]
    if not model:
        raise ValueError("no probe model available for this account")
    if account.provider == Provider.OPENAI:
        if is_chatgpt(account):
            # The Codex endpoint refuses a non-streamed request ("Stream must be set to
            # true") and anything below 16 output tokens, so the probe is a tiny stream.
            headers = upstream.openai_headers(account, {}, accept_stream=True)
            body = {
                "model": model,
                "input": [{"role": "user", "content": [{"type": "input_text", "text": "."}]}],
                "max_output_tokens": CHATGPT_MIN_OUTPUT_TOKENS,
                "store": False,
                "stream": True,
            }
            return upstream.openai_url(account, "responses"), body, headers
        headers = upstream.openai_headers(account, {}, accept_stream=False)
        body = {**PROBE_BODY, "model": model, "max_tokens": 1}
        return upstream.openai_url(account, "chat.completions"), body, headers

    headers = upstream.anthropic_headers(account, {})
    body = {"model": model, "max_tokens": 1, **PROBE_BODY}
    return upstream.anthropic_url(account), body, headers


async def send_probe(
    account: PoolAccount, models: Sequence[str], timeout: float
) -> "ProbeAttempt":
    """POST the cheapest body, walking candidate models until upstream stops complaining
    about the model itself.

    Raises ``httpx.HTTPError`` when upstream cannot be reached at all, since that is
    independent of the model.
    """
    candidates = _dedupe(models)[:MODEL_LIMIT] or configured_models(account)
    async with upstream.one_shot_client() as client:
        known = catalog_models(account)
        if not any(model in known for model in candidates):
            # Cold cache: one GET tells us which ids this account may serve, which beats
            # every guess. Probing the configured id first would only buy a refusal.
            candidates = _dedupe([*await fetch_catalog(account, client, timeout), *candidates])[
                :MODEL_LIMIT
            ]
        if not candidates:
            return ProbeAttempt(None)
        answer: ProbeAnswer | None = None
        model = ""
        retryable = False
        snapshot: dict[str, Any] | None = None
        for model in candidates:
            answer = await _post_probe(client, account, model, timeout)
            learned = ratelimit.record(
                account.provider, account.token_fingerprint, answer.headers
            )
            snapshot = learned or snapshot
            if answer.status_code < 400:
                remember_model(account, model)
                return ProbeAttempt(answer, model, tuple(candidates), snapshot=snapshot)
            retryable = retry_with_another_model(account, answer, learned)
            if not retryable:
                return ProbeAttempt(answer, model, tuple(candidates), snapshot=snapshot)
    assert answer is not None  # candidates is never empty here
    return ProbeAttempt(
        answer, model, tuple(candidates), all_rejected=True, retryable=True, snapshot=snapshot
    )


@dataclass(slots=True)
class ProbeAttempt:
    """One walk through the candidate models: what came back and what was tried."""

    answer: ProbeAnswer | None
    model: str = ""
    candidates: tuple[str, ...] = ()
    all_rejected: bool = False
    retryable: bool = False
    snapshot: dict[str, Any] | None = None

    @property
    def tried(self) -> str:
        return " → ".join(self.candidates)


def retry_with_another_model(
    account: PoolAccount, answer: ProbeAnswer, learned: dict[str, Any] | None
) -> bool:
    """True when an answer says something about the *request*, not about this account.

    Two flavours show up in practice. A model id the account may not use is answered with
    400/404 (the Codex backend, some Claude plans). And a model the token may not use is
    answered with a bare ``429`` that carries no window header at all, which is a refusal
    of the request rather than a quota wall: the Claude pool answered exactly that for the
    newest Haiku while the previous Haiku answered 200 with a full rate-limit snapshot.
    Neither is a reason to call the credential dead or to park the account.
    """
    if answer.status_code in (401, 403):
        return False
    if upstream.is_model_rejection(account.provider, answer.status_code, answer.content):
        return True
    return answer.status_code == 429 and learned is None


@dataclass(slots=True)
class ProbeAnswer:
    """What upstream answered, reduced to what a probe needs.

    A streamed answer is dropped as soon as the status line is known, so ``content`` is
    only filled in for a refusal, where the reason lives.
    """

    status_code: int
    headers: Any
    content: bytes = b""


async def _post_probe(
    client: httpx.AsyncClient, account: PoolAccount, model: str, timeout: float
) -> ProbeAnswer:
    """One probe request. The ChatGPT endpoint is opened as a stream and let go early."""
    url, body, headers = probe_request(account, model)
    content = json.dumps(body).encode("utf-8")
    if not is_chatgpt(account):
        response = await client.post(url, headers=headers, content=content, timeout=timeout)
        return ProbeAnswer(response.status_code, response.headers, response.content)
    async with client.stream(
        "POST", url, headers=headers, content=content, timeout=timeout
    ) as response:
        if response.status_code >= 400:
            await response.aread()
            return ProbeAnswer(response.status_code, response.headers, response.content)
        return ProbeAnswer(response.status_code, response.headers)


async def probe_account(
    account: PoolAccount, timeout: float | None = None, models: Sequence[str] | None = None
) -> ProbeResult:
    """Send one minimal request and capture the rate-limit headers."""
    timeout = timeout or float(settings.GATEWAY_PROBE_TIMEOUT_SECONDS)
    candidates = list(models) if models else configured_models(account)
    try:
        attempt = await send_probe(account, candidates, timeout)
    except httpx.HTTPError as exc:
        return ProbeResult(
            account.id,
            account.name,
            account.token_fingerprint,
            account.provider,
            False,
            0,
            f"tidak bisa menghubungi upstream: {exc.__class__.__name__}",
        )
    if attempt.answer is None:
        return ProbeResult(
            account.id,
            account.name,
            account.token_fingerprint,
            account.provider,
            False,
            0,
            NO_MODEL_DETAIL,
        )

    answer = attempt.answer
    snapshot = attempt.snapshot

    if answer.status_code < 400:
        cooldown.clear(account.token_fingerprint)
        detail = "probe ok"
        if snapshot is None:
            detail = "probe ok, upstream tidak mengirim header limit (token API key biasa?)"
        return ProbeResult(
            account.id,
            account.name,
            account.token_fingerprint,
            account.provider,
            True,
            answer.status_code,
            detail,
            attempt.model,
            snapshot,
        )

    message = upstream.extract_error_message(account.provider, answer.content)
    detail = message or f"HTTP {answer.status_code}"
    if attempt.all_rejected:
        detail = f"semua model probe ditolak upstream: {message} (dicoba: {attempt.tried})"
    elif not attempt.retryable and upstream.is_failover_error(
        account.provider, answer.status_code, answer.content
    ):
        cooldown.mark(
            account.token_fingerprint,
            headers=answer.headers,
            snapshot=snapshot or ratelimit.load(account.token_fingerprint),
        )
    return ProbeResult(
        account.id,
        account.name,
        account.token_fingerprint,
        account.provider,
        False,
        answer.status_code,
        detail,
        attempt.model,
        snapshot,
    )


def select_accounts(
    provider: str | None = None, *, only_missing: bool = True
) -> list[PoolAccount]:
    providers: Sequence[str] = (provider,) if provider else Provider.values
    selected: list[PoolAccount] = []
    now = clock.now()
    for name in providers:
        for account in get_accounts(name):
            if only_missing and not needs_probe(account.token_fingerprint, now):
                continue
            selected.append(account)
    return selected


async def probe_accounts(
    accounts: Iterable[PoolAccount],
    *,
    timeout: float | None = None,
    models_by_id: dict[str, Sequence[str]] | None = None,
) -> list[ProbeResult]:
    """Probe accounts concurrently. One failure never stops the others."""
    lookup = models_by_id or {}
    tasks = [
        asyncio.create_task(probe_account(account, timeout, models=lookup.get(account.id)))
        for account in accounts
    ]
    if not tasks:
        return []
    return list(await asyncio.gather(*tasks))


def probe_single(account: PoolAccount, *, timeout: float | None = None) -> ProbeResult:
    """Probe one account from synchronous code (console buttons, API endpoints)."""
    result = asyncio.run(probe_account(account, timeout))
    snapshots.remember_capture(account, result.snapshot)
    return result


def probe_pool(
    provider: str | None = None, *, only_missing: bool = True, timeout: float | None = None
) -> dict[str, Any]:
    """Probe the pool from synchronous code (views, management commands).

    Account selection happens on the calling thread on purpose: running it inside the
    coroutine would need ``sync_to_async``, which cannot be nested inside the event loop
    that a sync view is already wrapped in (agfired CurrentThreadExecutor refuses it).
    """
    accounts = select_accounts(provider, only_missing=only_missing)
    # Candidate models come from the database, so they are resolved here, on the calling
    # thread, and handed to the coroutines as plain strings.
    models_by_id = {account.id: probe_models(account) for account in accounts}
    results = asyncio.run(
        probe_accounts(accounts, timeout=timeout, models_by_id=models_by_id)
    )
    # Persist what was measured, on this thread, so the console keeps the numbers after a
    # restart even when Redis is not there to hold the live snapshot.
    by_id = {account.id: account for account in accounts}
    for result in results:
        snapshots.remember_capture(by_id.get(result.account_id), result.snapshot)
    return summarize(results)


def summarize(results: Sequence[ProbeResult]) -> dict[str, Any]:
    ok = [result for result in results if result.ok]
    return {
        "probed": len(results),
        "ok": len(ok),
        "failed": len(results) - len(ok),
        "results": [result.as_dict() for result in results],
    }