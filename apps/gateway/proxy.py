"""The relay engine shared by both API dialects.

Failover, cooldown, rate-limit capture, audit and client authentication are identical
for Anthropic and OpenAI traffic. Only four things differ, and they are the whole of
the ``Dialect`` contract: the upstream URL, the upstream headers, the request/response
shaping, and the error envelope.
"""

from __future__ import annotations

import json
import logging
import math
import time
from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol

import httpx
from asgiref.sync import sync_to_async
from django.http import HttpRequest, HttpResponse, StreamingHttpResponse

from . import (
    audit,
    clientauth,
    cooldown,
    entitlement,
    health,
    pool,
    ratelimit,
    routing,
    session,
    snapshots,
    upstream,
)
from .accounts import AccountError, refresh_account_token
from .clientauth import ClientIdentity
from .models import AuthType, HealthStatus, Provider, RoutingStrategy, UpstreamAccount
from .pool import PoolAccount
from .streaming import UsageParser, usage_from_json

logger = logging.getLogger(__name__)

EFFORT_MAX_LENGTH = 16

STREAM_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}


class StreamTransform(Protocol):
    """Byte filter applied to the upstream stream on its way to the client."""

    def feed(self, chunk: bytes) -> bytes: ...
    def close(self) -> bytes: ...


class Dialect(Protocol):
    provider: str
    name: str

    def url(self, account: PoolAccount, endpoint: str) -> str: ...

    def request_headers(
        self, account: PoolAccount, incoming: Mapping[str, str], *, stream: bool
    ) -> dict[str, str]: ...

    def adapt_request(
        self, body: dict[str, Any], account: PoolAccount, endpoint: str
    ) -> dict[str, Any]: ...

    def adapt_response(
        self, body: bytes, account: PoolAccount, endpoint: str
    ) -> bytes: ...

    def stream_transform(
        self, account: PoolAccount, endpoint: str
    ) -> StreamTransform | None: ...

    def requires_stream(self, account: PoolAccount, endpoint: str) -> bool: ...

    def collect_stream(
        self, body: bytes, account: PoolAccount, endpoint: str
    ) -> bytes | None: ...

    def error(
        self,
        status: int,
        message: str,
        *,
        error_type: str | None = None,
        retry_after: int | None = None,
    ) -> HttpResponse: ...

    def sse_error(self, message: str, *, error_type: str = "api_error") -> bytes: ...


@dataclass
class CallContext:
    """Everything the audit row and the relay need about one request."""

    dialect: Dialect
    endpoint: str
    identity: ClientIdentity
    body: dict[str, Any]
    raw_body: bytes
    model: str = ""
    effort: str = ""
    stream: bool = False
    started: float = field(default_factory=time.monotonic)
    status_code: int = 0
    error: str = ""
    account: PoolAccount | None = None
    session_key: str = ""
    sticky: bool = False
    #: ``cli`` or ``third_party``: decides whether a refused model is held against this caller.
    client_class: str = entitlement.THIRD_PARTY_CLASS
    #: True when the request body carries the first-party client declaration, which is the
    #: fact the provider itself acts on. A refusal is only remembered against the CLI class
    #: when this is true, so a caller that merely claims to be Claude Code cannot hide a
    #: model from the real Claude Code.
    cli_declared: bool = False

    @property
    def duration_ms(self) -> int:
        return int((time.monotonic() - self.started) * 1000)

    def audit_payload(
        self, *, input_tokens: int | None, output_tokens: int | None
    ) -> dict[str, Any]:
        account = self.account
        return audit.build_payload(
            provider=self.dialect.provider,
            client_key_id=self.identity.id,
            client_label=self.identity.label,
            account_id=account.id if account else None,
            token_fingerprint=account.token_fingerprint if account else "",
            token_label=account.token_label if account else "",
            endpoint=self.endpoint,
            model=self.model,
            effort=self.effort,
            stream=self.stream,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            status_code=self.status_code,
            duration_ms=self.duration_ms,
            error=self.error,
        )


def extract_effort(provider: str, body: Mapping[str, Any]) -> str:
    """Reasoning effort, normalised to lowercase and capped at 16 characters."""
    raw: Any = None
    if provider == "anthropic":
        output_config = body.get("output_config")
        if isinstance(output_config, dict):
            raw = output_config.get("effort")
    else:
        raw = body.get("reasoning_effort")
        if raw is None:
            reasoning = body.get("reasoning")
            if isinstance(reasoning, dict):
                raw = reasoning.get("effort")
    if isinstance(raw, dict):
        raw = raw.get("type") or raw.get("effort") or raw.get("level")
    if raw is None:
        return ""
    return str(raw).strip().lower()[:EFFORT_MAX_LENGTH]


