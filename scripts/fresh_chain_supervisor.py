#!/usr/bin/env python3
"""Supervise the fresh-IP chains for every station.

Each broken station gets its own chain (shared catalog, exclusive hostname
claims). Chains run in parallel; a global rebind budget keeps the NordVPN AUTH
rate safe. A chain stops on a real 200; the winner is persisted in the shared
IP registry and pinned for the next proxy boot.

Usage:
    python scripts/fresh_chain_supervisor.py
"""

from __future__ import annotations

import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

import requests
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from config.settings import yaml_get  # noqa: E402
from free.chain_state import (  # noqa: E402
    load_state as _load_chain_state,
)
from free.chain_state import (  # noqa: E402
    save_state as _save_chain_state,
)
from free.ip_registry.adapters.egress import host_public_ip  # noqa: E402
from free.ip_registry.config import load_registry_config  # noqa: E402
from free.ip_registry.domain import tunnel_must_be_kept  # noqa: E402
from free.qualification.supervisor_bridge import qualification_tick  # noqa: E402
from free.repair_queue import RepairQueue  # noqa: E402
from scripts.warm_pool_gate import (  # noqa: E402,F401
    WARM_POOL_MIN_DEFAULT,
    _consume_warm_pool_before_qualification,
    _qualification_due,
    _warm_pool_min,
    _warm_pool_pick,
)

INTERVAL_S = 20.0
# Give the proxy listener time to bind during container startup, not on every poll.
SOCKS_STARTUP_GRACE_S = 120.0
NETWORK_REPAIR_COOLDOWN_S = 900.0
# Keep sampling the catalog even when fresh IPs already 429 or when every
# configured probe bucket is exhausted on the current IP: the upstream quota
# is per egress IP, so another NordVPN host is a fresh bucket and only a real
# 200 proves whether it works. Waiting for a reset parks all six stations on
# burned IPs while hundreds of untested hosts sit idle. The scan stays
# in-place (control-plane switch, no Docker recreate) and paced by the chain
# failure cooldown plus _CHAIN_REPAIR_GRACE_S, so it cannot storm AUTH.
QUOTA_SCAN_INTERVAL_S = 60.0
# Proof of life for the proxy watchdog: one heartbeat line per interval, in
# every allocator state (including idle), so a wedged loop is detectable.
HEARTBEAT_INTERVAL_S = 60.0


def _quota_scan_eligible(
    sid: int,
    *,
    quota_wait: set[int] | None,
    scanning: set[int],
    settling: set[int],
    auth_stopped: set[int],
    running: dict[int, bool],
    quota_scan_at: dict[int, float],
    now: float,
) -> bool:
    """True when a quota-blocked station may sample the next catalog host.

    The upstream refusal is scoped to the station current egress IP (or
    fresh IPs already refused); another NordVPN host is a fresh bucket, so a
    429 or reset must never park the station while untested hosts remain. The
    only holds are a live chain, a settling tunnel, an AUTH stop, an
    in-flight proactive refresh, or the scan cadence itself.
    """

    return bool(
        quota_wait is not None
        and sid in quota_wait
        and sid not in scanning
        and sid not in settling
        and sid not in auth_stopped
        and not running.get(sid)
        and float(now) - float(quota_scan_at.get(sid, 0.0) or 0.0)
        >= QUOTA_SCAN_INTERVAL_S
    )


PROXY_API = "http://127.0.0.1:4000"
_HEALTH_PROBE_INFLIGHT = False
HEALTH_GRACE_S = 600.0
# Hard sizing constraint: exactly six stations, never a seventh. The warm pool
# is a reserve of egress IPs for these six stations, not extra stations.
MAX_STATIONS = 6
# A freshly proven winner/pin must survive the manager's adoption window. The
# live incident cleared a winner 0 s after it was written because the tunnel
# still showed the previous host; the station then re-bound to a dead server.
WINNER_PROTECT_S = 180.0
# The AUTH rate limit is account-wide. One chain may try AUTH every 10 min,
# and two rejections inside a minute pause every station for 30 min.
GLOBAL_AUTH_INTERVAL_S = 5.0
GLOBAL_AUTH_PAUSE_S = 0.0
AUTH_REJECTION_WINDOW_S = 60.0
AUTH_REJECTION_THRESHOLD = 2
# A registry assignment clears the IP's 429 reset_at, so it may only be
# written from a winner that a real 200 proved recently. A cached
# ``station_usable`` flag is not a proof.
PROOF_MAX_AGE_S = 600.0
# When the allocator is the only repair owner (station_repair disabled), it
# must not wait the watchdog's 10-minute grace. Rotation is per-station and
# must start within one poll (~5 s) of the second negative probe / blocking
# 429: a longer grace only extends the outage.
ALLOCATOR_ONLY_GRACE_S = 5.0
LOG = ROOT / "logs" / "fresh_chain_supervisor.log"
EVENTS_LOG = ROOT / "logs" / "allocator_events.jsonl"
LOCK = ROOT / "logs" / "fresh_chain_supervisor.lock"
ALLOCATOR_STATE = ROOT / "logs" / "allocator_state.json"
_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

# A chain process loads these files at startup. When one changes, a running
# chain executes stale code; the supervisor stops it and starts a fresh one.
CHAIN_CODE_PATHS = (
    ROOT / "scripts" / "fresh_chain.py",
    ROOT / "free" / "catalog_claims.py",
    ROOT / "free" / "ip_registry" / "adapters" / "hybrid_binder.py",
    ROOT / "free" / "ip_registry" / "adapters" / "compose_binder.py",
    ROOT / "free" / "ip_registry" / "adapters" / "gluetun_control_v2.py",
    ROOT / "free" / "control_plane" / "client.py",
    ROOT / "free" / "control_plane" / "models.py",
)


def _recent_429(window_s: float) -> int:
    path = ROOT / "logs" / "registry.db"
    if not path.exists():
        return 0
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
        try:
            return int(
                conn.execute(
                    "SELECT COUNT(*) AS n FROM claims "
                    "WHERE status='429' AND updated_at >= ?",
                    (time.time() - max(1.0, float(window_s)),),
                ).fetchone()["n"]
            )
        finally:
            conn.close()
    except Exception:
        return 0


def _total_429() -> int:
    path = ROOT / "logs" / "registry.db"
    if not path.exists():
        return 0
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
        try:
            return int(
                conn.execute(
                    "SELECT COUNT(*) AS n FROM claims WHERE status='429'"
                ).fetchone()["n"]
            )
        finally:
            conn.close()
    except Exception:
        return 0


def _write_allocator_state(state: dict) -> None:
    try:
        from free.chain_state import save_json_state

        save_json_state(ALLOCATOR_STATE, state)
    except Exception:
        pass


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {msg}"
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except Exception:
        pass


def _maybe_log_heartbeat(
    last_heartbeat: float, mode: str, now: float | None = None
) -> float:
    """Log a heartbeat at most every HEARTBEAT_INTERVAL_S.

    Called before the mode/NordVPN branches so the proof of life keeps coming
    even when the allocator is idle and has nothing to repair: the proxy
    watchdog treats a silent log as a wedged supervisor and replaces it.
    """
    at = time.time() if now is None else float(now)
    if at - last_heartbeat >= HEARTBEAT_INTERVAL_S:
        log(f"heartbeat: mode={mode}")
        return at
    return last_heartbeat


def event(kind: str, **fields: object) -> None:
    """Append a structured allocator event (JSONL, station-correlated)."""

    payload = {
        "ts": time.time(),
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "event": str(kind),
    }
    payload.update(fields)
    try:
        with open(EVENTS_LOG, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, separators=(",", ":")) + "\n")
    except Exception:
        pass


def _pid_alive(pid: int, cmdline_contains: str = "") -> bool:
    if pid <= 0:
        return False
    try:
        import psutil

        proc = psutil.Process(pid)
        if cmdline_contains:
            cmdline = " ".join(proc.cmdline()).replace("\\", "/")
            return cmdline_contains.replace("\\", "/") in cmdline
        return proc.is_running()
    except Exception:
        pass
    try:
        if os.name == "nt":
            out = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}"],
                capture_output=True,
                text=True,
                timeout=10,
                creationflags=_NO_WINDOW,
            ).stdout
            return str(pid) in out
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def _acquire_supervisor_lock() -> bool:
    """One supervisor per machine — lancer-gui.bat and lancer-proxy.bat both
    spawn one, and two supervisors race the same stations/config.yaml."""
    if LOCK.exists():
        try:
            data = json.loads(LOCK.read_text(encoding="utf-8"))
            pid = int(data.get("pid") or 0)
            if pid and _pid_alive(pid, "fresh_chain_supervisor"):
                return False
        except Exception:
            pass
    try:
        LOCK.write_text(json.dumps({"pid": os.getpid(), "ts": time.time()}), encoding="utf-8")
        return True
    except Exception:
        return False


def _release_supervisor_lock() -> None:
    try:
        data = json.loads(LOCK.read_text(encoding="utf-8"))
        if int(data.get("pid") or 0) == os.getpid():
            LOCK.unlink()
    except Exception:
        pass


TRANSPORTS = ("auto", "wireguard", "openvpn-udp", "openvpn-tcp")
# [P0 2026-11-11] Une chaîne qui échoue depuis trop longtemps monopolise un
# slot de réparation : les autres stations down attendent indéfiniment. Au-delà
# de 20 min, le superviseur rend le slot et repart sur une tranche fraîche du
# catalogue. Une chaîne qui gagne est arrêtée bien avant par _station_recovered.
MAX_CHAIN_AGE_S = 1200.0
# [2026-11-03 auto protocol change] A station that fails N consecutive
# OpenVPN chains is stuck on the AUTH path, not on a bad hostname. Retrying
# the same protocol burns candidates and leaves the station down; switch it
# to WireGuard until it wins again.
_TRANSPORT_FAILURES: dict[int, int] = {}
_TRANSPORT_OVERRIDE: dict[int, str] = {}
# One log line per (station, egress) instead of every 20 s poll.
_KEEP_USABLE_LOGGED: set[tuple[int, str]] = set()


def _lock_state(station: int, transport: str = "wireguard") -> tuple[Path, int]:
    suffix = "" if transport == "wireguard" else f"_{transport}"
    path = ROOT / "logs" / f"fresh_chain_{station}{suffix}.lock"
    if not path.exists():
        return path, 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return path, int(data.get("pid") or 0)
    except Exception:
        return path, 0


def _chain_code_stale(lock_path: Path) -> bool:
    """True when the chain started before the current chain code was written."""

    try:
        started = lock_path.stat().st_mtime
    except OSError:
        return False
    latest = 0.0
    for path in CHAIN_CODE_PATHS:
        try:
            latest = max(latest, path.stat().st_mtime)
        except OSError:
            continue
    return latest > started + 1.0


def _live_lock(station: int) -> tuple[str, Path, int]:
    """Return the first live chain lock for a station (any transport)."""

    for transport in TRANSPORTS:
        path, pid = _lock_state(station, transport)
        if path.exists() and pid and _pid_alive(pid, "fresh_chain.py"):
            return transport, path, pid
    return "wireguard", _lock_state(station)[0], 0


def _winner(station: int, transport: str = "wireguard") -> dict | None:
    suffix = "" if transport == "wireguard" else f"_{transport}"
    path = ROOT / "logs" / f"fresh_chain_state_{station}{suffix}.json"
    state = _load_chain_state(path)
    winner = state.get("winner")
    return winner if isinstance(winner, dict) and winner.get("ip") else None


def _winner_any(station: int) -> dict | None:
    for transport in TRANSPORTS:
        winner = _winner(station, transport)
        if winner is not None:
            return winner
    return None


def _winner_age_s(winner: dict | None, *, now: float | None = None) -> float | None:
    """Age of a proven winner, or ``None`` when it carries no timestamp."""

    if not isinstance(winner, dict):
        return None
    try:
        winner_ts = float(winner.get("winner_at") or 0.0)
    except (TypeError, ValueError):
        return None
    if winner_ts <= 0.0:
        return None
    current = time.time() if now is None else float(now)
    return max(0.0, current - winner_ts)


def _fresh_winner(
    station: int,
    *,
    protect_s: float = WINNER_PROTECT_S,
    now: float | None = None,
) -> dict | None:
    """Winner that is still inside the adoption window, else ``None``.

    The supervisor persists a winner as soon as a real 200 proves it. The
    manager may still report the previous host for a few seconds; clearing the
    pin immediately destroyed the only proven egress (observed: station 1
    cleared al46 at 11:43:28, still broken 128 s later). Keeping the fresh
    winner for ``protect_s`` lets the control-API bind be adopted.
    """

    winner = _winner_any(station)
    age = _winner_age_s(winner, now=now)
    if age is None or age > max(0.0, float(protect_s)):
        return None
    return winner


def _clear_winner(station: int, transport: str = "wireguard") -> None:
    """Drop a winner that the live tunnel contradicts.

    [2026-11-03] A persisted winner from an earlier run kept overwriting the
    `.env` pin of a station that had since landed on another egress (s5 was
    live on nl1055 and got re-pinned to the old al45). The live tunnel wins.
    """
    suffix = "" if transport == "wireguard" else f"_{transport}"
    path = ROOT / "logs" / f"fresh_chain_state_{station}{suffix}.json"
    state = _load_chain_state(path)
    if not state.get("winner"):
        return
    state["winner"] = None
    _save_chain_state(path, state)
    log(f"station {station} stale winner cleared (live egress differs)")


def _reconcile_registry(stations: dict[int, dict]) -> None:
    """Align the target registry leases with the live station egress.

    ``registry.db`` is the shared source of truth; a chain can be stopped by
    the supervisor just after the station became healthy. This reconciliation
    releases stale assignments and records a real winner (host + egress) when
    the chain state proves it.
    """

    try:
        from free.ip_registry.registry_db import (
            assign_observed,
            assigned_for_station,
            release_station,
        )
        from free.ip_registry.registry_db import (
            reconcile as reconcile_leases,
        )
    except Exception as exc:  # noqa: BLE001
        log(f"registry reconcile unavailable: {type(exc).__name__}: {exc}")
        return
    try:
        lease_cleanup = reconcile_leases()
        if any(lease_cleanup.values()):
            log(
                "registry leases: "
                f"expired={lease_cleanup.get('released_leases', 0)} "
                f"revived_ips={lease_cleanup.get('revived_ips', 0)} "
                f"orphan_ips={lease_cleanup.get('released_ips', 0)}"
            )
    except Exception as exc:  # noqa: BLE001
        log(f"lease reconcile failed (continuing): {type(exc).__name__}: {exc}")
    now = time.time()
    for sid, station in stations.items():
        ip = str(station.get("current_ip") or "").strip()
        vpn = station.get("vpn") if isinstance(station.get("vpn"), dict) else {}
        host = str(
            vpn.get("current_host")
            or station.get("current_host")
            or ""
        ).strip()
        assigned = assigned_for_station(sid)
        assigned_ip = str((assigned or {}).get("ip") or "")
        if assigned is not None and (
            (ip and assigned_ip != ip)
            or not bool(station.get("station_usable"))
        ):
            reason = "live_mismatch" if ip and assigned_ip != ip else "live_unusable"
            release_station(sid, reason, now=now)
            log(
                f"registry: station {sid} released {assigned_ip} "
                f"({reason}; live {ip or '-'})"
            )
            assigned = None
        winner = _winner_any(sid)
        winner_age = _winner_age_s(winner)
        winner_host = str(winner.get("host") or "").strip() if winner else ""
        host = host or winner_host
        winner_ip = str(winner.get("ip") or "") if winner else ""
        # Proof-gated assignment: never clear a 429 reset_at from a stale
        # winner or a cached health flag. The chain writes ``winner_at`` only
        # after a real 200 with content (see fresh_chain WINNER log).
        proof_fresh = (
            winner is not None
            and winner_age is not None
            and winner_age <= PROOF_MAX_AGE_S
            and winner_ip == ip
        )
        functional = bool(station.get("station_usable"))
        if (
            ip
            and host
            and functional
            and proof_fresh
            and (assigned is None or assigned_ip != ip)
        ):
            record = assign_observed(
                egress_ip=ip,
                hostname=host,
                country=str((winner or {}).get("country") or ""),
                station=sid,
                tested_at=now,
            )
            if record is not None:
                log(f"registry: station {sid} keeps live {ip} ({host})")


