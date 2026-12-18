"""
VPN Manager for OpenCode Proxy — gluetun / compose-managed only.

The VPN tunnel is a docker-compose service (vpn-gluetun, container
"opencode-vpn") that survives proxy restarts. Each station owns ONE
service: station N = vpn-gluetun-N (ports 1079+N/8887+N, stations 2+
only when resolved ip_rotation.station_count >= N). This manager never
STOPS containers on shutdown (the tunnel survives proxy restarts) —
only the hot-reload downscale calls stop_container() — but it DOES
bring the service up at startup (and on auto-connect / rotation) via
`docker compose up -d <compose_service>`; it also:

proxy_mode:
  - "vpn": free model requests are routed via socks5://127.0.0.1:<port>
  - "direct": no proxy

[Phase 6 refonte — chantier 3] Domicile CANONIQUE (déplacement pur depuis
``vpn_manager.py`` — contenu identique à l'octet près, sauf les 3
ajustements marqués [Phase 6] ci-dessous, tous à comportement identique) :
``vpn_manager.py`` reste un shim de re-export jusqu'à la Phase 9 (et 2
versions au-delà, plan §10) ; le nouveau code importe ``vpn.manager``.
La découpe fine stations/compose/watchdog/geo reste en follow-up.
"""

# ruff: noqa: S607 — commandes CLI (docker/tasklist) résolues via le PATH de l'hôte
import asyncio
import json
import logging
import math
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # annotation seule — pas d'import runtime (déjà injecté en paramètre)
    pass

# [plan v10 §14.1.9] Sérialise le read-modify-write du .env entre managers
# concurrents (hot-reload vs auto-flip hétérogène). La section critique est
# 100% synchrone (file I/O, aucun await) → threading.Lock suffit.
# [plan 05/09 §1.1] Throttle AUTH inter-stations — NordVPN rate-limited
# les rafales (6 AUTH en <2s depuis la même IP résidentielle → AUTH_FAILED
# en cascade, 476 occurrences). Voir vpn.auth (extraction Phase4) :
# 2 connexions simultanées, 12s inter-stations / 30s même station,
# cooldown global 120s après 3 AUTH_FAILED consécutifs.
# [audit-2026-10-24 Phase4] noms historiques ré-exportés pour compat
# (tests + appelants patchent vpn.manager._auth_gate).
import contextlib
import random as random
import shutil as shutil
from typing import Any as Any

import shared_state as shared_state
from core.testing import under_test as under_test
from station_repair import (
    PARK as PARK,
)
from station_repair import (
    PIN_LAST_GOOD as PIN_LAST_GOOD,
)
from station_repair import (
    RECREATE as RECREATE,
)
from station_repair import (
    RESTART as RESTART,
)
from station_repair import (
    STACK as STACK,
)
from station_repair import (
    STOP as STOP,
)
from station_repair import (
    GlobalAuthGuard,
)
from station_repair import (
    RepairPolicy as RepairPolicy,
)
from station_repair import (
    RepairState as RepairState,
)
from vpn.activity_mixin import VpnActivityMixin
from vpn.auth import (
    _AUTH_FAIL_TIMES,  # noqa: F401 — réexporté (consommé par vpn_manager.__all__)
    _AUTH_LAST_BY_STATION,  # noqa: F401 — réexporté (compat tests)
    _AUTH_THROTTLE_LOCK,  # noqa: F401 — réexporté (consommé par vpn_manager.__all__)
)
from vpn.auth import (
    _auth_connect_done as _auth_connect_done,
)
from vpn.auth import (
    _auth_cooldown_remaining as _auth_cooldown_remaining,
)
from vpn.auth import (
    _auth_gate as _auth_gate,
)
from vpn.auth import (
    _auth_record_failure as _auth_record_failure,
)
from vpn.auth import (
    _auth_session_closed as _auth_session_closed,
)
from vpn.auth_mixin import VpnAuthMixin
from vpn.auto_flip_mixin import VpnAutoFlipMixin
from vpn.compose_layout import required_control_plane_overlay as required_control_plane_overlay
from vpn.config_mixin import VpnConfigMixin
from vpn.core_mixin import VpnCoreMixin
from vpn.country_mixin import VpnCountryMixin
from vpn.docker_control_mixin import VpnDockerControlMixin
from vpn.health_mixin import VpnHealthMixin
from vpn.lifecycle_mixin import VpnLifecycleMixin
from vpn.probe_mixin import EgressProbeMixin
from vpn.reconcile import reconcile_orphan_containers as reconcile_orphan_containers
from vpn.server_catalog_mixin import VpnServerCatalogMixin
from vpn.stack_mixin import StackLifecycleMixin
from vpn.state_mixin import VpnStateMixin
from vpn.update_mixin import VpnUpdateMixin
from vpn.watchdog_decision_mixin import VpnWatchdogDecisionMixin
from vpn.watchdog_loop_mixin import VpnWatchdogLoopMixin

# [P0.5] Blacklist de hosts partagée par TOUTES les stations du process.
# Les managers sont recréés (rotation/watchdog) et chacun avait son propre
# `_failed_hosts` : le même serveur NordVPN était donc re-tenté en boucle
# (« failure #1 » toutes les ~40 s) au lieu d'être évité globalement.
_GLOBAL_FAILED_HOSTS: dict[str, dict] = {}

# [2026-11-03 any-country] hostname -> country memo for the dashboard.
# The persisted current_country is the PIN, not the live egress; the
# hostname is the only runtime signal that survives a pin change. Filled
# lazily from logs/ip_registry.db (servers table), never on the hot path.
_COUNTRY_BY_HOST_CACHE: dict[str, str | None] = {}

# [plan v10 §14.1.9] Sérialise le read-modify-write du .env entre managers
# concurrents (hot-reload vs auto-flip hétérogène). La section critique est
# 100% synchrone (file I/O, aucun await) → threading.Lock suffit.
_ENV_RW_LOCK = threading.Lock()

# [audit 2026-10-30] Serialize stack flips across managers. Two concurrent
# global flips used to race (each recomputes the target services and launches
# its own compose recreate). Keyed by running loop so pytest's multiple
# asyncio.run() loops never share a bound lock.
_STACK_FLIP_LOCKS: dict[int, asyncio.Lock] = {}


# [P2] Garde auth globale au PROCESS : deux stations qui échouent dans la
# même fenêtre ne doivent pas lancer deux probes AUTH. Les managers sont
# recréés (rotation/downscale) mais la garde survit — c'est le compte
# NordVPN qui est partagé, pas l'instance.
_STATION_AUTH_GUARD = GlobalAuthGuard()


def _stack_flip_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _STACK_FLIP_LOCKS.get(id(loop))
    if lock is None:
        lock = asyncio.Lock()
        _STACK_FLIP_LOCKS[id(loop)] = lock
    return lock

# Scalaires (_AUTH_IN_FLIGHT, _AUTH_LAST_CONNECT_AT, ...) : ne PAS les
# ré-importer ici (un import figerait une copie — ils sont rebindés via
# `global` dans vpn.auth). Y accéder via vpn.auth ou les fonctions.