async def _emit(
    context: CallContext, *, input_tokens: int | None, output_tokens: int | None
) -> None:
    """Write the audit row without blocking the event loop and without ever raising."""
    payload = context.audit_payload(input_tokens=input_tokens, output_tokens=output_tokens)
    try:
        await sync_to_async(audit.emit)(payload)
    except Exception:  # pragma: no cover - audit must never break a relay
        logger.warning("audit emit failed", exc_info=True)


async def _after_success(
    context: CallContext, account: PoolAccount, snapshot: dict[str, Any] | None = None
) -> None:
    """Bookkeeping that runs once the upstream accepted the request.

    Three independent things happen here. Under the sticky strategy the conversation is
    pinned to the account that actually answered, so the next turn gets a prompt cache
    hit. The quota window upstream just reported is persisted, so a restart does not wipe
    the console's quota display. And an account that was marked broken is upgraded on
    evidence that it is not, guarded by the cached verdict so a healthy pool costs no
    writes at all.
    """
    if context.sticky and context.session_key:
        session.bind(context.dialect.provider, context.session_key, account.id)
    if context.model:
        # The model answered for this caller, so a refusal remembered for that class is stale.
        await sync_to_async(entitlement.admit)(
            account, context.model, context.client_class
        )
    if snapshot:
        await sync_to_async(snapshots.remember_capture)(account, snapshot)
    if account.health_status == HealthStatus.HEALTHY:
        return
    try:
        await sync_to_async(health.mark_healthy)(
            account.token_fingerprint, provider=account.provider, account_id=account.id
        )
    except Exception:  # pragma: no cover - advisory bookkeeping only
        logger.debug("health upgrade failed", exc_info=True)


def describe_error(status: int, message: str, account_count: int) -> str:
    detail = message.strip() or "upstream tidak memberi keterangan"
    return f"HTTP {status} (semua {account_count} akun gagal): {detail}"


async def handle(request: HttpRequest, dialect: Dialect, endpoint: str) -> HttpResponse:
    """Authenticate, pick accounts, relay, audit.

    The ORM is synchronous while this view is async, so every service call that can
    touch the database goes through ``sync_to_async`` on the main thread executor.
    """
    client_key = clientauth.extract_token(request.headers)
    identity = await sync_to_async(clientauth.authenticate)(client_key)
    if identity is None:
        return dialect.error(
            401,
            "API key tidak valid atau kadaluarsa. Kunci gateway selalu diawali gw_ dan "
            "dibuat di halaman Client keys.",
        )

    raw_body = request.body or b""
    try:
        body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except (ValueError, UnicodeDecodeError):
        return dialect.error(400, "Body request bukan JSON yang valid.")
    if not isinstance(body, dict):
        return dialect.error(400, "Body request harus berupa objek JSON.")

    context = CallContext(
        dialect=dialect,
        endpoint=endpoint,
        identity=identity,
        body=body,
        raw_body=raw_body,
        model=str(body.get("model") or "")[:100],
        effort=extract_effort(dialect.provider, body),
        stream=bool(body.get("stream", False)),
        session_key=session.session_key(dialect.provider, body, request.headers),
        client_class=entitlement.client_class(request.headers, body),
        cli_declared=entitlement.body_declares_cli(body),
    )

    strategy = await sync_to_async(routing.active_strategy)()
    context.sticky = strategy == RoutingStrategy.STICKY_SESSION

    # The model decides the pool, not only the endpoint. A Claude id sent to the OpenAI
    # surface used to be relayed to a ChatGPT account, which answered "model not supported",
    # blaming the credential for a routing mistake.
    target = routing.provider_for_model(context.model) or dialect.provider
    if target != dialect.provider:
        context.status_code = 400
        context.error = f"model {context.model} milik pool {target}"
        await _emit(context, input_tokens=None, output_tokens=None)
        return dialect.error(
            400, routing.wrong_pool_message(dialect.name, context.model, target)
        )

    accounts = await sync_to_async(routing.select_candidates)(
        dialect.provider, strategy=strategy, session_key=context.session_key
    )
    if not accounts:
        context.status_code = 503
        context.error = "pool akun kosong"
        await _emit(context, input_tokens=None, output_tokens=None)
        return dialect.error(
            503,
            f"Belum ada akun {dialect.name} aktif di pool gateway. Tambahkan akun di halaman Accounts.",
        )

    if context.stream:
        return await _relay_stream(request, context, accounts)
    return await _relay_json(request, context, accounts)


