"""[perf 2026-12-18] Non-régression : le travail bloquant non annulable (DDG,
egress) et la sonde DB de /health ne partagent pas l'executor par défaut.

Incident : 16 threads ``asyncio_*`` bloqués dans ``_sync_ddg`` (curl_cffi /
duckduckgo_search synchrones, non annulables par ``wait_for``) → les appels
``asyncio.to_thread`` de toute l'app (dont ``/health`` → ``_health_probe``)
attendaient un worker libre → timeouts du moniteur pendant plusieurs minutes
alors que la boucle asyncio était idle.
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from collections import OrderedDict

import pytest

from server import websearch


def _default_pool_size() -> int:
    return min(32, (os.cpu_count() or 1) + 4)


@pytest.mark.asyncio
async def test_ddg_runs_on_dedicated_pool_when_default_pool_is_saturated() -> None:
    assert websearch._DDG_IO_EXEC._max_workers == 3
    gate = threading.Event()
    guard = threading.Lock()
    state = {"started": 0}
    n = _default_pool_size()

    def blocker() -> None:
        with guard:
            state["started"] += 1
        gate.wait(10.0)

    blockers = [asyncio.ensure_future(asyncio.to_thread(blocker)) for _ in range(n)]
    probe = None
    try:
        deadline = time.monotonic() + 5.0
        while state["started"] < n and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert state["started"] == n, "default executor did not saturate"
        # Pool par défaut plein : un to_thread critique (sonde /health) attend.
        probe = asyncio.ensure_future(asyncio.to_thread(lambda: 1))
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(probe), 0.1)
        cache: OrderedDict = OrderedDict()
        locks: dict = {}
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(
                websearch,
                "_search_ddg_lite",
                lambda *a, **k: [{"title": "t", "body": "b", "href": "http://x"}],
            )
            t0 = time.monotonic()
            out = await asyncio.wait_for(
                websearch.execute_ddg_search(
                    "q", cache=cache, locks=locks, sem=asyncio.Semaphore(3)
                ),
                timeout=2.0,
            )
        assert "http://x" in out
        assert time.monotonic() - t0 < 2.0
    finally:
        gate.set()
        await asyncio.gather(*blockers, return_exceptions=True)
        if probe is not None:
            await asyncio.gather(probe, return_exceptions=True)


@pytest.mark.asyncio
async def test_ddg_dedicated_pool_bounds_stuck_threads() -> None:
    active = 0
    peak = 0
    guard = threading.Lock()

    def slow_lite(*a, **k):
        nonlocal active, peak
        with guard:
            active += 1
            peak = max(peak, active)
        time.sleep(0.25)
        with guard:
            active -= 1
        return [{"title": "t", "body": "b", "href": "http://x"}]

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(websearch, "_search_ddg_lite", slow_lite)
        calls = [
            websearch.execute_ddg_search(
                f"q{i}",
                cache=OrderedDict(),
                locks={},
                sem=asyncio.Semaphore(10),
            )
            for i in range(5)
        ]
        results = await asyncio.wait_for(asyncio.gather(*calls), timeout=5.0)
        assert all("http://x" in r for r in results)
    assert peak == 3, f"pool should cap at 3 concurrent DDG threads, got {peak}"


def test_health_probe_executor_is_dedicated() -> None:
    import opencode as oc

    assert oc._HEALTH_PROBE_EXEC._max_workers == 2
    assert oc._HEALTH_PROBE_EXEC._thread_name_prefix == "health-probe"
    assert oc._HEALTH_UPSTREAM_EXEC._max_workers == 1
    assert oc._HEALTH_UPSTREAM_EXEC._thread_name_prefix == "health-upstream"

    from free.egress_adapters import public

    assert public._EGRESS_IO_EXEC._thread_name_prefix == "egress-io"


def test_health_never_waits_for_slow_upstream_and_single_flights() -> None:
    """[perf 2026-12-18] Le GET opencode.ai (timeout 5 s) tourne dans un thread
    dédié : /health sert le cache immédiatement et un seul rafraîchissement
    peut être en vol."""
    import opencode as oc
    from fastapi.testclient import TestClient

    # Laisse finir un éventuel rafraîchissement réel déclenché par un test précédent.
    deadline = time.monotonic() + 7.0
    while oc._health_refresh_inflight and time.monotonic() < deadline:
        time.sleep(0.01)

    gate = threading.Event()
    started = threading.Event()
    calls = {"n": 0}

    def slow_probe() -> bool:
        calls["n"] += 1
        started.set()
        gate.wait(10.0)
        return True

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(oc, "_probe_upstream_health_sync", slow_probe)
        mp.setattr(oc, "_health_cache", (time.monotonic() - 3600.0, True))
        mp.setattr(oc, "_health_refresh_inflight", False)
        client = TestClient(oc.app)
        try:
            t0 = time.monotonic()
            r = client.get("/health")
            elapsed = time.monotonic() - t0
            assert r.status_code == 200
            assert elapsed < 1.0, f"/health a attendu la sonde upstream {elapsed:.2f}s"
            assert started.wait(2.0), "rafraîchissement non délégué au thread dédié"
            r2 = client.get("/health")
            assert r2.status_code == 200
            assert calls["n"] == 1, "single-flight violé : sonde lancée deux fois"
        finally:
            gate.set()
            deadline = time.monotonic() + 3.0
            while oc._health_refresh_inflight and time.monotonic() < deadline:
                time.sleep(0.01)
            oc._client = None
            oc._health_cache = None
            oc._health_refresh_inflight = False