# ── Docker Desktop auto-launch (Windows) ───────────────────────────────
# If Docker Desktop is not running, `docker ps` fails with "error during connect".
# On Windows, the proxy must auto-launch it (user request) — otherwise 5 stations
# stay `disconnected` after a reboot. Fail-soft: if launch fails, the caller logs
# and continues (watchdog will retry).
#
# [docker-autostart 2026-10-07] le latch one-shot historique
# (_DOCKER_DESKTOP_LAUNCHED) ne relançait qu'au boot : si Docker quittait
# APRÈS (veille, quit manuel), plus aucune relance jusqu'au restart du
# proxy. Remplacé par un cooldown temporel : une relance reste possible à
# tout moment, au plus 1 fois par _DOCKER_AUTOSTART_COOLDOWN_S.
_DOCKER_LAST_LAUNCH_AT = 0.0  # monotonic ; 0.0 = jamais tenté
_DOCKER_LAUNCH_IN_PROGRESS = False
# Dernière sonde daemon connue (pour /api/vpn-status + message 503 explicite).
_DOCKER_DAEMON_REACHABLE: bool | None = None
_DOCKER_DAEMON_CHECKED_AT = 0.0  # monotonic
# Configurables via configure_docker_autostart() (lus depuis ip_rotation).
_DOCKER_AUTOSTART_ENABLED = sys.platform == "win32"
_DOCKER_AUTOSTART_COOLDOWN_S = 600.0

# Sous-chaînes (lowercase) caractéristiques d'un daemon injoignable.
# Surtout PAS d'AUTH_FAILED/gluetun ici : un refus NordVPN (rate-limit
# côté compte) ne doit jamais déclencher une relance Docker.
_DAEMON_DOWN_MARKERS = (
    "failed to connect to the docker api",
    "cannot connect to the docker daemon",
    "error during connect",
    "is the docker daemon running",
    "dockerdesktoplinuxengine",
    "npipe",
    "//./pipe/docker",
    "le fichier spécifié est introuvable",
    "the system cannot find the file specified",
)


def configure_docker_autostart(enabled: bool | None = None, cooldown_s: float | None = None) -> None:
    """Règle l'auto-relance Docker (appelée par VPNManager.__init__ depuis ip_rotation)."""
    global _DOCKER_AUTOSTART_ENABLED, _DOCKER_AUTOSTART_COOLDOWN_S
    if enabled is not None:
        _DOCKER_AUTOSTART_ENABLED = bool(enabled)
    if cooldown_s is not None:
        with contextlib.suppress(TypeError, ValueError):
            _DOCKER_AUTOSTART_COOLDOWN_S = min(3600.0, max(60.0, float(cooldown_s)))


def is_daemon_unreachable_error(exc: BaseException | None) -> bool:
    """True si l'exception vient d'un daemon docker injoignable (pas d'un VPN)."""
    try:
        txt = str(exc or "").lower()
    except Exception:
        return False
    if not txt:
        return False
    return any(m in txt for m in _DAEMON_DOWN_MARKERS)


def docker_daemon_status() -> dict:
    """État daemon connu (sans sonde — lecture seule, safe pour l'API)."""
    try:
        now = time.monotonic()
    except Exception:
        now = 0.0
    return {
        "reachable": _DOCKER_DAEMON_REACHABLE,
        "checked_at_age_s": round(now - _DOCKER_DAEMON_CHECKED_AT, 1) if _DOCKER_DAEMON_CHECKED_AT else None,
        "autostart_enabled": bool(_DOCKER_AUTOSTART_ENABLED),
        "autostart_in_progress": bool(_DOCKER_LAUNCH_IN_PROGRESS),
        "last_launch_age_s": round(now - _DOCKER_LAST_LAUNCH_AT, 1) if _DOCKER_LAST_LAUNCH_AT else None,
        "cooldown_s": _DOCKER_AUTOSTART_COOLDOWN_S,
    }


def _note_daemon_reachable(ok: bool) -> None:
    global _DOCKER_DAEMON_REACHABLE, _DOCKER_DAEMON_CHECKED_AT
    _DOCKER_DAEMON_REACHABLE = bool(ok)
    with contextlib.suppress(Exception):
        _DOCKER_DAEMON_CHECKED_AT = time.monotonic()


def _docker_desktop_process_running() -> bool:
    """True when Docker Desktop.exe is already alive.

    Launching the GUI executable a second time does not start a new process:
    the running backend treats it as a "show dashboard" signal and brings the
    window to the foreground. That is the popup we must avoid.
    """
    if sys.platform != "win32":
        return False
    try:
        r = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq Docker Desktop.exe", "/NH"],  # platform-audit: allow Windows adapter debt
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        return "docker desktop.exe" in (r.stdout or "").lower()  # platform-audit: allow Windows adapter debt
    except Exception:
        return False


def _disable_docker_desktop_ui_on_startup() -> None:
    """Keep the Docker dashboard closed when we auto-start Desktop.

    ``OpenUIOnStartupDisabled`` is the settings-store key Docker Desktop
    itself uses for "Open Docker Dashboard at startup". Best effort: an
    unreadable/absent settings file must never break the autostart.
    """
    if sys.platform != "win32":
        return
    with contextlib.suppress(Exception):
        path = os.path.join(os.path.expandvars(r"%APPDATA%"), "Docker", "settings-store.json")
        if not os.path.exists(path):
            return
        data: dict = {}
        with open(path, encoding="utf-8") as handle:
            loaded = json.load(handle)
        if isinstance(loaded, dict):
            data = loaded
        if data.get("OpenUIOnStartupDisabled") is True:
            return
        data["OpenUIOnStartupDisabled"] = True
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
            handle.write("\n")
        os.replace(tmp, path)


