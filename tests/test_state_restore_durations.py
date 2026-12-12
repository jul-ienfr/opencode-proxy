"""[T017] L'état persisté doit survivre à un reboot (horloge monotone).

`time.monotonic()` repart de zéro au reboot. Persister `parked_until`,
`blocked_until`, `last_ok_at` tels quels produisait des échéances dans un
futur absurde. Ces tests verrouillent la persistance en **durées restantes**
et le rejet des epochs d'un boot antérieur.
"""

from __future__ import annotations

from types import SimpleNamespace

import free.ip_quota as ip_quota
import free.station_health as station_health


def test_station_health_export_uses_remaining_durations(monkeypatch):
    monkeypatch.setattr(station_health.time, "monotonic", lambda: 1_000.0)
    registry = station_health.StationHealthRegistry()
    item = registry.get(1)
    item.park(seconds=1_800.0, now=1_000.0)
    state = registry.export_state()["1"]
    assert state["parked_remaining_s"] == 1_800.0
    assert "parked_until" not in state
    assert "next_retry_at" not in state


def test_station_health_restore_replays_on_current_clock(monkeypatch):
    monkeypatch.setattr(station_health.time, "monotonic", lambda: 50_000.0)
    registry = station_health.StationHealthRegistry()
    registry.restore_state(
        {
            "1": {
                "state": "parked",
                "parked_remaining_s": 1_800.0,
                "next_retry_remaining_s": 600.0,
                "last_ok_age_s": 30.0,
            }
        }
    )
    item = registry.get(1)
    assert item.parked_until == 51_800.0
    assert item.next_retry_at == 50_600.0
    assert item.last_ok_at == 49_970.0


def test_station_health_restore_bounds_absurd_duration(monkeypatch):
    monkeypatch.setattr(station_health.time, "monotonic", lambda: 10.0)
    registry = station_health.StationHealthRegistry()
    registry.restore_state({"1": {"parked_remaining_s": 999_999_999.0}})
    assert registry.get(1).parked_until == 10.0 + station_health._MAX_PARK_RESTORE_S


def test_station_health_restore_discards_previous_boot_epoch(monkeypatch):
    monkeypatch.setattr(station_health.time, "monotonic", lambda: 269_939.0)
    registry = station_health.StationHealthRegistry()
    registry.restore_state({"1": {"last_ok_at": 762_626.0}})
    assert registry.get(1).last_ok_at == 0.0


def test_ip_quota_export_uses_remaining_durations(monkeypatch):
    monkeypatch.setattr(ip_quota.time, "monotonic", lambda: 2_000.0)
    registry = ip_quota.IpQuotaRegistry()
    station = SimpleNamespace(_station=1, current_ip="1.2.3.4")
    lease = registry.lease_for("m", station, now=2_000.0)
    lease.blocked_until = 2_900.0
    lease.last_429_at = 1_700.0
    lease.last_ok_at = 1_950.0
    state = registry.export_state()[0]
    assert state["blocked_remaining_s"] == 900.0
    assert state["last_429_age_s"] == 300.0
    assert state["last_ok_age_s"] == 50.0
    assert "blocked_until" not in state


def test_ip_quota_restore_replays_on_current_clock(monkeypatch):
    monkeypatch.setattr(ip_quota.time, "monotonic", lambda: 5.0)
    registry = ip_quota.IpQuotaRegistry()
    registry.restore_state(
        [
            {
                "model": "m",
                "station": 1,
                "ip": "1.2.3.4",
                "blocked_remaining_s": 900.0,
                "last_429_age_s": 120.0,
                "last_ok_age_s": 10.0,
                "state": "bad",
            }
        ]
    )
    lease = registry.lease_for("m", SimpleNamespace(_station=1, current_ip="1.2.3.4"))
    assert lease is not None
    assert lease.blocked_until == 905.0
    assert lease.last_429_at == 0.0  # 5 - 120 < 0 → borné
    assert lease.last_ok_at == 0.0


def test_ip_quota_restore_bounds_absurd_duration(monkeypatch):
    monkeypatch.setattr(ip_quota.time, "monotonic", lambda: 7.0)
    registry = ip_quota.IpQuotaRegistry()
    registry.restore_state(
        [{"model": "m", "station": 1, "ip": "1.2.3.4", "blocked_remaining_s": 999_999_999.0}]
    )
    lease = registry.lease_for("m", SimpleNamespace(_station=1, current_ip="1.2.3.4"))
    assert lease is not None
    assert lease.blocked_until == 7.0 + ip_quota._MAX_BLOCK_RESTORE_S
