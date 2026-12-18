"""Supervisor recovery predicate tests (no Docker, no network)."""

from __future__ import annotations

import os
import subprocess

import pytest

from scripts import fresh_chain_supervisor as supervisor


def _station(**overrides):
    value = {
        "station_usable": True,
        "model_usable": True,
        "model_usable_reason": None,
        "health": {"state": "healthy"},
    }
    value.update(overrides)
    return value


@pytest.mark.parametrize("health", ["starting", "healthy"])
def test_settling_uses_container_age_not_time_first_seen(monkeypatch, health):
    monkeypatch.setattr(supervisor, "_docker_health", lambda _: (health, 1000.0))
    monkeypatch.setattr(supervisor, "_socks_port_open", lambda _: False)
    station = _station(station=2, current_ip="", station_usable=False)
    expiry = 1000.0 + supervisor.SOCKS_STARTUP_GRACE_S
    # A first poll after the deadline does not give the same container a new grace period.
    assert supervisor._station_settling(station, now=expiry) is False
    assert supervisor._needs_chain(station) is True
    assert supervisor._station_settling(station, now=expiry - 1) is True
    assert supervisor._station_settling(station, now=expiry) is False


def test_docker_health_reads_health_and_container_start(monkeypatch):
    result = subprocess.CompletedProcess([], 0, stdout="healthy 2026-11-28T15:34:20.237407144Z\n")
    monkeypatch.setattr(supervisor.subprocess, "run", lambda *a, **k: result)
    health, started = supervisor._docker_health("test-vpn")
    assert health == "healthy"
    assert started == pytest.approx(1795880060.237407)
    result.stdout = "healthy unavailable\n"
    assert supervisor._docker_health("test-vpn") == ("healthy", None)


def test_network_repair_treats_quota_and_connectivity_independently():
    def row(sid, egress, **vpn):
        return _station(
            station=sid, station_usable=False, model_usable=False,
            vpn_status="error", egress_state=egress,
            current_ip="203.0.113.7", client_usable_reason="quota=daily-bucket-exhausted",
            vpn=vpn,
        )

    stations = {
        1: row(1, "tunnel_up_full"),
        2: row(2, "tunnel_down"),
        3: row(3, "tunnel_down", desired_connected=False),
        4: row(4, "tunnel_down", auth_cool_remaining_s=30),
        5: row(5, "tunnel_down"),
        6: row(6, "tunnel_down"),
    }
    scope = list(stations)
    attempts = {}
    assert all(supervisor._quota_wait_for_model(st, {}) for st in stations.values())
    assert supervisor._network_repair_candidate(stations, scope, {2}, {5: True}, attempts, now=100) == 6
    attempts[6] = 100
    assert supervisor._network_repair_candidate(stations, scope, set(), {5: True}, attempts, now=110) == 2
    attempts[2] = 110
    assert supervisor._network_repair_candidate(stations, scope, set(), {5: True}, attempts, now=120) is None
    retry_at = 100 + supervisor.NETWORK_REPAIR_COOLDOWN_S
    assert supervisor._network_repair_candidate(stations, scope, set(), {5: True}, attempts, now=retry_at) == 6


def test_network_repair_restarts_only_the_failed_station(monkeypatch):
    calls = []
    monkeypatch.setattr(supervisor, "_docker_action", lambda *args: calls.append(args) or True)
    monkeypatch.setattr(supervisor, "log", lambda *args: None)
    monkeypatch.setattr(supervisor, "event", lambda *args, **kwargs: None)
    monkeypatch.setattr(supervisor.time, "time", lambda: 100.0)
    stations = {
        1: _station(station=1, egress_state="tunnel_up_full"),
        2: _station(station=2, egress_state="tunnel_down", client_usable_reason="quota=daily-bucket-exhausted"),
    }
    attempts = {}
    for _ in range(2):
        supervisor._repair_in_place(stations, [1, 2], set(), {}, attempts, now=100.0)
    assert calls == [("restart", "opencode-vpn-2")]
    assert attempts == {2: 100.0}