async def _relay_json(
    request: HttpRequest, context: CallContext, accounts: list[PoolAccount]
) -> HttpResponse:
    last_status = 0
    last_message = ""
    parked: list[str] = []
    refused = False
    refused_policy = False

    for account in accounts:
        context.account = account
        payload = context.dialect.adapt_request(context.body, account, context.endpoint)
        headers = context.dialect.request_headers(
            account, request.headers, stream=context.dialect.requires_stream(account, context.endpoint)
        )
        try:
            response = await upstream.client().post(
                context.dialect.url(account, context.endpoint),
                headers=headers,
                content=json.dumps(payload).encode("utf-8"),
            )
        except httpx.HTTPError as exc:
            context.status_code = 502
            context.error = f"upstream error: {exc.__class__.__name__}"
            await _emit(context, input_tokens=None, output_tokens=None)
            logger.warning("upstream request failed: %s", exc)
            return context.dialect.error(502, "Gateway tidak bisa menghubungi upstream.")

        # A ChatGPT access token that expired is not a dead account: the refresh token
        # still works. Refresh and retry once before the failover logic sees the 401.
        if response.status_code == 401:
            fresh = await _refresh_chatgpt(account)
            if fresh is not None:
                account = fresh
                context.account = fresh
                payload = context.dialect.adapt_request(
                    context.body, account, context.endpoint
                )
                headers = context.dialect.request_headers(
                    account,
                    request.headers,
                    stream=context.dialect.requires_stream(account, context.endpoint),
                )
                try:
                    response = await upstream.client().post(
                        context.dialect.url(account, context.endpoint),
                        headers=headers,
                        content=json.dumps(payload).encode("utf-8"),
                    )
                except httpx.HTTPError as exc:
                    context.status_code = 502
                    context.error = f"upstream error: {exc.__class__.__name__}"
                    await _emit(context, input_tokens=None, output_tokens=None)
                    logger.warning("upstream request failed: %s", exc)
                    return context.dialect.error(
                        502, "Gateway tidak bisa menghubungi upstream."
                    )

        fingerprint = account.token_fingerprint
        snapshot = ratelimit.record(context.dialect.provider, fingerprint, response.headers)
        body = response.content
        collected: bytes | None = None
        if response.status_code < 400:
            # An account that can only stream answers an SSE body to a JSON request; fold it
            # back into one client shaped document before anything reads it.
            collected = context.dialect.collect_stream(body, account, context.endpoint)
            if collected is not None:
                body = collected

        if response.status_code < 400:
            cooldown.clear(fingerprint)
            context.status_code = response.status_code
            parsed = json.loads(body.decode("utf-8", errors="replace")) if body else {}
            usage = parsed if isinstance(parsed, dict) else {}
            input_tokens, output_tokens = usage_from_json(context.dialect.provider, usage)
            if response.status_code >= 300:
                context.error = upstream.extract_error_message(context.dialect.provider, body)
            await _after_success(context, account, snapshot)
            await _emit(context, input_tokens=input_tokens, output_tokens=output_tokens)
            return HttpResponse(
                collected
                if collected is not None
                else context.dialect.adapt_response(body, account, context.endpoint),
                status=response.status_code,
                content_type="application/json" if collected is not None else response.headers.get("content-type", "application/json"),
            )

        message = upstream.extract_error_message(context.dialect.provider, body)
        policy = upstream.is_third_party_policy(
            context.dialect.provider, response.status_code, body
        )
        if policy or upstream.is_failover_error(
            context.dialect.provider, response.status_code, body
        ):
            parked_here = await _park_or_blame(
                context,
                account,
                response.status_code,
                response.headers,
                snapshot,
                policy=policy,
                message=message,
            )
            if parked_here:
                parked.append(account.token_fingerprint)
            else:
                refused = True
                refused_policy = refused_policy or policy
            last_status, last_message = response.status_code, message
            logger.info(
                "failover: account %s answered %s (%s)", account.name, response.status_code, message
            )
            continue

        # Not this account's fault (bad request, upstream outage): relay verbatim.
        context.status_code = response.status_code
        context.error = message
        await _emit(context, input_tokens=None, output_tokens=None)
        return HttpResponse(
            body,
            status=response.status_code,
            content_type=response.headers.get("content-type", "application/json"),
        )

    context.status_code = last_status or 429
    context.error = describe_error(context.status_code, last_message, len(accounts))
    retry_after = _retry_after_seconds(parked)
    await _emit(context, input_tokens=None, output_tokens=None)
    return context.dialect.error(
        context.status_code,
        _pool_exhausted_message(
            context.dialect.name,
            len(accounts),
            last_message,
            retry_after,
            model=context.model if refused else "",
            policy=refused_policy,
            overage=ratelimit.overage_label(ratelimit.load(account.token_fingerprint)),
            subscription=_subscription_caller(context, accounts),
        ),
        retry_after=retry_after,
    )