def _start_docker_desktop(exe: str | None) -> bool:
    """Start Docker Desktop without opening its dashboard window.

    The ``docker desktop start`` CLI brings the engine up silently. The GUI
    executable is only a fallback for installs without that CLI, and only
    when Desktop is not already running (otherwise it just pops the window).
    """
    _disable_docker_desktop_ui_on_startup()
    with contextlib.suppress(Exception):
        r = subprocess.run(
            ["docker", "desktop", "start", "--detach"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=30,
            creationflags=CREATE_NO_WINDOW,
        )
        if r.returncode == 0:
            return True
    if _docker_desktop_process_running():
        return True
    if not exe:
        return False
    try:
        subprocess.Popen(  # noqa: S603
            [exe],
            creationflags=CREATE_NO_WINDOW,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except Exception as e:
        logging.getLogger("vpn_manager").warning("[docker] failed to launch Desktop %s: %s", exe, e)
        return False


async def _docker_autostart_worker(reason: str, timeout: int) -> None:
    """Corps de la relance background (flag in_progress garantie par l'appelant)."""
    global _DOCKER_LAUNCH_IN_PROGRESS
    try:
        ok = await ensure_docker_running(timeout=timeout)
        logger.info("[docker] autostart %s (%s)", "OK" if ok else "FAILED", reason)
    except Exception as e:
        logger.warning("[docker] autostart crashed (%s): %s", reason, e)
    finally:
        _DOCKER_LAUNCH_IN_PROGRESS = False


def request_docker_autostart(reason: str = "", timeout: int = 120) -> str:
    """Demande NON BLOQUANTE une relance Docker Desktop (depuis le watchdog).

    Retourne "started" | "in_progress" | "cooldown" | "disabled" |
    "non_windows" | "no_loop". Seul "started" mérite un log warning —
    les autres cas sont le fonctionnement normal anti-boucle.
    """
    global _DOCKER_LAUNCH_IN_PROGRESS
    if sys.platform != "win32":
        return "non_windows"
    if not _DOCKER_AUTOSTART_ENABLED:
        return "disabled"
    if _DOCKER_LAUNCH_IN_PROGRESS:
        return "in_progress"
    try:
        now = time.monotonic()
    except Exception:
        now = 0.0
    if _DOCKER_LAST_LAUNCH_AT and (now - _DOCKER_LAST_LAUNCH_AT) < _DOCKER_AUTOSTART_COOLDOWN_S:
        return "cooldown"
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return "no_loop"
    _DOCKER_LAUNCH_IN_PROGRESS = True
    loop.create_task(_docker_autostart_worker(reason or "watchdog", timeout))
    return "started"


async def ensure_docker_running(timeout: int = 60) -> bool:
    """Ensure the Docker daemon is reachable; on Windows auto-launch Desktop if needed.

    Returns True if `docker ps` succeeds within `timeout` seconds, False otherwise.
    Launch is best-effort: if Docker Desktop is not installed or fails to start,
    the caller should log and continue (watchdog will retry).

    [docker-autostart 2026-10-07] relance limitée à 1 fois par
    _DOCKER_AUTOSTART_COOLDOWN_S (cooldown temporel, pas de latch
    one-shot) : un appel dans le cooldown attend seulement que le
    daemon devienne joignable (relance déjà en cours).
    """
    global _DOCKER_LAST_LAUNCH_AT
    # Quick probe: is daemon already reachable?
    with contextlib.suppress(Exception):
        r = await asyncio.to_thread(
            subprocess.run,
            ["docker", "ps"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        if r.returncode == 0:
            _note_daemon_reachable(True)
            return True
    if sys.platform != "win32":
        _note_daemon_reachable(False)
        return False
    # Windows: relance récente (< cooldown) → ne pas spammer Desktop,
    # attendre seulement qu'il devienne joignable.
    try:
        _now = time.monotonic()
    except Exception:
        _now = 0.0
    if _DOCKER_LAST_LAUNCH_AT and (_now - _DOCKER_LAST_LAUNCH_AT) < _DOCKER_AUTOSTART_COOLDOWN_S:
        # Already tried once this process — don't loop forever, just wait a bit
        for _ in range(timeout // 2):
            await asyncio.sleep(2)
            with contextlib.suppress(Exception):
                r = await asyncio.to_thread(
                    subprocess.run,
                    ["docker", "ps"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    creationflags=CREATE_NO_WINDOW,
                )
                if r.returncode == 0:
                    _note_daemon_reachable(True)
                    return True
        _note_daemon_reachable(False)
        return False
    # Common install paths
    candidates = [
        r"C:\Program Files\Docker\Docker\Docker Desktop.exe",  # platform-audit: allow Windows adapter debt
        r"C:\Program Files\Docker\Docker\resources\bin\docker.exe",  # platform-audit: allow Windows adapter debt
        os.path.expandvars(
            r"%ProgramFiles%\Docker\Docker\Docker Desktop.exe"  # platform-audit: allow Windows adapter debt
        ),
        os.path.expandvars(r"%LocalAppData%\Docker\Docker Desktop.exe"),  # platform-audit: allow Windows adapter debt
    ]
    exe = None
    for p in candidates:
        try:
            if (
                p
                and os.path.exists(p)
                and p.lower().endswith("docker desktop.exe")  # platform-audit: allow Windows adapter debt
            ):
                exe = p
                break
        except Exception:  # noqa: S112
            continue
    # CLI first (silent engine start); GUI only as a last resort, and never
    # while Desktop already runs (a second GUI launch pops its dashboard).
    launched = await asyncio.to_thread(_start_docker_desktop, exe)
    if not launched:
        logging.getLogger("vpn_manager").warning(
            "[docker] failed to launch Desktop %s", exe or "Docker Desktop"
        )
        with contextlib.suppress(Exception):
            _DOCKER_LAST_LAUNCH_AT = time.monotonic()
        _note_daemon_reachable(False)
        return False
    with contextlib.suppress(Exception):
        _DOCKER_LAST_LAUNCH_AT = time.monotonic()
    # Wait for daemon to become reachable
    for _ in range(timeout // 2):
        await asyncio.sleep(2)
        with contextlib.suppress(Exception):
            r = await asyncio.to_thread(
                subprocess.run,
                ["docker", "ps"],
                capture_output=True,
                text=True,
                timeout=5,
                creationflags=CREATE_NO_WINDOW,
            )
            if r.returncode == 0:
                logging.getLogger("vpn_manager").info("[docker] daemon reachable after Desktop launch")
                _note_daemon_reachable(True)
                return True
    logging.getLogger("vpn_manager").warning("[docker] daemon still not reachable after %ds", timeout)
    _note_daemon_reachable(False)
    return False


# Cross-module registry of active VPN managers ([plan 18/08 §1]): set by
# opencode.py's lifespan / _apply_station_count, read by _apply_stack to
# scope a stack flip to the currently configured stations. shared_state est
# un module de données pur (aucun import) — l'import en tête ne crée aucun
# cycle (fix E402 v10).

# [Phase 6] nom de logger FIGÉ à "vpn_manager" (5 sites getLogger(__name__)
# → littéral) : opencode attache ce logger à debug.log (attach_module_logger,
# filet G7 anti-silence) — __name__ vaudrait ici "vpn.manager" et les
# enregistrements ne seraient plus routés.
logger = logging.getLogger("vpn_manager")

# Windows: hide console windows for subprocess calls
CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

# Project root
# [Phase 6] ancré RACINE repo (ce fichier vit dans vpn/ — un niveau plus bas
# que l'original) : SANS ce parent supplémentaire, logs/vpn_state*.json,
# vpn_configs/credentials.txt et le lock file partiraient dans vpn/.
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ── Identity profiles: TLS carriers (curl_cffi presets) ────────

# Stable desktop TLS carriers of curl_cffi (pinned: see requirements.txt).
# WARNING: Session(impersonate=...) instantiation does
# NOT validate the target — an unknown target only raises ImpersonateError
# ("Impersonating X is not supported") at request time, so every entry here
# must exist in curl_cffi's NATIVE_TARGET_NAMES or its FingerprintManager
# (see tests/test_impersonate_support.py). Alpha (chrome133a), mobile,
# android, iOS, tor and generic variants are excluded. NOTE: "safari18_4"
# is deliberately absent — curl_cffi >= 0.15 only ships "safari184" (same
# TLS carrier); the underscore alias raises ImpersonateError on every
# request (503 "no usable VPN station/tunnel").
_KNOWN_IMPERSONATIONS = frozenset(
    {
        "chrome99",
        "chrome100",
        "chrome101",
        "chrome104",
        "chrome107",
        "chrome110",
        "chrome116",
        "chrome119",
        "chrome120",
        "chrome123",
        "chrome124",
        "chrome131",
        "chrome136",
        "chrome142",
        "edge99",
        "edge101",
        "firefox133",
        "firefox135",
        "firefox144",
        "safari153",
        "safari155",
        "safari15_3",
        "safari15_5",
        "safari170",
        "safari17_0",
        "safari180",
        "safari184",
        "safari18_0",
        "safari260",
        "safari2601",
    }
)

_DEFAULT_IDENTITY_PROFILE: dict = {"impersonate": "chrome131", "user_agent": None, "extra_headers": {}}


# ── Identity profiles: official OpenCode client, not browser ───────────────
#
# [2026-10-25] Les profils « navigateur » (UA Chrome/Firefox/Safari +
# sec-ch-ua/Accept-Language) ne passent pas la gateway : le client officiel
# émet un UA `opencode/<channel>/<version>/<client>` et AUCUN en-tête
# navigateur. Le champ `impersonate` ne décrit donc plus une face HTTP : il
# ne sert que de PORTEUR TLS curl_cffi, remplacé au fil par la fingerprint
# Bun officielle (`opencode._free_fp_override`). L'identité réelle (version,
# client, ses_/msg_/project) vient du vault par IP pour la jambe free, et du
# wire v2 pour la jambe payée/geo.
OFFICIAL_CLIENT_NAMES = ("cli", "desktop")
OFFICIAL_CHANNEL = "prod"
# [audit 2026-10-30] Version du client desktop officiel installé sur cette
# machine (`resources/opencode-cli.exe --version` → opencode v2.2.2). Le
# format UA v2 est dérivé du code officiel (`opencode/<channel>/<version>/<client>`).
OFFICIAL_VERSION = "2.2.2"
_OFFICIAL_UA_BY_CLIENT = {
    name: f"opencode/{OFFICIAL_CHANNEL}/{OFFICIAL_VERSION}/{name}" for name in OFFICIAL_CLIENT_NAMES
}
# En-têtes de l'ancienne face navigateur : jamais émis, même si un profil
# legacy les porte encore en config.
_BROWSER_HEADER_NAMES = frozenset(
    {
        "accept-language",
        "cookie",
        "dnt",
        "origin",
        "referer",
        "sec-ch-ua",
        "sec-ch-ua-arch",
        "sec-ch-ua-bitness",
        "sec-ch-ua-full-version",
        "sec-ch-ua-full-version-list",
        "sec-ch-ua-mobile",
        "sec-ch-ua-model",
        "sec-ch-ua-platform",
        "sec-ch-ua-platform-version",
        "sec-ch-ua-wow64",
        "sec-fetch-dest",
        "sec-fetch-mode",
        "sec-fetch-site",
        "sec-fetch-user",
        "upgrade-insecure-requests",
        "user-agent",
    }
)


def _official_ua_for_client(client: str) -> str:
    """UA officiel v2 pour un nom de client (`cli` par défaut)."""
    name = (client or "").strip().lower()
    return _OFFICIAL_UA_BY_CLIENT.get(name, _OFFICIAL_UA_BY_CLIENT["cli"])


def _looks_like_browser_ua(ua: str) -> bool:
    return (ua or "").strip().startswith("Mozilla/")


def _sanitize_extra_headers(extra) -> dict:
    """Retire les en-têtes navigateur d'un profil legacy, garde le reste."""
    if not isinstance(extra, dict):
        return {}
    return {
        k: v for k, v in extra.items() if str(k).strip().lower() not in _BROWSER_HEADER_NAMES
    }


def _normalize_identity_profiles(profiles) -> list[dict]:
    """Validate user-supplied identity profiles.

    Format officiel : {"client": "cli"|"desktop", "impersonate": <porteur TLS>,
    "extra_headers": dict}. ``client`` dérive l'UA officiel v2
    (`opencode/prod/<version>/<client>`) ; ``impersonate`` est optionnel
    (porteur curl_cffi, chrome131 par défaut).

    Format legacy accepté : {"impersonate": ..., "user_agent": ...,
    "extra_headers": ...}. Un UA navigateur est ignoré et les en-têtes
    navigateur (sec-ch-ua, Accept-Language, Cookie…) sont retirés : jamais
    de face navigateur. Jamais de liste vide — repli sur le seed chrome131
    (porteur TLS, UA officiel posé par la couche wire).
    """
    result = []
    if isinstance(profiles, list):
        for p in profiles:
            if not isinstance(p, dict):
                logger.warning("[identity] skipping invalid profile (not a dict): %r", p)
                continue
            client = str(p.get("client", "")).strip().lower()
            imp = str(p.get("impersonate", "")).strip()
            if not client and not imp:
                logger.warning("[identity] skipping profile without client/impersonate: %r", p)
                continue
            if client and client not in OFFICIAL_CLIENT_NAMES:
                logger.warning("[identity] skipping unknown official client %r", client)
                continue
            imp = imp or _DEFAULT_IDENTITY_PROFILE["impersonate"]
            if imp not in _KNOWN_IMPERSONATIONS:
                logger.warning("[identity] skipping unknown impersonation target %r", imp)
                continue
            ua: str | None
            if client:
                ua = _official_ua_for_client(client)
            else:
                ua = p.get("user_agent")
                if isinstance(ua, str) and ua.strip() and _looks_like_browser_ua(ua):
                    logger.warning("[identity] browser UA discarded (old profile format): %r", ua[:80])
                    ua = None
            extra = _sanitize_extra_headers(p.get("extra_headers"))
            result.append(
                {
                    "impersonate": imp,
                    "user_agent": ua if isinstance(ua, str) and ua.strip() else None,
                    "extra_headers": extra,
                }
            )
    if not result:
        logger.warning(
            "[identity] no valid profiles — using default %r",
            _DEFAULT_IDENTITY_PROFILE["impersonate"],
        )
        result = [dict(_DEFAULT_IDENTITY_PROFILE)]
    return result


def _headers_key(headers: dict) -> tuple:
    """Hashable, order-insensitive key for an extra_headers dict."""
    return tuple(sorted((str(k).lower(), str(v)) for k, v in (headers or {}).items()))


def _build_identity_pool(profiles, diversity: bool, max_profiles: int) -> list[dict]:
    """Expand the seed into the official-client identity pool.

    diversity=False (default, backward compatible): returns the normalized
    explicit profiles untouched.

    diversity=True: the official client face is the only valid face, so the
    pool is the client-name grid (``cli``/``desktop`` → official v2 UA), plus
    any explicit profile that carries its own UA/headers. The old cartesian
    grid of browser UAs × sec-ch-ua × Accept-Language is gone: those requests
    are rejected upstream and only multiplied useless TLS sessions. Per-IP
    diversity (version/project/ses_) is provided by ``free.identities`` for
    the free leg, not by this pool.
    """
    base = _normalize_identity_profiles(profiles)
    if not diversity:
        return base
    # A plain carrier seed (UA None, no extras) is replaced by the official
    # client grid; explicit profiles are preserved and followed by the grid.
    keep_base = any(p.get("user_agent") or p.get("extra_headers") for p in base)
    pool: list[dict[str, Any]] = list(base) if keep_base else []
    seen = {(p["impersonate"], p["user_agent"], _headers_key(p["extra_headers"])) for p in pool}
    for ua in _OFFICIAL_UA_BY_CLIENT.values():
        profile: dict[str, Any] = {"impersonate": "chrome131", "user_agent": ua, "extra_headers": {}}
        key = (profile["impersonate"], profile["user_agent"], _headers_key(profile["extra_headers"]))
        if key in seen:
            continue
        seen.add(key)
        pool.append(profile)
    pool.sort(
        key=lambda p: (
            p["impersonate"],
            p.get("user_agent") or "",
            str(sorted((k.lower(), v) for k, v in p["extra_headers"].items())),
        )
    )
    if len(pool) > max_profiles:
        pool = pool[:max_profiles]
    logger.info("[identity] pool: %d profiles (diversity=%s, cap=%d)", len(pool), diversity, max_profiles)
    return pool


# ── State Machine ──────────────────────────────────────────────


class VPNState:
    """Valid VPN connection states and transitions."""

    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    DEGRADED = "degraded"
    DISCONNECTING = "disconnecting"
    ERROR = "error"

    # Valid transitions: from_state -> set of allowed to_states
    TRANSITIONS = {
        DISCONNECTED: {CONNECTING, ERROR, DEGRADED},
        CONNECTING: {CONNECTED, DEGRADED, DISCONNECTING, ERROR, DISCONNECTED},
        CONNECTED: {CONNECTING, DEGRADED, DISCONNECTING, ERROR},
        DEGRADED: {CONNECTING, CONNECTED, DISCONNECTING, ERROR, DISCONNECTED},
        DISCONNECTING: {DISCONNECTED, ERROR},
        ERROR: {DISCONNECTED, CONNECTING, DEGRADED},
    }

    @classmethod
    def can_transition(cls, from_state: str, to_state: str) -> bool:
        return to_state in cls.TRANSITIONS.get(from_state, set())

    @classmethod
    def is_up(cls, status: str) -> bool:
        """Routable states: connected (full) + degraded (tunnel up, warning).

        [graceful-aurora] Central helper — tous les filtres routabilité
        doivent passer par ici au lieu de ``== "connected"``."""
        return status in (cls.CONNECTED, cls.DEGRADED)

    @classmethod
    def is_routable(cls, status: str) -> bool:
        return cls.is_up(status)


# ── Circuit Breaker ────────────────────────────────────────────


class CircuitBreaker:
    """Per-server circuit breaker: tracks consecutive failures.

    States: closed (normal) -> open (failing, skip server) -> half-open (testing)
    """

    def __init__(self, failure_threshold: int = 3, recovery_time: float = 300.0):
        """
        Args:
            failure_threshold: consecutive failures before opening circuit
            recovery_time: seconds to wait before trying again (half-open)
        """
        self._failure_threshold = failure_threshold
        self._recovery_time = recovery_time
        self._servers: dict[str, dict] = {}  # server_name -> {failures, opened_at, state}
        # [plan v10 §14.1.11] sonde half-open UNIQUE : sans ce garde, toutes
        # les coroutines qui arrivent pendant la fenêtre de recovery passent
        # (thundering herd sur un endpoint malade à chaque recovery).
        self._half_open_probe: set[str] = set()

    def record_success(self, server_name: str):
        """Record a successful connection — reset failure count."""
        self._servers[server_name] = {"failures": 0, "opened_at": 0, "state": "closed"}
        self._half_open_probe.discard(server_name)

    def record_failure(self, server_name: str):
        """Record a failed connection — increment count, open if threshold reached.

        [§14.1.11] une sonde half-open qui échoue RE-OUVRE immédiatement
        (sinon les appelants suivants repassaient tous jusqu'au threshold)."""
        info = self._servers.get(server_name, {"failures": 0, "opened_at": 0, "state": "closed"})
        was_half_open = info.get("state") == "half-open"
        was_open = info.get("state") == "open"
        info["failures"] += 1
        if was_half_open or info["failures"] >= self._failure_threshold:
            info["state"] = "open"
            info["opened_at"] = time.monotonic()
            # [plan 30/08 Lot A6] UNE ligne de log par transition : tant que le
            # breaker RESTE open, les échecs suivants incrémentent le compteur
            # en silence (plus de rafale de warnings pendant la fenêtre de
            # recovery — l'alerte est déjà émise à l'ouverture).
            if not was_open:
                logger.warning(
                    "[circuit-breaker] server %s OPEN after %d failures%s",
                    server_name,
                    info["failures"],
                    " (sonde half-open échouée — re-open immédiat)" if was_half_open else "",
                )
        self._servers[server_name] = info
        self._half_open_probe.discard(server_name)

    def is_available(self, server_name: str) -> bool:
        """Check if a server is available (circuit closed or half-open ready).

        [§14.1.11] half-open = UNE seule sonde en vol ; les appelants suivants
        reçoivent False jusqu'au verdict (success/failure) de la sonde."""
        info = self._servers.get(server_name)
        if not info or info["state"] == "closed":
            return True
        if info["state"] == "open":
            # Check if recovery time has passed -> half-open
            if time.monotonic() - info["opened_at"] >= self._recovery_time:
                if server_name in self._half_open_probe:
                    return False  # une sonde est déjà en cours
                info["state"] = "half-open"
                self._half_open_probe.add(server_name)
                logger.info("[circuit-breaker] server %s -> half-open (testing, sonde unique)", server_name)
                return True
            return False
        # half-open: la sonde unique détient le volant — tout autre appelant
        # attend le verdict (record_success→closed / record_failure→open).
        return False

    def get_status(self) -> dict:
        """Return status of all tracked servers."""
        return {name: {"failures": info["failures"], "state": info["state"]} for name, info in self._servers.items()}


# ── Backoff Timer ──────────────────────────────────────────────


class BackoffTimer:
    """Exponential backoff for connection attempts."""

    def __init__(self, base_delay: float = 5.0, max_delay: float = 60.0, multiplier: float = 2.0):
        self._base_delay = base_delay
        self._max_delay = max_delay
        self._multiplier = multiplier
        self._current_delay = base_delay
        self._consecutive_failures = 0

    def record_success(self):
        """Reset backoff on success."""
        self._consecutive_failures = 0
        self._current_delay = self._base_delay

    def record_failure(self):
        """Increase backoff on failure.

        [plan v10 §14.3.6] off-by-one corrigé : l'incrément AVANT le calcul
        donnait base×mult¹ au premier échec (10s au lieu de 5s) — toute
        l'échelle était décalée d'un cran. Le 1er échec attend `base`."""
        self._consecutive_failures += 1
        self._current_delay = min(
            self._base_delay * (self._multiplier ** (self._consecutive_failures - 1)),
            self._max_delay,
        )

    @property
    def delay(self) -> float:
        return self._current_delay

    @property
    def consecutive_failures(self) -> int:
        return self._consecutive_failures


# ── VPN Manager ────────────────────────────────────────────────


class RotationFailed(RuntimeError):
    """IP rotation failed or was gated (circuit breaker open, fail-fast
    cooldown after a recent failed rotation, or all attempts failed).

    Raised by ``connect_next`` so callers can distinguish a genuine
    rotation failure from "no rotation needed". Never treat a caught
    RotationFailed as a silent success (CRITIC(5)).
    """


class AuthCoolingDownError(RotationFailed):
    """[graceful-aurora LOT C] Rotation pilotée refusée : cooldown AUTH local.

    Sous-classe de RotationFailed (compat : tous les handlers existants la
    traitent comme un refus de rotation). Levée par connect/connect_next
    quand la station est en ``auth_cooling`` (rafale AUTH_FAILED). La
    renégociation openvpn spontanée continue en tâche de fond — seul le
    pilotage proxy est gelé. Rollback : ``ov_auth_station_threshold: 999``."""


def _sh_quote(value: str) -> str:
    """Quote a string for POSIX sh embedded in a ``docker exec ... sh -c``
    command. gluetun's wget needs the control key from the CONTAINER'S OWN
    env ($VPN_CONTROL_API_KEY) — wget doesn't expand env vars in --header
    values and docker exec doesn't propagate host env — so the JSON body is
    interpolated by sh inside the container. Single quotes are escaped
    defensively; the JSON is always compact ASCII."""
    return "'" + value.replace("'", "'\"'\"'") + "'"


# [incident 17/08] gluetun's country enum uses SPACED canonical names
# ("United Kingdom", "Czech Republic"). NordVPN file-style names
# ("United_Kingdom", "Czechia") are REJECTED by gluetun with a WARN
# "values ... are not in choices" — a pin landing on one silently fails
# the rotation. Map the known divergent spellings to gluetun's canonical
# name so a pin can never emit an invalid country (the underscore→space +
# title() normalization handles the rest).
# [P1 geo] aliases USA/UK/UAE added for geographic policy normalization
# (title-cased keys because _normalize_country title()s before lookup).
_COUNTRY_ALIASES = {
    "Czechia": "Czech Republic",
    "Usa": "United States",
    "USA": "United States",
    "Uk": "United Kingdom",
    "UK": "United Kingdom",
    "Uae": "United Arab Emirates",
    "UAE": "United Arab Emirates",
    "Lao Peoples Democratic Republic": "Lao People's Democratic Republic",
}


def _normalize_country(name: str) -> str:
    """Canonical gluetun country name: strip, underscore→space, title-case,
    then apply the alias map for spellings title() alone cannot fix."""
    c = name.strip().replace("_", " ").strip().title()
    return _COUNTRY_ALIASES.get(c, c)


# [plan 18/08] NordVPN OpenVPN hostnames: 2-letter country code + 2-4 digit
# server number (uk2757, it460, hu73, de1372). {2,4} NOT {3,4}: 2-digit hosts
# (hu73/gr80/ee77) would never match and the blacklist would stay silent
# (Phase 1b/1c dead in silence). [audit 18/08] the hostname line is
# "[<host>] Peer Connection Initiated with [AF_INET]<ip>:1194" (M_INFO,
# visible from the default verbosity 1) — never "Connecting to [<host>]".
_NORDVPN_HOST_RE = re.compile(r"[a-z]{2}[0-9]{2,4}\.nordvpn\.com")
_WIREGUARD_PEER_RE = re.compile(
    r"\[wireguard\]\s+Connecting to\s+(\d{1,3}(?:\.\d{1,3}){3})", re.IGNORECASE
)

# [plan 30/08 Lot A2] Blacklist TTL: l'ancien `_FAILED_HOST_TTL = 24h` codé en
# dur bannissait ~200 serveurs NordVPN 24 h sur un refus transitoire (incident
# station 3). Le TTL est maintenant progressif et configuré (voir
# _host_ttl_seconds) : base `bad_ttl` minutes, ×`bad_ttl_factor` par re-échec,
# plafond `bad_ttl_max`. Un host qui refonctionne expire et revient en
# rotation tout seul.


# [graceful-aurora LOT A] Timestamp ISO dans les logs docker (avec ou sans
# fractionnaires / suffixe Z) — sert à dater le dernier reset vs INIT.
_ISSUE_TS_RE = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})")


# [incident st1 12/10] NordVPN AF_INET IP: the openvpn "[<host>] Peer
# Connection Initiated with [AF_INET]<ip>:..." line carries the CURRENT remote
# IP. When the log chunk has no hostname (early SIGUSR1 loop on a refusing
# server), the IP is still blacklistable — the fast-pin path then only needs
# a different server, not a different hostname.
_NORDVPN_AF_INET_RE = re.compile(r"\[AF_INET\](\d{1,3}(?:\.\d{1,3}){3})")


def _extract_current_ip(text: str) -> str | None:
    """Last remote AF_INET IP present in gluetun/openvpn log text.

    The SIGUSR1 retry loop re-logs the SAME remote every ~11-40 s, so the
    last "[AF_INET]<ip>:port" occurrence is the endpoint currently in play.
    None when no AF_INET address is logged.
    """
    text = text or ""
    matches = _NORDVPN_AF_INET_RE.findall(text)
    if matches:
        return matches[-1]
    # WireGuard ne loggue pas [AF_INET] : "Connecting to <entry-ip>:51820".
    wg = _WIREGUARD_PEER_RE.findall(text)
    return wg[-1] if wg else None


def _parse_server_issue_detail(text: str) -> tuple:
    """Parse un chunk de logs (case-insensitive) → (live, age_s, healed, init_ok_at).

    - live : reset/TLS/refus après le dernier INIT (ou sans INIT du tout).
    - healed : INIT après le dernier motif (guérison prouvée).
    - age_s : âge du dernier reset en secondes (timestamp ISO de la ligne,
      0.0 si non horodatable = frais par défaut → chemin degraded).
    - init_ok_at : timestamp ISO du dernier INIT si horodaté, sinon None.
    Pur (aucun état, aucun log) — testable sans docker.

    [incident st1 12/10] couvre aussi les motifs openvpn d'un serveur qui
    REFUSE la connexion : "TCP: connect to [AF_INET]<ip>:443 failed:
    Connection refused" + "SIGUSR1[connection failed(soft),connection-failed]".
    Avant ce fix seuls "tls key negotiation failed" et "connection reset"
    déclenchaient la voie degraded (re-pin + refresh + blacklist) — la
    station restait collée en error sur "Connection refused" sans jamais
    re-pinner toute seule."""
    low = (text or "").lower()
    tls_fail = "tls key negotiation failed" in low
    conn_reset = "connection reset, restarting" in low or "connection reset" in low
    # [incident st1 12/10] un serveur NordVPN saturé/hors-ligne ne dit ni TLS
    # ni reset : openvpn boucle sur "TCP: connect to [AF_INET]<ip>:443 failed:
    # Connection refused" + "SIGUSR1[connection failed(soft),connection-failed]".
    _refused_markers = (
        "connection refused",
        "connection failed(soft)",
        "connection-failed",
        "tcp: connect to",
    )
    _refused_hit = next((m for m in _refused_markers if m in low), None)
    if not (tls_fail or conn_reset or _refused_hit):
        return (False, None, True, None)
    _markers = []
    if tls_fail:
        _markers.append("tls key negotiation failed")
    if conn_reset:
        _markers.append("connection reset")
    if _refused_hit:
        _markers.append(_refused_hit)
    key = max(_markers, key=lambda m: low.rfind(m))
    i_init = low.rfind("initialization sequence completed")
    i_fail = low.rfind(key)
    live = i_init < i_fail
    healed = (i_init >= 0) and (i_init > i_fail)
    age_s: float | None = None
    init_ok_at: str | None = None
    with contextlib.suppress(Exception):
        lines = (text or "").splitlines()
        # âge du reset : timestamp de la DERNIÈRE ligne contenant le marqueur
        for ln in reversed(lines):
            if key in ln.lower():
                m = _ISSUE_TS_RE.search(ln)
                if m:
                    import datetime as _dt

                    _ts = m.group(1)
                    try:
                        _d = _dt.datetime.strptime(_ts, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=_dt.UTC)
                        age_s = max(0.0, time.time() - _d.timestamp())
                    except Exception:
                        age_s = 0.0
                else:
                    age_s = 0.0
                break
        for ln in reversed(lines):
            if "initialization sequence completed" in ln.lower():
                m = _ISSUE_TS_RE.search(ln)
                if m:
                    init_ok_at = m.group(1) + "Z"
                break
    if live and age_s is None:
        age_s = 0.0
    return (live, age_s, healed, init_ok_at)


def _clamp_cfg_number(cfg: dict, key: str, default: float, lo: float, hi: float) -> float:
    """[plan 30/08 R6] Lit une clé numérique de config avec bornes min/max.

    Valeur invalide → repli sur le défaut avec warning ; hors bornes → clamp
    avec warning. Jamais de crash, jamais de valeur absurde silencieuse."""
    raw = cfg.get(key, default)
    try:
        val = float(raw)
    except (TypeError, ValueError):
        logger.warning("[vpn-config] %s=%r invalide — repli sur défaut %s", key, raw, default)
        return float(default)
    if math.isnan(val):
        logger.warning("[vpn-config] %s=%r invalide (NaN) — repli sur défaut %s", key, raw, default)
        return float(default)
    if val < lo or val > hi:
        clamped = max(lo, min(hi, val))
        logger.warning("[vpn-config] %s=%s hors bornes [%s, %s] — clamp à %s", key, raw, lo, hi, clamped)
        return clamped
    return val


def _host_ttl_seconds(failures: int, cfg: dict) -> float:
    """[plan 30/08 Lot A2] TTL progressif (secondes) de la blacklist fast-pin.

    TTL de base = ``bad_ttl`` (MINUTES, bornes 1–4320, défaut 1440 min = 24 h
    → comportement strictement identique à l'existant tant que la clé est
    absente), multiplié par ``bad_ttl_factor`` (défaut 2) à chaque re-échec,
    plafonné à ``bad_ttl_max`` minutes (défaut 1440)."""
    base_min = _clamp_cfg_number(cfg, "bad_ttl", 1440.0, 1.0, 4320.0)
    max_min = _clamp_cfg_number(cfg, "bad_ttl_max", 1440.0, 1.0, 43200.0)
    factor = _clamp_cfg_number(cfg, "bad_ttl_factor", 2.0, 1.0, 10.0)
    n = max(1, int(failures))
    ttl_min = min(base_min * (factor ** (n - 1)), max_min)
    return ttl_min * 60.0


def _classify_probe_exc(exc: BaseException) -> str:
    """[Axe 1.3] Structural probe-exception classification -> verdict string.

    "timeout" (slow — grace phase applies) vs "refused" (definitive dead)
    vs "error" (unknown, treated as dead, no grace). STRUCTURAL on purpose:
    type-name + cause-chain + message inspection, never isinstance on
    httpx.* exceptions — the offline tests stub ``httpx`` with a fake
    module that has no httpx exception types (an isinstance there would
    AttributeError). A bare RuntimeError (fake or real) => "error".
    """
    name = type(exc).__name__.lower()
    if isinstance(exc, asyncio.TimeoutError) or name == "timeouterror":
        return "timeout"
    msg = str(exc).lower()
    if name.endswith("timeout") or "timed out" in msg:
        return "timeout"
    # warm-avalanche Q4: EOF = refused immédiat (pas de grace timeout)
    if "eof" in msg or "reading header" in msg or "connection closed" in msg:
        return "refused"
    if isinstance(exc, ConnectionRefusedError) or "refused" in msg or "10061" in msg or "econnrefused" in msg:
        return "refused"
    # Walk the cause chain: httpx/wireproxy tend to wrap the real socket
    # error (ConnectionRefusedError) one or two layers down.
    cur: BaseException | None = exc
    while cur is not None:
        if isinstance(cur, ConnectionRefusedError):
            return "refused"
        cur = cur.__cause__
    return "error"


def _classify_error_kind(manager) -> dict:
    """Build error_detail for dashboard — kind enum + control/probe flags.

    kind ∈ {timeout, refused, auth_failed, tls, control_unreachable, budget_exceeded, error, none}
    """
    err = (getattr(manager, "_error", "") or "") + " " + (getattr(manager, "_last_rotation_error", "") or "")
    low = err.lower()
    if getattr(manager, "_auth_failed", False) or "auth_failed" in low:
        kind = "auth_failed"
    elif "timeout" in low or "délai dépassé" in low:
        kind = "timeout"
    elif "refused" in low or "refusé" in low or "10061" in low or "econnrefused" in low:
        kind = "refused"
    elif "tls" in low or "negotiation" in low or "négociation" in low:
        kind = "tls"
    elif "budget" in low or "probe" in low and "dead" in low:
        kind = "budget_exceeded"
    elif "control" in low and ("unreachable" in low or "injoignable" in low):
        kind = "control_unreachable"
    elif low.strip():
        kind = "error"
    else:
        kind = "none"
    # probe/control observability — cheap synchronous flags
    try:
        control_ok = bool(getattr(manager, "_control_api_key", "")) and bool(
            getattr(manager, "_control_enabled", False)
        )
    except Exception:
        control_ok = False
    try:
        probe = getattr(manager, "_last_rotation_error", None) or getattr(manager, "_error", None)
    except Exception:
        probe = None
    return {"kind": kind, "probe": str(probe or "")[:200], "control_ok": control_ok}


def _extract_current_hostname(text: str) -> str | None:
    """Last NordVPN hostname present in gluetun log text.

    gluetun's SIGUSR1 retry loop re-logs the SAME remote every ~11 s, so
    the last "[<host>] Peer Connection Initiated ..." line is the host
    currently in play. [audit 18/08] that M_INFO line is visible from the
    DEFAULT verbosity (1) — OPENVPN_VERBOSITY=4 is NOT required.
    None when no hostname is logged.
    """
    matches = _NORDVPN_HOST_RE.findall(text)
    return matches[-1] if matches else None


_MUTATING_DOCKER_VERBS = frozenset(
    {"up", "down", "rm", "stop", "restart", "create", "kill", "pause", "unpause", "update"}
)


def _own_ops_marker_path(station: int) -> Path:
    """[6/6] Marqueur partagé supervisor/chaîne ↔ manager.

    Le superviseur et ``fresh_chain`` recréent les conteneurs depuis des
    process séparés : ``_last_own_docker_op_at`` ne voit que les ops du
    manager, donc chaque recreate légitime déclenchait une fausse alerte
    « HORS proxy ». Le superviseur/chaîne horodatant ce fichier (mtime)
    avant chaque op mutante, le manager le consulte en plus de sa propre
    mémoire. Lecture seule côté manager, jamais bloquant.
    """
    return Path(__file__).resolve().parent.parent / "logs" / f"own_docker_ops_{int(station)}.marker"


def _is_mutating_docker_op(args) -> bool:
    """True si la commande docker MUTE un conteneur (restart/recreate...).

    [extern-detect — audit 2026-09-08] le watchdog horodate ces ops pour
    distinguer nos propres recréations d'une intervention extérieure
    (terminal tiers, GUI Docker). Lectures seules (inspect/logs/exec/ps)
    → False, toujours.
    """
    try:
        toks = [str(t or "") for t in (args or [])]
        if not toks:
            return False
        if toks[0] == "compose":
            return any(t in _MUTATING_DOCKER_VERBS for t in toks[1:])
        return toks[0] in _MUTATING_DOCKER_VERBS
    except Exception:
        return False


class VPNManager(
    StackLifecycleMixin,
    EgressProbeMixin,
    VpnCoreMixin,
    VpnLifecycleMixin,
    VpnHealthMixin,
    VpnConfigMixin,
    VpnDockerControlMixin,
    VpnCountryMixin,
    VpnServerCatalogMixin,
    VpnAutoFlipMixin,
    VpnAuthMixin,
    VpnWatchdogDecisionMixin,
    VpnActivityMixin,
    VpnUpdateMixin,
    VpnWatchdogLoopMixin,
    VpnStateMixin,
):
    """Manages the compose-managed gluetun VPN container.

    Container lifecycle is owned by docker-compose: this class only
    inspects/restarts the container and reads its logs. The tunnel
    survives proxy restarts.

    Config keys (ip_rotation section of config.yaml):
        enabled, proxy_mode, quota_per_ip, switch_delay,
        docker_container, docker_compose_file, vpn_proxy_port, socks5_proxy_port,
        credentials_file, server_countries, server_provider, circuit_breaker_threshold,
        circuit_breaker_recovery, backoff_max_delay, watchdog_interval, ip_check_url,
        ip_check_urls, control_api_key, country_rotation, country_offset,
        wait_healthy_poll, status_cache_seconds, rotation_fail_cooldown,
        identity_rotation, identity_profiles
    """

    # [recently-used] Cooldown registry: servers used SUCCESSFULLY are avoided
    # for _server_cooldown_s so the pinner spreads across FRESHER servers
    # instead of immediately reusing the last one. Shared across all stations
    # (class-level) so the whole system spreads, not just one station.
    _recent_servers: dict = {}

    # ── Auto-update (gluetun image) ────────────────────────────

    _UPDATE_LOCK_PATH = os.path.join(ROOT, "logs", "vpn_update.lock")


# ── Boot reconcile — orphan / stale-stack container cleanup (plan 18/08 §2.2) ──


def _docker_cli(args: list[str], timeout: int = 30, env: dict | None = None) -> subprocess.CompletedProcess:
    """Blocking docker CLI call WITHOUT the rotation funnel.

    Boot-time only (reconcile_orphan_containers runs before any rotation
    exists), so there is no rotation-op accounting — a plain subprocess.run
    with the same flags as VPNManager._docker_run. RuntimeError on a missing
    docker CLI, same contract as the manager's helper.
    """
    try:
        return subprocess.run(  # noqa: S603
            ["docker", *args],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
    except FileNotFoundError as _fnf:
        raise RuntimeError("CLI docker introuvable dans le PATH") from _fnf


def _default_docker_runner(args, timeout=30, env=None):
    """Runner docker par défaut de reconcile_orphan_containers (boot).

    [Phase 6] ``_docker_cli`` est résolu via le shim ``vpn_manager``
    (namespace que les tests patchent :
    ``monkeypatch.setattr(vm, "_docker_cli", fake)``). Une référence
    directe au global canonique rendrait le patch invisible (le shim ne
    fait que ré-exporter — le rebind n'y est visible que via SON
    attribut). En prod le shim ré-exporte cette même fonction :
    comportement identique. Fallback canonique si le shim est indisponible.
    """
    try:
        import vpn_manager as _shim

        _cli = getattr(_shim, "_docker_cli", None)
    except Exception:
        _cli = None
    return asyncio.to_thread(_cli if callable(_cli) else _docker_cli, args, timeout, env)


def _env_value_from_inspect(info: dict, key: str) -> str | None:
    """Read one Config.Env entry from a docker inspect payload.

    Config.Env is a list of "KEY=VALUE" strings; the compose interpolation
    surfaces the stack exactly like that (e.g. "VPN_TYPE=wireguard").
    Returns None when the key is absent (old container, or a malformed
    payload) — the caller treats unknown as "keep" (conservative)."""
    try:
        env_list = info["Config"]["Env"]
    except (KeyError, TypeError):
        return None
    for entry in env_list or []:
        k, _, v = entry.partition("=")
        if k == key:
            return v or None
    return None


def _container_transport_from_inspect(info: dict) -> str | None:
    """Read an explicit container transport, not the runtime ladder's choice."""
    kind = _env_value_from_inspect(info, "VPN_TYPE")
    if kind == "wireguard":
        return kind
    if kind == "openvpn":
        protocol = _env_value_from_inspect(info, "OPENVPN_PROTOCOL")
        return f"openvpn-{protocol}" if protocol in ("udp", "tcp") else kind
    return None


def _stack_from_env_file(env_path: str, station: int) -> str | None:
    """[plan v10 §14.1.1] stack RÉELLE de la station depuis le .env persisté
    (clé ``VPN_TYPE_STATION{n}`` écrite par chaque _apply_stack).

    L'ancienne heuristique boot (_stack_effective = wireguard si le fichier
    clé WG existe) faisait rm -f de TOUTE une flotte OpenVPN saine à chaque
    reboot dès que wireguard.env traînait encore sur disque. None = clé
    absente/fichier illisible → l'appelant retombe sur l'heuristique."""
    try:
        with open(env_path, encoding="utf-8") as f:
            prefix = f"VPN_TYPE_STATION{station}="
            for line in f:
                stripped = line.strip()
                if stripped.startswith(prefix):
                    val = stripped.split("=", 1)[1].strip().lower()
                    if val in ("wireguard", "openvpn"):
                        return val
                    return None
    except OSError:
        pass
    return None



# [roadmap] Sérialisation non bloquante du refresh de statut. Un appelant qui
# trouve le verrou occupé reçoit l'état courant au lieu d'empiler un second scan
# Docker complet (dashboard + watchdog + SSE).
def _serialized_refresh(fn):
    async def _wrapper(self, *args, **kwargs):
        lock = getattr(self, "_refresh_lock", None)
        if lock is None:
            return await fn(self, *args, **kwargs)
        # [audit watchdog 2026-10-30] `force=True` doit attendre le scan réel :
        # l'ancien wrapper renvoyait `get_status()` dès que le verrou était
        # pris, même pour le watchdog qui venait de redémarrer le tunnel.
        force = kwargs.get("force")
        if force is None and args:
            force = args[0]
        if lock.locked():
            if not force:
                return self.get_status()
            async with lock:
                return await fn(self, *args, **kwargs)
        async with lock:
            return await fn(self, *args, **kwargs)

    _wrapper.__name__ = getattr(fn, "__name__", "refresh_status")
    return _wrapper


VPNManager.refresh_status = _serialized_refresh(VPNManager.refresh_status)  # type: ignore[method-assign]
