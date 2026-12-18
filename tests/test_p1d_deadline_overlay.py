"""P1.D (US5/INV-6) — deadline globale de bascule + overlay obligatoire.

Verrouille les invariants du lot :
- un switch/rotate/rollback en échec ne dure pas plus que la borne
  globale configurée (``switch_timeout_s`` / ``rotate_timeout_s``),
  retries HTTP et attente du job inclus, pas ``wait + 135 s ×3`` ;
- une station 1..6 sans overlay control-plane échoue explicitement
  au moment de composer la commande (binder + manager), au lieu de
  démarrer silencieusement sur l'image upstream sans control plane.
"""

from __future__ import annotations

import httpx
import pytest
from test_gluetun_control_v2 import (  # noqa: E402  (harnais partagé, pattern du dépôt)
    Clock,
    job_json,
    make_client,
)

from free.control_plane.client import GluetunControlClient
from free.control_plane.errors import ControlPlaneTimeout, ControlPlaneUnavailable
from free.control_plane.models import ServerCandidate, TunnelTarget
from free.ip_registry.adapters.compose_binder import ComposeHostnameBinder
from free.ip_registry.domain import BindResult


def _slow_switch_handler(request: httpx.Request) -> httpx.Response:
    """Switch/rotate lent : 202 puis job non terminal au polling."""
    if request.url.path in ("/v1/vpn/switch", "/v1/vpn/rotate", "/v1/vpn/rollback"):
        return httpx.Response(202, json=job_json("applying", verification=None))
    assert request.url.path.startswith("/v1/vpn/jobs/")
    return httpx.Response(200, json=job_json("applying", verification=None))


def test_switch_wait_is_bounded_by_global_deadline():
    """INV-6 : switch(wait=True) en attente ≤ borne globale + poll."""
    clock = Clock()
    client, _ = make_client(
        _slow_switch_handler,
        sleep=clock.sleep,
        now=clock.now,
        poll_interval_s=1.0,
        switch_timeout_s=3.0,
    )
    job = client.switch(
        TunnelTarget("nl-1.nordvpn.com"),
        idempotency_key="switch-2-cycle-7",
        wait=True,
    )
    assert not job.terminal
    # Avant P1.D : _await_job ajoutait wait_timeout + 5 s (~8 s au total).
    assert clock.value <= 3.0 + 1.0, f"deadline globale dépassée: {clock.value}s"


def test_rotate_wait_is_bounded_by_global_deadline():
    """INV-6 : rotate(wait=True) suit la même borne globale."""
    clock = Clock()
    client, _ = make_client(
        _slow_switch_handler,
        sleep=clock.sleep,
        now=clock.now,
        poll_interval_s=1.0,
        rotate_timeout_s=2.0,
    )
    job = client.rotate(
        [ServerCandidate("nl-1.nordvpn.com")],
        idempotency_key="rotate-2-cycle-7",
        wait=True,
    )
    assert not job.terminal
    assert clock.value <= 2.0 + 1.0, f"deadline globale dépassée: {clock.value}s"


def test_http_timeout_shrinks_to_remaining_global_budget():
    """INV-6 : le timeout HTTP ne dépasse plus wait + 135 s rejoué ×3."""
    client, calls = make_client(
        _slow_switch_handler,
        switch_timeout_s=5.0,
        retry_max_attempts=3,
    )
    assert client._http_timeout(True, 5.0) <= 5.0
    # Comportement observable : le POST switch(wait) part avec un budget
    # ≤ borne globale, pas 140 s.
    clock = Clock()
    client2, _ = make_client(
        _slow_switch_handler,
        sleep=clock.sleep,
        now=clock.now,
        poll_interval_s=1.0,
        switch_timeout_s=5.0,
    )
    client2.switch(
        TunnelTarget("nl-1.nordvpn.com"),
        idempotency_key="switch-2-cycle-7",
        wait=True,
    )
    assert clock.value <= 5.0 + 1.0


def test_global_deadline_stops_http_retries():
    """INV-6 : les retries s'arrêtent quand la borne globale est atteinte."""
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow fork")

    clock = Clock()
    client, calls = make_client(
        handler,
        sleep=clock.sleep,
        now=clock.now,
        switch_timeout_s=2.0,
        retry_max_attempts=10,
        retry_backoff_s=0.5,
        retry_max_backoff_s=0.5,
    )
    with pytest.raises((ControlPlaneTimeout, ControlPlaneUnavailable)):
        client.switch(
            TunnelTarget("nl-1.nordvpn.com"),
            idempotency_key="switch-2-cycle-7",
            wait=True,
        )
    # Sans deadline globale : 10 tentatives × (5+135) s. Avec : borné.
    assert clock.value <= 2.0 + 1.0, f"retries non bornés: {clock.value}s / {len(calls)} appels"
    assert len(calls) < 10


def test_missing_overlay_is_an_explicit_error_for_binder(tmp_path):
    """INV-6 : binder.assign sans overlay ⇒ erreur explicite, pas de compose."""
    calls: list[tuple[list[str], str]] = []

    def runner(command, cwd):  # pragma: no cover - doit rester inutilisé
        calls.append((list(command), cwd))
        import subprocess

        return subprocess.CompletedProcess(command, 0, "", "")

    binder = ComposeHostnameBinder(tmp_path, settle_s=0, runner=runner)
    result = _run(binder.assign(2, "al110.nordvpn.com"))
    assert not result.ok
    assert "overlay" in (result.error or "").lower()
    assert calls == []


def test_missing_overlay_is_an_explicit_error_for_manager(tmp_path):
    """INV-6 : _station_compose_command sans overlay ⇒ erreur explicite."""
    from vpn.manager import VPNManager

    manager = VPNManager.__new__(VPNManager)
    with pytest.raises((RuntimeError, FileNotFoundError), match="(?i)overlay"):
        manager._station_compose_command(str(tmp_path / "docker-compose.yml"), [2])


def _run(coro):
    import asyncio

    return asyncio.run(coro)


__all__ = ["BindResult", "GluetunControlClient"]
