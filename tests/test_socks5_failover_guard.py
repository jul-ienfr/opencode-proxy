"""Garde corrélée des timeouts SOCKS5 (événement amont vs proxy mort)."""

from __future__ import annotations

import time
from collections import deque
from types import SimpleNamespace

from free.pool import FreeIPPool, Socks5Endpoint


def _pool(*, timeout_pairs=()):
    pool = object.__new__(FreeIPPool)
    pool._vpn = SimpleNamespace(proxy_mode="socks5", enabled=True)
    first = Socks5Endpoint("127.0.0.1", 11080, label="warp-a", ipv6=True, index=0)
    second = Socks5Endpoint("127.0.0.1", 11085, label="warp-b", ipv6=True, index=1)
    pool._socks5_eps = [first, second]
    pool._socks5_current = first
    pool._socks5_any_other = lambda target: True
    pool._per = {}
    pool._socks5_timeout_log = deque(maxlen=64)
    pool._socks5_timeout_window_s = 60.0
    pool._socks5_timeout_threshold = 3
    now = time.monotonic()
    for sid, ip in timeout_pairs:
        pool._socks5_timeout_log.append((now, sid, ip))
    calls = []
    pool._apply_bad_mark = lambda target, cause: calls.append((target.pid, cause))
    return pool, first, calls


def test_socks5_timeout_bad_marks_outside_upstream_event():
    pool, endpoint, calls = _pool()
    pool.notify_connection_failure(endpoint)
    assert calls == [("warp-a", "timeout")]


def test_socks5_timeout_does_not_bad_mark_during_upstream_event():
    # Deux couples (station, IP) distincts déjà vus : le 3e déclenche la garde.
    pool, endpoint, calls = _pool(timeout_pairs=((1, "10.0.0.1"), (2, "10.0.0.2")))
    pool.notify_connection_failure(endpoint)
    assert calls == []


def test_socks5_timeout_respects_redundancy_floor():
    pool, endpoint, calls = _pool()
    third = Socks5Endpoint("127.0.0.1", 11086, label="warp-c", ipv6=True, index=2)
    fourth = Socks5Endpoint("127.0.0.1", 11087, label="warp-d", ipv6=True, index=3)
    pool._socks5_eps = [endpoint, *pool._socks5_eps[1:], third, fourth]
    busy_until = time.monotonic() + 60.0
    pool._per_station(pool._socks5_eps[1])["bad_until"] = busy_until
    pool._per_station(third)["bad_until"] = busy_until
    # 4 endpoints → plancher 3 ; un seul autre sain → pas de bad-mark.
    pool.notify_connection_failure(endpoint)
    assert calls == []


def test_capacity_snapshot_counts_socks5_endpoints():
    pool, first, _calls = _pool()
    third = Socks5Endpoint(
        "127.0.0.1", 11086, label="warp-c", ipv6=True, index=2,
        egress_ip="2a09:bac5:32d6:26aa::3da:3c",
    )
    first.egress_ip = "2a09:bac5:32d3:28aa::40d:31"
    first.current_ip = first.egress_ip
    pool._socks5_eps[1].egress_ip = "2a09:bac5:32d3:14dc::214:c4"
    pool._socks5_eps[1].current_ip = pool._socks5_eps[1].egress_ip
    third.current_ip = third.egress_ip
    pool._socks5_eps = [first, *pool._socks5_eps[1:], third]
    pool._socks5_client_usable = lambda endpoint: endpoint.pid != "warp-b"
    pool.model_usable = lambda model, endpoint, **kw: (endpoint.pid != "warp-b", None)
    # [P0/025 T003] `usable_stations` exige une preuve 200 (bucket modèle) —
    # les tests pinent donc aussi model_bucket_usable, pas seulement quota.
    pool.model_bucket_usable = lambda model, endpoint, **kw: endpoint.pid != "warp-b"
    cap = pool.capacity_snapshot()
    assert cap["configured_stations"] == 3
    assert cap["usable_stations"] == 2
    assert cap["unique_buckets_with_quota"] == 2
    assert cap["capacity_degraded"] is True
    assert cap["capacity_reason"] == "2/6 buckets prouvés 200 (2 avec quota, non prouvés)"


