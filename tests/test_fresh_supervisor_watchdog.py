"""Watchdog tests: a live-but-wedged supervisor must be replaced, not trusted."""

from __future__ import annotations

import os
import subprocess
import time

import pytest

import free.pool as pool
import opencode as oc


def _supervisor_files(tmp_path, monkeypatch, *, log_age_s: float, pid: int = 4242):
    logs = tmp_path / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    lock = logs / "fresh_chain_supervisor.lock"
    log = logs / "fresh_chain_supervisor.log"
    lock.write_text(
        '{"pid": %d, "ts": %.1f}' % (pid, time.time()), encoding="utf-8"
    )
    log.write_text("heartbeat: mode=enforce\n", encoding="utf-8")
    stamp = time.time() - log_age_s
    os.utime(log, (stamp, stamp))
    monkeypatch.setattr(oc, "_fresh_chain_supervisor_paths", lambda: (lock, log))
    return lock, log


def test_heartbeat_fresh_while_log_is_recent(tmp_path, monkeypatch):
    _supervisor_files(tmp_path, monkeypatch, log_age_s=5.0)
    assert oc._fresh_chain_supervisor_heartbeat_fresh() is True


def test_alive_is_false_when_pid_lives_but_heartbeat_is_silent(tmp_path, monkeypatch):
    _supervisor_files(
        tmp_path,
        monkeypatch,
        log_age_s=oc.FRESH_SUPERVISOR_HEARTBEAT_STALE_S + 30.0,
    )
    monkeypatch.setattr(oc, "_fresh_chain_supervisor_pid_running", lambda pid: True)
    assert oc._fresh_chain_supervisor_heartbeat_fresh() is False
    assert oc._fresh_chain_supervisor_alive() is False


def test_watchdog_replaces_hung_supervisor(tmp_path, monkeypatch):
    _supervisor_files(
        tmp_path,
        monkeypatch,
        log_age_s=oc.FRESH_SUPERVISOR_HEARTBEAT_STALE_S + 30.0,
    )
    calls = {"killed": 0, "spawned": 0}
    monkeypatch.setattr(oc, "yaml_get", lambda *a, **k: "enforce")
    monkeypatch.setattr(oc, "_fresh_chain_supervisor_pid_running", lambda pid: True)

    def fake_stop():
        calls["killed"] += 1
        return True

    class _FakePopen:
        def __init__(self, *args, **kwargs):
            calls["spawned"] += 1

    monkeypatch.setattr(oc, "_stop_hung_fresh_chain_supervisor", fake_stop)
    monkeypatch.setattr(subprocess, "Popen", _FakePopen)
    oc._ensure_fresh_chain_supervisor()
    assert calls == {"killed": 1, "spawned": 1}


def test_watchdog_leaves_a_beating_supervisor_alone(tmp_path, monkeypatch):
    _supervisor_files(tmp_path, monkeypatch, log_age_s=5.0)
    monkeypatch.setattr(oc, "yaml_get", lambda *a, **k: "enforce")
    monkeypatch.setattr(oc, "_fresh_chain_supervisor_pid_running", lambda pid: True)
    monkeypatch.setattr(
        subprocess, "Popen", lambda *a, **k: pytest.fail("must not respawn")
    )
    oc._ensure_fresh_chain_supervisor()


def test_stop_hung_refuses_a_freshly_started_supervisor(tmp_path, monkeypatch):
    # The lock was written just now: even with an old log the watchdog gives
    # a new supervisor the full heartbeat window before judging it.
    _supervisor_files(tmp_path, monkeypatch, log_age_s=999.0)
    monkeypatch.setattr(oc, "_fresh_chain_supervisor_identity", lambda pid: True)
    assert oc._stop_hung_fresh_chain_supervisor() is False


def test_pool_does_not_delegate_to_a_silent_supervisor(tmp_path, monkeypatch):
    _lock, log = _supervisor_files(
        tmp_path,
        monkeypatch,
        log_age_s=pool._SUPERVISOR_HEARTBEAT_STALE_S + 30.0,
    )
    monkeypatch.setattr(pool, "_ROOT", str(tmp_path))
    monkeypatch.setattr(pool, "_supervisor_pid_running", lambda pid: True)
    assert pool._fresh_chain_supervisor_alive() is False
    fresh = time.time()
    os.utime(log, (fresh, fresh))
    assert pool._fresh_chain_supervisor_alive() is True
    log.unlink()
    assert pool._fresh_chain_supervisor_alive() is False