def test_quota_wait_is_scoped_to_the_reported_model():
    station = _station(current_ip="203.0.113.7", model="m1", egress_state="tunnel_up_full")
    health = {"quota_ledger": {"buckets": [{"ip": station["current_ip"], "bucket": "m1", "exhausted": True}]}}
    assert supervisor._quota_wait_for_model(station, health)
    assert not supervisor._quota_wait_for_model(station, health, "m2")
    assert not supervisor._network_repair_needed(station)


def test_quota_blocked_primary_model_triggers_scan_even_when_other_model_serves():
    station = _station(
        station=1,
        current_ip="203.0.113.7",
        model="deepseek-v4.1-flash-free",
        client_usable=True,
        model_usable=False,
        model_usable_reason="quota-blocked",
        model_usable_by_model={
            "deepseek-v4.1-flash-free": {"usable": False, "reason": "quota-blocked"},
            "mimo-v2.6-flash-free": {"usable": True, "reason": None},
        },
        vpn_status="connected",
        egress_state="tunnel_up_full",
    )
    assert supervisor._quota_wait_for_model(station, {}) is True
    assert supervisor._quota_wait_for_model(
        station, {}, "mimo-v2.6-flash-free"
    ) is False
    assert supervisor._quota_scan_must_skip(station, None, set()) is False


def test_quota_scan_stays_eligible_on_exhausted_bucket_and_fresh_429():
    """A burned egress or a fresh-IP 429 refusal must not park the station.

    The quota is per egress IP: another NordVPN host is a fresh bucket, so
    the in-place scan lane stays open (testable catalog) under quota_wait.
    Only a live chain, a settling tunnel, an AUTH stop, an in-flight
    refresh, the cadence, or not being in quota_wait close it.
    """

    base = {
        "quota_wait": {2},
        "scanning": set(),
        "settling": set(),
        "auth_stopped": set(),
        "running": {},
        "quota_scan_at": {},
        "now": 1_000.0,
    }
    assert supervisor._quota_scan_eligible(2, **base) is True
    assert supervisor._quota_scan_eligible(2, **{**base, "quota_wait": set()}) is False
    assert supervisor._quota_scan_eligible(2, **{**base, "quota_wait": None}) is False
    assert supervisor._quota_scan_eligible(3, **base) is False
    assert supervisor._quota_scan_eligible(2, **{**base, "scanning": {2}}) is False
    assert supervisor._quota_scan_eligible(2, **{**base, "settling": {2}}) is False
    assert supervisor._quota_scan_eligible(2, **{**base, "auth_stopped": {2}}) is False
    assert supervisor._quota_scan_eligible(2, **{**base, "running": {2: True}}) is False
    recent = {**base, "quota_scan_at": {2: 1_000.0 - supervisor.QUOTA_SCAN_INTERVAL_S + 1.0}}
    assert supervisor._quota_scan_eligible(2, **recent) is False
    due = {**base, "quota_scan_at": {2: 1_000.0 - supervisor.QUOTA_SCAN_INTERVAL_S}}
    assert supervisor._quota_scan_eligible(2, **due) is True


def test_stop_chain_keeps_lock_while_process_is_alive(tmp_path, monkeypatch):
    lock = tmp_path / "station.lock"
    lock.write_text("owned", encoding="utf-8")
    monkeypatch.setattr(supervisor, "_lock_state", lambda *args: (lock, 42))
    monkeypatch.setattr(supervisor, "_pid_alive", lambda *args: True)
    monkeypatch.setattr(supervisor.subprocess, "run", lambda *a, **kw: None)
    monkeypatch.setattr(supervisor.os, "kill", lambda *a: None)
    assert not supervisor._stop_chain(2)
    assert lock.exists()