_CHAIN_REPAIR_GRACE_S = 75.0
_LAST_CHAIN_AT: dict[int, float] = {}


def _start_chain(
    station: int,
    rebind_limit: int = 4,
    max_candidates: int = 20,
    models: str = "",
    transport: str = "wireguard",
    in_place_only: bool = False,
) -> None:
    _kill_station_chains(station)
    log_path = ROOT / "logs" / f"fresh_chain_{station}.log"
    handle = open(log_path, "ab")
    command = [
        sys.executable,
        "-X",
        "utf8",
        str(ROOT / "scripts" / "fresh_chain.py"),
        "--station",
        str(station),
        "--claims",
        "--start",
        "0",
        "--delay",
        "2",
        "--rebind-limit",
        str(max(1, int(rebind_limit))),
        "--max",
        str(max(1, int(max_candidates))),
        "--refresh",
    ]
    if transport and transport != "wireguard":
        command.extend(["--transport", transport])
    if models:
        command.extend(["--models", models])
    if in_place_only:
        command.append("--in-place-only")
        # [2026-12-11] Le mode legacy contournait le job de switch du fork
        # (`POST /v1/vpn/switch`) : simple PUT de réglages, sans redémarrage
        # vérifié du tunnel. Résultat mesuré : le tunnel ne revenait pas, le
        # DNS pointait encore vers eth0 (bloqué par le pare-feu) et chaque
        # candidat était rejeté en boucle. On garde l'interdiction de recréer
        # le conteneur, mais la bascule passe par le control plane du fork.
    proc = subprocess.Popen(
        command,
        cwd=str(ROOT),
        stdout=handle,
        stderr=handle,
        creationflags=_NO_WINDOW,
    )
    log(
        f"station {station} chain started pid={proc.pid} "
        f"(slice {max_candidates}, transport {transport})"
    )
    _LAST_CHAIN_AT[station] = time.time()
    event(
        "chain_started",
        station=station,
        pid=proc.pid,
        transport=transport,
        slice=max_candidates,
    )


def _status() -> dict:
    try:
        return requests.get("http://127.0.0.1:4000/api/vpn-status", timeout=20).json()
    except Exception:
        return {}


def _free_health() -> dict:
    try:
        return requests.get("http://127.0.0.1:4000/api/free-health", timeout=20).json()
    except Exception:
        return {}


def _payload_age_s(payload: dict, fields: tuple[str, ...]) -> float | None:
    """Age of a control-plane snapshot, in seconds (None when unknown)."""

    if not isinstance(payload, dict):
        return None
    for field in fields:
        value = payload.get(field)
        if value is None or value == "":
            continue
        try:
            return max(0.0, float(value))
        except (TypeError, ValueError):
            pass
        try:
            stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=UTC)
            return max(0.0, (datetime.now(UTC) - stamp.astimezone(UTC)).total_seconds())
        except (TypeError, ValueError):
            continue
    return None


def _control_state_stale(
    status: dict, health: dict, *, max_age_s: float
) -> tuple[bool, str]:
    """Fail-safe: never act on an empty or stale control-plane snapshot."""

    if not isinstance(status, dict) or not status.get("stations"):
        return True, "vpn-status unavailable"
    if not isinstance(health, dict) or not health:
        return True, "free-health unavailable"
    age = _payload_age_s(status, ("refreshed_at", "status_age_s"))
    if age is not None and age > max_age_s:
        return True, f"vpn-status stale {age:.0f}s"
    h_age = _payload_age_s(health, ("generated_at", "status_age_s"))
    if h_age is not None and h_age > max_age_s:
        return True, f"free-health stale {h_age:.0f}s"
    return False, ""


def _need_rank(station: dict) -> int:
    """Repair priority: model-exhausted tunnel-up first, then connected, then down."""

    if station.get("station_usable") and not station.get("model_usable"):
        return 0
    if str(station.get("vpn_status") or "") == "connected":
        return 1
    return 2


def _live_ip_rotation() -> dict:
    """Lit ``config.yaml`` sans dépendre du cache ``_yaml_data`` du process.

    Le superviseur est un process séparé : il démarre avec une photo de la
    config et ne voit pas les changements ``station_count`` faits par le GUI
    (1→6). Sans cette lecture live, il ne répare que l'ancien périmètre.
    """
    try:
        with open(ROOT / "config.yaml", encoding="utf-8") as handle:
            data = yaml.safe_load(handle) or {}
        section = data.get("ip_rotation")
        return section if isinstance(section, dict) else {}
    except Exception:
        return {}


def _nordvpn_maintained() -> bool:
    """True si la flotte NordVPN doit être maintenue, même non sélectionnée.

    La sélection trafic (``egress_providers``) décide qui sert les requêtes ;
    elle ne doit pas décider qui est réparé. Tant qu'il existe au moins une
    station NordVPN non désactivée, le superviseur la maintient.
    """
    live = _live_ip_rotation()
    try:
        station_count = int(live.get("station_count") or 0)
    except (TypeError, ValueError):
        station_count = 0
    disabled = live.get("disabled_stations") or []
    if isinstance(disabled, (list, tuple, set)):
        disabled_count = len({int(item) for item in disabled if str(item).isdigit()})
    else:
        disabled_count = 0
    return station_count > 0 and disabled_count < station_count


def _probe_health_async(stations: list[int]) -> None:
    """Probe l'egress NordVPN en arrière-plan pour rafraîchir station_health.

    Sans cela, une station dont le tunnel est redevenu sain restait marquée
    `auth`/`repairing` jusqu'à une action manuelle.
    """
    global _HEALTH_PROBE_INFLIGHT
    if _HEALTH_PROBE_INFLIGHT:
        return
    _HEALTH_PROBE_INFLIGHT = True

    def _run() -> None:
        global _HEALTH_PROBE_INFLIGHT
        try:
            for sid in stations:
                try:
                    requests.post(
                        f"{PROXY_API}/api/vpn/station/{int(sid)}/probe",
                        timeout=60,
                    )
                except Exception:
                    continue
        finally:
            _HEALTH_PROBE_INFLIGHT = False

    threading.Thread(target=_run, name="health-probe", daemon=True).start()


def _nordvpn_selected() -> bool:
    """True si NordVPN fait partie des egress providers sélectionnés.

    En mode WARP-only, le superviseur NordVPN n'a rien à réparer : continuer
    à scanner fait tourner six chaînes pour des stations absentes du statut.
    """
    live = _live_ip_rotation()
    providers = live.get("egress_providers")
    if isinstance(providers, (list, tuple)):
        names = [str(item or "").strip().lower() for item in providers]
        if any(names):
            return "nordvpn" in names
    return str(live.get("proxy_mode") or "").strip().lower() in ("vpn", "auto_egress")


def _manager_repair_enabled() -> bool:
    """True when the proxy watchdog parks/repairs stations by itself.

    With ``ip_rotation.station_repair.enabled: false`` the allocator is the
    sole repair owner and must act after a short grace, not the watchdog's
    10-minute one.
    """

    live = _live_ip_rotation()
    if str(live.get("repair_owner") or "").strip().lower() == "supervisor":
        return False
    repair = live.get("station_repair")
    if isinstance(repair, dict) and "enabled" in repair:
        return bool(repair.get("enabled"))
    try:
        return bool(yaml_get("ip_rotation", "station_repair.enabled", True))
    except Exception:
        return True


def _preferred_transport(
    station: dict, configured: str, fallback: str = "wireguard"
) -> str:
    """Choisit la boucle de transports d'une station à réparer.

    [2026-11-30] Une station doit pouvoir utiliser **WireGuard ET OpenVPN**.
    Dès qu'un transport est en échec avéré (AUTH_FAILED, tunnel mort,
    `control-no-egress`), on repart en ``auto`` : la chaîne essaie l'ordre
    configuré (WireGuard → OpenVPN UDP → OpenVPN TCP) au lieu de rester
    bloquée sur le transport fautif. Le forçage d'un transport unique reste
    possible via ``_TRANSPORT_OVERRIDE``.
    """

    configured = str(configured or "wireguard").strip() or "wireguard"
    fallback = str(fallback or "").strip()
    if configured == "auto":
        return "auto"
    vpn = station.get("vpn") if isinstance(station.get("vpn"), dict) else {}
    effective = str(
        vpn.get("stack_effective") or vpn.get("assigned_stack") or ""
    ).strip().lower()
    health = station.get("health") if isinstance(station.get("health"), dict) else {}
    text = f"{health.get('cause') or ''} {health.get('last_error') or ''}".lower()
    egress_state = str(
        station.get("egress_state") or vpn.get("egress_state") or ""
    ).strip().lower()
    # OpenVPN auth/credential failure: walk all transports, WireGuard first.
    if configured.startswith("openvpn") and ("auth" in text or "credential" in text):
        return "auto"
    # WireGuard tunnel/egress failure: OpenVPN must get a chance too.
    if configured == "wireguard" and (
        "tunnel" in text
        or "egress" in text
        or "no-egress" in text
        or egress_state in ("tunnel_down", "tunnel_up_socks_down")
    ):
        return "auto"
    if effective == "wireguard" and fallback:
        # Le manager a déjà basculé la station en WireGuard : ne pas la
        # reconstruire en OpenVPN, cela déferait la récupération en cours.
        return fallback
    return configured


def _repair_request_is_stale(request: dict, station: dict) -> bool:
    """[P0 2026-11-10] La demande vise-t-elle une IP qui n'est plus live ?

    Une réparation est liée à l'IP qui a reçu le 429. Après rotation, la
    demande de l'ancienne IP ne doit plus forcer une nouvelle chaîne : sinon
    le superviseur re-rotate indéfiniment une station déjà réparée.
    """
    req_ip = str((request or {}).get("ip") or "").strip()
    live_ip = str((station or {}).get("current_ip") or "").strip()
    return bool(req_ip and live_ip and req_ip != live_ip)


def _repair_request_satisfied(request: dict, station: dict) -> bool:
    """[P0 2026-11-10] La station sert-elle déjà le modèle de la demande ?

    La file portait une demande avec ``ip`` vide (rotation en cours) qui
    forçait une nouvelle chaîne à chaque cycle, même après récupération :
    la station était stoppée/relancée en boucle. On consulte le verdict
    **par modèle** pour ne pas masquer un 429 d'un autre modèle.
    """
    if not station:
        return False
    model = str((request or {}).get("model") or "").strip()
    by_model = station.get("model_usable_by_model")
    if model and isinstance(by_model, dict):
        entry = by_model.get(model)
        if isinstance(entry, dict):
            return bool(entry.get("usable"))
    return bool(station.get("station_usable") and station.get("model_usable"))


AUTH_PAUSE_PATH = ROOT / "logs" / "auth_global_pause.json"
AUTH_STOPPED_PATH = ROOT / "logs" / "auth_stopped.json"


def _load_auth_stopped() -> set[int]:
    try:
        raw = json.loads(AUTH_STOPPED_PATH.read_text(encoding="utf-8"))
        return {int(value) for value in raw}
    except Exception:
        return set()


def _save_auth_stopped(stopped: set[int]) -> None:
    try:
        AUTH_STOPPED_PATH.write_text(
            json.dumps(sorted(stopped)), encoding="utf-8"
        )
    except OSError:
        pass


def _load_auth_pause() -> float:
    try:
        payload = json.loads(AUTH_PAUSE_PATH.read_text(encoding="utf-8"))
        return float(payload.get("until") or 0.0)
    except Exception:
        return 0.0


def _save_auth_pause(until: float) -> None:
    try:
        AUTH_PAUSE_PATH.write_text(
            json.dumps({"until": float(until)}), encoding="utf-8"
        )
    except OSError:
        pass


def _auth_gate(
    now: float,
    global_until: float,
    last_attempt: float,
    *,
    auth_recent: bool,
) -> str:
    """Reason no chain may start, or an empty string when one may."""

    if now < global_until:
        return "global-pause"
    if (
        auth_recent
        and last_attempt > 0.0
        and now - last_attempt < GLOBAL_AUTH_INTERVAL_S
    ):
        return "interval"
    return ""


def _auth_pause_remaining(stations: dict[int, dict]) -> float:
    """[P0 2026-11-10] Pause globale AUTH du manager (secondes restantes).

    Des binds simultanés au-delà de la limite de sessions NordVPN déclenchent
    des AUTH_FAILED en cascade. Quand le manager a armé sa pause globale, le
    superviseur doit attendre au lieu d'ajouter des chaînes qui échoueront.
    """
    remaining = 0.0
    for station in (stations or {}).values():
        vpn = station.get("vpn") if isinstance(station.get("vpn"), dict) else {}
        try:
            remaining = max(
                remaining,
                float(vpn.get("auth_global_pause_remaining_s") or 0.0),
            )
        except (TypeError, ValueError):
            continue
    return remaining


def _auth_recent(stations: dict[int, dict]) -> bool:
    """[P0 2026-11-11] Une station a-t-elle un AUTH_FAILED dans sa fenêtre 30 min ?"""
    for station in (stations or {}).values():
        vpn = station.get("vpn") if isinstance(station.get("vpn"), dict) else {}
        try:
            if int(vpn.get("auth_fail_30min") or 0) > 0:
                return True
        except (TypeError, ValueError):
            continue
    return False


CREDENTIAL_REFRESH_COOLDOWN_S = 6 * 3600.0


