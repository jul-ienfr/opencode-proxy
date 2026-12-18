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
    return SimpleNamespace(current_ip="1.2.3.4", _last_seen_started_at="boot-1", _evidence_epoch=0)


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
    pool = SimpleNamespace(
        station_usable=lambda st, model: True, _non_routable_reason=lambda st, model: "quota=daily-bucket-exhausted"
    )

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


@pytest.mark.asyncio
async def test_watchdog_never_refreshes_proof_by_polling(tmp_path):
    proof = {"source": "free-client", "status": 200, "model": MODEL, "at": 100, "egress_ip": "1.2.3.4"}
    row = {
        "station": 1,
        "status": "connected",
        "current_ip": "1.2.3.4",
        "model": MODEL,
        "client_usable": True,
        "last_evidence": proof,
    }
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
