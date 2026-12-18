from types import SimpleNamespace

import pytest

from free import station_evidence as evidence
from free.pool import FreeIPPool
from free.qualification.station_probe import HttpStationProbe
from free.qualification.store import QualificationStore
from free.qualification.watchdog import WatchdogConfig, WatchdogService

MODEL = "example-free"
CHAT = {"choices": [{"message": {"content": "OK"}}]}


def station():
    return SimpleNamespace(
        _station=1,
        current_ip="1.2.3.4",
        _last_seen_started_at="boot-1",
        _evidence_epoch=0,
    )


@pytest.mark.parametrize("data,expected", [
    (CHAT, True),
    ({"output": [{"type": "message", "content": [{"type": "output_text", "text": "OK"}]}]}, True),
    ({"choices": [{"message": {"content": "", "reasoning_content": "thinking"}}]}, False),
    ({"usage": {"output_tokens": 12}}, False),
    ({"content": [{"type": "thinking", "text": "thinking"}]}, False),
    ({**CHAT, "error": {"type": "overload"}}, False),
])
def test_visible_content(data, expected):
    assert evidence.has_content(data) is expected


@pytest.mark.parametrize("attribute,value", [
    ("current_ip", "1.2.3.5"), ("_last_seen_started_at", "boot-2"), ("_evidence_epoch", 1),
])
def test_tunnel_changes_reject_old_and_inflight_proof(attribute, value):
    st = station()
    old = evidence.tunnel_identity(st)
    assert old is not None
    evidence.record(st, old, MODEL, now=100)
    assert evidence.get(st, MODEL, now=101) is not None
    setattr(st, attribute, value)
    evidence.record(st, old, MODEL, now=102)
    assert evidence.get(st, MODEL, now=102) is None


def test_pool_verdict_separates_dispatch_and_recent_proof(monkeypatch):
    st = station()
    monkeypatch.setattr(evidence.time, "time", lambda: 110)
    pool = SimpleNamespace(station_usable=lambda st, model: True, _non_routable_reason=lambda st, model: "quota=daily-bucket-exhausted")

    def verdict():
        return FreeIPPool.client_station_verdict(pool, st, MODEL)
    assert verdict() == {
        "model": MODEL,
        "routable": True,
        "client_usable": False,
        "last_evidence": None,
        "client_usable_reason": "awaiting-client-proof",
    }
    evidence.record(st, evidence.tunnel_identity(st), MODEL, now=100)
    assert verdict()["client_usable"] is True
    # The proof follows the tunnel identity: it survives age, and only an
    # identity change invalidates it (covered above).
    assert evidence.get(st, MODEL, now=281) is not None
    assert evidence.get(st, "other-free", now=110) is None
    pool.station_usable = lambda st, model: False
    assert verdict()["client_usable"] is False
    assert verdict()["client_usable_reason"] == "quota=daily-bucket-exhausted"


def _multi_model_pool(**overrides):
    """Pool minimal pour le verdict sans modèle explicite."""
    state = {
        "_last_model": "deepseek-free",
        "_station_status_probe_models": lambda: ["muse-free"],
        "station_usable": lambda st, model=None: str(model) != "deepseek-free",
        "_non_routable_reason": lambda st, model=None: "quota=quota-blocked",
    }
    state.update(overrides)
    pool = SimpleNamespace(**state)
    # Méthode réelle du pool (le test ne réimplémente pas la sélection).
    pool._station_verdict_models = FreeIPPool._station_verdict_models.__get__(pool)
    return pool


def test_verdict_keeps_station_usable_when_another_free_model_is_proven(monkeypatch):
    """[2026-12-16] Un modèle épuisé par IP ne condamne plus la station.

    Toutes les stations NordVPN passaient « non utilisable » quand le seul
    modèle évalué (deepseek) était bloqué sur chaque IP, alors qu'elles
    servaient encore muse-ember : le GUI affichait zéro station utilisable.
    """
    st = station()
    monkeypatch.setattr(evidence.time, "time", lambda: 110)
    evidence.record(st, evidence.tunnel_identity(st), "muse-free", now=100)
    verdict = FreeIPPool.client_station_verdict(_multi_model_pool(), st)
    assert verdict["routable"] is True
    assert verdict["client_usable"] is True
    assert verdict["client_usable_reason"] is None
    assert verdict["model"] == "muse-free"
    assert verdict["last_evidence"]["egress_ip"] == "1.2.3.4"


def test_verdict_reports_awaiting_proof_when_a_model_is_routable():
    st = station()
    verdict = FreeIPPool.client_station_verdict(_multi_model_pool(), st)
    assert verdict["routable"] is True
    assert verdict["client_usable"] is False
    assert verdict["client_usable_reason"] == "awaiting-client-proof"
    assert verdict["model"] == "muse-free"