def _refresh_credentials_if_due(now: float | None = None) -> bool:
    """Refresh the NordVPN service credentials after repeated AUTH failures.

    A revoked/rotated service password produces AUTH_FAILED on every new
    OpenVPN session, and a stale NordLynx key produces silent WireGuard
    handshakes. The existing refresh script uses the account token already in
    ``credentials.env``; the cooldown prevents hammering the provider API.
    """

    marker = ROOT / "logs" / "nord_credentials_refresh.json"
    timestamp = float(now if now is not None else time.time())
    try:
        previous = float(json.loads(marker.read_text(encoding="utf-8")).get("at", 0))
    except (OSError, ValueError, TypeError):
        previous = 0.0
    if timestamp - previous < CREDENTIAL_REFRESH_COOLDOWN_S:
        return False

    script = ROOT / "scripts" / "refresh_nord_credentials.py"
    if not script.exists():
        return False

    log("auth failures detected: refreshing NordVPN service credentials")
    ok = False
    try:
        proc = subprocess.run(
            [sys.executable, str(script), "--apply"],
            capture_output=True,
            text=True,
            timeout=90.0,
            creationflags=_NO_WINDOW,
        )
        ok = int(getattr(proc, "returncode", 1)) == 0
    except Exception as exc:  # noqa: BLE001 - a refresh failure must not stop repairs
        log(f"credential refresh failed: {type(exc).__name__}: {exc}")

    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        # A failed refresh is retried after 15 min, not after the full cooldown.
        marker_at = (
            timestamp
            if ok
            else timestamp - CREDENTIAL_REFRESH_COOLDOWN_S + 900.0
        )
        marker.write_text(
            json.dumps({"at": marker_at, "ok": ok}),
            encoding="utf-8",
        )
    except OSError:
        pass
    log(f"credential refresh {'ok' if ok else 'failed'}")
    return ok


def _effective_max_parallel(
    stations: dict[int, dict], base: int, *, auth_pause: float = 0.0
) -> int:
    """[P0 2026-11-11] Une seule chaîne pendant une pause AUTH.

    La pause globale du manager autorise UNE probe : le superviseur doit
    faire pareil. Hors pause, le parallélisme normal revient ; les démarrages
    sont espacés de 60 s quand un AUTH_FAILED récent existe (cf. boucle).
    """
    if float(auth_pause or 0.0) > 0:
        return 1
    return max(1, int(base))


def _active_serving_count(
    stations: dict[int, dict], running: dict[int, bool], scope: list[int]
) -> int:
    """Chaînes actives qui prennent une station actuellement usable.

    Une chaîne sur une station déjà down ne consomme aucune réserve : elle ne
    peut pas faire baisser le nombre d'usables. Seules les chaînes qui
    immobilisent une station qui sert encore comptent.
    """
    return sum(
        1
        for sid in scope
        if running.get(sid) and stations.get(sid, {}).get("model_usable")
    )


def _refresh_allowed(ip: str, live_reserved: set[str]) -> bool:
    """[022 T007/T015/T022] Une IP servable n'est jamais rebindée.

    Le verrou réel contre la rotation pendant qu'un client est servi — plus
    utile qu'un claim par requête, qui sérialiserait les clients sur une seule
    IP. Inconditionnel : même avec une réserve au-delà de la cible, une IP
    servable reste servable jusqu'à son épuisement.
    """

    target = str(ip or "").strip()
    if not target:
        return True
    return target not in live_reserved


def _repair_holds(usable_now: int, active_serving: int, *, refresh: bool) -> bool:
    """[P0 2026-11-11] Faut-il retenir une réparation ?

    Un refresh proactif ne doit jamais consommer la réserve de stations qui
    servent encore : sans ce garde, quatre refreshs simultanés ont laissé la
    flotte à 0/6. Une réparation d'une station déjà down ne réduit pas le
    nombre d'usables : elle est toujours autorisée (les limites de parallélisme
    et de rebind restent applicables).
    """
    if int(usable_now) <= 0:
        return False  # rien à protéger : réparer toutes les stations
    if not refresh:
        return False  # station déjà down : aucune réserve à consommer
    return int(usable_now) - int(active_serving) <= 3


def _station_has_model_proof(station: dict) -> bool:
    """True when at least one free model has a fresh real 200 proof."""

    by_model = station.get("model_usable_by_model")
    if isinstance(by_model, dict):
        for entry in by_model.values():
            if isinstance(entry, dict) and entry.get("usable"):
                return True
    return bool(station.get("model_usable"))


def _station_container(station: dict) -> str:
    vpn = station.get("vpn") if isinstance(station.get("vpn"), dict) else {}
    container = str(vpn.get("container") or "").strip()
    if not container:
        try:
            station_id = int(station.get("station") or 0)
        except (TypeError, ValueError):
            station_id = 0
        if station_id:
            container = (
                "opencode-vpn"
                if station_id == 1
                else f"opencode-vpn-{station_id}"
            )
    return container


def _docker_action(action: str, container: str) -> bool:
    if not container:
        return False
    # [6/6] Marqueur d'op propre : le manager (process séparé) reconnaît
    # nos restarts comme les siens au lieu de crier « HORS proxy ».
    try:
        _name = str(container)
        _sid = _name.rsplit("-", 1)[-1]
        _station_n = int(_sid) if _sid.isdigit() else 1
        _marker = ROOT / "logs" / f"own_docker_ops_{_station_n}.marker"
        _marker.parent.mkdir(parents=True, exist_ok=True)
        _marker.write_text("", encoding="utf-8")
    except Exception:
        pass
    try:
        proc = subprocess.run(
            ["docker", action, container],
            capture_output=True,
            text=True,
            timeout=45,
            creationflags=_NO_WINDOW,
        )
    except Exception:
        return False
    return proc.returncode == 0


def _remove_extra_stations() -> None:
    """Enforce exactly six stations, never a seventh container."""

    try:
        proc = subprocess.run(
            [
                "docker",
                "ps",
                "-a",
                "--filter",
                "name=opencode-vpn-",
                "--format",
                "{{.Names}}",
            ],
            capture_output=True,
            text=True,
            timeout=20,
            creationflags=_NO_WINDOW,
        )
    except Exception:
        return
    for raw in str(proc.stdout or "").splitlines():
        name = raw.strip()
        match = re.fullmatch(r"opencode-vpn-(\d+)", name)
        if not match:
            continue
        if int(match.group(1)) <= MAX_STATIONS:
            continue
        try:
            subprocess.run(
                ["docker", "stop", name],
                capture_output=True,
                text=True,
                timeout=45,
                creationflags=_NO_WINDOW,
            )
            subprocess.run(
                ["docker", "rm", name],
                capture_output=True,
                text=True,
                timeout=45,
                creationflags=_NO_WINDOW,
            )
            log(f"removed extra station container {name} (max {MAX_STATIONS})")
        except Exception:
            continue


