"""Auto transport chain: try WireGuard, then OpenVPN TCP, same server."""

from __future__ import annotations

import argparse
import importlib.util
import types
from pathlib import Path

import pytest

from free.ip_registry.domain import BindResult, ProbeResult

ROOT = Path(__file__).resolve().parent.parent


def _module():
    path = ROOT / "scripts" / "fresh_chain.py"
    spec = importlib.util.spec_from_file_location("fresh_chain_auto", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.asyncio
async def test_auto_chain_uses_one_rotate_batch(tmp_path, monkeypatch):
    module = _module()
    rotate_calls = []
    assign_calls = []

    class Binder:
        tri_stack = True

        async def rotate_outcome(self, candidates, constraints=None, *, wait=True):
            rotate_calls.append((candidates, constraints, wait))
            return types.SimpleNamespace(
                ok=True,
                state="committed",
                hostname=candidates[0].hostname,
                egress_ip="1.2.3.4",
                error="",
            )

        async def assign(self, station, hostname, country=None, **kwargs):
            assign_calls.append(hostname)
            return BindResult(True, hostname, egress_ip="1.2.3.4")

    class Probe:
        async def probe(self, station, model):
            return ProbeResult(status=200, tested_at=0.0, valid=True)

    async def probe_with_fallbacks(probe, station, model, fallbacks):
        return ProbeResult(status=200, tested_at=0.0, valid=True), model

    async def restore(*args, **kwargs):
        return False

    monkeypatch.setattr(module, "_active_hosts", lambda *a, **k: set())
    monkeypatch.setattr(module, "_active_egress_ips", lambda *a, **k: set())
    monkeypatch.setattr(module, "_ledger_exhausted_ips", lambda *a, **k: set())
    monkeypatch.setattr(module, "_clean_station_container", lambda *a, **k: None)
    monkeypatch.setattr(module, "mark", lambda *a, **k: None)
    monkeypatch.setattr(module, "_record_registry_winner", lambda *a, **k: None)
    monkeypatch.setattr(module, "_record_verified_spare", lambda *a, **k: None)
    monkeypatch.setattr(module, "_persist_env_pin", lambda *a, **k: None)
    monkeypatch.setattr(module, "_station_snapshot", lambda *a, **k: {})
    monkeypatch.setattr(module, "_restore_previous_host", restore)
    monkeypatch.setattr(module, "_probe_with_fallbacks", probe_with_fallbacks)
    monkeypatch.setattr(
        module,
        "yaml_get",
        lambda section, key, default=None: False
        if key == "allocator.scan_audit_enabled"
        else default,
    )

    args = argparse.Namespace(
        station=2,
        transport="auto",
        claims_db=str(tmp_path / "claims.db"),
        rebind_limit=100,
        delay=0.0,
        max=1,
        model="m",
        probe_models=[],
        api_base="http://127.0.0.1:4000",
        claims=True,
    )
    candidates = [
        {
            "host": "both.nordvpn.com",
            "country": "Germany",
            "transports": ["wireguard", "openvpn-tcp"],
        }
    ]
    binder = Binder()

    rc = await module._run_claims(
        args,
        candidates,
        binder,
        Probe(),
        tmp_path / "state.json",
        {},
        set(),
        {},
    )

    assert rc == 0
    assert len(rotate_calls) == 1
    assert [c.hostname for c in rotate_calls[0][0]] == ["both.nordvpn.com"]
    assert assign_calls == ["both.nordvpn.com"]


async def test_auto_chain_rejects_an_exhausted_rotate_without_assign(
    tmp_path, monkeypatch
):
    module = _module()
    rotate_calls = []
    assign_calls = []

    class Binder:
        tri_stack = True

        async def rotate_outcome(self, candidates, constraints=None, *, wait=True):
            rotate_calls.append(candidates)
            return types.SimpleNamespace(
                ok=False,
                state="exhausted",
                hostname="",
                egress_ip="",
                error="all candidates exhausted",
            )

        async def assign(self, station, hostname, country=None, **kwargs):
            assign_calls.append(hostname)
            return BindResult(True, hostname, egress_ip="1.2.3.4")

    class Probe:
        async def probe(self, station, model):
            return ProbeResult(status=200, tested_at=0.0, valid=True)

    async def restore(*args, **kwargs):
        return False

    monkeypatch.setattr(module, "_active_hosts", lambda *a, **k: set())
    monkeypatch.setattr(module, "_active_egress_ips", lambda *a, **k: set())
    monkeypatch.setattr(module, "_ledger_exhausted_ips", lambda *a, **k: set())
    monkeypatch.setattr(module, "_clean_station_container", lambda *a, **k: None)
    monkeypatch.setattr(module, "mark", lambda *a, **k: None)
    monkeypatch.setattr(module, "_record_registry_winner", lambda *a, **k: None)
    monkeypatch.setattr(module, "_record_verified_spare", lambda *a, **k: None)
    monkeypatch.setattr(module, "_persist_env_pin", lambda *a, **k: None)
    monkeypatch.setattr(module, "_station_snapshot", lambda *a, **k: {})
    monkeypatch.setattr(module, "_restore_previous_host", restore)
    monkeypatch.setattr(
        module,
        "yaml_get",
        lambda section, key, default=None: False
        if key == "allocator.scan_audit_enabled"
        else 1 if key == "allocator.rotate_batch_candidates" else default,
    )

    args = argparse.Namespace(
        station=2,
        transport="auto",
        claims_db=str(tmp_path / "claims.db"),
        rebind_limit=100,
        delay=0.0,
        max=1,
        model="m",
        probe_models=[],
        api_base="http://127.0.0.1:4000",
        claims=True,
    )
    candidates = [
        {"host": host, "country": "Germany", "transports": ["wireguard"]}
        for host in ("first.invalid", "second.invalid")
    ]

    rc = await module._run_claims(
        args,
        candidates,
        Binder(),
        Probe(),
        tmp_path / "state.json",
        {},
        set(),
        {},
    )

    assert rc == 2
    assert len(rotate_calls) == 1
    assert assign_calls == []


@pytest.mark.asyncio
async def test_committed_current_falls_back_to_per_candidate_bind(
    tmp_path, monkeypatch
):
    """A rotate that re-commits the current tunnel must not burn the batch:
    the candidates were never tried. The chain falls through to the
    per-candidate assign/switch path (proven live: direct switch moved
    station 1 in ~1.5 s while rotate no-oped)."""

    module = _module()
    assign_calls = []

    class Binder:
        tri_stack = True

        async def rotate_outcome(self, candidates, constraints=None, *, wait=True):
            return types.SimpleNamespace(
                ok=False,
                state="committed-current",
                hostname="current.invalid",
                egress_ip="9.9.9.9",
                error="rotate committed current host current.invalid (no move)",
            )

        async def assign(self, station, hostname, country=None, **kwargs):
            assign_calls.append(hostname)
            return BindResult(True, hostname, egress_ip="5.5.5.5")

    class Probe:
        async def probe(self, station, model):
            return ProbeResult(status=200, tested_at=0.0, valid=True)

    async def probe_with_fallbacks(probe, station, model, fallbacks):
        return ProbeResult(status=200, tested_at=0.0, valid=True), model

    async def restore(*args, **kwargs):
        return False

    monkeypatch.setattr(module, "_active_hosts", lambda *a, **k: set())
    monkeypatch.setattr(module, "_active_egress_ips", lambda *a, **k: set())
    monkeypatch.setattr(module, "_ledger_exhausted_ips", lambda *a, **k: set())
    monkeypatch.setattr(module, "_clean_station_container", lambda *a, **k: None)
    monkeypatch.setattr(module, "mark", lambda *a, **k: None)
    monkeypatch.setattr(module, "_record_registry_winner", lambda *a, **k: None)
    monkeypatch.setattr(module, "_record_verified_spare", lambda *a, **k: None)
    monkeypatch.setattr(module, "_persist_env_pin", lambda *a, **k: None)
    monkeypatch.setattr(module, "_station_snapshot", lambda *a, **k: {})
    monkeypatch.setattr(module, "_restore_previous_host", restore)
    monkeypatch.setattr(module, "_probe_with_fallbacks", probe_with_fallbacks)
    monkeypatch.setattr(
        module,
        "yaml_get",
        lambda section, key, default=None: 1
        if key == "allocator.rotate_batch_candidates"
        else False
        if key == "allocator.scan_audit_enabled"
        else default,
    )

    args = argparse.Namespace(
        station=2,
        transport="auto",
        claims_db=str(tmp_path / "claims.db"),
        rebind_limit=100,
        delay=0.0,
        max=1,
        model="m",
        probe_models=[],
        api_base="http://127.0.0.1:4000",
        claims=True,
    )
    candidates = [
        {"host": "next.invalid", "country": "Germany", "transports": ["wireguard"]}
    ]

    rc = await module._run_claims(
        args,
        candidates,
        Binder(),
        Probe(),
        tmp_path / "state.json",
        {},
        set(),
        {},
    )

    assert rc == 0
    assert assign_calls == ["next.invalid"]


@pytest.mark.asyncio
async def test_auto_chain_forwards_burned_ips_to_rotate_constraints(
    tmp_path, monkeypatch
):
    module = _module()
    rotate_calls = []

    class Binder:
        tri_stack = True

        async def rotate_outcome(self, candidates, constraints=None, *, wait=True):
            rotate_calls.append((candidates, constraints, wait))
            return types.SimpleNamespace(
                ok=False,
                state="exhausted",
                hostname="",
                egress_ip="",
                error="all candidates exhausted",
            )

        async def assign(self, *_args, **_kwargs):  # pragma: no cover - must not run
            raise AssertionError("exhausted rotate must not fall through to assign")

    class Probe:
        async def probe(self, station, model):
            return ProbeResult(status=200, tested_at=0.0, valid=True)

    async def restore(*args, **kwargs):
        return False

    monkeypatch.setattr(module, "_active_hosts", lambda *a, **k: set())
    monkeypatch.setattr(module, "_active_egress_ips", lambda *a, **k: set())
    monkeypatch.setattr(module, "_ledger_exhausted_ips", lambda *a, **k: set())
    monkeypatch.setattr(module, "_clean_station_container", lambda *a, **k: None)
    monkeypatch.setattr(module, "_station_snapshot", lambda *a, **k: {"host": "current.invalid", "ip": "9.9.9.9"})
    monkeypatch.setattr(module, "_restore_previous_host", restore)
    monkeypatch.setattr(
        module,
        "yaml_get",
        lambda section, key, default=None: False
        if key == "allocator.scan_audit_enabled"
        else 1
        if key == "allocator.rotate_batch_candidates"
        else default,
    )

    args = argparse.Namespace(
        station=2,
        transport="auto",
        claims_db=str(tmp_path / "claims.db"),
        rebind_limit=100,
        delay=0.0,
        max=1,
        model="m",
        probe_models=[],
        api_base="http://127.0.0.1:4000",
        claims=True,
    )
    candidates = [{"host": "next.invalid", "country": "Germany", "transports": ["wireguard"]}]

    rc = await module._run_claims(
        args,
        candidates,
        Binder(),
        Probe(),
        tmp_path / "state.json",
        {},
        {"186.247.190.113", "2001:15e8:110:542e"},
        {},
    )

    assert rc == 2
    assert len(rotate_calls) == 1
    constraints = rotate_calls[0][1]
    assert constraints.require_new_ip is True
    assert constraints.exclude_hostnames == ("current.invalid",)
    assert constraints.exclude_ips == ("186.247.190.113",)


@pytest.mark.asyncio
async def test_auto_chain_batch_fill_skips_filtered_claims(tmp_path, monkeypatch):
    """Regression: batch size bounds retained hosts, not raw claims read.

    claim_next returns catalog hosts outside this run's snapshot first; the
    old ``for _ in range(batch)`` loop consumed its whole budget rejecting
    them and exited "catalog exhausted" with a nearly empty batch.
    """

    module = _module()
    rotate_calls = []

    class Binder:
        tri_stack = True

        async def rotate_outcome(self, candidates, constraints=None, *, wait=True):
            rotate_calls.append((candidates, constraints, wait))
            return types.SimpleNamespace(
                ok=False,
                state="exhausted",
                hostname="",
                egress_ip="",
                error="all candidates exhausted",
            )

        async def assign(self, *_args, **_kwargs):  # pragma: no cover - must not run
            raise AssertionError("exhausted rotate must not fall through to assign")

    class Probe:
        async def probe(self, station, model):
            return ProbeResult(status=200, tested_at=0.0, valid=True)

    async def restore(*args, **kwargs):
        return False

    monkeypatch.setattr(module, "_active_hosts", lambda *a, **k: set())
    monkeypatch.setattr(module, "_active_egress_ips", lambda *a, **k: set())
    monkeypatch.setattr(module, "_ledger_exhausted_ips", lambda *a, **k: set())
    monkeypatch.setattr(module, "_clean_station_container", lambda *a, **k: None)
    monkeypatch.setattr(module, "_station_snapshot", lambda *a, **k: {})
    monkeypatch.setattr(module, "_restore_previous_host", restore)
    monkeypatch.setattr(
        module,
        "yaml_get",
        lambda section, key, default=None: 2
        if key == "allocator.rotate_batch_candidates"
        else default,
    )

    args = argparse.Namespace(
        station=2,
        transport="auto",
        claims_db=str(tmp_path / "claims.db"),
        rebind_limit=100,
        delay=0.0,
        max=1,
        model="m",
        probe_models=[],
        api_base="http://127.0.0.1:4000",
        claims=True,
    )
    # Seed stale catalog rows first: claim_next returns them (priority 0,1)
    # but this run's snapshot only contains the two fresh hosts.
    from free.catalog_claims import CatalogClaims

    claims = CatalogClaims(str(tmp_path / "claims.db"))
    claims.seed(
        [
            {"host": "stale-a.invalid", "country": "Nowhere"},
            {"host": "stale-b.invalid", "country": "Nowhere"},
        ]
    )
    claims.close()
    candidates = [
        {"host": host, "country": "Germany", "transports": ["wireguard"]}
        for host in ("fresh-a.invalid", "fresh-b.invalid")
    ]

    rc = await module._run_claims(
        args,
        candidates,
        Binder(),
        Probe(),
        tmp_path / "state.json",
        {},
        set(),
        {},
    )

    assert rc == 2
    assert len(rotate_calls) == 1
    assert [c.hostname for c in rotate_calls[0][0]] == [
        "fresh-a.invalid",
        "fresh-b.invalid",
    ]


def test_registry_transport_never_returns_auto():
    from scripts.fresh_chain import _resolve_winner_transport

    class Binder:
        def current_transport(self, station):
            return "openvpn-udp"

    assert _resolve_winner_transport("auto", Binder(), 4) == "openvpn-udp"
    assert _resolve_winner_transport("AUTO", None, 4) == "wireguard"
    assert _resolve_winner_transport("openvpn-tcp", None, 4) == "openvpn-tcp"
    assert _resolve_winner_transport("", None, 4) == "wireguard"


@pytest.mark.parametrize("quota_at", [None, "initial", "confirmation"])
async def test_auto_chain_tries_next_transport_for_same_host(tmp_path, monkeypatch, quota_at):
    module = _module()
    calls = []
    quota = ProbeResult(status=429, tested_at=0.0, retry_after_s=300.0, quota_scope="daily")

    class Binder:
        async def assign(
            self,
            station,
            hostname,
            country=None,
            *,
            vpn_type=None,
            openvpn_protocol=None,
            **kwargs,
        ):
            calls.append((vpn_type, openvpn_protocol))
            if vpn_type == "wireguard" and quota_at is None:
                return BindResult(False, hostname, error="no-egress")
            return BindResult(True, hostname, egress_ip="1.2.3.4")

    class Probe:
        pass

    results = iter(
        [quota] if quota_at == "initial" else [
            ProbeResult(status=200, tested_at=0.0),
            quota if quota_at == "confirmation" else ProbeResult(status=200, tested_at=0.0),
        ]
    )

    async def probe_with_fallbacks(probe, station, model, fallbacks):
        return next(results), model

    monkeypatch.setattr(module, "_record_registry_429", lambda *a, **k: None)

    async def restore(*args, **kwargs):
        return False

    monkeypatch.setattr(module, "_active_hosts", lambda *a, **k: set())
    monkeypatch.setattr(module, "_active_egress_ips", lambda *a, **k: set())
    monkeypatch.setattr(module, "_ledger_exhausted_ips", lambda *a, **k: set())
    monkeypatch.setattr(module, "_clean_station_container", lambda *a, **k: None)
    monkeypatch.setattr(module, "mark", lambda *a, **k: None)
    monkeypatch.setattr(module, "_record_registry_winner", lambda *a, **k: None)
    monkeypatch.setattr(module, "_record_verified_spare", lambda *a, **k: None)
    monkeypatch.setattr(module, "_persist_env_pin", lambda *a, **k: None)
    monkeypatch.setattr(module, "_station_snapshot", lambda *a, **k: {})
    monkeypatch.setattr(module, "_restore_previous_host", restore)
    monkeypatch.setattr(module, "_probe_with_fallbacks", probe_with_fallbacks)
    monkeypatch.setattr(
        module,
        "yaml_get",
        lambda section, key, default=None: False
        if key == "allocator.scan_audit_enabled"
        else default,
    )

    args = argparse.Namespace(
        station=2,
        transport="auto",
        claims_db=str(tmp_path / "claims.db"),
        rebind_limit=100,
        delay=0.0,
        max=1,
        model="m",
        probe_models=[],
        api_base="http://127.0.0.1:4000",
        claims=True,
    )
    candidates = [
        {
            "host": "both.nordvpn.com",
            "country": "Germany",
            "transports": ["wireguard", "openvpn-tcp"],
        }
    ]
    rc = await module._run_claims(
        args,
        candidates,
        Binder(),
        Probe(),
        tmp_path / "state.json",
        {},
        set(),
        {},
    )
    if quota_at is None:
        assert rc == 0
        assert calls == [("wireguard", None), ("openvpn", "tcp")]
    else:
        assert rc == 2
        assert calls == [("wireguard", None)]
        assert module.load_state(tmp_path / "state.json")["results"][-1]["status"] == "429"


def test_station_transport_follows_station_stack(tmp_path, monkeypatch):
    module = _module()
    (tmp_path / ".env").write_text(
        "VPN_TYPE_STATION2=wireguard\n"
        "VPN_TYPE_STATION3=openvpn\n"
        "OPENVPN_PROTOCOL=tcp\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(module, "ROOT", tmp_path)
    monkeypatch.setattr(
        module, "yaml_get", lambda section, key, default=None: default
    )
    assert module._station_transport(2) == "wireguard"
    assert module._station_transport(3) == "openvpn-tcp"


def test_station_transport_defaults_to_configured_order(tmp_path, monkeypatch):
    module = _module()
    (tmp_path / ".env").write_text("", encoding="utf-8")
    monkeypatch.setattr(module, "ROOT", tmp_path)
    monkeypatch.setattr(
        module,
        "yaml_get",
        lambda section, key, default=None: "openvpn-udp"
        if key == "ovpn_protocol"
        else default,
    )
    assert module._station_transport(4) == ""


def test_active_egress_ips_counts_every_other_station(monkeypatch):
    """Uniqueness is fleet-wide: a burned/unproven station still owns its IP.

    Live regression 2026-12-09: stations 2 and 6 shared 186.247.51.11
    because the gate only counted serving stations. The requesting station
    is the only exclusion; nested vpn.ip/current_ip count too.
    """

    module = _module()

    class Resp:
        def json(self):
            return {
                "stations": [
                    {"station": 1, "current_ip": "203.0.113.1"},
                    {
                        "station": 2,
                        "current_ip": "203.0.113.2",
                        "model_usable": False,
                        "client_usable": False,
                    },
                    {"station": 3, "vpn": {"ip": "203.0.113.3"}},
                    {"station": 4, "vpn": {"current_ip": "203.0.113.4"}},
                    {"station": 6, "current_ip": "203.0.113.2"},
                    {"station": 5, "current_ip": ""},
                ]
            }

    monkeypatch.setattr(module.requests, "get", lambda *a, **k: Resp())
    assert module._active_egress_ips("http://127.0.0.1:4000", 6) == {
        "203.0.113.1",
        "203.0.113.2",
        "203.0.113.3",
        "203.0.113.4",
    }
    assert module._active_egress_ips("http://127.0.0.1:4000", 1) == {
        "203.0.113.2",
        "203.0.113.3",
        "203.0.113.4",
    }


def test_fleet_usable_counts_model_usable(monkeypatch):
    module = _module()

    class Response:
        def json(self):
            return {
                "stations": [
                    {"station": 1, "model_usable": True},
                    {"station": 2, "client_usable": True},
                    {"station": 3, "station_usable": False},
                ]
            }

    monkeypatch.setattr(
        module.requests, "get", lambda *a, **k: Response()
    )
    assert module._fleet_usable() == 2
