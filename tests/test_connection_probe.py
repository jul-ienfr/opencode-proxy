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
        self.blocked_models: set[str] = set()
        self.status_model: str | None = None

    def note_model_ip(self, model, station, status, **kwargs):
        self.calls.append((model, status))
        if status == 200:
            self.blocked_models.discard(model)

    def model_blocked(self, model, station, *, ip=None):
        return model in self.blocked_models

    def _station_status_model(self, probe_models=()):
        return self.status_model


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


STATUS_MODEL = "muse-ember-1.1-free"


def _seed_exhausted_initial(manager, pool):
    """Preuve initiale épuisée pour l'identité courante (comme après 3 essais)."""
    state = oc._connection_proof_state(1)
    state.update(
        identity=evidence.tunnel_identity(manager),
        attempts=oc._CONNECTION_PROOF_MAX_ATTEMPTS,
        last_at=0.0,
    )
    entry = oc._connection_proof_model_state(state, STATUS_MODEL)
    entry.update(reprobe_attempts=0, last_reprobe_at=0.0)
    pool.status_model = STATUS_MODEL
    pool.blocked_models = {STATUS_MODEL}
    return entry


@pytest.mark.asyncio
async def test_blocked_lease_is_reprobed_on_status_model_and_readmitted_on_200(monkeypatch):
    manager = _manager()
    monkeypatch.setattr(shared_state, "vpn_managers", [manager], raising=False)
    pool = oc._free_ip_pool
    _seed_exhausted_initial(manager, pool)
    probed_models: list[str] = []

    async def fake_probe(*args, **kwargs):
        probed_models.append(kwargs.get("model"))
        return ProbeOutcome(status=200, body=CHAT)

    monkeypatch.setattr("free.egress_probes.probe_proxy_free_gate", fake_probe)

    result = await oc._prove_connected_stations_once(limit=2)
    assert result["probed"] == [{"station": 1, "status": 200}]
    # La re-sonde vise le modèle évalué par le statut, pas seulement le défaut.
    assert probed_models == [STATUS_MODEL]
    assert evidence.get(manager, STATUS_MODEL) is not None
    # Le vrai 200 a réadmis la station (le fake lève le blocage comme le pool).
    assert pool.blocked_models == set()
    assert (STATUS_MODEL, 200) in pool.calls


@pytest.mark.asyncio
async def test_reprobe_429_is_bounded_and_does_not_loop(monkeypatch):
    manager = _manager()
    monkeypatch.setattr(shared_state, "vpn_managers", [manager], raising=False)
    pool = oc._free_ip_pool
    entry = _seed_exhausted_initial(manager, pool)
    calls: list[dict] = []

    async def fake_probe(*args, **kwargs):
        calls.append(kwargs)
        return ProbeOutcome(
            status=429,
            body='{"error":{"type":"FreeUsageLimitError","message":"Free usage limit"}}',
        )

    monkeypatch.setattr("free.egress_probes.probe_proxy_free_gate", fake_probe)

    first = await oc._prove_connected_stations_once(limit=2)
    assert first["probed"] == [{"station": 1, "status": 429}]
    assert len(calls) == 1
    assert pool.calls.count((STATUS_MODEL, 429)) == 1

    # Même avec l'horloge de re-sonde réarmée, le budget borne les essais.
    entry["last_reprobe_at"] = 0.0
    second = await oc._prove_connected_stations_once(limit=2)
    assert second["probed"] == [{"station": 1, "status": 429}]
    assert len(calls) == 2

    entry["reprobe_attempts"] = oc._CONNECTION_REPROBE_MAX
    entry["last_reprobe_at"] = 0.0
    third = await oc._prove_connected_stations_once(limit=2)
    assert third["probed"] == []
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_local_failure_does_not_consume_reprobe_budget(monkeypatch):
    manager = _manager()
    monkeypatch.setattr(shared_state, "vpn_managers", [manager], raising=False)
    pool = oc._free_ip_pool
    entry = _seed_exhausted_initial(manager, pool)

    async def failing_probe(*args, **kwargs):
        return ProbeOutcome(status=0, error="RuntimeError: aucun profil vérifié")

    monkeypatch.setattr("free.egress_probes.probe_proxy_free_gate", failing_probe)

    result = await oc._prove_connected_stations_once(limit=2)
    assert result["probed"] == [{"station": 1, "status": 0}]
    # Un échec local n'est pas un verdict amont : rien n'est écrit, le budget
    # de re-sonde reste intact, et un 429 local ne peut pas re-bloquer l'IP.
    assert entry["reprobe_attempts"] == 0
    assert pool.calls == []
    assert evidence.get(manager, STATUS_MODEL) is None

    async def ok_probe(*args, **kwargs):
        return ProbeOutcome(status=200, body=CHAT)

    monkeypatch.setattr("free.egress_probes.probe_proxy_free_gate", ok_probe)
    entry["last_reprobe_at"] = 0.0
    retry = await oc._prove_connected_stations_once(limit=2)
    assert retry["probed"] == [{"station": 1, "status": 200}]
    assert evidence.get(manager, STATUS_MODEL) is not None