def _docker_health(container: str) -> tuple[str, float | None]:
    try:
        proc = subprocess.run(
            [
                "docker",
                "inspect",
                "--format",
                "{{if .State.Health}}{{.State.Health.Status}}"
                "{{else}}none{{end}} {{.State.StartedAt}}",
                container,
            ],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown", None
    if proc.returncode != 0:
        return "unknown", None
    health, _, started_at = proc.stdout.strip().partition(" ")
    try:
        started = datetime.fromisoformat(started_at)
        return health, started.timestamp() if started.tzinfo else None
    except (ValueError, OverflowError, OSError):
        return health or "unknown", None


def _socks_port_open(station: dict) -> bool:
    vpn = station.get("vpn") if isinstance(station.get("vpn"), dict) else {}
    raw = str(vpn.get("socks5_url") or "").strip()
    if not raw:
        return True
    try:
        port = urlparse(raw).port
    except ValueError:
        return True
    if not port:
        return True
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def _station_settling(station: dict, *, now: float | None = None) -> bool:
    """Defer ordinary recovery only during this container's startup window."""
    container = _station_container(station)
    if not container:
        return False
    health_state, started_at = _docker_health(container)
    if health_state not in ("starting", "healthy") or started_at is None:
        return False
    age = (time.time() if now is None else now) - started_at
    if not 0 <= age < SOCKS_STARTUP_GRACE_S:
        return False
    return health_state == "starting" or not _socks_port_open(station)


def _repair_requested(station: dict) -> bool:
    vpn = station.get("vpn")
    return not isinstance(vpn, dict) or (
        vpn.get("enabled") is not False and vpn.get("desired_connected") is not False
    )


def _network_repair_needed(station: dict) -> bool:
    """Only a positive data-plane failure merits an in-place VPN restart."""
    try:
        keep_usable, _keep_reason = tunnel_must_be_kept(station)
    except Exception:
        keep_usable = False
    if keep_usable:
        return False
    if not _repair_requested(station) or station.get("routable") or station.get("client_usable"):
        return False
    vpn = station.get("vpn") if isinstance(station.get("vpn"), dict) else {}
    health = station.get("health") if isinstance(station.get("health"), dict) else {}
    if health.get("state") == "settling" or vpn.get("auth_failed") or _station_hopeless(station):
        return False
    for key in ("auth_cool_remaining_s", "auth_park_remaining_s"):
        try:
            if float(vpn.get(key) or 0.0) > 0:
                return False
        except (TypeError, ValueError):
            return False
    # Docker StartedAt, not a stale "starting" label, bounds the grace.
    egress = station.get("egress_state") or vpn.get("egress_state")
    return egress in ("tunnel_down", "tunnel_up_socks_down")


def _repair_in_place(
    stations: dict[int, dict], scope: list[int], held: set[int], running: dict[int, bool],
    last_attempts: dict[int, float], *, now: float,
) -> None:
    sid = _network_repair_candidate(stations, scope, held, running, last_attempts, now=now)
    if sid is None:
        return
    ok = _docker_action("restart", _station_container(stations[sid]))
    last_attempts[sid] = time.time()
    log(f"station {sid} in-place network restart: {'ok' if ok else 'failed'}")
    event("network_restart", station=sid, ok=ok)


def _network_repair_candidate(
    stations: dict[int, dict], scope: list[int], settling: set[int],
    running: dict[int, bool], last_attempts: dict[int, float], *, now: float,
) -> int | None:
    """Pick at most one station, giving an untried station priority."""
    candidates = (
        sid for sid in scope
        if sid in stations
        and sid not in settling
        and not running.get(sid)
        and now - last_attempts.get(sid, float("-inf")) >= NETWORK_REPAIR_COOLDOWN_S
        and _network_repair_needed(stations[sid])
        and _station_container(stations[sid])
    )
    return min(
        candidates,
        key=lambda sid: (last_attempts.get(sid, float("-inf")), sid),
        default=None,
    )


def _quota_wait_for_model(station: dict, free_health: dict, model: str = "") -> bool:
    """True when the current IP is quota-refused for the model.

    A 429 quota is scoped to the egress IP: the refusal parks the model on
    this IP, not the station or the fleet. The supervisor must sample a fresh
    catalog host instead of waiting out the provider reset (one IP is a burned
    bucket; hundreds of others are fresh). A quota marker on the primary model
    joins the scan lane even when another model still serves the station, so
    deepseek is repaired at once instead of sitting blocked for the reset.
    """
    reported_model = str(station.get("model") or "")
    reasons = (
        station.get("non_routable_reason"),
        station.get("client_usable_reason"),
        station.get("model_usable_reason"),
    )
    quota_markers = (
        "daily-bucket-exhausted",
        "quota-blocked",
        "quota=bad-ip",
        "quota=exhausted",
        "bad-ip",
    )
    if any(
        marker in str(reason or "").lower()
        for reason in reasons
        for marker in quota_markers
    ) and (not model or not reported_model or model == reported_model):
        return True
    target_model = model or reported_model
    return _ledger_ip_exhausted(
        free_health, station.get("current_ip") or "", [target_model] if target_model else None
    )


def _needs_chain(station: dict) -> bool:
    """A station that cannot serve a free request needs a fresh egress.

    The shared catalog/claims layer prevents duplicate hostnames; this predicate
    only answers “does this station need a new IP right now?”.

    The proxy watchdog is the first repair owner. While it is repairing or
    probing a station, the allocator must not recreate the same container:
    doing so was the main source of mass ``no-egress`` failures.
    """
    # [keep-usable 2026-12-13] A station that can serve right now must never
    # be rebound: the supervisor only repairs error/down/exhausted/unproven
    # stations. Unknown quota keeps the tunnel (no destructive guess).
    try:
        keep_usable, _keep_reason = tunnel_must_be_kept(station)
    except Exception:
        keep_usable, _keep_reason = False, "guard-error"
    if keep_usable:
        sid = int(station.get("station") or 0)
        ip = str(station.get("current_ip") or "")
        if (sid, ip) not in _KEEP_USABLE_LOGGED:
            _KEEP_USABLE_LOGGED.add((sid, ip))
            log(f"[keep-usable] station {sid} conservée (ip={ip})")
        return False

    health = station.get("health") if isinstance(station.get("health"), dict) else {}
    hstate = str(health.get("state") or "")
    vpn_status = str(station.get("vpn_status") or "")
    if hstate in ("settling", "unmeasurable"):
        return False
    if hstate == "parked":
        cause_text = (
            f"{health.get('cause') or ''} {health.get('last_error') or ''}"
        ).lower()
        if "auth" in cause_text or "credential" in cause_text:
            return False
        # An egress/deadline park is exactly what an IP rotation can fix; the
        # manager will not touch the station until the park expires.
        if "egress" in cause_text or "deadline" in cause_text:
            return True
        return False
    if hstate in ("repairing", "probing"):
        # A hard tunnel error is not a transition: when the allocator owns
        # repairs, no amount of grace makes it recover, so rebind immediately
        # while the other stations keep serving. When the watchdog owns
        # repairs, it gets the grace and the allocator stays out of its way.
        if vpn_status in ("error", "disconnected", "stopped") and not _manager_repair_enabled():
            return True
        try:
            repairing_s = float(health.get("repairing_s") or 0.0)
        except (TypeError, ValueError):
            repairing_s = 0.0
        if repairing_s <= 0.0:
            # Restored health state has no repairing_since timestamp. Use the
            # age of the last success/probe instead of waiting forever.
            try:
                repairing_s = float(
                    health.get("last_ok_age_s")
                    or health.get("last_probe_age_s")
                    or 0.0
                )
            except (TypeError, ValueError):
                repairing_s = 0.0
        _grace = HEALTH_GRACE_S if _manager_repair_enabled() else ALLOCATOR_ONLY_GRACE_S
        if repairing_s < _grace:
            return False
    if not str(station.get("current_ip") or "").strip():
        return True
    station_usable = station.get("station_usable", station.get("model_usable"))
    if station_usable and _station_has_model_proof(station):
        return False
    # The caller separately excludes quota waits and gives a confirmed network
    # failure its in-place restart before launching a chain.
    return True


def _station_recovered(station: dict) -> bool:
    """True only when the station can actually serve a free request.

    ``not _needs_chain`` is not the same thing: the watchdog reports
    ``repairing``/``probing`` while it works, which made the supervisor stop a
    chain that was 20 s old, then restart it on the next poll.  That stop/start
    loop was the observed 20 s churn.
    """

    health = station.get("health") if isinstance(station.get("health"), dict) else {}
    if str(health.get("state") or "") in (
        "repairing",
        "probing",
        "suspect",
        "parked",
        "settling",
        "unmeasurable",
    ):
        return False
    if not bool(station.get("station_usable")):
        return False
    # A per-model quota drain is not a broken tunnel: the station still serves
    # the other free buckets, so a running repair chain must not be stopped.
    if str(station.get("model_usable_reason") or "") == "draining":
        return True
    # A connected tunnel is not a usable station. Only a fresh real free-model
    # 200 counts; a healthy container without that proof stays a repair target.
    return _station_has_model_proof(station)


def _station_hopeless(station: dict) -> bool:
    """Repair needs credentials, not a new IP: stop the chain."""

    health = station.get("health") if isinstance(station.get("health"), dict) else {}
    cause = f"{health.get('cause') or ''} {health.get('last_error') or ''}".lower()
    return str(health.get("state") or "") == "parked" and (
        "auth" in cause or "credential" in cause
    )


def _ledger_ip_exhausted(free_health: dict, ip: str, models: list[str] | None = None) -> bool:
    """Is this egress IP's daily bucket exhausted in the authoritative ledger?

    The quota lease is a quality/headroom estimate that expires; the ledger is
    the ``(IP, UTC day)`` truth. Using only the lease made a 429 station look
    healthy again after ``bad_ip_ttl``, so the allocator never replaced its
    burned IP and it stayed out of routing until midnight.
    """

    target = str(ip or "").strip()
    if not target:
        return False
    models_set = {str(m or "").strip() for m in (models or []) if str(m or "").strip()}
    ledger = (free_health or {}).get("quota_ledger") or {}
    exhausted: set[str] = set()
    for bucket in ledger.get("buckets") or []:
        if not isinstance(bucket, dict):
            continue
        if str(bucket.get("ip") or "").strip() != target:
            continue
        if not bucket.get("exhausted"):
            continue
        exhausted.add(str(bucket.get("bucket") or "default").strip())
    # The default bucket is shared by every free model: one exhausted entry
    # burns the whole IP for the day.
    if "default" in exhausted:
        return True
    # Model-scoped ledgers: only exhausted when every model we care about has
    # its own exhausted bucket. A missing/untested bucket is not exhaustion.
    return bool(models_set) and models_set.issubset(exhausted)


def _warm_spares_count() -> int:
    """Verified spare egresses still inside their TTL (warm-pool size)."""
    path = ROOT / "logs" / "registry.db"
    if not path.exists():
        return 0
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
        try:
            return int(
                conn.execute(
                    "SELECT COUNT(*) FROM warm_pool WHERE expires_at > ?",
                    (time.time(),),
                ).fetchone()[0]
            )
        finally:
            conn.close()
    except Exception:
        return 0


def _best_resume_station(
    stopped: set[int], stations: dict[int, dict]
) -> int | None:
    """Pick the stopped station with a live warm spare, not just the lowest id."""

    if not stopped:
        return None
    warm_hosts: set[str] = set()
    try:
        with sqlite3.connect(
            ROOT / "logs" / "registry.db", timeout=5.0
        ) as conn:
            for (host,) in conn.execute(
                "SELECT hostname FROM warm_pool WHERE expires_at > ?",
                (time.time(),),
            ):
                if host:
                    warm_hosts.add(str(host))
    except Exception:
        pass
    for sid in sorted(stopped):
        station = stations.get(sid, {})
        vpn = (
            station.get("vpn")
            if isinstance(station.get("vpn"), dict)
            else {}
        )
        host = str(
            vpn.get("pinned_hostname") or vpn.get("current_host") or ""
        ).strip()
        if host and host in warm_hosts:
            return sid
    return min(stopped)


_LAST_RESERVE_COUNT = -1

def _refresh_warm_pool(
    stations: dict[int, dict], now: float, *, host_ip: str = ""
) -> None:
    """Feed the warm pool from every fresh real 200 we can attribute.

    The chain winner path fills the pool, but a station that was already
    serving never runs a chain, so its proven egress stayed out of the pool
    and ``warm_pool`` read zero while station 5 was healthy. Quota buckets
    with a same-day 200 also feed it: they are the freshest candidates the
    account has actually served.
    """

    try:
        ttl = float(
            yaml_get(
                "ip_registry", "allocator.verified_spare_ttl_s", 21600
            )
            or 21600
        )
    except Exception:
        ttl = 21600.0
    rows: list[tuple[str, str, str, str, float, float]] = []
    for station in stations.values():
        if not bool(station.get("model_usable")):
            continue
        ip = str(station.get("current_ip") or "").strip()
        vpn = station.get("vpn") if isinstance(station.get("vpn"), dict) else {}
        host = str(
            vpn.get("pinned_hostname") or vpn.get("current_host") or ""
        ).strip()
        if not ip or not host:
            continue
        if host_ip and ip == host_ip:
            continue
        transport = str(
            station.get("transport_effective")
            or vpn.get("stack_effective")
            or ""
        ).strip()
        model = str(station.get("model") or "").strip()
        rows.append(
            (
                ip,
                host,
                transport,
                model,
                now,
                now + max(300.0, ttl),
            )
        )
        # [022 T002] Une station qui a un 200 réel entre dans la réserve
        # client. Les probes ne la consommeront plus.
        try:
            from free.client_reserve import add as _reserve_add

            _reserve_add(
                ip,
                host,
                int(station.get("station") or 0) or None,
            )
        except Exception:
            pass
    # [022 T021] La table ne doit pas accumuler une entrée par IP vue dans
    # l'heure : on garde les IPs des stations utilisables et les preuves
    # récentes, le reste est du bruit de métrique.
    try:
        from free.client_reserve import prune_stale as _reserve_prune

        _reserve_prune(
            {row[0] for row in rows},
            max_age_s=float(os.getenv("RESERVE_STALE_S", "") or 900),
        )
    except Exception:
        pass
    try:
        with sqlite3.connect(
            ROOT / "logs" / "registry.db", timeout=5.0
        ) as conn:
            if host_ip:
                conn.execute(
                    "DELETE FROM warm_pool WHERE ip = ?", (host_ip,)
                )
            for ip, last_seen, host in conn.execute(
                "SELECT q.ip, MAX(q.last_seen_at), "
                "(SELECT m.hostname FROM ip_server_map m "
                " WHERE m.ip = q.ip ORDER BY m.last_seen_at DESC LIMIT 1) "
                "FROM quota_buckets q "
                "WHERE q.last_status = 200 "
                "AND q.last_seen_at > ? "
                "AND q.ip NOT LIKE '%:%' "
                "GROUP BY q.ip ORDER BY q.last_seen_at DESC LIMIT 24",
                (now - 21600.0,),
            ):
                if not ip or not host:
                    continue
                if host_ip and str(ip) == host_ip:
                    continue
                verified = float(last_seen or 0.0)
                if verified <= 0.0:
                    continue
                rows.append(
                    (
                        str(ip),
                        str(host),
                        "",
                        "",
                        verified,
                        min(now + max(300.0, ttl), verified + max(300.0, ttl)),
                    )
                )
            for ip, last_seen, host in conn.execute(
                "SELECT o.ip, MAX(o.tested_at), "
                "(SELECT o2.hostname FROM observations o2 "
                " WHERE o2.ip = o.ip AND o2.status = 200 "
                " ORDER BY o2.tested_at DESC LIMIT 1) "
                "FROM observations o "
                "WHERE o.status = 200 AND o.tested_at > ? "
                "AND o.ip NOT LIKE '%:%' "
                "GROUP BY o.ip ORDER BY o.tested_at DESC LIMIT 24",
                (now - 21600.0,),
            ):
                if not ip or not host:
                    continue
                if host_ip and str(ip) == host_ip:
                    continue
                verified = float(last_seen or 0.0)
                if verified <= 0.0:
                    continue
                rows.append(
                    (
                        str(ip),
                        str(host),
                        "",
                        "",
                        verified,
                        min(now + max(300.0, ttl), verified + max(300.0, ttl)),
                    )
                )
            if rows:
                conn.executemany(
                    "INSERT OR REPLACE INTO warm_pool("
                    "ip, hostname, transport, model, verified_at, expires_at, "
                    "score_ip) VALUES(?,?,?,?,?,?,0)",
                    rows,
                )
    except Exception as exc:  # noqa: BLE001 - the pool is a cache, not truth
        log(f"warm pool refresh unavailable: {type(exc).__name__}: {exc}")

    # [022 T011] Alerte de réserve basse, loggée au changement seulement.
    try:
        from free.client_reserve import count as _reserve_count

        global _LAST_RESERVE_COUNT
        _rc = _reserve_count()
        if _rc != _LAST_RESERVE_COUNT:
            _LAST_RESERVE_COUNT = _rc
            try:
                from free.reserve_settings import get_int as _reserve_get

                _reserve_min = _reserve_get("min", 2)
                _reserve_target = _reserve_get("target", 6)
            except Exception:
                _reserve_min, _reserve_target = 2, 6
            if _rc < _reserve_min:
                log(
                    f"ALERT client_reserve={_rc} (<{_reserve_min}) — priorité "
                    "client, refill sur stations libres"
                )
            elif _rc < _reserve_target:
                log(
                    f"client_reserve={_rc} (<target {_reserve_target}) — "
                    "refill en cours"
                )
            else:
                log(f"client_reserve={_rc}")
    except Exception:
        pass


def _sweep_state_age_s() -> float | None:
    """Age of the newest chain-state write, or None when no chain exists."""

    path = ROOT / "logs" / "registry.db"
    if not path.exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
        try:
            row = conn.execute(
                "SELECT MAX(updated_at) FROM chain_state "
                "WHERE namespace LIKE 'fresh_chain_state_%'"
            ).fetchone()
        finally:
            conn.close()
        if not row or row[0] is None:
            return None
        return max(0.0, time.time() - float(row[0]))
    except Exception:
        return None


def _sync_fleet_incidents(
    data: dict, stations: dict[int, dict], warm_count: int
) -> None:
    """Persist the fleet-level alerts in ``registry.db`` (T051)."""

    try:
        from observability.incidents import sync_incidents

        if not bool(yaml_get("ip_registry", "alerts.enabled", True)):
            sync_incidents([], now=time.time())
            return
        usable_min = int(
            yaml_get("ip_registry", "alerts.client_usable_min", 5) or 5
        )
        warm_min = int(yaml_get("ip_registry", "alerts.warm_pool_min", 3) or 3)
        stalled_s = float(
            yaml_get("ip_registry", "alerts.sweep_stalled_s", 900) or 900
        )
        usable = sum(
            1 for station in stations.values() if station.get("model_usable")
        )
        alerts: list[dict] = []
        if usable < usable_min:
            alerts.append(
                {
                    "scope": "fleet",
                    "cause": "client_usable_low",
                    "remediation": "repair chains run; see /api/free/chain",
                    "details": {
                        "usable": usable,
                        "stations": len(stations),
                        "minimum": usable_min,
                    },
                }
            )
        if warm_count < warm_min:
            alerts.append(
                {
                    "scope": "fleet",
                    "cause": "warm_pool_low",
                    "remediation": "keep scanning winners; warm_pool is a cache",
                    "details": {"warm_pool": warm_count, "minimum": warm_min},
                }
            )
        capacity = data.get("capacity") if isinstance(data, dict) else None
        if not isinstance(capacity, dict):
            capacity = data.get("capacity_snapshot") if isinstance(data, dict) else {}
        capacity = capacity if isinstance(capacity, dict) else {}
        if capacity.get("capacity_degraded") or capacity.get("degraded"):
            alerts.append(
                {
                    "scope": "fleet",
                    "cause": "capacity_degraded",
                    "remediation": "capacity below configured station count",
                    "details": {
                        "reason": capacity.get("capacity_reason"),
                        "configured": capacity.get("configured_stations"),
                        "usable": capacity.get("usable_stations"),
                    },
                }
            )
        by_ip: dict[str, list[int]] = {}
        for sid, station in stations.items():
            ip = str(station.get("current_ip") or "").strip()
            if ip:
                by_ip.setdefault(ip, []).append(int(sid))
        for ip, sids in by_ip.items():
            if len(sids) > 1:
                alerts.append(
                    {
                        "scope": "fleet",
                        "cause": "duplicate_ip",
                        "remediation": "rotate one of the stations to a new egress",
                        "details": {"ip": ip, "stations": sorted(sids)},
                    }
                )
        age = _sweep_state_age_s()
        if age is not None and age > stalled_s and any(
            _needs_chain(station) for station in stations.values()
        ):
            alerts.append(
                {
                    "scope": "fleet",
                    "cause": "sweep_stalled",
                    "remediation": "restart or inspect the chain supervisor",
                    "details": {"state_age_s": round(age, 1), "limit_s": stalled_s},
                }
            )
        result = sync_incidents(alerts, now=time.time())
        if result.get("opened") or result.get("closed"):
            log(
                f"incidents: +{result.get('opened', 0)} "
                f"-{result.get('closed', 0)} open={result.get('open', 0)}"
            )
            event("incidents_synced", **result)
    except Exception as exc:  # noqa: BLE001
        log(f"incident sync failed (continuing): {type(exc).__name__}: {exc}")


def _ip_reset_at(
    free_health: dict, ip: str, *, now: float | None = None
) -> float:
    """Earliest future reset for one egress IP in the ledger."""

    target = str(ip or "").strip()
    if not target:
        return 0.0
    ts = time.time() if now is None else float(now)
    ledger = (free_health or {}).get("quota_ledger") or {}
    resets: list[float] = []
    for bucket in ledger.get("buckets") or []:
        if not isinstance(bucket, dict):
            continue
        if str(bucket.get("ip") or "").strip() != target:
            continue
        if not bucket.get("exhausted"):
            continue
        try:
            reset = float(bucket.get("reset_at") or 0.0)
        except (TypeError, ValueError):
            reset = 0.0
        if reset > ts:
            resets.append(reset)
    return min(resets) if resets else 0.0


def _ledger_reset_at(free_health: dict) -> float:
    """Earliest future daily-bucket reset in the authoritative ledger.

    [2026-11-03] When every bucket is exhausted, probing every 15 min burns
    AUTH and candidates for nothing: the free quota resets at a fixed UTC
    time. Pause until that reset instead, then let the normal repair resume.
    """
    ledger = (free_health or {}).get("quota_ledger") or {}
    if not ledger.get("exhausted"):
        return 0.0
    now = time.time()
    candidates: list[float] = []
    try:
        earliest = float(ledger.get("earliest_reset_at") or 0.0)
    except (TypeError, ValueError):
        earliest = 0.0
    if earliest > now:
        candidates.append(earliest)
    for bucket in ledger.get("buckets") or []:
        if not isinstance(bucket, dict) or not bucket.get("exhausted"):
            continue
        try:
            reset = float(bucket.get("reset_at") or 0.0)
        except (TypeError, ValueError):
            reset = 0.0
        if reset > now:
            candidates.append(reset)
    return min(candidates) if candidates else 0.0


def _fresh_ip_quota_blocked(
    free_health: dict, *, now: float | None = None
) -> tuple[bool, float]:
    """True when fresh egress IPs are already 429 until a far reset.

    Each rotation records the fresh IP's quota verdict in the ledger. When
    those bets only produce another 429 whose reset is hours away, the
    refusal is not per-IP and spending more candidates cannot create quota.
    """
    ts = time.time() if now is None else float(now)
    ledger = (free_health or {}).get("quota_ledger") or {}
    resets: list[float] = []
    try:
        earliest = float(ledger.get("earliest_reset_at") or 0.0)
    except (TypeError, ValueError):
        earliest = 0.0
    if earliest > ts:
        resets.append(earliest)
    recent: list[float] = []
    for bucket in ledger.get("buckets") or []:
        if not isinstance(bucket, dict) or not bucket.get("exhausted"):
            continue
        try:
            reset = float(bucket.get("reset_at") or 0.0)
            last_seen = float(bucket.get("last_seen") or 0.0)
        except (TypeError, ValueError):
            continue
        if reset <= ts:
            continue
        resets.append(reset)
        if last_seen >= ts - 600.0:
            recent.append(reset)
    # A fresh 429 restarts the refusal window: the newest reset is the truth,
    # not the earliest one still pending from an older probe.
    reset = max(recent or resets) if (recent or resets) else 0.0
    return reset > ts + 600.0, reset


def _station_primary_available(
    station: dict, free_health: dict, model: str
) -> bool:
    """Can this station serve ``model`` on its current egress?"""

    if not isinstance(free_health, dict) or not model:
        return True
    try:
        sid = int(station.get("station") or 0)
    except (TypeError, ValueError):
        return True
    ip = str(station.get("current_ip") or "").strip()
    if not sid or not ip:
        return False
    if _ledger_ip_exhausted(free_health, ip, [model]):
        return False
    lease = None
    for item in free_health.get("quota_leases") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("model") or "") != model:
            continue
        try:
            item_sid = int(item.get("station") or 0)
        except (TypeError, ValueError):
            continue
        if item_sid == sid and str(item.get("ip") or "").strip() == ip:
            lease = item
            break
    if lease is not None:
        state = str(lease.get("state") or "")
        try:
            blocked = float(lease.get("blocked_remaining_s") or 0.0)
        except (TypeError, ValueError):
            blocked = 0.0
        return bool(
            lease.get("selectable")
            and state not in ("bad", "exhausted", "draining")
            and blocked <= 0.0
        )
    observed = None
    for item in free_health.get("model_ip_health") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("model") or "") != model:
            continue
        try:
            item_sid = int(item.get("station") or 0)
        except (TypeError, ValueError):
            continue
        if item_sid == sid and str(item.get("ip") or "").strip() == ip:
            observed = item
            break
    if observed is not None:
        try:
            blocked = float(observed.get("blocked_s") or 0.0)
        except (TypeError, ValueError):
            blocked = 0.0
        return int(observed.get("last_status") or 0) == 200 and blocked <= 0.0
    # No proof for this IP: untested is not usable (principe VII). The old
    # `return True` made the supervisor count every fresh egress as available,
    # so need_refresh stayed false and no chain was launched.
    return False


