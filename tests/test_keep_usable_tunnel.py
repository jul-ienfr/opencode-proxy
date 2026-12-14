"""Keep-usable tunnel rule (2026-12-13).

A station that can serve right now (tunnel up, client proof tied to the current
egress, quota headroom left) must never be restarted, rebound or rotated by an
automatic decision. Only unusable stations may move: error/down tunnel, no
client proof, or a genuinely exhausted quota (0 remaining / spent 429).
"""

from __future__ import annotations

import asyncio

import pytest

from free.ip_registry.domain import tunnel_must_be_kept
from free.pool import FreeIPPool
from free.station_evidence import record, tunnel_identity
from vpn.manager import VPNManager

MODEL = "example-free"


def _state(**overrides):
    state = {
        "station": 2,
        "vpn_status": "connected",
        "current_ip": "1.2.3.4",
        "egress_state": "tunnel_up_full",
        "client_usable": True,
        "proof_valid": True,
        "remaining": 12,
        "quota_headroom": 12,
    }
    state.update(overrides)
    return state


def test_keeps_connected_proven_station_with_headroom():
    keep, reason = tunnel_must_be_kept(_state())
    assert keep is True
    assert reason == "usable"


def test_keeps_when_proof_is_a_valid_evidence_mapping():
    keep, reason = tunnel_must_be_kept(
        _state(
            client_usable=False,
            proof_valid=False,
            last_evidence={
                "status": 200,
                "source": "free-client",
                "model": MODEL,
                "at": 100.0,
                "egress_ip": "1.2.3.4",
            },
        )
    )
    assert keep is True, reason


def test_keeps_when_ip_is_in_persisted_proof_reserve():
    keep, reason = tunnel_must_be_kept(
        _state(client_usable=False, proof_valid=False),
        proven_ips={"1.2.3.4"},
    )
    assert keep is True, reason


@pytest.mark.parametrize(
    "overrides,reason",
    [
        ({"vpn_status": "error"}, "status=error"),
        ({"vpn_status": "disconnected"}, "status=disconnected"),
        ({"vpn_status": "connected", "egress_state": "tunnel_down"}, "tunnel_down"),
        ({"current_ip": ""}, "no-ip"),
        ({"client_usable": False, "proof_valid": False}, "no-client-proof"),
        ({"remaining": 0}, "quota-exhausted"),
        ({"quota_headroom": 0}, "quota-exhausted"),
        ({"quota_exhausted": True}, "quota-exhausted"),
        ({"non_routable_reason": "quota=daily-bucket-exhausted"}, "quota-exhausted"),
        ({"non_routable_reason": "quota=quota-blocked"}, "quota-exhausted"),
    ],
)
def test_unusable_station_may_rotate(overrides, reason):
    keep, actual = tunnel_must_be_kept(_state(**overrides))
    assert keep is False
    assert actual == reason


def test_reserve_is_not_real_exhaustion():
    keep, reason = tunnel_must_be_kept(
        _state(non_routable_reason="quota=reserve", remaining=4, quota_headroom=4)
    )
    assert keep is True, reason


class _Station:
    """Minimal station double for the real rotation gate."""

    def __init__(self, station=2, *, status="connected", ip="1.2.3.4"):
        self._station = station
        self._docker_container = f"opencode-vpn-{station}"
        self.status = status
        self.current_ip = ip
        self._egress_state = "tunnel_up_full" if status == "connected" else "tunnel_down"
        self.provider = "nordvpn"
        self.proxy_mode = "vpn"
        self.enabled = True
        self._quota_per_ip = 30
        self.current_server = {"name": "fr-1"}
        self._last_seen_started_at = "boot-1"
        self._evidence_epoch = 0

    def note_free_request(self):
        return None


def _proven_station(station=2):
    st = _Station(station)
    identity = tunnel_identity(st)
    assert identity is not None
    record(st, identity, MODEL, now=100.0)
    return st


def _pool(station):
    pool = FreeIPPool(station)
    pool._repair_owner = "manager"
    pool._upstream_event_active = lambda: False
    pool._ensure_workers = lambda: None
    return pool


def test_rotation_gate_skips_a_usable_station():
    st = _proven_station()
    pool = _pool(st)
    assert pool._launch_rotation(st) is False
    assert st._station not in pool._pending


def test_rotation_gate_allows_a_down_station():
    st = _proven_station()
    st.status = "error"
    pool = _pool(st)
    assert pool._launch_rotation(st) is True
    assert st._station in pool._pending


def test_manager_guard_reads_the_live_tunnel_proof():
    manager = object.__new__(VPNManager)
    manager._station = 2
    manager._status = "connected"
    manager._current_ip = "1.2.3.4"
    manager._egress_state = "tunnel_up_full"
    manager._last_seen_started_at = "boot-1"
    manager._evidence_epoch = 0
    identity = tunnel_identity(manager)
    assert identity is not None
    record(manager, identity, MODEL, now=100.0)
    keep, reason = manager._keep_usable_verdict()
    assert keep is True, reason


def test_manager_guard_rejects_a_tunnel_without_proof(monkeypatch):
    # [P0/025 T003] Hermétique : la garde lit la réserve prouvée réelle
    # (logs/registry.db) où 1.2.3.4 figurait comme IP prouvée le
    # 2026-12-14, rendant le test vert-ou-rouge selon la DB locale.
    # On neutralise la réserve : aucune IP prouvée persistée.
    monkeypatch.setattr(
        "free.client_reserve.reserved_ips", lambda *a, **k: set(), raising=False
    )
    manager = object.__new__(VPNManager)
    manager._station = 2
    manager._status = "connected"
    manager._current_ip = "1.2.3.4"
    manager._egress_state = "tunnel_up_full"
    manager._last_seen_started_at = "boot-1"
    manager._evidence_epoch = 0
    keep, reason = manager._keep_usable_verdict()
    assert keep is False
    assert reason == "no-client-proof"


def test_startup_connect_consults_the_guard():
    manager = object.__new__(VPNManager)
    manager._station = 2
    manager._status = "connected"
    manager._current_ip = "1.2.3.4"
    manager._egress_state = "tunnel_up_full"
    manager._startup_connect_started_at = 1.0
    manager._keep_usable_verdict = lambda: (True, "usable")
    calls = []

    async def _connect():
        calls.append(True)

    manager.connect = _connect
    asyncio.run(manager._startup_connect())
    assert calls == []


def test_startup_connect_runs_when_guard_refuses_to_keep():
    manager = object.__new__(VPNManager)
    manager._station = 2
    manager._status = "connected"
    manager._current_ip = "1.2.3.4"
    manager._egress_state = "tunnel_down"
    manager._startup_connect_started_at = 1.0
    manager._keep_usable_verdict = lambda: (False, "tunnel_down")
    calls = []

    async def _connect():
        calls.append(True)

    manager.connect = _connect
    asyncio.run(manager._startup_connect())
    assert calls == [True]