def _socks_eps(*specs):
    """Construit des Socks5Endpoint ``(label, egress_ip)`` pour la capacité."""
    return [
        Socks5Endpoint(
            "127.0.0.1",
            11080 + i,
            label=label,
            ipv6=":" in ip,
            egress_ip=ip,
            managed=True,
            provider="warp",
        )
        for i, (label, ip) in enumerate(specs)
    ]


def test_capacity_snapshot_duplicate_nat_bucket_keeps_points():
    """4 aliases IPv4 NAT + 12 /64 distincts = 13 points, pas 3 doublons en panne."""
    pool, _first, _calls = _pool()
    eps = _socks_eps(
        *[(f"warp-v4-{i}", "104.28.230.202") for i in range(4)],
        *[(f"warp-v6-{i}", f"2a09:bac5:32d3:{i:04x}::1") for i in range(12)],
    )
    pool._socks5_eps = eps
    pool._last_model = "m"
    pool._socks5_client_usable = lambda endpoint: True
    pool.model_usable = lambda model, endpoint, **kw: (True, None)
    pool.model_bucket_usable = lambda model, endpoint, **kw: True
    cap = pool.capacity_snapshot()
    assert cap["configured_stations"] == 16
    assert cap["usable_stations"] == 16
    assert cap["duplicate_stations"] == 3
    assert cap["unique_usable_buckets"] == 13
    assert cap["unique_buckets_with_quota"] == 13
    assert cap["target_slots"] == 6
    assert cap["capacity_degraded"] is False
    assert cap["capacity_reason"] is None
    assert cap["capacity_notes"] == ["3 endpoint(s) partagent un bucket"]


def test_capacity_snapshot_below_target_buckets_is_degraded():
    pool, _first, _calls = _pool()
    eps = _socks_eps(
        *[(f"warp-v6-{i}", f"2a09:bac5:32d3:{i:04x}::1") for i in range(5)]
    )
    pool._socks5_eps = eps
    pool._last_model = "m"
    pool._socks5_client_usable = lambda endpoint: True
    pool.model_usable = lambda model, endpoint, **kw: (True, None)
    pool.model_bucket_usable = lambda model, endpoint, **kw: True
    cap = pool.capacity_snapshot()
    assert cap["unique_buckets_with_quota"] == 5
    assert cap["capacity_degraded"] is True
    assert cap["capacity_reason"] == "5/6 buckets prouvés 200 (5 avec quota, non prouvés)"


def test_apply_bad_mark_keeps_socks5_floor_for_timeout():
    pool, first, _calls = _pool()
    del pool._apply_bad_mark  # use the real method, not the recorder
    pool._bad_ttl = 60.0
    pool._bad_ttl_by_cause = {}
    third = Socks5Endpoint("127.0.0.1", 11086, label="warp-c", ipv6=True, index=2)
    fourth = Socks5Endpoint("127.0.0.1", 11087, label="warp-d", ipv6=True, index=3)
    pool._socks5_eps = [first, *pool._socks5_eps[1:], third, fourth]
    busy_until = time.monotonic() + 60.0
    pool._per_station(pool._socks5_eps[1])["bad_until"] = busy_until
    pool._per_station(third)["bad_until"] = busy_until
    pool._apply_bad_mark(first, "timeout")
    per = pool._per_station(first)
    assert per["bad_until"] > time.monotonic()
    assert per["bad_cause"] == "timeout"
    assert per["degraded_override"] is True


def test_ledger_ip_ignores_logical_socks5_label():
    pool, endpoint, _calls = _pool()
    endpoint.current_ip = "socks5:warp-a"
    assert pool._ledger_ip(endpoint) == ""
    pool._per_station(endpoint)["last_confirmed_ip"] = "2a09:bac5:32d4:be::1"
    assert pool._ledger_ip(endpoint) == "2a09:bac5:32d4:be::1"