def _primary_quota_count(
    free_health: dict, stations: dict[int, dict], scope: list[int], model: str
) -> int:
    """How many stations can still serve ``model`` right now."""

    if not isinstance(free_health, dict) or not model:
        return len(scope)
    return sum(
        1
        for sid in scope
        if _station_primary_available(stations.get(sid, {}), free_health, model)
    )


def _proven_live_quota_ips(
    free_health: dict, *, now: float | None = None, within_s: float = 180.0
) -> set[str]:
    """IPs that served a real 200 recently and still have a live bucket.

    A synthetic probe can time out while a busy tunnel is still answering real
    requests.  Rotating such an IP costs a proven winner and, when the catalog
    is dry, replaces it with a 429.  Those IPs are therefore protected from
    repair until the grace window expires.
    """

    ts = float(now if now is not None else time.time())
    out: set[str] = set()
    ledger = (free_health or {}).get("quota_ledger") or {}
    for bucket in ledger.get("buckets") or []:
        if not isinstance(bucket, dict) or bucket.get("exhausted"):
            continue
        ip = str(bucket.get("ip") or "").strip()
        if not ip:
            continue
        try:
            successes = int(bucket.get("successes") or 0)
            last_seen = float(bucket.get("last_seen") or 0.0)
        except (TypeError, ValueError):
            continue
        if successes > 0 and ts - last_seen <= max(30.0, float(within_s)):
            out.add(ip)
    return out


def _proven_quota_station(station: dict, proven_ips: set[str]) -> bool:
    ip = str(station.get("current_ip") or "").strip()
    if not ip or ip not in proven_ips:
        return False
    return str(station.get("vpn_status") or "") in ("connected", "degraded")


def _quota_scan_must_skip(
    station: dict, winner: dict | None, proven_ips: set[str]
) -> bool:
    """A station that serves must never be rebound by the quota scan.

    User rule (2026-12-11): once an IP is usable, it stays on the station that
    proved it. The quota scan used to re-add a serving station to ``broken``
    after the winner-protection filter and rebind it in place, which threw away
    a proven bucket as soon as one probe model returned 429.
    """

    try:
        keep_usable, _keep_reason = tunnel_must_be_kept(station)
    except Exception:
        keep_usable = False
    if keep_usable:
        return True
    if not bool(station.get("model_usable")):
        return False
    if _winner_protected(station, winner):
        return True
    return _proven_quota_station(station, proven_ips)


def _ip_shared_with_other(stations: dict[int, dict], sid: int, ip: str) -> bool:
    """True when another station currently owns the same egress IP."""

    target = str(ip or "").strip()
    if not target:
        return False
    for other_sid, other in (stations or {}).items():
        try:
            if int(other_sid) == int(sid):
                continue
        except (TypeError, ValueError):
            continue
        if str(other.get("current_ip") or "").strip() == target:
            return True
    return False


def _winner_protected(station: dict, winner: dict | None) -> bool:
    """Keep a proven egress while health probes flap.

    A winner stays protected as long as the tunnel is connected, egress is not
    declared down, and the live IP is still the winner IP. No IP range or
    country gets a special protection.
    """

    if not isinstance(winner, dict) or not winner.get("ip"):
        return False
    live_ip = str(station.get("current_ip") or "").strip()
    if not live_ip:
        return False
    vpn_status = str(station.get("vpn_status") or "")
    if vpn_status not in ("connected", "degraded"):
        return False
    vpn = station.get("vpn") if isinstance(station.get("vpn"), dict) else {}
    egress = str(
        station.get("egress_state") or vpn.get("egress_state") or ""
    ).strip()
    if egress == "tunnel_down":
        return False
    if live_ip != str(winner.get("ip") or "").strip():
        return False
    return bool(station.get("station_usable"))


def _winner_cooldown_applies(
    live_ip: str,
    winner: dict | None,
    elapsed: float,
    cooldown: float,
    *,
    duplicate: bool = False,
    grace: float = 0.0,
) -> bool:
    """Keep the winner cooldown only when the station is actually on it.

    A stale ``fresh_chain_state`` file from an earlier repair used to freeze a
    broken station for 5 minutes even though its live IP was a different one.
    A duplicate egress (two stations on one IP) is never a reason to wait.

    [2026-11-03] ``grace`` is the settle window after a fresh winner. The
    manager needs to recreate the container and reconnect before ``live_ip``
    can match the winner; relaunching a chain at t+0 burned every winner and
    produced an endless rebind loop (the supervisor's own churn).
    """

    if duplicate:
        return False
    if float(elapsed) < max(0.0, float(grace)):
        return True
    if float(elapsed) >= max(0.0, float(cooldown)):
        return False
    live = str(live_ip or "").strip()
    if not live:
        return False
    target = str((winner or {}).get("ip") or "").strip()
    return live == target


def _station_exhausted(
    station: dict, free_health: dict, probe_models: list[str]
) -> bool:
    """True when all configured model probes must wait on the current IP."""

    try:
        sid = int(station.get("station") or 0)
    except (TypeError, ValueError):
        sid = 0
    ip = str(station.get("current_ip") or "").strip()
    models = [str(model).strip() for model in probe_models if str(model).strip()]
    if not sid or not ip or not models:
        return False
    if _ledger_ip_exhausted(free_health, ip, models):
        return True
    leases: dict[str, dict] = {}
    for item in (free_health or {}).get("quota_leases") or []:
        if not isinstance(item, dict):
            continue
        try:
            item_sid = int(item.get("station") or 0)
        except (TypeError, ValueError):
            continue
        if item_sid != sid or str(item.get("ip") or "").strip() != ip:
            continue
        leases[str(item.get("model") or "").strip()] = item
    if not leases:
        return False
    for model in models:
        item = leases.get(model)
        if item is None:
            # An untried bucket can still be fresh: do not rotate on partial
            # information.
            return False
        state = str(item.get("state") or "")
        try:
            blocked = float(item.get("blocked_remaining_s") or 0.0)
        except (TypeError, ValueError):
            blocked = 0.0
        if (
            bool(item.get("selectable"))
            and state not in ("bad", "exhausted")
            and blocked <= 0.0
        ):
            return False
    return True


def _exhaustion_due(zero_polls: int, total_429: int, threshold: int) -> bool:
    """Require a sustained zero-usable fleet before pausing the catalog burn.

    A single poll can catch a transient 200 between two 429s; the old
    immediate check never fired on a flapping fleet. Three consecutive polls
    (~60 s at the default interval) are enough to distinguish a real outage
    from a one-tick recovery.
    """
    return zero_polls >= 3 and total_429 >= max(1, int(threshold))


def _chain_expired(path: Path, *, now: float | None = None) -> bool:
    """[P0 2026-11-11] La chaîne tourne-t-elle au-delà du budget de temps ?"""
    try:
        current = time.time() if now is None else float(now)
        return current - path.stat().st_mtime >= MAX_CHAIN_AGE_S
    except OSError:
        return False


def _kill_station_chains(station: int) -> None:
    """Kill every fresh_chain.py process for a station before starting one.

    A reload can orphan a chain whose lock was overwritten; two chains on the
    same station race the compose recreate and the claims. The supervisor stays
    the single owner by clearing them first.
    """

    try:
        import psutil
    except Exception:  # noqa: BLE001 - psutil is optional on this host
        return
    marker = f"--station {int(station)}"
    for process in psutil.process_iter(["pid", "cmdline"]):
        try:
            cmdline = " ".join(process.info.get("cmdline") or [])
            if "fresh_chain.py" not in cmdline or marker not in cmdline:
                continue
            process.kill()
            log(f"station {station} orphan chain {process.pid} killed")
        except Exception:  # noqa: BLE001 - a process may exit during iteration
            continue


def _stop_chain(
    station: int, transport: str = "wireguard", *, reason: str = "station settled"
) -> bool:
    """Release the slot only after the chain has actually exited."""
    path, pid = _lock_state(station, transport)
    if not pid or not _pid_alive(pid, "fresh_chain.py"):
        return True
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                timeout=60,
                creationflags=_NO_WINDOW,
            )
        else:
            os.kill(pid, 15)
    except Exception as exc:
        log(f"station {station} chain stop failed: {type(exc).__name__}: {exc}")
        return False
    if _pid_alive(pid, "fresh_chain.py"):
        return False
    log(f"station {station} chain stopped ({reason})")
    event("chain_stopped", station=station, pid=pid)
    if _lock_state(station, transport)[1] == pid:
        try:
            path.unlink()
        except OSError:
            pass
    return True


def _set_env(key: str, value: str) -> None:
    path = ROOT / ".env"
    try:
        from ops.env_store import update_env

        update_env(path, {key: value})
    except Exception as exc:
        log(f"env update {key} failed: {type(exc).__name__}: {exc}")


def _persist_pin(station: int, winner: dict) -> None:
    host = str(winner.get("host") or "").strip()
    country = str(winner.get("country") or "").strip()
    if not host:
        return
    _set_env(f"SERVER_HOSTNAMES_STATION{station}", host)
    if country:
        _set_env(f"SERVER_COUNTRIES_STATION{station}", country)
    log(f"station {station} pinned to {host} ({country}) egress={winner.get('ip')}")


