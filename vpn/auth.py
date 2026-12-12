"""vpn.auth — throttle AUTH NordVPN (extrait de vpn.manager).

[audit-2026-10-24 Phase4] Première découpe du god object (8559 lignes) :
la sérialisation des connexions OpenVPN (rate-limit NordVPN) vit ici,
testable isolément, sans dépendance docker/réseau.

Contrat :
- 2 connexions simultanées max (slot global) ;
- 12s min entre 2 AUTH de stations différentes, 30s même station ;
- cooldown global 120s après 3 AUTH_FAILED / 300s ;
- 7 sessions NordVPN ouvertes max (6 stations + canari) ;
- bypass total sous PYTEST_CURRENT_TEST (tests sans attente).

``vpn.manager`` ré-exporte les noms historiques (``_auth_gate``,
``_auth_record_failure``, ...) pour compatibilité (tests + shims).
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time

from core.testing import under_test

logger = logging.getLogger(__name__)

_AUTH_THROTTLE_LOCK = threading.Lock()
_AUTH_FAIL_TIMES: list[float] = []
_AUTH_GLOBAL_COOLDOWN_UNTIL = 0.0
_AUTH_LAST_CONNECT_AT = 0.0
_AUTH_IN_FLIGHT = 0
_AUTH_MIN_INTERVAL_GLOBAL_S = 12.0
_AUTH_MIN_INTERVAL_SAME_STATION_S = 30.0
_AUTH_LAST_BY_STATION: dict[str, float] = {}

# [P0 2026-11-20] T108 — sessions NordVPN ouvertes. Le throttle ne bornait
# que la simultanéité des handshakes, jamais le nombre de tunnels ouverts :
# 6 stations + le canari WireGuard = 7 sessions, et rien ne le savait. Le
# plafond du compte est une ressource rare (principe II) ; le dépasser
# produit exactement la rafale d'AUTH_FAILED que le reste du code combat.
_AUTH_SESSIONS_OPEN: set[str] = set()
_AUTH_MAX_SESSIONS = 7


def _auth_session_opened(station: str) -> None:
    """Enregistre une session ouverte (idempotent par station)."""
    name = str(station or "").strip()
    if name:
        _AUTH_SESSIONS_OPEN.add(name)


def _auth_session_closed(station: str) -> None:
    """Libère une session ; à appeler à l'arrêt du conteneur."""
    _AUTH_SESSIONS_OPEN.discard(str(station or "").strip())


def _auth_session_stats() -> dict[str, object]:
    """État exposable (dashboard/superviseur) de la ressource « session »."""
    with _AUTH_THROTTLE_LOCK:
        return {
            "open": len(_AUTH_SESSIONS_OPEN),
            "max": _AUTH_MAX_SESSIONS,
            "stations": sorted(_AUTH_SESSIONS_OPEN),
            "in_flight": _AUTH_IN_FLIGHT,
            "cooldown_remaining_s": max(
                0.0, _AUTH_GLOBAL_COOLDOWN_UNTIL - time.monotonic()
            ),
        }


def _auth_record_failure() -> None:
    global _AUTH_GLOBAL_COOLDOWN_UNTIL
    now = time.monotonic()
    armed = False
    with _AUTH_THROTTLE_LOCK:
        _AUTH_FAIL_TIMES.append(now)
        _AUTH_FAIL_TIMES[:] = [t for t in _AUTH_FAIL_TIMES if now - t <= 300.0]
        if len(_AUTH_FAIL_TIMES) >= 3:
            _AUTH_GLOBAL_COOLDOWN_UNTIL = now + 120.0
            _AUTH_FAIL_TIMES.clear()
            armed = True
    if armed:
        logger.warning("[vpn] AUTH_FAILED x3 — cooldown global 120s (plan 05/09 §1.1)")


def _auth_cooldown_remaining() -> float:
    now = time.monotonic()
    with _AUTH_THROTTLE_LOCK:
        return max(0.0, _AUTH_GLOBAL_COOLDOWN_UNTIL - now)





def _auth_connect_done() -> None:
    global _AUTH_IN_FLIGHT
    with _AUTH_THROTTLE_LOCK:
        _AUTH_IN_FLIGHT = max(0, _AUTH_IN_FLIGHT - 1)


async def _auth_gate(station: str | None = None) -> None:
    """Throttle AUTH NordVPN : 2 connexions simultanées max + cooldowns."""
    global _AUTH_LAST_CONNECT_AT, _AUTH_IN_FLIGHT
    if under_test():
        return
    while True:
        wait = _auth_cooldown_remaining()
        if wait > 0:
            await asyncio.sleep(min(wait, 5.0))
            continue
        sleep_for = 0.0
        with _AUTH_THROTTLE_LOCK:
            if _AUTH_IN_FLIGHT >= 2:
                sleep_for = 2.0
            else:
                now = time.monotonic()
                delta_global = now - _AUTH_LAST_CONNECT_AT
                if delta_global < _AUTH_MIN_INTERVAL_GLOBAL_S:
                    sleep_for = _AUTH_MIN_INTERVAL_GLOBAL_S - delta_global
                elif station is not None:
                    last_same = _AUTH_LAST_BY_STATION.get(str(station), 0.0)
                    if now - last_same < _AUTH_MIN_INTERVAL_SAME_STATION_S:
                        sleep_for = _AUTH_MIN_INTERVAL_SAME_STATION_S - (now - last_same)
                    else:
                        # [T108] Plafond de sessions : au-delà, attendre plutôt
                        # que d'ouvrir un 8ᵉ tunnel et risquer AUTH_FAILED.
                        if (
                            station is not None
                            and str(station) not in _AUTH_SESSIONS_OPEN
                            and len(_AUTH_SESSIONS_OPEN) >= _AUTH_MAX_SESSIONS
                        ):
                            sleep_for = 5.0
                        else:
                            _AUTH_LAST_CONNECT_AT = now
                            _AUTH_LAST_BY_STATION[str(station)] = now
                            _AUTH_IN_FLIGHT += 1
                            _auth_session_opened(str(station))
                            return
                else:
                    _AUTH_LAST_CONNECT_AT = now
                    _AUTH_IN_FLIGHT += 1
                    return
        await asyncio.sleep(sleep_for)


def _auth_reset_for_tests() -> None:
    """Remet le throttle à zéro (tests unitaires auth uniquement)."""
    global _AUTH_GLOBAL_COOLDOWN_UNTIL, _AUTH_LAST_CONNECT_AT, _AUTH_IN_FLIGHT
    with _AUTH_THROTTLE_LOCK:
        _AUTH_FAIL_TIMES.clear()
        _AUTH_GLOBAL_COOLDOWN_UNTIL = 0.0
        _AUTH_LAST_CONNECT_AT = 0.0
        _AUTH_IN_FLIGHT = 0
        _AUTH_LAST_BY_STATION.clear()
        _AUTH_SESSIONS_OPEN.clear()


__all__ = [
    "_AUTH_THROTTLE_LOCK",
    "_AUTH_MAX_SESSIONS",
    "_AUTH_SESSIONS_OPEN",
    "_auth_gate",
    "_auth_record_failure",
    "_auth_cooldown_remaining",
    "_auth_connect_done",
    "_auth_reset_for_tests",
    "_auth_session_opened",
    "_auth_session_closed",
    "_auth_session_stats",
]