def test_explicit_model_verdict_stays_single_bucket(monkeypatch):
    """Un appelant qui nomme un modèle garde le verdict historique."""
    st = station()
    monkeypatch.setattr(evidence.time, "time", lambda: 110)
    evidence.record(st, evidence.tunnel_identity(st), "muse-free", now=100)
    verdict = FreeIPPool.client_station_verdict(_multi_model_pool(), st, "deepseek-free")
    assert verdict["routable"] is False
    assert verdict["client_usable"] is False
    assert verdict["client_usable_reason"] == "quota=quota-blocked"
    assert verdict["model"] == "deepseek-free"


def test_proof_survives_a_proxy_restart_for_the_same_container(tmp_path):
    """[2026-12-16] Une preuve ne disparaît plus au redémarrage du proxy.

    L'identité persistée est celle du conteneur (IP + StartedAt) ; l'epoch
    est propre au processus et repart de zéro, il n'est donc pas comparé
    entre processus.
    """
    evidence.enable_persistence(str(tmp_path / "station_evidence.json"))
    try:
        st = station()
        evidence.record(st, evidence.tunnel_identity(st), MODEL, now=100)
        # Redémarrage : objet neuf, même IP et même StartedAt, carte vide.
        fresh = station()
        proof = evidence.get(fresh, MODEL)
        assert proof is not None
        assert proof["at"] == 100
        assert proof["egress_ip"] == "1.2.3.4"
        assert evidence.has_valid_proof(fresh) is True
        # L'epoch du nouveau processus peut différer sans invalider la preuve.
        restarted_epoch = SimpleNamespace(
            _station=1,
            current_ip="1.2.3.4",
            _last_seen_started_at="boot-1",
            _evidence_epoch=7,
        )
        assert evidence.get(restarted_epoch, MODEL) is not None
        # Un autre conteneur ou une autre IP invalide la preuve persistée.
        other_container = SimpleNamespace(
            _station=1,
            current_ip="1.2.3.4",
            _last_seen_started_at="boot-2",
            _evidence_epoch=0,
        )
        assert evidence.get(other_container, MODEL) is None
        other_ip = SimpleNamespace(
            _station=1,
            current_ip="1.2.3.9",
            _last_seen_started_at="boot-1",
            _evidence_epoch=0,
        )
        assert evidence.get(other_ip, MODEL) is None
    finally:
        evidence.enable_persistence("")


def test_persistence_is_off_unless_enabled():
    """Aucune écriture disque tant que l'app (ou un test) ne l'active pas."""
    evidence.enable_persistence("")
    assert evidence.persistence_enabled() is False
    assert evidence.get(station(), MODEL) is None


@pytest.mark.asyncio
async def test_watchdog_never_refreshes_proof_by_polling(tmp_path):
    proof = {"source": "free-client", "status": 200, "model": MODEL, "at": 100, "egress_ip": "1.2.3.4"}
    row = {"station": 1, "status": "connected", "current_ip": "1.2.3.4", "model": MODEL, "client_usable": True, "last_evidence": proof}
    payload = {"stations": [row]}
    now = 110
    probe = HttpStationProbe(fetch=lambda: payload, clock=lambda: now)

    class NoRepair:
        async def repair(self, *args):
            pytest.fail("missing client evidence must not trigger a repair")

    store = QualificationStore(tmp_path / "qualification.db")
    try:
        service = WatchdogService(store, probe, NoRepair(), config=WatchdogConfig(stations=(1,)))
        # Past the old 180 s window the proof is still valid: it is bound to
        # the tunnel identity, not to a wall-clock TTL.
        for now in (110, 170, 281):
            assert (await service.run_once(now=now)).healthy == 1
            assert store.station_state(1)["last_200_at"] == 100
        now = 281
        row["client_usable"] = False
        row["client_usable_reason"] = "quota=daily-bucket-exhausted"
        assert (await service.run_once(now=now)).draining == 1
        payload["stale"] = True
        await service.run_once(now=now)
        assert store.station_state(1)["state"] == "PROBING"
    finally:
        store.close()


def test_slo_uses_client_verdict_instead_of_connectivity(monkeypatch):
    from scripts import station_slo_watch

    station = {"station": 1, "station_usable": True, "model_usable": True, "client_usable": False,
               "client_usable_reason": "awaiting-client-proof"}
    monkeypatch.setattr(station_slo_watch, "_get_json", lambda _: {"stations": [station]})
    row = station_slo_watch._build_row("http://127.0.0.1:4000", no_metrics=True)["stations"][0]
    assert row["client_usable"] is False
    assert row["reason"] == "awaiting-client-proof"


def test_confirmed_free_response_is_bound_to_transport(monkeypatch):
    import opencode

    st = station()
    monkeypatch.setattr(evidence.time, "time", lambda: 100)
    response = SimpleNamespace(status_code=200, json=lambda: CHAT)
    opencode._mark_actual_free(MODEL, response=response)
    assert evidence.get(st, MODEL, now=100) is None
    proxy_response = SimpleNamespace(station_tunnel=(st, evidence.tunnel_identity(st), MODEL))
    opencode._mark_actual_free("other-free", response=response, transport_response=proxy_response)
    assert evidence.get(st, "other-free", now=100) is None
    opencode._mark_actual_free(MODEL, response=response, transport_response=proxy_response)
    assert evidence.get(st, MODEL, now=100)["at"] == 100
