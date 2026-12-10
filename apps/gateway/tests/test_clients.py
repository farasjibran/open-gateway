"""Event-loop ownership of the upstream HTTP clients.

The relay runs on the server's one long-lived loop. Console buttons and management
commands are synchronous and drive a coroutine with ``asyncio.run``, which builds a new
loop for every call. The two therefore need different clients, and this module pins that
down: a shared pooled client for the relay, a disposable one for out-of-band calls.
"""

from __future__ import annotations

import asyncio

import pytest

from apps.gateway import health, probe, upstream


def test_out_of_band_client_is_fresh_for_every_call():
    """A shared client here would carry a dead loop's sockets into the next call."""
    kept: list[object] = []

    async def _capture() -> None:
        async with upstream.one_shot_client() as client:
            kept.append(client)

    asyncio.run(_capture())
    asyncio.run(_capture())
    assert len(kept) == 2
    assert kept[0] is not kept[1]


def test_out_of_band_client_is_closed_after_the_block():
    holder: dict[str, object] = {}

    async def _capture() -> None:
        async with upstream.one_shot_client() as client:
            holder["client"] = client
            assert not client.is_closed

    asyncio.run(_capture())
    assert holder["client"].is_closed


def test_relay_client_stays_pooled(settings):
    """The hot path must not pay a handshake per request."""
    upstream.reset_client()
    try:
        assert upstream.client() is upstream.client()
    finally:
        upstream.reset_client()


@pytest.mark.django_db(transaction=True)
def test_two_sequential_sync_health_checks_both_succeed(make_account, upstream_mock):
    """Regression for ``RuntimeError: Event loop is closed`` on the second console click."""
    from apps.gateway import pool

    account = make_account()
    pool.invalidate()
    upstream_mock.add("/v1/messages", payload={"ok": True}, repeat=True)

    first = health.check_single(pool.get_account(str(account.id), force=True))
    second = health.check_single(pool.get_account(str(account.id), force=True))

    assert first.status == second.status == "healthy"
    # One catalog read, two probes: the model list is cached between checks.
    assert [request.url.path for request in upstream_mock.requests] == [
        "/v1/models",
        "/v1/messages",
        "/v1/messages",
    ]


@pytest.mark.django_db(transaction=True)
def test_two_sequential_sync_probes_both_succeed(make_account, upstream_mock):
    from apps.gateway import pool

    account = make_account()
    pool.invalidate()
    upstream_mock.add("/v1/messages", payload={"ok": True}, repeat=True)

    first = probe.probe_single(pool.get_account(str(account.id), force=True))
    second = probe.probe_single(pool.get_account(str(account.id), force=True))

    assert first.ok and second.ok
    # One catalog read, two probes: the model list is cached between checks.
    assert [request.url.path for request in upstream_mock.requests] == [
        "/v1/models",
        "/v1/messages",
        "/v1/messages",
    ]