async def _relay_stream(
    request: HttpRequest, context: CallContext, accounts: list[PoolAccount]
) -> HttpResponse:
    last_status = 0
    last_message = ""
    parked: list[str] = []
    refused = False
    refused_policy = False

    for account in accounts:
        context.account = account
        payload = context.dialect.adapt_request(context.body, account, context.endpoint)
        headers = context.dialect.request_headers(account, request.headers, stream=True)
        stream_context = upstream.client().stream(
            "POST",
            context.dialect.url(account, context.endpoint),
            headers=headers,
            content=json.dumps(payload).encode("utf-8"),
        )
        try:
            response = await stream_context.__aenter__()
        except httpx.HTTPError as exc:
            context.status_code = 502
            context.error = f"upstream error: {exc.__class__.__name__}"
            await _emit(context, input_tokens=None, output_tokens=None)
            logger.warning("upstream stream failed: %s", exc)
            return context.dialect.error(502, "Gateway tidak bisa menghubungi upstream.")

        # A ChatGPT access token that expired is not a dead account: the refresh token
        # still works. Refresh and open the stream again before the failover logic sees
        # the 401. Nothing has reached the client yet, so the retry is safe.
        if response.status_code == 401:
            await stream_context.__aexit__(None, None, None)
            fresh = await _refresh_chatgpt(account)
            if fresh is not None:
                account = fresh
                context.account = fresh
                payload = context.dialect.adapt_request(
                    context.body, account, context.endpoint
                )
                headers = context.dialect.request_headers(
                    account, request.headers, stream=True
                )
                stream_context = upstream.client().stream(
                    "POST",
                    context.dialect.url(account, context.endpoint),
                    headers=headers,
                    content=json.dumps(payload).encode("utf-8"),
                )
                try:
                    response = await stream_context.__aenter__()
                except httpx.HTTPError as exc:
                    context.status_code = 502
                    context.error = f"upstream error: {exc.__class__.__name__}"
                    await _emit(context, input_tokens=None, output_tokens=None)
                    logger.warning("upstream stream failed: %s", exc)
                    return context.dialect.error(
                        502, "Gateway tidak bisa menghubungi upstream."
                    )

        fingerprint = account.token_fingerprint
        snapshot = ratelimit.record(context.dialect.provider, fingerprint, response.headers)

        if response.status_code >= 400:
            body = await response.aread()
            await stream_context.__aexit__(None, None, None)
            message = upstream.extract_error_message(context.dialect.provider, body)
            policy = upstream.is_third_party_policy(
                context.dialect.provider, response.status_code, body
            )
            if policy or upstream.is_failover_error(
                context.dialect.provider, response.status_code, body
            ):
                if await _park_or_blame(
                    context,
                    account,
                    response.status_code,
                    response.headers,
                    snapshot,
                    policy=policy,
                    message=message,
                ):
                    parked.append(fingerprint)
                else:
                    refused = True
                    refused_policy = refused_policy or policy
                last_status, last_message = response.status_code, message
                continue
            context.status_code = response.status_code
            context.error = message
            await _emit(context, input_tokens=None, output_tokens=None)
            return HttpResponse(
                body,
                status=response.status_code,
                content_type=response.headers.get("content-type", "application/json"),
            )

        # Committed: no byte has reached the client yet, and none will be taken back.
        cooldown.clear(fingerprint)
        context.status_code = response.status_code
        await _after_success(context, account, snapshot)
        transform = context.dialect.stream_transform(account, context.endpoint)

        async def relay() -> Any:
            parser = UsageParser(context.dialect.provider)
            error_message = ""
            try:
                async for chunk in response.aiter_bytes():
                    parser.feed(chunk)
                    yield transform.feed(chunk) if transform else chunk
                parser.close()
                if transform:
                    tail = transform.close()
                    if tail:
                        yield tail
            except httpx.HTTPError as exc:
                error_message = f"upstream stream terputus: {exc.__class__.__name__}"
                logger.warning("stream interrupted: %s", exc)
                yield context.dialect.sse_error("Koneksi ke upstream terputus di tengah stream.")
            finally:
                if transform and transform.error_message and not error_message:
                    error_message = transform.error_message
                if parser.error_message and not error_message:
                    error_message = parser.error_message
                context.error = error_message
                await _emit(
                    context,
                    input_tokens=parser.input_tokens,
                    output_tokens=parser.output_tokens,
                )
                await stream_context.__aexit__(None, None, None)

        response_headers = dict(STREAM_HEADERS)
        response_headers["Content-Type"] = response.headers.get(
            "content-type", "text/event-stream"
        )
        return StreamingHttpResponse(
            relay(), status=response.status_code, headers=response_headers
        )

    context.status_code = last_status or 429
    context.error = describe_error(context.status_code, last_message, len(accounts))
    retry_after = _retry_after_seconds(parked)
    await _emit(context, input_tokens=None, output_tokens=None)
    message = _pool_exhausted_message(
        context.dialect.name,
        len(accounts),
        last_message,
        retry_after,
        model=context.model if refused else "",
        policy=refused_policy,
        overage=ratelimit.overage_label(ratelimit.load(account.token_fingerprint)),
        subscription=_subscription_caller(context, accounts),
    )
    return context.dialect.error(context.status_code, message, retry_after=retry_after)


