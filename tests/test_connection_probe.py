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
        self.quota_exhausted_calls: list = []
        self.station_ok_calls: list = []

    def note_model_ip(self, model, station, status, **kwargs):
        self.calls.append((model, status))
        if status == 200:
            self.blocked_models.discard(model)

    def on_quota_exhausted(self, station=None, **kwargs):
        # [stations-recovery] La re-sonde demande une rotation d'IP ici.
        self.quota_exhausted_calls.append((station, kwargs.get("quota")))

    def mark_station_ok(self, station, **kwargs):
        self.station_ok_calls.append((station, kwargs.get("cause"), kwargs.get("model")))

    def model_blocked(self, model, station, *, ip=None):
        return model in self.blocked_models

    def model_recovery_due(self, model, station, *, ip=None):
        # Mirror the pool contract used by the recovery loop: broader
        # than model_blocked(), still selector-independent.
        if getattr(station, "status", "") != "connected":
            return False, "tunnel-not-up"
        if model in self.blocked_models:
            return True, "model-blocked"
        return False, "not-due"

    def _station_status_model(self, probe_models=()):
        return self.status_model


def test_probe_models_include_a_served_free_model_when_last_is_refused(monkeypatch):
    """[2026-12-16] Un modèle refusé partout ne doit pas être le seul sondé.

    Quand deepseek est refusé par l'amont sur toutes les IP, sonder ce seul
    modèle laissait chaque tunnel sain sans preuve : le GUI affichait
    « aucune station utilisable » alors que muse-ember servait. Le second
    candidat est un free dont le dernier appel a réellement réussi.
    """
    import observability.metrics as metrics

    monkeypatch.setattr(oc, "_is_free_model_route", lambda name: str(name).endswith("-free"))
    monkeypatch.setattr(
        metrics,
        "leg_ok_models",
        lambda: {"paid-model", "muse-ember-1.1-free"},
    )
    pool = SimpleNamespace(_station_status_model=lambda probe_models=(): MODEL)
    models = oc._connection_probe_models(pool)
    assert models[0] == MODEL
    assert "muse-ember-1.1-free" in models
    assert "paid-model" not in models
    assert len(models) <= 2


def test_probe_models_fall_back_to_a_configured_second_model(monkeypatch):
    """[2026-12-16] Après un redémarrage sans aucune réussite connue, le
    second modèle configuré (probe_models) est sondé, pas seulement le
    modèle refusé."""
    import observability.metrics as metrics

    monkeypatch.setattr(metrics, "leg_ok_models", lambda: set())
    monkeypatch.setattr(oc, "_is_free_model_route", lambda name: True)
    pool = SimpleNamespace(
        _station_status_model=lambda probe_models=(): MODEL,
        _station_status_probe_models=lambda: [MODEL, "mimo-v2.6-flash-free"],
    )
    models = oc._connection_probe_models(pool)
    assert models == [MODEL, "mimo-v2.6-flash-free"]