def _env_value(key: str) -> str:
    """Read one key from the repo ``.env`` (empty when absent)."""

    try:
        for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
            if line.strip().startswith(key + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    return ""


def _clear_stale_pins(
    stations: dict[int, dict], *, protect_s: float = WINNER_PROTECT_S
) -> None:
    """Drop a compose pin that no longer matches the live tunnel.

    A pin is meant to preserve a proven egress.  When the station is broken or
    already serving a different host, keeping the old pin makes the next start
    reconnect to the dead server first - exactly the loop that kept stations
    unavailable.  The fresh chain will write a new winner.

    A *fresh* winner is never cleared: the tunnel status can still show the
    previous host while the control-API bind is settling.
    """

    for sid, station in stations.items():
        pin = _env_value(f"SERVER_HOSTNAMES_STATION{int(sid)}")
        if not pin:
            # [2026-11-03] A country pin without a hostname pin only narrows
            # the global perimeter: it is a leftover from an earlier winner.
            # Keeping it trapped every repaired station in Albania and
            # recreated the correlated quota exhaustion (0/6 incident).
            orphan = _env_value(f"SERVER_COUNTRIES_STATION{int(sid)}")
            if orphan:
                _set_env(f"SERVER_COUNTRIES_STATION{int(sid)}", "")
                log(f"station {sid} orphan country pin {orphan} cleared")
            continue
        fresh = _fresh_winner(int(sid), protect_s=protect_s)
        if fresh is not None:
            continue
        vpn = station.get("vpn") if isinstance(station.get("vpn"), dict) else {}
        live_host = str(vpn.get("current_host") or "").strip()
        # A missing live host is not proof that the pin is wrong: the manager
        # may not have resolved it yet.  Only a known different host invalidates
        # the pin; the chain will overwrite it after the next winner.
        if live_host and pin != live_host:
            _set_env(f"SERVER_HOSTNAMES_STATION{int(sid)}", "")
            _set_env(f"SERVER_COUNTRIES_STATION{int(sid)}", "")
            log(f"station {sid} stale pin {pin} cleared (live={live_host})")


def _scope() -> list[int]:
    """Stations the allocator may repair (station_count minus operator opt-outs).

    The operator fixes the fleet at six stations. A larger value (stale config,
    old state) is never honoured: the allocator must not create or repair a
    seventh station.
    """

    live = _live_ip_rotation()
    try:
        count = max(1, int(live.get("station_count", yaml_get("ip_rotation", "station_count", 6)) or 6))
    except Exception:
        count = 6
    if count > MAX_STATIONS:
        log(
            f"station_count={count} exceeds the hard limit "
            f"{MAX_STATIONS} - clamping to {MAX_STATIONS}"
        )
        count = MAX_STATIONS
    raw_disabled = live.get("disabled_stations", yaml_get("ip_rotation", "disabled_stations", [])) or []
    disabled: set[int] = set()
    if isinstance(raw_disabled, (list, tuple, set)):
        for value in raw_disabled:
            try:
                disabled.add(int(value))
            except (TypeError, ValueError):
                continue
    return [sid for sid in range(1, count + 1) if sid not in disabled]


def _supervise() -> None:
    log("supervisor started (all stations, one chain per down station)")
    event("supervisor_started", stations=len(_scope()))
    _remove_extra_stations()
    try:
        host_public_ip_value = host_public_ip(timeout_s=5.0)
    except Exception:
        host_public_ip_value = ""
    last_winner: dict[int, str] = {}
    consumed_winner: dict[int, str] = {}
    pinned_winner: dict[int, str] = {}
    winner_at: dict[int, float] = {}
    protected_logged: set[int] = set()
    last_network_attempt: dict[int, float] = {}
    quota_scan_at: dict[int, float] = {}
    quota_scan_pending: set[int] = set()
    last_failed_at: dict[int, float] = {}
    # [6/6] Station dont la chaîne vient d'être tuée pour âge maximal :
    # la relance est immédiate (pas de cooldown d'échec).
    expired_relaunch: dict[int, float] = {}
    healthy_since: dict[int, float] = {}
    previous_running: dict[int, bool] = {}
    last_mode: str | None = None
    repair_queue = RepairQueue()
    paused_until = 0.0
    stale_logged_at = 0.0
    stale_since = 0.0
    stale_alert_at = 0.0
    last_alert_at = 0.0
    last_global_alert_at = 0.0
    last_exhausted_alert_at = 0.0
    last_heartbeat = 0.0
    last_auth_log = 0.0
    last_chain_started_at = 0.0
    last_code_reload_at: dict[int, float] = {}
    refresh_at: dict[int, float] = {}
    refresh_pending: set[int] = set()
    quota_block_logged_until = 0.0
    held_logged: dict[int, tuple] = {}
    auth_backoff_until: dict[int, float] = {}
    auth_backoff_s: dict[int, float] = {}
    auth_seen: dict[int, int] = {}
    auth_global_until = _load_auth_pause()
    last_auth_attempt_at = 0.0
    auth_rejection_times: list[float] = []
    last_auth_global_log = 0.0
    auth_baseline_done = False
    auth_stopped: set[int] = _load_auth_stopped()
    unmeasurable_logged: set[int] = set()
    last_health_probe = 0.0
    last_maintenance_at = time.time()
    last_qualification_at = 0.0
    last_cycle_log = 0.0
    zero_functional_polls = 0
    observe_logged: dict[int, str] = {}
    nordvpn_idle_logged = False
    while True:
        poll = INTERVAL_S
        try:
            cfg = load_registry_config()
            alloc = cfg.get("allocator") if isinstance(cfg.get("allocator"), dict) else {}
            mode = str(alloc.get("mode") or "off")
            observe_only = mode == "observe"
            poll = max(5.0, float(alloc.get("poll_interval_s", INTERVAL_S) or INTERVAL_S))
            last_qualification_at = qualification_tick(
                ROOT,
                last_at=last_qualification_at,
                no_window=_NO_WINDOW,
                log=log,
            )
            now_heartbeat = time.time()
            last_heartbeat = _maybe_log_heartbeat(
                last_heartbeat, mode, now_heartbeat
            )
            if mode == "off":
                if last_mode != "off":
                    log("allocator mode=off — supervisor idle")
                last_mode = "off"
                time.sleep(poll)
                continue
            if not _nordvpn_maintained():
                if not nordvpn_idle_logged:
                    log("NordVPN non maintenu — supervisor idle")
                    nordvpn_idle_logged = True
                time.sleep(poll)
                continue
            nordvpn_idle_logged = False
            if now_heartbeat - last_health_probe >= 300.0:
                last_health_probe = now_heartbeat
                try:
                    _probe_health_async([int(s) for s in _scope()])
                except Exception:
                    pass
            try:
                maint_interval = float(
                    yaml_get("ip_registry", "maintenance_interval_s", 21600)
                    or 21600
                )
            except (TypeError, ValueError):
                maint_interval = 21600.0
            if now_heartbeat - last_maintenance_at >= max(3600.0, maint_interval):
                last_maintenance_at = now_heartbeat
                try:
                    from rotation.infrastructure.db.maintenance import run_once

                    _maint = run_once(
                        ROOT / "logs" / "registry.db",
                        backup_dir=ROOT / "logs" / "backups",
                    )
                    log(
                        "periodic maintenance: version=%s integrity=%s "
                        "deleted=%s"
                        % (
                            _maint.get("version"),
                            _maint.get("integrity_ok"),
                            _maint.get("deleted"),
                        )
                    )
                except Exception as exc:  # noqa: BLE001
                    log(f"periodic maintenance failed: {exc}")
            # [fleet-guard 2026-11-03] Repair every down station in parallel,
            # but the loop only ever touches a station that is actually down.
            # A station with a proven live bucket is excluded earlier, so a
            # repair can never take a serving station out of routing. The
            # shared claims budget paces the actual rebinds.
            scope = _scope()
            max_parallel = max(
                1, min(len(scope), int(alloc.get("max_parallel_repairs", 6) or 6))
            )
            max_candidates = max(
                1, int(alloc.get("max_candidates_per_chain", 20) or 20)
            )
            probe_models = ",".join(
                str(item).strip()
                for item in (alloc.get("probe_models") or [])
                if str(item).strip()
            )
            raw_transports = alloc.get("transports")
            transports: dict[str, str] = {}
            if isinstance(raw_transports, list):
                for item in raw_transports:
                    if not isinstance(item, dict):
                        continue
                    try:
                        sid = int(item.get("station") or 0)
                    except (TypeError, ValueError):
                        continue
                    transport = str(item.get("transport") or "").strip()
                    if sid and transport:
                        transports[str(sid)] = transport
            elif isinstance(raw_transports, dict):
                transports = {
                    str(key): str(value)
                    for key, value in raw_transports.items()
                    if str(value).strip()
                }

            auth_fallback = str(
                yaml_get(
                    "ip_registry",
                    "allocator.auth_fallback_transport",
                    "wireguard",
                )
                or ""
            ).strip()

            def _winner_for(station_id: int) -> dict | None:
                configured = transports.get(str(station_id), "wireguard")
                preferred = _preferred_transport(
                    stations.get(station_id, {}), configured, auth_fallback
                )
                winner = _winner(station_id, preferred)
                if winner is None:
                    # The transport may have changed (AUTH fallback, stack flip)
                    # while the proven winner still lives in another transport's
                    # state file. Use it rather than declaring the station
                    # winner-less and burning a fresh bind.
                    winner = _winner_any(station_id)
                return winner
            rebind_limit = max(
                1, int(alloc.get("rebind_limit_per_min", 4) or 4)
            )
            cooldown = max(0.0, float(alloc.get("winner_cooldown_s", 120) or 120))
            winner_protect = max(
                WINNER_PROTECT_S,
                float(alloc.get("winner_protect_s", WINNER_PROTECT_S) or WINNER_PROTECT_S),
            )
            winner_grace = max(
                0.0, float(alloc.get("winner_grace_s", 20) or 20)
            )
            failure_cooldown = max(
                0.0, float(alloc.get("failure_cooldown_s", 300) or 300)
            )
            refresh_enabled = bool(alloc.get("refresh_when_exhausted", True))
            refresh_cooldown = max(
                15.0, float(alloc.get("refresh_cooldown_s", 900) or 900)
            )
            g_window = max(
                30.0, float(alloc.get("global_429_window_s", 600) or 600)
            )
            g_threshold = max(
                1, int(alloc.get("global_429_threshold", 20) or 20)
            )
            g_pause = max(60.0, float(alloc.get("global_429_pause_s", 900) or 900))
            ex_threshold = max(
                1, int(alloc.get("exhausted_threshold", 40) or 40)
            )
            ex_pause = max(300.0, float(alloc.get("exhausted_pause_s", 1800) or 1800))
            global_pause_enabled = bool(
                yaml_get("ip_registry", "allocator.global_pause_enabled", False)
            )
            max_state_age_s = max(
                10.0,
                float(
                    yaml_get("ip_registry", "allocator.max_state_age_s", 90) or 90
                ),
            )
            now = time.time()
            recent_429 = _recent_429(g_window)
            if global_pause_enabled:
                if paused_until and now >= paused_until:
                    log("global 429 pause expired — resuming chains")
                    paused_until = 0.0
                    _write_allocator_state({"paused_until": 0.0, "reason": None, "recent_429": recent_429})
                if not paused_until and recent_429 >= g_threshold:
                    paused_until = now + g_pause
                    reason = f"global_429:{recent_429}/{int(g_window)}s"
                    _write_allocator_state({"paused_until": paused_until, "reason": reason, "recent_429": recent_429})
                    log(f"{recent_429} 429/{int(g_window)}s — pause {int(g_pause)}s ({reason})")
            elif recent_429 >= g_threshold and now - last_global_alert_at >= g_pause:
                last_global_alert_at = now
                log(f"{recent_429} 429/{int(g_window)}s — no global pause (per-IP)")

            data = _status()
            free_health = _free_health()
            stale, stale_reason = _control_state_stale(
                data, free_health, max_age_s=max_state_age_s
            )
            if stale:
                # [021 T003] Alerte si l'app reste injoignable > 60 s.
                if stale_since == 0.0:
                    stale_since = now
                elif now - stale_since >= 60.0 and now - stale_alert_at >= 300.0:
                    stale_alert_at = now
                    log(
                        f"ALERT app control state unavailable for "
                        f"{int(now - stale_since)}s ({stale_reason})"
                    )
                if now - stale_logged_at >= 60.0:
                    stale_logged_at = now
                    log(f"control state stale — scans paused ({stale_reason})")
                time.sleep(min(poll, 10.0))
                continue
            stale_since = 0.0
            stations = {
                int(s.get("station") or 0): s for s in data.get("stations", [])
            }
            auth_backoff_base = max(
                90.0,
                float(
                    yaml_get(
                        "ip_rotation", "transport_auth_backoff_s", 90
                    )
                    or 90
                ),
            )
            for sid, station in stations.items():
                if bool(station.get("model_usable")):
                    auth_backoff_until.pop(sid, None)
                    auth_backoff_s.pop(sid, None)
                    auth_seen[sid] = 0
                    # Do not clear the account-wide AUTH pause here: the
                    # station may be serving over WireGuard while the account
                    # still rejects OpenVPN AUTH. Let the 30 min pause expire.
                    continue
                vpn = (
                    station.get("vpn")
                    if isinstance(station.get("vpn"), dict)
                    else {}
                )
                try:
                    count = int(vpn.get("auth_fail_30min") or 0)
                except (TypeError, ValueError):
                    count = 0
                if not auth_baseline_done:
                    # The first poll adopts the counts already present in the
                    # app's 30 min window. Treating them as new rejections made
                    # every supervisor restart extend the account pause.
                    auth_seen[sid] = count
                    continue
                if count <= auth_seen.get(sid, 0):
                    continue
                auth_seen[sid] = count
                current = auth_backoff_s.get(sid, 0.0)
                next_backoff = (
                    auth_backoff_base
                    if current <= 0
                    else min(600.0, current * 2)
                )
                auth_backoff_s[sid] = next_backoff
                auth_backoff_until[sid] = now + next_backoff
                log(
                    f"station {sid} AUTH backoff "
                    f"{int(next_backoff)}s"
                )
                auth_rejection_times.append(now)
                cutoff = now - AUTH_REJECTION_WINDOW_S
                auth_rejection_times = [
                    stamp
                    for stamp in auth_rejection_times
                    if stamp >= cutoff
                ]
                if (
                    GLOBAL_AUTH_PAUSE_S > 0
                    and len(auth_rejection_times) >= AUTH_REJECTION_THRESHOLD
                ):
                    auth_global_until = max(
                        auth_global_until, now + GLOBAL_AUTH_PAUSE_S
                    )
                    auth_rejection_times.clear()
                    _save_auth_pause(auth_global_until)
                    log(
                        "AUTH global pause "
                        f"{int(GLOBAL_AUTH_PAUSE_S)}s — account rate-limited"
                    )
            auth_baseline_done = True
            settling = {
                sid
                for sid, station in stations.items()
                if sid in scope and _repair_requested(station) and _station_settling(station)
            }
            for sid in settling:
                health = stations[sid].setdefault("health", {})
                if isinstance(health, dict):
                    health["state"] = "settling"
            probe_model_list = [
                part.strip() for part in probe_models.split(",") if part.strip()
            ]
            unmeasurable = {
                sid
                for sid in scope
                if sid not in settling
                and _station_exhausted(
                    stations.get(sid, {}), free_health, probe_model_list
                )
            }
            unmeasurable_logged.intersection_update(unmeasurable)
            for sid in unmeasurable:
                # Keep the actual health state (including an AUTH park).
                if sid not in unmeasurable_logged:
                    unmeasurable_logged.add(sid)
                    log(
                        f"station {sid} every probe bucket is exhausted — "
                        "waiting for refill"
                    )
            _refresh_warm_pool(
                stations, now, host_ip=host_public_ip_value
            )
            # [P0 2026-11-14] A global AUTH pause used to stop every
            # non-serving container, which killed stations that were already
            # connected. Per-station AUTH backoff is enough; never stop a
            # container from the supervisor on a global timer.
            if False and now < auth_global_until:
                for sid in scope:
                    if sid in auth_stopped:
                        continue
                    station = stations.get(sid, {})
                    if bool(station.get("model_usable")):
                        continue
                    health = (
                        station.get("health")
                        if isinstance(station.get("health"), dict)
                        else {}
                    )
                    vpn = (
                        station.get("vpn")
                        if isinstance(station.get("vpn"), dict)
                        else {}
                    )
                    text = (
                        f"{health.get('last_error') or ''} "
                        f"{vpn.get('error') or ''}"
                    ).lower()
                    vpn_status = str(station.get("vpn_status") or "")
                    if (
                        vpn_status in ("starting", "connected")
                        and "auth" not in text
                    ):
                        # A manually resumed WireGuard tunnel must be allowed
                        # to settle and prove; only AUTH-retrying containers
                        # are stopped during the account pause.
                        continue
                    # Any non-serving container may keep retrying AUTH inside
                    # its OpenVPN process; stop it until the account cools.
                    container = _station_container(station)
                    if _docker_action("stop", container):
                        auth_stopped.add(sid)
                        _save_auth_stopped(auth_stopped)
                        log(
                            f"station {sid} container stopped "
                            "(global AUTH pause)"
                        )
                        break
            elif auth_stopped:
                resume_sid = _best_resume_station(auth_stopped, stations)
                if resume_sid is None:
                    continue
                sid = resume_sid
                station = stations.get(sid, {})
                container = _station_container(station)
                if _docker_action("start", container):
                    auth_stopped.discard(sid)
                    _save_auth_stopped(auth_stopped)
                    log(
                        f"station {sid} container started "
                        "(AUTH pause over)"
                    )
            if not observe_only:
                _reconcile_registry(stations)
                _clear_stale_pins(stations, protect_s=winner_protect)
            # [P0 2026-11-10] Auth pause globale : ne pas ajouter de binds qui
            # vont échouer et prolonger la cascade AUTH_FAILED. La pause
            # autorise UNE probe : on laisse le plafond effectif passer à 1.
            auth_pause = _auth_pause_remaining(stations)
            if auth_pause > 0 and now - last_auth_log >= 30.0:
                last_auth_log = now
                log(
                    f"auth pause {int(auth_pause)}s — one probe at a time"
                )
            if _auth_recent(stations):
                _refresh_credentials_if_due()
            functional = any(
                bool(station.get("model_usable"))
                for station in stations.values()
            )
            if functional:
                zero_functional_polls = 0
            else:
                zero_functional_polls += 1
            # [2026-11-03] Honest capacity alert: below 2 usable stations the
            # fleet is effectively down even if some tunnels are connected.
            usable_count = sum(
                1 for station in stations.values() if station.get("model_usable")
            )
            if usable_count < 2 and now - last_alert_at >= 300.0:
                last_alert_at = now
                log(
                    f"ALERT client_usable={usable_count}/{len(stations)} (<2) — "
                    f"warm_pool={_warm_spares_count()} — repair active"
                )
            try:
                _sync_fleet_incidents(data, stations, _warm_spares_count())
            except Exception as exc:  # noqa: BLE001
                log(f"fleet incident sync unavailable: {type(exc).__name__}: {exc}")
            total_429 = _total_429()
            exhaustion_due = _exhaustion_due(
                zero_functional_polls, total_429, ex_threshold
            )
            if global_pause_enabled and not paused_until and exhaustion_due:
                paused_until = now + ex_pause
                zero_functional_polls = 0
                reason = f"exhausted_429:{total_429}"
                _write_allocator_state({"paused_until": paused_until, "reason": reason, "recent_429": total_429})
                log(f"{total_429} 429, aucune station usable — pause {int(ex_pause)}s ({reason})")
            elif not global_pause_enabled and exhaustion_due and now - last_exhausted_alert_at >= ex_pause:
                last_exhausted_alert_at = now
                log(f"{total_429} 429, aucune station usable — no global pause (per-station)")
            quota_wait = unmeasurable | {
                sid for sid in scope
                if _quota_wait_for_model(stations.get(sid, {}), free_health)
            }
            broken = [
                sid
                for sid in scope
                if sid in stations
                and sid not in settling
                and sid not in quota_wait
                and _repair_requested(stations[sid])
                and _needs_chain(stations[sid])
                and now - _LAST_CHAIN_AT.get(sid, 0.0)
                >= _CHAIN_REPAIR_GRACE_S
            ]
            forced: set[int] = set()
            try:
                for request in repair_queue.pending():
                    try:
                        sid = int(request.get("station") or 0)
                    except (TypeError, ValueError):
                        continue
                    if sid not in scope:
                        continue
                    if sid not in stations or not _repair_requested(stations[sid]):
                        continue
                    if sid in settling:
                        continue
                    # A pool quota-429 is an explicit request for a fresh IP;
                    # the generic quota wait must not swallow it. A fresh-IP
                    # 429 refusal is scoped to the egress already tried, not
                    # to the whole catalog: the next NordVPN host is a fresh
                    # bucket, so an explicit quota-429 request always joins
                    # the repair lane (in_place_only while fresh-blocked)
                    # instead of being dropped to wait for a reset.
                    if request.get("reason") == "quota-429":
                        pass
                    elif sid in quota_wait or _quota_wait_for_model(
                        stations[sid],
                        free_health,
                        str(request.get("model") or ""),
                    ):
                        continue
                    # [P0 2026-11-10] Demande déjà satisfaite : le modèle
                    # demandé est usable sur cette station. Sans ce garde,
                    # une demande à IP vide re-rotatait une station saine
                    # en boucle (s1 : stopped/started toutes les 10 s).
                    if _repair_request_satisfied(
                        request, stations.get(sid) or {}
                    ):
                        repair_queue.complete(sid)
                        continue
                    # [P0 2026-11-10] Une demande de réparation appartient à
                    # une IP précise. Après une rotation réussie, la demande
                    # de l'ancienne IP est obsolète : la garder forçait le
                    # superviseur à re-rotater une station déjà réparée en
                    # boucle (station 2, ip=87.120.102.58 vs live .119).
                    if _repair_request_is_stale(request, stations.get(sid) or {}):
                        log(
                            f"station {sid} stale repair request "
                            f"ip={request.get('ip')} (live "
                            f"{(stations.get(sid) or {}).get('current_ip')}) — dropped"
                        )
                        repair_queue.complete(sid)
                        continue
                    if (
                        now - _LAST_CHAIN_AT.get(sid, 0.0)
                        < _CHAIN_REPAIR_GRACE_S
                    ):
                        # [optim 2026-12-10] Une ligne par chaîne, pas toutes les
                        # 6 s : ce spam représentait l'essentiel des 5 Mo de log
                        # sans apporter d'information (même état, même grace).
                        _held_key = (sid, round(_LAST_CHAIN_AT.get(sid, 0.0), 3))
                        if held_logged.get(sid) != _held_key:
                            held_logged[sid] = _held_key
                            log(
                                f"station {sid} repair held "
                                f"({int(_CHAIN_REPAIR_GRACE_S)}s chain grace)"
                            )
                        continue
                    forced.add(sid)
                    if sid not in broken:
                        broken.append(sid)
                        log(
                            f"station {sid} repair request: "
                            f"{request.get('reason')} model={request.get('model') or '-'} "
                            f"ip={request.get('ip') or '-'}"
                        )
            except Exception as exc:
                log(f"repair queue read failed: {type(exc).__name__}: {exc}")
            for sid in scope:
                if sid not in broken and _station_recovered(stations.get(sid, {})):
                    try:
                        repair_queue.complete(sid)
                    except Exception:
                        pass
            for sid in list(observe_logged):
                if sid not in broken:
                    observe_logged.pop(sid, None)
            proven_ips = _proven_live_quota_ips(free_health)
            for sid in scope:
                if sid in broken:
                    continue
                station = stations.get(sid, {})
                current_ip = str(station.get("current_ip") or "")
                ledger_dead = _ledger_ip_exhausted(
                    free_health, current_ip, probe_model_list
                )
                duplicate = _ip_shared_with_other(stations, sid, current_ip)
                if (
                    _winner_protected(station, _winner_for(sid))
                    and not ledger_dead
                    and not duplicate
                    and bool(station.get("model_usable"))
                ):
                    continue
                if (
                    _proven_quota_station(station, proven_ips)
                    and not duplicate
                    and bool(station.get("model_usable"))
                ):
                    continue
            for sid in list(broken):
                if sid in forced:
                    # An explicit pool 429 must not be cancelled by a
                    # model_usable flag from another model.
                    continue
                station = stations.get(sid, {})
                current_ip = str(station.get("current_ip") or "")
                ledger_dead = _ledger_ip_exhausted(
                    free_health, current_ip, probe_model_list
                )
                duplicate = _ip_shared_with_other(stations, sid, current_ip)
                if (
                    _winner_protected(station, _winner_for(sid))
                    and not ledger_dead
                    and not duplicate
                    and bool(station.get("model_usable"))
                ):
                    broken.remove(sid)
                    if sid not in protected_logged:
                        protected_logged.add(sid)
                        log(
                            f"station {sid} keeps winner egress "
                            f"{_winner_for(sid).get('ip')} while health probes flap"
                        )
                    continue
                if (
                    _proven_quota_station(station, proven_ips)
                    and not duplicate
                    and bool(station.get("model_usable"))
                ):
                    broken.remove(sid)
                    if sid not in protected_logged:
                        protected_logged.add(sid)
                        log(
                            f"station {sid} keeps proven egress "
                            f"{station.get('current_ip')} (real 200 < 180s)"
                        )

            def _rank(sid: int) -> int:
                return _need_rank(stations.get(sid, {}))

            broken.sort(key=lambda sid: (_LAST_CHAIN_AT.get(sid, 0.0), _rank(sid), sid))
            running: dict[int, bool] = {}
            running_transport: dict[int, str] = {}
            for sid in scope:
                transport, path, pid = _live_lock(sid)
                alive = bool(pid and _pid_alive(pid, "fresh_chain.py"))
                # [P0 2026-11-14] Do not kill a chain because of a global
                # AUTH timer: the per-station backoff below already paces it.
                if False and alive and now < auth_global_until:
                    log(
                        f"station {sid} chain stopped (global AUTH pause)"
                    )
                    _stop_chain(sid, transport, reason="global AUTH pause")
                    alive = False
                # A quota-exhausted current IP never stops a live chain any
                # more: the chain is exactly the mechanism that samples the
                # next catalog host (a fresh bucket). Quota state only
                # forces in_place_only at launch (see _start_chain below);
                # killing the sampler to wait for a reset was the park that
                # left all six stations idle on burned IPs (live 19:23Z).
                if alive and _chain_code_stale(path):
                    elapsed = time.time() - last_code_reload_at.get(sid, 0.0)
                    if elapsed < MAX_CHAIN_AGE_S:
                        if sid not in protected_logged:
                            log(
                                f"station {sid} code reload deferred for "
                                f"{int(MAX_CHAIN_AGE_S - elapsed)}s"
                            )
                    else:
                        log(
                            f"station {sid} chain predates a chain-code update "
                            "- reloading"
                        )
                        alive = not _stop_chain(sid, transport, reason="code reload")
                        if not alive:
                            last_code_reload_at[sid] = time.time()
                # [P0 2026-11-11] Une chaîne qui n'a rien trouvé depuis 20 min
                # monopolise un slot : on la coupe pour rendre la main aux
                # stations down qui attendent. Le compteur d'échecs et le
                # backoff sont traités par le bloc « chain ended » ci-dessous.
                # [6/6] Une chaîne TUÉE pour âge n'a pas échoué : elle était
                # encore en train de balayer le catalogue (6766 candidats,
                # ~3 min par candidat mort). La marquer « failed » imposait
                # le cooldown complet avant relance et laissait la station
                # down sans réparation pendant ce temps. On la relance
                # immédiatement (tranche suivante, le curseur catalogue est
                # persisté par la chaîne) et on ne compte pas d'échec.
                if alive and _chain_expired(path):
                    _expired_was_alive = True
                    log(
                        f"station {sid} chain exceeded {int(MAX_CHAIN_AGE_S)}s "
                        "— releasing repair slot"
                    )
                    alive = not _stop_chain(
                        sid,
                        transport,
                        reason=f"max age {int(MAX_CHAIN_AGE_S)}s",
                    )
                    if alive:
                        expired_relaunch[sid] = time.time()
                    del _expired_was_alive
                running[sid] = alive
                running_transport[sid] = transport
            # A scan flag without a live chain (code reload, crash, early
            # exit) must not block the next scan: it only exempts a station
            # while its chain actually runs.
            refresh_pending.intersection_update(
                {sid for sid, alive in running.items() if alive}
            )
            quota_scan_pending.intersection_update(
                {sid for sid, alive in running.items() if alive}
            )

            # A quota-exhausted IP gets a fresh one, one station per cycle.
            # The free leg is per-IP quota: a new VPN session is a fresh daily
            # bucket. An IP that currently serves a client is never rotated.
            fresh_blocked, blocked_reset = _fresh_ip_quota_blocked(
                free_health, now=time.time()
            )
            if fresh_blocked and blocked_reset != quota_block_logged_until:
                quota_block_logged_until = blocked_reset
                # Diagnostic only now: fresh-IP 429s mean the tried range is
                # refused, not that the catalog is exhausted. The in-place
                # quota scan below keeps sampling other hosts; only a real
                # 200 proves a host works.
                log(
                    "quota: fresh IPs already 429 — catalog scan continues "
                    "(next reset "
                    + time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(blocked_reset))
                    + ")"
                )
            if refresh_enabled and probe_model_list:
                live_reserved = {
                    str(st.get("current_ip") or "").strip()
                    for st in stations.values()
                    if st.get("model_usable")
                    and str(st.get("current_ip") or "").strip()
                }
                primary = probe_model_list[0]
                now_ts = time.time()
                eligible = [
                    sid
                    for sid in scope
                    if sid in stations
                    and sid not in broken
                    and not running.get(sid)
                    and str(stations[sid].get("vpn_status") or "")
                    in ("connected", "degraded")
                    and (
                        not isinstance(stations[sid].get("health"), dict)
                        or str(stations[sid]["health"].get("state") or "")
                        in ("usable", "suspect")
                    )
                    and not _station_primary_available(
                        stations[sid], free_health, primary
                    )
                    # A bucket resetting within 10 min is waited for, not
                    # discarded; rebinding every 30 s replaced IPs just
                    # before their refill.
                    and not (
                        0.0
                        < _ip_reset_at(
                            free_health,
                            str(stations[sid].get("current_ip") or ""),
                            now=now_ts,
                        )
                        - now_ts
                        <= 600.0
                    )
                    and now_ts - refresh_at.get(sid, 0.0) >= refresh_cooldown
                    and _refresh_allowed(
                        str(stations[sid].get("current_ip") or ""),
                        live_reserved,
                    )
                ]
                if eligible:
                    sid = min(eligible)
                    broken.append(sid)
                    refresh_at[sid] = now_ts
                    refresh_pending.add(sid)
                    log(
                        f"{primary}: refreshing station {sid} — "
                        "exhausted IP gets a fresh daily bucket"
                    )

            if time.time() - last_cycle_log >= 60.0:
                last_cycle_log = time.time()
                log(
                    "cycle: broken="
                    f"{sorted(broken)} running="
                    f"{sorted(sid for sid, alive in running.items() if alive)}"
                )
            for sid in scope:
                # A chain that ended while the station is still broken did not
                # find a winner: back off before relaunching (catalog exhaustion
                # must not become a hot loop).
                if previous_running.get(sid) and not running.get(sid) and sid in broken:
                    refresh_pending.discard(sid)
                    if sid in expired_relaunch:
                        # [6/6] Tuée pour âge, pas en échec : pas de cooldown,
                        # pas d'incrément d'échec transport. La relance
                        # immédiate est dans le bloc launch ci-dessous.
                        expired_relaunch.pop(sid, None)
                        continue
                    last_failed_at[sid] = time.time()
                    _TRANSPORT_FAILURES[sid] = _TRANSPORT_FAILURES.get(sid, 0) + 1
                    _used = str(running_transport.get(sid) or "wireguard")
                    if (
                        _TRANSPORT_FAILURES[sid] >= 2
                        and _used.startswith("openvpn")
                        and str(auth_fallback or "").strip()
                    ):
                        _TRANSPORT_OVERRIDE[sid] = str(auth_fallback).strip()
                        log(
                            f"station {sid}: {_TRANSPORT_FAILURES[sid]} failed {_used} "
                            f"chains — switching transport to {_TRANSPORT_OVERRIDE[sid]}"
                        )
                    log(f"station {sid} chain ended without recovery - backoff")

            # Stop a chain only when the station is genuinely serving again (or
            # needs credentials, which no IP rotation can fix).  Treating
            # ``not _needs_chain`` as healthy killed chains during watchdog
            # repair and produced a 20 s stop/start loop.
            for sid in scope:
                station = stations.get(sid, {})
                if running.get(sid) and (
                    _station_recovered(station) or _station_hopeless(station)
                ):
                    since = healthy_since.setdefault(sid, time.time())
                    if _winner_for(sid) or _station_hopeless(station):
                        running[sid] = not _stop_chain(sid, running_transport.get(sid, "wireguard"))
                        if not running[sid]:
                            healthy_since.pop(sid, None)
                        continue
                    if time.time() - since >= winner_grace:
                        running[sid] = not _stop_chain(sid, running_transport.get(sid, "wireguard"))
                        if not running[sid]:
                            healthy_since.pop(sid, None)
                elif sid in broken:
                    healthy_since.pop(sid, None)

            # Persist each winner as soon as the chain proves a 200. Waiting
            # for `station_usable` deadlocked the repair: the manager could
            # not adopt the chain's bind, so the live IP never matched and the
            # pin was never written. The winner is already probe-verified;
            # `_clear_stale_pins` removes it if the tunnel later lands
            # elsewhere.
            for sid in scope:
                winner = _winner_for(sid)
                if not winner:
                    continue
                signature = f"{winner.get('host')}|{winner.get('ip')}"
                # [2026-11-03] Only a fresh winner may be persisted. A winner
                # loaded from an earlier run (no ``winner_at`` or older than
                # 5 min) is stale: persisting it re-pinned stations to dead
                # servers after every supervisor restart.
                winner_ts = float(winner.get("winner_at") or 0.0)
                if not winner_ts or time.time() - winner_ts > 300.0:
                    for _t in TRANSPORTS:
                        _clear_winner(sid, _t)
                    continue
                station = stations.get(sid, {})
                live_ip = str(station.get("current_ip") or "").strip()
                if live_ip and live_ip != str(winner.get("ip") or ""):
                    age = _winner_age_s(winner)
                    if age is not None and age <= winner_protect:
                        # The manager has not reported the new egress yet. Keep
                        # the proven pin instead of destroying it; the
                        # control-API bind adopts it in seconds, whereas the
                        # old code re-bound to a dead server within one poll.
                        if pinned_winner.get(sid) != signature:
                            _persist_pin(sid, winner)
                            pinned_winner[sid] = signature
                        log(
                            f"station {sid} fresh winner {signature} kept "
                            f"{int(age)}s while live={live_ip or '-'} adopts"
                        )
                        continue
                    # The station is already serving from another egress: the
                    # old winner file must not overwrite the live pin.
                    for _t in TRANSPORTS:
                        _clear_winner(sid, _t)
                    continue
                if pinned_winner.get(sid) != signature:
                    _persist_pin(sid, winner)
                    pinned_winner[sid] = signature
                    _TRANSPORT_FAILURES.pop(sid, None)
                    _TRANSPORT_OVERRIDE.pop(sid, None)

            for sid in list(broken):
                winner = _winner_for(sid)
                if not winner:
                    continue
                signature = f"{winner.get('host')}|{winner.get('ip')}"
                if consumed_winner.get(sid) == signature:
                    continue
                station = stations.get(sid, {})
                live_ip = str(station.get("current_ip") or "").strip()
                if (
                    bool(station.get("station_usable"))
                    and live_ip
                    and live_ip != str(winner.get("ip") or "")
                ):
                    # The station is already serving from another egress: the
                    # old winner file must not overwrite the live pin.
                    consumed_winner[sid] = signature
                    continue
                if last_winner.get(sid) != signature:
                    last_winner[sid] = signature
                    winner_at[sid] = time.time()
                elapsed = time.time() - winner_at.get(sid, 0.0)
                # The cooldown protects a winner that is actually bound. If
                # the station is on another IP (or has no IP), the old winner
                # cannot serve it: waiting 5 min just leaves the station down.
                if _winner_cooldown_applies(
                    live_ip,
                    winner,
                    elapsed,
                    cooldown,
                    duplicate=_ip_shared_with_other(stations, sid, live_ip),
                    grace=winner_grace,
                ):
                    broken.remove(sid)
                else:
                    log(
                        f"station {sid} still broken {int(elapsed)}s after winner "
                        f"{signature} — new chain"
                    )
                    consumed_winner[sid] = signature


            # Repair a positively failed path in place before considering a
            # rebind. Quota state is deliberately not part of this decision.
            owns_network_repair = not observe_only and not _manager_repair_enabled()
            if owns_network_repair and auth_pause <= 0:
                held = settling | auth_stopped | {
                    s for s, until in auth_backoff_until.items() if until > now
                }
                _repair_in_place(stations, scope, held, running, last_network_attempt, now=now)

            # Sample the whole catalog while quota is refused: keep chains
            # rotating hostnames in place (control-plane switch, no Docker
            # recreate). A fresh-IP 429 refusal or an exhausted probe bucket
            # is scoped to the current egress; another NordVPN server is a
            # fresh bucket, so the scan continues even when fresh_blocked
            # instead of waiting for the upstream reset while hundreds of
            # hosts stay untested. Paced by QUOTA_SCAN_INTERVAL_S plus the
            # chain failure cooldown below, so AUTH cannot storm.
            if not observe_only and quota_wait:
                now_scan = time.time()
                scanning = set(refresh_pending)
                idle = [
                    sid
                    for sid in quota_wait
                    if _quota_scan_eligible(
                        sid,
                        quota_wait=quota_wait,
                        scanning=scanning,
                        settling=settling,
                        auth_stopped=auth_stopped,
                        running=running,
                        quota_scan_at=quota_scan_at,
                        now=now_scan,
                    )
                    and not _quota_scan_must_skip(
                        stations.get(sid, {}),
                        _winner_for(sid),
                        proven_ips,
                    )
                ]
                for sid in idle[:max_parallel]:
                    quota_scan_at[sid] = now_scan
                    if sid not in broken:
                        broken.append(sid)
                    refresh_pending.add(sid)
                    quota_scan_pending.add(sid)
                    log(f"station {sid} quota scan - sampling catalog in place")

            # Launch remaining repairs subject to the parallel and reserve limits.
            if global_pause_enabled and paused_until and time.time() < paused_until:
                previous_running = dict(running)
                last_mode = mode
                time.sleep(min(poll, max(5.0, paused_until - time.time())))
                continue
            active = sum(1 for sid in scope if running.get(sid))
            active_serving = _active_serving_count(stations, running, scope)
            for sid in broken:
                if running.get(sid) or sid in settling or sid in auth_stopped:
                    continue
                if _station_hopeless(stations[sid]):
                    continue
                if owns_network_repair:
                    network_at = last_network_attempt.get(sid)
                    if network_at is not None and now - network_at < SOCKS_STARTUP_GRACE_S:
                        continue
                    # Allow this station its in-place attempt on a later poll
                    # rather than letting the first slot trigger a rebind.
                    if network_at is None and _network_repair_needed(stations.get(sid, {})):
                        continue
                if observe_only:
                    reason = str(
                        stations.get(sid, {}).get("non_routable_reason")
                        or stations.get(sid, {}).get("vpn_status")
                        or "unusable"
                    )
                    if observe_logged.get(sid) != reason:
                        observe_logged[sid] = reason
                        log(f"observe: station {sid} would repair ({reason})")
                    continue
                # [6/6] Chaîne tuée pour âge maximal : relance immédiate,
                # le cooldown d'échec ne s'applique pas (elle balayait
                # encore le catalogue, elle n'a pas échoué).
                if sid in expired_relaunch:
                    expired_relaunch.pop(sid, None)
                else:
                    failed_ago = time.time() - last_failed_at.get(sid, 0.0)
                    if last_failed_at.get(sid) and failed_ago < failure_cooldown:
                        continue
                # [P0 2026-11-11] Ne jamais prendre la réserve de stations qui
                # servent encore. Un refresh proactif doit laisser >=3 usables ;
                # une réparation d'une station déjà down ne consomme aucune
                # réserve et ne doit donc pas être retenue.
                _station = stations.get(sid, {})
                # Une réparation forcée par l'app (quota-429) ne consomme
                # aucune station servable : la station est déjà morte pour le
                # client. Le garde `_repair_holds` ne doit protéger que les
                # refreshs proactifs, sinon à 1/6 il gèle la seule réparation
                # qui pourrait remonter la flotte.
                _refresh = (
                    bool(_station.get("model_usable")) and sid not in forced
                )
                _usable_now = sum(
                    1
                    for _s in stations.values()
                    if _s.get("model_usable")
                )
                if active >= _effective_max_parallel(
                    stations, max_parallel, auth_pause=auth_pause
                ):
                    break
                if _repair_holds(_usable_now, active_serving, refresh=_refresh):
                    log(
                        f"repair hold: usable={_usable_now} active={active} "
                        f"active_serving={active_serving} refresh={_refresh} "
                        f"station={sid} waits"
                    )
                    continue
                # [P0 2026-11-11] Espacer les démarrages d'un poll (5 s) quand
                # un AUTH_FAILED récent existe. Un stagger de 60 s gelait la
                # réparation à une station par minute : la guard AUTH est
                # désormais bornée et par transport, donc le seul risque réel
                # est le départ simultané de plusieurs chaînes.
                if _auth_recent(stations):
                    _refresh_credentials_if_due()
                auth_gate = _auth_gate(
                    time.time(),
                    # [P0 2026-11-14] Ignore the global AUTH timer here: the
                    # per-station backoff (checked just below) and the 5 s
                    # stagger already prevent an AUTH storm. A global gate
                    # froze every station for minutes at a time.
                    0.0,
                    last_auth_attempt_at,
                    auth_recent=_auth_recent(stations),
                )
                if auth_gate:
                    if time.time() - last_auth_global_log >= 60.0:
                        last_auth_global_log = time.time()
                        log(f"AUTH {auth_gate} — no chain")
                    break
                if auth_backoff_until.get(sid, 0.0) > time.time():
                    continue
                auth_backoff_until.pop(sid, None)
                if (
                    sid in quota_wait
                    and sid not in refresh_pending
                    and sid not in quota_scan_pending
                ):
                    continue
                if (
                    _auth_recent(stations)
                    and time.time() - last_chain_started_at < 1.0
                ):
                    log(
                        "auth stagger hold: next chain in "
                        f"{max(1, int(1 - (time.time() - last_chain_started_at)))}s"
                    )
                    break
                configured_transport = transports.get(str(sid), "wireguard")
                transport = _TRANSPORT_OVERRIDE.get(sid) or _preferred_transport(
                    stations.get(sid, {}), configured_transport, auth_fallback
                )
                # [P0 2026-11-14] OpenVPN AUTH is rate-limited at the account
                # level. In `auto`, the candidate order still starts with
                # openvpn-udp and burns an AUTH failure per host. Force the
                # WireGuard path (no account AUTH) while rejections are fresh.
                if transport == "auto" and _auth_recent(stations):
                    transport = "wireguard"
                if transport != configured_transport:
                    log(
                        f"station {sid} AUTH on {configured_transport} — "
                        f"repair over {transport}"
                    )
                if transport not in TRANSPORTS:
                    transport = "wireguard"
                # Fresh-IP 429s never park a station any more: the launch
                # below stays in_place_only while fresh_blocked, so the
                # chain samples other catalog hosts without a Docker
                # recreate instead of waiting out the reset.
                path, _pid = _lock_state(sid, transport)
                if path.exists():
                    try:
                        path.unlink()
                    except OSError:
                        pass
                _start_chain(
                    sid,
                    rebind_limit,
                    max_candidates,
                    probe_models,
                    transport=transport,
                    # While fresh IPs are refused upstream, every chain is a
                    # catalog scan: never recreate a container for it.
                    in_place_only=sid in quota_scan_pending or fresh_blocked,
                )
                last_chain_started_at = time.time()
                last_auth_attempt_at = last_chain_started_at
                running[sid] = True
                running_transport[sid] = transport
                active += 1
                if _refresh:
                    # La chaîne démarre : elle immobilise cette station serving.
                    active_serving += 1
            last_mode = mode
            previous_running = dict(running)
        except Exception as exc:  # noqa: BLE001
            log(f"supervisor error: {type(exc).__name__}: {exc}")
        time.sleep(poll)


