"""[2026-11-30] `usable` = preuve 200, jamais un tunnel up.

Le dashboard affichait `providers.nordvpn.usable=4/6` alors que
`client_usable=0/6` : un tunnel up sans preuve n'est pas utilisable. Ces tests
verrouillent la sémantique et le bootstrap de preuve du provider NordVPN.
"""

from __future__ import annotations

from types import SimpleNamespace

import free.pool as fp
from dashboard.routers.station_routes import build_stations_payload


class _Manager:
    def __init__(self, sid: int):
        self._station = sid
        self._docker_container = f"opencode-vpn-{sid}"
        self.enabled = True

    def get_status(self) -> dict:
        return {
            "station": self._station,
            "container": self._docker_container,
            "status": "connected",
            "ip": "1.2.3.4",
        }


def _payload(pool, *, proven: bool) -> dict:
    return build_stations_payload(
        pool_getter=lambda: pool,
        managers_getter=lambda: [_Manager(4)],
        config_getter=lambda: {},
        capacity_counts_getter=lambda: {"nordvpn": {"configured": 6, "enabled": 6, "usable": int(proven)}},
    )


def test_dashboard_never_calls_an_unproven_station_usable():
    station = SimpleNamespace(
        _station=4, current_ip="1.2.3.4", status="connected", provider="nordvpn"
    )
    pool = SimpleNamespace(
        _station_health=SimpleNamespace(snapshot=lambda: {4: {"state": "usable"}}),
        client_station_verdict=lambda manager, model=None: {
            "routable": True,
            "client_usable": False,
            "client_usable_reason": "awaiting-client-proof",
            "last_evidence": None,
            "model": "m",
        },
        _socks5_enabled_eps=lambda: [],
    )
    payload = _payload(pool, proven=False)
    row = payload["stations"][0]
    assert row["client_usable"] is False
    assert row["transport_usable"] is True
    assert row["state"] != "usable"
    assert row["state"] == "routable"


def test_dashboard_marks_a_proven_station_client_usable():
    pool = SimpleNamespace(
        _station_health=SimpleNamespace(snapshot=lambda: {4: {"state": "usable"}}),
        client_station_verdict=lambda manager, model=None: {
            "routable": True,
            "client_usable": True,
            "client_usable_reason": None,
            "last_evidence": {"status": 200},
            "model": "m",
        },
        _socks5_enabled_eps=lambda: [],
    )
    payload = _payload(pool, proven=True)
    row = payload["stations"][0]
    assert row["client_usable"] is True
    assert row["state"] == "usable" or row["state"] == "client_usable"


def test_provider_eligibility_uses_ledger_proof_not_client_cycle():
    """[P0] Une preuve ledger 200 suffit à ré-ouvrir NordVPN au routage.

    Exiger `_get_client_evidence` créait un cercle vicieux : pas de preuve
    client sans trafic NordVPN, pas de trafic NordVPN sans preuve client.
    """
    class _St:
        _station = 4
        current_ip = "1.2.3.4"

    station = _St()
    pool = fp.FreeIPPool(station)
    pool._station_usable = lambda *a, **k: True  # type: ignore[method-assign]
    pool.model_ip_block_remaining = lambda *a, **k: 0.0  # type: ignore[method-assign]
    pool.model_bucket_usable = lambda *a, **k: True  # type: ignore[method-assign]
    pool._socks5_enabled_eps = lambda: [object()]  # type: ignore[method-assign]
    assert pool._provider_has_free_bucket("nordvpn", model="m") is True

    pool.model_bucket_usable = lambda *a, **k: False  # type: ignore[method-assign]
    assert pool._provider_has_free_bucket("nordvpn", model="m") is False
