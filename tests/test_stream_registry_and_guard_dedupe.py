"""[perf 2026-12-18] Non-régression : registre in-flight SSE + guard socket.

- ``sse_pump`` lit l'amont dans une tâche enfant recréée à chaque trame.
  Le registre ``stream_tasks`` du pool doit utiliser une poignée stable
  (``StreamReadHandle``) : sinon l'entrée n'est jamais retirée (in-flight
  fantôme) et ``cancel_streams`` ne cancelait qu'une tâche déjà terminée.
- ``socket_guard`` déduplique les rafales d'``Accept failed`` d'un même
  incident (sinon 3 callbacks en < 1 s = os._exit(1)).
"""

from __future__ import annotations

import asyncio

import pytest

from free.pool import FreeIPPool
from observability import socket_guard
from streaming.sse import current_read_handle, sse_pump


class _St:
    def __init__(self, sid: int = 1) -> None:
        self._station = sid
        self.enabled = True
        self.proxy_mode = "vpn"
        self.status = "connected"
        self.current_ip = f"10.0.0.{sid}"

    def arm_egress_watchdog(self) -> None:
        pass


@pytest.mark.asyncio
async def test_stream_registry_does_not_leak_with_sse_pump() -> None:
    st = _St()
    pool = FreeIPPool(st)

    async def upstream():
        handle = current_read_handle()
        assert handle is not None
        pool.register_stream(st, handle)
        try:
            for i in range(4):
                yield f"data: chunk{i}\n\n".encode()
                await asyncio.sleep(0)
        finally:
            pool.unregister_stream(st, handle)

    chunks = [c async for c in sse_pump(upstream(), ping_interval=0, idle_timeout=5)]
    assert b"".join(chunks).count(b"chunk") == 4
    assert not (pool._per_station(st).get("stream_tasks") or set())


@pytest.mark.asyncio
async def test_watchdog_cancel_reaches_current_read_and_classifies() -> None:
    st = _St()
    pool = FreeIPPool(st)
    state = {"cancelled": 0, "classified": False}

    async def upstream():
        handle = current_read_handle()
        assert handle is not None
        # Sans la poignée stable, le test reproduit le bug : on enregistre la
        # tâche de lecture courante, qui change à chaque trame.
        pool.register_stream(st, handle)
        try:
            yield b"event: first\n\n"
            try:
                await asyncio.sleep(30)  # lecture bloquée sur tunnel mort
            except asyncio.CancelledError:
                state["cancelled"] += 1
                state["classified"] = pool.is_watchdog_cancelled(
                    st, asyncio.current_task()
                )
                yield b"event: failover\n\n"
                await asyncio.sleep(0.02)
                return
        finally:
            pool.unregister_stream(st, handle)

    out: list[bytes] = []

    async def consume() -> None:
        async for c in sse_pump(upstream(), ping_interval=0, idle_timeout=10):
            out.append(c)

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.1)
    assert len(pool._per_station(st).get("stream_tasks") or set()) == 1
    pool.cancel_streams(st)
    await asyncio.wait_for(task, timeout=3)
    assert state == {"cancelled": 1, "classified": True}
    assert b"failover" in b"".join(out)
    assert not (pool._per_station(st).get("stream_tasks") or set())


def test_socket_guard_dedupes_burst_into_one_restart() -> None:
    calls: list[int] = []
    prev_cb = socket_guard._RESTART_CALLBACK
    prev_times = list(socket_guard._RESTART_TIMES)
    prev_last = socket_guard._LAST_RESTART_TS
    prev_inprog = socket_guard._RESTART_IN_PROGRESS
    socket_guard._RESTART_TIMES.clear()
    socket_guard._LAST_RESTART_TS = 0.0
    socket_guard._RESTART_IN_PROGRESS = False
    socket_guard.set_restart_callback(lambda: calls.append(1))
    try:
        socket_guard._restart()
        socket_guard._restart()
        socket_guard._restart()
        assert calls == [1]
    finally:
        socket_guard.set_restart_callback(prev_cb)
        socket_guard._RESTART_TIMES[:] = prev_times
        socket_guard._LAST_RESTART_TS = prev_last
        socket_guard._RESTART_IN_PROGRESS = prev_inprog