def _reconcile_open_runs(audit, stations: dict[int, dict], running_sids: set[int]) -> int:
    """Close audit runs left open by a supervisor restart.

    If the station is already serving again, the run is a recovery; otherwise
    it is interrupted and the normal need detection will start a new chain.
    A chain that is still alive is left untouched.
    """

    closed = 0
    try:
        runs = audit.open_runs()
    except Exception:
        return 0
    # A supervisor restart can leave more than one open run for a station.
    # Keep only the newest (the one a live chain may own); close the orphans.
    by_station: dict[int, list[dict]] = {}
    for run in runs:
        try:
            sid = int(run.get("station") or 0)
        except (TypeError, ValueError):
            continue
        by_station.setdefault(sid, []).append(run)
    for sid, station_runs in by_station.items():
        station_runs.sort(key=lambda r: float(r.get("started_at") or 0.0))
        for old in station_runs[:-1]:
            try:
                audit.finish_run(old["run_id"], "superseded")
                audit.interrupt_attempts(old["run_id"])
                closed += 1
            except Exception:
                continue
        run = station_runs[-1]
        if sid in running_sids:
            continue
        station = stations.get(sid, {})
        vpn = station.get("vpn") if isinstance(station.get("vpn"), dict) else {}
        host = str(vpn.get("current_host") or "").strip()
        ip = str(station.get("current_ip") or "").strip()
        try:
            if (
                bool(station.get("station_usable"))
                and bool(station.get("model_usable"))
                and ip
            ):
                audit.finish_run(
                    run["run_id"], "recovered", winner_host=host, winner_ip=ip
                )
            else:
                audit.finish_run(run["run_id"], "interrupted")
            audit.interrupt_attempts(run["run_id"])
            closed += 1
        except Exception:
            continue
    return closed


