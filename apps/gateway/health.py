"""Verified account health.

The rate-limit probe answers "how much quota does this account have left". This module
answers a different question: "does this credential still work right now". Both send the
cheapest request the upstream accepts, so a health check captures the quota headers as a
side effect and a probe captures the health verdict.

The verdict is stored on the account row, not only in Redis: an operator staring at the
console needs to know when the last check ran and what upstream actually said, and that
must survive a restart. ``max_tokens``/``max_output_tokens`` is 1, so the quota cost of a
check is one token per account.

A rejected *model id* is not a dead credential. ``The 'gpt-5-codex' model is not supported
when using Codex with a ChatGPT account`` comes back as HTTP 400 from an upstream that had
just accepted the token, so it maps to ``MISCONFIGURED`` (the probe needs a different model)
rather than ``UNHEALTHY`` (the token is gone). The check walks the candidate list from
``probe.probe_models`` first, and only reports the mismatch when every candidate is refused.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

import httpx
from django.conf import settings
from django.utils import timezone

from . import clock, cooldown, pool, probe, ratelimit, snapshots, upstream
from .models import HealthStatus, Provider, UpstreamAccount
from .pool import PoolAccount

logger = logging.getLogger(__name__)

DETAIL_LIMIT = 255


@dataclass(slots=True)
class HealthResult:
    account_id: str
    account_name: str
    fingerprint: str
    provider: str
    status: str
    status_code: int
    latency_ms: int
    detail: str = ""
    model: str = ""
    snapshot: dict[str, Any] | None = None

    @property
    def ok(self) -> bool:
        return self.status == HealthStatus.HEALTHY

    def as_dict(self) -> dict[str, Any]:
        return {
            "account_id": self.account_id,
            "account_name": self.account_name,
            "token_fingerprint": self.fingerprint,
            "provider": self.provider,
            "health_status": self.status,
            "status_code": self.status_code,
            "latency_ms": self.latency_ms,
            "model": self.model,
            "detail": self.detail,
        }


def classify(provider: str, status_code: int, body: bytes) -> tuple[str, str]:
    """Map one upstream answer to ``(health status, human detail)``."""
    message = upstream.extract_error_message(provider, body)
    short = message[:DETAIL_LIMIT] or f"HTTP {status_code}"

    if 200 <= status_code < 300:
        return HealthStatus.HEALTHY, "kredensial diterima upstream"
    if status_code in (401, 403):
        return HealthStatus.UNHEALTHY, short
    if status_code == 429:
        return HealthStatus.LIMITED, short
    if upstream.is_model_rejection(provider, status_code, body):
        return HealthStatus.MISCONFIGURED, short
    if status_code == 400 and upstream.is_failover_error(provider, status_code, body):
        return HealthStatus.LIMITED, short
    if status_code >= 500:
        return HealthStatus.UNHEALTHY, f"upstream error {status_code}: {short}"
    return HealthStatus.UNHEALTHY, short


async def check_account(
    account: PoolAccount,
    *,
    timeout: float | None = None,
    models: Sequence[str] | None = None,
) -> HealthResult:
    """Send one minimal request and record what the upstream answered."""
    timeout = timeout if timeout is not None else float(settings.GATEWAY_HEALTH_TIMEOUT_SECONDS)
    candidates = list(models) if models else probe.configured_models(account)
    started = time.monotonic()
    try:
        attempt = await probe.send_probe(account, candidates, timeout)
    except httpx.HTTPError as exc:
        return HealthResult(
            account_id=account.id,
            account_name=account.name,
            fingerprint=account.token_fingerprint,
            provider=account.provider,
            status=HealthStatus.UNHEALTHY,
            status_code=0,
            latency_ms=int((time.monotonic() - started) * 1000),
            detail=f"tidak bisa menghubungi upstream: {exc.__class__.__name__}",
        )
    if attempt.answer is None:
        return HealthResult(
            account_id=account.id,
            account_name=account.name,
            fingerprint=account.token_fingerprint,
            provider=account.provider,
            status=HealthStatus.MISCONFIGURED,
            status_code=0,
            latency_ms=int((time.monotonic() - started) * 1000),
            detail=probe.NO_MODEL_DETAIL,
        )

    answer = attempt.answer
    latency_ms = int((time.monotonic() - started) * 1000)
    snapshot = attempt.snapshot
    status, detail = classify(account.provider, answer.status_code, answer.content)
    if attempt.all_rejected:
        if status == HealthStatus.MISCONFIGURED:
            detail = f"upstream menolak model probe ({attempt.tried}): {detail}"
        elif status == HealthStatus.LIMITED:
            detail = (
                f"429 tanpa header kuota untuk semua model probe ({attempt.tried}): {detail}"
            )

    if status == HealthStatus.HEALTHY:
        cooldown.clear(account.token_fingerprint)
    elif not attempt.retryable and not attempt.all_rejected and upstream.is_failover_error(
        account.provider, answer.status_code, answer.content
    ):
        cooldown.mark(
            account.token_fingerprint, headers=answer.headers, snapshot=snapshot
        )

    return HealthResult(
        account_id=account.id,
        account_name=account.name,
        fingerprint=account.token_fingerprint,
        provider=account.provider,
        status=status,
        status_code=answer.status_code,
        latency_ms=latency_ms,
        detail=detail,
        model=attempt.model,
        snapshot=attempt.snapshot,
    )


def record(result: HealthResult) -> None:
    """Persist one verdict. Best effort: a failed write must not break the check run."""
    try:
        UpstreamAccount.objects.filter(token_fingerprint=result.fingerprint).update(
            health_status=result.status,
            health_checked_at=timezone.now(),
            health_latency_ms=result.latency_ms,
            health_detail=(result.detail or "")[:DETAIL_LIMIT],
        )
    except Exception:  # pragma: no cover - never let a health write break a run
        logger.warning("health write failed", exc_info=True)
    pool.update_health(result.provider, result.account_id, result.status)


def mark_healthy(fingerprint: str, *, provider: str = "", account_id: str = "") -> None:
    """Upgrade an account to healthy after a real relay succeeded."""
    if not fingerprint:
        return
    try:
        UpstreamAccount.objects.filter(token_fingerprint=fingerprint).exclude(
            health_status=HealthStatus.HEALTHY
        ).update(
            health_status=HealthStatus.HEALTHY,
            health_checked_at=timezone.now(),
            health_detail="dipulihkan oleh request nyata",
        )
    except Exception:  # pragma: no cover
        logger.debug("health upgrade failed", exc_info=True)
    if provider and account_id:
        pool.update_health(provider, account_id, HealthStatus.HEALTHY)


async def check_accounts(
    accounts: Iterable[PoolAccount],
    *,
    timeout: float | None = None,
    models_by_id: dict[str, Sequence[str]] | None = None,
) -> list[HealthResult]:
    """Check accounts concurrently. One failure never stops the others."""
    lookup = models_by_id or {}
    tasks = [
        asyncio.create_task(
            check_account(account, timeout=timeout, models=lookup.get(account.id))
        )
        for account in accounts
    ]
    if not tasks:
        return []
    return list(await asyncio.gather(*tasks))


def check_single(account: PoolAccount, *, timeout: float | None = None) -> HealthResult:
    """Check one account from synchronous code (console button, API endpoint)."""
    models = probe.probe_models(account)
    result = asyncio.run(check_account(account, timeout=timeout, models=models))
    record(result)
    snapshots.remember_capture(account, result.snapshot)
    return result


def is_stale(row: UpstreamAccount, now: float | None = None) -> bool:
    """True when the last verdict is old enough that it no longer means anything."""
    if row.health_checked_at is None:
        return True
    now = clock.now() if now is None else now
    checked = row.health_checked_at.timestamp()
    return (now - checked) > settings.GATEWAY_HEALTH_STALE_SECONDS


def select_accounts(
    provider: str | None = None, *, stale_only: bool = True
) -> list[PoolAccount]:
    """Pool members to check, selected on the calling thread (see ``probe.probe_pool``)."""
    now = clock.now()
    stale_ids: set[str] = set()
    if stale_only:
        rows = UpstreamAccount.objects.filter(is_active=True)
        if provider:
            rows = rows.filter(provider=provider)
        stale_ids = {str(row.id) for row in rows if is_stale(row, now)}

    providers: Sequence[str] = (provider,) if provider else Provider.values
    selected: list[PoolAccount] = []
    for name in providers:
        for account in pool.get_accounts(name, force=stale_only):
            if stale_only and account.id not in stale_ids:
                continue
            selected.append(account)
    return selected


def check_pool(
    provider: str | None = None,
    *,
    stale_only: bool = True,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Check the pool from synchronous code (views, management command).

    Account selection stays on the calling thread: running it inside the coroutine would
    need ``sync_to_async``, which cannot be nested inside the event loop a sync view is
    already wrapped in.
    """
    if not settings.GATEWAY_HEALTH_ENABLED:
        return {"checked": 0, "healthy": 0, "limited": 0, "unhealthy": 0, "results": [], "disabled": True}

    accounts = select_accounts(provider, stale_only=stale_only)
    # Candidate models need the database, so they are resolved here, on the calling
    # thread, and handed to the coroutines as plain strings.
    models_by_id = {account.id: probe.probe_models(account) for account in accounts}
    results = asyncio.run(
        check_accounts(accounts, timeout=timeout, models_by_id=models_by_id)
    )
    by_id = {account.id: account for account in accounts}
    for result in results:
        record(result)
        snapshots.remember_capture(by_id.get(result.account_id), result.snapshot)
    return summarize(results)


def summarize(results: Sequence[HealthResult]) -> dict[str, Any]:
    counts = {
        "checked": len(results),
        "healthy": sum(1 for result in results if result.status == HealthStatus.HEALTHY),
        "limited": sum(1 for result in results if result.status == HealthStatus.LIMITED),
        "unhealthy": sum(1 for result in results if result.status == HealthStatus.UNHEALTHY),
        "misconfigured": sum(
            1 for result in results if result.status == HealthStatus.MISCONFIGURED
        ),
    }
    return {**counts, "results": [result.as_dict() for result in results]}