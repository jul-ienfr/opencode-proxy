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

import asyncio
import functools
import json
import logging
import math
import os
import random
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import shared_state
from core.testing import under_test
from vpn.compose_layout import control_plane_overlay

if TYPE_CHECKING:  # annotation seule — pas d'import runtime (déjà injecté en paramètre)
    from shared_rotation import SharedRotationState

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
from station_repair import (
    PARK,
    PIN_LAST_GOOD,
    RECREATE,
    RESTART,
    STACK,
    STOP,
    GlobalAuthGuard,
    RepairPolicy,
    RepairState,
)
from vpn.auth import (
    _AUTH_FAIL_TIMES,  # noqa: F401 — réexporté (consommé par vpn_manager.__all__)
    _AUTH_LAST_BY_STATION,  # noqa: F401 — réexporté (compat tests)
    _AUTH_THROTTLE_LOCK,  # noqa: F401 — réexporté (consommé par vpn_manager.__all__)
    _auth_connect_done,
    _auth_cooldown_remaining,
    _auth_gate,
    _auth_record_failure,
    _auth_session_closed,
)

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
        try:
            _DOCKER_AUTOSTART_COOLDOWN_S = min(3600.0, max(60.0, float(cooldown_s)))
        except (TypeError, ValueError):
            pass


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
    try:
        _DOCKER_DAEMON_CHECKED_AT = time.monotonic()
    except Exception:
        pass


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
    try:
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
    except Exception:
        pass


def _start_docker_desktop(exe: str | None) -> bool:
    """Start Docker Desktop without opening its dashboard window.

    The ``docker desktop start`` CLI brings the engine up silently. The GUI
    executable is only a fallback for installs without that CLI, and only
    when Desktop is not already running (otherwise it just pops the window).
    """
    _disable_docker_desktop_ui_on_startup()
    try:
        r = subprocess.run(
            ["docker", "desktop", "start", "--detach"],
            capture_output=True,
            text=True,
            timeout=30,
            creationflags=CREATE_NO_WINDOW,
        )
        if r.returncode == 0:
            return True
    except Exception:
        pass
    if _docker_desktop_process_running():
        return True
    if not exe:
        return False
    try:
        subprocess.Popen(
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
    try:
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
    except Exception:
        pass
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
            try:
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
            except Exception:
                pass
        _note_daemon_reachable(False)
        return False
    # Common install paths
    candidates = [
        r"C:\Program Files\Docker\Docker\Docker Desktop.exe",  # platform-audit: allow Windows adapter debt
        r"C:\Program Files\Docker\Docker\resources\bin\docker.exe",  # platform-audit: allow Windows adapter debt
        os.path.expandvars(r"%ProgramFiles%\Docker\Docker\Docker Desktop.exe"),  # platform-audit: allow Windows adapter debt
        os.path.expandvars(r"%LocalAppData%\Docker\Docker Desktop.exe"),  # platform-audit: allow Windows adapter debt
    ]
    exe = None
    for p in candidates:
        try:
            if p and os.path.exists(p) and p.lower().endswith("docker desktop.exe"):  # platform-audit: allow Windows adapter debt
                exe = p
                break
        except Exception:
            continue
    # CLI first (silent engine start); GUI only as a last resort, and never
    # while Desktop already runs (a second GUI launch pops its dashboard).
    launched = await asyncio.to_thread(_start_docker_desktop, exe)
    if not launched:
        logging.getLogger("vpn_manager").warning(
            "[docker] failed to launch Desktop %s", exe or "Docker Desktop"
        )
        try:
            _DOCKER_LAST_LAUNCH_AT = time.monotonic()
        except Exception:
            pass
        _note_daemon_reachable(False)
        return False
    try:
        _DOCKER_LAST_LAUNCH_AT = time.monotonic()
    except Exception:
        pass
    # Wait for daemon to become reachable
    for _ in range(timeout // 2):
        await asyncio.sleep(2)
        try:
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
        except Exception:
            pass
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


@functools.lru_cache(maxsize=1)
def _shared_ssl_verify_context() -> ssl.SSLContext:
    """Contexte TLS vérifié partagé par les sondes httpx.

    [perf 2026-12-18] Chaque ``httpx.AsyncClient(...)`` construit par défaut
    un ``ssl.SSLContext`` neuf (chargement certifi/CA : ~0,6 s mesuré ici,
    SYNCHRONE sur la boucle asyncio). Les sondes de statut VPN en créaient
    plusieurs par cycle (health_check, _http_public_ip par URL, _http_ok),
    ce qui gelait /health par vagues de 1 à plusieurs secondes (et jusqu'au
    seuil de 45 s du superviseur). Passer ``verify=<ce contexte>`` ramène la
    construction du client à ~0,4 ms (httpx réutilise l'objet SSLContext).
    """
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


# Préchauffé à l'import (thread principal, avant la boucle) : le premier
# probe réseau ne paie pas les ~0,28 s de chargement des CA sur l'event loop.
try:
    _shared_ssl_verify_context()
except Exception:
    pass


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
    pool = list(base) if keep_base else []
    seen = {(p["impersonate"], p["user_agent"], _headers_key(p["extra_headers"])) for p in pool}
    for _client, ua in _OFFICIAL_UA_BY_CLIENT.items():
        profile = {"impersonate": "chrome131", "user_agent": ua, "extra_headers": {}}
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
    try:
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
    except Exception:
        pass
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


class VPNManager:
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

    def __init__(self, cfg: dict, station: int = 1, shared=None):
        """Build a VPN station manager.

        ``station`` selects per-station config keys (suffix ``_N`` for
        station N: ``docker_container_N``, ``vpn_proxy_port_N``,
        ``socks5_proxy_port_N``, ``compose_service_N``, ``state_file_N``) —
        the N-station setup runs N gluetun containers in parallel and each
        station has its own ports/container/state file. Station 1 keeps the
        legacy key names, so ``VPNManager(IP_ROTATION)`` is unchanged.

        ``shared`` is the cross-station SharedRotationState (IP registry +
        global identity cursor). When absent (or None) every cross-station
        concern degrades to per-station local behavior — exact backward
        compatibility.
        """
        self._shared: SharedRotationState | None = shared
        # [plan v10 §4 Lot 6] overrides PER-STATION : `ip_rotation.per_station`
        # = {«2»: {quota_per_ip: 500, country_offset: 3}} — fusionné PAR-DESSUS
        # la base pour CETTE instance uniquement (copie, jamais la référence
        # live partagée). Hot-reload : update_config ré-applique le merge.
        _per = cfg.get("per_station") if isinstance(cfg.get("per_station"), dict) else None
        _ovr = None
        if _per:
            _ovr = _per.get(str(station)) or _per.get(station)
        if isinstance(_ovr, dict) and _ovr:
            # [audit-2026-10-24 Phase4] merge DEEP (était shallow {**cfg,**_ovr}
            # qui écrasait les imbriqués free_parallel/latency_rotation).
            try:
                import copy as _cpy

                _merged = _cpy.deepcopy(cfg)
                for _k, _v in _ovr.items():
                    if isinstance(_v, dict) and isinstance(_merged.get(_k), dict):
                        _merged[_k] = {**_merged[_k], **_v}
                    else:
                        _merged[_k] = _v
                cfg = _merged
            except Exception:
                cfg = {**cfg, **_ovr}
            logging.getLogger("vpn_manager").info(
                "[vpn] per_station overrides appliqués st%s: %s", station, sorted(_ovr)
            )
        self._config = cfg
        self._station = station
        # Slot tagué par FreeIPPool._launch_rotation (contrainte géo de la
        # rotation de fond) et levé dans son finally — déclaré ici pour que
        # mypy voie l'attribut (getattr-défensif conservé : None = pas de pin).
        self._geo_forced_pool: set | None = None
        self._mode = "docker"  # sole mode: compose-managed gluetun (free_ip_pool compat)

        self._enabled = cfg.get("enabled", False)
        self._proxy_mode = cfg.get("proxy_mode", "vpn")  # vpn | socks5 | direct
        self._quota_per_ip = cfg.get("quota_per_ip", 300)
        self._switch_delay = cfg.get("switch_delay", 5)
        # [plan 18/08 §1] N-station suffix: station 1 keeps the legacy key
        # names, stations 2+ read ``_N``-suffixed keys with derived defaults
        # (opencode-vpn-{N} / vpn-gluetun-{N} / socks5 1079+N / http 8887+N).
        # Stations 1 and 2 behave exactly as before.
        suffix = "" if station <= 1 else f"_{station}"
        self._docker_container = cfg.get(
            f"docker_container{suffix}",
            f"opencode-vpn-{station}" if station > 1 else "opencode-vpn",
        )
        self._docker_compose_file = cfg.get("docker_compose_file", "docker-compose.yml")
        # The compose SERVICE name (not container name) used in `docker
        # compose -f … up -d <service>` / `pull <service>` invocations.
        self._compose_service = cfg.get(
            f"compose_service{suffix}", f"vpn-gluetun-{station}" if station > 1 else "vpn-gluetun"
        )
        # Per-station state file (station N must not clobber another
        # station's IP history/circuit breaker, and vice versa).
        self._state_file = cfg.get(
            f"state_file{suffix}",
            os.path.join(ROOT, "logs", f"vpn_state{station}.json" if station > 1 else "vpn_state.json"),
        )
        self._proxy_port = cfg.get(f"vpn_proxy_port{suffix}", 8887 + station if station > 1 else 8888)
        self._socks5_port = cfg.get(f"socks5_proxy_port{suffix}", 1079 + station if station > 1 else 1080)
        self._auth_file = cfg.get("credentials_file", os.path.join(ROOT, "vpn_configs", "credentials.txt"))
        self._server_countries = cfg.get("server_countries", "Germany")
        self._server_provider = cfg.get("server_provider", "nordvpn")  # gluetun update -providers
        self._ip_check_url = cfg.get("ip_check_url", "https://api.ipify.org")
        # IP-check fallback chain ([plan] C): ordered endpoints probed through
        # the SAME SOCKS5 tunnel with a sticky index (the endpoint that works
        # is kept until its first failure). Legacy direct mutations of
        # _ip_check_url (tests) stay honored — _probe_urls() falls back to
        # [self._ip_check_url, defaults] when ip_check_urls is absent.
        _urls = cfg.get("ip_check_urls")
        self._ip_check_urls = [str(u).strip() for u in _urls if str(u).strip()] if isinstance(_urls, list) else []
        self._ip_check_idx = 0
        # [multi-source 2026-10-24] rotation de la PRIORITÉ des sources
        # d'IP (control / socks / http) à chaque appel : une source en
        # panne ne pénalise qu'un appel sur trois au lieu de bloquer
        # systématiquement la confirmation d'IP (stations IP-less ->
        # 503 empty-SSE -> rotations -> storm AUTH NordVPN).
        self._ip_method_idx = 0
        # gluetun control server (docker exec; the key lives in the CONTAINER
        # env as VPN_CONTROL_API_KEY — never in process args, never logged).
        # Country rotation pins the country via PUT /v1/vpn/settings; both
        # default OFF so existing configs/tests keep the legacy random-pool
        # path ([plan] A).
        # [audit 2026-10-30] The secret must not live in tracked config.yaml.
        # config.yaml may still carry it for backward compatibility, but the
        # supported source is the process env (compose env_file
        # credentials.env); the container reads its own copy for auth.
        self._control_api_key = str(cfg.get("control_api_key") or "").strip()
        # Host-side enable gate [incident 17/08]: config.yaml ships
        # control_api_key: '' — the real key lives in credentials.env,
        # expanded INSIDE the container only. `control_enabled` tells the
        # HOST the control server is deployed; the gate is a BOOL, never
        # the secret. Defaults to the key being set (backward-compatible).
        self._control_enabled = bool(cfg.get("control_enabled", bool(self._control_api_key)))
        self._country_rotation = bool(cfg.get("country_rotation", False))
        self._country_offset = max(0, int(cfg.get("country_offset", 0) or 0))
        # [plan v10 v6 §3.4] écart structurel par station (0 = legacy)
        self._country_offset_stride = max(0, int(cfg.get("country_offset_stride", 0) or 0))
        # [PC-11 — audit routabilité 2026-09-08] périmètre d'egress (F4) :
        # refuser tout pin hors server_countries sauf opt-out explicite.
        self._egress_allow_any_country = bool(cfg.get("egress_allow_any_country", False))
        self._current_country: str | None = None  # pinned country (control server)
        self._country_pinned_at: float | None = None
        # local cursor fallback (no shared state) — décalé par offset effectif
        self._country_index = (self._country_offset + self._country_offset_stride * (self._station - 1)) % 1000000
        # [PC-11] partage explicite quand N > len(pays) (O1 : observable).
        try:
            _assigned = self._assigned_country()
            _n_countries = len(self._countries_list())
            if _assigned and _n_countries and int(getattr(self, "_station", 1) or 1) > _n_countries:
                logger.info(
                    "[countries] s%s→%s (partagé : %d pays au périmètre)",
                    self._station,
                    _assigned,
                    _n_countries,
                )
        except Exception:
            pass
        # [plan 18/08] Hostname blacklist (LIVE AUTH_FAILED, TTL 24 h) —
        # consumed ONLY by the fast-pin path (Phase 1c); free_ip_pool never
        # sees it. Wall-clock epoch timestamps so the TTL survives restarts.
        self._failed_hosts: dict[str, dict] = {}
        # [plan 18/08 §2d/3c] VPN stack: "auto" | "wireguard" | "openvpn".
        # auto starts on WireGuard when the NordLynx key is present (the
        # most reliable stack — OpenVPN AUTH_FAILED cannot exist on WG) and
        # falls back to OpenVPN when the WG tunnel loses egress; returns to
        # the preferred WG stack after the prudent thresholds (Phase 3).
        self._stack = str(cfg.get("vpn_stack", "auto")).strip().lower()
        if self._stack not in ("auto", "wireguard", "openvpn"):
            self._stack = "auto"
        # Choix manuel PAR STATION (endpoint /api/vpn/station/{sid}/stack) :
        # persisté et restauré même quand config.yaml dit auto. Distinct des
        # anciens états sans drapeau (ignorés pour ne pas ressusciter un
        # réglage obsolète).
        self._stack_manual = False
        # Key file lives NEXT TO the compose file (vpn_configs/ is gitignored
        # as a whole; the key never enters config.yaml, .env or state).
        self._wg_key_file = os.path.join(os.path.dirname(self._compose_file_path()), "vpn_configs", "wireguard.env")
        if self._stack == "wireguard":
            self._stack_effective: str | None = "wireguard"
        elif self._stack == "openvpn":
            self._stack_effective = "openvpn"
        else:  # auto
            # [drift-fix 25/08] En auto, la stack effective au boot suit le
            # .env PERSISTÉ par station — la MÊME source que
            # reconcile_orphan_containers ([plan v10 §14.1.1]). L'ancienne
            # heuristique « clé WG présente ⇒ WG » faisait que chaque
            # redémarrage du proxy réimposait WireGuard via l'env explicite
            # des chemins de recovery (_compose_env), écrasant une flotte
            # OpenVPN saine : c'est LE moteur du bug « stations 2-3/4 »
            # persistant quand le chemin WG du fournisseur est muet.
            # La clé ne décide plus que de la PERMISSION d'un retour WG
            # ultérieur — retour désormais validé par le canari egress.
            try:
                _boot_env = os.path.join(os.path.dirname(self._compose_file_path()), ".env")
                self._stack_effective = _stack_from_env_file(_boot_env, self._station)
            except Exception:
                self._stack_effective = None
            if self._stack_effective is None:
                self._stack_effective = "wireguard" if os.path.exists(self._wg_key_file) else "openvpn"
        # OpenVPN protocol fallback (udp/tcp) — gluetun OPENVPN_PROTOCOL, defaults udp.
        # WG is always UDP 51820, OV can be udp 1194 or tcp 443/8443. The protocol
        # is the remote-port dimension for the OV stack; all OV stations share it
        # (global .env OPENVPN_PROTOCOL) and the watchdog cycles udp->tcp when
        # OV UDP is dead (firewall that filters UDP but passes TCP 443).
        _proto = str(cfg.get("ovpn_protocol", cfg.get("openvpn_protocol", "udp"))).lower()
        if _proto not in ("udp", "tcp"):
            _proto = "udp"
        self._ovpn_protocol = _proto  # selected
        self._ovpn_protocol_effective = _proto if self._stack_effective == "openvpn" else "udp"
        _port_cfg = str(
            cfg.get("ovpn_endpoint_port", cfg.get("endpoint_port", "1194" if _proto == "udp" else "443"))
        ).strip()
        if not _port_cfg:
            _port_int = 1194 if _proto == "udp" else 443
        else:
            try:
                _port_int = int(_port_cfg)
                if _port_int not in (1194, 443):
                    _port_int = 1194 if _proto == "udp" else 443
            except Exception:
                _port_int = 1194 if _proto == "udp" else 443
        self._ovpn_endpoint_port = str(_port_int)
        self._ovpn_endpoint_port_effective = (
            str(_port_int) if self._stack_effective == "openvpn" else ("1194" if _proto == "udp" else "443")
        )
        # [plan 18/08 §1d/§E2] Shared dead-tunnel counter (WG AND OpenVPN):
        # the light egress probe below is the single authority for egress_dead
        # on both stacks — the old "stack not WG: counter is meaningless" reset
        # is gone, so detection without traffic works in OV too.
        self._egress_failures = 0
        # [plan 18/08 §C] a rotation that died probing a REAL public IP
        # means the tunnel itself is dead — armed once the rotation gives
        # up so the egress watchdog repairs on the next tick (~1 s wake).
        # Never set by "IP unchanged"/"recently used" (the tunnel answers
        # there — the rotation just lost the lottery).
        self._rotation_probe_dead = False
        self._auto_wg_egress_ticks = max(1, int(cfg.get("auto_wg_egress_ticks", 3)))
        # [canari WG 25/08] Preuve d'egress AVANT tout retour en WireGuard :
        # le fournisseur peut black-holer WG en silence (handshake local OK,
        # zéro trafic — DNS interne mort), et le retour automatique « OV sain
        # → WG préféré » se faisait À L'AVEUGLE après auto_ov_return_min → la
        # flotte flappait indéfiniment tant que le chemin WG était cassé.
        # Le canari (compose vpn-wg-test, SOCKS5 loopback 1090) valide le
        # chemin WG RÉEL ; verdict TTL-caché pour ne pas marteler docker.
        self._wg_canary_state: dict = {"ok": None, "at": None}
        # [Bug #3] Canary TTL asymétrique — PASS_TTL (600s) quand le verdict
        # est OK (WG vivant, pas de marteau), FAIL_TTL (90s) quand FAIL
        # (re-test rapide après échec transitoire). Zero-regression :
        # config.yaml non migré → défauts identiques à l'ancien 600s uniforme.
        self._WG_CANARY_FAIL_TTL_S = int(cfg.get("wg_canary_fail_ttl_s", 90))
        self._WG_CANARY_PASS_TTL_S = int(cfg.get("wg_canary_pass_ttl_s", 600))
        _cc = cfg.get("wg_canary_countries", "Switzerland")
        self._WG_CANARY_COUNTRIES = [c.strip() for c in str(_cc).split(",") if c.strip()]
        self._WG_CANARY_ENABLED = bool(cfg.get("wg_canary_enabled", True))
        # [plan 30/08 — constante → config] cadence des sondes de boot du
        # canari : instance attr qui surclasse la constante de classe
        # (fallback 4.0 s pour les tests qui court-circuitent __init__).
        self._WG_CANARY_POLL_INTERVAL_S = _clamp_cfg_number(cfg, "wg_canary_poll_interval_s", 4.0, 0.5, 60.0)
        # [plan 20/08] Gluetun healthcheck-restart churn: a marginal WG
        # tunnel makes gluetun's INTERNAL healthcheck restart the VPN every
        # ~12 s — invisible to the SOCKS5 probe (it samples the live
        # windows). _check_restart_churn counts the restart marker in the
        # container logs over a sliding window; above the threshold the
        # egress watchdog arms and the existing recovery chain plays
        # (fresh country/IP → restart → flip).
        self._restart_churn_threshold = max(1, int(cfg.get("restart_churn_threshold", 4)))
        self._restart_churn_window_min = max(2, int(cfg.get("restart_churn_window_min", 10)))
        # [churn→OV toggle 25/08] Repli OpenVPN quand le tunnel WG est en
        # boucle healthcheck-restart (serveur NordLynx muet). Désactivable :
        # certains comptent sur le WG exclusif et préfèrent laisser gluetun
        # cycler ses serveurs plutôt que basculer en OV.
        self._wg_churn_fallback = bool(cfg.get("wg_churn_fallback", True))
        self._wg_return_enabled = bool(cfg.get("wg_return_enabled", True))
        # Armed cadence: while failures are pending the watchdog probes every
        # _egress_failure_tick_interval seconds (light probe only — the docker
        # CLI refresh would blow past the cadence). ip_probe_budget bounds the
        # probe's SOCKS5 CONNECT (an httpx timeout does not, am.10).
        self._egress_failure_tick_interval = max(0.5, float(cfg.get("egress_failure_tick_interval", 2.0)))
        self._ip_probe_budget = max(1.0, float(cfg.get("ip_probe_budget", 8.0)))
        # [PR2 cascade] Per-server technology cascade: WG → OV UDP → OV TCP
        # (3 attempts <120s — 2 recreates ~30s each + detection, P2.2). OFF by
        # default (parity with NordVPN official client which does fail-fast).
        # ON = our innovation: applicative-layer cascade inside a single
        # gluetun container (1 tech at a time).
        self._cascade_enabled = bool(cfg.get("cascade_enabled", False))
        # Sequence of (stack, protocol) to try per-server when WG fails.
        # Each step recreates the container with the target tech/proto.
        self._cascade_sequence: list[tuple[str, str | None]] = [
            ("openvpn", "udp"),
            ("openvpn", "tcp"),
        ]
        self._cascade_step: int = 0  # 0-based index into _cascade_sequence
        self._cascade_started_at: float | None = None  # monotonic when cascade began
        # [plan 30/08 — constante → config] hard cap per-server cascade
        # (2 recreates ~30s each + detection). Clé cascade_max_duration_s,
        # défaut 120 s (= comportement historique), bornes 30–600.
        self._cascade_max_duration: float = _clamp_cfg_number(cfg, "cascade_max_duration_s", 120.0, 30.0, 600.0)
        self._cascade_pending_proto: str | None = None  # structured proto for watchdog intercept (no reason parsing)
        # [cascade intra-OV 05/09] AUTH_FAILED localisé OV → proto opposé avant WG.
        # Contexte : la cascade WG→OV ne démarre que sur flip WG→OV ; une station
        # déjà en OV ne cascadiait jamais UDP↔TCP sur AUTH_FAILED (tentative WG
        # directe, souvent ANNULÉE au canary, ou maintien OV collant).
        # Cooldown local anti ping-pong UDP→TCP→UDP (clé ov_auth_cascade_cooldown_min,
        # défaut 30 min = même ordre que le cooldown flip ANNULÉ), bornes 5–120.
        # [05/09 soir] KILL-SWITCH : ov_auth_cascade_enabled défaut FALSE.
        # Retour d'expérience : pendant un blocage COMPTE (rate-limit NordVPN),
        # chaque flip proto = 1 recreate compose = N tentatives AUTH fraîches
        # HORS budgets rotation (storm/max-h) → alimente le ban au lieu de le
        # laisser retomber. N'activer que hors panne compte avérée.
        self._ov_auth_cascade_enabled: bool = bool(cfg.get("ov_auth_cascade_enabled", False))
        self._ov_auth_cascade_cooldown_s: float = (
            _clamp_cfg_number(cfg, "ov_auth_cascade_cooldown_min", 30.0, 5.0, 120.0) * 60.0
        )
        self._ov_auth_last_proto_flip_at: float | None = None  # monotonic, in-memory (pas persisté)
        self._ov_auth_last_proto: str | None = None  # dernier proto cible proposé (observabilité)
        # [least-loaded] Pin to the LOWEST-LOAD NordVPN servers in the chosen
        # country instead of letting gluetun pick arbitrarily (which tends to
        # land on the same few overloaded servers). Fetches live server load
        # from NordVPN's recommendations API and pins the top-K by `load`.
        # Best-effort: any failure degrades to plain country-only pinning.
        _ll_env = os.getenv("VPN_LEAST_LOADED")
        if _ll_env:
            self._least_loaded_enabled = _ll_env.strip().lower() in ("1", "true", "yes", "on", "y")
        else:
            self._least_loaded_enabled = bool(cfg.get("least_loaded_enabled", True))
        self._least_loaded_topk = int(str(os.getenv("VPN_LEAST_LOADED_TOPK", cfg.get("least_loaded_topk", 5))))
        self._least_loaded_cache_s = int(
            str(os.getenv("VPN_LEAST_LOADED_CACHE_S", cfg.get("least_loaded_cache_s", 300)))
        )
        self._server_cooldown_s = int(str(os.getenv("VPN_SERVER_COOLDOWN_S", cfg.get("server_cooldown_s", 1800))))
        # [phase 1] Qui choisit les serveurs : "proxy" (nous — short-list
        # least-loaded imposée via PUT hostnames) ou "gluetun" (délégué —
        # pays seul, gluetun choisit le serveur). GUI + hot-reload.
        # Invalide → "proxy" + warning (jamais de délégation silencieuse).
        _spm = str(cfg.get("server_pick_mode", "proxy") or "proxy").strip().lower()
        if _spm not in ("proxy", "gluetun"):
            logger.warning("[vpn-config] server_pick_mode=%r invalide — repli sur 'proxy'", _spm)
            _spm = "proxy"
        self._server_pick_mode = _spm
        self._nord_loads_cache: tuple[float, dict] | None = (
            None  # (fetched_at, {(tech,country): [(hostname, load), ...]})
        )
        self._nord_loads_cache_tech: str | None = None  # tech of cached loads
        # IP d'entrée NordVPN → hostname : les logs WireGuard ne montrent que
        # l'IP de peering, jamais le hostname. Rempli par _fetch_nord_loads.
        self._nord_ip_hosts: dict[str, str] = {}
        self._nord_ip_map_at: float = 0.0
        self._nord_country_ids: dict[str, int] | None = None  # {country_name: numeric id}
        # [plan 18/08 §B] Control-pin budget: how long a rotation pin may
        # poll "running" (timeout) + how long it then waits for a REAL IP
        # through the tunnel (catch-up, a "running but unreachable" guard —
        # the 445 s stall class). Defaults keep the legacy 60 s no-catchup
        # behavior; config.yaml ships 20/25 (45 s wall, am.12). The
        # fast-recover path threads its own tighter 15/15 explicitly (am.3)
        # — these attrs only feed normal rotation pins.
        self._control_pin_timeout = max(5.0, float(cfg.get("control_pin_timeout", 60.0)))
        self._control_pin_catchup = max(0.0, float(cfg.get("control_pin_catchup", 0.0)))
        # [plan 18/08 §A/am.14] Per-round recovery bound in _finalize_ip:
        # the 445 s incident stall accumulated over 3 rounds ×
        # _wait_healthy(120) + docker legs. 45 s per round caps the worst
        # finalize path at ~150-180 s without starving a slow-but-real
        # reconnect (8-15 s). Hardcoded on purpose — rotation_max_duration
        # (global wall) is the single tunable rotation knob.
        self._rotation_recovery_timeout = 45.0
        # [plan 18/08 §D] Global wall for a whole rotation (config
        # rotation_max_duration, default 240 s): _connect_next_impl burns
        # at most this before giving up — the dead-tunnel incident ran
        # 10-13 min (unbounded 3 × pin/restart + probes). Per-attempt
        # floor of 1 s keeps a near-deadline essay from being starved
        # mid-primitive. am.8 accounting: a timeout must not race a live
        # docker thread (asyncio.to_thread is not cancellable) — the funnel
        # in _docker_run counts in-flight ops and _await_rotation_ops_drained
        # waits for their REAL end before the next attempt.
        self._rotation_max_duration = max(5.0, float(cfg.get("rotation_max_duration", 240.0)))
        self._rotation_op_count = 0
        # [review 18/08] funnel generation: bumped by the rotation teardown
        # so a stale worker thread finishing late skips its decrement instead
        # of corrupting the NEXT rotation's count (see _docker_run).
        self._rotation_op_generation = 0
        self._rotation_op_event: asyncio.Event | None = None
        self._rotation_loop: asyncio.AbstractEventLoop | None = None
        # Pool-signal observability (am.23): the last real connection-
        # failure report (time + count) and the skipped-tick trace — per
        # ROTATION TASK, not a global flag (a flag that resets on any normal
        # tick loses the "lost pool wake on rotation X" trace; a per-task
        # pointer re-logs for each distinct rotation).
        self._skipped_rotation_task: asyncio.Task | None = None
        self._last_conn_failure_at: float | None = None
        self._conn_failure_signal_count = 0
        # [plan 18/08 §3c] Auto-mode reliability counters. Clock is
        # INJECTABLE (_now_fn) so tests can advance time without patching
        # time.monotonic globally (process-wide side effect); production uses
        # time.monotonic.
        self._now_fn = time.monotonic
        # [V8.4] Le SOMMEIL est injectable pour la même raison que l'horloge :
        # un test qui avance une fausse horloge payait quand même les vraies
        # pauses (`asyncio.sleep`), d'où 90-96 s par test de canary — 12 min de
        # suite pour des assertions instantanées. Production : asyncio.sleep.
        self._sleep_fn = asyncio.sleep
        # [extern-detect — audit 2026-09-08] traçabilité des recreates :
        # StartedAt observé + horodatage de nos propres ops docker mutantes.
        self._last_seen_started_at: str | None = None
        self._container_transport: str | None = None
        self._last_own_docker_op_at: float = 0.0
        self._auth_failed_window: list[float] = []  # monotonic ts, 30-min sliding
        # [P0.5] Dédup du re-scan de la MÊME ligne AUTH_FAILED sur un tunnel sain.
        self._last_auth_line_fp: int | None = None
        self._last_auth_line_at: float = 0.0
        self._last_auto_flip_at: float | None = None  # cooldown (monotonic)
        self._stack_since: float | None = None  # when the effective stack took over
        self._flip_annule_cooldown_until: float = 0.0
        self._auto_ov_fail_threshold = max(1, int(cfg.get("auto_ov_fail_threshold", 3)))
        self._auto_ov_return_min = max(1, int(cfg.get("auto_ov_return_min", 60)))
        # Cooldown 0 = instantané (utilisateur: pas d'attente, toute station doit être dispo immédiatement)
        self._auto_flip_cooldown_min = max(0, int(cfg.get("auto_flip_cooldown_min", 0)))
        self._flips: list[dict] = []  # journal [{time, from, to, reason}], cap 20
        self._pending_flip: tuple | None = None  # set inside the tick lock,
        # applied AFTER it (_apply_stack takes the lock — not reentrant).
        self._last_flip_blocked_reason: str | None = None  # [Bug #4] why flip was blocked
        # warm-avalanche: 401 control + SOCKS5 EOF observability
        self._control_last_401_at: float | None = None
        self._control_last_error: str | None = None
        self._socks5_eof_count: int = 0
        self._socks5_eof_window: list[float] = []  # 5-min sliding
        self._ovpn_ports = ["udp:1194", "tcp:443"]
        self._ovpn_port_idx = 0
        self._auto_hetero_boot = bool(cfg.get("auto_hetero_boot", False))
        # [O3-mixed — audit 2026-09-08] flotte hétérogène déterministe en
        # mode auto : WG / OV-TCP / OV-UDP répartis station par station
        # ((n-1) mod 3). Défaut true (O3) ; rollback auto_mixed_stacks=false
        # → auto historique (WG préféré global).
        self._auto_mixed_stacks = bool(cfg.get("auto_mixed_stacks", True))

        # Identity rotation (client fingerprint, advanced on IP rotation).
        # identity_diversity (default False, backward-compatible) expands the
        # explicit profiles into a large deterministic pool (targets x UA-map x
        # header variants), capped at identity_max_profiles — the "one profile
        # per IP" requirement. The base (explicit) profiles are kept separate
        # so a config hot-reload can rebuild from the seed, not from the pool.
        self._identity_rotation_enabled = cfg.get("identity_rotation", True)
        self._identity_diversity = bool(cfg.get("identity_diversity", False))
        self._identity_max_profiles = max(1, int(cfg.get("identity_max_profiles", 256)))
        self._identity_profiles_base = _normalize_identity_profiles(cfg.get("identity_profiles"))
        self._identity_profiles = _build_identity_pool(
            self._identity_profiles_base, self._identity_diversity, self._identity_max_profiles
        )
        self._identity_index = 0  # restored/clamped by load_state()
        self._rotation_task: asyncio.Task | None = None  # single-flight rotation ([1]+[18])
        self._rotation_started_at: float | None = None
        # [audit watchdog 2026-10-30] Le setter `enabled` créait la tâche dès
        # le boot, avant le registry/pool/reconcile. On ne démarre la boucle
        # qu'après `start()` ; un toggle post-boot reste couvert par le setter.
        self._started = False
        # [plan v10 §14.1.2] downscale : abandon COOPÉRATIF d'une rotation en
        # vol avant stop_container (le shield de connect_next détache sinon
        # l'implémentation, qui recréerait le conteneur condamné).
        self._rotation_cancel_requested = False

        # Auto-update (gluetun image)
        self._update_enabled = cfg.get("update_enabled", True)
        self._update_check_interval = cfg.get("update_check_interval", 21600)
        # Honor the configured value (config.yaml ships 7 for fast AUTH_FAILED
        # detection); the floor only catches pathological values, it must not
        # defeat the shipped cadence.
        self._watchdog_interval = max(1, int(cfg.get("watchdog_interval", 60)))
        # Poll cadence for _wait_healthy / control-server "running" wait
        # (config ships 0.5 s — the legacy hard-coded sleep(2) is gone).
        self._wait_healthy_poll = max(0.1, float(cfg.get("wait_healthy_poll", 2.0)))
        # [roadmap] Le scan auth/TLS par pin était fait toutes les 0,5 s
        # (~90 docker exec par rotation). 2 s suffit pour détecter un rejet.
        self._pin_scan_interval = max(1.0, float(cfg.get("pin_scan_interval_s", 2.0)))
        self._update_apply_window = cfg.get("update_apply_window", "03:00-05:00")
        self._update_idle_minutes = cfg.get("update_apply_idle_minutes", 15)
        self._update_max_defer_hours = cfg.get("update_apply_max_defer_hours", 24)
        self._update_task: asyncio.Task | None = None
        self._watchdog_task: asyncio.Task | None = None
        # Docker-events wake-up for the watchdog ([plan] C): created in
        # start() — inside the running loop — so a container die/restart is
        # acted on immediately instead of at the next interval.
        self._watchdog_event: asyncio.Event | None = None
        self._startup_connect_task: asyncio.Task | None = None
        self._startup_connect_started_at: float | None = None
        self._update_available = False
        self._update_current_digest: str | None = None
        self._update_new_digest: str | None = None
        self._update_old_image_id: str | None = None
        self._update_known_since: float | None = None
        self._update_checked_at: str | None = None
        self._update_applied_at: str | None = None
        self._update_last_error: str | None = None
        self._last_free_request_at: float | None = None

        # Runtime state
        self._status = VPNState.DISCONNECTED
        self._health_policy: Any = None
        self._status_debouncer: Any = None
        try:
            from ops.health import HealthPolicy, StatusDebouncer

            self._health_policy = HealthPolicy.from_yaml()
            self._status_debouncer = StatusDebouncer(policy=self._health_policy, stable=str(self._status))
        except Exception:
            self._health_policy = None
            self._status_debouncer = None
        # [roadmap] dernier egress réellement OK : frontière de guérison pour
        # ne pas réinterpréter indéfiniment de vieux marqueurs de logs.
        self._last_effective_ok_at: float = 0.0
        # [roadmap] problème vu sur une voie NON effective (ex. resets OV sur
        # une station WireGuard) : informatif, ne doit pas changer le statut.
        self._secondary_path_issue = False
        self._secondary_path_issue_until: float = 0.0
        self._degraded_hold_until: float = 0.0
        # [roadmap] état désiré explicite : disconnect ne doit pas être annulé
        # par le prochain refresh/watchdog.
        self._desired_connected = True
        self._error: str | None = None
        self._current_ip: str | None = None
        self._current_server: dict | None = None
        # Hostname du serveur réellement utilisé (ex. nl1050.nordvpn.com) :
        # l'IP publique mesurée n'est PAS l'IP d'entrée de l'API NordVPN.
        # Renseigné au pin puis confirmé par les logs gluetun.
        self._current_host: str | None = None
        self._last_host_resolve_at: float = 0.0
        # [2026-11-01] Compose-pinned hostname (SERVER_HOSTNAMES_STATIONn),
        # exposed in /api/vpn-status. The hostname pins the *server*, not
        # the NAT egress: restarting the same server can yield a different
        # public IP (.90 -> .86 observed), so quota rotations are still
        # allowed to hunt a fresh egress.
        _pin_key = f"SERVER_HOSTNAMES_STATION{self._station}"
        _pin = (os.getenv(_pin_key, "") or "").strip()
        if not _pin:
            # The proxy process may not have loaded .env (Compose does): read
            # the repo .env as the authoritative local pin source.
            try:
                _env_path = os.path.join(
                    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    ".env",
                )
                with open(_env_path, encoding="utf-8") as _env_file:
                    for _line in _env_file:
                        if _line.strip().startswith(_pin_key + "="):
                            _pin = _line.split("=", 1)[1].strip().strip('"').strip("'")
                            break
            except Exception:
                _pin = ""
        self._pinned_hostname = _pin or None
        # [fix 2026-11-01] Rate-limit for dropping a dead compose pin
        # (SERVER_HOSTNAMES_STATIONn). Without it, a dead server made the
        # station restart forever: no country rotation + same pinned host =
        # no path to a fresh server.
        self._last_pin_escape_at: float | None = None
        # Callback injecté par FreeIPPool : qualité mesurée par hostname.
        self._host_quality_fn = None
        # [roadmap] dernière charge connue du serveur choisi (pour le score).
        self._server_load: float | None = None
        self._quality_low_count: int = 0
        self._connected_at: float | None = None
        self._auth_failed = False
        self._server_issue = False  # TLS negotiation failure (stale/crashed server)
        # [plan 20/08] Healthcheck-restart loop visible in the container
        # logs (set by the refresh scan; self-resolves by window slide).
        # _restart_churn_recovered_at is the wall-clock boundary of the last
        # successful recovery: markers older than it are stale (docker logs
        # span recoveries, and WG logs no per-attempt success marker to
        # bound against) — the scan window snaps to after it so a healed
        # tunnel is not re-flagged from its own pre-recovery history.
        self._restart_churn = False
        self._restart_churn_recovered_at: float | None = None
        # [v10 §14.1.10] cadence du scan churn (recovery → re-scan immédiat)
        self._churn_next_due = 0.0
        self._last_churn_log_at: float = 0.0
        self._total_switches = 0
        self._ip_history: list[dict] = []
        self._lock = asyncio.Lock()
        self._ops_lock = asyncio.Lock()
        # [roadmap] Un seul refresh docker par station à la fois : dashboard et
        # watchdog pouvaient lancer deux scans complets en parallèle.
        self._refresh_lock = asyncio.Lock()
        self._docker_ops_in_flight = 0
        self._last_egress_probe_at: float | None = None
        self._event_wake = False
        # Fail-fast rotation cooldown (CRITIC(6)): after a total rotation
        # failure, refuse new rotations for rotation_fail_cooldown
        # (default 300 s, config ships 60) — covers every rotation path
        # (ensure_connected, switch_ip, on_quota_exhausted, manual) instead
        # of the old per-caller timer in free_ip_pool only.
        self._ROTATION_FAIL_COOLDOWN = max(5.0, float(cfg.get("rotation_fail_cooldown", 300)))
        self._last_rotation_failed_at: float | None = None
        # Last rotation failure detail (G7): exposed via get_status — a dead
        # rotation must be visible in the dashboard/debug.log, not silent.
        self._last_rotation_error: str | None = None
        # [37] Dashboard cache: /api/vpn-status polls every 10 s and each
        # full refresh costs 2 docker subprocess calls + a tunnel HTTP probe.
        # Within _STATUS_CACHE_SECONDS of a completed refresh, refresh_status
        # returns the live in-memory state instead of re-probing docker.
        self._STATUS_CACHE_SECONDS = max(0.5, float(cfg.get("status_cache_seconds", 10.0)))
        self._last_status_refresh_at: float | None = None
        # Free streams currently open (updated by opencode.py via
        # note_free_stream_start/end) — auto-update must not interrupt them ([21]).
        self._active_free_streams = 0

        # Reliability
        self._circuit_breaker = CircuitBreaker(
            failure_threshold=cfg.get("circuit_breaker_threshold", 3),
            recovery_time=cfg.get("circuit_breaker_recovery", 300),
        )
        self._backoff = BackoffTimer(
            base_delay=cfg.get("switch_delay", 5),
            max_delay=cfg.get("backoff_max_delay", 60),
        )
        # Auth watchdog backoff (AUTH_FAILED/TLS auto-restart): failed restarts
        # space out base→…→max so the daemon is not hammered while a failure
        # persists. Config keys watchdog_backoff_base/max (defaults 30/300 —
        # legacy behavior); config.yaml ships 15/60 so recovery probes come
        # back every ~15 s instead of every 60 s.
        _wbase = max(1.0, float(cfg.get("watchdog_backoff_base", 30.0)))
        _wmax = max(_wbase, float(cfg.get("watchdog_backoff_max", 300.0)))
        self._watchdog_backoff = BackoffTimer(base_delay=_wbase, max_delay=_wmax)
        self._watchdog_escalated_at: float | None = None  # escalation re-arm: 30 min

        # [plan 30/08 Lot A1] Fenêtre de grâce warm-up post-(re)rotation :
        # lancée au DÉBUT de chaque connect/rotation ; tant qu'elle est
        # ouverte, les échecs de sonde ne chargent PAS le breaker (incident
        # 30/08 : 3 probes ratés pendant le montage du tunnel = station gelée
        # 300 s sur un tunnel sain). Consommée par _breaker_charge_failure,
        # clôturée immédiatement au premier probe réussi (_breaker_charge_success).
        self._breaker_warmup_grace_s = _clamp_cfg_number(cfg, "breaker_warmup_grace_s", 60.0, 10.0, 600.0)
        self._warmup_until = 0.0  # deadline monotonic ; 0.0 = fenêtre fermée

        # [plan 30/08 Lot A4] Anti-churn : compteur de rotations par station
        # sur fenêtre glissante 1 h. Au-delà de station_max_rotations_per_hour
        # (défaut 10), cooldown storm (rotation_storm_cooldown_s, défaut 600 s)
        # + alerte dashboard au lieu de poursuivre la tempête qui armait le
        # breaker (15 rotations en 18 min, incident 30/08).
        self._max_rotations_per_hour = int(_clamp_cfg_number(cfg, "station_max_rotations_per_hour", 10.0, 1.0, 720.0))
        self._rotation_storm_cooldown_s = _clamp_cfg_number(cfg, "rotation_storm_cooldown_s", 600.0, 30.0, 7200.0)
        self._rotation_history: list[float] = []  # timestamps monotonic, fenêtre 1 h
        self._storm_cooldown_until = 0.0  # deadline monotonic ; 0.0 = pas de storm

        # [plan 30/08 — constantes → config] cadences/guardrails qui étaient
        # codés en dur (comportement à défaut strictement identique).
        # _cascade_max_duration : assignée plus haut (ligne ~941) via
        # _clamp_cfg_number — ne pas réassigner ici.
        self._stack_age_guard_s = _clamp_cfg_number(cfg, "stack_age_guard_s", 600.0, 60.0, 3600.0)

        # ── [graceful-aurora] LOT A/B/C/D/E/F — config + état per-station ──
        # Toutes les clés sont hot-reloadables (voir update_config) avec les
        # mêmes bornes. Rollback global par lot via les kill-switches du plan.
        self._server_issue_grace_s = _clamp_cfg_number(cfg, "server_issue_grace_s", 25.0, 5.0, 120.0)
        self._server_issue_recheck = bool(cfg.get("server_issue_recheck", True))
        self._server_issue_pending = False
        self._server_issue_recheck_task: asyncio.Task | None = None
        self._last_reset_age_s: float | None = None
        self._last_init_ok_at: str | None = None
        self._wait_healthy_late_retry_s = _clamp_cfg_number(cfg, "wait_healthy_late_retry_s", 30.0, 0.0, 120.0)
        self._socks_catchup_s = _clamp_cfg_number(cfg, "socks_catchup_s", 90.0, 10.0, 300.0)
        self._wait_healthy_require_socks = bool(cfg.get("wait_healthy_require_socks", False))
        self._egress_socks_pending = False
        self._socks_catchup_task: asyncio.Task | None = None
        # LOT C — cooldown AUTH local (deque monotonic, mémoire seule)
        from collections import deque as _deque

        self._auth_fail_times: Any = _deque()
        self._ov_auth_window_s = _clamp_cfg_number(cfg, "ov_auth_window_s", 1800.0, 30.0, 3600.0)
        # Rollback plan : ov_auth_station_threshold=999 → désactivé (les
        # bornes 2–20 s'appliquent aux valeurs normales ; ≥999 = jamais).
        try:
            _thr_raw = float(cfg.get("ov_auth_station_threshold", 5.0))
        except (TypeError, ValueError):
            _thr_raw = 5.0
        if _thr_raw >= 999:
            self._ov_auth_station_threshold = 10**9
        else:
            self._ov_auth_station_threshold = int(_clamp_cfg_number(cfg, "ov_auth_station_threshold", 5.0, 2.0, 20.0))
        self._ov_auth_cool_s = _clamp_cfg_number(cfg, "ov_auth_cool_s", 300.0, 30.0, 3600.0)
        self._ov_auth_backoff_s = _clamp_cfg_number(cfg, "ov_auth_backoff_s", 90.0, 30.0, 3600.0)
        self._ov_auth_backoff_max_s = _clamp_cfg_number(cfg, "ov_auth_backoff_max_s", 600.0, 60.0, 3600.0)
        self._ov_auth_host_blacklist_min = _clamp_cfg_number(cfg, "ov_auth_host_blacklist_min", 60.0, 5.0, 1440.0)
        self._auth_cool_until = 0.0  # deadline monotonic ; 0.0 = pas de cooldown
        self._auth_backoff_delay = 0.0  # backoff piloté courant (s)
        self._auth_consec_count = 0
        self._auth_last_host: str | None = None
        self._auth_last_pin_at = 0.0
        self._auth_repin_needed = False
        # LOT D — watchdog grâce + budget restarts (0 = rollback historique).
        self._watchdog_auth_grace_s = _clamp_cfg_number(cfg, "watchdog_auth_grace_s", 240.0, 0.0, 900.0)
        _eg_ticks = _clamp_cfg_number(cfg, "watchdog_egress_grace_ticks", 6.0, 2.0, 20.0)
        self._watchdog_egress_grace_ticks = int(_eg_ticks)
        _mx_rst = _clamp_cfg_number(cfg, "watchdog_max_restarts_per_hour", 3.0, 1.0, 10.0)
        self._watchdog_max_restarts_per_hour = int(_mx_rst)
        self._auth_grace_until = 0.0
        self._watchdog_last_action: str | None = None
        # [P2] Réparation auth bornée : restart immédiat -> stop 5/15 min ->
        # pin dernier bon serveur -> recreate -> stack -> park 30 min.
        self._repair_policy: RepairPolicy = RepairPolicy.from_config(cfg)
        self._station_repair_enabled: bool = bool(self._repair_policy.enabled)
        self._configure_auth_guard()
        # [2026-11-05] Who owns hostname rotation/repair:
        # "manager" (legacy/tests) or "supervisor" (live allocator).
        # Default manager keeps the existing unit contracts; production sets
        # supervisor in config.yaml.
        self._repair_owner = str(
            cfg.get("repair_owner", "manager") or "manager"
        ).strip().lower()
        self._repair_state: RepairState = RepairState()
        self._auth_repair_task: asyncio.Task | None = None
        self._auth_park_until: float = 0.0
        self._auth_next_retry_at: float = 0.0
        self._auth_global_pause_until: float = 0.0
        self._credentials_suspect: bool = False
        self._auth_probe_in_progress: bool = False
        self._repairing: bool = False
        self._parked_until: float = 0.0
        # [P2b] Récupération egress bornée : quelques secondes à 4 min, puis
        # park + alerte. Budget séparé du budget auth/restarts global.
        self._egress_dead_since: float | None = None
        self._egress_restart_times: list[float] = []
        self._egress_flip_done: bool = False
        self._egress_recreate_done: bool = False
        self._egress_parked: bool = False
        self._connect_started_at: float | None = None
        self._repair_sleep = asyncio.sleep
        self._last_good_country: str | None = None
        self._last_good_host: str | None = None
        self._last_good_ip: str | None = None
        self._last_good_at: float = 0.0
        self._watchdog_restarts_1h: list[float] = []
        # [PC-15 — audit routabilité 2026-09-08] heartbeat watchdog (F10) :
        # une ligne toutes les 5 min même sans événement — la supervision
        # externe détecte un proxy muet par l'absence de heartbeat.
        self._last_watchdog_hb_at = 0.0
        # [PC-8 — audit routabilité 2026-09-08] refresh périodique de la
        # liste de serveurs (H2) : le cache gluetun se périme (stations
        # coincées sur serveurs morts) ; le refresh incident existe déjà,
        # celui-ci est la maintenance de fond. 0 = désactivé (rollback).
        self._server_list_refresh_interval_s = _clamp_cfg_number(
            cfg, "server_list_refresh_interval_s", 21600.0, 0.0, 604800.0
        )
        # Démarre à la création du manager : premier refresh un intervalle
        # après le boot (pas de thundering herd au démarrage).
        try:
            self._last_server_list_refresh_at = self._now_fn()
        except Exception:
            self._last_server_list_refresh_at = 0.0
        # LOT F — egress_state distingué du tunnel
        self._egress_state = "unknown"
        self._degraded_reason: str | None = None
        self._socks_down_routable = bool(cfg.get("socks_down_routable", True))
        # [docker-autostart 2026-10-07] relance Desktop depuis le watchdog
        # (défaut actif sur Windows local ; cooldown anti-boucle).
        try:
            _da_cd = float(cfg.get("docker_autostart_cooldown_s", 600.0))
        except (TypeError, ValueError):
            _da_cd = 600.0
        try:
            configure_docker_autostart(
                enabled=bool(cfg.get("docker_autostart", sys.platform == "win32")),
                cooldown_s=_da_cd,
            )
        except Exception:
            pass
        # LOT E — pin pays réversible (999 = rollback : jamais élargie).
        try:
            _pw_r_raw = float(cfg.get("pin_widen_resets", 6.0))
        except (TypeError, ValueError):
            _pw_r_raw = 6.0
        try:
            _pw_a_raw = float(cfg.get("pin_widen_auths", 8.0))
        except (TypeError, ValueError):
            _pw_a_raw = 8.0
        self._pin_widen_resets = (
            10**9 if _pw_r_raw >= 999 else int(_clamp_cfg_number(cfg, "pin_widen_resets", 6.0, 1.0, 100.0))
        )
        self._pin_widen_auths = (
            10**9 if _pw_a_raw >= 999 else int(_clamp_cfg_number(cfg, "pin_widen_auths", 8.0, 1.0, 100.0))
        )
        self._pin_widen_minutes = _clamp_cfg_number(cfg, "pin_widen_minutes", 30.0, 10.0, 120.0)
        self._pin_widen_stagger_s = _clamp_cfg_number(cfg, "pin_widen_stagger_s", 60.0, 0.0, 600.0)
        self._pin_resets_1h: list[float] = []
        self._pin_auths_1h: list[float] = []
        # Timestamp du dernier reset distinct compté (dédup des relectures
        # du même log à chaque refresh — sinon le compteur 1 h gonfle).
        self._last_pin_reset_event_at: float | None = None
        self._pin_widened_until = 0.0
        self._pin_widen_original: str | None = None
        self._pin_widen_extended = False
        # LOT H — garde réentrance restart (appels directs hors superviseur)
        self._restart_lock: asyncio.Lock | None = None
        self._restart_in_progress = False
        try:
            self._restart_lock = asyncio.Lock()
        except Exception:
            self._restart_lock = None

        self.load_state()
        # [P5.4 perf] debounced save_state — évite copy2+dump sur la boucle event loop
        self._save_state_debounce = 1.0
        self._save_state_last = 0.0
        self._save_state_task: asyncio.Task | None = None
        if self._shared is not None:
            # Make the shared identity cursor aware of this station's live
            # index at boot so next_identity immediately avoids a collision.
            self._shared.register_station(self._station, self._identity_index)

    # ── Public properties ──────────────────────────────────────

    @property
    def enabled(self) -> bool:
        return self._enabled

    @enabled.setter
    def enabled(self, value: bool):
        self._enabled = bool(value)
        # Watchdog self-heal: start() is only called at boot when enabled,
        # and /api/vpn/toggle only flips this flag — spawn the watchdog loop
        # here so enabling mid-session activates it too. All call sites run
        # inside the event loop; tolerate otherwise (start() creates it).
        if self._enabled and getattr(self, "_started", False) and (
            not self._watchdog_task or self._watchdog_task.done()
        ):
            try:
                self._watchdog_task = asyncio.create_task(self._watchdog_loop())
            except RuntimeError:
                pass  # constructed outside a running loop — start() creates the task

    @property
    def proxy_mode(self) -> str:
        return self._proxy_mode

    @proxy_mode.setter
    def proxy_mode(self, value: str):
        if value in ("vpn", "socks5", "direct"):
            self._proxy_mode = value

    @property
    def status(self) -> str:
        return self._status

    @property
    def current_ip(self) -> str | None:
        return self._current_ip

    @property
    def identity_index(self) -> int:
        return self._identity_index

    @property
    def current_identity(self) -> dict:
        """Active identity profile (dict with impersonate/user_agent/extra_headers).

        Returns profile[0] whenever rotation is disabled, proxy_mode is not
        "vpn", the VPN is not connected, or only one profile is configured.
        """
        if (
            not self._identity_rotation_enabled
            or self._proxy_mode != "vpn"
            or not self._enabled
            or self._status != VPNState.CONNECTED
            or len(self._identity_profiles) <= 1
        ):
            return self._identity_profiles[0]
        return self._identity_profiles[self._identity_index % len(self._identity_profiles)]

    @property
    def _live_identity(self) -> dict:
        """Identity the proxy will serve once connected.

        Index-based and NOT gated on ``_status == CONNECTED`` on purpose —
        during a transition (connect/rotation) the index has already
        advanced but `current_identity` would still return profile[0],
        so history/journal entries must read THIS to carry the NEW face.
        """
        if not self._identity_rotation_enabled or self._proxy_mode != "vpn":
            return self._identity_profiles[0]
        return self._identity_profiles[self._identity_index % len(self._identity_profiles)]

    @property
    def current_server(self) -> dict | None:
        return self._current_server

    @property
    def proxy_url(self) -> str:
        """HTTP proxy URL (gluetun HTTP proxy on 8888).

        Env override resolution: ``VPN_PROXY_URL_{station}`` first
        (per-station, e.g. the compose-internal URL of station 2), then
        ``VPN_PROXY_URL`` for station 1 only (legacy [13]: inside the
        compose deployment the loopback ports are unreachable from the
        proxy container — docker-compose.yml points it at the internal
        network instead), then the localhost port.
        """
        env_key = f"VPN_PROXY_URL_{self._station}" if self._station > 1 else "VPN_PROXY_URL"
        value = os.environ.get(env_key)
        if not value and self._station == 1:
            value = os.environ.get("VPN_PROXY_URL")
        return value or f"http://127.0.0.1:{self._proxy_port}"

    @property
    def socks5_url(self) -> str:
        """SOCKS5 proxy URL (gluetun SOCKS5 on 1080 — the reliable path on
        Windows Docker Desktop, where the HTTP proxy is not routed).

        Env override resolution: ``VPN_SOCKS5_URL_{station}`` first
        (per-station), then ``VPN_SOCKS5_URL`` for station 1 only (legacy
        [13]), then the localhost port.
        """
        env_key = f"VPN_SOCKS5_URL_{self._station}" if self._station > 1 else "VPN_SOCKS5_URL"
        value = os.environ.get(env_key)
        if not value and self._station == 1:
            value = os.environ.get("VPN_SOCKS5_URL")
        return value or f"socks5://127.0.0.1:{self._socks5_port}"

    def _compose_file_path(self) -> str:
        """Compose file path for `docker compose` invocations.

        VPN_DOCKER_COMPOSE_FILE overrides the ROOT-relative default: inside
        the containerized deployment, compose runs against the HOST daemon,
        so its relative paths (./logs, .env, credentials.env...) resolve on
        the host — a /app path would resolve against a nonexistent host /app.
        docker-compose.yml then points at the host project dir, which is
        mounted read-only at the same absolute path ([13]).
        """
        return os.environ.get("VPN_DOCKER_COMPOSE_FILE") or os.path.join(ROOT, self._docker_compose_file)

    # ── Lifecycle ──────────────────────────────────────────────

    def _keep_usable_verdict(self) -> tuple[bool, str]:
        """Apply the single keep-usable guard to this station's live state."""
        try:
            from free.ip_registry.domain import tunnel_must_be_kept
            from free.station_evidence import has_valid_proof
        except Exception as exc:  # pragma: no cover — import failure is fail-open
            return False, f"guard-import-error:{type(exc).__name__}"
        proven: set[str] = set()
        try:
            from free.client_reserve import reserved_ips

            proven = {str(ip) for ip in reserved_ips() if ip}
        except Exception:
            pass
        state = {
            "vpn_status": self._status,
            "current_ip": self._current_ip,
            "egress_state": getattr(self, "_egress_state", ""),
            "proof_valid": bool(has_valid_proof(self)),
            "quota_exhausted": False,
        }
        return tunnel_must_be_kept(state, proven_ips=proven)

    async def start(self) -> None:
        """Startup: load persisted state, reconcile with container reality,
        and bring the tunnel up automatically when it is expected to be up.

        ``refresh_status()`` only inspects the container — on a fresh boot or
        a Docker daemon restart the container is absent and the status stays
        disconnected. Nothing else issues ``docker compose up -d`` at boot
        (the old lazy path waited for the first free request). So, when the
        VPN is enabled, run ``connect()`` (compose up + wait healthy + IP
        probe) unless the container is already connected. Fail-soft: if
        docker is down or the compose file is missing, log a warning and
        continue — the server still starts, and recovery happens via the
        watchdog / lazy ``ensure_connected`` on the first free request, or
        the manual dashboard button. A single startup failure neither opens
        the circuit breaker (threshold 3) nor arms ``connect_next``'s
        fail-fast cooldown (``_last_rotation_failed_at`` is only set by
        ``connect_next``), so a later retry is not gated.
        """
        self._started = True
        self.load_state()
        if self._enabled:
            self._desired_connected = True
        if self._watchdog_event is None:
            self._watchdog_event = asyncio.Event()
        await self.refresh_status()
        # [audit 2026-09-09] Fast-path boot : refresh_status() a déjà adopté
        # tout conteneur sain (CONNECTED/DEGRADED routable, 0 AUTH) quand il
        # porte du trafic — y compris après un simple restart du proxy, où
        # les conteneurs survivent (stop() ne fait que persister). Le chemin
        # lourd _startup_connect() ne doit donc partir QUE si refresh n'a
        # pas ramené une station déjà routable : avant, la garde
        # ``!= CONNECTED`` forçait un reconnect complet (re-pin PUT = AUTH
        # côté NordVPN + rotation forcée) même pour une station DEGRADED
        # saine — d'où la rafale de 6 AUTH + throttle compte à chaque
        # restart du proxy alors que les 6 tunnels étaient montés.
        _up = VPNState.is_up(self._status) and bool(self._current_ip)
        _keep_usable = False
        if _up:
            try:
                _keep_usable, _keep_reason = self._keep_usable_verdict()
            except Exception as _e_guard:
                _keep_usable, _keep_reason = False, f"guard-error:{type(_e_guard).__name__}"
            if _keep_usable:
                logger.info(
                    "[keep-usable] station %s conservée (ip=%s)",
                    self._station,
                    self._current_ip,
                )
            else:
                logger.debug(
                    "[keep-usable] station %s non conservée au boot (%s)",
                    self._station,
                    _keep_reason,
                )
        if (
            self._enabled
            and self._proxy_mode == "vpn"
            and not _up
            and not _keep_usable
            and getattr(self, "_repair_owner", "manager") != "supervisor"
        ):
            # Startup must NOT block the HTTP server: compose up +
            # wait_healthy (≤120s) + up to 3 _finalize_ip rotation rounds can
            # take minutes. Connect in a background task — the watchdog and
            # the lazy ensure_connected on the first free request overlap it
            # safely (connect is single-flight under self._lock).
            self._startup_connect_task = asyncio.create_task(self._startup_connect())
            self._startup_connect_started_at = time.monotonic()
        if not self._watchdog_task or self._watchdog_task.done():
            self._watchdog_task = asyncio.create_task(self._watchdog_loop())
        # [roadmap] Un seul updater de flotte (station 1). Les autres managers
        # ne doivent plus pull/compare le même tag partagé en parallèle.
        if self._update_enabled and not self._update_task and int(getattr(self, "_station", 1)) == 1:
            self._update_task = asyncio.create_task(self._updater_loop())

    def ensure_watchdog(self) -> None:
        """Garantit que la boucle watchdog tourne pour cette station.

        Les managers créés à chaud (``station_count`` 1→6) peuvent être
        connectés via ``FleetController.connect_all()`` sans passer par
        ``start()``. Sans ce garde-fou, la machine à états santé ne reçoit
        jamais ses probes et la station reste ``probing`` indéfiniment.
        """
        if self._watchdog_event is None:
            self._watchdog_event = asyncio.Event()
        if not self._watchdog_task or self._watchdog_task.done():
            self._watchdog_task = asyncio.create_task(self._watchdog_loop())

    async def _startup_connect(self) -> None:
        """Background boot connect (see start()). Failure is recorded by
        connect() itself (ERROR status, circuit/backoff) — the server stays
        up and the watchdog / lazy ensure_connected retries."""
        if VPNState.is_up(self._status) and bool(self._current_ip):
            try:
                _keep, _why = self._keep_usable_verdict()
            except Exception as exc:
                _keep, _why = False, f"guard-error:{type(exc).__name__}"
            if _keep:
                logger.info(
                    "[keep-usable] station %s conservée (ip=%s)",
                    self._station,
                    self._current_ip,
                )
                self._startup_connect_started_at = None
                return
            logger.debug(
                "[keep-usable] station %s non conservée avant startup connect (%s)",
                self._station,
                _why,
            )
        try:
            await self.connect()
        except Exception as e:
            logger.warning(
                "[vpn] startup connect failed (docker compose up) — retried on first free request / manual connect: %s",
                e,
            )
        finally:
            self._startup_connect_started_at = None

    async def stop(self) -> None:
        """Shutdown: persist state only. The tunnel is left running
        (it is compose-managed and survives proxy restarts).

        [Revue 19/08] ``_enabled`` is flipped to False: on the downscale
        path (stop() then stop_container()) a rotation still aimed at this
        manager — a shielded orphan, or a 429 that raced the pool-side
        retire — must refuse any docker work. ``_connect_next_impl`` raises
        RotationFailed when ``not self._enabled`` (VPN disabled gate), so
        this makes the existing guard effective for retiring managers. A
        fresh upscale builds NEW VPNManager instances (opencode
        ``_apply_station_count``), so the retired manager is never
        re-enabled."""
        # [audit 2026-10-30] Arrêt ordonné : couper d'abord les intentions,
        # abandonner coopérativement une rotation en vol, puis attendre les
        # tâches avant de laisser l'appelant supprimer le conteneur.
        self._desired_connected = False
        self._enabled = False
        self._started = False
        try:
            await self.request_rotation_cancel(cap=2.0)
        except Exception:
            pass

        async def _cancel_task(task) -> None:
            if task is None or task is asyncio.current_task():
                return
            task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
            except (asyncio.CancelledError, TimeoutError, Exception):
                pass

        for _attr in (
            "_startup_connect_task",
            "_watchdog_task",
            "_update_task",
            "_server_issue_recheck_task",
            "_socks_catchup_task",
            "_save_state_task",
            # [audit watchdog 2026-10-30] Si la rotation n'a pas quitté
            # proprement après le cap coopératif, on l'annule vraiment.
            "_rotation_task",
        ):
            _task = getattr(self, _attr, None)
            await _cancel_task(_task)
            try:
                setattr(self, _attr, None)
            except Exception:
                pass
        # Écriture synchrone : ne pas recréer une `_save_state_task` après
        # l'annulation de toutes les tâches.
        try:
            self._save_state_sync()
        except Exception:
            self.save_state()

    async def stop_container(self) -> None:
        """Downscale path only: stop the service, then DELETE the container."""
        self._docker_op_begin()
        try:
            compose_file = self._compose_file_path()
            result = await asyncio.to_thread(
                self._docker_run,
                ["compose", "-f", compose_file, "stop", self._compose_service],
                120,
                env=self._compose_env(),
            )
            if result.returncode != 0:
                logger.warning(
                    "[vpn] compose stop failed (continuing to rm): %s",
                    result.stderr.strip() or result.stdout.strip(),
                )
            rm = await asyncio.to_thread(self._docker_run, ["rm", "-f", self._docker_container], 120)
            if rm.returncode != 0 and "No such container" not in (rm.stderr or ""):
                raise RuntimeError(f"\u00e9chec suppression docker : {rm.stderr.strip() or rm.stdout.strip()}")
        finally:
            # [T108] Le conteneur est supprimé : la session NordVPN est fermée.
            # Sans cela, le compteur resterait haut et bloquerait les ouvertures
            # suivantes (plafond 7).
            _auth_session_closed(self._docker_container)
            self._docker_op_end()

    async def connect(self) -> None:
        """Bring the tunnel up: compose up + wait healthy + record IP."""
        # [audit 2026-10-30] A station disabled by config/stop must not be
        # recreated by heal/toggle/connect. Explicit start/connect endpoints
        # clear _disabled first (FleetController).
        if getattr(self, "_disabled", False):
            raise RuntimeError(f"station {getattr(self, '_station', '?')} is disabled")
        self._desired_connected = True
        async with self._lock:
            # [graceful-aurora LOT C] auth_cooling : le pilotage se tait
            # (la renégo spontanée suit son cours en tâche de fond).
            self._check_auth_cooldown_gate()
            if VPNState.is_up(self._status) and self._current_ip:
                return
            if not VPNState.can_transition(self._status, VPNState.CONNECTING):
                raise RuntimeError(f"Transition impossible de {self._status} vers connecting")
            self._set_status(VPNState.CONNECTING)
            self._error = None
            # [plan 30/08 Lot A1] ouvre la fenêtre warm-up : les sondes du boot
            # (tunnel pas encore établi derrière le SOCKS5 répondeur) ne doivent
            # pas charger le breaker.
            self._warmup_until = time.monotonic() + self._breaker_warmup_grace_s
            await _auth_gate(self._docker_container)
            try:
                await self._compose_up()
            finally:
                # [fix 2026-11-01] The slot covers the AUTH handshake, not
                # the health poll. Holding it through `_wait_healthy` (up to
                # 120 s) starved the other stations at boot: with 2 slots
                # and 6 stations, stations 3-6 waited minutes before their
                # compose even started and the watchdog cancelled them
                # ("startup connect bloqué > 180s"). Same contract as the
                # rotation path (_ensure_container releases right after the
                # docker primitive).
                _auth_connect_done()
            try:
                started_at = await self._wait_healthy(timeout=120)
                if started_at is None:
                    raise RuntimeError("gluetun non sain dans les 120s")
                if await self._check_auth_failed(started_at):
                    self._auth_failed = True
                    self._current_ip = None  # stale IP must not be served ([5])
                    _auth_record_failure()
                    raise RuntimeError("AUTH_FAILED - identifiants NordVPN rejetés")
                self._auth_failed = False
                # Boot with country rotation: pin the next country via the
                # control server — the SAME machine as rotation ([plan] A).
                # On failure the tunnel is already healthy and _finalize_ip
                # validates whatever country gluetun picked; the first
                # rotation re-pins.
                await self._pin_country_for_rotation()
                # Validate + commit a fresh IP (never recent on either
                # station): boot with containers still up forces a rotation
                # here, so the very first IP is recorded with a NEW identity
                # ([plan] C.1 — the old code never journalized the boot IP).
                # allow_stale=True arms the last-attempt acceptance inside
                # _finalize_ip: after two full container recreations a still-
                # recent IP is accepted rather than failing boot outright —
                # the safety valve that stops a constrained boot from
                # looping forever (the watchdog/update paths instead escalate
                # or roll back on False, so they must stay strict).
                if not await self._finalize_ip(allow_stale=True):
                    raise RuntimeError("impossible de finaliser une nouvelle IP via le tunnel")
                self._connected_at = time.monotonic()
                self._set_status(VPNState.CONNECTED)
                self._current_server = {
                    "name": self._docker_container,
                    "country": self._current_country or self._assigned_country(),
                }
                self._breaker_charge_success()  # ferme la fenêtre warm-up (A1)
                self._backoff.record_success()
                self._last_rotation_failed_at = None  # tunnel is up: clear cooldown
                self._last_rotation_error = None
                self._record_last_good()
                self._note_pool_health(True, cause="connected")
                self.save_state()
                logger.info("[vpn] connected — IP %s", self._current_ip)
            except asyncio.CancelledError:
                # Client disconnect mid-connect must not leave the state
                # stuck in CONNECTING ([17]).
                self._set_status(VPNState.ERROR)
                self._error = "connexion annulée"
                raise
            except Exception as e:
                self._set_status(VPNState.ERROR)
                self._error = str(e)
                # [plan 30/08 Lot A1] pendant la fenêtre warm-up (boot en
                # cours), l'échec ne charge pas le breaker — backoff conservé.
                self._breaker_charge_failure("connect")
                self._backoff.record_failure()
                logger.error("[vpn] connect failed: %s", e)
                raise

    def _check_rotation_storm(self) -> None:
        """[plan 30/08 Lot A4] Anti-churn : fenêtre glissante 1 h des
        rotations DÉMARRÉES. Au-delà de station_max_rotations_per_hour →
        cooldown storm (rotation_storm_cooldown_s) au lieu d'armer le breaker
        (tempête de 15 rotations en 18 min, incident station 3 du 30/08).

        Lève RotationFailed si un cooldown est actif ou si le seuil est
        dépassé ; sinon journalise le démarrage courant et retourne."""
        now_mono = time.monotonic()
        if now_mono < self._storm_cooldown_until:
            remaining = self._storm_cooldown_until - now_mono
            logger.warning(
                "[vpn] rotation refusée — storm cooldown station %s (%.0fs restantes)",
                self._station,
                remaining,
                extra={"storm_cooldown_until": self._storm_cooldown_until},
            )
            raise RotationFailed(f"rotation storm cooldown ({int(remaining)}s restant)")
        self._rotation_history = [t for t in self._rotation_history if now_mono - t < 3600.0]
        self._rotation_history.append(now_mono)
        if len(self._rotation_history) > self._max_rotations_per_hour:
            self._storm_cooldown_until = now_mono + self._rotation_storm_cooldown_s
            logger.warning(
                "[vpn] ROTATION STORM station %s : %d rotations/heure > %d —"
                " cooldown forcé %.0fs (anti-churn, plan 30/08 A4)",
                self._station,
                len(self._rotation_history),
                self._max_rotations_per_hour,
                self._rotation_storm_cooldown_s,
                extra={"storm_cooldown_until": self._storm_cooldown_until},
            )
            raise RotationFailed(
                f"rotation storm ({len(self._rotation_history)}/h > "
                f"{self._max_rotations_per_hour}) — cooldown {int(self._rotation_storm_cooldown_s)}s"
            )

    async def connect_next(self) -> str:
        """Rotate to a fresh IP — single-flight.

        Concurrent callers (429 bursts, quota-exhausted, manual
        /api/vpn/next) share one rotation: the first caller starts it, the
        others await the same task. One rotation at a time — no more
        cascades of docker restarts (previously up to N concurrent callers
        × 3 attempts each). The stored task reference also prevents
        mid-flight GC.

        Raises:
            RotationFailed: rotation refused (fail-fast cooldown after a
                recent failed rotation (CRITIC(6)) or circuit breaker open
                ([25])) or all attempts failed (CRITIC(5)). Callers must
                treat this as a real failure, never as a silent success.

        Returns:
            The new IP on success.
        """
        if self._rotation_task and not self._rotation_task.done():
            return await asyncio.shield(self._rotation_task)
        # [graceful-aurora LOT C] auth_cooling : pas de pilotage (la renégo
        # spontanée suit son cours) — AuthCoolingDownError ⊂ RotationFailed.
        self._check_auth_cooldown_gate()
        # Fail-fast cooldown: after a total rotation failure, refuse new
        # rotations for 300 s. Covers every rotation path (ensure_connected,
        # switch_ip, on_quota_exhausted, manual) instead of the old
        # per-caller timer in free_ip_pool only (CRITIC(6)).
        if self._last_rotation_failed_at is not None:
            since = time.monotonic() - self._last_rotation_failed_at
            if since < self._ROTATION_FAIL_COOLDOWN:
                raise RotationFailed(f"cooldown rotation actif ({self._ROTATION_FAIL_COOLDOWN - int(since)}s restant)")
        # Circuit breaker gate ([25]): no rotation while the breaker is open.
        if not self._circuit_breaker.is_available(self._docker_container):
            raise RotationFailed("circuit breaker ouvert — rotation ignorée")
        # [plan 30/08 Lot A4] Anti-churn : fenêtre glissante 1 h des rotations
        # DÉMARRÉES. Au-delà de station_max_rotations_per_hour → cooldown storm
        # (rotation_storm_cooldown_s) au lieu d'armer le breaker (tempête de
        # 15 rotations en 18 min, incident station 3 du 30/08).
        self._check_rotation_storm()
        task = asyncio.create_task(self._connect_next_impl())
        self._rotation_task = task
        self._rotation_started_at = time.monotonic()
        try:
            return await asyncio.shield(task)
        finally:
            if self._rotation_task is task:
                if task.done():
                    self._rotation_task = None
                    self._rotation_started_at = None
                else:
                    # [audit 2026-10-30] The caller was cancelled (client
                    # disconnect) but the shielded rotation is still running.
                    # Clearing the reference here made request_rotation_cancel
                    # blind: a downscale could delete the container while the
                    # detached job recreated it. Keep the reference until the
                    # task really finishes.
                    task.add_done_callback(self._clear_rotation_task_ref)

    def _clear_rotation_task_ref(self, task) -> None:
        if getattr(self, "_rotation_task", None) is task:
            self._rotation_task = None
            self._rotation_started_at = None

    async def request_rotation_cancel(self, cap: float = 5.0) -> None:
        """[v10 §14.1.2] Appelé par le downscale AVANT stop_container : pose
        le flag coopératif (checké aux checkpoints de _connect_next_impl) puis
        attend la fin de la rotation en vol (cap `cap` s). Aucun CancelledError
        sauvage chez les callers 429 — la rotation sort par RotationFailed."""
        self._rotation_cancel_requested = True
        task = getattr(self, "_rotation_task", None)
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=cap)
            except Exception:
                pass  # timeout/RotationFailed/cancel : on rend la main au teardown
        self._rotation_cancel_requested = False

    async def _connect_next_impl(self) -> str:
        """Actual rotation: compose up if the container is absent,
        else restart it. Validates the new IP (different from current and
        not in the last 10) with 3 attempts + backoff.

        Returns the new IP on success; raises RotationFailed otherwise
        (CRITIC(5)).
        """
        # [audit 2026-10-30] A new egress means a new peer hostname. Never
        # carry the previous host into the quality ledger; re-resolve it from
        # the logs once the tunnel is up.
        self._current_host = None
        self._last_host_resolve_at = 0.0
        async with self._lock:
            # [plan 30/08 Lot A1] ouvre la fenêtre warm-up AVANT la 1re
            # tentative : les probes du/nouveau tunnel naissant ne doivent pas
            # charger le breaker (incident 30/08 : 3 misses → station gelée).
            self._warmup_until = time.monotonic() + self._breaker_warmup_grace_s
            if not self._enabled:
                raise RotationFailed("VPN désactivé — rotation impossible")
            if not VPNState.can_transition(self._status, VPNState.CONNECTING):
                raise RuntimeError(f"Transition impossible de {self._status} vers connecting")

            old_ip = self._current_ip
            last_error: Exception | None = None
            # [plan 18/08 §C] per-rotation reset — the flag lives only for
            # this rotation's lifetime.
            self._rotation_probe_dead = False
            # [plan 18/08 §D] global wall: the whole rotation (all 3
            # attempts) burns at most rotation_max_duration before giving
            # up — the dead-tunnel incident ran 10-13 min with no bound.
            # Per-attempt floor of 1 s (max(1.0, remaining)) keeps a
            # near-deadline essay from being starved mid-primitive.
            deadline = self._now_fn() + self._rotation_max_duration
            # am.8 rotation-scoped op accounting: _docker_run's funnel
            # counts in-flight docker threads against this event so a
            # deadline can wait for their REAL end (asyncio.to_thread is
            # not cancellable) before the next attempt — a second
            # pin/compose must never race the first. Torn down in the
            # finally below (success, exhaustion, or client cancel).
            self._rotation_loop = asyncio.get_running_loop()
            self._rotation_op_event = asyncio.Event()
            self._rotation_op_count = 0

            async def _attempt() -> str:
                # [plan v10 §14.1.2] checkpoint d'abandon coopératif : un
                # downscale en cours ne doit pas voir sa station recréée.
                if self._rotation_cancel_requested:
                    raise RotationFailed("rotation annulée (downscale en cours)")
                # One rotation attempt: pin country via the control server
                # (a real reconnect when it works), else the legacy
                # container-restart branch; then probe a REAL IP through the
                # tunnel. Returns the new IP on success; raises on failure
                # (dead probe / unchanged / recent). Extracted so each
                # attempt can run under asyncio.wait_for(deadline).
                # Country rotation first: the control-server pin IS the
                # reconnect (PUT settings -> stop+start) and the cursor
                # always advances, so consecutive pins never repeat a
                # country. When the pin is unavailable or fails, fall
                # through to the legacy container-restart branch.
                pinned = await self._pin_country_for_rotation()
                if self._rotation_cancel_requested:
                    raise RotationFailed("rotation annulée (downscale en cours)")
                if pinned is None:
                    # [fiab 09/09] branche legacy COMPTÉE sous la gate : le
                    # restart container fait un vrai AUTH NordVPN, il prend
                    # un slot et le libère dès le restart lancé (le handshake
                    # AUTH part au start ; le wait_healthy ne fait que poller
                    # et ne doit pas bloquer un slot des minutes). Le pin
                    # control est gaté dans _control_pin_country — jamais deux
                    # slots tenus pour une seule rotation.
                    await _auth_gate()
                    try:
                        await self._ensure_container()
                    finally:
                        _auth_connect_done()
                    started_at = await self._wait_healthy(timeout=120)
                    if self._rotation_cancel_requested:
                        raise RotationFailed("rotation annulée (downscale en cours)")
                    if started_at is None:
                        raise RuntimeError("gluetun non sain après redémarrage")
                    if await self._check_auth_failed(started_at):
                        self._auth_failed = True
                        self._current_ip = None  # stale IP must not be served ([5])
                        _auth_record_failure()
                        raise RuntimeError("AUTH_FAILED après redémarrage")
                    self._auth_failed = False
                else:
                    # The pin polled status:running inside the control
                    # server — the tunnel is up; no container action.
                    self._auth_failed = False

                # Let the new tunnel stabilize before probing the IP
                await asyncio.sleep(
                    self._switch_delay * (random.uniform(0.8, 1.2) if not under_test() else 1.0)
                )  # [P3.5] jitter ±20% healthy

                new_ip = await self.get_public_ip()
                if not new_ip:
                    raise RuntimeError("impossible de déterminer l'IP publique")
                if self._rotation_cancel_requested:
                    raise RotationFailed("rotation annulée (downscale en cours)")
                # [review 18/08 §C] the probe ANSWERED — the tunnel
                # lives. Clear the latch: a later "IP unchanged"/
                # "recently used" failure is the lottery, not death,
                # and must not arm behind an earlier dead probe (the
                # final WARN would overstate — attempt 1 did answer).
                self._rotation_probe_dead = False
                if old_ip and new_ip == old_ip:
                    raise RuntimeError(f"IP inchangée après redémarrage ({new_ip})")
                if self._ip_recent(new_ip) and attempt < 2:
                    raise RuntimeError(f"IP {new_ip} récemment utilisée")

                # Success — advance the identity BEFORE journalizing so
                # the history entry carries the NEW face ([plan] C.2 —
                # the old order logged the pre-advance identity).
                self._current_ip = new_ip
                self._current_server = {
                    "name": self._docker_container,
                    "country": self._current_country or self._assigned_country(),
                }
                self._connected_at = time.monotonic()
                self._set_status(VPNState.CONNECTED)
                self._total_switches += 1
                self._record_ip_change(new_ip)
                self._advance_identity()
                self._ip_history.append(
                    {
                        "ip": new_ip,
                        "server": self._docker_container,
                        "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        "identity": self._live_identity.get("impersonate") or "",
                        "identity_index": self._identity_index,
                    }
                )
                self._ip_history = self._ip_history[-100:]
                # [plan 30/08 Lot A1] symétrie warm-up : 1er probe réussi →
                # record_success immédiat + fermeture de la fenêtre de grâce.
                self._breaker_charge_success()
                self._backoff.record_success()
                self._last_rotation_failed_at = None  # success: clear cooldown
                self._last_rotation_error = None
                self._rotation_probe_dead = False  # success: tunnel answers
                self.save_state()
                logger.info("[vpn] rotated → IP %s (switch #%d)", new_ip, self._total_switches)
                return new_ip

            deadline_hit = False
            try:
                for attempt in range(3):
                    if self._now_fn() >= deadline:
                        # The wall is gone — a new attempt could only
                        # overshoot it. last_error may still be None when
                        # the wall expired before the first attempt.
                        deadline_hit = True
                        last_error = last_error or RuntimeError("délai de rotation dépassé")
                        break
                    remaining = deadline - self._now_fn()
                    self._set_status(VPNState.CONNECTING)
                    self._error = None
                    try:
                        new_ip = await asyncio.wait_for(_attempt(), max(1.0, remaining))
                    except asyncio.CancelledError:
                        # Client disconnect mid-rotation must not leave the
                        # state stuck in CONNECTING ([17]).
                        self._set_status(VPNState.ERROR)
                        self._error = "rotation annulée par déconnexion client"
                        raise
                    except TimeoutError:
                        # The attempt burnt its budget. am.8: whatever
                        # docker op it left running is NOT finished
                        # (to_thread cannot be cancelled) — wait for its
                        # real end so the next attempt (or the repair rung)
                        # never races it. The loop-top check then decides:
                        # budget left → next attempt, else bail.
                        deadline_hit = True
                        last_error = RuntimeError("délai de rotation dépassé")
                        # [plan 30/08 Lot A1] timeout pendant la fenêtre
                        # warm-up (boot lent) → ignoré par le breaker.
                        self._breaker_charge_failure(f"rotation attempt {attempt + 1} timeout")
                        self._backoff.record_failure()
                        logger.warning(
                            "[vpn] rotation attempt %d/3 hit the %.0f s wall — draining in-flight docker op",
                            attempt + 1,
                            self._rotation_max_duration,
                        )
                        await self._await_rotation_ops_drained()
                    except Exception as e:
                        last_error = e
                        if "could not determine public IP" in str(e) or "impossible de déterminer l'IP publique" in str(
                            e
                        ):
                            # The rotation died asking for a REAL IP through
                            # the tunnel — the tunnel itself is dead (the
                            # 445 s stall class, incident 18/08 S2). NOT set
                            # on "IP unchanged"/"recently used": those prove
                            # the tunnel answers.
                            self._rotation_probe_dead = True
                        # [plan 30/08 Lot A1] ignoré par le breaker pendant
                        # la fenêtre warm-up (backoff toujours armé).
                        self._breaker_charge_failure(f"rotation attempt {attempt + 1}")
                        self._backoff.record_failure()
                        logger.warning("[vpn] rotation attempt %d/3 failed: %s", attempt + 1, e)
                        if attempt < 2:
                            # Cap the retry pause to the remaining wall so a
                            # late backoff (≤ 60 s) cannot push the rotation
                            # past its deadline. Recompute against the LIVE
                            # wall: the pre-try `remaining` predates this
                            # failed attempt and could overshoot it by up to
                            # the attempt's own duration (review 18/08).
                            remaining = max(0.0, deadline - self._now_fn())
                            await asyncio.sleep(min(self._backoff.delay, max(0.05, remaining)))
                    else:
                        return new_ip
            finally:
                # [plan 18/08 §D] tear down the rotation-scoped op
                # accounting (success, exhaustion, or client cancel). A
                # racing thread's funnel keeps its own loop/event refs and
                # call_soon_threadsafe is safe after this (no-op loop).
                self._rotation_loop = None
                self._rotation_op_event = None
                self._rotation_op_count = 0
                # [review 18/08] bump the funnel generation: any thread that
                # is STILL inside subprocess.run belongs to this rotation and
                # must not decrement into the next rotation's accounting.
                self._rotation_op_generation += 1

            self._set_status(VPNState.ERROR)
            if deadline_hit:
                self._error = (
                    f"Rotation IP abandonnée après {self._rotation_max_duration:.0f}s"
                    f" (délai dépassé ; dernier : {last_error})"
                )
            else:
                self._error = f"Échec rotation IP après 3 tentatives (dernier : {last_error})"
            logger.error("[vpn] %s", self._error)
            # CRITIC(5): a failed rotation is a failure, not a silent None —
            # raise so callers can react honestly. Also arm the fail-fast
            # cooldown (CRITIC(6)) so we don't hammer a dead tunnel.
            self._last_rotation_failed_at = time.monotonic()
            self._last_rotation_error = f"{type(last_error).__name__}: {last_error}"
            # [plan 18/08 §C] the rotation gave up AND the tunnel never
            # answered the IP probe: hand off to the egress watchdog —
            # arm it + wake it so the repair starts on the next tick
            # (~1 s), not after N idle ticks (the incident's 11 min 45 s
            # stall: the dead rotation then went silent). max() keeps the
            # counter monotone (idempotent — an already-armed counter
            # stays where it is); no manual reset: the tick's light probe
            # is the single authority and clears it on recovery. No
            # skipped-tick trace reset needed — the guard is per-ROTATION
            # task (_skipped_rotation_task, commit 1), and this arm runs
            # inside the dying rotation itself.
            if self._rotation_probe_dead:
                # [audit 2026-10-30] Passer par le chemin d'armement commun :
                # compteur, timestamp de signal et event sont ainsi cohérents
                # avec un échec de requête free (l'ancien code sautait
                # `_last_conn_failure_at` et `_conn_failure_signal_count`).
                self.arm_egress_watchdog()
                logger.warning(
                    "[vpn] rotation died on a dead tunnel - egress watchdog armed (real IP probe never answered)"
                )
            raise RotationFailed(self._error)

    # [P6] connect_wait supprimé : 0 appelant prod (audit 2026-08-26) —
    # le chemin externe passe par _wait_healthy / _finalize_ip.

    async def disconnect(self) -> None:
        """Disconnect: update state + persist. Never stops the container —
        the tunnel is owned by docker-compose and stays up.

        [roadmap] ``_desired_connected=False`` empêche le watchdog/refresh de
        repasser immédiatement en CONNECTED : un disconnect explicite est un
        état voulu, pas une simple photo mémoire.
        """
        self._desired_connected = False
        async with self._lock:
            if self._status == VPNState.DISCONNECTED:
                self.save_state()
                return
            self._set_status(VPNState.DISCONNECTING, force=True)
            self._current_ip = None
            self._connected_at = None
            self._set_status(VPNState.DISCONNECTED, force=True)
            self.save_state()
            logger.info("[vpn] disconnected (tunnel left running, compose-managed)")

    # ── State transitions + events ─────────────────────────────

    def _set_status(self, status, *, force: bool = False) -> None:
        """Transition to ``status``, publishing a vpn_event on change
        (dashboard SSE). No-op when the status is unchanged — only REAL
        transitions surface, so kill/restart bursts coalesce naturally.

        [roadmap] Anti-flap : ``StatusDebouncer`` retarde les transitions
        error/degraded quand le tunnel est déjà routable. ``force=True`` est
        réservé aux opérations explicites (stop/disconnect) et aux tests qui
        veulent l'état immédiat.
        """
        raw = str(status)
        debouncer = getattr(self, "_status_debouncer", None)
        if debouncer is not None:
            # Les tests/anciens appelants peuvent avoir écrit _status
            # directement : resynchronise la base du debouncer.
            if debouncer.stable != str(self._status):
                debouncer.stable = str(self._status)
            if force:
                debouncer.force(raw, time.monotonic())
                status = raw
            else:
                target = debouncer.observe(raw, time.monotonic())
                if target == str(self._status):
                    return
                status = target
        if (
            not force
            and str(status) == VPNState.CONNECTED
            and str(self._status) == VPNState.DEGRADED
            and time.monotonic() < float(getattr(self, "_degraded_hold_until", 0.0))
        ):
            # [roadmap] Hold-down anti-flap : un degraded récent ne doit pas
            # repasser connected sur un simple clear de stale error.
            return
        if status == self._status:
            return
        if str(status) == VPNState.DEGRADED:
            try:
                _hold = float(getattr(getattr(self, "_health_policy", None), "degraded_hold_s", 0.0) or 0.0)
            except Exception:
                _hold = 0.0
            self._degraded_hold_until = time.monotonic() + _hold if _hold > 0 else 0.0
        self._status = status
        if not VPNState.is_up(str(status)):
            self._evidence_epoch = getattr(self, "_evidence_epoch", 0) + 1
        if str(status) == VPNState.CONNECTING:
            if getattr(self, "_connect_started_at", None) is None:
                self._connect_started_at = time.monotonic()
        else:
            self._connect_started_at = None
        # [stabilité 25/08] chrono de connexion : démarre à la PREMIÈRE
        # transition vers connected après une déconnexion (monotone — pas de
        # reset à chaque clignotement ERROR↔CONNECTED, sinon "connecté 0s").
        # [graceful-aurora] degraded = up : arme aussi le chrono (sinon
        # "connecté 0s" permanent sur une station durablement dégradée).
        if status in (VPNState.CONNECTED, VPNState.DEGRADED) and self._connected_at is None:
            self._connected_at = time.monotonic()
        self._publish_vpn_event()

    def _publish_vpn_event(self) -> None:
        """Broadcast the VPN event to SSE subscribers. Fail-open:
        dashboard module import or publish errors must never crash a VPN
        state transition.

        [P4.4 perf] payload compact {station,status,ip,server} au lieu du
        `get_status()` complet — consommateur vérifié `app.js:2692-2718`
        garde `station||status||vpn_status` puis re-fetch, donc compact sûr."""
        try:
            from dashboard.events import get_event_manager

            compact = {
                "station": self._station,
                "status": str(self._status),
                "ip": self._current_ip,
                "server": self._current_server.get("name")
                if isinstance(self._current_server, dict) and self._current_server
                else None,
            }
            get_event_manager().publish("vpn_event", compact)
        except Exception as e:
            logger.debug("[vpn] vpn_event publish skipped: %s", e)

    def _on_container_event(self, event: dict) -> None:
        """Handle a docker event for THIS station's container (loop context).

        Every status change wakes the watchdog so recovery starts
        immediately instead of on the next interval tick. A die/stop/kill
        of a CONNECTED container flips the state to ERROR right away --
        guarded so an in-flight rotation (CONNECTING) keeps its own
        outcome instead of being corrupted by the event.
        """
        try:
            # [P3 perf] compteur d'events depuis le dernier tick watchdog :
            # 0 → le tick sain saute le refresh docker lourd (inspect+logs),
            # la détection temps réel restant assurée par CE watcher.
            self._docker_events_since_tick = getattr(self, "_docker_events_since_tick", 0) + 1
            if self._watchdog_event is not None:
                self._watchdog_event.set()  # not awaited -- simply wake the loop
            status = event.get("status")
            if status in ("die", "stop", "kill") and VPNState.is_up(self._status):
                if getattr(self, "_docker_ops_in_flight", 0) > 0:
                    logger.debug("[vpn] ignoring self-induced container event %s (ops in flight)", status)
                else:
                    self._set_status(VPNState.ERROR)
                    self._error = f"événement conteneur {status} -- VPN hors ligne"
        except Exception as e:
            logger.debug("[vpn] container event handling failed: %s", e)

    # ── Status & health ────────────────────────────────────────

    def _auth_check_supports_text(self) -> bool:
        """[v10 §14.1.10] True si ``_check_auth_failed`` accepte le kwarg
        ``text`` (fetch partagé). Mémoïsé par instance — les stubs de test
        sans le paramètre déclenchent le chemin historique automatiquement."""
        flag = getattr(self, "_auth_check_text_flag", None)
        if flag is None:
            import inspect as _inspect

            try:
                flag = "text" in _inspect.signature(self._check_auth_failed).parameters
            except (TypeError, ValueError):
                flag = False
            try:
                self._auth_check_text_flag = bool(flag)
            except Exception:
                pass
        return bool(flag)

    async def refresh_status(self, force: bool = False) -> dict:
        """Reconcile state with container reality:
        - container absent          → disconnected
        - container not running     → error
        - AUTH_FAILED in recent logs → error + auth_failed
        - tunnel answering          → connected (IP refreshed)

        Cache ([37]): within _STATUS_CACHE_SECONDS of a completed refresh,
        return the live in-memory state instead of re-probing docker —
        get_status() reads current fields, so only the docker/network probe
        is deferred (≤5 s staleness, fine for the dashboard's 10 s poll).
        Pass force=True from paths that must see reality immediately
        (startup reconcile, image update apply/rollback).
        """
        if not getattr(self, "_desired_connected", True):
            return self.get_status()
        if (
            not force
            and self._last_status_refresh_at is not None
            and time.monotonic() - self._last_status_refresh_at < self._STATUS_CACHE_SECONDS
        ):
            return self.get_status()
        self._last_status_refresh_at = time.monotonic()
        info = await self._docker_inspect()
        # [extern-detect] zéro coût : inspect déjà payé ci-dessus.
        try:
            self._detect_external_container_change(info)
        except Exception:
            pass
        if not info:
            _confirmed_absent = False
            for _ in range(2):
                await asyncio.sleep(1)
                info2 = await self._docker_inspect()
                if info2:
                    info = info2
                    break
            else:
                try:
                    ps = await asyncio.to_thread(self._docker_run, ["ps", "-a", "--format", "{{.Names}}"], 10)
                    names = [ln.strip() for ln in (ps.stdout or "").splitlines() if ln.strip()]
                    _confirmed_absent = self._docker_container not in names and ps.returncode == 0
                except Exception:
                    _confirmed_absent = False
                if not _confirmed_absent:
                    logger.debug(
                        "[vpn] docker inspect transient failure for %s — keeping %s",
                        self._docker_container,
                        self._status,
                    )
                    return self.get_status()
            if not info and _confirmed_absent:
                if self._status != VPNState.DISCONNECTED:
                    logger.warning("[vpn] container %s not found (confirmed via ps -a)", self._docker_container)
                try:
                    self._egress_state = "tunnel_down"
                except Exception:
                    pass
                self._set_status(VPNState.DISCONNECTED)
                self._current_ip = None
                self._error = None
                return self.get_status()
            if not info:
                return self.get_status()

        if not info.get("running"):
            try:
                self._egress_state = "tunnel_down"
            except Exception:
                pass
            self._set_status(VPNState.ERROR)
            self._error = "conteneur arrêté"
            return self.get_status()

        # [plan v10 §14.1.10] un SEUL docker logs pour auth+server_issue
        # (même fenêtre started_at) — budget subprocess watchdog ÷2.
        # Détection de signature : les sous-classes/stubs qui n'exposent pas
        # ``text`` retombent sur les appels séparés historiques.
        _started_at = info.get("started_at", "")
        if _started_at and self._auth_check_supports_text():
            _res = await asyncio.to_thread(
                self._docker_run,
                [
                    "logs",
                    "--since",
                    _started_at,
                    "--tail",
                    str(max(100, int(getattr(self._health_policy, "log_scan_tail", 2000)))),
                    self._docker_container,
                ],
                30,
            )
            _shared_log = _res.stdout if _res.returncode == 0 else None
            auth_failed = await self._check_auth_failed(_started_at, text=_shared_log)
            server_issue = await self._check_server_issue(_started_at, text=_shared_log) if not auth_failed else False
        else:
            auth_failed = await self._check_auth_failed(_started_at)
            server_issue = await self._check_server_issue(_started_at) if not auth_failed else False
        if auth_failed or server_issue:
            # [graceful-aurora LOT E] compteurs pin. Les AUTH restent
            # comptées par refresh ; les RESETS sont dédupliqués par
            # timestamp d'événement plus bas — sinon le même log ancien,
            # relu à chaque refresh, gonflait `_pin_resets_1h` (6-7/h
            # artificiels) et déclenchait un widen + degraded perpétuel.
            if auth_failed:
                try:
                    self._feed_pin_windows(True, False)
                except Exception:
                    pass
            # [graceful-aurora LOT A] reset récent (≤ grace) + pas de AUTH :
            # micro-coupure ~10 s → degraded routable + recheck différé,
            # jamais error collé. Rollback : server_issue_recheck=false.
            _stale_issue = False
            if server_issue and not auth_failed:
                try:
                    _grace = float(getattr(self, "_server_issue_grace_s", 25.0))
                except Exception:
                    _grace = 25.0
                _shared_txt = None
                try:
                    _shared_txt = _shared_log  # type: ignore[name-defined]
                except Exception:
                    _shared_txt = None
                _age, _healed = self._server_issue_grace_info(_shared_txt)
                # Dédup : un reset n'est compté qu'une fois, quand son
                # timestamp d'événement avance réellement.
                _event_at = None
                try:
                    _event_at = self._now_fn() - float(_age)
                    _last_event = getattr(self, "_last_pin_reset_event_at", None)
                    _new_reset = _last_event is None or _event_at > float(_last_event) + 2.0
                except Exception:
                    _new_reset = True
                if _new_reset and not _healed:
                    if _event_at is not None:
                        self._last_pin_reset_event_at = _event_at
                    try:
                        self._feed_pin_windows(False, True)
                    except Exception:
                        pass
                # Un reset VIEUX de plus que la grâce et jamais ré-émis ne
                # doit pas condamner la station à un degraded perpétuel :
                # il sera arbitré par l'egress réel plus bas (OK → guéri,
                # KO → error inchangé).
                _stale_issue = bool(_age is not None and _age > _grace)
                try:
                    self._last_reset_age_s = _age
                except Exception:
                    pass
                if _healed:
                    # INIT postérieur = guérison prouvée → pas d'error du tout,
                    # on retombe sur le chemin nominal ci-dessous.
                    server_issue = False
                elif _age is not None and _age <= _grace and bool(getattr(self, "_server_issue_recheck", True)):
                    self._auth_failed = False
                    self._server_issue = True
                    self._server_issue_pending = True
                    try:
                        self._degraded_reason = "reset-recent"
                        self._egress_state = self._egress_state or "unknown"
                    except Exception:
                        pass
                    # L'IP courante reste servable (renégo ~10 s) : ne pas la
                    # purger comme sur le chemin error.
                    self._error = "serveur VPN instable (reset récent) — ré-évaluation en cours"
                    try:
                        if VPNState.can_transition(self._status, VPNState.DEGRADED):
                            self._set_status(VPNState.DEGRADED)
                        else:
                            self._set_status(VPNState.DEGRADED)
                    except Exception:
                        self._set_status(VPNState.DEGRADED)
                    logger.warning(
                        "[vpn] server_issue récent (âge %.0fs ≤ %.0fs) — degraded, recheck programmé",
                        _age,
                        _grace,
                    )
                    self._schedule_server_issue_recheck()
                    return self.get_status()
            if auth_failed or server_issue:
                self._auth_failed = auth_failed
                self._server_issue = server_issue
                try:
                    self._server_issue_pending = False
                except Exception:
                    pass
                # [audit 2026-09-09 P0-1/P0-3] voie TLS NON-auth : le scan
                # docker logs peut voir des resets de la voie secondaire OV
                # (cascade/pin) alors que le stack effectif porte du trafic
                # (cas s4 : WG up + egress OK, 189 resets/h). Avant de coller
                # error + purger l'IP, sonder l'egress réel :
                #  - egress OK → DEGRADED routable "pin-loop", IP gardée, et
                #    on laisse _maybe_pin_widen() casser la boucle (P0-2) ;
                #  - egress KO → error historique inchangé (vrai tunnel down).
                # AUTH_FAILED garde toujours le chemin error strict (P0-3 ne
                # s'applique qu'au non-auth).
                if not auth_failed:
                    try:
                        _egress_ok = await self._egress_route_ok()
                    except Exception:
                        _egress_ok = False
                    try:
                        _n_recent_resets = sum(
                            1 for _t in (getattr(self, "_pin_resets_1h", None) or []) if self._now_fn() - _t < 3600.0
                        )
                    except Exception:
                        _n_recent_resets = 0
                    _pin_loop_active = _n_recent_resets >= int(getattr(self, "_pin_widen_resets", 6))
                    if _egress_ok and _stale_issue and not _pin_loop_active:
                        # Reset ancien (> grâce), jamais ré-émis, egress réel
                        # OK et aucun compteur de boucle : la station est
                        # guérie. Sans cette branche, le même log restait
                        # dans la fenêtre et ré-armait le marqueur secondaire
                        # à chaque refresh → degraded perpétuel (s6, 31 min
                        # observées).
                        self._egress_state = "tunnel_up_full"
                        self._last_effective_ok_at = time.monotonic()
                        self._server_issue = False
                        self._server_issue_pending = False
                        self._secondary_path_issue = False
                        # On conserve `_secondary_path_issue_until` : le hold
                        # anti-flap restant doit expirer avant le retour à
                        # CONNECTED (fait par le watchdog au tick suivant).
                        self._error = None
                        self._degraded_reason = None
                        try:
                            self._egress_socks_pending = False
                        except Exception:
                            pass
                        # Le même log ancien est relu à chaque refresh : INFO
                        # seulement au premier événement, debug ensuite (sinon
                        # ~12 lignes/min par station guérie).
                        _heal_log = logger.info if _new_reset else logger.debug
                        _heal_log(
                            "[vpn] s%s reset ancien (>%.0fs) + egress OK — guéri",
                            getattr(self, "_station", "?"),
                            _grace,
                        )
                        # Si le hold anti-flap est encore actif, on laisse le
                        # watchdog repasser CONNECTED à son expiration. Sinon
                        # on rétablit immédiatement (preuve egress réelle).
                        if not self._secondary_path_active():
                            self._set_status(VPNState.CONNECTED, force=True)
                        # Return obligatoire : le code egress-KO ci-dessous
                        # collerait sinon ERROR sur un tunnel qui sert.
                        return self.get_status()
                    elif _egress_ok:
                        self._egress_state = "tunnel_up_full"
                        self._last_effective_ok_at = time.monotonic()
                        try:
                            self._degraded_reason = "pin-loop"
                            self._egress_socks_pending = False
                        except Exception:
                            pass
                        self._error = "resets voie secondaire (pin instable) — tunnel effectif OK, dégradé routable"
                        try:
                            if VPNState.can_transition(self._status, VPNState.DEGRADED):
                                self._set_status(VPNState.DEGRADED)
                            else:
                                self._set_status(VPNState.DEGRADED)
                        except Exception:
                            self._set_status(VPNState.DEGRADED)
                        # [roadmap] Marqueur explicite : tant que la voie
                        # secondaire produit des resets, le watchdog ne doit
                        # pas effacer l'état degraded à chaque tick.
                        self._secondary_path_issue = bool(str(getattr(self, "_stack_effective", "") or "") != "openvpn")
                        try:
                            _hold = float(
                                getattr(
                                    getattr(self, "_health_policy", None),
                                    "secondary_path_hold_s",
                                    0.0,
                                )
                                or 0.0
                            )
                        except Exception:
                            _hold = 0.0
                        self._secondary_path_issue_until = time.monotonic() + _hold if _hold > 0 else 0.0
                        self._current_server = {
                            "name": self._docker_container,
                            "country": self._current_country or self._assigned_country(),
                        }
                        # [roadmap] bruit : ces resets sont une information de
                        # voie secondaire, pas une erreur du tunnel effectif.
                        logger.debug(
                            "[vpn] s%s resets voie secondaire mais egress OK (stack %s) — degraded pin-loop, IP gardée",
                            getattr(self, "_station", "?"),
                            getattr(self, "_stack_effective", "?"),
                        )
                        # [P0-2] la voie error court-circuitait
                        # _maybe_pin_widen() (appelée plus bas, chemin nominal
                        # uniquement) : seuils atteints mais widen jamais
                        # déclenché. On l'appelle ici pour casser la boucle.
                        try:
                            await self._maybe_pin_restore()
                            await self._maybe_pin_widen()
                        except Exception:
                            pass
                        return self.get_status()
                    # [P0-3] egress KO : qualifier le message selon le stack
                    # effectif — un reset OV sur une station WG n'est pas un
                    # "serveur injoignable" du tunnel effectif.
                    self._secondary_path_issue = False
                    self._secondary_path_issue_until = 0.0
                    try:
                        _stack_eff = str(getattr(self, "_stack_effective", "") or "")
                    except Exception:
                        _stack_eff = ""
                    _qual = (
                        " (resets voie secondaire OV, stack effectif %s — tunnel effectif down)" % _stack_eff
                        if _stack_eff and _stack_eff != "openvpn"
                        else ""
                    )
                    self._set_status(VPNState.ERROR)
                    self._error = (
                        "Serveur VPN injoignable - échec négociation TLS (liste serveurs obsolète ?)%s" % _qual
                    )
                    self._current_ip = None  # stale IP must not be served ([5])
                    logger.error("[vpn] %s", self._error)
                    return self.get_status()
                self._set_status(VPNState.ERROR)
                self._error = "AUTH_FAILED - identifiants NordVPN rejetés"
                self._current_ip = None  # stale IP must not be served ([5])
                logger.error("[vpn] %s", self._error)
                return self.get_status()
        self._auth_failed = False
        self._server_issue = False
        if not self._secondary_path_active():
            self._secondary_path_issue = False
        try:
            # Guérison : un refresh réussi efface le pending (le statut
            # error historique restait collé ; ici on ne touche PAS à
            # _last_rotation_error — cf. LOT B pour son effacement ciblé).
            self._server_issue_pending = False
        except Exception:
            pass

        # [plan 20/08] Gluetun healthcheck-restart churn: the SOCKS5 egress
        # probe samples the LIVE windows of a marginal tunnel and stays
        # silent while the internal healthcheck loops restarts (~12 s).
        # The log scan sees the loop; arming the egress watchdog routes it
        # into the existing recovery chain (fresh IP/country → restart →
        # flip). Not an ERROR state: the tunnel may be answering right now.
        # [v10 §14.1.10] scan CADENCÉ à 60 s (le plus coûteux : full logs) —
        # un recovery force un re-scan immédiat via _churn_next_due=0.
        if self._now_fn() >= self._churn_next_due:
            churn = await self._check_restart_churn(self._restart_churn_window_min)
            self._churn_next_due = self._now_fn() + 60.0
        else:
            churn = self._restart_churn  # état courant conservé entre scans
        self._restart_churn = churn
        if churn:
            self.arm_egress_watchdog()

        # Control server first: 2 short docker-exec calls, self-reported
        # truth from gluetun itself — no egress needed, answers even when
        # the tunnel is half-dead. Country comes from OUR pinned state (the
        # control API discloses credentials via GET /v1/vpn/settings — we
        # never call it). SOCKS5 probe remains the fallback.
        # [graceful-aurora LOT E] élargissement/restauration du pin pays.
        try:
            await self._maybe_pin_restore()
            await self._maybe_pin_widen()
        except Exception:
            pass
        if self._control_enabled:
            ctl = await self._control_status()
            if ctl is True:
                ctl_ip = await self._control_public_ip()
                if ctl_ip:
                    # [audit 2026-09-09 — fast-path boot] une IP servie sans
                    # trace (ni registre partagé anti-réutilisation, ni entrée
                    # d'historique avec sa vraie identité) est une IP
                    # fantôme : le pool peut la réattribuer ailleurs et la
                    # durée connectée dérive d'un repli instable. La voie
                    # connect() historique journalise via _finalize_ip →
                    # _commit_ip ; on journalise ici de la même façon, SANS
                    # avancer l'identité (pas de rotation au boot — on
                    # constate le tunnel existant, on ne le fait pas tourner).
                    if ctl_ip != self._current_ip:
                        # [tâche 2 — fast-path boot] journaliser l'IP adoptée :
                        # _adopt_boot_ip() = même contrat que _commit_ip()
                        # (registre + historique + persist) SANS _advance_identity
                        # (pas de rotation au boot — on constate, on ne tourne
                        # pas). Le fallback try/except garde l'affectation
                        # nue si une frontière (registre partagé, disque)
                        # lève : refresh_status reste fail-soft.
                        try:
                            if not self._adopt_boot_ip(ctl_ip):
                                self._current_ip = None
                                self._error = f"duplicate IP {ctl_ip}"
                                self._set_status(VPNState.ERROR)
                        except Exception:
                            self._current_ip = ctl_ip
                    # [stabilité 25/08] NE PAS remettre le chrono à zéro ici :
                    # refresh_status tourne à chaque tick. Le chrono est piloté
                    # par _set_status (transition -> CONNECTED) uniquement.
                    # [graceful-aurora LOT F] ordre de sondage :
                    # tunnel → publicip → SOCKS (le HTTP est déjà couvert par
                    # le reconcile watchdog ; son verdict ne change pas la
                    # classification). Kill-switch : socks_down_routable=false
                    # = chemin historique (CONNECTED direct, zéro sonde extra).
                    _routable_socks_down = bool(getattr(self, "_socks_down_routable", True))
                    if _routable_socks_down and self._needs_egress_check():
                        try:
                            _socks_ok = await self._egress_route_ok()
                        except Exception:
                            _socks_ok = True  # doute → pas de dégradation
                        if _socks_ok:
                            self._egress_state = "tunnel_up_full"
                            try:
                                self._egress_socks_pending = False
                                if getattr(self, "_degraded_reason", None) == "socks-down":
                                    self._degraded_reason = None
                            except Exception:
                                pass
                        else:
                            # tunnel UP + SOCKS5 KO (cas S6) : grace light
                            # avant de declarer — un handshake froid isole
                            # (timeouts) ne rougit pas la GUI : confirmation
                            # legere bornee par le budget (pattern watchdog).
                            try:
                                _pending_at_entry = bool(getattr(self, "_egress_socks_pending", False))
                            except Exception:
                                _pending_at_entry = False
                            try:
                                _light_alive = await asyncio.wait_for(
                                    self._probe_tunnel_light(),
                                    self._ip_probe_budget,
                                )
                            except Exception:
                                _light_alive = False
                            if _light_alive and not _pending_at_entry:
                                # Premier doute, tunnel vivant : rester
                                # CONNECTED avec pending — le fond confirmera
                                # au prochain tick, pas de degradation GUI.
                                try:
                                    self._egress_socks_pending = True
                                except Exception:
                                    pass
                                try:
                                    self._launch_socks_catchup()
                                except Exception:
                                    pass
                                self._egress_state = "tunnel_up_full"
                            else:
                                # Doute confirme 2 ticks de suite, ou tunnel
                                # vraiment KO : dégradé routable — l'IP reste
                                # servie, jamais d'error. Le fond fait
                                # retomber le pending sans bloquer les ticks.
                                self._egress_state = "tunnel_up_socks_down"
                                try:
                                    self._egress_socks_pending = True
                                    self._degraded_reason = "socks-down"
                                except Exception:
                                    pass
                                try:
                                    self._launch_socks_catchup()
                                except Exception:
                                    pass
                                self._error = "tunnel UP mais egress SOCKS5 KO — dégradé routable"
                                try:
                                    if VPNState.can_transition(self._status, VPNState.DEGRADED):
                                        self._set_status(VPNState.DEGRADED)
                                    else:
                                        self._set_status(VPNState.DEGRADED)
                                except Exception:
                                    self._set_status(VPNState.DEGRADED)
                                self._current_server = {
                                    "name": self._docker_container,
                                    "country": self._current_country or self._assigned_country(),
                                }
                                return self.get_status()
                    else:
                        self._egress_state = "tunnel_up_full"
                    # [graceful-aurora LOT C] auth_cooling + IP servie →
                    # degraded/auth_cooling routable (le pilotage est gelé,
                    # le trafic continue).
                    if self._auth_cooling():
                        try:
                            self._degraded_reason = "auth-cooling"
                        except Exception:
                            pass
                        self._error = "cooldown AUTH local — dégradé routable"
                        try:
                            if VPNState.can_transition(self._status, VPNState.DEGRADED):
                                self._set_status(VPNState.DEGRADED)
                            else:
                                self._set_status(VPNState.DEGRADED)
                        except Exception:
                            self._set_status(VPNState.DEGRADED)
                        self._current_server = {
                            "name": self._docker_container,
                            "country": self._current_country or self._assigned_country(),
                        }
                        return self.get_status()
                    try:
                        if getattr(self, "_degraded_reason", None) in (
                            "socks-down",
                            "auth-cooling",
                        ):
                            self._degraded_reason = None
                    except Exception:
                        pass
                    self._set_status(VPNState.CONNECTED)
                    self._error = None
                    self._current_server = {
                        "name": self._docker_container,
                        "country": self._current_country or self._assigned_country(),
                    }
                    return self.get_status()
            elif ctl is False:
                # gluetun itself reports the VPN stopped — honest error, no
                # SOCKS5 probe needed.
                try:
                    self._egress_state = "tunnel_down"
                except Exception:
                    pass
                self._set_status(VPNState.ERROR)
                self._error = "serveur de contrôle gluetun signale VPN arrêté"
                return self.get_status()
            # ctl is None (control server unreachable) → fall through to the
            # SOCKS5 probe below; "can't ask" must not read as "stopped".
            # warm-avalanche Q8 garde défensive: 401 récent (<30s) arme watchdog même si ctl is None
            if self._control_last_401_at and time.time() - self._control_last_401_at < 30:
                logger.debug("[vpn] refresh_status ctl None but 401 <30s → arm watchdog station %s", self._station)
                self.arm_egress_watchdog()
                try:
                    if self._watchdog_event is not None:
                        self._watchdog_event.set()
                except Exception:
                    pass

        ip = await self.get_public_ip()
        if ip:
            self._current_ip = ip
            # [stabilité 25/08] voir ci-dessus : le chrono est piloté par
            # _set_status (transition -> CONNECTED), pas par refresh_status.
            # [graceful-aurora LOT C] même mapping auth_cooling qu'au-dessus.
            if self._auth_cooling():
                try:
                    self._egress_state = "tunnel_up_full"
                    self._degraded_reason = "auth-cooling"
                except Exception:
                    pass
                self._error = "cooldown AUTH local — dégradé routable"
                try:
                    if VPNState.can_transition(self._status, VPNState.DEGRADED):
                        self._set_status(VPNState.DEGRADED)
                    else:
                        self._set_status(VPNState.DEGRADED)
                except Exception:
                    self._set_status(VPNState.DEGRADED)
                self._current_server = {
                    "name": self._docker_container,
                    "country": self._current_country or self._assigned_country(),
                }
                return self.get_status()
            try:
                self._egress_state = "tunnel_up_full"
            except Exception:
                pass
            self._set_status(VPNState.CONNECTED)
            self._error = None
            self._current_server = {
                "name": self._docker_container,
                "country": self._current_country or self._assigned_country(),
            }
        else:
            try:
                self._egress_state = "tunnel_down"
            except Exception:
                pass
            self._set_status(VPNState.ERROR)
            self._error = "conteneur actif mais tunnel sans réponse"
        return self.get_status()

    async def health_check(self) -> dict:
        """Probe the tunnel through SOCKS5 and measure latency."""
        result: dict[str, Any] = {"ok": False, "ip_changed": False, "latency_ms": None, "error": None}
        if not VPNState.is_up(self._status):
            result["error"] = "Non connecté"
            return result
        try:
            import httpx

            start = time.monotonic()
            new_ip = None
            elapsed_ms = None
            async with httpx.AsyncClient(
                timeout=15, proxy=self.socks5_url, verify=_shared_ssl_verify_context()
            ) as client:
                # [plan 18/08 §A] same stall class as get_public_ip: an
                # httpx timeout does NOT bound a stuck SOCKS5 CONNECT —
                # wait_for ip_probe_budget; the except below absorbs the
                # TimeoutError into the error result.
                # [plan v10 §14.3.4] même CHAÎNE sticky que get_public_ip
                # (fallback complet) au lieu d'un endpoint legacy unique qui
                # déclarait la station morte dès que CE endpoint tombait.
                urls = list(getattr(self, "_ip_check_urls", None) or [self._ip_check_url])
                for _url in urls:
                    try:
                        resp = await asyncio.wait_for(client.get(_url), max(1.0, self._ip_probe_budget / len(urls)))
                    except Exception:
                        continue
                    candidate = resp.text.strip()
                    if candidate:
                        new_ip = candidate
                        elapsed_ms = int((time.monotonic() - start) * 1000)
                        break
            result["latency_ms"] = elapsed_ms
            if new_ip:
                result["ok"] = True
                # Network probe above stays outside the lock; only the state
                # mutation is guarded ([23]). The ip_changed COMPARISON is
                # made under the same lock: an unlocked read could observe the
                # old IP, then a concurrent rotation (single-flight ... next)
                # advances the identity while we wait for the lock, and we'd
                # advance it a SECOND time for the same IP (finding j).
                async with self._lock:
                    if new_ip != self._current_ip:
                        result["ip_changed"] = True
                        logger.warning("[vpn] health check: IP changed %s → %s", self._current_ip, new_ip)
                        self._current_ip = new_ip
                        # The tunnel re-picked an IP outside a rotation — keep
                        # the shared registry and identity in sync so the next
                        # rotation never re-enters it and the history shows the
                        # new face ([plan] C.5).
                        self._record_ip_change(new_ip)
                        self._advance_identity()
                        self._ip_history.append(
                            {
                                "ip": new_ip,
                                "server": self._docker_container,
                                "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                "identity": self._live_identity.get("impersonate") or "",
                                "identity_index": self._identity_index,
                            }
                        )
                        self._ip_history = self._ip_history[-100:]
                        self.save_state()
            else:
                result["error"] = "Impossible de déterminer l'IP"
        except Exception as e:
            result["error"] = str(e)
            logger.error("[vpn] health check failed: %s", e)
        return result

    def _get_probe_client(self):
        """[P3 perf] httpx client RÉUTILISABLE par socks5_url pour les probes
        IP — l'ancien code recréait un AsyncClient (handshake SOCKS5+TLS) par
        GET. Caché par instance ; les vieux clients d'une URL remplacée sont
        fermés en fire-and-forget."""
        import httpx

        cache = getattr(self, "_probe_clients", None)
        if cache is None:
            cache = {}
            self._probe_clients = cache
        key = self.socks5_url or ""
        c = cache.get(key)
        if c is not None and getattr(c, "is_closed", False):
            c = None
        if c is None:
            c = httpx.AsyncClient(
                timeout=5, proxy=self.socks5_url or None, verify=_shared_ssl_verify_context()
            )
            cache[key] = c
            # borne le cache (rotations multi-URL) — ferme les anciens
            while len(cache) > 4:
                old_url, old_c = next(iter(cache.items()))
                if old_url == key:
                    break
                try:
                    del cache[old_url]
                    asyncio.get_running_loop().create_task(old_c.aclose())
                except Exception:
                    break
        return c

    async def _probe_url(self, url: str, *, per_attempt: float = 2.0) -> str | None:
        """[plan 18/08 §A / prancy-unicorn §2] One bounded IP GET through the
        SOCKS5 tunnel — the parallel unit of get_public_ip. [P3 perf] client
        partagé réutilisable : plus de handshake SOCKS5+TLS par probe.
        [unicorn] per-probe wait_for(min(2.0, budget)) so a stuck SOCKS
        CONNECT (445 s stall) never leaks past httpx timeout=5.
        Returns the IP text (None on any failure)."""
        try:
            # cap per attempt at 6s (plan v5 g)
            per_attempt = max(0.5, min(6.0, float(per_attempt or 6.0)))
            client = self._get_probe_client()
            resp = await asyncio.wait_for(client.get(url), timeout=per_attempt)
            ip = resp.text.strip()
            if ip:
                logger.debug("[vpn] probe ok %s via %s", url, self.socks5_url)
            return ip or None
        except TimeoutError:
            logger.debug("[vpn] probe timeout %s (%.1fs) via %s", url, per_attempt, self.socks5_url)
            return None
        except Exception as e:
            logger.debug("[vpn] probe fail %s via %s: %s", url, self.socks5_url, e)
            return None

    @staticmethod
    def _valid_ip(text: object) -> str | None:
        """Garde-fous : un body d'erreur HTML ne doit jamais être commité comme IP."""
        try:
            import ipaddress

            t = str(text or "").strip()
            if not t or len(t) > 64:
                return None
            ipaddress.ip_address(t)
            return t
        except Exception:
            return None

    async def _socks_public_ip(self) -> str | None:
        """Source SOCKS5 : sticky-first + sweep parallèle borné (ex-corps de get_public_ip).

        Sémantique préservée : succès sticky → index inchangé ; succès en
        sweep → index avancé ; échec complet → index reset à 0. Rend None
        quand la chaîne SOCKS est inutilisable (l'orchestrateur essaie
        alors les autres sources).
        """
        urls = self._ip_check_urls or [self._ip_check_url]
        base = self._ip_check_idx % len(urls)
        # 1) Endpoint sticky seul — le cas nominal (tunnel sain, endpoint up)
        # coûte exactement UN GET.
        ip = await self._probe_url(urls[base])
        if ip:
            return self._valid_ip(ip)
        # 2) Fallback : sweep des AUTRES endpoints en parallèle, budget borné.
        others = [(base + i) % len(urls) for i in range(1, len(urls))]
        if not others:
            self._ip_check_idx = 0
            return None
        try:
            results = await asyncio.wait_for(
                asyncio.gather(*(self._probe_url(urls[j]) for j in others)),
                max(2.0, self._ip_probe_budget),
            )
        except TimeoutError:
            self._ip_check_idx = 0  # sweep annulé → reset, échec total SOCKS
            return None
        for k, j in enumerate(others):
            if k >= len(results):
                break  # cancelled sweep → the total-failure tail
            if results[k]:
                valid = self._valid_ip(results[k])
                if valid:
                    self._ip_check_idx = j
                    return valid
        self._ip_check_idx = 0  # full sweep failed — restart at the top next call
        return None

    async def _http_public_ip(self, budget: float | None = None) -> str | None:
        """Source HTTP-proxy (:8888) : GET ip_check via le proxy HTTP gluetun.

        Couvre le cas Docker Desktop Windows où le serveur SOCKS5 loopback
        refuse les connexions alors que le tunnel porte du trafic (le HTTP
        proxy est la voie d'egress documentée hôte/LAN). Sticky-first puis
        balayage séquentiel borné ; rend None si le proxy HTTP est absent
        ou si rien ne répond.
        """
        try:
            proxy = getattr(self, "proxy_url", None)
        except Exception:
            proxy = None
        if not proxy:
            return None
        urls = list(self._ip_check_urls or []) or [self._ip_check_url]
        try:
            base = int(getattr(self, "_ip_check_idx", 0) or 0) % len(urls)
        except Exception:
            base = 0
        try:
            budget = max(1.0, min(15.0, float(budget if budget is not None else self._ip_probe_budget)))
        except Exception:
            budget = 8.0
        # import LOCAL (convention : httpx stubé en tests via sys.modules).
        try:
            import httpx
        except Exception:
            return None
        ordered = [urls[(base + i) % len(urls)] for i in range(len(urls))]
        per = max(1.0, budget / max(1, len(ordered)))
        for url in ordered:
            try:
                async with httpx.AsyncClient(
                    timeout=per, proxy=proxy, verify=_shared_ssl_verify_context()
                ) as client:
                    r = await client.get(url, follow_redirects=True)
                if 200 <= r.status_code < 400:
                    valid = self._valid_ip(r.text)
                    if valid:
                        logger.debug("[vpn] probe ok %s via http-proxy", url)
                        return valid
            except Exception:
                continue
        return None

    async def get_public_ip(self) -> str | None:
        """IP publique via 3 sources en rotation (control / SOCKS5 / HTTP-proxy).

        Tries the ordered ``ip_check_urls`` chain (``ip_check_url`` stays
        the legacy alias — entry 1 when no chain is configured), every
        endpoint through the SAME tunnel: resolving outside it would
        falsify rotation validation.
        [P3 perf] endpoint STICKY d'abord en séquentiel (1 seul GET dans le
        cas nominal) ; le sweep parallèle borné par ``ip_probe_budget`` ne
        sert qu'en fallback quand l'endpoint sticky échoue. Le sticky index
        reste la source d'ordre ; un échec complet réinitialise l'index.
        [multi-source 2026-10-24] la PRIORITÉ des sources tourne à chaque
        appel (``_ip_method_idx``) : control (pas d'egress, ~1 s, couvre le
        SOCKS loopback KO), SOCKS (preuve d'egress complète), HTTP-proxy
        (voie documentée Docker Desktop). Une source en panne ne bloque
        plus systématiquement la confirmation d'IP — une IP invalide
        (HTML d'erreur) est rejetée par ``_valid_ip`` et ne finit jamais
        dans ``_current_ip``.
        Returns None only when every source failed — never "unknown" as
        a success value.
        """
        try:
            _m = int(getattr(self, "_ip_method_idx", 0) or 0) % 3
        except Exception:
            _m = 0
        try:
            self._ip_method_idx = (_m + 1) % 3
        except Exception:
            pass
        # Ordres tournants : control d'abord 2 fois sur 3 (rapide, sans
        # egress — il couvre le cas SOCKS loopback KO), SOCKS d'abord
        # 1 fois sur 3 (preuve d'egress complète, contrat sticky testé).
        if _m == 1:
            order = ("socks", "control", "http")
        elif _m == 2:
            order = ("control", "http", "socks")
        else:
            order = ("control", "socks", "http")
        try:
            deadline = time.monotonic() + max(2.0, float(self._ip_probe_budget or 20.0))
        except Exception:
            deadline = time.monotonic() + 20.0
        for method in order:
            try:
                remaining = deadline - time.monotonic()
            except Exception:
                remaining = 0.0
            if remaining <= 0.5:
                break
            try:
                if method == "control":
                    ctrl_ip = await self._control_public_ip()
                    valid = self._valid_ip(ctrl_ip) if ctrl_ip else None
                    if valid:
                        logger.debug("[vpn] public IP from control (order=%s)", order)
                        return valid
                elif method == "socks":
                    socks_ip = await self._socks_public_ip()
                    if socks_ip:
                        return socks_ip
                else:
                    http_ip = await self._http_public_ip(budget=remaining)
                    if http_ip:
                        return http_ip
            except Exception:
                continue
        logger.error("[vpn] public IP probe failed on all sources (control/socks/http)")
        return None

    async def _egress_route_ok(self) -> bool:
        """True when this station can actually route egress traffic.

        Prefer the SOCKS5 path (``_socks_egress_ok``). On Docker Desktop
        Windows the loopback SOCKS5 listener can refuse or stall while the
        sibling HTTP proxy on the same tunnel works (live-proven 2026-12-09:
        HTTP ``:8889`` answers while SOCKS5 ``:1081`` times out, and the
        reverse intermittent on ``:1085``). A station whose tunnel carries
        traffic through either gluetun proxy is alive; declaring it dead
        from the SOCKS5 name-resolution failure alone churns healthy
        tunnels and blocks the manager's egress proof.
        """

        try:
            if await self._socks_egress_ok():
                return True
        except Exception:
            pass
        try:
            return bool(await self._http_proxy_egress_ok())
        except Exception:
            return False

    async def _socks_egress_ok(self) -> bool:
        """[graceful-aurora LOT F] Egress SOCKS5 seul (sans fallback).

        Sweep SOCKS5 handshake+CONNECT (``_probe_connect``, pas de GET) sur
        la chaîne ip_check — True dès qu'un endpoint répond. Contrairement à
        ``get_public_ip`` (qui replie sur le control-server), False ici
        signifie vraiment « SOCKS5 KO », même quand le tunnel porte du
        trafic (cas S6 : HTTP-proxy ESTABLISHED + IP via exec, port 1086
        exit 7).
        [2026-09-08] deux passes : 3 s d'abord (mort franche vite
        détectée), puis UNE repasse à 8 s si tous les verdicts sont des
        timeouts — un handshake SOCKS froid via tunnel chargé prend
        1-2,2 s à vide (mesuré 6/6 en prod) et dépasse 3 s en charge,
        ce qui marquait « socks down » des tunnels sains (faux dégradé
        collant, GUI rouge à tort).
        [fiab 09/09] enveloppe GLOBALE : la double-passe historique
        (n×3 s + n×8 s ≈ 44 s à 4 URLs) explosait ``ip_probe_budget``
        (20 s live) et le timeout 2 s de /api/vpn-status — le tick
        restait bloqué en sonde et le dashboard servait du stale. Pire
        cas désormais ≤ budget : passe 1 en n×min(3, budget/n), repasse
        UNIQUE sur le sticky avec le temps RESTANT (> 0,5 s), comme la
        grâce de ``_probe_tunnel_light``."""
        try:
            urls = list(getattr(self, "_ip_check_urls", None) or [self._ip_check_url])
            if not urls:
                return False
            try:
                budget = max(1.0, float(getattr(self, "_ip_probe_budget", 8.0) or 8.0))
            except (TypeError, ValueError):
                budget = 8.0
            n = len(urls)
            base = int(getattr(self, "_ip_check_idx", 0) or 0)
            per_attempt = min(3.0, budget / n)
            all_timeout = True
            for i in range(n):
                try:
                    verdict = await self._probe_connect(urls[(base + i) % n], per_attempt=per_attempt)
                except Exception:
                    continue
                if verdict == "ok":
                    return True
                if verdict != "timeout":
                    all_timeout = False
            if not all_timeout:
                return False
            # Tous timeouts : possible lenteur, pas mort — UNE repasse sur
            # le sticky avec le temps RESTANT (jamais au-delà du budget).
            remaining = budget - n * per_attempt
            if remaining > 0.5:
                try:
                    verdict = await self._probe_connect(urls[base % n], per_attempt=min(8.0, remaining))
                except Exception:
                    verdict = "timeout"
                if verdict == "ok":
                    return True
            return False
        except Exception:
            return False

    def _needs_egress_check(self) -> bool:
        """Doute egress ? (LOT F : ne sonder le SOCKS que sur doute — le
        chemin nominal sain reste à 2 docker-exec, zéro régression perf)."""
        try:
            if bool(getattr(self, "_egress_socks_pending", False)):
                return True
            if int(getattr(self, "_egress_failures", 0) or 0) > 0:
                return True
            if bool(getattr(self, "_server_issue_pending", False)):
                return True
            if self._auth_cooling():
                return True
            if bool(getattr(self, "_auth_repin_needed", False)):
                return True
        except Exception:
            pass
        return False

    def _feed_pin_windows(self, auth_live: bool, issue_live: bool) -> None:
        """[graceful-aurora LOT E] Compteurs resets/AUTH par station (1 h).

        Alimenté ICI (une fois par refresh, jamais dans les scans — sinon
        un même reset vu par 3 scans/tick compterait triple et élargirait
        à tort). Écart documenté vs plan (qui proposait _check_*)."""
        try:
            now = self._now_fn()
            if issue_live:
                store = getattr(self, "_pin_resets_1h", None)
                if store is not None:
                    store.append(now)
                    del store[:-200]
                    while store and now - store[0] > 3600.0:
                        store.pop(0)
            if auth_live:
                store = getattr(self, "_pin_auths_1h", None)
                if store is not None:
                    store.append(now)
                    del store[:-200]
                    while store and now - store[0] > 3600.0:
                        store.pop(0)
        except Exception:
            pass

    _pin_widen_in_flight: dict = {}

    async def _control_put_countries(self, countries: list, timeout: float = 30.0) -> bool:
        """PUT /v1/vpn/settings avec une liste COMPLÈTE de pays (élargissement
        LOT E — sans hostnames : gluetun re-choisit librement). Retourne True
        quand le VPN est revenu ``running`` avant le timeout."""
        if not bool(getattr(self, "_control_enabled", False)) or not countries:
            return False
        try:
            payload = __import__("json").dumps(
                {"provider": {"server_selection": {"countries": list(countries)}}},
                separators=(",", ":"),
            )
            lines = await self._control_exec("PUT", "/v1/vpn/settings", body=payload, timeout=10)
            if lines:
                first = (lines[0] or "").strip().lower()
                if first not in ("running", ""):
                    logger.warning("[vpn] pin widen rejeté: %s", lines[0][:200])
                    return False
            deadline = time.monotonic() + max(5.0, timeout)
            while time.monotonic() < deadline:
                try:
                    if await self._control_status(retries=1) is True:
                        return True
                except Exception:
                    pass
                await asyncio.sleep(2.0)
            return False
        except Exception as e:
            logger.debug("[vpn] pin widen failed: %s", e)
            return False

    async def _maybe_pin_widen(self) -> None:
        """[graceful-aurora LOT E] Épinglage réversible : station épinglée
        instable (seuils/h) → 30 min en liste complète puis re-pin.

        No-op quand : non épinglée (``_current_country`` None), déjà élargie,
        seuils non atteints, kill-switch (``pin_widen_resets: 999``), control
        désactivé. Stagger : si une AUTRE station vient d'élargir (<
        ``pin_widen_stagger_s``), on saute ce refresh (retry au suivant)."""
        try:
            if float(getattr(self, "_pin_widened_until", 0.0)) > self._now_fn():
                return  # déjà élargie — la restauration vit dans _maybe_pin_restore
            original = getattr(self, "_current_country", None)
            if not original:
                return  # non épinglée (profil S2/S3 sain) → jamais élargie
            full = self._countries_list()
            if len(full) < 2:
                return
            try:
                n_r = sum(1 for t in getattr(self, "_pin_resets_1h", []) if self._now_fn() - t < 3600.0)
                n_a = sum(1 for t in getattr(self, "_pin_auths_1h", []) if self._now_fn() - t < 3600.0)
            except Exception:
                return
            if n_r < int(getattr(self, "_pin_widen_resets", 6)) and n_a < int(getattr(self, "_pin_widen_auths", 8)):
                return
            try:
                stagger = float(getattr(self, "_pin_widen_stagger_s", 60.0))
            except Exception:
                stagger = 60.0
            try:
                now_m = self._now_fn()
                for sid, at in list(VPNManager._pin_widen_in_flight.items()):
                    if sid != getattr(self, "_station", None) and now_m - at < stagger:
                        logger.info(
                            "[vpn] pin widen reporté (station %s vient d'élargir, stagger %.0fs)",
                            sid,
                            stagger,
                        )
                        return
            except Exception:
                pass
            logger.warning(
                "[vpn] pin_widened s%s : %s instable (%d resets/h, %d auths/h) — élargissement %s min vers %s",
                getattr(self, "_station", "?"),
                original,
                n_r,
                n_a,
                getattr(self, "_pin_widen_minutes", 30.0),
                full,
            )
            try:
                VPNManager._pin_widen_in_flight[int(getattr(self, "_station", 0))] = self._now_fn()
            except Exception:
                pass
            if await self._control_put_countries(full, timeout=30.0):
                try:
                    mins = float(getattr(self, "_pin_widen_minutes", 30.0))
                except Exception:
                    mins = 30.0
                self._pin_widen_original = original
                self._current_country = None
                self._pin_widened_until = self._now_fn() + max(600.0, mins * 60.0)
                self._pin_widen_extended = False
                try:
                    self._degraded_reason = "pin-widened"
                    if VPNState.can_transition(self._status, VPNState.DEGRADED):
                        self._set_status(VPNState.DEGRADED)
                except Exception:
                    pass
        except Exception as e:
            logger.debug("[vpn] pin widen skipped: %s", e)

    async def _maybe_pin_restore(self) -> None:
        """[graceful-aurora LOT E] Fin d'élargissement : re-pin du pays
        d'origine, prolongation unique si compteurs toujours hauts, sinon
        escalade ``auth_cooling``."""
        try:
            until = float(getattr(self, "_pin_widened_until", 0.0) or 0.0)
        except Exception:
            return
        if not until or self._now_fn() < until:
            return
        try:
            n_r = sum(1 for t in getattr(self, "_pin_resets_1h", []) if self._now_fn() - t < 3600.0)
            n_a = sum(1 for t in getattr(self, "_pin_auths_1h", []) if self._now_fn() - t < 3600.0)
        except Exception:
            n_r = n_a = 0
        over = n_r >= int(getattr(self, "_pin_widen_resets", 6)) or n_a >= int(getattr(self, "_pin_widen_auths", 8))
        if over and not bool(getattr(self, "_pin_widen_extended", False)):
            try:
                mins = float(getattr(self, "_pin_widen_minutes", 30.0))
            except Exception:
                mins = 30.0
            self._pin_widened_until = self._now_fn() + max(600.0, mins * 60.0)
            self._pin_widen_extended = True
            logger.warning("[vpn] pin widen prolongé une fois (compteurs toujours hauts)")
            return
        original = getattr(self, "_pin_widen_original", None)
        self._pin_widened_until = 0.0
        self._pin_widen_original = None
        self._pin_widen_extended = False
        if over:
            try:
                self._auth_cool_until = self._now_fn() + float(getattr(self, "_ov_auth_cool_s", 300.0))
            except Exception:
                pass
            logger.warning("[vpn] pin widen expiré, toujours instable — escalade auth_cooling")
        if original:
            try:
                if await self._control_pin_country(
                    original,
                    timeout=float(getattr(self, "_control_pin_timeout", 60.0)),
                    catchup=float(getattr(self, "_control_pin_catchup", 0.0)),
                ):
                    self._current_country = original
                    logger.warning("[vpn] pin re-serré sur %s après élargissement", original)
            except Exception as e:
                logger.debug("[vpn] pin restore failed: %s", e)

    def _note_effective_ok(self) -> None:
        """Horodate une preuve d'egress réelle (frontière de guérison).

        [P2] C'est aussi la seule preuve qui met à jour le dernier bon
        serveur/pays/IP : un tunnel qui répond vraiment, pas un statut
        auto-déclaré.
        """
        ts = time.monotonic()
        self._last_effective_ok_at = ts
        # [P0 2026-11-11] A real egress proof is the strongest possible
        # success: drop the AUTH pause/escalation for this transport only. An
        # OpenVPN storm must not keep a healthy WireGuard path paused.
        try:
            _STATION_AUTH_GUARD.clear(transport=self._auth_transport())
        except Exception:
            pass
        # [P2b] Une preuve d'egress réelle clôt la séquence de récupération.
        self._egress_dead_since = None
        self._egress_flip_done = False
        self._egress_recreate_done = False
        try:
            _pool = getattr(shared_state, "free_ip_pool", None)
            if _pool is not None and hasattr(_pool, "clear_egress_park"):
                _pool.clear_egress_park(self)
        except Exception:
            pass
        if getattr(self, "_egress_parked", False):
            # Un egress réel prouve que le park egress n'a plus lieu d'être.
            self._egress_parked = False
            self._parked_until = 0.0
            try:
                self._repair_state.parked_until = 0.0
                self._repair_state.next_retry_at = 0.0
                self._repair_state.action_required = False
            except Exception:
                pass
            self._mark_pool_repaired()
            self._note_pool_health(True, cause="egress-recovered")
        try:
            country = getattr(self, "_current_country", None)
            host = getattr(self, "_current_host", None)
            ip = getattr(self, "_current_ip", None)
            if country or host or ip:
                self._last_good_country = str(country) if country else self._last_good_country
                self._last_good_host = str(host) if host else self._last_good_host
                self._last_good_ip = str(ip) if ip else self._last_good_ip
                self._last_good_at = ts
                self._repair_state.mark_last_good(country=country, host=host, ip=ip, now=ts)
        except Exception:
            pass

    def _secondary_path_active(self) -> bool:
        """Marqueur voie secondaire encore dans sa fenêtre de maintien."""
        try:
            return time.monotonic() < float(self._secondary_path_issue_until)
        except Exception:
            return False

    async def _probe_tunnel_light(self) -> bool:
        """[plan 18/08 §E1/am.10 / Axe 1.3] Light egress probe — SOCKS5
        handshake + CONNECT to the ip_check endpoint (same chain as
        get_public_ip). NO GET: dead/alive is all we need — _finalize_ip
        does the full check once the tunnel is back. Single authority for
        egress_dead on BOTH stacks: the incident OV tunnel was "connected"
        with no AUTH_FAILED/TLS marker, invisible without a probe. Never
        called without an explicit wait_for budget: an httpx timeout does
        NOT bound the SOCKS5 CONNECT (the 445 s stall bug class).

        [Axe 1.3] Two-phase: phase 1 = quick rotated sweep (per_attempt
        min(3.0, budget)) that distinguishes CONNECT-REFUSED (tunnel dead,
        definitive) from TIMEOUT (tunnel slow — may still be alive). On
        timeout-only failure, phase 2 = one grace attempt (remaining
        budget, only if > 0.5 s) on the sticky-first endpoint before
        declaring death — a slow-but-alive tunnel is no longer bad-marked
        as dead.
        """

        try:
            urls = self._ip_check_urls or [self._ip_check_url]
            # [review F2] the single-endpoint probe would false-death a
            # healthy tunnel when the ip_check endpoint itself is down.
            # Rotated sweep over ALL endpoints, sticky-first, bounded PER
            # attempt: `min(3.0, budget)` keeps the worst case under budget
            # across the sweep (n endpoints × per_attempt).
            per_attempt = min(3.0, self._ip_probe_budget)
            base = self._ip_check_idx
            timeout_seen = False
            for i in range(len(urls)):
                url = urls[(base + i) % len(urls)]
                verdict = await self._probe_connect(url, per_attempt=per_attempt)
                if verdict == "ok":
                    if i > 0:
                        self._ip_check_idx = (base + i) % len(urls)
                    VPNManager._note_effective_ok(self)
                    return True
                if verdict == "timeout":
                    timeout_seen = True
                # "refused"/"error" are definitive — no grace phase for
                # them (full sweep continues; a later endpoint may be ok).
            if timeout_seen:
                # Grace: one attempt on the sticky-first endpoint with the
                # REMAINING budget (leftover > 0.5 s is worth a try). A
                # slow tunnel that answers here was never dead.
                used = len(urls) * per_attempt
                remaining = self._ip_probe_budget - used
                if remaining > 0.5:
                    verdict = await self._probe_connect(urls[(base + 0) % len(urls)], per_attempt=remaining)
                    if verdict == "ok":
                        VPNManager._note_effective_ok(self)
                        return True
            # SOCKS5 probe failed but gluetun may still be healthy — the
            # loopback SOCKS5 server can refuse connections while the tunnel
            # is actually up. Trust gluetun's own control report, then the
            # HTTP proxy (works on Docker Desktop Windows where SOCKS5 loopback
            # is refused) as a last egress liveness signal.
            if await self._control_status() and await self._control_public_ip():
                VPNManager._note_effective_ok(self)
                return True
            if await self._http_proxy_egress_ok():
                VPNManager._note_effective_ok(self)
                return True
            return False
        except Exception:
            return False

    async def _http_proxy_egress_ok(self, retries: int = 2) -> bool:
        """[Axe 1.3 / Docker Desktop Win] Last-resort egress liveness when the
        loopback SOCKS5 server refuses connections (known Docker Desktop
        limitation — see gluetun wiki "Connect a LAN device to Gluetun": the
        HTTP proxy on :8888 is the documented host/LAN egress path, SOCKS5 is
        not). Probes ip_check endpoints through the HTTP CONNECT proxy
        (``self.proxy_url``); a 2xx/3xx response means the tunnel is genuinely
        up and routing egress. Used only as a fallback after the SOCKS5 sweep
        and the gluetun control report both fail.

        [hardening] retries the full URL set to absorb a transient proxy
        ReadTimeout (observed on Docker Desktop Win): a single failed GET must
        not be read as 'tunnel dead' and trigger a needless reboot of a live
        tunnel. Only a *persistent* failure (every attempt on every URL) returns
        False.
        """
        urls = list(self._ip_check_urls or []) or [self._ip_check_url]
        # import LOCAL volontaire (jamais module-level) : les tests stubent
        # httpx dans sys.modules (test_vpn_freshness._FakeHttpx, piège 4) et
        # un rebind module-level les rendrait aveugles (vrai réseau).
        import httpx

        for _attempt in range(max(1, retries)):
            for url in urls:
                try:
                    async with httpx.AsyncClient(
                        timeout=5, proxy=self.proxy_url, verify=_shared_ssl_verify_context()
                    ) as client:
                        r = await client.get(url, follow_redirects=True)
                    if 200 <= r.status_code < 400:
                        return True
                except Exception:
                    continue
            if _attempt < max(1, retries) - 1:
                await asyncio.sleep(0.3)
        return False

    async def _probe_connect(self, url: str, *, per_attempt: float) -> str:
        """[review F2 + Axe 1.3] One bounded SOCKS5 handshake + CONNECT
        toward ``url``. NO GET: dead/alive is all we need — _finalize_ip
        does the full check once the tunnel is back. Never called without
        an explicit wait_for budget: an httpx timeout does NOT bound the
        SOCKS5 CONNECT (the 445 s stall bug class).

        Returns a VERDICT string instead of bool [Axe 1.3]:
        - "ok"      — CONNECT succeeded (tunnel alive)
        - "refused" — connection refused (definitive dead)
        - "timeout" — slow/unresponsive (may just be slow — grace applies)
        - "error"   — anything else (treated as dead, no grace: the
          classification is structural on type-name/cause-chain so the F2
          tests' fake httpx module (no httpx exception types) still works.
        """
        import httpx

        # warm-avalanche Etape2: GET via socks5 (laisse httpcore[socks] faire SOCKS handshake)
        # Ne jamais utiliser CONNECT via proxy=socks5:// (double sémantique HTTP proxy vs SOCKS)
        # Un seul wait_for (pas de double httpx.Timeout + asyncio.wait_for)
        try:
            # vérifie httpcore[socks] installé, sinon proxy=socks5 ouvre TCP direct (faux positif)
            import httpcore  # noqa: F401

            _has_socks = True
        except ImportError:
            _has_socks = False
            logger.debug("[vpn] httpcore[socks] non installé — probe via socks5 peut être direct")
        # [P2.6+P3.3 perf] réutilise le client poolé (_get_probe_client) — plus de handshake SOCKS5+TLS par probe
        # Le bornage par tentative passe déjà par wait_for(per_attempt) (outer), timeout du client reste 5 s.
        client = self._get_probe_client()
        try:
            # GET via SOCKS (httpcore fait SOCKS handshake + DNS via proxy) — compatible FakeHttpx.send
            resp = await asyncio.wait_for(client.send(httpx.Request("GET", url)), timeout=per_attempt)
            if getattr(resp, "status_code", 200) < 500:
                return "ok"
            return "error"
        except Exception as e:
            verdict = _classify_probe_exc(e)
            # filets supplémentaires pour tunnel mort DNS (second mode)
            _msg = str(e).lower()
            if "server misbehaving" in _msg or "i/o timeout" in _msg:
                verdict = "refused"
            if verdict == "refused" and ("eof" in _msg or "reading header" in _msg):
                try:
                    now = time.time()
                    self._socks5_eof_window.append(now)
                    self._socks5_eof_window = [t for t in self._socks5_eof_window if now - t < 300]
                    self._socks5_eof_count = len(self._socks5_eof_window)
                    if self._socks5_eof_count >= 4:
                        # [stay-with-HTTP] SOCKS5 loopback refusal is EXPECTED on
                        # Docker Desktop Windows — the HTTP proxy egress is the
                        # real path. Only declare egress dead when the HTTP proxy
                        # is ALSO down; otherwise tolerate (don't churn the host's
                        # working tunnel).
                        # getattr x2 (pas self._eof_tolerated_at direct) : l'attribut
                        # n'est posé qu'en cas de burst (mypy has-type sinon).
                        if (
                            not getattr(self, "_eof_tolerated_at", 0)
                            or now - getattr(self, "_eof_tolerated_at", 0) > 300
                        ):
                            logger.warning(
                                "[vpn] socks5 EOF burst x%d station %s — tolerated, HTTP egress check",
                                self._socks5_eof_count,
                                self._station,
                            )
                            self._eof_tolerated_at = now
                        try:
                            if not await self._http_proxy_egress_ok():
                                logger.warning(
                                    "[vpn] socks5 EOF + HTTP egress down station %s — egress dead", self._station
                                )
                                self.arm_egress_watchdog()
                                if self._watchdog_event is not None:
                                    self._watchdog_event.set()
                        except Exception:
                            pass
                except Exception:
                    pass
            return verdict

    # ── IP freshness + identity advance (cross-station) ─────────

    def _ip_recent(self, ip: str) -> bool:
        """True when ``ip`` was used recently by EITHER station.

        Shared registry when present (cross-station anti-reuse); else the
        per-station history tail — exact backward-compatible local behavior.
        """
        if not ip:
            return False
        if self._shared is not None:
            try:
                if self._shared.is_recent(ip):
                    return True
            except Exception:
                pass
        # [audit 2026-10-30] OR, not exclusive: an empty/corrupted shared
        # registry must not disable the station's own recent-IP guard.
        return ip in [s.get("ip") for s in self._ip_history[-10:]]

    def _ip_in_use_by_other(self, ip: str) -> int | None:
        """Retourne l'id d'une autre station qui sert DÉJÀ cette IP.

        Une IP partagée = quota partagé et corrélation 429. L'unicité est
        vérifiée à chaque commit/adoption, pas seulement à la sélection.
        """
        if not ip:
            return None
        try:
            peers = getattr(shared_state, "vpn_managers", None) or []
        except Exception:
            peers = []
        for peer in peers:
            if peer is self:
                continue
            try:
                if not VPNState.is_up(str(getattr(peer, "status", "") or "")):
                    continue
                if str(getattr(peer, "current_ip", "") or "") == ip:
                    return int(getattr(peer, "_station", -1))
            except Exception:
                continue
        return None

    def _record_ip_change(self, ip: str) -> None:
        """Register ``ip`` as now-active for this station (shared registry)."""
        if self._shared is None:
            return
        try:
            self._shared.record_ip(ip, self._station)
        except Exception as e:
            logger.debug("[vpn] shared IP record failed: %s", e)

    def _advance_identity(self) -> int:
        """Move this station's identity index to a NEW profile.

        Cross-station via the shared absolute cursor (guarantees the two
        connected stations never hold the same live index at once — the skip
        loop in shared_rotation.next_identity); local ``(idx+1) % n``
        otherwise. Sets and returns the new index.
        """
        if not self._identity_rotation_enabled or self._proxy_mode != "vpn":
            return self._identity_index
        n = len(self._identity_profiles)
        if n <= 1:
            return 0
        if self._shared is not None:
            try:
                self._identity_index = self._shared.next_identity(self._station, n)
                return self._identity_index
            except Exception as e:
                logger.debug("[vpn] shared identity advance failed: %s", e)
        self._identity_index = (self._identity_index + 1) % n
        return self._identity_index

    async def _finalize_ip(self, allow_stale: bool = False) -> bool:
        """Validate + commit a fresh tunnel IP (up to 3 recovery rounds).

        Probes the public IP inside try/except — a dead network is a failed
        ATTEMPT, never an exception escaping to ``_watchdog_tick``. On a
        fresh IP (not recent on either station): commit the new face —
        registry, identity advance, history entry carrying the NEW identity,
        persist. When the IP is missing/recent: force a container restart
        (``_ensure_container`` — re-picks a server) and probe again.
        ``allow_stale`` accepts a recent IP on the last attempt (legacy
        recent_ips semantics) so a constrained boot cannot loop forever.
        """
        for attempt in range(3):
            try:
                new_ip = await self.get_public_ip()
            except Exception as e:
                new_ip = None
                logger.debug("[vpn] finalize probe %d failed: %s", attempt, e)
            if new_ip:
                _peer = self._ip_in_use_by_other(new_ip)
                if _peer is not None:
                    logger.warning(
                        "[vpn] s%s refuse l'IP %s déjà utilisée par s%s — nouvelle rotation",
                        self._station,
                        new_ip,
                        _peer,
                    )
                    new_ip = None
            if new_ip and not self._ip_recent(new_ip):
                return self._commit_ip(new_ip)
            if new_ip and self._ip_recent(new_ip) and allow_stale and attempt == 2:
                return self._commit_ip(new_ip)
            if attempt < 2:
                try:
                    # [fiab 09/09] recovery = VRAI restart = VRAI AUTH :
                    # compté sous la gate, slot libéré dès le restart lancé
                    # (le wait qui suit ne fait que poller).
                    await _auth_gate()
                    try:
                        await self._ensure_container()
                    finally:
                        _auth_connect_done()
                    # [plan 18/08 §A/am.14] per-round bound, not the old
                    # flat 120 s: 3 recovery rounds × _wait_healthy(120) +
                    # _ensure_container legs summed to the measured 445 s
                    # stall. The budget is carried over from the rotation
                    # config (no new knob — rotation_max_duration is the
                    # global wall).
                    started_at = await self._wait_healthy(timeout=self._rotation_recovery_timeout)
                    if started_at:
                        auth = await self._check_auth_failed(started_at)
                        tls = await self._check_server_issue(started_at)
                        if auth or tls:
                            self._auth_failed = auth
                            self._server_issue = tls
                            logger.warning(
                                "[vpn] finalize recovery blocked: %s",
                                "AUTH_FAILED" if auth else "TLS negotiation timeout",
                            )
                    # The container action reset the country pool — re-pin so
                    # the recovery doesn't undo the rotation ([plan] A). The
                    # cursor always advances, so this picks a NEW country.
                    await self._pin_country_for_rotation()
                    await asyncio.sleep(
                        self._switch_delay * (random.uniform(0.8, 1.2) if not under_test() else 1.0)
                    )  # [P3.5] jitter ±20% healthy
                except Exception as e:
                    logger.debug("[vpn] finalize recovery round failed: %s", e)
        return False

    def _commit_ip(self, new_ip: str) -> bool:
        """Commit a chosen IP: current IP, shared registry, identity advance
        BEFORE the history append (the entry must carry the NEW face — the
        old order logged the pre-advance identity), persist.

        [P3] Refuse une IP déjà servie par une autre station : le quota est
        partagé, la doubler ne crée aucune capacité.
        """
        _peer = self._ip_in_use_by_other(new_ip)
        if _peer is not None:
            logger.warning(
                "[vpn] s%s commit refusé : IP %s déjà servie par s%s",
                self._station,
                new_ip,
                _peer,
            )
            self._last_rotation_error = f"duplicate IP {new_ip} (s{_peer})"
            return False
        self._current_ip = new_ip
        self._auth_failed = False
        self._server_issue = False
        # [stabilité 25/08] le chrono de connexion (connected_seconds) est
        # piloté par _set_status (transition -> CONNECTED), PAS par _commit_ip.
        # Sinon chaque confirmation d'egress / rotation d'IP le remettrait à
        # zéro (connecté 0s en continu). On n'y touche pas ici.
        self._record_ip_change(new_ip)
        self._advance_identity()
        self._ip_history.append(
            {
                "ip": new_ip,
                "server": self._docker_container,
                "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "identity": self._live_identity.get("impersonate") or "",
                "identity_index": self._identity_index,
            }
        )
        self._ip_history = self._ip_history[-100:]
        self.save_state()
        return True

    def _adopt_boot_ip(self, ip: str) -> bool:
        """Journalise une IP déjà servie par le tunnel existant (fast-path
        boot) : registre partagé anti-réutilisation + entrée d'historique
        avec l'identité LIVE (sans avance — refresh_status constate le
        tunnel, _commit_ip fait tourner) + persist. Le chrono connecté est
        piloté par _set_status, jamais touché ici ([stabilité 25/08]).
        [virgin-client 2026-10-24] IP adoptée = client vierge : si un fichier
        d'identité traîne pour cette IP (bucket peut-être épuisé), on le
        remplace par une installation neuve — même règle qu'en rotation,
        best-effort, jamais de raise.

        [P3] Une IP déjà utilisée par une autre station n'est jamais adoptée.
        """
        _peer = self._ip_in_use_by_other(ip)
        if _peer is not None:
            logger.warning(
                "[vpn] s%s adoption refusée : IP %s déjà servie par s%s",
                self._station,
                ip,
                _peer,
            )
            self._last_rotation_error = f"duplicate IP {ip} (s{_peer})"
            return False
        self._current_ip = ip
        try:
            from free.identities import get_vault as _get_identity_vault

            _vv = _get_identity_vault()
            if _vv is not None and hasattr(_vv, "rotate_installation"):
                _vv.rotate_installation(ip)
        except Exception:
            pass
        self._record_ip_change(ip)
        self._ip_history.append(
            {
                "ip": ip,
                "server": self._docker_container,
                "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "identity": self._live_identity.get("impersonate") or "",
                "identity_index": self._identity_index,
            }
        )
        self._ip_history = self._ip_history[-100:]
        self.save_state()
        return True

    # ── Config ─────────────────────────────────────────────────

    def get_config(self) -> dict:
        """Return current configuration for the dashboard."""
        # Pool-level keys ("double embrayage") — read live from the config
        # mirror so the dashboard reflects the persisted state (they are
        # not per-station manager settings).
        try:
            from config.settings import _yaml_data as _cfg_data
            from config.settings import (
                get_429_action,
                get_free_substitution_policy,
                resolved_station_count,
            )

            _dual = _cfg_data.get("ip_rotation", {}).get("dual_station", False)
            _strict = _cfg_data.get("ip_rotation", {}).get("strict_free", False)
            _vpn_stack = _cfg_data.get("ip_rotation", {}).get("vpn_stack", "auto")
            # [phase 1] qui choisit les serveurs (miroir persisté, défaut proxy).
            _spm_cfg = (_cfg_data.get("ip_rotation", {}) or {}).get("server_pick_mode", "proxy")
            if str(_spm_cfg or "").strip().lower() not in ("proxy", "gluetun"):
                _spm_cfg = "proxy"
            _station_count = resolved_station_count(_cfg_data.get("ip_rotation", {}))
            # [plan 19/08 §1/§2] free multi-attempt cap + exception ordering —
            # read from the config mirror (persisted selection, hot-reload).
            _free_attempts = _cfg_data.get("ip_rotation", {}).get("max_free_attempts", 2)
            _auto_free_attempts = _cfg_data.get("ip_rotation", {}).get("auto_max_free_attempts", True)
            _exc_fallback = _cfg_data.get("ip_rotation", {}).get("free_exception_fallback", "station-first")
            _free_substitution_policy = get_free_substitution_policy()
            # [free_parallel] Stations free parallel routing (persisted)
            _free_parallel = _cfg_data.get("ip_rotation", {}).get("free_parallel", {})
            if not isinstance(_free_parallel, dict):
                _free_parallel = {}
            _on_429_action = get_429_action()
            try:
                # [plan 30/08 Lot A2] unité clarifiée : bad_ttl est en MINUTES
                # (TTL de base de la blacklist fast-pin), bornes 1–4320.
                # Valeur invalide → défaut 1440 min (= 24 h historique).
                _bad_ttl = int(_cfg_data.get("ip_rotation", {}).get("bad_ttl", 1440))
            except Exception:
                _bad_ttl = 1440
            _bad_ttl = max(1, min(4320, _bad_ttl))
            try:
                # Cooldown station en SECONDES (GUI « Cooldown (s) »), distinct
                # du bad_ttl fast-pin en MINUTES.
                _station_bad_ttl_s = int(_cfg_data.get("ip_rotation", {}).get("station_bad_ttl_s", 60))
            except Exception:
                _station_bad_ttl_s = 60
            _station_bad_ttl_s = max(1, min(3600, _station_bad_ttl_s))
        except Exception:
            _dual = _strict = False
            _vpn_stack = "auto"
            _spm_cfg = "proxy"
            _station_count = 2 if _dual else 1
            _free_attempts = 2
            _auto_free_attempts = True
            _exc_fallback = "station-first"
            _free_substitution_policy = "homonym"
            _free_parallel = {}
            _on_429_action = "both"
            _bad_ttl = 60
            _station_bad_ttl_s = 60
        return {
            "enabled": self._enabled,
            "proxy_mode": self._proxy_mode,
            "mode": self._mode,
            "quota_per_ip": self._quota_per_ip,
            "switch_delay": self._switch_delay,
            "docker_container": self._docker_container,
            "docker_compose_file": self._docker_compose_file,
            "vpn_proxy_port": self._proxy_port,
            "socks5_proxy_port": self._socks5_port,
            "credentials_file": self._auth_file,
            "server_countries": self._server_countries,
            "server_provider": self._server_provider,
            "ip_check_url": self._ip_check_url,
            "ip_check_urls": self._ip_check_urls,
            # Never the control key itself — the dashboard only needs to
            # know whether control-server auth is armed.
            "control_api_key_set": bool(self._control_api_key),
            "control_enabled": self._control_enabled,
            "country_rotation": self._country_rotation,
            "country_offset": self._country_offset,
            "current_country": self._current_country,
            "wait_healthy_poll": self._wait_healthy_poll,
            "rotation_fail_cooldown": self._ROTATION_FAIL_COOLDOWN,
            "status_cache_seconds": self._STATUS_CACHE_SECONDS,
            "update_enabled": self._update_enabled,
            "update_check_interval": self._update_check_interval,
            "update_apply_window": self._update_apply_window,
            "update_apply_idle_minutes": self._update_idle_minutes,
            "update_apply_max_defer_hours": self._update_max_defer_hours,
            "circuit_breaker_threshold": self._circuit_breaker._failure_threshold,
            "circuit_breaker_recovery": self._circuit_breaker._recovery_time,
            # [plan 30/08 — nouvelles clés, défauts = comportement historique]
            "breaker_warmup_grace_s": getattr(self, "_breaker_warmup_grace_s", 60.0),
            "station_max_rotations_per_hour": getattr(self, "_max_rotations_per_hour", 10),
            "rotation_storm_cooldown_s": getattr(self, "_rotation_storm_cooldown_s", 600.0),
            "cascade_max_duration_s": getattr(self, "_cascade_max_duration", 120.0),
            "ov_auth_cascade_enabled": bool(getattr(self, "_ov_auth_cascade_enabled", False)),
            "ov_auth_cascade_cooldown_min": float(getattr(self, "_ov_auth_cascade_cooldown_s", 1800.0)) / 60.0,
            "stack_age_guard_s": getattr(self, "_stack_age_guard_s", 600.0),
            "wg_canary_poll_interval_s": getattr(self, "_WG_CANARY_POLL_INTERVAL_S", 4.0),
            "bad_ttl_factor": self._config.get("bad_ttl_factor", 2),
            "bad_ttl_max": self._config.get("bad_ttl_max", 1440),
            "backoff_max_delay": self._backoff._max_delay,
            "watchdog_interval": self._watchdog_interval,
            "egress_failure_tick_interval": self._egress_failure_tick_interval,
            "ip_probe_budget": self._ip_probe_budget,
            "auto_wg_egress_ticks": self._auto_wg_egress_ticks,
            "control_pin_timeout": self._control_pin_timeout,
            "control_pin_catchup": self._control_pin_catchup,
            "rotation_max_duration": self._rotation_max_duration,
            "watchdog_backoff_base": self._watchdog_backoff._base_delay,
            "watchdog_backoff_max": self._watchdog_backoff._max_delay,
            "identity_rotation": self._identity_rotation_enabled,
            "identity_diversity": self._identity_diversity,
            "identity_max_profiles": self._identity_max_profiles,
            "identity_profiles": self._identity_profiles,
            "profiles_count": len(self._identity_profiles),
            "recent_ip_window": self._config.get("recent_ip_window", 20),
            "recent_ip_max_age": self._config.get("recent_ip_max_age", 1800),
            "shared_rotation_file": self._config.get("shared_rotation_file", "logs/shared_rotation.json"),
            "dual_station": _dual,
            "strict_free": _strict,
            # [plan 18/08 §3d] stack selection (auto/wireguard/openvpn) —
            # read from the config mirror so the dashboard reflects what was
            # persisted, like dual_station above.
            "vpn_stack": _vpn_stack,
            "ovpn_protocol": getattr(self, "_ovpn_protocol", "udp"),
            "ovpn_protocol_effective": getattr(self, "_ovpn_protocol_effective", "udp"),
            # [phase 1] qui choisit les serveurs (miroir persisté, défaut proxy).
            "server_pick_mode": _spm_cfg,
            # [plan 18/08 §1] parallel station count (1-10, resolved from
            # station_count / dual_station — same canonical value the
            # dropdown posts back).
            "station_count": _station_count,
            # [plan 19/08 §1/§2] free multi-attempt cap (1-3) + exception
            # ordering (station-first / direct) — same mirror pattern.
            "max_free_attempts": _free_attempts,
            "auto_max_free_attempts": _auto_free_attempts,
            "free_exception_fallback": _exc_fallback,
            # [free-substitution] Politique payant → gratuit (homonym|family).
            "free_substitution_policy": _free_substitution_policy,
            # [free_parallel] Stations free parallel routing (persisted)
            "free_parallel": _free_parallel,
            "on_429_action": _on_429_action,
            "bad_ttl": _bad_ttl,
            "station_bad_ttl_s": _station_bad_ttl_s,
            # [P2] politique de réparation auth (lecture dashboard).
            "station_repair": self._config.get("station_repair", {}),
        }

    async def update_config(self, updates: dict) -> dict:
        """Apply config updates from the dashboard (hot-reload, no restart)."""
        # Keep the config dict in sync: get_config() reads the window keys
        # back from self._config (not from live fields), so a stale dict
        # would re-show the OLD values in the dashboard form and re-submitting
        # would silently revert the hot-reload. In-place update — both
        # stations share the same IP_ROTATION dict, so both stay symmetric.
        self._config.update(updates)
        if "enabled" in updates:
            # [audit 2026-10-30] Passer par le setter : il crée le watchdog
            # à l'activation (la tâche pouvait manquer après un toggle via
            # /api/vpn-config). La désactivation reste un simple gate de tick.
            self.enabled = bool(updates["enabled"])
        if "proxy_mode" in updates and updates["proxy_mode"] in ("vpn", "socks5", "direct"):
            self._proxy_mode = updates["proxy_mode"]
        if "quota_per_ip" in updates:
            self._quota_per_ip = max(1, int(updates["quota_per_ip"]))
            # [audit 2026-10-30] A per-station override must survive a global
            # quota_per_ip hot-reload (the constructor merge was not replayed).
            try:
                _ps = (self._config.get("per_station") or {}).get(str(self._station)) or {}
                if isinstance(_ps, dict) and "quota_per_ip" in _ps:
                    self._quota_per_ip = max(1, int(_ps["quota_per_ip"]))
            except Exception:
                pass
        if "switch_delay" in updates:
            self._switch_delay = max(0.0, float(updates["switch_delay"]))
        if "server_countries" in updates:
            _new_sc = str(updates["server_countries"])
            if _new_sc != self._server_countries:
                # [2026-11-03 any-country] A new perimeter invalidates the
                # old pin label. Without this, the dashboard kept showing a
                # stale country (Angola/Afghanistan/Guyana) restored from
                # vpn_state*.json even though the new egress was elsewhere.
                self._current_country = None
                self._country_pinned_at = None
            self._server_countries = _new_sc
        if "ip_check_urls" in updates:
            urls = updates["ip_check_urls"]
            if isinstance(urls, list):
                self._ip_check_urls = [str(u).strip() for u in urls if str(u).strip()]
                self._ip_check_idx = 0  # re-base on the new chain
        if "control_api_key" in updates and str(updates["control_api_key"]).strip():
            # Hot-reload the control key (never echoed back via get_config).
            self._control_api_key = str(updates["control_api_key"]).strip()
        if "country_rotation" in updates:
            self._country_rotation = bool(updates["country_rotation"])
        if "country_offset" in updates:
            self._country_offset = max(0, int(updates["country_offset"] or 0))
        if "country_offset_stride" in updates:
            self._country_offset_stride = max(0, int(updates.get("country_offset_stride", 0) or 0))
        # [PC-11] périmètre d'egress (hot-reloadable).
        if "egress_allow_any_country" in updates:
            self._egress_allow_any_country = bool(updates["egress_allow_any_country"])
        # [v10 §4 Lot 6] per_station hot-reload : les overrides de CETTE
        # station sont re-fusionnés par-dessus les updates globaux.
        _per = updates.get("per_station") if isinstance(updates.get("per_station"), dict) else None
        _station_ovr = None
        if _per:
            _ovr = _per.get(str(self._station)) or _per.get(self._station)
            if isinstance(_ovr, dict):
                _station_ovr = _ovr
                for k, v in _ovr.items():
                    self._config[k] = v
        if "wait_healthy_poll" in updates:
            self._wait_healthy_poll = max(0.1, float(updates["wait_healthy_poll"]))
        if "rotation_fail_cooldown" in updates:
            self._ROTATION_FAIL_COOLDOWN = max(5.0, float(updates["rotation_fail_cooldown"]))
        if "status_cache_seconds" in updates:
            self._STATUS_CACHE_SECONDS = max(0.5, float(updates["status_cache_seconds"]))
        if "server_provider" in updates:
            self._server_provider = str(updates["server_provider"]).strip() or "nordvpn"
        if "wg_churn_fallback" in updates:
            self._wg_churn_fallback = bool(updates["wg_churn_fallback"])
        if "circuit_breaker_threshold" in updates or "circuit_breaker_recovery" in updates:
            threshold = updates.get("circuit_breaker_threshold", self._circuit_breaker._failure_threshold)
            recovery = updates.get("circuit_breaker_recovery", self._circuit_breaker._recovery_time)
            self._circuit_breaker = CircuitBreaker(failure_threshold=int(threshold), recovery_time=float(recovery))
        if "backoff_max_delay" in updates:
            self._backoff = BackoffTimer(base_delay=self._switch_delay, max_delay=float(updates["backoff_max_delay"]))
        if "watchdog_interval" in updates:
            self._watchdog_interval = max(1, int(updates["watchdog_interval"]))
        # [plan 18/08] armed cadence + probe budget + egress threshold — hot-
        # reload handlers (piège 8: two mandatory echo points; auto_wg_egress
        # ticks had NONE before this commit — read once at init).
        # [review 18/08 hot-reload] guarded: a malformed form value
        # (float(None)/int("")) raised into update_config → 500 → the whole
        # update_config fan-out was aborted. One bad key must skip itself,
        # not fail the rest.
        for _key, _conv, _floor in (
            ("egress_failure_tick_interval", float, 0.5),
            ("ip_probe_budget", float, 1.0),
            ("auto_wg_egress_ticks", int, 1),
            ("control_pin_timeout", float, 5.0),
            ("control_pin_catchup", float, 0.0),
            ("rotation_max_duration", float, 5.0),
        ):
            if _key not in updates:
                continue
            try:
                setattr(self, f"_{_key}", max(_floor, _conv(updates[_key])))
            except (TypeError, ValueError):
                logger.warning("[vpn] ignored invalid hot-reload %s=%r", _key, updates[_key])
        if "update_enabled" in updates:
            self._update_enabled = bool(updates["update_enabled"])
        if "update_check_interval" in updates:
            self._update_check_interval = max(300, int(updates["update_check_interval"]))
        if "update_apply_window" in updates:
            self._update_apply_window = str(updates["update_apply_window"])
        if "update_apply_idle_minutes" in updates:
            self._update_idle_minutes = max(1, int(updates["update_apply_idle_minutes"]))
        if "update_apply_max_defer_hours" in updates:
            self._update_max_defer_hours = max(1, int(updates["update_apply_max_defer_hours"]))
        if "identity_rotation" in updates:
            self._identity_rotation_enabled = bool(updates["identity_rotation"])
        if "identity_diversity" in updates:
            self._identity_diversity = bool(updates["identity_diversity"])
        if "identity_max_profiles" in updates:
            self._identity_max_profiles = max(1, int(updates["identity_max_profiles"]))
        if "identity_profiles" in updates:
            self._identity_profiles_base = _normalize_identity_profiles(updates["identity_profiles"])
        if any(k in updates for k in ("identity_diversity", "identity_max_profiles", "identity_profiles")):
            # Rebuild from the explicit base (seed), not from the current pool.
            self._identity_profiles = _build_identity_pool(
                self._identity_profiles_base,
                self._identity_diversity,
                self._identity_max_profiles,
            )
            if self._identity_profiles:
                self._identity_index %= len(self._identity_profiles)  # clamp (config may shrink)
        if "watchdog_backoff_base" in updates or "watchdog_backoff_max" in updates:
            # [audit 2026-10-30] Muter le timer existant : recréer un
            # BackoffTimer remettait `consecutive_failures` à zéro et la
            # cadence repartait à `base` alors que l'incident durait.
            _wbase = max(1.0, float(updates.get("watchdog_backoff_base", self._watchdog_backoff._base_delay)))
            _wmax = max(
                _wbase,
                float(updates.get("watchdog_backoff_max", self._watchdog_backoff._max_delay)),
            )
            self._watchdog_backoff._base_delay = _wbase
            self._watchdog_backoff._max_delay = _wmax
            self._watchdog_backoff._current_delay = min(
                max(self._watchdog_backoff._current_delay, _wbase), _wmax
            )
        # [plan 30/08 — règle transversale] hot-reload des nouvelles clés des
        # lots A/B (mêmes bornes qu'à l'__init__, via _clamp_cfg_number).
        # bad_ttl / bad_ttl_factor / bad_ttl_max n'ont PAS de handler ici :
        # _host_ttl_seconds() lit self._config à chaque blacklist (déjà
        # re-synchronisé par self._config.update(updates) en tête).
        if "breaker_warmup_grace_s" in updates:
            self._breaker_warmup_grace_s = _clamp_cfg_number(updates, "breaker_warmup_grace_s", 60.0, 10.0, 600.0)
        if "station_max_rotations_per_hour" in updates:
            self._max_rotations_per_hour = int(
                _clamp_cfg_number(updates, "station_max_rotations_per_hour", 10.0, 1.0, 720.0)
            )
        if "rotation_storm_cooldown_s" in updates:
            self._rotation_storm_cooldown_s = _clamp_cfg_number(
                updates, "rotation_storm_cooldown_s", 600.0, 30.0, 7200.0
            )
        if "cascade_max_duration_s" in updates:
            self._cascade_max_duration = _clamp_cfg_number(updates, "cascade_max_duration_s", 120.0, 30.0, 600.0)
        if "ov_auth_cascade_cooldown_min" in updates:
            self._ov_auth_cascade_cooldown_s = (
                _clamp_cfg_number(updates, "ov_auth_cascade_cooldown_min", 30.0, 5.0, 120.0) * 60.0
            )
        if "ov_auth_cascade_enabled" in updates:
            self._ov_auth_cascade_enabled = bool(updates["ov_auth_cascade_enabled"])
        # [P2] hot-reload de la politique de réparation auth.
        if "station_repair" in updates or "station_repair_enabled" in updates:
            try:
                self._repair_policy = RepairPolicy.from_config(self._config)
                self._station_repair_enabled = bool(self._repair_policy.enabled)
                self._configure_auth_guard()
                if not self._station_repair_enabled:
                    _task = getattr(self, "_auth_repair_task", None)
                    if _task is not None and not _task.done():
                        _task.cancel()
            except Exception:
                pass
        if "stack_age_guard_s" in updates:
            self._stack_age_guard_s = _clamp_cfg_number(updates, "stack_age_guard_s", 600.0, 60.0, 3600.0)
        if "wg_canary_poll_interval_s" in updates:
            self._WG_CANARY_POLL_INTERVAL_S = _clamp_cfg_number(updates, "wg_canary_poll_interval_s", 4.0, 0.5, 60.0)
        if "ovpn_protocol" in updates or "openvpn_protocol" in updates:
            _p = str(updates.get("ovpn_protocol", updates.get("openvpn_protocol", "udp"))).lower()
            if _p not in ("udp", "tcp"):
                _p = "udp"
            self._ovpn_protocol = _p
            # Effective follows selected when on OV, else stays udp (inert under WG)
            if self._stack_effective == "openvpn":
                self._ovpn_protocol_effective = _p
        if "ovpn_endpoint_port" in updates or "endpoint_port" in updates:
            _pe = str(updates.get("ovpn_endpoint_port", updates.get("endpoint_port", "1194"))).strip()
            try:
                _pei = int(_pe)
                if _pei not in (1194, 443, 8443):
                    _pei = 1194
            except Exception:
                _pei = 1194
            self._ovpn_endpoint_port = str(_pei)
            if self._stack_effective == "openvpn":
                self._ovpn_endpoint_port_effective = str(_pei)
        if "auto_hetero_boot" in updates:
            self._auto_hetero_boot = bool(updates["auto_hetero_boot"])
        # [O3-mixed] interrupteur flotte mixte (hot-reloadable, rollback).
        if "auto_mixed_stacks" in updates:
            self._auto_mixed_stacks = bool(updates["auto_mixed_stacks"])
        # [2026-11-03 AUTH→WG] Hot-reload the auth-driven flip thresholds:
        # one AUTH_FAILED can trigger the automatic WireGuard fallback without
        # a proxy restart. The operator wants zero manual intervention.
        if "auto_ov_fail_threshold" in updates:
            try:
                self._auto_ov_fail_threshold = max(1, int(updates["auto_ov_fail_threshold"]))
            except (TypeError, ValueError):
                pass
        if "auto_flip_cooldown_min" in updates:
            try:
                self._auto_flip_cooldown_min = max(0, int(updates["auto_flip_cooldown_min"]))
            except (TypeError, ValueError):
                pass
        # [phase 1] interrupteur choix des serveurs (GUI + hot-reload).
        if "server_pick_mode" in updates:
            _spm = str(updates.get("server_pick_mode") or "proxy").strip().lower()
            if _spm not in ("proxy", "gluetun"):
                logger.warning(
                    "[vpn] ignored invalid hot-reload server_pick_mode=%r",
                    updates.get("server_pick_mode"),
                )
            else:
                self._server_pick_mode = _spm
        # [graceful-aurora] hot-reload des clés LOT A/B/C/D/E/F (mêmes bornes
        # qu'à l'__init__). server_issue_recheck / socks_down_routable /
        # wait_healthy_require_socks sont des booléens (kill-switches).
        if "server_issue_grace_s" in updates:
            self._server_issue_grace_s = _clamp_cfg_number(updates, "server_issue_grace_s", 25.0, 5.0, 120.0)
        if "server_issue_recheck" in updates:
            self._server_issue_recheck = bool(updates["server_issue_recheck"])
        if "wait_healthy_late_retry_s" in updates:
            self._wait_healthy_late_retry_s = _clamp_cfg_number(updates, "wait_healthy_late_retry_s", 30.0, 0.0, 120.0)
        if "socks_catchup_s" in updates:
            self._socks_catchup_s = _clamp_cfg_number(updates, "socks_catchup_s", 90.0, 10.0, 300.0)
        if "wait_healthy_require_socks" in updates:
            self._wait_healthy_require_socks = bool(updates["wait_healthy_require_socks"])
        if "socks_down_routable" in updates:
            self._socks_down_routable = bool(updates["socks_down_routable"])
        for _k, _lo, _hi, _dflt, _attr in (
            ("ov_auth_window_s", 30.0, 3600.0, 1800.0, "_ov_auth_window_s"),
            ("ov_auth_cool_s", 30.0, 3600.0, 300.0, "_ov_auth_cool_s"),
            ("ov_auth_backoff_s", 30.0, 3600.0, 90.0, "_ov_auth_backoff_s"),
            ("ov_auth_backoff_max_s", 60.0, 3600.0, 600.0, "_ov_auth_backoff_max_s"),
            ("ov_auth_host_blacklist_min", 5.0, 1440.0, 60.0, "_ov_auth_host_blacklist_min"),
            ("watchdog_auth_grace_s", 0.0, 900.0, 240.0, "_watchdog_auth_grace_s"),
            ("pin_widen_minutes", 10.0, 120.0, 30.0, "_pin_widen_minutes"),
            ("pin_widen_stagger_s", 0.0, 600.0, 60.0, "_pin_widen_stagger_s"),
            # [PC-8] refresh périodique liste serveurs (hot-reloadable).
            ("server_list_refresh_interval_s", 0.0, 604800.0, 21600.0, "_server_list_refresh_interval_s"),
        ):
            if _k in updates:
                try:
                    setattr(self, _attr, _clamp_cfg_number(updates, _k, _dflt, _lo, _hi))
                except Exception:
                    pass
        # Rollbacks ≥999 (désactivé) pour les seuils LOT C/E.
        if "ov_auth_station_threshold" in updates:
            try:
                _r = float(updates.get("ov_auth_station_threshold", 5.0))
                self._ov_auth_station_threshold = (
                    10**9 if _r >= 999 else int(_clamp_cfg_number(updates, "ov_auth_station_threshold", 5.0, 2.0, 20.0))
                )
            except Exception:
                pass
        for _k, _lo, _hi, _dflt, _attr in (
            ("watchdog_egress_grace_ticks", 2.0, 20.0, 6.0, "_watchdog_egress_grace_ticks"),
            ("watchdog_max_restarts_per_hour", 1.0, 10.0, 3.0, "_watchdog_max_restarts_per_hour"),
        ):
            if _k in updates:
                try:
                    setattr(self, _attr, int(_clamp_cfg_number(updates, _k, _dflt, _lo, _hi)))
                except Exception:
                    pass
        for _k, _attr in (
            ("pin_widen_resets", "_pin_widen_resets"),
            ("pin_widen_auths", "_pin_widen_auths"),
        ):
            if _k in updates:
                try:
                    _r = float(updates.get(_k, 6.0 if "resets" in _k else 8.0))
                    setattr(
                        self,
                        _attr,
                        10**9
                        if _r >= 999
                        else int(_clamp_cfg_number(updates, _k, 8.0 if "auths" in _k else 6.0, 1.0, 100.0)),
                    )
                except Exception:
                    pass
        # [audit 2026-10-30] Appliquer réellement les overrides per_station du
        # watchdog : l'ancien code les fusionnait dans `_config` sans toucher
        # les attributs live (seul `_config` changeait). Les clés globales ont
        # déjà été traitées ; les overrides de CETTE station gagnent en dernier.
        if isinstance(_station_ovr, dict):
            try:
                if "watchdog_interval" in _station_ovr:
                    self._watchdog_interval = max(1, int(_station_ovr["watchdog_interval"]))
                if "watchdog_auth_grace_s" in _station_ovr:
                    self._watchdog_auth_grace_s = _clamp_cfg_number(
                        _station_ovr, "watchdog_auth_grace_s", 240.0, 0.0, 900.0
                    )
                if "watchdog_egress_grace_ticks" in _station_ovr:
                    self._watchdog_egress_grace_ticks = int(
                        _clamp_cfg_number(_station_ovr, "watchdog_egress_grace_ticks", 6.0, 2.0, 20.0)
                    )
                if "watchdog_max_restarts_per_hour" in _station_ovr:
                    self._watchdog_max_restarts_per_hour = int(
                        _clamp_cfg_number(_station_ovr, "watchdog_max_restarts_per_hour", 3.0, 1.0, 10.0)
                    )
                for _k, _conv, _floor in (
                    ("egress_failure_tick_interval", float, 0.5),
                    ("ip_probe_budget", float, 1.0),
                    ("auto_wg_egress_ticks", int, 1),
                ):
                    if _k in _station_ovr:
                        setattr(self, f"_{_k}", max(_floor, _conv(_station_ovr[_k])))
                if "watchdog_backoff_base" in _station_ovr or "watchdog_backoff_max" in _station_ovr:
                    _pbase = max(
                        1.0, float(_station_ovr.get("watchdog_backoff_base", self._watchdog_backoff._base_delay))
                    )
                    _pmax = max(
                        _pbase,
                        float(_station_ovr.get("watchdog_backoff_max", self._watchdog_backoff._max_delay)),
                    )
                    self._watchdog_backoff._base_delay = _pbase
                    self._watchdog_backoff._max_delay = _pmax
                    self._watchdog_backoff._current_delay = min(
                        max(self._watchdog_backoff._current_delay, _pbase), _pmax
                    )
            except (TypeError, ValueError):
                logger.warning("[vpn] ignored invalid per_station watchdog override for s%s", self._station)
        if "disabled_stations" in updates:
            # [audit 2026-10-30] Hot-reload de la liste : `_disabled` était
            # figé au boot, une station ajoutée/retirée dans config.yaml ne
            # changeait jamais d'état avant un restart.
            try:
                _dis = {int(x) for x in (updates.get("disabled_stations") or []) if str(x).strip().isdigit()}
            except Exception:
                _dis = set()
            _was_disabled = bool(getattr(self, "_disabled", False))
            self._disabled = int(self._station) in _dis
            if self._disabled:
                self.enabled = False
                self._desired_connected = False
            elif _was_disabled and bool(self._config.get("enabled", True)):
                self.enabled = True
                self._desired_connected = True
        if self._shared is not None and any(
            k in updates for k in ("recent_ip_window", "recent_ip_max_age", "shared_rotation_file")
        ):
            # Hot-reload the cross-station windows (the shared registry is
            # created once by opencode's lifespan; it re-reads these itself).
            self._shared.set_window(self._config)
        return self.get_config()

    def update_health_policy(self, health: dict | None) -> None:
        """[audit watchdog 2026-10-30] Recharge ``stations.health`` à chaud.

        `HealthPolicy` était construit une seule fois dans `__init__` : une
        modification de l'hystérésis/holds n'avait aucun effet avant restart.
        """
        try:
            from ops.health import HealthPolicy

            self._status_debouncer.policy = HealthPolicy.from_config({"health": health or {}})
        except Exception as e:
            logger.warning("[vpn] update_health_policy failed for s%s: %s", self._station, e)

    def _country_for_host(self, host: str | None) -> str | None:
        """Best-effort country for a NordVPN hostname (registry catalog).

        Never raises: a missing/locked DB returns None and the caller falls
        back to the deterministic assigned country.
        """
        if not host:
            return None
        key = str(host).strip().lower()
        if key in _COUNTRY_BY_HOST_CACHE:
            return _COUNTRY_BY_HOST_CACHE[key]
        country = None
        try:
            import sqlite3

            db = os.path.join(ROOT, "logs", "registry.db")
            with sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2) as conn:
                row = conn.execute(
                    "select country from servers where lower(hostname) = ? and country != '' limit 1",
                    (key,),
                ).fetchone()
            country = str(row[0]) if row and row[0] else None
        except Exception:
            country = None
        _COUNTRY_BY_HOST_CACHE[key] = country
        return country

    def get_status(self) -> dict:
        """Return current VPN status for the dashboard."""
        _live_country = self._current_country or self._country_for_host(
            getattr(self, "_current_host", None)
        )
        if self._connected_at:
            elapsed = int(time.monotonic() - self._connected_at)
        elif self._ip_history:
            # [stabilité 25/08] repli : si le chrono n'est pas armé mais qu'on
            # a un IP d'historique, dérive la durée de la dernière connexion
            # réussie (évite "connecté 0s"/null à l'écran).
            try:
                import datetime as _dt

                _last = self._ip_history[-1].get("time")
                if _last:
                    _dt_utc = _dt.datetime.strptime(_last, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=_dt.UTC)
                    elapsed = int((_dt.datetime.now(_dt.UTC) - _dt_utc).total_seconds())
                else:
                    elapsed = None
            except Exception:
                elapsed = None
        else:
            elapsed = None
        return {
            "enabled": self._enabled,
            "proxy_mode": self._proxy_mode,
            "mode": self._mode,
            "status": self._status,
            "desired_connected": bool(getattr(self, "_desired_connected", True)),
            "secondary_path_issue": bool(getattr(self, "_secondary_path_issue", False)),
            "server_load": getattr(self, "_server_load", None),
            "flap_count_1h": (
                self._status_debouncer.flap_count(time.monotonic())
                if getattr(self, "_status_debouncer", None) is not None
                else 0
            ),
            "last_effective_ok_age_s": (
                round(max(0.0, time.monotonic() - self._last_effective_ok_at), 1)
                if getattr(self, "_last_effective_ok_at", 0.0)
                else None
            ),
            "ip": self._current_ip,
            "current_host": getattr(self, "_current_host", None),
            "pinned_hostname": getattr(self, "_pinned_hostname", None),
            "server": self._current_server.get("name") if self._current_server else None,
            "country": _live_country or self._assigned_country(),
            "live_country": _live_country,
            "current_country": self._current_country,
            "country_pinned_at": self._country_pinned_at,
            "next_country": self._next_country_preview(),
            "country_rotation": self._country_rotation,
            "connected_seconds": elapsed,
            "total_switches": self._total_switches,
            "station": self._station,
            "error": self._error,
            "error_detail": _classify_error_kind(self),
            "auth_failed": self._auth_failed,
            "last_rotation_error": self._last_rotation_error,
            # [graceful-aurora LOT A/F/J] degraded routable + egress distingué.
            "server_issue_pending": bool(getattr(self, "_server_issue_pending", False)),
            "last_reset_age_s": getattr(self, "_last_reset_age_s", None),
            "last_init_ok_at": getattr(self, "_last_init_ok_at", None),
            "egress_state": getattr(self, "_egress_state", "unknown"),
            "degraded_reason": getattr(self, "_degraded_reason", None),
            "egress_socks_pending": bool(getattr(self, "_egress_socks_pending", False)),
            # [graceful-aurora LOT C/J] cooldown AUTH local.
            "auth_fail_30min": len([t for t in getattr(self, "_auth_fail_times", []) if self._now_fn() - t < 1800.0])
            if hasattr(self, "_auth_fail_times")
            else 0,
            "auth_cool_remaining_s": max(
                0,
                int(getattr(self, "_auth_cool_until", 0.0) - self._now_fn()),
            )
            if getattr(self, "_auth_cool_until", 0.0) > self._now_fn()
            else 0,
            # [P2] réparation auth : pause globale, park, dernier bon serveur.
            "auth_global_pause_remaining_s": round(self._auth_global_pause_remaining(), 1),
            "auth_park_remaining_s": max(
                0.0, float(getattr(self, "_auth_park_until", 0.0) or 0.0) - self._now_fn()
            ),
            "credentials_suspect": bool(getattr(self, "_credentials_suspect", False)),
            "repair": (
                self._repair_state.snapshot(self._now_fn())
                if hasattr(self, "_repair_state")
                else {}
            ),
            "repair_enabled": bool(getattr(self, "_station_repair_enabled", False)),
            # [graceful-aurora LOT E/J] pin réversible.
            "pinned_country": getattr(self, "_current_country", None),
            # [PC-11] pays d'attache déterministe (partage explicite si N > pays).
            "assigned_country": self._assigned_country(),
            # [O3-mixed] slot déterministe (None hors flotte mixte).
            "assigned_stack": self._mixed_slot() if self._mixed_active() else None,
            "pin_widened_until": (
                time.strftime(
                    "%Y-%m-%dT%H:%M:%SZ",
                    time.gmtime(
                        time.time()
                        + max(
                            0.0,
                            getattr(self, "_pin_widened_until", 0.0) - self._now_fn(),
                        )
                    ),
                )
                if getattr(self, "_pin_widened_until", 0.0) > self._now_fn()
                else None
            ),
            "pin_resets_1h": sum(1 for t in getattr(self, "_pin_resets_1h", []) if self._now_fn() - t < 3600.0),
            "pin_auths_1h": sum(1 for t in getattr(self, "_pin_auths_1h", []) if self._now_fn() - t < 3600.0),
            "ovpn_protocol": getattr(self, "_ovpn_protocol", "udp"),
            "ovpn_protocol_effective": getattr(self, "_ovpn_protocol_effective", "udp"),
            # [phase 1] qui choisit les serveurs : proxy (nous) | gluetun.
            "server_pick_mode": getattr(self, "_server_pick_mode", "proxy"),
            "control_last_401_at": self._control_last_401_at,
            "control_last_error": self._control_last_error,
            "socks5_eof_count": self._socks5_eof_count,
            "socks5_eof_window": list(self._socks5_eof_window)[-10:],
            "rotation_failed_at": (
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self._last_rotation_failed_at))
                if self._last_rotation_failed_at
                else None
            ),
            "ip_history": self._ip_history[-10:],
            "proxy_port": self._proxy_port,
            "proxy_url": self.proxy_url,
            "socks5_url": self.socks5_url,
            "container": self._docker_container,
            "circuit_breaker": self._circuit_breaker.get_status(),
            # [plan 30/08 Lot A4] visibilité anti-churn (alerte dashboard).
            # getattr : des tests construisent la coquille sans __init__.
            "rotation_storm": {
                "cooldown_active": time.monotonic() < getattr(self, "_storm_cooldown_until", 0.0),
                "cooldown_remaining_s": max(
                    0,
                    int(getattr(self, "_storm_cooldown_until", 0.0) - time.monotonic()),
                ),
                "rotations_last_hour": sum(
                    1 for t in getattr(self, "_rotation_history", []) if time.monotonic() - t < 3600.0
                ),
                "max_per_hour": getattr(self, "_max_rotations_per_hour", 10),
            },
            "backoff_failures": self._backoff.consecutive_failures,
            "backoff_delay": self._backoff.delay,
            "watchdog": {
                "interval": self._watchdog_interval,
                # [audit 2026-10-30] Âge du dernier heartbeat : le heartbeat
                # n'était visible que dans les logs, donc invisible pour un
                # moniteur qui ne tail pas debug.log.
                "heartbeat_age_s": (
                    None
                    if not getattr(self, "_last_watchdog_hb_at", 0.0)
                    else round(max(0.0, self._now_fn() - float(self._last_watchdog_hb_at)), 1)
                ),
                "failures": self._watchdog_backoff.consecutive_failures,
                "next_delay": self._watchdog_backoff.delay,
                "server_issue": self._server_issue,
                # [plan 20/08] healthcheck-restart churn flag: True while
                # the refresh scan counts fresh restart markers.
                "restart_churn": self._restart_churn,
                # [plan 18/08 am.23] pool-signal observability — debug a
                # parasitic fast-recover / missed wake straight from the API.
                "egress_failures": self._egress_failures,
                "egress_armed": self._egress_failures > 0,
                # [audit 2026-10-30] Le seuil réel est la grâce watchdog, pas
                # le compteur de flip WG (auto_wg_egress_ticks).
                "egress_threshold": self._egress_dead_threshold(),
                "egress_tick_interval": self._egress_failure_tick_interval,
                # [P2b] recovery egress bornée (secondes -> 4 min -> park).
                "egress_dead_elapsed_s": (
                    None
                    if getattr(self, "_egress_dead_since", None) is None
                    else round(max(0.0, self._now_fn() - float(self._egress_dead_since)), 1)
                ),
                "egress_restart_budget_used": (
                    len([t for t in getattr(self, "_egress_restart_times", []) if self._now_fn() - t < 3600.0])
                ),
                "egress_restart_budget_max": int(
                    getattr(self._repair_policy, "egress_restart_budget_per_hour", 6)
                ),
                "egress_flip_done": bool(getattr(self, "_egress_flip_done", False)),
                "egress_recreate_done": bool(getattr(self, "_egress_recreate_done", False)),
                "connect_age_s": (
                    None
                    if getattr(self, "_startup_connect_started_at", None) is None
                    else round(max(0.0, self._now_fn() - float(self._startup_connect_started_at)), 1)
                ),
                "rotation_age_s": (
                    None
                    if getattr(self, "_rotation_started_at", None) is None
                    else round(max(0.0, self._now_fn() - float(self._rotation_started_at)), 1)
                ),
                "last_conn_failure_at": self._last_conn_failure_at,
                # [review 18/08] key aligned with stack_info's signal_count
                # (the dashboard static reads egress_failures only).
                "signal_count": self._conn_failure_signal_count,
                # [canari WG 25/08] dernier verdict egress WireGuard — None
                # = jamais testé ; âge en s vs l'horloge du manager.
                "wg_canary_ok": self._wg_canary_state["ok"],
                "wg_canary_age_s": (
                    None
                    if self._wg_canary_state["at"] is None
                    else max(0, int(self._now_fn() - self._wg_canary_state["at"]))
                ),
                # [Bug #3] canary TTL config for dashboard observability
                "wg_canary_fail_ttl": self._WG_CANARY_FAIL_TTL_S,
                "wg_canary_pass_ttl": self._WG_CANARY_PASS_TTL_S,
                "wg_canary_enabled": self._WG_CANARY_ENABLED,
                # [Bug #4] flip observability — pending decision, blocked reason,
                # cooldown, auth window detail, key presence, stack age
                "pending_flip": self._pending_flip,
                "flip_blocked_reason": self._last_flip_blocked_reason,
                "cooldown_remaining_s": (
                    0
                    if self._last_auto_flip_at is None
                    else max(0, int(self._auto_flip_cooldown_min * 60 - (self._now_fn() - self._last_auto_flip_at)))
                ),
                "auth_failed_window_len": len(self._auth_failed_window),
                "auth_failed_oldest_age_s": (
                    None if not self._auth_failed_window else max(0, int(self._now_fn() - self._auth_failed_window[0]))
                ),
                "wg_key_present": self._wg_key_present(),
                "wg_key_file": self._wg_key_file,
                "stack_effective": self._stack_effective,
                "stack_since_age_s": (
                    None if self._stack_since is None else max(0, int(self._now_fn() - self._stack_since))
                ),
                # [PR2 cascade] Per-server technology cascade state
                "cascade_enabled": self._cascade_enabled,
                "cascade_active": self._cascade_is_active(),
                # [audit-2026-10-24] fenêtres aveugles watchdog (skips sous
                # rotation/lock) — alerte si croît vite.
                "skipped_ticks": int(getattr(self, "_watchdog_skipped_ticks", 0) or 0),
                "cascade_step": self._cascade_step,
                "cascade_elapsed_s": round(self._cascade_elapsed(), 1),
                "cascade_remaining_s": round(max(0.0, self._cascade_max_duration - self._cascade_elapsed()), 1),
                # [cascade intra-OV 05/09] observabilité flip proto sur AUTH_FAILED
                "ov_auth_last_proto": getattr(self, "_ov_auth_last_proto", None),
                # [graceful-aurora LOT D/J] grâce watchdog + budget restarts.
                "watchdog_last_action": getattr(self, "_watchdog_last_action", None),
                "watchdog_grace_remaining_s": max(
                    0,
                    int(getattr(self, "_auth_grace_until", 0.0) - self._now_fn()),
                )
                if getattr(self, "_auth_grace_until", 0.0) > self._now_fn()
                else 0,
                "watchdog_restarts_1h": sum(
                    1 for t in getattr(self, "_watchdog_restarts_1h", []) if self._now_fn() - t < 3600.0
                ),
                "ov_auth_cooldown_remaining_s": max(
                    0,
                    int(
                        float(getattr(self, "_ov_auth_cascade_cooldown_s", 1800.0))
                        - (
                            # `or 0.0` : sous la garde getattr-is-not-None
                            # l'attribut est un float (mypy operator sinon).
                            self._now_fn() - (self._ov_auth_last_proto_flip_at or 0.0)
                            if getattr(self, "_ov_auth_last_proto_flip_at", None) is not None
                            else float(getattr(self, "_ov_auth_cascade_cooldown_s", 1800.0))
                        )
                    ),
                ),
            },
            "identity_index": self._identity_index,
            "profiles_count": len(self._identity_profiles),
            "current_identity": self.current_identity,
            "update": {
                "enabled": self._update_enabled,
                "check_interval": self._update_check_interval,
                "apply_window": self._update_apply_window,
                "idle_minutes": self._update_idle_minutes,
                "max_defer_hours": self._update_max_defer_hours,
                "available": self._update_available,
                "current_digest": self._update_current_digest,
                "new_digest": self._update_new_digest,
                "checked_at": self._update_checked_at,
                "applied_at": self._update_applied_at,
                "last_error": self._update_last_error,
            },
        }

    # ── Docker helpers (all blocking — run via asyncio.to_thread) ──

    def _docker_run(self, args: list[str], timeout: int = 30, env: dict | None = None) -> subprocess.CompletedProcess:
        """Run a docker CLI command (blocking — call via asyncio.to_thread).

        ``env`` [plan 18/08 §2.1]: explicit child environment for `docker
        compose` invocations (see _compose_env). A child process's explicit
        env wins over BOTH the inherited parent env AND the .env file next
        to the compose file — the deterministic half of the 19/08 fix.

        [plan 18/08 §D am.8] Rotation-op funnel: while a rotation is in
        flight (_rotation_loop set by _connect_next_impl), count in-flight
        docker threads and signal their REAL end via the rotation op event
        (call_soon_threadsafe from the worker). asyncio.to_thread is NOT
        cancellable — a rotation deadline must wait for the thread to
        actually finish before launching the next attempt, or a second
        pin/compose would race the first. Reads/writes of the count are
        single-word ops (GIL-stable) and the increment happens before
        subprocess.run (which releases the GIL anyway).

        [review 18/08] funnel generation: the worker captures the rotation
        generation at op-start and only decrements if it still matches —
        the rotation teardown bumps the generation, so a thread left over
        from a cancelled rotation finishing while the NEXT rotation runs
        can no longer zero the new rotation's count.
        """
        loop = self._rotation_loop
        op_ev = self._rotation_op_event
        gen = self._rotation_op_generation
        if loop is not None and op_ev is not None:
            self._rotation_op_count += 1
        # [extern-detect] horodate nos ops mutantes (début ET fin : un
        # compose lent ne doit pas faire accuser un changement à tort).
        _mut = _is_mutating_docker_op(args)
        if _mut:
            try:
                self._last_own_docker_op_at = self._now_fn()
            except Exception:
                pass
        try:
            return subprocess.run(
                ["docker", *args],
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
        finally:
            if _mut:
                try:
                    self._last_own_docker_op_at = self._now_fn()
                except Exception:
                    pass
            if loop is not None and op_ev is not None:
                # Stale-decrement guard: the rotation's teardown bumped the
                # generation, so this op belongs to a dead rotation — leave
                # the (new) count untouched. max(0, …) is belt-and-braces.
                if self._rotation_op_generation == gen:
                    self._rotation_op_count = max(0, self._rotation_op_count - 1)
                try:
                    loop.call_soon_threadsafe(op_ev.set)
                except RuntimeError:
                    pass  # loop already closed at shutdown — nothing to wake

    def _read_live_compose_pin(self, station: int) -> tuple[str, str, bool, bool]:
        """Read the supervisor-written pin from `.env` before every compose.

        The allocator writes ``SERVER_HOSTNAMES_STATIONn`` in `.env`, but the
        proxy process inherited the boot-time value in ``os.environ``; compose
        children give the parent env precedence, so a manager recreate could
        silently revert to the old hostname (and a different NAT egress).
        `.env` is the authoritative local pin source here, with os.environ as
        the fallback when the key is absent.
        """
        host_key = f"SERVER_HOSTNAMES_STATION{int(station)}"
        country_key = f"SERVER_COUNTRIES_STATION{int(station)}"
        host = country = None
        env_path = os.path.join(os.path.dirname(self._compose_file_path()), ".env")
        try:
            with open(env_path, encoding="utf-8") as fh:
                for raw in fh:
                    line = raw.strip()
                    if line.startswith(host_key + "="):
                        host = line.split("=", 1)[1].strip().strip('"').strip("'")
                    elif line.startswith(country_key + "="):
                        country = line.split("=", 1)[1].strip().strip('"').strip("'")
        except OSError:
            pass
        host_present = host is not None
        country_present = country is not None
        if host is None:
            host = (os.getenv(host_key, "") or "").strip()
        if country is None:
            country = (os.getenv(country_key, "") or "").strip()
        return host or "", country or "", host_present, country_present

    def _compose_env(self, *, stations: list | None = None, stack: str | None = None) -> dict:
        """Explicit environment for `docker compose` children.

        [plan 18/08 §2.1] The 19/08 root cause: settings.load_env_file()
        only fills os.environ when a key is ABSENT, so a parent env loaded
        at boot wins over the .env file for every compose child — a sed on
        the file was invisible until the process restarted. The fix here is
        deterministic: the child gets the FULL parent env PLUS the
        per-station VPN_TYPE_STATION{n} values, overriding whatever stale
        value the parent carries. The compose interpolation is
        ``${VPN_TYPE_STATION{n}:-openvpn}`` (docker-compose.yml) — this is
        the ONLY surface that decides a station's stack.

        ``stations`` defaults to this manager's own station; ``stack``
        defaults to the current effective stack (compose's own default when
        unknown). During a stack flip, _apply_stack passes the TARGET stack
        so the child recreates in the requested mode even if the parent env
        still carries the previous one.
        """
        env = dict(os.environ)
        # [2026-11-30] Docker Desktop ne crée pas tun0 en kernelspace ; sans
        # cette force, WireGuard "monte" sans interface et tout bind sort
        # en control-no-egress. Les overlays la posent aussi, mais un compose
        # up direct (apply_update, canary) doit la conserver.
        env.setdefault("WIREGUARD_IMPLEMENTATION", "userspace")
        # [2026-11-03 any-country] The parent os.environ carries the
        # BOOT-TIME SERVER_COUNTRIES (e.g. Albania) and docker compose gives
        # the parent env precedence over .env. A hot-reloaded perimeter was
        # therefore silently reverted to the old country on every recreate.
        # Re-read the authoritative .env and pass it explicitly, exactly like
        # the per-station hostname pin below.
        try:
            _env_path = os.path.join(os.path.dirname(self._compose_file_path()), ".env")
            _global_sc = ""
            _station_sc: dict[int, str] = {}
            with open(_env_path, encoding="utf-8") as _fh:
                for _raw in _fh:
                    _line = _raw.strip()
                    if _line.startswith("SERVER_COUNTRIES="):
                        _global_sc = _line.split("=", 1)[1].strip().strip('"').strip("'")
                    elif _line.startswith("SERVER_COUNTRIES_STATION"):
                        _k, _, _v = _line.partition("=")
                        try:
                            _station_sc[int(_k.rsplit("STATION", 1)[1])] = _v.strip().strip('"').strip("'")
                        except (ValueError, IndexError):
                            pass
            if _global_sc:
                env["SERVER_COUNTRIES"] = _global_sc
            for _s in stations or [self._station]:
                env[f"SERVER_COUNTRIES_STATION{_s}"] = _station_sc.get(int(_s), "")
        except OSError:
            pass
        if stack is None:
            stack = self._stack_effective or "openvpn"
        for s in stations or [self._station]:
            env[f"VPN_TYPE_STATION{s}"] = stack
            # The allocator may have rewritten the pin in .env after this
            # process booted; carry it explicitly so a stale parent env can
            # never send the recreate back to the previous hostname.
            _host, _country, _host_present, _country_present = (
                self._read_live_compose_pin(s)
            )
            if _host or _host_present:
                env[f"SERVER_HOSTNAMES_STATION{s}"] = _host
                if s == self._station:
                    self._pinned_hostname = _host or None
            if _country or _country_present:
                env[f"SERVER_COUNTRIES_STATION{s}"] = _country
            if stack == "openvpn":
                _proto = getattr(self, "_ovpn_protocol_effective", "udp")
                if _proto not in ("udp", "tcp"):
                    _proto = "udp"
                env[f"OPENVPN_PROTOCOL_STATION{s}"] = _proto
                env["OPENVPN_PROTOCOL"] = _proto
                if self._config.get("custom_ovpn_file"):
                    _port = getattr(self, "_ovpn_endpoint_port_effective", "1194" if _proto == "udp" else "443")
                    try:
                        _port = str(int(_port))
                        if _port not in ("1194", "443"):
                            _port = "1194" if _proto == "udp" else "443"
                    except Exception:
                        _port = "1194" if _proto == "udp" else "443"
                    env[f"OPENVPN_ENDPOINT_PORT_STATION{s}"] = _port
                    env["OPENVPN_ENDPOINT_PORT"] = _port
        # [fix 20/08][Axe 3.1] Custom .ovpn (dashboard upload): compose's
        # volume block bind-mounts vpn_configs/custom/ → /vpn-custom (ro)
        # and stanzas interpolate ${OPENVPN_CUSTOM_CONFIG:-}. The uploaded
        # path is persisted compose-ROOT-relative (upload endpoint) — resolve
        # it next to the compose file and point the env at its in-container
        # mirror. OpenVPN stack only: a stale custom path must never leak
        # into a WireGuard stanza, and gluetun ignores it under WG anyway.
        custom_ovpn = self._config.get("custom_ovpn_file")
        if stack == "openvpn" and custom_ovpn:
            cu_path = os.path.join(os.path.dirname(self._compose_file_path()), str(custom_ovpn).replace("/", os.sep))
            if os.path.isfile(cu_path):
                env["OPENVPN_CUSTOM_CONFIG"] = f"/vpn-custom/{os.path.basename(cu_path)}"
        # [011] Garder `.env` synchronisé avec le stack réellement passé à
        # compose : le reconcile de boot lit ce fichier. Sans cette écriture,
        # un flip mémoire pouvait laisser `.env` stale et recréer une boucle
        # de divergence (F-01/G2).
        try:
            from ops.env_store import update_env

            _env_path = os.path.join(
                os.path.dirname(self._compose_file_path()), ".env"
            )
            update_env(
                _env_path,
                {
                    f"VPN_TYPE_STATION{s}": stack
                    for s in (stations or [self._station])
                },
            )
        except Exception:
            pass
        return env

    async def _await_rotation_ops_drained(self) -> None:
        """[plan 18/08 §D am.8] Wait for in-flight docker threads to end.

        Called when a rotation attempt hits the wall — the worker thread is
        inside asyncio.to_thread and CANNOT be cancelled, so a subsequent
        attempt (or the repair rung) must wait for its real finish before
        issuing another docker primitive, or two pins/composes would race
        each other. Level-triggered hazard: op_ev may already be set when
        we look (the real end raced our drain) — clear BEFORE each wait so
        a stale set cannot return us early while an op is still running.
        """
        while self._rotation_op_count > 0:
            _op_ev = self._rotation_op_event
            if _op_ev is None:
                break  # boucle de rotation arrêtée : plus rien à attendre
            _op_ev.clear()
            if self._rotation_op_count > 0:
                await _op_ev.wait()

    async def _docker_inspect(self) -> dict:
        """Inspect the gluetun container. Returns {} if absent or docker unavailable."""
        try:
            result = await asyncio.to_thread(self._docker_run, ["inspect", self._docker_container], 15)
        except RuntimeError as e:
            logger.warning("[vpn] %s", e)
            return {}
        if result.returncode != 0:
            return {}
        try:
            info = json.loads(result.stdout)[0]
        except (json.JSONDecodeError, IndexError):
            return {}
        state = info.get("State", {})
        return {
            "running": state.get("Running", False),
            "healthy": state.get("Health", {}).get("Status") == "healthy",
            "restarting": state.get("Restarting", False),
            "started_at": state.get("StartedAt", ""),
            "container_transport": _container_transport_from_inspect(info),
            "mounts": info.get("Mounts", []),
        }

    async def restart(self) -> None:
        """[v10 §9.4] Redémarrage léger du conteneur — API publique utilisée
        par le dashboard et StationSupervisor.restart().
        [graceful-aurora LOT H] garde réentrance par station (appels directs
        hors superviseur : dashboard, watchdog) — un second appel pendant un
        restart est no-op ; jamais de lock global.
        [PC-2/F1] tout restart effectif compte au budget watchdog
        (superviseur + dashboard + watchdog partagent le compteur ; le no-op
        ci-dessus ne compte pas, la voie light note déjà la sienne)."""
        if getattr(self, "_restart_in_progress", False):
            logger.info(
                "[vpn] restart déjà en cours — no-op (station %s)",
                getattr(self, "_station", "?"),
            )
            return
        # [fiab 09/09] `docker restart` relance gluetun/openvpn dans le
        # conteneur = nouveau handshake AUTH NordVPN = VRAI AUTH : passe la
        # gate anti-rafale (slot libéré dès le restart lancé, le wait qui
        # suivra chez l'appelant ne fait que poller).
        _rlock = getattr(self, "_restart_lock", None)
        if _rlock is None:
            self._note_watchdog_restart()
            await _auth_gate()
            try:
                await self._docker_restart()
            finally:
                _auth_connect_done()
            return
        async with _rlock:
            if getattr(self, "_restart_in_progress", False):
                return
            self._restart_in_progress = True
            try:
                self._note_watchdog_restart()
                await _auth_gate()
                try:
                    await self._docker_restart()
                finally:
                    _auth_connect_done()
            finally:
                self._restart_in_progress = False

    def _docker_op_begin(self) -> None:
        """[audit 2026-10-30] Mark a self-induced docker operation.

        ``_on_container_event`` ignores die/stop/kill while this counter is
        positive; it was read but never incremented, so a restart/stop could
        flip a connected station to ERROR mid-operation.
        """
        self._docker_ops_in_flight = int(getattr(self, "_docker_ops_in_flight", 0)) + 1

    def _docker_op_end(self) -> None:
        self._docker_ops_in_flight = max(0, int(getattr(self, "_docker_ops_in_flight", 0)) - 1)

    async def _docker_restart(self) -> None:
        """Restart the gluetun container to get a fresh IP."""
        self._docker_op_begin()
        try:
            result = await asyncio.to_thread(self._docker_run, ["restart", self._docker_container], 60)
            if result.returncode != 0:
                raise RuntimeError(f"\u00e9chec red\u00e9marrage docker : {result.stderr.strip() or result.stdout.strip()}")
        finally:
            self._docker_op_end()

    # ── gluetun control server client ────────────────────────────
    #
    # All access is via `docker exec <ctn> sh -c 'wget ...'`. The control
    # key comes from the CONTAINER's OWN env ($VPN_CONTROL_API_KEY, set by
    # compose credentials.env and used by the healthcheck) — wget doesn't
    # expand env vars inside --header values and docker exec never
    # propagates host env, so sh does the expansion inside the container.
    # The key therefore never appears in host argv, `ps`, or logs.
    # Port 8000 is gluetun's default control-server port, never published.
    # Routes (v3.41.3): GET /v1/vpn/status -> {"status": running|stopped},
    # GET /v1/publicip/ip -> {"public_ip": ...}, PUT /v1/vpn/settings (partial
    # merge -> validate -> stop+start). NEVER call GET /v1/vpn/settings — it
    # discloses credentials; we track the country in our own state.

    async def _control_exec(self, method: str, path: str, body: str | None = None, timeout: float = 10.0) -> list[str]:
        """Run one wget call against gluetun's control server inside the
        container. Returns the decoded stdout lines on success, [] on any
        failure (non-zero exit, wget absent, control server down, timeout).
        Never logs the key. A 204 (no body) is still a success -> [].
        """
        key_var = "VPN_CONTROL_API_KEY"
        cmd = ["exec", self._docker_container]
        script = f'wget -q -O - -T {int(timeout)} --header="X-API-Key: ${key_var}"'
        if method != "GET":
            script += f" --method={method}"
            if body:
                script += f" --body-data={_sh_quote(body)}"
        script += f" http://127.0.0.1:8000{path}"
        cmd += ["sh", "-c", script]
        try:
            result = await asyncio.to_thread(self._docker_run, cmd, int(timeout) + 5)
        except RuntimeError as e:
            logger.debug("[vpn] control server call %s %s failed: %s", method, path, e)
            return []
        combined = (result.stderr or "") + (result.stdout or "")
        if result.returncode != 0:
            # warm-avalanche Q3+Q8: 401 = clé désynchronisée → resync + arm watchdog immédiat
            if "401" in combined or "Unauthorized" in combined:
                self._control_last_401_at = time.time()
                self._control_last_error = combined.strip()[:200]
                logger.warning(
                    "[vpn] control 401 — clé désynchronisée station %s, resync credentials.env (egress %d/%d)",
                    self._station,
                    self._egress_failures,
                    self._auto_wg_egress_ticks,
                )
                self.arm_egress_watchdog()
                try:
                    if self._watchdog_event is not None:
                        self._watchdog_event.set()
                except Exception:
                    pass
            logger.debug(
                "[vpn] control server %s %s rc=%d: %s",
                method,
                path,
                result.returncode,
                combined.strip()[:200],
            )
            return []
        # même en rc 0, wget peut avoir rendu un body 401 JSON
        if "401" in combined or "Unauthorized" in combined:
            self._control_last_401_at = time.time()
            self._control_last_error = combined.strip()[:200]
            logger.warning("[vpn] control 401 (body) station %s — arm watchdog", self._station)
            self.arm_egress_watchdog()
            try:
                if self._watchdog_event is not None:
                    self._watchdog_event.set()
            except Exception:
                pass
        out = (result.stdout or "").splitlines()
        return [ln.strip() for ln in out if ln.strip()]

    async def _control_status(self, retries: int = 2) -> bool | None:
        """True when gluetun reports the VPN running, False when stopped,
        None when the control server is unreachable (fail toward the
        SOCKS5/status fallback chain).

        [hardening] retries absorb transient control-server failures on
        Docker Desktop Win (loopback flakiness, occasional 401/auth race,
        wget timeout): a single failed GET must NOT be read as 'not
        running' and churn/reboot a live tunnel. Only a *persistent* failure
        (every attempt empty/timeout/401) returns None."""
        if not self._control_enabled:
            return None
        for _i in range(max(1, retries)):
            lines = await self._control_exec("GET", "/v1/vpn/status", timeout=5)
            for ln in lines:
                try:
                    _st = json.loads(ln).get("status")
                except (json.JSONDecodeError, AttributeError):
                    continue
                if _st in ("running", "stopped"):
                    return _st == "running"
            # transient (empty/timeout/401) — retry once more before giving up
            if _i < max(1, retries) - 1:
                await asyncio.sleep(0.3)
        return None

    async def _control_public_ip(self) -> str | None:
        """IP as reported BY gluetun (self-reported, not a tunnel probe)."""
        if not self._control_enabled:
            return None
        lines = await self._control_exec("GET", "/v1/publicip/ip", timeout=5)
        for ln in lines:
            try:
                ip = json.loads(ln).get("public_ip")
            except (json.JSONDecodeError, AttributeError):
                continue
            if ip:
                return str(ip)
        return None

    async def _control_pin_country(self, country: str, timeout: float = 60.0, catchup: float = 0.0) -> bool:
        """Ask gluetun to connect through ``country`` (PUT settings -> real
        stop+start reconnect). Polls ``status: running`` at the healthy-poll
        cadence until ``timeout``. Returns True only when the VPN came back
        up (the IP itself is validated separately by the rotation path).

        ``catchup`` (am.3/am.12): once status flips to 'running', keep
        waiting up to ``catchup`` seconds for a REAL public IP to answer
        THROUGH the tunnel (cheap probe on the same SOCKS5 stack the request
        path uses). A tunnel that reports running but never answers is the
        445 s stall class — the catch-up abandons it early on an auth/TLS
        signature but otherwise yields True at the wall (running is the pin
        verdict; the IP is a speed bonus, not a gate — catchup=0 preserves
        the exact legacy behavior).

        [incident 17/08] A pin that lands on an auth/TLS-failing server
        NEVER recovers on its own (openvpn SIGUSR1-retries forever). We
        fail fast by scanning the container logs since the pin started: an
        AUTH_FAILED / TLS-negotiation line aborts the pin within
        ``_wait_healthy_poll`` so the rotation cursor advances to the next
        country immediately — instead of sitting in ``timeout`` (outage
        was ~2 min before this fix).
        """
        if not self._control_enabled or not country:
            return False
        # [fiab 09/09] VRAI reconnect = VRAI AUTH NordVPN : le pin prend un
        # slot de la gate anti-rafale AVANT le PUT settings (le PUT stop+start
        # déclenche le handshake AUTH ; le poll qui suit ne fait que lire le
        # statut). Le slot est libéré dès le PUT parti — tenir un slot pendant
        # tout le poll bloquerait les autres stations des minutes.
        await _auth_gate()
        self._pin_auth_released = False
        try:
            return await self._control_pin_country_gated(country, timeout, catchup)
        finally:
            if not getattr(self, "_pin_auth_released", False):
                _auth_connect_done()

    def _release_pin_auth(self) -> None:
        """[audit 2026-10-30] Release the AUTH slot as soon as the PUT is
        sent; the status/IP poll does not hold a NordVPN session."""
        if not getattr(self, "_pin_auth_released", False):
            self._pin_auth_released = True
            try:
                _auth_connect_done()
            except Exception:
                pass

    async def _control_pin_country_gated(self, country: str, timeout: float = 60.0, catchup: float = 0.0) -> bool:
        """Corps du pin control, appelé SOUS slot de la gate _auth_gate
        (voir _control_pin_country) — ne jamais appeler directement."""
        if not self._control_enabled or not country:
            return False
        country = _normalize_country(country)
        # [PC-11 — audit 2026-09-08] périmètre d'egress (F4 : sorties Brésil /
        # NZ / Afrique du Sud alors que server_countries = de/nl/fr/se/ch) :
        # jamais de pin hors périmètre sauf opt-out explicite.
        if not self._country_in_perimeter(country) and not bool(getattr(self, "_egress_allow_any_country", False)):
            logger.warning(
                "[POLICY] pays refusé hors périmètre s%s: %s (server_countries=%s) — "
                "pin ignoré (egress_allow_any_country: true pour autoriser)",
                self._station,
                country,
                getattr(self, "_server_countries", ""),
            )
            return False
        hostnames: list = []
        # [phase 1] mode "gluetun" : pays seul, gluetun choisit le serveur
        # (pas de fetch loads, pas de hostnames imposés).
        if self._least_loaded_enabled and getattr(self, "_server_pick_mode", "proxy") == "proxy":
            try:
                await self._fetch_nord_loads()
                hostnames = self._least_loaded_hostnames(country)
            except Exception as e:
                logger.warning(
                    "[least-loaded] selection failed for %s — pinning by country: %s",
                    country,
                    e,
                )
                hostnames = []
        # WireGuard: never pin hostnames (gluetun picks internally)
        if getattr(self, "_stack_effective", None) == "wireguard":
            hostnames = []
        sel = {"countries": [country]}
        if hostnames:
            # [audit 2026-10-30] gluetun picks among top-K: hostnames[0] is
            # only a candidate, not the chosen server. Keep it unknown until
            # the logs confirm the real peer, otherwise quality/quota tiers
            # are attributed to the wrong hostname.
            self._current_host = None
            self._last_host_resolve_at = 0.0
            sel["hostnames"] = hostnames
            logger.info(
                "[least-loaded] s%s pinning %s top-%d load: %s",
                self._station,
                country,
                len(hostnames),
                hostnames,
            )
        payload = json.dumps({"provider": {"server_selection": sel}}, separators=(",", ":"))
        lines = await self._control_exec("PUT", "/v1/vpn/settings", body=payload, timeout=10)
        self._release_pin_auth()
        # [17/08 live] gluetun v3.41.3 answers a SUCCESSFUL settings PUT
        # with "200 OK" + body "running" (7 bytes, text/plain) — NOT 204
        # No Content. We must not treat that body as a rejection, or every
        # successful pin falls back to the slow --force-recreate path.
        # Only a non-"running" body is an error response.
        if lines:
            if lines[0].strip().lower() == "running":
                pass  # accepted — proceed to the status/auth poll below
            else:
                body_low = lines[0].lower()
                if ("choices" in body_low or "hostnames" in body_low) and hostnames:
                    for h in hostnames:
                        try:
                            VPNManager._recent_servers.pop(h, None)
                        except Exception:
                            pass
                        # Blacklist rejected hostnames so next fetch skips them
                        # [plan 30/08 Lot A2] TTL progressif configuré (plus de 24 h en dur)
                        try:
                            _now_ts = time.time()
                            self._failed_hosts[h] = {
                                "failures": 1,
                                "first_failed_at": _now_ts,
                                "bad_until": _now_ts + _host_ttl_seconds(1, self._config),
                            }
                        except Exception:
                            pass
                    logger.warning(
                        "[vpn] control pin %s rejected (choices/hostnames): %s — blacklisted %d hosts, retrying filtered",
                        country,
                        lines[0][:200],
                        len(hostnames),
                    )
                    # One filtered retry: refetch loads with tech filter (cache bust) and try next candidates
                    try:
                        self._nord_loads_cache = None
                        await self._fetch_nord_loads()
                        retry_hosts = self._least_loaded_hostnames(country)
                        if retry_hosts:
                            sel2 = {"countries": [country], "hostnames": retry_hosts}
                            payload2 = json.dumps({"provider": {"server_selection": sel2}}, separators=(",", ":"))
                            lines2 = await self._control_exec("PUT", "/v1/vpn/settings", body=payload2, timeout=10)
                            if lines2 and lines2[0].strip().lower() == "running":
                                hostnames = retry_hosts
                                self._current_host = str(retry_hosts[0])
                            else:
                                if lines2 and ("choices" in lines2[0].lower() or "hostnames" in lines2[0].lower()):
                                    logger.warning(
                                        "[vpn] retry pin also rejected: %s — falling back to country-only",
                                        lines2[0][:200],
                                    )
                                # Fall back to country-only
                                sel3 = {"countries": [country]}
                                payload3 = json.dumps({"provider": {"server_selection": sel3}}, separators=(",", ":"))
                                lines3 = await self._control_exec("PUT", "/v1/vpn/settings", body=payload3, timeout=10)
                                if lines3 and lines3[0].strip().lower() not in ("running", ""):
                                    if "choices" not in lines3[0].lower() and "hostnames" not in lines3[0].lower():
                                        logger.warning("[vpn] country-only pin rejected: %s", lines3[0][:200])
                                        return False
                                lines = lines3 if lines3 else lines
                                hostnames = []
                                if not lines or lines[0].strip().lower() == "running":
                                    pass
                                else:
                                    return False
                        else:
                            # No retry hosts -> country-only
                            sel3 = {"countries": [country]}
                            payload3 = json.dumps({"provider": {"server_selection": sel3}}, separators=(",", ":"))
                            lines3 = await self._control_exec("PUT", "/v1/vpn/settings", body=payload3, timeout=10)
                            if lines3 and lines3[0].strip().lower() not in ("running", ""):
                                if "choices" not in lines3[0].lower() and "hostnames" not in lines3[0].lower():
                                    logger.warning("[vpn] country-only pin rejected: %s", lines3[0][:200])
                                    return False
                            lines = lines3 if lines3 else lines
                            hostnames = []
                            if lines and lines[0].strip().lower() != "running" and lines[0].strip():
                                return False
                    except Exception as e:
                        logger.warning("[vpn] pin retry failed: %s", e)
                        return False
                else:
                    hint = ""
                    if "choices" in body_low:
                        hint = (
                            " (gluetun reported this country name as "
                            'invalid / "not in choices" — check '
                            "server_countries)"
                        )
                    logger.warning("[vpn] control pin %s rejected: %s%s", country, lines[0][:200], hint)
                    return False
        # Bound the failure scan to logs written AFTER the pin — a stale
        # AUTH_FAILED from an earlier reconnect in the same container must
        # not abort a healthy pin.
        since_pin = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        deadline = time.monotonic() + timeout
        stopped_warned = False  # [incident 17/08] one WARN per pin — 59/line spam

        async def _scan_auth_tls() -> bool:
            """[P3 perf] UN SEUL ``docker logs`` par itération de pin : le
            texte est partagé entre les scans AUTH_FAILED et TLS (l'ancien
            code lançait un subprocess par check, à chaque poll de 0,5 s).
            Stubs sans kwarg ``text`` → chemin historique (seam §14.1.10)."""
            if not self._auth_check_supports_text():
                if await self._check_auth_failed(since_pin):
                    return True
                return await self._check_server_issue(since_pin)
            result = await asyncio.to_thread(
                self._docker_run,
                ["logs", "--since", since_pin, "--tail", "1000", self._docker_container],
                30,
            )
            if result.returncode != 0:
                return False
            text = result.stdout
            if await self._check_auth_failed(since_pin, text=text):
                return True
            return await self._check_server_issue(since_pin, text=text)

        # [roadmap] Ne PAS marquer toute la short-list top-5 comme « récente » :
        # c'était le bug qui faisait descendre le pinner dans la liste de
        # charge à chaque rotation. On retient le premier choix (le moins
        # chargé) ; le hostname réel reste visible via _current_hostname dans
        # les chemins de recovery, sans payer un docker logs supplémentaire à
        # chaque pin réussi.
        async def _on_success():
            if not hostnames:
                return
            chosen = hostnames[0]
            try:
                self._record_used_server(chosen)
            except Exception:
                pass
            try:
                _cache = getattr(self, "_nord_loads_cache", None)
                _entries = (_cache[1].get(country) if _cache else None) or []
                for _h, _load in _entries:
                    if _h == chosen:
                        self._server_load = float(_load)
                        break
            except Exception:
                pass

        while time.monotonic() < deadline:
            # Scan BEFORE leaning on the status reply: gluetun can report
            # "running" while openvpn is caught in an AUTH_FAILED retry
            # loop, so the auth scan is the decisive signal.
            if await _scan_auth_tls():
                logger.warning(
                    "[vpn] control pin %s: auth/TLS failure since pin start "
                    "— abandoning, the next country will be pinned "
                    "immediately",
                    country,
                )
                return False
            status = await self._control_status()
            if status is True:
                if catchup > 0:
                    # [plan 18/08 §B] "running" is not enough: a tunnel that
                    # never answers a real IP probe is the 445 s stall class
                    # (SOCKS5 CONNECT accepted but no data). Local loop,
                    # never _wait_healthy (its fail-fast "not running" is a
                    # false friend mid-reconnect, piège 7). Abort at once on
                    # an auth/TLS signature; otherwise yield True at the
                    # catch-up wall (running is the pin verdict).
                    catchup_deadline = time.monotonic() + catchup
                    while time.monotonic() < catchup_deadline:
                        if await _scan_auth_tls():
                            # [audit 18/08] same WARN as the pre-status scan —
                            # a TLS failure mid-catch-up was silent before
                            # (the incident was diagnosed through logs).
                            logger.warning(
                                "[vpn] control pin %s: auth/TLS failure during catch-up — abandoning",
                                country,
                            )
                            return False
                        try:
                            if await self.get_public_ip() is not None:
                                await _on_success()
                                return True  # a real IP through the tunnel
                        except Exception:
                            pass  # probe slipped — keep waiting
                        await asyncio.sleep(self._pin_scan_interval)
                await _on_success()
                return True
            if status is False:
                if not stopped_warned:
                    logger.warning("[vpn] control pin %s: VPN reports stopped", country)
                    stopped_warned = True
            await asyncio.sleep(self._pin_scan_interval)
        logger.warning("[vpn] control pin %s: not running after %.0fs", country, timeout)
        return False

    def _countries_list(self) -> list[str]:
        """Ordered rotation list from config server_countries (normalized to
        gluetun's canonical names via _normalize_country — "United_Kingdom"
        → "United Kingdom", "Czechia" → "Czech Republic"), or [] when unset."""
        raw = getattr(self, "_server_countries", "") or ""
        if not isinstance(raw, str):
            raw = str(raw)
        names = [c.strip() for c in raw.split(",") if c.strip()]
        out = []
        for c in names:
            c = _normalize_country(c)
            if c and c not in out:
                out.append(c)
        return out

    def _local_next_country(self, previous: str | None) -> str | None:
        """Deterministic local fallback when the shared state / control
        server isn't available: walk the config list from the last pinned
        country. Never returns the same country twice in a row."""
        countries = self._countries_list()
        if not countries:
            return None
        self._country_index = self._country_index % len(countries)
        nxt = countries[self._country_index]
        if countries[self._country_index] == previous:
            self._country_index = (self._country_index + 1) % len(countries)
            nxt = countries[self._country_index]
        self._country_index = (self._country_index + 1) % len(countries)
        return nxt

    def _country_in_perimeter(self, country: str | None) -> bool:
        """[PC-11 — audit 2026-09-08] True si `country` ∈ server_countries.

        [T021] Une liste vide signifie « tous les pays » : le périmètre n’est
        plus une porte par défaut. Une allowlist GUI non vide reste
        appliquée.
        """
        try:
            if not country:
                return False
            countries = self._countries_list()
            if not countries:
                return True
            return _normalize_country(country) in countries
        except Exception:
            return False

    def _assigned_country(self) -> str | None:
        """[PC-11 — audit 2026-09-08] pays d'attache DÉTERMINISTE de la station.

        Quand len(server_countries) < station_count, ≥ 2 stations partagent
        un pays : le partage est explicite (station → pays par modulo,
        loggé `[countries]`) au lieu d'une collision implicite.
        """
        try:
            countries = self._countries_list()
            if not countries:
                return None
            return countries[(int(getattr(self, "_station", 1)) - 1) % len(countries)]
        except Exception:
            return None

    def _countries_list_for_pool(self, forced_pool: set | None = None) -> list:
        """Countries list filtered to forced_pool when provided (P3 geo).

        Axe B: also intersects with geo_strict_union() when GEO strict
        policies exist and forced_pool is not explicitly provided — ensures
        background rotations never pin outside strict-allowed countries.
        """
        base = self._countries_list()
        if forced_pool is not None:
            # forced_pool is already normalized via _normalize_country
            return [c for c in base if c in forced_pool]
        # Axe B: when no forced_pool but GEO strict policies exist, narrow
        # to the union of all strict-allowed countries
        try:
            from config.settings import geo_strict_union

            _gsu = geo_strict_union()
            if _gsu:
                return [c for c in base if c in _gsu]
        except Exception:
            pass
        return base

    _geo_coalesce: dict = {}  # class-level: frozenset(allowed) -> Future

    async def ensure_geo_egress(self, allowed: set, timeout: float = 8.0) -> bool:
        """P2/P3 geo: ensure egress country is in allowed (budget ≤ min(8s, ip_probe_budget)).

        Isolation: does NOT advance SharedRotationState cursor; pins via
        forced_pool on this station only (bail court). Coalescing via
        frozenset(allowed) — N concurrent same-allowed share 1 pin. Queue
        max 8 → caller gets 503. Histogram + breaker (pays,station).
        """
        if not allowed:
            return False
        # [plan v10 §14.3.3] clé de coalescing AVEC la station : l'ancien
        # frozenset(allowed) seul faisait coalescer deux stations sur UN pin
        # exécuté par l'autre tunnel (résultat qui ne concerne pas sa propre
        # sortie géo). getattr défensif (instances de test via __new__).
        key = frozenset(allowed) | {f"__station_{getattr(self, '_station', 0)}"}
        # Coalescing: share in-flight pin for same allowed set
        existing = VPNManager._geo_coalesce.get(key)
        if existing is not None and not existing.done():
            try:
                return await asyncio.wait_for(existing, timeout=timeout + 1.0)
            except Exception:
                pass
        # Queue max guard
        if len(VPNManager._geo_coalesce) >= 8:
            raise RuntimeError("file d'attente geo pin saturée (503)")
        loop = asyncio.get_event_loop()
        fut = loop.create_future()
        VPNManager._geo_coalesce[key] = fut
        try:
            result = await self._ensure_geo_egress_inner(set(allowed), timeout)
            if not fut.done():
                fut.set_result(result)
            return result
        except Exception as e:
            if not fut.done():
                fut.set_exception(e)
            raise
        finally:
            VPNManager._geo_coalesce.pop(key, None)

    async def _ensure_geo_egress_inner(self, allowed: set, timeout: float) -> bool:
        if self._current_country and self._current_country in allowed:
            try:
                budget = min(float(timeout), float(getattr(self, "_ip_probe_budget", 8.0) or 8.0))
            except Exception:
                budget = 2.0
            probe_ok = (
                await asyncio.wait_for(self._probe_tunnel_light(), timeout=min(2.0, budget))
                if hasattr(self, "_probe_tunnel_light")
                else True
            )  # type: ignore
            if probe_ok:
                return True
        candidates = set(self._countries_list()) & set(allowed)
        # Axe B: intersect with geo_strict_union() when GEO strict policies
        # exist — prevents pinning to countries outside all strict-allowed sets
        try:
            from config.settings import geo_strict_union

            _gsu = geo_strict_union()
            if _gsu:
                candidates &= _gsu
        except Exception:
            pass
        # [plan v10 §14.3.34] _host_blacklisted appliqué aux PAYS = no-op
        # dangereux : la blacklist ne contient que des HOSTNAMES NordVPN
        # (_record_auth_failure), jamais des noms de pays. Filtre retiré.
        if not candidates:
            return False
        try:
            budget = min(float(timeout), float(getattr(self, "_ip_probe_budget", 8.0) or 8.0))
        except Exception:
            budget = 8.0
        max_tries = min(len(candidates), 3)
        for _ in range(max_tries):
            pick = None
            for c in sorted(candidates):
                pick = c
                break
            if pick is None:
                pick = sorted(candidates)[0]
            try:
                ok = await asyncio.wait_for(
                    self._control_pin_country(pick, timeout=min(20, budget), catchup=min(25, budget)),
                    timeout=budget,
                )
                if ok:
                    self._current_country = pick
                    return True
            except TimeoutError:
                logger.debug("[vpn] ensure_geo_egress timeout for %s", pick)
                return False
            except Exception as e:
                logger.debug("[vpn] ensure_geo_egress pin %s failed: %s", pick, e)
            candidates.discard(pick)
            if not candidates:
                break
        return False

    async def pin_country(self, country: str, timeout: float = 30.0) -> bool:
        """[v10 ?12.1.5] Pin MANUEL d'un pays pour cette station (dashboard).

        Réutilise _control_pin_country (PUT settings + scan auth/TLS fail-fast).
        Le pays est épinglé jusqu'à unpin_country() ou la prochaine rotation."""
        ok = await self._control_pin_country(country, timeout=timeout)
        if ok:
            # [audit 2026-10-30] A manual pin must update the state used by
            # get_status/_station_usable/next-country, otherwise the
            # selection filters on the OLD country until a rotation.
            try:
                self._current_country = _normalize_country(country)
                self._country_pinned_at = time.time()
                self._current_host = None
                self._last_host_resolve_at = 0.0
            except Exception:
                pass
        return ok

    async def unpin_country(self) -> bool:
        """[v10 §12.1.5] Restaure la sélection complète (SERVER_COUNTRIES) :
        met fin au pin manuel. Le curseur de rotation reprend son cours."""
        if not self._control_enabled:
            return False
        try:
            countries = [str(c) for c in (self._countries_list() or [])]
        except Exception:
            countries = []
        if not countries:
            logger.warning("[vpn] unpin: aucune liste de pays configurée")
            return False
        payload = json.dumps(
            {"provider": {"server_selection": {"countries": [_normalize_country(c) for c in countries]}}},
            separators=(",", ":"),
        )
        lines = await self._control_exec("PUT", "/v1/vpn/settings", body=payload, timeout=15)
        ok = bool(lines) and lines[0].strip().lower() == "running"
        if ok:
            self._current_country = None
            self._country_pinned_at = None
            logger.info("[vpn] unpin: sélection multi-pays restaurée (%d pays)", len(countries))
        return ok

    async def _pin_country_for_rotation(
        self,
        timeout: float | None = None,
        catchup: float | None = None,
        forced_pool: set | None = None,
    ) -> str | None:
        """Advance the shared country cursor and pin the next country via
        the control server (PUT /v1/vpn/settings — a real reconnect).

        ``timeout``/``catchup`` (am.3): explicit budgets override the
        configured attrs — None keeps the config defaults (60/0 = legacy).
        The fast-recover path threads 15/15 so ITS pins hit the 30 s/pin,
        120 s/4-pin wall without touching normal rotation behavior.

        Returns the pinned country name when the control server accepted
        it and the VPN came back up; None when country rotation is off,
        the control server is unavailable, or the pin failed — callers
        then fall through to the legacy restart path. On success the
        cursor has advanced (the next pin differs), so a "settings left
        unchanged" reply can never repeat a country.
        """
        if not self._country_rotation or not self._control_enabled:
            return None
        # Axe B: fallback to station-level geo constraint set by _open_via_pool
        # when forced_pool is not passed explicitly (background rotations from
        # on_quota_exhausted / on_disconnect_retry)
        if forced_pool is None:
            forced_pool = getattr(self, "_geo_forced_pool", None)
        countries = self._countries_list_for_pool(forced_pool)
        if len(countries) < 2:
            # forced_pool single-country pin still allowed
            if forced_pool and len(self._countries_list_for_pool(forced_pool)) == 1:
                nxt = self._countries_list_for_pool(forced_pool)[0]
                if nxt != self._current_country:
                    pin_timeout = self._control_pin_timeout if timeout is None else timeout
                    pin_catchup = self._control_pin_catchup if catchup is None else catchup
                    if await self._control_pin_country(nxt, timeout=pin_timeout, catchup=pin_catchup):
                        self._current_country = nxt
                        self._country_pinned_at = time.monotonic()
                        return nxt
            return None
        idx = None
        if forced_pool is None and self._shared is not None and hasattr(self._shared, "next_country"):
            try:
                idx = self._shared.next_country(self._station, self._country_offset, len(countries))
            except Exception as e:
                logger.debug("[vpn] shared country cursor failed: %s", e)
        nxt = countries[idx] if idx is not None else self._local_next_country(self._current_country)
        # forced_pool: pick first not-current
        if forced_pool is not None and (nxt is None or nxt == self._current_country):
            for c in countries:
                if c != self._current_country:
                    nxt = c
                    break
        if nxt is None or nxt == self._current_country:
            return None
        pin_timeout = self._control_pin_timeout if timeout is None else timeout
        pin_catchup = self._control_pin_catchup if catchup is None else catchup
        if await self._control_pin_country(nxt, timeout=pin_timeout, catchup=pin_catchup):
            self._current_country = nxt
            self._country_pinned_at = time.monotonic()
            logger.info("[vpn] station %d pinned country %s", self._station, nxt)
            return nxt
        return None

    async def _current_hostname(self, since: str) -> str | None:
        """Hostname gluetun is currently trying — the LAST "[<host>] Peer
        Connection Initiated with [AF_INET]<ip>:1194" line (M_INFO, visible
        from the DEFAULT verbosity 1) in container logs written since
        ``since``. [audit 18/08] that IS the OpenVPN hostname line — never
        "Connecting to [...]". The SIGUSR1 retry loop re-logs the same
        remote every ~11 s, so the last occurrence is the host in play.
        None when the container is absent or no hostname is logged."""
        result = await asyncio.to_thread(
            self._docker_run, ["logs", "--since", since, "--tail", "2000", self._docker_container], 30
        )
        if result.returncode != 0:
            return None
        return _extract_current_hostname(result.stdout)

    async def _resolve_current_host(self) -> None:
        """Complète ``_current_host`` depuis les logs après un boot sans pin.

        Au démarrage, les conteneurs peuvent être lancés par compose (pays
        seul) : aucun hostname n'est alors mémorisé. On lit le dernier
        "[host] Peer Connection Initiated" une fois par minute, jamais en
        boucle serrée (docker logs = subprocess coûteux).
        """
        if self._current_host:
            return
        now = time.monotonic()
        if now - float(getattr(self, "_last_host_resolve_at", 0.0)) < 60.0:
            return
        self._last_host_resolve_at = now
        if self._status not in (VPNState.CONNECTED, VPNState.DEGRADED):
            return
        try:
            since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 21600))
            host = await self._current_hostname(since)
            if not host:
                # [2026-11-03 any-country] The full IP→hostname map is ONE
                # API call (/v1/servers?limit=8000). The per-country
                # least-loaded fetch is 150 calls with a 150-country
                # perimeter and rate-limits the NordVPN API (observed
                # HTTP 429 on every country). Prefer the single map; only
                # fall back to the per-country fetch if it is still empty.
                if not self._nord_ip_hosts:
                    try:
                        await self._fetch_nord_ip_map()
                    except Exception:
                        pass
                if not self._nord_ip_hosts:
                    try:
                        await self._fetch_nord_loads()
                    except Exception:
                        pass
                ip = await self._current_remote_ip(since)
                if ip:
                    host = self._nord_ip_hosts.get(str(ip))
                    if not host:
                        await self._fetch_nord_ip_map()
                        host = self._nord_ip_hosts.get(str(ip))
        except Exception:
            return
        if host:
            self._current_host = host
            logger.info("[vpn] s%s current hostname resolved: %s", self._station, host)

    async def _current_remote_ip(self, since: str) -> str | None:
        """Remote IP gluetun is currently trying — the LAST "[AF_INET]<ip>"
        occurrence in container logs written since ``since``.

        [incident st1 12/10] quand le chunk ne contient aucun hostname
        (boucle SIGUSR1 précoce sur un serveur qui refuse), l'IP reste
        lisible et permet au fast-pin de sauter un serveur blacklisté."""
        result = await asyncio.to_thread(
            self._docker_run, ["logs", "--since", since, "--tail", "2000", self._docker_container], 30
        )
        if result.returncode != 0:
            return None
        return _extract_current_ip(result.stdout)

    async def _fast_recover_via_control(self, max_skips: int = 3, timeout: float = 15.0, catchup: float = 15.0) -> bool:
        """Recover an AUTH_FAILED/TLS tunnel WITHOUT compose: re-pin the
        next country via the control API (PUT /v1/vpn/settings — a real
        stop+start reconnect, ~8-15 s, vs minutes for --force-recreate).

        ``timeout=15, catchup=15`` (am.3): every pin here is 30 s max and
        the loop is bounded at ``max_skips+1`` pins → 120 s absolute wall
        for the watchdog escalation (vs 60 s wall per pin before). Normal
        rotation paths keep the configured 20/25 → 45 s wall.

        Skips blacklisted hosts without waiting for their ~11 s SIGUSR1
        retry cycle: after a successful pin the current hostname is
        extracted from logs, and a blacklisted host triggers an immediate
        re-pin (the shared cursor guarantees a different country). A FAILED
        pin is retried only when a live auth/TLS rejection is visible since
        the pin (dead-host case — the next country can work); infrastructure
        failures (control server unreachable, timeout) fall through to the
        compose path right away instead of burning the remaining attempts.

        Returns True when the tunnel is healthy on a fresh IP; False lets
        the watchdog's compose path (unchanged) be the escalation. Never
        calls compose itself — callers run under the same lock, so at most
        one recovery per tick.
        """
        if not self._country_rotation or not self._control_enabled:
            return False
        for attempt in range(max_skips + 1):
            since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            nxt = await self._pin_country_for_rotation(timeout=timeout, catchup=catchup)
            if nxt is None:
                if await self._check_auth_failed(since) or await self._check_server_issue(since):
                    logger.warning(
                        "[vpn] fast-pin: still rejecting (attempt %d/%d) — re-pinning a different country",
                        attempt + 1,
                        max_skips + 1,
                    )
                    # Backoff: hammering NordVPN with 5 rapid auth attempts
                    # triggers throttling/AUTH_FAILED storms. Space the pins.
                    # [graceful-aurora LOT C] en rafale (≥ 3 AUTH / 5 min) la
                    # pause pilotée passe à ov_auth_backoff_s (×2 plafonné),
                    # TOUJOURS via _auth_gate (throttle global jamais contourné).
                    _bo = float(getattr(self, "_auth_backoff_delay", 0.0) or 0.0)
                    # [fiab 09/09] jitter ±20% (même motif que switch_delay :
                    # 6 stations qui dorment 15 s pile repartent en rafale
                    # synchronisée → le jitter désynchronise les handshakes).
                    _raw = _bo if _bo > 0 else 15.0
                    if not under_test():
                        _raw *= random.uniform(0.8, 1.2)
                    # Injectable clock: the offline control suites replace
                    # `_sleep_fn` with a no-op. Bypassing it made a single
                    # fast-pin test wall 6 × 15 s (92 s measured).
                    await self._sleep_fn(_raw)
                    continue  # dead host: the next country can work
                return False  # infra failure: compose path is the escalation
            host = await self._current_hostname(since)
            if host:
                self._current_host = host
            # [phase 1] en mode "gluetun" la blacklist n'est pas appliquée
            # aux pins (gluetun choisit) — seul le re-pin pays sur AUTH
            # persiste, sans boucle d'évitement de host.
            # [incident st1 12/10] le serveur fautif peut n'être connu que par
            # son IP (chunk sans hostname) : le skip couvre host ET IP.
            _bad_server: str | None = None
            if getattr(self, "_server_pick_mode", "proxy") == "proxy":
                if host and self._host_blacklisted(host):
                    _bad_server = host
                else:
                    _rip = await self._current_remote_ip(since)
                    if _rip and self._host_blacklisted(_rip):
                        _bad_server = _rip
            if _bad_server:
                logger.warning(
                    "[vpn] fast-pin: %s blacklisted — skipping it (attempt %d/%d)",
                    _bad_server,
                    attempt + 1,
                    max_skips + 1,
                )
                # [fiab 09/09] jitter ±20% : désync les re-pins parallèles.
                _skip_delay = 5.0
                if not under_test():
                    _skip_delay *= random.uniform(0.8, 1.2)
                await self._sleep_fn(_skip_delay)
                continue
            if await self._finalize_ip(allow_stale=False):
                self._watchdog_backoff.record_success()
                self._set_status(VPNState.CONNECTED)
                self._error = None
                self._watchdog_mark_recovered()
                # [plan 20/08] Mark the recovery boundary BEFORE the internal
                # refresh re-scans the churn window: docker logs span
                # recoveries, so pre-recovery churn markers are stale — the
                # scan snaps to after this instant.
                self._restart_churn_recovered_at = time.time()
                self._churn_next_due = 0.0  # [v10 §14.1.10] re-scan frais immédiat
                await self.refresh_status(force=True)
                self.save_state()
                logger.info("[vpn] fast-pin: recovered — tunnel healthy (IP %s)", self._current_ip)
                return True
            # Finalize failed to land a fresh IP — try the next country.
        return False

    def _next_country_preview(self) -> str | None:
        """Best-effort preview of the next pinned country for the dashboard
        (the 'next country' cell). Mirrors _pin_country_for_rotation's pick
        WITHOUT advancing the shared cursor or the local fallback cursor."""
        if not self._country_rotation or not self._control_enabled:
            return None
        countries = self._countries_list()
        if len(countries) < 2:
            return None
        idx = None
        if self._shared is not None and hasattr(self._shared, "peek_next_country"):
            try:
                idx = self._shared.peek_next_country(self._station, self._country_offset, len(countries))
            except Exception:
                idx = None
        if idx is not None:
            nxt = countries[idx]
        else:
            # Local mirror of _local_next_country's walk — read-only.
            cursor = self._country_index % len(countries)
            nxt = countries[cursor]
            if nxt == self._current_country:
                nxt = countries[(cursor + 1) % len(countries)]
        return nxt if nxt != self._current_country else None

    async def _compose_up(self, force_recreate: bool = False) -> None:
        """Start the gluetun service via docker compose (idempotent)."""
        self._docker_op_begin()
        try:
            await self._compose_up_impl(force_recreate)
        finally:
            self._docker_op_end()

    def _station_compose_command(self, compose_file: str, stations: list[int]) -> list[str]:
        command = ["compose", "-f", compose_file]
        for station in sorted(set(stations)):
            overlay = control_plane_overlay(Path(compose_file).parent, station)
            if overlay is not None:
                command += ["-f", str(overlay)]
        return command

    async def _compose_up_impl(self, force_recreate: bool = False) -> None:
        cmd = self._station_compose_command(self._compose_file_path(), [self._station])
        cmd += ["up", "-d", "--no-deps"]
        if force_recreate:
            # A plain `docker restart` does not apply changed environment.
            cmd.append("--force-recreate")
        cmd.append(self._compose_service)
        result = await asyncio.to_thread(self._docker_run, cmd, 120, env=self._compose_env())
        if result.returncode != 0:
            # [plan 05/09 §1.4] conflit de nom (« already in use » / Conflict) :
            # conteneur stale hors compose — rm -f puis UN retry.
            err_txt = f"{result.stderr or ''} {result.stdout or ''}"
            if "already in use" in err_txt or "Conflict" in err_txt:
                rm = await asyncio.to_thread(self._docker_run, ["rm", "-f", self._docker_container], 60)
                if rm.returncode == 0 or "No such container" in (rm.stderr or ""):
                    result = await asyncio.to_thread(self._docker_run, cmd, 120, env=self._compose_env())
        if result.returncode != 0:
            raise RuntimeError(f"échec docker compose up : {result.stderr.strip() or result.stdout.strip()}")

    async def _ensure_container(self, force_recreate: bool | None = None) -> None:
        """Compose up if the container is absent, else restart it.

        ``force_recreate``: None → recreate when the last restart was a
        failure (AUTH_FAILED / server issue), so the changed compose
        definition is re-read via ``--force-recreate``; True → always
        recreate; False → plain ``docker restart``.
        """
        if force_recreate is None:
            force_recreate = bool(self._auth_failed or self._server_issue)
        info = await self._docker_inspect()
        if not info:
            await self._compose_up()
        elif force_recreate:
            # [force-update] A server_issue (TLS negotiation failure) means the
            # cached server list is stale/dead — wipe it so the recreate
            # re-downloads a FRESH list (a plain recreate reuses the volume
            # cache). Auth-failure recreates do NOT need this.
            if self._server_issue:
                await self._refresh_server_list()
            # [PC-2/F1 — audit routabilité 2026-09-08] toute recréation
            # compose = un restart : le MÊME compteur que la voie light
            # (budget watchdog_max_restarts_per_hour toutes voies).
            self._note_watchdog_restart()
            await self._compose_up(force_recreate=True)
        else:
            # [audit 2026-10-30] Le restart « plain » est un vrai redémarrage
            # lui aussi : l'ancien code ne le comptait pas dans le budget.
            self._note_watchdog_restart()
            await self._docker_restart()

    def _compose_pin_key(self) -> str:
        return f"SERVER_HOSTNAMES_STATION{self._station}"

    def _compose_country_key(self) -> str:
        return f"SERVER_COUNTRIES_STATION{self._station}"

    def _clear_compose_pin_file(self) -> None:
        """Persist ``SERVER_HOSTNAMES_STATIONn=`` next to the compose file.

        The proxy process env is updated by the caller; the file is what
        the next boot reads (compose interpolation). Best-effort: a read-only
        checkout must never block the runtime recovery.
        """
        env_path = os.path.join(os.path.dirname(self._compose_file_path()), ".env")
        try:
            with open(env_path, encoding="utf-8") as fh:
                lines = fh.read().splitlines()
        except OSError:
            return
        key = self._compose_pin_key()
        country_key = self._compose_country_key()
        changed = False
        out: list[str] = []
        for line in lines:
            stripped = line.strip()
            if stripped.startswith(key + "="):
                if stripped != key + "=":
                    line = key + "="
                    changed = True
            elif stripped.startswith(country_key + "="):
                # [2026-11-03] A hostname pin and its country pin are one
                # unit: dropping the dead host must also drop the country,
                # otherwise the station stays trapped in the exhausted
                # country instead of re-picking from the global perimeter.
                if stripped != country_key + "=":
                    line = country_key + "="
                    changed = True
            out.append(line)
        if not changed:
            return
        tmp = env_path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8", newline="") as fh:
                fh.write("\n".join(out) + "\n")
            os.replace(tmp, env_path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    async def _escape_dead_compose_pin(self, reason: str = "egress dead") -> bool:
        """Drop a dead compose-pinned server and recreate on the same country.

        A station pinned through ``SERVER_HOSTNAMES_STATIONn`` and running
        with ``country_rotation: false`` has no recovery path when that
        server dies: every restart reconnects to the same host and the
        gluetun healthcheck loop never ends. After one failed recovery
        cycle the watchdog calls this to blank the pin (process env + .env),
        then recreates so gluetun picks a live server inside
        ``SERVER_COUNTRIES``. Rate-limited so a genuinely broken country
        does not churn compose every tick.
        """
        pin = str(getattr(self, "_pinned_hostname", "") or "").strip()
        if not pin:
            return False
        now = self._now_fn()
        if self._last_pin_escape_at is not None and now - self._last_pin_escape_at < 1800.0:
            return False
        self._last_pin_escape_at = now
        logger.warning(
            "[vpn] s%s compose pin %s dead (%s) — clearing pin, gluetun will re-pick in %s",
            self._station,
            pin,
            reason,
            self._server_countries or "the configured country",
        )
        try:
            os.environ[self._compose_pin_key()] = ""
        except Exception:
            pass
        try:
            os.environ[self._compose_country_key()] = ""
        except Exception:
            pass
        try:
            self._clear_compose_pin_file()
        except Exception as e:
            logger.debug("[vpn] s%s pin clear persist failed: %s", self._station, e)
        self._pinned_hostname = None
        self._watchdog_last_action = "pin-escape"
        try:
            self._note_watchdog_restart()
        except Exception:
            pass
        await _auth_gate()
        try:
            await self._compose_up(force_recreate=True)
        finally:
            _auth_connect_done()
        return True

    async def _refresh_server_list(self) -> None:
        """[force-update] Wipe gluetun's cached provider server list so the
        next container start re-downloads a FRESH list.

        The list lives in the ``gluetunN`` volume (``/gluetun/servers.json`` +
        ``/gluetun/servers/``) and gluetun REUSES it across ``docker restart``
        — and even across ``compose up --force-recreate``, which only
        recreates the container, never the named volume. A TLS negotiation
        failure ("tls key negotiation failed") means the cached list points at
        dead/stale server IPs, so a plain restart cannot recover: the list
        must be refreshed.

        Strategy (best-effort, all errors swallowed):
          1. ``docker exec`` a ``rm -rf`` inside the (running) container — the
             normal case for a server_issue (openvpn is still retrying).
          2. If the container is DOWN (exec fails), resolve the volume name
             via ``docker inspect`` and wipe it through an ephemeral
             ``alpine`` container that mounts the same volume.
        """
        wiped = False
        try:
            await asyncio.to_thread(
                self._docker_run,
                ["exec", self._docker_container, "sh", "-c", "rm -rf /gluetun/servers.json /gluetun/servers"],
                30,
            )
            wiped = True
        except Exception as e:
            logger.warning(
                "[vpn] s%s server-list cache wipe via exec failed (%s) — trying volume fallback",
                self._station,
                e,
            )
        if not wiped:
            try:
                vol = await asyncio.to_thread(
                    self._docker_run,
                    [
                        "inspect",
                        "-f",
                        '{{range .Mounts}}{{if eq .Destination "/gluetun"}}{{.Name}}{{end}}{{end}}',
                        self._docker_container,
                    ],
                    30,
                )
                vol_name = vol.stdout.strip()
                if vol_name:
                    await asyncio.to_thread(
                        self._docker_run,
                        [
                            "run",
                            "--rm",
                            "-v",
                            f"{vol_name}:/gluetun",
                            "alpine",
                            "sh",
                            "-c",
                            "rm -rf /gluetun/servers.json /gluetun/servers",
                        ],
                        60,
                    )
                    wiped = True
            except Exception as e:
                logger.warning(
                    "[vpn] s%s server-list cache wipe via volume fallback failed (continuing): %s",
                    self._station,
                    e,
                )
        if wiped:
            logger.warning(
                "[vpn] s%s server-list cache wiped — next start re-fetches fresh list",
                self._station,
            )

    # ------------------------------------------------------------------
    # [least-loaded] Pin to the LOWEST-LOAD NordVPN servers in the chosen
    # country. NordVPN's /v1/servers/recommendations API returns servers
    # sorted by score (load-aware) with a `load` field; we pin the top-K by
    # load. Any failure degrades gracefully to the legacy country-only pin.
    # ------------------------------------------------------------------
    _NORD_COUNTRY_IDS_FALLBACK = {
        "Germany": 81,
        "Netherlands": 153,
        "France": 74,
        "Sweden": 208,
        "Switzerland": 209,
    }

    async def _http_get_json(self, url: str, timeout: int = 8):
        """stdlib JSON GET that BYPASSES any HTTP(S)_PROXY env so the host's
        direct egress is used (the app is itself a proxy and may have proxy
        env set). Runs in a thread; raises on network error."""
        import json as _json
        import urllib.request as _ur

        def _get() -> object:
            req = _ur.Request(url, headers={"User-Agent": "opencode-proxy/1.0"})
            opener = _ur.build_opener(_ur.ProxyHandler({}))
            with opener.open(req, timeout=timeout) as resp:
                return _json.loads(resp.read().decode("utf-8", "replace"))

        return await asyncio.to_thread(_get)

    async def _nord_country_id(self, name: str) -> int | None:
        if self._nord_country_ids is None:
            await self._load_nord_country_ids()
        # Relecture locale : un await a eu lieu, une autre coroutine a pu
        # réinitialiser l'attribut entre-temps (mypy narrowing + réalité).
        _ids = self._nord_country_ids
        if _ids is None:
            return None
        return _ids.get(name)

    async def _load_nord_country_ids(self) -> None:
        self._nord_country_ids = dict(self._NORD_COUNTRY_IDS_FALLBACK)
        try:
            data = await self._http_get_json("https://api.nordvpn.com/v1/servers/countries", 15)
            if isinstance(data, list):
                for c in data:
                    if c.get("name") and c.get("id"):
                        self._nord_country_ids[str(c["name"])] = int(c["id"])
        except Exception as e:
            logger.warning("[least-loaded] country-id fetch failed (fallback): %s", e)

    def _nord_tech_filter(self) -> str | None:
        """Tech filter for NordVPN recommendations API based on effective stack/proto.

        WireGuard: no hostname pinning needed (gluetun picks internally) -> None.
        OpenVPN UDP/TCP -> openvpn_udp / openvpn_tcp (ids 3/5).
        """
        if getattr(self, "_stack_effective", None) == "wireguard":
            return None
        # OpenVPN effective
        proto = getattr(self, "_ovpn_protocol_effective", "udp")
        return "openvpn_tcp" if proto == "tcp" else "openvpn_udp"

    async def _fetch_nord_loads(self) -> dict:
        """Return {country: [(hostname, load), ...] sorted by load asc},
        cached for _least_loaded_cache_s. Fetched per-country in parallel;
        on per-country failure the previous cache (if any) is kept. Empty
        dict on total failure -> caller falls back to country pinning.

        Cache key includes tech filter; tech change invalidates cache."""
        now = time.time()
        tech = self._nord_tech_filter()
        if self._nord_loads_cache is not None and (
            now - self._nord_loads_cache[0] < self._least_loaded_cache_s
            and getattr(self, "_nord_loads_cache_tech", None) == tech
        ):
            return self._nord_loads_cache[1]
        countries = self._countries_list() or []
        ids = {}
        for c in countries:
            cid = await self._nord_country_id(_normalize_country(c))
            if cid:
                ids[_normalize_country(c)] = cid

        async def _one(c: str, cid: int):
            try:
                tech_q = ""
                if tech:
                    tech_q = f"&filters%5Bservers_technologies%5D%5Bidentifier%5D={tech}"
                url = (
                    f"https://api.nordvpn.com/v1/servers/recommendations?filters%5Bcountry_id%5D={cid}&limit=50{tech_q}"
                )
                data = await self._http_get_json(url, 8)
                entries = [
                    (s["hostname"], s["load"])
                    for s in (data or [])
                    if s.get("status") == "online" and s.get("hostname") and isinstance(s.get("load"), (int, float))
                ]
                # [qualité hostname] mémorise entry IP → hostname (OpenVPN et
                # WireGuard partagent la même IP d'entrée NordVPN).
                try:
                    for s in data or []:
                        h = str(s.get("hostname") or "").strip().lower()
                        if not h:
                            continue
                        cand = [s.get("station")]
                        for ip_obj in s.get("ips") or []:
                            if isinstance(ip_obj, dict):
                                cand.append((ip_obj.get("ip") or {}).get("ip"))
                        for ip in cand:
                            if ip:
                                self._nord_ip_hosts[str(ip)] = h
                    if len(self._nord_ip_hosts) > 4096:
                        self._nord_ip_hosts = dict(list(self._nord_ip_hosts.items())[-4096:])
                except Exception:
                    pass
                return c, entries
            except Exception as e:
                logger.warning("[least-loaded] %s load fetch failed: %s", c, e)
                return c, None

        results = await asyncio.gather(*[_one(c, cid) for c, cid in ids.items()])
        result: dict = {}
        for c, entries in results:
            if entries is None:
                if self._nord_loads_cache is not None:
                    result[c] = self._nord_loads_cache[1].get(c, [])
                continue
            entries.sort(key=lambda x: x[1])
            result[c] = entries
        self._nord_loads_cache = (now, result)
        self._nord_loads_cache_tech = tech
        return result

    async def _fetch_nord_ip_map(self) -> None:
        """Carte complète entry-IP → hostname (WireGuard ne loggue que l'IP).

        L'API recommendations ne renvoie que le top-50 par pays : un pair
        WireGuard peut être hors fenêtre. La liste complète (~7 200 serveurs)
        est donc récupérée au plus une fois par heure, uniquement quand un
        hostname manque réellement.
        """
        now = time.time()
        if self._nord_ip_hosts and now - float(getattr(self, "_nord_ip_map_at", 0.0)) < 3600.0:
            return
        try:
            data = await self._http_get_json(
                "https://api.nordvpn.com/v1/servers?limit=8000", 30
            )
        except Exception as e:
            logger.debug("[quality] full NordVPN IP map fetch failed: %s", e)
            return
        if not isinstance(data, list):
            return
        mapping: dict[str, str] = {}
        for s in data:
            if not isinstance(s, dict):
                continue
            h = str(s.get("hostname") or "").strip().lower()
            if not h:
                continue
            if s.get("station"):
                mapping[str(s["station"])] = h
            for ip_obj in s.get("ips") or []:
                if isinstance(ip_obj, dict):
                    _ip = (ip_obj.get("ip") or {}).get("ip")
                    if _ip:
                        mapping[str(_ip)] = h
        if mapping:
            self._nord_ip_hosts.update(mapping)
            self._nord_ip_map_at = now
            logger.info("[quality] NordVPN IP→hostname map: %d entries", len(mapping))

    def _least_loaded_hostnames(self, country: str) -> list:
        """Top-K online lowest-load hostnames for `country`, excluding the
        auth-failure blacklist AND recently-used servers (cooldown). The
        candidate window (top-50 by load) is large enough that excluding a
        few recently-used still yields a full top-K of FRESHER servers.
        [] when disabled or no data."""
        if not self._least_loaded_enabled or self._nord_loads_cache is None:
            return []
        entries = self._nord_loads_cache[1].get(country, [])
        qcfg = self._config.get("quality_preselection") if isinstance(self._config, dict) else None
        qenabled = isinstance(qcfg, dict) and bool(qcfg.get("enabled", True))
        fn = getattr(self, "_host_quality_fn", None)
        try:
            fast = float((qcfg or {}).get("fast_tps", 50.0))
            slow = float((qcfg or {}).get("slow_tps", 20.0))
            max_load = float((qcfg or {}).get("max_load", 80.0))
        except (TypeError, ValueError):
            fast, slow, max_load = 50.0, 20.0, 80.0
        ranked: list[tuple] = []
        for h, load in entries:
            if self._host_blacklisted(h) or self._server_recent(h):
                continue
            if max_load > 0 and float(load) > max_load:
                continue
            tier = 1  # B : inconnu / moyen → load
            tps = None
            if qenabled and callable(fn):
                try:
                    q = fn(h)
                except Exception:
                    q = None
                if isinstance(q, dict) and int(q.get("n") or 0) >= 3 and q.get("tps") is not None:
                    tps = float(q["tps"])
                    if q.get("slow") or tps < slow:
                        tier = 2  # C : lent connu
                    elif tps >= fast:
                        tier = 0  # A : prouvé rapide
            ranked.append((tier, -(tps if tps is not None else 0.0), float(load), h))
        if not qenabled:
            # [audit 2026-10-30] Rebuilding the list here used to drop the
            # max_load filter and the IP/hostname blacklist, so a >80 % load
            # server could be pinned when quality preselection was disabled.
            ranked = [
                (1, 0.0, float(load), h)
                for h, load in entries
                if not (self._host_blacklisted(h) or self._server_recent(h))
                and (max_load <= 0 or float(load) <= max_load)
            ]
        ranked.sort()
        return [h for _, _, _, h in ranked[: self._least_loaded_topk]]

    # [recently-used] Cooldown registry: servers used SUCCESSFULLY are avoided
    # for _server_cooldown_s so the pinner spreads across FRESHER servers
    # instead of immediately reusing the last one. Shared across all stations
    # (class-level) so the whole system spreads, not just one station.
    _recent_servers: dict = {}

    def _server_recent(self, host: str) -> bool:
        ts = VPNManager._recent_servers.get(host)
        if ts is None:
            return False
        if (time.monotonic() - ts) < self._server_cooldown_s:
            return True
        del VPNManager._recent_servers[host]  # expired -> prune (avoid growth)
        return False

    def _record_used_server(self, host: str) -> None:
        VPNManager._recent_servers[host] = time.monotonic()
        logger.debug(
            "[recently-used] s%s server %s marked used (cooldown %ds)",
            self._station,
            host,
            self._server_cooldown_s,
        )

    # ------------------------------------------------------------------
    # [plan 18/08 §3b/3c] Stack selector (auto / wireguard / openvpn)
    # ------------------------------------------------------------------

    # ── [O3-mixed — audit 2026-09-08] flotte hétérogène déterministe ──

    _MIXED_SLOTS = ("wireguard", "openvpn-tcp", "openvpn-udp")

    def _mixed_active(self) -> bool:
        """Flotte mixte : mode auto + auto_mixed_stacks (défaut true, O3)."""
        try:
            return str(getattr(self, "_stack", "auto") or "auto").strip().lower() == "auto" and bool(
                getattr(self, "_auto_mixed_stacks", True)
            )
        except Exception:
            return False

    def _mixed_slot(self) -> str:
        """Slot déterministe de la station : (n-1) mod 3.

        s1/s4/… → wireguard, s2/s5/… → openvpn-tcp, s3/s6/… → openvpn-udp.
        """
        try:
            return self._MIXED_SLOTS[(int(getattr(self, "_station", 1)) - 1) % 3]
        except Exception:
            return "openvpn-udp"

    def apply_mixed_slot(self) -> str:
        """Applique le slot à l'état SANS docker (boot uniquement).

        Positionne ``_stack_effective`` (+ proto/ports OV) d'après le slot ;
        ``_stack`` reste "auto" (le mode choisi). Le compose up du boot
        applique donc la bonne stack sans churn supplémentaire. Les flips
        ultérieurs respectent le slot (retours WG réservés aux slots WG —
        voir _auto_flip_decision).
        """
        slot = self._mixed_slot()
        if not self._mixed_active():
            return slot
        if slot == "wireguard":
            self._stack_effective = "wireguard"
        else:
            self._stack_effective = "openvpn"
            _proto = "tcp" if slot == "openvpn-tcp" else "udp"
            self._ovpn_protocol = _proto
            self._ovpn_protocol_effective = _proto
            self._ovpn_endpoint_port_effective = "443" if _proto == "tcp" else "1194"
            try:
                self._ovpn_endpoint_port = self._ovpn_endpoint_port_effective
            except Exception:
                pass
        logger.info("[stacks] s%s→%s (flotte mixte auto)", self._station, slot)
        return slot

    def _auto_flip_decision(self) -> tuple | None:
        """Auto-mode policy, called every watchdog tick INSIDE the lock with
        fresh counters. Returns (mode, reason) when a flip is due, else None.
        Only meaningful when self._stack == "auto"; a manual selection never
        flips on its own (the user's choice wins — _apply_stack is only
        reached through set_stack() in that case).

        - effective wireguard + egress dead ≥ auto_wg_egress_ticks → openvpn
          (dead tunnel; the flip itself is the recovery).
        - effective openvpn + ≥ auto_ov_fail_threshold live AUTH_FAILED in the
          sliding 30-min window → wireguard (preferred stack).
        - effective openvpn + window empty for auto_ov_return_min (healthy
          OV for an hour) → back to wireguard (sticky: WG is preferred).
        - cooldown auto_flip_cooldown_min between auto flips (anti-flapping);
          never flip to wireguard when the key file is missing (guard).
        """
        if self._stack != "auto":
            return None
        now = self._now_fn()
        if now < self._flip_annule_cooldown_until:
            return None
        # Lazy prune of the sliding window.
        cutoff = now - 30 * 60
        self._auth_failed_window = [t for t in self._auth_failed_window if t >= cutoff]
        if self._last_auto_flip_at is not None and now - self._last_auto_flip_at < self._auto_flip_cooldown_min * 60:
            return None  # cooldown — anti-flapping
        if self._stack_effective == "wireguard":
            if self._egress_failures >= self._auto_wg_egress_ticks:
                return ("openvpn", f"egress dead {self._egress_failures} ticks")
            # [churn→OV 25/08] la boucle healthcheck gluetun PREUVE que le
            # tunnel ne passe pas : le compteur egress peut ne jamais
            # atteindre le seuil (la sonde tombe parfois dans une fenêtre
            # vivante du cycle de restart) et la station restait coincée en
            # WG pour toujours. Un churn confirmé + un heal raté = sortie
            # déterministe vers OpenVPN (le canari protège le retour).
            if self._wg_churn_fallback and getattr(self, "_restart_churn", False):
                return (
                    "openvpn",
                    f"healthcheck restart loop x{self._restart_churn_threshold} (churn→OV)",
                )
            return None
        # Effective OpenVPN below.
        if self._stack_effective != "openvpn":
            return None
        # [PR2 cascade] When cascade is active and OV fails, try next step
        # (OV UDP→TCP) instead of immediately flipping back to WG.
        # P2.3: proto is carried via _cascade_pending_proto (structured), not
        # parsed from the reason string — fixes AUTH_FAILED → proto fragility.
        if self._cascade_enabled and self._cascade_is_active():
            if self._egress_failures >= self._auto_wg_egress_ticks:
                next_step = self._cascade_next_step()
                if next_step is not None:
                    stack, proto = next_step
                    return (stack, f"cascade step {self._cascade_step}: {proto}")
            # AUTH_FAILED during cascade — try next step before giving up
            if len(self._auth_failed_window) >= self._auto_ov_fail_threshold:
                next_step = self._cascade_next_step()
                if next_step is not None:
                    stack, proto = next_step
                    return (stack, f"cascade step {self._cascade_step}: AUTH_FAILED → {proto}")
            # Cascade timed out or exhausted — state already reset by _cascade_next_step,
            # fall through to normal OV→WG / UDP→TCP logic.
        # OV UDP dead -> TCP is cheaper than jumping back to WG (firewall blocks UDP)
        # FIX auto always functional: TCP dead -> try UDP before WG (canary may block WG)
        if self._egress_failures >= self._auto_wg_egress_ticks:
            if getattr(self, "_ovpn_protocol_effective", "udp") == "udp":
                return ("openvpn", f"egress dead {self._egress_failures} ticks UDP -> TCP")
            else:
                return ("openvpn", f"egress dead {self._egress_failures} ticks TCP -> UDP")
        # [cascade intra-OV 05/09, kill-switch 05/09 soir] AUTH_FAILED localisé
        # OV → proto opposé AVANT WG — UNIQUEMENT si ov_auth_cascade_enabled.
        # Pendant un blocage compte, chaque flip = recreate = AUTH fraîches hors
        # budgets → on laisse retomber le ban au lieu d'y contribuer.
        if len(self._auth_failed_window) >= self._auto_ov_fail_threshold:
            if self._cascade_enabled and getattr(self, "_ov_auth_cascade_enabled", False):
                try:
                    _global_rem = _auth_cooldown_remaining()
                except Exception:
                    _global_rem = 0.0
                if _global_rem > 0:
                    logger.debug(
                        "[vpn-cascade] ov-auth skip: global AUTH cooldown %.0fs remaining "
                        "(panne généralisée, pas de flip proto)",
                        _global_rem,
                    )
                else:
                    cur = getattr(self, "_ovpn_protocol_effective", "udp")
                    target = "tcp" if cur == "udp" else "udp"
                    try:
                        _cd = float(getattr(self, "_ov_auth_cascade_cooldown_s", 1800.0))
                    except Exception:
                        _cd = 1800.0
                    _last = getattr(self, "_ov_auth_last_proto_flip_at", None)
                    if _last is None or (now - _last) >= _cd:
                        self._ov_auth_last_proto_flip_at = now
                        self._ov_auth_last_proto = target
                        self._cascade_pending_proto = target
                        logger.warning(
                            "[vpn-cascade] ov-auth %s → %s (%d AUTH_FAILED/30min) — proto opposé avant WG",
                            cur,
                            target,
                            len(self._auth_failed_window),
                        )
                        return (
                            "openvpn",
                            f"ov-auth cascade {cur} -> {target} ({len(self._auth_failed_window)} AUTH_FAILED/30min)",
                        )
                    else:
                        logger.debug(
                            "[vpn-cascade] ov-auth skip: cooldown local %.0fs restant (anti ping-pong %s)",
                            _cd - (now - _last),
                            cur,
                        )
            # Cascade non applicable (désactivée / cooldown) → fall through
            # vers la logique normale OV→WG ci-dessous.
        if not self._wg_key_present():
            # [Bug #4] log + blocked_reason pour observabilité dashboard
            reason = f"wireguard.env missing ({self._wg_key_file})"
            logger.warning("[vpn] auto-flip blocked: %s", reason)
            self._last_flip_blocked_reason = reason
            return None  # cannot flip to wireguard without the key
        # [stabilité 25/08] OV COLLANT : par défaut aucun retour automatique
        # OV -> WireGuard. Une station tombée sur OV (churn WG ou AUTH_FAILED)
        # y RESTE tant qu'elle fonctionne — pas d'oscillation WG<->OV. Le seul
        # retour vers WG se fait via rotation MANUELLE (_pending_flip, /v1/rotate)
        # qui n'est pas concerné par ce garde-fou. Active wg_return_enabled pour
        # ré-autoriser le retour auto (déconseillé : ravive l'oscillation).
        if not self._wg_return_enabled:
            return None
        # [O3-mixed] en flotte mixte, seuls les slots wireguard retournent
        # vers WG (canary à l'appui) — les slots OV restent stables, jamais
        # de flap global vers une stack unique.
        if self._mixed_active() and self._mixed_slot() != "wireguard":
            return None
        # Path B : seuil franchi — flip immédiat (inchangé)
        if len(self._auth_failed_window) >= self._auto_ov_fail_threshold:
            return ("wireguard", f"{len(self._auth_failed_window)} AUTH_FAILED/30min")
        # Path C' : OV sain ≥ return_min ET fenêtre strictement vide — retour WG
        # (strict vide + D' slow-burn 10min comme échappatoire blip isolé ; len*2<threshold
        # a été volontairement abandonné pour moins de flapping — D' couvre 1-2 blips en 10min)
        if (
            self._stack_since is not None
            and now - self._stack_since >= self._auto_ov_return_min * 60
            and not self._auth_failed_window
        ):
            return ("wireguard", f"OV healthy {self._auto_ov_return_min} min — return to WG")
        # Path C'' : OV bloqué ≥ (return_min+30) min — escape hatch
        if self._stack_since is not None and now - self._stack_since >= (self._auto_ov_return_min + 30) * 60:
            return ("wireguard", f"OV stuck {int((now - self._stack_since) / 60)}min — escape to WG")
        # Path D' : slow-burn 1-2 AUTH_FAILED persistés ≥10 min sur OV
        # (pas un bool, pas 5 min de flapping — old=oldest monotonic, déjà pruné 30 min)
        if self._auth_failed_window and self._stack_since is not None:
            oldest = self._auth_failed_window[0]
            if now - oldest >= self._stack_age_guard_s and now - self._stack_since >= self._stack_age_guard_s:
                return (
                    "wireguard",
                    f"{len(self._auth_failed_window)} AUTH_FAILED/30min persisted 10min — slow-burn escape",
                )
        return None

    # ── [Bug #1] Flip classification — auth/churn driven flips must not be
    # cancelled by a temporary heal (the root cause persists). ──

    @staticmethod
    def _flip_is_auth_driven(pf: tuple | None) -> bool:
        """True when the pending flip was triggered by AUTH_FAILED window breach."""
        return bool(pf and pf[0] == "wireguard" and "AUTH_FAILED" in pf[1])

    @staticmethod
    def _flip_is_churn_driven(pf: tuple | None) -> bool:
        """True when the pending flip was triggered by healthcheck restart loop."""
        return bool(pf and "restart loop" in pf[1])

    def _emergency_flip_decision(self) -> tuple | None:
        """Emergency flip for manual stacks after persistent failure.

        Auto policy respects the user's choice (``_stack != 'auto'`` → never
        flip). In production all stations in the logs failed on WG with
        ``i/o timeout`` on every handshake, so a manual ``wireguard`` stack
        looped forever on the same recovery (re-pin → restart → compose).
        This decision allows a *manual* stack to heal itself after one
        failed recovery cycle: same thresholds as auto, but gated on
        ``watchdog_backoff ≥ 1`` (at least one heal attempt actually failed)
        and the same cooldown. Returns (mode, reason) or None.
        """

        if self._stack == "auto":
            return None
        now = self._now_fn()
        cutoff = now - 30 * 60
        self._auth_failed_window = [t for t in self._auth_failed_window if t >= cutoff]
        if self._last_auto_flip_at is not None and now - self._last_auto_flip_at < self._auto_flip_cooldown_min * 60:
            return None  # cooldown — anti-flapping (shared with auto)
        # Manual = stay in type, try all ports/protocols of that type only
        # WireGuard manual: never flip to OV, just keep healing WG (re-pin country,
        # blacklist, server refresh). The tunnel stays wireguard tout port (51820
        # + country rotation). Return None -> watchdog heals same stack.
        if self._stack_effective == "wireguard":
            # Port dimension for WG is server/country rotation (51820 fixe), so
            # no protocol flip — let the normal recovery (fast-pin, restart,
            # escalate refresh) do the work. No emergency stack flip in manual.
            return None
        if self._stack_effective == "openvpn":
            # OV manual: try all OV ports/protocols (udp 1194 -> tcp 443 -> tcp 8443
            # via OPENVPN_ENDPOINT_PORT if needed) but never flip to WG.
            if self._egress_failures >= self._auto_wg_egress_ticks:
                if self._watchdog_backoff.consecutive_failures >= 1 or self._restart_churn:
                    if getattr(self, "_ovpn_protocol_effective", "udp") == "udp":
                        return ("openvpn", "emergency OV UDP dead -> TCP, recovery failed")
                    else:
                        # TCP also dead -> stay in OV, escalate will refresh servers
                        # and watchdog will retry same TCP with new country.
                        return None
            if self._restart_churn and self._watchdog_backoff.consecutive_failures >= 1:
                if getattr(self, "_ovpn_protocol_effective", "udp") == "udp":
                    return ("openvpn", "emergency OV healthcheck loop UDP -> TCP, recovery failed")
                else:
                    return None
            # AUTH_FAILED in manual OV: stay in OV, just blacklist host (no WG flip)
            return None
        return None

    def _wg_key_present(self) -> bool:
        try:
            return os.path.isfile(self._wg_key_file)
        except Exception:
            return False

    # ── [canari WG 25/08] validation egress avant flip vers WireGuard ──

    _WG_CANARY_SERVICE = "vpn-wg-test"
    # [Bug #3] TTL is now asymmetric via instance vars (_WG_CANARY_PASS_TTL_S /
    # _WG_CANARY_FAIL_TTL_S). Class-level fallback kept for tests that bypass __init__.
    _WG_CANARY_TTL_S = 600
    _WG_CANARY_BOOT_TIMEOUT_S = 90
    _WG_CANARY_PORT = 1090  # SOCKS5 du canari (compose, loopback uniquement)
    _WG_CANARY_POLL_INTERVAL_S = 4.0

    async def _canary_probe_once(self) -> bool:
        """Une sonde GET bornée via SOCKS5 du canari. Même chaîne que
        _probe_connect (httpcore[socks] requis — sinon pas de faux positif).
        Injectable dans les tests."""
        import httpx

        try:
            import httpcore  # noqa: F401

            _has_socks = True
        except ImportError:
            logger.warning("[vpn-canary] httpcore[socks] missing — canary bypass (no false positive)")
            return False
        if not _has_socks:
            return False
        try:
            client = httpx.AsyncClient(
                proxy=f"socks5://127.0.0.1:{self._WG_CANARY_PORT}",
                timeout=httpx.Timeout(4.0),
                verify=_shared_ssl_verify_context(),
            )
        except Exception:
            return False
        try:
            resp = await asyncio.wait_for(client.send(httpx.Request("GET", self._ip_check_url)), timeout=5.0)
            return getattr(resp, "status_code", 500) < 500
        except Exception:
            return False
        finally:
            try:
                await client.aclose()
            except Exception:
                pass

    async def _wg_canary_alive(self, reason: str) -> bool:
        """True si le chemin WireGuard fait VRAIMENT passer du trafic.

        Bring-up compose du service vpn-wg-test (VPN_TYPE=wireguard épinglé,
        profil wg-test), sondes répétées jusqu'au budget, teardown
        systématique. Verdict mis en cache TTL asymétrique : PASS_TTL (600s)
        quand WG vivant (pas de marteau), FAIL_TTL (90s) quand FAIL (re-test
        rapide après échec transitoire). Jamais de flip à l'aveugle.
        """
        now = self._now_fn()
        st = self._wg_canary_state
        # [Bug #3] TTL asymétrique : PASS → long cache, FAIL → re-test rapide
        _ttl = self._WG_CANARY_PASS_TTL_S if st["ok"] else self._WG_CANARY_FAIL_TTL_S
        if st["ok"] is not None and st["at"] is not None and now - st["at"] < _ttl:
            return bool(st["ok"])
        logger.warning("[vpn-canary] validation egress WireGuard (%s)…", reason)
        compose_path = self._compose_file_path()
        ok = False
        t0 = self._now_fn()
        # [PC-7 — audit routabilité] distingue l'échec d'INFRA (compose :
        # verdict INDÉTERMINÉ) de l'egress négative MESURÉE (verdict FAIL).
        _bringup_failed = False
        try:
            await asyncio.to_thread(
                self._docker_run,
                ["compose", "-f", compose_path, "rm", "-sf", self._WG_CANARY_SERVICE],
                60,
            )
            result = await asyncio.to_thread(
                self._docker_run,
                ["compose", "-f", compose_path, "up", "-d", self._WG_CANARY_SERVICE],
                240,
            )
            if result.returncode != 0:
                raise RuntimeError(result.stderr.strip() or result.stdout.strip())
            deadline = t0 + self._WG_CANARY_BOOT_TIMEOUT_S
            # Borne d'itérations : un budget en secondes ne suffit pas si une
            # horloge est pathologique (tests) — jamais de boucle infinie.
            max_iters = int(self._WG_CANARY_BOOT_TIMEOUT_S / max(self._WG_CANARY_POLL_INTERVAL_S, 0.001)) + 2
            iters = 0
            while self._now_fn() < deadline and iters < max_iters:
                iters += 1
                if await self._canary_probe_once():
                    ok = True
                    break
                await self._sleep_fn(self._WG_CANARY_POLL_INTERVAL_S)
        except Exception as e:
            _bringup_failed = True
            logger.warning("[vpn-canary] bring-up échoué: %s", e)
        finally:
            try:
                await asyncio.to_thread(
                    self._docker_run,
                    [
                        "compose",
                        "-f",
                        compose_path,
                        "rm",
                        "-sf",
                        self._WG_CANARY_SERVICE,
                    ],
                    120,
                )
            except Exception:
                pass
        if _bringup_failed and not ok:
            # [PC-7] échec d'infra, pas preuve d'egress négative : verdict
            # INDÉTERMINÉ — pas de cache FAIL (retry dès le prochain tick),
            # le flip n'est pas annulé (cf. _cancel_wg_flip_if_canary_dead).
            st["ok"] = None
            st["at"] = None
            logger.warning("[vpn-canary] verdict: INDÉTERMINÉ (bring-up, retry prochain tick)")
            return False
        st["ok"] = ok
        st["at"] = self._now_fn()
        logger.warning(
            "[vpn-canary] verdict: WireGuard %s (%.0fs)",
            "PASS" if ok else "SANS EGRESS",
            st["at"] - t0,
        )
        return ok

    async def _cancel_wg_flip_if_canary_dead(self) -> bool:
        """Verrou d'application : annule un flip wireguard non prouvé.

        Appelé JUSTE AVANT l'application de ``_pending_flip`` (hors lock,
        comme le reste du bloc). Retourne True quand un flip a été annulé —
        ``_pending_flip`` est alors None et la station RESTE sur son stack
        courant (la re-décision se fera au prochain tick, au rythme du TTL
        canari ; quand OV est sain c'est exactement le comportement voulu :
        ne jamais rejoindre un chemin WG mort « parce qu'il est préféré »).
        """
        pf = self._pending_flip
        if pf is None or pf[0] != "wireguard":
            return False
        if not getattr(self, "_WG_CANARY_ENABLED", True):
            logger.warning("[vpn-canary] disabled — gate bypassed (flip %s)", pf[1])
            return False
        if await self._wg_canary_alive(pf[1]):
            return False
        if self._wg_canary_state.get("ok") is None:
            # [PC-7] canari INDÉTERMINÉ (bring-up échoué) : pas une preuve WG
            # mort — flip MAINTENU, retry court. Le cooldown 30 min
            # (remove_wait) est réservé au verdict négatif MESURÉ.
            logger.warning(
                "[vpn-canary] flip →wireguard maintenu (canari indéterminé, retry) ; maintien sur %s",
                self._stack_effective,
            )
            return False
        self._pending_flip = None
        self._flip_annule_cooldown_until = self._now_fn() + 30 * 60
        logger.error(
            "[vpn-watchdog] flip →wireguard ANNULÉ — canari WG sans egress "
            "(%s) ; maintien sur %s jusqu'à preuve du chemin WG",
            pf[1],
            self._stack_effective,
        )
        return True

    async def _apply_stack(
        self,
        mode: str,
        reason: str = "manual",
        auto: bool = False,
        stations: list | None = None,
        force: bool = False,
    ) -> bool:
        """Serialize stack flips, then delegate to ``_apply_stack_impl``."""
        async with _stack_flip_lock():
            return await self._apply_stack_impl(
                mode, reason=reason, auto=auto, stations=stations, force=force
            )

    async def _apply_stack_impl(
        self,
        mode: str,
        reason: str = "manual",
        auto: bool = False,
        stations: list | None = None,
        force: bool = False,
    ) -> bool:
        """Switch the effective stack (compose substitution) and record the flip.
        mode ∈ {"wireguard", "openvpn"} (auto is resolved by the caller).
        Refuses wireguard when vpn_configs/wireguard.env is missing.

        By default flips ALL ACTIVE stations (global, manual). When ``stations``
        is set (auto hétérogène per-station), only those stations are flipped
        and recreated — the fleet becomes heterogeneous (WG + OV UDP + OV TCP).

        Writes VPN_TYPE_STATION{1..N} for the target stations into the .env
        next to the compose file (read-modify-write + os.replace, atomic —
        same pattern as save_state) and PRUNES stale keys from downscaled
        stations, then `compose up -d --force-recreate` on the target
        services.

        No-op semantics [fix 19/08]: when ``mode == _stack_effective`` the
        .env is STILL re-synced (an upscaled station must join the stack the
        active set already runs — without it the compose default
        ``${VPN_TYPE_STATIONn:-openvpn}`` boots it on OpenVPN under a running
        WireGuard fleet) — only the compose recreate is skipped.
        """
        if mode not in ("wireguard", "openvpn"):
            logger.error("[vpn] _apply_stack: invalid mode %r", mode)
            return False
        if mode == "wireguard" and not self._wg_key_present():
            logger.warning("[vpn] _apply_stack: refusing wireguard — %s missing", self._wg_key_file)
            return False
        # [plan 18/08 §1] Active stations: the live registry (set by the
        # lifespan / _apply_station_count). Fallback to the legacy station
        # 1/2 pair when there is no registry (standalone manager, unit
        # tests) so past dual-station behavior is unchanged.
        _managers = list(getattr(shared_state, "vpn_managers", None) or [])
        _is_global_flip = stations is None
        if stations is not None:
            # Per-station flip (auto hétérogène): explicit station list
            _map = {m._station: m._compose_service for m in _managers if m is not None}
            services = [_map.get(s, f"vpn-gluetun-{s}" if s > 1 else "vpn-gluetun") for s in stations]
            station_keys = {f"VPN_TYPE_STATION{s}" for s in stations}
        else:
            stations, services = [], []
            for _m in _managers:
                if _m is not None and _m._station not in stations:
                    stations.append(_m._station)
                    services.append(_m._compose_service)
            if not stations:
                stations = [1, 2] if self._station <= 2 else [self._station]
                services = ["vpn-gluetun", "vpn-gluetun-2"] if self._station <= 2 else [self._compose_service]
            station_keys = {f"VPN_TYPE_STATION{s}" for s in stations}
        compose_path = self._compose_file_path()
        env_path = os.path.join(os.path.dirname(compose_path), ".env")
        _ENV_RW_LOCK.acquire()
        try:
            # Read-modify-write: NEVER touch the other .env keys (secrets
            # live there) — only the active stations' VPN_TYPE_STATION vars.
            data = ""
            try:
                with open(env_path, encoding="utf-8") as f:
                    data = f.read()
            except FileNotFoundError:
                pass
            lines = data.splitlines()
            out, seen = [], set()
            for ln in lines:
                stripped = ln.strip()
                if not stripped or stripped.startswith("#") or "=" not in stripped:
                    out.append(ln)
                    continue
                key = stripped.split("=", 1)[0].strip()
                if key in station_keys:
                    seen.add(key)
                    if stripped == f"{key}={mode}":
                        out.append(ln)  # already the target value
                    else:
                        out.append(f"{key}={mode}")
                    continue
                # Prune stale per-station vars from downscaled stations so a
                # later upscale never resurrects a leftover value.
                # Per-station flip (auto hétérogène) must NOT prune other stations.
                if _is_global_flip and key.startswith("VPN_TYPE_STATION") and re.fullmatch(r"VPN_TYPE_STATION\d+", key):
                    continue
                out.append(ln)
            for key in sorted(station_keys - seen):
                out.append(f"{key}={mode}")
            tmp = env_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write("\n".join(out) + "\n")
            os.replace(tmp, env_path)
        except OSError as e:
            logger.error("[vpn] _apply_stack: cannot write %s: %s", env_path, e)
            return False
        finally:
            _ENV_RW_LOCK.release()
        # [fix 19/08] No-op check AFTER the .env write: the env must be
        # re-synced even when the stack is already effective — the compose
        # default ${VPN_TYPE_STATIONn:-openvpn} would otherwise boot a newly
        # upscaled station on OpenVPN under a running WireGuard fleet.
        # [audit 2026-10-30] For a global flip, compare EVERY active
        # manager, not just the caller: station 1 could see the target
        # stack while the others still had a stale _stack_effective.
        _target_ids = set(stations or [])
        _target_managers = [
            _m for _m in _managers if _m is not None and (_is_global_flip or _m._station in _target_ids)
        ]
        if _target_managers:
            _same_stack = all(getattr(_m, "_stack_effective", None) == mode for _m in _target_managers)
        else:
            _same_stack = mode == self._stack_effective
        if _same_stack and not force:
            logger.info("[vpn] stack already %s — no-op (env synced)", mode)
            return True
        # Recreate ALL active stations in the target stack in one compose
        # call — profiled services run when explicitly targeted (same
        # mechanism a station brings itself up). 300 s: N recreations,
        # one command.
        # [audit-2026-10-24 Phase1] blast-radius connu : 1 flip global raté =
        # flotte down. Préférer flips per-station (stations=[...], auto
        # hétérogène) ; le global manuel reste 1 commande (contrat tests
        # test_vpn_stack_nstation) avec warning explicite + stagger applicatif
        # en amont (boot_stagger_s). Voir _apply_stack séquentiel rejeté :
        # N commandes = N AUTH séquentielles + N fenêtres d'échec partielles.
        # [fiab 09/09] recréation = nouvelle connexion = VRAI AUTH : un
        # seul slot global suffit (compose unique qui refait TOUS les
        # services d'un coup — pas un slot par station). Slot libéré dès
        # le compose lancé (le poll de santé ne fait que lire le statut).
        if _is_global_flip:
            logger.warning(
                "[vpn] _apply_stack: flip GLOBAL %s services %s — préférer per-station en auto", mode, services
            )
        try:
            await _auth_gate(self._docker_container)
            cmd = self._station_compose_command(compose_path, stations)
            cmd += ["up", "-d", "--force-recreate", *sorted(services)]
            # Explicit env: the TARGET stack reaches the compose child even
            # when the parent env is stale (19/08 root cause — §2.1).
            try:
                result = await asyncio.to_thread(
                    self._docker_run, cmd, 300, env=self._compose_env(stations=stations, stack=mode)
                )
            finally:
                _auth_connect_done()
            if result.returncode != 0:
                raise RuntimeError(result.stderr.strip() or result.stdout.strip())
        except Exception as e:
            logger.error("[vpn] _apply_stack: compose recreate failed: %s", e)
            return False
        previous = self._stack_effective
        self._stack_effective = mode
        # [audit 2026-10-30] A global/per-station flip applies to every
        # targeted manager: leaving the others on a stale effective stack
        # made the next flip recreate a fleet that was already correct.
        for _m in _target_managers:
            try:
                _m._stack_effective = mode
                _m._stack_since = self._now_fn()
            except Exception:
                pass
        self._stack_since = self._now_fn()
        self._last_flip_blocked_reason = None  # [Bug #4] clear on successful flip
        # [Bug #3] Invalider le cache canari après flip OV→WG réussi — le verdict
        # PASS/OBSOLETE était avant le flip, le nouveau stack doit être re-validé.
        if mode == "wireguard" and previous == "openvpn":
            self._wg_canary_state = {"ok": None, "at": None}
        # [PR2 cascade] Reset cascade state on full stack change — the cascade
        # sequence (WG→OV UDP→OV TCP) is only meaningful per-server; a global
        # flip to WG means the cascade succeeded or was superseded.
        if mode == "wireguard":
            self._cascade_reset()
        # [PR2 P2.1] Start cascade timer at APPLICATION, not decision — otherwise
        # the 30-90s compose recreate consumes the budget before step 0.
        if mode == "openvpn" and previous == "wireguard" and self._cascade_enabled:
            if not self._cascade_is_active():
                self._cascade_start()
        if auto:
            self._last_auto_flip_at = self._now_fn()
            # [Bug #2] prune window after auto OV→WG flip — avoid stale AUTH_FAILED
            # re-triggering D' on the next tick (window spans flips, not reset by stack change)
            if mode == "wireguard":
                self._auth_failed_window = []
        self._flips.append(
            {
                "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "from": previous,
                "to": mode,
                "reason": reason,
            }
        )
        self._flips = self._flips[-20:]
        logger.info("[vpn] stack: %s→%s (%s)", previous, mode, reason)
        # When flipping to OV, ensure protocol is tracked (default udp)
        if mode == "openvpn" and not hasattr(self, "_ovpn_protocol_effective"):
            self._ovpn_protocol_effective = getattr(self, "_ovpn_protocol", "udp")
        return True

    def _sync_stack_env(self, station_stacks: dict[int, str]) -> bool:
        """[roadmap] Écrit ``VPN_TYPE_STATIONn`` par station (delta only).

        L'ancien ``_apply_stack(stations=None)`` réécrivait TOUTES les clés
        avec une seule stack. En flotte hétérogène, un upscale pouvait donc
        convertir silencieusement les stations OV en WG. Cette méthode est
        l'unique primitive de synchronisation du .env pour une flotte mixte.
        """
        wanted: dict[str, str] = {}
        for sid, stack in (station_stacks or {}).items():
            try:
                sid_i = int(sid)
            except (TypeError, ValueError):
                continue
            mode = str(stack or "").strip().lower()
            if sid_i >= 1 and mode in ("wireguard", "openvpn"):
                wanted[f"VPN_TYPE_STATION{sid_i}"] = mode
        if not wanted:
            return True
        compose_path = self._compose_file_path()
        env_path = os.path.join(os.path.dirname(compose_path), ".env")
        _ENV_RW_LOCK.acquire()
        try:
            try:
                with open(env_path, encoding="utf-8") as f:
                    lines = f.read().splitlines()
            except FileNotFoundError:
                lines = []
            out: list[str] = []
            seen: set[str] = set()
            for ln in lines:
                stripped = ln.strip()
                if not stripped or stripped.startswith("#") or "=" not in stripped:
                    out.append(ln)
                    continue
                key = stripped.split("=", 1)[0].strip()
                if key in wanted:
                    seen.add(key)
                    wanted_val = wanted[key]
                    if stripped != f"{key}={wanted_val}":
                        out.append(f"{key}={wanted_val}")
                    else:
                        out.append(ln)
                elif key.startswith("VPN_TYPE_STATION"):
                    # [roadmap] prune les clés des stations retirées : un
                    # downscale ne doit pas laisser une stack fantôme.
                    continue
                else:
                    out.append(ln)
            for key in sorted(wanted.keys() - seen):
                out.append(f"{key}={wanted[key]}")
            tmp = env_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write("\n".join(out) + "\n")
            os.replace(tmp, env_path)
            return True
        except OSError as e:
            logger.error("[vpn] _sync_stack_env: cannot write %s: %s", env_path, e)
            return False
        finally:
            _ENV_RW_LOCK.release()

    async def _apply_ovpn_protocol(self, protocol: str, reason: str = "protocol fallback") -> bool:
        """Flip OpenVPN protocol/port without changing VPN_TYPE.

        Cycle complet Q6: udp:1194 → tcp:443 → tcp:8443 → WG (via _auto_flip).
        Writes ``OPENVPN_PROTOCOL``+``OPENVPN_ENDPOINT_PORT`` for all active OV
        stations and recreates them. Logs proto:port à chaque transition.
        """

        if protocol not in ("udp", "tcp"):
            logger.error("[vpn] _apply_ovpn_protocol: invalid %r", protocol)
            return False
        if self._stack_effective != "openvpn":
            logger.warning("[vpn] _apply_ovpn_protocol: not on OV stack (%s)", self._stack_effective)
            return False
        cur_proto = getattr(self, "_ovpn_protocol_effective", "udp")
        cur_port = getattr(self, "_ovpn_endpoint_port_effective", "1194" if cur_proto == "udp" else "443")
        # Q6: cycle complet udp:1194→tcp:443→tcp:8443 (custom only, nordvpn ignore port)
        if self._config.get("custom_ovpn_file"):
            cur_key = f"{cur_proto}:{cur_port}"
            try:
                cur_idx = self._ovpn_ports.index(cur_key)
            except ValueError:
                cur_idx = 0 if cur_proto == "udp" else 1
                if cur_port == "8443":
                    cur_idx = 2
            nxt = None
            for offset in range(1, len(self._ovpn_ports) + 1):
                cand = self._ovpn_ports[(cur_idx + offset) % len(self._ovpn_ports)]
                cand_proto = cand.split(":")[0]
                if protocol != cur_proto and cand_proto != protocol:
                    continue
                nxt = cand
                break
            if nxt is None:
                nxt = self._ovpn_ports[(cur_idx + 1) % len(self._ovpn_ports)]
            target_proto, target_port_str = nxt.split(":")
            if target_proto == cur_proto and target_port_str == cur_port:
                logger.info("[vpn] ovpn endpoint already %s:%s — no-op", cur_proto, cur_port)
                return True
            protocol = target_proto
        else:
            # nordvpn: protocol toggle only (custom port not allowed)
            if protocol == cur_proto:
                logger.info("[vpn] ovpn protocol already %s — no-op", cur_proto)
                return True
            target_port_str = "1194" if protocol == "udp" else "443"
        # Per-station independent: only this station flips protocol (auto hétérogène)
        stations = [self._station]
        services = [self._compose_service]
        compose_path = self._compose_file_path()
        env_path = os.path.join(os.path.dirname(compose_path), ".env")
        _env_lock_held = False
        try:
            # [P4 race .env] même protection que _apply_stack : la réécriture
            # du .env est atomique (tmp+replace) mais le read-modify-write
            # concurrent avec un autre écrivain perdait des clés.
            _ENV_RW_LOCK.acquire()
            _env_lock_held = True
            data = ""
            try:
                with open(env_path, encoding="utf-8") as f:
                    data = f.read()
            except FileNotFoundError:
                pass
            lines = data.splitlines()
            out = []
            seen = False
            seen_port = False
            per_key = f"OPENVPN_PROTOCOL_STATION{self._station}"
            per_port_key = f"OPENVPN_ENDPOINT_PORT_STATION{self._station}"
            for ln in lines:
                stripped = ln.strip()
                if stripped.startswith(per_key + "="):
                    out.append(f"{per_key}={protocol}")
                    seen = True
                elif self._config.get("custom_ovpn_file") and stripped.startswith(per_port_key + "="):
                    out.append(f"{per_port_key}={target_port_str}")
                    seen_port = True
                elif stripped.startswith("OPENVPN_PROTOCOL=") and not stripped.startswith("OPENVPN_PROTOCOL_STATION"):
                    out.append(ln)
                elif (
                    self._config.get("custom_ovpn_file")
                    and stripped.startswith("OPENVPN_ENDPOINT_PORT=")
                    and not stripped.startswith("OPENVPN_ENDPOINT_PORT_STATION")
                ):
                    out.append(ln)
                else:
                    out.append(ln)
            if not seen:
                out.append(f"{per_key}={protocol}")
            if self._config.get("custom_ovpn_file") and not seen_port:
                out.append(f"{per_port_key}={target_port_str}")
            # Ensure global fallback exists
            if not any(l.strip().startswith("OPENVPN_PROTOCOL=") for l in out):
                out.append(f"OPENVPN_PROTOCOL={protocol}")
            else:
                for i, l in enumerate(out):
                    if l.strip().startswith("OPENVPN_PROTOCOL=") and not l.strip().startswith(
                        "OPENVPN_PROTOCOL_STATION"
                    ):
                        out[i] = f"OPENVPN_PROTOCOL={protocol}"
                        break
            if self._config.get("custom_ovpn_file"):
                if not any(l.strip().startswith("OPENVPN_ENDPOINT_PORT=") for l in out):
                    out.append(f"OPENVPN_ENDPOINT_PORT={target_port_str}")
                else:
                    for i, l in enumerate(out):
                        if l.strip().startswith("OPENVPN_ENDPOINT_PORT=") and not l.strip().startswith(
                            "OPENVPN_ENDPOINT_PORT_STATION"
                        ):
                            out[i] = f"OPENVPN_ENDPOINT_PORT={target_port_str}"
                            break
            tmp = env_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write("\n".join(out) + "\n")
            os.replace(tmp, env_path)
        except OSError as e:
            logger.error("[vpn] _apply_ovpn_protocol: cannot write %s: %s", env_path, e)
            return False
        finally:
            if _env_lock_held:
                _env_lock_held = False
                _ENV_RW_LOCK.release()
        try:
            prev = getattr(self, "_ovpn_protocol_effective", "udp")
            prev_port = getattr(self, "_ovpn_endpoint_port_effective", "1194" if prev == "udp" else "443")
            self._ovpn_protocol_effective = protocol
            self._ovpn_protocol = protocol
            if self._config.get("custom_ovpn_file"):
                self._ovpn_endpoint_port_effective = target_port_str
                self._ovpn_endpoint_port = target_port_str
                try:
                    self._ovpn_port_idx = self._ovpn_ports.index(f"{protocol}:{target_port_str}")
                except ValueError:
                    pass
            # [fiab 09/09] flip = recréation = nouvelle connexion = VRAI AUTH :
            # gate avant le compose, slot libéré dès le compose lancé (le
            # wait_healthy qui suit ne fait que poller).
            await _auth_gate()
            cmd = self._station_compose_command(compose_path, stations)
            cmd += ["up", "-d", "--force-recreate", *sorted(services)]
            env = self._compose_env(stations=stations, stack="openvpn")
            try:
                result = await asyncio.to_thread(self._docker_run, cmd, 300, env=env)
            finally:
                _auth_connect_done()
            if result.returncode != 0:
                self._ovpn_protocol_effective = prev
                self._ovpn_protocol = prev
                if self._config.get("custom_ovpn_file"):
                    self._ovpn_endpoint_port_effective = prev_port
                    self._ovpn_endpoint_port = prev_port
                raise RuntimeError(result.stderr.strip() or result.stdout.strip())
        except Exception as e:
            logger.error("[vpn] _apply_ovpn_protocol: compose failed: %s", e)
            return False
        # Per-station independent: no propagate to siblings (auto hétérogène)
        # Persist selected (global fallback)
        try:
            from config.settings import yaml_set

            yaml_set("ip_rotation", "ovpn_protocol", protocol)
            if self._config.get("custom_ovpn_file"):
                yaml_set("ip_rotation", "ovpn_endpoint_port", target_port_str)
        except Exception:
            pass
        if self._config.get("custom_ovpn_file"):
            self._flips.append(
                {
                    "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "from": f"openvpn-{prev}:{prev_port}",
                    "to": f"openvpn-{protocol}:{target_port_str}",
                    "reason": reason,
                }
            )
            self._flips = self._flips[-20:]
            logger.warning("[vpn] ovpn endpoint: %s:%s→%s:%s (%s)", prev, prev_port, protocol, target_port_str, reason)
        else:
            self._flips.append(
                {
                    "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "from": f"openvpn-{prev}",
                    "to": f"openvpn-{protocol}",
                    "reason": reason,
                }
            )
            self._flips = self._flips[-20:]
            logger.warning("[vpn] ovpn protocol: %s→%s (%s)", prev, protocol, reason)
        return True

    # ── [PR2 cascade] Per-server technology cascade: WG → OV UDP → OV TCP ──

    def _cascade_start(self) -> None:
        """Begin a per-server cascade: WG failed, try OV UDP then OV TCP.
        Resets the step counter and records the start time."""
        self._cascade_step = 0
        self._cascade_started_at = time.monotonic()
        self._cascade_pending_proto = None
        logger.info("[vpn-cascade] starting per-server cascade (WG → OV UDP → OV TCP)")

    def _cascade_elapsed(self) -> float:
        """Seconds since cascade started, or 0 if not active."""
        if self._cascade_started_at is None:
            return 0.0
        return time.monotonic() - self._cascade_started_at

    def _cascade_is_active(self) -> bool:
        """True while a cascade is in progress and within the time budget."""
        if self._cascade_started_at is None:
            return False
        return self._cascade_elapsed() < self._cascade_max_duration

    def _cascade_next_step(self) -> tuple[str, str | None] | None:
        """Advance to the next cascade step. Returns (stack, protocol) or None
        if the cascade is exhausted or timed out.

        Sequence: OV UDP (step 0) → OV TCP (step 1). After step 1, the
        cascade is done — the caller should escalate (next country / recovery).
        Skips a step whose proto equals the current effective protocol (anti
        ping-pong P2.4 — the initial WG→OV flip already set tcp/udp).
        """
        if not self._cascade_enabled:
            return None
        if not self._cascade_is_active():
            logger.info("[vpn-cascade] timed out after %.0fs — cascade exhausted", self._cascade_elapsed())
            self._cascade_reset()
            return None
        # P2.4: skip proto == effective (avoid udp→tcp→udp ping-pong)
        while self._cascade_step < len(self._cascade_sequence):
            stack, proto = self._cascade_sequence[self._cascade_step]
            eff = getattr(self, "_ovpn_protocol_effective", "udp")
            if proto == eff:
                logger.info("[vpn-cascade] skip step %d proto %s == effective — advancing", self._cascade_step, proto)
                self._cascade_step += 1
                continue
            break
        if self._cascade_step >= len(self._cascade_sequence):
            logger.info(
                "[vpn-cascade] all %d steps exhausted within %.0fs",
                len(self._cascade_sequence),
                self._cascade_elapsed(),
            )
            self._cascade_reset()
            return None
        stack, proto = self._cascade_sequence[self._cascade_step]
        self._cascade_step += 1
        self._cascade_pending_proto = proto
        logger.info(
            "[vpn-cascade] step %d/%d: %s %s (%.0fs elapsed)",
            self._cascade_step,
            len(self._cascade_sequence),
            stack,
            proto,
            self._cascade_elapsed(),
        )
        return (stack, proto)

    def _cascade_reset(self) -> None:
        """Clear cascade state after completion or timeout."""
        self._cascade_step = 0
        self._cascade_started_at = None
        self._cascade_pending_proto = None

    async def set_stack(
        self,
        mode: str,
        propagate: bool = True,
        stations: list[int] | None = None,
        force: bool = False,
    ) -> dict:
        """API entry point (dashboard). mode ∈ {"auto", "wireguard", "openvpn"}.
        For a manual selection: apply it immediately (reason="manual").
        propagate=False → state-only sync (used for the other managers:
        _apply_stack already recreated ALL active containers — a second
        compose call would be a duplicate).
        ``stations`` restreint le flip à ces stations (pas de flip global).
        ``force`` recrée même si l'état mémoire prétend déjà la cible
        (réparation d'une divergence état/conteneur).
        Returns a result dict for the dashboard."""
        if mode not in ("auto", "wireguard", "openvpn"):
            return {"ok": False, "error": f"unknown stack {mode!r}"}
        if mode == "auto":
            # Back to auto: no forced flip — the watchdog policy resumes at
            # the next tick from the current effective stack (WG stays WG).
            self._stack = "auto"
            self._stack_manual = False
            self._auth_failed_window = []
            self._last_auto_flip_at = None
            self.save_state()
            logger.info("[vpn] stack: auto (effective %s, watchdog resumes)", self._stack_effective)
            return {"ok": True, "effective": self._stack_effective}
        if propagate:
            ok = await self._apply_stack(mode, reason="manual", stations=stations, force=force)
            if ok:
                self._stack = mode  # manual selection wins over auto policy
                self._stack_manual = True
                self.save_state()
        else:
            # State-only: station-2 manager mirrors the flip already applied
            # by station 1's _apply_stack (both containers were recreated).
            self._stack = mode
            self._stack_effective = mode
            self._stack_since = self._now_fn()
            self._stack_manual = True
            self._auth_failed_window = []
            self._last_auto_flip_at = None
            self.save_state()
            ok = True
        return {"ok": ok, "effective": self._stack_effective}

    def stack_info(self) -> dict:
        """Snapshot for GET /api/vpn-stack-info (dashboard rendering)."""
        now = self._now_fn()
        return {
            "selected": self._stack,
            "effective": self._stack_effective,
            "ovpn_protocol": getattr(self, "_ovpn_protocol", "udp"),
            "ovpn_protocol_effective": getattr(self, "_ovpn_protocol_effective", "udp"),
            "ovpn_ports": getattr(self, "_ovpn_ports", ["udp:1194", "tcp:443"]),
            "ovpn_port_idx": getattr(self, "_ovpn_port_idx", 0),
            "auto_hetero_boot": getattr(self, "_auto_hetero_boot", False),
            "keys_present": self._wg_key_present(),
            "egress_failures": self._egress_failures,
            "egress_armed": self._egress_failures > 0,
            "wg_egress_ticks": self._auto_wg_egress_ticks,
            "last_conn_failure_at": self._last_conn_failure_at,
            "signal_count": self._conn_failure_signal_count,
            "auth_failed_window": len(self._auth_failed_window),
            "auth_failed_threshold": self._auto_ov_fail_threshold,
            "cooldown_min": self._auto_flip_cooldown_min,
            "stack_since": self._stack_since,
            "flips": self._flips[-5:],
            "control_last_401_at": getattr(self, "_control_last_401_at", None),
            "control_last_error": getattr(self, "_control_last_error", None),
            "socks5_eof_count": getattr(self, "_socks5_eof_count", 0),
            # [Bug #4] flip observability — mirrors get_status for dashboard
            "pending_flip": self._pending_flip,
            "flip_blocked_reason": self._last_flip_blocked_reason,
            "cooldown_remaining_s": (
                0
                if self._last_auto_flip_at is None
                else max(0, int(self._auto_flip_cooldown_min * 60 - (now - self._last_auto_flip_at)))
            ),
            "auth_failed_oldest_age_s": (
                None if not self._auth_failed_window else max(0, int(now - self._auth_failed_window[0]))
            ),
            "wg_key_file": self._wg_key_file,
            "stack_since_age_s": (None if self._stack_since is None else max(0, int(now - self._stack_since))),
            "wg_canary_ok": self._wg_canary_state["ok"],
            "wg_canary_age_s": (
                None if self._wg_canary_state["at"] is None else max(0, int(now - self._wg_canary_state["at"]))
            ),
            # [Bug #3] canary TTL config for dashboard observability
            "wg_canary_fail_ttl": self._WG_CANARY_FAIL_TTL_S,
            "wg_canary_pass_ttl": self._WG_CANARY_PASS_TTL_S,
            "wg_canary_enabled": self._WG_CANARY_ENABLED,
            # [PR2 cascade] Per-server technology cascade state
            "cascade_enabled": self._cascade_enabled,
            "cascade_active": self._cascade_is_active(),
            "cascade_step": self._cascade_step,
            "cascade_elapsed_s": round(self._cascade_elapsed(), 1),
            "cascade_remaining_s": round(max(0.0, self._cascade_max_duration - self._cascade_elapsed()), 1),
            # [cascade intra-OV 05/09] observabilité flip proto sur AUTH_FAILED
            "ov_auth_last_proto": getattr(self, "_ov_auth_last_proto", None),
            "ov_auth_cascade_cooldown_s": float(getattr(self, "_ov_auth_cascade_cooldown_s", 1800.0)),
        }

    # ── [P2] Réparation auth bornée ─────────────────────────────────
    def _note_egress_restart(self, now: float | None = None) -> None:
        ts = self._now_fn() if now is None else float(now)
        self._egress_restart_times.append(ts)
        self._egress_restart_times = [t for t in self._egress_restart_times if ts - t < 3600.0]

    def _egress_restart_budget_ok(self) -> bool:
        try:
            mx = max(1, int(getattr(self._repair_policy, "egress_restart_budget_per_hour", 6)))
        except Exception:
            mx = 6
        now = self._now_fn()
        self._egress_restart_times = [t for t in self._egress_restart_times if now - t < 3600.0]
        return len(self._egress_restart_times) < mx

    def _park_egress(self, cause: str, now: float | None = None) -> None:
        ts = self._now_fn() if now is None else float(now)
        _park_s = max(60.0, float(getattr(self._repair_policy, "park_s", 1800.0)))
        self._repair_state.park(self._repair_policy, ts, cause=cause)
        self._parked_until = ts + _park_s
        self._auth_park_until = 0.0
        self._egress_parked = True
        self._egress_dead_since = None
        self._watchdog_last_action = f"egress-parked:{cause}"
        self._error = f"egress parked: {cause}"
        try:
            self._set_status(VPNState.ERROR)
        except Exception:
            pass
        self._mark_pool_parked(cause, _park_s)
        logger.error("[vpn] s%s egress PARKED %.0fs — cause=%s", self._station, _park_s, cause)

    def _note_pool_health(self, ok: bool, cause: str | None = None) -> None:
        try:
            _pool = getattr(shared_state, "free_ip_pool", None)
            if _pool is not None and hasattr(_pool, "note_station_probe"):
                _pool.note_station_probe(self, bool(ok), cause=cause)
        except Exception:
            pass

    def _mark_pool_repairing(self, cause: str) -> None:
        try:
            _pool = getattr(shared_state, "free_ip_pool", None)
            if _pool is not None and hasattr(_pool, "mark_station_repairing"):
                _pool.mark_station_repairing(self, cause=cause)
        except Exception:
            pass

    def _mark_pool_parked(self, cause: str, seconds: float) -> None:
        try:
            _pool = getattr(shared_state, "free_ip_pool", None)
            if _pool is not None and hasattr(_pool, "mark_station_parked"):
                _pool.mark_station_parked(self, cause=cause, seconds=seconds)
        except Exception:
            pass

    def _mark_pool_repaired(self) -> None:
        try:
            _pool = getattr(shared_state, "free_ip_pool", None)
            if _pool is not None and hasattr(_pool, "mark_station_repaired"):
                _pool.mark_station_repaired(self)
        except Exception:
            pass

    def _record_last_good(self, now: float | None = None) -> None:
        """Mémorise le dernier egress réellement sain (pays/host/IP)."""
        ts = self._now_fn() if now is None else float(now)
        country = getattr(self, "_current_country", None)
        host = getattr(self, "_current_host", None)
        ip = getattr(self, "_current_ip", None)
        if country or host or ip:
            self._last_good_country = str(country) if country else self._last_good_country
            self._last_good_host = str(host) if host else self._last_good_host
            self._last_good_ip = str(ip) if ip else self._last_good_ip
            self._last_good_at = ts
        try:
            self._repair_state.mark_last_good(country=country, host=host, ip=ip, now=ts)
        except Exception:
            pass
        try:
            self.save_state()
        except Exception:
            pass

    def _auth_transport(self) -> str:
        """Transport key used to scope the AUTH guard.

        OpenVPN UDP/TCP and WireGuard are rate-limited independently by
        NordVPN; a pause on one must never freeze the others.
        """

        try:
            stack = str(getattr(self, "_stack_effective", "openvpn") or "openvpn")
            if stack == "wireguard":
                return "wireguard"
            proto = str(getattr(self, "_ovpn_protocol_effective", "udp") or "udp").lower()
            return f"openvpn-{proto if proto in ('udp', 'tcp') else 'udp'}"
        except Exception:
            return "openvpn-udp"

    def _configure_auth_guard(self) -> None:
        """Apply the configured AUTH pause to the shared guard.

        The guard is created at import time with 300/900 s defaults and used
        to ignore ``auth_global_pause_s``. A 15-minute pause froze every
        transport and kept the fleet at 0/6. The configured pause is capped at
        60 s here: a longer pause can only lose uptime, since the per-IP 429
        ledger already protects the quota.
        """

        try:
            policy = self._repair_policy
            pause = min(60.0, max(5.0, float(policy.auth_global_pause_s)))
            _STATION_AUTH_GUARD.window_s = max(
                5.0, float(policy.auth_global_window_s)
            )
            _STATION_AUTH_GUARD.min_stations = max(
                2, int(policy.auth_global_min_stations)
            )
            _STATION_AUTH_GUARD.pause_s = pause
            _STATION_AUTH_GUARD.max_pause_s = max(pause, min(60.0, pause * 2.0))
        except Exception:
            pass

    def _auth_global_pause_remaining(self) -> float:
        try:
            return float(_STATION_AUTH_GUARD.remaining(self._now_fn()))
        except Exception:
            return 0.0

    def _all_peers_auth_failed(self) -> bool:
        """True si toutes les stations actives sont en AUTH_FAILED (credentials)."""
        try:
            import shared_state as _ss

            peers = [
                m
                for m in (getattr(_ss, "vpn_managers", None) or [])
                if m is not None and not getattr(m, "_disabled", False)
            ]
            if len(peers) < 2:
                return False
            active = [m for m in peers if getattr(m, "_enabled", True)]
            if len(active) < 2:
                return False
            return all(bool(getattr(m, "_auth_failed", False)) for m in active)
        except Exception:
            return False

    def _park_auth(self, cause: str, now: float | None = None) -> None:
        ts = self._now_fn() if now is None else float(now)
        self._repair_state.park(self._repair_policy, ts, cause=cause)
        self._auth_park_until = ts + max(30.0, float(self._repair_policy.park_s))
        self._parked_until = self._auth_park_until
        self._auth_next_retry_at = self._auth_park_until
        self._auth_failed = True
        self._repairing = False
        self._egress_parked = False
        self._watchdog_last_action = f"parked:{cause}"
        self._error = f"station parked: {cause}"
        self._mark_pool_parked(cause, float(self._repair_policy.park_s))
        try:
            self._set_status(VPNState.ERROR)
        except Exception:
            pass
        logger.error(
            "[vpn] s%s PARKED %.0fs — cause=%s (action requise)",
            self._station,
            self._repair_policy.park_s,
            cause,
        )

    async def _stop_service(self) -> None:
        """Arrêt RÉEL du service (pas un sleep proxy) — le conteneur ne doit
        plus renvoyer d'AUTH pendant la fenêtre de silence."""
        self._docker_op_begin()
        try:
            compose_file = self._compose_file_path()
            result = await asyncio.to_thread(
                self._docker_run,
                ["compose", "-f", compose_file, "stop", self._compose_service],
                120,
                env=self._compose_env(),
            )
            if result.returncode != 0:
                raise RuntimeError(
                    f"compose stop failed: {result.stderr.strip() or result.stdout.strip()}"
                )
            try:
                self._set_status(VPNState.DISCONNECTED)
            except Exception:
                pass
        finally:
            self._docker_op_end()

    async def _pin_last_good(self) -> bool:
        """Re-pin le dernier pays sain si disponible."""
        country = self._last_good_country or getattr(self, "_current_country", None)
        if not country:
            return False
        try:
            ok = await self._control_pin_country(str(country), timeout=30.0, catchup=5.0)
        except Exception:
            ok = False
        if ok:
            logger.info("[vpn] s%s auth repair: re-pin last good country=%s", self._station, country)
        return bool(ok)

    def _launch_auth_repair(self, cause: str = "auth_throttle") -> None:
        """Démarre le worker de réparation auth (single-flight)."""
        if not self._station_repair_enabled:
            return
        task = self._auth_repair_task
        if task is not None and not task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._credentials_suspect = cause == "credentials"
        self._mark_pool_repairing(cause)
        self._auth_repair_task = loop.create_task(self._auth_repair_loop(cause))

    async def _auth_repair_loop(self, cause: str) -> None:
        """Applique la séquence auth du plan, sans dépasser les budgets."""
        try:
            while not getattr(self, "_closing", False):
                now = self._now_fn()
                if self._credentials_suspect:
                    self._park_auth("credentials", now)
                    return
                if self._all_peers_auth_failed():
                    self._credentials_suspect = True
                    self._park_auth("credentials", now)
                    return
                if self._auth_park_until > now:
                    await self._repair_sleep(min(30.0, self._auth_park_until - now))
                    continue
                if not self._auth_failed:
                    # Le tunnel a guéri pendant l'attente.
                    self._repair_state.note_success(now)
                    return
                if not self._repair_state.due(now):
                    wait = min(30.0, max(0.1, self._repair_state.next_retry_at - now))
                    await self._repair_sleep(wait)
                    continue
                _transport = self._auth_transport()
                if not _STATION_AUTH_GUARD.allow_probe(
                    self._station, now, transport=_transport
                ):
                    wait = min(
                        30.0,
                        max(
                            0.1,
                            _STATION_AUTH_GUARD.remaining(now, transport=_transport),
                        ),
                    )
                    await self._repair_sleep(wait)
                    continue
                action = self._repair_state.plan(self._repair_policy, now)
                if action.action == PARK:
                    self._park_auth(cause or "auth_throttle", now)
                    return
                logger.info(
                    "[vpn] s%s auth repair attempt=%d action=%s delay=%.0fs cause=%s",
                    self._station,
                    action.attempt,
                    action.action,
                    action.delay_s,
                    cause,
                )
                healed = False
                self._repairing = True
                try:
                    async with self._lock:
                        if action.action == RESTART:
                            await _auth_gate(self._docker_container)
                            try:
                                await self._docker_restart()
                            finally:
                                _auth_connect_done()
                            await self._wait_healthy(timeout=60)
                        elif action.action == STOP:
                            await self._stop_service()
                            await self._repair_sleep(max(0.0, action.delay_s))
                            await _auth_gate(self._docker_container)
                            try:
                                await self._ensure_container()
                            finally:
                                _auth_connect_done()
                            await self._wait_healthy(timeout=120)
                        elif action.action == PIN_LAST_GOOD:
                            await self._pin_last_good()
                            await _auth_gate(self._docker_container)
                            try:
                                await self._ensure_container()
                            finally:
                                _auth_connect_done()
                            await self._wait_healthy(timeout=120)
                        elif action.action == RECREATE:
                            await _auth_gate(self._docker_container)
                            try:
                                await self._ensure_container(force_recreate=True)
                            finally:
                                _auth_connect_done()
                            await self._wait_healthy(timeout=120)
                        elif action.action == STACK:
                            target = "openvpn" if getattr(self, "_stack_effective", None) == "wireguard" else "wireguard"
                            await self._apply_stack(target, reason="auth repair", auto=True, stations=[self._station])
                        healed = await self._auth_probe_after_repair()
                except Exception as exc:
                    self._repair_state.note_failure(f"{type(exc).__name__}: {exc}", self._now_fn())
                finally:
                    self._repairing = False
                    self._repair_state.note_attempt(action, self._now_fn())
                if healed:
                    self._auth_repair_succeeded()
                    return
                self._repair_state.note_failure(
                    self._repair_state.last_error or "auth-still-failing",
                    self._now_fn(),
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("[vpn] s%s auth repair crashed: %s", self._station, exc)
        finally:
            self._auth_repair_task = None

    async def _auth_probe_after_repair(self) -> bool:
        """Vérifie auth + egress réel avant de considérer la station réparée."""
        try:
            started_at = await self._wait_healthy(timeout=60)
        except Exception:
            return False
        if not started_at:
            return False
        try:
            if await self._check_auth_failed(started_at):
                return False
            if not await self._probe_tunnel_light():
                return False
        except Exception:
            return False
        return True

    def _auth_repair_succeeded(self) -> None:
        now = self._now_fn()
        self._auth_failed = False
        self._server_issue = False
        self._credentials_suspect = False
        self._egress_parked = False
        self._auth_park_until = 0.0
        self._parked_until = 0.0
        self._auth_next_retry_at = 0.0
        self._auth_cool_until = 0.0
        self._auth_grace_until = 0.0
        self._repair_state.note_success(now)
        self._record_last_good(now)
        try:
            self._auth_fail_times.clear()
            self._auth_failed_window.clear()
        except Exception:
            pass
        try:
            _STATION_AUTH_GUARD.clear()
        except Exception:
            pass
        try:
            self._note_effective_ok()
            self._set_status(VPNState.CONNECTED)
        except Exception:
            pass
        self._mark_pool_repaired()
        self._note_pool_health(True, cause="auth-repaired")
        self._watchdog_last_action = "auth-repaired"
        logger.warning("[vpn] s%s auth repair SUCCESS — restored", self._station)
        try:
            self.save_state()
        except Exception:
            pass

    async def _check_auth_failed(self, started_at: str = "", text: str | None = None) -> bool:
        """Scan container logs for AUTH_FAILED (OpenVPN auth rejection).

        RECOVERY-AWARE ([incident 17/08]: gluetun's OpenVPN retry loop logs
        an AUTH_FAILED push then lands on a working server and prints
        "Initialization Sequence Completed" — the failure is recovered, not
        live. An AUTH_FAILED before the LAST successful sequence is stale
        and must not flip the state to ERROR; only an AUTH_FAILED AFTER the
        last success (or with no success at all) is a live rejection. This
        also covers the old StartedAt-bounding case: a pre-restart failure
        in the window is likewise followed by a success after the restart.
        Falls back to a 10-minute window when the start time is unknown.
        [v10 §14.1.10] ``text`` pré-fetché par refresh_status → un SEUL docker
        logs par tick pour auth+server_issue (budget subprocess ÷2).
        """
        if text is None:
            since = started_at if started_at else "10m"
            result = await asyncio.to_thread(
                self._docker_run, ["logs", "--since", since, "--tail", "2000", self._docker_container], 30
            )
            if result.returncode != 0:
                return False
            text = result.stdout
        if "AUTH_FAILED" not in text and "auth failed" not in text.lower():
            return False  # never auth-failed
        # Recovered tunnel: the last logged openvpn success supersedes the
        # last AUTH_FAILED. rfind on the chunk is cheap (str scan).
        if text.rfind("Initialization Sequence Completed") < text.rfind("AUTH_FAILED"):
            # [P0.5] Le scan relit la MÊME queue de logs toutes les ~20 s : sur
            # un tunnel CONNECTED, la même ligne AUTH_FAILED ne doit pas être
            # recomptée (elle gonflait le blacklist et les logs sans tentative
            # réelle). Une nouvelle ligne (ou un tunnel down) passe normalement.
            _last_line = ""
            for _ln in reversed(text.splitlines()):
                if "AUTH_FAILED" in _ln or "auth failed" in _ln.lower():
                    _last_line = _ln.strip()
                    break
            _fp = hash(_last_line or text[-500:])
            _now = self._now_fn()
            # `_status` peut être CONNECTING/DEGRADED alors que l'egress est
            # déjà sain (s3/s6 observés) : l'egress full suffit à qualifier la
            # ligne de stale.
            _egress_ok = str(getattr(self, "_egress_state", "") or "") == "tunnel_up_full"
            if (
                (self._status == VPNState.CONNECTED or _egress_ok)
                and _fp == self._last_auth_line_fp
                and (_now - self._last_auth_line_at) < 600.0
            ):
                return False
            self._last_auth_line_fp = _fp
            self._last_auth_line_at = _now
            # [P0.5] Hôte déjà blacklisté : le scan suivant relit la même
            # queue de logs. Ne pas ré-incrémenter le TTL ni réécrire le
            # warning à chaque tick (41 lignes/2 min observées).
            _host_now = _extract_current_hostname(text) or ""
            if _host_now and self._host_blacklisted(_host_now):
                # Hôte déjà blacklisté : la ligne est stale, ne PAS signaler
                # « auth live » (sinon le watchdog relance → boucle).
                return False
            # [plan 18/08] LIVE rejection (after the last success) — blacklist
            # the current hostname for fast-pin (Phase 1c). Recorded only
            # here, where live-ness is already established: an AUTH_FAILED
            # superseded by a success must never poison the blacklist.
            self._record_auth_failure(text)
            self._note_pool_health(False, cause="auth")
            # [P2] Garde auth globale : 2+ stations dans la fenêtre → une
            # seule probe autorisée, pause 5 min puis 15 min.
            try:
                if _STATION_AUTH_GUARD.note_failure(
                    self._station, self._now_fn(), transport=self._auth_transport()
                ):
                    _pause = _STATION_AUTH_GUARD.remaining(
                        self._now_fn(), transport=self._auth_transport()
                    )
                    self._auth_global_pause_until = self._now_fn() + _pause
                    logger.warning(
                        "[vpn] auth storm détectée — pause %.0fs sur %s, une seule probe autorisée (s%s)",
                        _pause,
                        self._auth_transport(),
                        self._station,
                    )
            except Exception:
                pass
            # [plan 18/08 §3c] auto-mode counter: sliding 30-min window of
            # LIVE rejections (threshold in config: auto_ov_fail_threshold).
            # Monotonic timestamps; pruned lazily by _auto_flip_decision.
            self._auth_failed_window.append(self._now_fn())
            # [graceful-aurora LOT C] compteur glissant local + cooldown +
            # changement de serveur (best-effort, jamais de raise ici : un
            # scan de logs ne doit jamais casser son appelant).
            try:
                self._note_live_auth(text)
            except Exception:
                pass
            return True
        return False

    # ── [graceful-aurora LOT C] Cooldown AUTH local ───────────────

    def _prune_auth_times(self) -> list:
        """Fenêtre glissante des AUTH live (mémoire seule, jamais disque)."""
        try:
            win = float(getattr(self, "_ov_auth_window_s", 1800.0))
        except Exception:
            win = 1800.0
        try:
            now = self._now_fn()
            store = getattr(self, "_auth_fail_times", None)
            if store is None:
                return []
            kept = [t for t in store if now - t <= win]
            try:
                store.clear()
                store.extend(kept)
            except Exception:
                pass
            return kept
        except Exception:
            return []

    def _auth_cooling(self) -> bool:
        """True pendant le cooldown AUTH local (LOT C)."""
        try:
            return self._now_fn() < float(getattr(self, "_auth_cool_until", 0.0))
        except Exception:
            return False

    def _auth_cool_remaining_s(self) -> int:
        try:
            rem = float(getattr(self, "_auth_cool_until", 0.0)) - self._now_fn()
            return max(0, int(rem))
        except Exception:
            return 0

    def _note_live_auth(self, text: str) -> None:
        """Alimente le cooldown local + le changement de serveur immédiat.

        - ≥ ``ov_auth_station_threshold`` AUTH / ``ov_auth_window_s`` →
          ``_auth_cool_until = now + ov_auth_cool_s`` (le pilotage proxy se
          tait, la renégo openvpn spontanée continue).
        - 3ᵉ AUTH consécutive sur le MÊME hostname → blacklist TTL
          ``ov_auth_host_blacklist_min`` + flag ``_auth_repin_needed`` (le
          watchdog re-pinne un autre host du même pays via le chemin
          control-server existant — jamais de flip UDP↔TCP/WG ici).
        - Rafale (≥ 3 AUTH / 5 min) → backoff piloté ``ov_auth_backoff_s``
          (×2 plafonné ``ov_auth_backoff_max_s``), TOUJOURS cumulé avec le
          throttle global (jamais de contournement de ``_auth_gate``)."""
        now = self._now_fn()
        store = getattr(self, "_auth_fail_times", None)
        if store is not None:
            try:
                store.append(now)
            except Exception:
                pass
        recent = self._prune_auth_times()
        try:
            thr = int(getattr(self, "_ov_auth_station_threshold", 5))
        except Exception:
            thr = 5
        if len(recent) >= thr and not self._auth_cooling():
            try:
                cool = float(getattr(self, "_ov_auth_cool_s", 300.0))
            except Exception:
                cool = 300.0
            self._auth_cool_until = now + cool
            logger.warning(
                "[vpn] AUTH burst local (%d/%ds, seuil %d) — auth_cooling %.0fs "
                "(pilotage gelé, renégo spontanée libre)",
                len(recent),
                int(getattr(self, "_ov_auth_window_s", 1800.0)),
                thr,
                cool,
            )
        # Backoff piloté sur rafale (≥ 3 / 5 min).
        try:
            burst = sum(1 for t in recent if now - t <= 300.0)
        except Exception:
            burst = 0
        if burst >= 3:
            try:
                base = float(getattr(self, "_ov_auth_backoff_s", 90.0))
                cap = float(getattr(self, "_ov_auth_backoff_max_s", 600.0))
                prev = float(getattr(self, "_auth_backoff_delay", 0.0) or 0.0)
                self._auth_backoff_delay = min(cap, max(base, prev * 2.0 if prev else base))
            except Exception:
                pass
        # 3ᵉ AUTH consécutive sur le même host → changement de serveur.
        try:
            host = _extract_current_hostname(text)
        except Exception:
            host = None
        if host:
            try:
                if host == getattr(self, "_auth_last_host", None):
                    self._auth_consec_count = int(getattr(self, "_auth_consec_count", 1)) + 1
                else:
                    self._auth_last_host = host
                    self._auth_consec_count = 1
                if int(getattr(self, "_auth_consec_count", 0)) >= 3:
                    ttl_min = float(getattr(self, "_ov_auth_host_blacklist_min", 60.0))
                    entry = getattr(self, "_failed_hosts", {}).get(host)
                    if entry is None:
                        entry = {"failures": 0, "first_failed_at": time.time(), "bad_until": 0.0}
                        self._failed_hosts[host] = entry
                    entry["bad_until"] = time.time() + max(60.0, ttl_min * 60.0)
                    self._auth_repin_needed = True
                    logger.warning(
                        "[vpn] 3× AUTH consécutives sur %s — host blacklisté (%.0f min), re-pin autre host demandé",
                        host,
                        ttl_min,
                    )
            except Exception:
                pass

    def _check_auth_cooldown_gate(self) -> None:
        """Lève AuthCoolingDownError si la station est en auth_cooling."""
        if self._auth_cooling():
            raise AuthCoolingDownError(
                f"auth-cooling station (encore {self._auth_cool_remaining_s()}s) — "
                "renégo spontanée libre, pilotage gelé"
            )

    # ── [graceful-aurora LOT D] Watchdog : grâce + budget ─────────

    def _egress_dead_threshold(self) -> int:
        """Seuil egress_dead : la fenêtre de grâce du watchdog uniquement.

        [audit 2026-10-30] Ne PAS réutiliser ``auto_wg_egress_ticks`` ici :
        ce dernier pilote le flip automatique WireGuard (20 ticks avec la
        config actuelle), pas la santé du tunnel. Le mélanger au seuil
        d'egress repoussait la recovery à 40 ticks (~10 min à 15 s/tick).
        Le compteur est remis à zéro dès qu'un seul probe réussit.
        """
        try:
            grace = int(getattr(self, "_watchdog_egress_grace_ticks", 6))
        except Exception:
            grace = 6
        return max(1, min(20, grace))

    def _egress_repair_threshold(self) -> int:
        """Seuil de déclenchement de la réparation egress (2 si activée)."""
        if getattr(self, "_station_repair_enabled", False):
            return 2
        return self._egress_dead_threshold()

    def _watchdog_restarts_recent(self) -> list:
        """Restarts watchdog des 60 dernières minutes (fenêtre glissante)."""
        try:
            now = self._now_fn()
            store = getattr(self, "_watchdog_restarts_1h", None)
            if store is None:
                return []
            kept = [t for t in store if now - t < 3600.0]
            try:
                store.clear()
                store.extend(kept)
            except Exception:
                pass
            return kept
        except Exception:
            return []

    def _watchdog_budget_exhausted(self) -> bool:
        try:
            mx = int(getattr(self, "_watchdog_max_restarts_per_hour", 3))
        except Exception:
            mx = 3
        return len(self._watchdog_restarts_recent()) >= max(1, mx)

    def _note_watchdog_restart(self) -> None:
        # [audit 2026-10-30] Un seul crédit par tick watchdog : le light
        # restart, l'escalade compose et la recovery d'IP d'une même passe
        # décrivent le même incident, pas trois incidents.
        if getattr(self, "_watchdog_tick_active", False) and getattr(
            self, "_watchdog_tick_restart_counted", False
        ):
            return
        try:
            store = getattr(self, "_watchdog_restarts_1h", None)
            if store is not None:
                store.append(self._now_fn())
                self._watchdog_restarts_recent()
                if getattr(self, "_watchdog_tick_active", False):
                    self._watchdog_tick_restart_counted = True
        except Exception:
            pass

    def _decide_watchdog_action(self, kind: str) -> tuple[str, str]:
        """[PC-3/F2 — audit routabilité 2026-09-08] Décision watchdog UNIQUE.

        synchrone et sans effet de bord : retourne ``(action, reason)`` où
        action ∈ {"restart", "auth-cooling", "grace", "grace-first",
        "recheck", "budget-exhausted"}. Le tick applique l'action et ne log
        qu'UNE seule ligne — plus jamais « restarting X » PUIS « pas de
        restart » à la même seconde (F2 : les deux voies ne partageaient
        pas l'état ``auth_cooling``).

        "recheck" = grâce AUTH expirée : le tick doit encore vérifier en
        async (AUTH frais dans les logs ? cooldown AUTH global ?) avant de
        restarter. Toutes les autres actions sont terminales.
        """
        # [P2b] Voie egress : elle ne doit PAS attendre le budget auth 3/h ni
        # un cooling de 15 min. Objectif : secondes si fast-pin/restart passe,
        # 4 min maximum, puis park + alerte.
        try:
            _egress_path = (kind == "egress dead") or (
                str(getattr(self, "_egress_state", "") or "") == "tunnel_down"
                and not bool(getattr(self, "_auth_failed", False))
            )
            if _egress_path and getattr(self, "_station_repair_enabled", False):
                now = self._now_fn()
                if getattr(self, "_egress_dead_since", None) is None:
                    self._egress_dead_since = now
                elapsed = max(0.0, now - float(self._egress_dead_since))
                deadline = float(getattr(self._repair_policy, "egress_recovery_deadline_s", 240.0))
                if elapsed >= deadline:
                    return ("egress-park", f"deadline {int(deadline)}s")
                try:
                    _cool_rem = self._auth_cool_remaining_s()
                except Exception:
                    _cool_rem = 0
                _cool_max = float(getattr(self._repair_policy, "egress_auth_cool_max_wait_s", 30.0))
                if _cool_rem > _cool_max:
                    return ("auth-cooling", f"{_cool_rem}s")
                if (
                    elapsed >= float(getattr(self._repair_policy, "egress_flip_after_s", 60.0))
                    and not getattr(self, "_egress_flip_done", False)
                ):
                    return ("egress-flip", f"{int(elapsed)}s")
                if (
                    elapsed >= float(getattr(self._repair_policy, "egress_recreate_after_s", 120.0))
                    and not getattr(self, "_egress_recreate_done", False)
                ):
                    return ("egress-recreate", f"{int(elapsed)}s")
                if self._egress_restart_budget_ok():
                    return ("egress-restart", f"{int(elapsed)}s")
                return ("egress-park", "egress restart budget")
        except Exception:
            pass
        # [audit 2026-10-30] Un cooldown AUTH local protège TOUTES les voies :
        # un tick classé `egress dead` ne doit pas redémarrer la station
        # pendant la fenêtre de refroidissement AUTH.
        try:
            if self._auth_cooling():
                try:
                    _rem_all = int(self._auth_cool_remaining_s())
                except Exception:
                    _rem_all = 0
                return ("auth-cooling", f"{_rem_all}s")
        except Exception:
            pass
        auth_path = (kind == "AUTH_FAILED") or bool(getattr(self, "_auth_failed", False))
        if auth_path:
            # [P2] Nouvelle politique : restart immédiat, puis arrêts réels
            # 5/15 min, pin, recreate, stack, park. Le flag OFF conserve
            # exactement l'ancienne grâce/cooldown (rollback).
            if getattr(self, "_station_repair_enabled", False):
                now = self._now_fn()
                if getattr(self, "_credentials_suspect", False) or self._all_peers_auth_failed():
                    self._credentials_suspect = True
                    return ("credentials-parked", "all-stations-auth-failed")
                if float(getattr(self, "_auth_park_until", 0.0) or 0.0) > now:
                    return ("auth-parked", f"{int(self._auth_park_until - now)}s")
                task = getattr(self, "_auth_repair_task", None)
                if task is not None and not task.done():
                    return ("repairing", "auth-repair-in-flight")
                try:
                    _transport = self._auth_transport()
                    if _STATION_AUTH_GUARD.remaining(
                        now, transport=_transport
                    ) > 0 and not _STATION_AUTH_GUARD.allow_probe(
                        self._station, now, transport=_transport
                    ):
                        return (
                            "global-pause",
                            f"{int(_STATION_AUTH_GUARD.remaining(now, transport=_transport))}s",
                        )
                except Exception:
                    pass
                return ("auth-repair", "auth-throttle")
            try:
                _cooling = self._auth_cooling()
            except Exception:
                _cooling = False
            if _cooling:
                try:
                    _rem = int(self._auth_cool_remaining_s())
                except Exception:
                    _rem = 0
                return ("auth-cooling", f"{_rem}s")
            try:
                _grace_until = float(getattr(self, "_auth_grace_until", 0.0))
            except Exception:
                _grace_until = 0.0
            _now = self._now_fn()
            if _now < _grace_until:
                return ("grace", f"{_grace_until - _now:.0f}s")
            if not _grace_until:
                try:
                    _g = float(getattr(self, "_watchdog_auth_grace_s", 240.0))
                except Exception:
                    _g = 240.0
                if _g > 0:
                    return ("grace-first", f"{_g:.0f}s")
                # _g == 0 → rollback : restart immédiat historique.
                return ("restart", kind)
            return ("recheck", "grace-expired-verify")
        if self._watchdog_budget_exhausted():
            try:
                _n = len(self._watchdog_restarts_recent())
            except Exception:
                _n = 0
            return ("budget-exhausted", f"{_n}/h")
        return ("restart", kind)

    def _record_auth_failure(self, text: str, *, kind: str = "auth") -> None:
        """Blacklist le serveur fautif après un rejet LIVE (AUTH_FAILED ou
        server_issue).

        ``kind="server"`` vient de ``_check_server_issue`` : il ne doit PAS
        écrire « AUTH_FAILED » (les logs conteneurs n'en contenaient pas ;
        c'était une fausse alerte AUTH comptée à chaque tick).

        L'appelant a déjà établi que le rejet est vivant (pas de
        "Initialization Sequence Completed" postérieur). La blacklist est
        consommée UNIQUEMENT par le fast-pin (Phase 1c) — free_ip_pool ne la
        voit jamais.
        [plan 30/08 Lot A2] TTL progressif et configuré (`bad_ttl` minutes ×
        `bad_ttl_factor` par re-échec, plafond `bad_ttl_max`) — plus de 24 h
        codé en dur ; à défaut de clés, le défaut 1440 min = 24 h reproduit
        exactement le comportement historique.
        [incident st1 12/10] blackliste AUSSI l'IP distante [AF_INET] : le
        chunk d'un serveur qui refuse peut ne contenir AUCUN hostname (boucle
        SIGUSR1 précoce) — avant ce fix la blacklist restait silencieuse et
        le fast-pin pouvait retomber sur le même serveur mort."""
        now = time.time()
        host = _extract_current_hostname(text)
        if host:
            entry = self._failed_hosts.get(host)
            if entry is None:
                entry = {"failures": 0, "first_failed_at": now, "bad_until": 0.0}
                self._failed_hosts[host] = entry
            entry["failures"] += 1
            ttl_s = _host_ttl_seconds(entry["failures"], self._config)
            entry["bad_until"] = now + ttl_s
            # [P0.5] Blacklist PARTAGÉE entre stations : sans elle, chaque
            # manager re-tentait le même serveur (failure #1 en boucle) et la
            # rafale AUTH_FAILED pouvait faire rate-limiter le compte.
            _GLOBAL_FAILED_HOSTS[host] = dict(entry)
            logger.warning(
                "[vpn] s%s %s on %s (failure #%d, TTL %.0fmin) — fast-pin will skip it",
                getattr(self, "_station", "?"),
                "AUTH_FAILED" if kind == "auth" else "server-refused",
                host,
                entry["failures"],
                ttl_s / 60.0,
            )
        ip = _extract_current_ip(text)
        if ip:
            entry = self._failed_hosts.get(ip)
            if entry is None:
                entry = {"failures": 0, "first_failed_at": now, "bad_until": 0.0}
                self._failed_hosts[ip] = entry
            entry["failures"] += 1
            ttl_s = _host_ttl_seconds(entry["failures"], self._config)
            entry["bad_until"] = now + ttl_s
            _GLOBAL_FAILED_HOSTS[ip] = dict(entry)
            logger.warning(
                "[vpn] s%s server-refused on %s (failure #%d, TTL %.0fmin) — fast-pin will avoid it",
                getattr(self, "_station", "?"),
                ip,
                entry["failures"],
                ttl_s / 60.0,
            )
        # [P0.5] Ne PAS alimenter le throttle AUTH global ici : ces lignes
        # proviennent du scan de logs (parfois stale alors que le tunnel est
        # sain, cf. s4 connected / auth_fail_30min=0). Le throttle reste
        # alimenté par les chemins de connexion réels (L2035/L2263/L7921).

    def _host_blacklisted(self, host: str) -> bool:
        """True while a host is inside its blacklist window (TTL progressif
        A2 : `bad_ttl`/`bad_ttl_factor`/`bad_ttl_max`, défaut 24 h). Prunes
        the entry when it expires, so the dict never grows unbounded."""
        _g = _GLOBAL_FAILED_HOSTS.get(host)
        if _g is not None:
            if time.time() >= _g.get("bad_until", 0):
                _GLOBAL_FAILED_HOSTS.pop(host, None)
            else:
                return True
        entry = self._failed_hosts.get(host)
        if entry is None:
            return False
        if time.time() >= entry.get("bad_until", 0):
            del self._failed_hosts[host]
            return False
        return True

    def _breaker_charge_failure(self, reason: str) -> bool:
        """[plan 30/08 Lot A1] Compte un échec dans le circuit breaker — SAUF
        pendant la fenêtre de grâce warm-up post-rotation.

        Incident 30/08 station 3 : après un restart/rotation, le conteneur
        gluetun met ~15 s à monter (SOCKS5 OK quelques secondes avant le
        tunnel). Trois « public IP probe failed » pendant ce warm-up mettaient
        3 points au breaker (seuil 3) → station gelée 300 s (recovery_time)
        alors que le tunnel était sain. Le backoff exponentiel continue de
        s'armer (pas cher), seule l'alimentation du breaker est filtrée.

        Retourne True si le breaker a été informé."""
        if self._warmup_until and time.monotonic() < self._warmup_until:
            # [audit 2026-10-30] A half-open probe MUST always deliver its
            # verdict. Ignoring its failure left _half_open_probe armed
            # forever, so the breaker refused every later rotation.
            try:
                _state = (self._circuit_breaker.get_status().get(self._docker_container) or {}).get("state")
            except Exception:
                _state = None
            if _state != "half-open":
                remaining = self._warmup_until - time.monotonic()
                logger.info(
                    "[breaker] warm-up grace — échec ignoré (%s), fenêtre restante %.0fs",
                    reason,
                    remaining,
                )
                return False
            logger.warning("[breaker] half-open probe failed during warm-up — recording failure")
        # Any failure ends the boot grace: a second failure must not be
        # silently absorbed by an ever-extending warm-up window.
        self._warmup_until = 0.0
        self._circuit_breaker.record_failure(self._docker_container)
        return True

    def _breaker_charge_success(self) -> None:
        """[plan 30/08 Lot A1] Symétrie du warm-up : le premier probe réussi
        (garant de santé tunnel) apprend l'événement immédiatement au breaker
        (reset direct) et ferme la fenêtre de grâce."""
        self._warmup_until = 0.0
        self._circuit_breaker.record_success(self._docker_container)

    async def _check_server_issue(self, started_at: str = "", text: str | None = None) -> bool:
        """Scan container logs for a TLS negotiation failure (stale server
        IP or crashed server — gluetun's 🔌 'server no longer valid'
        guidance), a hard "Connection reset" from a dead/rejecting server,
        OR an openvpn "Connection refused" loop (saturated/offline server,
        [incident st1 12/10]).
        [stabilité 25/08] "Connection reset, restarting" = serveur qui coupe
        la connexion (down/maintenance/firewall) — même traitement que
        TLS-negotiation : re-pin + refresh liste, et blacklist du host pour
        que le re-pin ne le reprenne pas. Same recovery-aware bounding as
        _check_auth_failed: a failure superseded by a later successful
        connection is stale, not live. [v10 §14.1.10] ``text`` partagé.
        [graceful-aurora LOT A] le parsing fin vit dans
        ``_parse_server_issue_detail`` ; cette méthode garde le contrat
        historique ``-> bool`` (stubs de test inclus) et renseigne
        ``_last_reset_age_s`` / ``_last_init_ok_at``."""
        if text is None:
            since = started_at if started_at else "10m"
            result = await asyncio.to_thread(
                self._docker_run, ["logs", "--since", since, "--tail", "2000", self._docker_container], 30
            )
            if result.returncode != 0:
                return False
            raw = result.stdout
        else:
            raw = text
            result = None  # type: ignore[assignment]
        live, age_s, healed, init_ok_at = _parse_server_issue_detail(raw)
        try:
            self._last_reset_age_s = age_s
            if init_ok_at:
                self._last_init_ok_at = init_ok_at
        except Exception:
            pass
        if live:
            # blacklist the offending host so fast-pin / re-pin skips it
            try:
                _h = _extract_current_hostname(raw) or ""
                _ip = _extract_current_ip(raw) or ""
                _known = bool((_h and self._host_blacklisted(_h)) or (_ip and self._host_blacklisted(_ip)))
                if _known:
                    # Même hôte déjà blacklisté : ne pas re-signaler « live »
                    # (sinon re-pin → server-refused → re-scan en boucle).
                    return False
                self._record_auth_failure(raw, kind="server")
            except Exception:
                pass
        return live

    def _server_issue_grace_info(self, text: str | None) -> tuple:
        """[graceful-aurora LOT A] (age_s, healed) pour la voie degraded.

        Pur-lecture sur le chunk partagé ; sans texte (stubs, fetch
        séparé) → (0.0, False) = reset frais, jamais collé en error."""
        if not text:
            return (0.0, False)
        try:
            _live, _age, _healed, _init_at = _parse_server_issue_detail(text)
            if _init_at:
                try:
                    self._last_init_ok_at = _init_at
                except Exception:
                    pass
            if _age is not None:
                try:
                    self._last_reset_age_s = _age
                except Exception:
                    pass
            return (_age if _age is not None else 0.0, bool(_healed))
        except Exception:
            return (0.0, False)

    def _schedule_server_issue_recheck(self) -> None:
        """[graceful-aurora LOT A] Une seule ré-évaluation différée par station.

        Dort ``server_issue_grace_s`` puis rappelle ``refresh_status`` une
        fois (single-flight : la précédente est annulée si un nouveau reset
        arrive). Rollback : ``server_issue_recheck: false``."""
        try:
            if not getattr(self, "_server_issue_recheck", True):
                return
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            prev = getattr(self, "_server_issue_recheck_task", None)
            try:
                if prev is not None and not prev.done():
                    prev.cancel()
            except Exception:
                pass

            async def _recheck() -> None:
                try:
                    await asyncio.sleep(float(getattr(self, "_server_issue_grace_s", 25.0)))
                except asyncio.CancelledError:
                    return
                try:
                    await self.refresh_status(force=True)
                except Exception:
                    pass

            self._server_issue_recheck_task = loop.create_task(_recheck())
        except Exception:
            pass

    async def _check_restart_churn(self, window_min: int = 10) -> bool:
        """Scan container logs for a gluetun healthcheck-restart LOOP.

        [plan 20/08] A marginal WG tunnel makes gluetun's internal healthcheck
        (HEALTH_RESTART_VPN=on) restart the VPN every ~12 s — the
        'restarting VPN because it failed to pass the healthcheck' marker —
        while the SOCKS5 egress probe samples the live windows and sees
        nothing. Unlike _check_auth_failed there is no per-attempt success
        marker to bound to (gluetun logs 'wireguard setup is complete' on
        EVERY attempt, even the ones killed 11 s later), so the bounding
        event is OUR last successful recovery (_restart_churn_recovered_at):
        the scan window snaps to after it, exactly like docker's own
        filtering — markers written BEFORE it are stale, new ones re-arm.

        Self-resolving: when the restarts stop, a scan sees no fresh markers
        and the flag clears — no separate 'resolved' event needed.
        """
        # [roadmap] Fenêtre bornée. L'ancienne version utilisait tout le temps
        # écoulé depuis la dernière recovery : 4 restarts sur 14 h étaient
        # comptés comme un churn toutes les 60 s. On garde le bénéfice de la
        # frontière de recovery, mais jamais au-delà de churn_scan_max_min.
        _hp = getattr(self, "_health_policy", None)
        _max_min = max(2, int(getattr(_hp, "churn_scan_max_min", 10)))
        if self._restart_churn_recovered_at is not None:
            elapsed = max(1.0, time.time() - self._restart_churn_recovered_at)
            window_s = min(float(window_min * 60), float(_max_min * 60), elapsed)
            since = f"{max(1, int(window_s))}s"
        else:
            since = f"{max(2, int(window_min))}m"
        result = await asyncio.to_thread(
            self._docker_run,
            [
                "logs",
                "--since",
                since,
                "--tail",
                str(max(100, int(getattr(self._health_policy, "log_scan_tail", 2000)))),
                self._docker_container,
            ],
            30,
        )
        if result.returncode != 0:
            return False
        count = result.stdout.count("restarting VPN because it failed to pass the healthcheck")
        if count >= self._restart_churn_threshold:
            _now = time.monotonic()
            if _now - float(getattr(self, "_last_churn_log_at", 0.0)) >= 300.0:
                self._last_churn_log_at = _now
                logger.warning(
                    "[vpn] healthcheck-restart churn: %d restarts in the last "
                    "%s (threshold %d) — arming egress watchdog",
                    count,
                    since,
                    self._restart_churn_threshold,
                )
            return True
        return False

    async def _tunnel_up_via_control(self) -> bool:
        """[graceful-aurora LOT B] Signal santé tunnel SANS egress SOCKS5.

        running (inspect) ET control-server ``/v1/vpn/status == running`` ET
        publicip control-server non vide — le même signal que le healthcheck
        docker (control-server :8000, pas l'egress). False si le control est
        désactivé/indisponible (repli historique par l'appelant)."""
        try:
            if not bool(getattr(self, "_control_enabled", False)):
                return False
            ctl = await self._control_status(retries=1)
            if ctl is not True:
                return False
            ip = await self._control_public_ip()
            return bool(ip)
        except Exception:
            return False

    def _launch_socks_catchup(self) -> None:
        """[graceful-aurora LOT B] Vérification egress différée, sans bloquer.

        Single-flight, budget ``socks_catchup_s`` : sonde le chemin egress
        réel (SOCKS5 d'abord, proxy HTTP du même tunnel en repli via
        ``_egress_route_ok``) toutes les 5 s ; au premier succès efface
        ``egress_socks_pending``, sinon log d'avertissement à l'expiration
        (LOT F prend le relais). Sur Docker Desktop Windows le listener
        SOCKS5 loopback peut refuser alors que le proxy HTTP du même tunnel
        route : les deux chemins comptent comme egress vivant."""
        try:
            prev = getattr(self, "_socks_catchup_task", None)
            if prev is not None and not prev.done():
                return
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            budget = float(getattr(self, "_socks_catchup_s", 90.0))

            async def _catch() -> None:
                deadline = time.monotonic() + max(10.0, budget)
                while time.monotonic() < deadline:
                    try:
                        socks_ok = await asyncio.wait_for(
                            self._egress_route_ok(), timeout=max(0.01, deadline - time.monotonic())
                        )
                    except Exception:
                        socks_ok = False
                    if socks_ok:
                        self._egress_socks_pending = False
                        logger.info("[vpn] socks catch-up OK — egress revenu (SOCKS5 ou proxy HTTP)")
                        return
                    await asyncio.sleep(max(0.0, min(5.0, deadline - time.monotonic())))
                logger.warning("[vpn] socks catch-up expiré — egress toujours KO sur SOCKS5 et HTTP (tunnel UP, voir egress_state)")

            self._socks_catchup_task = loop.create_task(_catch())
        except Exception:
            pass

    async def _wait_healthy(self, timeout: float = 120.0) -> str | None:
        """Wait until the container runs AND the tunnel answers.

        [graceful-aurora LOT B] tolérant : le signal primaire est le TUNNEL
        (running + control-server running + publicip control) — le SOCKS5
        n'est plus bloquant (flag ``egress_socks_pending`` + catch-up de
        fond). ``wait_healthy_require_socks: true`` exige un succès
        sur SOCKS5, sans repli vers le plan de contrôle.

        Returns the container's StartedAt on success — callers bind their
        AUTH_FAILED scan to it, so a pre-restart AUTH_FAILED still in the
        logs cannot flip state (docker logs span container restarts, [15]).
        Returns None on failure/timeout.
        [P3 perf] backoff exponentiel poll×1.5 plafonné à 2 s : un gluetun
        met typiquement 5-30 s à devenir sain ; sonder docker+IP toutes les
        500 ms pendant toute la fenêtre n'accélère rien et multiplie les
        subprocess ×4 stations. L'IP-sweep ne tourne déjà qu'une fois le
        conteneur ``running`` (court-circuit du and).
        """
        require_socks = bool(getattr(self, "_wait_healthy_require_socks", False))
        deadline = time.monotonic() + timeout
        empty_inspects = 0
        delay = max(0.1, float(self._wait_healthy_poll))
        while time.monotonic() < deadline:
            info = await self._docker_inspect()
            if info.get("running"):
                if require_socks:
                    if await self._egress_route_ok():
                        try:
                            self._egress_socks_pending = False
                        except Exception:
                            pass
                        return info.get("started_at", "")
                elif await self._tunnel_up_via_control():
                    try:
                        socks_ok = await self._egress_route_ok()
                    except Exception:
                        socks_ok = None
                    if socks_ok:
                        try:
                            self._egress_socks_pending = False
                        except Exception:
                            pass
                    else:
                        try:
                            self._egress_socks_pending = True
                            if not getattr(self, "_degraded_reason", None):
                                self._degraded_reason = "socks-down"
                        except Exception:
                            pass
                        self._launch_socks_catchup()
                    return info.get("started_at", "")
                elif await self._egress_route_ok():
                    # Sans plan de contrôle utilisable, exiger un chemin egress
                    # réel (SOCKS5 d'abord, proxy HTTP du même tunnel en repli).
                    try:
                        self._egress_socks_pending = False
                    except Exception:
                        pass
                    return info.get("started_at", "")
            # Fail fast: AUTH_FAILED (rejected credentials) and TLS negotiation
            # failures (dead server) never recover on their own — do not sit
            # out the timeout, report immediately (TLS fails in ~20 s).
            # [plan v10 §14.3.14] inspect VIDE (glitch CLI docker, daemon busy)
            # = transitoire : 3 tolérés avant de déclarer mort — l'ancien code
            # tuait la rotation sur un simple inspect raté.
            if not info:
                empty_inspects += 1
                if empty_inspects >= 3:
                    break
                await asyncio.sleep(self._wait_healthy_poll)
                continue
            empty_inspects = 0
            if (
                not info.get("running")
                or await self._check_auth_failed(info.get("started_at", ""))
                or await self._check_server_issue(info.get("started_at", ""))
            ):
                return None
            await asyncio.sleep(delay)
            delay = min(2.0, delay * 1.5)  # [P3 perf] backoff exponentiel
        # [graceful-aurora LOT B] retry tardif : le tunnel qui répond JUSTE
        # après le timeout (cas S1 : running + IP valide ~130 s) ne doit plus
        # coller ``RuntimeError("gluetun non sain après redémarrage")``.
        # Une seule rallonge, sondage control-server seul toutes les 2 s.
        try:
            late_retry = float(getattr(self, "_wait_healthy_late_retry_s", 30.0))
        except Exception:
            late_retry = 30.0
        if not require_socks and late_retry > 0:
            late_deadline = time.monotonic() + late_retry
            while time.monotonic() < late_deadline:
                try:
                    info = await self._docker_inspect()
                except Exception:
                    info = {}
                try:
                    if info.get("running") and await self._tunnel_up_via_control():
                        logger.warning("[vpn] late_healthy_recovered — tunnel UP après timeout, RuntimeError effacé")
                        try:
                            self._last_rotation_error = None
                        except Exception:
                            pass
                        try:
                            socks_ok = await self._egress_route_ok()
                        except Exception:
                            socks_ok = None
                        try:
                            self._egress_socks_pending = not bool(socks_ok)
                            if socks_ok:
                                if getattr(self, "_degraded_reason", None) == "socks-down":
                                    self._degraded_reason = None
                            elif not getattr(self, "_degraded_reason", None):
                                self._degraded_reason = "socks-down"
                        except Exception:
                            pass
                        if not socks_ok:
                            self._launch_socks_catchup()
                        return info.get("started_at", "")
                except Exception:
                    pass
                await asyncio.sleep(2.0)
        return None

    # ── Auto-update (gluetun image) ────────────────────────────

    _UPDATE_LOCK_PATH = os.path.join(ROOT, "logs", "vpn_update.lock")

    def note_free_request(self) -> None:
        """Record free-request activity (used to pick an opportune
        moment for applying a pending update)."""
        self._last_free_request_at = time.monotonic()

    def note_free_stream_start(self) -> None:
        """Count an open free stream (called by opencode.py when a free
        stream starts). Auto-update must not interrupt live streams ([21])."""
        self._active_free_streams += 1

    def note_free_stream_end(self) -> None:
        """Counterpart of note_free_stream_start — called when a free
        stream closes, in a finally block."""
        if self._active_free_streams > 0:
            self._active_free_streams -= 1

    async def _docker_image_id(self, image: str) -> str | None:
        result = await asyncio.to_thread(self._docker_run, ["image", "inspect", image, "--format", "{{.Id}}"], 30)
        if result.returncode != 0:
            return None
        return result.stdout.strip() or None

    async def _docker_repo_digest(self, image: str) -> str | None:
        result = await asyncio.to_thread(
            self._docker_run,
            ["image", "inspect", image, "--format", "{{index .RepoDigests 0}}"],
            30,
        )
        if result.returncode != 0:
            return None
        return result.stdout.strip() or None

    async def check_update(self) -> bool:
        """Check whether a newer gluetun image is available (non-disruptive).

        `docker compose pull` downloads the new image but never touches the
        running container. A digest change before/after means an update is
        available; the previous image ID is kept for rollback.
        """
        if not self._update_enabled:
            return False
        try:
            image = "qmcgaw/gluetun"
            old_digest = await self._docker_repo_digest(image)
            if not old_digest:
                return False  # image not installed yet — nothing to update
            old_id = await self._docker_image_id(image)
            compose_file = self._compose_file_path()
            result = await asyncio.to_thread(
                self._docker_run,
                ["compose", "-f", compose_file, "pull", self._compose_service],
                300,
                env=self._compose_env(),
            )
            if result.returncode != 0:
                raise RuntimeError(result.stderr.strip() or result.stdout.strip())
            new_digest = await self._docker_repo_digest(image)
            self._update_checked_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            self._update_last_error = None
            if new_digest and new_digest != old_digest:
                self._update_available = True
                self._update_current_digest = old_digest
                self._update_new_digest = new_digest
                self._update_old_image_id = old_id
                self._update_known_since = self._update_known_since or time.monotonic()
                logger.info("[vpn-update] new gluetun image available: %s", new_digest[:19])
                return True
            self._update_available = False
            self._update_new_digest = None
            return False
        except Exception as e:
            self._update_last_error = str(e)
            logger.warning("[vpn-update] check failed: %s", e)
            return False

    def _acquire_update_lock(self) -> bool:
        """Cross-instance lock: refuse if another process is applying an
        update right now. Stale locks (older than 15 min) are broken."""
        try:
            os.makedirs(os.path.dirname(self._UPDATE_LOCK_PATH), exist_ok=True)
            fd = os.open(self._UPDATE_LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(self._UPDATE_LOCK_PATH) > 900:
                    os.remove(self._UPDATE_LOCK_PATH)
                    return self._acquire_update_lock()
            except OSError:
                pass
            return False
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return True

    def _release_update_lock(self) -> None:
        try:
            os.remove(self._UPDATE_LOCK_PATH)
        except OSError:
            pass

    async def apply_update(self, check_opportune: bool = False) -> dict:
        """Apply a pending update: recreate the container with the new image,
        verify the tunnel, roll back on failure (best-effort).

        Args:
            check_opportune: re-check opportune-ness INSIDE the lock
                ([21] TOCTOU fix) and skip when live free streams would be
                cut. The background updater and the manual /api/vpn/update
                endpoint pass True; the lock is held across the whole apply
                (which can take minutes), so the check must happen here, not
                before acquiring.
        """
        async with self._lock:
            if not self._update_available:
                return {"ok": False, "error": "aucune mise à jour disponible"}
            if check_opportune and not self._update_opportune():
                return {"ok": False, "error": "pas opportun (trafic actif)"}
            if check_opportune and self._active_free_streams > 0:
                return {"ok": False, "error": "streams gratuits actifs — mise à jour reportée"}
            if not self._acquire_update_lock():
                return {"ok": False, "error": "une autre instance applique déjà une mise à jour"}
            try:
                compose_file = self._compose_file_path()
                # [fiab 09/09] recréation = VRAI AUTH : gate, slot libéré dès
                # le compose lancé (le wait ne fait que poller).
                await _auth_gate()
                try:
                    result = await asyncio.to_thread(
                        self._docker_run,
                        [
                            "compose",
                            "-f",
                            compose_file,
                            "up",
                            "-d",
                            "--pull",
                            "never",
                            self._compose_service,
                        ],
                        120,
                        env=self._compose_env(),
                    )
                finally:
                    _auth_connect_done()
                if result.returncode != 0:
                    raise RuntimeError(result.stderr.strip() or result.stdout.strip())
                started_at = await self._wait_healthy(timeout=120)
                if started_at is None:
                    raise RuntimeError("tunnel non sain après mise à jour")
                if await self._check_auth_failed(started_at):
                    self._auth_failed = True
                    _auth_record_failure()
                    raise RuntimeError("AUTH_FAILED après mise à jour")
                self._auth_failed = False
                # Fresh IP + NEW identity: the recreate re-picked a server, so
                # validate the IP is not recent on either station and advance
                # the identity ([plan] C.4). Failure rolls back below.
                if not await self._finalize_ip(allow_stale=False):
                    raise RuntimeError("impossible de finaliser une nouvelle IP après mise à jour")
                # force: container was just recreated — a cached status
                # would report the pre-update container ([37]).
                # The recreate IS a gluetun recovery: snap the churn scan
                # window AFTER it, or pre-update restart markers would
                # re-arm the egress watchdog for nothing (same anti
                # stale-marker pattern as the watchdog recovery).
                self._restart_churn_recovered_at = time.time()
                self._churn_next_due = 0.0  # [v10 §14.1.10] re-scan frais immédiat
                await self.refresh_status(force=True)
                self._update_available = False
                self._update_applied_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                self._update_known_since = None
                self._update_old_image_id = None
                self.save_state()
                logger.info(
                    "[vpn-update] applied — container recreated with new image (IP %s)",
                    self._current_ip,
                )
                return {"ok": True, "ip": self._current_ip}
            except Exception as e:
                self._update_last_error = str(e)
                logger.error("[vpn-update] apply failed, rolling back: %s", e)
                await self._rollback_update(self._update_old_image_id)
                return {"ok": False, "error": str(e)}
            finally:
                self._release_update_lock()

    async def _rollback_update(self, old_image_id: str | None) -> None:
        """Best-effort rollback: re-tag the previous image and recreate."""
        if not old_image_id:
            logger.error("[vpn-update] no previous image ID — cannot roll back")
            return
        try:
            image = "qmcgaw/gluetun"
            await asyncio.to_thread(self._docker_run, ["tag", old_image_id, image], 30)
            compose_file = self._compose_file_path()
            await asyncio.to_thread(
                self._docker_run,
                [
                    "compose",
                    "-f",
                    compose_file,
                    "up",
                    "-d",
                    "--pull",
                    "never",
                    self._compose_service,
                ],
                120,
                env=self._compose_env(),
            )
            # force: container was just recreated — see _apply_update ([37]).
            # Same churn-scan snap as _apply_update (the recreate is a
            # recovery; pre-rollback markers must not re-arm the watchdog).
            self._restart_churn_recovered_at = time.time()
            self._churn_next_due = 0.0  # [v10 §14.1.10] re-scan frais immédiat
            await self.refresh_status(force=True)
            logger.warning("[vpn-update] rolled back to previous image %s", old_image_id[:19])
        except Exception as e:
            logger.error("[vpn-update] rollback failed: %s", e)

    def _update_opportune(self) -> bool:
        """Decide whether NOW is a good moment to apply a pending update.

        - tunnel down           → apply immediately (no traffic at risk)
        - nightly window (03:00-05:00 local) AND idle ≥ N min → apply
        - known for > max_defer_hours → apply anyway
        - otherwise             → wait for the next tick
        """
        if self._status != VPNState.CONNECTED:
            return True  # tunnel down: nothing to disrupt
        if (
            self._update_known_since
            and time.monotonic() - self._update_known_since > self._update_max_defer_hours * 3600
        ):
            logger.info("[vpn-update] deferring >%dh — applying anyway", self._update_max_defer_hours)
            return True
        try:
            start_str, end_str = self._update_apply_window.split("-")
            start_h = int(start_str.split(":")[0])
            end_h = int(end_str.split(":")[0])
        except (ValueError, AttributeError):
            start_h, end_h = 3, 5
        in_window = start_h <= time.localtime().tm_hour < end_h
        if not in_window:
            return False
        if (
            self._last_free_request_at is None
            or time.monotonic() - self._last_free_request_at >= self._update_idle_minutes * 60
        ):
            return True
        return False

    async def _updater_loop(self) -> None:
        """Background loop: detect available updates and apply them at the
        most opportune moment, pour TOUTE la flotte depuis la station 1.

        [roadmap] L'ancien loop par manager comparait le digest du tag partagé
        avant/après son propre pull : après la première station, les autres ne
        voyaient plus de delta et restaient sur l'ancienne image. Un seul
        updater coordonné élimine cette course.
        """
        if int(getattr(self, "_station", 1)) != 1:
            return
        try:
            _idx = max(0, int(getattr(self, "_station", 1)) - 1)
            await asyncio.sleep(_idx * 90)
        except asyncio.CancelledError:
            raise
        while True:
            try:
                if await self.check_update() and self._update_opportune():
                    managers = list(getattr(shared_state, "vpn_managers", None) or [])
                    from ops.updater import apply_fleet_update

                    res = await apply_fleet_update(managers, self)
                    if not res.get("ok"):
                        logger.warning("[vpn-update] fleet update failed: %s", res.get("errors"))
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error("[vpn-update] background loop error: %s", e)
            await asyncio.sleep(self._update_check_interval)

    # ── Auth watchdog ──────────────────────────────────────────

    def arm_egress_watchdog(self) -> None:
        """[plan 18/08 §1c] Pool signal: a REAL connection failed on this
        tunnel (SOCKS5 dead). Arms the immediate recovery — the next tick
        probes/recovers in ~1 s instead of waiting N idle ticks. The tick's
        light probe decides alone: healthy → reset (a transient blip is
        absorbed, no recovery at all), dead → threshold reached → recovery.
        Both stacks: the shared counter reaches the threshold in every mode.
        """
        # [audit 2026-10-30] Le signal pool arme directement le seuil réel du
        # watchdog (grâce), pas seulement le compteur WG. Un vrai échec de
        # requête est une preuve : la prochaine sonde doit soit confirmer le
        # retour, soit déclencher la recovery.
        self._egress_failures = max(
            self._egress_failures,
            self._auto_wg_egress_ticks,
            self._egress_dead_threshold(),
        )
        self._last_conn_failure_at = self._now_fn()
        self._conn_failure_signal_count += 1
        if self._watchdog_event is not None:
            self._watchdog_event.set()  # loop wait(timeout) returns → live tick

    def _watchdog_mark_recovered(self) -> None:
        """[audit 2026-10-30] Rendre une station récupérée exploitable.

        L'ancienne queue de recovery remettait seulement le statut à
        ``CONNECTED`` : ``_egress_state`` pouvait rester ``tunnel_down`` (pool
        qui exclut une station saine) et les breakers VPN/superviseur
        pouvaient rester ouverts (rotations bloquées). Best-effort strict :
        aucune exception ne doit sortir d'ici.
        """
        try:
            self._egress_state = "tunnel_up_full"
        except Exception:
            pass
        try:
            if not getattr(self, "_secondary_path_issue", False):
                self._degraded_reason = None
        except Exception:
            pass
        try:
            self._breaker_charge_success()
        except Exception:
            pass
        try:
            import shared_state as _ss_rec
            for _sup in getattr(_ss_rec, "station_supervisors", None) or []:
                if int(getattr(_sup, "station", -1)) == int(self._station):
                    _sup.record_success()
                    break
        except Exception:
            pass

    async def _watchdog_recover_fresh_ip(self) -> bool:
        """[plan 18/08 §E3/am.20] Shared recovery tail for the watchdog tick,
        used by BOTH rungs (light restart and compose): re-pin the next
        country (the container action reset the pool — the shared cursor
        always advances, so this picks a NEW country, [plan] A), then
        finalize a FRESH IP — the watchdog must never land back on the
        failed server/IP (_finalize_ip probes + re-picks ≤3 rounds). On
        success: backoff reset, CONNECTED, refresh, persist. Returns True
        when the tunnel is healthy on a fresh IP (the tick can return),
        else False (the caller keeps its recovery rung or backs off)."""
        await self._pin_country_for_rotation()
        if not await self._finalize_ip(allow_stale=False):
            return False
        self._watchdog_backoff.record_success()
        self._set_status(VPNState.CONNECTED)
        self._error = None
        self._watchdog_mark_recovered()
        # [plan 20/08] Recovery boundary: pre-recovery churn markers are
        # stale (docker logs span recoveries) — set BEFORE the internal
        # refresh so its churn scan snaps to after this instant.
        self._restart_churn_recovered_at = time.time()
        self._churn_next_due = 0.0  # [v10 §14.1.10] re-scan frais immédiat
        await self.refresh_status(force=True)
        self.save_state()
        logger.info("[vpn-watchdog] recovered — tunnel healthy (IP %s)", self._current_ip)
        return True

    async def _watchdog_loop(self) -> None:
        """Background watchdog: auto-restart the gluetun container when
        OpenVPN hits AUTH_FAILED or a TLS negotiation failure (stale/crashed
        server) — neither recovers on its own, but a fresh connection attempt
        eventually succeeds, so each detection triggers one `docker restart`.
        After a restart that did not recover, the next scan runs on the
        exponential backoff cadence (base x2, capped) so the first retries land
        within the first minutes; while healthy it paces at the interval.
        """
        logger.info(
            "[vpn-watchdog] active — interval %ds, backoff %ds → %ds",
            self._watchdog_interval,
            self._watchdog_backoff._base_delay,
            self._watchdog_backoff._max_delay,
        )
        while True:
            try:
                await self._watchdog_tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error("[vpn-watchdog] loop error: %s", e)
            # Failure cadence = backoff (base→max); armed cadence = light
            # probe every _egress_failure_tick_interval s (WG AND OV — the
            # counter is shared); healthy cadence = normal interval.
            delay = (
                self._watchdog_backoff.delay
                if self._watchdog_backoff.consecutive_failures > 0
                else self._egress_failure_tick_interval
                if self._egress_failures > 0
                else self._watchdog_interval
            )
            # [P3.5 perf] jitter ±20% uniquement sur branche healthy (interval)
            # jamais sur backoff ni cadence armée — dual-wait docker intact
            # (désactivé sous pytest pour ne pas casser les assertions exactes)
            if delay == self._watchdog_interval and not under_test():
                delay *= random.uniform(0.8, 1.2)
            # Sleep dually on the interval AND container events: every
            # die/stop/kill/start (docker events watcher sets
            # _watchdog_event) wakes the loop immediately, so recovery
            # starts within ms instead of on the next tick. None-guarded:
            # the watcher may be disabled. A stale set (event set while
            # wait_for raced its timeout) costs one extra tick — harmless.
            if self._watchdog_event is not None:
                try:
                    await asyncio.wait_for(self._watchdog_event.wait(), timeout=delay)
                    self._watchdog_event.clear()
                except TimeoutError:
                    pass
            else:
                await asyncio.sleep(delay)

    def _detect_external_container_change(self, info: dict | None) -> None:
        """[extern-detect — audit 2026-09-08] signale toute (re)création du
        conteneur NON ordonnée par ce manager (terminal tiers, GUI Docker,
        autre process) : StartedAt observé vs mémorisé, hors fenêtre de nos
        propres ops docker (120 s). Lecture seule, jamais bloquant."""
        try:
            cur = str((info or {}).get("started_at") or "")
            self._container_transport = (info or {}).get("container_transport") if cur else None
            prev = getattr(self, "_last_seen_started_at", None)
            if prev is None:
                self._last_seen_started_at = cur
                return
            if not cur or cur == prev:
                return
            self._last_seen_started_at = cur
            try:
                own_age = self._now_fn() - float(getattr(self, "_last_own_docker_op_at", 0.0) or 0.0)
            except Exception:
                own_age = 10**9
            if own_age < 120.0:
                return  # notre propre op (restart/recreate) encore chaude
            # [6/6] Le superviseur et fresh_chain tournent dans d'autres
            # process : ils horodatent un marqueur partagé avant chaque op
            # mutante. Sans ça, chaque recreate légitime (compose up du
            # superviseur) était dénoncé « HORS proxy » et masquait les
            # vraies interventions extérieures.
            try:
                _marker = _own_ops_marker_path(int(getattr(self, "_station", 0) or 0))
                if _marker.is_file():
                    import datetime as _dt

                    _mtime = _dt.datetime.fromtimestamp(
                        _marker.stat().st_mtime, tz=_dt.UTC
                    ).timestamp()
                    if time.time() - _mtime < 120.0:
                        return
            except Exception:
                pass
            logger.warning(
                "[extern] s%s conteneur %s (re)créé HORS proxy (started %s) — "
                "ni watchdog, ni superviseur, ni dashboard ne l'ont ordonné",
                self._station,
                self._docker_container,
                cur,
            )
        except Exception:
            pass

    async def _watchdog_tick(self) -> None:
        """[audit 2026-10-30] Wrapper de tick : un seul restart compté/tick.

        Une même passe peut faire un restart léger puis une escalade compose
        (et parfois une recovery d'IP qui redémarre encore). Sans ce garde,
        un seul incident consommait 2 ou 3 crédits du budget horaire.
        """
        self._watchdog_tick_active = True
        self._watchdog_tick_restart_counted = False
        try:
            await self._watchdog_tick_impl()
        finally:
            self._watchdog_tick_active = False
            self._watchdog_tick_restart_counted = False

    async def _watchdog_tick_impl(self) -> None:
        """One watchdog pass: scan for AUTH_FAILED/TLS failure; restart when found."""
        if not self._enabled or self._proxy_mode != "vpn":
            return  # VPN feature off or tunnel bypassed — nothing to watch
        if not getattr(self, "_desired_connected", True):
            return  # disconnect explicite : le watchdog ne doit pas reconnecter
        if getattr(self, "_repair_owner", "manager") == "supervisor":
            # [2026-11-05] Single repair owner: the allocator/supervisor owns
            # hostname rotation and compose repair. The watchdog still keeps
            # the status cache fresh, but it must never restart or re-pin a
            # station behind the supervisor's back (the two used to race:
            # a chain bound host A, the watchdog recreated to host B, and the
            # chain's egress probe saw no-egress).
            try:
                await self.refresh_status()
            except Exception:
                pass
            return
        # [qualité] Hostname réel après un boot compose (sans pin) — une
        # lecture de logs par minute maximum, jamais dans la boucle chaude.
        if not self._current_host:
            try:
                await self._resolve_current_host()
            except Exception:
                pass
        # [PC-15 — audit routabilité] heartbeat toutes les 5 min même sans
        # événement (F10) : la supervision externe lit la présence des lignes.
        try:
            _hb_now = self._now_fn()
            if _hb_now - float(getattr(self, "_last_watchdog_hb_at", 0.0)) >= 300.0:
                self._last_watchdog_hb_at = _hb_now
                try:
                    _hb_restarts = len(self._watchdog_restarts_recent())
                except Exception:
                    _hb_restarts = -1
                logger.info(
                    "[watchdog] hb s%s status=%s restarts_1h=%d egress_fail=%d",
                    self._station,
                    getattr(self, "_status", "?"),
                    _hb_restarts,
                    int(getattr(self, "_egress_failures", 0) or 0),
                )
        except Exception:
            pass
        # [P2b] Un `connecting` bloqué ne doit pas tenir la station hors pool
        # pendant 30 min. Annule le connect de boot après le deadline, puis
        # laisse la voie egress reprendre (fast-pin/restart/flip/recreate).
        try:
            if (
                getattr(self, "_station_repair_enabled", False)
                and str(getattr(self, "_status", "")) == VPNState.CONNECTING
                and getattr(self, "_connect_started_at", None) is not None
            ):
                _deadline = float(getattr(self._repair_policy, "connect_hard_deadline_s", 180.0))
                _age = self._now_fn() - float(self._connect_started_at)
                if _age >= _deadline:
                    self._watchdog_last_action = "connect-timeout"
                    self._error = f"connect bloqué > {int(_deadline)}s"
                    logger.warning(
                        "[vpn-watchdog] s%s connect bloqué %.0fs > %.0fs — annulation, reprise egress",
                        self._station,
                        _age,
                        _deadline,
                    )
                    _t = getattr(self, "_startup_connect_task", None)
                    if _t is not None and not _t.done() and _t is not asyncio.current_task():
                        _t.cancel()
                    self._egress_state = "tunnel_down"
                    self._egress_dead_since = None
                    self._set_status(VPNState.ERROR, force=True)
                    return
        except Exception:
            pass
        # [P2b] Tâches bloquées : un connect/rotation qui dépasse le hard
        # deadline ne doit pas geler le watchdog pendant des dizaines de min.
        try:
            _hard = float(getattr(self._repair_policy, "connect_hard_deadline_s", 180.0))
            _start_task = getattr(self, "_startup_connect_task", None)
            _start_at = getattr(self, "_startup_connect_started_at", None)
            if (
                _start_task is not None
                and not _start_task.done()
                and _start_at is not None
                and self._now_fn() - float(_start_at) >= _hard
            ):
                self._watchdog_last_action = "startup-connect-timeout"
                self._error = f"startup connect bloqué > {int(_hard)}s"
                logger.warning(
                    "[vpn-watchdog] s%s startup connect bloqué %.0fs — annulation",
                    self._station,
                    self._now_fn() - float(_start_at),
                )
                _start_task.cancel()
                self._egress_state = "tunnel_down"
                self._egress_dead_since = None
                self._set_status(VPNState.ERROR, force=True)
                return
            _rot_task = getattr(self, "_rotation_task", None)
            _rot_at = getattr(self, "_rotation_started_at", None)
            if (
                _rot_task is not None
                and not _rot_task.done()
                and _rot_at is not None
                and self._now_fn() - float(_rot_at) >= max(_hard, 300.0)
            ):
                self._watchdog_last_action = "rotation-timeout"
                self._last_rotation_error = "rotation hard timeout"
                logger.warning(
                    "[vpn-watchdog] s%s rotation bloquée %.0fs — annulation",
                    self._station,
                    self._now_fn() - float(_rot_at),
                )
                _rot_task.cancel()
                self._egress_state = "tunnel_down"
                self._egress_dead_since = None
                self._set_status(VPNState.ERROR, force=True)
                return
        except Exception:
            pass
        if self._rotation_task and not self._rotation_task.done():
            # Rotation in flight — a restart would race its IP validation
            # (the skip MUST stay). Trace it once per rotation so a lost
            # pool wake (plan guard 2529) is visible in the logs: the
            # [audit-2026-10-24] compteur skipped exposé en get_status pour
            # détecter les fenêtres aveugles (6 watchdogs non coordonnés).
            # per-task pointer re-logs for a NEW rotation, and stays quiet
            # while the SAME rotation keeps the tick out.
            if self._skipped_rotation_task is not self._rotation_task:
                self._skipped_rotation_task = self._rotation_task
                logger.info("[vpn-watchdog] tick skipped — rotation in flight")
            try:
                self._watchdog_skipped_ticks = int(getattr(self, "_watchdog_skipped_ticks", 0)) + 1
            except Exception:
                pass
            return
        # [P2] Une réparation auth en vol possède la station : le watchdog ne
        # doit pas lancer un second restart/stop concurrent.
        _auth_task = getattr(self, "_auth_repair_task", None)
        if _auth_task is not None and not _auth_task.done():
            self._watchdog_last_action = "auth-repair-in-flight"
            return
        if float(getattr(self, "_auth_park_until", 0.0) or 0.0) > self._now_fn():
            if bool(getattr(self, "_auth_failed", False)):
                self._watchdog_last_action = "auth-parked"
                return
            # Park auth obsolète : une station dont l'auth est OK doit être
            # re-testée (surtout si elle a été parkée pour egress).
            self._auth_park_until = 0.0
        if (
            float(getattr(self, "_parked_until", 0.0) or 0.0) > self._now_fn()
            and not bool(getattr(self, "_egress_parked", False))
        ):
            self._watchdog_last_action = "parked"
            return
        if self._lock.locked():
            try:
                self._watchdog_skipped_ticks = int(getattr(self, "_watchdog_skipped_ticks", 0)) + 1
            except Exception:
                pass
            return  # connect/rotate/apply_update in progress — skip this tick
        escalate = False
        async with self._lock:
            # [PC-8 — audit routabilité] maintenance périodique de la liste
            # de serveurs (H2) — station saine UNIQUEMENT : pendant un
            # incident le refresh est déjà piloté par la recovery (jamais
            # de double wipe). Best-effort, jamais bloquant pour le tick.
            try:
                _srv_iv = float(getattr(self, "_server_list_refresh_interval_s", 21600.0))
            except Exception:
                _srv_iv = 21600.0
            if (
                _srv_iv > 0
                and not (self._auth_failed or self._server_issue)
                and self._now_fn() - float(getattr(self, "_last_server_list_refresh_at", 0.0)) >= _srv_iv
            ):
                self._last_server_list_refresh_at = self._now_fn()
                try:
                    await self._refresh_server_list()
                    logger.info(
                        "[vpn] s%s periodic server-list refresh (%.0fh interval)",
                        self._station,
                        _srv_iv / 3600.0,
                    )
                except Exception:
                    pass
            # [plan 18/08 §1d/§E2] Armed state: skip the full refresh
            # (~3-8 s of docker CLI — the tick would blow past the 2 s
            # cadence). The light probe decides alone; the refresh returns
            # to transitions (recovery/compose, below) and idle ticks.
            if not self._egress_failures:
                # [P3 perf] tick sain : le refresh docker lourd (inspect +
                # logs, ~2-4 subprocess ×4 stations) ne tourne que si des
                # events conteneur sont arrivés depuis le dernier tick OU si
                # le cache status est expiré. Le watcher docker_events réveille
                # déjà la boucle en ms sur die/stop/kill — le polling serré
                # n'apporte rien en régime stable.
                _events = getattr(self, "_docker_events_since_tick", 0)
                _status_fresh = (
                    self._last_status_refresh_at is not None
                    and time.monotonic() - self._last_status_refresh_at < max(self._STATUS_CACHE_SECONDS, 30.0)
                )
                if _events > 0 or not _status_fresh:
                    await self.refresh_status(force=True)
                self._docker_events_since_tick = 0
            egress_dead = False
            try:
                tunnel_alive = await asyncio.wait_for(self._probe_tunnel_light(), self._ip_probe_budget)
            except TimeoutError:
                tunnel_alive = False
            # [fleet-guard 2026-11-03] Real client traffic outranks the
            # synthetic probe. Under a burst, the SOCKS5/CONNECT probe can
            # time out while real 200s are still flowing; treating that as a
            # dead station rotated away live IPs and made every station repair
            # at once. A recent real 200 wins until the grace expires.
            _real_ok_at = float(getattr(self, "_last_effective_ok_at", 0.0) or 0.0)
            if not tunnel_alive and _real_ok_at:
                _real_age = time.monotonic() - _real_ok_at
                if _real_age < 120.0:
                    if self._egress_failures:
                        logger.info(
                            "[vpn-watchdog] probe KO mais trafic réel OK il y a %.0fs — egress conservé",
                            _real_age,
                        )
                    self._egress_failures = 0
                    return
            # [P1] Alimente la machine à états santé du pool : 2 probes réels
            # avant de réadmettre, 2 échecs avant réparation.
            try:
                _pool = getattr(shared_state, "free_ip_pool", None)
                if _pool is not None and hasattr(_pool, "note_station_probe"):
                    _pool.note_station_probe(self, bool(tunnel_alive), cause="egress")
            except Exception:
                pass
            if not tunnel_alive:
                self._egress_failures += 1
                _eg_thr = self._egress_repair_threshold()
                # Do not condemn the tunnel on a single failed probe: the
                # ``tunnel_down`` marker only appears after the full grace
                # window, so a transient probe timeout cannot remove a
                # serving station from routing.
                if self._egress_failures >= _eg_thr:
                    try:
                        self._egress_state = "tunnel_down"
                    except Exception:
                        pass
                    egress_dead = True
                    pool = getattr(shared_state, "free_ip_pool", None)
                    if pool is not None:
                        pool.cancel_streams(self)
                else:
                    logger.warning(
                        "[vpn-watchdog] egress dead %d/%d ticks — waiting",
                        self._egress_failures,
                        _eg_thr,
                    )
                    return
            else:
                if self._egress_failures:
                    logger.info("[vpn-watchdog] egress OK — counter reset")
                self._egress_failures = 0
                try:
                    self._egress_state = "tunnel_up_full"
                except Exception:
                    pass
                VPNManager._note_effective_ok(self)
                # [audit 2026-10-30] Un tunnel qui répond referme le breaker
                # VPN : sinon une station réparée restait bloquée pour les
                # rotations suivantes.
                try:
                    self._breaker_charge_success()
                except Exception:
                    pass
            # [plan 18/08 §3c] auto-mode policy — decided inside the lock on
            # fresh counters, applied AFTER it (_apply_stack takes the lock;
            # asyncio.Lock is not reentrant, calling it here would deadlock).
            self._pending_flip = self._auto_flip_decision()
            # [Bug #1] Snapshot — auth/churn-driven flips must not be cancelled
            # by a temporary heal (the root cause persists).
            auth_driven = self._flip_is_auth_driven(self._pending_flip)
            churn_driven = self._flip_is_churn_driven(self._pending_flip)
            # Emergency flip for manual stacks: same thresholds but gated on
            # at least one failed heal attempt, so a transient blip is first
            # healed on the current stack before flipping.
            if self._pending_flip is None and self._stack != "auto":
                self._pending_flip = self._emergency_flip_decision()
            # [plan 20/08] _restart_churn: the healthcheck-restart LOOP is a
            # failing tunnel even while the SOCKS5 probe happens to land in a
            # live window — the flag alone routes the tick into the recovery
            # chain (the refresh scan that armed it keeps the flag fresh).
            if not (self._auth_failed or self._server_issue or self._restart_churn) and not egress_dead:
                self._watchdog_backoff.record_success()  # failure cleared: full cadence
                # [audit 2026-10-30] Une action de recovery ne doit pas rester
                # affichée comme état courant après un tick sain.
                self._watchdog_last_action = None
                # [graceful-aurora LOT D] tick sain → la grâce AUTH est purgée.
                try:
                    self._auth_grace_until = 0.0
                except Exception:
                    pass
                if self._pending_flip is None:
                    return
                # Healthy tick but a flip is due (auto: OV→WG return): skip
                # the recovery block entirely — nothing is failing — the
                # flip applies after the lock below.
            else:
                # Failing tick: the WG recovery path below may still succeed
                # (fast-pin/compose revive the tunnel) — it returns early,
                # which cancels the flip; only a failed recovery reaches the
                # flip application after the lock. Intended: prefer keeping
                # the current stack when a plain recovery works.
                info = await self._docker_inspect()
                # [extern-detect] le StartedAt frais permet de repérer une
                # recréation extérieure (zéro coût : inspect déjà payé).
                try:
                    self._detect_external_container_change(info)
                except Exception:
                    pass
                if not info or not info.get("running"):
                    # [v6 P1-3] heal actif au lieu de return infini (Exited → 1/4 300s)
                    try:
                        self.arm_egress_watchdog()
                        # Locale : pas de narrowing mypy sur getattr (cf. §2566).
                        _wd_ev = getattr(self, "_watchdog_event", None)
                        if _wd_ev is not None:
                            try:
                                _wd_ev.set()
                            except Exception:
                                pass
                        # container absent/stopped → heal synchrone (FIX always functional: was create_task + return → s1 restait arrêté 30s)
                        if not info or not info.get("running"):
                            try:
                                # [fiab 09/09] heal = restart = VRAI AUTH NordVPN :
                                # passe la gate (slot libéré dès le restart lancé).
                                await _auth_gate()
                                try:
                                    await self._ensure_container()
                                finally:
                                    _auth_connect_done()
                            except Exception as e:
                                logger.warning(
                                    "[vpn-watchdog] heal VPN arrêté %s failed: %s", self._docker_container, e
                                )
                                # [docker-autostart 2026-10-07] daemon down ?
                                # → relance Desktop en tâche de fond (cooldown
                                # anti-boucle, 1 fois / 10 min max). Le classifieur
                                # ne matche QUE les erreurs CLI docker, jamais
                                # un AUTH_FAILED NordVPN (rate-limit compte) :
                                # aucun restart intempestif côté VPN.
                                try:
                                    if is_daemon_unreachable_error(e):
                                        _da_req = request_docker_autostart(f"s{self._station} heal")
                                        if _da_req == "started":
                                            logger.warning(
                                                "[vpn-watchdog] docker daemon down — relance Desktop demandée (s%s)",
                                                self._station,
                                            )
                                except Exception:
                                    pass
                    except Exception:
                        pass
                    return  # absent/stopped/restarting — healed, next tick will re-check
                # [fix stale error / half-open] Reconcile authoritative state.
                # The tunnel is PROVEN up (skip all churn/reboot) only when:
                #   - egress through the proxy actually answers (definitive), OR
                #   - gluetun control reports running on a *transient* failure
                #     window (few consecutive egress misses).
                # A control=running with egress dead for many ticks is a
                # HALF-OPEN tunnel (connected, no traffic) -> let the reboot
                # path recover it. This fixes both "reboot a live station"
                # (transient blip) and "stuck half-open never recovers".
                try:
                    _up_egress = await self._http_proxy_egress_ok()
                except Exception:
                    _up_egress = False
                try:
                    _up_ctrl = await self._control_status()
                except Exception:
                    _up_ctrl = None
                # [audit 2026-10-30] La fenêtre « transitoire » est bornée par
                # le seuil egress réel, jamais par auto_wg_egress_ticks*2 :
                # une fois `egress_dead`, on doit aller vers la recovery.
                _transient = self._egress_failures < self._egress_repair_threshold()
                if _up_egress and (
                    getattr(self, "_secondary_path_issue", False) or VPNManager._secondary_path_active(self)
                ):
                    # Marqueur voie secondaire encore présent : on reste
                    # degraded, on ne flappe pas vers connected et on ne
                    # déclenche pas de recovery sur un tunnel qui sert.
                    logger.debug(
                        "[vpn-watchdog] s%s secondary path issue — keeping degraded",
                        self._station,
                    )
                    return
                if _up_egress and not churn_driven:
                    _clear_log = logger.warning if (self._auth_failed or self._egress_failures > 0) else logger.debug
                    _clear_log(
                        "[vpn-watchdog] s%s egress OK — clearing stale error (auth_failed=%s), set CONNECTED",
                        self._station,
                        self._auth_failed,
                    )
                    self._auth_failed = False
                    self._server_issue = False
                    self._restart_churn = False
                    # [roadmap] Le clear doit aussi avancer la frontière du
                    # scan churn : sinon les mêmes marqueurs anciens sont
                    # redétectés au prochain refresh.
                    self._restart_churn_recovered_at = time.time()
                    self._churn_next_due = 0.0
                    self._egress_failures = 0
                    # La sonde SOCKS a échoué mais le proxy HTTP répond :
                    # c'est l'état `tunnel_up_socks_down`, pas `tunnel_down`
                    # (le chemin free HTTP reste utilisable).
                    try:
                        self._egress_state = "tunnel_up_socks_down"
                    except Exception:
                        pass
                    VPNManager._note_effective_ok(self)
                    try:
                        self._auth_grace_until = 0.0
                    except Exception:
                        pass
                    self._watchdog_backoff.record_success()
                    self._set_status(VPNState.CONNECTED)
                    return
                if _up_ctrl is True and _transient and not churn_driven and not self._auth_failed:
                    # control says running but egress dead — still within the
                    # transient window: don't reboot yet, but DON'T zero the
                    # egress counter so a persistent half-open escalates.
                    logger.warning(
                        "[vpn-watchdog] s%s control=running (egress dead, transient eg_fail=%d) — clearing stale error, set CONNECTED",
                        self._station,
                        self._egress_failures,
                    )
                    self._auth_failed = False
                    self._server_issue = False
                    self._restart_churn = False
                    self._watchdog_backoff.record_success()
                    self._set_status(VPNState.CONNECTED)
                    return
                # else: genuinely down / persistent half-open -> proceed to reboot
                if egress_dead:
                    kind = "egress dead"
                elif self._auth_failed:
                    kind = "AUTH_FAILED"
                elif self._restart_churn:
                    kind = "healthcheck restart loop"
                else:
                    kind = "TLS negotiation timeout"
                # [PC-3/F2 — audit routabilité 2026-09-08] DÉCISION UNIQUE :
                # un seul appel synchrone décide restart | cooling | grace |
                # budget — jamais de log « restarting » avant les gardes
                # (c'était la source des lignes contradictoires « restarting
                # X » + « pas de restart » à la même seconde).
                # [graceful-aurora LOT C+D] AUTH : grâce + cooldown + budget
                # AVANT tout restart (chaque restart recrée une connexion
                # rapide qui nourrit le rejet serveur — cas S4). Rollback :
                # ``watchdog_auth_grace_s: 0`` = restart immédiat historique.
                _action, _reason = self._decide_watchdog_action(kind)
                _skip_budget = False
                # [P2b] Actions egress bornées, prioritaires sur la grâce et
                # le budget auth. Le fast-pin/restart existant suit dessous.
                if _action == "egress-park":
                    self._watchdog_last_action = "egress-park"
                    self._park_egress(_reason or kind)
                    return
                if _action == "egress-flip":
                    self._watchdog_last_action = "egress-flip"
                    self._egress_flip_done = True
                    _target = "wireguard" if getattr(self, "_stack_effective", "") == "openvpn" else "openvpn"
                    self._pending_flip = (_target, f"egress dead auto flip ({_reason})")
                    logger.warning(
                        "[vpn-watchdog] s%s action=egress-flip %s (elapsed %s) — bascule stack",
                        self._station,
                        self._stack_effective,
                        _reason,
                    )
                    return
                if _action == "egress-recreate":
                    self._watchdog_last_action = "egress-recreate"
                    self._egress_recreate_done = True
                    logger.warning(
                        "[vpn-watchdog] s%s action=egress-recreate (elapsed %s) — recreate conteneur",
                        self._station,
                        _reason,
                    )
                    try:
                        await _auth_gate(self._docker_container)
                        try:
                            await self._ensure_container(force_recreate=True)
                        finally:
                            _auth_connect_done()
                        _started = await self._wait_healthy(timeout=120)
                        if (
                            _started
                            and not await self._check_auth_failed(_started)
                            and await self._probe_tunnel_light()
                        ):
                            self._egress_dead_since = None
                            self._watchdog_backoff.record_success()
                            self._set_status(VPNState.CONNECTED)
                            return
                    except Exception as _e:
                        logger.warning("[vpn-watchdog] s%s egress recreate failed: %s", self._station, _e)
                    self._park_egress("egress recreate failed")
                    return
                if _action == "egress-restart":
                    self._watchdog_last_action = "egress-restart"
                    _skip_budget = True
                    self._note_egress_restart()
                    logger.warning(
                        "[vpn-watchdog] s%s action=egress-restart (elapsed %s) — budget auth contourné",
                        self._station,
                        _reason,
                    )
                # [P2] Actions de la politique de réparation auth. Elles
                # sortent AVANT la grâce/cooldown historiques : le restart est
                # immédiat, les silences sont des arrêts réels de conteneur.
                if _action == "auth-repair":
                    self._watchdog_last_action = "auth-repair"
                    logger.warning(
                        "[vpn-watchdog] s%s action=auth-repair — séquence restart/stop/pin bornée",
                        self._station,
                    )
                    self._launch_auth_repair("auth_throttle")
                    return
                if _action == "credentials-parked":
                    self._watchdog_last_action = "credentials-parked"
                    self._credentials_suspect = True
                    self._park_auth("credentials")
                    return
                if _action == "auth-parked":
                    self._watchdog_last_action = "auth-parked"
                    logger.warning(
                        "[vpn-watchdog] s%s déjà parkée (%s) — aucune nouvelle auth",
                        self._station,
                        _reason,
                    )
                    return
                if _action == "global-pause":
                    self._watchdog_last_action = "global-pause"
                    logger.warning(
                        "[vpn-watchdog] s%s auth globale en pause (%s) — une seule probe autorisée",
                        self._station,
                        _reason,
                    )
                    return
                if _action == "repairing":
                    self._watchdog_last_action = "repairing"
                    return
                if _action == "auth-cooling":
                    self._watchdog_last_action = "auth-cooling"
                    logger.warning(
                        "[vpn-watchdog] s%s AUTH en auth_cooling (%s) — pas de restart, renégo spontanée libre",
                        self._station,
                        _reason,
                    )
                    return
                if _action == "grace":
                    self._watchdog_last_action = "grace"
                    logger.info(
                        "[vpn-watchdog] s%s AUTH en grâce (%s restantes) — attente guérison spontanée",
                        self._station,
                        _reason,
                    )
                    return
                if _action == "grace-first":
                    try:
                        _g = float(getattr(self, "_watchdog_auth_grace_s", 240.0))
                    except Exception:
                        _g = 240.0
                    self._auth_grace_until = self._now_fn() + _g
                    self._watchdog_last_action = "grace-first"
                    logger.warning(
                        "[vpn-watchdog] s%s 1er AUTH — grâce %.0fs, pas de restart (compteur LOT C alimenté)",
                        self._station,
                        _g,
                    )
                    return
                if _action == "recheck":
                    # Grâce expirée : ré-évaluer avant de détruire — (a)
                    # AUTH toujours dans les logs récents ? (b) pas
                    # d'INIT postérieur (= _check_auth_failed False) ?
                    # (c) pas de cooldown AUTH global actif ?
                    try:
                        _fresh = await self._check_auth_failed(info.get("started_at", ""))
                    except Exception:
                        _fresh = True
                    if not _fresh:
                        self._auth_grace_until = 0.0
                        self._auth_failed = False
                        self._watchdog_last_action = "healed"
                        logger.warning(
                            "[vpn-watchdog] s%s AUTH guéri (INIT postérieur) — pas de restart",
                            self._station,
                        )
                        return
                    try:
                        _global = _auth_cooldown_remaining()
                    except Exception:
                        _global = 0.0
                    if _global > 0:
                        self._watchdog_last_action = "cooldown-global"
                        logger.warning(
                            "[vpn-watchdog] s%s AUTH persistant mais cooldown global %.0fs — pas de restart",
                            self._station,
                            _global,
                        )
                        return
                    # Auth persistant + grâce expirée + pas de cooldown
                    # global → on passe au restart ci-dessous ; la grâce
                    # se ré-armera au prochain cycle.
                    self._auth_grace_until = 0.0
                # Budget restarts : au-delà de N/h → escalade auth_cooling,
                # plus aucun restart avant l'heure suivante.
                if self._watchdog_budget_exhausted() and not _skip_budget:
                    self._watchdog_last_action = "budget-exhausted"
                    try:
                        cool = float(getattr(self, "_ov_auth_cool_s", 300.0))
                    except Exception:
                        cool = 300.0
                    try:
                        self._auth_cool_until = self._now_fn() + cool
                    except Exception:
                        pass
                    logger.warning(
                        "[vpn-watchdog] s%s watchdog_restart_budget_exhausted "
                        "(%d/h) — escalade auth_cooling %.0fs, plus de restart",
                        self._station,
                        len(self._watchdog_restarts_recent()),
                        cool,
                    )
                    return
                # [plan 18/08] Fast recovery via the control API BEFORE
                # compose: re-pin the next country (PUT /v1/vpn/settings) — a
                # real stop+start reconnect in ~8-15 s with zero compose, vs
                # minutes for a --force-recreate. Skips blacklisted hosts. On
                # failure the compose path below (unchanged) is the
                # escalation; same lock, so at most one recovery action per
                # tick.
                # [Bug #1] skip fast_recover for auth/churn-driven flips —
                # the root cause persists, a temporary heal is misleading.
                # FIX always functional: OV with cascade may still fast-pin (TCP->UDP) even when auth_driven,
                # because OV->WG is blocked by canary and OV UDP may still work.
                # PROACTIVE: always try fast-pin for OV, even when auth_driven, if cascade ON
                _allow_fast = not (auth_driven or churn_driven) or (
                    self._stack_effective == "openvpn" and self._cascade_enabled
                )
                if _allow_fast and await self._fast_recover_via_control(max_skips=5):
                    return
                # PROACTIVE 4/4: if 0/4 or 1/4 connected, force country rotation via control pin even when
                # egress not yet dead — don't wait for 2 ticks, heal immediately
                if (
                    not (auth_driven or churn_driven)
                    and self._egress_failures >= 1
                    and await self._pin_country_for_rotation(timeout=12, catchup=8)
                ):
                    logger.warning(
                        "[vpn-watchdog] proactive country pin for s%s (egress %s/%s)",
                        self._station,
                        self._egress_failures,
                        self._auto_wg_egress_ticks,
                    )
                    if await self._finalize_ip(allow_stale=False):
                        self._watchdog_backoff.record_success()
                        self._set_status(VPNState.CONNECTED)
                        self._watchdog_mark_recovered()
                        return
                # PROACTIVE 0/4: all stations error → heal this station in parallel (don't wait for sequential ticks)
                try:
                    import shared_state as _ss

                    _all = getattr(_ss, "vpn_managers", None) or []
                    if (
                        _all
                        and all(
                            not VPNState.is_up(str(getattr(m, "_status", None) or getattr(m, "status", "disconnected")))
                            for m in _all
                            if m
                        )
                        and not (auth_driven or churn_driven)
                    ):
                        logger.warning("[vpn-watchdog] 0/4 detected — parallel heal s%s", self._station)
                        if await self._pin_country_for_rotation(timeout=12, catchup=8):
                            if await self._finalize_ip(allow_stale=False):
                                self._watchdog_backoff.record_success()
                                self._set_status(VPNState.CONNECTED)
                                self._watchdog_mark_recovered()
                                return
                except Exception:
                    pass
                try:
                    # [plan 18/08 §E3/am.20] LIGHT rung first — a plain
                    # `docker restart` (~1-2 s) before the heavy compose
                    # escalation: on a healthy stack it is all that is needed.
                    # The compose rung below is the ESCALATION only —
                    # --force-recreate exists solely to apply a WIDENED
                    # SERVER_COUNTRIES pool after a restart that did NOT clear
                    # the failure marker (a plain `docker restart` could never
                    # apply it). Both rungs share the recovery tail
                    # (_watchdog_recover_fresh_ip): re-pin the next country +
                    # finalize a FRESH IP — the watchdog must never land back
                    # on the failed server/IP. Per-rung guards: a failing
                    # rung must not abort the tick — the compose rung IS the
                    # escape hatch for a failed light restart.
                    # [guard false-positive reboot] Before destroying a tunnel
                    # the heuristic egress probe declared dead, re-verify the
                    # AUTHORITATIVE state. Skip the reboot ONLY when the tunnel
                    # is PROVEN up: egress through the proxy answers (definitive)
                    # OR gluetun control reports running on a *transient* failure
                    # window. A control=running with egress dead for many ticks
                    # is a HALF-OPEN tunnel -> reboot it (it carries no traffic).
                    _guard_cs = None
                    _guard_cp = False
                    try:
                        _guard_cs = await self._control_status()
                        _guard_cp = await self._http_proxy_egress_ok()
                    except Exception:
                        pass
                    # [audit 2026-10-30] La fenêtre « transitoire » est bornée
                    # par le seuil egress réel, jamais par
                    # auto_wg_egress_ticks*2 : une fois `egress_dead`, on doit
                    # aller vers la recovery.
                    _transient = self._egress_failures < self._egress_repair_threshold()
                    # [stabilité 25/08] Un AUTH_FAILED OV EST un échec réel même
                    # si le control gluetun rapporte "running" (le tunnel tourne
                    # mais l'auth est rejetée). Ne PAS court-circuiter le reboot/
                    # refresh sur un AUTH_FAILED actif : sinon la station reste
                    # collée sur un serveur qui rejette. On laisse la recovery
                    # chain (re-pin + refresh liste) traiter le cas.
                    if (_guard_cp or (_guard_cs is True and _transient)) and not churn_driven and not self._auth_failed:
                        logger.warning(
                            "[vpn-watchdog] s%s actually up (control=%s, http_egress=%s, eg_fail=%d) — skip reboot",
                            self._station,
                            _guard_cs,
                            _guard_cp,
                            self._egress_failures,
                        )
                        self._auth_failed = False
                        self._server_issue = False
                        self._restart_churn = False
                        if _guard_cp:
                            self._egress_failures = 0
                            try:
                                # HTTP répond mais la sonde SOCKS a échoué.
                                self._egress_state = "tunnel_up_socks_down"
                            except Exception:
                                pass
                        self._watchdog_backoff.record_success()
                        self._set_status(VPNState.CONNECTED)
                        return
                    # [fix 2026-11-01] A dead compose pin is unrecoverable
                    # while country rotation is off: restart/compose keep
                    # reconnecting the same server. After one failed heal,
                    # blank the pin so gluetun re-picks inside the country.
                    if (
                        self._watchdog_backoff.consecutive_failures >= 1
                        and not self._auth_failed
                        and not self._country_rotation
                        and str(getattr(self, "_pinned_hostname", "") or "").strip()
                    ):
                        try:
                            if await self._escape_dead_compose_pin(kind):
                                return
                        except Exception as e:
                            logger.warning(
                                "[vpn-watchdog] s%s pin escape failed: %s",
                                self._station,
                                e,
                            )
                    try:
                        if self._server_issue or self._auth_failed:
                            # AUTH_FAILED OV = quasi toujours liste de serveurs
                            # périmée (anciennes IPs qui rejettent). Le refresh
                            # (wipe cache + recreate) force gluetun à re-récupérer
                            # une liste fraîche -> AUTH_FAILED stoppe. [stabilité 25/08]
                            await self._refresh_server_list()
                        # [graceful-aurora LOT D] comptabilise le restart
                        # (budget N/h — voir garde ci-dessus).
                        # [PC-3] ligne de décision unique du tick : c'est ICI
                        # (restart docker effectif) que action=restart est
                        # loguée — jamais avant les gardes.
                        self._watchdog_last_action = "restart"
                        logger.warning(
                            "[vpn-watchdog] s%s action=restart reason=%s",
                            self._station,
                            kind,
                        )
                        # [audit 2026-10-30] Un seul crédit pour cette passe :
                        # le wrapper de tick déduplique l'escalade compose et
                        # la reprise d'IP qui suivent le même incident.
                        self._note_watchdog_restart()
                        # [fiab 09/09] restart = VRAI AUTH : gate, slot libéré
                        # dès le restart lancé (le wait ne fait que poller).
                        await _auth_gate()
                        try:
                            await self._docker_restart()
                        finally:
                            _auth_connect_done()
                        started_at = await self._wait_healthy(timeout=60)
                    except Exception as e:
                        logger.warning("[vpn-watchdog] light restart failed: %s — escalating to compose", e)
                        started_at = None
                    # [mypy] _wait_healthy -> str | None ; le court-circuit
                    # bool() protégeait déjà l'exécution, on l'explicite.
                    healed = False
                    if started_at:
                        healed = not (
                            await self._check_auth_failed(started_at) or await self._check_server_issue(started_at)
                        )
                    # [Bug #1] gate: auth/churn-driven flips must not be cancelled
                    # by a temporary heal — the root cause persists.
                    if healed and not (auth_driven or churn_driven) and await self._watchdog_recover_fresh_ip():
                        return
                    if not healed:
                        logger.info("[vpn-watchdog] restart did not clear %s — compose escalation", kind)
                        try:
                            if self._server_issue or self._auth_failed:
                                # idem refresh liste fraîche sur AUTH_FAILED [stabilité 25/08]
                                await self._refresh_server_list()
                            # [fiab 09/09] escalation = VRAI AUTH : gate, slot
                            # libéré dès le restart lancé.
                            await _auth_gate()
                            try:
                                await self._ensure_container()
                            finally:
                                _auth_connect_done()
                            started_at = await self._wait_healthy(timeout=120)
                        except Exception as e:
                            logger.warning("[vpn-watchdog] compose escalation failed: %s", e)
                            started_at = None
                        healed = False
                        if started_at:
                            healed = not (
                                await self._check_auth_failed(started_at) or await self._check_server_issue(started_at)
                            )
                        if healed and not (auth_driven or churn_driven) and await self._watchdog_recover_fresh_ip():
                            return
                    # Still failing: keep the error state and back off. This
                    # tail is inside the try — with no exception it runs ONCE
                    # after both rungs failed to heal; with an exception the
                    # except below records the same single failure.
                    self._watchdog_backoff.record_failure()
                    escalate = self._watchdog_backoff.consecutive_failures >= 2
                    if self._pending_flip is None and self._stack != "auto":
                        self._pending_flip = self._emergency_flip_decision()
                    logger.error(
                        "[vpn-watchdog] restart did not recover — next attempt in %ds (failure #%d)",
                        int(self._watchdog_backoff.delay),
                        self._watchdog_backoff.consecutive_failures,
                    )
                except Exception as e:
                    self._watchdog_backoff.record_failure()
                    escalate = self._watchdog_backoff.consecutive_failures >= 2
                    if self._pending_flip is None and self._stack != "auto":
                        self._pending_flip = self._emergency_flip_decision()
                    logger.error(
                        "[vpn-watchdog] restart failed: %s — next attempt in %ds",
                        e,
                        int(self._watchdog_backoff.delay),
                    )
        # [plan 18/08 §3c] auto flip (+ emergency manual flip) — applied OUTSIDE the lock (compose).
        # A successful flip supersedes the escalation: the tunnel was just
        # recreated in the other stack, no need to refresh servers/image too.
        # [canari WG 25/08] AUCUN flip vers wireguard sans preuve d'egress :
        # le canari valide le chemin WG réel ; sans lui, le retour « OV sain
        # → WG préféré » rejouait la panne en boucle (bug stations 2-3/4).
        if self._pending_flip is not None:
            await self._cancel_wg_flip_if_canary_dead()
        if self._pending_flip is not None:
            mode, reason = self._pending_flip
            self._pending_flip = None
            is_emergency = reason.startswith("emergency")
            # OV protocol flip (udp->tcp / tcp->udp) is a lighter heal than full stack flip:
            # same VPN_TYPE=openvpn, only OPENVPN_PROTOCOL changes (1194<->443).
            # FIX auto always functional: TCP->UDP before WG (canary may block WG)
            if mode == "openvpn" and "UDP" in reason and "-> TCP" in reason:
                ok = await self._apply_ovpn_protocol("tcp", reason=reason)
                if ok:
                    return
                # Protocol flip failed -> fall through to stack flip as escalation
            if mode == "openvpn" and "TCP" in reason and "-> UDP" in reason:
                ok = await self._apply_ovpn_protocol("udp", reason=reason)
                if ok:
                    return
                # Protocol flip failed -> fall through to stack flip as escalation
            # [PR2 cascade] Cascade steps use _apply_ovpn_protocol (lighter than
            # full stack flip — same VPN_TYPE=openvpn, only protocol changes).
            # P2.3: structured _cascade_pending_proto — no reason parsing (fixes AUTH_FAILED → proto bug).
            if self._cascade_enabled and mode == "openvpn" and self._cascade_pending_proto in ("udp", "tcp"):
                proto = self._cascade_pending_proto
                self._cascade_pending_proto = None
                ok = await self._apply_ovpn_protocol(proto, reason=reason)
                if ok:
                    return
                # Protocol flip failed -> fall through to stack flip as escalation
            elif (
                self._cascade_enabled
                and ("cascade step" in reason or "ov-auth cascade" in reason)
                and mode == "openvpn"
            ):
                # Fallback: legacy reason parsing (only if pending was lost)
                # [cascade intra-OV 05/09] "ov-auth cascade udp -> tcp (...)" → dernier mot
                # nettoyé ("(3", "tcp)"…) — on extrait udp/tcp par recherche, pas par split brut.
                proto = "udp"
                _rl = reason.lower()
                if "-> tcp" in _rl:
                    proto = "tcp"
                elif "-> udp" in _rl:
                    proto = "udp"
                else:
                    proto = reason.split(":")[-1].strip().split()[-1].strip(")").lower() if ":" in reason else "udp"
                    if proto not in ("udp", "tcp"):
                        proto = "tcp" if "tcp" in _rl else "udp"
                if proto in ("udp", "tcp"):
                    ok = await self._apply_ovpn_protocol(proto, reason=reason)
                    if ok:
                        return
                    # Protocol flip failed -> fall through to stack flip as escalation
            if is_emergency:
                ok = await self._apply_stack(mode, reason=reason, auto=True)
                if ok:
                    # Propagate to sibling stations (registry sync) — the compose call recreated ALL
                    # active services, so every manager must reflect the new effective stack.
                    for _m in getattr(shared_state, "vpn_managers", []) or []:
                        if _m is not None and _m is not self:
                            _m._stack_effective = mode
                            _m._stack_since = self._stack_since
                            _m._last_auto_flip_at = self._last_auto_flip_at
                            if _m._stack != "auto":
                                _m._stack = mode
                    if self._stack != "auto":
                        prev = self._stack
                        self._stack = mode
                        try:
                            from config.settings import yaml_set  # persist selected (survives reboot)

                            yaml_set("ip_rotation", "vpn_stack", mode)
                        except Exception:
                            pass
                        logger.warning(
                            "[vpn-watchdog] emergency flip %s→%s applied (manual stack overridden, now %s)",
                            prev,
                            mode,
                            mode,
                        )
                    return
            else:
                # Auto hétérogène: per-station independent (each station heals itself)
                ok = await self._apply_stack(mode, reason="auto: " + reason, auto=True, stations=[self._station])
                if ok:
                    # No global propagate in per-station auto — each station keeps its own
                    # effective stack/protocol. The fleet becomes heterogeneous (WG + OV UDP + OV TCP)
                    # which is the resilience the user requested.
                    return
            # Flip failed (e.g. compose error): fall through to the escalation
            # below if the tick was failing — recovery is still needed.
            escalate = escalate or self._watchdog_backoff.consecutive_failures >= 2
        # Escalation OUTSIDE the lock: apply_update() takes self._lock —
        # asyncio.Lock is not reentrant, calling it here would deadlock.
        if escalate:
            await self._watchdog_escalate()

    async def _watchdog_escalate(self) -> None:
        """≥2 failed restarts: the server list may be stale. Refresh it, then
        try an image update (fresh list embedded per release). apply_update()
        applies immediately: the tunnel is down, so _update_opportune()
        returns True. Re-armed every 30 min to keep retrying long-lived
        outages without hammering docker."""
        if self._watchdog_escalated_at and time.monotonic() - self._watchdog_escalated_at < 1800:
            return
        self._watchdog_escalated_at = time.monotonic()
        logger.warning(
            "[vpn-watchdog] escalating: refreshing %s servers list + checking image update",
            self._server_provider,
        )
        await self._refresh_servers_list()
        applied = False
        if self._update_enabled:
            try:
                if await self.check_update():
                    result = await self.apply_update(check_opportune=True)
                    applied = bool(result.get("ok"))
            except Exception as e:
                logger.error("[vpn-watchdog] escalation update failed: %s", e)
        if not applied:
            # No new image applied: plain restart re-picks a server from the
            # freshly refreshed list. [audit 2026-10-30] Prendre le lock au
            # lieu de le tester : une rotation pouvait démarrer entre le
            # `locked()` et `_ensure_container()`.
            try:
                async with self._lock:
                    # [fiab 09/09] restart = VRAI AUTH : gate, slot libéré
                    # dès le restart lancé.
                    await _auth_gate()
                    try:
                        await self._ensure_container()
                    finally:
                        _auth_connect_done()
            except Exception as e:
                logger.error("[vpn-watchdog] escalation restart failed: %s", e)

    async def _resolve_gluetun_volume(self) -> str:
        """Name of the named volume backing /gluetun in the running container.

        docker compose names the volume '<project>_gluetun' (project = the
        compose file's directory basename), which varies per deployment path
        (e.g. opencode-proxy vs opencode-proxy-main) — never hardcode it.
        Falls back to the bare 'gluetun' when the container is absent (its
        own docker run-era name) so the refresh still has a target."""
        info = await self._docker_inspect()
        for m in info.get("mounts") or []:
            if m.get("Type") == "volume" and m.get("Destination", "").rstrip("/") == "/gluetun" and m.get("Name"):
                return m["Name"]
        return "gluetun"

    async def _refresh_servers_list(self) -> None:
        """One-shot `gluetun update -providers <provider>` into the named
        volume backing /gluetun: rewrites the servers file with the current
        list, works without a running tunnel, and the local file takes
        precedence over the embedded list at next start. Fails soft."""
        try:
            volume = await self._resolve_gluetun_volume()
            result = await asyncio.to_thread(
                self._docker_run,
                [
                    "run",
                    "--rm",
                    "-v",
                    f"{volume}:/gluetun",
                    "qmcgaw/gluetun",
                    "update",
                    "-providers",
                    self._server_provider,
                ],
                180,
            )
            if result.returncode != 0:
                logger.error(
                    "[vpn-watchdog] servers refresh returned %d: %s",
                    result.returncode,
                    result.stdout[-500:],
                )
        except Exception as e:
            logger.error("[vpn-watchdog] servers refresh failed: %s", e)

    # ── State persistence ──────────────────────────────────────

    def _get_state_path(self) -> str:
        """Return path to the VPN state file (per-station: station 2 keeps
        its own history/circuit breaker in logs/vpn_state2.json)."""
        return self._state_file

    def _save_state_sync(self):
        """[P5.4] Coeur synchrone de save_state — I/O fichier pur (copy2+dump).

        L'écriture reste atomique tmp+replace ; seul ce coût est déporté
        via `to_thread` par le wrapper debouncé `save_state`."""
        try:
            state = {
                "ip_history": self._ip_history,
                "total_switches": self._total_switches,
                "circuit_breaker": self._circuit_breaker.get_status(),
                "current_ip": self._current_ip,
                "identity_index": self._identity_index,
                "current_country": self._current_country,
                # [plan 18/08] hostname blacklist (wall-clock TTL)
                "failed_hosts": self._failed_hosts,
                # [plan 18/08 §3b] stack selection + flip journal (cap 20)
                "stack": self._stack,
                "stack_manual": bool(getattr(self, "_stack_manual", False)),
                # [audit 2026-09-09] stack_effective persistée : au boot, la
                # mémoire (vpn_state{n}.json) doit primer sur le .env quand le
                # conteneur RÉEL la confirme. Le .env est un cache d'intention
                # (écrit par _apply_stack/_apply_ovpn_protocol) mais les flips
                # per-station auto-hétéro / cascades proto ne le re-sync pas
                # toujours — d'où des rm -f de tunnels SAINS au reboot
                # (s1/s3/s5 recréés inutilement, cf. debug.log 09:17/09:49).
                "stack_effective": getattr(self, "_stack_effective", None),
                "ovpn_protocol": getattr(self, "_ovpn_protocol", "udp"),
                "ovpn_protocol_effective": getattr(self, "_ovpn_protocol_effective", "udp"),
                "ovpn_endpoint_port": getattr(self, "_ovpn_endpoint_port", "1194"),
                "ovpn_endpoint_port_effective": getattr(self, "_ovpn_endpoint_port_effective", "1194"),
                "auto_hetero_boot": getattr(self, "_auto_hetero_boot", False),
                "flips": self._flips,
                # [P2] dernier bon serveur + état de réparation (park/retry).
                "last_good": {
                    "country": getattr(self, "_last_good_country", None),
                    "host": getattr(self, "_last_good_host", None),
                    "ip": getattr(self, "_last_good_ip", None),
                    "at": getattr(self, "_last_good_at", 0.0),
                },
                "repair_state": {
                    "attempt": int(getattr(self._repair_state, "attempt", 0)),
                    "parked_remaining_s": max(
                        0.0,
                        float(getattr(self._repair_state, "parked_until", 0.0))
                        - self._now_fn(),
                    ),
                    "next_retry_in_s": max(
                        0.0,
                        float(getattr(self._repair_state, "next_retry_at", 0.0))
                        - self._now_fn(),
                    ),
                    "last_error": getattr(self._repair_state, "last_error", None),
                    "repair_successes": int(getattr(self._repair_state, "repair_successes", 0)),
                    "repair_failures": int(getattr(self._repair_state, "repair_failures", 0)),
                    "action_required": bool(getattr(self._repair_state, "action_required", False)),
                },
                "saved_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            state_path = self._get_state_path()
            os.makedirs(os.path.dirname(state_path), exist_ok=True)
            # [plan 18/08 §4.1] last-good copy BEFORE the overwrite.
            if os.path.exists(state_path):
                shutil.copy2(state_path, state_path + ".bak")
            tmp_path = state_path + ".tmp"
            with open(tmp_path, "w") as f:
                json.dump(state, f, indent=2)
            os.replace(tmp_path, state_path)
            logger.debug("[vpn] state saved to %s", state_path)
        except Exception as e:
            logger.debug("[vpn] failed to save state: %s", e, exc_info=True)

    async def _save_state_async(self):
        """[P5.4] Offload file I/O hors boucle via to_thread."""
        try:
            await asyncio.to_thread(self._save_state_sync)
            self._save_state_last = time.monotonic()
        except Exception:
            pass

    async def _save_state_debounced(self, delay: float):
        await asyncio.sleep(delay)
        await self._save_state_async()

    def save_state(self):
        """Persist IP history, stats, and circuit breaker state to disk.

        Atomic write ([20]): temp file + os.replace, so a crash mid-write
        can never leave a truncated state file. [plan 18/08 §4.1] the
        current on-disk state is copied to ``*.bak`` (last-good) BEFORE the
        overwrite, so a corrupted/empty write still leaves a recoverable
        previous snapshot. Failures are logged with traceback but never
        raised: saving must stay non-fatal for the runtime.

        [P5.4 perf] débouncé (1s) + offloadé `to_thread` — le coût boucle
        copy2+dump est déporté ; l'écriture reste atomique tmp+replace.
        Appels sans boucle (tests) → fallback sync immédiat.
        """
        # [tests] en pytest, le save doit être synchrone pour que les assertions sur le fichier passent
        if under_test():
            self._save_state_sync()
            self._save_state_last = time.monotonic()
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # Hors boucle (tests, boot synchrone) — fallback sync direct
            self._save_state_sync()
            self._save_state_last = time.monotonic()
            return
        now = time.monotonic()
        # Coalesce si une sauvegarde est déjà en attente dans la fenêtre
        if self._save_state_task is not None and not self._save_state_task.done():
            return
        remaining = self._save_state_debounce - (now - self._save_state_last)
        if remaining > 0:
            self._save_state_task = loop.create_task(self._save_state_debounced(remaining))
        else:
            self._save_state_task = loop.create_task(self._save_state_async())

    def load_state(self):
        """Load persisted state from disk."""
        try:
            state_path = self._get_state_path()
            if not os.path.exists(state_path):
                return
            try:
                with open(state_path) as f:
                    state = json.load(f)
            except (json.JSONDecodeError, OSError) as _corrupt:
                # [plan v10 §14.3.7] le .bak last-good (écrit AVANT chaque
                # overwrite §4.1) n'était JAMAIS tenté au chargement : une
                # corruption du fichier principal persistait jusqu'au
                # prochain save réussi. Fallback last-good maintenant.
                bak = state_path + ".bak"
                logger.warning("[vpn] state corrupt (%s) — retry last-good %s", _corrupt, bak)
                with open(bak) as f:
                    state = json.load(f)
            self._ip_history = state.get("ip_history", [])
            self._total_switches = state.get("total_switches", 0)
            # Restore identity index with clamp (config may have shrunk)
            self._identity_index = state.get("identity_index", 0) % len(self._identity_profiles)
            # Restore circuit breaker state ([20]): an open breaker survives a
            # restart. get_status() saves failures/state but no opened_at, so
            # a restored open breaker goes half-open immediately — intended
            # (a reboot is a natural recovery attempt).
            cb = state.get("circuit_breaker")
            if isinstance(cb, dict):
                self._circuit_breaker._servers = {
                    k: {
                        "failures": v.get("failures", 0),
                        "opened_at": v.get("opened_at", 0),
                        "state": v.get("state", "closed"),
                    }
                    for k, v in cb.items()
                    if isinstance(v, dict)
                }
            # Restore the last known IP so a fresh start doesn't show "unknown"
            self._current_ip = state.get("current_ip") or self._current_ip
            # Fail-open: a persisted country is only a hint — the next pin
            # advances the cursor anyway, and an empty/unknown value falls
            # back to None (no country labeled until the next pin).
            # Normalized [incident 17/08]: a stale "Czechia"/"United_Kingdom"
            # persisted before the name fix must not label the dashboard or
            # skew the nxt == _current_country comparison.
            restored_country = state.get("current_country")
            # [2026-11-03 any-country] With country rotation ON, the persisted
            # country is only the LAST pin, not the live egress. Restoring it
            # blindly is what kept the dashboard on Angola/Afghanistan/Guyana
            # after server_countries had already changed. The next rotation
            # re-pins and re-derives the label; until then None is honest.
            if (
                isinstance(restored_country, str)
                and restored_country
                and not self._country_rotation
            ):
                self._current_country = _normalize_country(restored_country)
            else:
                self._current_country = None
            # [plan 18/08] Restore the hostname blacklist; prune entries whose
            # 24 h window has passed (wall-clock epoch, monotonic-independent).
            now = time.time()
            self._failed_hosts = {
                k: v
                for k, v in state.get("failed_hosts", {}).items()
                if isinstance(v, dict) and v.get("bad_until", 0) > now
            }
            # [plan 18/08 §3b] Restore the stack selection (auto default) and
            # the flip journal. Restoring the selection across restarts is
            # what makes the GUI choice persistent without touching .env;
            # effective stays as computed at init (WG if keys present else
            # OV) — the watchdog reconciles auto at the next tick.
            restored_stack = state.get("stack")
            _restored_manual = bool(state.get("stack_manual", False))
            if restored_stack in ("auto", "wireguard", "openvpn"):
                # Choix manuel per-station explicite (stack_manual=True) :
                # on le restaure même sous config auto. Les anciens états
                # sans drapeau restent ignorés (un flip one-off ne doit pas
                # verrouiller la station pour toujours).
                if self._stack == "auto" and restored_stack != "auto":
                    if _restored_manual and (restored_stack != "wireguard" or self._wg_key_present()):
                        self._stack = restored_stack
                        self._stack_manual = True
                        self._stack_effective = restored_stack
                        logger.info(
                            "[vpn] state stack %s restored (manual, effective %s)",
                            restored_stack,
                            self._stack_effective,
                        )
                    else:
                        logger.info(
                            "[vpn] state stack %s ignored — config is auto (legacy or key missing, effective %s)",
                            restored_stack,
                            self._stack_effective,
                        )
                else:
                    self._stack = restored_stack
                    self._stack_manual = _restored_manual if restored_stack != "auto" else False
            # [audit 2026-09-09] stack_effective restaurée (flotte mixte auto) :
            # _stack reste "auto" (le mode choisi) mais l'EFFECTIVE — posée par
            # apply_mixed_slot() au boot précédent ou par un flip auto — est
            # rejouée telle quelle, SANS toucher au .env. Le reconcile boot
            # (reconcile_orphan_containers) la CONFIRME contre le conteneur
            # réel (voir règle keep) : mémoire + réalité concordantes ⇒ le
            # .env stale ne peut plus faire rm -f un tunnel sain.
            _restored_eff = state.get("stack_effective")
            if (
                self._stack == "auto"
                and _restored_eff in ("wireguard", "openvpn")
                and getattr(self, "_stack_effective", None) != _restored_eff
            ):
                logger.info(
                    "[vpn] state stack_effective %s restored (init said %s)",
                    _restored_eff,
                    getattr(self, "_stack_effective", None),
                )
                self._stack_effective = _restored_eff
            # OV protocol/port persistence (udp/tcp + 1194/443/8443)
            _rp = state.get("ovpn_protocol")
            if _rp in ("udp", "tcp"):
                self._ovpn_protocol = _rp
            _rpe = state.get("ovpn_protocol_effective")
            if _rpe in ("udp", "tcp"):
                self._ovpn_protocol_effective = _rpe
            _rpep = state.get("ovpn_endpoint_port")
            if _rpep in ("1194", "443", "8443", 1194, 443, 8443):
                self._ovpn_endpoint_port = str(_rpep)
            _rpepe = state.get("ovpn_endpoint_port_effective")
            if _rpepe in ("1194", "443", "8443", 1194, 443, 8443):
                self._ovpn_endpoint_port_effective = str(_rpepe)
            # hetero-boot flag
            _rhetero = state.get("auto_hetero_boot")
            if isinstance(_rhetero, bool):
                self._auto_hetero_boot = _rhetero
            restored_flips = state.get("flips")
            if isinstance(restored_flips, list):
                self._flips = [f for f in restored_flips if isinstance(f, dict)][-20:]
            # [P2] dernier bon serveur + reprise du park/retry (durées
            # relatives : les timestamps monotonic ne survivent pas au boot).
            _lg = state.get("last_good")
            if isinstance(_lg, dict):
                self._last_good_country = _lg.get("country") or self._last_good_country
                self._last_good_host = _lg.get("host") or self._last_good_host
                self._last_good_ip = _lg.get("ip") or self._last_good_ip
                try:
                    self._last_good_at = float(_lg.get("at", 0.0) or 0.0)
                except (TypeError, ValueError):
                    self._last_good_at = 0.0
                self._repair_state.mark_last_good(
                    country=self._last_good_country,
                    host=self._last_good_host,
                    ip=self._last_good_ip,
                    now=self._now_fn(),
                )
            _rs = state.get("repair_state")
            if isinstance(_rs, dict):
                try:
                    self._repair_state.attempt = max(0, int(_rs.get("attempt", 0) or 0))
                    _park_rem = max(0.0, float(_rs.get("parked_remaining_s", 0.0) or 0.0))
                    _retry_rem = max(0.0, float(_rs.get("next_retry_in_s", 0.0) or 0.0))
                    if _park_rem > 0:
                        self._repair_state.parked_until = self._now_fn() + min(
                            _park_rem, float(self._repair_policy.park_s)
                        )
                        self._auth_park_until = self._repair_state.parked_until
                    if _retry_rem > 0:
                        self._repair_state.next_retry_at = self._now_fn() + min(_retry_rem, 3600.0)
                    self._repair_state.last_error = _rs.get("last_error")
                    self._repair_state.repair_successes = max(
                        0, int(_rs.get("repair_successes", 0) or 0)
                    )
                    self._repair_state.repair_failures = max(
                        0, int(_rs.get("repair_failures", 0) or 0)
                    )
                    self._repair_state.action_required = bool(_rs.get("action_required", False))
                except (TypeError, ValueError):
                    pass
            logger.info(
                "[vpn] state loaded: %d IPs in history, %d total switches",
                len(self._ip_history),
                self._total_switches,
            )
        except Exception as e:
            logger.debug("[vpn] failed to load state: %s", e)


# ── Boot reconcile — orphan / stale-stack container cleanup (plan 18/08 §2.2) ──


def _docker_cli(args: list[str], timeout: int = 30, env: dict | None = None) -> subprocess.CompletedProcess:
    """Blocking docker CLI call WITHOUT the rotation funnel.

    Boot-time only (reconcile_orphan_containers runs before any rotation
    exists), so there is no rotation-op accounting — a plain subprocess.run
    with the same flags as VPNManager._docker_run. RuntimeError on a missing
    docker CLI, same contract as the manager's helper.
    """
    try:
        return subprocess.run(
            ["docker", *args],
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


async def reconcile_orphan_containers(managers: list, runner=None) -> list[str]:
    """[plan 18/08 §2.2] Remove fleet containers the boot must not keep.

    A crash (or a stack flip that died mid-way) leaves docker containers
    that do not match the manager registry: either a station retired by a
    downscale that never got its ``docker rm -f``, or a container booted on
    the stale stack (the 19/08 case) that survives into the new process.
    Called in lifespan BEFORE the start() gather, so the fleet comes up
    exactly as configured; start() then creates/repairs what is missing.

    Rules (fail-soft — a docker error is logged, never raised, so a broken
    docker daemon cannot block boot):
      * enumerate ``docker ps -a`` filtered on the fleet prefix (anchored
        name regex ^/opencode-vpn: excludes opencode-proxy and the
        opencode-wg-test canary, which do not share the prefix);
      * a name outside {m._docker_container for m in managers} is an orphan
        → ``docker rm -f`` (named volumes survive: rm without -v);
      * an expected name whose container runs VPN_TYPE != that station's
        _stack_effective is a stale-stack survivor → removed too (start()
        recreates it on the right stack — no wait for the watchdog);
      * "No such container" from rm is success (a compose teardown raced
        the boot — nothing to remove).

    ``runner`` is an injectable async callable (args, timeout, env) ->
    CompletedProcess for offline tests; the default is the module-level
    _docker_cli via asyncio.to_thread (no funnel — boot time).

    Returns the list of removed container names.
    """
    if not managers:
        return []
    run = runner or _default_docker_runner
    expected = {m._docker_container for m in managers}
    removed: list[str] = []

    async def _rm(name: str) -> None:
        try:
            res = await run(["rm", "-f", name], 30, None)
        except (RuntimeError, subprocess.SubprocessError) as e:
            logger.warning("[vpn] boot reconcile: rm %s failed — %s", name, e)
            return
        if res.returncode != 0 and "No such container" not in (res.stderr or ""):
            logger.warning(
                "[vpn] boot reconcile: rm %s failed rc=%d: %s",
                name,
                res.returncode,
                res.stderr.strip(),
            )

    try:
        result = await run(["ps", "-a", "--filter", "name=^/opencode-vpn", "--format", "{{.Names}}"], 30, None)
    except (RuntimeError, subprocess.SubprocessError) as e:
        logger.warning("[vpn] boot reconcile: ps failed — %s", e)
        return []
    if result.returncode != 0:
        logger.warning("[vpn] boot reconcile: ps failed rc=%d: %s", result.returncode, result.stderr.strip())
        return []
    names = [ln.strip() for ln in result.stdout.splitlines() if ln.strip()]
    by_name = {m._docker_container: m for m in managers}

    for name in names:
        # inspect une seule fois : sert à la grâce ET au check de stack
        try:
            insp = await run(["inspect", name], 15, None)
        except (RuntimeError, subprocess.SubprocessError):
            insp = None
        info = None
        if insp is not None and insp.returncode == 0:
            try:
                info = json.loads(insp.stdout)[0]
            except (json.JSONDecodeError, IndexError, KeyError):
                info = None  # payload vide/malformé : traité comme inconnu

        # [plan v10 incident 25/08 matin] PÉRIODE DE GRÂCE : un conteneur
        # démarré depuis <120 s n'est JAMAIS un orphelin — les courses
        # (watchdog qui recrée vs reconcile qui purge) supprimaient des
        # stations fraîchement recréées, en boucle. Garde effective :
        # tout conteneur VIVANT absent du registre est conservé (plus bas).
        # [P6] le calcul mort `age_sec` (jamais lu) est supprimé.

        m = by_name.get(name)
        if name not in expected:
            # [incident 25/08 v2] conteneur VIVANT absent du registre = course
            # probable (watchdog qui recrée vs lifespan qui purge) → JAMAIS
            # supprimé tant qu'il tourne. Seuls les conteneurs arrêtés sortis
            # du registre sont purgés (vrais restes de downscale).
            running = bool((info or {}).get("State", {}).get("Running"))
            if running:
                logger.warning(
                    "[vpn] boot reconcile: %s running mais absent du registre — conservé (course probable)",
                    name,
                )
                continue
            removed.append(name)
            await _rm(name)
            continue
        if m is None:
            continue
        vpn_type = _env_value_from_inspect(info or {}, "VPN_TYPE")
        # [011] Ne jamais détruire une station vivante au boot sur simple
        # divergence de stack : le reconcile desired-state la recréera une
        # seule fois si nécessaire. Sans cette garde, une flotte dont le
        # .env/mémoire divergent était rm -f toutes les ~10 min.
        _running = bool((info or {}).get("State", {}).get("Running"))
        if _running and vpn_type in ("openvpn", "wireguard"):
            logger.warning(
                "[vpn] boot reconcile: %s running stack=%s — conservé "
                "(station vivante, reconcile non destructif)",
                name,
                vpn_type,
            )
            continue
        # [plan v10 §14.1.1] stack attendue = .env PERSISTÉ par station, pas
        # l'heuristique fichier-clé recalculée au boot : une flotte basculée
        # OpenVPN avec wireguard.env encore présent voyait tous ses tunnels
        # sains rm -f puis recréés WG à chaque reboot.
        try:
            _env_path = os.path.join(os.path.dirname(m._compose_file_path()), ".env")
            expected_stack = _stack_from_env_file(_env_path, m._station)
        except Exception:
            expected_stack = None
        if expected_stack is None:
            expected_stack = m._stack_effective or "openvpn"  # fallback historique
        # [audit 2026-09-09] règle keep mémoire+réalité : la mémoire
        # (m._stack_effective, restaurée depuis vpn_state{n}.json ET rejouée
        # par apply_mixed_slot()) DEVANCE le .env quand le conteneur RÉEL la
        # confirme. Le .env est un cache d'intention que les flips auto
        # per-station / cascades ne re-sync pas toujours : sans cette règle,
        # chaque reboot faisait rm -f de tunnels SAINS (s1 09:17, s3 09:49).
        # Consensus à 2 voix sur 3 (mémoire + inspect vs fichier) : on garde
        # le conteneur, et on re-sync le .env plus tard via _apply_stack.
        _mem_eff = getattr(m, "_stack_effective", None)
        if (
            vpn_type is not None
            and _mem_eff in ("wireguard", "openvpn")
            and vpn_type == _mem_eff
            and vpn_type != expected_stack
        ):
            logger.info(
                "[vpn] boot reconcile: %s stack=%s == mémoire (≠ .env=%s) — conservé (fichier stale, pas de rm)",
                name,
                vpn_type,
                expected_stack,
            )
            continue
        if vpn_type is not None and vpn_type != expected_stack:
            logger.warning(
                "[vpn] boot reconcile: %s stack=%s != attendu=%s (source .env) -> rm",
                name,
                vpn_type,
                expected_stack,
            )
            removed.append(name)
            await _rm(name)
    if removed:
        logger.warning("[vpn] boot reconcile removed %d container(s): %s", len(removed), ", ".join(removed))
    return removed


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