def _retry_after_seconds(fingerprints: list[str]) -> int | None:
    """Shortest wait across every account that just refused, from its rejected reset."""
    now = time.time()
    candidates: list[float] = []
    for fingerprint in fingerprints:
        reset = ratelimit.rejected_reset(ratelimit.load(fingerprint), now)
        if reset is not None:
            candidates.append(reset - now)
        else:
            remaining = cooldown.remaining(fingerprint, now)
            if remaining:
                candidates.append(remaining)
    if not candidates:
        return None
    return max(1, math.ceil(min(candidates)))


def _subscription_caller(context: CallContext, accounts: list[PoolAccount]) -> bool:
    """True when a subscription credential is being asked to serve a non-Claude-Code client.

    That combination is the one Anthropic answers with a bare 429 or the third-party extra
    usage 400, and the caller deserves to be told the policy rather than told to retry.
    """
    if context.client_class != entitlement.THIRD_PARTY_CLASS:
        return False
    return any(account.auth_type == AuthType.OAUTH for account in accounts)


def _pool_exhausted_message(
    name: str,
    account_count: int,
    last_message: str,
    retry_after: int | None,
    model: str = "",
    policy: bool = False,
    overage: str = "",
    subscription: bool = False,
) -> str:
    if model and policy:
        # Anthropic states this one in words, and it is not about the account's quota at all.
        spare = f" Extra usage akun ini: {overage}." if overage else ""
        return (
            f"{account_count} akun {name} menolak model {model} untuk klien pihak ketiga: "
            "Anthropic mengarahkan pemakaian token langganan di luar Claude Code ke extra "
            f"usage, bukan ke plan limits.{spare} Pilih model yang termasuk plan di "
            "GET /api/v1/models, pakai Claude Code sendiri lewat gateway ini, atau tambahkan "
            "akun dengan API key (sk-ant-api...) yang ditagih ke kredit API."
        )
    if model and subscription:
        # Verified on this machine: the same token answers 200 for this model when the caller
        # is Claude Code itself, and a bare 429 when the caller is any other agent. Anthropic
        # bills subscription usage by client, so this is a policy boundary and no amount of
        # retrying moves it.
        spare = f" Extra usage akun ini: {overage}." if overage else ""
        return (
            f"{account_count} akun {name} menolak model {model} untuk klien pihak ketiga, dan "
            "token-nya adalah token langganan (sk-ant-oat...): Anthropic mengarahkan pemakaian "
            f"di luar Claude Code ke extra usage, bukan ke plan limits.{spare} Pakai Claude "
            "Code sendiri lewat gateway ini untuk model ini, aktifkan extra usage di "
            "claude.ai/settings/usage, atau tambahkan akun dengan API key (sk-ant-api...) yang "
            "ditagih ke kredit API."
        )
    if model:
        # No account was parked, so nothing was actually exhausted: upstream refused this
        # model while reporting that the quota itself is fine. Saying "rate limited, retry
        # later" here sends the caller away for minutes and hides the real fix.
        spare = f" Extra usage akun ini: {overage}." if overage else ""
        return (
            f"{account_count} akun {name} menolak model {model} dengan 429 tanpa data kuota, "
            "jadi ini soal model, bukan limit akun. Model ini kemungkinan tidak termasuk paket "
            f"langganan tersebut.{spare} Pilih model lain dari GET /api/v1/models, atau "
            "tambahkan akun yang punya akses."
        )
    detail = f" Terakhir: {last_message}" if last_message else ""
    when = ""
    if retry_after:
        reset_at = time.strftime("%d/%m %H:%M", time.localtime(time.time() + retry_after))
        when = f" Coba lagi setelah {reset_at} (retry-after {retry_after}s)."
    return (
        f"Semua {account_count} akun {name} gateway sedang limit atau bermasalah.{detail}{when}"
    )