def _manager(*, station: int = 1, ip: str = "1.2.3.4", started: str = "boot-1", status: str = "connected"):
    return SimpleNamespace(
        _station=station,
        status=status,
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
    # Horloge fixturee : les seeds valent last_*=0.0, donc « du » des que
    # monotonic() depasse le retry (300 s). Sur une machine dont l'uptime
    # depasse 300 s ca passe tout seul ; sur un runner CI fraichement boote
    # (monotonic < 300) les re-sondes restaient silencieuses. On fige donc
    # le temps a une valeur large et deterministe pour tous ces tests.
    import time as _time

    monkeypatch.setattr(_time, "monotonic", lambda: 10_000_000.0)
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
async def test_reprobe_429_backs_off_and_never_abandons(monkeypatch):
    """[stations-recovery] Plus de plafond dur : une IP bloquée est
    re-testée indéfiniment à rythme borné (espacement croissant). L'ancien
    comportement (5 essais puis silence définitif) laissait une station
    non utilisable pour toujours malgré un tunnel sain."""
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
    # Le 429 a doublé l'espacement de re-sonde (rythme borné, pas d'abandon).
    assert entry["reprobe_retry_s"] == oc._CONNECTION_REPROBE_RETRY_S * 2

    # Même horloge réarmée, la re-sonde repart : aucun plafond d'essais.
    entry["last_reprobe_at"] = 0.0
    second = await oc._prove_connected_stations_once(limit=2)
    assert second["probed"] == [{"station": 1, "status": 429}]
    assert len(calls) == 2
    assert entry["reprobe_retry_s"] == oc._CONNECTION_REPROBE_RETRY_S * 4

    # Au-delà du probe_count=5 historique, on re-sonde encore…
    entry["reprobe_attempts"] = 5
    entry["last_reprobe_at"] = 0.0
    third = await oc._prove_connected_stations_once(limit=2)
    assert third["probed"] == [{"station": 1, "status": 429}]
    assert len(calls) == 3
    # …et l'espacement reste plafonné (jamais d'attente infinie).
    assert entry["reprobe_retry_s"] <= oc._CONNECTION_REPROBE_RETRY_MAX_S


@pytest.mark.asyncio
async def test_reprobe_429_streak_requests_ip_rotation(monkeypatch):
    """3 re-sondes 429 consécutives sur la même IP = IP prouvée épuisée :
    le code demande au pool une rotation d'IP (quota par IP), une seule
    fois par cooldown anti-tempête."""
    manager = _manager()
    monkeypatch.setattr(shared_state, "vpn_managers", [manager], raising=False)
    pool = oc._free_ip_pool
    entry = _seed_exhausted_initial(manager, pool)

    async def fake_probe(*args, **kwargs):
        return ProbeOutcome(
            status=429,
            body='{"error":{"type":"FreeUsageLimitError","message":"Free usage limit"}}',
        )

    monkeypatch.setattr("free.egress_probes.probe_proxy_free_gate", fake_probe)

    for _ in range(oc._CONNECTION_REPROBE_ROTATE_AFTER):
        entry["last_reprobe_at"] = 0.0
        entry["last_rotate_request_at"] = 0.0
        result = await oc._prove_connected_stations_once(limit=2)
        assert result["probed"] == [{"station": 1, "status": 429}]

    # Une seule rotation demandée pour la série (puis série remise à zéro).
    assert pool.quota_exhausted_calls == [(manager, True)]
    assert entry["reprobe_429_streak"] == 0

    # La garde anti-tempête bloque une redemande immédiate même si la série
    # repart : le pool est single-flight, le cooldown borne le rythme.
    import time as _time

    entry["reprobe_429_streak"] = oc._CONNECTION_REPROBE_ROTATE_AFTER - 1
    entry["last_reprobe_at"] = 0.0
    result = await oc._prove_connected_stations_once(limit=2)
    assert result["probed"] == [{"station": 1, "status": 429}]
    assert pool.quota_exhausted_calls == [(manager, True)]
    assert entry["last_rotate_request_at"] > 0
    assert _time.monotonic() - entry["last_rotate_request_at"] < oc._CONNECTION_REPROBE_ROTATE_COOLDOWN_S


@pytest.mark.asyncio
async def test_reprobe_200_resets_backoff(monkeypatch):
    """Un vrai 200 réadmet l'IP et remet l'espacement de re-sonde à la base."""
    manager = _manager()
    monkeypatch.setattr(shared_state, "vpn_managers", [manager], raising=False)
    pool = oc._free_ip_pool
    entry = _seed_exhausted_initial(manager, pool)
    entry["reprobe_retry_s"] = oc._CONNECTION_REPROBE_RETRY_S * 8
    entry["reprobe_429_streak"] = 2
    entry["last_reprobe_at"] = 0.0

    async def fake_probe(*args, **kwargs):
        return ProbeOutcome(status=200, body=CHAT)

    monkeypatch.setattr("free.egress_probes.probe_proxy_free_gate", fake_probe)

    result = await oc._prove_connected_stations_once(limit=2)
    assert result["probed"] == [{"station": 1, "status": 200}]
    assert entry["reprobe_retry_s"] == oc._CONNECTION_REPROBE_RETRY_S
    assert entry["reprobe_429_streak"] == 0
    assert pool.quota_exhausted_calls == []


@pytest.mark.asyncio
async def test_proven_but_reblocked_lease_is_reprobed(monkeypatch):
    """[stations-recovery D2] Une preuve 200 existante pour l'identité ne
    doit pas court-circuiter la détection de blocage : si le (modèle, IP)
    est re-bloqué depuis (429 client), la re-sonde doit quand même partir,
    et son 200 repasse aussi par mark_station_ok (santé de station)."""
    manager = _manager()
    monkeypatch.setattr(shared_state, "vpn_managers", [manager], raising=False)
    pool = oc._free_ip_pool
    entry = _seed_exhausted_initial(manager, pool)
    # Preuve déjà enregistrée pour cette identité (ancien code : skip total).
    evidence.record(manager, evidence.tunnel_identity(manager), STATUS_MODEL)
    calls: list[dict] = []

    async def fake_probe(*args, **kwargs):
        calls.append(kwargs)
        return ProbeOutcome(status=200, body=CHAT)

    monkeypatch.setattr("free.egress_probes.probe_proxy_free_gate", fake_probe)

    result = await oc._prove_connected_stations_once(limit=2)
    assert result["probed"] == [{"station": 1, "status": 200}]
    assert len(calls) == 1
    assert pool.station_ok_calls == [(manager, "reprobe-200", STATUS_MODEL)]
    assert entry["reprobe_429_streak"] == 0


@pytest.mark.asyncio
async def test_model_recovery_due_uses_broader_pool_gate(monkeypatch):
    """The recovery loop asks the pool's broader selector-independent gate.

    A model can be unusable for reasons outside model_blocked() (for
    example reserve/client gates). If recovery due, the loop probes it
    even when an older proof exists for the same tunnel identity.
    """
    manager = _manager()
    monkeypatch.setattr(shared_state, "vpn_managers", [manager], raising=False)
    pool = oc._free_ip_pool
    _seed_exhausted_initial(manager, pool)
    evidence.record(manager, evidence.tunnel_identity(manager), STATUS_MODEL)

    seen: list[tuple[str, str | None]] = []
    original = pool.model_recovery_due

    def recording_recovery_due(model, station, *, ip=None):
        seen.append((model, ip))
        return original(model, station, ip=ip)

    pool.model_recovery_due = recording_recovery_due  # type: ignore[method-assign]
    probed_models: list[str | None] = []

    async def fake_probe(*args, **kwargs):
        probed_models.append(kwargs.get("model"))
        return ProbeOutcome(status=200, body=CHAT)

    monkeypatch.setattr("free.egress_probes.probe_proxy_free_gate", fake_probe)

    result = await oc._prove_connected_stations_once(limit=2)

    assert result["probed"] == [{"station": 1, "status": 200}]
    assert probed_models == [STATUS_MODEL]
    assert seen[0] == (STATUS_MODEL, "1.2.3.4")
    assert pool.station_ok_calls == [(manager, "reprobe-200", STATUS_MODEL)]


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