def test_recovered_requires_a_fresh_model_proof():
    assert supervisor._station_recovered(_station()) is True
    assert (
        supervisor._station_recovered(
            _station(model_usable=False, model_usable_reason="probe-error")
        )
        is False
    )
    assert (
        supervisor._station_recovered(
            _station(model_usable=False, model_usable_reason="quota-429")
        )
        is False
    )


def test_recovered_rejects_an_unusable_tunnel():
    assert (
        supervisor._station_recovered(_station(station_usable=False)) is False
    )


def test_recovered_rejects_a_transitional_health_state():
    for state in ("repairing", "probing", "suspect", "parked"):
        assert (
            supervisor._station_recovered(_station(health={"state": state}))
            is False
        )


def test_needs_chain_only_for_unusable_stations():
    healthy = {
        "current_ip": "203.0.113.7",
        "station_usable": True,
        "model_usable": True,
        "health": {"state": "healthy"},
    }
    assert supervisor._needs_chain(healthy) is False
    assert (
        supervisor._needs_chain({**healthy, "model_usable": False}) is True
    )
    assert supervisor._needs_chain({**healthy, "current_ip": ""}) is True
    assert (
        supervisor._needs_chain({**healthy, "station_usable": False}) is True
    )


def test_any_model_proof_counts_as_usable():
    station = _station(
        model_usable=False,
        model_usable_by_model={"m2": {"usable": True}},
    )
    assert supervisor._station_recovered(station) is True
    assert (
        supervisor._needs_chain(
            {
                "current_ip": "203.0.113.7",
                "station_usable": True,
                "model_usable": False,
                "model_usable_by_model": {"m2": {"usable": True}},
                "health": {"state": "healthy"},
            }
        )
        is False
    )


def test_chain_code_stale_detects_a_newer_module(tmp_path, monkeypatch):
    lock = tmp_path / "chain.lock"
    lock.write_text("", encoding="utf-8")
    module = tmp_path / "fresh_chain.py"
    module.write_text("", encoding="utf-8")
    os.utime(lock, (1_000.0, 1_000.0))
    os.utime(module, (2_000.0, 2_000.0))
    monkeypatch.setattr(supervisor, "CHAIN_CODE_PATHS", (module,))

    assert supervisor._chain_code_stale(lock) is True
    os.utime(module, (999.0, 999.0))
    assert supervisor._chain_code_stale(lock) is False


def test_credential_refresh_respects_the_cooldown(tmp_path, monkeypatch):
    script = tmp_path / "scripts" / "refresh_nord_credentials.py"
    script.parent.mkdir(parents=True)
    script.write_text("", encoding="utf-8")
    monkeypatch.setattr(supervisor, "ROOT", tmp_path)
    calls = []

    def fake_run(*args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args[0] if args else [], 0, "", "")

    monkeypatch.setattr(supervisor.subprocess, "run", fake_run)

    assert supervisor._refresh_credentials_if_due(now=1_800_000_000.0) is True
    assert supervisor._refresh_credentials_if_due(now=1_800_000_001.0) is False
    assert len(calls) == 1


def test_heartbeat_is_logged_on_interval_in_every_mode(monkeypatch):
    lines: list[str] = []
    monkeypatch.setattr(supervisor, "log", lines.append)
    last = supervisor._maybe_log_heartbeat(0.0, "off", now=1_000.0)
    assert last == 1_000.0
    assert lines == ["heartbeat: mode=off"]
    # Within the interval: no new line, timestamp unchanged.
    last = supervisor._maybe_log_heartbeat(last, "off", now=1_030.0)
    assert last == 1_000.0
    assert len(lines) == 1
    # Idle mode still beats, so the proxy watchdog never sees a silent log.
    last = supervisor._maybe_log_heartbeat(last, "off", now=1_061.0)
    assert last == 1_061.0
    assert lines == ["heartbeat: mode=off", "heartbeat: mode=off"]