def main() -> None:
    if not _acquire_supervisor_lock():
        log("supervisor already running — exit")
        return
    try:
        try:
            from rotation.infrastructure.db.maintenance import run_once

            _maint = run_once(
                ROOT / "logs" / "registry.db",
                backup_dir=ROOT / "logs" / "backups",
            )
            log(
                "registry maintenance: version=%s integrity=%s backup=%s"
                % (
                    _maint.get("version"),
                    _maint.get("integrity_ok"),
                    _maint.get("backup"),
                )
            )
        except Exception as exc:
            log(f"registry maintenance failed (continuing): {exc}")
        try:
            from free.scan_audit import ScanAudit

            audit = ScanAudit()
            try:
                stale = audit.reconcile_stale()
                data = _status()
                stations = {
                    int(s.get("station") or 0): s
                    for s in data.get("stations", [])
                    if isinstance(s, dict)
                }
                running_sids: set[int] = set()
                for sid in _scope():
                    _transport, _path, pid = _live_lock(sid)
                    if pid and _pid_alive(pid):
                        running_sids.add(sid)
                reconciled = _reconcile_open_runs(audit, stations, running_sids)
            finally:
                audit.close()
            if stale or reconciled:
                log(
                    f"scan audit: {stale} stale run(s) closed, "
                    f"{reconciled} open run(s) reconciled"
                )
        except Exception:
            pass
        _supervise()
    finally:
        _release_supervisor_lock()


if __name__ == "__main__":
    main()
