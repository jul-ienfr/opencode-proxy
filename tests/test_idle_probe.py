"""Sonde des endpoints managés sans preuve ledger (maximiser les points).

Un endpoint `unproven` est exclu de la sélection par le ledger : sans sonde
explicite, il ne peut jamais se prouver lui-même. Ces tests vérifient que la
sonde ne touche que les `unproven`, reporte honnêtement 200/429, et n'invente
jamais une preuve sur une trame d'erreur (principe VII).
"""

from __future__ import annotations

import pytest

import opencode as oc
from free.egress_validation import ProbeOutcome


class _FakeLedger:
    def __init__(self, unproven: set[str]):
        self.unproven = set(unproven)

    def usable(self, raw, model, now=None):
        if raw in self.unproven:
            return False, "unproven"
        return True, None


class _FakeEndpoint:
    managed = True
    provider = "warp"

    def __init__(self, label: str, ip: str, port: int = 11080):
        self.label = label
        self.egress_ip = ip
        self.current_ip = ip
        self.socks5_url = f"socks5://127.0.0.1:{port}"


class _FakePool:
    def __init__(self, endpoints, unproven):
        self.endpoints = list(endpoints)
        self.ledger = _FakeLedger(unproven)
        self.calls = []

    def _socks5_enabled_eps(self):
        return list(self.endpoints)

    def _get_ledger(self):
        return self.ledger

    def _ledger_ip(self, endpoint):
        return endpoint.egress_ip

    def note_model_ip(self, model, endpoint, status, **kwargs):
        self.calls.append((model, endpoint.label, status, kwargs))


def _patch_probe(monkeypatch, outcome):
    async def fake_probe(*args, **kwargs):
        return outcome

    monkeypatch.setattr("free.egress_probes.probe_proxy_free_gate", fake_probe)


@pytest.mark.asyncio
async def test_only_unproven_endpoints_are_probed(monkeypatch):
    first = _FakeEndpoint("warp-a", "2a09:bac5:32d3:be::13:23a", 11080)
    second = _FakeEndpoint("warp-b", "2a09:bac5:32d3:1519::21a:b3", 11081)
    pool = _FakePool([first, second], unproven={first.egress_ip})
    monkeypatch.setattr(oc, "_free_ip_pool", pool)
    _patch_probe(
        monkeypatch,
        ProbeOutcome(status=200, latency_ms=12.5, body='{"choices":[{"message":{"content":"pong"}}]}'),
    )

    result = await oc._probe_unproven_managed_endpoints(limit=4)

    assert result["ok"] is True
    assert [row["label"] for row in result["probed"]] == ["warp-a"]
    assert result["probed"][0]["proof"] == 200
    assert pool.calls and pool.calls[0][:3] == (
        "deepseek-v4.1-flash-free",
        "warp-a",
        200,
    )


@pytest.mark.asyncio
async def test_real_429_is_recorded_as_quota(monkeypatch):
    endpoint = _FakeEndpoint("warp-a", "2a09:bac5:32d3:be::13:23a")
    pool = _FakePool([endpoint], unproven={endpoint.egress_ip})
    monkeypatch.setattr(oc, "_free_ip_pool", pool)
    _patch_probe(
        monkeypatch,
        ProbeOutcome(status=429, headers={"Retry-After": "120"}),
    )

    result = await oc._probe_unproven_managed_endpoints(limit=4)

    assert result["probed"][0]["proof"] == 429
    assert pool.calls and pool.calls[0][2] == 429
    assert pool.calls[0][3]["error_type"] == "FreeUsageLimitError"
    # [2026-12-15 contrat provider] La sonde ne fabrique plus de
    # Retry-After synthétique (avant : 1200 s fixe) ; l'en-tête du
    # provider n'est pas lu ici et le pool/ledger applique son échéance
    # (Retry-After explicite sinon reset journalier) au moment du note.
    assert pool.calls[0][3]["retry_after"] is None


@pytest.mark.asyncio
async def test_error_frame_is_not_a_proof(monkeypatch):
    endpoint = _FakeEndpoint("warp-a", "2a09:bac5:32d3:be::13:23a")
    pool = _FakePool([endpoint], unproven={endpoint.egress_ip})
    monkeypatch.setattr(oc, "_free_ip_pool", pool)
    _patch_probe(
        monkeypatch,
        ProbeOutcome(status=200, body="event: error Free model request failed"),
    )

    result = await oc._probe_unproven_managed_endpoints(limit=4)

    assert result["probed"][0]["proof"] == 0
    assert pool.calls == []


@pytest.mark.asyncio
async def test_unreachable_probe_is_not_a_proof(monkeypatch):
    endpoint = _FakeEndpoint("warp-a", "2a09:bac5:32d3:be::13:23a")
    pool = _FakePool([endpoint], unproven={endpoint.egress_ip})
    monkeypatch.setattr(oc, "_free_ip_pool", pool)
    _patch_probe(monkeypatch, ProbeOutcome(status=0, error="TimeoutError: tunnel down"))

    result = await oc._probe_unproven_managed_endpoints(limit=4)

    assert result["probed"][0]["proof"] == 0
    assert pool.calls == []
