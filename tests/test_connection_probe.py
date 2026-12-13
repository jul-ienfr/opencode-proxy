"""One-shot client proof when a station tunnel comes up.

The badge « utilisable » must come from one real model call at connection,
then stay valid for the whole tunnel lifetime: no periodic re-probe, and a
new identity (IP / container start / epoch) triggers exactly one new proof.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import opencode as oc
import shared_state
from free import station_evidence as evidence
from free.egress_validation import ProbeOutcome

MODEL = "deepseek-v4.1-flash-free"
CHAT = '{"choices":[{"message":{"content":"OK"}}]}'


class _FakePool:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    def note_model_ip(self, model, station, status, **kwargs):
        self.calls.append((model, status))


def _manager(*, station: int = 1, ip: str = "1.2.3.4", started: str = "boot-1", status: str = "connected"):
    return SimpleNamespace(
        _station=station,
        current_ip=ip,
        egress_ip=ip,
        _last_seen_started_at=started,
        _evidence_epoch=0,
        provider="nordvpn",
        socks5_url=f"socks5://127.0.0.1:108{station}",
        get_status=lambda: {"status": status},
    )


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    oc._CONNECTION_PROOFS.clear()
    monkeypatch.setattr(oc, "_free_ip_pool", _FakePool())
    yield
    oc._CONNECTION_PROOFS.clear()


@pytest.mark.asyncio
async def test_one_proof_per_tunnel_then_silence(monkeypatch):
    manager = _manager()
    monkeypatch.setattr(shared_state, "vpn_managers", [manager], raising=False)
    calls: list[dict] = []

    async def fake_probe(*args, **kwargs):
        calls.append(kwargs)
        return ProbeOutcome(status=200, body=CHAT)

    monkeypatch.setattr("free.egress_probes.probe_proxy_free_gate", fake_probe)

    first = await oc._prove_connected_stations_once(limit=2)
    assert first["probed"] == [{"station": 1, "status": 200}]
    assert evidence.get(manager, MODEL) is not None
    assert len(calls) == 1

    # Same tunnel: no second probe, even if the loop runs again.
    second = await oc._prove_connected_stations_once(limit=2)
    assert second["probed"] == []
    assert len(calls) == 1

    # New tunnel identity: exactly one new proof, scoped to the new IP.
    manager.current_ip = "5.6.7.8"
    manager.egress_ip = "5.6.7.8"
    manager._last_seen_started_at = "boot-2"
    third = await oc._prove_connected_stations_once(limit=2)
    assert third["probed"] == [{"station": 1, "status": 200}]
    assert len(calls) == 2
    assert evidence.get(manager, MODEL)["egress_ip"] == "5.6.7.8"


@pytest.mark.asyncio
async def test_error_frame_is_not_recorded_as_proof(monkeypatch):
    manager = _manager()
    monkeypatch.setattr(shared_state, "vpn_managers", [manager], raising=False)

    async def fake_probe(*args, **kwargs):
        return ProbeOutcome(status=200, body="event: error Free model request failed")

    monkeypatch.setattr("free.egress_probes.probe_proxy_free_gate", fake_probe)

    result = await oc._prove_connected_stations_once(limit=2)
    assert result["probed"] == [{"station": 1, "status": 0}]
    assert evidence.get(manager, MODEL) is None


@pytest.mark.asyncio
async def test_disconnected_station_is_not_probed(monkeypatch):
    manager = _manager(status="stopped")
    monkeypatch.setattr(shared_state, "vpn_managers", [manager], raising=False)
    calls: list[dict] = []

    async def fake_probe(*args, **kwargs):
        calls.append(kwargs)
        return ProbeOutcome(status=200, body=CHAT)

    monkeypatch.setattr("free.egress_probes.probe_proxy_free_gate", fake_probe)

    result = await oc._prove_connected_stations_once(limit=2)
    assert result["probed"] == []
    assert calls == []