async def _refresh_chatgpt(account: PoolAccount) -> PoolAccount | None:
    """Refresh one ChatGPT account's access token. Returns the new account, or ``None``.

    A 401 on a ChatGPT account is not proof that the credential is dead: the access token
    lives ten days and the refresh token mints a new one. So the 401 is answered with a
    refresh and a retry, and the account is only parked when the refresh itself fails.

    The refreshed account replaces the old one: the token changed, so the fingerprint
    changed, and the pool, the cooldown and the audit rows are all keyed by it.
    """
    if account.provider != Provider.OPENAI or account.auth_type != AuthType.CHATGPT_OAUTH:
        return None

    row = await sync_to_async(_account_row)(account.id)
    if row is None:
        return None
    try:
        await refresh_account_token(row)
    except AccountError as exc:
        logger.info("account %s could not refresh its token: %s", account.name, exc)
        return None
    fresh = await sync_to_async(pool.get_account)(account.id, force=True)
    if fresh is None:
        return None
    logger.info("account %s refreshed its ChatGPT access token", account.name)
    return fresh


def _account_row(account_id: str):
    """The database row for a pool account. ``None`` when it was deleted meanwhile."""
    return UpstreamAccount.objects.filter(pk=account_id).first()


async def _park_or_blame(
    context: CallContext,
    account: PoolAccount,
    status: int,
    headers: Any,
    snapshot: dict[str, Any] | None,
    *,
    policy: bool = False,
    message: str = "",
) -> bool:
    """Park an account only when the response itself blames its quota. True when parked.

    Two shapes mean "this model is not for this caller", and neither is a verdict on the
    account: a 429 without a single quota header, and the 400 that names third-party extra
    usage. The account stays a candidate for every other model, the id is remembered as
    refused for this client class so the listing stops offering it (``entitlement``), and no
    cooldown is written. Parking instead cost the pool its whole capacity for the fallback
    cooldown and told the client to retry in minutes.

    The class the refusal is remembered against is the one the *provider* named, when it
    named one, and otherwise the one the *body* proves. A header is a claim, and a caller
    that claims to be Claude Code would otherwise be able to write a refusal against the
    CLI class, and that refusal then hides the model from the real Claude Code, which the
    subscription does cover. Anthropic itself gates model access on the declaration in the
    body, so that is the signal the gateway reads.
    """
    if policy or (status == 429 and not ratelimit.has_quota_evidence(headers)):
        stated = entitlement.stated_client_class(context.dialect.provider, message)
        if stated:
            kind = stated
        elif context.cli_declared:
            kind = entitlement.CLI_CLASS
        else:
            kind = entitlement.THIRD_PARTY_CLASS
        logger.info(
            "account %s refused %s for a %s caller (%s): not parking it",
            account.name,
            context.model or context.endpoint,
            kind,
            "third-party policy" if policy else "bare 429",
        )
        if context.model:
            await sync_to_async(entitlement.remember)(account, context.model, kind)
        return False
    cooldown.mark(account.token_fingerprint, headers=headers, snapshot=snapshot)
    return True


__all__ = [
    "CallContext",
    "Dialect",
    "StreamTransform",
    "describe_error",
    "extract_effort",
    "handle",
]