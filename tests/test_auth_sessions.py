"""[T108] Compteur de sessions NordVPN : la ressource « compte » est bornée.

Le throttle ne comptait que les handshakes simultanés ; 6 stations + canari
pouvaient ouvrir 7 sessions sans que le code le sache. Au-delà du plafond, le
gate doit attendre au lieu d'ouvrir un 8ᵉ tunnel (AUTH_FAILED en cascade).
"""

from __future__ import annotations

import asyncio

import pytest

from vpn import auth


def test_session_open_close_stats():
    auth._auth_reset_for_tests()
    assert auth._auth_session_stats()["open"] == 0
    auth._auth_session_opened("opencode-vpn")
    auth._auth_session_opened("opencode-vpn")  # idempotent
    stats = auth._auth_session_stats()
    assert stats["open"] == 1
    assert stats["max"] == auth._AUTH_MAX_SESSIONS
    assert stats["stations"] == ["opencode-vpn"]
    auth._auth_session_closed("opencode-vpn")
    assert auth._auth_session_stats()["open"] == 0


@pytest.mark.asyncio
async def test_session_cap_blocks_an_extra_tunnel(monkeypatch):
    monkeypatch.setattr(auth, "under_test", lambda: False)
    monkeypatch.setattr(auth, "_AUTH_MIN_INTERVAL_GLOBAL_S", 0.0)
    monkeypatch.setattr(auth, "_AUTH_MIN_INTERVAL_SAME_STATION_S", 0.0)
    monkeypatch.setattr(auth, "_AUTH_MAX_SESSIONS", 1)
    auth._auth_reset_for_tests()
    auth._auth_session_opened("s1")

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(auth._auth_gate("s2"), timeout=0.05)

    auth._auth_session_closed("s1")
    await asyncio.wait_for(auth._auth_gate("s2"), timeout=1.0)
    auth._auth_connect_done()
    assert auth._auth_session_stats()["stations"] == ["s2"]
