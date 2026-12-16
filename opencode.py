"""
Claude Code Proxy → opencode.ai
Convert Anthropic /v1/messages ↔ OpenAI chat/completions
"""

import asyncio
import contextlib
import contextvars
import copy
import datetime
import email.utils
import hmac
import ipaddress
import itertools
import json
import logging
import os
import random
import re
import re as _re_norm
import socket
import sqlite3
import threading
import time
import traceback
import urllib.parse
from collections import OrderedDict, deque
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Annotated, Any

from app.protocol.chat_wire import _reorder_client_body
from app.protocol.sse_wire import (
    _iter_sse_data,
    _sse,
    _stream_has_yielded,  # noqa: F401
    _terminate_after_started,  # noqa: F401
)
from app.protocol.sse_wire import (
    _normalize_chat_reasoning_chunk as _normalize_chat_reasoning_chunk,
)
from core.testing import under_test
from free import station_evidence as _station_evidence

# [021 T008/T009] Capture de crash : faulthandler + excepthook vers
# logs/app-crash.log. L'app tourne souvent sous pythonw, sans console.
try:
    from observability.crashguard import install as _install_crash_guard

    _install_crash_guard()
except Exception:
    pass

_APP_STARTED_AT = time.time()
_CLIENT_429_TOTAL = 0
_CLIENT_429_BY_REASON: dict[str, int] = {}


def _client_429_reason() -> str:
    """Pourquoi le client reçoit un 429 (022 T009).

    ``reserve_empty`` : aucune IP de réserve **liée à une station** ; des
    entrées peuvent exister en base sans être servables.
    ``all_fallbacks_dead`` : réserve vide et aucun endpoint WARP/proxy utilisable.
    ``upstream_429`` : une IP réservée est servie, mais l'amont a refusé.
    """

    reserved: set[str] = set()
    try:
        from free.client_reserve import reserved_ips

        reserved = reserved_ips()
    except Exception:
        reserved = set()
    bound = False
    if reserved:
        try:
            import shared_state

            pool = getattr(shared_state, "free_ip_pool", None)
            usable_fn = getattr(pool, "_station_usable", None)
            for station in getattr(shared_state, "vpn_managers", None) or []:
                ip = str(getattr(station, "current_ip", "") or "")
                if not ip or ip not in reserved:
                    continue
                if callable(usable_fn):
                    try:
                        if not usable_fn(station, exclude_approaching=False):
                            continue
                    except Exception:
                        pass
                bound = True
                break
        except Exception:
            bound = False
    if bound:
        return "upstream_429"
    try:
        import shared_state

        pool = getattr(shared_state, "free_ip_pool", None)
        endpoints = list(getattr(pool, "_socks5_eps", None) or [])
        # `Socks5Endpoint` n'expose `client_usable` que via ``get_status()`` ;
        # l'attribut n'existe pas sur l'objet. On interroge donc la méthode du
        # pool (sinon : toujours « all_fallbacks_dead » alors que WARP répond).
        client_usable_fn = getattr(pool, "_socks5_client_usable", None)
        for ep in endpoints:
            ok = False
            if callable(client_usable_fn):
                try:
                    ok = bool(client_usable_fn(ep))
                except Exception:
                    ok = False
            if not ok:
                try:
                    ok = bool(getattr(ep, "client_usable", False))
                except Exception:
                    ok = False
            if ok:
                return "reserve_empty"
    except Exception:
        pass
    return "all_fallbacks_dead"


def _count_client_429(reason: str = "") -> None:
    """Compteur des 429 quota réellement renvoyés au client (022 T010)."""
    global _CLIENT_429_TOTAL
    _CLIENT_429_TOTAL += 1
    label = str(reason or "unknown")
    _CLIENT_429_BY_REASON[label] = _CLIENT_429_BY_REASON.get(label, 0) + 1

# [Phase 3b-1 boot] httpx DIFFÉRÉ (~81 ms mesurés sur import → listen, dont
# ~63 ms dans httpx/__init__.py:15 qui importe `._main` → rich + click +
# pygments pour la seule commande CLI `httpx`). Le proxy `LazyModule` garde
# toute la syntaxe `httpx.X` (annotations quotées plus bas, construits dans les
# fabriques, `except httpx.ReadError` inchangés) et ne charge httpx qu'à la
# première requête amont. Cf. core/lazy.py.
if TYPE_CHECKING:
    import httpx
else:
    from core.lazy import LazyModule

    httpx = LazyModule("httpx")

# [Plan perf-fiabilité Lot 1, décision 2026-09-06] FAIL FAST : orjson est
# épinglé en dur (requirements.txt:19 orjson==3.11.7) — import direct, crash
# net au boot si absent. Un fallback silencieux sur stdlib json rendrait le
# proxy 5-10x plus lent sans aucun signal.
import orjson as _orjson  # type: ignore  # noqa: E402
from fastapi import FastAPI, Query, Request, Response  # noqa: E402
from fastapi.responses import JSONResponse, StreamingResponse  # noqa: E402

import config.live_models as _cfg_live  # noqa: E402
import config.settings as _cfg_settings  # noqa: E402
from config import (  # noqa: E402
    API_BASE_FREE,
    API_KEY,
    API_KEY_ROUTING,
    API_KEYS,
    CUSTOM_ROUTES,
    DEBUG,
    DISABLE_MAPPING,
    FREE_MODEL_MAP,
    HOST,
    IP_ROTATION,
    MODELS,
    PORT,
    PROXY,
    ROUTES,
    get_model_config,
    get_server_compaction,
    maybe_reload_custom_routes,
    yaml_get,
)
from config.free_policy import is_free_subject as _is_free_subject  # noqa: E402
from config.model_tier import classify_model as _classify_model_tier  # noqa: E402
from config.model_tier import classify_route_alias as _classify_route_alias  # noqa: E402
from config.model_tier import tier_counts as _tier_counts  # noqa: E402

# P2 geo: dynamic GEO_ENABLED via settings (hot-reload), base resolver alias

try:
    from vpn.manager import _normalize_country as _vpn_normalize_country
except ImportError:

    def _vpn_normalize_country(n: str) -> str:  # type: ignore[misc]
        # fallback never invents beyond title() ; signature alignée sur
        # vpn_manager._normalize_country(name: str) -> str.
        return n.strip().replace("_", " ").strip().title()


try:
    # n'existe pas (encore) dans vpn_manager : le fallback local plus bas
    # (PROXY_FALLBACK) est le chemin réellement actif.
    from vpn.manager import get_socks5_proxy_url  # type: ignore[attr-defined]
except ImportError:
    try:
        from config import PROXY as _PROXY_FALLBACK
    except ImportError:
        _PROXY_FALLBACK = ""

    def get_socks5_proxy_url() -> str:
        return _PROXY_FALLBACK


# ── Web search/fetch shared primitives (v3.3) ──
_DDG_CACHE: OrderedDict = OrderedDict()  # kstr -> (expiry, formatted)
_DDG_LOCKS: dict[str, asyncio.Lock] = {}
_DDG_SEM = asyncio.Semaphore(3)
FETCH_SEM = asyncio.Semaphore(5)
# [P2-12] cache + singleflight du fetch (même pattern que DDG).
_FETCH_CACHE: OrderedDict = OrderedDict()  # kstr -> (expiry, extracted)
_FETCH_LOCKS: dict[str, asyncio.Lock] = {}
_BLOCKED_NETS = [
    ipaddress.ip_network(c)
    for c in (
        "0.0.0.0/8",
        "169.254.0.0/16",
        "100.64.0.0/10",
        "192.0.2.0/24",
        "198.51.100.0/24",
        "203.0.113.0/24",
        "224.0.0.0/4",
        "::/128",
        "::1/128",
        "fe80::/10",
        "fc00::/7",
        "ff00::/8",
    )
]


# ── API key routing ──
# F-H3: threading.Lock kept (sync+async mix avoids asyncio.Lock deadlock from sync thread).
# itertools.cycle replaced by atomic index modulo under lock — no async-unsafe cycle.
_key_cycle_keys: list[str] = []
_key_cycle_index: int = 0
_key_failover_index = 0
_key_cycle_lock = threading.Lock()  # protects _key_cycle_keys/_key_cycle_index


# [Phase 5 refonte] Sélection + pauser extraits vers core/keys.py (pur, DI :
# état passé en paramètres, retourné mis à jour). L'état reste possédé ICI
# (API_KEYS, _key_pauser, _key_failover_index… rebind par tests) ; les
# wrappers ci-dessous lisent les globaux À L'APPEL.
from core import keys as _keys_mod  # noqa: E402
from core.keys import AllKeysPausedError  # noqa: E402


def get_next_api_key(model_id: str = "") -> dict:
    global _key_cycle_keys, _key_failover_index, _key_cycle_index
    if not model_id:
        # [audit 2026-10-30] Model-scoped pauses: the request's model is set
        # by _mark_requested_model() before key selection in every handler.
        try:
            model_id = str(_current_requested_model.get() or _current_actual_model.get() or "")
        except Exception:
            model_id = ""
    key, _key_failover_index, _key_cycle_keys, _key_cycle_index = _keys_mod.select_next_key(
        api_keys=API_KEYS,
        env_key=API_KEY,
        routing=API_KEY_ROUTING,
        pauser=_key_pauser,
        failover_index=_key_failover_index,
        cycle_keys=_key_cycle_keys,
        cycle_index=_key_cycle_index,
        cycle_lock=_key_cycle_lock,
        debug_fn=_debug,
        model=model_id,
    )
    return key


def _find_alternative_key(failed_key: str, model: str = "") -> dict | None:
    """Return the first enabled, non-paused key different from failed_key, or None."""
    return _keys_mod.find_alternative_key(API_KEYS, _key_pauser, failed_key, _debug, model=model)


_key_alias_cache: dict[str, str] = {}
# [P1 perf] mémo {api_key → prefix} : SHA-256 par appel × plusieurs appels/req
# (is_paused/best_available/remaining) — invalidé quand le jeu de clés change.
_key_prefix_cache: dict[str, str] = {}
_KEY_PREFIX_CACHE_MAX = 4096


def _rebuild_key_cache():
    """Rebuild the API key → alias lookup dict."""
    global _key_alias_cache
    _key_alias_cache = _keys_mod.build_alias_cache(API_KEYS)
    _key_prefix_cache.clear()


def _set_api_key_routing(value: str) -> None:
    """Met à jour API_KEY_ROUTING à chaud (ex-mutation directe depuis le dashboard)."""
    global API_KEY_ROUTING
    API_KEY_ROUTING = str(value)


def _alias_for_key(api_key: str) -> str:
    """Look up the alias for a given API key. O(1) via dict cache."""
    return _key_alias_cache.get(api_key, "")


def _has_usable_paid_key() -> bool:
    """True iff ≥1 enabled, non-paused paid key exists (API_KEYS or .env).

    [Étape 2A — A1/A2] Garde no-valid-keys : toute jambe paid est condamnée
    au 401/403 sans clé utilisable. Chemin de chargement (config/settings.py
    load_api_keys) : api_keys.json → YAML → single-key .env → []. Le .env
    vide (API_KEY == "") ne compte PAS comme clé utilisable — un Bearer vide
    produit un 401 upstream systématique.
    """
    return _keys_mod.has_usable_paid_key(API_KEYS, API_KEY, _key_pauser)


# ── Key pause tracker ─────────────────────────────────────────


# [plan v10 §14.1.15] même condition HTTP = même durée, stream ou non :
# 401 = clé temporairement indisponible (quota) — 1h des deux côtés.
# [PLAN-corrections-429 P9] rendu configurable via config.yaml:key_pause.key_pause_401_sec.
KEY_PAUSE_401_SEC = float(yaml_get("key_pause", "key_pause_401_sec", 3600.0))


# [Phase 5 refonte] Classe extraite vers core/keys.py (pur, DI).
# Sous-classe SEAM : max_pause depuis config.yaml + dict mémo partagé ;
# alias/debug/log via LAMBDAS résolues À L'APPEL — ces globaux hôtes sont
# définis APRÈS cette classe dans le module (un binding direct lèverait
# NameError à l'instanciation du singleton ci-dessous) et patchés par tests
# (ex. monkeypatch _debug). Construction directe oc._KeyPauser(...) :
# max_pause explicite ou défaut yaml, même comportement.
from core.keys import KeyPauser as _KeyPauserBase  # noqa: E402


class _KeyPauser(_KeyPauserBase):
    _PAUSED_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "paused_keys.yaml")

    def __init__(self, max_pause: float | None = None):
        super().__init__(
            max_pause if max_pause is not None else float(yaml_get("key_pause", "max_pause", 600)),
            prefix_cache=_key_prefix_cache,
            prefix_cache_max=_KEY_PREFIX_CACHE_MAX,
            alias_fn=lambda key: _alias_for_key(key),
            debug_fn=lambda *a, **k: _debug(*a, **k),
            log_fn=lambda *a, **k: _log(*a, **k),
        )


_key_pauser = _KeyPauser()


def on_workspace_recovered(workspace_id: str):
    """Called by quota fetcher when a workspace returns to healthy status.

    Unpauses the API key associated with this workspace so it can be reused.
    """
    for k in API_KEYS:
        if k.get("go_workspace_id") == workspace_id:
            _key_pauser.unpause_if_paused(k.get("api_key", ""))
            break


async def _pause_key_for_quota_reset(api_key: str):
    """On 429, fetch fresh quotas for this key's workspace and pause until reset.

    Finds which rolling quota is at 100%, calculates the exact reset time,
    and pauses the key for that duration. The key auto-re-enables at reset.
    """
    _record_global_429()
    try:
        # [plan-perf Lot 0/2] fetch quotas via le helper dédié : compteur
        # /metrics (proxy_misc_total{name="fetch_quotas_429"}) + cache court
        # 30 s anti-burst par workspace.

        # Find workspace for this key
        ws_entry = None
        for k in API_KEYS:
            if k.get("api_key") == api_key and k.get("go_workspace_id") and k.get("go_auth_cookie"):
                ws_entry = k
                break
        if not ws_entry:
            # [audit 2026-10-30] No workspace metadata must NOT mean "no
            # pause": the old early return skipped the default pause below,
            # so a key without go_workspace_id/go_auth_cookie was re-selected
            # on every round-robin and re-429ed forever.
            _default_pause = float(yaml_get("key_pause", "default_pause", 60))
            _key_pauser.pause_key(api_key, _default_pause, "429 (no workspace configured)")
            return

        wid = ws_entry["go_workspace_id"]
        cookie = ws_entry["go_auth_cookie"]
        _bump_fetch_quotas_429()
        quotas = await _fetch_quotas_429_cached(wid, cookie)

        # Find which quota window is exhausted — prefer rolling (5h window)
        for window in ("rolling", "weekly", "monthly"):
            q = quotas.get(window, {})
            usage = q.get("usage_percent", 0)
            reset_sec = q.get("reset_in_sec", 0)
            if usage >= 95 and reset_sec > 0:
                alias = _alias_for_key(api_key)
                # [audit 2026-10-30] pause_key(quota_based=True) caps the pause
                # at max_pause; the message must announce the EFFECTIVE
                # re-enable time, not the upstream reset hours later.
                try:
                    _cap = float(_key_pauser._max_pause)
                except Exception:
                    _cap = float(reset_sec)
                effective_pause = min(float(reset_sec), _cap)
                re_enable_at = time.time() + effective_pause
                re_enable_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(re_enable_at))
                _cap_note = " (cap max_pause)" if effective_pause < float(reset_sec) else ""
                _key_pauser.pause_key(
                    api_key,
                    reset_sec,
                    f"quota {window} {usage:.0f}% → réactivation {re_enable_str}{_cap_note}",
                    quota_based=True,
                )
                _log(
                    f"  QUOTA {window.upper()} AT {usage:.0f}% — key {alias} paused until "
                    f"{re_enable_str} (in {effective_pause:.0f}s{_cap_note})"
                )
                return

        # No quota at 100% — use default pause
        _default_pause = float(yaml_get("key_pause", "default_pause", 60))
        _key_pauser.pause_key(api_key, _default_pause, "429 (no quota at 100%)")
    except Exception as e:
        _debug(f"  [quota] failed to fetch quotas for 429 pause: {e}")
        # Fallback to default pause
        _default_pause = float(yaml_get("key_pause", "default_pause", 60))
        _key_pauser.pause_key(api_key, _default_pause, "429 (quota fetch failed)")


def _key_from_headers(headers: dict | None, protocol: str) -> str:
    """Extract the API key from request headers."""
    if not headers:
        return ""
    if protocol == "anthropic":
        return headers.get("x-api-key", "")
    return headers.get("Authorization", "").replace("Bearer ", "")


def _get_auth_headers(protocol: str, entry: dict | None = None) -> dict:
    if entry is None:
        entry = get_next_api_key()
    ak = entry.get("api_key", API_KEY)
    if protocol == "anthropic":
        return {
            "x-api-key": ak,
            "Content-Type": "application/json",
            "anthropic-version": "2023-06-01",
            # Parité client officiel (provider.ts, loader anthropic) : thinking
            # intercalé + tool-streaming grain fin. Sans lui, l'amont dégrade.
            "anthropic-beta": _ANTHROPIC_BETA,
        }
    return {"Authorization": f"Bearer {ak}", "Content-Type": "application/json"}


# Parité client officiel (packages/opencode/src/provider/provider.ts, custom
# loader `anthropic`) — exigé pour le thinking intercalé et le tool-streaming
# grain fin sur la jambe Anthropic.
_ANTHROPIC_BETA = "interleaved-thinking-2025-05-14,fine-grained-tool-streaming-2025-05-14"
# Parité OpenCodeClient (anthropicBlockBinding) : le SDK patché ajoute ce beta
# dès que `thinking.blockBinding` est posé — sans lui l'amont rejette le champ.
# [C2 — alignement client officiel] La forme est DATÉE, exactement comme le client
# l'émet (`@ai-sdk%2Fanthropic@3.0.111.patch:133`) : la forme nue
# `thinking-binding-controls` n'est pas un nom de beta reconnu, et un amont
# strict y répond 400. Si un modèle ancien exigeait la forme nue, elle s'ajoute
# via l'union de `_ensure_anthropic_beta` (client betas / header entrant) — pas
# par cette constante.
_ANTHROPIC_BINDING_BETA = "thinking-binding-controls-2026-08-01"
# Parité client officiel (`anthropic-messages.ts:requiredBetaHeaders`) : le beta
# compact est ajouté dès qu'un corps porte `context_management.edits` ou replay
# un bloc `compaction`, même si le client a oublié de le demander.
_ANTHROPIC_COMPACT_BETA = "compact-2026-01-12"


def _body_has_thinking_block_binding(body) -> bool:
    """True si un corps Anthropic porte `thinking.blockBinding` (5.1+)."""
    try:
        if not isinstance(body, dict):
            return False
        _th = body.get("thinking")
        return isinstance(_th, dict) and isinstance(_th.get("blockBinding"), dict)
    except Exception:
        return False


def _body_requests_compact_beta(body) -> bool:
    """True si le corps demande/rejoue un compactage Anthropic natif."""
    try:
        if not isinstance(body, dict):
            return False
        cm = body.get("context_management")
        if isinstance(cm, dict):
            edits = cm.get("edits")
            if isinstance(edits, list):
                for edit in edits:
                    if isinstance(edit, dict) and "compact" in str(edit.get("type", "")).lower():
                        return True
        for key in ("messages", "input"):
            seq = body.get(key)
            if not isinstance(seq, list):
                continue
            for message in seq:
                if not isinstance(message, dict):
                    continue
                content = message.get("content")
                if isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict) and str(block.get("type", "")).lower() == "compaction":
                            return True
        return False
    except Exception:
        return False


def _ensure_anthropic_beta(headers: dict, body=None) -> dict:
    """Setdefault `anthropic-beta` sur des headers de jambe Anthropic.

    Couvre les reconstructions manuelles de failover (qui ne passent pas par
    `_get_auth_headers`) et le tunnel geo. Idempotent, ne touche jamais la clé.

    Union avec les bêtas demandées par le CLIENT (capturées par
    `_capture_client_anthropic_betas` à l'entrée des handlers) : le défaut
    proxy (= client officiel : interleaved-thinking + fine-grained-tool-
    streaming) est toujours présent, les bêtas du harness s'y ajoutent
    (dédupliquées). `anthropic-version` : valeur client prioritaire si fournie.

    `body` (optionnel, corps Anthropic) : si `thinking.blockBinding` est posé
    (parité 5.1+), le beta `thinking-binding-controls-2026-08-01` est ajouté —
    sans lui l'amont rejette le champ en 400. La forme est DATÉE (C2), comme chez
    le client officiel.
    """
    try:
        if not isinstance(headers, dict):
            return headers
        try:
            _client_betas = _current_client_anthropic_betas.get() or {}
        except Exception:
            _client_betas = {}
        _beta_key = next((k for k in headers if str(k).lower() == "anthropic-beta"), "anthropic-beta")
        _merged: list = []
        _extra: list[str] = []
        if _body_has_thinking_block_binding(body):
            _extra.append(_ANTHROPIC_BINDING_BETA)
        if _body_requests_compact_beta(body):
            _extra.append(_ANTHROPIC_COMPACT_BETA)
        _extra_betas = tuple(_extra)
        for _src in (
            str(headers.get(_beta_key, "")),
            _ANTHROPIC_BETA,
            "".join(_extra_betas),
            str((_client_betas or {}).get("anthropic-beta", "")),
        ):
            for _b in [x.strip() for x in _src.split(",") if x.strip()]:
                if _b not in _merged:
                    _merged.append(_b)
        headers = dict(headers)
        headers[_beta_key] = ",".join(_merged)
        try:
            _cv = str((_client_betas or {}).get("anthropic-version", "") or "").strip()
        except Exception:
            _cv = ""
        if _cv:
            _ver_key = next((k for k in headers if str(k).lower() == "anthropic-version"), "anthropic-version")
            headers[_ver_key] = _cv
        return headers
    except Exception:
        return headers


# ── Boot instrumentation (Phase 0 — chantier vitesse boot) ──
# T0 pris le plus tôt possible après les imports stdlib : tous les jalons
# boot sont mesurés en relatif ([boot+X.Xs]) dans debug.log.
# [025 T027] Horloge et jalon boot partagés (observability.boot, neutre) :
# gui/tray n'importe plus opencode pour log_boot_phase.
from observability.boot import BOOT_T0 as BOOT_T0  # noqa: E402
from observability.boot import log_boot_phase as log_boot_phase  # noqa: E402

# ── Options de démarrage (Phase 6 + 9) ──
# Posées par __main__ après argparse, AVANT la création de ServerManager.
# Valeurs par défaut = comportement historique complet (aucune surprise pour
# un lancement `python opencode.py` sans argument).
#   * BOOT_OPTS["no_docker"] : sonde Docker Desktop jamais lancée au boot ;
#   * BOOT_OPTS["no_vpn"]    : flotte VPN non bootée (proxy « direct only ») ;
#   * BOOT_OPTS["ready_timeout"] : budget d'attente des gates de fond, exposé
#     dans /readyz (0 = pas de budget, comportement historique).
BOOT_OPTS: dict[str, Any] = {
    "no_docker": False,
    "no_vpn": False,
    "ready_timeout": 0.0,
}

# [Phase 9] « prod » = runtime sans GUI ni DEBUG : access log uvicorn coupé,
# log level warning, en-tête serveur masqué. Recalculé par __main__ si
# --no-gui est demandé. Reste False pour tout import de module (tests,
# gunicorn) → comportement inchangé hors lancement direct.
_PROD_RUNTIME = False




# tiktoken — LAZY singleton (Phase 3) : get_encoding("cl100k_base") coûte
# 1-2 s à froid (chargement BPE) et tournait 2x à l'import (ici +
# app/protocol/mapping.py). Désormais résolu au 1er comptage ou en warmup
# fond ; jamais sur le chemin import → listen.
_encoding: Any = None
_encoding_lock = threading.Lock()


def _get_encoding() -> Any:
    """Retourne l'encoding cl100k_base, chargé paresseusement (thread-safe)."""
    global _encoding
    if _encoding is None:
        with _encoding_lock:
            if _encoding is None:
                try:
                    import tiktoken

                    _encoding = tiktoken.get_encoding("cl100k_base")
                    log_boot_phase("tiktoken encoding ready (lazy)")
                except Exception:
                    _encoding = None
    return _encoding


# Fast monotonic ID generator — avoids /dev/urandom syscall of uuid4()
# Used for request IDs (logging/DB keys only, not security-critical)
_id_counter = itertools.count()


def _fast_id(prefix: str = "id") -> str:
    """Generate a fast, unique-enough ID within this process. ~0.01ms vs ~0.5ms for uuid4."""
    return f"{prefix}_{time.monotonic_ns():x}-{next(_id_counter):x}"


from dashboard import (  # noqa: E402  # after _fast_id (uses itertools/time at runtime)
    register_dashboard,
)
from dashboard import (  # noqa: E402
    start_quota_fetcher as start_quota_fetcher,
)
from dashboard.display import (  # noqa: E402
    RichLogHandler,
    attach_module_logger,
    attach_panel_logger,
    run_terminal_loop,
    set_debug_log_file,
)
from dashboard.display import debug as _debug  # noqa: E402
from dashboard.display import log as _log  # noqa: E402

# Call after all imports are resolved (requires _debug for logging)
_rebuild_key_cache()
_debug(f"  [apikey] rebuilt alias cache: {len(_key_alias_cache)} keys")
log_boot_phase("imports done (key cache rebuilt)")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
LOG_DIR = os.path.join(BASE_DIR, "logs")
os.makedirs(LOG_DIR, exist_ok=True)

# Debug log file setup
set_debug_log_file(os.path.join(LOG_DIR, "debug.log"))
if DEBUG:
    _debug("Debug mode enabled — full request/response logging active")
# [36] G7 — VPN rotation failures must never be silent: attach the
# vpn_manager / free_ip_pool loggers to debug.log even when DEBUG is off
# (they fail exactly when the tunnel is down — the moments the trace
# matters most). Handlers are rotation-aware (see dashboard.display).
attach_module_logger("vpn_manager")
attach_module_logger("free_ip_pool")
attach_module_logger("egress-catalog")
# [011] Rotation/réparation WARP et ledger : les logs doivent survivre à
# DEBUG=false. Sans ces handlers, `[warp-rotate]` n'était écrit nulle part.
attach_module_logger("free.pool")
attach_module_logger("free.warp_rotation")
attach_module_logger("free.quota_ledger")
attach_module_logger("station_repair")
# Gate de warmup : journalisé même quand DEBUG=false (debug.log), pour
# diagnostiquer après coup un 503 « vpn_warming » et savoir s'il a attendu.
attach_module_logger("vpn_gate")

# Request body size limit (from YAML config, default 10 MB)
MAX_BODY_SIZE = yaml_get("upstream", "max_body_size", 10 * 1024 * 1024)

# ── [P5 tranche 1] Logique DB extraite vers app/db (pur, DI) ────────────
# [Phase 2 refonte] domicile canonique : observability.db (app.db = shim).
# Les noms historiques restent exposés ici (seams de test oc._DbRowRaw /
# oc._quick_body_size / monkeypatch.setattr(oc, "_conn"|"_db_queue")) :
# chaque wrapper lit ses globales À L'APPEL — un patch d'oc._conn ou
# oc._db_queue continue de couler dans la logique déléguée.
from app.compaction import is_compaction_shape as _is_compaction_shape  # noqa: E402  # [Phase 1+2 compaction]
from app.compaction import is_native_compaction as _is_native_compaction  # noqa: E402, F401# [Compaction natifs]
from app.compaction import maybe_condense as _maybe_condense  # noqa: E402  # [Phase 2 compaction]
from app.compaction.classify import has_free_leg as _classify_has_free_leg  # noqa: E402  # [Compaction voie unifiée]
from app.compaction.classify import is_free_class as _classify_is_free_class  # noqa: E402
from app.compaction.overflow import huge_context_check as _huge_context_check  # noqa: E402
from app.compaction.overflow import is_overflow as _is_overflow  # noqa: E402
from app.compaction.plan import summarizer_plan as _plan_summarizer_plan  # noqa: E402
from app.compaction.streaming import anthropic_sse_from_completion as _compact_anthropic_sse  # noqa: E402
from app.compaction.streaming import chat_sse_from_completion as _compact_chat_sse  # noqa: E402
from app.compaction.streaming import completion_text as _compact_text  # noqa: E402
from app.compaction.streaming import final_has_nontext_blocks as _compact_final_has_nontext  # noqa: E402
from app.compaction.streaming import is_tiny_result as _compact_is_tiny  # noqa: E402
from app.compaction.streaming import should_buffer_compaction as _should_buffer_compaction  # noqa: E402
from app.compaction.transport import (  # noqa: E402
    normalize_free_responses as _transport_normalize,  # noqa: E402  # [Compaction voie unifiée]
)
from app.compaction.transport import summarizer_headers as _transport_headers  # noqa: E402
from app.compaction.transport import summarizer_request as _transport_request  # noqa: E402
from app.db import writer as _db_writer  # noqa: E402  # [025 T026] DB writer extrait

# Alias de façade (extraction mécanique T026) : les tests et le runtime
# importent l'ancien chemin ``opencode``.
_DB_QUEUE_BYTES_MAX = _db_writer._DB_QUEUE_BYTES_MAX
_FALLBACK_CTX = _db_writer._FALLBACK_CTX
_FALLBACK_CTX_LAST = _db_writer._FALLBACK_CTX_LAST
_FALLBACK_CTX_MAX = _db_writer._FALLBACK_CTX_MAX
_attribute_server_host = _db_writer._attribute_server_host
_bump_token_counters_sync = _db_writer._bump_token_counters_sync
_db_item_bytes = _db_writer._db_item_bytes
_db_row_bytes = _db_writer._db_row_bytes
_db_writer_loop = _db_writer._db_writer_loop
_host_attribution_snapshot = _db_writer._host_attribution_snapshot
_note_host_attribution = _db_writer._note_host_attribution
_reset_host_attribution = _db_writer._reset_host_attribution
_restore_token_counters = _db_writer._restore_token_counters
_restore_token_counters_async = _db_writer._restore_token_counters_async
_save_request = _db_writer._save_request
_token_counters_backfill_bg = _db_writer._token_counters_backfill_bg
_token_lock = _db_writer._token_lock
_token_usage = _db_writer._token_usage
from app.router import route_for as _app_router_route_for  # noqa: E402  # [P5 tranche 3]
from observability import db as _app_db  # noqa: E402

MAX_BODY_STORAGE = yaml_get("database", "max_body_chars", _app_db.MAX_BODY_STORAGE)


_DB_RAW_SIZE_CAP = _app_db.DB_RAW_SIZE_CAP


def _quick_body_size(body) -> int:
    return _app_db.quick_body_size(body)


def _compact_body_stub(body) -> dict:
    return _app_db.compact_body_stub(body)


# Alias (PAS une sous-classe) : isinstance fonctionne dans les deux sens.
_DbRowRaw = _app_db.DbRowRaw

# [P2 perf] registre global des tool names déjà utilisés (alimenté par le
# thread writer) — consommé par /api/history/filters via tools_provider.
_tools_used_seen: set = set()


def _restore_tools_used_seen(db_path: str, seen: set | None = None) -> int:
    """[T150] Restaure `_tools_used_seen` depuis requests.db au boot.

    Scan complet, une fois : collecte les noms d'outils présents dans la
    colonne `tools_used` (JSON) de toutes les lignes. Les lignes illisibles
    (NULL, "[]", JSON cassé) sont ignorées. Retourne le nombre d'outils
    DISTINCTS restaurés. Fail-soft : DB absente/illisible → 0, jamais
    d'exception au boot.
    """
    import json as _json
    import sqlite3 as _sqlite3

    target = _tools_used_seen if seen is None else seen
    try:
        if not db_path or not os.path.exists(db_path):
            return 0
        conn = _sqlite3.connect(db_path)
        try:
            rows = conn.execute("SELECT tools_used FROM requests").fetchall()
        finally:
            conn.close()
    except Exception:
        return 0
    for (raw,) in rows or []:
        if not raw:
            continue
        try:
            names = _json.loads(raw)
        except Exception:
            continue
        if not isinstance(names, list):
            continue
        for name in names:
            if isinstance(name, str) and name:
                target.add(name)
    return len(target)


def _materialize_db_row(raw: "_DbRowRaw") -> tuple:
    """Thread writer : sérialise/tronque/redige une ligne brute (CPU hors loop)."""
    return _app_db.materialize_db_row(
        raw,
        redact_fn=_redact,
        tools_seen=_tools_used_seen,
        max_body_chars=MAX_BODY_STORAGE,
    )


# SQLite setup — synchronous connection, all DB ops run in thread pool
# [P5 tranche 1] PRAGMAs/schéma/migrations/index délégués à app/db.
# [025 T026] Aucune connexion n'est créée à l'import (FR-021) : elle s'ouvre
# au premier usage (_db_conn) — lifespan pour le writer, dashboard à la
# première lecture. Seam de test conservé : monkeypatch.setattr(oc, "_conn", ...).
_db_path = os.path.join(LOG_DIR, "requests.db")
_conn: sqlite3.Connection | None = None
_db_conn_lock = threading.Lock()


def _db_conn():
    """Connexion sqlite partagée du writer, ouverte à la première utilisation.

    [025 T026] Phase 2 chantier boot : ouverture rapide SANS scan — PRAGMAs +
    CREATE TABLE uniquement. Les migrations ALTER + CREATE INDEX + canary
    COUNT(*) partent en fond post-ready (_db_migrate_bg, lifespan). Un
    monkeypatch.setattr(oc, "_conn", conn) reste prioritaire (seam de test).
    """
    global _conn
    conn = _conn
    if conn is not None:
        return conn
    with _db_conn_lock:
        if _conn is None:
            conn = sqlite3.connect(_db_path, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            _app_db.init_requests_schema_fast(
                conn,
                busy_timeout=yaml_get("database", "busy_timeout", 5000),
                cache_size=yaml_get("database", "cache_size", 64000),
                mmap_size=yaml_get("database", "mmap_size", 268435456),
            )
            _app_db.init_free_usage_schema(conn)
            # [Phase 8 plan boot] Agrégat quotidien des tokens (CREATE TABLE only, O(1)) :
            # alimenté par le writer, il remplace le GROUP BY sur `requests` au restore.
            _app_db.init_token_counters_schema(conn)
            _conn = conn
            _debug(f"  [db] SQLite connection established: {_db_path}")
            log_boot_phase("DB open (schema IF NOT EXISTS, no scan)")
        return _conn


_naive_ts_count: int | None = None  # résolu en fond par _db_migrate_bg


async def _db_migrate_bg() -> None:
    """Fond post-ready : migrations ALTER + index + canary naïf (Phase 2).

    Connexion DÉDIÉE (Phase 2 isolation) : la migration ne partage plus la
    connexion du writer — un OperationalError en fond ne peut pas polluer
    la connexion chaude. Sérialisée par _db_commit_lock le temps de
    l'ouverture seulement, puis migrate_and_canary sur sa propre connexion.
    Fail-soft : OperationalError → debug + warning différé au prochain boot.
    """
    global _naive_ts_count
    try:

        def _run() -> int:
            _bg_conn = sqlite3.connect(_db_path, check_same_thread=False)
            try:
                return _app_db.migrate_and_canary(_bg_conn)
            finally:
                _bg_conn.close()

        _naive_ts_count = await asyncio.to_thread(_run)
        # [présélection IP] Reconstruire la qualité hostname depuis l'historique
        # SQLite : sans cela, chaque redémarrage repart à froid et la
        # présélection retombe sur le `load` API malgré des milliers de mesures.
        try:
            from free.quality import get_quality_registry

            _rebuilt = await asyncio.to_thread(
                get_quality_registry().rebuild_from_requests, _db_path, hours=168
            )
            _debug(f"  [quality] rebuilt {_rebuilt} (station, ip, host) entries from requests")
        except Exception as _qexc:
            _debug(f"  [quality] rebuild skipped: {type(_qexc).__name__}: {_qexc}")
        # [30] Canary: mixed naive/UTC timestamps break ORDER BY timestamp
        # DESC (BINARY collation) — warning différé, jamais sur le boot.
        if _naive_ts_count:
            _log(
                f"  WARNING: {_naive_ts_count} requests row(s) with naive timestamps (mixed local/UTC) — run scripts/migrate_timestamps_utc.py"
            )
        log_boot_phase("db migrate+canary done (bg)")
    except Exception as e:
        _debug(f"  [db] migrate+canary bg FAILED: {type(e).__name__}: {e}")


# ── Free model usage tracking ──
# [025 T026] Schémas free_usage + token_counters_daily créés par _db_conn().


_DB_COMMIT_INTERVAL = yaml_get("database", "commit_interval", 2)  # seconds between periodic commits
_DB_COMMIT_BATCH = yaml_get("database", "commit_batch", 10)  # force commit after N inserts
_db_commit_lock = threading.Lock()
# [Phase 8] Lock no-op : _bump_token_counters_sync tourne DÉJÀ sous
# _db_commit_lock (appelé depuis execute_batch_sync) et threading.Lock n'est
# pas réentrant — reprendre le même lock ici se bloquerait indéfiniment.
_null_lock = contextlib.nullcontext()
# [P5 tranche 1] état de batch mutable porté par app.db.BatchState — les
# globales ci-dessus restent pour compat mais l'état VIVANT est _db_state.
_db_state = _app_db.BatchState(commit_interval=_DB_COMMIT_INTERVAL, commit_batch=_DB_COMMIT_BATCH)
# Ultra-fast async DB queue — single writer, no per-request to_thread
_db_queue: asyncio.Queue = asyncio.Queue(maxsize=10000)
_db_writer_task: asyncio.Task | None = None

# [025 T026] Runtime injecté dans app.db.writer (extraction mécanique) : chaque
# lambda relit la globale d'opencode À L'APPEL — les seams de test
# (monkeypatch.setattr(oc, "_conn" | "_db_queue" | "_debug" | ...)) coulent
# dans la logique extraite comme avant.
_db_writer.bind_runtime(
    _db_writer.WriterRuntime(
        debug=lambda msg: _debug(msg),
        log=lambda msg: _log(msg),
        boot_phase=lambda name: log_boot_phase(name),
        bump_misc_counter=lambda name: _bump_misc_counter(name),
        conn=lambda: _db_conn(),
        queue=lambda: _db_queue,
        user_agent=lambda: _current_user_agent.get(),
        free_attempt=lambda: _current_free_attempt.get(),
        geo_context=lambda: _current_geo.get(),
        free_ip_pool=lambda: globals().get("_free_ip_pool"),
        materialize_row=lambda raw: _materialize_db_row(raw),
        insert_sync=lambda *row: _db_insert_sync(*row),
        execute_batch_sync=lambda batch: _db_execute_batch_sync(batch),
        commit_lock=lambda: _db_commit_lock,
        null_lock=lambda: _null_lock,
        db_path=lambda: _db_path,
        mark_token_counters_fresh=lambda: _mark_token_counters_fresh(),
        restore_token_counters=lambda: _restore_token_counters,
    )
)

# Context variable to pass client user-agent from endpoint handlers to _save_request
# without threading it through every intermediate function call.
_current_user_agent: contextvars.ContextVar[str | None] = contextvars.ContextVar("_current_user_agent", default=None)

# Passthrough des headers Anthropic du client vers l'amont (scope requête).
# Le client officiel envoie `anthropic-beta` (interleaved-thinking,
# fine-grained-tool-streaming) ; le proxy les abandonnait, privant l'amont
# des features demandées par le harness. Allowlist stricte : seuls ces deux
# headers sont re-forwardés (jamais d'auth/cookies/headers arbitraires).
_CLIENT_ANTHROPIC_BETA_ALLOWLIST = ("anthropic-beta", "anthropic-version")
_current_client_anthropic_betas: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "_current_client_anthropic_betas", default=None
)


def _capture_client_anthropic_betas(request_headers) -> None:
    """Mémorise les headers bêta du client (scope requête, jamais de fuite)."""
    try:
        betas = {}
        for _name in _CLIENT_ANTHROPIC_BETA_ALLOWLIST:
            try:
                _v = request_headers.get(_name, "")
            except Exception:
                _v = ""
            if _v:
                betas[_name] = _v
        _current_client_anthropic_betas.set(betas)
    except Exception:
        try:
            _current_client_anthropic_betas.set({})
        except Exception:
            pass




def _warn_huge_context(request, where: str = "") -> None:
    """Garde warn-only pré-forward : signale les bodies énormes (~150k+ tokens).

    O(1) via Content-Length (aucune re-sérialisation, aucune latence).
    AUCUN refus : le tour peut réussir ; le WARN sert à corréler avec un
    éventuel suspect_tiny_output (cause n°1 des tâches coupées).
    Seuil : `context_guard.warn_body_bytes` (défaut 600000 ≈ 150k tokens).
    """
    try:
        _hdrs = getattr(request, "headers", None)
        _raw = (_hdrs.get("content-length") or "").strip() if _hdrs is not None else ""
        _size = int(_raw) if _raw.isdigit() else 0
    except Exception:
        return
    if _size <= 0:
        return
    try:
        _threshold = int(yaml_get("context_guard", "warn_body_bytes", 600000))
    except Exception:
        _threshold = 600000
    if _size >= _threshold:
        try:
            _ua = ((_hdrs.get("user-agent") if _hdrs is not None else "") or "")[:60]
            _path = str(getattr(getattr(request, "url", None), "path", "") or "") or where
        except Exception:
            _ua, _path = "", where
        _log(f"  WARN huge-context: {_path} body={_size}b (~{_size // 4} tok) ua={_ua} — session à compacter ?")


# [PC-16 audit 2026-09-08] IP cliente de la requête courante (F9) — lue par
# _log_free_model_usage pour lever l'ambiguïté ip= (client vs egress).
# Même pattern que _current_user_agent (jamais de fuite inter-requêtes).
_current_client_ip: contextvars.ContextVar[str | None] = contextvars.ContextVar("_current_client_ip", default=None)

# Context variable carrying the free-channel attempt (egress IP + identity profile)
# from the two places a free request actually leaves (_try_free_model_first,
# _open_free_stream) to the leaf _save_request — same pattern as _current_user_agent.
# Scoped to the asyncio task handling one client request; never leaks between requests.
# Value: {"ip": str, "identity": str} — identity = profile impersonate (fingerprint).
_current_free_attempt: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "_current_free_attempt", default=None
)

# [T322 / constitution XVIII] La requête free a-t-elle été construite avec un
# profil vérifié et un wire cohérent ? Un 429 sur une requête non conforme est
# un `format_429` : l'IP est brûlée 24 h, pas marquée comme quota consommé.
_free_format_ok: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_free_format_ok", default=True
)

# [path-map 2026-11-08] Le prompt free est templaté (`/workspace/oc-<station>`)
# pour cacher le nom d'utilisateur Windows au provider. Les tool_calls du
# modèle reviennent avec cette racine factice : on les remappe vers la racine
# réelle avant de les livrer au client. Valeur : {fake_root: real_root}.
_free_path_map: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar(
    "_free_path_map", default=None
)

# [V8.1] Refus amont d'un modèle free, porté jusqu'au logging d'usage.
#
# Le problème mesuré le 2026-10-22 : quand l'amont refuse un modèle
# (`api_usage_error / Invalid request`), le proxy répond **200** au client avec
# une trame `event: error`. Le logging d'usage enregistrait donc `status=200`
# et `/api/free-health` comptait `jev-1.13-free` comme « servi » alors qu'il
# échouait à chaque appel. Une trame d'erreur dans un flux 200 n'est pas un
# succès ; ce ContextVar permet au statut réel d'atteindre la métrique sans
# changer la sémantique HTTP visible par le client.
# Valeur : (modèle free refusé, statut amont).
_current_free_refusal: contextvars.ContextVar[tuple | None] = contextvars.ContextVar(
    "_current_free_refusal", default=None
)

# Geo direct → VPN fallback context (IP+pays direct, allowed, via flag)
# Set by _enforce_geo_gate per request, read by _save_request / _geo_headers / tray.
_current_geo: contextvars.ContextVar[dict | None] = contextvars.ContextVar("_current_geo", default=None)

# [Tier headers] Jambe réellement utilisée par la requête courante.
# Renseignés par _try_free_model_first (free) et _do_request_with_retry (paid),
# lus par ModelTierHeaderMiddleware au moment de http.response.start.
_current_requested_model: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "_current_requested_model", default=None
)
_current_requested_tier: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "_current_requested_tier", default=None
)
_current_actual_model: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "_current_actual_model", default=None
)
_current_actual_tier: contextvars.ContextVar[str | None] = contextvars.ContextVar("_current_actual_tier", default=None)
_current_fallback: contextvars.ContextVar[str | None] = contextvars.ContextVar("_current_fallback", default=None)
_current_free_attempted: contextvars.ContextVar[bool] = contextvars.ContextVar("_current_free_attempted", default=False)

# [P4 correctesse] flag « contenu non-déterministe injecté APRÈS la capture
# des bytes bruts » (résultats DuckDuckGo / web_fetch). La clé de cache de
# conversion raw-bytes ne reflète alors plus le contenu réellement converti :
# deux clients aux bytes identiques partageraient les résultats du premier.
# → les sites de conversion re-clent sur le contenu courant (raw=None).
_web_nondet_injected: contextvars.ContextVar[bool] = contextvars.ContextVar("_web_nondet_injected", default=False)


def _db_flush():
    """Force a pending commit. Called periodically and before shutdown."""
    _app_db.flush(_db_conn(), _db_commit_lock, _db_state, debug_fn=_debug)




def _db_cleanup_old_bodies(
    retention_days: int = 7,
    delete_after_days: int = 30,
    max_body_chars: int | None = None,
):
    """Clean up old request data (two-phase : DELETE > 30 j, NULL bodies 7-30 j)."""
    return _app_db.cleanup_old_bodies(
        _db_conn(),
        _db_commit_lock,
        retention_days,
        delete_after_days,
        log_fn=_log,
        debug_fn=_debug,
        max_body_chars=max_body_chars,
    )


def _normalize_timestamp_utc(timestamp: str) -> str:
    """Naive local wall time → UTC+Z ; les valeurs déjà en Z passent inchangées."""
    return _app_db.normalize_timestamp_utc(timestamp)


def _db_insert_sync(
    req_id,
    timestamp,
    model,
    original_model,
    duration_ms,
    tokens_input,
    tokens_output,
    tokens_cache,
    success,
    error,
    protocol,
    is_stream,
    thinking,
    effort,
    client_ip,
    account_alias,
    tools_json,
    tools_used_json,
    request_body_json=None,
    response_body_json=None,
    client_user_agent=None,
    free_model_ip=None,
    identity=None,
    geo_country=None,
    geo_blocked=None,
    geo_direct_country=None,
    geo_direct_ip=None,
    geo_via_vpn=None,
    geo_allowed=None,
    station=None,
    # [Étape 2 — O2] jambes fallback corrélées par req_id (32 colonnes ;
    # le fallback QueueFull passe *row matérialisé — arité 32 exigée).
    free_status=None,
    paid_status=None,
    client_request_id=None,
    attempt_no=None,
    final_status=None,
):
    """Synchronous DB insert — called via asyncio.to_thread().

    Batches commits: accumulates INSERTs and commits every _DB_COMMIT_BATCH
    inserts or every _DB_COMMIT_INTERVAL seconds, whichever comes first.
    Reduces fsync overhead under load (50 req/s → ~1 commit/s instead of 50).
    [P5 tranche 1] logique déléguée à app/db.insert_sync.
    """
    # [30] Normalize any timestamp that reaches the writer without a Z suffix:
    # naive strings are local wall time and silently mis-order ORDER BY timestamp DESC.
    timestamp = _normalize_timestamp_utc(timestamp)
    row = (
        req_id,
        timestamp,
        model,
        original_model,
        duration_ms,
        tokens_input,
        tokens_output,
        tokens_cache,
        1 if success else 0,
        error,
        protocol,
        1 if is_stream else 0,
        thinking,
        effort,
        client_ip,
        account_alias,
        tools_json,
        tools_used_json,
        request_body_json,
        response_body_json,
        client_user_agent,
        free_model_ip,
        identity,
        geo_country,
        geo_blocked,
        geo_direct_country,
        geo_direct_ip,
        1 if geo_via_vpn else 0,
        geo_allowed,
        station,
        free_status,
        paid_status,
        client_request_id,
        attempt_no,
        final_status,
    )
    _app_db.insert_sync(_db_conn(), _db_commit_lock, _db_state, row, debug_fn=_debug)




def _db_execute_batch_sync(batch: list):
    """Execute a batch of DB inserts in a single transaction (called in thread pool).

    [P5 tranche 1] logique déléguée à app/db.execute_batch_sync — la lecture
    de ``_conn``/``_materialize_db_row`` se fait À L'APPEL : un
    monkeypatch.setattr(oc, "_conn", ...) coule dans la logique déléguée.
    [Phase 8] ``counter_fn`` branche l'incrément de token_counters_daily.
    """
    return _app_db.execute_batch_sync(
        _db_conn(),
        _db_commit_lock,
        batch,
        _materialize_db_row,
        debug_fn=_debug,
        counter_fn=_bump_token_counters_sync,
    )














def _log_free_model_usage(
    paid_model: str,
    free_model: str,
    api_key: str,
    workspace_id: str,
    status: int,
    tokens_in: int = 0,
    tokens_out: int = 0,
    duration_ms: int = 0,
    ip: str = "",
    client_ip: str = "",
):
    """Log a free model request to the database for quota analysis.

    [P1.2 perf] Zéro SQLite sur la boucle : la ligne part dans la queue
    writer batchée (_db_queue) sous forme de tuple taggé ("free_usage", row) ;
    l'INSERT+commit s'exécute dans le thread writer, commits groupés.
    Sémantique fail-soft inchangée : erreur SQL loguée côté writer, jamais
    propagée à la requête. Le masquage de clé reste ici (seam visible).
    Fraîcheur dashboard : instant → ≤5 s (table display-only, aucun routage).

    [PC-16 audit 2026-09-08] F9 : ``ip`` est l'IP d'EGRESS (jamais la
    cliente — un 192.168.x ici = anomalie de sonde, pas un client). La
    ligne de log distingue ``client_ip`` (requête, via ContextVar quand
    l'appelant ne la passe pas) de ``egress_ip``. Colonne DB ``ip``
    inchangée (egress, pas de migration).
    """
    try:
        if not client_ip:
            try:
                client_ip = _current_client_ip.get() or ""
            except Exception:
                client_ip = ""
        timestamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        # [V8.3] Latence et statut par jambe et par modele. Branché ici parce que
        # c'est le SEUL point de passage qui reçoit à la fois le modèle, le statut
        # et la durée de l'appel free — instrumenter chaque appelant aurait
        # dupliqué la logique quatre fois et laissé des trous. Fail-soft : une
        # métrique ne doit jamais faire échouer une requête.
        try:
            _metrics_mod.observe_leg_call(
                _lat_rings,
                _FB_METRICS_LOCK,
                "free",
                free_model,
                float(duration_ms or 0),
                status,
                counters=_MISC_COUNTERS,
            )
            # [V8.1] « Observé » n'est pas « observé avec succès » : un modèle qui
            # échoue à chaque appel est très observable, et pourtant mort. Sans ce
            # statut, le détecteur de dérive prenait `jev-1.13-free` (refusé en
            # amont à chaque appel) pour un modèle servi, donc pour un simple
            # retard du snapshot.
            _statut_reel = status
            try:
                _refus = _current_free_refusal.get()
                if _refus and len(_refus) == 2 and _refus[0] == free_model:
                    _statut_reel = _refus[1]
            except Exception:
                pass
            _metrics_mod.mark_leg_status(_metrics_mod.leg_latency_key("free", free_model), _statut_reel)
        except Exception:
            pass
        row = (
            timestamp,
            paid_model,
            free_model,
            api_key[:16] + "...",
            workspace_id,
            status,
            tokens_in,
            tokens_out,
            duration_ms,
            ip,
        )
        _db_queue.put_nowait(("free_usage", row))
        _debug(
            f"  [free-usage] queued: {free_model} key={api_key[:8]}... ws={workspace_id[:12]}... "
            f"status={status} client_ip={client_ip} egress_ip={ip} in={tokens_in} out={tokens_out}"
        )
    except asyncio.QueueFull:
        # [P1-7] Perte réelle ici (pas de fallback) : compteur + warning.
        _bump_misc_counter("db_free_usage_dropped")
        logging.warning("[db] free_usage queue full — dropped usage row for %s", free_model)
        _debug(f"  [free-usage] queue full — dropped usage row for {free_model}")
    except Exception as e:
        _debug(f"  [free-usage] log failed: {e}")


# Token usage tracking (in-memory, restored from SQLite on startup) :
# [025 T026] _token_usage/_token_lock, le restore, le backfill et le thread
# _restore_token_counters_async vivent dans app.db.writer (alias importés en
# tête de module).






# Compteurs à 0 au boot (stale) — le GROUP BY part en fond, jamais sur le
# chemin import → listen (Phase 2 chantier boot). Défini AVANT le spawn
# (un restore instantané sur DB vide finirait avant l'assignation sinon).
_token_counters_stale = True


def _mark_token_counters_fresh() -> None:
    """Callback writer : le restore de fond a terminé (stale = False)."""
    global _token_counters_stale
    _token_counters_stale = False




_restore_token_counters_async()


def _wal_checkpoint():
    """Run WAL checkpoint to prevent WAL file growth."""
    try:
        with _db_commit_lock:
            _app_db.wal_checkpoint(_db_conn())
        _debug("  [db] WAL checkpoint completed successfully")
    except Exception as e:
        _debug(f"  [db] WAL checkpoint FAILED: {type(e).__name__}: {e}")


# ── orjson fast-path (5-10x vs stdlib json on large bodies) ──
# (import fail-fast en tête de fichier — cf. note Lot 1 en tête de module)


def _json_loads(b: bytes | str, **kw):
    if isinstance(b, str):
        b = b.encode()
    return _orjson.loads(b)


def _json_dumps(obj, **kw) -> bytes:
    if kw.get("indent") is not None:
        return json.dumps(obj, ensure_ascii=False, indent=kw.get("indent"), default=str).encode()
    return _orjson.dumps(obj)


def _json_dumps_str(obj, **kw) -> str:
    if kw.get("indent") is not None:
        return json.dumps(obj, ensure_ascii=False, indent=kw.get("indent"), default=str)
    if kw:
        return _orjson.dumps(obj).decode()
    return _orjson.dumps(obj).decode()


_JSON_LIB = "orjson"


# [025 T027] Ponts neutres free.fp (le wire officiel n'importe plus opencode).
from free import fp as _free_fp  # noqa: E402

_serialize_json_body = _free_fp.serialize_json_body


def _with_json_content_type(headers):
    """Retourne des headers garantissant Content-Type: application/json
    (nécessaire depuis le passage de json= à content= pré-sérialisé)."""
    try:
        for k in headers:
            if k.lower() == "content-type":
                return headers
    except TypeError:
        pass
    try:
        merged = dict(headers)
    except TypeError:
        return headers
    merged["Content-Type"] = "application/json"
    return merged


def _resp_json_or_empty(resp):
    """Parse une réponse upstream via orjson (5-10x vs resp.json() = stdlib
    json dans httpx) ; {} si le content-type n'est pas JSON."""
    if str(resp.headers.get("content-type", "")).startswith("application/json"):
        return _json_loads(resp.content)
    return {}


# ── [P1-6] _drop_orphan_tool_messages / _drop_orphan_responses_input : source
# unique = app.protocol.mapping (importées § « Protocol mapping » ci-dessous
# pour compat `from opencode import ...`). Les définitions locales historiques
# ont été supprimées (code mort : masquées par l'import au runtime).


def _build_http_limits() -> "httpx.Limits":
    """Tuned for extreme speed: 64 conns, 32 keepalive, 30s expiry.

    [P2.5 perf] défauts 500/200 → 64/32 : un proxy mono-utilisateur n'a
    jamais besoin de 500 connexions concurrentes ; les FDs/mémoire libérés
    et le pool httpx restent chauds (hot-reloadable via config.yaml)."""
    return httpx.Limits(
        max_connections=int(yaml_get("upstream", "max_connections", 64)),
        max_keepalive_connections=int(yaml_get("upstream", "max_keepalive", 32)),
        keepalive_expiry=float(yaml_get("upstream", "keepalive_expiry", 30)),
    )


def _build_http_timeout() -> "httpx.Timeout":
    t2 = yaml_get("upstream", "timeout", {}) if isinstance(yaml_get("upstream", "timeout", {}), dict) else {}
    return httpx.Timeout(
        connect=float(t2.get("connect", 5) if isinstance(t2, dict) else 5),
        read=float(t2.get("read", 600) if isinstance(t2, dict) else 600),
        write=float(t2.get("write", 10) if isinstance(t2, dict) else 10),
        pool=float(t2.get("pool", 5) if isinstance(t2, dict) else 5),
    )


# Shared HTTP client (reused across requests) with connection pooling + HTTP/2 multiplex.
# [Phase 3 boot] construit LAZY (~256ms AsyncHTTPTransport http2+SSL à
# l'import, mesuré cumulé 0.377s) : pas de construction sur le chemin
# import → listen. _ensure_http_client() construit au 1er appel (warmup ou
# 1re requête) et self-heal si fermé — MÊME pattern qu'avant, juste
# différé. Les tests gardent le seam oc._client/oc._transport
# (None jusqu'au 1er _ensure_http_client(), vivants ensuite).
# [Phase 3b-1] annotations quotées : au niveau module une annotation NON
# quotée est évaluée au chargement → elle forcerait l'accès au proxy httpx
# (donc l'import) sur le chemin import → listen.
_transport: "httpx.AsyncHTTPTransport | None" = None
_client: "httpx.AsyncClient | None" = None
_client_lock = threading.Lock()  # [P2.4] self-heal sync + double-check (asyncio.Lock impossible depuis sync)


def _build_shared_http_client() -> "tuple[httpx.AsyncHTTPTransport, httpx.AsyncClient]":
    """Construit le couple (transport, client) partagé upstream."""
    _t = (
        httpx.AsyncHTTPTransport(
            proxy=PROXY,
            limits=_build_http_limits(),
            http2=True,
            retries=0,
        )
        if PROXY
        else httpx.AsyncHTTPTransport(
            limits=_build_http_limits(),
            http2=True,
            retries=0,
        )
    )
    return _t, httpx.AsyncClient(transport=_t, timeout=_build_http_timeout())


# ── Curl TLS pool (M reusable AsyncSessions per proxy+impersonate) ──
# [A1 perf / audit vitesse §2] L'ancien schéma « 1 session + lock global par
# clé » sérialisait chaque POST non-streaming derrière le téléchargement
# complet (head-of-line blocking : toutes les requêtes d'une station en
# file invisible, read timeout 600 s). Un pool de M sessions avec
# checkout/checkin rend le parallélisme intra-station. Sûr quelle que soit
# la version curl_cffi : une session n'est JAMAIS partagée concurrentment
# (un seul emprunteur à la fois) ; les streams ne tiennent une session que
# jusqu'aux headers, comme avant.

# [P1 perf + Phase 3 boot] curl_cffi LAZY (~80ms : markdownify/bs4/lxml
# transitifs via curl_cffi.requests.models→readability). L'attribut de module
# ``_curl_requests_mod`` est conservé comme seam historique (résolu par
# ATTRIBUT à l'appel : ``_curl_requests_mod.AsyncSession(...)``) mais rempli
# au 1er usage réel, jamais sur le chemin import → listen. Monkeypatcher
# ``curl_cffi.requests.AsyncSession`` (tests) continue de fonctionner :
# _ensure_curl_cffi() préserve tout module déjà présent dans sys.modules.
_curl_requests_mod: Any = None
_curl_err: Any = None
_CURL_CFFI_OK = False
_curl_import_lock = threading.Lock()


def _ensure_curl_cffi() -> bool:
    """Importe curl_cffi au 1er besoin (pool/checkout ou garde isinstance).

    Thread-safe GIL ; ne réimporte jamais un module déjà patché dans
    ``sys.modules``. Retourne True si disponible.
    """
    global _curl_requests_mod, _curl_err, _CURL_CFFI_OK
    if _CURL_CFFI_OK and _curl_requests_mod is not None:
        return True
    with _curl_import_lock:
        if _CURL_CFFI_OK and _curl_requests_mod is not None:
            return True
        try:
            import sys as _sys

            if "curl_cffi.requests" in _sys.modules:
                _curl_requests_mod = _sys.modules["curl_cffi.requests"]
            else:
                import curl_cffi.requests as _curl_requests_mod  # noqa: PLC0415
            if "curl_cffi.requests.errors" in _sys.modules:
                _curl_err = _sys.modules["curl_cffi.requests.errors"]
            else:
                import curl_cffi.requests.errors as _curl_err  # noqa: PLC0415
            _CURL_CFFI_OK = True
            return True
        except ImportError:
            _curl_requests_mod = None
            _curl_err = None
            _CURL_CFFI_OK = False
            return False


# [Phase 3 refonte] Pool curl extrait vers upstream/clients.py (pur asyncio,
# zéro global projet — le dict _curl_pool RESTE possédé ici, inspecté par
# test_curl_session_pool.py). Aliases historiques (mêmes objets).
from upstream.clients import CurlSessionPool as _CurlSessionPool  # noqa: E402
from upstream.clients import CurlSessionSlot as _CurlSessionSlot  # noqa: E402,F401  # re-export (surface historique)
from upstream.clients import close_all_pools as _close_all_pools  # noqa: E402
from upstream.clients import evict_idle_pools as _evict_idle_pools_impl  # noqa: E402
from upstream.clients import swap_pools_for_proxy as _swap_pools_impl  # noqa: E402


def _curl_pool_size() -> int:
    """[A1] Taille M du pool par (proxy, impersonate), hot-reloadable."""
    try:
        return max(1, int(yaml_get("upstream", "curl_sessions_per_station", 3)))
    except Exception:
        return 3


_curl_pool: dict[str, _CurlSessionPool] = {}  # key -> pool (E2: get direct mono-thread)


# [Phase 3 refonte] evict_later extrait vers upstream/clients.py
# (pur asyncio — utilisable depuis un except CancelledError).
from upstream.clients import evict_later as _evict_later  # noqa: E402


def _curl_timeout() -> tuple:
    """Timeout (connect, read) des sessions curl poolées — lu depuis la config.

    [P0-1] Connect fixe 10 s (handshake SOCKS5+TLS ≈ 1-2 s sur tunnel sain),
    read = ``upstream.timeout.read`` (défaut 600 = filet ultime, TOUJOURS
    au-delà de l'idle SSE paid 300 / free 120 qui émet l'erreur propre
    avant). Rendre le read configurable sans toucher au code.
    """
    try:
        t2 = yaml_get("upstream", "timeout", {})
        read = float(t2.get("read", 600) if isinstance(t2, dict) else 600)
    except Exception:
        read = 600.0
    return (10, read)


async def _get_pooled_curl_session(
    proxy_url: str | None,
    impersonate: str,
    fp_override: dict | None = None,
    egress_ip: str | None = None,
    variant: str = "",
    curl_options: dict | None = None,
):
    """Emprunte une session du pool pour (proxy, face réseau, IP).

    Retourne (pool, slot) : l'appelant POSTe via ``slot.sess`` SANS tenir de
    verrou pendant le transfert, puis ``await pool.checkin(slot)`` (succès)
    ou éviction (session fautive). Les streams ne gardent l'emprunt que
    jusqu'aux headers.

    ``fp_override`` (chemin free = face Bun officielle) remplace le preset
    navigateur : ``{"ja3": ..., "extra_fp": ..., "http_version": ...}``.
    La clé de pool devient alors ``<proxy>|<ip>|bun`` (UNE face stable PAR
    IP, comme une installation distincte — jamais de session TLS partagée
    entre deux IPs) au lieu de ``<proxy>|<preset>``. ``egress_ip=None``
    (sondes, tests) retombe sur l'ancienne clé ``<proxy>|bun``.
    ``variant`` distingue deux politiques d'en-têtes sur la MÊME face TLS
    (ex. free avec ``header_order`` 12 en-têtes vs geo sans, qui partage
    sinon la même clé et hériterait d'une session configurée pour l'autre).
    """
    if fp_override:
        _suffix = f"|{variant}" if variant else ""
        if egress_ip:
            key = f"{proxy_url or ''}|{egress_ip}|bun{_suffix}"
        else:
            key = f"{proxy_url or ''}|bun{_suffix}"
    else:
        key = f"{proxy_url or ''}|{impersonate}"
    # [E2 perf] dict.get mono-thread — pas de lock global ; seul l'état du
    # pool lui-même est sous Condition (dans checkout/checkin/evict).
    pool = _curl_pool.get(key)
    if pool is None:
        pool = _CurlSessionPool(_curl_pool_size())
        _curl_pool[key] = pool
    _co_t0 = time.monotonic()
    # [Phase 3 boot] import paresseux au 1er checkout (jamais au boot).
    if not _ensure_curl_cffi():
        raise RuntimeError("curl_cffi non installé : pip install curl_cffi")
    if fp_override:
        sess_kwargs: dict = dict(fp_override)
    else:
        sess_kwargs = {"impersonate": impersonate}
    # [2026-11-01] Static HTTPS proxy (NordVPN :89): its certificate does not
    # match the server hostname/IP. Disable *proxy* verification only — the
    # origin certificate remains verified by libcurl.
    if proxy_url and proxy_url.startswith("https://"):
        try:
            from curl_cffi import CurlOpt

            sess_kwargs["curl_options"] = {
                CurlOpt.PROXY_SSL_VERIFYPEER: 0,
                CurlOpt.PROXY_SSL_VERIFYHOST: 0,
            }
        except Exception:
            pass
    # [2026-11-06] Options de session par endpoint (ex. IPRESOLVE=6 pour la
    # station WARP IPv6). `curl_options` est une option de SESSION chez
    # curl_cffi, pas de requête : elle doit être posée à la création et la
    # clé de pool/variant doit séparer les familles.
    if curl_options:
        _existing = sess_kwargs.get("curl_options")
        if isinstance(_existing, dict):
            sess_kwargs["curl_options"] = {**_existing, **curl_options}
        else:
            sess_kwargs["curl_options"] = dict(curl_options)
    slot = await pool.checkout(
        lambda: _curl_requests_mod.AsyncSession(
            proxy=_curl_proxy_url(proxy_url),
            # [P1.1 perf] timeout AU NIVEAU SESSION via _curl_timeout() :
            # toutes les sessions poolées l'héritent — POST non-stream,
            # streams free et requêtes geo, y compris les appels qui ne
            # passent pas de timeout explicite. Read = upstream.timeout.read
            # (filet ultime > idle SSE) ; le watchdog cancel_streams reste
            # la 2ᵉ couche (détection egress-mort < timeout read).
            timeout=_curl_timeout(),
            **sess_kwargs,
        )
    )
    # [Lot 0] attente d'emprunt de session curl — métrique wait p50/p95/p99.
    # Conditionne la décision pool curl M=4 (§5) : pas de bump si p95 <= 200 ms.
    _observe_latency_ms("proxy_curl_checkout_wait_ms", (time.monotonic() - _co_t0) * 1000.0)
    return pool, slot


async def _close_curl_pool():
    """Close all pooled curl sessions (lifespan shutdown)."""
    await _close_all_pools(_curl_pool)


def _flush_curl_pools_for_proxy(proxy_url: str | None) -> None:
    """[P2.3 perf] Swap-and-close des pools curl d'un proxy après rotation
    IP réussie — posé dans shared_state par le lifespan, appelé par
    free_ip_pool depuis la branche ``alive:`` de _rotate_station.

    Économise 1 aller-retour échoué (+1-3 s) sur la première requête
    post-rotation : les sessions de l'ancien tunnel ne sont plus jamais
    réempruntées. [Phase 3] Mécanique extraite vers
    upstream/clients.swap_pools_for_proxy (protocole inchangé) ; wrapper
    d'une ligne (état _curl_pool + taille + debug possédés ici).
    """
    _swap_pools_impl(_curl_pool, proxy_url, pool_size=_curl_pool_size(), debug_fn=_debug)


# [P2.2 perf] TTL d'idle au-delà de laquelle un pool sans slot emprunté est
# évité : jusqu'à 256 profils d'identité ⇒ jusqu'à 256 clés (proxy|impersonate),
# et les pools abandonnés gardent sinon leurs handles TLS ouverts pour toujours.
_CURL_POOL_IDLE_TTL = 600.0


async def _evict_idle_curl_pools(ttl: float = _CURL_POOL_IDLE_TTL) -> int:
    """Éviction TTL/LRU des pools curl orphelins — appelée par le tick
    background existant (30 s). Retourne le nombre de pools fermés.

    [Phase 3] Mécanique extraite vers upstream/clients.evict_idle_pools
    (protocole inchangé, garde busy_count VITAL conservée) ; wrapper d'une
    ligne (état _curl_pool possédé ici, lu À L'APPEL).
    """
    return await _evict_idle_pools_impl(_curl_pool, ttl)


def _ensure_http_client() -> "httpx.AsyncClient":
    """Lazy self-heal for the shared upstream client.

    The lifespan shutdown calls ``await _client.aclose()`` (see below), so a
    request that re-enters a stream/POST path during a restart handoff races
    the now-closed client and httpx raises
    RuntimeError("Cannot send a request, as the client has been closed.").
    That error was surfacing as a confusing ✘ failure in dashboard history.
    Re-create the client on demand instead — same pattern as
    dashboard/quota.py::_get_http_client.

    [P2.4] threading.Lock + double vérification : fonction sync (asyncio.Lock
    impossible), deux coroutines peuvent recréer chacune un transport → le
    perdant fuirait (FD leak). Lock jamais tenu sur I/O (construction µs).

    [Phase 3 boot] construction LAZY : le client n'existe pas à l'import
    (None), il est construit ici au 1er appel — jamais sur le chemin
    import → listen (~256ms économisées au boot).
    """
    global _client, _transport
    # fast-path sans lock
    if _client is not None and not getattr(_client, "is_closed", False):
        return _client
    with _client_lock:
        if _client is None or getattr(_client, "is_closed", False):
            _transport, _client = _build_shared_http_client()
            _debug("[http] shared upstream client (re-)created")
    return _client


# ── [plan-perf Lot 1] Clients HTTP partagés par rôle (probes/web_fetch) ─────
# Décision 2026-09-06 : PAS de client unique. Deux clients distincts —
# « direct » (jamais de proxy : sondes IP/geo, dashboard) et « tunnel »
# (proxy SOCKS du VPN actif). Lazy self-heal type _ensure_http_client
# (threading.Lock + double check — jamais d'I/O sous le lock).
# Garde-fou rotation : quand l'URL SOCKS change, le client tunnel est
# recréé (comparaison string à chaque acquire, coût nul). L'ancien client
# est soldé APRÈS une grâce (pas de aclose() immédiat : un web_fetch long
# ou une sonde peut encore l'utiliser — fermer tuerait des requêtes en
# vol). Fuite bornée : au plus un ancien client par rôle entre deux
# rotations ; le keepalive-expiry du transport purge le résiduel sinon.
# [Phase 3 refonte] Magasin extrait vers upstream/clients.RoleClientStore.
# _role_clients EST le dict du store (MÊME objet — snapshot/muté par
# test_role_clients.py) ; _role_tunnel_url/_role_bound_url restent ici
# (couplage VPN/free — Phase 6) et sont lus À L'APPEL (patchés par tests).
# [Phase 3b-1] plus de constante `_ROLE_CLIENT_TIMEOUT` construite au module :
# elle forçait `import httpx` (donc httpx._main → rich/click) sur le chemin
# import → listen. Le store résout son défaut À L'APPEL du 1er client
# (upstream.clients.default_role_timeout, mémoïsé) — cf. RoleClientStore.acquire.
_ROLE_CLIENT_CLOSE_GRACE_S = 60.0

# [V6.1.2] Quel facteur de la porte a refusé (egress / identity / body).
from config.free_gate import diagnose as _free_gate_diagnose  # noqa: E402, F401
from upstream.clients import RoleClientStore as _RoleClientStore  # noqa: E402
from upstream.clients import (  # noqa: E402
    aclose_role_client_after as _aclose_role_client_after,  # noqa: F401  # re-export (test_role_clients.py)
)

# [V6.3.1] Classification des échecs free (gate / quota / transit / auth / model).
from upstream.free_failures import classify_free_failure as _classify_free_failure  # noqa: E402, F401
from upstream.free_failures import (  # noqa: E402
    free_failure_stats,
    gate_factor_stats,
)
from upstream.free_failures import note_free_failure as _note_free_failure  # noqa: E402, F401
from upstream.free_failures import note_gate_factors as _note_gate_factors  # noqa: E402, F401
from upstream.retry import RETRYABLE_STATUSES  # noqa: E402
from upstream.retry import compute_retry_delay as _compute_retry_delay  # noqa: E402
from upstream.retry import parse_retry_after as _parse_retry_after  # noqa: E402
from upstream.retry import resolve_max_retries as _resolve_max_retries  # noqa: E402

# [V6.3.2] Imputer une panne à une station — et seulement quand c'est elle.
from upstream.station_faults import attributable_fault as _station_attributable_fault  # noqa: E402, F401
from upstream.station_faults import cooldown_seconds as _station_cooldown_seconds  # noqa: E402, F401
from upstream.station_faults import note_station_fault as _note_station_fault  # noqa: E402, F401
from upstream.station_faults import station_fault_stats  # noqa: E402

_role_store = _RoleClientStore()
_role_clients: "dict[str, tuple[httpx.AsyncClient, str | None]]" = _role_store.clients


def _role_tunnel_url() -> str | None:
    """URL SOCKS courante du pool (proxy SOCKS du VPN actif), ou None.

    Cas d'usage : sondes/web_fetch qui veulent TUNNELLER explicitement. On
    prend d'abord la station active du pool (rotation NordVPN — rebuilt à
    chaque changement, comparaison string), puis la socks5_url du manager,
    puis le PROXY config. Réflexion à chaque acquire (coût nul), sans quota.
    """
    pool = _free_ip_pool
    if pool is not None:
        try:
            if getattr(pool, "enabled", True):
                st = getattr(pool, "_active_station", None)
                if st is not None:
                    url = getattr(st, "proxy_url", None)
                    if url:
                        return url
        except Exception:
            pass
    try:
        if _vpn_manager is not None:
            url = getattr(_vpn_manager, "socks5_url", None)
            if url:
                return url
    except Exception:
        pass
    try:
        return get_socks5_proxy_url() or None
    except Exception:
        return PROXY or None


def _role_bound_url(role: str) -> str | None:
    """Proxy à appliquer au client du rôle. « direct » = jamais de proxy."""
    if role == "tunnel":
        return _role_tunnel_url()
    return None


def _role_client(role: str = "direct") -> "httpx.AsyncClient":
    """Client HTTP partagé pour le rôle (« direct » / « tunnel »).

    Rebuild automatique si l'URL SOCKS liée change (rotation NordVPN) ou si
    le client a été fermé. Retourne toujours un client ouvert.

    [Phase 3] Mécanique extraite vers RoleClientStore.acquire ; wrapper
    d'une ligne (URL liée + grâce lues À L'APPEL depuis les globaux hôtes,
    patchés par test_role_clients.py).
    """
    return _role_store.acquire(
        role,
        bound_url=_role_bound_url(role),
        grace_s=_ROLE_CLIENT_CLOSE_GRACE_S,
    )


# ── VPN / IP rotation (initialized in lifespan) ──────────────────
_vpn_manager: Any = None
_free_ip_pool = None
# ── Geo gate isolation (P2) ──────────────────────────────────
_geo_breaker: dict = {}  # (country, station_id) -> consecutive failures
_geo_breaker_threshold: int = 3
_geo_pin_duration: list = []  # histogram buckets (ms)
_geo_pin_duration_max: int = 200
_geo_block_total = 0
_geo_forced_pool: set | None = None
# [025 T027] Caches directs déplacés ici pour être lisibles par les snapshots
# injectés au dashboard (plus d'import opencode côté routers).
_direct_country_cache: dict[str, Any] = {"country": "", "ts": 0.0, "ip": ""}
_direct_ip_cache: dict[str, Any] = {"ip": "", "ts": 0.0}


def _geo_stats_snapshot() -> dict[str, Any]:
    """Instantané geo exposé au dashboard (injecté, sans cycle)."""
    return {
        "pin_duration": _geo_pin_duration,
        "block_total": _geo_block_total,
        "breaker": _geo_breaker,
    }


def _direct_cache_snapshot() -> dict[str, str]:
    """Caches pays/IP directs lus par /api/geo/notifications."""
    return {
        "direct_country": _direct_country_cache.get("country", ""),
        "direct_ip": _direct_country_cache.get("ip", "") or _direct_ip_cache.get("ip", ""),
    }
# [plan 18/08 §4] Serializes POST /api/vpn-config station_count hot-reloads
# (upscale/downscale) — two interleaved POSTs must never race the registry
# or the pool's set_stations swap.
_apply_station_lock = asyncio.Lock()

# [plan v10 incident 25/08] Le reconcile ne doit tourner qu'UNE fois par
# PROCESS : un redémarrage in-process du server manager (tray stop/start)
# ré-exécute le lifespan, et son reconcile entrait alors en course avec les
# watchdogs/watchers du run précédent — supprimant des conteneurs légitimes
# (vpn-3 rm à 08:18 alors que son tunnel répondait). Les conteneurs d'un
# redémarrage in-process sont les NOTRES : pas des orphelins.
_RECONCILE_DONE_THIS_PROCESS = False


def _sync_station_supervisors(shared_state) -> None:
    """[plan v10 §4 Lot 1] Aligne shared_state.station_supervisors sur
    vpn_managers (crée manquants, conserve l'état isolé des persistantes).
    Fail-soft : jamais bloquer le hot-reload pour une erreur superviseur."""
    if not bool(yaml_get("supervisor", "enabled", True)):
        shared_state.station_supervisors = []
        return
    try:
        from station_supervisor import sync_supervisors as _sync_sup

        shared_state.station_supervisors = _sync_sup(
            list(getattr(shared_state, "station_supervisors", None) or []),
            list(getattr(shared_state, "vpn_managers", None) or []),
        )
    except Exception as e:
        _debug(f"  [vpn] supervisor sync failed (fail-soft): {e}")


def _fresh_chain_supervisor_alive() -> bool:
    """True when the fresh-chain supervisor lock points to a live PID."""
    try:
        from pathlib import Path

        from server.supervisors import lock_pid_alive

        lock = Path(__file__).resolve().parent / "logs" / "fresh_chain_supervisor.lock"
        return lock_pid_alive(lock)
    except Exception:
        return False


def _ensure_fresh_chain_supervisor() -> None:
    """Auto-start the fresh-IP repair engine (idempotent, fail-soft).

    The supervisor is the only component that changes a station's hostname
    (fresh egress IP). Without it, a quota-exhausted fleet has no recovery
    path. Its own lock makes a second launch harmless.
    """
    # [2026-11-04] The free CHAT quota is account-wide, not per-IP. The
    # repair probes consume it and starve the client. `allocator.mode: off`
    # means "do not probe": keep the quota for real client requests.
    try:
        if str(yaml_get("ip_registry", "allocator.mode", "off") or "off") == "off":
            return
    except Exception:
        pass
    if _fresh_chain_supervisor_alive():
        return
    try:
        import sys as _sys
        from pathlib import Path

        from server.supervisors import spawn_detached

        root = Path(__file__).resolve().parent
        spawn_detached(
            [_sys.executable, str(root / "scripts" / "fresh_chain_supervisor.py")],
            cwd=str(root),
        )
        _debug("  [lifespan] fresh_chain supervisor autostarted")
    except Exception as e:
        _debug(f"  [lifespan] fresh_chain supervisor autostart failed: {e}")


async def _fresh_chain_supervisor_watchdog() -> None:
    """Restart the fresh-chain supervisor if it dies (every 60 s)."""
    while True:
        await asyncio.sleep(60)
        try:
            _ensure_fresh_chain_supervisor()
        except Exception:
            pass


def _station_slo_alive() -> bool:
    """True when the per-station SLO sampler lock points to a live PID."""
    try:
        from pathlib import Path

        from server.supervisors import lock_pid_alive

        lock = Path(__file__).resolve().parent / "logs" / "station_slo_watch.lock"
        return lock_pid_alive(lock)
    except Exception:
        return False


def _ensure_station_slo_sampler() -> None:
    """Auto-start the availability sampler (idempotent, fail-soft).

    The sampler writes `logs/station_slo.jsonl` and opens/closes incidents in
    `logs/station_incidents.db`. Without it there is no measured availability,
    only instantaneous booleans.
    """
    try:
        if not bool(yaml_get("ip_registry", "slo.enabled", True)):
            return
    except Exception:
        pass
    if _station_slo_alive():
        return
    try:
        import sys as _sys
        from pathlib import Path

        from server.supervisors import spawn_detached

        root = Path(__file__).resolve().parent
        try:
            interval = int(yaml_get("ip_registry", "slo.sample_interval_s", 30) or 30)
        except Exception:
            interval = 30
        spawn_detached(
            [
                _sys.executable,
                str(root / "scripts" / "station_slo_watch.py"),
                "--duration",
                "0",
                "--interval",
                str(max(5, interval)),
            ],
            cwd=str(root),
        )
        _debug("  [lifespan] station SLO sampler autostarted")
    except Exception as e:
        _debug(f"  [lifespan] station SLO sampler autostart failed: {e}")


async def _station_slo_watchdog() -> None:
    """Restart the availability sampler if it dies (every 60 s)."""
    while True:
        await asyncio.sleep(60)
        try:
            _ensure_station_slo_sampler()
        except Exception:
            pass


def _boot_stagger_s() -> float:
    """[PC-4 — audit routabilité 2026-09-08] quinconce anti-rafale AUTH (H1).

    Une seule source (O1) : ``ip_rotation.boot_stagger_s`` — au plus 2
    connexions NordVPN simultanées (sémaphores) + délai entre vagues, au
    boot comme à l'upscale. Défaut 5 s (comportement historique) ;
    30 s en prod (config.yaml) : 6 AUTH < 2 s = rate-limit NordVPN.
    """
    try:
        return max(0.0, min(120.0, float((IP_ROTATION or {}).get("boot_stagger_s", 5.0))))
    except (TypeError, ValueError):
        return 5.0


async def _apply_station_count(new_n: int) -> None:
    """[plan 18/08 §4] Hot-reload the number of parallel VPN stations.

    GUI dropdown 1-10 → runtime start/stop of compose services, no proxy
    restart. Serialized by ``_apply_station_lock`` (POSTs may interleave).

    Upscale (new_n > old): create + start the missing managers
    (``start()`` = compose up by service name) and append. Downscale:
    ``stop()`` (state-only) then ``stop_container()`` (compose stop +
    ``docker rm -f`` — the retired container is DELETED [fix 19/08],
    its named volume survives, so an upscale recreates it) for each
    retired station, then drop it.

    Both directions converge on: pool.set_stations (fresh swap), watcher
    set_managers (atomic map swap), and ``_persist_vpn_config`` LAST — if
    compose fails mid-way, config.yaml still holds the old count, so the
    next boot is consistent with the pre-change state. Downscale also
    cancels the retired stations' in-flight rotations (cancel + await,
    [plan 18/08 §2.3]) so no rotation lands on a container that
    stop_container is deleting; the worker survives and stale queue
    entries remain no-ops.
    """
    new_n = max(1, min(10, new_n))
    # [audit 2026-10-30] --no-vpn / fail-closed are kill-switches: a GUI
    # upscale must never start tunnels while they are active.
    if BOOT_OPTS.get("no_vpn") or IP_ROTATION.get("_fail_closed"):
        _debug("  [vpn] station_count change ignored (--no-vpn / fail-closed)")
        return
    _disabled_stations = {
        int(x) for x in (IP_ROTATION.get("disabled_stations") or []) if str(x).strip().isdigit()
    }
    async with _apply_station_lock:
        import shared_state

        # [plan v10 §4 Lot 1] Escape hatch : supervisor.enabled=false → aucun
        # superviseur, chemin legacy intact (rollback du refactor jusqu'au
        # jalon Train 1 vert).
        _sup_enabled = bool(yaml_get("supervisor", "enabled", True))
        managers = list(getattr(shared_state, "vpn_managers", None) or [])
        old_n = len(managers)
        if new_n == old_n:
            # [fix 2→3 idempotent] old==new but a container may be absent
            # (previous upscale failed fail-soft). Converge: create any
            # missing station numbers, restart any enabled but disconnected
            # station without bumping config.
            existing_sids = {m._station for m in managers}
            missing = [k for k in range(1, new_n + 1) if k not in existing_sids]
            if missing:
                from vpn_manager import VPNManager as _VM

                for k in missing:
                    mm = _VM(IP_ROTATION, station=k, shared=shared_state.shared_rotation)
                    mm.enabled = IP_ROTATION.get("enabled", False)
                    if BOOT_OPTS.get("no_vpn") or IP_ROTATION.get("_fail_closed"):
                        mm.enabled = False
                        mm._disabled = True
                    if k in _disabled_stations:
                        mm.enabled = False
                        mm._disabled = True
                    managers.append(mm)
                managers.sort(key=lambda m: m._station)
                shared_state.vpn_managers = managers
                _sync_station_supervisors(shared_state)
                pool = getattr(shared_state, "free_ip_pool", None)
                if pool is not None:
                    pool.set_stations(managers)
                watcher = getattr(shared_state, "docker_event_watcher", None)
                if watcher is not None:
                    watcher.set_managers({m._docker_container: m for m in managers})
                shared_state.vpn_manager = managers[0] if managers else None
                shared_state.vpn_manager_2 = managers[1] if len(managers) >= 2 else None
            # ensure enabled stations are started (idempotent)
            # [graceful-aurora] degraded = up : pas de start/connect redondant.
            to_start = [
                m
                for m in managers
                if m.enabled
                and m.proxy_mode == "vpn"
                and str(getattr(m, "status", "disconnected") or "disconnected") not in ("connected", "degraded")
            ]
            if to_start:
                try:
                    # [phase 1] même quinconce qu'au boot (sémaphore 2 + 5 s) :
                    # N start()/connect() simultanés = rafale AUTH NordVPN.
                    _up_sem = asyncio.Semaphore(2)

                    async def _start_one_up(_m):
                        async with _up_sem:
                            try:
                                await _m.start()
                            except Exception as _e:
                                _debug(f"  [vpn] upscale start failed: {_e!r}")
                            await asyncio.sleep(_boot_stagger_s())

                    await asyncio.gather(*(_start_one_up(m) for m in to_start))
                    # also ensure real managers are actually connected (blocking)
                    _real = [m for m in to_start if hasattr(m, "_compose_up") and hasattr(m, "connect")]

                    async def _connect_one_up(_m):
                        async with _up_sem:
                            try:
                                await _m.connect()
                            except Exception as _e:
                                _debug(f"  [vpn] upscale connect failed: {_e!r}")
                            await asyncio.sleep(_boot_stagger_s())

                    if _real:
                        await asyncio.gather(*(_connect_one_up(m) for m in _real))
                except Exception as e:
                    _debug(f"  [vpn] idempotent start failed: {e}")
            # [audit 2026-10-30] Persist the requested count even when the
            # runtime registry already matches. The historical short-circuit
            # returned here without writing config.yaml: a stale mirror (e.g.
            # runtime 6, config.yaml 4) stayed stale forever, and the next
            # reboot silently came back with the old count. The write is
            # last, as in the resize path, so a partial convergence never
            # claims a count the runtime does not have.
            try:
                from dashboard.api import _persist_vpn_config as _pvc_sync

                _res_sync = _pvc_sync({"station_count": new_n})
                if asyncio.iscoroutine(_res_sync):
                    await _res_sync
                if _res_sync:
                    _debug(f"  [vpn] station_count persist failed (idempotent): {_res_sync}")
            except Exception as e:
                _debug(f"  [vpn] station_count persist failed (idempotent): {e}")
            return
        # [Phase 6] chemin HISTORIQUE (shim) volontaire : les tests patchent
        # vpn_manager.VPNManager (stub) — une résolution via le canonique
        # rendrait le patch invisible. Règle : les imports PAR APPEL passent
        # par les shims (visibilité patch identique pré-refonte) ; seuls les
        # imports top-level (1×) utilisent les chemins canoniques.
        from vpn_manager import VPNManager

        if new_n > old_n:
            # snapshot for rollback on failure (config must not claim 3 when only 2 run)
            _snapshot = list(managers)
            try:
                for k in range(old_n + 1, new_n + 1):
                    m = VPNManager(IP_ROTATION, station=k, shared=shared_state.shared_rotation)
                    m.enabled = IP_ROTATION.get("enabled", False)
                    if BOOT_OPTS.get("no_vpn") or IP_ROTATION.get("_fail_closed"):
                        m.enabled = False
                        m._disabled = True
                    if k in _disabled_stations:
                        m.enabled = False
                        m._disabled = True
                    managers.append(m)
                # Registry + pool converge BEFORE any docker call: _apply_stack
                # reads the registry for the active set.
                shared_state.vpn_managers = managers
                _sync_station_supervisors(shared_state)
                pool = getattr(shared_state, "free_ip_pool", None)
                if pool is not None:
                    pool.set_stations(managers)
                # [roadmap] Flotte hétérogène : chaque nouvelle station reçoit
                # SON slot (WG/OV-TCP/OV-UDP), puis le .env est synchronisé
                # par station. L'ancien _apply_stack(stations=None) réécrivait
                # toutes les clés avec la stack de la station 1.
                _mixed_up = str(IP_ROTATION.get("vpn_stack", "auto") or "auto").lower() == "auto" and bool(
                    IP_ROTATION.get("auto_mixed_stacks", True)
                )
                # Ne pas convertir une flotte homogène en flotte mixte lors
                # d'un simple upscale. Le mode mixte s'applique si la flotte
                # existante est DÉJÀ hétérogène (boot mixed) ; sinon la
                # nouvelle station rejoint la stack commune.
                _existing_stacks = {
                    str(getattr(_m, "_stack_effective", "") or "")
                    for _m in managers[:old_n]
                    if getattr(_m, "_stack_effective", None)
                }
                _mixed_existing = len(_existing_stacks) > 1
                if _mixed_up and _mixed_existing:
                    for _m in managers[old_n:]:
                        try:
                            _m.apply_mixed_slot()
                        except Exception:
                            pass
                elif _existing_stacks:
                    _common_stack = next(iter(_existing_stacks))
                    for _m in managers[old_n:]:
                        try:
                            _m._stack = _common_stack
                            _m._stack_effective = _common_stack
                        except Exception:
                            pass
                if managers:
                    managers[0]._sync_stack_env({m._station: m._stack_effective for m in managers})
                # [fix] Parallélise les compose up — 1→10 en // (gain 5-40s, 1 clic suffit)
                # Use connect() for new stations so the container is actually up (start() only schedules background task)
                if managers[old_n:]:
                    new_managers = managers[old_n:]
                    # start() for all to init watchdog/state, then connect() for new ones to block until healthy
                    # [fix 09/09] fail-soft comme connect() : une station lente
                    # (compose/docker) ne doit pas faire rollback TOTAL de
                    # l'upscale — le watchdog healera la station fautive.
                    _startable = [m for m in new_managers if getattr(m, "enabled", True)]
                    _start_results = await asyncio.gather(*(m.start() for m in _startable), return_exceptions=True)
                    for _m, _r in zip(_startable, _start_results):
                        if isinstance(_r, Exception):
                            _debug(
                                f"  [vpn] upscale start soft-failed "
                                f"(station {getattr(_m, '_station', '?')}, watchdog will heal): {_r}"
                            )
                    # Now actually bring up the new tunnels (blocking) — real VPNManager has _compose_up, stub (tests) does not
                    connect_tasks = []
                    for m in new_managers:
                        if not getattr(m, "enabled", True):
                            continue
                        if getattr(m, "proxy_mode", "vpn") != "vpn":
                            continue
                        # real manager has _compose_up / connect, stub does not
                        if hasattr(m, "_compose_up") and hasattr(m, "connect"):
                            connect_tasks.append(m.connect())
                    if connect_tasks:
                        # Fail-soft: a new station may be unhealthy for 120s (WG UDP blocked,
                        # DNS timeout, MTU) — the watchdog will heal it (re-pin, protocol
                        # flip udp->tcp). Hot-reload must not rollback the station_count
                        # because of a transient tunnel health — it would leave config
                        # and runtime desynced and block scaling. Gather with
                        # return_exceptions and log, but keep the new registry.
                        results = await asyncio.gather(*connect_tasks, return_exceptions=True)
                        for _r in results:
                            if isinstance(_r, Exception):
                                _debug(f"  [vpn] upscale connect soft-failed (watchdog will heal): {_r}")
            except Exception as e:
                # rollback to old_n — config stays at old_n, runtime converges
                _debug(f"  [vpn] upscale {old_n}→{new_n} failed, rollback: {e}")
                # [audit watchdog 2026-10-30] Les managers créés avant
                # l'échec ont déjà un watchdog (setter enabled) et peut-être
                # un conteneur : les arrêter AVANT de restaurer la registry,
                # sinon ils continuent à recréer leur tunnel hors registry.
                for _orphan in (m for m in managers if m not in _snapshot):
                    try:
                        await _orphan.stop()
                    except Exception:
                        pass
                    try:
                        if hasattr(_orphan, "stop_container"):
                            await _orphan.stop_container()
                    except Exception:
                        pass
                shared_state.vpn_managers = _snapshot
                _sync_station_supervisors(shared_state)
                pool = getattr(shared_state, "free_ip_pool", None)
                if pool is not None:
                    try:
                        pool.set_stations(_snapshot)
                    except Exception:
                        pass
                watcher = getattr(shared_state, "docker_event_watcher", None)
                if watcher is not None:
                    try:
                        watcher.set_managers({m._docker_container: m for m in _snapshot})
                    except Exception:
                        pass
                shared_state.vpn_manager = _snapshot[0] if _snapshot else None
                shared_state.vpn_manager_2 = _snapshot[1] if len(_snapshot) >= 2 else None
                raise
        else:
            pool = getattr(shared_state, "free_ip_pool", None)
            if pool is not None:
                # [plan 18/08 §2.3] cancel + await (5 s cap) the retired
                # stations' in-flight rotations BEFORE their containers are
                # stopped/removed — a rotation must not land on a container
                # that stop_container is about to delete.
                await pool.cancel_rotations([m._station for m in managers[new_n:]])
            # [fix] Parallélise les stops (même gain en downscale) + garde-fou rm -f
            _retired = managers[new_n:]
            if _retired:
                # [plan v10 §14.1.2 P0] abandon COOPÉRATIF des rotations manager
                # encore en vol (shield connect_next) AVANT stop_container —
                # sinon l'implémentation détachée recréait le conteneur condamné.
                await asyncio.gather(
                    *(m.request_rotation_cancel(cap=5.0) for m in _retired),
                    return_exceptions=True,
                )
                await asyncio.gather(*(m.stop() for m in _retired))
                _stop_order = list(reversed(_retired))
                _stop_results = await asyncio.gather(*(m.stop_container() for m in _stop_order), return_exceptions=True)
                # [roadmap] Le rm -f de secours ne s'exécute QUE si
                # stop_container a échoué : il était auparavant relancé pour
                # chaque station saine (2 rm -f + faux log « orphan »).
                _orphans = [m for m, _res in zip(_stop_order, _stop_results) if isinstance(_res, Exception)]
            else:
                _orphans = []
            for m in _orphans:
                try:
                    import subprocess as _sp

                    # [plan v10 §14.1.19] subprocess.run DIRECT dans ce handler
                    # async gelait l'event loop jusqu'à 10s × N stations — tous
                    # les flux LLM en cours stagnaient pendant le hot-reload.
                    await asyncio.to_thread(
                        _sp.run,
                        ["docker", "rm", "-f", m._docker_container],
                        capture_output=True,
                        timeout=10,
                        creationflags=0x08000000 if __import__("sys").platform == "win32" else 0,
                    )
                except Exception:
                    pass
                _debug(f"  [vpn] orphan garde-fou rm -f {m._docker_container}")
            managers = managers[:new_n]
            shared_state.vpn_managers = managers
            _sync_station_supervisors(shared_state)
            try:
                if managers:
                    managers[0]._sync_stack_env({m._station: m._stack_effective for m in managers})
            except Exception:
                pass
            pool = getattr(shared_state, "free_ip_pool", None)
            if pool is not None:
                pool.set_stations(managers)
        watcher = getattr(shared_state, "docker_event_watcher", None)
        if watcher is not None:
            watcher.set_managers({m._docker_container: m for m in managers})
        # Retro-compat aliases converge too
        shared_state.vpn_manager = managers[0]
        shared_state.vpn_manager_2 = managers[1] if len(managers) >= 2 else None
        # [plan v2 auto-sync] derive AFTER set_stations+watcher, persist LAST
        # Strict: shared_state → pool.set_stations → watcher → derive → persist
        _auto = bool(IP_ROTATION.get("auto_max_free_attempts", True))
        if _auto:
            try:
                _eff = effective_free_max_attempts()
                IP_ROTATION["max_free_attempts"] = _eff
            except Exception:
                _eff = max(1, min(int(IP_ROTATION.get("max_free_attempts", 2) or 2), 5))
                IP_ROTATION["max_free_attempts"] = _eff
        else:
            # Mode manuel : persist le choix opérateur (1–3), pas le budget
            # effectif élargi par strict_free.
            _eff = max(1, min(3, int(IP_ROTATION.get("max_free_attempts", 2) or 2)))
            IP_ROTATION["max_free_attempts"] = _eff
        from dashboard.api import _persist_vpn_config

        _res = _persist_vpn_config({"station_count": new_n, "max_free_attempts": _eff})
        if asyncio.iscoroutine(_res):
            await _res
        _debug(f"  [vpn] station_count hot-reload {old_n} → {new_n} ({len(managers)} active) effective_max={_eff}")


# ── Debug helpers ──────────────────────────────────────────────────


def _sanitize_headers(headers) -> dict:
    """Mask sensitive header values for debug logging."""
    safe = dict(headers)
    for key in ("x-api-key", "Authorization"):
        if key in safe:
            val = safe[key]
            safe[key] = val[:8] + "..." + val[-4:] if len(val) > 16 else "***"
    return safe


def _truncate(body, max_len=None) -> str:
    if max_len is None:
        max_len = yaml_get("debug", "truncate_max", 2000)
    """Pretty-print a body for debug logging, truncated to max_len chars."""
    try:
        # Borné : sérialisation compacte orjson puis slice — ne jamais payer
        # un json.dumps(indent=2) complet juste pour en garder max_len chars.
        text = _json_dumps_str(body)
    except Exception:
        text = str(body)
        return text[:max_len] + f"... [+{max(0, len(text) - max_len)} chars truncated]"
    if len(text) > max_len:
        return text[:max_len] + f"\n... [{len(text) - max_len} chars truncated]"
    return text


# Secret-masking patterns for log redaction (finding [40]).
# Applied to every logged response/request body so secrets echoed by
# upstream (429/401/403 bodies, error payloads) never reach debug.log.
_REDACT_PATTERNS = [
    # OpenAI-style API keys (sk-...)
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b"), "sk-***"),
    # Bearer tokens
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._\-]{16,}"), r"\1***"),
    # Sensitive header values in logged text: "x-api-key": "v", Authorization: v, cookie: v
    (
        re.compile(r'(?i)("?(?:x-api-key|authorization|cookie|set-cookie)"?\s*[:=]\s*"?)[^"\s,}]{4,}'),
        r"\1***",
    ),
    # JSON fields / query params: api_key=..., apikey: ...
    (re.compile(r'(?i)\b(api[_-]?key\s*[:=]\s*"?)[^"\s,}]{4,}'), r"\1***"),
    # IDs de session/requête opencode (ses_/msg_ temporels, sticky routing) :
    # pas des clés paid, mais identifiants persistés en clair sinon (format
    # _mint_oc_id : préfixe + 12 hex + 14 base62). Couvre aussi les valeurs
    # prompt_cache_key / x-opencode-session dans les dumps.
    (re.compile(r"\b(ses_[0-9a-f]{12})[A-Za-z0-9]{14}\b"), r"\1***"),
    (re.compile(r"\b(msg_[0-9a-f]{12})[A-Za-z0-9]{14}\b"), r"\1***"),
]


# Pré-test littéral : la très grande majorité des corps (conversations
# d'agent, sorties d'outils) ne contient AUCUN secret. Les 6 regex coûtent
# ~5,5 ms / 100 Ko ; ce test (~0,2 ms) permet de sortir sans les exécuter.
# ``\bsk-`` est vérifié par ``_has_bounded_token`` pour éviter les faux
# positifs « task- », « risk- », « disk- » sans payer un re.search par octet.
_REDACT_MARKERS_CI = ("bearer", "x-api-key", "authorization", "cookie", "api_key", "api-key", "apikey")


def _has_bounded_token(text: str, token: str) -> bool:
    """True si ``token`` apparaît après une frontière de mot (équiv. ``\\b``)."""
    i = text.find(token)
    while i >= 0:
        if i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_"):
            return True
        i = text.find(token, i + 1)
    return False


def _redact(text, max_len=None) -> str:
    """Mask secrets (API keys, bearer tokens, sensitive header values) in log text."""
    if text is None:
        return ""
    if isinstance(text, bytes):
        text = text.decode("utf-8", errors="replace")
    elif not isinstance(text, str):
        text = str(text)
    if not (_has_bounded_token(text, "sk-") or _has_bounded_token(text, "ses_") or _has_bounded_token(text, "msg_")):
        low = text.lower()
        if not any(m in low for m in _REDACT_MARKERS_CI):
            if max_len is not None and len(text) > max_len:
                return text[:max_len] + f"... [{len(text) - max_len} chars truncated]"
            return text
    for pat, repl in _REDACT_PATTERNS:
        text = pat.sub(repl, text)
    if max_len is not None and len(text) > max_len:
        return text[:max_len] + f"... [{len(text) - max_len} chars truncated]"
    return text


# ── Response Cache (non-streaming only) ──────────────────────────
# [Phase 2 refonte] Implémentation extraite vers server/cache.py (pur, DI :
# debug_fn + dumps_str_fn injectés). Les noms historiques restent exposés ici
# (seams de test oc._response_cache / oc._ResponseCache).
from server.cache import ResponseCache as _ResponseCache  # noqa: E402

# [audit 2026-10-30] Honor cache.max_size/cache.ttl instead of relying on
# defaults that happened to match; editing config.yaml used to do nothing.
try:
    _response_cache_max_size = max(1, int(yaml_get("cache", "max_size", 1000) or 1000))
except Exception:
    _response_cache_max_size = 1000
try:
    _response_cache_ttl = max(1.0, float(yaml_get("cache", "ttl", 300) or 300))
except Exception:
    _response_cache_ttl = 300.0
_response_cache = _ResponseCache(
    max_size=_response_cache_max_size,
    ttl=_response_cache_ttl,
    debug_fn=_debug,
    dumps_str_fn=_json_dumps_str,
)


def _response_cache_namespace(request, model_id: str, endpoint: str | None, kind: str) -> str:
    """Namespace de cache : tout ce qui n'est pas dans le corps.

    [audit 2026-10-30] Le cache était global et ne hachait que le JSON : le
    même corps posté sur ``/v1/messages`` et ``/v1/chat/completions`` (ou par
    deux tenants) recevait la réponse de l'autre protocole. On y met le chemin,
    le modèle résolu, l'endpoint/jambe, le type de handler et un hash des
    en-têtes qui changent la conversion (auth, betas, versions).
    """
    import hashlib as _hashlib

    parts = [
        str(kind or ""),
        getattr(getattr(request, "url", None), "path", "") or "",
        str(model_id or ""),
        str(endpoint or ""),
    ]
    for _h in (
        "authorization",
        "x-api-key",
        "anthropic-beta",
        "anthropic-version",
        "openai-beta",
        # [audit 2026-10-30] Official session/sub-session identity: two
        # sessions with the same short body must not share a response.
        "x-opencode-session-id",
        "x-session-affinity",
        "x-session-id",
        "x-opencode-session",
    ):
        _v = ""
        try:
            _v = request.headers.get(_h) or ""
        except Exception:
            _v = ""
        if _v:
            parts.append(f"{_h}={_hashlib.blake2b(_v.encode('utf-8', 'replace'), digest_size=8).hexdigest()}")
    return "|".join(parts)


# ── [live-models] Notices clients + boucle de rafraîchissement ──────────────


def _live_clients_for_model_sync(model_id: str, days: int = 30, limit: int = 500) -> list[dict]:
    """Clients (IP/alias) qui ont réellement utilisé ``model_id`` récemment.

    Lecture bornée et indexée par ``model``/``original_model``. Fail-soft :
    une base indisponible rend une liste vide (aucune notice inventée).
    """
    try:
        cutoff = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=max(1, int(days)))).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        conn = _db_conn()
        lock = _db_commit_lock
        if conn is None or lock is None:
            return []
        with lock:
            rows = conn.execute(
                "SELECT DISTINCT client_ip, account_alias FROM requests "
                "WHERE (model = ? OR original_model = ?) AND timestamp >= ? "
                "LIMIT ?",
                (model_id, model_id, cutoff, max(1, int(limit))),
            ).fetchall()
        out: list[dict] = []
        for row in rows:
            try:
                ip = row["client_ip"] or ""
                alias = row["account_alias"] or ""
            except Exception:
                ip = row[0] if len(row) > 0 else ""
                alias = row[1] if len(row) > 1 else ""
            if ip or alias:
                out.append({"client_ip": ip, "account_alias": alias})
        return out
    except Exception as exc:
        _debug(f"  [live-models] clients lookup failed for {model_id!r}: {exc}")
        return []


def _record_live_deprecation_notices_sync(notified: list[str]) -> int:
    """Enregistre les notices des clients touchés par un retrait."""
    clients_by_model: dict[str, list[dict]] = {}
    for model_id in notified or ():
        clients = _live_clients_for_model_sync(model_id)
        if clients:
            clients_by_model[model_id] = clients
    if not clients_by_model:
        return 0
    created = _cfg_live.record_deprecation_notices(clients_by_model)
    return len(created)


def _publish_live_models_event(result: dict) -> None:
    """Pousse l'événement SSE consommé par le pop-up du dashboard."""
    event = result.get("event") if isinstance(result.get("event"), dict) else None
    if not event:
        return
    try:
        from dashboard.events import get_event_manager

        get_event_manager().publish(
            "models_updated",
            {
                "count": len(MODELS),
                "revision": result.get("revision"),
                "added": list(event.get("added") or ()),
                "removed": list(event.get("removed") or ()),
                "deprecated": list(event.get("deprecated") or ()),
                "unavailable": list(event.get("unavailable") or ()),
                "migrated": list(event.get("migrated") or ()),
                "notified": list(event.get("notified") or ()),
                "notified_clients": int(event.get("notified_clients") or 0),
                "partial": bool(event.get("partial")),
                "at": event.get("at"),
            },
        )
    except Exception:
        pass


async def _process_live_models_result(result: dict) -> int:
    """Notifie les clients concernés puis publie l'événement dashboard."""
    if not isinstance(result, dict) or not result.get("ok"):
        return 0
    notified = list(result.get("notified") or ())
    created = 0
    if notified and _cfg_settings.LIVE_MODELS_NOTIFY_CLIENTS:
        created = await asyncio.to_thread(_record_live_deprecation_notices_sync, notified)
    if result.get("changed"):
        try:
            _event = result.get("event")
            if isinstance(_event, dict):
                _event["notified_clients"] = int(created or 0)
        except Exception:
            pass
        _publish_live_models_event(result)
        try:
            _log(
                f"  [live-models] ajout={len(result.get('added') or ())} "
                f"retrait={len(result.get('removed') or ())} "
                f"migration={len(result.get('migrated') or ())} "
                f"notices={created} revision={result.get('revision')}"
            )
        except Exception:
            pass
    return created


async def _live_models_refresh_once(force_catalog: bool = False) -> dict:
    """Singleflight : un seul relevé à la fois."""
    lock = getattr(app.state, "_live_models_lock", None)
    if lock is None:
        app.state._live_models_lock = asyncio.Lock()
        lock = app.state._live_models_lock
    async with lock:
        result = await asyncio.to_thread(_cfg_settings.refresh_live_models_sync, bool(force_catalog))
        await _process_live_models_result(result)
        if result.get("changed"):
            # Le compteur de clients notifiés est ajouté par _process ; on
            # réécrit l'état pour que le dashboard puisse l'afficher après
            # un redémarrage (rattrapage par `revision`).
            try:
                _cfg_settings._save_live_models_persisted()
            except Exception:
                pass
        return result


async def _live_models_loop():
    """Rafraîchit le catalogue vivant à intervalle court (défaut 300 s)."""
    while True:
        try:
            interval = int(
                yaml_get(
                    "live_models",
                    "interval",
                    _cfg_settings.LIVE_MODELS_INTERVAL,
                )
                or _cfg_settings.LIVE_MODELS_INTERVAL
            )
            if interval < 60:
                interval = 60
            jitter = 0.9 + random.random() * 0.2
            sleep_s = interval * jitter
            try:
                _cfg_live.set_next_refresh(
                    (datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=sleep_s)).isoformat()
                )
            except Exception:
                pass
            await asyncio.sleep(sleep_s)
            if not _cfg_settings.LIVE_MODELS_ENABLED:
                continue
            await _live_models_refresh_once()
        except asyncio.CancelledError:
            break
        except Exception as exc:
            _debug(f"  [live-models] loop error: {type(exc).__name__}: {exc}")
            await asyncio.sleep(60)


async def _warp_rotation_watchdog():
    """Tourne même sans requête : un bucket épuisé déclenche la rotation."""
    while True:
        try:
            await asyncio.sleep(30)
            pool = _free_ip_pool
            if pool is None:
                continue
            started = pool.rotate_exhausted_managed()
            if started:
                _debug(f"  [warp-rotate] watchdog started {started} rotation(s)")
        except asyncio.CancelledError:
            break
        except Exception as exc:
            _debug(f"  [warp-rotate] watchdog error: {type(exc).__name__}: {exc}")


def _catalog_warp_target(option):
    """Résout ``(pool, endpoint)`` WARP visé par une option du catalogue.

    Un conteneur WARP expose **deux** entrées (IPv4 et IPv6) partageant le même
    ``container`` et le même port : matcher par container d'abord renvoyait
    toujours l'IPv4, donc l'option IPv6 était sondée sur l'egress IPv4 et la
    preuve 200 était écrite pour la mauvaise IP. On préfère donc une égalité
    exacte d'``egress_ip`` (discriminant le couple de familles) et on ne
    retombe sur le container qu'en l'absence de correspondance d'IP.
    """
    try:
        import shared_state as _ss

        pool = getattr(_ss, "free_ip_pool", None)
    except Exception:
        pool = None
    eps = getattr(pool, "_socks5_eps", None) or []
    wanted = str(getattr(option, "egress_ip", "") or "")
    warps = [ep for ep in eps if str(getattr(ep, "provider", "")).lower() == "warp"]
    if wanted:
        for endpoint in warps:
            if str(getattr(endpoint, "egress_ip", "") or "") == wanted:
                return pool, endpoint
    for endpoint in warps:
        if str(getattr(endpoint, "container", "") or "") == str(option.station):
            return pool, endpoint
    return pool, None


def _note_catalog_probe_proof(pool, endpoint, outcome, model: str, ip: str = "") -> None:
    """Une sonde free-gate réelle vaut preuve ledger (Principe VII).

    Le scheduler du catalogue envoie déjà le wire free réel à travers chaque
    tunnel WARP. Sans ce report, la preuve ``(modèle, IP)`` restait dans le
    catalogue seulement : ``_provider_has_free_bucket("warp", modèle)``
    répondait « unproven » et WARP n'était jamais sélectionné. Seuls un 200 ou
    un 429 réellement observés sont reportés — aucune preuve n'est inventée.
    """
    status = int(getattr(outcome, "status", 0) or 0)
    if pool is None or endpoint is None or status not in (200, 429):
        return
    try:
        pool.note_model_ip(
            model,
            endpoint,
            status,
            ip=ip or None,
            body=getattr(outcome, "body", None) or None,
        )
    except Exception:
        return


def _free_gate_probe_allowed(pool, egress_ip, model: str) -> bool:
    """[2026-11-30] Ne JAMAIS re-sonder une IP déjà à 429 actif.

    Le gateway renvoie `Retry-After` ~4-5 h. Une sonde toutes les 30 min
    **re-armait la fenêtre** et l'IP ne se libérait jamais. Tant que le reset
    n'est pas écoulé, la sonde est interdite (elle ne peut que re-429).
    """
    ip = str(egress_ip or "").strip()
    if not ip:
        return True
    try:
        ledger = pool._get_ledger() if pool is not None else None
        if ledger is not None:
            ok, why = ledger.usable(ip, model)
            if not ok and str(why or "") in (
                "daily-bucket-exhausted",
                "daily-bucket-reserve",
            ):
                return False
    except Exception:
        pass
    try:
        from free import ip_state as _ipst

        for state in _ipst.store().get_any(ip):
            if (
                str(getattr(state, "state", "")) in ("spent", "burned")
                and not state.reset_elapsed()
            ):
                return False
    except Exception:
        pass
    return True


def _catalog_nordvpn_target(option):
    """Résout ``(pool, manager)`` NordVPN visé par le catalogue."""
    try:
        import shared_state as _ss

        pool = getattr(_ss, "free_ip_pool", None)
        managers = list(getattr(_ss, "vpn_managers", None) or [])
    except Exception:
        return None, None
    for index, manager in enumerate(managers, 1):
        if f"station-{index}" == str(option.station):
            return pool, manager
    return pool, None


async def _catalog_warp_probe(option):
    from free.egress_probes import DEFAULT_PROBE_MODEL, probe_proxy_free_gate

    pool, endpoint = _catalog_warp_target(option)
    url = str(getattr(endpoint, "socks5_url", "") or "") if endpoint is not None else ""
    if not url:
        return None
    egress = ""
    if endpoint is not None:
        egress = str(
            getattr(endpoint, "egress_ip", "")
            or getattr(endpoint, "current_ip", "")
            or ""
        )
    if not egress:
        egress = str(option.egress_ip or "")
    if not _free_gate_probe_allowed(pool, egress, DEFAULT_PROBE_MODEL):
        return None
    outcome = await probe_proxy_free_gate(
        url,
        provider="warp",
        egress_ip=egress,
        label=f"warp:{option.station}",
        model=DEFAULT_PROBE_MODEL,
    )
    _note_catalog_probe_proof(pool, endpoint, outcome, DEFAULT_PROBE_MODEL, egress)
    return outcome


async def _catalog_nordvpn_probe(option):
    from free.egress_probes import DEFAULT_PROBE_MODEL, probe_proxy_free_gate

    pool, manager = _catalog_nordvpn_target(option)
    url = str(getattr(manager, "socks5_url", "") or "") if manager is not None else ""
    if not url:
        return None
    egress = ""
    if manager is not None:
        egress = str(
            getattr(manager, "current_ip", "")
            or getattr(manager, "egress_ip", "")
            or ""
        )
    if not egress:
        egress = str(option.egress_ip or "")
    if not _free_gate_probe_allowed(pool, egress, DEFAULT_PROBE_MODEL):
        return None
    outcome = await probe_proxy_free_gate(
        url,
        provider="nordvpn",
        egress_ip=egress,
        label=f"nordvpn:{option.station}",
        model=DEFAULT_PROBE_MODEL,
    )
    _note_catalog_probe_proof(pool, manager, outcome, DEFAULT_PROBE_MODEL, egress)
    return outcome


def _catalog_station_rows() -> list[dict]:
    """NordVPN stations as the catalog sees them (read-only, no session)."""

    try:
        import shared_state as _ss

        managers = list(getattr(_ss, "vpn_managers", None) or [])
    except Exception:
        return []
    rows: list[dict] = []
    for index, manager in enumerate(managers, 1):
        try:
            status = manager.get_status() if hasattr(manager, "get_status") else {}
        except Exception:
            status = {}
        if not isinstance(status, dict):
            status = {}
        rows.append(
            {
                "station": f"station-{status.get('station') or index}",
                "server": str(status.get("current_server") or ""),
                "egress_ip": str(status.get("current_ip") or status.get("ip") or ""),
                "status": str(status.get("vpn_status") or status.get("status") or "").lower(),
                "auth_failed": str(status.get("vpn_status") or "").lower()
                in ("auth_failed", "unauthorized"),
            }
        )
    return rows


# [025 T025] Boot extrait vers server/lifespan.py (lifespan + superviseurs).
# La façade injecte un proxy runtime résolu À L'APPEL : les monkeypatches de
# test sur les globales d'opencode (oc._debug, oc._db_conn, ...) restent actifs.
class _LifespanRuntimeProxy:
    def __getattr__(self, name):
        return globals()[name]

    def set(self, name, value) -> None:
        globals()[name] = value


from server.lifespan import bind_runtime as _bind_lifespan_runtime  # noqa: E402
from server.lifespan import lifespan as lifespan  # noqa: E402

_bind_lifespan_runtime(_LifespanRuntimeProxy())


app = FastAPI(lifespan=lifespan)


# ── Boot probes (Phase 1 — définitives) ──
# /healthz = liveness pure (jamais I/O ni DB) ; /readyz = readiness warmup ;
# /startupz = temps écoulé depuis BOOT_T0.
@app.get("/healthz")
async def healthz():
    return {"status": "ok", "boot_s": round(time.monotonic() - BOOT_T0, 2)}


@app.get("/readyz")
async def readyz():
    # Phase 1 définitive : ready quand le yield est passé ET que les gates
    # de fond sont résolues ; degraded reflète l'état réel (jamais 503
    # global — X-Degraded: warming pendant le warmup).
    #
    # [Phase 6] --ready-timeout N : au-delà du budget, les gates non résolues
    # sont déclarées « degraded » au lieu de laisser /readyz en warming
    # indéfini (un opérateur qui a fixé un budget veut un verdict, pas une
    # attente sans fin). 0 (défaut) = attente illimitée, comportement historique.
    try:
        import shared_state as _ss

        docker = getattr(_ss, "docker_ready", None)
        fanout = getattr(_ss, "boot_fanout_task", None)
        fanout_done = fanout is None or bool(getattr(fanout, "done", lambda: True)())
    except Exception:
        docker, fanout_done = None, False
    degraded = {}
    # [Phase 6] Un mode explicitement désactivé par l'opérateur (--no-docker /
    # --no-vpn) n'est PAS une dégradation : c'est la configuration demandée.
    # Sans cette exception, `--no-docker` faisait répondre /readyz
    # `ready:false, degraded:{docker:unavailable}` à vie (constaté en boot réel
    # sur :4010) — un orchestrateur aurait vu le proxy éternellement non prêt
    # alors qu'il fonctionne exactement comme demandé.
    if not BOOT_OPTS.get("no_docker"):
        if docker is None:
            degraded["docker"] = "warming"
        elif docker is False:
            degraded["docker"] = "unavailable"
    if not fanout_done and not BOOT_OPTS.get("no_vpn"):
        degraded["vpn"] = "starting"
    _rt = float(BOOT_OPTS.get("ready_timeout") or 0.0)
    if _rt > 0 and degraded and (time.monotonic() - BOOT_T0) > _rt:
        degraded = dict.fromkeys(degraded, f"timeout (>{_rt:g}s)")
    ready = bool(getattr(app.state, "_boot_ready", False)) and not degraded
    headers = {}
    if not ready and not degraded:
        degraded = dict(getattr(app.state, "_boot_degraded", {}) or {"boot": "lifespan running"})
    if not ready:
        headers["X-Degraded"] = "warming"
    return JSONResponse(
        status_code=200,
        content={
            "ready": ready,
            "degraded": degraded,
            "boot_s": round(time.monotonic() - BOOT_T0, 2),
            "opts": dict(BOOT_OPTS),
        },
        headers=headers,
    )


# ── Gate VPN-dépendant (Phase 6) ──
# Un proxy dont la flotte VPN n'est pas encore prête ne peut pas servir un
# modèle « free » (il exige un tunnel) : répondre l'erreur métier habituelle
# (« no usable VPN station ») est trompeur — le client comprend « c'est cassé »
# au lieu de « attends 20 s ». On renvoie donc un 503 explicite AVEC
# Retry-After, uniquement pendant le warmup et uniquement sur les modèles free.
#
# ASGI PUR, jamais BaseHTTPMiddleware : ce dernier bufferise les réponses et
# casserait le streaming SSE, qui est la raison d'être du proxy. Hors warmup
# (cas normal), le middleware ne fait qu'un test de booléen + un appel direct
# `await self.app(...)` : aucun enrobage, aucun coût mesurable. Le corps de la
# requête n'est lu QUE pendant le warmup, et seulement sur les chemins gatés.
_VPN_GATED_PREFIXES = ("/v1/messages", "/v1/chat/completions", "/anthropic/v1/messages")
_VPN_GATE_RETRY_AFTER = 5
_VPN_GATE_POLL_S = 0.25
_VPN_GATE_DEFAULT_WAIT_S = 45.0
_VPN_GATE_LOGGER = logging.getLogger("vpn_gate")


def _vpn_gate_log(level: int, msg: str, *args) -> None:
    """Journalise une décision du gate sans polluer debug.log en pytest."""
    if under_test():
        return
    try:
        _VPN_GATE_LOGGER.log(level, msg, *args)
    except Exception:
        pass


def _vpn_gate_wait_s() -> float:
    """Budget pendant lequel une requête free attend son premier tunnel.

    Le gate ne doit plus répondre 503 dès qu'une station est routable : il
    attend ``ip_rotation.boot_gate_wait_s`` (défaut 45 s, borné 0..300). Une
    valeur 0 restaure l'ancien comportement (rejet immédiat).
    """
    try:
        raw = (IP_ROTATION or {}).get("boot_gate_wait_s", _VPN_GATE_DEFAULT_WAIT_S)
        return max(0.0, min(300.0, float(raw)))
    except (TypeError, ValueError):
        return _VPN_GATE_DEFAULT_WAIT_S


def _vpn_usable_station_count() -> int:
    """Nombre de stations routables MAINTENANT (0 si état illisible).

    C'est la source de vérité du gate : le boot_fanout « done » ne dit rien
    sur la disponibilité réelle (il attend toutes les stations + le stagger).
    Une station déjà connected/degraded avec une IP suffit à servir un free.
    Fail-open : toute erreur → 0, décision prise par le fallback managers.
    """
    try:
        import shared_state as _ss

        pool = getattr(_ss, "free_ip_pool", None)
        counter = getattr(pool, "usable_station_count", None)
        if callable(counter):
            return max(0, int(counter()))
        # Fallback (pool pas encore publié / double de test) : lecture directe
        # des managers. Volontairement conservateur (status + IP), sans quota.
        count = 0
        for manager in list(getattr(_ss, "vpn_managers", None) or []):
            if getattr(manager, "_disabled", False):
                continue
            status = str(
                getattr(manager, "status", None) or getattr(manager, "_status", None) or ""
            )
            if status in ("connected", "degraded") and getattr(manager, "current_ip", None):
                count += 1
        return count
    except Exception:
        return 0


def _vpn_warmup_gate_active() -> bool:
    """True seulement si une requête free ne peut pas être servie MAINTENANT.

    Conditions cumulatives : VPN activé, flotte en cours de boot, budget
    ``ready_timeout`` non dépassé, et **zéro station routable**. Dès qu'un
    tunnel est utilisable, le gate est inerte même si le fan-out continue de
    démarrer les autres stations — c'était la cause du 503 alors que la flotte
    répondait déjà.

    Fail-open à chaque étape : toute erreur d'introspection → False (le
    middleware laisse passer, jamais de blocage du trafic par un bug de gate).
    """
    try:
        if not IP_ROTATION.get("enabled"):
            return False
        if BOOT_OPTS.get("no_vpn") or IP_ROTATION.get("_fail_closed"):
            return False
        import shared_state as _ss

        fanout = getattr(_ss, "boot_fanout_task", None)
        if fanout is None:
            return False
        if bool(getattr(fanout, "done", lambda: True)()):
            return False
        _rt = float(BOOT_OPTS.get("ready_timeout") or 0.0)
        if _rt > 0 and (time.monotonic() - BOOT_T0) > _rt:
            return False  # budget dépassé → on ne bloque plus, erreur métier normale
        # [fix 2026-11-01] Le vrai critère : un tunnel routable existe déjà ?
        # Les 7 stations étaient connected ~9 s après le boot, mais le fan-out
        # (stagger + start de chaque station) continuait → 503 injustifié.
        return _vpn_usable_station_count() == 0
    except Exception:
        return False


async def _vpn_gate_wait(timeout: float) -> None:
    """Attend qu'un tunnel devienne routable, au plus ``timeout`` secondes.

    La requête free n'est plus rejetée à la première milliseconde du boot :
    on laisse la station déjà en cours de connexion aboutir. Dès que le gate
    devient inactif (tunnel trouvé, fan-out terminé ou budget boot dépassé),
    l'appelant rejoue la requête normalement.
    """
    deadline = time.monotonic() + max(0.0, timeout)
    while time.monotonic() < deadline:
        if not _vpn_warmup_gate_active():
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        await asyncio.sleep(min(_VPN_GATE_POLL_S, remaining))


def _vpn_gate_message() -> str:
    """Message actionnable selon l'état réel (docker down ≠ simple warmup)."""
    try:
        import shared_state as _ss

        if getattr(_ss, "docker_ready", None) is False:
            return (
                "Docker daemon unavailable — free models need a tunnel. "
                "Start Docker Desktop, then retry."
            )
    except Exception:
        pass
    return "VPN fleet still starting — free models need a tunnel. Retry shortly."


def _is_free_model_route(model: str) -> bool:
    """Le modèle est-il servi par la voie « free » (tunnel obligatoire) ?

    Cœur pur : ``config/free_policy.is_free_subject``. Un mapping **explicite**
    de ``free_model_map`` est souverain (décision humaine) : il rend la route
    free quel que soit le mode de substitution. La politique ne s'applique
    qu'aux candidats automatiques. Le wrapper ne garde que la lecture des
    globales et le fail-soft historique.

    Modèle inconnu/illisible → False : on ne bloque jamais par défaut (le pire
    cas est l'erreur métier historique, jamais un 503 injustifié).
    """
    if not model:
        return False
    try:
        return _is_free_subject(
            model,
            free_models=getattr(_cfg_settings, "FREE_MODELS", None),
            free_model_map=FREE_MODEL_MAP,
            policy=_cfg_settings.get_free_substitution_policy(),
        )
    except Exception:
        return str(model).endswith("-free")


def _vpn_gate_payload(path: str, retry: int) -> dict:
    """Corps d'erreur au format du protocole de la route (SDK-compatible)."""
    message = _vpn_gate_message()
    if path.startswith("/v1/chat/completions"):
        return {
            "error": {
                "message": message,
                "type": "vpn_warming",
                "code": "vpn_warming",
            },
            "degraded": {"vpn": "starting"},
            "retry_after": retry,
        }
    return {
        "type": "error",
        "error": {
            "type": "vpn_warming",
            "message": message,
        },
        "degraded": {"vpn": "starting"},
        "retry_after": retry,
    }


class VpnWarmupGateMiddleware:
    """503 + Retry-After sur les modèles free pendant le warmup VPN (ASGI pur)."""

    def __init__(self, app):
        self.app = app

    async def _forward(self, scope, receive, send, body: bytes) -> None:
        """Rejoue le corps déjà lu puis délègue à l'application."""
        replayed: dict[str, bool] = {"done": False}

        async def _replay(_msg=None):
            if not replayed["done"]:
                replayed["done"] = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, _replay, send)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not _vpn_warmup_gate_active():
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        if not path.startswith(_VPN_GATED_PREFIXES) or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return

        # Warmup + chemin gaté : on lit le corps UNE fois pour connaître le
        # modèle, en le rejouant ensuite à l'application (sinon la requête
        # arriverait vide). Borné par la taille réelle du corps envoyé.
        chunks: list[bytes] = []
        more = True
        while more:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunks.append(message.get("body", b""))
            more = bool(message.get("more_body", False))
        body = b"".join(chunks)

        model = ""
        if body:
            try:
                model = str((_json_loads(body) or {}).get("model") or "")
            except Exception:
                model = ""
        if not _is_free_model_route(model):
            await self._forward(scope, receive, send, body)
            return

        # [quota-ledger 2026-11-01] Si toutes les IPs déjà routables ont leur
        # bucket journalier épuisé, attendre un tunnel ne rendra pas de quota :
        # on laisse le chemin free rendre le 429 (reset 00:00 UTC) tout de
        # suite au lieu de bloquer 45 s sur le gate de warmup.
        try:
            import shared_state as _ss_bucket

            _pool_bucket = getattr(_ss_bucket, "free_ip_pool", None)
            if _pool_bucket is not None and hasattr(_pool_bucket, "all_usable_buckets_exhausted"):
                if _pool_bucket.all_usable_buckets_exhausted(model):
                    _vpn_gate_log(
                        logging.INFO,
                        "[gate] free model %r bucket exhausted — no tunnel wait",
                        model,
                    )
                    await self._forward(scope, receive, send, body)
                    return
        except Exception:
            pass

        # [fix 2026-11-01] Attendre un tunnel routable au lieu de rejeter au
        # premier milliseconde du boot. Le client n'a pas de retry : un 503
        # immédiat tue le tour, alors qu'une station était déjà à ~9 s.
        import shared_state as _ss

        waited_from = time.monotonic()
        wait_s = _vpn_gate_wait_s()
        docker_ready = getattr(_ss, "docker_ready", None)
        if wait_s > 0 and docker_ready is not False:
            _vpn_gate_log(
                logging.INFO,
                "[gate] free model %r waiting up to %.0fs for a usable tunnel "
                "(boot+%.1fs, usable=%d)",
                model,
                wait_s,
                time.monotonic() - BOOT_T0,
                _vpn_usable_station_count(),
            )
            await _vpn_gate_wait(wait_s)
            waited = time.monotonic() - waited_from
            if not _vpn_warmup_gate_active():
                _vpn_gate_log(
                    logging.INFO,
                    "[gate] free model %r released after %.2fs (usable=%d, boot+%.1fs)",
                    model,
                    waited,
                    _vpn_usable_station_count(),
                    time.monotonic() - BOOT_T0,
                )
                await self._forward(scope, receive, send, body)
                return
        else:
            waited = 0.0

        try:
            fanout_done = bool(getattr(_ss.boot_fanout_task, "done", lambda: True)())
        except Exception:
            fanout_done = True
        _vpn_gate_log(
            logging.WARNING,
            "[gate] free model %r rejected after %.1fs — no usable tunnel "
            "(docker_ready=%r, fanout_done=%s, boot+%.1fs)",
            model,
            waited,
            docker_ready,
            fanout_done,
            time.monotonic() - BOOT_T0,
        )

        payload = _json_dumps(_vpn_gate_payload(path, _VPN_GATE_RETRY_AFTER))
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(payload)).encode("latin-1")),
            (b"retry-after", str(_VPN_GATE_RETRY_AFTER).encode("latin-1")),
            (b"x-degraded", b"vpn-warming"),
        ]
        await send({"type": "http.response.start", "status": 503, "headers": headers})
        await send({"type": "http.response.body", "body": payload, "more_body": False})


# [Phase 6] Enregistré APRÈS la création de `app` : le gate est le middleware
# le plus EXTERNE (il doit voir les requêtes avant tout traitement). Coût nul
# hors warmup (cf. docstring de la classe).
app.add_middleware(VpnWarmupGateMiddleware)


@app.get("/startupz")
async def startupz():
    return {"boot_s": round(time.monotonic() - BOOT_T0, 2), "ready": bool(getattr(app.state, "_boot_ready", False))}


# ── Traffic Capture (Wireshark-like raw request view) ──────────────
# Enregistré EN PREMIER → middleware le PLUS INTERNE de la pile Starlette :
# les rejets précoces (401 ClientAuth / 413 BodyLimit / 429 RateLimit,
# ajoutés ensuite donc plus externes) ne paient plus la capture. Lazy :
# boot en pur passthrough (enabled=False), activée seulement pendant qu'un
# onglet Traffic regarde (dashboard/api.py §_traffic_apply_lazy, TTL 15 s).
# [Phase 2 refonte] domicile canonique : observability.capture
# (traffic_capture.py = shim).
from observability.capture import TrafficCaptureMiddleware  # noqa: E402  # after middleware setup (app object required)
from observability.capture import capture as _traffic_capture  # noqa: E402

_traffic_capture.configure(
    max_frames=int(yaml_get("traffic", "max_frames", 500)),
    body_cap=int(yaml_get("traffic", "body_cap", 131072)),
    max_bytes=int(yaml_get("traffic", "max_bytes", 33554432)),
)
_traffic_capture.configure(enabled=False)
app.add_middleware(TrafficCaptureMiddleware, capture=_traffic_capture)


# ── [V5.1] Flux amont vide : ne jamais rendre un 200 ─────────────────────────
#
# Défaut mesuré en production : un amont qui répond 200 puis ne produit AUCUN
# octet était rendu au client en **HTTP 200** avec un événement SSE `error`.
# Le client croyait avoir une réponse.
#
# Le proxy fait déjà un peek, mais il attend les **en-têtes** : `__aenter__`
# sous `_TTFBWatchdogTimeout`. Un 200 suivi d'un corps vide le franchit sans
# difficulté.
#
# Ici, on n'essaie pas de lire plus loin (cela changerait le contrat des quatre
# chemins de streaming). On exploite un fait déjà établi par les gardes :
#  * tant qu'aucun octet n'a été produit par le générateur, Starlette n'a pas
#    envoyé les en-têtes ;
#  * donc le statut est ENCORE modifiable.
# Lever cette exception dans ce cas produit un 502 propre au lieu d'un faux 200.
# Si des octets étaient déjà partis, les gardes ne s'appliquent pas et le
# comportement historique (événement `error`) est conservé : on ne coupe jamais
# un flux qui a commencé à livrer.
class EmptyUpstreamStream(RuntimeError):
    """Flux amont terminé sans un seul octet exploitable (V5.1)."""

    status_code = 502
    client_message = "Upstream returned an empty stream (no content produced)"


class UnsupportedModelFamily(RuntimeError):
    """Famille de protocole nommée par le catalogue mais non convertie (V2.5).

    Aujourd'hui `gemini` (10 modèles). Sans ce refus explicite, l'id retombait
    sur l'endpoint chat en protocole `openai` : le client recevait une erreur
    d'amont incompréhensible au lieu de la vraie cause. Un `501` qui nomme le
    modèle et la famille est toujours plus utile qu'un échec ailleurs.
    """

    status_code = 501

    def __init__(self, model: str, family: str):
        self.model = model
        self.family = family
        self.client_message = (
            f"Model {model!r} uses the {family!r} protocol, which this proxy does not convert. "
            f"Use an OpenAI-family or Anthropic-family model instead."
        )
        super().__init__(self.client_message)


# [026/T010 suite] Définition unique dans core.errors (sous-classe
# UpstreamError 502, importée plus bas avec FreeRefusal/UpstreamError) :
# les handlers existants la rendent telle quelle, sans repli paid.


def _can_fail_with_http_status(bytes_sent: bool) -> bool:
    """Peut-on encore changer le statut HTTP ? (pur, testable)

    Vrai seulement si **rien** n'a été envoyé au client : les en-têtes partent
    avec le premier octet, donc avant cela le statut reste libre.
    """
    return not bytes_sent


@app.exception_handler(Exception)
async def debug_exception(request: Request, exc: Exception):
    tb = traceback.format_exc()
    client_ip = _get_client_ip(request)
    _log(f"ERROR {request.method} {request.url.path} from {client_ip}: {type(exc).__name__}: {exc}")
    _debug(f"Traceback (500):\n{tb}")
    # Don't expose tracebacks to clients — log them server-side only.
    # Parité officielle : enveloppe selon la route (Anthropic vs OpenAI).
    try:
        _p = str(request.url.path or "")
    except Exception:
        _p = ""
    # [V5.1] Une exception porteuse d'un statut explicite (flux amont vide →
    # 502) est respectée : un 200 obtenu en mentant vaut moins qu'un 502
    # honnête. Le message est contrôlé par la classe, jamais par l'amont.
    _status = int(getattr(exc, "status_code", 500) or 500)
    _client_msg = str(getattr(exc, "client_message", "") or "Internal server error")
    if "/messages" in _p or _p.startswith("/anthropic"):
        return _anthropic_error(_status, _client_msg)
    return _openai_error(_status, _client_msg)


# Server manager set later in __main__ for GUI mode; None means always-running
_server_manager = None

register_dashboard(
    app,
    STATIC_DIR,
    None,
    server_manager_getter=lambda: _server_manager,
    token_usage=_token_usage,
    token_lock=_token_lock,
    db_lock=_db_commit_lock,
    tools_provider=lambda: set(_tools_used_seen),
    conn_getter=_db_conn,
    # [025 T027] Callbacks injectés aux routers : plus aucun import opencode
    # hors façade (résolus À L'APPEL, patchs de test conservés).
    rebuild_key_cache=lambda: _rebuild_key_cache(),
    set_api_key_routing=lambda value: _set_api_key_routing(value),
    apply_station_count=lambda count: _apply_station_count(count),
    geo_stats_getter=_geo_stats_snapshot,
    direct_cache_getter=_direct_cache_snapshot,
    ip_correlation_getter=lambda ips: _free_correlation_report(ips),
    station_correlation_getter=lambda labels: _free_station_correlation_report(labels),
)


# ── Rate Limiting (token bucket, per-IP) ────────────────────────
# [Phase 2 refonte] _Bucket + RateLimitMiddleware extraits vers
# server/throttle.py (pur, DI : rate/burst/stale_ttl + debug_fn/dumps_fn
# injectés). Les lectures config/env restent ICI (side-effects d'import
# interdits dans le nouveau code). Alias _Bucket conservé (test_proxy.py).

RATE_LIMIT_RPS = float(os.environ.get("RATE_LIMIT_RPS", str(yaml_get("rate_limit", "rps", 50))))
RATE_LIMIT_BURST = float(os.environ.get("RATE_LIMIT_BURST", str(yaml_get("rate_limit", "burst", 100))))
_STALE_BUCKET_TTL = yaml_get("rate_limit", "stale_ttl", 300)  # seconds — remove buckets inactive for 5 min


from server.throttle import Bucket as _Bucket  # noqa: E402,F401  # seam test_proxy (re-export)
from server.throttle import RateLimitMiddleware  # noqa: E402
from server.throttle import RequestBodyLimitMiddleware as _RequestBodyLimitMiddleware  # noqa: E402

app.add_middleware(
    RateLimitMiddleware,
    rate=RATE_LIMIT_RPS,
    burst=RATE_LIMIT_BURST,
    stale_ttl=_STALE_BUCKET_TTL,
    debug_fn=_debug,
    dumps_fn=_json_dumps,
)

# [plan v10 §9.1.5] Limite de taille APPLIQUÉE au niveau ASGI : l'ancien
# contrôle post-lecture (3 handlers) bufferisait d'abord tout le body en
# mémoire. Content-Length > MAX_BODY_SIZE -> 413 immédiat, sans lecture.
# Les bodies chunked sans Content-Length restent gérés par le 413 post-lecture.
from trust import ClientAuthMiddleware  # noqa: E402  # module local, import tardif conventionnel

# [Phase 2 refonte] _RequestBodyLimitMiddleware extrait vers
# server/throttle.py — import regroupé avec RateLimitMiddleware ci-dessus
# (pur, aucun import projet au top-level — trust.send_json reste lazy dans
# le hot path 413, comme avant).


app.add_middleware(_RequestBodyLimitMiddleware, limit_getter=lambda: MAX_BODY_SIZE)


def _build_metrics_text() -> str:
    """[v10 §12.2.7] Exposition Prometheus (format texte, zéro dépendance).

    Sources : moteur §3.6 (EWMA/p95/slow par station·ip), états stations,
    compteurs rotations, cooldowns actifs, mode maintenance.
    Fail-soft : toute source indisponible est sautée.

    [Phase 3] Rendu extrait vers observability/metrics.py (byte-identique) ;
    ce wrapper assemble le snapshot avec les garde-fous fail-soft
    historiques (mêmes frontières de try/except, mêmes _debug)."""

    lines: list[str] = []

    # [021 T010] Métriques de survie de l'app.
    try:
        import os as _os
        import time as _time

        _uptime = max(0.0, _time.time() - _APP_STARTED_AT)
        lines.append("# HELP app_uptime_s Uptime of the proxy process")
        lines.append("# TYPE app_uptime_s gauge")
        lines.append(f"app_uptime_s {_uptime:.0f}")
        _sup_log = _os.path.join(
            _os.path.dirname(_os.path.abspath(__file__)),
            "logs",
            "app-supervisor.log",
        )
        _restarts = 0
        _health_fail = 0
        try:
            with open(_sup_log, encoding="utf-8", errors="replace") as _fh:
                for _line in _fh:
                    if "redémarrage dans" in _line or "red\xe9marrage dans" in _line:
                        _restarts += 1
                    if "/health indisponible" in _line:
                        _health_fail += 1
        except OSError:
            pass
        lines.append("# HELP app_restarts_total Supervised restarts")
        lines.append("# TYPE app_restarts_total counter")
        lines.append(f"app_restarts_total {_restarts}")
        lines.append("# HELP app_health_failures_total /health failures")
        lines.append("# TYPE app_health_failures_total counter")
        lines.append(f"app_health_failures_total {_health_fail}")
        try:
            from free.client_reserve import count as _reserve_count

            lines.append("# HELP client_reserve_ips Reserved client egress IPs")
            lines.append("# TYPE client_reserve_ips gauge")
            lines.append(f"client_reserve_ips {_reserve_count()}")
            try:
                from free.client_reserve import (
                    probe_budget_remaining as _probe_budget_left,
                )

                lines.append(
                    "# HELP probe_budget_remaining Probe requests left on "
                    "reserved IPs"
                )
                lines.append("# TYPE probe_budget_remaining gauge")
                lines.append(
                    f"probe_budget_remaining {_probe_budget_left()}"
                )
            except Exception:
                pass
            try:
                # [024 T318] Plancher de réserve prouvée (client_reserve ∪ ip_state).
                from free.pool import reserve_health as _reserve_health

                _rh = _reserve_health()
                lines.append("# HELP client_reserve_proven Proven-200 reserve IPs")
                lines.append("# TYPE client_reserve_proven gauge")
                lines.append(f"client_reserve_proven {_rh['count']}")
                lines.append(
                    "# HELP client_reserve_below_min 1 if proven reserve below min"
                )
                lines.append("# TYPE client_reserve_below_min gauge")
                lines.append(
                    f"client_reserve_below_min {1 if _rh['below_min'] else 0}"
                )
            except Exception:
                pass
        except Exception:
            pass
        lines.append("# HELP client_429_total 429 quota returned to clients")
        lines.append("# TYPE client_429_total counter")
        lines.append(f"client_429_total {_CLIENT_429_TOTAL}")
        for _reason, _count in sorted(_CLIENT_429_BY_REASON.items()):
            lines.append(
                f'client_429_total{{reason="{_reason}"}} {_count}'
            )
    except Exception:
        pass

    # Section VPN : extraction live shared_state (fail-soft, inchangée).
    try:
        import shared_state as _ss

        eng = getattr(_ss, "latency_engine", None)
        mgrs = list(getattr(_ss, "vpn_managers", None) or [])

        st_rows = []
        # [graceful-aurora LOT J] stations dégradées + cooldowns + restarts.
        degraded_rows = []
        cooldown_rows = []
        restart_rows = []
        flap_rows = []
        secondary_rows = []
        heartbeat_rows = []
        skipped_rows = []
        for m in mgrs:
            status = str(getattr(m, "status", "") or "")
            st_rows.append((f'station="{m._station}"', 1 if status == "connected" else 0))
            try:
                _reason = str(getattr(m, "_degraded_reason", "") or "degraded")
                degraded_rows.append((f'station="{m._station}",reason="{_reason}"', 1 if status == "degraded" else 0))
            except Exception:
                pass
            try:
                _cool_fn = getattr(m, "_auth_cooling", None)
                _ac = 1 if callable(_cool_fn) and _cool_fn() else 0
            except Exception:
                _ac = 0
            try:
                _si = 1 if bool(getattr(m, "_server_issue_pending", False)) else 0
            except Exception:
                _si = 0
            cooldown_rows.append((f'station="{m._station}",kind="auth_cooling"', _ac))
            cooldown_rows.append((f'station="{m._station}",kind="server_issue_pending"', _si))
            try:
                _n = sum(1 for t in getattr(m, "_watchdog_restarts_1h", []) if time.monotonic() - t < 3600.0)
            except Exception:
                _n = 0
            restart_rows.append((f'station="{m._station}"', _n))
            # [audit watchdog 2026-10-30] Heartbeat et fenêtres aveugles.
            try:
                _hb_at = float(getattr(m, "_last_watchdog_hb_at", 0.0) or 0.0)
                _hb_age = max(0.0, time.monotonic() - _hb_at) if _hb_at else -1.0
            except Exception:
                _hb_age = -1.0
            heartbeat_rows.append((f'station="{m._station}"', _hb_age))
            try:
                _sk = int(getattr(m, "_watchdog_skipped_ticks", 0) or 0)
            except Exception:
                _sk = 0
            skipped_rows.append((f'station="{m._station}"', _sk))
            try:
                _db = getattr(m, "_status_debouncer", None)
                _flaps = _db.flap_count(time.monotonic()) if _db is not None else 0
            except Exception:
                _flaps = 0
            flap_rows.append((f'station="{m._station}"', _flaps))
            secondary_rows.append(
                (f'station="{m._station}"', 1 if bool(getattr(m, "_secondary_path_issue", False)) else 0)
            )

        ewma_rows, p95_rows, slow_rows = [], [], []
        if eng is not None:
            for (_sid, _ip), tr in eng._trackers.items():
                snap = tr.snapshot()
                lbl = f'station="{_sid}",ip="{_ip}"'
                if snap.ewma_ms is not None:
                    ewma_rows.append((lbl, snap.ewma_ms))
                if snap.p95_ms is not None:
                    p95_rows.append((lbl, snap.p95_ms))
                slow_rows.append((lbl, snap.consecutive_slow))

        if eng is not None:
            cds = getattr(eng, "_cooldowns", {})
            now = time.monotonic()
            soft_n = sum(1 for _k, (kind, until) in cds.items() if kind == "soft" and until > now)
            hard_n = sum(1 for _k, (kind, until) in cds.items() if kind == "hard" and until > now)
            vpn_snap: dict | None = {
                "stations": st_rows,
                "degraded": degraded_rows,
                "cooldowns": cooldown_rows,
                "restarts": restart_rows,
                "flaps": flap_rows,
                "secondary": secondary_rows,
                "heartbeat_age": heartbeat_rows,
                "skipped": skipped_rows,
                "ewma": ewma_rows,
                "p95": p95_rows,
                "slow": slow_rows,
                "has_engine": True,
                "total_soft": getattr(eng, "total_soft", 0),
                "total_hard": getattr(eng, "total_hard", 0),
                "cooldown_soft": soft_n,
                "cooldown_hard": hard_n,
                "paused": getattr(eng, "paused", False),
            }
        else:
            vpn_snap = {
                "stations": st_rows,
                "degraded": degraded_rows,
                "cooldowns": cooldown_rows,
                "restarts": restart_rows,
                "flaps": flap_rows,
                "secondary": secondary_rows,
                "heartbeat_age": heartbeat_rows,
                "skipped": skipped_rows,
                "has_engine": False,
            }
    except Exception as e:
        _debug(f"  [metrics] build échoué (partiel): {e}")
        vpn_snap = None
    lines.extend(_metrics_mod.render_vpn_section(vpn_snap))

    # [audit 2026-09-08 §6/O4 + PC-5] éligibilité pool (SLO usable/floor)
    # + 429 free par modèle. Fail-soft : sections sautées si indisponibles.
    try:
        import shared_state as _ss_pool

        _pool = getattr(_ss_pool, "free_ip_pool", None)
        _urows, _un = [], 0
        _stations: list = []
        if _pool is None:
            _stations = []
        else:
            try:
                _stations = list(getattr(_pool, "_stations", None) or [])
            except Exception:
                _stations = []
            for _st in _stations:
                try:
                    _ok = bool(_pool._station_usable(_st, exclude_approaching=False))
                except Exception:
                    _ok = False
                try:
                    _sid = getattr(_st, "_station", "?")
                except Exception:
                    _sid = "?"
                _urows.append((f'station="{_sid}"', 1 if _ok else 0))
                _un += 1 if _ok else 0
            if _stations:
                try:
                    _floor = int(_pool._pool_floor())
                except Exception:
                    _floor = 1
                lines.extend(
                    _metrics_mod.render_pool_section(
                        {"usable": _urows, "usable_count": _un, "total": len(_stations), "floor": _floor}
                    )
                )
        try:
            _f429 = dict(_free_429_by_model)
        except Exception:
            _f429 = {}
        lines.extend(_metrics_mod.render_free_429_section(_f429))
    except Exception as e:
        _debug(f"  [metrics] pool/free429 échoués (partiel): {e}")

    # [024 T320] Disponibilité par egress : état d'IP + reset fournisseur.
    try:
        from free import ip_state as _ipst
        from free.egress_availability import reset_rows as _eg_r
        from free.egress_availability import state_rows as _eg_s

        _eg_states = _ipst.store().list()
        lines.extend(
            _metrics_mod.render_egress_section(_eg_s(_eg_states), _eg_r(_eg_states))
        )
        # [T322 / XVIII] IPs en quarantaine 24 h après un 429 de format.
        _format_blocked = sum(
            1
            for _st in _eg_states
            if str(getattr(_st, "state", "")) == "burned"
            and not _st.reset_elapsed()
        )
        lines.append(
            "# HELP format_blocked_ips IPs en quarantaine 24 h après un 429 de format"
        )
        lines.append("# TYPE format_blocked_ips gauge")
        lines.append(f"format_blocked_ips {_format_blocked}")
    except Exception as e:
        _debug(f"  [metrics] egress availability échoué (partiel): {e}")

    # [013-egress-catalog] Options par provider et volumétrie threat-intel.
    try:
        import shared_state as _ss_catalog

        _catalog = getattr(_ss_catalog, "egress_catalog_runtime", None)
        if _catalog is not None:
            _summary = _catalog.store.summary()
            _threat = (
                _catalog.threat_intel.stats()
                if getattr(_catalog, "threat_intel", None) is not None
                else None
            )
            lines.extend(_metrics_mod.render_catalog_section(_summary, _threat))
    except Exception as e:
        _debug(f"  [metrics] catalogue échoué (partiel): {e}")

    # [Étape 2 — O3] compteurs fallback/failover par cause (familles counter).
    # Fail-soft : snapshot sous lock, émission hors lock, jamais de raise.
    # Toujours émises (même à zéro) pour la cause quota_429 — les dashboards
    # peuvent alerter dessus sans gérer l'absence de série.
    try:
        with _FB_METRICS_LOCK:
            _fb_snap = dict(_FB_FALLBACK_COUNTS)
            _fo_snap = dict(_FB_FAILOVER_COUNTS)
        lines.extend(_metrics_mod.render_fallback_section(_fb_snap, _fo_snap))
    except Exception as e:
        _debug(f"  [metrics] compteurs O3 échoués (partiel): {e}")

    # [plan Lot 0] Métriques de diagnostic perf : percentiles de latence
    # (TTFB upstream, attente checkout curl) + compteurs divers. Fail-soft.
    try:
        _lat_snap = _latency_snapshot()
        with _FB_METRICS_LOCK:
            _misc_snap = dict(_MISC_COUNTERS)
            _ttfb_snap = dict(_TTFB_FAILOVER_COUNTS)
        # Hit-rate du cache de conversion (compteurs maintenus dans
        # protocol_mapping, exposés ici pour un point de collecte unique).
        # Également lue par scripts/bench_perf.py --json.
        try:
            import protocol_mapping as _pm

            _conv = getattr(_pm, "conversion_cache_stats", None)
            if callable(_conv):
                _cs = _conv()
                _conv_snap: dict | None = (
                    {"hit": int(_cs.get("hit", 0)), "miss": int(_cs.get("miss", 0))} if isinstance(_cs, dict) else None
                )
            else:
                _conv_snap = None
        except Exception as _e2:
            _debug(f"  [metrics] conversion cache stats skipped: {_e2}")
            _conv_snap = None
        # [plan-perf Lot 2] Failovers du watchdog TTFB paid.
        lines.extend(_metrics_mod.render_lot0_section(_lat_snap, _misc_snap, _ttfb_snap, _conv_snap))
    except Exception as e:
        _debug(f"  [metrics] métriques Lot 0 échouées (partiel): {e}")

    return "\n".join(lines) + "\n"


from fastapi import Response as _FastResponse  # noqa: E402


@app.get("/metrics")
async def prometheus_metrics(request: Request):
    """[v10 §12.2.7] Métriques Prometheus. Clé dédiée optionnelle :
    VPN_METRICS_API_KEY (séparée du control plane) ; sinon posture LAN-trust v9."""
    metrics_key = os.environ.get("VPN_METRICS_API_KEY") or ""
    if metrics_key:
        provided = request.headers.get("X-API-Key") or ""
        if not hmac.compare_digest(provided, metrics_key):
            return _openai_error(401, "X-API-Key requis pour /metrics")
    body = _build_metrics_text()
    return _FastResponse(content=body, media_type="text/plain; version=0.0.4")


# [v10 §12.2.7] /metrics Prometheus + ClientAuthMiddleware ci-dessous
app.add_middleware(ClientAuthMiddleware)


# ── Access Log Middleware ─────────────────────────────────────────
# [Phase 2 refonte] AccessLogMiddleware extrait vers server/accesslog.py
# (pur, DI : log_fn injecté).
from server.accesslog import AccessLogMiddleware  # noqa: E402

app.add_middleware(AccessLogMiddleware, log_fn=_log)


class GeoWarningMiddleware:
    """Inject X-Geo-* warning headers when direct → VPN fallback is active.

    Reads _current_geo ContextVar set by _enforce_geo_gate. Runs as pure ASGI
    so it adds headers to both JSON and streaming responses without buffering.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # Capture current geo at request start (may be None for non-geo routes)
        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                try:
                    _g = _current_geo.get()
                    if _g and _g.get("via_vpn"):
                        # Build headers from context (route not available here, use stored allowed)
                        h = {}
                        # Use stored values; also fallback to _geo_headers with dummy route
                        try:
                            _route = {}
                            # try to get allowed from context
                            allowed = _g.get("allowed")
                            if isinstance(allowed, list):
                                h["X-Geo-Allowed"] = ", ".join(allowed)
                            elif isinstance(allowed, str):
                                h["X-Geo-Allowed"] = allowed
                            if _g.get("direct_country"):
                                h["X-Geo-Direct-Country"] = str(_g["direct_country"])
                            if _g.get("direct_ip"):
                                h["X-Geo-Direct-Ip"] = str(_g["direct_ip"])
                            if _g.get("current_country"):
                                h["X-Geo-Current"] = str(_g["current_country"])
                            if _g.get("vpn_ip"):
                                h["X-Geo-Vpn-Ip"] = str(_g["vpn_ip"])
                            if _g.get("station"):
                                h["X-Geo-Station"] = str(_g["station"])
                            if _g.get("model"):
                                h["X-Geo-Model"] = str(_g["model"])
                            h["X-Geo-Warning"] = "direct incompatible — tunneled"
                            h["X-Geo-Pinned"] = "true"
                        except Exception:
                            pass
                        if h:
                            # Merge into existing headers (list of tuples)
                            existing = list(message.get("headers") or [])
                            # headers are bytes pairs; convert new ones
                            for k, v in h.items():
                                existing.append((k.lower().encode(), str(v).encode()))
                            message["headers"] = existing
                except Exception:
                    pass
            await send(message)

        await self.app(scope, receive, send_wrapper)


app.add_middleware(GeoWarningMiddleware)


class ModelDeprecationNoticeMiddleware:
    """Ajoute un en-tête de notice aux clients qui ont utilisé un modèle retiré.

    ASGI pur (comme GeoWarningMiddleware) : les en-têtes sont ajoutés à
    ``http.response.start``, y compris pour les réponses streamées, sans
    bufferiser le corps. Le client voit la notice sur sa prochaine requête,
    même s'il a changé de modèle entre-temps.

    [026/US2] La notice résolue au moment de ``http.response.start`` est
    filtrée sur le modèle **demandé** (contexte posé par les handlers) ou
    le modèle free **résolu** : un client qui demande un modèle actif ne
    reçoit jamais la notice d'un autre modèle. Aucun corps n'est relu ici
    (pas de rejeu ``receive``) ; `/v1/models` et les chemins sans modèle
    posé ne portent aucune notice cliente.
    """

    PREFIXES = ("/v1/", "/anthropic/")
    EXCLUDE = ("/v1/models", "/v1/messages/count_tokens")

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or not _cfg_settings.LIVE_MODELS_NOTIFY_CLIENTS:
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path") or "")
        if not path.startswith(self.PREFIXES) or path.startswith(self.EXCLUDE):
            await self.app(scope, receive, send)
            return
        try:
            client = scope.get("client")
            ip = str(client[0] or "") if isinstance(client, (tuple, list)) and client else ""
        except Exception:
            ip = ""
        if not ip:
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message_obj):
            if message_obj.get("type") == "http.response.start":
                try:
                    notice = None
                    for candidate in (
                        _current_requested_model.get(),
                        _current_actual_model.get(),
                    ):
                        model_id = str(candidate or "").strip()
                        if not model_id:
                            continue
                        notice = _cfg_live.notice_for(ip, "", model=model_id)
                        if notice:
                            break
                    if notice:
                        model = str(notice.get("model") or "")
                        message = str(notice.get("message") or _cfg_live.notice_message(model))
                        headers = list(message_obj.get("headers") or [])
                        headers.append((b"x-opencode-model-deprecated", model.encode("latin-1", "replace")))
                        headers.append((b"x-opencode-notice", message.encode("latin-1", "replace")))
                        headers.append(
                            (b"warning", ('299 - "' + message.replace('"', "'") + '"').encode("latin-1", "replace"))
                        )
                        message_obj["headers"] = headers
                except Exception:
                    pass
            await send(message_obj)

        await self.app(scope, receive, send_wrapper)


app.add_middleware(ModelDeprecationNoticeMiddleware)


_TIER_HEADER_NAMES = {
    b"x-opencode-proxy-tier",
    b"x-opencode-proxy-requested-tier",
    b"x-opencode-proxy-model",
    b"x-opencode-proxy-requested-model",
    b"x-opencode-proxy-fallback",
}


def _tier_headers() -> list[tuple[str, str]]:
    """En-têtes de jambe à injecter (vide si aucun contexte de complétion)."""
    out: list[tuple[str, str]] = []
    actual = _current_actual_tier.get()
    if actual in ("free", "paid"):
        out.append(("x-opencode-proxy-tier", actual))
    requested = _current_requested_tier.get()
    if requested in ("free", "paid"):
        out.append(("x-opencode-proxy-requested-tier", requested))
    actual_model = _current_actual_model.get()
    if actual_model:
        out.append(("x-opencode-proxy-model", str(actual_model)))
    requested_model = _current_requested_model.get()
    if requested_model:
        out.append(("x-opencode-proxy-requested-model", str(requested_model)))
    fallback = _current_fallback.get()
    if fallback in ("paid_to_free", "free_to_paid"):
        out.append(("x-opencode-proxy-fallback", fallback))
    return out


def _tier_context_snapshot() -> dict:
    """Jambe réellement servie, figée pour une entrée du cache de réponses.

    Un HIT ne relance ni la jambe free ni la jambe paid : sans ce figé, le
    middleware repart d'un contexte vide, supprime les en-têtes stockés et ne
    peut rien réinjecter — la réponse rejouée perdait ``proxy-tier`` et
    ``proxy-model`` (mesuré sur t1/t2/t3, 2026-12-15).
    """
    return {
        "actual_tier": _current_actual_tier.get(),
        "actual_model": _current_actual_model.get(),
        "requested_tier": _current_requested_tier.get(),
        "requested_model": _current_requested_model.get(),
        "fallback": _current_fallback.get(),
    }


def _restore_tier_context_from_cache_headers(headers) -> None:
    """Repose la jambe figée au ``put`` quand une réponse cache est rejouée."""
    try:
        stored = {str(k).lower(): str(v) for k, v in dict(headers or {}).items()}
    except Exception:
        return
    actual_tier = stored.get("x-opencode-proxy-tier")
    if actual_tier in ("free", "paid"):
        _current_actual_tier.set(actual_tier)
    actual_model = stored.get("x-opencode-proxy-model")
    if actual_model:
        _current_actual_model.set(actual_model)
    requested_tier = stored.get("x-opencode-proxy-requested-tier")
    if requested_tier in ("free", "paid"):
        _current_requested_tier.set(requested_tier)
    requested_model = stored.get("x-opencode-proxy-requested-model")
    if requested_model:
        _current_requested_model.set(requested_model)
    fallback = stored.get("x-opencode-proxy-fallback")
    if fallback in ("paid_to_free", "free_to_paid"):
        _current_fallback.set(fallback)


def _cached_response_headers(extra=None) -> dict:
    """En-têtes à stocker avec une réponse : contenu figé + jambe réelle figée."""
    headers = {"Content-Type": "application/json"}
    if extra:
        headers.update(extra)
    for name, value in _tier_headers():
        headers[name] = value
    return headers


class ModelTierHeaderMiddleware:
    """Expose la jambe réellement utilisée (free/paid) sur chaque complétion.

    ASGI pur : les en-têtes sont posés à ``http.response.start``, donc visibles
    en streaming sans bufferiser. Limite assumée : si un flux free casse APRÈS
    le premier octet, l'en-tête décrit la jambe au démarrage de la réponse.
    """

    PREFIXES = ("/v1/", "/anthropic/")
    EXCLUDE = ("/v1/models", "/v1/messages/count_tokens")

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path") or "")
        if not path.startswith(self.PREFIXES) or path.startswith(self.EXCLUDE):
            await self.app(scope, receive, send)
            return

        resets = [
            (_current_actual_tier, _current_actual_tier.set(None)),
            (_current_actual_model, _current_actual_model.set(None)),
            (_current_requested_tier, _current_requested_tier.set(None)),
            (_current_requested_model, _current_requested_model.set(None)),
            (_current_fallback, _current_fallback.set(None)),
            (_current_free_attempted, _current_free_attempted.set(False)),
        ]

        async def send_wrapper(message_obj):
            if message_obj.get("type") == "http.response.start":
                try:
                    headers = [
                        (name, value)
                        for name, value in (message_obj.get("headers") or [])
                        if name.lower() not in _TIER_HEADER_NAMES
                    ]
                    for name, value in _tier_headers():
                        headers.append((name.encode("latin-1"), value.encode("latin-1", "replace")))
                    message_obj["headers"] = headers
                except Exception:
                    pass
            await send(message_obj)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            for var, token in reversed(resets):
                try:
                    var.reset(token)
                except Exception:
                    pass


app.add_middleware(ModelTierHeaderMiddleware)


# ── Circuit Breaker (per-endpoint) ──────────────────────────────

_CB_FAILURE_THRESHOLD = yaml_get("circuit_breaker", "failure_threshold", 5)  # trips open after N consecutive failures
_CB_RECOVERY_TIMEOUT = float(yaml_get("circuit_breaker", "recovery_timeout", 60))  # seconds before half-open test


def _cb_enabled() -> bool:
    """Kill-switch opérateur : ``circuit_breaker.enabled: false`` = les
    requêtes passent TOUJOURS (jamais de 503 breaker/global-429).

    Demandé explicitement : pas de coupe-circuit, le proxy essaie à chaque
    fois. Conséquence assumée : quand les tunnels sont morts, l'échec prend
    le temps des timeouts au lieu d'un 503 immédiat — le breaker
    n'annonçait que la panne, il ne la créait pas. Défaut True
    (comportement historique) ; lu à chaque appel → hot-reload.
    """
    try:
        return bool(yaml_get("circuit_breaker", "enabled", True))
    except Exception:
        return True


def _cb_half_open_probe_enabled() -> bool:
    """[plan Lot 2] Sonde half-open unique (anti-thundering-herd).

    ``circuit_breaker.half_open_single_probe`` (défaut True) ; ``false`` =
    rollback exact au comportement historique (« tout passe en half_open »).
    Lu à chaque appel → hot-reload config.yaml."""
    try:
        return bool(yaml_get("circuit_breaker", "half_open_single_probe", True))
    except Exception:
        return True


# [Phase 3 refonte] Machine à états extraite vers upstream/breaker.py
# (pur, DI : seuils/timeout/debug_fn injectés). Sous-classe SEAM : le flag
# hot-reload half_open_single_probe est résolu via le global hôte
# _cb_half_open_probe_enabled() À L'APPEL (construction directe +
# monkeypatch par test_proxy.py / test_perf_lot3_regressions.py).
from upstream.breaker import CircuitBreaker as _CircuitBreakerBase  # noqa: E402


class _CircuitBreaker(_CircuitBreakerBase):
    def __init__(self):
        super().__init__(
            failure_threshold=_CB_FAILURE_THRESHOLD,
            recovery_timeout=_CB_RECOVERY_TIMEOUT,
            debug_fn=_debug,
        )

    def _probe_enabled(self) -> bool:
        return _cb_half_open_probe_enabled()


_circuit_breakers: dict[str, _CircuitBreaker] = {}


def _get_cb(endpoint: str) -> _CircuitBreaker:
    cb = _circuit_breakers.get(endpoint)
    if cb is None:
        cb = _CircuitBreaker()
        _circuit_breakers[endpoint] = cb
        _debug(f"  [cb] created circuit breaker for {endpoint}")
    return cb


def _is_free_cb_endpoint(endpoint: str) -> bool:
    """La jambe free ne doit pas être couverte par le breaker global.

    Un 429 `FreeUsageLimitError`, un flux vide ou une station épuisée est une
    limite de quota/modèle, pas une panne d'endpoint. Avant, 8 échecs free
    ouvraient le breaker `opencode.ai/inference/...` et TOUTES les requêtes
    free recevaient 503 « circuit open », même quand le quota était revenu.
    """
    low = str(endpoint or "").strip().lower()
    if not low:
        return False
    try:
        if low == str(API_BASE_FREE).strip().lower():
            return True
    except Exception:
        pass
    # Couvre /inference/v1/chat/completions et /inference/v1/responses ;
    # exclut la jambe payante /inference/go/.
    return "opencode.ai/inference/" in low and "/inference/go/" not in low


def _cb_should_allow(endpoint: str) -> bool:
    """Check if the circuit breaker allows a request to this endpoint."""
    if not _cb_enabled():
        return True
    if _is_free_cb_endpoint(endpoint):
        return True
    return _get_cb(endpoint).should_allow()


def _cb_record_success(endpoint: str):
    """Record a successful request to this endpoint."""
    _get_cb(endpoint).record_success()


def _cb_record_failure(endpoint: str):
    """Record a failed request to this endpoint."""
    if _is_free_cb_endpoint(endpoint):
        # Quota/modèle/station free : la jambe free a ses propres cooldowns et
        # rotations. Ne jamais ouvrir le breaker global pour ces échecs.
        return
    _get_cb(endpoint).record_failure()


def _cb_record_stream_success(endpoint, inp, out, tools_used):
    """CB success sauf tour agent vide (neutre : ni succès ni échec compté).

    Best-effort : inp peut être None (estimation non résolue à ce stade) →
    succès normal. La vérité DB est assurée par _save_and_log_request.
    """
    try:
        if _is_suspect_tiny_output(inp, out, tools_used):
            _log(f"  WARN suspect_tiny_output: CB success ignoré pour {endpoint} (in={inp} out={out})")
            return False
    except Exception:
        pass
    _cb_record_success(endpoint)
    return True


# ── Circuit breaker GLOBAL 429 ([PLAN-corrections-429 E3/P14]) ──

_G429_THRESHOLD = int(yaml_get("circuit_breaker", "global_429_threshold", 10))
_G429_WINDOW = float(yaml_get("circuit_breaker", "global_429_window", 30))
_G429_BACKOFF = float(yaml_get("circuit_breaker", "global_429_backoff", 15))
# [Phase 3 refonte] État global 429 extrait vers upstream/breaker.py
# (Global429State pur, seuils/backoff injectés). L'hôte possède l'instance
# unique et expose les wrappers historiques d'une ligne.
from upstream.breaker import Global429BackoffMiddleware  # noqa: E402
from upstream.breaker import Global429State as _Global429State  # noqa: E402

_g429 = _Global429State(
    threshold=_G429_THRESHOLD,
    window=_G429_WINDOW,
    backoff=_G429_BACKOFF,
    debug_fn=_debug,
)


def _record_global_429() -> None:
    _g429.record()


def _global_429_remaining() -> float:
    if not _cb_enabled():
        return 0.0
    return _g429.remaining()


# Position d'enregistrement INCHANGÉE (middleware le plus externe) —
# seule la classe déménage (upstream/breaker.py), l'état est injecté.
app.add_middleware(Global429BackoffMiddleware, remaining_fn=_global_429_remaining)

# [V5.1] Point d'étranglement unique : une réponse 200 dont le PREMIER contenu
# est une trame d'erreur (ou rien du tout) devient un 5xx honnête. Enregistré en
# DERNIER, donc le plus externe : il voit les octets de toutes les autres
# couches. C'est ce qui remplace la chasse site par site — cinq émetteurs
# d'erreur distincts existaient sur le seul chemin `/v1/messages`.
from streaming.empty_guard import EmptyStreamGuardMiddleware  # noqa: E402

app.add_middleware(
    EmptyStreamGuardMiddleware,
    on_empty=lambda reason: _note_empty_stream("?", f"choke:{reason}"),
)

# [tool-paths 2026-11-08] Le prompt free est templaté (`/workspace/oc-...`)
# et le modèle écrit parfois `filePath` au lieu de `path`. Ce middleware
# réécrit les lignes SSE de tool_calls pour que le client reçoive un appel
# exécutable, quel que soit le handler qui a produit le flux.
from streaming.tool_path_healing import ToolPathHealingMiddleware  # noqa: E402

app.add_middleware(ToolPathHealingMiddleware)

# [RetryUntilSuccess] Retry transparent côté proxy : le client ne voit ni 429
# ni 502 pour une erreur récupérable. Placé APRÈS EmptyGuard (donc à
# l'extérieur) pour pouvoir rejouer le 502 qu'il produit, et AVANT
# RequestDeadline (qui reste le plus externe) pour que le budget total borne
# la boucle de retry. Désactivé par défaut (`retry_until_success.enabled`).
from streaming.retry_until_success import RetryUntilSuccessMiddleware  # noqa: E402


def _note_retry_event(kind, attempt, status, size):
    """Compteur `/metrics` fail-soft : retry/success/exhausted."""
    try:
        _bump_misc_counter(f"retry_until_success:{kind}")
    except Exception:
        pass


app.add_middleware(
    RetryUntilSuccessMiddleware,
    config_getter=lambda: yaml_get("retry_until_success", None, {}) or {},
    debug_fn=_debug,
    on_event=_note_retry_event,
)

# [V6.5.3] Plafond de durée TOTALE d'une requête — enregistré en dernier, donc
# le plus externe : il borne tout ce qui précède, y compris le garde de flux.
# `request_budget_s: 0` désactive explicitement ; 900 s ne coupe jamais du trafic
# normal (mesuré : max 13,4 s sur la jambe free) et libère un client quand un
# amont accepte la connexion puis se tait indéfiniment.
from streaming.deadline import RequestDeadlineMiddleware  # noqa: E402


def _request_budget_s() -> float:
    """Budget total ; élargi à la fenêtre de retry quand elle est active.

    Sans cet élargissement, `timeouts.request_budget_s: 240` couperait une
    boucle `retry_until_success.enabled: true` configurée à 900 s avant même
    la première tentative tardive. ``max_wait_s: 0`` (infini) désactive le
    plafond : le middleware de retry s'arrête sur déconnexion client.
    """
    try:
        base = float(yaml_get("timeouts", "request_budget_s", 900) or 0)
    except (TypeError, ValueError):
        base = 900.0
    try:
        cfg = yaml_get("retry_until_success", None, {}) or {}
        if isinstance(cfg, dict) and bool(cfg.get("enabled", False)):
            wait = float(cfg.get("max_wait_s", 900) or 0)
            if wait <= 0:
                return 0.0
            return max(base, wait + 60.0)
    except Exception:
        pass
    return base


app.add_middleware(
    RequestDeadlineMiddleware,
    budget_getter=_request_budget_s,
)


# ── HTTP helpers with circuit breaker ────────────────────────────

# Erreurs extraites (phases 3/5/9) : upstream/breaker.py, core/keys.py,
# core/errors.py — imports regroupés (isort), détails par phase ci-dessus.
from core.errors import FreeRefusal, UpstreamError, _EmptyAfterToolDropError  # noqa: E402,F401
from core.errors import anthropic_error as _anthropic_error  # noqa: E402
from core.errors import classify_upstream_error as _classify_upstream_error  # noqa: E402
from core.errors import extract_upstream_error_type as _extract_upstream_error_type  # noqa: E402
from core.errors import is_credit_exhaustion as _is_credit_exhaustion  # noqa: E402, F401
from core.errors import is_free_quota_failure as _is_free_quota_failure  # noqa: E402
from core.errors import model_deprecated_error as _model_deprecated_error  # noqa: E402
from core.errors import openai_error as _openai_error  # noqa: E402
from core.errors import upstream_retry_signal as _upstream_retry_signal  # noqa: E402
from upstream.breaker import CircuitOpenError  # noqa: E402


def _geo_i18n(key: str, lang: str | None = None) -> str:
    """Tiny i18n for geo warning messages — PROXY_LANG driven (en/fr)."""
    try:
        l = (lang or os.getenv("PROXY_LANG", "en") or "en").lower().strip()[:2]
    except Exception:
        l = "en"
    if l not in ("en", "fr"):
        l = "en"
    msgs = {
        "en": {
            "direct_via_vpn": "You are in Direct mode, but routed via VPN (station {station} {vpnCountry} {vpnIp}) because model {model} requires [{allowed}] and your direct egress {directIp} ({directCountry}) is outside that zone.",
            "direct_via_vpn_unknown": "You are in Direct mode, but routed via VPN (station {station} {vpnCountry} {vpnIp}) because model {model} requires [{allowed}] and your direct IP is unknown.",
            "direct_via_vpn_short": "Direct → VPN (geo fallback)",
        },
        "fr": {
            "direct_via_vpn": "Vous êtes en mode Direct, mais routé via VPN (station {station} {vpnCountry} {vpnIp}) car le modèle {model} exige [{allowed}] et votre IP directe {directIp} ({directCountry}) est hors zone.",
            "direct_via_vpn_unknown": "Vous êtes en mode Direct, mais routé via VPN (station {station} {vpnCountry} {vpnIp}) car le modèle {model} exige [{allowed}] et votre IP directe est indéterminée.",
            "direct_via_vpn_short": "Direct → VPN (repli géo)",
        },
    }
    return msgs.get(l, msgs["en"]).get(key, key)


_geo_tray_last: dict = {}  # model -> monotonic ts throttle
_GEO_TRAY_THROTTLE = 60.0  # sec per model


def _notify_geo_tray_throttled(msg: str, model: str | None = None):
    """Notify system tray (if GUI) + file fallback, throttled per model."""
    try:
        now = time.monotonic()
        key = model or "__global__"
        last = _geo_tray_last.get(key, 0)
        if now - last < _GEO_TRAY_THROTTLE:
            return
        _geo_tray_last[key] = now
        # Try GUI tray if running
        try:
            import gui.tray as _gt

            if hasattr(_gt, "notify_geo"):
                _gt.notify_geo(msg)  # type: ignore
                return
        except Exception:
            pass
        # Fallback: write notification file polled by tray / dashboard SSE
        try:
            import json as _js

            p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "geo_notifications.json")
            os.makedirs(os.path.dirname(p), exist_ok=True)
            entry = {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "model": model or "", "message": msg}
            # keep last 20
            try:
                old: list[Any] = []
                if os.path.exists(p):
                    with open(p, encoding="utf-8") as _f:
                        old = _js.load(_f) or []
            except Exception:
                old = []
            old.append(entry)
            old = old[-20:]
            with open(p, "w", encoding="utf-8") as _f:
                _js.dump(old, _f, ensure_ascii=False, indent=2)
            # also publish SSE for dashboard toast
            try:
                from dashboard.events import get_event_manager

                get_event_manager().publish("geo_warning", entry)
            except Exception:
                pass
        except Exception:
            pass
    except Exception:
        pass


def _geo_headers(
    route: dict,
    pinned: bool = False,
    current_country: str | None = None,
    *,
    direct_country: str | None = None,
    direct_ip: str | None = None,
    via_vpn_while_direct: bool = False,
    allowed: list | None = None,
    vpn_ip: str | None = None,
    station: str | None = None,
    model: str | None = None,
) -> dict:
    """Centralized X-Geo-* headers (plan vivid-hinton §2).

    Minimized on success (X-Geo-Status/Mode/Pinned only); detailed
    X-Geo-Allowed/Current only on 403 or on direct→VPN fallback (caller merges).
    Auto-enriches from _current_geo ContextVar when via flag set there.
    """
    # Auto-enrich from ContextVar if caller didn't pass explicit via data
    if not via_vpn_while_direct:
        try:
            _cg = _current_geo.get()
            if _cg and _cg.get("via_vpn"):
                via_vpn_while_direct = True
                direct_country = direct_country or _cg.get("direct_country")
                direct_ip = direct_ip or _cg.get("direct_ip")
                allowed = allowed if allowed is not None else _cg.get("allowed")
                vpn_ip = vpn_ip or _cg.get("vpn_ip")
                station = station or _cg.get("station")
                model = model or _cg.get("model")
                # current_country fallback to context if not passed
                if not current_country:
                    current_country = _cg.get("current_country")
        except Exception:
            pass
    try:
        resolved = _cfg_settings.resolve_geo(route) if isinstance(route, dict) else {}
    except Exception:
        resolved = {}
    mode = str(resolved.get("mode", "strict")) if isinstance(resolved, dict) else "strict"
    status = str(resolved.get("geo_status", "ok")) if isinstance(resolved, dict) else "ok"
    ui_mode = "best_effort" if mode == "prefer" else mode
    h = {
        "X-Geo-Mode": ui_mode,
        "X-Geo-Status": status,
        "X-Geo-Pinned": "true" if pinned else "false",
    }
    if via_vpn_while_direct:
        # Verbose warning headers for direct incompatible case
        h["X-Geo-Warning"] = "direct incompatible — tunneled"
        if direct_country:
            h["X-Geo-Direct-Country"] = str(direct_country)
        if direct_ip:
            h["X-Geo-Direct-Ip"] = str(direct_ip)
        if current_country:
            h["X-Geo-Current"] = str(current_country)
        if vpn_ip:
            h["X-Geo-Vpn-Ip"] = str(vpn_ip)
        if allowed is not None:
            h["X-Geo-Allowed"] = ", ".join(allowed) if isinstance(allowed, list) else str(allowed)
        if station:
            h["X-Geo-Station"] = str(station)
        if model:
            h["X-Geo-Model"] = str(model)
    return h


def _geo_block_response(
    route: dict, current_country: str | None, protocol: str, passthrough_451: bool = False
) -> JSONResponse:
    """403 (Anthropic 400) + error.type=geo_blocked + {status:451} + X-Geo-* + Retry-After:0.

    Compat: never raw 451 unless X-Geo-Passthrough:1 (C2/S2). SSE caller
    should emit event:error {type:geo_blocked status:451} separately.
    """
    try:
        resolved = _cfg_settings.resolve_geo(route) if isinstance(route, dict) else {}
    except Exception:
        resolved = {}
    effective = resolved.get("effective_allowed", set()) if isinstance(resolved, dict) else set()
    allowed_list = sorted(effective) if isinstance(effective, set) else []
    body_allowed = ", ".join(allowed_list) if allowed_list else ""
    mode = str(resolved.get("mode", "strict")) if isinstance(resolved, dict) else "strict"
    ui_mode = "best_effort" if mode == "prefer" else mode
    status = str(resolved.get("geo_status", "ok")) if isinstance(resolved, dict) else "ok"
    # Parité officielle : refus permanent -> pas de Retry-After (un `0` invite à
    # une boucle serrée ; seul un délai réel et actionnable doit être envoyé).
    headers = {
        "X-Geo-Blocked": "1",
        "X-Geo-Allowed": body_allowed,
        "X-Geo-Current": str(current_country or ""),
        "X-Geo-Mode": ui_mode,
        "X-Geo-Status": status,
        "X-Geo-Pinned": "false",
    }
    # Statut officiel par protocole : 403 permission (jamais 400 côté Anthropic,
    # un 400 fait croire à une bad request retryable à l'infini).
    code = 451 if passthrough_451 else 403
    payload_anthropic: dict[str, Any] = {
        "type": "error",
        "error": {
            "type": "geo_blocked",
            "message": f"Geographic restriction: model not available from {current_country or 'current egress'} — allowed: {body_allowed or 'none'}",
        },
        "status": 451,
        "code": "geo_unavailable",
        "allowed": allowed_list,
        "current": current_country,
    }
    payload_openai = {
        "error": {
            "message": payload_anthropic["error"]["message"],
            "type": "geo_blocked",
            "code": "geo_unavailable",
            "status": 451,
            "allowed": allowed_list,
            "current": current_country,
        },
    }
    content = payload_anthropic if protocol == "anthropic" else payload_openai
    # Passthrough 451 natif only if header present (C2)
    if passthrough_451:
        code = 451
    return JSONResponse(status_code=code, content=content, headers=headers)


def _geo_sse_error(route: dict, current_country: str | None) -> bytes:
    """SSE event:error {type:geo_blocked status:451} (does not clobber _sse_keepalive)."""
    try:
        resolved = _cfg_settings.resolve_geo(route) if isinstance(route, dict) else {}
    except Exception:
        resolved = {}
    effective = resolved.get("effective_allowed", set()) if isinstance(resolved, dict) else set()
    allowed_list = sorted(effective) if isinstance(effective, set) else []
    payload = {
        "type": "error",
        "error": {
            "type": "geo_blocked",
            "message": f"Geographic restriction — allowed: {', '.join(allowed_list) or 'none'}",
            "status": 451,
            "code": "geo_unavailable",
            "allowed": allowed_list,
            "current": current_country,
        },
    }
    return _sse("error", payload)


async def _enforce_geo_gate(route: dict, request: Request, *, is_stream: bool, protocol: str):
    """Gate unique fail-closed avant tout forward (I2/I3 adaptatif par modèle).

    Retourne Response de bloc ou None si pass. Centralise les 3 gates
    (/v1/messages, /v1/chat/completions, /v1/responses) + streaming + free.
    Appelé en tête de handler avant circuit-breaker/cache/auth/forward,
    et à chaque tentative free si rotation entre tentatives.
    """
    global _geo_block_total, _geo_forced_pool
    try:
        _geo_info = _cfg_settings.resolve_geo(route)
    except Exception:
        _geo_info = {
            "effective_allowed": set(),
            "mode": "strict",
            "require_vpn": False,
            "geo_status": "ok",
        }
    _geo_has = isinstance(route, dict) and isinstance(route.get("geo"), dict)
    _geo_enabled = bool(getattr(_cfg_settings, "GEO_ENABLED", False))
    if not (_geo_has and _geo_enabled):
        try:
            _current_geo.set(None)
        except Exception:
            pass
        return None
    _geo_mode = str(_geo_info.get("mode", "strict"))
    _geo_status = str(_geo_info.get("geo_status", "ok"))
    _geo_require = bool(_geo_info.get("require_vpn", False))
    _geo_effective = _geo_info.get("effective_allowed", set())
    _geo_passthrough = request.headers.get("X-Geo-Passthrough", "") == "1"
    if _geo_status == "misconfigured":
        _geo_block_total += 1
        if is_stream:

            async def _geo_err_stream():
                yield _geo_sse_error(route, None)

            return StreamingResponse(
                _geo_err_stream(),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Geo-Blocked": "1",
                    "X-Geo-Status": "misconfigured",
                },
            )
        return _geo_block_response(route, None, protocol, passthrough_451=_geo_passthrough)
    _vpn_on = (
        bool(getattr(_cfg_settings.IP_ROTATION, "get", lambda *a, **k: None)("enabled", False))
        if isinstance(getattr(_cfg_settings, "IP_ROTATION", None), dict)
        else False
    )
    try:
        import shared_state as _ss_geo

        _vpn_on = _vpn_on and bool(getattr(_ss_geo, "vpn_managers", None))
    except Exception:
        pass
    if _geo_require and not _vpn_on:
        _geo_block_total += 1
        if is_stream:

            async def _geo_req_stream():
                yield _geo_sse_error(route, None)

            return StreamingResponse(
                _geo_req_stream(),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Geo-Blocked": "1",
                    "X-Geo-Status": _geo_status,
                },
            )
        return _geo_block_response(route, None, protocol, passthrough_451=_geo_passthrough)
    if _geo_mode == "strict" and not _vpn_on and not _geo_require:
        if _geo_effective is not None and isinstance(_geo_effective, set) and len(_geo_effective) > 0:
            _geo_block_total += 1
            if is_stream:

                async def _geo_novpn_stream():
                    yield _geo_sse_error(route, None)

                return StreamingResponse(
                    _geo_novpn_stream(),
                    media_type="text/event-stream",
                    headers={
                        "Cache-Control": "no-cache",
                        "Connection": "keep-alive",
                        "X-Geo-Blocked": "1",
                    },
                )
            return _geo_block_response(route, None, protocol, passthrough_451=_geo_passthrough)
    # [Axe C] Read ALL managers, collect every _current_country, prefer a
    # station already in effective_allowed.  Older code broke at the first
    # manager — with N stations the first one may not be the pinned one.
    _geo_current = None
    _geo_all_countries: list[str] = []
    try:
        import shared_state as _ss_geo2

        for _m in getattr(_ss_geo2, "vpn_managers", None) or []:
            if _m and getattr(_m, "_current_country", None):
                _cc = _m._current_country
                _geo_all_countries.append(_cc)
                if _cc in _geo_effective:
                    _geo_current = _cc  # prefer station already in effective
        if _geo_current is None and _geo_all_countries:
            _geo_current = _geo_all_countries[0]  # single-station compat fallback
    except Exception:
        pass
    # ── Axe A: direct-compatibility check ─────────────────────
    # If allow_direct_when_compatible is True and the residential (direct)
    # IP is already in effective_allowed, the paid forward can go direct
    # without VPN tunnel — skip the entire pin logic below.
    # Otherwise we force VPN but keep direct IP/country for the i18n warning
    # "Direct → VPN (geo fallback)" (IP + pays affichés, tray + badge).
    _direct_country_val: Any = None
    _direct_ip_val: str | None = None
    _allowed_list = sorted(_geo_effective) if isinstance(_geo_effective, set) else []
    _allowed_str = ", ".join(_allowed_list) if _allowed_list else ""
    if _geo_effective and isinstance(_geo_effective, set) and len(_geo_effective) > 0:
        _allow_direct = bool(getattr(_cfg_settings, "GEO_ALLOW_DIRECT_WHEN_COMPATIBLE", True))
        if _allow_direct:
            try:
                _direct_country_val = await _direct_country()
            except Exception:
                _direct_country_val = "unknown"
            # also fetch direct IP (cached, no extra I/O if country cache hit)
            try:
                _direct_ip_val = _direct_ip_cache.get("ip") or _direct_country_cache.get("ip") or await _get_direct_ip()
            except Exception:
                _direct_ip_val = "unknown"
            if not _direct_ip_val:
                _direct_ip_val = "unknown"
            if not _direct_country_val:
                _direct_country_val = "unknown"
            # store for downstream headers/DB/tray
            request.state._geo_direct_country = _direct_country_val  # type: ignore
            request.state._geo_direct_ip = _direct_ip_val  # type: ignore
            request.state._geo_allowed = _allowed_list  # type: ignore
            request.state._geo_model = route.get("model", "") if isinstance(route, dict) else ""  # type: ignore
            if (
                _direct_country_val
                and _direct_country_val.lower() != "unknown"
                and _direct_country_val in _geo_effective
            ):
                request.state._geo_force_tunnel = False  # type: ignore
                request.state._geo_via_vpn_while_direct = False  # type: ignore
                request.state._geo_pinned = False  # type: ignore
                request.state._geo_current = _direct_country_val  # type: ignore
                request.state._geo_mode = _geo_mode  # type: ignore
                request.state._geo_fallback = False  # type: ignore
                # ContextVar for DB/headers/tray
                try:
                    _current_geo.set(
                        {
                            "direct_country": _direct_country_val,
                            "direct_ip": _direct_ip_val,
                            "allowed": _allowed_list,
                            "via_vpn": False,
                            "current_country": _direct_country_val,
                            "model": route.get("model", "") if isinstance(route, dict) else "",
                        }
                    )
                except Exception:
                    pass
                _log(
                    f"  geo: direct IP {_direct_country_val} ({_direct_ip_val}) ∈ [{_allowed_str}] → httpx direct allowed (no tunnel)"
                )
                return None
            # direct incompatible → must tunnel, keep flag for warning
            request.state._geo_force_tunnel = True  # type: ignore
            request.state._geo_via_vpn_while_direct = True  # type: ignore
            # current will be filled after pin (or keep direct as placeholder)
            request.state._geo_current = _direct_country_val  # type: ignore
            try:
                _current_geo.set(
                    {
                        "direct_country": _direct_country_val,
                        "direct_ip": _direct_ip_val,
                        "allowed": _allowed_list,
                        "via_vpn": True,
                        "current_country": _direct_country_val,
                        "model": route.get("model", "") if isinstance(route, dict) else "",
                    }
                )
            except Exception:
                pass
        else:
            # allow_direct disabled → always tunnel, but still capture direct for warning
            try:
                _direct_country_val2: Any = await _direct_country()
            except Exception:
                _direct_country_val2 = "unknown"
            try:
                _direct_ip_val2: Any = (
                    _direct_ip_cache.get("ip") or _direct_country_cache.get("ip") or await _get_direct_ip()
                )
            except Exception:
                _direct_ip_val2 = "unknown"
            request.state._geo_direct_country = _direct_country_val2  # type: ignore
            request.state._geo_direct_ip = _direct_ip_val2 or "unknown"  # type: ignore
            request.state._geo_allowed = _allowed_list  # type: ignore
            request.state._geo_model = route.get("model", "") if isinstance(route, dict) else ""  # type: ignore
            request.state._geo_via_vpn_while_direct = True  # type: ignore
            request.state._geo_force_tunnel = True  # type: ignore
            try:
                _current_geo.set(
                    {
                        "direct_country": _direct_country_val,
                        "direct_ip": _direct_ip_val,
                        "allowed": _allowed_list,
                        "via_vpn": True,
                        "current_country": _direct_country_val,
                        "model": route.get("model", "") if isinstance(route, dict) else "",
                    }
                )
            except Exception:
                pass
    if _vpn_on and _geo_effective and isinstance(_geo_effective, set) and len(_geo_effective) > 0:
        if _geo_current and _geo_current in _geo_effective:
            request.state._geo_pinned = True  # type: ignore
            request.state._geo_current = _geo_current  # type: ignore
            request.state._geo_mode = _geo_mode  # type: ignore
            request.state._geo_fallback = False  # type: ignore
            _geo_forced_pool = set(_geo_effective)
            request.state._geo_forced_pool = _geo_forced_pool  # type: ignore
            # If we are here because direct was incompatible, emit warning context
            _via = bool(getattr(request.state, "_geo_via_vpn_while_direct", False))
            if _via:
                # enrich context var with final VPN country
                try:
                    _cur_g = _current_geo.get() or {}
                    _cur_g["current_country"] = _geo_current
                    _cur_g["via_vpn"] = True
                    # try to fetch VPN ip for this country
                    _vpn_ip = None
                    _station_n = None
                    try:
                        import shared_state as _ss_cur

                        for _mm in getattr(_ss_cur, "vpn_managers", None) or []:
                            if _mm and getattr(_mm, "_current_country", None) == _geo_current:
                                _vpn_ip = getattr(_mm, "current_ip", None)
                                _station_n = getattr(_mm, "_station", None)
                                break
                    except Exception:
                        pass
                    if _vpn_ip:
                        _cur_g["vpn_ip"] = _vpn_ip
                    if _station_n:
                        _cur_g["station"] = str(_station_n)
                    _current_geo.set(_cur_g)
                    # i18n log
                    _model = _cur_g.get("model", "") or route.get("model", "") if isinstance(route, dict) else ""
                    _allowed = _cur_g.get("allowed", _allowed_list)
                    _direct_c = _cur_g.get("direct_country", "unknown")
                    _direct_i = _cur_g.get("direct_ip", "unknown")
                    if _direct_c and _direct_c.lower() != "unknown":
                        _msg = _geo_i18n("direct_via_vpn").format(
                            station=_station_n or "?",
                            vpnCountry=_geo_current or "?",
                            vpnIp=_vpn_ip or "?",
                            model=_model or "?",
                            allowed=", ".join(_allowed) if isinstance(_allowed, list) else str(_allowed),
                            directIp=_direct_i or "unknown",
                            directCountry=_direct_c or "unknown",
                        )
                    else:
                        _msg = _geo_i18n("direct_via_vpn_unknown").format(
                            station=_station_n or "?",
                            vpnCountry=_geo_current or "?",
                            vpnIp=_vpn_ip or "?",
                            model=_model or "?",
                            allowed=", ".join(_allowed) if isinstance(_allowed, list) else str(_allowed),
                        )
                    _log(f"  geo fallback: {_msg}")
                    # tray notify (throttled)
                    try:
                        _notify_geo_tray_throttled(_msg, model=_model)
                    except Exception:
                        try:
                            import gui.tray as _gt  # type: ignore

                            if hasattr(_gt, "notify_geo"):
                                _gt.notify_geo(_msg)  # type: ignore
                        except Exception:
                            pass
                except Exception:
                    pass
            return None
        try:
            _probe_budget = (
                float(_cfg_settings.IP_ROTATION.get("ip_probe_budget", 8.0) or 8.0)
                if isinstance(getattr(_cfg_settings, "IP_ROTATION", None), dict)
                else 8.0
            )
        except Exception:
            _probe_budget = 8.0
        _geo_budget = min(8.0, _probe_budget)
        _geo_ok = False
        _geo_candidates = set(_geo_effective)
        try:
            _geo_candidates = {c for c in _geo_candidates if _geo_breaker.get((c, 0), 0) < _geo_breaker_threshold}
        except Exception:
            pass
        if not _geo_candidates:
            if _geo_mode == "strict":
                _geo_block_total += 1
                if is_stream:

                    async def _geo_no_cand_stream():
                        yield _geo_sse_error(route, _geo_current)

                    return StreamingResponse(
                        _geo_no_cand_stream(),
                        media_type="text/event-stream",
                        headers={
                            "Cache-Control": "no-cache",
                            "Connection": "keep-alive",
                            "X-Geo-Blocked": "1",
                            "Retry-After": "0",
                        },
                    )
                return _geo_block_response(route, _geo_current, protocol, passthrough_451=_geo_passthrough)
            request.state._geo_fallback = True  # type: ignore
            request.state._geo_pinned = False  # type: ignore
            request.state._geo_current = _geo_current  # type: ignore
            request.state._geo_mode = _geo_mode  # type: ignore
            return None
        try:
            import shared_state as _ss_pin

            _pin_mgr = None
            for _m in getattr(_ss_pin, "vpn_managers", None) or []:
                if _m and hasattr(_m, "ensure_geo_egress"):
                    _pin_mgr = _m
                    break
            if _pin_mgr is not None:
                _t0 = time.monotonic()
                _geo_ok = await asyncio.wait_for(
                    _pin_mgr.ensure_geo_egress(_geo_candidates, timeout=_geo_budget),
                    timeout=_geo_budget + 1.0,
                )
                _elapsed_ms = int((time.monotonic() - _t0) * 1000)
                _geo_pin_duration.append(_elapsed_ms)
                if len(_geo_pin_duration) > _geo_pin_duration_max:
                    _geo_pin_duration.pop(0)
                if _geo_ok:
                    if len(_geo_candidates) == 1:
                        _geo_current = next(iter(_geo_candidates))
                    # [Axe C] Post-pin verification: the station that will
                    # actually serve the request must have its country in
                    # effective_allowed.  Strict mode must not silently
                    # fallback to prefer — re-pin or block 403.
                    try:
                        import shared_state as _ss_verify

                        _v_pool = getattr(_ss_verify, "free_ip_pool", None)
                        _v_station = None
                        if _v_pool is not None:
                            _v_station = _v_pool._best_station(set(_geo_effective))
                        if _v_station is None:
                            for _vm in getattr(_ss_verify, "vpn_managers", None) or []:
                                if _vm and getattr(_vm, "_current_country", None):
                                    _v_station = _vm
                                    break
                        if _v_station is not None:
                            _v_cc = getattr(_v_station, "_current_country", None)
                            if _v_cc and _v_cc not in _geo_effective:
                                if _geo_mode == "strict":
                                    _geo_block_total += 1
                                    if is_stream:

                                        async def _geo_verify_fail_stream():
                                            yield _geo_sse_error(route, _v_cc)

                                        return StreamingResponse(
                                            _geo_verify_fail_stream(),
                                            media_type="text/event-stream",
                                            headers={
                                                "Cache-Control": "no-cache",
                                                "Connection": "keep-alive",
                                                "X-Geo-Blocked": "1",
                                                "X-Geo-Mode": "strict",
                                                "X-Geo-Pinned": "false",
                                                "Retry-After": "0",
                                            },
                                        )
                                    return _geo_block_response(route, _v_cc, protocol, passthrough_451=_geo_passthrough)
                                _geo_ok = False  # prefer: fallback mode
                                request.state._geo_fallback = True  # type: ignore
                            else:
                                _geo_current = _v_cc or _geo_current
                    except Exception:
                        pass
                    _log(f"  [geo] pin verified country={_geo_current} in effective_allowed={sorted(_geo_effective)}")
                    # If direct was incompatible, enrich context and emit warning/tray
                    try:
                        _via2 = bool(getattr(request.state, "_geo_via_vpn_while_direct", False))
                        if _via2:
                            _cur2 = _current_geo.get() or {}
                            _cur2["current_country"] = _geo_current
                            _cur2["via_vpn"] = True
                            # enrich with vpn ip/station
                            try:
                                import shared_state as _ss_cur2

                                for _mm2 in getattr(_ss_cur2, "vpn_managers", None) or []:
                                    if _mm2 and getattr(_mm2, "_current_country", None) == _geo_current:
                                        _cur2["vpn_ip"] = getattr(_mm2, "current_ip", None) or _cur2.get("vpn_ip")
                                        _cur2["station"] = str(getattr(_mm2, "_station", ""))
                                        break
                                # fallback: best station
                                if "vpn_ip" not in _cur2:
                                    _vst = None
                                    try:
                                        _vpool2 = getattr(_ss_cur2, "free_ip_pool", None)
                                        _vst = (
                                            _vpool2._best_station(set(_geo_effective)) if _vpool2 is not None else None
                                        )
                                    except Exception:
                                        pass
                                    if _vst:
                                        _cur2["vpn_ip"] = getattr(_vst, "current_ip", None) or getattr(_vst, "pid", "")
                                        _cur2["station"] = str(getattr(_vst, "_station", ""))
                            except Exception:
                                pass
                            _current_geo.set(_cur2)
                            # also keep request.state in sync for response headers
                            request.state._geo_current = _geo_current  # type: ignore
                            # i18n log
                            _model2 = (
                                _cur2.get("model", "") or route.get("model", "") if isinstance(route, dict) else ""
                            )
                            _allowed2 = _cur2.get("allowed", _allowed_list)
                            _direct_c2 = _cur2.get("direct_country", "unknown")
                            _direct_i2 = _cur2.get("direct_ip", "unknown")
                            _vpn_ip2 = _cur2.get("vpn_ip", "?")
                            _st2 = _cur2.get("station", "?")
                            if _direct_c2 and _direct_c2.lower() != "unknown":
                                _msg2 = _geo_i18n("direct_via_vpn").format(
                                    station=_st2 or "?",
                                    vpnCountry=_geo_current or "?",
                                    vpnIp=_vpn_ip2 or "?",
                                    model=_model2 or "?",
                                    allowed=", ".join(_allowed2) if isinstance(_allowed2, list) else str(_allowed2),
                                    directIp=_direct_i2 or "unknown",
                                    directCountry=_direct_c2 or "unknown",
                                )
                            else:
                                _msg2 = _geo_i18n("direct_via_vpn_unknown").format(
                                    station=_st2 or "?",
                                    vpnCountry=_geo_current or "?",
                                    vpnIp=_vpn_ip2 or "?",
                                    model=_model2 or "?",
                                    allowed=", ".join(_allowed2) if isinstance(_allowed2, list) else str(_allowed2),
                                )
                            _log(f"  geo fallback: {_msg2}")
                            try:
                                _notify_geo_tray_throttled(_msg2, model=_model2)
                            except Exception:
                                try:
                                    import gui.tray as _gt2  # type: ignore

                                    if hasattr(_gt2, "notify_geo"):
                                        _gt2.notify_geo(_msg2)  # type: ignore
                                except Exception:
                                    pass
                    except Exception:
                        pass
                    for c in _geo_candidates:
                        _geo_breaker.pop((c, 0), None)
                else:
                    for c in _geo_candidates:
                        _geo_breaker[(c, 0)] = _geo_breaker.get((c, 0), 0) + 1
            else:
                _geo_ok = False
                for c in _geo_candidates:
                    _geo_breaker[(c, 0)] = _geo_breaker.get((c, 0), 0) + 1
        except TimeoutError:
            for c in _geo_candidates:
                _geo_breaker[(c, 0)] = _geo_breaker.get((c, 0), 0) + 1
        except RuntimeError as e:
            if "503" in str(e) or "saturated" in str(e).lower():
                for c in _geo_candidates:
                    _geo_breaker[(c, 0)] = _geo_breaker.get((c, 0), 0) + 1
                if _geo_mode == "strict":
                    _geo_block_total += 1
                    return JSONResponse(
                        status_code=503,
                        content={
                            "error": {
                                "message": "Geo pin queue saturated",
                                "type": "geo_unavailable",
                            }
                        },
                        headers={"X-Geo-Blocked": "1", "Retry-After": "0"},
                    )
                request.state._geo_fallback = True  # type: ignore
                request.state._geo_pinned = False  # type: ignore
                return None
            for c in _geo_candidates:
                _geo_breaker[(c, 0)] = _geo_breaker.get((c, 0), 0) + 1
        except Exception:
            for c in _geo_candidates:
                _geo_breaker[(c, 0)] = _geo_breaker.get((c, 0), 0) + 1
        if _geo_mode == "strict" and not _geo_ok:
            _geo_block_total += 1
            if is_stream:

                async def _geo_pin_fail_stream():
                    yield _geo_sse_error(route, _geo_current)

                return StreamingResponse(
                    _geo_pin_fail_stream(),
                    media_type="text/event-stream",
                    headers={
                        "Cache-Control": "no-cache",
                        "Connection": "keep-alive",
                        "X-Geo-Blocked": "1",
                        "X-Geo-Mode": "strict",
                        "X-Geo-Pinned": "false",
                        "Retry-After": "0",
                    },
                )
            return _geo_block_response(route, _geo_current, protocol, passthrough_451=_geo_passthrough)
        elif _geo_mode == "prefer" and not _geo_ok:
            request.state._geo_fallback = True  # type: ignore
        else:
            request.state._geo_fallback = False  # type: ignore
        request.state._geo_pinned = bool(_geo_ok)  # type: ignore
        request.state._geo_current = _geo_current  # type: ignore
        request.state._geo_mode = _geo_mode  # type: ignore
        _geo_forced_pool = set(_geo_effective) if _geo_ok else None
        request.state._geo_forced_pool = _geo_forced_pool  # type: ignore
    return None


# Claude Code traite 401/403 comme un échec d'authentification → il affiche sa
# page de login/blocage. Un 401/403 upstream signifie que la clé/région du proxy
# est bloquée — rien que l'utilisateur final puisse corriger en se reconnectant —
# donc on normalise ces statuts en 503 avant qu'ils atteignent le client.
_AUTH_WINDOW_CODES = {401, 403}


def _safe_client_status(upstream_status: int) -> int:
    """Statut à renvoyer au client pour éviter la fenêtre d'auth de Claude Code.

    Parité officielle : 429 (rate_limit) et 529 (overloaded) sont préservés
    tels quels pour que le SDK backoffe correctement. Seuls 401/403 → 503
    (clé/région proxy bloquée, rien que l'utilisateur puisse corriger en se
    reconnectant) et 499 → 502 (code non-standard).
    """
    if upstream_status in _AUTH_WINDOW_CODES:
        return 503
    if upstream_status == 499:
        return 502
    return upstream_status


# [PLAN_AUDIT_CLIENT_OFFICIEL G1] Statuts « ambigus » : hors de la liste
# `_RETRYABLE_STATUSES` mais dont le CORPS amont peut déclarer une surcharge
# transitoire (certains gateways rendent un 400/422 sur une charge). Jamais
# 401/403 (fenêtre auth → failover de clé), jamais 429 (failover quota),
# jamais 499 (déconnexion) : ces statuts ont déjà leur propre traitement.
_MOTIF_RETRY_STATUSES = {400, 404, 408, 409, 422, 425}


def _motif_retryable(status_code, body) -> bool:
    """[G1] Vrai si un statut NON retryable devient retryable par son corps.

    Pur, jamais de raise. Appelé sur chaque réponse amont non retryable : un
    ``server_is_overloaded`` / ``server_error`` dans le corps est transitoire
    et se rejoue (parité officielle), alors qu'un ``insufficient_quota`` ou un
    ``context_length_exceeded`` ne se rejoue JAMAIS — c'est tout l'objet de la
    lecture du corps plutôt que du seul statut.
    """
    try:
        if int(status_code) not in _MOTIF_RETRY_STATUSES:
            return False
        return bool(_upstream_retry_signal(status_code, body)[0])
    except Exception:
        return False


def _auth_window_message(status: int) -> str:
    """Message propre pour les statuts upstream réécrits en 503."""
    if status == 429:
        return "All API keys exhausted (rate limited). Try again later."
    if status == 401:
        return "All API keys exhausted (unauthorized). Check your API keys."
    if status == 403:
        # [FIX classement harness] « (403) » retiré du texte client : `classifyPiAiError()`
        # (dsh-llm-pi-ai) cherche `/\b(?:401|403)\b/` dans le TEXTE et en déduit « AUTH »
        # → « API key is invalid », alors qu'un refus de région/permission n'est pas une
        # clé invalide. Le code reste dans les logs et dans le statut HTTP.
        return (
            "Upstream access denied — model/region may be restricted for "
            "this key. Try again later or check key permissions."
        )
    return f"Upstream error (HTTP {status}). Try again later."


async def _forward_post(endpoint, json, headers):
    """POST with circuit breaker. Raises CircuitOpenError if circuit is open."""
    if not _cb_should_allow(endpoint):
        raise CircuitOpenError(f"Circuit breaker open for {endpoint}")
    try:
        resp = await _ensure_http_client().post(endpoint, json=json, headers=headers)
        _cb_record_success(endpoint)
        return resp
    except CircuitOpenError:
        raise
    except Exception:
        _cb_record_failure(endpoint)
        raise


# ── Shared helper functions for endpoint handlers ──────────────

# ── Identity rotation for free requests ─────────────────────────
# [2026-10-25] Les profils d'identité sont désormais des identités du client
# OFFICIEL OpenCode (`opencode/<channel>/<version>/<client>`), plus des faces
# navigateur : la gateway rejette les UA/sec-ch-ua/Accept-Language des
# anciens profils. `impersonate` ne sert plus que de PORTEUR TLS curl_cffi ;
# l'UA/les en-têtes viennent de la couche wire (vault par IP sur la jambe
# free, wire v2 sur la jambe payée/geo).


def _current_free_identity(station=None) -> dict:
    """Active identity profile (vpn_manager ownership).

    Station-aware: returns the identity of the station that will (or did)
    serve the request. With dual station the two tunnels MUST expose
    different identities — reading station 1 unconditionally would serve
    the same face from both stations. ``station`` defaults to the pool's
    last-picked station, then station 1. Falls back to the chrome131
    carrier (UA officiel par défaut) when no VPN manager is present.
    """
    mgr = station if station is not None else (_free_ip_pool.active_station if _free_ip_pool else None) or _vpn_manager
    if mgr:
        # [Axe 3.1] A static SOCKS5 proxy has no docker identity machinery
        # (no current_identity) — the chrome131 carrier below is correct for
        # it too: the wire layer still stamps the official UA.
        identity = getattr(mgr, "current_identity", None)
        if identity:
            return identity
    return {"impersonate": "chrome131", "user_agent": None, "extra_headers": {}}


def _apply_identity(headers: dict, profile: dict) -> dict:
    """Stamp a request header dict with the official-client identity profile.

    [2026-10-25] Plus de face navigateur : l'UA de sortie est TOUJOURS
    l'identité du client officiel OpenCode (ou l'UA officiel explicitement
    porté par le profil), jamais un UA Chrome/Firefox/Safari. Un profil
    legacy avec UA navigateur est nettoyé en amont par
    `_normalize_identity_profiles`.

    Réservé à la jambe payée/geo (wire v2) : la jambe free garde son builder
    fermé `_official_free_headers` (wire v1 mesuré, couplage UA↔TLS Bun).

    Le nom de client (`cli`/`desktop`) est dérivé de l'UA v2
    (`opencode/<channel>/<version>/<client>`) et posé dans
    `x-opencode-client` s'il manque : sans ça l'UA et l'en-tête de client
    pourraient se contredire (ex. UA desktop + x-opencode-client cli).

    `x-opencode-session` (instance UUID stable, cf. _proxy_session_id) est
    ajouté sauf si déjà présent : exigé par la gateway Zen (sinon 400
    MissingSessionID côté provider). Les `extra_headers` du profil sont
    appliqués en dernier (uniquement des extras non navigateur).
    """
    out = dict(headers)
    ua = profile.get("user_agent")
    if not isinstance(ua, str) or not ua.strip():
        ua = _OPENCODE_OFFICIAL_UA_V2
    out["User-Agent"] = ua
    # Cohérence UA ↔ x-opencode-client (setdefault : un appelant garde la main).
    if not any(k.lower() == "x-opencode-client" for k in out):
        parts = ua.strip().split("/")
        if len(parts) == 4 and parts[0] == "opencode":
            out["x-opencode-client"] = parts[-1]
    # [correctif 2026-09-07 — incident MissingSessionID] la gateway Zen lit
    # `x-opencode-session` et le substitue dans les headers provider
    # (`$session`) ; ABSENT → provider « Console » = 400 MissingSessionID
    # sur TOUS les modèles free (vérifié : anonymous, cookie workspace,
    # clé paid → 400 ; uuid quelconque → 200). setdefault : un appelant
    # avec sa propre session garde la main.
    if not any(k.lower() == "x-opencode-session" for k in out):
        try:
            out["x-opencode-session"] = _proxy_session_id()
        except Exception:
            pass
    for k, v in (profile.get("extra_headers") or {}).items():
        out[k] = v
    return out


_PROXY_SESSION_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "_proxy_session_id")
_proxy_session_id_cache: str | None = None


def _proxy_session_id() -> str:
    """UUID de session stable de CETTE instance de proxy (persisté sur disque).

    Lu par la gateway Zen comme identifiant d'instance (sticky routing) ;
    ce n'est PAS un secret d'account (uuid aléatoire local, aucune identité,
    aucun quota lié côté proxy — le trial upstream reste par IP). Le fichier
    vit à côté des autres états runtime (`logs/`, gitignoré via `logs/_*`).
    Fail-soft : toute erreur I/O → uuid éphémère (requête quand même émise).
    """
    global _proxy_session_id_cache
    if _proxy_session_id_cache:
        return _proxy_session_id_cache
    try:
        with open(_PROXY_SESSION_FILE, encoding="utf-8") as f:
            _sid = (f.read() or "").strip()
        import re as _re

        if _re.fullmatch(r"[0-9a-fA-F-]{8,64}", _sid or ""):
            _proxy_session_id_cache = _sid
            return _sid
    except OSError:
        pass
    import uuid as _uuid

    _sid = str(_uuid.uuid4())
    try:
        _tmp = _PROXY_SESSION_FILE + ".tmp"
        with open(_tmp, "w", encoding="utf-8") as f:
            f.write(_sid)
        os.replace(_tmp, _PROXY_SESSION_FILE)
    except OSError:
        pass
    _proxy_session_id_cache = _sid
    return _sid




# ── Identité client-officiel pour la jambe free (gate 2026-09-17) ──
# Depuis le 17/09/2026 ~07h00 UTC, la gateway Zen refuse la jambe free
# anonyme (« FreeTierError: can only be used from within OpenCode ») sauf
# si la requête porte l'identité exacte du client officiel. Contrat relevé
# DANS le repo du client (vérifié 2026-09-18 sur sst/opencode, même code
# que le fork anomalyco/opencode) :
#   client : packages/opencode/src/session/llm/request.ts — l'objet headers
#     (ordre WIRE = trié par le fetch Bun, mesuré : Accept, Authorization,
#     Content-Type, User-Agent, x-opencode-client/project/request/session) :
#     x-opencode-project (= project.id — « global » pour le projet global,
#     cf. ProjectV2.ID.global), x-opencode-session (= sessionID,
#     ses_ descendant, stable par conversation), x-opencode-request
#     (= user message ID, msg_ ascendant, STABLE par message y compris sur
#     retry), x-opencode-client (= flags.client : « cli » par défaut,
#     « desktop » pour l'app desktop), User-Agent = opencode/<ver> (la
#     suite « ai-sdk/provider-utils/<v> runtime/bun/<v> » est ajoutée par
#     la couche fetch ai-sdk/Bun).
#   gateway : packages/console/app/src/routes/zen/util/handler.ts — lit les
#     4 headers x-opencode-* (métriques + sticky routing sur la session +
#     substitution $session/$request/$client/$project vers l'amont), supprime
#     « public » de l'Authorization (anonyme), quota trial PAR IP
#     (trialLimiter.ts). Aucune validation de l'empreinte TLS.
#   IDs : packages/opencode/src/id/id.ts — now = ms*0x1000 + compteur/ms
#     (compteur PARTAGÉ entre préfixes), 6 octets big-endian
#     (descending = ~now), 12 hex + 14 base62 (crypto.randomBytes % 62).
#     Un UUID ou un aléatoire pur est rejeté.
_OPENCODE_OFFICIAL_UA = os.getenv(
    "OPENCODE_OFFICIAL_UA",
    "opencode/latest/2.4.1/cli",
)
# UA de la jambe Responses, aligné sur la capture 2.4.1.
_OPENCODE_OFFICIAL_UA_RESPONSES = os.getenv(
    "OPENCODE_OFFICIAL_UA_RESPONSES",
    "opencode/latest/2.4.1/cli",
)
# Parité officielle v2 (`packages/core/src/app.ts:useragent`) :
# `opencode/<channel>/<version>/<name>` — plus de `ai-sdk/provider-utils`,
# plus de `runtime/bun`. Ex. `opencode/prod/2.2.2/cli`.
# Jambe free verrouillée sur v1 (capture 243 req, couplage UA↔TLS I3) ;
# jambe paid basculée v2 (headers seuls, sans replay TLS).
_OPENCODE_OFFICIAL_UA_V2 = os.getenv("OPENCODE_OFFICIAL_UA_V2", "opencode/prod/2.2.2/cli")
# Nom de client officiel. Enum RÉELLE extraite du binaire 1.18.31 :
#   ["app","cli","desktop"].includes(t.client)
# Le natif `opencode run` (provider `opencode`, mesuré mitmproxy 2026-10-15)
# envoie « desktop » ; l'ancien chemin custom-provider mesurait « cli ».
# Les deux obtiennent des 200 sur inference/v1 (vérifié live) — on garde
# « cli » par défaut (surchargable via OPENCODE_CLIENT_NAME=desktop).
_OPENCODE_CLIENT_NAME = os.getenv("OPENCODE_CLIENT_NAME", "cli")


# [025 T027] Dérivation x-opencode-project extraite dans free.fp (module
# neutre, utilisé aussi par free/ip_registry/adapters/probe.py).
_official_project_id = _free_fp.official_project_id


# Résolu une fois au chargement (le client le fait aussi par session) puis
# mémoïsé : pas de `git` sur le chemin chaud d'une requête.
_OPENCODE_PROJECT = _free_fp.OPENCODE_PROJECT
# Endpoint amont TypeSafe SystemOne (Jev) — documenté :
# https://opencode.ai/docs/fr/zen/#jev — ni /chat/completions ni /messages
# ni /responses : le corps est {model, state, questions}. Vérifié live
# (2026-09-22) : jev-1.13 + clé Zen → 402 (solde vide, auth OK) ;
# jev-1.13-free + Bearer public → 200. Pas de variante /go (400
# MissingSessionID — endpoint non public).
_SYSTEMONE_ENDPOINT = os.getenv(
    "OPENCODE_SYSTEMONE_ENDPOINT",
    "https://opencode.ai/inference/v1/systemone",
)
# Empreinte TLS Bun 1.4.4 commune aux captures 2.4.1 / 2.3.0.
_OPENCODE_JA3 = os.getenv(
    "OPENCODE_JA3",
    "771,4865-4866-4867-49195-49199-49196-49200-52393-52392-49161-49171"
    "-49162-49172-156-157-47-53,0-23-65281-10-11-35-16-5-13-18-51-45-43,"
    "4588-29-23-24,0",
)
_OPENCODE_SIG_ALGS = (
    "ecdsa_secp256r1_sha256",
    "rsa_pss_rsae_sha256",
    "rsa_pkcs1_sha256",
    "ecdsa_secp384r1_sha384",
    "rsa_pss_rsae_sha384",
    "rsa_pkcs1_sha384",
    "rsa_pss_rsae_sha512",
    "rsa_pkcs1_sha512",
    "ed25519",
    "ecdsa_secp521r1_sha512",
    "rsa_pkcs1_sha1",
)
_OPENCODE_TLS_IMPERSONATE = os.getenv("OPENCODE_TLS_IMPERSONATE", "")
# [wire complet] Pose-t-on les 4 en-têtes de transport dans l'ordre du client ?
# MESURÉ : le vrai client envoie 12 en-têtes, notre jambe free n'en envoyait
# que 10 — il manquait Connection + Accept, Host était en 1re position au lieu
# de la 10e, et Accept-Encoding valait « gzip, deflate, br » au lieu de
# « gzip, deflate, br, zstd ». Kill-switch si un jour le gate les refuse.
_FREE_WIRE_FULL_HEADERS = os.getenv("OPENCODE_FREE_WIRE_FULL_HEADERS", "1") not in (
    "0",
    "false",
    "False",
    "",
)
# Accept-Encoding du client Bun — MESURÉ sur 243 requêtes. On l'annonce
# maintenant qu'on sait que curl_cffi décode zstd (libcurl/8.21.0 zstd/1.5.7 ;
# 6/6 cas gzip/br/zstd décodés avec AE explicite, probe E2).
_OPENCODE_ACCEPT_ENCODING = os.getenv("OPENCODE_ACCEPT_ENCODING", "gzip, deflate, br, zstd")
# ── [ALIGNEMENT 2026-10-20] Style du jeu d'en-têtes de la jambe free ─────────
# Mesuré le 2026-10-20 en faisant parler le binaire officiel 1.19.3 à un
# serveur de capture local (`_research/oc-1.19.3/capture.jsonl`) : le client
# [ordre exact] Ordre des en-têtes sur le fil — MESURÉ au mitmproxy sur le
# vrai client 1.18.31 natif le 2026-10-15 (`opencode run`, provider `opencode`,
# POST https://opencode.ai/inference/v1/responses + /chat/completions) :
# 12 en-têtes, SANS `x-opencode-session-id` (le natif ne l'envoie JAMAIS —
# l'ancienne valeur à 13 en-têtes venait du chemin custom-provider, pas du
# natif). curl_cffi expose l'option libcurl-impersonate CURLOPT_HTTPHEADER_ORDER
# (11030) via ExtraFingerprints.header_order. Sans elle, libcurl émet NOTRE
# Connection en DERNIÈRE position (il ne la génère pas lui-même : sans elle
# fournie, aucune Connection ne part — prouvé, probe AD) et décale de 4 rangs
# les en-têtes suivants.
# Forme attendue : une CHAÎNE séparée par des virgules (une liste fait
# échouer le binding cffi : « initializer for ctype 'void *' must be a cdata
# pointer, not list »).
# Kill-switch : OPENCODE_FREE_HEADER_ORDER=0.
# Ordre exact de la capture 2.4.1 / 2.3.0.
_OPENCODE_HEADER_ORDER_225 = os.getenv(
    "OPENCODE_FREE_HEADER_ORDER_225",
    "Authorization,Content-Type,User-Agent,b3,traceparent,"
    "x-opencode-client,x-opencode-project,x-opencode-session,"
    "x-opencode-session-id,x-session-affinity,x-session-id,"
    "Connection,Accept,Host,Accept-Encoding,Content-Length",
)
_FREE_HEADER_ORDER_ON = os.getenv("OPENCODE_FREE_HEADER_ORDER_ON", "1") not in (
    "0",
    "false",
    "False",
    "",
)


def _free_tls_diversity_enabled() -> bool:
    """Diversité TLS par IP — désactivée par défaut.

    [2026-12-12] Le gate est sensible au couple UA↔face TLS : élargir la face
    réseau sans mesure live peut produire un ``format_429`` et brûler l'IP.
    Le mécanisme est donc posé mais inerte tant que l'opérateur n'a pas validé
    une variante sur une IP neuve (cf. plan §6).
    """
    raw = os.getenv("OPENCODE_FREE_TLS_DIVERSITY", "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def _free_tls_variation(egress_ip: str) -> dict:
    """Options TLS/HTTP stables par IP, pour casser la face unique.

    Ne touche ni au JA3 ni aux signature algorithms : ceux-là sont l'ancre
    vérifiée du gate. Seules varient des options qui ne changent pas le jeu
    de chiffrement offert.

    ``http2_stream_weight`` est volontairement absent : la jambe free force
    HTTP/1.1, la priorité H2 n'aurait aucun effet sur le fil.
    """
    ip = str(egress_ip or "").strip()
    if not ip or not _free_tls_diversity_enabled():
        return {}
    import hashlib as _hashlib

    digest = _hashlib.sha256(f"free-tls|{ip}".encode()).digest()
    seed = int.from_bytes(digest[:8], "big")
    out: dict = {
        "tls_cert_compression": "zlib" if seed & 1 else "brotli",
        "tls_record_size_limit": 16385 + (seed >> 1) % 4096,
    }
    if (seed >> 13) & 1:
        out["tls_permute_extensions"] = True
    return out


def _free_fp_override(version: str = "", header_names=(), egress_ip: str = "") -> dict:
    """Replay curl_cffi de la face TLS/HTTP Bun 1.4.4 des deux captures."""
    if _OPENCODE_TLS_IMPERSONATE:
        return {}
    fp = {
        "tls_signature_algorithms": list(_OPENCODE_SIG_ALGS),
        "tls_grease": False,
    }
    if _FREE_HEADER_ORDER_ON:
        fp["header_order"] = _OPENCODE_HEADER_ORDER_225
    fp.update(_free_tls_variation(egress_ip))
    return {
        "impersonate": "chrome131",
        "ja3": _OPENCODE_JA3,
        "extra_fp": fp,
        "http_version": "v1",
        "default_headers": False,
    }


def _get_free_fp_kwargs(
    version: str = "", header_names=(), egress_ip: str = ""
) -> tuple[str, dict | None]:
    """(impersonate, fp_override) pour la jambe free — kill-switch inclus.

    ``version`` ajuste le profil TLS ; ``header_names`` ajuste l'ordre imposé
    à libcurl. Quand le wire porte le tracing + le quartet de session 2.2.5,
    l'ordre 2.2.5 complet est utilisé (sinon b3/traceparent partiraient après
    Content-Length). Sans ces en-têtes, l'ordre 1.19.x/1.18.x reste le défaut.

    ``egress_ip`` active la variation TLS par IP (cf. ``_free_tls_variation``),
    inerte par défaut.
    """
    if _OPENCODE_TLS_IMPERSONATE:
        return _OPENCODE_TLS_IMPERSONATE, None
    fp = _free_fp_override(version, header_names, egress_ip)
    return "", fp

# [025 T027] Ponts neutres free.fp : fournisseurs résolus À L'APPEL — les tests
# qui patchent oc._get_free_fp_kwargs / oc._do_free_request_curl_cffi restent
# actifs pour free/* et dashboard/* sans import croisé.
def _free_fp_provider(version: str = "", header_names=(), egress_ip: str = ""):
    if header_names or egress_ip:
        return _get_free_fp_kwargs(version, header_names, egress_ip)
    return _get_free_fp_kwargs(version)


_free_fp.bind_free_fp_provider(_free_fp_provider)
_free_fp.bind_free_requester(lambda: _do_free_request_curl_cffi)


# ── Corps conformes-grille pour la jambe free (gate 2026-09-18, volet body) ──
# Bisection live contre la gateway (même IP résidentielle, même identité
# officielle Bun rejouée — seul le corps variait), endpoint /chat :
#   stream:false (+ 11 tools opencode) → 403 ; stream:true SANS tools → 403 ;
#   stream:true + system 21 Ko SANS tools → 403 ; stream:true + tools SANS
#   system → 200 ; tools[] vide → 403 ; UN seul tool (read|bash) → 403 ;
#   moitié [task..write] → 403, moitié [bash..skill] → 200 ;
#   [bash,read] schemas minimaux (425 o) → 200 (×2) ;
#   [bash,grep]/[bash,edit]/[read,edit] → 403 ; tool_choice absent → 200 ;
#   stream_options absent → 200 ; max_tokens absent → 200 ;
#   descriptions absentes → 200 ; [Bash,Read] capitalisés → 403.
# Puis /responses (muse-spark-1.3-contributor-free) : stream+slim bash/read
# (UA 4.0.40) → 200, non-stream → 403, prompt_cache_key=ses_ accepté.
# [gate inference 2026-10-15] Bisection live sur inference/v1 (UA 1.18.31,
# octets variables un par un, corps replayes via le TLS du proxy) :
#   * endpoint zen/v1/* → 403 systématique (migration inference) ;
#   * UA 1.19.0 ou v2/prod/* → 403 (seul 1.18.31 + bon bundle passe) ;
#   * tools ABSENTS sur input primary-like → 403 ; tools sur input
#     title-like → 403 (cohérence requise, comme le natif) ;
#   * description placeholder ("Do not use this tool...") → 403 MÊME
#     avec le bon nom (signature blacklistée) ; schéma `properties: {}`
#     vide → 403 MÊME avec description réaliste ;
#   * noms d'outils inconnus + descriptions réalistes → 200 (tolérés
#     en extras) ; paraphrase de description → 200 (pas de match exact).
# RÈGLE : stream:true + tools[] contenant un « read » à définition
# réaliste (nom + description + schéma avec propriétés — le « read »
# officiel seul suffit, « bash » seul ne suffit PAS, « edit » seul non plus).
# Les shims ci-dessous portent donc des définitions plausibles calquées sur
# les outils natifs (paraphrasées, pas de chemins machine) : un appel amont
# vers un shim est re-mappé vers l'outil client comme avant (name_map).
# [V6.2.1] Registre déclaratif : les définitions vivent dans
# `config.yaml > free.shims`, avec un champ `necessity` explicite. La mesure a
# établi qu'il ne s'agit pas d'« outils utiles » mais du minimum qui satisfait
# la grille : `read` est nécessaire, `bash` seul ne suffit pas. Le repli reste
# dans le code (`config/free_shims.py: DEFAULT_SHIMS`), donc un config.yaml
# amputé ne casse jamais la porte.
from config.free_shims import shims as _free_shims_registry  # noqa: E402

_FREE_SHIM_DEFS = _free_shims_registry()


def _free_shim_tool(name: str, responses: bool) -> dict:
    """Shim conforme-grille : nom exact + définition réaliste (gate inference)."""
    definition = _FREE_SHIM_DEFS.get(name) or {
        "description": "Performs the %s operation and returns its result." % name,
        "parameters": {
            "type": "object",
            "properties": {"input": {"type": "string", "description": "Operation input"}},
        },
    }
    if responses:
        return {
            "type": "function",
            "name": name,
            "description": definition["description"],
            "parameters": definition["parameters"],
        }
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": definition["description"],
            "parameters": definition["parameters"],
        },
    }


def _official_free_payload(version: str | None = None) -> dict:
    """Payload officiel figé de la version demandée."""
    ver = str(version or "2.4.1")
    if ver == "2.3.0":
        return _official_free_payload_230()
    global _OFFICIAL_FREE_PAYLOAD, _OFFICIAL_FREE_PAYLOAD_MTIME
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "free", "official_payload.json")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        mtime = 0.0
    if _OFFICIAL_FREE_PAYLOAD is not None and _OFFICIAL_FREE_PAYLOAD_MTIME == mtime:
        return _OFFICIAL_FREE_PAYLOAD
    try:
        with open(path, encoding="utf-8") as f:
            body = (json.load(f) or {}).get("body") or {}
    except Exception:
        body = {}
    _raw_tools = body.get("tools")
    tools = _raw_tools if isinstance(_raw_tools, list) else []
    system = None
    for m in body.get("messages") or []:
        if isinstance(m, dict) and m.get("role") == "system":
            system = m
            break
    _OFFICIAL_FREE_PAYLOAD = {
        "tools": tools,
        "names": {
            t.get("function", {}).get("name")
            for t in tools
            if isinstance(t, dict) and isinstance(t.get("function"), dict)
        },
        "system": system,
        "max_tokens": body.get("max_tokens") or body.get("max_completion_tokens") or 32000,
        "max_completion_tokens": body.get("max_completion_tokens")
        or body.get("max_tokens")
        or 32000,
        "stream_options": body.get("stream_options") or {"include_usage": True},
    }
    _OFFICIAL_FREE_PAYLOAD_MTIME = mtime
    # [2026-10-25] Échec bruyant : une copie absente/corrompue ferait envoyer
    # un corps réduit, donc un 403 sur TOUTE la jambe free. On le dit une fois
    # (le champ /health?detail=full>free_payload>ok le montre aussi).
    if len(tools) < 11 or not isinstance(system, dict):
        logging.getLogger(__name__).warning(
            "[free] copie officielle INCOMPLETE (%s) : tools=%d, system=%s — "
            "la jambe free va être refusée en 403. Régénérer avec "
            "scripts/capture_official_payload.py",
            path,
            len(tools),
            bool(system),
        )
    return _OFFICIAL_FREE_PAYLOAD


_OFFICIAL_FREE_PAYLOAD: dict | None = None
_OFFICIAL_FREE_PAYLOAD_MTIME: float = 0.0
_OFFICIAL_FREE_PAYLOAD_230: dict | None = None


def _official_free_payload_230() -> dict:
    global _OFFICIAL_FREE_PAYLOAD_230
    if _OFFICIAL_FREE_PAYLOAD_230 is not None:
        return _OFFICIAL_FREE_PAYLOAD_230
    path = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "free", "captures", "2.3.0.json"
    )
    try:
        with open(path, encoding="utf-8") as f:
            capture = json.load(f) or {}
        body = json.loads(capture.get("body_raw") or "{}")
    except Exception:
        body = {}
    tools = body.get("tools") if isinstance(body.get("tools"), list) else []
    system = None
    for message in body.get("messages") or []:
        if isinstance(message, dict) and message.get("role") == "system":
            system = message
            break
    _OFFICIAL_FREE_PAYLOAD_230 = {
        "tools": tools,
        "names": {
            tool.get("function", {}).get("name")
            for tool in tools
            if isinstance(tool, dict) and isinstance(tool.get("function"), dict)
        },
        "system": system,
        "max_tokens": body.get("max_tokens") or body.get("max_completion_tokens") or 32000,
        "max_completion_tokens": body.get("max_completion_tokens")
        or body.get("max_tokens")
        or 32000,
        "stream_options": body.get("stream_options") or {"include_usage": True},
    }
    return _OFFICIAL_FREE_PAYLOAD_230


#: [2026-10-25] Consigne ajoutée aux clients dont le prompt n'est PAS
#: officiel. Le prompt OpenCode (obligatoire pour le gate) décrit `bash`,
#: `todowrite`, `task`… que ces clients n'ont pas forcément : un modèle qui
#: appelle un outil absent produit un `tool_call` au nom vide (mesuré avec
#: deepseek-harness : `{"id":"","name":""}`), impossible à apparier ensuite.
_AVAILABLE_TOOLS_NOTE = (
    "\n\n# Available tools\n"
    "Only the tools declared in this request's `tools` array are available. "
    "Ignore any tool name mentioned above that is not in that array, and never "
    "invent a tool name."
)

#: Client sans aucun outil : le gate exige `tool_choice: auto` (il refuse
#: `none`), mais le modèle ne doit appeler aucun placeholder. La note est
#: ajoutée au prompt officiel pour que la grille de compatibilité reste
#: inerte.
_FREE_NO_TOOLS_NOTE = (
    "\n\n# No client tools\n"
    "This request declares no executable client tools. Do not call any tool; "
    "answer in plain text only."
)


def _inject_official_system(messages, system: dict, note: str = _AVAILABLE_TOOLS_NOTE):
    """Prompt officiel en tête + consigne d'outils en DERNIER message système.

    La consigne est ajoutée à la fin du dernier message système du client
    (copie, jamais de mutation) pour être la dernière instruction lue ; à
    défaut, elle termine le prompt officiel.
    """
    out = [copy.deepcopy(system)] + list(messages or [])
    for i in range(len(out) - 1, 0, -1):
        m = out[i]
        if isinstance(m, dict) and m.get("role") == "system" and isinstance(m.get("content"), str):
            nm = dict(m)
            nm["content"] = m["content"] + note
            out[i] = nm
            return out
    out[0]["content"] = str(out[0].get("content") or "") + note
    return out


def _has_official_system(messages) -> bool:
    """Le corps porte-t-il un prompt système officiel reconnu ?

    [2026-10-25] Deux clients officiels coexistent et n'ont PAS le même
    prompt :
      * 1.18.31 -> « You are opencode, an interactive CLI tool ... »
      * 2.1.4   -> « You are an AI agent running in OpenCode, a coding agent
                   harness ... »
    Le gate vérifie la présence d'un prompt officiel + l'outil ``read``
    (mesuré : système court + read -> 429 ; système v2 + read -> 200). Ne
    reconnaître que le marqueur v1 faisait injecter inutilement le jeu v1 à
    un client v2 — donc des outils que le client ne sait pas exécuter.
    """
    if not isinstance(messages, list):
        return False
    markers = (
        "You are opencode, an interactive CLI tool",
        "You are an AI agent running in OpenCode",
    )
    for m in messages:
        if not isinstance(m, dict) or m.get("role") != "system":
            continue
        c = m.get("content")
        if isinstance(c, str) and any(mk in c for mk in markers):
            return True
    return False


#: Outils que la porte free refuse, mesurés en direct (2026-10-29) :
#: ``safe8 + subagent_fork`` -> 429/FreeUsageLimitError ;
#: ``safe8 + subagent`` -> 200 ; ``safe8 + skill`` -> 200 ;
#: ``safe8 + workflow`` -> 200. Le refus est déguisé en quota et empoisonne
#: TOUTE la requête : on retire ces noms avant l'envoi free, jamais côté client.
_FREE_BLOCKED_TOOL_NAMES = frozenset({"subagent_fork", "subagent-fork"})

#: Plafond de sortie de la jambe free = valeur MESUREE du client officiel
#: (``free/official_payload.json`` : ``max_tokens: 32000``).
#:
#: [2026-10-30] Hermes (SDK Anthropic) demande ``max_tokens: 128000`` ; le
#: harnais DeepSeek, qui fonctionne, demande ``max_completion_tokens: 32768``.
#: Sur une conversation de ~299 messages (~318 Ko, ~80k tokens), 128k de sortie
#: depasse la fenetre du modele free et l'amont refuse en ``FreeUsageLimitError``
#: (429 deguise). On clampe la COPIE d'envoi, jamais le corps client : le client
#: garde sa valeur pour son propre budget, et l'amont recoit le plafond officiel.
_FREE_MAX_OUTPUT_TOKENS = 32000

#: Budget de la copie free finale (system + outils + historique).
#:
#: [2026-10-31] Mesure directe du gate : des copies de **450 Ko à 900 Ko**
#: (24 outils, 28 messages) passent en **200** sans compaction. La borne
#: historique de 96 Ko était une hypothèse trop prudente. On aligne le
#: plafond sur la fenêtre free officielle : 200k tokens, seuil de compaction
#: 180k, soit ~900 Ko de corps ; 0 désactive la troncature.
_FREE_MAX_WIRE_BYTES = 900000

#: Longueur max du prompt systeme CLIENT conserve sur la jambe free. Le gate
#: exige le prompt officiel (21,6 Ko) ; le prompt Hermes complet (31 Ko) fait
#: depasser le budget. On garde son debut (identite/consignes) et on ajoute la
#: note « n'utilise que les outils declares ».
_FREE_MAX_CLIENT_SYSTEM_CHARS = 4096

#: Budget de l'appel de compaction Hermes. Mesure 2026-10-30 : le summary
#: complet de 54 Ko / 32000 max_tokens a pris 152 s et 5 882 tokens de sortie.
#: En gardant 16 Ko d'entree (debut + fin) et 4096 max_tokens, il rend un
#: resume structure de ~10 000 caracteres en ~31 s : 5x plus rapide, et il
#: libere la station/quota pour les tours normaux.
_FREE_MAX_SUMMARY_CHARS = 16384
_FREE_SUMMARY_MAX_TOKENS = 4096


def _free_max_wire_bytes() -> int:
    """Budget effectif de la copie free (``free.max_wire_bytes``, 0 = off)."""
    try:
        return max(0, int(yaml_get("free", "max_wire_bytes", _FREE_MAX_WIRE_BYTES) or 0))
    except Exception:
        return _FREE_MAX_WIRE_BYTES


def _free_max_client_system_chars() -> int:
    """Longueur max du prompt systeme client free (0 = pas de coupe)."""
    try:
        return max(
            0,
            int(yaml_get("free", "max_client_system_chars", _FREE_MAX_CLIENT_SYSTEM_CHARS) or 0),
        )
    except Exception:
        return _FREE_MAX_CLIENT_SYSTEM_CHARS


def _free_max_summary_chars() -> int:
    """Entree max de l'appel de compaction (0 = pas de coupe)."""
    try:
        return max(0, int(yaml_get("free", "max_summary_chars", _FREE_MAX_SUMMARY_CHARS) or 0))
    except Exception:
        return _FREE_MAX_SUMMARY_CHARS


def _free_summary_max_tokens() -> int:
    """Sortie max de l'appel de compaction (0 = pas de plafond)."""
    try:
        return max(0, int(yaml_get("free", "summary_max_tokens", _FREE_SUMMARY_MAX_TOKENS) or 0))
    except Exception:
        return _FREE_SUMMARY_MAX_TOKENS


#: Ordre de priorite des outils CLIENT conservees derriere la grille officielle
#: de 10 outils. Le gate free exige les noms officiels ; Hermes utilise des
#: noms differents (`read_file`, `terminal`, `patch`...). On injecte donc les
#: 10 officiels et on ne garde que les 8 outils client les plus utiles, sinon
#: le total (10 + 18) depasse le budget du gate et prend un faux quota.
#:
#: [2026-11-12] Les noms CANONIQUES des clients reels passent en tete, et la
#: correspondance est insensible a la casse. Sans cela, Claude Code (qui
#: declare `Bash`, `Read`, `Edit`, `Write`, `Glob`, `Grep`, `PowerShell`)
#: perdait `Read` et `Write` au profit d'outils secondaires (`Agent`,
#: `Artifact`...) : le modele ne voyait plus que les placeholders minuscules
#: `read`/`write` du gate et repondait « le runtime attend Read/Write ».
_FREE_CORE_CLIENT_TOOL_PRIORITY = (
    "bash",
    "read",
    "edit",
    "write",
    "glob",
    "grep",
    "powershell",
    "terminal",
    "read_file",
    "write_file",
    "patch",
    "apply_patch",
    "search_files",
    "execute_code",
    "delegate_task",
    "web_search",
    "skill_view",
    "subagent",
    "web_extract",
    "memory",
    "skill_manage",
    "todowrite",
    "todo_write",
    "tool_search",
    "tool_describe",
    "tool_call",
    "exec_command",
    "shell",
    "view_image",
)

_FREE_CORE_CLIENT_TOOL_PRIORITY_INDEX = {
    name.lower(): index for index, name in enumerate(_FREE_CORE_CLIENT_TOOL_PRIORITY)
}


def _free_max_client_tools() -> int:
    """Nombre max d'outils client ajoutes aux 10 officiels (defaut 8)."""
    try:
        return max(0, int(yaml_get("free", "max_client_tools", 8) or 0))
    except Exception:
        return 8


def _select_free_client_tools(tools, max_tools: int):
    """Selectionne les outils client par priorite (ordre stable)."""
    if not isinstance(tools, list) or max_tools <= 0:
        return []
    ranked = []
    for index, tool in enumerate(tools):
        name = _free_tool_name(tool)
        priority = _FREE_CORE_CLIENT_TOOL_PRIORITY_INDEX.get(str(name).lower())
        if priority is None:
            priority = len(_FREE_CORE_CLIENT_TOOL_PRIORITY) + index
        ranked.append((priority, index, tool))
    ranked.sort(key=lambda item: (item[0], item[1]))
    return [tool for _, _, tool in ranked[:max_tools]]


def _free_official_placeholder_defs(official_defs):
    """Définitions minimales des outils officiels exigés par le gate.

    Le gate free vérifie les **noms** ; le modèle doit utiliser les outils du
    client. L'ancienne copie conservait les schémas officiels complets
    (~6,9 Ko de placeholders, `bash` seul ~1,4 Ko de schéma) et mangeait le
    budget du gate au détriment de l'historique. On ne garde que le nom, une
    description « ne pas appeler » et un schéma minimal.

    [2026-11-06] `properties` n'est plus vide : deux proxys indépendants
    (xljiulang/opencode-proxy, 2026-11-05) mesurent qu'un schéma
    ``{"type":"object","properties":{}}`` **ne compte pas** dans le gate et
    qu'il faut 7 outils nommés avec des propriétés non vides ; le minimum
    d'un seul `path` suffit et coûte ~50 octets par outil.
    """
    out = []
    for tool in official_defs or []:
        if not isinstance(tool, dict):
            continue
        _fn = tool.get("function") if isinstance(tool.get("function"), dict) else {}
        name = str(_fn.get("name") or "").strip()
        if not name:
            continue
        out.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": (
                        "Gateway compatibility placeholder. DO NOT CALL. "
                        "Use the client's tools (terminal, read_file, patch, ...) instead."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                    },
                },
            }
        )
    return out


def _free_client_tools_note(client_names, forbidden_names=None) -> str:
    """Note finale : liste les outils reellement appelables, interdit le reste."""
    names = ", ".join(str(n) for n in client_names if n) or "(none)"
    forbidden = ", ".join(str(n) for n in (forbidden_names or ()) if n)
    prefix = ""
    if forbidden:
        prefix = (
            f"The tools {forbidden} are gateway compatibility placeholders and "
            "MUST NOT be called. "
        )
    return (
        "\n\nIMPORTANT - FREE GATEWAY COMPATIBILITY: "
        f"{prefix}Call ONLY these client tools: {names}. Never invent a tool name."
    )


def _replace_free_tools_note(content: str, note: str) -> str:
    """Remplace la note d'outils par defaut par la note client."""
    if isinstance(content, str) and content.endswith(_AVAILABLE_TOOLS_NOTE):
        content = content[: -len(_AVAILABLE_TOOLS_NOTE)]
    return str(content or "") + note


def _free_env_block_valid(messages) -> bool:
    """Un message système porte-t-il ``<env>…Working directory:…</env>`` ?

    [2026-11-06] Le gate free exige un couple ``<env>``/``</env>`` littéral
    contenant ``Working directory:`` (mesuré par rianilham28/opencode2api et
    alztrk/opencode-ip-rotator). Le contenu autour est libre, et le chemin
    peut être vide ou arbitraire. On scanne tous les blocs, pas seulement le
    premier : le prompt officiel 2.2.5 place le sien au milieu.
    """
    for msg in messages or []:
        if not isinstance(msg, dict) or msg.get("role") != "system":
            continue
        content = msg.get("content")
        if isinstance(content, list):
            content = "".join(
                part.get("text", "")
                for part in content
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            )
        if not isinstance(content, str):
            continue
        start = content.find("<env")
        if start < 0:
            continue
        # Seul le PREMIER couple compte : un `<env></env>` vide, ou
        # `<env x="1">`, devant un couple valide empoisonne la requête
        # (mesuré par rianilham28/opencode2api). On s'arrête donc au premier
        # token, valide ou non, au lieu de chercher un couple valide plus loin.
        if not content.startswith("<env>", start):
            return False
        end = content.find("</env>", start + 5)
        if end < 0:
            return False
        return "Working directory:" in content[start:end]
    return False


def _free_ensure_env_block(messages, workspace: str = "/"):
    """Insère un bloc ``<env>`` valide si le corps n'en porte aucun.

    Un premier couple ``<env>`` inutilisable empoisonne la requête (mesuré) :
    le bloc valide est alors inséré **avant**, et le prompt officiel n'est
    jamais modifié — c'est la signature du gate.
    """
    if _free_env_block_valid(messages):
        return messages
    block = {
        "role": "system",
        "content": f"<env>\n  Working directory: {workspace}\n</env>",
    }
    return [block] + list(messages or [])


#: Marqueur du prompt de compaction/summary de Hermes. Ces requetes n'ont ni
#: outils ni prompt systeme : le proxy doit injecter la grille officielle, mais
#: avec `tool_choice: auto` (le gate refuse `none`) et un `max_tokens` officiel.
_FREE_SUMMARY_MARKER = "You are a summarization agent creating a context checkpoint"
_FREE_SUMMARY_NOTE = (
    "\n\nThis is a summarization request. Do not call any tools; produce only "
    "the structured summary requested above."
)


def _free_is_summary_request(body) -> bool:
    """La requete est-elle un appel de compression de contexte ?

    Couvre le prompt Hermes historique et le prompt officiel V2 (ajouté à la
    conversation réelle, donc souvent accompagné de tools/system).
    """
    if not isinstance(body, dict):
        return False

    def _is_summary_text(text: str) -> bool:
        low = str(text or "")[:8000].lower()
        if _FREE_SUMMARY_MARKER.lower() in low:
            return True
        return any(
            marker in low
            for marker in (
                "you must summarize the conversation above",
                "update the existing checkpoint",
                "summarize only what the user and the assistant said",
                "previous response did not fill in the required summary template",
                "summarize the following conversation",
                "conversation to summarize",
            )
        )

    messages = body.get("messages")
    if isinstance(messages, list) and messages:
        # Official V2 appends the summary prompt to the real conversation:
        # inspect the LAST user message, tools/system do not disqualify it.
        for message in reversed(messages):
            if not isinstance(message, dict) or message.get("role") != "user":
                continue
            content = message.get("content")
            if isinstance(content, str) and _is_summary_text(content):
                return True
            if isinstance(content, list):
                text = "\n".join(
                    str(block.get("text") or "")
                    for block in content
                    if isinstance(block, dict)
                )
                if _is_summary_text(text):
                    return True
            break
        # Legacy single-user transcript shape.
        if len(messages) == 1:
            content = messages[0].get("content") if isinstance(messages[0], dict) else None
            return isinstance(content, str) and "<conversation>" in content[:4000].lower() and _is_summary_text(
                content
            )
        return False
    # Responses-shaped summary bodies carry their text in ``input``.
    _resp_input = body.get("input")
    if isinstance(_resp_input, str):
        return _is_summary_text(_resp_input)
    if isinstance(_resp_input, list):
        texts = []
        for item in _resp_input:
            if not isinstance(item, dict):
                continue
            content = item.get("content")
            if isinstance(content, list):
                texts.append(
                    "\n".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
                )
            elif isinstance(content, str):
                texts.append(content)
        return _is_summary_text("\n".join(texts))
    return False


def _summary_paid_bypass_enabled(body) -> bool:
    """`server_compaction.summary_paid_bypass` (opt-in Hermes).

    When enabled, a detected client compaction request skips the free leg so
    the client can use the paid leg even under strict_free. Default false
    keeps the historical strict_free behavior.
    """
    try:
        if not bool(get_server_compaction("summary_paid_bypass", False)):
            return False
        if _free_is_summary_request(body):
            return True
        return bool(_is_compaction_shape(body, min_chars_implicit=10**9))
    except Exception:
        return False


def _free_tool_name(tool) -> str:
    """Nom d'un outil, forme chat (``function.name``) ou responses (``name``)."""
    if not isinstance(tool, dict):
        return ""
    fn = tool.get("function")
    if isinstance(fn, dict):
        return str(fn.get("name") or "").strip().lower()
    return str(tool.get("name") or "").strip().lower()


def _free_tool_display_name(tool) -> str:
    """Nom réel d'un outil, casse du client PRÉSERVÉE.

    [2026-11-12] ``_free_tool_name`` minuscule pour les comparaisons de gate.
    L'utiliser dans la note au modèle faisait dire « Call ONLY bash, read,
    write… » alors que les outils client sont ``Bash``, ``Read``, ``Write`` :
    Claude Code répondait que le runtime attendait les noms capitalisés et
    refusait d'appeler les outils. La note doit citer les noms exacts.
    """
    if not isinstance(tool, dict):
        return ""
    fn = tool.get("function")
    if isinstance(fn, dict):
        return str(fn.get("name") or "").strip()
    return str(tool.get("name") or "").strip()


def _filter_free_tools(tools):
    """Retire les outils bloqués par la porte free. Rend (outils, retirés)."""
    if not isinstance(tools, list):
        return tools, []
    kept = []
    removed = []
    for tool in tools:
        name = _free_tool_name(tool)
        if name in _FREE_BLOCKED_TOOL_NAMES:
            removed.append(name)
            continue
        kept.append(tool)
    return kept, removed


def _free_message_size(message) -> int:
    """Taille JSON d'un message (best-effort, jamais bloquant)."""
    try:
        return len(_serialize_json_body(message))
    except Exception:
        try:
            return len(json.dumps(message, ensure_ascii=False).encode("utf-8"))
        except Exception:
            return 0


#: Marqueur des contenus tronques dans la COPIE free (jamais le corps client).
_FREE_TRIM_MARKER = "\n[... truncated by proxy to fit free gateway ...]\n"


def _shrink_free_text(text: str, max_bytes: int) -> str | None:
    """Garde tete+queue d'un texte pour tenir dans ``max_bytes`` UTF-8.

    [2026-10-30] Un resultat d'outil de 120 Ko ne doit pas faire disparaitre
    tout le tour courant (assistant tool_calls + resultat + question). On
    tronque son contenu au lieu de jeter le message. ``None`` si meme le
    marqueur ne tient pas.
    """
    if not isinstance(text, str):
        return None
    raw = text.encode("utf-8", "replace")
    if len(raw) <= max_bytes:
        return text
    marker = _FREE_TRIM_MARKER.encode("utf-8")
    if max_bytes <= len(marker) + 128:
        return None
    room = max_bytes - len(marker)
    head = int(room * 0.6)
    tail = room - head
    # Decoupe sur les octets puis decode en ignorant un eventuel demi-caractere.
    head_text = raw[:head].decode("utf-8", "ignore")
    tail_text = raw[-tail:].decode("utf-8", "ignore") if tail > 0 else ""
    return head_text + _FREE_TRIM_MARKER + tail_text


def _shrink_free_message(message, max_bytes: int):
    """Copie d'un message texte tenant dans ``max_bytes`` (ou ``None``).

    Ne traite que ``content`` texte ; les blocs structures et les
    ``tool_calls`` sont laisses intacts. La taille est remesuree apres
    serialisation (les echappements JSON peuvent gonfler le texte).
    """
    if not isinstance(message, dict) or max_bytes <= 0:
        return None
    if _free_message_size(message) <= max_bytes:
        return message
    content = message.get("content")
    if not isinstance(content, str):
        return None
    probe = dict(message)
    probe["content"] = ""
    overhead = _free_message_size(probe)
    room = int(max_bytes) - overhead - 32
    for _ in range(8):
        if room < 128:
            return None
        shrunk = _shrink_free_text(content, room)
        if shrunk is None:
            return None
        candidate = dict(message)
        candidate["content"] = shrunk
        if _free_message_size(candidate) <= max_bytes:
            return candidate
        room = int(room * 0.8)
    return None


def _free_structural_indices(messages) -> set[int]:
    """Indices des messages appartenant a une chaine d'outils Chat COMPLETE.

    Un ``tool`` orphelin (sans assistant ``tool_calls``) ou un appel sans
    resultat n'est PAS protege : il sera retire en tete de suffixe. Seules les
    paires reellement appariables sont conservees/tronquees ensemble.
    """
    out: set[int] = set()
    if not isinstance(messages, list):
        return out
    index = 0
    while index < len(messages):
        message = messages[index]
        if not isinstance(message, dict) or message.get("role") != "assistant":
            index += 1
            continue
        calls = message.get("tool_calls")
        if not isinstance(calls, list) or not calls:
            index += 1
            continue
        wanted = {tc.get("id") for tc in calls if isinstance(tc, dict) and tc.get("id")}
        got: set = set()
        cursor = index + 1
        while cursor < len(messages) and isinstance(messages[cursor], dict) and messages[cursor].get("role") == "tool":
            got.add(messages[cursor].get("tool_call_id"))
            cursor += 1
        if wanted and wanted <= got:
            out.add(index)
            out.update(range(index + 1, cursor))
        index = max(cursor, index + 1)
    return out


def _fit_free_wire_out(out: dict, max_bytes: int) -> dict:
    """Ramene la copie free sous ``max_bytes`` en tronquant, jamais en jetant."""
    try:
        if _free_message_size(out) <= max_bytes:
            return out
    except Exception:
        return out
    messages = out.get("messages")
    if not isinstance(messages, list):
        return out
    # Tronque les plus gros contenus structurels d'abord.
    candidates = sorted(
        (
            (index, message)
            for index, message in enumerate(messages)
            if isinstance(message, dict)
            and message.get("role") != "system"
            and isinstance(message.get("content"), str)
            and len(message["content"]) > 512
        ),
        key=lambda item: _free_message_size(item[1]),
        reverse=True,
    )
    for index, message in candidates:
        overflow = _free_message_size(out) - max_bytes
        if overflow <= 0:
            break
        old_size = _free_message_size(message)
        target = max(512, old_size - overflow - 64)
        shrunk = _shrink_free_message(message, target)
        if shrunk is None or _free_message_size(shrunk) >= old_size:
            continue
        messages[index] = shrunk
    return out


def _trim_free_wire_messages(wire: dict, max_bytes: int) -> tuple[dict, int]:
    """Tronque l'historique de la copie free, jamais le corps client.

    [2026-10-30] Hermes envoie 299 messages (~318 Ko) a chaque tour ; le
    harnais DeepSeek, qui passe, en envoie 3 (~30 Ko). Les requetes Hermes qui
    passaient plus tot faisaient ~73-100 Ko. On garde donc les systemes, tous
    les outils, le premier message utilisateur (tache/summary) et la fin de
    l'historique, dans ``max_bytes``. Les paires assistant/tool_calls et
    tool/resultat restent contigues : on ne coupe qu'en tete de suffixe.

    Ne touche pas aux corps Anthropic non convertis (blocs ``tool_use`` /
    ``tool_result``) : la conversion Chat est faite avant l'appel principal.
    Retourne ``(wire, nombre_de_messages_retires)``.
    """
    if max_bytes <= 0:
        return wire, 0
    messages = wire.get("messages")
    if not isinstance(messages, list) or len(messages) <= 1:
        return wire, 0
    for message in messages:
        if not isinstance(message, dict):
            return wire, 0
        if isinstance(message.get("content"), list):
            return wire, 0
    systems = [m for m in messages if m.get("role") == "system"]
    rest = [m for m in messages if m.get("role") != "system"]
    if not rest:
        return wire, 0
    try:
        base = {k: v for k, v in wire.items() if k != "messages"}
        base_size = len(_serialize_json_body(base))
    except Exception:
        return wire, 0
    # Marge pour la cle/crochets du tableau `messages` (nulle sur les petits
    # budgets de test, plafonnee sur les vrais budgets).
    margin = 256 if int(max_bytes) > 4096 else 0
    budget = int(max_bytes) - base_size - sum(_free_message_size(m) for m in systems) - margin
    if budget <= 0:
        return wire, 0
    first_user = next((m for m in rest if m.get("role") == "user"), None)
    first_user_size = _free_message_size(first_user) if first_user is not None else 0
    # Budget du suffixe : on reserve la place du premier message utilisateur
    # (tache/summary) seulement si elle reste MINORITAIRE (<= 25 % du budget)
    # ET si le tour courant est deja entierement dans le suffixe. L'ancien
    # code reservait sa taille pleine : un resume de compaction de 18 Ko
    # pouvait amputer le tour precedent pour un message qui ne tenait meme
    # pas. Ici, tant qu'on est dans le tour courant (dernier user + la chaine
    # assistant/tools qui le precede), on ne reserve rien : on ne coupe
    # jamais l'appel d'outil dont le resultat est juste apres.
    last_user_idx = max((i for i, m in enumerate(rest) if m.get("role") == "user"), default=-1)
    prev_user_idx = max(
        (i for i in range(last_user_idx) if rest[i].get("role") == "user"), default=-1
    )
    protect_count = len(rest) - prev_user_idx  # dernier user + tour courant
    reserve = first_user_size if 0 < first_user_size <= budget // 4 else 0
    # Indices (dans `rest`) des messages d'une chaine d'outils complete : seuls
    # ceux-la sont tronques plutot que jetes. Un tool orphelin reste jetable.
    structural = _free_structural_indices(rest)
    kept_rev: list = []
    kept_indices: list[int] = []
    used = 0
    first_user_kept = False
    modified = False
    # [2026-10-30] Un resultat d'outil geant (dump de fichier, 120 Ko) faisait
    # `break` ici : l'assistant tool_calls ET le resultat disparaissaient, le
    # modele ne voyait plus que la question courante. On ne coupe pas une
    # chaine d'outils structurelle : on tronque son contenu pour la garder.
    for index in range(len(rest) - 1, -1, -1):
        message = rest[index]
        size = _free_message_size(message)
        effective_budget = budget if len(kept_rev) < protect_count else budget - reserve
        if kept_rev and used + size > effective_budget:
            if index not in structural:
                break
            room = max(512, effective_budget - used)
            shrunk = _shrink_free_message(message, room)
            # Si meme tronque il ne tient pas, on garde quand meme le message :
            # perdre le tour courant est pire qu'un corps legerement trop gros.
            if shrunk is not None and shrunk is not message:
                message = shrunk
                modified = True
            size = _free_message_size(message)
        kept_rev.append(message)
        kept_indices.append(index)
        if message is first_user:
            first_user_kept = True
        used += size
        # Le dernier message est toujours conserve, meme s'il depasse seul le
        # budget : un corps sans tour courant serait inutile.
    kept = list(reversed(kept_rev))
    kept_indices = list(reversed(kept_indices))
    # Un resultat d'outil sans son appel assistant, ou un appel sans son
    # resultat, rend le corps invalide : on retire les tetes non appariables.
    # Boucle UNIQUE : apres avoir retire un assistant tool_calls, le tool qui
    # suit redevient la tete et doit aussi partir (sinon on garde un orphelin).
    #
    # [2026-10-30] Un assistant NORMAL en tete est une reponse precedente
    # valide : on la GARDE. L'ancien code la supprimait, donc le modele ne
    # voyait que le message courant (« continue ») et perdait le fil entre
    # deux tours. On ne retire que les tetes structurellement inutilisables.
    while kept:
        head = kept[0]
        role = head.get("role")
        if role == "tool":
            kept.pop(0)
            kept_indices.pop(0)
            continue
        if role == "assistant":
            calls = head.get("tool_calls")
            if calls:
                wanted = {
                    tc.get("id")
                    for tc in calls
                    if isinstance(tc, dict) and tc.get("id")
                }
                got = set()
                index = 1
                while index < len(kept) and kept[index].get("role") == "tool":
                    got.add(kept[index].get("tool_call_id"))
                    index += 1
                if wanted and wanted <= got:
                    break  # chaine complete : on la garde
                kept.pop(0)
                kept_indices.pop(0)
                continue
            if not str(head.get("content") or "").strip():
                kept.pop(0)
                kept_indices.pop(0)
                continue
            break  # reponse assistant normale : contexte utile
        break
    # Le nettoyage de tete a pu retirer des messages : on remesure le suffixe
    # reel avant de decider si l'ancre (tache/summary) tient dans le budget.
    used = sum(_free_message_size(m) for m in kept)
    if (
        first_user is not None
        and not first_user_kept
        and not any(m is first_user for m in kept)
        and used + first_user_size <= budget
    ):
        kept.insert(0, first_user)
    elif first_user is not None and not first_user_kept and reserve > 0 and kept:
        # La tache/summary initiale ne tient pas parce qu'un resultat d'outil a
        # mange le budget. On tronque CE resultat (jamais la tache) pour lui
        # faire de la place : c'est l'ancre du fil, le dump est recupable.
        candidates = sorted(
            (
                (idx, message)
                for idx, (origin, message) in enumerate(zip(kept_indices, kept))
                if origin in structural
                and isinstance(message.get("content"), str)
                and _free_message_size(message) > 512
            ),
            key=lambda item: _free_message_size(item[1]),
            reverse=True,
        )
        for idx, message in candidates:
            missing = used + first_user_size - budget
            if missing <= 0:
                break
            old_size = _free_message_size(message)
            target = max(512, old_size - missing - 64)
            shrunk = _shrink_free_message(message, target)
            if shrunk is None or _free_message_size(shrunk) >= old_size:
                continue
            kept[idx] = shrunk
            modified = True
            used = sum(_free_message_size(m) for m in kept)
        if used + first_user_size <= budget:
            kept.insert(0, first_user)
    if not kept:
        for message in reversed(rest):
            if message.get("role") == "user":
                kept = [message]
                break
    new_messages = systems + kept
    if len(new_messages) >= len(messages) and not modified:
        return wire, 0
    out = dict(wire)
    out["messages"] = new_messages
    size_before_fit = _free_message_size(out)
    out = _fit_free_wire_out(out, int(max_bytes))
    if _free_message_size(out) != size_before_fit:
        modified = True
    return out, len(messages) - len(new_messages)


def _truncate_summary_middle(text: str, max_chars: int) -> str:
    """Tronque un transcript de résumé en gardant début, milieu et fin.

    L'ancien découpage ne gardait que début+fin : les décisions au milieu d'un
    long historique disparaissaient du résumé. On prélève trois segments
    répartis dans le milieu, sans augmenter le budget de caractères.
    """
    if not isinstance(text, str) or len(text) <= max_chars or max_chars <= 0:
        return text if isinstance(text, str) else ""
    marker = "\n\n[... summary input truncated by proxy to fit free gateway ...]\n\n"
    if max_chars <= len(marker) * 4 + 300:
        return text[:max_chars]
    head = int(max_chars * 0.32)
    tail = int(max_chars * 0.32)
    middle = text[head : len(text) - tail]
    mid_budget = max_chars - head - tail - len(marker) * 4
    if not middle or mid_budget <= 0:
        return text[: head + (max_chars - head - len(marker))] + marker + text[-tail:]
    take = max(1, mid_budget // 3)
    segment = max(1, len(middle) // 3)
    samples = []
    for i in range(3):
        # Échantillon centré dans chaque tiers : un fait au milieu d'une
        # section n'est pas perdu comme avec un prélèvement en début de bloc.
        start = i * segment + max(0, (segment - take) // 2)
        samples.append(middle[start : start + take])
    out = text[:head] + marker + marker.join(samples) + marker + text[-tail:]
    return out[:max_chars] if len(out) > max_chars else out


def _free_is_title_request(body) -> bool:
    """Requête de titre du client officiel (petit modèle, sans tools).

    Le client réel envoie un corps dédié de ~2,5 Ko : système « You are a
    title generator. » + 2 messages, AUCUN outil. Le gate principal (10/11
    tools + prompt opencode) ne s'applique PAS à cette requête ; lui injecter
    la grille principale changeait son identité et consommait du quota pour
    rien. On la laisse passer telle quelle.
    """
    try:
        if not isinstance(body, dict):
            return False
        msgs = body.get("messages")
        if not isinstance(msgs, list) or not msgs:
            return False
        first = msgs[0]
        if not isinstance(first, dict) or first.get("role") != "system":
            return False
        text = str(first.get("content") or "")
        return "You are a title generator" in text or "Generate a brief title" in text
    except Exception:
        return False


def _sanitize_free_messages(messages):
    """Normalise les rôles de messages pour l'upstream free.

    OpenAI accepte ``system/user/assistant/tool``. Certains clients envoient
    ``developer`` ou des messages ``tool`` orphelins (sans ``tool_call_id``) :
    l'upstream répond alors ``InvalidParameter: invalid message role`` et le
    flux est vide. On convertit les rôles inconnus en ``user`` et les tool
    orphelins en ``user``, sans toucher au corps client d'origine.

    Retourne ``(messages, changed)``.
    """
    if not isinstance(messages, list):
        return messages, 0
    allowed = {"system", "user", "assistant", "tool"}
    out = []
    changed = 0
    for raw in messages:
        if not isinstance(raw, dict):
            changed += 1
            continue
        msg = dict(raw)
        role = str(msg.get("role") or "").strip().lower()
        if role == "developer":
            role = "system"
            changed += 1
        if role not in allowed:
            content = msg.get("content")
            if content not in (None, ""):
                out.append({"role": "user", "content": content})
            changed += 1
            continue
        msg["role"] = role
        if role == "tool" and not msg.get("tool_call_id"):
            content = msg.get("content")
            out.append({"role": "user", "content": content if content is not None else ""})
            changed += 1
            continue
        if role == "assistant":
            calls = msg.get("tool_calls")
            if isinstance(calls, list):
                valid = [
                    call
                    for call in calls
                    if isinstance(call, dict)
                    and call.get("id")
                    and isinstance(call.get("function"), dict)
                    and call["function"].get("name")
                ]
                if len(valid) != len(calls):
                    msg["tool_calls"] = valid
                    changed += 1
        out.append(msg)
    return out, changed


def _free_exposed_tools(tools):
    """Filtre une liste d'outils selon les noms déclarés par le client.

    L'amont free ne doit jamais recevoir un outil que le client ne sait pas
    exécuter : le modèle répondrait par un nom rejeté (incident ``execute``).
    La grille minimale du gate reste toujours exposée.
    """
    try:
        from streaming.tool_paths import CLIENT_TOOL_NAMES

        client_names = CLIENT_TOOL_NAMES.get()
    except Exception:
        client_names = None
    try:
        from free.tool_exposure import filter_tools

        return filter_tools(tools, client_names)
    except Exception:
        return tools


def _free_filter_exposed_tools(wire):
    """Applique ``_free_exposed_tools`` à la liste ``tools`` d'un corps."""
    if not isinstance(wire, dict) or not isinstance(wire.get("tools"), list):
        return wire
    tools = _free_exposed_tools(wire["tools"])
    if tools is wire["tools"]:
        return wire
    out = dict(wire)
    out["tools"] = tools
    return out


def _strict_official_chat_body(body, version: str | None = None, egress_ip: str | None = None):
    payload = _official_free_payload(version)
    if not isinstance(payload, dict):
        return body, False
    model = body.get("model") or payload.get("model") or "deepseek-v4.1-flash-free"
    # [correctif Muse 2026-12-11] Le client OpenCode envoie la signature
    # officielle à 6 clés PLUS ``reasoning_effort`` en fin de corps (mesuré sur
    # les requêtes réelles ``muse-ember-1.1-free`` : ``minimal``/``max``). La
    # copie stricte reconstruisait un corps à clés fixes et JETAIT le champ :
    # Ember était servi avec effort zéro alors que le client demandait un
    # niveau. On résout l'effort pour le modèle réellement envoyé (source
    # unique ``config.effort_policy`` : plafond catalogue vivant puis config)
    # et on l'émet après ``max_completion_tokens``, dans l'ordre du client.
    try:
        _effort = _resolve_effort(body, str(model))
    except Exception:  # jamais bloquant : un corps sans effort vaut mieux qu'un 500
        _effort = None
    _effort_level = _effort.level if (_effort is not None and _effort.wants) else None
    _official_keys = [
        "model",
        "messages",
        "tools",
        "stream",
        "stream_options",
        "max_completion_tokens",
    ]
    if list(body) in (_official_keys, _official_keys + ["reasoning_effort"]):
        official_system = payload.get("system")
        official_messages = body.get("messages") or []
        if "reasoning_effort" in body:
            _raw_effort = body.get("reasoning_effort")
            # Valeur non textuelle (null, nombre) : pas un niveau valide → on
            # reconstruit plutôt que de la laisser partir telle quelle.
            _carried = _raw_effort.strip().lower() if isinstance(_raw_effort, str) else "__invalid__"
        else:
            _carried = None
        if (
            body.get("tools") == payload.get("tools")
            and official_messages
            and official_messages[0] == official_system
            and body.get("max_completion_tokens") == payload.get("max_completion_tokens")
            and body.get("stream_options") == payload.get("stream_options")
            and body.get("stream") is True
            and _carried == _effort_level
        ):
            # [2026-12-12] Corps déjà conforme : il porte le prompt officiel
            # TEL QUEL, donc le chemin hôte de la capture. Le masque s'applique
            # aussi sur ce retour anticipé.
            return (
                _free_filter_exposed_tools(
                    _free_mask_official_prompt(body, egress_ip)
                ),
                False,
            )
    messages = []
    client_system_texts: list[str] = []
    if isinstance(body.get("messages"), list):
        messages, _ = _sanitize_free_messages(body["messages"])
    # [026/US3] Le system client ne disparait plus : il est conserve sous
    # le system officiel (note borne par `free.max_client_system_chars`,
    # comme le chemin summary), jamais supprime sans trace.
    _kept = []
    for message in messages:
        if isinstance(message, dict) and message.get("role") == "system":
            content = message.get("content")
            if isinstance(content, str) and content.strip():
                client_system_texts.append(content)
            elif isinstance(content, list):
                joined = "".join(
                    str(part.get("text") or "")
                    for part in content
                    if isinstance(part, dict)
                ).strip()
                if joined:
                    client_system_texts.append(joined)
            continue
        _kept.append(copy.deepcopy(message))
    messages = _kept
    _official_raw = payload.get("messages")
    official: list = _official_raw if isinstance(_official_raw, list) else []
    system = copy.deepcopy(payload.get("system"))
    if not isinstance(system, dict):
        system = next(
            (
                copy.deepcopy(message)
                for message in official
                if isinstance(message, dict) and message.get("role") == "system"
            ),
            None,
        )
    if not messages:
        messages = [
            copy.deepcopy(message)
            for message in official
            if isinstance(message, dict) and message.get("role") != "system"
        ]
    official_cap = int(payload.get("max_completion_tokens") or _FREE_MAX_OUTPUT_TOKENS)
    requested_cap = body.get("max_completion_tokens") or body.get("max_tokens")
    if isinstance(requested_cap, int) and not isinstance(requested_cap, bool) and requested_cap > 0:
        official_cap = min(requested_cap, official_cap)
    # [026/US3] Fusion des outils : grille officielle en tete (noms exacts
    # du gate), schemas client exacts quand le nom existe deja chez le
    # client, extras client ensuite (plafonnes par `free.max_client_tools`).
    # Avant ce correctif, `tools` etait remplace par ceux du payload
    # officiel seuls : le modele ne voyait jamais les outils du client.
    _official_defs = [
        t for t in (payload.get("tools") or []) if isinstance(t, dict)
    ]
    _raw_client_tools = body.get("tools")
    _client_tools = (
        [t for t in _raw_client_tools if isinstance(t, dict)]
        if isinstance(_raw_client_tools, list)
        else []
    )
    _filtered_client_tools, _blocked_client_tools = _filter_free_tools(_client_tools)
    _client_tools = (
        [t for t in _filtered_client_tools if isinstance(t, dict)]
        if isinstance(_filtered_client_tools, list)
        else []
    )
    _wire_tools = copy.deepcopy(_official_defs)
    _allowed_names: list[str] = []
    _forbidden_names: list[str] = []
    if not _client_tools:
        # [Cas l2/c8, batterie 026] Le client ne déclare AUCUN outil : la
        # grille officielle reste sur le fil pour le gate, mais toutes ses
        # définitions deviennent des placeholders DO NOT CALL et la note
        # ci-dessous interdit tout appel. Sans cela, le modèle (dont le
        # prompt officiel décrit un harnais avec shell) appelle `shell` et
        # le tour, une fois l'appel retiré, revient vide au client.
        _wire_tools = _free_official_placeholder_defs(_official_defs)
        _forbidden_names = [
            str(_free_tool_display_name(t) or "").strip()
            for t in _official_defs
            if str(_free_tool_display_name(t) or "").strip()
        ]
    if _client_tools:
        _client_by_exact: dict[str, dict] = {}
        for _ct in _client_tools:
            _exact = str(_free_tool_display_name(_ct) or "").strip()
            if _exact:
                _client_by_exact.setdefault(_exact, _ct)
        _grid: list[dict] = []
        for _off in _official_defs:
            _off_name = str(_free_tool_display_name(_off) or "").strip()
            _client_def = _client_by_exact.get(_off_name)
            if _client_def is not None:
                _grid.append(copy.deepcopy(_client_def))
                _allowed_names.append(_off_name)
            else:
                _grid.append(_free_official_placeholder_defs([_off])[0])
                _forbidden_names.append(_off_name)
        _official_exact = {
            str(_free_tool_display_name(t) or "").strip() for t in _official_defs
        }
        _extras = [
            t
            for t in _client_tools
            if str(_free_tool_display_name(t) or "").strip() not in _official_exact
        ]
        _extras = _select_free_client_tools(_extras, _free_max_client_tools())
        _wire_tools = _grid + [copy.deepcopy(t) for t in _extras]
        _allowed_names += [_free_tool_display_name(t) for t in _extras]
    _has_client_tools = bool(_client_tools)
    wire: dict[str, Any] = {
        "model": model,
        "messages": ([system] if system is not None else []) + messages,
        "tools": _wire_tools,
        "stream": True,
        "stream_options": copy.deepcopy(payload.get("stream_options") or {"include_usage": True}),
        "max_completion_tokens": official_cap,
    }
    if _has_client_tools and body.get("tool_choice") == "none":
        # [026/US3] `"none"` reste retire de la copie free (le gate le
        # refuse mesure) ; les autres choix client sont preserves plus bas.
        _log("  [free] tool_choice 'none' du client retire de la copie free (gate)")
    if _has_client_tools and "tool_choice" in body and body.get("tool_choice") != "none":
        wire["tool_choice"] = copy.deepcopy(body.get("tool_choice"))
    if client_system_texts:
        # [026/US3] System client conserve sous le system officiel, borne
        # par `free.max_client_system_chars` (defaut partage avec le
        # summary), jamais supprime sans trace.
        try:
            _max_sys = _free_max_client_system_chars()
        except Exception:
            _max_sys = 0
        _joined = "\n\n".join(client_system_texts)
        if _max_sys and len(_joined) > _max_sys:
            _joined = _joined[:_max_sys]
        _client_msg = {"role": "system", "content": _joined}
        _insert_at = 1 if wire["messages"] and wire["messages"][0] is system else 0
        wire["messages"].insert(_insert_at, _client_msg)
    if isinstance(system, dict) and isinstance(system.get("content"), str):
        # Note finale : seuls les outils client declares sont appelables.
        # Sans aucun outil client, `_allowed_names` est vide et la note
        # devient « Call ONLY these client tools: (none) » (cas l2/c8).
        wire["messages"][0] = {
            **wire["messages"][0],
            "content": _replace_free_tools_note(
                str(wire["messages"][0].get("content") or ""),
                _free_client_tools_note(_allowed_names, _forbidden_names),
            ),
        }
    if _effort_level:
        wire["reasoning_effort"] = _effort_level
    try:
        from app.protocol.mapping import ensure_deepseek_reasoning  # type: ignore[attr-defined]

        ensure_deepseek_reasoning(wire["messages"], str(wire.get("model") or ""))
    except Exception:
        pass
    cap = _free_max_wire_bytes()
    if cap > 0 and _quick_body_size(wire) > cap:
        wire, _ = _trim_free_wire_messages(wire, cap)
    # [2026-12-12] Le prompt officiel injecté ici est la capture de la
    # machine hôte (chemin de disque + date figée) : on le rend dépendant de
    # l'IP d'egress avant l'envoi.
    wire = _free_mask_official_prompt(wire, egress_ip)
    # La capture expose 14 outils ; seuls ceux du gate et ceux déclarés par le
    # client doivent partir (sinon l'amont appelle ``execute``).
    wire = _free_filter_exposed_tools(wire)
    return wire, not bool(body.get("stream"))


def _free_wire_body(
    body,
    force_stream: bool = False,
    egress_ip: str | None = None,
    version: str | None = None,
):
    """Copie d'envoi jambe free : copie officielle + stream (±prompt_cache_key).

    [2026-10-25] DEUX régimes, mesurés sur le vrai endpoint :
      * corps réduit (peu/pas de tools, pas de prompt système) -> 403
        ``FreeTierError: free tier can only be used from within OpenCode``,
        ou 429 ``FreeUsageLimitError`` ;
      * copie intégrale du client officiel (10 tools + prompt système,
        ordre « model, max_tokens, messages, tools, tool_choice, stream,
        stream_options ») -> 200, sur la MÊME IP, à la même seconde.
    La régression du 23/10 23:17 UTC correspond exactement au durcissement
    de ce gate : l'ancienne mesure (« read seul suffit », 21/10) ne vaut plus.
    On envoie donc la copie figée dans ``free/official_payload.json``
    (capture intégrale du client 1.18.31) dès que le corps n'en porte pas
    déjà la signature ; un corps déjà conforme passe TEL QUEL.

    [2026-10-25 bis] Le gate exige les 10 noms officiels EXACTEMENT (renommer
    ``read`` en ``read_file`` -> refus) mais ACCEPTE des outils en plus
    (10+1 et 10+3 mesurés -> 200). On fusionne donc au lieu de remplacer :
    10 officiels (copie, ordre exact) puis les outils du client dont le nom
    n'est pas officiel. Le function calling des clients tiers survit.

    Ne mute JAMAIS l'entrée (copie défensive quand un patch est requis —
    les appelants réutilisent le même dict sur retries/hedges ; la fonction
    est idempotente). Retourne (wire, stream_forcé_ici) : quand
    stream_forcé_ici est True, l'appelant a basculé un corps non-stream en
    stream:true pour passer le gate et doit LIRE du SSE puis reconstituer
    du JSON (collecteurs ci-dessous).
    """
    if not isinstance(body, dict):
        return body, False
    # [2026-10-30] Plafond de sortie officiel (32000). Voir la constante :
    # Hermes demande 128000 et se fait refuser sur les gros contextes, alors
    # que le harnais DeepSeek (32768) passe. On ne touche qu'a la copie free.
    _clamped = {
        _k: _FREE_MAX_OUTPUT_TOKENS
        for _k in ("max_tokens", "max_completion_tokens", "max_output_tokens")
        if isinstance(body.get(_k), int)
        and not isinstance(body.get(_k), bool)
        and (body.get(_k) or 0) > _FREE_MAX_OUTPUT_TOKENS
    }
    need_clamp = bool(_clamped)
    is_resp = "input" in body
    is_chat = "messages" in body
    if not is_resp and not is_chat:
        return body, False
    if is_chat and _free_is_title_request(body):
        # Petit modèle de titre : copie officielle dédiée, jamais la grille
        # principale (mesuré : 2 477 octets, 0 outil). Le masque s'applique
        # aussi ici (FR-007/INV-1) : le corps titre peut porter le prompt
        # officiel de capture, jamais envoyé tel quel.
        return _free_filter_exposed_tools(_free_mask_official_prompt(body, egress_ip)), False
    if is_chat and not _free_is_summary_request(body):
        _version = str(version or "2.4.1")
        return _strict_official_chat_body(body, _version, egress_ip)
    # [2026-10-29] La porte free refuse certains outils (mesuré : subagent_fork)
    # en renvoyant un faux quota. On les retire de la copie d'envoi, sans
    # toucher au corps client ni aux autres outils.
    _filtered_tools, _removed_tools = _filter_free_tools(body.get("tools"))
    if _removed_tools:
        body = dict(body)
        body["tools"] = _filtered_tools
        _log(f"  [free] outil(s) retiré(s) avant envoi (non autorisés upstream) : {', '.join(sorted(set(_removed_tools)))}")
    if is_chat and isinstance(body.get("messages"), list):
        _clean_messages, _changed_messages = _sanitize_free_messages(body["messages"])
        if _changed_messages:
            body = dict(body)
            body["messages"] = _clean_messages
            _log(f"  [free] rôle(s) de message normalisé(s) : {_changed_messages}")
    tools = body.get("tools")
    if isinstance(tools, list):
        if is_chat:
            have = {
                t.get("function", {}).get("name")
                for t in tools
                if isinstance(t, dict) and isinstance(t.get("function"), dict)
            }
        else:
            have = {t.get("name") for t in tools if isinstance(t, dict)}
    else:
        have = set()
    # [V6.2.2] Mesuré le 2026-10-21 contre la passerelle (4 corps, même modèle,
    # même tunnel) : sans outil -> 403 ; `read` seul -> 200 ; `bash` seul -> 403 ;
    # `read` + `bash` -> 200. `bash` n'ajoute donc RIEN de nécessaire : il ne
    # remplace pas `read` et ne change pas le verdict en sa présence. On ne
    # l'injecte plus — moins d'octets, même passage, un shim de moins à
    # maintenir. Le registre peut le réintroduire par configuration si une
    # mesure future le réhabilite.
    _payload = _official_free_payload()
    # [2026-10-25] Règle MESURÉE avec témoins intercalés :
    #   * un prompt système OFFICIEL (1.18.31 ou 2.1.4) + l'outil `read`
    #     -> 200, quels que soient les autres outils ;
    #   * système court/custom + `read`             -> 429 ;
    #   * système officiel SANS `read`              -> 429 ;
    #   * sans système + 10 outils                  -> 429.
    # Donc : prompt officiel reconnu + `read` = signature suffisante. On ne
    # réinjecte PAS la copie v1 quand le client est déjà un client officiel
    # (v1 ou v2) : cela écrasait les outils v2 (shell/execute/subagent…) par
    # des outils que le client ne sait pas exécuter.
    _has_official_sys = _has_official_system(body.get("messages"))
    _signature_ok = bool(_has_official_sys and "read" in have)
    _client_tools = tools if isinstance(tools, list) else []
    _is_summary = bool(is_chat and _free_is_summary_request(body))
    need_tools = is_chat and bool(_payload["tools"]) and not _signature_ok
    need_system = is_chat and isinstance(_payload.get("system"), dict) and not _has_official_sys
    _summary_token_cap = _free_summary_max_tokens() if _is_summary else 0
    need_summary_tokens = bool(_is_summary and _summary_token_cap > 0)
    missing = [n for n in ("read",) if n not in have] if is_resp else []
    # [2026-11-06] Garde <env> : même un corps « signature OK » peut avoir
    # perdu son bloc (prompt officiel recopié sans l'environnement, ou
    # <env> vide en tête). On le vérifie AVANT le retour rapide, sinon la
    # garde ne s'appliquerait jamais au cas où elle sert.
    need_env = bool(is_chat and not _free_env_block_valid(body.get("messages")))
    # [2026-11-06] Le gate refuse `tool_choice: "none"` (mesuré sur le summary).
    # L'ancien code ne le corrigeait que quand il injectait lui-même la grille :
    # un client « signature OK » qui désactive les outils partait avec `none`
    # et prenait un faux quota. On le retire toujours de la copie free.
    need_tc_none = bool(is_chat and body.get("tool_choice") == "none")
    need_stream = force_stream and body.get("stream") is not True
    # [2026-11-01] Le client officiel envoie TOUJOURS stream_options quand il
    # streame. Un client qui pose stream:true sans stream_options avait un
    # corps différent de l'officiel → faux quota possible.
    need_stream_options = bool(
        is_chat
        and body.get("stream") is True
        and "stream_options" not in body
        and isinstance(_payload.get("stream_options"), dict)
    )
    need_key = is_resp and not body.get("prompt_cache_key")
    will_have_tools = bool(tools) or need_tools or bool(missing)
    # Le client v1 pose « auto » dès qu'il a des tools ; le v2 ne le pose pas.
    # On n'ajoute `tool_choice` que quand NOUS injectons la grille, pour ne pas
    # déformer un corps officiel déjà valide. Client sans AUCUN outil : "none",
    # pour que le modèle n'appelle pas le `read` technique qu'on ajoute pour
    # le gate (il ne pourrait pas l'exécuter).
    need_tc = is_chat and need_tools and "tool_choice" not in body
    # Idem pour l'ordre des clés : un corps officiel (signature ok) traverse
    # tel quel, quel que soit son ordre (v2 utilise max_completion_tokens).
    need_order = is_chat and will_have_tools and not _signature_ok
    need_order = bool(need_order or need_stream_options)
    _wire_cap = _free_max_wire_bytes()
    if (
        not missing
        and not need_tools
        and not need_system
        and not need_stream
        and not need_stream_options
        and not need_key
        and not need_tc
        and not need_order
        and not need_clamp
        and not need_summary_tokens
        and not need_env
        and not need_tc_none
    ):
        # [2026-12-12] Corps « signature OK » : rien à reconstruire, mais le
        # prompt officiel qu'il porte peut encore exposer le chemin de la
        # capture. Le masque s'applique avant l'envoi.
        return (
            _free_filter_exposed_tools(_free_mask_official_prompt(body, egress_ip)),
            False,
        )
    wire = dict(body)
    if need_summary_tokens:
        # Le summary Hermes n'a pas de max_tokens ; le gate/officiel en attend
        # un. On plafonne la sortie pour reduire le temps de generation free.
        _existing_max = wire.get("max_tokens")
        if isinstance(_existing_max, int) and not isinstance(_existing_max, bool) and _existing_max > 0:
            wire["max_tokens"] = min(_existing_max, _summary_token_cap)
        else:
            wire["max_tokens"] = _summary_token_cap
        for _max_key in ("max_completion_tokens", "max_output_tokens"):
            _max_val = wire.get(_max_key)
            if isinstance(_max_val, int) and not isinstance(_max_val, bool) and _max_val > _summary_token_cap:
                wire[_max_key] = _summary_token_cap
        wire.setdefault("reasoning_effort", "none")
    if _is_summary:
        # La compaction Hermes peut envoyer 54-96 Ko de transcript. On garde
        # le debut (instructions) et la fin (template), et on coupe le milieu :
        # 5x plus rapide, resume encore structure/usable.
        _max_summary = _free_max_summary_chars()
        if _max_summary > 0 and isinstance(wire.get("messages"), list):
            _new_summary_messages = []
            for _summary_msg in wire["messages"]:
                if (
                    isinstance(_summary_msg, dict)
                    and _summary_msg.get("role") == "user"
                    and isinstance(_summary_msg.get("content"), str)
                    and len(_summary_msg["content"]) > _max_summary
                ):
                    _summary_msg = dict(_summary_msg)
                    _summary_msg["content"] = _truncate_summary_middle(
                        _summary_msg["content"], _max_summary
                    )
                _new_summary_messages.append(_summary_msg)
            wire["messages"] = _new_summary_messages
    if _clamped:
        _clamp_apply = _clamped
        if _is_summary:
            # Le summary a son propre plafond (4096) : ne pas le réécraser
            # avec le plafond général 32000.
            _clamp_apply = {
                k: v
                for k, v in _clamped.items()
                if k not in ("max_tokens", "max_completion_tokens", "max_output_tokens")
            }
        wire.update(_clamp_apply)
        # La copie est superficielle : `ensure_deepseek_reasoning` peut annoter
        # les messages. On isole l'entree client avant de lui passer la liste.
        if isinstance(wire.get("messages"), list):
            wire["messages"] = copy.deepcopy(wire["messages"])
        _debug(
            "  [free] plafond de sortie clampé "
            f"{ {k: body.get(k) for k in _clamped} } -> {_FREE_MAX_OUTPUT_TOKENS} (officiel)"
        )
    if need_tools:
        # [2026-10-30] Le gate free exige la GRILLE OFFICIELLE (les 10 noms
        # mesures : bash, edit, glob, grep, read, skill, task, todowrite,
        # webfetch, write). L'ancien code n'injectait que `read` : Hermes
        # (read_file/terminal/patch...) n'avait aucun nom officiel et prenait
        # un faux quota, alors que le harnais DeepSeek (bash/edit/read/glob/
        # grep/write...) passait. On restaure la fusion documentee : 10
        # officiels devant, puis au plus `free.max_client_tools` outils client
        # (defaut 8) pour ne pas depasser le budget du gate.
        _official_defs = [t for t in (_payload.get("tools") or []) if isinstance(t, dict)]
        _official_names = {_free_tool_name(t) for t in _official_defs}
        _have_official = len(_official_names & have)
        _extras = []
        _gate_allowed_names = []
        _gate_forbidden_names = []
        if not _official_defs:
            # Repli historique si le payload officiel est absent.
            wire["tools"] = list(_client_tools)
            _gate_allowed_names = [_free_tool_display_name(t) for t in _client_tools]
        elif _have_official >= 5:
            # Client deja aligne sur la grille officielle (harnais DeepSeek) :
            # on conserve ses outils tels quels, on ne les remplace pas.
            wire["tools"] = list(_client_tools)
            if "read" not in have:
                _read_def = next(
                    (t for t in _official_defs if _free_tool_name(t) == "read"),
                    None,
                )
                if _read_def is not None:
                    wire["tools"] = [copy.deepcopy(_read_def)] + list(_client_tools)
        else:
            # Grille officielle (noms exiges par le gate) + outils client.
            # Si le client fournit deja un nom officiel (read, bash...), on
            # garde SA definition (schema executable cote client) ; sinon on
            # met un placeholder « ne pas appeler ».
            # Preserver un outil client au nom officiel EXACT (casse comprise) :
            # `Bash` n'est pas `bash`, le gate exige `bash`. On garde alors
            # `Bash` en extra appelable et `bash` en placeholder interdit.
            _client_by_exact_name = {}
            for _client_tool in _client_tools:
                if not isinstance(_client_tool, dict):
                    continue
                _client_fn = _client_tool.get("function")
                if isinstance(_client_fn, dict):
                    _client_by_exact_name[str(_client_fn.get("name") or "").strip()] = _client_tool
            _official_exact_names = {
                str(t.get("function", {}).get("name") or "").strip() for t in _official_defs
            }
            _grid = []
            _preserved_official = []
            _placeholder_official = []
            for _official in _official_defs:
                _name = str(_official.get("function", {}).get("name") or "").strip()
                _client_def = _client_by_exact_name.get(_name)
                if _client_def is not None:
                    _preserved_official.append(_name)
                    _grid.append(copy.deepcopy(_client_def))
                else:
                    _placeholder_official.append(_name)
                    _grid.append(_free_official_placeholder_defs([_official])[0])
            _extras = [
                t
                for t in _client_tools
                if isinstance(t, dict)
                and str((t.get("function") or {}).get("name") or "").strip()
                not in _official_exact_names
            ]
            _extras = _select_free_client_tools(_extras, _free_max_client_tools())
            wire["tools"] = _grid + _extras
            _gate_allowed_names = _preserved_official + [
                _free_tool_display_name(t) for t in _extras
            ]
            _gate_forbidden_names = _placeholder_official
            _log(
                f"  [free] grille officielle injectee ({len(_grid)} outils, "
                f"{len(_placeholder_official)} placeholder(s)) "
                f"+ {len(_extras)} outil(s) client (max {_free_max_client_tools()})"
            )
    elif missing:
        base = list(tools) if isinstance(tools, list) else []
        base.extend(_free_shim_tool(n, is_resp) for n in missing)
        wire["tools"] = base
    if need_system:
        # Prompt officiel en tête (obligatoire pour le gate) + consigne qui
        # limite le modèle aux outils réellement déclarés. Un client sans
        # aucun outil reçoit une note « ne pas appeler » : le gate exige
        # `tool_choice: auto`, pas `none`.
        _note_official = (
            _AVAILABLE_TOOLS_NOTE
            if (_client_tools or _is_summary)
            else _FREE_NO_TOOLS_NOTE
        )
        wire["messages"] = _inject_official_system(wire.get("messages"), _payload["system"], note=_note_official)
    if need_tools and not _signature_ok and _have_official < 5 and (_client_tools or _is_summary):
        # [2026-10-30] Prompt client Hermes = 31 Ko ; le gate free n'a pas le
        # budget. On garde son debut (identite/consignes) et la note finale qui
        # interdit d'appeler les outils officiels de compatibilite.
        _max_sys = _free_max_client_system_chars()
        _messages = wire.get("messages")
        if isinstance(_messages, list):
            _gate_note = (
                _FREE_SUMMARY_NOTE
                if _is_summary
                else _free_client_tools_note(_gate_allowed_names, _gate_forbidden_names)
            )
            _sys_indices = [
                i
                for i, m in enumerate(_messages)
                if isinstance(m, dict) and m.get("role") == "system"
            ]
            _last_sys_idx = _sys_indices[-1] if _sys_indices else -1
            _new_sys_messages = []
            for _sys_idx, _sys_msg in enumerate(_messages):
                if not isinstance(_sys_msg, dict) or _sys_msg.get("role") != "system":
                    _new_sys_messages.append(_sys_msg)
                    continue
                _sys_content = _sys_msg.get("content")
                if _sys_idx == 0:
                    # Le prompt OFFICIEL ne doit JAMAIS etre tronque : c'est la
                    # signature du gate. Un summary Hermes n'a pas de systeme
                    # client ; l'ancien code le coupait a 4 Ko et prenait un
                    # faux 429 (mesure 2026-10-30).
                    _sys_copy = dict(_sys_msg)
                    if _last_sys_idx == 0:
                        _sys_copy["content"] = _replace_free_tools_note(_sys_content or "", _gate_note)  # type: ignore[arg-type]
                    _new_sys_messages.append(_sys_copy)
                    continue
                if _max_sys > 0 and isinstance(_sys_content, str) and len(_sys_content) > _max_sys:
                    _sys_content = _sys_content[:_max_sys].rstrip()
                _sys_copy = dict(_sys_msg)
                _sys_copy["content"] = _replace_free_tools_note(_sys_content or "", _gate_note)  # type: ignore[arg-type]
                _new_sys_messages.append(_sys_copy)
            wire["messages"] = _new_sys_messages
    if is_chat and need_order and not need_tools:
        # Tri ICU de parité v1, uniquement sur des tools fournis par le client :
        # la copie officielle, elle, garde son ordre exact.
        wire["tools"] = _sorted_chat_tools(wire.get("tools") or [])
    if need_tc:
        # Le gate free refuse `tool_choice: none` (mesuré sur le summary).
        # On aligne donc toujours sur l'officiel `auto` ; pour un client sans
        # outil, la note système interdit explicitement tout appel.
        wire["tool_choice"] = "auto"
    if need_key:
        try:
            # Parité options() : promptCacheKey = sessionID de la conversation
            # (meilleur hit-rate que la session globale quand le corps porte
            # un chaînage `conversation` ; repli global sinon).
            _conv = body.get("conversation") if isinstance(body, dict) else None
            wire["prompt_cache_key"] = (
                _conversation_session_id(_conv, egress_ip)
                if isinstance(_conv, str) and _conv
                else _free_session_id(egress_ip)
            )
        except Exception:
            pass
    forced = False
    if need_stream:
        wire["stream"] = True
        # Le corps officiel porte toujours stream_options (include_usage).
        if "stream_options" not in wire and isinstance(_payload.get("stream_options"), dict):
            wire["stream_options"] = copy.deepcopy(_payload["stream_options"])
        forced = True
    # Client déjà en stream:true mais sans stream_options : aligner sur
    # l'officiel (le gate peut comparer la forme complète).
    if wire.get("stream") is True and "stream_options" not in wire and isinstance(_payload.get("stream_options"), dict):
        wire["stream_options"] = copy.deepcopy(_payload["stream_options"])
    if need_order:
        # [2026-11-04] Client 2.2.5 : `max_completion_tokens`, pas
        # `max_tokens`. On convertit la copie free, jamais le corps client.
        if "max_tokens" in wire and "max_completion_tokens" not in wire:
            wire["max_completion_tokens"] = wire.pop("max_tokens")
        if "max_completion_tokens" not in wire:
            _mt_official = _payload.get("max_completion_tokens") or _payload.get("max_tokens")
            if isinstance(_mt_official, int) and _mt_official > 0:
                wire["max_completion_tokens"] = _mt_official
        wire = _reorder_client_body(wire)
    # [2026-10-31] Le plafond gate s'applique à la COPIE FREE FINALE
    # (system officiel + outils + messages), pas au corps client. L'ancien
    # test comparait `body` AVANT injection : un corps de 80 Ko + 25 Ko
    # d'ossature (105 Ko wire) passait sans trim et se prenait le gate.
    if _wire_cap > 0:
        try:
            _wire_size = _quick_body_size(wire)
        except Exception:
            _wire_size = 0
        if _wire_size > _wire_cap:
            # Hermes rejoue 299 messages (~318 Ko) a chaque tour et prend un
            # 429. On tronque la COPIE free (systemes + outils + fin de
            # l'historique), jamais le corps client.
            wire, _trimmed_messages = _trim_free_wire_messages(wire, _wire_cap)
            if _trimmed_messages:
                _log(
                    f"  [free] historique tronqué pour la jambe free : "
                    f"{_trimmed_messages} message(s) retiré(s) "
                    f"(wire={_wire_size} o, budget {_wire_cap} o)"
                )
    if need_env:
        _env_messages = _free_ensure_env_block(wire.get("messages"))
        if _env_messages is not wire.get("messages"):
            wire = dict(wire)
            wire["messages"] = _env_messages
    if need_tc_none:
        wire.pop("tool_choice", None)
    # ── [ALIGNEMENT 2026-10-20] DeepSeek « thinking mode » ──────────────────
    # L'amont exige que CHAQUE message assistant porte `reasoning_content`,
    # même vide : sans lui, 400 « The `reasoning_content` in the thinking mode
    # must be passed back to the API » (reproduit en production le 2026-10-20,
    # corps de 359 Ko, 24 outils). Le proxy sait faire ce remplissage
    # (`mapping.ensure_deepseek_reasoning`, port de `transform.ts`) mais ne
    # l'appliquait PAS au corps de la jambe free : la règle existait d'un côté
    # de la conversion et pas de l'autre.
    # Invariant préservé : si le client a fourni un `reasoning_content` non
    # vide, il voyage TEL QUEL (vérifié : `_free_wire_body` ne touche pas aux
    # messages au-delà de cette règle).
    try:
        from app.protocol.mapping import ensure_deepseek_reasoning as _ensure_ds_reasoning  # type: ignore[attr-defined]

        _ensure_ds_reasoning(wire.get("messages") or [], str(wire.get("model") or ""))
    except Exception:
        pass  # jamais bloquant : un corps sans défaut vaut mieux qu'un 500 local
    # Toute liste d'outils qui part en amont passe par le même filtre, y
    # compris la grille officielle reconstruite pour un summary.
    wire = _free_filter_exposed_tools(wire)
    wire = _free_mask_official_prompt(wire, egress_ip)
    return wire, forced


def _free_mask_official_prompt(wire: dict, egress_ip: str | None = None) -> dict:
    """Rend le prompt officiel libre de traces de la machine hôte.

    [2026-12-12] Le prompt officiel (`free/official_payload.json`) est une
    capture faite sur UNE machine : chemin de disque (`C:\\Users\\<user>\\…`),
    nom d'utilisateur et date figée. Il était réinjecté IDENTIQUE pour toutes
    les IP d'egress — le provider voyait alors des centaines d'IP partageant le
    même chemin et le même horodatage, preuve directe qu'un seul client est
    derrière.

    On rend le bloc `<env>` et la date dépendants de l'IP d'egress. Le reste
    du prompt (marqueur officiel exigé par le gate) est conservé tel quel.

    Les messages DU CLIENT sont laissés intacts : ils portent la conversation
    réelle, chemins compris. Les masquer ferait perdre au modèle la
    connaissance des fichiers dont on parle, sans supprimer le vecteur
    (le provider voit le contenu de la conversation).

    Fail-closed (FR-007/INV-1) : un échec du masquage refuse la requête —
    jamais le corps capture tel quel sur le fil.
    """
    from free.official_prompt_masking import (
        is_official_prompt,
        residual_paths,
        sanitize_prompt_content,
    )

    try:
        ip = str(egress_ip or "")
        if not isinstance(wire, dict):
            return wire
        # Deux formes porteuses du prompt officiel : Chat (`messages`, rôle
        # `system`) et Responses (`input`, rôle `developer`). Seul le contenu
        # qui porte un marqueur officiel est masqué : un message système écrit
        # par le client reste intact (c'est sa conversation).
        for field, role in (("messages", "system"), ("input", "developer")):
            items = wire.get(field)
            if not isinstance(items, list):
                continue
            changed = False
            out_items = []
            for item in items:
                if not isinstance(item, dict) or item.get("role") != role:
                    out_items.append(item)
                    continue
                content = item.get("content")
                if not content or not is_official_prompt(content):
                    out_items.append(item)
                    continue
                masked = sanitize_prompt_content(content, ip)
                if masked == content:
                    out_items.append(item)
                    continue
                copy_item = dict(item)
                copy_item["content"] = masked
                out_items.append(copy_item)
                changed = True
            if changed:
                out = dict(wire)
                out[field] = out_items
                wire = out
            # Garde fail-closed (FR-007/INV-1) : si une trace de chemin
            # d'utilisateur subsiste dans un prompt OFFICIEL, on refuse —
            # le provider ne doit jamais voir le chemin du serveur. Un
            # message système du client reste intact (sa conversation).
            leaks: list[str] = []
            for item in wire.get(field) or []:
                if isinstance(item, dict) and item.get("role") == role:
                    content = item.get("content")
                    if is_official_prompt(content):
                        leaks.extend(residual_paths(content))
            if leaks:
                raise FreeRefusal(
                    status=422,
                    body=(
                        "official prompt masking refused: residual host path "
                        f"({len(set(leaks))} pattern(s))"
                    ),
                )
        return wire
    except FreeRefusal:
        raise
    except Exception as exc:
        raise FreeRefusal(
            status=422,
            body=f"official prompt masking refused: {type(exc).__name__}",
        ) from exc


#: Champs volontairement partagés entre IP (documentés, pas des fuites).
#: ``ua`` : le gate exige l'UA du client officiel ; sa diversité demande une
#: mesure live avant élargissement (couplage UA↔corps).
_FREE_KNOWN_SHARED_FIELDS = frozenset({"ua"})


def _free_correlation_report(ips) -> dict:
    """Ce que le provider voit pour chaque IP, et les champs partagés.

    Instrument de mesure de la non-corrélation : pour une liste d'IP d'egress,
    construit l'identité observée (project, UA, racine ``<env>``, date,
    empreinte du corps) et signale les champs à valeur unique sur plusieurs IP.

    Un champ partagé autre que ``ua`` est un défaut : deux IP se ressemblent.
    ``ua`` reste partagé tant que la diversité de versions n'a pas été mesurée
    contre le gate (couplage UA↔corps, cf. plan §4).
    """
    import hashlib as _hashlib
    import json as _json

    from free.official_prompt_masking import date_for, fake_root_for

    ips = [str(ip).strip() for ip in (ips or []) if str(ip).strip()]
    per_ip: dict[str, dict] = {}
    for ip in ips:
        try:
            # Endpoint vide : le rapport mesure l'identité (project, UA,
            # racine, date, corps), pas l'hôte. Évite un littéral d'URL en dur
            # que le ratchet du dépôt interdit.
            headers = _official_free_headers("", None, ip)
        except Exception:
            headers = {}
        body_sha = ""
        try:
            wire, _forced = _free_wire_body(
                {
                    "model": "deepseek-v4.1-flash-free",
                    "messages": [{"role": "user", "content": "ping"}],
                    "stream": True,
                },
                force_stream=True,
                egress_ip=ip,
            )
            body_sha = _hashlib.sha256(
                _json.dumps(wire, sort_keys=True, ensure_ascii=False).encode()
            ).hexdigest()
        except Exception:
            pass
        per_ip[ip] = {
            "project": str(headers.get("x-opencode-project") or ""),
            "ua": str(headers.get("User-Agent") or ""),
            "env_root": fake_root_for(ip),
            "date": date_for(ip),
            "body_sha": body_sha,
        }
    fields = ("project", "ua", "env_root", "date", "body_sha")
    shared: dict[str, list[str]] = {}
    for field in fields:
        values = {str(per_ip[ip].get(field) or "") for ip in per_ip}
        values.discard("")
        if len(values) == 1 and len(per_ip) > 1:
            shared[field] = sorted(values)
    return {
        "ips": ips,
        "per_ip": per_ip,
        "shared": shared,
        "correlated": sorted(f for f in shared if f not in _FREE_KNOWN_SHARED_FIELDS),
        "known_shared": sorted(f for f in shared if f in _FREE_KNOWN_SHARED_FIELDS),
    }


def _free_station_correlation_report(labels) -> dict:
    """Même audit, sur le chemin STATION (celui qui tourne en production).

    Le chemin station (``free.station_identity: true``) résout un profil
    vérifié par label et ne garde que la version la plus récente : l'UA y est
    donc structurellement identique pour toutes les stations, alors que le
    chemin vault la fait varier par IP. Ce rapport rend l'écart visible.
    """
    from types import SimpleNamespace

    labels = [str(label).strip() for label in (labels or []) if str(label).strip()]
    # Chauffe du registre : un profil dont `expires_at` est passé est marqué
    # STALE au premier `verified()`, puis re-promu VERIFIED au suivant parce
    # que ses preuves (pass_blocks) sont toujours là. Sans ce tour à vide, la
    # première station auditée paraîtrait sans profil et fausserait le rapport.
    try:
        _station_identity_runtime(SimpleNamespace(label="__warmup__", current_ip=""))
    except Exception:
        pass
    per_label: dict[str, dict] = {}
    for label in labels:
        station = SimpleNamespace(label=label, current_ip="")
        try:
            runtime = _station_identity_runtime(station)
        except Exception as exc:
            per_label[label] = {"error": str(exc)[:120]}
            continue
        if runtime is None:
            per_label[label] = {"error": "no runtime"}
            continue
        try:
            # Endpoint vide : l'audit compare l'identité, pas l'hôte (et le
            # ratchet du dépôt interdit un nouveau littéral d'URL).
            headers = _station_free_headers(runtime, None, "")
        except Exception as exc:
            per_label[label] = {"error": str(exc)[:120]}
            continue
        per_label[label] = {
            "project": str(headers.get("x-opencode-project") or ""),
            "ua": str(headers.get("User-Agent") or ""),
            "version": str(getattr(runtime, "version", "") or ""),
            # Profil vérifié présent ? Sans lui, `_free_wire_head` lève
            # « aucun profil vérifié » : la version affichée n'est alors que
            # le repli par label, pas la face réellement servie.
            "profile": getattr(getattr(runtime, "profile", None), "profile_id", None),
        }
    # `version` n'est pas comparé : c'est la même information que l'UA (déjà
    # suivie), et la compter deux fois doublerait le signal.
    fields = ("project", "ua")
    shared: dict[str, list[str]] = {}
    if len(per_label) > 1:
        for field in fields:
            values = {
                str(row.get(field) or "")
                for row in per_label.values()
                if "error" not in row
            }
            values.discard("")
            if len(values) == 1:
                shared[field] = sorted(values)
    return {
        "labels": labels,
        "per_label": per_label,
        "shared": shared,
        "correlated": sorted(f for f in shared if f not in _FREE_KNOWN_SHARED_FIELDS),
        "known_shared": sorted(f for f in shared if f in _FREE_KNOWN_SHARED_FIELDS),
    }


def _note_current_wire_fp(wire_body) -> str:
    """[023 T006] Calcule et publie le ``wire_fp`` de la tentative courante.

    Le handler 429 lit cette valeur pour distinguer une brûlure de format
    (même IP, autre format — principe XVIII) d'un bucket réellement épuisé.
    Fail-soft : une erreur de calcul renvoie "" sans lever.
    """
    try:
        from free import wire_profile as _wire_profile_mod

        fp = _wire_profile_mod.fingerprint_wire(wire_body)
    except Exception:
        return ""
    try:
        ctx = dict(_current_free_attempt.get() or {})
        ctx["wire_fp"] = fp
        _current_free_attempt.set(ctx)
    except Exception:
        pass
    return fp


def _free_wire_mode() -> str:
    """Mode d'admission wire (``egress.wire.client_mode``, défaut ``observe``)."""
    try:
        raw = _cfg_settings.yaml_get("egress", "wire.client_mode", "observe")
    except Exception:
        raw = "observe"
    mode = str(raw or "observe").strip().lower()
    try:
        from free.wire_admission import MODES

        if mode not in MODES:
            return "observe"
    except Exception:
        return "observe"
    return mode


class _FreeWireHead:
    """Objet de retour de ``_free_wire_head`` — une seule construction pour les
    appelants (headers + corps + stream forcé + identité + fingerprint).

    ``fp`` est l'override TLS (dict) attendu par ``_get_pooled_curl_session`` ;
    ``wire_fp`` est l'empreinte sha256 du wire (str), publiée dans
    ``_current_free_attempt`` par ``_note_current_wire_fp``.
    """

    __slots__ = (
        "headers",
        "wire_body",
        "force_stream",
        "impersonate",
        "fp",
        "wire_fp",
        "ident_version",
    )

    def __init__(
        self,
        headers,
        wire_body,
        force_stream,
        impersonate,
        fp,
        wire_fp,
        ident_version="",
    ):
        self.headers = headers
        self.wire_body = wire_body
        self.force_stream = force_stream
        self.impersonate = impersonate
        self.fp = fp
        self.wire_fp = wire_fp
        self.ident_version = ident_version


def _free_wire_head(
    body,
    endpoint: str = "",
    *,
    station=None,
    proxy_url: str | None = None,
    egress_ip: str | None = None,
    station_runtime=None,
    ident_version: str | None = None,
):
    """[023 T220] Construit la tête free (en-têtes + corps) et applique
    l'admission wire avant tout egress.

    En mode ``convert``, une IP dont l'état ``ip_state`` contredit le
    ``wire_fp`` (ou est terminale) fait **refuser localement** la requête
    (``FreeRefusal`` 422) au lieu de brûler un bucket. En ``observe``, la
    décision est seulement journalisée — le chemin client est inchangé.

    ``ident_version`` permet à l'appelant d'imposer la version du profil
    (ex. version d'instance du vault) ; sinon elle est déduite comme avant.
    """
    _egress_ip = egress_ip
    if station_runtime is not None:
        req_headers = _station_free_headers(
            station_runtime, _body_conversation_key(body), endpoint or ""
        )
        _ident_version = (
            ident_version
            if ident_version is not None
            else getattr(station_runtime, "version", "")
        )
    else:
        req_headers = _official_free_headers(
            endpoint or "", _body_conversation_key(body), _egress_ip
        )
        _ident_version = "" if ident_version is None else str(ident_version)
        if not _ident_version and _egress_ip and _per_ip_identity_enabled():
            try:
                _ident_version = str(_ip_vault().get(_egress_ip).version)
            except Exception:
                _ident_version = ""
    _ident_version = _ident_version or "2.4.1"
    req_headers = _guard_free_wire_headers(req_headers, station=station, proxy_url=proxy_url)
    _free_impersonate, _free_fp = _get_free_fp_kwargs(
        _ident_version, req_headers, _egress_ip or ""
    )
    wire_body, _force_wire_stream = _free_wire_body(
        body, force_stream=True, egress_ip=_egress_ip, version=_ident_version
    )
    if station_runtime is not None:
        try:
            wire_body = _station_free_body(wire_body, station_runtime, body)
        except Exception:
            pass
    # [2026-12-12] Le chemin station reconstruit le corps depuis la capture
    # officielle APRÈS le masque de `_free_wire_body` : on rejoue donc le
    # masquage sur le corps final, une fois, pour les deux chemins.
    wire_body = _free_mask_official_prompt(wire_body, _egress_ip)
    # [audit Muse 2026-12-11] Trace l'effort RÉELLEMENT envoyé (post-copie
    # stricte), pas seulement celui du corps client : c'est le seul moyen de
    # voir une perte ou un plafonnement sur le fil free. Silencieux quand la
    # demande et le wire concordent (cas courant) pour ne pas noyer debug.log.
    try:
        _sent_effort = wire_body.get("reasoning_effort") if isinstance(wire_body, dict) else None
        _asked_effort = body.get("reasoning_effort") if isinstance(body, dict) else None
        if _sent_effort != _asked_effort:
            _debug(
                f"  [free] effort wire: demandé={_asked_effort!r} envoyé={_sent_effort!r} "
                f"(model={wire_body.get('model') if isinstance(wire_body, dict) else '?'})"
            )
    except Exception:
        pass
    try:
        wire_fp = _note_current_wire_fp(wire_body) or _free_fp
    except Exception:
        wire_fp = _free_fp
    try:
        from free import wire_admission as _wire_admission

        decision = _wire_admission.admit_ip(
            wire_fp or "",  # type: ignore[arg-type]
            _egress_ip or "",
            mode=_free_wire_mode(),
        )
        if not decision.allowed:
            from core.errors import FreeRefusal

            raise FreeRefusal(
                status=422,
                body=(
                    "wire admission refused: "
                    f"{decision.reason or decision.action} (mode={_free_wire_mode()})"
                ),
            )
    except ImportError:
        pass
    return _FreeWireHead(
        headers=req_headers,
        wire_body=wire_body,
        force_stream=_force_wire_stream,
        impersonate=_free_impersonate,
        fp=_free_fp,
        wire_fp=wire_fp,
        ident_version=_ident_version,
    )


# Ordre des clés du corps chat officiel — MESURÉ 242/243 requêtes.








def _tool_schema_index(tools) -> list[dict]:
    """Index minimal des outils client pour inférer un nom manquant.

    Accepte les trois formes rencontrées : OpenAI chat
    (``function.name`` / ``function.parameters``), Anthropic
    (``name`` / ``input_schema``) et Responses (``name`` / ``parameters``).
    On ne garde que ce qui sert à l'inférence : propriétés et requis.
    """
    out: list[dict] = []
    for _t in tools or []:
        if not isinstance(_t, dict):
            continue
        _raw_fn = _t.get("function")
        _fn = _raw_fn if isinstance(_raw_fn, dict) else _t
        _name = _fn.get("name")
        if not isinstance(_name, str) or not _name.strip():
            continue
        _params = _fn.get("parameters")
        if not isinstance(_params, dict):
            _raw_schema = _fn.get("input_schema")
            _params = _raw_schema if isinstance(_raw_schema, dict) else {}
        _raw_props = _params.get("properties")
        _props = _raw_props if isinstance(_raw_props, dict) else {}
        _raw_req = _params.get("required")
        _req = _raw_req if isinstance(_raw_req, list) else []
        out.append(
            {
                "name": _name.strip(),
                "props": set(_props),
                "required": {_r for _r in _req if isinstance(_r, str)},
            }
        )
    return out


def _json_object_top_keys(text: str) -> set[str]:
    """Clés de PREMIER niveau d'un objet JSON, même partiel.

    Un flux d'arguments d'outil peut être coupé au milieu d'une valeur : le
    parseur JSON le rejette, mais les clés déjà complètes (``"command":``)
    suffisent à reconnaître l'outil. On ignore tout ce qui est imbriqué
    (profondeur > 1) et les chaînes inachevées.
    """
    keys: set[str] = set()
    if not isinstance(text, str) or not text.strip():
        return keys
    depth = 0
    in_str = False
    escaped = False
    start = -1
    for i, ch in enumerate(text):
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
                if depth == 1:
                    j = i + 1
                    while j < len(text) and text[j] in " \t\r\n":
                        j += 1
                    if j < len(text) and text[j] == ":":
                        raw = text[start:i]
                        try:
                            keys.add(_json_loads(f'"{raw}"'))
                        except Exception:
                            keys.add(raw)
        elif ch == '"':
            in_str = True
            start = i + 1
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth = max(0, depth - 1)
    return keys


def _tool_arguments_prefix_candidates(arguments: str) -> list[str]:
    """Variantes d'arguments quand l'amont a omis le préfixe ``{"``.

    Mesuré (dsh, 2026-10-26) : le flux d'arguments reçu commence par
    ``command": "for (...)`` — l'ouverture ``{"`` manque. On ne l'ajoute
    qu'aux fins d'inférence ; la réparation effective est faite au flush.
    """
    if not isinstance(arguments, str) or not arguments:
        return [arguments] if isinstance(arguments, str) else []
    s = arguments.lstrip()
    if not s or s.startswith(("{", "[")):
        return [arguments]
    if s.startswith('"'):
        return [arguments, "{" + s]
    return [arguments, '{"' + s]


def _repair_tool_arguments_prefix(arguments: str) -> str:
    """Rend ``{"command": …`` à partir de ``command": …`` (ou ``"command": …``)."""
    if not isinstance(arguments, str):
        return ""
    s = arguments.lstrip()
    if not s or s.startswith(("{", "[")):
        return arguments
    if s.startswith('"'):
        return "{" + s
    return '{"' + s


def _repaired_tool_arguments(arguments: str) -> str:
    """Version préfixée SEULEMENT si elle redevient un objet JSON complet."""
    for cand in _tool_arguments_prefix_candidates(arguments):
        if cand == arguments:
            continue
        try:
            if isinstance(_json_loads(cand), dict):
                return cand
        except Exception:
            continue
    return ""


def _infer_tool_name_from_arguments(arguments, tools) -> str:
    """Retrouve l'outil visé par des arguments JSON (même partiels).

    Mesure 2026-10-26 : l'amont a émis ``tool_calls[0].function.name=""``
    avec les arguments de ``pwsh``. Le client a reçu un appel sans nom, puis
    n'a plus pu apparier son résultat. On reconnaît l'outil par les clés de
    ses arguments, sans jamais deviner si plusieurs schémas restent
    compatibles : dans ce cas le caller écarte l'appel (ou rejoue le flux).
    """
    entries = _tool_schema_index(tools)
    if not entries:
        return ""
    args = arguments if isinstance(arguments, str) else ""
    variants = _tool_arguments_prefix_candidates(args)
    keys: set[str] = set()
    for _variant in variants:
        keys.update(_json_object_top_keys(_variant))
    complete = None
    for _variant in variants:
        if not _variant.strip():
            continue
        try:
            _parsed = _json_loads(_variant)
            if isinstance(_parsed, dict):
                complete = _parsed
                keys = set(_parsed)
                break
        except Exception:
            continue

    candidates: list[dict] = []
    for entry in entries:
        _props = entry["props"]
        if _props:
            if not keys.issubset(_props):
                continue
        elif keys:
            continue
        candidates.append(entry)

    if not candidates:
        return ""
    # Un seul schéma accepte ces clés : c'est lui, même si un champ requis
    # manque encore dans un JSON partiel (ou a été omis par le modèle).
    if len(candidates) == 1:
        return candidates[0]["name"]
    if complete is not None:
        satisfied = [e for e in candidates if e["required"].issubset(keys)]
        if len(satisfied) == 1:
            return satisfied[0]["name"]
        exact = [e for e in satisfied or candidates if e["required"] == keys]
        if len(exact) == 1:
            return exact[0]["name"]
    if not keys:
        # N'inférer un outil sans argument que sur un flux vide ou un ``{}``
        # complet : un fragment encore incomplet ne prouve rien.
        if not args.strip() or isinstance(complete, dict):
            noargs = [e for e in candidates if not e["required"]]
            if len(noargs) == 1:
                return noargs[0]["name"]
    return ""


def _delta_has_visible_content(delta) -> bool:
    """Vrai si le delta porte du texte/raisonnement exploitable."""
    if not isinstance(delta, dict):
        return False
    for _k in ("content", "reasoning_content", "reasoning"):
        _v = delta.get(_k)
        if isinstance(_v, str) and _v:
            return True
    return False


def _forwarded_usage(chunks) -> bool:
    """True when a forwarded chunk already carries the upstream usage totals.

    OpenAI ``include_usage`` ends the stream with a chunk whose ``choices`` is
    empty and whose ``usage`` holds the totals. Forwarding that chunk and then
    synthesizing another usage frame doubles the client's counters.
    """
    return any(
        isinstance(chunk, dict) and isinstance(chunk.get("usage"), dict)
        for chunk in (chunks or [])
    )


def _chat_chunk_has_payload(chunk) -> bool:
    """Le chunk mérite-t-il encore d'être envoyé après retrait des appels ?"""
    if not isinstance(chunk, dict):
        return False
    choices = chunk.get("choices")
    if not isinstance(choices, list) or not choices:
        return True
    for ch in choices:
        if not isinstance(ch, dict):
            return True
        if ch.get("finish_reason") is not None:
            return True
        delta = ch.get("delta")
        if not isinstance(delta, dict):
            return True
        if _delta_has_visible_content(delta) or delta.get("tool_calls") or delta.get("role"):
            return True
    return False




def _heal_tool_call_paths(name: str, arguments: str, path_map: dict[str, str]) -> str:
    """Remappe les racines factices et les alias de chemin vers ``path``."""
    try:
        from streaming.tool_paths import heal_tool_arguments

        return heal_tool_arguments(name, arguments, path_map)
    except Exception:
        return str(arguments or "")


class _ChatToolCallHealer:
    """Répare les ``tool_calls`` OpenAI sans nom/id avant le client.

    [2026-10-26] Mesure deepseek-harness : l'amont free émet parfois un
    tool_call ``id=""`` / ``name=""`` alors que les arguments sont ceux d'un
    outil bien réel (``pwsh``). Le client crée alors un ``tool/call`` vide,
    ne peut apparier aucun ``tool/result`` et refuse de rejouer le tour
    (``requires toolCallId matching its tool source``). Le journal de session
    devient impossible à reprendre.

    Règles :
      * un nom présent est conservé ;
      * un nom absent est inféré des clés d'arguments contre les outils
        réellement déclarés par le client ;
      * un id absent est synthétisé (jamais ``""``) ;
      * tant que le nom n'est pas connu, les deltas sont retenus (on ne
        relaie jamais un appel incomplet) ;
      * à la fin, un appel non identifiable est écarté et ne produit pas de
        ``finish_reason: "tool_calls"``. Si rien d'exploitable n'est parti,
        le flux vide déclenche le retry existant sur une station fraîche.
    """

    def __init__(self, tools, path_map: dict[str, str] | None = None):
        self._tools = tools if isinstance(tools, list) else []
        self._path_map = dict(path_map or {})
        # [2026-11-12] Noms d'outils émis par l'amont → noms réellement
        # déclarés par le client (``bash`` → ``Bash`` / ``shell`` / …).
        self._aliases = build_tool_alias_map(self._tools)
        self._states: dict[int, dict] = {}
        self._template: dict | None = None
        self.used_names: list[str] = []
        self.emitted_indices: set[int] = set()
        self.dropped_calls = 0
        # [2026-11-14] Appels retirés parce que le client ne déclare pas
        # l'outil (``todowrite`` sans outil todo) : distincts des appels
        # inidentifiables, ils ne doivent pas déclencher le retry « flux vide ».
        self.dropped_tool_names: list[tuple[str, str]] = []
        self.saw_content = False

    @staticmethod
    def _call_index(tc, fallback: int) -> int:
        idx = tc.get("index")
        if isinstance(idx, bool) or not isinstance(idx, int):
            return fallback
        return idx

    def _state(self, tc) -> dict:
        idx = self._call_index(tc, len(self._states))
        st = self._states.get(idx)
        if st is None:
            st = {
                "index": idx,
                "id": "",
                "name": "",
                "raw_name": "",
                "args": "",
                "pending": False,
                "defer": False,
                "emitted": False,
            }
            self._states[idx] = st
        return st

    def _mark_emitted(self, st) -> None:
        if st["emitted"]:
            return
        st["emitted"] = True
        self.emitted_indices.add(st["index"])
        if st["name"] and st["name"] not in self.used_names:
            self.used_names.append(st["name"])

    def _call_chunk(self, template, st) -> dict:
        if not st["id"]:
            st["id"] = _fast_id("call")
        base = {
            k: v for k, v in (template or {}).items() if k not in ("choices", "usage") and not str(k).startswith("_")
        }
        base["choices"] = [
            {
                "index": 0,
                "delta": {
                    "tool_calls": [
                        {
                            "index": st["index"],
                            "id": st["id"],
                            "type": "function",
                            "function": {"name": st["name"], "arguments": st["args"]},
                        }
                    ]
                },
                "finish_reason": None,
            }
        ]
        return base

    def _dropped_note_chunks(self) -> list[dict]:
        """Rendu todo quand le tour ne contenait qu'un appel retiré.

        [026/T010] Jamais de note « tried to call » : si le rendu est vide,
        aucun chunk n'est émis (appel retiré et journalisé par le helper).
        """
        if self.emitted_indices or self.saw_content or not self.dropped_tool_names:
            return []
        note = dropped_tool_call_text(*self.dropped_tool_names[0])
        if not note:
            return []
        self.saw_content = True
        base: dict = {
            k: v
            for k, v in (self._template or {}).items()
            if k not in ("choices", "usage") and not str(k).startswith("_")
        }
        base["choices"] = [
            {"index": 0, "delta": {"content": note}, "finish_reason": None}
        ]
        return [base]

    def _flush_pending(self, template, final: bool = False) -> list[dict]:
        out: list[dict] = []
        for st in self._states.values():
            if not st["pending"]:
                continue
            st["args"] = _heal_tool_call_paths(st["name"], st["args"], self._path_map)
            if not st["name"]:
                if final:
                    # Fin de flux : ne pas fabriquer un appel aux arguments
                    # incomplets (JSON tronqué) — le client le rejetterait.
                    _repaired = _repaired_tool_arguments(st["args"])
                    if _repaired:
                        st["args"] = _repaired
                    try:
                        _args_obj = _json_loads(st["args"])
                    except Exception:
                        _args_obj = None
                    if isinstance(_args_obj, dict):
                        st["name"] = _infer_tool_name_from_arguments(st["args"], self._tools)
                else:
                    st["name"] = _infer_tool_name_from_arguments(st["args"], self._tools)
            if not st["name"]:
                st["pending"] = False
                self.dropped_calls += 1
                continue
            # [2026-11-12] Le nom officiel (``bash``) est remappé vers celui du
            # client (``Bash``/``shell``/…), et les clés d'arguments suivent
            # (``command`` ↔ ``cmd``) quand le schéma cible le demande.
            # Le repli shell n'est possible qu'avec le JSON complet : un appel
            # ``webfetch`` est retenu (``defer``) et converti à la clôture.
            st["name"], st["args"] = adapt_tool_call(
                st["name"],
                st["args"],
                self._aliases,
                allow_shell_fallback=bool(st.get("defer")),
            )
            st["args"] = str(st["args"] or "")
            if not tool_call_supported(st.get("raw_name") or st["name"], self._aliases):
                # Le nom adapté ne correspond à aucun outil déclaré : le
                # client répondrait « No such tool available ».
                st["pending"] = False
                st["dropped"] = True
                self.dropped_tool_names.append((st["name"], st["args"]))
                continue
            out.append(self._call_chunk(template, st))
            st["pending"] = False
            self._mark_emitted(st)
        return out

    def feed(self, chunk):
        """Retourne les chunks à émettre pour ce chunk amont (0..n)."""
        if not isinstance(chunk, dict):
            return [chunk]
        self._template = chunk
        choices = chunk.get("choices")
        if not isinstance(choices, list) or not choices:
            return [chunk]

        out: list[dict] = []
        finish_present = False
        for ch in choices:
            if not isinstance(ch, dict):
                continue
            delta = ch.get("delta")
            if not isinstance(delta, dict):
                continue
            if _delta_has_visible_content(delta):
                self.saw_content = True
            if ch.get("finish_reason") is not None:
                finish_present = True
            tcs = delta.get("tool_calls")
            if not isinstance(tcs, list) or not tcs:
                continue

            keep: list[dict] = []
            for tc in tcs:
                if not isinstance(tc, dict):
                    continue
                st = self._state(tc)
                # [2026-11-14] Appel déjà retiré (outil absent du client) :
                # ignorer ses fragments, n'ouvrir aucun bloc.
                if st.get("dropped"):
                    continue
                fn = tc.get("function")
                if not isinstance(fn, dict):
                    fn = tc if (tc.get("name") or tc.get("arguments")) else {}
                if tc.get("id") and not st["id"]:
                    st["id"] = str(tc["id"])
                args = fn.get("arguments")
                if isinstance(args, str):
                    st["args"] += args
                elif isinstance(args, dict):
                    st["args"] += _json_dumps_str(args)
                st["args"] = _heal_tool_call_paths(
                    st["name"] or str(fn.get("name") or "").strip(),
                    st["args"],
                    self._path_map,
                )
                # [2026-10-26] Flux dsh : l'ouverture ``{"`` manque. On la
                # restaure AVANT l'inférence, sinon le premier fragment part
                # tel quel et le reste du flux produit un JSON invalide.
                if st["args"] and not st["args"].lstrip().startswith(("{", "[")):
                    st["args"] = _repair_tool_arguments_prefix(st["args"])
                name = fn.get("name")
                if isinstance(name, str) and name.strip() and not st["raw_name"]:
                    # Nom amont d'origine, conservé tel quel : ``st["name"]``
                    # devient le nom client et ne doit pas resservir de base au
                    # calcul du repli (sinon ``exec_command`` n'est plus reconnu
                    # comme ``bash`` et les args partent une seconde fois).
                    st["raw_name"] = name.strip()
                if not st["name"] and st["raw_name"]:
                    st["name"] = st["raw_name"]
                if not st["name"]:
                    st["name"] = _infer_tool_name_from_arguments(st["args"], self._tools)
                if st["name"]:
                    st["args"] = _heal_tool_call_paths(
                        st["name"], st["args"], self._path_map
                    )
                    _raw_name = st["raw_name"] or st["name"]
                    st["name"] = adapt_tool_name(_raw_name, self._aliases)
                    if not tool_call_supported(_raw_name, self._aliases):
                        # Aucun outil déclaré ne correspond (``todowrite`` chez
                        # un client sans todo) : le client répondrait « No such
                        # tool available ». On retire l'appel et on retiendra un
                        # texte de repli si le tour devient vide.
                        st["dropped"] = True
                        st["pending"] = False
                        self.dropped_tool_names.append((st["name"], st["args"]))
                        continue
                    if (
                        needs_shell_fallback(_raw_name, self._aliases)
                        or needs_argument_rewrite(_raw_name, self._aliases)
                        # Une racine factice peut être coupée entre deux
                        # fragments : on attend le JSON complet pour la
                        # remapper (sinon « p /workspace/pk » part tel quel).
                        or bool(self._path_map)
                    ):
                        # Famille absente du client (``webfetch`` chez Claude
                        # Code) ou clés d'arguments à réécrire (``cmd`` chez
                        # Codex) : on accumule et on émettra l'appel complet au
                        # ``finish_reason``.
                        st["defer"] = True
                        st["pending"] = True
                        continue
                    if st["defer"]:
                        # Appel déjà retenu : aucun delta partiel ne doit partir.
                        continue
                if not st["name"]:
                    # Nom inconnu : on retient le delta, jamais de tool_call vide.
                    st["pending"] = True
                    continue
                if st["pending"] and not st.get("defer"):
                    # Nom trouvé après coup : on rejoue les arguments accumulés
                    # en un premier delta valide, puis on reprend le flux.
                    # [2026-10-26] L'amont peut avoir omis l'ouverture ``{"``
                    # (mesure dsh) : on la restaure avant de rendre l'appel.
                    if not st["args"].lstrip().startswith(("{", "[")):
                        st["args"] = _repair_tool_arguments_prefix(st["args"])
                    out.append(self._call_chunk(chunk, st))
                    st["pending"] = False
                    self._mark_emitted(st)
                    continue

                if not st["id"]:
                    st["id"] = _fast_id("call")
                tc_out = dict(tc)
                fn_out = dict(fn)
                fn_out["name"] = st["name"]
                if not st["emitted"]:
                    # Premier delta émis : il porte TOUT l'argument accumulé
                    # (et le préfixe réparé), pas seulement le fragment courant.
                    fn_out["arguments"] = st["args"]
                tc_out["function"] = fn_out
                tc_out["id"] = st["id"]
                tc_out.setdefault("type", "function")
                keep.append(tc_out)
                self._mark_emitted(st)

            if keep:
                delta["tool_calls"] = keep
            else:
                delta.pop("tool_calls", None)

        if finish_present:
            out.extend(self._flush_pending(chunk, final=True))
            out.extend(self._dropped_note_chunks())
            for ch in choices:
                if not isinstance(ch, dict):
                    continue
                fr = ch.get("finish_reason")
                if fr == "tool_calls" and not self.emitted_indices:
                    # Aucun appel valide : ne pas annoncer un tour d'outil.
                    ch["finish_reason"] = "stop"
                elif fr in (None, "", "stop") and self.emitted_indices:
                    ch["finish_reason"] = "tool_calls"
            # Rien de visible + appels tous invalides : ne pas clore le flux,
            # laisser la reprise « stream vide » rejouer sur une station fraîche.
            if not self.saw_content and not self.emitted_indices and self.dropped_calls:
                return out

        if _chat_chunk_has_payload(chunk):
            out.append(chunk)
        return out

    def finish(self, template=None) -> list[dict]:
        """Flush de fin de flux (EOF/[DONE]) : infère ou écarte les retenus."""
        if isinstance(template, dict):
            self._template = template
        if not self._states:
            return []
        out = self._flush_pending(self._template or {}, final=True)
        out.extend(self._dropped_note_chunks())
        return out


def _client_declared_no_tools(tools) -> bool:
    """Le client a explicitement déclaré zéro outil (`tools=[]`).

    Distinction clé (cas l2/c8) : ``tools=None`` = « inconnu » (l'appelant
    n'a pas la liste ; comportement historique permissif), ``tools=[]`` =
    « aucun outil, point final » — un nom de famille connue émis par l'amont
    est alors prouvablement hors liste et doit être retiré.
    """
    return tools is not None and not tools


def _collect_chat_completion(lines, model, tools=None) -> dict | None:
    """Reconstitue un chat.completion JSON depuis des chunks SSE OpenAI.

    [2026-10-25] Les `tool_calls` étaient JETÉS : on ne collectait que
    `delta.content`. Un client non-stream recevait donc
    ``finish_reason="tool_calls"`` avec un message vide et aucun appel d'outil
    — le function calling ne fonctionnait qu'en stream. Constaté en live sur
    la jambe free (corps de 44 Ko, outil `get_weather`). On recompose
    maintenant les appels par `index` (id/nom dans le premier chunk,
    `arguments` fragmentés sur les suivants, à concaténer).
    """
    content, finish, usage = [], None, {}
    reasoning: list[str] = []
    details_seen = False
    tool_calls: dict[int, dict] = {}
    _aliases = build_tool_alias_map(tools)
    for ev in _iter_sse_data(lines):
        if not isinstance(ev, dict):
            continue
        for ch in ev.get("choices") or []:
            if not isinstance(ch, dict):
                continue
            d = ch.get("delta") or {}
            if isinstance(d, dict):
                t = d.get("content")
                if isinstance(t, str) and t:
                    content.append(t)
                # [2026-10-25] Le raisonnement (DeepSeek/mimo « thinking »)
                # voyage dans delta.reasoning_content : il était jeté, donc un
                # client non-stream ne recevait que la réponse finale. Or
                # l'amont EXIGE qu'il soit renvoyé au tour suivant.
                # Tous les amonts ne parlent pas le même dialecte :
                # deepseek/glm -> reasoning_content ; mimo/nemotron ->
                # reasoning + reasoning_details[]. On accepte les deux.
                rc = d.get("reasoning_content")
                if not (isinstance(rc, str) and rc):
                    alt = d.get("reasoning")
                    if not (isinstance(alt, str) and alt):
                        det = d.get("reasoning_details")
                        if isinstance(det, list):
                            details_seen = True
                            alt = "".join(
                                p.get("text", "") for p in det if isinstance(p, dict) and isinstance(p.get("text"), str)
                            )
                    rc = alt
                elif isinstance(d.get("reasoning_details"), list):
                    details_seen = True
                if isinstance(rc, str) and rc:
                    reasoning.append(rc)
                for tc in d.get("tool_calls") or []:
                    if not isinstance(tc, dict):
                        continue
                    try:
                        idx = int(tc.get("index", 0))
                    except (TypeError, ValueError):
                        idx = 0
                    slot = tool_calls.setdefault(
                        idx,
                        {
                            "index": idx,
                            "id": "",
                            "type": "function",
                            "function": {"name": "", "arguments": ""},
                        },
                    )
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    if tc.get("type"):
                        slot["type"] = tc["type"]
                    fn = tc.get("function") or {}
                    if isinstance(fn, dict):
                        if fn.get("name"):
                            slot["function"]["name"] = fn["name"]
                        args = fn.get("arguments")
                        if isinstance(args, str):
                            slot["function"]["arguments"] += args
            if ch.get("finish_reason"):
                finish = ch["finish_reason"]
        if isinstance(ev.get("usage"), dict):
            usage = ev["usage"]
    if not content and not finish and not usage and not tool_calls:
        return None
    message: dict = {"role": "assistant", "content": "".join(content)}
    if reasoning:
        # Parité DeepSeek/mimo : le raisonnement est un champ du message.
        message["reasoning_content"] = "".join(reasoning)
        # [2026-10-25] Dialecte OpenRouter : quand l'amont a émis
        # `reasoning_details`, on le restitue aussi (forme compacte, un seul
        # bloc avec le texte complet) — les SDK OpenRouter le lisent.
        if details_seen:
            message["reasoning_details"] = [{"type": "reasoning.text", "text": message["reasoning_content"]}]
    if tool_calls:
        ordered = []
        dropped_tools: list[tuple[str, str]] = []
        for tc in (tool_calls[i] for i in sorted(tool_calls)):
            tc.pop("index", None)
            _raw_tc_fn = tc.get("function")
            fn = _raw_tc_fn if isinstance(_raw_tc_fn, dict) else {}
            if not isinstance(fn.get("arguments"), str):
                fn["arguments"] = _json_dumps_str(fn["arguments"]) if isinstance(fn.get("arguments"), dict) else "{}"
            if not fn["arguments"].lstrip().startswith(("{", "[")):
                _repaired_args = _repaired_tool_arguments(fn["arguments"])
                if _repaired_args:
                    fn["arguments"] = _repaired_args
            if not isinstance(fn.get("name"), str) or not fn["name"].strip():
                # [2026-10-26] Nom vide mesuré (dsh) : on le retrouve par les
                # arguments, sinon on écarte l'appel — un tool_call sans nom
                # casse la session côté client (résultat non appariable).
                fn["name"] = _infer_tool_name_from_arguments(fn.get("arguments", ""), tools)
            if not isinstance(fn.get("name"), str) or not fn["name"].strip():
                _debug(
                    "  [collect] SKIP tool_call sans nom "
                    f"id={tc.get('id')!r} args={(fn.get('arguments') or '')[:120]!r}"
                )
                continue
            fn["name"] = fn["name"].strip()
            fn["arguments"] = _heal_tool_call_paths(
                fn["name"], fn["arguments"], _free_path_map.get() or {}
            )
            if not tool_call_supported(fn["name"], _aliases):
                # [2026-11-14] Outil absent du client (``todowrite`` sans todo) :
                # le client répondrait « No such tool available ».
                # [Cas l2/c8] Client sans aucun outil déclaré (`tools=[]`) :
                # `build_tool_alias_map([])` est faussement permissif, donc
                # un nom de famille connue (shell/read/…) est retiré ici.
                dropped_tools.append((fn["name"], fn["arguments"]))
                continue
            # [2026-11-12] Nom officiel amont (``bash``) → nom déclaré par le
            # client (``Bash``/``shell``/…), clés d'arguments adaptées.
            _adapted_name, _adapted_args = adapt_tool_call(
                fn["name"],
                fn["arguments"],
                _aliases,
                allow_shell_fallback=False,
            )
            fn["name"] = _adapted_name
            fn["arguments"] = str(_adapted_args if _adapted_args is not None else "{}")
            tc["function"] = fn
            if not tc.get("id"):
                tc["id"] = f"call_free_{int(time.time() * 1000):x}{fn['name'][:6]}"
            ordered.append(tc)
        if ordered:
            message["tool_calls"] = ordered
            # Parité OpenAI : un message d'appel d'outil porte content=null.
            if not message["content"]:
                message["content"] = None
            if not finish:
                finish = "tool_calls"
        else:
            # [026/US3] Appel hors liste cliente : il est ECARTE et
            # journalise, jamais remplace par un texte substitut dans le
            # contenu assistant. Le client recoit un finish_reason
            # explicite (`stop`) sans tool_calls fabrique.
            if dropped_tools:
                _log(
                    "  [collect] appel(s) hors liste cliente ecartes: "
                    + ", ".join(f"{n}({a[:60]})" for n, a in dropped_tools)
                )
            if finish == "tool_calls":
                # Tous les appels ont été écartés : un « tool_calls » sans appel
                # laisserait le client attendre un résultat qui n'arrivera jamais.
                finish = "stop"
            if dropped_tools and not message["content"] and not reasoning:
                # [Cas l2/c8] Le tour entier était un appel natif parasite :
                # servir un 200 vide enregistrerait un tour assistant sans
                # contenu. Erreur explicite (502) pour forcer un retry.
                raise _EmptyAfterToolDropError([n for n, _a in dropped_tools])
    return {
        "id": f"chatcmpl-free-{int(time.time() * 1000):x}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish or "stop",
            }
        ],
        "usage": dict(usage) if usage else {},
    }


def _collect_responses_object(lines, model) -> dict | None:
    """Reconstitue un objet response JSON depuis des events SSE Responses."""
    completed, texts = None, []
    for ev in _iter_sse_data(lines):
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "response.completed" and isinstance(ev.get("response"), dict):
            completed = ev["response"]
        elif ev.get("type") == "response.output_text.delta" and isinstance(ev.get("delta"), str):
            texts.append(ev["delta"])
    if isinstance(completed, dict):
        return completed
    if texts:
        return {
            "id": f"resp_free-{int(time.time() * 1000):x}",
            "object": "response",
            "model": model,
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "".join(texts)}],
                }
            ],
        }
    return None


class _WireJsonResponse:
    """Coquille JSON → objet réponse (collection SSE forcée, jambe free)."""

    def __init__(self, payload: dict):
        self.status_code = 200
        self.headers = {"content-type": "application/json"}
        self.content = _json_dumps(payload)


_OC_ID_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_OC_ID_LOCK = threading.Lock()
_OC_ID_LAST_MS = 0
_OC_ID_COUNTER = 0
_FREE_SESSION_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "_free_session_id")
_FREE_SESSION_CACHE: str | None = None
_FREE_SESSION_TS = 0.0
_FREE_SESSION_ROTATE_S = 1800.0
# msg_ du message logique en cours (sémantique client : l'ID du message
# utilisateur, stable sur tous les essais — retries, hedges, stations —
# d'UNE requête proxy). Une tâche asyncio = une requête entrante (Starlette)
# → mint paresseux une fois par tâche, jamais de fuite inter-requêtes.
_free_msg_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("_free_msg_id", default=None)


def _oc_random_base62(n: int = 14) -> str:
    """Port exact de ``randomBase62()`` (id.ts) : 1 octet crypto par car."""
    return "".join(_OC_ID_ALPHABET[b % 62] for b in os.urandom(n))


def _mint_oc_id(prefix: str, direction: str = "descending", ts_ms: int | None = None) -> str:
    """Porte exact de ``create()`` (packages/opencode/src/id/id.ts).

    ``direction`` vaut ``"descending"`` (sessions ``ses_``) ou
    ``"ascending"`` (messages ``msg_``). Compteur partagé par ms comme
    dans le module TS d'origine.
    """
    global _OC_ID_LAST_MS, _OC_ID_COUNTER
    now_ms = ts_ms if ts_ms is not None else int(time.time() * 1000)
    with _OC_ID_LOCK:
        if now_ms != _OC_ID_LAST_MS:
            _OC_ID_LAST_MS = now_ms
            _OC_ID_COUNTER = 0
        _OC_ID_COUNTER += 1
        n = now_ms * 0x1000 + _OC_ID_COUNTER
    if direction == "descending":
        n = -n - 1
    n48 = n & ((1 << 48) - 1)
    return f"{prefix}_{n48.to_bytes(6, 'big').hex()}" + _oc_random_base62(14)


def _per_ip_identity_enabled() -> bool:
    """Kill-switch : `PER_IP_IDENTITY=0` ou `ip_rotation.per_ip_identity:false`
    restaure les singletons globaux (comportement pré-vault)."""
    try:
        if os.getenv("PER_IP_IDENTITY", "1").strip() in ("0", "false", "False", ""):
            return False
    except Exception:
        pass
    try:
        v = yaml_get("ip_rotation", "per_ip_identity", True)
        if isinstance(v, bool):
            return v
        if isinstance(v, str) and v.strip().lower() in ("0", "false", "no"):
            return False
    except Exception:
        pass
    return True


def _ip_vault():
    """Singleton du vault d'identités par IP (import paresseux : free.identities
    ne dépend pas d'opencode, aucun cycle). Configuré À L'APPEL depuis les
    réglages live (projet de base, forçages env)."""
    try:
        from free.identities import get_vault as _get_vault
    except ImportError:
        return None
    try:
        base = ""
        try:
            base = str(_OPENCODE_PROJECT or "")
        except Exception:
            base = ""
        forced_client = str(os.getenv("OPENCODE_CLIENT_NAME", "") or "").strip()
        forced_ver = str(os.getenv("OPENCODE_CLIENT_VERSION", "") or "").strip()
        return _get_vault(base_project=base, forced_client=forced_client, forced_version=forced_ver)
    except Exception:
        try:
            from free.identities import get_vault as _get_vault2

            return _get_vault2()
        except Exception:
            return None


def _free_session_id(egress_ip: str | None = None) -> str:
    """Session free ``ses_`` stable, tournée toutes les 30 min.

    Même rôle que ``_proxy_session_id`` (sticky routing amont) mais au
    format temporel exigé par le gate. Persistée (fichier ``ses|unix``)
    pour survivre au reboot ; régénérée si âgée de plus de
    ``_FREE_SESSION_ROTATE_S`` (le proxy tourne 24/7, une session
    éternelle risquerait de sortir de la fenêtre de fraîcheur).

    ``egress_ip`` renseigné → identité de CETTE IP (vault : 1 IP = 1
    installation, rotation propre à l'IP). Sinon singleton global
    historique (sondes discovery, tests, repli).
    """
    if egress_ip and _per_ip_identity_enabled():
        try:
            _v = _ip_vault()
            if _v is not None:
                return _v.session_for(egress_ip, None)
        except Exception:
            pass
    global _FREE_SESSION_CACHE, _FREE_SESSION_TS
    now = time.time()
    if _FREE_SESSION_CACHE and (now - _FREE_SESSION_TS) < _FREE_SESSION_ROTATE_S:
        return _FREE_SESSION_CACHE
    try:
        with open(_FREE_SESSION_FILE, encoding="utf-8") as f:
            raw = (f.read() or "").strip()
        sid, _, ts = raw.partition("|")
        if (
            sid.startswith("ses_")
            and len(sid) == 30
            and ts.replace(".", "", 1).isdigit()
            and (now - float(ts)) < _FREE_SESSION_ROTATE_S
        ):
            _FREE_SESSION_CACHE, _FREE_SESSION_TS = sid, float(ts)
            return sid
    except OSError:
        pass
    sid = _mint_oc_id("ses", "descending")
    _FREE_SESSION_CACHE, _FREE_SESSION_TS = sid, now
    try:
        _tmp = _FREE_SESSION_FILE + ".tmp"
        with open(_tmp, "w", encoding="utf-8") as f:
            f.write(f"{sid}|{now}")
        os.replace(_tmp, _FREE_SESSION_FILE)
    except OSError:
        pass
    return sid


def _free_request_msg_id(egress_ip: str | None = None) -> str:
    """``msg_`` du message logique en cours — mint paresseux par tâche.

    Sémantique client (request.ts) : ``x-opencode-request`` = l'ID du message
    utilisateur, donc STABLE sur tous les envois d'un même message (retries,
    hedges, stations). L'ancien code re-mintait un ID par essai.

    ``egress_ip`` renseigné (jambe free via vault) → `msg_` FRAIS par ENVOI
    egress : deux IPs n'émettent jamais le même `msg_` (anti-corrélation).
    Le gate ne vérifie que le format, jamais la stabilité — le format reste
    `id.ts`-exact. Sans IP : comportement historique stable-par-tâche.
    """
    if egress_ip and _per_ip_identity_enabled():
        try:
            _v = _ip_vault()
            if _v is not None:
                return _v.new_msg(egress_ip)
        except Exception:
            pass
    mid = _free_msg_id.get()
    if not mid:
        mid = _mint_oc_id("msg", "ascending")
        _free_msg_id.set(mid)
    return mid


_CONVERSATION_SESSIONS: OrderedDict = OrderedDict()
_CONVERSATION_SESSIONS_MAX = 512


def _conversation_session_id(key: str | None, egress_ip: str | None = None) -> str:
    """``ses_`` stable PAR CONVERSATION (parité request.ts : sessionID stable par
    conversation, sticky routing + réutilisation du prefix-cache côté Zen).

    ``key`` = l'identifiant de chaînage Responses (``conversation``) quand le
    client en porte un. Sans clé (cas Claude Code / chat : aucun ID de
    conversation dans le protocole), repli sur la session globale tournante
    ``_free_session_id()`` — comportement inchangé. LRU bornée 512, fail-soft.

    ``egress_ip`` renseigné → session scopée à CETTE IP (vault : deux IPs ne
    partagent jamais un `ses_`, même sur la même conversation proxy).
    """
    if egress_ip and _per_ip_identity_enabled():
        try:
            _v = _ip_vault()
            if _v is not None:
                return _v.session_for(egress_ip, key)
        except Exception:
            pass
    if not key or not isinstance(key, str):
        return _free_session_id(egress_ip if egress_ip and _per_ip_identity_enabled() else None)
    try:
        sid = _CONVERSATION_SESSIONS.get(key)
        if sid:
            _CONVERSATION_SESSIONS.move_to_end(key)
            return sid
        sid = _mint_oc_id("ses", "descending")
        _CONVERSATION_SESSIONS[key] = sid
        while len(_CONVERSATION_SESSIONS) > _CONVERSATION_SESSIONS_MAX:
            _CONVERSATION_SESSIONS.popitem(last=False)
        return sid
    except Exception:
        return _free_session_id()


def _body_conversation_key(body) -> str | None:
    """Extrait la clé de conversation d'un corps de requête (chaînage Responses).

    Seul signal stable-par-conversation disponible côté proxy : le client
    Claude Code / chat n'en porte pas (repli global dans ce cas).
    """
    try:
        if isinstance(body, dict):
            conv = body.get("conversation")
            if isinstance(conv, str) and conv:
                return conv
    except Exception:
        pass
    return None


def _free_affinity_key(body) -> str:
    """Clé stable de conversation pour l'affinité de station.

    Priorité au chaînage ``conversation`` ; sinon empreinte
    model + system + premier message user (les conversations chat sans ID
    restent distinctes).
    """
    try:
        conv = _body_conversation_key(body)
        if conv:
            return str(conv)
        if not isinstance(body, dict):
            return ""
        import hashlib

        model = str(body.get("model") or "")
        system = ""
        first_user = ""
        for message in body.get("messages") or []:
            if not isinstance(message, dict):
                continue
            role = message.get("role")
            content = message.get("content")
            if role == "system" and not system:
                system = str(content or "")
            elif role == "user" and not first_user:
                first_user = str(content or "")
        if not first_user:
            return ""
        return hashlib.sha256(f"{model}|{system}|{first_user}".encode()).hexdigest()
    except Exception:
        return ""


def _official_free_headers(
    endpoint: str = "",
    conversation_key: str | None = None,
    egress_ip: str | None = None,
    version: str | None = None,
) -> dict:
    per_ip = bool(egress_ip) and _per_ip_identity_enabled()
    vault_ident = None
    if per_ip:
        try:
            vault_ident = _ip_vault().get(str(egress_ip))
        except Exception:
            vault_ident = None
    if vault_ident is not None:
        session = vault_ident.session_for(conversation_key)
        spec_version = str(version or vault_ident.version)
        out = vault_ident.official_provider_headers(endpoint, conversation_key)
    else:
        session = _conversation_session_id(conversation_key, egress_ip)
        spec_version = str(version or "2.4.1")
        # [2026-12-12] Jamais le littéral ``global`` sur le fil : hors vault
        # (sondes), le project est dérivé d'une graine locale stable.
        try:
            from free.identities import project_for as _project_for

            _fallback_project = _project_for(
                str(egress_ip or "direct"), _OPENCODE_PROJECT
            )
        except Exception:
            _fallback_project = _OPENCODE_PROJECT or "global"
        out = {
            "Authorization": "Bearer public",
            "Content-Type": "application/json",
            "User-Agent": _OPENCODE_OFFICIAL_UA,
            "x-opencode-client": _OPENCODE_CLIENT_NAME,
            "x-opencode-project": _fallback_project,
            "x-opencode-session": session,
            "x-opencode-session-id": session,
            "x-session-affinity": session,
            "x-session-id": session,
        }
    if _FREE_WIRE_FULL_HEADERS:
        from urllib.parse import urlsplit

        parsed = urlsplit(endpoint or "")
        out["Connection"] = "keep-alive"
        out["Accept"] = "*/*"
        if parsed.netloc:
            out["Host"] = parsed.netloc
        out["Accept-Encoding"] = _OPENCODE_ACCEPT_ENCODING
    try:
        from free.impersonation import apply_spec

        out = apply_spec(out, session, spec_version)
    except Exception:
        pass
    try:
        from free.console_auth import apply_console_auth

        out = apply_console_auth(out)
    except Exception:
        pass
    return out

def _probe_ms_iso() -> str:
    import datetime as _dt

    return _dt.datetime.now(_dt.UTC).isoformat()


def _free_probe_dispatch(url: str, headers: dict, payload: bytes) -> tuple:
    """POST ping — même egress que le fetch /models (``PROXY``) : la sonde
    reste sur l'identité IP stable de la découverte (jamais le pool d'IP
    rotatives — la sonde ne doit pas brûler les quotas (modèle, IP) du pool).

    httpx primaire, repli curl subprocess (miroir du pattern fetch).
    ``(None, "")`` = transport error → verdict ``unknown`` par le classifieur.
    """
    try:
        timeout = float((yaml_get("free_discovery", "probe", {}) or {}).get("timeout", 8.0) or 8.0)
    except Exception:
        timeout = 8.0
    if timeout < 2.0:
        timeout = 2.0
    try:
        import httpx as _httpx

        with _httpx.Client(timeout=timeout, proxy=(_cfg_settings.PROXY or None)) as _c:
            _r = _c.post(url, content=payload, headers=headers)
            return _r.status_code, (_r.text or "")[:400]
    except ImportError:
        pass
    except Exception:
        return None, ""
    # Repli curl (POST) — aucun httpx disponible.
    import subprocess as _subprocess
    import sys as _sys

    try:
        from core.process import CREATE_NO_WINDOW as _flags
    except Exception:
        # Repli littéral invisible : jamais 0 sous Windows.
        _flags = 0x08000000 if _sys.platform == "win32" else 0
    try:
        _cmd = [
            "curl",
            "-s",
            "--max-time",
            str(int(timeout) + 2),
            "-X",
            "POST",
            url,
            "-w",
            "\n\nFreeProbeStatus:%{http_code}",
        ]
        for _k, _v in (headers or {}).items():
            _cmd += ["-H", f"{_k}: {_v}"]
        _cmd += ["--data-binary", payload.decode("utf-8", "replace")]
        _cp = _subprocess.run(_cmd, capture_output=True, text=True, timeout=timeout + 5, creationflags=_flags)
        out = _cp.stdout or ""
        body, _, code = out.rpartition("FreeProbeStatus:")
        try:
            return int(code.strip() or 0) or None, (body or out)[:400]
        except ValueError:
            return None, (out or _cp.stderr or "")[:400]
    except Exception:
        return None, ""


def _free_probe_recently_ok(model_ids: list, seconds: float) -> set:
    """Succès ``status=200`` récent par id (usage DB, globales lues À L'APPEL
    — pattern wrapper oc._conn). Fail-soft : erreur SQL → set() vide."""
    if seconds <= 0 or not model_ids:
        return set()
    try:
        import datetime as _dt

        _since = (_dt.datetime.now(_dt.UTC) - _dt.timedelta(seconds=float(seconds))).strftime("%Y-%m-%dT%H:%M:%SZ")
        _conn_probe = _db_conn()
        _lock_probe = _db_commit_lock
        if _conn_probe is None:
            return set()
        out: set = set()
        ids = [str(m) for m in model_ids if m]
        with _lock_probe or threading.Lock():
            for i in range(0, len(ids), 50):
                _chunk = ids[i : i + 50]
                _q = ",".join("?" * len(_chunk))
                _rows = _conn_probe.execute(
                    "SELECT DISTINCT free_model FROM free_model_usage "
                    f"WHERE status = 200 AND timestamp >= ? AND free_model IN ({_q})",
                    [_since, *_chunk],
                ).fetchall()
                out.update(str(r[0]) for r in _rows)
        return out
    except Exception:
        return set()


_PROBE_RESULTS_LIMIT = 300  # bornage mémoire de l'état results (observability)


def _free_probe_control_id(exclude: set | None = None) -> str | None:
    """Id free connu pour distinguer un 429 global d'un 429 ciblé."""
    try:
        free_models = set(getattr(_cfg_settings, "FREE_MODELS", set()) or ())
        excluded = {str(mid) for mid in (exclude or ())}
        for preferred in ("big-pickle", "mimo-v2.6-flash-free", "glm-5.3-flash-free"):
            if preferred in free_models and preferred not in excluded:
                return preferred
        for mid in sorted(free_models):
            if mid not in excluded and "jev" not in str(mid).lower():
                return str(mid)
    except Exception:
        pass
    return None


def _free_probe_gate(announced: set, known: set, api_base_free: str) -> tuple:
    """Verdict live AVANT promotion (voir doc config/settings._FREE_PROBE_GATE).

    Entrée : ``announced`` = ids free détectés par la cascade ce cycle,
    ``known`` = FREE_MODELS avant apply. Sortie : ``(accepted, probe_state)``.
    Deux rôles :
      1. PROMOTION bornée — un id NOUVEAU n'entre dans le pool que si la
         sonde dit ``alive`` / ``limited`` (quota) / ``not_probeable`` (jev)
         ou qu'il a un usage DB 200 récent ;
      2. MÉMOIRE verdict — ``dead``/``not_free``/``unknown`` tracés,
         ``dead`` gelé ``dead_ttl_s`` (re-sonde ultérieure, jamais définitif),
         ``unknown`` re-sondé après ``recheck_interval_s``.
    Toute erreur → ``(None, None)`` : [025 P1.E INV-7] aucune promotion
    ce cycle (l'hôte settings n'applique rien sans verdict prouvé).
    """
    try:
        import config.discovery as _disc

        cfg = _disc.probe_cfg(yaml_get("free_discovery", "probe", {}) or {})
        if not cfg["enabled"]:
            return None, None
        _go_only = set(getattr(_cfg_settings, "GO_ONLY_IDS", None) or ())
        _purged = set(getattr(_cfg_settings, "PURGED_IDS", None) or ())
        announced = {m for m in (announced or ()) if isinstance(m, str) and m}
        known = {m for m in (known or ()) if isinstance(m, str) and m}
        fresh = sorted((announced - known) - _go_only - _purged)
        _st_pstate = dict(_cfg_settings._FREE_DISCOVERY_STATE.get("probe") or {})
        results = dict(_st_pstate.get("results") or {})
        now = time.time()
        # Re-sonde des ``unknown``/``limited`` périmés. Un id free CONNU reste
        # éligible même s'il n'est plus annoncé ce cycle : son verdict est une
        # mémoire de santé, pas une propriété de l'annonce.
        rechecks = [
            m
            for m in _disc.probe_recheck_plan(results, cfg, now)
            if (m in announced or m in known) and m not in _go_only and m not in _purged
        ]
        # Ids free connus mais JAMAIS sondés (dashboard ``unproven``) : la gate
        # ne sonde historiquement que les NOUVEAUX ids (announced - known), donc
        # un id connu sans verdict le restait à vie. On les rattrape ici.
        unproven = sorted((known - set(results)) - _go_only - _purged)
        # Mémoire dead : ré-annoncé avant dead_ttl_s → suspendu sans sonde
        dead_frozen = {
            m
            for m, r in results.items()
            if isinstance(r, dict)
            and r.get("verdict") == "dead"
            and (now - float(r.get("checked_epoch") or 0.0)) < cfg["dead_ttl_s"]
        }
        # Priorité : maintenance des connus (rechecks/unproven) avant les
        # nouvelles annonces — les états affichés au dashboard se corrigent au
        # boot, pas après plusieurs cycles de découverte.
        budget: list[str] = []
        for group in (rechecks, unproven, fresh):
            _rem = cfg["max_ids"] - len(budget)
            if _rem <= 0:
                break
            _in_budget = set(budget)
            budget += [m for m in group if m not in dead_frozen and m not in _in_budget][:_rem]
        budget = budget[: cfg["max_ids"]]
        # Skips par usage DB récent (le trafic réel est un meilleur signal)
        try:
            _recently_ok = _free_probe_recently_ok(budget, cfg["skip_recent_ok_s"])
        except Exception:
            _recently_ok = set()
        to_probe = [m for m in budget if m not in _recently_ok]
        probe_results = _disc.probe_free_models(
            to_probe,
            api_base_free=api_base_free,
            headers_fn=_official_free_headers,
            dispatch_fn=_free_probe_dispatch,
            cfg=cfg,
            control_id=_free_probe_control_id(set(to_probe)),
            log=None,
        )
        for m in _recently_ok:
            probe_results[m] = {
                "verdict": "alive",
                "status": None,
                "reason": f"usage DB status=200 récent (≤{int(cfg['skip_recent_ok_s'])}s)",
                "checked_at": _probe_ms_iso(),
                "checked_epoch": now,
                "source": "traffic",
            }
        accepted = set(announced & known) | {
            m
            for m, r in probe_results.items()
            if isinstance(r, dict)
            and _free_probe_accepts(
                m,
                r,
                map_targets={
                    str(target)
                    for target in (getattr(_cfg_settings, "FREE_MODEL_MAP", {}) or {}).values()
                    if isinstance(target, str) and target
                },
                models=_cfg_settings.MODELS,
            )
        }
        results.update(probe_results)
        if len(results) > _PROBE_RESULTS_LIMIT:
            keep = sorted(
                results.items(),
                key=lambda kv: float((kv[1] or {}).get("checked_epoch") or 0.0),
                reverse=True,
            )[:_PROBE_RESULTS_LIMIT]
            results = dict(keep)
        summary: dict = {}
        for r in results.values():
            v = (r or {}).get("verdict", "?")
            summary[v] = summary.get(v, 0) + 1
        state = {
            "enabled": True,
            "timeout": cfg["timeout"],
            "concurrency": cfg["concurrency"],
            "max_ids": cfg["max_ids"],
            "dead_ttl_s": cfg["dead_ttl_s"],
            "recheck_interval_s": cfg["recheck_interval_s"],
            "run_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
            "candidates_new": fresh,
            "candidates_unproven": unproven,
            "probed": to_probe,
            "skipped_recent_ok": sorted(_recently_ok),
            "dead_frozen": sorted(dead_frozen & announced),
            "summary": summary,
            "results": results,
        }
        return accepted, state
    except Exception as e:
        try:
            _debug(f"  [free-probe] gate FAILED: {type(e).__name__}: {e}")
        except Exception:
            pass
        return None, None


_FREE_PROBE_NEW_LOCK = threading.Lock()
_FREE_PROBE_NEW_ACTIVE: set[str] = set()
_FREE_PROBE_STATE_LOCK = threading.Lock()


def _free_probe_new_candidates(ids: list[str]) -> dict:
    """Planifie la sonde free-leg des modèles auto-détectés (non bloquant).

    Appelée par ``config.settings.apply_live_snapshot`` : le relevé catalogue
    ne doit jamais attendre le réseau. Les ids déjà en cours sont dédupliqués;
    le worker ignore ensuite ceux déjà testés (alive/limited/not_free/dead).
    """
    clean = sorted({str(mid) for mid in (ids or ()) if isinstance(mid, str) and mid})
    blocked = set(getattr(_cfg_settings, "GO_ONLY_IDS", set()) or ()) | set(
        getattr(_cfg_settings, "PURGED_IDS", set()) or ()
    )
    clean = [mid for mid in clean if mid not in blocked]
    if not clean:
        return {"scheduled": 0}
    with _FREE_PROBE_NEW_LOCK:
        pending = [mid for mid in clean if mid not in _FREE_PROBE_NEW_ACTIVE]
        _FREE_PROBE_NEW_ACTIVE.update(pending)
    if not pending:
        return {"scheduled": 0}
    threading.Thread(
        target=_free_probe_new_worker,
        args=(pending,),
        daemon=True,
        name="free-probe-new",
    ).start()
    return {"scheduled": len(pending)}


def _free_probe_accepts(
    mid: str,
    row: dict,
    *,
    map_targets: set[str] | None = None,
    models: dict | None = None,
) -> bool:
    """Un verdict de sonde vaut-il promotion dans ``FREE_MODELS`` ?

    ``alive``/``limited`` sont des preuves directes. ``not_probeable`` ne
    prouve rien : il n'est accepté que pour un id déjà free par suffixe,
    cible de mapping ou ``free_verified`` (sinon un alias payant SystemOne
    comme ``jev-1.13`` entrerait dans le registre free).
    """
    verdict = (row or {}).get("verdict")
    if verdict in ("alive", "limited"):
        return True
    if verdict == "not_probeable":
        if str(mid).lower().endswith("-free") or mid in (map_targets or set()):
            return True
        cfg = (models or {}).get(mid) or {}
        return cfg.get("source") == "free_verified"
    return False


def _free_probe_new_worker(ids: list[str]) -> None:
    """Sonde free-only des candidats, puis promeut les verdicts positifs.

    Aucun appel payant : ``_free_probe_dispatch`` ne cible que la jambe free
    avec ``Bearer public``. Les refus sont mémorisés dans l'état de probe et
    re-testés après ``dead_ttl_s``; les ``unknown`` après ``recheck_interval_s``.
    """
    try:
        import config.discovery as _disc

        cfg = _disc.probe_cfg(yaml_get("free_discovery", "probe", {}) or {})
        if not cfg["enabled"]:
            return
        state = _cfg_settings._FREE_DISCOVERY_STATE.setdefault("probe", {})
        results = dict(state.get("results") or {})
        now = time.time()
        limited_ttl = float(cfg.get("limited_recheck_s") or cfg.get("recheck_interval_s") or 1800.0)
        pending: list[str] = []
        for mid in ids:
            row = results.get(mid)
            verdict = row.get("verdict") if isinstance(row, dict) else None
            try:
                age = now - float((row or {}).get("checked_epoch") or 0.0)
            except (TypeError, ValueError):
                age = 1e12
            if verdict in ("alive", "not_probeable"):
                continue
            if verdict == "limited":
                # Un 429 n'est pas définitif : re-sonde après TTL.
                if age < limited_ttl:
                    continue
            else:
                try:
                    not_before = float((row or {}).get("not_before_epoch") or 0.0)
                except (TypeError, ValueError):
                    not_before = 0.0
                if not_before:
                    if now < not_before:
                        continue
                elif verdict in ("not_free", "dead") and age < cfg["dead_ttl_s"]:
                    continue
                elif verdict == "unknown" and age < cfg["recheck_interval_s"]:
                    continue
            pending.append(mid)
        if not pending:
            return
        # Un relevé live peut annoncer des dizaines de candidats (tous les
        # modèles de la jambe gratuite, souvent payants → 401). Borner à
        # ``max_ids`` par passage évite la rafale de ~50 sondes au boot ; le
        # relevé suivant reprend les candidats restants.
        pending = pending[: max(1, int(cfg["max_ids"]))]
        accepted: dict[str, dict] = {}
        map_targets = {
            str(target)
            for target in (getattr(_cfg_settings, "FREE_MODEL_MAP", {}) or {}).values()
            if isinstance(target, str) and target
        }
        for start in range(0, len(pending), 50):
            chunk = pending[start : start + 50]
            probe_cfg = dict(cfg)
            probe_cfg["max_ids"] = len(chunk)
            probe_results = _disc.probe_free_models(
                chunk,
                api_base_free=_cfg_settings.API_BASE_FREE,
                headers_fn=_official_free_headers,
                dispatch_fn=_free_probe_dispatch,
                cfg=probe_cfg,
                control_id=_free_probe_control_id(set(pending)),
                log=None,
            )
            results.update(probe_results)
            accepted.update(
                {
                    mid: row
                    for mid, row in probe_results.items()
                    if isinstance(row, dict)
                    and _free_probe_accepts(
                        mid,
                        row,
                        map_targets=map_targets,
                        models=_cfg_settings.MODELS,
                    )
                }
            )
            with _FREE_PROBE_STATE_LOCK:
                summary: dict = {}
                for row in results.values():
                    verdict = (row or {}).get("verdict", "?")
                    summary[verdict] = summary.get(verdict, 0) + 1
                state.update(
                    {
                        "enabled": True,
                        "run_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        "probed": pending,
                        "results": results,
                        "summary": summary,
                    }
                )
                _cfg_settings._FREE_DISCOVERY_STATE["probe"] = state
        if accepted:
            with _cfg_settings._reload_lock:
                _cfg_settings.FREE_MODELS.update(accepted)
                if isinstance(getattr(_cfg_settings, "FREE_MODEL_POOL", None), list):
                    _cfg_settings.FREE_MODEL_POOL[:] = sorted(_cfg_settings.FREE_MODELS)
                _cfg_settings.record_probed_free_models(accepted)
                _cfg_settings.get_model_config.cache_clear()
            _debug(
                f"  [free-probe-new] promus={len(accepted)} {sorted(accepted)}"
            )
    except Exception as e:
        try:
            _debug(f"  [free-probe-new] FAILED: {type(e).__name__}: {e}")
        except Exception:
            pass
    finally:
        with _FREE_PROBE_NEW_LOCK:
            _FREE_PROBE_NEW_ACTIVE.difference_update(ids)


# DI G4 : l'hôte settings lit ``._FREE_PROBE_GATE`` à l'appel (jamais l'inverse).
try:
    _cfg_settings._FREE_PROBE_GATE = _free_probe_gate
    _cfg_settings._FREE_PROBE_NEW = _free_probe_new_candidates
except Exception:
    pass


_PAID_SESSION_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "_paid_session_id")
_PAID_SESSION_CACHE: str | None = None
_PAID_SESSION_TS = 0.0


def _paid_session_id() -> str:
    """Session paid ``ses_`` stable, tournée toutes les 30 min (parité client).

    Même format temporel que la session free (``_mint_oc_id("ses", ...)``) mais
    fichier distinct : les deux jambes ne partagent pas leur affinité sticky.
    Le client officiel envoie un ses_ par conversation sur TOUTES les jambes ;
    la jambe paid n'en envoyait aucun (que Authorization + Content-Type).
    """
    global _PAID_SESSION_CACHE, _PAID_SESSION_TS
    now = time.time()
    if _PAID_SESSION_CACHE and (now - _PAID_SESSION_TS) < _FREE_SESSION_ROTATE_S:
        return _PAID_SESSION_CACHE
    try:
        with open(_PAID_SESSION_FILE, encoding="utf-8") as f:
            raw = (f.read() or "").strip()
        sid, _, ts = raw.partition("|")
        if (
            sid.startswith("ses_")
            and len(sid) == 30
            and ts.replace(".", "", 1).isdigit()
            and (now - float(ts)) < _FREE_SESSION_ROTATE_S
        ):
            _PAID_SESSION_CACHE, _PAID_SESSION_TS = sid, float(ts)
            return sid
    except OSError:
        pass
    sid = _mint_oc_id("ses", "descending")
    _PAID_SESSION_CACHE, _PAID_SESSION_TS = sid, now
    try:
        _tmp = _PAID_SESSION_FILE + ".tmp"
        with open(_tmp, "w", encoding="utf-8") as f:
            f.write(f"{sid}|{now}")
        os.replace(_tmp, _PAID_SESSION_FILE)
    except OSError:
        pass
    return sid


def _enrich_paid_wire_headers(headers: dict, endpoint: str = "", conversation_key: str | None = None) -> dict:
    """Aligne les headers paid sur l'identité du client officiel v2 (parité wire).

    Officiel v2 (`model-request.ts:282-295`, `app.ts:useragent`) :
    `User-Agent: opencode/<channel>/<version>/<name>` (ex. `opencode/prod/2.2.2/cli`),
    `x-opencode-session-id` (= session.id), `x-session-affinity` + `X-Session-Id`
    (= affinité), `x-opencode-session` (= affinité), `x-opencode-project`,
    `x-opencode-client`, `x-opencode-request`, `promptCacheKey` (body).
    Sémantique setdefault : Authorization et valeurs déjà posées intouchables.
    Borné aux endpoints OpenAI-protocol — chemin Anthropic et jambe free exclus
    (free verrouillée v1 octet-exact, couplage UA↔TLS I3).
    """
    try:
        ep = endpoint or ""
        if ("/responses" not in ep) and ("/chat/completions" not in ep):
            return headers
        out = dict(headers) if isinstance(headers, dict) else {}
        lowered = {k.lower() for k in out}
        if "user-agent" not in lowered:
            out["User-Agent"] = _OPENCODE_OFFICIAL_UA_V2
        if "x-opencode-client" not in lowered:
            out["x-opencode-client"] = _OPENCODE_CLIENT_NAME
        if "x-opencode-project" not in lowered:
            out["x-opencode-project"] = _OPENCODE_PROJECT
        if "x-opencode-session" not in lowered:
            try:
                out["x-opencode-session"] = (
                    _conversation_session_id(conversation_key) if conversation_key else _paid_session_id()
                )
            except Exception:
                pass
        _aff = out.get("x-opencode-session") if isinstance(out.get("x-opencode-session"), str) else ""
        # Affinité v2 : `x-session-affinity` + `X-Session-Id` = même affinité.
        if _aff:
            if "x-session-affinity" not in lowered:
                out["x-session-affinity"] = _aff
            if "x-session-id" not in lowered:
                out["X-Session-Id"] = _aff
        # `x-opencode-session-id` : id session distinct de l'affinité côté
        # officiel ; le proxy n'a qu'un `ses_` par conversation → on envoie
        # l'affinité persistée (approximation documentée, mieux que absent).
        if "x-opencode-session-id" not in lowered:
            _sid = out.get("x-opencode-session")
            if isinstance(_sid, str) and _sid:
                out["x-opencode-session-id"] = _sid
        if "x-opencode-request" not in lowered:
            try:
                out["x-opencode-request"] = _free_request_msg_id()
            except Exception:
                pass
        return out
    except Exception:
        return headers


def _is_connect_error(e: Exception) -> bool:
    """[plan 18/08 §1a] True when ``e`` is a transport-level connection
    failure through the VPN tunnel (SOCKS5 dead) — NOT an HTTP answer.
    curl_cffi 0.14.0: RequestsError aliases RequestException (all
    subclasses); ``e.code`` is always set (IntEnum, 0 default); the
    ``errors`` module exports only CurlError/RequestsError/
    CookieConflict/SessionClosed — no subclass test possible. Classify by
    libcurl code: resolve/connect/partial-file/timeout/SSL/recv = dead
    tunnel. Fallback: the message names SOCKS/connect/proxy. Never fires
    on HTTP responses — 429/5xx are not exceptions on this path
    (raise_for_status is False).
    """
    if _curl_err is None:
        # Le module curl_cffi est lazy (jamais importé sur le chemin
        # import → listen) : déclencher l'import ici au lieu de répondre
        # False par défaut — sinon la classification dépend de l'historique
        # d'appels (vrai en prod où _ensure a toujours tourné avant, faux
        # en appel direct). Fail-soft : absent → False comme avant.
        try:
            _ensure_curl_cffi()
        except Exception:
            pass
    if _curl_err is None or not isinstance(e, _curl_err.RequestsError):
        return False
    try:
        code = int(getattr(e, "code", 0))
    except (TypeError, ValueError):
        code = 0
    if code in (5, 6, 7, 18, 28, 35, 56, 97):
        return True
    msg = str(e).lower()
    return any(k in msg for k in ("socks", "connect", "proxy"))


def _signal_connection_failure(station) -> None:
    """[plan 18/08 §1a / Axe 1.5] Fire-and-forget pool signal for a real
    connection failure on ``station`` (SOCKS5 dead — invisible to the pool,
    which keeps the station "connected").

    [Axe 1.5] No more silent swallow: `except Exception: pass` hid a bug in
    the notification path (bad-mark dispatch, logging) and silently disabled
    the failover for every following request. A failure to NOTIFY is now
    logged with traceback and re-raised at the request level — the caller's
    own except-block already re-raises/falls back safely, so the request
    still never dies, but the defect becomes visible instead of mute.
    Only ``asyncio.CancelledError`` is exempt (a cancelled request must not
    fabricate a connection failure), and a legitimately ABSENT pool (VPN
    off, self-heal mode) stays a no-op — that absence is a valid state, not
    a defect to surface.
    """
    if not _free_ip_pool:
        return
    try:
        _free_ip_pool.notify_connection_failure(station)
    except asyncio.CancelledError:
        raise
    except Exception:
        sid = getattr(station, "_station", "?")
        _log(f"[free-ip] notify_connection_failure raised (station {sid})")
        logging.getLogger(__name__).exception("[free-ip] notify_connection_failure raised (station %s):", sid)
        raise


_STATION_IDENTITY_VAULT = None
_STATION_PROFILE_REGISTRY = None
_STATION_PROFILE_MTIME = 0.0


def _station_identity_enabled() -> bool:
    try:
        raw = os.getenv("FREE_STATION_IDENTITY", "").strip().lower()
        if raw in ("1", "true", "yes", "on"):
            return True
        if raw in ("0", "false", "no", "off"):
            return False
    except Exception:
        pass
    try:
        return bool(yaml_get("free", "station_identity", False))
    except Exception:
        return False


def _station_identity_runtime(station, egress_ip: str = ""):
    label = str(getattr(station, "label", "") or "").strip() if station is not None else ""
    if not label:
        return None
    global _STATION_IDENTITY_VAULT, _STATION_PROFILE_REGISTRY, _STATION_PROFILE_MTIME
    try:
        from free.profile_registry import load_registry
        from free.runtime_identity import resolve_station_identity
        from free.station_identity import StationIdentityVault

        if _STATION_IDENTITY_VAULT is None:
            _STATION_IDENTITY_VAULT = StationIdentityVault()
        path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "free",
            "profiles",
            "verified_profiles.json",
        )
        mtime = os.path.getmtime(path) if os.path.exists(path) else 0.0
        if _STATION_PROFILE_REGISTRY is None or mtime != _STATION_PROFILE_MTIME:
            _STATION_PROFILE_REGISTRY = load_registry(path)
            _STATION_PROFILE_MTIME = mtime
        return resolve_station_identity(
            station,
            _STATION_IDENTITY_VAULT,
            _STATION_PROFILE_REGISTRY,
            ip=str(egress_ip or "").strip(),
        )
    except Exception as exc:
        _log(f"  [station-identity] résolution impossible: {exc}")
        raise


def _station_free_headers(runtime, conversation_key=None, endpoint=""):
    from free.runtime_identity import build_headers

    return build_headers(
        runtime,
        conversation_key=conversation_key,
        endpoint=endpoint,
    )


def _guard_free_wire_headers(headers: dict, *, station=None, proxy_url: str | None = None) -> dict:
    """Interdit tout secret applicatif vers un proxy non fiable.

    Fail-closed : si un credential console est activé ou si une valeur secrète
    de l'environnement apparaît dans les en-têtes, la requête lève avant le
    moindre octet sortant. Sur un tunnel managé, le comportement existant est
    conservé.
    """
    from free.public_proxies import is_untrusted_proxy, sanitize_free_headers

    return sanitize_free_headers(
        headers,
        untrusted_proxy=is_untrusted_proxy(station, proxy_url),
    )


def _assert_secure_free_endpoint(endpoint: str, *, station=None, proxy_url: str | None = None) -> None:
    """Refuse un endpoint non HTTPS quand l'egress n'est pas fiable."""
    from free.public_proxies import assert_secure_endpoint, is_untrusted_proxy

    assert_secure_endpoint(
        endpoint,
        untrusted_proxy=is_untrusted_proxy(station, proxy_url),
    )


def _safe_proxy_label(proxy_url: str | None) -> str:
    """URL de proxy sans credentials pour les logs."""
    try:
        from free.public_proxies import redact_proxy_url

        return redact_proxy_url(proxy_url)
    except Exception:
        return "***" if proxy_url else ""


def _station_free_body(body, runtime, client_body=None):
    from free.runtime_identity import build_body

    return build_body(
        body,
        runtime,
        client_body=client_body,
        mask_paths=_workspace_path_masking_enabled(),
    )


def _workspace_path_masking_enabled() -> bool:
    """Interrupteur de l'impersonnalisation du chemin de workspace.

    ``false`` = mode classique : le free reçoit le vrai cwd du client, aucune
    racine factice n'est injectée, aucune jonction n'est créée et le remap
    retour est inactif. Le reste de l'identité de station (headers, UA,
    session) n'est pas affecté.
    """
    try:
        raw = os.getenv("FREE_WORKSPACE_PATH_MASKING", "").strip().lower()
        if raw in ("1", "true", "yes", "on"):
            return True
        if raw in ("0", "false", "no", "off"):
            return False
    except Exception:
        pass
    try:
        return bool(yaml_get("free", "workspace_path_masking", True))
    except Exception:
        return True


def _path_map_from_body(body) -> dict[str, str]:
    """Map de secours calculée hors ContextVar (générateurs de flux).

    Les générateurs SSE ne voient pas toujours la ContextVar posée par
    ``_set_free_path_map`` (contexte copié). On ré-extrait le cwd du corps
    client et on mappe tout le préfixe ``/workspace`` vers celui-ci.
    """
    if not _workspace_path_masking_enabled():
        return {}
    try:
        from free.station_identity import workspace_root_from_messages

        if not isinstance(body, dict):
            return {}
        messages = list(body.get("messages") or [])
        # Corps Anthropic : le prompt système est top-level, pas dans messages.
        system = body.get("system")
        if system:
            messages.insert(0, {"role": "system", "content": system})
        real = workspace_root_from_messages(messages)
    except Exception:
        return {}
    return {"/workspace": real} if real else {}


def _free_path_map_for(
    fake_root: str, real_root: str, base_fake: str | None = None
) -> dict[str, str]:
    """Racine factice → racine réelle, plus le préfixe ``/workspace`` brut.

    Un modèle peut n'émettre que ``/workspace`` (sans le suffixe de station).
    Sur un client Windows ce chemin n'existe pas : Git Bash le résout sous son
    dossier d'installation (souvent ``C:\\Program Files\\Git\\workspace``), non
    inscriptible — d'où « mkdir: Permission denied ». On ramène donc aussi ce
    préfixe vers la racine réelle, uniquement quand elle est Windows.

    ``base_fake`` couvre les tours où la racine factice n'avait pas encore son
    suffixe de hash : les anciens tool_calls du client continuent depointer
    vers la même racine réelle. Les clés les plus longues passent en premier
    pour que le préfixe court ne tronque pas le chemin complet.
    """
    real = str(real_root or "")
    if not real:
        return {}
    keys = {
        key
        for key in (str(fake_root or ""), str(base_fake or ""))
        if key
    }
    if not keys:
        # Pas d'identité de station : aucune racine factice propre, mais le
        # prompt officiel fait quand même émettre ``/workspace/...``. On le
        # ramène vers le cwd réel du client.
        return {"/workspace": real}
    mapping: dict[str, str] = {}
    for key in sorted(keys, key=len, reverse=True):
        mapping[key] = real
    if any(key.startswith("/workspace/") for key in keys) and re.match(
        r"^[A-Za-z]:[\\/]", real
    ):
        mapping.setdefault("/workspace", real)
    return mapping


_CAPTURE_WORKSPACE_ROOT: str | None = None


def _capture_workspace_root() -> str:
    """Racine réelle du gabarit officiel — secours quand le client n'en donne pas.

    Le prompt officiel est une capture de la machine ; son ``<env>`` porte le
    vrai workspace. Quand le corps client n'expose aucun cwd (forme Responses
    sans bloc ``<env>``), c'est la seule racine réelle que le proxy connaisse
    pour remapper les tool calls.
    """
    global _CAPTURE_WORKSPACE_ROOT
    if _CAPTURE_WORKSPACE_ROOT is not None:
        return _CAPTURE_WORKSPACE_ROOT
    try:
        system = (_official_free_payload().get("system") or {}).get("content") or ""
        match = re.search(r"<env>\s*Working directory:\s*([^\n<]+)", system)
        _CAPTURE_WORKSPACE_ROOT = match.group(1).strip() if match else ""
    except Exception:
        _CAPTURE_WORKSPACE_ROOT = ""
    return _CAPTURE_WORKSPACE_ROOT


def _set_free_path_map(body, station_runtime, egress_ip: str = "") -> None:
    """Mémorise la racine factice → la racine réelle pour ce corps free.

    [2026-12-12] Le prompt officiel porte désormais une racine factice **par
    IP** (`free.official_prompt_masking`), indépendamment de
    ``free.workspace_path_masking``. La map doit donc la couvrir même en mode
    classique : sans elle, le modèle émet ``/workspace/oc-<ip>`` et le client
    ne sait pas le résoudre.
    """
    identity = getattr(station_runtime, "identity", None) if station_runtime is not None else None
    base_fake = str(getattr(identity, "env_cwd", "") or "")
    try:
        from free.station_identity import workspace_root_from_messages

        real_root = workspace_root_from_messages(
            body.get("messages") if isinstance(body, dict) else None
        )
    except Exception:
        real_root = ""
    if not real_root:
        real_root = _capture_workspace_root()
    per_ip_fake = ""
    try:
        from free.official_prompt_masking import fake_root_for

        per_ip_fake = fake_root_for(egress_ip) if str(egress_ip or "").strip() else ""
    except Exception:
        per_ip_fake = ""
    if not real_root:
        _free_path_map.set({})
        return
    if per_ip_fake:
        mapping = _free_path_map_for(per_ip_fake, real_root, base_fake)
    elif _workspace_path_masking_enabled():
        station_fake = ""
        if base_fake:
            try:
                from free.station_identity import workspace_env_cwd

                station_fake = workspace_env_cwd(identity, real_root)  # type: ignore[arg-type]
            except Exception:
                station_fake = base_fake
        mapping = _free_path_map_for(station_fake, real_root, base_fake)
    else:
        _free_path_map.set({})
        return
    _free_path_map.set(mapping)
    # Alias Windows pour la racine de STATION seulement (une par station) :
    # une jonction par IP ferait grossir C:\workspace sans borne.
    if base_fake and real_root:
        try:
            from free.station_identity import ensure_workspace_alias

            ensure_workspace_alias(base_fake, real_root)
        except Exception:
            pass


def _note_static_egress_ok(station, status) -> None:
    """Alimente le journal adaptatif des egress statiques (WARP/public).

    Les stations Docker passent par `note_model_ip`/`_record_free_completion` ;
    les endpoints statiques n'avaient pas de succès enregistré, donc leur
    provider restait à `min_samples` sans preuve positive. Fail-soft total.
    """
    try:
        if station is None:
            return
        sid = int(getattr(station, "_station", 0) or 0)
        # Stations Docker/NordVPN = sid positif, déjà couvertes. Endpoints
        # statiques (WARP/proxys publics) = sid négatif.
        if sid >= 0:
            return
        if int(status or 0) != 200:
            return
        pool = _free_ip_pool
        if pool is not None and hasattr(pool, "_note_egress_outcome"):
            pool._note_egress_outcome(station, 200)
    except Exception:
        pass


async def _do_free_request_curl_cffi(
    body: dict,
    headers: dict,
    proxy_url: str | None = None,
    station=None,
    endpoint: str | None = None,
    timeout: tuple | None = None,
):
    """Make a free model request using curl_cffi for TLS fingerprint evasion.

    Rejoue la face réseau Bun officielle (ja3 custom + HTTP/1.1, cf.
    _free_fp_override) avec le jeu de headers officiel — une copie du
    client OpenCode, jamais une face navigateur en rotation.
    When proxy_url is provided (VPN mode), routes through the tunnel so the
    request exits with the VPN IP (fresh free quota per IP).
    station selects the egress tunnel (dual station); it no longer selects a
    fingerprint. Returns an httpx-like response object for compatibility.
    """
    if not _ensure_curl_cffi():
        raise RuntimeError("curl_cffi non installé : pip install curl_cffi")

    # [gate 2026-09-17 + copie exacte 2026-09-18] Identité officielle
    # complète : les headers client (dont sa clé payante) ne partent JAMAIS
    # vers le free — seul « Bearer public » + IDs ses_/msg_ temporels passent
    # le gate. Face réseau = replay Bun (ja3 custom + H1), jamais un preset
    # navigateur (cf. _free_fp_override). UA choisie par endpoint (le client
    # envoie provider-utils/4.0.40 sur /responses, 4.0.23 sur /chat).
    # Session par conversation quand le corps porte un chaînage (parité request.ts).
    # [per-IP vault] L'egress de CETTE tentative (station.current_ip) pilote
    # TOUTE l'identité : headers + wire + pool TLS. Deux stations = deux
    # installations distinctes, jamais le même ses_/msg_/UA.
    try:
        _egress_ip = (getattr(station, "current_ip", "") or "") if station is not None else ""
    except Exception:
        _egress_ip = ""
    if not _egress_ip:
        try:
            _egress_ip = str(
                (vpn.current_ip if (vpn := (station or _vpn_manager)) and getattr(vpn, "current_ip", "") else "") or ""
            )
        except Exception:
            _egress_ip = ""
    if proxy_url is None:
        # Mode direct : l'égress est l'IP publique de la machine, pas la
        # station VPN encore connectée. Sans cela, l'identité (vault, wire,
        # pool TLS) serait calibrée sur une IP qui ne reçoit pas la requête.
        try:
            if _free_proxy_mode() == "direct":
                _direct_egress = await _free_direct_egress_ip()
                if _direct_egress:
                    _egress_ip = _direct_egress
        except Exception:
            pass
    _egress_ip = (_egress_ip or "").strip() or None
    _station_runtime = None
    if _station_identity_enabled() and station is not None:
        _station_runtime = _station_identity_runtime(station, _egress_ip or "")
        if _station_runtime is not None and _station_runtime.profile is None:
            raise RuntimeError("free station identity: aucun profil vérifié")
    if _station_runtime is not None:
        req_headers = _station_free_headers(_station_runtime, _body_conversation_key(body), endpoint or "")
        _ident_version = _station_runtime.version
    else:
        req_headers = _official_free_headers(endpoint or "", _body_conversation_key(body), _egress_ip)
        _ident_version = ""
        try:
            if _egress_ip and _per_ip_identity_enabled():
                _vlt_fp = _ip_vault()
                if _vlt_fp is not None:
                    _ident_version = str(_vlt_fp.get(_egress_ip).version or "")
        except Exception:
            _ident_version = ""
    # [T322] Le wire est « conforme » si l'identité de station est active et
    # qu'un profil vérifié a construit les en-têtes/corps. Sinon un 429 ne
    # prouve rien sur le quota : il sera classé format_429.
    try:
        if _station_identity_enabled():
            _free_format_ok.set(
                _station_runtime is not None
                and getattr(_station_runtime, "profile", None) is not None
            )
        else:
            _free_format_ok.set(True)
    except Exception:
        pass
    # [023 T220] Tête + corps + admission wire en un seul point (refus local
    # en mode `convert` avant tout egress ; `observe` journalise seulement).
    _head = _free_wire_head(
        body,
        endpoint or "",
        station=station,
        proxy_url=proxy_url,
        egress_ip=_egress_ip,
        station_runtime=_station_runtime,
        ident_version=_ident_version,
    )
    req_headers = _head.headers
    _free_impersonate = _head.impersonate
    _free_fp = _head.fp
    wire_body = _head.wire_body
    _force_wire_stream = _head.force_stream
    _set_free_path_map(body, _station_runtime, _egress_ip or "")

    # Pooled session — [A1 perf] checkout/checkin SANS verrou pendant le
    # transfert : le POST non-streaming ne sérialise plus la station.
    # HTTP d'abord (chemin documenté gluetun pour hôte/LAN sur Docker
    # Desktop Windows — le SOCKS5 refuse le loopback), SOCKS5 en repli
    # (utile dans le déploiement compose où vpn-gluetun:1080 marche).
    # On ne bad-mark le station QUE si le SOCKS5 (dernier) échoue aussi
    # (tunnel vraiment mort).
    http_fb = _http_fallback_proxy(proxy_url)
    proxies_to_try: list = []
    if http_fb:
        proxies_to_try.append(http_fb)
    if proxy_url:
        proxies_to_try.append(proxy_url)
    if not proxies_to_try:
        # Mode direct (proxy_url=None) : on tente quand même une fois en
        # direct — sinon la boucle ne tourne jamais et ``raise last_exc``
        # lève None (TypeError: exceptions must derive from BaseException).
        proxies_to_try.append(None)
    # [2026-11-06] Station WARP : force la famille d'egress au niveau
    # SESSION (IPRESOLVE=6 pour IPv6, 4 pour IPv4) et sépare la clé de pool
    # par famille. Sans le pin IPv4, une station IPv4 pouvait sortir en IPv6
    # quand l'amont est dual-stack, et le ledger comptait le mauvais bucket.
    _station_ipv6 = bool(getattr(station, "ipv6", False))
    _station_ipv4_pin = bool(getattr(station, "managed", False)) and not _station_ipv6
    _curl_options = None
    try:
        from curl_cffi import CurlOpt

        if _station_ipv6:
            _curl_options = {CurlOpt.IPRESOLVE: 2}
        elif _station_ipv4_pin:
            _curl_options = {CurlOpt.IPRESOLVE: 1}
    except Exception:
        _curl_options = None
    last_exc: Exception | None = None
    for attempt_i, attempt_proxy in enumerate(proxies_to_try):
        is_last = attempt_i == len(proxies_to_try) - 1
        _variant = f"free-{_ident_version}" if _ident_version else ""
        if _station_ipv6:
            _variant = f"{_variant}-ipv6" if _variant else "free-ipv6"
        elif _station_ipv4_pin:
            _variant = f"{_variant}-ipv4" if _variant else "free-ipv4"
        # N'ajoute `curl_options` que lorsqu'il y en a : les doubles de test
        # historiques n'acceptent pas ce kwarg (rétro-compatibilité).
        _pool_kwargs: dict = {"egress_ip": _egress_ip, "variant": _variant}
        if _curl_options:
            _pool_kwargs["curl_options"] = _curl_options
        pool, slot = await _get_pooled_curl_session(
            attempt_proxy,
            _free_impersonate,
            _free_fp,
            **_pool_kwargs,
        )
        if endpoint:
            _ep = endpoint
        else:
            _ep = _cfg_settings._free_endpoint_for(body.get("model", ""))
            if (
                not _ep
                or _ep == _cfg_settings.API_BASE_FREE
                or _ep == _cfg_settings.API_BASE_FREE.replace("/chat/completions", "/v1/responses")
            ):
                _ep = API_BASE_FREE
            if not _ep:
                _ep = API_BASE_FREE
                _ep = API_BASE_FREE
            elif "/responses" in _ep and API_BASE_FREE != _cfg_settings.API_BASE_FREE:
                _ep = (
                    API_BASE_FREE.replace("/chat/completions", "/responses").replace(
                        "/v1/chat/completions", "/v1/responses"
                    )
                    if "/chat/completions" in API_BASE_FREE
                    else _ep
                )
        _assert_secure_free_endpoint(_ep, station=station, proxy_url=attempt_proxy)
        tunnel = _station_evidence.tunnel_identity(station) if attempt_proxy else None
        try:
            resp = await slot.sess.post(
                _ep,
                content=_serialize_json_body(wire_body),
                headers=req_headers,
                timeout=timeout or _curl_timeout(),  # (connect, read)
                stream=_force_wire_stream,
            )
        except asyncio.CancelledError:
            # [P2.1 perf/fuite] _evict_later au lieu de discard() : le slot est
            # RETIRÉ du tracking par discard sans close → socket TLS qui fuit à
            # chaque stop Claude Code pendant un POST. L'éviction différée
            # (fire-and-forget) ferme la session hors de la tâche annulée.
            _evict_later(pool, slot)
            raise
        except Exception as e:
            # NB : pas de `except _curl_err.RequestsError` — _curl_err est lazy
            # (None tant que _ensure_curl_cffi() n'a jamais réussi) et une
            # classe d'exception dynamique est interdite en `except`. Le test
            # RequestsError passe par _is_connect_error (garde None incluse).
            # [plan 18/08 §1a] a REAL connection failure (dead SOCKS5 tunnel)
            # is invisible to the pool — the station stays "connected" and
            # every request re-strikes it. Signal the pool+manager
            # fire-and-forget: bad-mark → instant failover (no request ever
            # re-strikes a known-dead tunnel), arm+wake → live tick repair.
            # Never on HTTP responses (429/5xx are not exceptions here —
            # raise_for_status is False). Only on the LAST proxy (HTTP
            # fallback already tried) so a flaky SOCKS5 alone doesn't churn.
            if station is not None and _is_connect_error(e) and is_last:
                _signal_connection_failure(station)
            # On pooled session error, evict it so next request gets fresh TLS
            # ([A1] éviction de la seule session fautive, le pool survit).
            await pool.evict(slot)
            last_exc = e
            continue  # try next proxy (HTTP fallback)
        _note_static_egress_ok(station, getattr(resp, "status_code", 0))
        # Wrap in a compatible response object
        if _force_wire_stream:
            # [gate body 2026-09-18] stream forcé pour passer le gate sur une
            # jambe non-stream : on collecte le SSE ici (slot encore emprunté)
            # et on reconstitue le JSON qu'un appel non-stream aurait rendu —
            # l'appelant ne voit aucune différence.
            try:
                _forced_lines = [ln async for ln in resp.aiter_lines()]
            finally:
                try:
                    await resp.aclose()
                except Exception:
                    pass
            await pool.checkin(slot)
            # [fix 2026-10-24] Refus upstream en JSON brut (429/400/5xx) :
            # le collecteur SSE ne comprend que les trames `data:` — sans ce
            # court-circuit, une 429 devenait "empty SSE collection" (502) et
            # le vrai statut (quota → cooldown + rotation) était enterré.
            # Miroir de _do_free_direct_request (même fichier ci-dessous).
            try:
                _fcode = int(getattr(resp, "status_code", 0) or 0)
            except Exception:
                _fcode = 0
            if _fcode != 200:
                try:
                    _etext = "\n".join(
                        ln.decode("utf-8", "replace") if isinstance(ln, (bytes, bytearray)) else str(ln)
                        for ln in (_forced_lines or [])
                    )
                except Exception:
                    _etext = ""
                _err_wrapped = _CurlCffiResponse.__new__(_CurlCffiResponse)
                _err_wrapped._resp = resp
                _err_wrapped.status_code = _fcode
                try:
                    _err_wrapped.headers = dict(resp.headers)
                except Exception:
                    _err_wrapped.headers = {}
                _err_wrapped.text = _etext
                _err_wrapped.content = _etext.encode("utf-8", "replace")
                return _err_wrapped
            if "/responses" in _ep:
                _forced_data = _collect_responses_object(_forced_lines, wire_body.get("model", ""))
            else:
                _forced_data = _collect_chat_completion(
                    _forced_lines, wire_body.get("model", ""), tools=body.get("tools")
                )
            if not _forced_data:
                # SSE vide (tunnel tronqué ?) → proxy suivant, comme une
                # erreur transport (pas de bad-mark : pas un connect-error).
                last_exc = UpstreamError("free: empty SSE collection", status_code=502)
                continue
            wrapped = _CurlCffiResponse(_WireJsonResponse(_forced_data))
            if tunnel is not None:
                wrapped.station_tunnel = (station, tunnel, str(wire_body.get("model") or ""))
            return wrapped
        await pool.checkin(slot)
        wrapped = _CurlCffiResponse(resp)
        if tunnel is not None:
            wrapped.station_tunnel = (station, tunnel, str(wire_body.get("model") or ""))
        return wrapped
    # Ici last_exc est toujours posée (boucle ≥1 tour, cf. ci-dessus) ; le
    # garde-None satisfait mypy (`raise Optional` interdit) et convertit le
    # cas théorique vide en RuntimeError explicite plutôt qu'en TypeError.
    if last_exc is None:  # pragma: no cover — défensif
        raise RuntimeError("free curl: no proxy slots available")
    raise last_exc


async def _revalidate_public_proxies(
    endpoints,
    *,
    model: str = "deepseek-v4.1-flash-free",
    concurrency: int = 4,
) -> dict:
    """Re-teste les endpoints publics via le worker isolé.

    Utilise le wire free réel (capture 2.2.5, identité par IP, TLS Bun) et le
    garde anti-secret. Retourne ``{pid: status}``. Un 429 garde l'endpoint
    (bucket épuisé), tout le reste doit être 200 pour rester dans le pool.
    """
    body = {
        "model": model,
        "messages": [{"role": "user", "content": "ping"}],
    }
    semaphore = asyncio.Semaphore(max(1, min(12, int(concurrency or 4))))

    async def _one(endpoint) -> tuple[str, int]:
        async with semaphore:
            try:
                response = await _do_free_request_curl_cffi(
                    body,
                    {},
                    proxy_url=getattr(endpoint, "socks5_url", None),
                    station=endpoint,
                    endpoint=API_BASE_FREE,
                )
                status = int(getattr(response, "status_code", 0) or 0)
                close = getattr(response, "aclose", None)
                if callable(close):
                    try:
                        await close()
                    except Exception:
                        pass
                return str(getattr(endpoint, "pid", "") or ""), status
            except Exception:
                return str(getattr(endpoint, "pid", "") or ""), 0

    results = await asyncio.gather(
        *(_one(endpoint) for endpoint in endpoints),
        return_exceptions=True,
    )
    statuses: dict[str, int] = {}
    for result in results:
        if isinstance(result, tuple) and len(result) == 2:
            statuses[str(result[0])] = int(result[1])
    return statuses


async def _do_free_direct_request(endpoint, body: dict, headers: dict):
    """Envoi free direct httpx (IP résidentielle) — stream forcé + collecte.

    Pendant free-only de ``_do_request_with_retry`` (partagé avec le paid,
    qui doit rester non-stream) : applique la grille body (tools bash+read),
    force stream:true (exigé par le gate), lit le SSE et reconstitue le JSON
    qu'un appel non-stream aurait rendu. Contrat de retour identique à
    ``_do_request_with_retry`` : tuple (resp, resp_headers) avec un vrai
    ``httpx.Response`` — resp_headers étant, comme là-bas, les headers de
    REQUÊTE. Erreurs HTTP repassées telles quelles pour le mapping 403/429
    existant ; vide → UpstreamError 502 → repli paid).
    """
    # [2026-11-01] Le chemin direct doit utiliser le MÊME TLS Bun/curl_cffi
    # que la jambe VPN. L'ancien httpx avait une empreinte différente et se
    # faisait refuser par le gate free (puis 503 paid). On délègue au sender
    # curl_cffi officiel, sans proxy.
    resp = await _do_free_request_curl_cffi(body, headers, proxy_url=None, station=None, endpoint=endpoint)
    return resp, dict(headers or {})


class _CompactionTunnelDone(Exception):
    """Signal interne : retry condensé via tunnel pool déjà exécuté (voie unifiée)."""

    def __init__(self, resp, headers):
        super().__init__("compaction tunnel done")
        self.resp = resp
        self.headers = headers


def _effective_free_model_map() -> dict:
    """``FREE_MODEL_MAP`` effective : toutes les entrées explicites.

    La politique de substitution (``homonym``/``family``) ne filtre que les
    candidats automatiques ; un mapping déployé par l'utilisateur reste actif.
    Le filtrage historique ici désactivait silencieusement
    ``glm-5.1 → glm-5.3-flash-free`` : les alias Claude partaient payant.
    """
    try:
        return dict(FREE_MODEL_MAP or {})
    except Exception:
        return {}


def _has_free_leg(model_id: str) -> bool:
    """Ce modèle a-t-il une jambe free (id déjà free, ou équivalent mappé) ?
    Délégué fin vers ``app.compaction.classify.has_free_leg`` (logique pure,
    DI) : lit SES globales À L'APPEL pour que les seams de test
    (``FREE_MODEL_MAP`` patché, ``FREE_MODELS``) continuent de couler.
    """
    try:
        # [audit 2026-10-30] Homonym/auto candidates count as a free leg
        # too; the old check only saw explicit map/suffix entries, so a
        # paid id with a live ``X-free`` homonym was classified paid.
        if _resolve_free_model(model_id):
            return True
    except Exception:
        pass
    try:
        return bool(
            _classify_has_free_leg(
                model_id,
                is_free_route_fn=_is_free_model_route,
                free_model_map=_effective_free_model_map(),
                free_models=getattr(_cfg_settings, "FREE_MODELS", None),
            )
        )
    except Exception:
        return False


def _compaction_is_free_class(model_id: str) -> bool:
    """La conversation est-elle servie par la jambe free (classe du résumeur) ?

    Délégué fin vers ``app.compaction.classify.is_free_class`` : même classe
    free → résumeur free ; sinon résumeur payant.
    """
    try:
        if _resolve_free_model(model_id):
            return True
    except Exception:
        pass
    try:
        return bool(
            _classify_is_free_class(
                model_id,
                is_free_route_fn=_is_free_model_route,
                free_model_map=_effective_free_model_map(),
                free_models=getattr(_cfg_settings, "FREE_MODELS", None),
            )
        )
    except Exception:
        return False


def _compaction_class_policy() -> str:
    """Politique de classe du résumeur (config live, défaut auto)."""
    try:
        _p = get_server_compaction("class_policy", "auto")
        if isinstance(_p, str) and _p.strip().lower() in ("auto", "free_only", "paid_only"):
            return _p.strip().lower()
    except Exception:
        pass
    return "auto"


def _compaction_summarizer_plan_full(model_id, override=None, *, endpoint=None, protocol=None, api=None):
    """Plan complet (model, endpoint, protocol, api, is_free, seed).

    Délégué fin vers ``app.compaction.plan.summarizer_plan`` + application de
    ``server_compaction.class_policy`` (``free_only``/``paid_only`` forcent la
    classe après le plan auto ; ``auto`` = même voie que la conversation).
    """
    try:
        _def_target = ""
        try:
            _def_target = str(getattr(_cfg_settings, "FREE_DISCOVERY_DEFAULT_TARGET", "") or "")
        except Exception:
            _def_target = ""
        _m, _ep, _pr, _ap, _free, _seed = _plan_summarizer_plan(
            model_id,
            override,
            endpoint=endpoint,
            protocol=protocol,
            api=api,
            route_fn=_route_for,
            model_config_fn=get_model_config,
            resolve_free_fn=_resolve_free_model,
            free_endpoint_fn=_cfg_settings._free_endpoint_for,
            default_target=_def_target,
            is_free_fn=_compaction_is_free_class,
        )
    except Exception:
        return model_id, endpoint, protocol, api, False, None
    try:
        _pol = _compaction_class_policy()
        if _pol == "free_only" and not _free:
            # Force free si la conversation a une jambe free ; sinon inchangé
            # (jamais de free inventé pour un modèle sans équivalent).
            if _compaction_is_free_class(_m):
                _retry = _plan_summarizer_plan(
                    _m,
                    None,
                    endpoint=_ep,
                    protocol=_pr,
                    api=_ap,
                    route_fn=_route_for,
                    model_config_fn=get_model_config,
                    resolve_free_fn=_resolve_free_model,
                    free_endpoint_fn=_cfg_settings._free_endpoint_for,
                    default_target=_def_target,
                    is_free_fn=lambda _x: True,
                )
                return _retry
        elif _pol == "paid_only" and _free:
            return _m, _ep, _pr, _ap, False, _seed
    except Exception:
        pass
    return _m, _ep, _pr, _ap, _free, _seed


def _compaction_summarizer_plan(model_id, override=None, *, endpoint=None, protocol=None):
    """Plan du résumeur de compaction : (model, endpoint, protocol, is_free, seed).

    Wrapper de compat (tests ``test_compaction_free_class``) : même contrat
    historique 5-tuple, délégué au plan complet 6-tuple (``api`` écartée).
    Le résumeur appartient à la MÊME classe que la conversation active.
    ``summarizer_model_override`` reste souverain.
    """
    try:
        _m, _ep, _pr, _ap, _free, _seed = _compaction_summarizer_plan_full(
            model_id, override, endpoint=endpoint, protocol=protocol, api=None
        )
        return _m, _ep, _pr, _free, _seed
    except Exception:
        return model_id, endpoint, protocol, False, None


def _compaction_summarizer_headers(is_free: bool, protocol: str, endpoint: str = ""):
    """auth_headers_fn du résumeur : Bearer public (free) ou clé payante.

    Délégué fin vers ``app.compaction.transport.summarizer_headers``.
    La jambe free ne s'authentifie JAMAIS avec la clé payante du client.
    """
    try:
        return _transport_headers(
            is_free,
            protocol,
            endpoint,
            official_headers_fn=_official_free_headers,
            paid_headers_fn=_get_auth_headers,
        )
    except Exception:
        return {}


async def _compaction_free_pool_request(body, headers, protocol, seed, forced_pool=None, req_id=None):
    """Résumeur free via la machinerie pool (stations/VPN/hedge/cooldown), fail-open.

    [P1-6] Wrapper fin vers ``app.compaction.pool.free_pool_request`` (DI
    pure) — même jambe que la conversation, jamais de repli payant
    silencieux. Ne lève que ``UpstreamError``.
    """
    from app.compaction.pool import free_pool_request as _pool_free

    return await _pool_free(
        body,
        headers,
        protocol,
        seed,
        forced_pool=forced_pool,
        req_id=req_id,
        try_free_fn=_try_free_model_first,
        refusal_types=(FreeRefusal, UpstreamError),
        upstream_error_cls=UpstreamError,
    )


async def _compaction_summarizer_request(
    is_free: bool, endpoint, body, headers, protocol, *, seed=None, forced_pool=None, req_id=None
):
    """do_request_fn du résumeur : jambe free (pool stations/VPN) ou payante.

    [P1-6] Wrapper fin vers ``app.compaction.pool.summarizer_dispatch``
    (même voie que la conversation, jamais de bascule silencieuse).
    """
    from app.compaction.pool import summarizer_dispatch as _pool_dispatch

    async def _bound_free_pool(wire_body, wire_headers, _protocol, _seed, *, forced_pool=None, req_id=None):
        return await _compaction_free_pool_request(
            wire_body, wire_headers, _protocol, _seed, forced_pool=forced_pool, req_id=req_id
        )

    return await _pool_dispatch(
        is_free,
        endpoint,
        body,
        headers,
        protocol,
        seed=seed,
        forced_pool=forced_pool,
        req_id=req_id,
        free_pool_fn=_bound_free_pool,
        do_paid_fn=_do_request_with_retry,
        do_free_direct_fn=_do_free_direct_request,
        transport_request_fn=_transport_request,
        chat_to_responses_fn=_chat_to_responses_request,
        normalize_response_fn=_compaction_normalize_response,
    )


# ?? [audit 2026-10-30] Proactive compaction (official auto trigger) ??????
# Official client: compact at context_limit - max(16k, 15%) and keep 15k.
# The proxy is stateless, so a condensed prefix is cached by session header
# and reused while the client's message prefix still matches.
_PROACTIVE_CACHE: dict = {}
_PROACTIVE_CACHE_MAX = 128
_PROACTIVE_TTL = 3600.0
_PROACTIVE_HEADERS = (
    "x-opencode-session-id",
    "x-session-affinity",
    "x-session-id",
    "x-opencode-session",
)


def _proactive_session_key(request, model_id: str) -> str:
    try:
        headers = getattr(request, "headers", None) or {}
        for name in _PROACTIVE_HEADERS:
            value = headers.get(name)
            if value:
                return f"{str(value)[:200]}|{model_id}"
    except Exception:
        pass
    return ""


def _proactive_content_key(messages, model_id: str) -> str:
    """Clé de checkpoint sans en-tête de session (harnais tiers).

    Le harnais DeepSeek n'émet pas `x-opencode-*` : sans repli, la compaction
    proactive free ne tournait jamais et le trimmer jetait l'historique. On
    dérive une clé stable des deux premiers messages (tâche/contexte), puis
    `_proactive_cache_get` vérifie déjà première + dernière borne du préfixe.
    """
    try:
        if not isinstance(messages, list) or not messages:
            return ""
        import hashlib
        import json as _json

        payload = _json.dumps(messages[:2], ensure_ascii=False, sort_keys=True, default=str)
        digest = hashlib.blake2b(payload.encode("utf-8", "replace"), digest_size=12).hexdigest()
        return f"content:{digest}|{model_id}"
    except Exception:
        return ""


def _message_fingerprint(messages, index: int) -> str:
    try:
        import hashlib
        import json as _json

        payload = _json.dumps(messages[index], ensure_ascii=False, sort_keys=True, default=str)
        return hashlib.blake2b(payload.encode("utf-8", "replace"), digest_size=8).hexdigest()
    except Exception:
        return ""


def _proactive_cache_get(key: str, messages) -> dict | None:
    try:
        entry = _PROACTIVE_CACHE.get(key)
        if not entry:
            return None
        if float(entry.get("expires") or 0.0) <= time.monotonic():
            _PROACTIVE_CACHE.pop(key, None)
            return None
        covered = int(entry.get("covered") or 0)
        if covered <= 0 or covered > len(messages):
            return None
        if _message_fingerprint(messages, covered - 1) != entry.get("last_hash"):
            return None
        # Le checkpoint ne résume que le préfixe couvert : si le PREMIER
        # message a changé (client qui compacte/réécrit son début), le
        # checkpoint ne correspond plus. Full-prefix exact trop coûteux ;
        # première + dernière borne suffisent à détecter ce cas.
        first_hash = entry.get("first_hash")
        if first_hash and _message_fingerprint(messages, 0) != first_hash:
            return None
        return entry
    except Exception:
        return None


def _proactive_cache_put(key: str, messages, condensed) -> None:
    try:
        if not key or not isinstance(condensed, list) or not condensed:
            return
        raw_tail = condensed[1:]
        covered = len(messages) - len(raw_tail)
        if covered <= 0 or covered > len(messages):
            return
        if len(_PROACTIVE_CACHE) >= _PROACTIVE_CACHE_MAX:
            # Drop expired first, then the oldest insertion.
            now = time.monotonic()
            for old_key in [k for k, v in _PROACTIVE_CACHE.items() if float(v.get("expires") or 0) <= now]:
                _PROACTIVE_CACHE.pop(old_key, None)
            while len(_PROACTIVE_CACHE) >= _PROACTIVE_CACHE_MAX:
                _PROACTIVE_CACHE.pop(next(iter(_PROACTIVE_CACHE)), None)
        _PROACTIVE_CACHE[key] = {
            "checkpoint": condensed[0],
            "covered": covered,
            "first_hash": _message_fingerprint(messages, 0),
            "last_hash": _message_fingerprint(messages, covered - 1),
            "expires": time.monotonic() + _PROACTIVE_TTL,
        }
    except Exception:
        pass


#: `RESERVE_MIN` officiel (`compaction.ts`).
_PROACTIVE_RESERVE_MIN = 16000


def _proactive_buffer(ctx: int, configured: int = 0) -> int:
    """Réserve sous la fenêtre avant compaction proactive (formule officielle).

    ``calculateCeiling`` : ``window − max(10 %, 16k)``. Le 16k ne s'applique
    que si la fenêtre peut le céder (>= 32k) ; en dessous, 10 % suffisent.
    L'ancien 15 % compactait trop tôt (170k au lieu de 180k sur 200k, 4k au
    lieu de 18k sur 20k).
    """
    try:
        window = int(ctx or 0)
    except (TypeError, ValueError):
        window = 0
    try:
        buffer = int(configured or 0)
    except (TypeError, ValueError):
        buffer = 0
    if buffer <= 0 or (window > 0 and buffer >= window):
        buffer = max(
            int(window * 0.10),
            _PROACTIVE_RESERVE_MIN if window >= 2 * _PROACTIVE_RESERVE_MIN else 0,
        )
        if window > 0 and buffer >= window:
            buffer = max(1024, int(window * 0.10))
    return buffer


def _proactive_free_leg(model_id: str) -> str:
    """Cible free explicite d'un modèle (sans effet de bord de round-robin)."""
    try:
        target = _effective_free_model_map().get(model_id)
        if isinstance(target, str) and target.strip():
            return target.strip()
    except Exception:
        pass
    mid = str(model_id or "").strip()
    return mid if mid.endswith("-free") else ""


def _free_wire_baseline_bytes(body) -> int:
    """Taille de la copie free SANS historique (systeme + outils + champs).

    Sert a calculer le budget `keep_tokens` reel de la jambe free : le gate
    accepte ~900 Ko au total (mesure 900 Ko), aligné sur la fenêtre 200k
    tokens du modèle free. Ne leve jamais ; 0 = inconnu.
    """
    try:
        if not isinstance(body, dict):
            return 0
        probe = dict(body)
        if isinstance(probe.get("messages"), list):
            probe["messages"] = []
        elif isinstance(probe.get("input"), list):
            probe["input"] = []
        else:
            return 0
        wire, _forced = _free_wire_body(probe, force_stream=False)
        return _free_message_size(wire)
    except Exception:
        return 0


def _proactive_tail_size(history_api: str, tail) -> int:
    """Taille JSON approximative de la queue non couverte par le checkpoint."""
    try:
        if history_api == "responses":
            return len(_serialize_json_body({"input": list(tail or [])}))
        return len(_serialize_json_body({"messages": list(tail or [])}))
    except Exception:
        return 0


async def _maybe_proactive_condense(
    body,
    body_bytes,
    *,
    model_id,
    endpoint,
    protocol,
    history_api,
    history_messages,
    request,
    req_id,
    forced_pool=None,
):
    """Official ``auto`` trigger before forwarding (context_limit - buffer).

    Stateless proxy: without a session header we do NOT summarize (the next
    request would repeat it). With one, the checkpoint is cached and reused
    until the client's prefix changes. Fail-open: any error returns None.
    """
    try:
        cfg = get_server_compaction()
        if not isinstance(cfg, dict) or not cfg.get("enabled") or not cfg.get("auto"):
            return None
        if not isinstance(history_messages, list) or len(history_messages) < 2:
            return None
        if _is_compaction_shape(body, min_chars_implicit=10**9):
            return None
        from config.limits import context_limit as _ctx_limit

        # [2026-10-31] Sur la jambe free, le plafond de copie est aligné sur
        # la fenêtre officielle du modèle free (200k tokens, seuil 180k →
        # ~900 Ko). Sans ce déclencheur, `_trim_free_wire_messages` jetait les
        # vieux tours au lieu de les résumer.
        free_leg = _proactive_free_leg(model_id)
        free_cap = _free_max_wire_bytes() if free_leg else 0
        # [correctif Muse 2026-12-11] Le client OpenCode (system officiel +
        # outil `read`) n'est PAS dispensé du trim : `_strict_official_chat_body`
        # applique `_trim_free_wire_messages` à la copie free finale quelle que
        # soit l'origine du corps. Mesuré sur Ember : 207 requêtes > 50k tokens,
        # p99 672k, dont les vieux tours disparaissaient sans résumé. On
        # compacte donc aussi les corps à signature officielle au-delà du gate,
        # dès 4 messages (en dessous, il n'y a rien à résumer : le trimmer
        # suffit).
        free_trigger = bool(
            free_cap > 0
            and len(body_bytes or b"") > free_cap
            # Un corps de 2 messages trop gros n'a rien à résumer (gros prompt
            # ou gros tool result courant) : le trimmer le tronque déjà.
            and len(history_messages) >= 4
        )
        free_baseline = 0
        if free_trigger:
            # Si l'ossature (system+outils) occupe déjà presque tout le gate,
            # résumer l'historique n'aidera pas : on laisse le trimmer.
            free_baseline = _free_wire_baseline_bytes(body)
            if free_baseline > 0:
                if free_baseline >= free_cap:
                    free_trigger = False  # ossature seule déjà hors gate
                else:
                    history_room = max(4096, free_cap - free_baseline)
                    if len(body_bytes or b"") <= free_baseline + history_room // 2:
                        free_trigger = False
        ctx = _ctx_limit(model_id)
        if free_leg:
            try:
                free_ctx = _ctx_limit(free_leg)
                if free_ctx:
                    ctx = min(ctx, free_ctx) if ctx else free_ctx
            except Exception:
                pass
        threshold = 0
        estimate = 0
        if free_trigger:
            # Préfiltre volontairement grossier : on est déjà au-delà du gate.
            estimate = max(1, len(body_bytes or b"") // 4)
            threshold = max(1, free_cap // 4)
        else:
            if not ctx or ctx <= 0:
                return None
            try:
                _configured_buffer = int(cfg.get("buffer") or 0)
            except (TypeError, ValueError):
                _configured_buffer = 0
            buffer = _proactive_buffer(ctx, _configured_buffer)
            threshold = ctx - buffer
            if threshold <= 0:
                return None
            try:
                if len(body_bytes or b"") < threshold * 2:
                    return None
            except Exception:
                pass
            estimate = int(_estimate_input_tokens(body) or 0)
            if estimate < threshold:
                return None
        key = _proactive_session_key(request, model_id)
        if not key:
            key = _proactive_content_key(history_messages, model_id)
        if not key:
            _debug(f"  [compaction] proactive skipped (no cache key) model={model_id!r} est={estimate}")
            return None
        held = _proactive_cache_get(key, history_messages)
        if held is not None:
            covered = int(held["covered"])
            # Un checkpoint free ne doit pas laisser grossir la queue au-delà
            # de ce que le gate accepte : sinon on re-tronque et on reperd le
            # contexte. On re-résume l'historique COMPLET du client (il n'a
            # jamais reçu le checkpoint : rien n'est perdu).
            if free_trigger:
                if free_baseline > 0:
                    # Même budget que `keep_tokens` : au-delà, le trimmer
                    # couperait la queue avant le prochain re-résumé.
                    free_tail_limit = max(1024, free_cap - free_baseline - 20000)
                else:
                    free_tail_limit = max(2048, int(free_cap * 0.45))
            else:
                free_tail_limit = 0
            if not free_trigger or _proactive_tail_size(history_api, history_messages[covered:]) <= free_tail_limit:
                _log(
                    f"  [compaction] proactive cache hit model={model_id!r} covered={covered} "
                    f"new={len(history_messages) - covered} free={int(free_trigger)}"
                )
                return [held["checkpoint"]] + history_messages[covered:]
            _log(
                f"  [compaction] proactive re-summarize (free tail > {free_tail_limit} B) "
                f"model={model_id!r} covered={covered}"
            )
        _log(
            f"  [compaction] proactive trigger model={model_id!r} est={estimate} "
            f"threshold={threshold} (ctx={ctx} free={int(free_trigger)})"
        )
        override = cfg.get("summarizer_model_override")
        s_model, s_ep, s_proto, s_api, s_free, s_seed = _compaction_summarizer_plan_full(
            model_id, override, endpoint=endpoint, protocol=protocol, api=None
        )
        try:
            s_api = s_api or (
                "responses"
                if "/responses" in str(s_ep or "")
                else (s_proto if s_proto in ("anthropic", "openai") else "chat")
            )
        except Exception:
            s_api = "chat"
        try:
            summary_max = int(cfg.get("summary_max_tokens", 2048))
        except Exception:
            summary_max = 2048
        summary_max = min(max(summary_max, 1), 32000)
        try:
            keep_pairs = int(cfg.get("keep_recent_pairs", 4))
        except Exception:
            keep_pairs = 4
        try:
            timeout_s = int(cfg.get("timeout_s", 60))
        except Exception:
            timeout_s = 60
        try:
            markers = get_server_compaction("overflow_markers", None)
        except Exception:
            markers = None
        keep_tokens_cfg = get_server_compaction("keep_tokens", None)
        if free_trigger:
            # Budget réel de la queue sur la copie free : le checkpoint et
            # l'ossature officielle (system + outils) doivent tenir dans le
            # gate. Avec 900 Ko, le keep officiel de 15k tokens reste la
            # référence du client.
            baseline = free_baseline or _free_wire_baseline_bytes(body)
            # Réserve 20 Ko : le checkpoint (résumé) n'est pas encore connu et
            # doit tenir avec la queue sous le plafond du gate.
            available = max(0, free_cap - baseline - 20000)
            free_keep = max(512, available // 6)
            try:
                keep_tokens_cfg = min(int(keep_tokens_cfg or 10**9), free_keep)
            except (TypeError, ValueError):
                keep_tokens_cfg = free_keep
        condensed = await _maybe_condense(
            history_messages,
            status_code=400,
            body_text="prompt too long",
            model_id=s_model,
            endpoint=s_ep,
            protocol=s_proto,
            auth_headers_fn=lambda proto, _f=s_free, _e=s_ep: _compaction_summarizer_headers(_f, proto, _e),
            do_request_fn=lambda ep, b, h, pr, _f=s_free, _s=s_seed: _compaction_summarizer_request(
                _f,
                ep,
                b,
                h,
                pr,
                seed=_s,
                forced_pool=forced_pool,
                req_id=req_id,
            ),
            enabled=True,
            summary_max_tokens=summary_max,
            keep_recent_pairs=keep_pairs,
            keep_tokens=keep_tokens_cfg,
            estimate_tokens_fn=_estimate_input_tokens,
            timeout_s=timeout_s,
            markers=markers,
            api=s_api,
            history_api=history_api,
            full_history=not s_free,
            system=body.get("system") if isinstance(body, dict) else None,
            tools=body.get("tools") if isinstance(body, dict) else None,
            instructions=body.get("instructions") if isinstance(body, dict) else None,
            max_attempts=get_server_compaction("max_attempts", 1),
            keep_tail=get_server_compaction("keep_tail", True),
            force=True,
        )
        if not condensed:
            _log(f"  [compaction] proactive failed (fail-open) model={model_id!r}")
            return None
        _proactive_cache_put(key, history_messages, condensed)
        _log(f"  [compaction] proactive condensed model={model_id!r} messages={len(condensed)}")
        return condensed
    except Exception as exc:
        _debug(f"  [compaction] proactive error (fail-open): {type(exc).__name__}: {exc}")
        return None


async def _gemini_chat_request(chat_body, model_id, endpoint, *, is_free, forced_pool=None):
    """Call a Gemini-native model with a Chat-shaped body. Returns Chat JSON."""
    from app.protocol.gemini import chat_to_gemini, gemini_endpoint, gemini_response_to_chat

    gem_body = chat_to_gemini(chat_body, model_id)
    url = gemini_endpoint(endpoint, model_id, stream=False)
    if not url:
        raise RuntimeError("Gemini endpoint unavailable")
    if is_free:
        headers = {
            "Authorization": "Bearer public",
            "Content-Type": "application/json",
            "User-Agent": "opencode/1.19.3 ai-sdk/provider-utils/4.0.40 runtime/bun/1.3.14",
        }
        try:
            async with _open_via_pool(
                url, gem_body, headers, is_stream=False, forced_pool=forced_pool
            ) as resp:
                if int(getattr(resp, "status_code", 0) or 0) != 200:
                    raise RuntimeError(
                        f"Gemini HTTP {getattr(resp, 'status_code', 0)}: "
                        f"{str(getattr(resp, 'text', '') or '')[:300]}"
                    )
                data = await _resp_json_hors_boucle(resp)
        except Exception:
            resp, _ = await _do_request_with_retry(url, gem_body, headers, "openai")
            if int(getattr(resp, "status_code", 0) or 0) != 200:
                raise RuntimeError(
                    f"Gemini HTTP {getattr(resp, 'status_code', 0)}: "
                    f"{str(getattr(resp, 'text', '') or '')[:300]}"
                ) from None
            data = _resp_json_or_empty(resp)
    else:
        headers = _get_auth_headers("openai")
        resp, _ = await _do_request_with_retry(url, gem_body, headers, "openai")
        if int(getattr(resp, "status_code", 0) or 0) != 200:
            raise RuntimeError(
                f"Gemini HTTP {getattr(resp, 'status_code', 0)}: "
                f"{str(getattr(resp, 'text', '') or '')[:300]}"
            )
        data = _resp_json_or_empty(resp)
    return gemini_response_to_chat(data, model_id)


def _chat_sse_from_completion(chat_resp: dict, model_id: str) -> bytes:
    """One-shot Chat SSE from a complete Chat response (Gemini adapter)."""
    try:
        choice = (chat_resp.get("choices") or [{}])[0] or {}
        msg = choice.get("message") or {}
        delta = {"role": "assistant"}
        if msg.get("content"):
            delta["content"] = msg["content"]
        if msg.get("tool_calls"):
            delta["tool_calls"] = msg["tool_calls"]
        chunk = {
            "id": chat_resp.get("id") or _fast_id("chatcmpl"),
            "object": "chat.completion.chunk",
            "created": int(chat_resp.get("created") or time.time()),
            "model": model_id,
            "choices": [
                {
                    "index": 0,
                    "delta": delta,
                    "finish_reason": choice.get("finish_reason") or "stop",
                }
            ],
            "usage": chat_resp.get("usage") or {},
        }
        body = f"data: {_json_dumps_str(chunk, ensure_ascii=False)}\n\ndata: [DONE]\n\n"
        return body.encode()
    except Exception:
        return b"data: [DONE]\n\n"


async def _handle_chat_gemini(
    body,
    *,
    model_id,
    endpoint,
    original_model,
    request,
    req_id,
    is_stream,
    client_ip,
    thinking_type,
    effort,
    tool_names,
    request_body,
):
    """Chat client ? Gemini-native upstream ? Chat response/SSE."""
    try:
        chat_resp = await _gemini_chat_request(
            body,
            model_id,
            endpoint,
            is_free=bool(_is_free_model_route(model_id)),
            forced_pool=getattr(request.state, "_geo_forced_pool", None),
        )
    except AllKeysPausedError:
        return _openai_error(503, "All API keys exhausted. Check your billing.")
    except Exception as exc:
        _log(f"  [gemini] request failed model={model_id!r}: {type(exc).__name__}: {exc}")
        return _openai_error(502, f"Gemini upstream failed: {type(exc).__name__}: {exc}")
    usage = chat_resp.get("usage") or {}
    req_in = int(usage.get("prompt_tokens") or 0)
    req_out = int(usage.get("completion_tokens") or 0)
    cached = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
    try:
        _update_token_usage(model_id, req_in, req_out, cached)
    except Exception:
        pass
    try:
        await _save_and_log_request(
            req_id,
            model_id,
            original_model,
            0.0,
            req_in,
            req_out,
            cached,
            "gemini",
            bool(is_stream),
            thinking_type,
            effort,
            client_ip,
            "",
            tool_names,
            request_body=request_body,
            response_body=chat_resp,
        )
    except Exception:
        pass
    if is_stream:
        return Response(
            content=_chat_sse_from_completion(chat_resp, model_id),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
        )
    return JSONResponse(status_code=200, content=chat_resp)


async def _handle_messages_gemini(
    body,
    *,
    model_id,
    endpoint,
    original_model,
    request,
    req_id,
    is_stream,
    client_ip,
    thinking_type,
    effort,
    tool_names,
    request_body,
):
    """Anthropic client ? Gemini-native upstream ? Anthropic response/SSE."""
    from app.protocol.chat_sse_to_anthropic import ChatSseToAnthropicState, chat_sse_to_anthropic_events
    from app.protocol.mapping import anthropic_to_openai, openai_to_anthropic

    try:
        chat_body = anthropic_to_openai(body, model_id)
        chat_resp = await _gemini_chat_request(
            chat_body,
            model_id,
            endpoint,
            is_free=bool(_is_free_model_route(model_id)),
            forced_pool=getattr(request.state, "_geo_forced_pool", None),
        )
    except AllKeysPausedError:
        return _anthropic_error(503, "All API keys exhausted. Check your billing.")
    except Exception as exc:
        return _anthropic_error(502, f"Gemini upstream failed: {type(exc).__name__}: {exc}")
    usage = chat_resp.get("usage") or {}
    req_in = int(usage.get("prompt_tokens") or 0)
    req_out = int(usage.get("completion_tokens") or 0)
    cached = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
    if is_stream:
        try:
            state = ChatSseToAnthropicState(
                model=original_model,
                tool_name_map=None,
                tool_aliases=build_tool_alias_map(body.get("tools")),
                shell_kind=detect_shell_kind(body),
            )
            choice = (chat_resp.get("choices") or [{}])[0] or {}
            msg = choice.get("message") or {}
            chunk = {
                "id": chat_resp.get("id") or _fast_id("chatcmpl"),
                "object": "chat.completion.chunk",
                "created": int(chat_resp.get("created") or time.time()),
                "model": original_model,
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "role": "assistant",
                            **({"content": msg["content"]} if msg.get("content") else {}),
                            **({"tool_calls": msg["tool_calls"]} if msg.get("tool_calls") else {}),
                        },
                        "finish_reason": choice.get("finish_reason") or "stop",
                    }
                ],
                "usage": usage,
            }
            raw = f"data: {_json_dumps_str(chunk, ensure_ascii=False)}"
            events = chat_sse_to_anthropic_events(raw, parsed=chunk, state=state)
            events += chat_sse_to_anthropic_events("data: [DONE]", state=state)
            return Response(
                content="".join(events).encode(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
            )
        except Exception as exc:
            return _anthropic_error(502, f"Gemini stream conversion failed: {type(exc).__name__}: {exc}")
    anthro_resp = openai_to_anthropic(
        chat_resp,
        original_model,
        tool_aliases=build_tool_alias_map(body.get("tools")),
    )
    try:
        _update_token_usage(model_id, req_in, req_out, cached)
        await _save_and_log_request(
            req_id,
            model_id,
            original_model,
            0.0,
            req_in,
            req_out,
            cached,
            "gemini",
            False,
            thinking_type,
            effort,
            client_ip,
            "",
            tool_names,
            request_body=request_body,
            response_body=chat_resp,
        )
    except Exception:
        pass
    return JSONResponse(status_code=200, content=anthro_resp)


async def _handle_responses_gemini(
    body,
    *,
    model_id,
    endpoint,
    original_model,
    request,
    req_id,
    is_stream,
    client_ip,
    thinking_type,
    effort,
    tool_names,
    request_body,
):
    """Responses client ? Gemini-native upstream ? Responses response/SSE."""
    from app.protocol.mapping import (
        anthropic_to_openai,
        openai_chat_to_responses,
        openai_responses_to_anthropic,
        responses_stream_events,
        responses_stream_sse,
    )

    try:
        anthro_body = openai_responses_to_anthropic(body)
        chat_body = anthropic_to_openai(anthro_body, model_id)
        chat_resp = await _gemini_chat_request(
            chat_body,
            model_id,
            endpoint,
            is_free=bool(_is_free_model_route(model_id)),
            forced_pool=getattr(request.state, "_geo_forced_pool", None),
        )
    except AllKeysPausedError:
        return _openai_error(503, "All API keys exhausted. Check your billing.")
    except Exception as exc:
        return _openai_error(502, f"Gemini upstream failed: {type(exc).__name__}: {exc}")
    usage = chat_resp.get("usage") or {}
    req_in = int(usage.get("prompt_tokens") or 0)
    req_out = int(usage.get("completion_tokens") or 0)
    cached = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
    try:
        _update_token_usage(model_id, req_in, req_out, cached)
        await _save_and_log_request(
            req_id,
            model_id,
            original_model,
            0.0,
            req_in,
            req_out,
            cached,
            "gemini",
            bool(is_stream),
            thinking_type,
            effort,
            client_ip,
            "",
            tool_names,
            request_body=request_body,
            response_body=chat_resp,
        )
    except Exception:
        pass
    resp_obj = openai_chat_to_responses(chat_resp, original_model)
    if is_stream:
        sse = responses_stream_sse(
            responses_stream_events(
                resp_obj,
                original_model,
                tool_aliases=build_tool_alias_map(body.get("tools")),
                shell_kind=detect_shell_kind(body),
            )
        )
        return Response(
            content=sse,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
        )
    return JSONResponse(status_code=200, content=resp_obj)


async def _compaction_normalize_response(resp, endpoint, body):
    """Normalise une réponse free en forme lisible par ``_extract_text``.

    Délégué fin vers ``app.compaction.transport.normalize_free_responses`` :
    ``/responses`` (``output[]``) → ``choices[0].message.content`` ; sinon
    passthrough. Jamais d'exception (fail-open).
    """
    try:
        return await _transport_normalize(
            resp,
            endpoint,
            body,
            json_loads_fn=_json_loads,
            responses_to_chat_fn=_responses_to_chat_response,
            response_cls=httpx.Response,
        )
    except Exception:
        return resp


def _huge_context_verdict(body, body_bytes):
    """(level, message) de la garde pré-forward opt-in — None si inactive.

    Lit ``huge_warn_tokens``/``huge_deny_tokens`` (0 = off, défaut) puis
    n'estime (``_estimate_input_tokens``) que si le préfiltre octet
    (seuil*3, rapide) passe : coût nul quand l'opt-in est off. Ne lève
    jamais.
    """
    try:
        try:
            _warn = get_server_compaction("huge_warn_tokens", 0)
        except Exception:
            _warn = 0
        try:
            _deny = get_server_compaction("huge_deny_tokens", 0)
        except Exception:
            _deny = 0
        try:
            _pre = max(int(_warn or 0), int(_deny or 0))
        except Exception:
            return None, ""
        if _pre <= 0:
            return None, ""
        try:
            _nbytes = len(body_bytes or b"")
        except Exception:
            return None, ""
        if _nbytes < _pre * 3:
            return None, ""
        try:
            _est = int(_estimate_input_tokens(body) or 0)
        except Exception:
            return None, ""
        return _huge_context_check(_nbytes, _est, warn_tokens=_warn, deny_tokens=_deny)
    except Exception:
        return None, ""


async def _try_free_with_tiny_retry(send_body, headers, protocol, model_id, *, forced_pool=None, req_id=None):
    """Free-first + 1 refetch station fraîche sur sortie tiny (free-only, pré-réponse).

    [Compaction tiny-retry] L'amont free répond parfois 200 avec une sortie
    microscopique sur énorme contexte (signature ``suspect_tiny_output`` :
    in>=40k, out<100, aucun outil) — un résumé de 17 tokens n'en est pas un.
    Comme RIEN n'a encore été envoyé au client, un 2e essai est sûr : la
    station fautive est mise en cooldown 60 s (même machinerie que les 429)
    puis UNE seule tentative fraîche. Au-delà (2e tiny, None, erreur) : retour
    tel quel / propagation — l'appelant applique sa politique (paid, relais
    intact, live streaming). Contrat identique à ``_try_free_model_first``
    (4-tuple ou None ; FreeRefusal/UpstreamError propagés). Réservé au
    compactage sans outils (l'appelant gate via ``should_buffer_compaction``).
    """
    try:
        result = await _try_free_model_first(
            send_body, headers, protocol, model_id, forced_pool=forced_pool, req_id=req_id
        )
    except (FreeRefusal, UpstreamError):
        raise
    except Exception:
        return None
    if result is None:
        return None
    try:
        resp, _hdrs, _actual, _ip = result
        if getattr(resp, "status_code", 0) != 200:
            return result
        data = _resp_json_or_empty(resp)
        if not isinstance(data, dict) or not data:
            return result
        usage = data.get("usage", {}) if isinstance(data.get("usage"), dict) else {}
        try:
            _tools_used = []
            _content = data.get("content")
            if isinstance(_content, list):
                _tools_used = [
                    b.get("name")
                    for b in _content
                    if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name")
                ]
            _choices = data.get("choices")
            if not _tools_used and isinstance(_choices, list) and _choices and isinstance(_choices[0], dict):
                _tc = ((_choices[0].get("message") or {}).get("tool_calls")) or []
                _tools_used = [(t.get("function") or {}).get("name", "?") for t in _tc if isinstance(t, dict)]
            _output = data.get("output")
            if not _tools_used and isinstance(_output, list):
                _tools_used = [
                    i.get("name", "?") for i in _output if isinstance(i, dict) and i.get("type") == "function_call"
                ]
        except Exception:
            _tools_used = []
        if protocol == "anthropic":
            # [audit 2026-10-30] Anthropic input_tokens excludes cache; the
            # tiny-output heuristic expects the full context (inclusive), as
            # on the OpenAI path. A 100k context with 99k cached looked like
            # a 1k prompt and never triggered the retry.
            _in = (
                (usage.get("input_tokens", 0) or 0)
                + (usage.get("cache_read_input_tokens", 0) or 0)
                + (usage.get("cache_creation_input_tokens", 0) or 0)
            )
            _out = usage.get("output_tokens", 0) or usage.get("completion_tokens", 0)
        else:
            _in = usage.get("prompt_tokens", 0) or usage.get("input_tokens", 0)
            _out = usage.get("completion_tokens", 0) or usage.get("output_tokens", 0)
        if not _is_suspect_tiny_output(_in, _out, _tools_used) and not _compact_is_tiny(_in, _out, _tools_used):
            return result
    except Exception:
        return result
    try:
        _log(f"  [compaction] tiny_output in={_in} out={_out} ({_actual!r}) → 1 refetch station fraîche")
    except Exception:
        pass
    try:
        _st = _free_attempt_station()
        _set_free_cooldown(_actual, 60, _st)
    except Exception:
        pass
    try:
        result2 = await _try_free_model_first(
            send_body, headers, protocol, model_id, forced_pool=forced_pool, req_id=req_id
        )
    except (FreeRefusal, UpstreamError):
        raise
    except Exception:
        return result
    # 2e tiny ou None : fail-open, l'appelant tranche (jamais de boucle).
    return result2 if result2 is not None else result


async def _buffered_compaction_stream(
    *,
    porte,
    request,
    req_id,
    original_model,
    model_id,
    endpoint,
    protocol,
    headers,
    send_body,
    paid_body,
    client_ip,
    start_time,
    is_stream,
    thinking_type,
    effort,
    tool_names,
    request_body,
    is_compaction,
):
    """Stream de compactage bufferisé : fetch non-stream + retry tiny + SSE synthétisé.

    [Compaction tiny-retry] Les boucles live émettent chaque chunk dès
    réception : sur sortie tiny, le client a déjà reçu l'octet défectueux et
    aucun retry same-stream n'est possible (``stream_retry_suppressed_...``).
    Pour le compactage détecté (y compris WITH-tools : les compactions Claude
    Code rejouent l'historique avec outils — tâche de fond, pas d'interactivité), on fetche en bufferisé (stream OFF), on
    rejoue UNE fois sur station fraîche si tiny (rien n'est parti : sûr à
    100 %), puis on émet le flux SSE reconstruit — contrat client inchangé.

    - ``porte`` : ``messages`` (synthèse SSE Anthropic) ou ``chat`` (SSE Chat).
    - ``send_body`` : corps d'envoi free (forme amont) ; ``paid_body`` : corps
      d'envoi paid (converti si endpoint ``/responses``) — copies faites ici.
    - Retourne une ``StreamingResponse`` complète, ou ``None`` pour laisser
      le live streaming (comportement actuel inchangé) : gate fermée,
      refus/erreur free, paid non-200, JSON illisible, вывод vide, ou
      exception quelconque (fail-open TOTAL).
    """
    try:
        try:
            _ten = get_server_compaction("tiny_retry", True)
        except Exception:
            _ten = True
        if not _should_buffer_compaction(
            is_stream=is_stream,
            is_compaction=is_compaction,
            tiny_retry_enabled=_ten,
            has_free_leg=_has_free_leg(model_id),
        ):
            return None
        try:
            _forced_pool = getattr(request.state, "_geo_forced_pool", None)
        except Exception:
            _forced_pool = None
        _fetch = dict(send_body) if isinstance(send_body, dict) else {}
        _fetch["stream"] = False
        _paid_fetch = dict(paid_body) if isinstance(paid_body, dict) else dict(_fetch)
        _paid_fetch["stream"] = False
        try:
            free_result = await _try_free_with_tiny_retry(
                _fetch, {}, protocol, model_id, forced_pool=_forced_pool, req_id=req_id
            )
        except (FreeRefusal, UpstreamError):
            return None
        except Exception:
            return None
        _account_alias = "free (no auth)"
        _free_ip = ""
        _log_model = model_id
        if free_result is not None:
            resp, _hdrs, _actual_model, _actual_ip = free_result
            _log_model = _actual_model
            _free_ip = _actual_ip or ""
            data = _resp_json_or_empty(resp)
        else:
            try:
                _tunnel = bool(getattr(request.state, "_geo_force_tunnel", False))
            except Exception:
                _tunnel = False
            try:
                if _tunnel:
                    async with _open_via_pool(
                        endpoint,
                        _paid_fetch,
                        headers,
                        is_stream=False,
                        forced_pool=_forced_pool,
                    ) as resp:
                        headers = dict(resp.headers) if getattr(resp, "headers", None) else headers
                        _tunnel_resp = resp
                    resp = _tunnel_resp
                else:
                    resp, headers = await _do_request_with_retry(endpoint, _paid_fetch, headers, protocol)
            except (FreeRefusal, UpstreamError):
                return None
            except Exception:
                return None
            if getattr(resp, "status_code", 0) != 200:
                return None
            try:
                _account_alias = _alias_for_key(_key_from_headers(headers, protocol))
            except Exception:
                _account_alias = ""
            try:
                data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
            except Exception:
                return None
        if not isinstance(data, dict) or not data:
            return None
        # Façonnage client final (miroirs non-stream, copies — jamais de mutation de l'appelant).
        try:
            _map = None
            if porte == "messages":
                if "output" in data and "choices" not in data:
                    _map = dict(_fetch).pop(_TOOL_NAME_MAP_KEY, None)
                    final = _responses_to_anthropic_response(data, original_model, _map)
                    usage = final.get("usage", {}) if isinstance(final.get("usage"), dict) else {}
                    req_in = usage.get("input_tokens", 0)
                    req_out = usage.get("output_tokens", 0)
                    _inp_det = (
                        usage.get("input_tokens_details") if isinstance(usage.get("input_tokens_details"), dict) else {}
                    )
                    cache = _inp_det.get("cached_tokens", 0)
                elif "choices" in data:
                    _map = dict(_fetch).pop(_TOOL_NAME_MAP_KEY, None)
                    final = openai_to_anthropic(data, original_model, _map)
                    usage = final.get("usage", {}) if isinstance(final.get("usage"), dict) else {}
                    req_in = usage.get("input_tokens", 0)
                    req_out = usage.get("output_tokens", 0)
                    cache = usage.get("cache_read_input_tokens", 0)
                else:
                    final = data
                    usage = data.get("usage", {}) if isinstance(data.get("usage"), dict) else {}
                    req_in = usage.get("input_tokens", 0) or usage.get("prompt_tokens", 0)
                    req_out = usage.get("output_tokens", 0) or usage.get("completion_tokens", 0)
                    cache = usage.get("cache_read_input_tokens", 0)
            else:  # porte chat
                if "output" in data and "choices" not in data:
                    _map = dict(_paid_fetch).pop(_TOOL_NAME_MAP_KEY, None)
                    final = _responses_to_chat_response(data, original_model, _map)
                    usage = final.get("usage", {}) if isinstance(final.get("usage"), dict) else {}
                    req_in = usage.get("prompt_tokens", 0)
                    req_out = usage.get("completion_tokens", 0)
                    cache = _extract_cache_tokens(usage)
                else:
                    final = data
                    usage = data.get("usage", {}) if isinstance(data.get("usage"), dict) else {}
                    req_in = usage.get("prompt_tokens", 0)
                    req_out = usage.get("completion_tokens", 0)
                    cache = _extract_cache_tokens(usage)
        except Exception:
            return None
        text = _compact_text(final)
        if _compact_final_has_nontext(final):
            # Fidélité : le final porte outils/thinking/bloc natif que la
            # synthèse texte ne sait pas rendre → live streaming (aucune
            # amputation, le retry tiny a déjà eu lieu en bufferisé).
            return None
        if not text:
            # Vide : laisser le live (machinerie empty existante) trancher.
            return None
        try:
            _update_token_usage(_log_model, req_in, req_out, cache, _extract_cache_creation_tokens(usage))
        except Exception:
            pass
        try:
            await _save_and_log_request(
                req_id,
                _log_model,
                original_model,
                start_time,
                req_in,
                req_out,
                cache,
                protocol,
                True,
                thinking_type,
                effort,
                client_ip,
                _account_alias,
                tool_names,
                tools_used=None,
                request_body=request_body,
                response_body=final,
                free_model_ip=_free_ip or None,
            )
        except Exception:
            pass
        try:
            _log(f"  [compaction] buffered stream {porte} model={_log_model!r} in={req_in} out={req_out}")
        except Exception:
            pass
        if porte == "messages":
            events = _compact_anthropic_sse(
                text,
                model=original_model,
                msg_id=_fast_id("msg"),
                # [audit 2026-10-30] req_in is the NON-cached input; the SSE
                # helper expects the inclusive OpenAI total and subtracts the
                # cache itself. Passing req_in made it clamp to 0.
                input_tokens=req_in + max(0, int(cache or 0)),
                output_tokens=req_out,
                cache_read=cache,
                # [audit 2026-10-30] Preserve a real max_tokens/refusal stop
                # reason instead of always claiming end_turn.
                stop_reason=str((final or {}).get("stop_reason") or "end_turn"),
            )
            err_ev = _SSE_ERR_ANTHROPIC
        else:
            try:
                import time as _time_mod

                _created = int(_time_mod.time())
            except Exception:
                _created = 0
            events = _compact_chat_sse(
                text,
                model=original_model,
                msg_id=_fast_id("chatcmpl"),
                created=_created,
                # OpenAI prompt_tokens is inclusive of cache.
                prompt_tokens=req_in + max(0, int(cache or 0)),
                completion_tokens=req_out,
                finish_reason=str(
                    ((((final or {}).get("choices") or [{}])[0] or {}).get("finish_reason"))
                    or "stop"
                ),
            )
            err_ev = _SSE_ERR_OPENAI

        async def _replay():
            for _ev in events or []:
                yield _ev

        return StreamingResponse(
            _sse_pump(
                _replay(),
                on_error=_note_sse_abort,
                error_event=err_ev,
                idle_timeout=_SSE_IDLE_TIMEOUT,
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
        )
    except Exception:
        return None


def _free_parallel_should_hedge(body: dict, forced_pool=None) -> bool:
    """True when hedge is enabled, not streaming, and ≥2 candidates."""
    try:
        if body and body.get("stream"):
            return False
        if not _free_ip_pool or not _free_ip_pool.enabled:
            return False
        # pool attributes are hot-reloaded via update_config
        if not getattr(_free_ip_pool, "_free_parallel_enabled", False):
            return False
        if getattr(_free_ip_pool, "_free_parallel_mode", "load-balance") != "hedge":
            return False
        # Une conversation déjà épinglée (gagnante d'un hedge précédent) ne
        # repart pas en course : deux copies du même historique ne doivent
        # jamais partir en parallèle.
        if getattr(_free_ip_pool, "socks5_mode", False):
            key = _free_affinity_key(body)
            if key and key in getattr(_free_ip_pool, "_socks5_affinity", {}):
                return False
        # need at least 2 usable candidates
        cands = _free_ip_pool.pick_candidates(forced_pool)
        return len(cands) >= 2
    except Exception:
        return False


async def _hedged_fetch(cands, body: dict, headers: dict, endpoint: str, forced_pool=None):
    """Hedge N stations: stagger + FIRST_COMPLETED, winner-only compta.

    cands: list of stations sorted by routing preference (pick_candidates).
    Limited to hedge_max+1 to avoid abuse. Stagger = hedge_delay_ms per station.
    Returns (resp, winner_station). Losers are cancelled (CancelledError silent).
    [PLAN-corrections-429 G1/G5] Losers that COMPLETED with a 429 are
    bad-marked individually (cooldown and/or rotation per on_429_action)
    even when another station wins — only the winner increments quota via
    pool.note_hedge_winner().
    """
    if not cands or len(cands) < 2:
        raise ValueError("hedge needs ≥2 candidates")
    # bound to hedge_max+1 (default 2 fetches)
    try:
        hedge_max = int(getattr(_free_ip_pool, "_free_parallel_hedge_max", 1) or 1)
    except Exception:
        hedge_max = 1
    hedge_max = max(1, min(3, hedge_max))
    max_cands = min(len(cands), hedge_max + 1)
    cands = cands[:max_cands]
    try:
        # NOTE: explicit 0 = launch all hedges immediately (no stagger).
        # ``or 300`` would silently turn 0 into 300 ms — only None falls back.
        _raw_delay = getattr(_free_ip_pool, "_free_parallel_hedge_delay_ms", 300)
        stagger = float(300 if _raw_delay is None else _raw_delay) / 1000.0
    except Exception:
        stagger = 0.3
    stagger = max(0.0, min(2.0, stagger))
    # [v10 §12.1.2/Lot 5] hedge_delay PER-MODEL optionnel + jitter ±20 % :
    # les modèles rapides haussent le seuil trop tard sinon.
    try:
        _pmap = getattr(_free_ip_pool, "_free_parallel_hedge_delay_ms_per_model", None)
        _model_name = str(body.get("model") or body.get("original_model") or "")
        if isinstance(_pmap, dict) and _pmap:
            _base_ms = float(_pmap.get(_model_name, _pmap.get("default", stagger * 1000.0)) or 0.0)
            stagger = max(0.0, min(2.0, _base_ms / 1000.0))
        stagger *= random.uniform(0.8, 1.2)  # jitter ±20 %
    except Exception:
        pass

    # helper to fetch one candidate
    async def _one(station):
        async with _free_model_slot(str(body.get("model") or ""), station):
            return await _do_free_request_curl_cffi(
                body, headers, station.socks5_url, station=station, endpoint=endpoint
            )

    tasks = {}
    # launch primary immediately
    primary = cands[0]
    t0 = asyncio.create_task(_one(primary))
    tasks[t0] = primary
    # hedge tasks will be launched with stagger if primary not done
    pending_stagger = cands[1:]

    winner_resp = None
    winner_station = None
    winner_task = None
    # [v10 §14.1.5] filet : la première ERREUR HTTP (>=400) est retenue au cas
    # où TOUS les candidats finissent en erreur — mais elle ne gagne JAMAIS
    # contre un <400 encore en vol (l'ancien code faisait gagner un 429 rapide
    # sur un 200 lent → cooldown + fallback paid injustifiés).
    err_resp = None
    err_station = None
    err_task = None
    # [PLAN-corrections-429 G1/G5] stations ayant COMPLÉTÉ avec un 429 :
    # bad-mark individuel même si une autre station gagne la course.
    _hedge_stations_429: list = []  # [(station, retry_after_str, body_429_str)]
    # overall hedge timeout: generous (connect 10 + read 600, but hedge should not wait forever)
    # we wait until first success; if all fail, raise last error
    last_exc = None
    try:
        # stagger loop: sleep stagger, launch next if primary still pending
        while pending_stagger or tasks:
            # wait for any task with timeout = stagger if still have pending to launch
            timeout = stagger if pending_stagger else None
            done, pending = await asyncio.wait(tasks.keys(), timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            if done:
                # pick first SUCCESSFUL response (<400) ; une erreur HTTP est
                # mise en filet mais ne clôt pas la course (§14.1.5)
                for d in done:
                    try:
                        resp = d.result()
                    except asyncio.CancelledError:
                        continue
                    except Exception as e:
                        last_exc = e
                        continue
                    if getattr(resp, "status_code", 500) < 400:
                        winner_resp = resp
                        winner_station = tasks.get(d)
                        winner_task = d
                        break
                    # [PLAN-corrections-429 G5] collecte des 429 complétés —
                    # bad-mark individuel des perdantes (§G losing-429), même
                    # si une autre station gagne ensuite la course.
                    if getattr(resp, "status_code", 500) == 429:
                        try:
                            _ra = (resp.headers.get("retry-after", "") if getattr(resp, "headers", None) else "") or ""
                        except Exception:
                            _ra = ""
                        # [fix rotation-storm] corps du 429 threadé au bad-mark
                        # pour ne rotater que sur un vrai quota.
                        try:
                            _b429 = (getattr(resp, "text", "") or "")[:2000]
                        except Exception:
                            _b429 = ""
                        _hedge_stations_429.append((tasks.get(d), _ra, _b429))
                    if err_resp is None:
                        err_resp, err_station, err_task = resp, tasks.get(d), d
                if winner_resp is not None:
                    break
                # if no winner yet, continue waiting / launching next
                # remove done failed tasks from dict
                for d in list(done):
                    tasks.pop(d, None)
                    # pending set already empty for done
                # if no pending tasks and still have stagger candidates, launch next
                if pending_stagger and not tasks:
                    # all launched so far failed, launch next immediately
                    nxt = pending_stagger.pop(0)
                    nt = asyncio.create_task(_one(nxt))
                    tasks[nt] = nxt
                    continue
            else:
                # timeout: primary not done, launch next hedge
                if pending_stagger:
                    nxt = pending_stagger.pop(0)
                    nt = asyncio.create_task(_one(nxt))
                    tasks[nt] = nxt
                else:
                    # no more to launch, wait indefinitely for remaining
                    if not tasks:
                        break
                    # continue loop with indefinite wait
                    continue
            # also handle tasks dict sync: pending contains tasks not done
            # rebuild tasks dict to keep only pending
            new_tasks = {}
            for t in pending:
                if t in tasks:
                    new_tasks[t] = tasks[t]
            # add any stagger-launched tasks not in pending (just launched)
            for t, st in list(tasks.items()):
                if t not in new_tasks and t not in done:
                    new_tasks[t] = st
            tasks = new_tasks
            if not tasks and not pending_stagger:
                break
        # if winner found, cancel losers
        if winner_resp is not None:
            for t in list(tasks.keys()):
                if t is not winner_task:
                    _loser_st = tasks.get(t)
                    t.cancel()
                    try:
                        await t
                    except asyncio.CancelledError:
                        pass
                    except Exception:
                        pass
                    # [audit 2026-10-30] The loser already sent its request.
                    try:
                        _ln = getattr(_free_ip_pool, "note_hedge_loser", None)
                        if callable(_ln) and _loser_st is not None:
                            _ln(_loser_st)
                    except Exception:
                        pass
        # no winner <400 : filet = la première erreur HTTP reçue (comportement
        # historique préservé en dernier recours), sinon raise.
        # [PLAN-corrections-429 G5] le filet ne s'applique que si AUCUN <400
        # n'a gagné : sans ce garde, une 429 rapide écrasait un 200 lent
        # arrivé ensuite (l'ancien bug §14.1.5 que le filet devait corriger).
        if winner_resp is None and err_resp is not None:
            winner_resp, winner_station, winner_task = err_resp, err_station, err_task
        if winner_resp is not None:
            # [v10 §14.1.5] la compta hedge ne compte que les VRAIS wins :
            # une réponse >=400 ne consomme pas le quota du perdant-sans-le-savoir.
            if getattr(winner_resp, "status_code", 500) < 400:
                try:
                    if _free_ip_pool and hasattr(_free_ip_pool, "note_hedge_winner"):
                        _free_ip_pool.note_hedge_winner(winner_station, primary=primary)
                except Exception:
                    pass
                # [PLAN-corrections-429 G5] les perdantes ayant complété avec
                # un 429 sont bad-markées individuellement (cooldown et/ou
                # rotation selon on_429_action) — la gagnante continue de servir.
                if _hedge_stations_429:
                    try:
                        _free_model_429 = str(body.get("model") or body.get("original_model") or "")
                    except Exception:
                        _free_model_429 = ""
                    for _st429, _ra429, _b429 in _hedge_stations_429:
                        if _st429 is not None and _st429 is not winner_station:
                            _mark_free_stations_429(
                                _free_model_429, _ra429, stations=[_st429], forced_pool=forced_pool, body=_b429
                            )
            # need to ensure free_ip / identity context for downstream logging
            try:
                ip = getattr(winner_station, "current_ip", None) or getattr(winner_station, "pid", "") or ""
                prof = _current_free_identity(winner_station)
                try:
                    _w_inst = _ip_vault().snapshot(ip) if (_per_ip_identity_enabled() and ip) else {}
                except Exception:
                    _w_inst = {}
                _current_free_attempt.set(
                    {
                        "ip": ip,
                        "identity": prof.get("impersonate") or "",
                        "station": winner_station,
                        "instance": _w_inst,
                    }
                )
            except Exception:
                pass
            return winner_resp, winner_station
        # no winner: all failed
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("échec de tous les candidats hedge")
    finally:
        # cleanup any remaining tasks on exception path
        for t in list(tasks.keys()):
            if t is not winner_task and not t.done():
                t.cancel()
                try:
                    await t
                except Exception:
                    pass


def _curl_proxy_url(proxy_url: str | None) -> str | None:
    """Fix curl_cffi (libcurl) SOCKS5 routing on Windows.

    With ``socks5://`` libcurl resolves the hostname locally, which times out
    against gluetun on Windows Docker Desktop (observed: 60 s curl 28).
    ``socks5h://`` resolves the hostname inside the tunnel (gluetun DNS), which
    answers in <1 s. httpx is untouched — it never sees this conversion.
    """
    if proxy_url and proxy_url.startswith("socks5://"):
        return "socks5h://" + proxy_url[len("socks5://") :]
    return proxy_url


def _http_fallback_proxy(proxy_url: str | None) -> str | None:
    """SOCKS5 → HTTP proxy fallback (same gluetun station, different port).

    On Windows Docker Desktop the SOCKS5 listener refuses loopback connections
    while the HTTP proxy (:8888 for station 1, +1 per station) works fine. Map
    socks5://127.0.0.1:1080 → http://127.0.0.1:8888 (port + 7808). Returns None
    when ``proxy_url`` isn't a SOCKS5 URL (no fallback needed)."""
    if not proxy_url or not proxy_url.startswith("socks5://"):
        return None
    import re

    m = re.match(r"socks5://([^:]+):(\d+)", proxy_url)
    if not m:
        return None
    host, port = m.group(1), int(m.group(2))
    return f"http://{host}:{port + 7808}"


class _CurlCffiResponse:
    """Wrapper to make curl_cffi response compatible with httpx response interface."""

    def __init__(self, resp):
        self._resp = resp
        self.status_code = resp.status_code
        self.headers = dict(resp.headers)
        self.station_tunnel = None  # type: ignore[assignment]

    @property
    def text(self) -> str:
        if hasattr(self, "_text_override"):
            return self._text_override
        if isinstance(self._resp.content, bytes):
            return self._resp.content.decode("utf-8", errors="replace")
        return str(self._resp.content)

    @text.setter
    def text(self, value: str):
        self._text_override = value

    @property
    def content(self) -> bytes:
        if hasattr(self, "_content_override"):
            return self._content_override
        return self._resp.content

    @content.setter
    def content(self, value: bytes):
        self._content_override = value

    def json(self):
        # [E3 perf] parse direct des bytes — évite le détour str(bytes)
        return _json_loads(self.content)

    # [fix HTTP 500 /v1/responses] Interface SSE en REJEU.
    #
    # Cette classe n'enveloppe QUE des corps déjà tamponnés en mémoire :
    #   - ``_WireJsonResponse`` (SSE forcé déjà collecté, ligne 5402) ;
    #   - la réponse curl_cffi postée avec ``stream=False`` (ligne 5350) quand
    #     le client avait DÉJÀ demandé ``stream:true`` → l'upstream a renvoyé
    #     du SSE, entièrement tamponné dans ``.content``.
    #
    # Or les consommateurs streaming (route ``/v1/responses`` ligne 17176,
    # chat SSE 12362/14114) font ``async for line in resp.aiter_lines()``.
    # L'attribut manquant remontait en ``AttributeError`` → HTTP 500
    # « Erreur interne du serveur » (bug préexistant, présent dès HEAD).
    #
    # [fix tour vide] Deux formes de corps arrivent ici :
    #   1. du SSE réel → rejoué verbatim (découpe identique à
    #      ``_CurlCffiStreamResponse.aiter_lines``) ;
    #   2. un OBJET JSON recollé par la jambe free → les consommateurs, qui
    #      ignorent toute ligne sans préfixe ``data:``, n'en tiraient AUCUN
    #      delta : HTTP 200 au texte vide. On synthétise alors les frames SSE
    #      Chat (cf. ``_sse_lines_from_buffered_json``).
    # Le rejeu est idempotent — chaque appel relit le corps tamponné.
    async def aiter_lines(self):
        data = self.content
        if isinstance(data, bytes):
            lines = data.split(b"\n")
        else:  # pragma: no cover — corps non-bytes (str) via override
            lines = str(data).encode("utf-8", errors="replace").split(b"\n")
        if lines and lines[-1] == b"":
            lines.pop()  # corps terminé par un saut de ligne : pas de ligne vide finale

        def _verbatim():
            # Décodage PARESSEUX : sur le chemin JSON (cas nominal de la jambe
            # free, corps de plusieurs dizaines de Ko) décoder tout le corps
            # puis le jeter serait du travail pur perdu.
            for line in lines:
                yield line.rstrip(b"\r").decode("utf-8", errors="replace")

        # Détection sur les lignes DÉJÀ découpées (pas de second split).
        if _lines_are_sse(lines):
            for line in _verbatim():
                yield line
            return
        # Corps JSON : reconstituer un flux Chat exploitable par les 4 boucles.
        _synth = _sse_lines_from_buffered_json(data)
        if _synth is None:
            for line in _verbatim():  # forme inconnue → verbatim (origine)
                yield line
            return
        for line in _synth:
            yield line

    async def aiter_bytes(self):
        # Parité d'interface (les boucles streaming lisent aussi aiter_bytes).
        yield self.content

    async def aread(self):
        return self.content

    async def aclose(self):
        # Corps déjà tamponné : rien à fermer côté transport.
        return None


class _CurlCffiStreamResponse:
    """Wrapper: curl_cffi streaming response → httpx-like interface.

    Exposes exactly what the streaming loops consume (status_code, headers,
    aiter_lines, aiter_bytes, aread) so the free-VPN path can reuse them
    unchanged. curl_cffi streams through the SOCKS5 tunnel when proxy set.
    """

    def __init__(self, resp):
        self._resp = resp
        self.status_code = resp.status_code
        self.headers = dict(resp.headers)
        self.station_tunnel = None  # type: ignore[assignment]
        # [v10 §3.6.1 Lot 5] TTFB streaming : contexte (station, t0, model)
        # posé par _open_free_stream ; la PREMIÈRE lecture du consommateur
        # déclenche le record moteur (warm-up/anti-flap inclus).
        self._ttfb_ctx = None
        self._ttfb_recorded = False
        self._ttfb_ms: int | None = None
        self._first_chunk_seen = False
        self._free_ip = ""
        # [preuve streaming] Contexte (station, identité de tunnel, modèle) :
        # la première trame SSE porteuse de contenu vaut preuve client 200.
        # Sans cela, un flux ne prouve jamais la station (client_usable reste
        # faux), et `_provider_has_free_bucket("nordvpn")` écarte NordVPN.
        self._evidence_ctx = None
        self._evidence_recorded = False
        # [reliability P0] Jeton de concurrence (modèle, station/IP) rendu
        # à la fermeture du flux — jamais avant, sinon la rafale revient.
        self._slot_token = None
        self._slot_pool = None
        # [P0.2] Watchdog premier octet : un flux free qui n'a rien produit
        # après N secondes est annulé AVANT le premier octet (retry sûr).
        try:
            self._first_byte_timeout_s = max(
                0.0, float(yaml_get("streaming", "free_ttfb_timeout_s", 30) or 0)
            )
        except Exception:
            self._first_byte_timeout_s = 30.0

    def _record_ttfb_once(self):
        if self._ttfb_recorded or not self._ttfb_ctx:
            return
        self._ttfb_recorded = True
        try:
            # [P0.6] TTFB persisté pour l'observabilité, même en mode total.
            self._ttfb_ms = max(0, int((time.monotonic() - self._ttfb_ctx[1]) * 1000.0))
        except Exception:
            self._ttfb_ms = None
        try:
            import shared_state as _ss_lat

            eng = getattr(_ss_lat, "latency_engine", None)
            if eng is None:
                from latency_rotation import get_engine as _get_eng

                eng = _get_eng()
            if eng.cfg.stream_metric != "ttfb":
                return  # mode total : mesuré en fin de stream par les callers
            station, t0, model = self._ttfb_ctx
            ttfb_ms = (time.monotonic() - t0) * 1000.0
            sid = int(getattr(station, "_station", 0) or 0)
            ip = self._free_ip or str((_current_free_attempt.get() or {}).get("ip") or "")
            eng.record_request(sid, ip, ttfb_ms, model, self.status_code)
            _record_station_quality(station, ip, ttfb_ms, self.status_code, model=model)
        except Exception:
            pass

    def _record_first_byte_timeout(self) -> None:
        """Compte l'échec dans la qualité (statut 504) sans compter un TTFB."""
        try:
            if not self._ttfb_ctx:
                return
            station = self._ttfb_ctx[0]
            sid = int(getattr(station, "_station", 0) or 0)
            if sid < 1:
                return
            ip = self._free_ip or str((_current_free_attempt.get() or {}).get("ip") or "")
            _record_station_quality(
                station,
                ip,
                self._first_byte_timeout_s * 1000.0,
                504,
                latency=False,
                model=str(self._ttfb_ctx[2] or ""),
            )
        except Exception:
            pass

    async def _next_chunk(self, it):
        """Prochain chunk, avec watchdog sur le PREMIER octet uniquement.

        L'ancien code enregistrait le TTFB avant la première lecture : il
        mesurait le temps jusqu'aux en-têtes, pas jusqu'au premier octet. Ici
        la mesure part réellement du premier chunk, et le timeout ne s'applique
        qu'avant lui — après, un flux lent reste gouverné par ``sse_idle_timeout``.
        """
        if not self._first_chunk_seen:
            try:
                if self._first_byte_timeout_s > 0:
                    chunk = await asyncio.wait_for(
                        it.__anext__(), timeout=self._first_byte_timeout_s
                    )
                else:
                    chunk = await it.__anext__()
            except StopAsyncIteration:
                return None
            except TimeoutError:
                self._record_first_byte_timeout()
                station = self._ttfb_ctx[0] if self._ttfb_ctx else None
                raise _FreeTtfbTimeout(station, self._first_byte_timeout_s) from None
            self._first_chunk_seen = True
            self._record_ttfb_once()
            return chunk
        try:
            return await it.__anext__()
        except StopAsyncIteration:
            return None

    def _record_stream_evidence(self, line: str) -> None:
        """Prouve la station sur la première trame SSE porteuse de contenu.

        200 seul ne suffit pas (principe VII) : ``message_start`` et les deltas
        de rôle OpenAI ne sont pas du contenu. On attend donc la première
        trame dont le payload parsé contient un texte, un argument d'outil ou
        une sortie visible. Idempotent, fail-soft, une seule preuve par flux.
        """
        if self._evidence_recorded or self._evidence_ctx is None or not line:
            return
        text = line.strip()
        if not text.startswith("data:"):
            return
        payload = text[5:].strip()
        if not payload or payload == "[DONE]":
            return
        try:
            obj = _json_loads(payload)
        except Exception:
            return
        try:
            if not _station_evidence.payload_has_content(obj):
                return
            station, identity, model = self._evidence_ctx
            _station_evidence.record(station, identity, str(model))
            self._evidence_recorded = True
        except Exception:
            return

    async def aiter_lines(self):
        """Yield SSE lines as str, split manually from raw bytes ([41]).

        curl_cffi's own aiter_lines() yields bytes (its internal
        splitting also raises TypeError "startswith first arg must
        be bytes" in 0.14.0), while consumers expect httpx-style str
        lines — so iterate aiter_content() and split on \n here,
        buffering a partial line across chunks.
        """
        buf = b""
        it = self._resp.aiter_content().__aiter__()
        while True:
            chunk = await self._next_chunk(it)
            if chunk is None:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                decoded = line.rstrip(b"\r").decode("utf-8", errors="replace")
                self._record_stream_evidence(decoded)
                yield decoded
        if buf:  # trailing line without final newline
            decoded = buf.rstrip(b"\r").decode("utf-8", errors="replace")
            self._record_stream_evidence(decoded)
            yield decoded

    async def aiter_bytes(self):
        it = self._resp.aiter_content().__aiter__()
        while True:
            chunk = await self._next_chunk(it)
            if chunk is None:
                break
            yield chunk

    async def aread(self):
        self._record_ttfb_once()
        return await self._resp.acontent()

    async def aclose(self):
        try:
            await self._resp.aclose()
        finally:
            token = self._slot_token
            self._slot_token = None
            pool = self._slot_pool
            if token is not None and pool is not None and hasattr(pool, "release_model_slot"):
                try:
                    pool.release_model_slot(token)
                except Exception:
                    pass


class _FreeTunnelFailure(Exception):
    """[plan 19/08 §2] typed tunnel failure re-raised by _open_free_stream.

    Free streams + station-first mode + remaining free budget: the caller's
    retry loop MUST NOT see the exception as a paid-path failure — it must
    try another station. The CM re-raises this instead of falling through to
    the direct residential fallback, and each stream loop catches it via a
    dedicated `except _FreeTunnelFailure:` clause placed BETWEEN
    asyncio.CancelledError and the broad except Exception (a broad clause
    first would route the failure into paid alt-key retries — the leak this
    type exists to prevent).
    """

    def __init__(self, station, cause):
        super().__init__(f"free tunnel failure on station {getattr(station, '_station', '?')}: {cause}")
        self.station = station
        self.cause = cause


class _FreeTtfbTimeout(_FreeTunnelFailure):
    """Aucun premier octet dans le délai : retry station fraîche, pas paid.

    Sous-classe de ``_FreeTunnelFailure`` pour être capturée par le chemin
    station-first existant (aucun octet émis → retry sûr)."""

    def __init__(self, station, timeout_s: float):
        super().__init__(station, RuntimeError(f"no first byte after {timeout_s:.0f}s"))
        self.timeout_s = timeout_s


def effective_free_max_attempts(forced_pool=None) -> int:
    """[plan v2] effective free attempts — single source of truth.

    Auto mode (``auto_max_free_attempts`` true, default): derived from the
    number of *usable* egresses — ``len(_socks5_enabled_eps())`` in socks5
    mode, else ``resolved_station_count`` filtered by ``forced_pool`` when
    present (geo). Clamped to [1, 10] (architectural max, NordVPN account
    limit); direct is never counted.

    Manual mode (auto false): respects ``max_free_attempts`` clamped to
    [1, 5] + WARN if it exceeds the usable count (operator asked for more
    attempts than stations exist).
    """
    # Manual override — respect the stored value, but warn when incoherent
    if not IP_ROTATION.get("auto_max_free_attempts", True):
        try:
            v = int(IP_ROTATION.get("max_free_attempts", 2) or 2)
        except (TypeError, ValueError):
            v = 2
        # [2026-10-24] plafond auto 10 = max architectural
        # (resolved_station_count 1-10, limite compte NordVPN) : à 6 stations,
        # un budget auto de 5 laissait systématiquement une station inessayée
        # par requête alors que les échecs sont dominés par les quotas PAR IP
        # — une station fraîche a une forte proba de sauvetage.
        # Le plafond MANUEL reste à 5 (garde-fou mirror GUI, test blessed
        # test_hot_reload_in_place_mutation) : seul l'auto suit l'infra.
        manual = max(1, min(v, 5))
        # WARN when manual exceeds usable (only when we can compute usable)
        usable_raw = None
        try:
            if _free_ip_pool is not None and getattr(_free_ip_pool, "socks5_mode", False):
                usable_raw = len(_free_ip_pool._socks5_enabled_eps())
            else:
                usable_raw = _cfg_settings.resolved_station_count(IP_ROTATION)
                if forced_pool is not None and _free_ip_pool is not None:
                    # count stations whose country is in forced_pool (via
                    # the same predicate _station_usable uses for geo)
                    cnt = 0
                    for _st in getattr(_free_ip_pool, "_stations", []) or []:
                        if _free_ip_pool._station_usable(_st, exclude_approaching=False, forced_pool=forced_pool):
                            cnt += 1
                    # only narrow, never widen (None-country stations stay usable)
                    if cnt < usable_raw:
                        usable_raw = cnt
                usable_raw = max(1, int(usable_raw or 1))
            usable_for_warn = max(1, min(int(usable_raw or 1), 5))
            if manual > usable_for_warn:
                _debug(
                    f"  [free] WARN manual max_free_attempts={manual} > usable={usable_for_warn} (auto=false) — clamping effective to {usable_for_warn} would waste retries"
                )
        except Exception:
            usable_raw = None
        # [2026-10-29] strict_free : ne jamais refuser « quota épuisé » alors
        # qu'une station n'a pas été essayée. Le réglage manuel reste un
        # plancher, mais toutes les sorties utilisables sont tentées (plafond
        # architectural 10). Mesuré : 6 stations, budget 3 → 3 IP épuisées
        # suffisaient à rendre un 429 alors que 3 stations fraîches restaient.
        if IP_ROTATION.get("strict_free", False) and usable_raw:
            manual = max(manual, min(int(usable_raw), 10))
        return manual

    # Auto mode — derive from usable egresses
    try:
        if _free_ip_pool is not None and getattr(_free_ip_pool, "socks5_mode", False):
            # SOCKS5: number of enabled proxies (capped 3); forced_pool has
            # no country semantic for static proxies so it is ignored here
            try:
                n = len(_free_ip_pool._socks5_enabled_eps())
            except Exception:
                n = _cfg_settings.resolved_station_count(IP_ROTATION)
        else:
            n = _cfg_settings.resolved_station_count(IP_ROTATION)
            if forced_pool is not None and _free_ip_pool is not None:
                cnt = 0
                for _st in getattr(_free_ip_pool, "_stations", []) or []:
                    if _free_ip_pool._station_usable(_st, exclude_approaching=False, forced_pool=forced_pool):
                        cnt += 1
                if cnt < n:
                    n = cnt
                # if pool has no stations yet (boot), keep resolved count
                if cnt == 0 and n == 0:
                    n = _cfg_settings.resolved_station_count(IP_ROTATION)
        return max(1, min(int(n or 1), 10))
    except Exception:
        try:
            return max(1, min(int(_cfg_settings.resolved_station_count(IP_ROTATION) or 1), 10))
        except Exception:
            return 2


def _free_max_attempts() -> int:
    """[plan 19/08 §1] alias — kept for compat, delegates to effective helper."""
    return effective_free_max_attempts()


def _free_exception_fallback_mode() -> str:
    """[plan 19/08 §2] tunnel-failure strategy (GUI: free_exception_fallback).

    "station-first" → a dead tunnel retries another station before the
    direct residential fallback; "direct" → legacy immediate direct
    fallback. Hot-reloaded per request like max_free_attempts.

    NOTE: only applies when the effective free proxy mode is "direct" —
    in vpn/socks5 mode ALL free traffic stays on tunnels (no silent
    VPN→direct fallback); the knob is ignored.
    """
    mode = IP_ROTATION.get("free_exception_fallback", "station-first") or "station-first"
    return mode if mode in ("station-first", "direct") else "station-first"


def _direct_fallback_allowed() -> bool:
    """[PC-16/F9 — audit routabilité 2026-09-08] fail-closed optionnel.

    ``ip_rotation.enforce_vpn_only: true`` interdit toute sortie free hors
    tunnel (direct residential IP) — les replis directs deviennent paid
    (ou refus strict). Défaut False = comportement historique. En mode
    vpn/socks5 le repli direct n'existe déjà pas (fail-closed natif).
    """
    try:
        if bool((IP_ROTATION or {}).get("enforce_vpn_only", False)):
            return False
    except Exception:
        pass
    return True


def _free_proxy_mode() -> str:
    """Effective proxy mode governing ALL free traffic: vpn / socks5 / direct.

    proxy_mode is the single source of truth for the free path
    (muse-spark, mimo, deepseek, … all aligned): vpn/socks5 → tunnels
    only, never a residential-IP direct fallback; direct → residential
    (free exception fallback knob applies). Hot-reloaded via _vpn_manager.
    """
    try:
        return _vpn_manager.proxy_mode if _vpn_manager else "direct"
    except Exception:
        return "direct"


#: Modes qui signifient « route la jambe free via le pool d'egress ».
#: ``auto_egress`` choisit le provider (WARP/NordVPN) à l'exécution : il doit
#: être accepté par tous les chemins free, pas seulement par le streaming.
_FREE_POOL_MODES = ("vpn", "socks5", "auto_egress")


def _free_attempts_active(forced_pool=None) -> bool:
    """Free re-strike budget is active (>1 attempt or station-first)."""
    return effective_free_max_attempts(forced_pool) > 1 or _free_exception_fallback_mode() == "station-first"


@asynccontextmanager
async def _free_model_slot(model: str, station):
    """[reliability P0] Porte de concurrence par (modèle, station/IP).

    [P0 2026-11-10] Fail-closed : ``acquire_model_slot`` lève
    ``ModelSlotTimeout`` quand le plafond tient trop longtemps. Les doubles
    de test sans ``model_slot`` restent un no-op.
    """
    pool = _free_ip_pool
    if pool is not None and hasattr(pool, "model_slot"):
        async with pool.model_slot(model, station):
            yield
    else:
        yield


def _is_model_slot_timeout(exc: BaseException) -> bool:
    """True si ``exc`` est le refus d'admission fail-closed du pool."""
    try:
        from free.pool import ModelSlotTimeout

        return isinstance(exc, ModelSlotTimeout)
    except Exception:
        return False


def _pool_best_station(pool, forced_pool=None, model: str | None = None):
    """``_best_station`` avec le modèle (ledger) ; repli pour les doubles."""
    try:
        return pool._best_station(forced_pool, model=model)
    except TypeError:
        return pool._best_station(forced_pool)


def _pool_best_station_excluding_many(
    pool, excluded, forced_pool=None, model: str | None = None
):
    """``_best_station_excluding_many`` avec ledger ; repli doubles."""
    try:
        return pool._best_station_excluding_many(excluded, forced_pool, model=model)
    except TypeError:
        return pool._best_station_excluding_many(excluded, forced_pool)


def _pool_pick_candidates(pool, forced_pool=None, model: str | None = None):
    """``pick_candidates`` avec ledger ; repli pour les doubles de test."""
    try:
        return pool.pick_candidates(forced_pool, model=model)
    except TypeError:
        return pool.pick_candidates(forced_pool)


def _free_admission_refusal(exc: BaseException) -> "FreeRefusal":
    """503 + Retry-After : l'admission free est saturée sur ce (modèle, IP).

    [P0 2026-11-10] Sous rafale, le pool refuse la tentative au lieu de
    laisser passer sans slot. Le client reçoit un vrai statut temporaire,
    jamais un 429 quota fabriqué (son quota n'est pas épuisé).
    """
    try:
        retry_after = str(int(max(1.0, float(getattr(exc, "retry_after_s", 2.0) or 2.0))))
    except Exception:
        retry_after = "2"
    return FreeRefusal(
        status=503,
        body=(
            "free admission saturated: too many concurrent free requests on "
            f"this (model, station); retry after {retry_after}s"
        ),
        retry_after=retry_after,
    )


def _free_admission_refused(resp) -> bool:
    """La réponse synthétique vient-elle du refus d'admission fail-closed ?"""
    try:
        headers = getattr(resp, "headers", None) or {}
        return str(headers.get("x-free-admission") or "") == "1"
    except Exception:
        return False


class _FreeAdmissionResponse:
    """Réponse synthétique 503 quand l'admission free est saturée.

    Utilisée par ``_open_free_stream`` avant tout POST : le flux SSE est déjà
    ouvert côté client, donc on réutilise le chemin de refus existant avec un
    vrai statut 503 et un ``Retry-After``. Aucune rotation n'est déclenchée.
    """

    def __init__(self, retry_after_s: float = 2.0):
        self.status_code = 503
        self._retry_after = str(int(max(1.0, float(retry_after_s or 2.0))))
        self.headers = {
            "content-type": "application/json",
            "retry-after": self._retry_after,
            "x-free-admission": "1",
        }
        self._oc_read_body = _json_dumps(
            {
                "error": {
                    "type": "overloaded_error",
                    "message": (
                        "Free model admission saturated (too many concurrent "
                        f"requests). Retry after {self._retry_after}s."
                    ),
                }
            }
        )

    @property
    def content(self) -> bytes:
        return self._oc_read_body

    @property
    def text(self) -> str:
        return self._oc_read_body.decode("utf-8", "replace")

    def json(self):
        return json.loads(self.text)

    async def aread(self) -> bytes:
        return self._oc_read_body

    async def aclose(self) -> None:
        return None


async def _acquire_free_model_slot(model: str, station):
    pool = _free_ip_pool
    if pool is not None and hasattr(pool, "acquire_model_slot"):
        try:
            return await pool.acquire_model_slot(model, station)
        except Exception as exc:
            # [P0] Le refus d'admission ne doit jamais être avalé en None :
            # ce serait un fail-open silencieux.
            if _is_model_slot_timeout(exc):
                raise
            return None
    return None


def _release_free_model_slot(token) -> None:
    if token is None:
        return
    pool = _free_ip_pool
    if pool is not None and hasattr(pool, "release_model_slot"):
        try:
            pool.release_model_slot(token)
        except Exception:
            pass


def _stream_hedge_enabled() -> bool:
    """Hedge actif pour les flux SSE ? (`free_parallel.mode == "hedge"`)."""
    try:
        fp = (IP_ROTATION or {}).get("free_parallel") or {}
        return bool(fp.get("enabled")) and str(fp.get("mode") or "") == "hedge"
    except Exception:
        return False


class _ReplayStreamResponse:
    """Réponse stream dont la première ligne a déjà été lue (course de hedge)."""

    def __init__(self, resp, first_line=None):
        self._resp = resp
        self._first = first_line

    @property
    def status_code(self):
        return getattr(self._resp, "status_code", 200)

    @property
    def headers(self):
        try:
            return getattr(self._resp, "headers", {})
        except Exception:
            return {}

    async def aiter_lines(self):
        if self._first is not None:
            first, self._first = self._first, None
            yield first
        async for line in self._resp.aiter_lines():
            yield line

    async def aclose(self):
        try:
            await self._resp.aclose()
        except Exception:
            pass


@asynccontextmanager
async def _open_free_stream_hedged(
    endpoint,
    body,
    headers,
    use_free,
    count_request=True,
    fresh_station=False,
    direct_fallback=True,
    forced_pool=None,
):
    """Hedge de FLUX : 2 stations en course, la première qui produit un token.

    [2026-10-25] Le hedge historique était réservé au non-stream (attendre la
    réponse complète). Ici on course les deux ouvertures de flux et on garde
    celle qui émet sa première ligne SSE. Le perdant est annulé et fermé, la
    comptabilité n'est incrémentée que pour le gagnant (`note_hedge_winner`).

    Coût : une requête de plus, uniquement quand la primaire n'a rien produit
    après `hedge_delay_ms`. Désactivable par `free_parallel.mode != "hedge"`
    (toggle GUI).
    """
    pool = _free_ip_pool
    try:
        cands = pool.pick_candidates(forced_pool)[:2] if pool else []
    except Exception:
        cands = []
    _pinned_conversation = False
    if pool is not None and getattr(pool, "socks5_mode", False):
        try:
            _pk = _free_affinity_key(body)
            _pinned_conversation = bool(
                _pk and _pk in getattr(pool, "_socks5_affinity", {})
            )
        except Exception:
            _pinned_conversation = False
    if _pinned_conversation or len(cands) < 2:
        async with _open_free_stream(
            endpoint,
            body,
            headers,
            use_free,
            count_request,
            fresh_station,
            direct_fallback,
            forced_pool,
        ) as resp:
            yield resp
        return
    try:
        fp = (IP_ROTATION or {}).get("free_parallel") or {}
        stagger = float(fp.get("hedge_delay_ms", 400) or 0) / 1000.0
    except Exception:
        stagger = 0.4
    stagger = max(0.0, min(5.0, stagger))

    async def _probe(station):
        ctx = _open_free_stream(
            endpoint,
            body,
            headers,
            use_free,
            False,
            fresh_station,
            direct_fallback,
            forced_pool,
            forced_station=station,
        )
        resp = await ctx.__aenter__()
        try:
            if getattr(resp, "status_code", 200) != 200:
                return {"ok": False, "station": station, "ctx": ctx, "resp": resp, "first": None}
            first = None
            async for line in resp.aiter_lines():
                first = line
                break
            return {"ok": first is not None, "station": station, "ctx": ctx, "resp": resp, "first": first}
        except BaseException:
            try:
                await ctx.__aexit__(None, None, None)
            except Exception:
                pass
            raise

    winner = None
    seen: list = []
    tasks: list = []
    try:
        t1 = asyncio.create_task(_probe(cands[0]))
        tasks.append(t1)
        await asyncio.wait([t1], timeout=stagger)
        # La seconde ne part que si la primaire n'a pas DÉJÀ un flux utile :
        # un 429/erreur rapide ne doit pas annuler la course (sinon aucune
        # station n'est essayée alors qu'une autre pouvait servir).
        _t1_ok = False
        if t1.done():
            try:
                _t1_ok = bool(t1.result().get("ok"))
            except Exception:
                _t1_ok = False
        if not _t1_ok:
            tasks.append(asyncio.create_task(_probe(cands[1])))
        pending = set(tasks)
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                try:
                    r = t.result()
                except Exception:
                    continue
                seen.append(r)
                if r["ok"] and winner is None:
                    winner = r
            if winner is not None:
                break
        for t in pending:
            t.cancel()
        for t in pending:
            try:
                seen.append(await t)
            except BaseException:
                pass
        for r in seen:
            if winner is not None and r is winner:
                continue
            try:
                await r["resp"].aclose()
            except Exception:
                pass
            try:
                await r["ctx"].__aexit__(None, None, None)
            except Exception:
                pass
        if winner is None:
            raise _FreeTunnelFailure(cands[0], RuntimeError("hedge: aucun flux gagnant"))
        try:
            note = getattr(pool, "note_hedge_winner", None)
            if callable(note):
                note(winner["station"], cands[0])
            loser_note = getattr(pool, "note_hedge_loser", None)
            if callable(loser_note):
                for _c in cands:
                    if _c.get("station") is not winner.get("station"):
                        loser_note(_c.get("station"))
        except Exception:
            pass
        try:
            _current_free_attempt.set(
                {
                    "station": winner["station"],
                    "proxy_url": getattr(winner["station"], "socks5_url", None),
                    "hedged": True,
                }
            )
        except Exception:
            pass
        try:
            if getattr(pool, "socks5_mode", False):
                pool.pin_socks5_conversation(_free_affinity_key(body), winner["station"])
        except Exception:
            pass
        _debug(
            f"  [free-stream] hedge gagné par station "
            f"{getattr(winner['station'], '_station', '?')} (stagger={stagger:.1f}s)"
        )
        yield _ReplayStreamResponse(winner["resp"], winner["first"])
    finally:
        if winner is not None:
            try:
                await winner["resp"].aclose()
            except Exception:
                pass
            try:
                await winner["ctx"].__aexit__(None, None, None)
            except Exception:
                pass


@asynccontextmanager
async def _open_free_stream(
    endpoint,
    body,
    headers,
    use_free: bool,
    count_request: bool = True,
    fresh_station: bool = False,
    direct_fallback: bool = True,
    forced_pool=None,
    forced_station=None,
):
    """Context manager: upstream stream, routed through the VPN when free.

    use_free=True and VPN available → curl_cffi stream via the SOCKS5 tunnel
    (fresh IP = fresh free quota) with the frozen official-client face
    (headers + TLS, cf. _official_free_headers).
    Direct fallback (VPN down) → httpx stream with the same official face
    (invariant A.0). use_free=False →
    normal paid httpx stream, headers untouched. All paths yield the same
    response interface.

    count_request=False skips the quota counter on this attempt ([19]): the
    callers' retry loop re-enters this function on network errors, and each
    re-entry must not advance the per-IP request count (1 request = 1 count,
    whatever the number of attempts).

    fresh_station=True asks the pool for a DIFFERENT station than the one
    that just disconnected ([17/08 21:44] "Server disconnected without
    sending a response"): re-striking the same station = re-striking a dead
    IP, a guaranteed ✘ under the per-IP quota model. Uses the ContextVar's
    stored station as the failed one to exclude, then rotates it in the
    background.

    direct_fallback=False ([plan 19/08 §2] station-first mode): a tunnel
    exception RE-RAISES as _FreeTunnelFailure instead of falling through to
    the direct residential fallback — the caller's retry loop then tries
    another station (fresh IP = fresh quota). True = legacy behavior (the
    direct fallback is the existing semantics).

    [PC-16] enforce_vpn_only=true force direct_fallback=False à l'entrée
    (fail-closed : jamais de sortie hors tunnel).
    """
    if not _direct_fallback_allowed():
        direct_fallback = False
    # [2026-10-25] Hedge de flux (opt-in, GUI) : course de 2 stations, la
    # première qui émet un token gagne. Les sondes passent `forced_station`,
    # donc ce branchement ne se rejoue pas récursivement.
    if (
        use_free
        and forced_station is None
        and _free_proxy_mode() != "direct"
        and _stream_hedge_enabled()
        and isinstance(body, dict)
        and body.get("stream")
    ):
        async with _open_free_stream_hedged(
            endpoint,
            body,
            headers,
            use_free,
            count_request,
            fresh_station,
            direct_fallback,
            forced_pool,
        ) as _hedged_resp:
            yield _hedged_resp
        return
    # [PLAN_CORRECTION_FAUX_429 Lot B2] delai court plafonne avant re-tentative free (fresh_station)
    if use_free and fresh_station and not count_request:
        try:
            _b2 = _free_retry_delay_seconds(1)
            if _b2 > 0:
                await asyncio.sleep(_b2)
        except Exception:
            pass
    _debug(
        f"  [free-stream] _open_free_stream called: use_free={use_free} pool={_free_ip_pool is not None} pool_enabled={_free_ip_pool.enabled if _free_ip_pool else False}"
    )
    if use_free and _free_proxy_mode() != "direct" and _free_ip_pool and _free_ip_pool.enabled:
        _debug("  [free-stream] getting proxy from pool...")
        # [2026-10-29] Exclure les stations dont la clé (modèle, IP) est
        # trial-exhausted. Le pool ne connaît pas le modèle ; sans cet
        # ensemble, le chemin streaming re-strikait une IP morte alors qu'une
        # station fraîche existait, brûlait son budget d'essais et rendait un
        # 429 « quota épuisé » alors que la flotte avait encore du quota.
        _free_model_name = ""
        try:
            if isinstance(body, dict):
                _free_model_name = str(body.get("model") or "")
        except Exception:
            _free_model_name = ""
        try:
            _dead_stations = _trial_dead_stations(_free_model_name) if _free_model_name else set()
        except Exception:
            _dead_stations = set()
        if forced_station is not None:
            # [2026-10-25] Sonde de hedge : station imposée, aucun compteur
            # avancé ici (note_hedge_winner s'en charge pour le gagnant).
            station = forced_station
            proxy_url = getattr(forced_station, "socks5_url", None)
        elif count_request:
            try:
                proxy_url, station = await _free_ip_pool.on_request(
                    forced_pool,
                    excluded=_dead_stations,
                    model=_free_model_name,
                    conversation_key=_free_affinity_key(body),
                )
            except TypeError:
                try:
                    proxy_url, station = await _free_ip_pool.on_request(forced_pool)
                except TypeError:
                    proxy_url, station = await _free_ip_pool.on_request()
        elif fresh_station:
            _prev = dict(_current_free_attempt.get() or {})
            # [fix quota-vs-breaker] A previous 429 quota is marked in the
            # ContextVar by _free_429_stream_decision. Tell the pool so this
            # retry does NOT feed the correlated timeout breaker (a per-IP
            # daily quota is not a tunnel/upstream failure) while still
            # rotating the exhausted station and picking another one.
            # The marker is consumed once: if this retry fails for another
            # reason, the next attempt must not inherit the quota label.
            _rate_limited = bool(_prev.pop("rate_limited", False))
            if _rate_limited:
                _current_free_attempt.set(_prev)
            try:
                proxy_url, station = await _free_ip_pool.on_disconnect_retry(
                    _prev.get("station"),
                    forced_pool,
                    rate_limited=_rate_limited,
                    excluded=_dead_stations,
                    model=_free_model_name,
                )
            except TypeError:
                try:
                    proxy_url, station = await _free_ip_pool.on_disconnect_retry(
                        _prev.get("station"), forced_pool, rate_limited=_rate_limited
                    )
                except TypeError:
                    try:
                        proxy_url, station = await _free_ip_pool.on_disconnect_retry(_prev.get("station"), forced_pool)
                    except TypeError:
                        proxy_url, station = await _free_ip_pool.on_disconnect_retry(_prev.get("station"))
        else:
            # Retry after a network error: re-use the SAME station/proxy as
            # the original attempt. Reading the fresh ``proxy_url`` property
            # here would recompute ``_best_station()`` — a background 429
            # rotation could then pick the OTHER station, so the retry would
            # ship the retried request on a different IP than the one whose
            # (model, IP) cooldown key was counted (finding h). The original
            # attempt stored its proxy + station in the ContextVar.
            _attempt = _current_free_attempt.get() or {}
            proxy_url = _attempt.get("proxy_url")
            station = _attempt.get("station") if proxy_url else None
        _debug(f"  [free-stream] pool result: proxy_url={proxy_url is not None}")
        # [P0 2026-11-10] Garde ledger AU DISPATCH (stream) : une IP dont le
        # bucket journalier est déjà 429 n'est jamais re-strikée. La sélection
        # l'exclut déjà, mais une rotation concurrente peut avoir changé l'IP
        # entre le choix et l'ouverture du tunnel.
        if (
            proxy_url
            and station is not None
            and _free_ip_pool is not None
            and hasattr(_free_ip_pool, "model_bucket_usable")
        ):
            try:
                _ledger_ok = bool(
                    _free_ip_pool.model_bucket_usable(_free_model_name, station)
                )
            except Exception:
                _ledger_ok = True
            if not _ledger_ok:
                _log(
                    "  FREE STREAM ledger: station "
                    f"{getattr(station, '_station', '?')} bucket exhausted for "
                    f"{_free_model_name!r} — fresh station"
                )
                try:
                    _fresh_proxy, _fresh_station = await _free_ip_pool.on_disconnect_retry(
                        station,
                        forced_pool,
                        model=_free_model_name,
                        excluded=_dead_stations,
                    )
                except TypeError:
                    _fresh_proxy, _fresh_station = None, None
                if _fresh_proxy:
                    proxy_url, station = _fresh_proxy, _fresh_station
                else:
                    proxy_url, station = None, None
        if not proxy_url:
            _debug(
                "  [free-stream] ⚠️ no VPN proxy — free endpoint is geo-restricted, direct connection will likely 400"
            )
            if not direct_fallback and (_free_proxy_mode() in ("vpn", "socks5") or not _direct_fallback_allowed()):
                # [proxy_mode] vpn/socks5: never open a direct free stream —
                # re-raise so the caller's retry loop strikes another station
                # or, budget spent, falls back to PAID (never residential-IP direct).
                # [PC-16] enforce_vpn_only étend ce fail-closed au mode direct.
                _log(
                    "  FREE STREAM: no usable station "
                    f"(proxy_mode={_free_proxy_mode()}) → no direct stream, caller retries/paid"
                )
                raise _FreeTunnelFailure(station, RuntimeError("no usable VPN station"))
        # [2026-11-13] Même sans station (free direct), le prompt officiel fait
        # émettre ``/workspace/...`` : la map doit exister avant le premier
        # chunk pour que les tool_calls soient remappés vers le cwd client.
        # [2026-12-12] L'IP d'egress n'est pas encore connue ici ; la map est
        # reposée plus bas avec elle (``_egress_ip_s``) dès que la station est
        # choisie.
        _set_free_path_map(body, None, "")
        _slot_token = None
        _wrapped_stream = None
        if proxy_url:
            try:
                station = station or (_free_ip_pool.active_station if proxy_url else None)
                profile = _current_free_identity(station)
                _egress_ip_s = ""
                try:
                    _egress_ip_s = str(_free_usage_ip(station) or "")
                except Exception:
                    _egress_ip_s = ""
                _inst_snap = {}
                try:
                    _vv = _ip_vault()
                    if _vv is not None and _per_ip_identity_enabled() and _egress_ip_s:
                        _inst_snap = _vv.snapshot(_egress_ip_s)
                except Exception:
                    _inst_snap = {}
                _current_free_attempt.set(
                    {
                        "ip": _free_usage_ip(station),
                        "identity": profile.get("impersonate") or "",
                        "wire_version": (_inst_snap or {}).get("version"),
                        "wire_client": (_inst_snap or {}).get("client"),
                        "station": station,
                        "proxy_url": proxy_url,
                        "instance": _inst_snap,
                    }
                )
                # [gate 2026-09-17 + copie exacte 2026-09-18] Identité
                # officielle par IP (vault : UA versionnée + ses_/msg_ isolés),
                # face Bun rejouée, UA par endpoint — même sur les ré-essais.
                # Session par conversation quand le corps porte un chaînage.
                _station_runtime = None
                if _station_identity_enabled() and station is not None:
                    _station_runtime = _station_identity_runtime(
                        station, _egress_ip_s or ""
                    )
                    if _station_runtime is not None and _station_runtime.profile is None:
                        raise RuntimeError("free station identity: aucun profil vérifié")
                if _station_runtime is not None:
                    req_headers = _station_free_headers(
                        _station_runtime, _body_conversation_key(body), endpoint or ""
                    )
                    _ident_version = _station_runtime.version
                else:
                    req_headers = _official_free_headers(
                        endpoint or "", _body_conversation_key(body), _egress_ip_s or None
                    )
                    _ident_version = str((_inst_snap or {}).get("version") or "")
                # [T322] Voir _do_free_request_curl_cffi : un 429 sur un wire
                # sans profil vérifié est un format_429, pas un quota.
                try:
                    if _station_identity_enabled():
                        _free_format_ok.set(
                            _station_runtime is not None
                            and getattr(_station_runtime, "profile", None) is not None
                        )
                    else:
                        _free_format_ok.set(True)
                except Exception:
                    pass
                # [023 T220] Tête + corps + admission wire en un seul point.
                _head = _free_wire_head(
                    body,
                    endpoint or "",
                    station=station,
                    proxy_url=proxy_url,
                    egress_ip=_egress_ip_s or None,
                    station_runtime=_station_runtime,
                    ident_version=_ident_version,
                )
                req_headers = _head.headers
                _free_impersonate = _head.impersonate
                _free_fp = _head.fp
                wire_body = _head.wire_body
                _set_free_path_map(body, _station_runtime, _egress_ip_s or "")
                # [2026-11-08] Même pin de famille que le POST non-stream :
                # le flux doit sortir par l'egress IPv4 ou IPv6 de la station,
                # pas par la famille que le résolveur choisit par défaut.
                _station_ipv6 = bool(getattr(station, "ipv6", False))
                _station_ipv4_pin = (
                    bool(getattr(station, "managed", False)) and not _station_ipv6
                )
                _curl_options = None
                try:
                    from curl_cffi import CurlOpt

                    if _station_ipv6:
                        _curl_options = {CurlOpt.IPRESOLVE: 2}
                    elif _station_ipv4_pin:
                        _curl_options = {CurlOpt.IPRESOLVE: 1}
                except Exception:
                    _curl_options = None
                _stream_variant = f"free-{_ident_version}" if _ident_version else ""
                if _station_ipv6:
                    _stream_variant = (
                        f"{_stream_variant}-ipv6" if _stream_variant else "free-ipv6"
                    )
                elif _station_ipv4_pin:
                    _stream_variant = (
                        f"{_stream_variant}-ipv4" if _stream_variant else "free-ipv4"
                    )
                # [P1.1 perf] timeout posé AU NIVEAU DE LA FACTORY
                # de session poolée (_curl_timeout : connect 10 + read config
                # upstream.timeout.read) : le POST ci-dessous n'a plus besoin
                # d'un timeout par appel — toutes les sessions poolées
                # l'héritent. SOCKS5+TLS handshake ≈ 1-2 s sur un tunnel
                # sain — aucune requête légitime n'est impactée ; un tunnel
                # mort est détecté par le watchdog cancel_streams AVANT le
                # read (filet ultime > idle SSE).
                _debug(
                    f"  [free-stream] creating curl_cffi session proxy={_safe_proxy_label(_curl_proxy_url(proxy_url))} (pooled)"
                )
                _pool_kwargs: dict = {
                    "egress_ip": _egress_ip_s or None,
                    "variant": _stream_variant,
                }
                if _curl_options:
                    _pool_kwargs["curl_options"] = _curl_options
                pool2, slot2 = await _get_pooled_curl_session(
                    proxy_url,
                    _free_impersonate,
                    _free_fp,
                    **_pool_kwargs,
                )
                # [A1 perf] emprunt SANS verrou pendant le POST : seuls les
                # headers transitent sous l'emprunt, le corps est consommé
                # après restitution — sémantique inchangée, parallélisme OK.
                resp: Any = None
                try:
                    _debug(f"  [free-stream] posting to {endpoint} (pooled)")
                    _slot_token = await _acquire_free_model_slot(
                        _free_model_name or str(body.get("model") or ""), station
                    )
                    _assert_secure_free_endpoint(endpoint, station=station, proxy_url=proxy_url)
                    _t0_ttfb = time.monotonic()
                    resp = await slot2.sess.post(
                        endpoint,
                        content=_serialize_json_body(wire_body),
                        headers=req_headers,
                        stream=True,
                    )
                    _note_static_egress_ok(station, getattr(resp, "status_code", 0))
                except asyncio.CancelledError:
                    # [P2.1] éviction différée : close réel au lieu du
                    # discard (socket qui fuyait à chaque stop client en stream).
                    _evict_later(pool2, slot2)
                    _release_free_model_slot(_slot_token)
                    _slot_token = None
                    raise
                except BaseException:
                    _evict_later(pool2, slot2)
                    _release_free_model_slot(_slot_token)
                    _slot_token = None
                    raise
                await pool2.checkin(slot2)
                _debug(f"  [free-stream] response status={resp.status_code}")
                wrapped = _CurlCffiStreamResponse(resp)
                _wrapped_stream = wrapped
                # Le jeton est rendu par aclose() : le flux garde sa place
                # (modèle, station/IP) tant qu'il est vivant.
                wrapped._slot_token = _slot_token
                wrapped._slot_pool = _free_ip_pool
                _slot_token = None
                # [v10 §3.6.1 Lot 5] TTFB streaming : la 1ʳᵉ lecture du
                # consommateur recordera la mesure au moteur.
                wrapped._ttfb_ctx = (
                    station,
                    _t0_ttfb,
                    str(body.get("model") or body.get("original_model") or ""),
                )
                # [preuve streaming] Capture l'identité du tunnel AU DÉPART,
                # comme le chemin non-stream (station_evidence.record vérifie
                # ensuite que l'identité n'a pas changé). La preuve n'est
                # écrite qu'à la première trame SSE avec contenu.
                try:
                    _ev_identity = (
                        _station_evidence.tunnel_identity(station)
                        if station is not None
                        else None
                    )
                    if use_free and _ev_identity is not None:
                        _ev_model = str(
                            _free_model_name
                            or body.get("model")
                            or body.get("original_model")
                            or ""
                        )
                        if _ev_model:
                            wrapped._evidence_ctx = (station, _ev_identity, _ev_model)
                            wrapped.station_tunnel = (station, _ev_identity, _ev_model)
                except Exception:
                    pass
                # IP de l'attempt (pré-rotation) : la qualité et la mesure de
                # débit doivent rester attachées à l'IP qui a réellement servi.
                try:
                    wrapped._free_ip = str((_current_free_attempt.get() or {}).get("ip") or "")
                except Exception:
                    wrapped._free_ip = ""
                # [plan 18/08 §am.22] register the in-flight stream so the
                # watchdog can cancel it the moment egress death is CONFIRMED
                # (egress_dead) — a client reading a dead tunnel must get the
                # error in ≤ ~10 s, not after the up-to-600 s read timeout.
                # asyncio.current_task() IS the request task (no task spawned
                # here). Unregistered in the finally below. The registry is
                # OPTIONAL pool protocol — a double without it (invariant
                # tests) must not break the request path: hasattr guard.
                if _free_ip_pool is not None and hasattr(_free_ip_pool, "register_stream"):
                    _free_ip_pool.register_stream(station, asyncio.current_task())
                # [P6] wire note_free_stream_start/end : le garde auto-update
                # (_update_opportune) était inerte — le compteur n'était jamais
                # alimenté, une apply_update pouvait couper un stream libre vif.
                _stream_station = station if station is not None else None
                try:
                    if _stream_station is not None and hasattr(_stream_station, "note_free_stream_start"):
                        _stream_station.note_free_stream_start()
                except Exception:
                    _stream_station = None
                try:
                    _mark_actual_stream(use_free, body, wrapped)
                    yield wrapped
                finally:
                    if _stream_station is not None and hasattr(_stream_station, "note_free_stream_end"):
                        try:
                            _stream_station.note_free_stream_end()
                        except Exception:
                            pass
                    if _free_ip_pool is not None and hasattr(_free_ip_pool, "unregister_stream"):
                        _free_ip_pool.unregister_stream(station, asyncio.current_task())
                    try:
                        # [P0 2026-11-10] Fermer le WRAPPER, pas la réponse brute :
                        # c'est lui qui rend le jeton de concurrence (modèle, IP).
                        # Fermer `resp` seul laissait le slot orphelin à chaque
                        # flux dont le consommateur n'appelait pas aclose().
                        if _wrapped_stream is not None:
                            await _wrapped_stream.aclose()
                        else:
                            await resp.aclose()
                    except Exception:
                        pass
                    # pooled session stays open (don't close)
                return
            except Exception as e:
                # [P0 2026-11-10] Admission fail-closed : aucune requête n'est
                # partie, aucune rotation n'est due. On rend un 503 synthétique
                # avec Retry-After ; les boucles stream le refusent sans retry.
                if _is_model_slot_timeout(e):
                    _log(
                        "  FREE STREAM admission saturated "
                        f"model={_free_model_name!r} station="
                        f"{getattr(station, '_station', '?')} — refus 503 "
                        f"(retry-after {getattr(e, 'retry_after_s', 2)}s)"
                    )
                    yield _FreeAdmissionResponse(getattr(e, "retry_after_s", 2.0))
                    return
                # [reliability P0] Ne jamais laisser un jeton de concurrence
                # orphelin si l'ouverture échoue avant le yield.
                try:
                    if _wrapped_stream is not None:
                        await _wrapped_stream.aclose()
                except Exception:
                    pass
                _release_free_model_slot(_slot_token)
                _slot_token = None
                # [plan 18/08 §1a] a REAL connection failure (dead SOCKS5
                # tunnel) is invisible to the pool — the station stays
                # "connected" and every request re-strikes it. Signal
                # fire-and-forget BEFORE the direct fallback (bad-mark →
                # instant failover; arm+wake → live tick repair). No
                # re-raise: the direct fallback is the existing semantics.
                # Never on HTTP answers (429/5xx are not exceptions here).
                if station is not None and _is_connect_error(e):
                    # [fix 20/08][Axe 1.5] A notify-path failure must never
                    # pre-empt the station-first retry ordering below: Axe 1.5
                    # makes _signal_connection_failure log-and-RE-RAISE (with
                    # full traceback, inside itself), which would otherwise
                    # escape this generator untyped and bypass the caller's
                    # `except _FreeTunnelFailure` fresh-station retry (plan
                    # 19/08 §2). Guard the signal: the defect is already
                    # logged with traceback inside — swallow it here and
                    # continue to the raise below either way. The bad-mark
                    # usually already landed, so later requests stay
                    # protected and THIS request still fails over cleanly.
                    # (asyncio.CancelledError is BaseException-derived and
                    # passes through this guard untouched.)
                    try:
                        _signal_connection_failure(station)
                    except Exception:
                        _log(
                            "[free-ip] notify-step raised at the call site "
                            "(traceback above) — swallowed to preserve the "
                            "station-first retry"
                        )
                if not direct_fallback:
                    # [plan 19/08 §2] station-first mode with remaining free
                    # budget → re-raise so the caller's retry loop strikes
                    # ANOTHER station (fresh IP = fresh quota) before the
                    # residential-IP direct fallback is ever considered.
                    raise _FreeTunnelFailure(station, e) from e
                _debug(f"  [stream] curl_cffi proxy stream failed: {e}, falling back to direct stream")
                _log(f"  FREE STREAM via VPN tunnel FAILED ({e}) → direct fallback (residential IP)")
    if use_free and _station_identity_enabled():
        _prev_station = (_current_free_attempt.get() or {}).get("station")
        if getattr(_prev_station, "label", ""):
            raise _FreeTunnelFailure(
                _prev_station,
                RuntimeError("station identity: pas de fallback direct"),
            )
    if use_free:
        # Direct fallback to the free endpoint: same Bun/curl_cffi face as
        # the VPN path. L'ancien httpx avait une empreinte différente et le
        # gate free renvoyait un flux vide/403 (502 côté client).
        profile = _current_free_identity()
        _prev_attempt = _current_free_attempt.get() or {}
        try:
            _direct_ip = await _free_direct_egress_ip()
        except Exception:
            _direct_ip = ""
        _direct_inst = {}
        try:
            _vv2 = _ip_vault()
            if _vv2 is not None and _per_ip_identity_enabled() and _direct_ip:
                _direct_inst = _vv2.snapshot(_direct_ip)
        except Exception:
            _direct_inst = {}
        _current_free_attempt.set(
            {
                "ip": _direct_ip or _free_usage_ip(),
                "identity": profile.get("impersonate") or "",
                "station": _prev_attempt.get("station"),
                "proxy_url": None,
                "instance": _direct_inst,
            }
        )
        _ident_version = str((_direct_inst or {}).get("version") or "")
        # [023 T220] Tête + corps + admission wire en un seul point (direct).
        _head = _free_wire_head(
            body,
            endpoint or "",
            station=None,
            proxy_url=None,
            egress_ip=_direct_ip or None,
            station_runtime=None,
            ident_version=_ident_version,
        )
        free_headers = _head.headers
        _free_impersonate = _head.impersonate
        _free_fp = _head.fp
        wire_body = _head.wire_body
        _dpool = None
        _dslot = None
        try:
            _dpool, _dslot = await _get_pooled_curl_session(
                None,
                _free_impersonate,
                _free_fp,
                egress_ip=_direct_ip or None,
                variant=f"free-{_ident_version}" if _ident_version else "",
            )
            _dresp = await _dslot.sess.post(
                endpoint,
                content=_serialize_json_body(wire_body),
                headers=free_headers,
                stream=True,
            )
        except BaseException:
            if _dpool is not None and _dslot is not None:
                _evict_later(_dpool, _dslot)
            raise
        await _dpool.checkin(_dslot)
        _dwrapped = _CurlCffiStreamResponse(_dresp)
        _dwrapped._free_ip = _direct_ip
        _dwrapped._ttfb_ctx = (
            None,
            time.monotonic(),
            str(body.get("model") or body.get("original_model") or ""),
        )
        _mark_actual_stream(use_free, body, _dwrapped)
        try:
            yield _dwrapped
        finally:
            try:
                await _dresp.aclose()
            except Exception:
                pass
        return
    # [Axe A] Paid request with forced tunnel: route through VPN pool when
    # geo gate set _geo_force_tunnel=True (direct IP not in allowed set).
    # Reuses _open_via_pool which selects a station from forced_pool via
    # _free_ip_pool.on_request() and streams through curl_cffi + SOCKS5.
    if forced_pool and _free_ip_pool and _free_ip_pool.enabled:
        async with _open_via_pool(endpoint, body, headers, is_stream=True, forced_pool=forced_pool) as resp:
            _mark_actual_stream(False, body, resp)
            yield resp
        return
    # [plan-perf Lot 2] Branche paid direct (httpx stream) — watchdog TTFB :
    # borne l'attente SANS premier byte (entrée du context manager = headers
    # reçus). Failover : stage 1 = même clé, connexion neuve garantie (client
    # jetable) ; stage 2 = clé alternative ; borne dure 2 tentatives, ensuite
    # UpstreamError 504 (comportement client existant). Jamais en cours de
    # stream : dès le premier byte, la boucle SSE locale prend le relais
    # (keepalive 15 s) et le watchdog est désarmé — un silence intra-stream
    # (reasoning long, gros tool call) ne déclenche AUCUN failover.
    _ttfb_stage = 0
    _ttfb_on = _ttfb_watchdog_enabled()
    _s_protocol = "anthropic" if (headers or {}).get("x-api-key") else "openai"
    while True:
        # [Parité client] stream paid direct : même identité que le non-stream
        # (UA officielle + x-opencode-*, beta si Anthropic). Ici (tête de boucle)
        # car le failover TTFB remplace headers en fin de boucle.
        if _s_protocol == "anthropic":
            # body passé pour le beta thinking-binding-controls-2026-08-01 (C2, parité 5.1+).
            headers = _ensure_anthropic_beta(headers, body)
        else:
            headers = _enrich_paid_wire_headers(headers, endpoint, _body_conversation_key(body))
        _ttfb_fc = None
        _ttfb_t0 = time.monotonic()
        try:
            _s_client = _fresh_http_client() if (_ttfb_on and _ttfb_stage >= 1) else _ensure_http_client()
            if _ttfb_on and _ttfb_stage >= 1:
                _ttfb_fc = _s_client
            _stream_ctx = _s_client.stream(
                "POST",
                endpoint,
                content=_serialize_json_body(body),
                headers=_with_json_content_type(headers),
            )
            try:
                if _ttfb_on:
                    try:
                        resp = await asyncio.wait_for(
                            _stream_ctx.__aenter__(),
                            timeout=_ttfb_watchdog_timeout_s(),
                        )
                    except TimeoutError as _te:
                        try:
                            await _stream_ctx.__aexit__(TimeoutError, _te, None)
                        except Exception:
                            pass
                        raise _TTFBWatchdogTimeout(
                            f"TTFB watchdog : headers muets après {_ttfb_watchdog_timeout_s():.3g}s"
                        ) from _te
                else:
                    resp = await _stream_ctx.__aenter__()
            except _TTFBWatchdogTimeout:
                raise
            # Premier byte reçu → observer puis désarmer : le yield ci-dessous
            # peut rester muet 10 min sur un reasoning — Jamais de watchdog.
            _observe_latency_ms("proxy_ttfb_upstream_ms", (time.monotonic() - _ttfb_t0) * 1000.0) if _ttfb_on else None
            try:
                _mark_actual_stream(False, body, resp)
                yield resp
            finally:
                try:
                    await _stream_ctx.__aexit__(None, None, None)
                except Exception:
                    pass
            return
        except _TTFBWatchdogTimeout as _we:
            if _ttfb_stage >= 2:
                _bump_ttfb_failover("exhausted", "abort_504")
                raise UpstreamError(f"Upstream TTFB watchdog: {_we}", status_code=504, original=_we) from _we
            _ttfb_stage += 1
            _cur_key = _key_from_headers(headers, _s_protocol)
            if _ttfb_stage == 1:
                _bump_ttfb_failover(_alias_for_api_key(_cur_key), "same_key_new_conn")
                _log(f"  TTFB watchdog (stream) → même clé, connexion neuve ({_we})")
            else:
                _alt = _find_alternative_key(_cur_key)
                if not _alt:
                    _bump_ttfb_failover(_alias_for_api_key(_cur_key), "no_alt_504")
                    raise UpstreamError(
                        f"Upstream TTFB watchdog (stream, aucune clé alternative): {_we}",
                        status_code=504,
                        original=_we,
                    ) from _we
                _bump_ttfb_failover(str(_alt.get("alias", "?")), "alt_key")
                _log(f"  TTFB watchdog (stream) → clé alternative alias={_alt.get('alias', '?')}")
                headers = _get_auth_headers(_s_protocol, entry=_alt)
            continue
        finally:
            if _ttfb_fc is not None:
                try:
                    await _ttfb_fc.aclose()
                except Exception:
                    pass


@asynccontextmanager
async def _open_via_pool(endpoint, body, headers, *, is_stream=False, forced_pool=None):
    """Context manager: paid geo-forwarding via SOCKS5 tunnel station.

    Used when _enforce_geo_gate sets _geo_force_tunnel=True — the paid
    request must route through a VPN station in effective_allowed, not
    via httpx direct. Uses the official-client identity on this leg too:
    the same Bun TLS fingerprint as the free stream (no browser
    ClientHello/headers) and the v2 wire identity from
    ``_apply_identity`` + ``_enrich_paid_wire_headers``. Falls back to
    vpn_manager.socks5_url if pool is unavailable. Raises UpstreamError
    on connection/timeout failures.
    """
    # 1) Get station from pool, or fall back to vpn_manager
    # When forced_pool is set (geo fallback), we must pick a station
    # IGNORING proxy_mode=direct — direct mode still tunnels geo-restricted
    # models. Use _best_station directly (proxy_mode agnostic) before
    # falling back to on_request / single manager.
    proxy_url = None
    station = None
    if forced_pool is not None and _free_ip_pool is not None:
        try:
            # Geo path: pick best station whose country ∈ forced_pool, regardless of proxy_mode
            st = _free_ip_pool._best_station(forced_pool)
            if st is not None and getattr(st, "socks5_url", None):
                # ensure still usable (status check already in _best_station)
                proxy_url = st.socks5_url
                station = st
        except Exception:
            pass
    if not proxy_url and _free_ip_pool is not None:
        try:
            # [audit 2026-10-30] This is the PAID geo-forwarding path. It used
            # to call on_request(), which increments the free quota counter,
            # feeds free ip_stats and can trigger an IP rotation: paid traffic
            # was burning free buckets. Pick a station without counting.
            st = _free_ip_pool._best_station(forced_pool)
            if st is not None and getattr(st, "socks5_url", None):
                proxy_url = st.socks5_url
                station = st
        except Exception:
            pass
    if not proxy_url and _vpn_manager and getattr(_vpn_manager, "socks5_url", None):
        proxy_url = _vpn_manager.socks5_url
        station = _vpn_manager
    # Axe B: tag station with geo constraint so background rotations
    # (on_quota_exhausted / on_disconnect_retry) stay in effective_allowed
    if station and forced_pool:
        station._geo_forced_pool = forced_pool
    if not proxy_url:
        raise UpstreamError(
            "No VPN station available for geo-restricted request",
            status_code=503,
        )

    # [public-proxies] Le chemin payant/geo ne doit jamais sortir par un proxy
    # public : il porte la clé payante. Fail-closed si la sélection en a renvoyé
    # un (endpoint statique, provider public/static, ou URL hors station).
    from free.public_proxies import is_untrusted_proxy

    if is_untrusted_proxy(station, proxy_url):
        raise UpstreamError(
            "public proxy forbidden on paid/geo path",
            status_code=503,
        )

    # 2) Build headers: official OpenCode client identity (v2), not a browser.
    # Profil = porteur TLS + UA officiel ; aucun sec-ch-ua/Accept-Language.
    profile = _current_free_identity(station)
    req_headers = _apply_identity(dict(headers), profile)
    req_headers["Content-Type"] = "application/json"
    # Parité client : beta thinking intercalé sur jambe Anthropic (x-api-key
    # présent). Sur jambe OpenAI-protocol, complète les x-opencode-* manquants
    # (l'UA officielle est déjà posée par _apply_identity).
    if any(k.lower() == "x-api-key" for k in req_headers):
        req_headers = _ensure_anthropic_beta(req_headers, body)
    else:
        req_headers = _enrich_paid_wire_headers(req_headers, endpoint)

    # 3) curl_cffi through SOCKS5 tunnel — POOL partagé avec le chemin free.
    # [v10 PLAN-commun 1.1] fini la AsyncSession jetable (handshake SOCKS5+TLS
    # par requête, ~300-1000 ms via tunnel). [A1 perf] checkout/checkin sans
    # verrou pendant le transfert : M sessions par (proxy, IP), le POST geo
    # non-streaming ne sérialise plus la station.
    # [2026-10-25] même empreinte TLS Bun que la jambe free (celle du client
    # officiel), donc plus de ClientHello navigateur. On retire seulement
    # `header_order` : il décrit l'ordre des 12 en-têtes FREE, pas celui de
    # cette jambe payée (les imposer reordonnerait les en-têtes v2).
    _geo_imp, _geo_fp = _get_free_fp_kwargs()
    if isinstance(_geo_fp, dict):
        _geo_fp = dict(_geo_fp)
        _extra_fp = _geo_fp.get("extra_fp")
        if isinstance(_extra_fp, dict):
            _extra_fp = {k: v for k, v in _extra_fp.items() if k != "header_order"}
            if _extra_fp:
                _geo_fp["extra_fp"] = _extra_fp
            else:
                _geo_fp.pop("extra_fp", None)
    _geo_ip = getattr(station, "current_ip", None) or None
    resp = None
    pool = None
    slot = None
    try:
        pool, slot = await _get_pooled_curl_session(
            proxy_url, _geo_imp, _geo_fp, egress_ip=_geo_ip, variant="geo"
        )
        try:
            raw = await slot.sess.post(
                endpoint,
                content=_serialize_json_body(body),
                headers=req_headers,
                stream=True,
            )
        except asyncio.CancelledError:
            # [P2.1] éviction différée (close réel) au lieu de discard.
            _evict_later(pool, slot)
            raise
        except BaseException:
            _evict_later(pool, slot)
            raise
        await pool.checkin(slot)
        resp = _CurlCffiStreamResponse(raw) if is_stream else _CurlCffiResponse(raw)
        yield resp
    except UpstreamError:
        raise
    except Exception as e:
        _signal_connection_failure(station)
        raise UpstreamError(
            f"Geo tunnel request failed: {e}",
            status_code=502,
            original=e,
        ) from e
    finally:
        if resp is not None:
            try:
                await resp.aclose()
            except Exception:
                pass


# Cache for public IP to avoid flooding ipify.org. [47]: the probe must
# measure the REAL egress — through the tunnel when the VPN is up (that is
# the IP free requests actually present upstream), direct otherwise. The
# entry is tagged with the probe context so a tunnel IP is never served as
# the direct egress (or vice versa) across a VPN transition.
_public_ip_cache: dict[str, Any] = {"ip": "", "ts": 0.0, "via_tunnel": False}


async def _get_cached_public_ip() -> str:
    """Get the real egress IP, cached for 60s to avoid flooding.

    [47] Probes THROUGH the SOCKS5 tunnel when the VPN is up — matching
    the egress the free requests present upstream, not the machine's
    residential IP. Falls back to the direct egress only when there is no
    tunnel. Never raises.
    """
    expect_tunnel = bool(_vpn_manager and _vpn_manager.current_ip and getattr(_vpn_manager, "socks5_url", None))
    now = time.monotonic()
    cached = _public_ip_cache
    if cached["ip"] and now - cached["ts"] < 60 and cached["via_tunnel"] == expect_tunnel:
        return cached["ip"]
    try:
        # [plan-perf Lot 1] Clients partagés par rôle — choix selon l'égress
        # attendu : tunnel SOCKS quand le VPN est censé porter la sortie,
        # direct sinon (la sonde doit mesurer l'égress réel).
        client = _role_client("tunnel" if expect_tunnel else "direct")
        resp = await client.get("https://api.ipify.org", timeout=10 if expect_tunnel else 5)
        ip = resp.text.strip()
    except Exception:
        # Serve the stale value only when it matches the current context.
        return cached["ip"] if cached["via_tunnel"] == expect_tunnel else "unknown"
    if ip:
        cached.update(ip=ip, ts=now, via_tunnel=expect_tunnel)
        return ip
    return cached["ip"] if cached["via_tunnel"] == expect_tunnel else "unknown"



async def _get_direct_ip() -> str:
    """Get the direct (non-tunnel) public IP. Always probes direct,
    bypassing any active VPN tunnel — used by _direct_country() to
    resolve the residential egress IP regardless of VPN state.
    """
    try:
        # [plan-perf Lot 1] Client partagé « direct » — cette sonde contourne
        # volontairement tout tunnel actif.
        resp = await _role_client("direct").get("https://api.ipify.org", timeout=5)
        ip = resp.text.strip()
        if ip:
            return ip
    except Exception:
        pass
    return "unknown"



async def _free_direct_egress_ip() -> str:
    """Egress IP of the direct (no-tunnel) free leg, cached.

    En mode direct, c'est l'IP publique de la machine qui porte le quota
    free ET l'identité par IP. Ne jamais renvoyer l'IP d'une station VPN
    ici : le vault d'identités, le wire et le pool TLS doivent tous être
    calibrés sur l'égress réel. Best-effort, ne lève jamais.
    """
    now = time.monotonic()
    for _cache in (_direct_ip_cache, _direct_country_cache):
        try:
            _ip = str(_cache.get("ip") or "")
            if _ip and now - float(_cache.get("ts") or 0.0) < 60:
                return _ip
        except Exception:
            pass
    _ip = ""
    try:
        # Sonde réseau seulement hors tests (hermétisme : aucune I/O réelle
        # dans la suite). En prod, une sonde par fenêtre de cache suffit.
        if not under_test():
            _ip = str(await _get_direct_ip() or "")
    except Exception:
        _ip = ""
    if not _ip or _ip == "unknown":
        try:
            _pub = _public_ip_cache
            if _pub.get("ip") and not _pub.get("via_tunnel"):
                _ip = str(_pub["ip"])
            else:
                _ip = ""
        except Exception:
            _ip = ""
    if _ip and _ip != "unknown":
        try:
            _direct_ip_cache.update(ip=_ip, ts=now)
        except Exception:
            pass
        return _ip
    return ""


async def _direct_country() -> str:
    """Resolve the direct (non-tunnel) egress country, cached 10 min.

    Calls _get_direct_ip (bypasses tunnel), then GeoIP lookup via
    ip-api.com with 5 s timeout. Normalizes via _vpn_normalize_country.
    Returns "unknown" on any failure — treated as NOT authorized by callers.

    Perf: cache-first — if country cached <600s ago, return instantly
    without any network I/O (saves 2 HTTP round-trips per geo-gated request).
    IP itself is cached 60s separately.
    """
    now = time.monotonic()
    cached = _direct_country_cache
    # Fast path: country still fresh → no network at all
    if cached["country"] and cached["ip"] and now - cached["ts"] < 600:
        return cached["country"]
    # IP cache 60s to avoid hammering ipify on every geo check
    ip_cached = _direct_ip_cache
    if ip_cached["ip"] and now - ip_cached["ts"] < 60:
        current_ip = ip_cached["ip"]
    else:
        try:
            current_ip = await _get_direct_ip()
        except Exception:
            current_ip = "unknown"
        if current_ip != "unknown" and current_ip:
            ip_cached["ip"] = current_ip
            ip_cached["ts"] = now
    if current_ip == "unknown" or not current_ip:
        return "unknown"
    if cached["ip"] == current_ip and cached["country"] and now - cached["ts"] < 600:
        return cached["country"]
    country = "unknown"
    try:
        # [plan-perf Lot 1] Client partagé « direct » — never via tunnel.
        _client = _role_client("direct")
        # ip-api.com line format: country is plain text field
        resp = await _client.get(f"http://ip-api.com/line/{current_ip}?fields=country", timeout=5)
        raw = resp.text.strip()
        if raw and raw.lower() not in ("fail", "unknown"):
            country = _vpn_normalize_country(raw)
        else:
            # Fallback: ipinfo
            try:
                r2 = await _client.get(f"https://ipinfo.io/{current_ip}/country", timeout=5)
                raw2 = r2.text.strip()
                if raw2 and len(raw2) <= 4:
                    # ipinfo returns 2-letter code — map via aliases if needed
                    country = _vpn_normalize_country(raw2)
                elif raw2:
                    country = _vpn_normalize_country(raw2)
            except Exception:
                pass
    except Exception:
        country = "unknown"
    if country and country.lower() != "unknown":
        cached.update(country=country, ts=now, ip=current_ip)
        return country
    return "unknown"


# Free model cooldown: after a 429 (or any free non-200), skip that free
# model for a duration derived from the upstream retry-after.
# Keyed per (model, current IP) ([4]) — one model/IP's quota exhaustion
# must not block the others, and a rotation to a fresh IP starts with a
# FRESH key (the 429 that triggered the rotation only blocks the
# exhausted IP, never the model on the new IP).
_free_model_cooldowns: dict[str, float] = {}  # "model|ip" -> monotonic expiry
# [PLAN-corrections-429 P7] F-H3 convention (threading.Lock for sync+async mix):
# sweep vs set could otherwise lose writes — the GIL only prevents corruption.
_free_cooldown_lock = threading.Lock()
_FREE_COOLDOWN_MAX = 86400  # hard ceiling: retry-after beyond 24 h → default below
# [2026-11-06] Plafond effectif du cooldown free après 429. Le `Retry-After`
# upstream est la distance au prochain 00:00 UTC, pas la vraie recovery :
# afree-proxy a mesuré RA=20 h 46 et un 200 sur la même IP 18 minutes plus
# tard. Sans plafond, une station est parkée ~19 h (header) ou 6 h (trial mort
# sans header) alors qu'elle peut être redevenue bonne. 20 min est le
# compromis : re-test périodique sans brûler le quota en sondes.
_FREE_COOLDOWN_CAP_DEFAULT = 1200.0


def _free_cooldown_cap_seconds() -> float:
    """Plafond du cooldown free (``free.cooldown_cap_s``, défaut 20 min).

    0 = pas de plafond (comportement historique). Hot-reloadé à chaque
    lecture, clampé par ``_FREE_COOLDOWN_MAX``.
    """
    try:
        v = float(yaml_get("free", "cooldown_cap_s", _FREE_COOLDOWN_CAP_DEFAULT))
    except (TypeError, ValueError):
        return _FREE_COOLDOWN_CAP_DEFAULT
    if v <= 0:
        return 0.0
    return min(v, float(_FREE_COOLDOWN_MAX))
# [incident 17/08 PAYANT] zen's free API 429 (FreeUsageLimitError) carries NO
# retry-after header. The old 3600 s default meant ONE 429 — even a transient
# tunnel-blip direct fallback — disabled every free attempt for a FULL HOUR
# (verified: `skipping free model (cooldown active)` every minute 19:32-20:31,
# a full hour of guaranteed PAID traffic). 120 s bounds the damage: after a
# rotation the (model, IP) key is fresh anyway, and 120 s ≈ worst-case rotation
# time + margin. Explicitly-pronounced retry-after values are still honored.
_FREE_429_DEFAULT = 120.0


def _free_cooldown_key(free_model: str, station=None) -> str:
    """Cooldown key = (free model, egress IP of the station used) ([4]).

    With dual station, the 429 must cooldown the IP of the station that
    actually served the request — not station 1's IP, which may be a
    different, still-fresh key. ``station=None`` → the active station
    (or station 1 as before). "direct" when no VPN IP is known (VPN
    down / direct mode) — in that case there is no fresh-IP path, so the
    key must stay stable.
    """
    vpn = station or (_free_ip_pool.active_station if _free_ip_pool else None) or _vpn_manager
    if station is None and _free_proxy_mode() == "direct":
        # Mode direct : la clé porte le bucket de l'IP réellement utilisée,
        # jamais celui d'une station VPN encore connectée (sinon un 429 sur
        # cette station bloque la jambe directe qui sort ailleurs).
        try:
            _direct_key_ip = str(
                _direct_ip_cache.get("ip") or _direct_country_cache.get("ip") or ""
            )
        except Exception:
            _direct_key_ip = ""
        return f"{free_model}|{_direct_key_ip or 'direct'}"
    if vpn is not None and getattr(vpn, "pid", None):
        # [2026-11-06] WARP managé : le label est stable, l'egress change à
        # chaque rotation. Keyer sur `socks5:<label>` gardait la station en
        # cooldown après rotation → 429 permanent sans tentative. On keye sur
        # l'IP réelle (normalisée /64 pour IPv6), avec repli label avant probe.
        ip = str(getattr(vpn, "current_ip", "") or "").strip()
        if ip and ip != "unknown" and not ip.startswith("socks5:"):
            try:
                from free.quota_ledger import server_ip_key

                ip = server_ip_key(ip)
            except Exception:
                pass
            return f"{free_model}|{ip}"
        return f"{free_model}|socks5:{vpn.pid}"
    ip = vpn.current_ip if (vpn and vpn.current_ip) else "direct"
    return f"{free_model}|{ip}"


def _free_429_provider_retry_seconds(retry_after: str = "", body=None) -> float | None:
    """Délai explicitement fourni par le provider, sans défaut ni plafond.

    L'en-tête ``Retry-After`` et les durées explicites du corps sont les
    seules valeurs retournées. ``None`` signifie qu'aucune échéance
    explicite n'a été fournie : l'appelant doit laisser le pool/ledger
    appliquer son reset journalier provider.
    """
    if retry_after:
        v = 0.0
        try:
            v = float(retry_after)
        except (TypeError, ValueError):
            try:
                parsed = email.utils.parsedate_to_datetime(retry_after)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=datetime.UTC)
                v = (parsed - datetime.datetime.now(datetime.UTC)).total_seconds()
            except (TypeError, ValueError, OverflowError):
                v = 0.0
        if 0 < v <= _FREE_COOLDOWN_MAX:
            return v
    if body:
        try:
            from core.errors import parse_body_retry_seconds as _parse_body_retry

            _bv = _parse_body_retry(body)
            if _bv is not None and 0 < _bv <= _FREE_COOLDOWN_MAX:
                return float(_bv)
        except Exception:
            pass
    return None


def _free_429_cooldown_seconds(retry_after: str = "", body=None) -> float:
    """Duration (seconds) to cooldown a free model after a 429.

    Precedence : en-tête Retry-After (secondes ou HTTP-date) → durées
    humaines du CORPS (« retry in 3hr 12min », « resets in 2 days » —
    repli quand l'en-tête est absent, cas réel du 429 trial sans header)
    → défaut 120 s. Tout ce qui est inparseable ou hors (0, 86400] →
    défaut (l'ancien contrat est inchangé quand `body` est absent).
    """
    _cap = _free_cooldown_cap_seconds()

    def _capped(seconds: float) -> float:
        if _cap > 0:
            return min(seconds, _cap)
        return seconds

    if retry_after:
        v = 0.0
        try:
            v = float(retry_after)
        except (TypeError, ValueError):
            try:
                parsed = email.utils.parsedate_to_datetime(retry_after)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=datetime.UTC)  # HTTP-date is GMT
                v = (parsed - datetime.datetime.now(datetime.UTC)).total_seconds()
            except (TypeError, ValueError, OverflowError):
                v = 0.0
        if 0 < v <= _FREE_COOLDOWN_MAX:
            return _capped(v)
    if body:
        try:
            from core.errors import parse_body_retry_seconds as _parse_body_retry

            _bv = _parse_body_retry(body)
            if _bv is not None:
                return _capped(_bv)
        except Exception:
            pass
    return _FREE_429_DEFAULT


def _free_bucket_retry_after(free_model: str, fallback: str = "") -> str:
    """Retry-After effectif : reset du bucket IP journalier, sinon fallback.

    Le ledger connaît le prochain minuit UTC des IP épuisées. Il est plus
    précis que le dernier header vu (surtout si la dernière tentative était
    un 429 transitoire ou une autre IP). Fail-open : fallback tel quel.
    """
    try:
        pool = _free_ip_pool
        if pool is not None and hasattr(pool, "quota_bucket_reset"):
            reset_at = pool.quota_bucket_reset(free_model)
            if reset_at:
                secs = int(max(1.0, float(reset_at) - time.time()))
                return str(secs)
    except Exception:
        pass
    return str(fallback or "")


# [PC-5 — audit routabilité 2026-09-08] Le 429 free suit le COMPTE/modèle,
# pas l'IP (F5) : tant que tout le trafic vise un seul modèle upstream, la
# diversité des 6 tunnels ne sert à rien. `free_model_spread: true` +
# `free_model_candidates: {paid: [free...]}` répartit en round-robin.
_free_model_rr: dict[str, int] = {}
_free_429_by_model: dict[str, int] = {}


def _free_substitution_policy() -> str:
    try:
        return _cfg_settings.get_free_substitution_policy()
    except Exception:
        return "homonym"


def _free_target_allowed(paid_model: str, target: str) -> bool:
    try:
        return _cfg_settings.free_target_allowed(paid_model, target, _free_substitution_policy())
    except Exception:
        return False


def _known_free_model(model_id: str) -> bool:
    """Vrai si ``model_id`` est un free réellement connu (pas juste un suffixe)."""
    mid = str(model_id or "").strip().lower()
    if not mid:
        return False
    try:
        if _cfg_live.is_removed(mid):
            return False
    except Exception:
        pass
    try:
        if mid in (getattr(_cfg_settings, "FREE_MODELS", None) or set()):
            return True
    except Exception:
        pass
    try:
        if mid in (MODELS or {}):
            return str(mid).endswith("-free")
    except Exception:
        pass
    return False


def _free_candidates_for(paid_model: str) -> list:
    """Liste des modèles free AUTORISÉS pour ``paid_model`` (config + politique)."""
    try:
        cands = (IP_ROTATION or {}).get("free_model_candidates") or {}
        lst = cands.get(paid_model)
        if isinstance(lst, list) and lst:
            out = []
            for m in lst:
                ms = str(m or "").strip()
                if ms and _free_target_allowed(paid_model, ms):
                    out.append(ms)
            return out
    except Exception:
        pass
    return []


def _free_candidate_chain(paid_model: str, base: str) -> list:
    """Chaîne ordonnée des frees autorisés pour ``paid_model``.

    ``base`` est **toujours** premier : il vient de ``_resolve_free_model``
    (entrée explicite de ``free_model_map``, homonyme ou id déjà free), donc
    il est autoritaire même si la politique ne l'aurait pas retenu comme
    candidat automatique. Les candidats supplémentaires viennent de
    ``free_model_candidates`` et restent filtrés par la politique (pas de saut
    de famille Mimo→DeepSeek en ``homonym``).

    Bug mesuré le 2026-10-29 : ``big-pickle`` et ``glm-5.1 → free`` rendaient
    une chaîne vide ; le garde strict_free en concluait « toutes les stations
    épuisées » et fabriquait un 429 sans appel upstream.
    """
    try:
        chain: list = []
        _base = str(base or "").strip()
        if _base:
            chain.append(_base)
        for m in _free_candidates_for(paid_model):
            ms = str(m or "").strip()
            if ms and ms not in chain and _free_target_allowed(paid_model, ms):
                chain.append(ms)
        return chain
    except Exception:
        return []


def _free_min_retry_after(models) -> str:
    """Plus petit `Retry-After` restant parmi les cooldowns de `models`.

    Sert le refus fast-fail strict_free : au lieu de marteler un bucket
    trial-mort (chaque 429 re-arme 6 h et repousse la récupération à l'infini),
    on refuse sans appel amont avec le vrai délai restant. Fail-soft : "".
    """
    try:
        import time as _t

        now = _t.monotonic()
        best = None
        with _free_cooldown_lock:
            for m in models or []:
                stations: list[Any] = []
                try:
                    pool = _free_ip_pool
                    stations = list(getattr(pool, "_stations", None) or []) if pool else []
                except Exception:
                    stations = []
                keys = []
                try:
                    for st in stations:
                        try:
                            keys.append(_free_cooldown_key(m, st))
                        except Exception:
                            continue
                    if not keys:
                        keys.append(_free_cooldown_key(m, None))
                except Exception:
                    continue
                for k in keys:
                    try:
                        exp = float(_free_model_cooldowns.get(k, 0.0) or 0.0)
                    except Exception:
                        continue
                    if exp > now:
                        rem = exp - now
                        if best is None or rem < best:
                            best = rem
        # [reliability P0] Un backoff modèle global est un vrai délai de
        # reprise : le Retry-After doit le refléter, pas rester vide.
        try:
            _pool = _free_ip_pool
            if _pool is not None and hasattr(_pool, "model_global_remaining"):
                for m in models or []:
                    _rem = float(_pool.model_global_remaining(m) or 0.0)
                    if _rem > 0 and (best is None or _rem < best):
                        best = _rem
        except Exception:
            pass
        if best is None:
            return ""
        try:
            return str(max(1, int(best)))
        except Exception:
            return ""
    except Exception:
        return ""


async def _wait_for_fresh_free(models, timeout_s: float = 45.0, poll_s: float = 3.0, sleep_fn=None) -> bool:
    """[strict_free no-block] Attendre une IP fraîche au lieu de refuser.

    Quand tous les buckets (modèle, IP) sont trial-morts : demander des
    rotations (no-op si gel AUTH/événement amont — pilotage interne) puis
    attendre (borné) qu'une clé fraîche apparaisse — rotation aboutie
    (IP neuve = bucket neuf) ou expiry d'un cooldown court. Rend True dès
    qu'un modèle de la chaîne redevient servable ; False si rien ne bouge
    (le refus honnête reste alors la seule option — strict_free sans
    jambe paid, l'amont dit non partout).
    """
    _sleep = sleep_fn or asyncio.sleep
    stations: list[Any] = []
    try:
        pool = _free_ip_pool
        stations = list(getattr(pool, "_stations", None) or []) if pool else []
    except Exception:
        pool, stations = None, []
    # [quota-ledger 2026-11-01] Toutes les IPs routables ont leur bucket
    # journalier épuisé : attendre 45 s une rotation qui échoue ne rend pas de
    # quota et bloque le client. On rend False tout de suite ; la prochaine
    # requête profitera d'une IP fraîche si une rotation aboutit entre-temps.
    try:
        if pool is not None and hasattr(pool, "all_usable_buckets_exhausted"):
            if models and all(pool.all_usable_buckets_exhausted(m) for m in models):
                return False
    except Exception:
        pass
    # Nudge ciblé : seules les stations mortes pour cette chaîne (les
    # saines gardent leur bonne IP — une rotation leur ferait perdre un
    # bucket vivant + coûterait un AUTH NordVPN pour rien).
    # [reliability P0] Une limite modèle globale (429 sur plusieurs IP) ne
    # se répare pas en tournant : on attend sans brûler d'IP.
    _global_wait = 0.0
    try:
        if pool is not None:
            _global_wait = max((pool.model_global_remaining(m) for m in (models or [])), default=0.0)
    except Exception:
        _global_wait = 0.0
    if pool is not None and stations and _global_wait <= 0:
        for st in stations:
            _dead_here = False
            try:
                for m in models or []:
                    try:
                        if _free_trial_dead_active(m, st):
                            _dead_here = True
                            break
                        if hasattr(pool, "model_ip_bad") and pool.model_ip_bad(m, st):
                            _dead_here = True
                            break
                    except Exception:
                        continue
                if not _dead_here:
                    try:
                        if not pool._station_usable(st, exclude_approaching=False):
                            _dead_here = True
                    except Exception:
                        pass
            except Exception:
                _dead_here = False
            if _dead_here:
                try:
                    pool._launch_rotation(st)
                except Exception:
                    pass
    try:
        import time as _t

        deadline = _t.monotonic() + max(1.0, float(timeout_s or 45.0))
    except Exception:
        return False
    while True:
        try:
            for m in models or []:
                try:
                    if not _free_stations_exhausted(m):
                        return True
                except Exception:
                    return True
        except Exception:
            pass
        try:
            remaining = deadline - _t.monotonic()
        except Exception:
            return False
        if remaining <= 0:
            break
        try:
            await _sleep(min(float(poll_s or 3.0), remaining))
        except Exception:
            break
    return False


def _resolve_free_model(paid_model: str):
    """Résout le modèle free cible pour `paid_model` (O1 : effet prouvé).

    Priorité : une entrée **explicite** de ``FREE_MODEL_MAP`` est souveraine
    (décision humaine, comme ``custom_routes``) et n'est jamais filtrée par la
    politique. Celle-ci ne s'applique qu'aux candidats **automatiques** :
    homonyme ``X → X-free`` et ``free_model_candidates`` (même famille
    seulement en mode ``family``, jamais de saut de famille Mimo→DeepSeek).

    Défaut (`free_model_spread` faux/absent) : `FREE_MODEL_MAP` historique.
    Spread actif + ≥ 2 candidats : round-robin par requête — 2 requêtes
    consécutives ne touchent pas le même modèle upstream.

    [strict_free 2026-10-24] Trial-dead aware : si le pick (base ou spread)
    est épuisé sur toutes les stations (`_free_stations_exhausted`) mais un
    autre candidat de la chaîne (`_free_candidate_chain`) est vivant, on
    bascule dessus au resolve — toutes les jambes (non-stream + 4 streams)
    en profitent sans changer leur boucle. Fail-soft : repli historique.
    """
    policy = _free_substitution_policy()
    base = FREE_MODEL_MAP.get(paid_model)
    if base:
        _debug(f"  [free] mapping explicite {paid_model!r} → {base!r} (politique {policy!r} non filtrante)")
    if not base:
        # Homonyme auto : X → X-free, seulement si ce free existe vraiment.
        mid = str(paid_model or "").strip().lower()
        if mid and not mid.endswith("-free") and _known_free_model(f"{mid}-free"):
            base = f"{mid}-free"
    if not base:
        for cand in _free_candidates_for(paid_model):
            if _free_target_allowed(paid_model, cand):
                base = cand
                break
    if not base:
        # [Fix compaction free/paid] Un id DÉJÀ free (``-free`` / pool découvert)
        # est sa propre cible : sans ce repli, ``resolve`` renvoyait None et la
        # jambe free était sautée pour ces modèles — ils partaient sur la
        # machinerie payante alors qu'ils n'exigent aucune clé (d'où des
        # ``FreeTierError`` « free tier can only be used from within OpenCode »).
        if _is_free_model_route(paid_model):
            base = paid_model
        else:
            return None
    try:
        spread = bool((IP_ROTATION or {}).get("free_model_spread", False))
    except Exception:
        spread = False
    if not spread:
        pick = base
    else:
        cands = _free_candidates_for(paid_model)
        if len(cands) < 2:
            # Repli : candidats indexés par le free lui-même (cas big-pickle).
            cands = _free_candidates_for(base)
        if len(cands) < 2:
            pick = base
        else:
            idx = _free_model_rr.get(paid_model, 0) % len(cands)
            _free_model_rr[paid_model] = idx + 1
            pick = cands[idx]
    # Bascule trial-mort : ne pas envoyer sur un bucket cliniquement mort
    # quand un frère est vivant. Guard boot (pool sans stations) : on garde
    # le pick historique pour ne pas casser les tests/boot.
    try:
        pool = _free_ip_pool
        has_stations = bool(pool is not None and list(getattr(pool, "_stations", None) or []))
    except Exception:
        has_stations = False
    if has_stations:
        try:
            if _free_stations_exhausted(pick):
                for alt in _free_candidate_chain(paid_model, pick):
                    if alt == pick:
                        continue
                    try:
                        if not _free_stations_exhausted(alt):
                            _debug(f"  [free] failover resolve {pick!r} (trial-mort) → {alt!r} pour {paid_model!r}")
                            return alt
                    except Exception:
                        continue
        except Exception:
            pass
    return pick


def _note_free_429(model: str) -> None:
    """Compteur `free_429_by_model` (PC-5) : le 429 suit le modèle."""
    try:
        _free_429_by_model[model] = int(_free_429_by_model.get(model, 0)) + 1
    except Exception:
        pass


# ── [ALIGNEMENT 2026-10-20] Incidents « flux amont vide » ────────────────────
#
# Un amont qui répond 200 puis ne produit AUCUN octet est renvoyé aujourd'hui
# au client en HTTP 200 accompagné d'un événement SSE `error` (V5.1, ouvert).
# Le corriger demande de déplacer la décision du 200 après un peek de contenu,
# ce qui touche les quatre chemins de streaming : trop risqué sans amont
# factice. En attendant, l'incident doit au moins être **mesurable** — sans
# compteur, on ne sait ni sa fréquence, ni les modèles touchés, ni s'il se
# concentre sur une station. C'est la donnée qui décidera de la priorité.
_EMPTY_STREAM_INCIDENTS: dict = {}
_EMPTY_STREAM_MAX_KEYS = 200


def _note_empty_stream(model: str, leg: str = "paid") -> None:
    """Incrémente le compteur d'incidents « aucun octet amont », fail-soft.

    Clé = ``leg|model``. Deux dimensions seulement, et c'est délibéré : ce sont
    les deux qui sont **toujours connues** au point d'émission. Y ajouter la
    station supposerait de la lire à cet endroit précis (contexte de tâche,
    pool, égress) et risquerait d'inventer une valeur — un compteur faux est
    pire qu'un compteur grossier.
    """
    try:
        key = f"{str(leg or '?')}|{str(model or '?')}"
        if key not in _EMPTY_STREAM_INCIDENTS and len(_EMPTY_STREAM_INCIDENTS) >= _EMPTY_STREAM_MAX_KEYS:
            return  # borne dure : on préfère perdre une clé rare à une fuite
        _EMPTY_STREAM_INCIDENTS[key] = int(_EMPTY_STREAM_INCIDENTS.get(key, 0)) + 1
    except Exception:
        pass


def empty_stream_stats() -> dict:
    """Vue triée des incidents « flux amont vide » (pour /health)."""
    try:
        return dict(sorted(_EMPTY_STREAM_INCIDENTS.items(), key=lambda kv: -kv[1]))
    except Exception:
        return {}


def _sweep_free_cooldowns() -> int:
    """[plan 18/08 §4.2] Drop expired (model, IP) cooldown entries.

    Without a periodic sweep the map grows without bound: each rotation
    leaves the previous IP's key behind (expiry is only cleaned lazily on
    that exact key's next lookup). Run on the lifespan background tick —
    the len()>32 guard in _set_free_cooldown remains a soft-limit for
    transient bursts between ticks.
    """
    with _free_cooldown_lock:
        removed = _sweep_free_cooldowns_locked()
    if removed:
        _debug(f"  [cooldown] swept {removed} expired free-cooldown entries")
    return removed


def _sweep_free_cooldowns_locked(now: float | None = None) -> int:
    """[PLAN-corrections-429 P7] Lock-held variant: caller owns _free_cooldown_lock."""
    if now is None:
        now = time.monotonic()
    expired = [k for k, t in _free_model_cooldowns.items() if t <= now]
    for k in expired:
        del _free_model_cooldowns[k]
        _free_cooldown_scope.pop(k, None)
    return len(expired)


def _set_free_cooldown(free_model: str, seconds: float, station=None, scope: str = "") -> None:
    key = _free_cooldown_key(free_model, station)
    expiry = time.monotonic() + seconds
    with _free_cooldown_lock:
        # soft-limit ([plan 18/08 §4.2]): the periodic _sweep_free_cooldowns is
        # the real memory bound; this only avoids a burst between two ticks.
        if len(_free_model_cooldowns) > 32:
            _sweep_free_cooldowns_locked()
        _free_model_cooldowns[key] = expiry
        if scope:
            _free_cooldown_scope[key] = scope
        else:
            # Une décision fraîche sans scope remplace l'ancien : un scope
            # trial-mort ne doit jamais survivre au cooldown qui l'a posé
            # (clé réutilisée après rotation tardive, cascade sentinelle…).
            _free_cooldown_scope.pop(key, None)
    _log(f"  FREE COOLDOWN: {key} for {seconds:.0f}s" + (f" scope={scope}" if scope else ""))


def _free_cooldown_active(free_model: str, station=None) -> bool:
    key = _free_cooldown_key(free_model, station)
    with _free_cooldown_lock:
        expiry = _free_model_cooldowns.get(key, 0.0)
        if expiry > 0 and time.monotonic() < expiry:
            return True
        if expiry > 0:
            del _free_model_cooldowns[key]
            _free_cooldown_scope.pop(key, None)
    return False


# Scope du 429 ayant posé chaque cooldown : "trial-exhausted" (bucket trial
# per-IP cliniquement mort — aucun reset annoncé, cf. FreeUsageLimitError
# mesuré en prod), "rate-limited", "transient" ou "" (inconnu/historique).
# Même verrou que les cooldowns, purgé avec eux (sweep + lazy-delete).
_free_cooldown_scope: dict[str, str] = {}


def _trial_dead_cooldown_seconds() -> float:
    """Durée du cooldown trial-mort (bucket per-IP épuisé, sans reset).

    `ip_rotation.trial_dead_cooldown_s`, défaut 21600 s (6 h), clamp
    [0, 86400]. 0 = désactivé (repli : cooldowns courts historiques).
    Hot-reloadé à chaque lecture (pas de redémarrage).
    """
    try:
        v = float(yaml_get("ip_rotation", "trial_dead_cooldown_s", 21600.0))
    except (TypeError, ValueError):
        return 21600.0
    if v <= 0:
        return 0.0
    return max(60.0, min(v, 86400.0))


def _free_trial_dead_active(free_model: str, station=None) -> bool:
    """Vrai si la clé (modèle, IP) est en cooldown trial-mort.

    Fail-soft : toute erreur → False (comportement historique : la clé
    est (re)frappée, jamais de fail-closed inventé ici).
    """
    try:
        key = _free_cooldown_key(free_model, station)
    except Exception:
        return False
    try:
        with _free_cooldown_lock:
            if _free_cooldown_scope.get(key) != "trial-exhausted":
                return False
            expiry = _free_model_cooldowns.get(key, 0.0)
            if expiry > 0 and time.monotonic() < expiry:
                return True
            if expiry > 0:
                del _free_model_cooldowns[key]
            _free_cooldown_scope.pop(key, None)
    except Exception:
        return False
    return False


def _trial_dead_stations(free_model: str) -> set:
    """Stations/endpoints dont la clé (modèle, IP courante) est trial-morte.

    Sert à SAUTER ces egress en premier (pas à les bannir : en repli,
    quand rien d'autre ne sert, on les retente — early-recovery amont
    toujours possible). Ensemble vide = comportement historique exact.
    Couvre les stations docker ET les endpoints SOCKS5 statiques (objets
    vivants de la pool, jamais de copies — l'identité objet compte pour
    les `excluded` des picks).
    """
    try:
        pool = _free_ip_pool
        stations = list(getattr(pool, "_stations", None) or [])
        if pool is not None and getattr(pool, "socks5_mode", False):
            try:
                stations += list(pool._socks5_enabled_eps() or [])
            except Exception:
                pass
    except Exception:
        return set()
    dead = set()
    for st in stations:
        try:
            # [audit 2026-10-30] Exclude ANY active (model, IP) cooldown, not
            # just the long trial-exhausted scope. A 30/120 s rate-limit
            # cooldown used to be re-selected, wasting the attempt and
            # re-arming the cooldown.
            if st is not None and (
                _free_trial_dead_active(free_model, st)
                or _free_cooldown_active(free_model, st)
                or (
                    pool is not None
                    and hasattr(pool, "model_ip_bad")
                    and pool.model_ip_bad(free_model, st)
                )
            ):
                dead.add(st)
        except Exception:
            continue
    return dead


def _free_attempt_station():
    """The station that served the current free attempt (ContextVar).

    ``None`` when the attempt went direct or no free attempt is running
    — callers then fall back to the active/last-used station.
    """
    attempt = _current_free_attempt.get()
    return attempt.get("station") if attempt else None


def _is_watchdog_cancelled(station) -> bool:
    """[plan 18/08 §am.22/piège 19] was THIS task cancelled by the
    egress-death watchdog (pool.cancel_streams on a confirmed-dead tunnel)?

    The stream registry is OPTIONAL pool protocol: a pool double without it
    can never classify (False) — the request path must not depend on it.
    Sync and pure (id-marker lookups), safe to call mid-handler.
    """
    pool = _free_ip_pool
    if station is None or pool is None:
        return False
    return getattr(pool, "is_watchdog_cancelled", lambda *a, **k: False)(station, asyncio.current_task())


def _record_station_quality(
    station,
    ip: str,
    duration_ms: float,
    status: int | None,
    *,
    latency: bool = True,
    model: str = "",
) -> None:
    """Alimente le score qualité + le breaker superviseur (fail-soft total).

    ``latency=False`` pour un non-streaming : ``duration_ms`` est la durée
    totale du completion, pas un TTFB. Elle doit compter pour le succès/429
    mais pas pour la latence de la station (sinon une réponse longue passe
    pour un tunnel lent).

    [reliability P0] ``model`` alimente la santé (modèle, IP) utilisée pour
    distinguer une mauvaise IP d'un quota réellement consommé.
    """
    try:
        sid = int(getattr(station, "_station", -1))
    except Exception:
        return
    if sid < 1:
        return
    try:
        from free.quality import get_quality_registry

        get_quality_registry().observe(sid, str(ip or "unknown"), float(duration_ms), status, latency=latency)
    except Exception:
        pass
    try:
        code = int(status or 0)
    except (TypeError, ValueError):
        code = 0
    if model and 200 <= code < 300:
        try:
            pool = _free_ip_pool
            if pool is not None and hasattr(pool, "note_model_ip"):
                pool.note_model_ip(model, station, code, ip=str(ip or "unknown"))
        except Exception:
            pass
    try:
        import shared_state as _ss_q

        for sup in getattr(_ss_q, "station_supervisors", None) or []:
            if int(getattr(sup, "station", -1)) != sid:
                continue
            try:
                code = int(status) if status is not None else 0
                if 200 <= code < 500:
                    sup.record_success()
                elif code >= 500:
                    sup.record_failure()
            except Exception:
                pass
            break
    except Exception:
        pass


def _record_free_completion(
    station,
    ip: str,
    duration_ms: float,
    output_tokens: int,
    *,
    success: bool = True,
    stop_reason: str | None = None,
    server_host: str | None = None,
) -> None:
    """Enregistre le débit réel (tok/s) d'un flux free terminé.

    Le TTFB seul ne dit pas si une IP génère vite : une IP à 1 tok/s peut
    avoir un excellent premier octet. Fail-soft total : la qualité ne doit
    jamais casser le chemin de requête."""
    try:
        sid = int(getattr(station, "_station", -1))
    except Exception:
        return
    if sid < 1:
        return
    host = server_host or getattr(station, "_current_host", None) or getattr(station, "current_host", None)
    try:
        from free.quality import get_quality_registry

        get_quality_registry().observe_completion(
            sid,
            str(ip or "unknown"),
            float(duration_ms or 1.0),
            int(output_tokens or 0),
            success=success,
            stop_reason=stop_reason,
            server_host=host,
        )
    except Exception:
        pass
    # Rotation anticipée qualité : après la mesure, jamais avant.
    try:
        pool = _free_ip_pool
        if pool is not None and hasattr(pool, "on_quality_completion"):
            pool.on_quality_completion(station, str(ip or "unknown"), success=success)
    except Exception:
        pass


def _free_egress_candidates(pool=None) -> list:
    """Tous les egress réellement sélectionnables (NordVPN + WARP/proxys).

    Le préflight historique ne regardait que ``_stations`` (NordVPN) : avec
    six stations en cooldown, il renvoyait un 429 client alors que WARP ou le
    pool public était encore sain. Cette liste unifiée évite ce faux 429.
    """
    pool = pool if pool is not None else _free_ip_pool
    if not pool:
        return []
    selected = {
        str(name or "").strip().lower()
        for name in (getattr(pool, "_egress_providers", None) or [])
        if str(name or "").strip()
    }
    out: list = []
    seen: set[int] = set()

    def _add(item) -> None:
        if item is None or id(item) in seen:
            return
        seen.add(id(item))
        out.append(item)

    if "nordvpn" in selected or not selected:
        for station in getattr(pool, "_stations", None) or []:
            try:
                if pool._station_usable(station, exclude_approaching=False):
                    _add(station)
            except Exception:
                continue
    include_socks = bool(selected & {"warp", "proxies"}) or bool(
        getattr(pool, "socks5_mode", False)
    )
    if include_socks:
        try:
            endpoints = list(pool._socks5_enabled_eps())
        except Exception:
            endpoints = []
        for endpoint in endpoints:
            try:
                matcher = getattr(pool, "_provider_matches", None)
                if callable(matcher):
                    provider = "warp" if matcher(endpoint, "warp") else "proxies"
                else:
                    provider = str(getattr(endpoint, "provider", "") or "proxies").lower()
                    if provider in ("public", "static"):
                        provider = "proxies"
                if selected and provider not in selected:
                    continue
                usable = getattr(pool, "_socks5_usable", None)
                if callable(usable) and not usable(endpoint, exclude_approaching=False):
                    continue
                _add(endpoint)
            except Exception:
                continue
    return out


def _free_stations_exhausted(free_model: str) -> bool:
    """True when NO selected egress can serve a fresh free attempt.

    Un egress est épuisé quand son tunnel est down, bad-marké par un 429
    récent, ou quand la clé (modèle, IP) de son IP courante est encore en
    cooldown. Prend en compte NordVPN, WARP et les proxys publics/statiques.
    """
    pool = _free_ip_pool
    if not pool:
        return True
    selected = {
        str(name or "").strip().lower()
        for name in (getattr(pool, "_egress_providers", None) or [])
        if str(name or "").strip()
    }
    if "direct" in selected:
        return False
    if getattr(pool, "any_rotation_in_flight", lambda: False)():
        return False
    for station in _free_egress_candidates(pool):
        try:
            if _free_cooldown_active(free_model, station):
                continue
            if hasattr(pool, "model_ip_bad") and pool.model_ip_bad(free_model, station):
                continue
            if hasattr(pool, "model_bucket_usable") and not pool.model_bucket_usable(
                free_model, station
            ):
                continue
            return False
        except Exception:
            continue
    return True


def _free_cooldown_remaining(free_model: str, station=None) -> float:
    """Secondes restantes du cooldown (0 si inactif). Lecture seule."""
    key = _free_cooldown_key(free_model, station)
    with _free_cooldown_lock:
        expiry = _free_model_cooldowns.get(key, 0.0)
    try:
        return max(0.0, float(expiry) - time.monotonic())
    except Exception:
        return 0.0


def _free_preflight_retry_after(model_id: str, *, min_wait: float = 5.0) -> float | None:
    """Délai (s) si AUCUNE station chaude ne peut servir AUCUN candidat free.

    [2026-10-25] Sert à refuser AVANT d'ouvrir le flux SSE : les en-têtes SSE
    étant déjà partis, le refus arrivait en HTTP 200 + ``data: {"error":…}`` et
    le client affichait du JSON brut. Ici le client reçoit un vrai 429 lisible.

    Ne conclut jamais dans les cas ambigus :
      * ``strict_free`` désactivé -> None (un repli payant reste possible) ;
      * pool absent/désactivé -> None ;
      * aucune station chaude (warmup/erreur) -> None : le chemin normal
        répond 503 ``vpn_warming``, plus juste qu'un 429 ;
      * rotation en vol -> None (une IP fraîche peut arriver) ;
      * un couple (modèle, station) sans cooldown -> None ;
      * le cooldown le plus court expire dans < ``min_wait`` -> None
        (laisser le chemin normal tenter, il passera).
    """
    try:
        if not bool((IP_ROTATION or {}).get("strict_free", False)):
            return None
    except Exception:
        return None
    # [2026-11-01] En mode direct, le ledger VPN ne doit pas bloquer le
    # preflight : l'IP résidentielle/mobile a son propre bucket, hors pool.
    try:
        if _free_proxy_mode() == "direct":
            return None
    except Exception:
        pass
    pool = _free_ip_pool
    if pool is None or not getattr(pool, "enabled", False):
        return None
    try:
        base = _resolve_free_model(model_id)
    except Exception:
        base = None
    if not base:
        return None
    # [quota-ledger 2026-11-01] Toutes les IPs routables sont épuisées : le
    # reset du ledger est la vérité (minuit UTC), plus précise que le
    # cooldown modèle-global (garde anti-churn) ou un Retry-After transitoire.
    # On le vérifie AVANT `_mg` et avant le bypass « rotation en vol ».
    try:
        if hasattr(pool, "all_usable_buckets_exhausted") and pool.all_usable_buckets_exhausted(base):
            _br = pool.quota_bucket_reset(base) if hasattr(pool, "quota_bucket_reset") else None
            if _br:
                return max(float(min_wait), float(_br) - time.time())
    except Exception:
        pass
    # Un bucket frais (IP neuve) prime sur le cooldown modèle-global : ce
    # dernier ne doit pas masquer une station déjà servable.
    try:
        if not _free_stations_exhausted(base):
            return None
    except Exception:
        pass
    # [fix 2026-11-01] Limite modèle globale : à vérifier AVANT la liste des
    # stations « chaudes » ET avant le bypass « rotation en vol ». Quand tous
    # les egress sont déjà 429 pour ce modèle, `stations` est vide et une
    # rotation ne peut rien changer : l'ancien ordre rendait None, ouvrait le
    # flux SSE puis renvoyait un empty stream au client officiel. On doit
    # renvoyer un vrai 429 lisible.
    try:
        _mg = pool.model_global_remaining(base) if hasattr(pool, "model_global_remaining") else 0.0
        if _mg > 0:
            return max(float(min_wait), _mg)
    except Exception:
        pass
    try:
        if getattr(pool, "any_rotation_in_flight", lambda: False)():
            return None
    except Exception:
        return None
    selected = {
        str(name or "").strip().lower()
        for name in (getattr(pool, "_egress_providers", None) or [])
        if str(name or "").strip()
    }
    if "direct" in selected:
        return None
    stations = _free_egress_candidates(pool)
    if not stations:
        return None
    try:
        chain = _free_candidate_chain(model_id, base)
    except Exception:
        chain = [base]
    waits: list[float] = []
    for m in chain:
        for st in stations:
            _ip_block = 0.0
            try:
                if hasattr(pool, "model_bucket_usable") and not pool.model_bucket_usable(m, st):
                    _br = pool.quota_bucket_reset(m) if hasattr(pool, "quota_bucket_reset") else None
                    waits.append(max(1.0, float(_br) - time.time()) if _br else float(min_wait))
                    continue
            except Exception:
                pass
            try:
                if hasattr(pool, "model_ip_block_remaining"):
                    _ip_block = pool.model_ip_block_remaining(m, st)
            except Exception:
                _ip_block = 0.0
            if not _free_cooldown_active(m, st) and _ip_block <= 0:
                return None
            # [audit 2026-10-30] A transient cooldown (5xx / "Endpoint is
            # unavailable") is not a quota exhaustion. The old preflight
            # reported a fake 429 "quota exhausted" for it.
            try:
                _key = _free_cooldown_key(m, st)
                with _free_cooldown_lock:
                    _scope = _free_cooldown_scope.get(_key, "")
                if _scope == "transient":
                    return None
            except Exception:
                pass
            waits.append(max(_free_cooldown_remaining(m, st), _ip_block))
    if not waits:
        return None
    shortest = min(waits)
    if shortest < float(min_wait):
        return None
    return shortest


def _free_preflight_response(wait_s: float, *, anthropic: bool):
    """429 JSON propre (le seul format qu'un client affiche lisiblement)."""
    reason = _client_429_reason()
    _count_client_429(reason)
    msg = "Free quota exhausted on all VPN stations."
    try:
        if wait_s >= 1:
            msg += f" Retry in {int(wait_s)}s."
    except Exception:
        pass
    if anthropic:
        resp = _anthropic_error(429, msg, "rate_limit_error", reason=reason)
    else:
        resp = _openai_error(429, msg, "rate_limit_error", reason=reason)
    try:
        resp.headers["X-Free-Reason"] = reason
        if wait_s >= 1:
            resp.headers["Retry-After"] = str(int(wait_s))
    except Exception:
        pass
    return resp


def _free_preflight_inline_wait_s() -> float:
    """Budget d'attente interne du preflight (secondes).

    Un 429 « quota épuisé, retry dans 50 s » n'aide pas un client desktop qui
    affiche l'erreur immédiatement. Quand le délai est court, le proxy attend
    lui-même puis réessaie : le client ne voit ni 429 ni attente imposée.
    """
    try:
        value = yaml_get("free", "preflight_inline_wait_s", 30)
        return max(0.0, min(120.0, float(value)))
    except Exception:
        return 30.0


async def _free_preflight_gate(model_id: str, *, route: str):
    """Preflight free : attend les cooldowns courts, 429 seulement au-delà.

    Retourne une ``Response`` 429 quand aucune station ne peut servir dans le
    budget d'attente interne, sinon ``None`` (la requête continue).
    """
    wait = _free_preflight_retry_after(model_id)
    if wait is None:
        return None
    budget = _free_preflight_inline_wait_s()
    deadline = time.monotonic() + budget
    while budget > 0:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or wait > max(1.0, remaining):
            break
        _log(
            f"  [free-preflight] {route} : attente interne {wait:.0f}s "
            f"au lieu d'un 429 client (model={model_id!r})"
        )
        await asyncio.sleep(wait + 0.25)
        wait = _free_preflight_retry_after(model_id)
        if wait is None:
            _log(f"  [free-preflight] {route} : station disponible après attente interne")
            return None
    if wait is None:
        return None
    _log(
        f"  [free-preflight] {route} 429 : aucune station libre "
        f"(retry {wait:.0f}s) model={model_id!r}"
    )
    return _free_preflight_response(wait, anthropic=(route == "messages"))


def _mark_free_stations_429(
    free_model: str,
    retry_after: str = "",
    stations=None,
    forced_pool=None,
    record_global: bool = True,
    body=None,
) -> None:
    """[PLAN-corrections-429 G1/G3/G5] Action 429 immédiate par station.

    Chaque station listée est traitée INDÉPENDAMMENT : cooldown si
    ``on_429_action`` inclut cooldown, rotation si elle inclut rotate.
    ``stations=None`` → la station de la tentative courante
    (``_free_attempt_station``). Les autres stations continuent de servir.

    [PC-5] le 429 suit le modèle (compte), pas l'IP : compteur
    ``_free_429_by_model`` incrémenté ici (point de passage unique
    stream + non-stream).

    [fix rotation-storm] ``body`` = corps du 429 amont, quand l'appelant a
    pu le lire. Il décide si le 429 est un VRAI quota per-IP (rotation
    d'IP utile) ou une surcharge serveur transitoire
    (``is_free_quota_failure``). ``body=None`` (EOF/flux vide, appelants
    historiques) → on garde le comportement d'avant : quota présumé,
    rotation autorisée. ``body`` fourni et SANS motif quota → pas de
    rotation (l'IP neuve serait rejetée pareil) et cooldown court : on ne
    punit pas une station pour une panne amont passagère.
    """
    # [FIX EOF nu] ``record_global=False`` pour une fermeture de flux (EOF réseau) :
    # ce n'est PAS un signal de quota upstream. Sans ce garde-fou, chaque tentative
    # d'un flux vide alimente le compteur global 429 (seuil 10 / fenêtre 30 s) et une
    # rafale de flux vides ouvre le coupe-circuit global → 503 pour TOUT le trafic,
    # payant inclus. Mesuré : 3 requêtes à flux vide (12 tentatives) suffisaient.
    # Le cooldown et la rotation de la station sont conservés (c'est la remédiation
    # utile quand un tunnel meurt) ; seul le COMPTAGE 429 est court-circuité.
    if record_global:
        _record_global_429()
        _note_free_429(free_model)
    # [fix rotation-storm] Un 429 « Endpoint is unavailable » (surcharge amont
    # transitoire) n'a RIEN à voir avec le quota per-IP : rotater consomme des IP
    # neuves + des handshakes AUTH NordVPN pour rien → rafale → throttling compte
    # NordVPN → stations en erreur → boucle auto-destructrice. ``quota_flag`` est
    # False pour un 429 transitoire → on saute la rotation (cf. FreeIPPool).
    # ``body=None`` (EOF, appelants sans corps) → True (comportement historique).
    # [audit 2026-10-30] Empty body must behave like None: a real quota 429
    # without a body was classified transient (`body=""`) and never rotated,
    # while `body=None` rotated. Same signal -> same decision.
    _body_empty = body is None or (isinstance(body, str) and not body.strip())
    quota_flag = True if _body_empty else _is_free_quota_failure(429, body)
    # [T322 / constitution XVIII] Un 429 sur une requête dont le wire n'est
    # pas conforme ne prouve rien sur le quota de l'IP. On ne rotationne pas,
    # on ne marque pas le bucket : l'IP est brûlée 24 h par note_model_ip.
    _format_ok = True
    try:
        _format_ok = bool(_free_format_ok.get())
    except Exception:
        _format_ok = True
    _format_429 = bool(not _format_ok)
    if _format_429:
        quota_flag = False
        _log(
            f"  FREE {free_model!r} 429 format/wire — IP brûlée 24 h, "
            "pas de rotation quota (constitution XVIII)"
        )
    # [quota-ledger 2026-11-01] `FreeUsageLimitError` = bucket (IP, jour UTC)
    # avec un Retry-After qui pointe vers 00:00 UTC. On le marque dans le
    # ledger ; le cooldown station reste borné par le Retry-After (ou 6 h si
    # absent) pour couvrir la rotation, mais le ledger est la source de vérité.
    _scope = ""
    try:
        if body:
            from core.errors import free_quota_scope as _fq_scope

            _scope = _fq_scope(429, body) or ""
    except Exception:
        _scope = ""
    if stations is None:
        stations = [_free_attempt_station()]
    pool = _free_ip_pool
    # [quota-ledger 2026-11-01] L'IP de la tentative peut avoir changé si la
    # station a roté entre le POST et la lecture du 429. On privilégie l'IP
    # réellement utilisée (ContextVar) pour ne pas marquer la mauvaise.
    _attempt_ip = ""
    try:
        _attempt_ip = str((_current_free_attempt.get() or {}).get("ip") or "").strip()
    except Exception:
        _attempt_ip = ""
    # [quota-ledger 2026-11-01] Le bucket serveur est (IP, jour UTC) :
    # un `FreeUsageLimitError` marque CETTE IP jusqu'à son reset, pas le
    # modèle global. Le cooldown modèle-global reste réservé au cas
    # « plusieurs IP distinctes échouent » (détecté dans note_model_ip).
    # On transmet le corps et le Retry-After pour que le ledger puisse
    # poser le bon reset_at.
    try:
        _ra_secs = _free_429_cooldown_seconds(retry_after, body if isinstance(body, str) else None)
    except Exception:
        _ra_secs = 0.0
    # Pour le ledger : ne PAS transmettre le défaut 120 s quand l'amont n'a
    # annoncé aucune durée. Un `FreeUsageLimitError` sans header doit être
    # calé sur le prochain minuit UTC, pas sur un cooldown court.
    _ra_for_ledger: float | None = None
    if (retry_after or "").strip():
        _ra_for_ledger = _ra_secs
    elif isinstance(body, str) and body:
        try:
            from core.errors import parse_body_retry_seconds as _parse_body_ra

            _ra_for_ledger = _parse_body_ra(body)
        except Exception:
            _ra_for_ledger = None
    _err_type = ""
    if _scope == "trial-exhausted":
        _err_type = "FreeUsageLimitError"
    elif _scope == "rate-limited":
        _err_type = "RateLimitError"
    elif _scope == "transient":
        _err_type = "Transient429"
    # Corps vide = quota présumé (comportement historique `quota_flag=True`).
    # Sans corps on ne peut pas distinguer un bucket journalier d'un 429
    # transitoire ; on prend la lecture conservatrice pour le quota.
    if not _err_type and _body_empty and quota_flag:
        _err_type = "FreeUsageLimitError"
    # [T322] Corps vide + wire non conforme : on ne peut pas prouver le quota,
    # mais on sait que la requête est fautive → la branche burn doit s'appliquer.
    if _format_429 and not _err_type:
        _err_type = "FreeUsageLimitError"
    if pool is not None and hasattr(pool, "note_model_ip"):
        for station in stations:
            if station is None:
                continue
            try:
                pool.note_model_ip(
                    free_model,
                    station,
                    429,
                    ip=_attempt_ip if (len(stations) == 1 and _attempt_ip) else None,
                    body=body,
                    error_type=_err_type,
                    retry_after=_ra_for_ledger,
                    format_ok=_format_ok,
                )
            except TypeError:
                # Doubles/tests à l'ancienne signature.
                try:
                    pool.note_model_ip(free_model, station, 429)
                except Exception:
                    pass
            except Exception:
                pass
        try:
            _mg = pool.model_global_remaining(free_model)
        except Exception:
            _mg = 0.0
        if _mg > 0:
            _log(
                f"  FREE {free_model!r} 429 — limite free globale "
                f"({_mg:.0f}s), rotations suspendues"
            )
            for station in stations:
                if station is None:
                    continue
                try:
                    _set_free_cooldown(free_model, min(max(1.0, _mg), 30.0), station, scope="transient")
                except Exception:
                    pass
            return
    seen = set()
    for station in stations:
        if station is None or id(station) in seen:
            continue
        seen.add(id(station))
        _action_429 = _cfg_settings.get_429_action()
        # Surcharge transitoire : cooldown court (30 s) au lieu du quota long —
        # inutile de tenir la station écartée sur un quota qui reviendrait vite.
        if quota_flag:
            _cd_secs = _free_429_cooldown_seconds(retry_after, body if isinstance(body, str) else None)
            if _scope == "trial-exhausted" and not (retry_after or "").strip():
                _td = _trial_dead_cooldown_seconds()
                if _td > 0:
                    _cd_secs = max(_cd_secs, _td)
            # Une IP à 0 succès est mauvaise, pas "quota consommé" : on ne
            # l'écarte pas 13 h, on la remplace et on la reteste après TTL.
            try:
                if pool is not None and hasattr(pool, "model_ip_bad") and pool.model_ip_bad(free_model, station):
                    _cd_secs = min(_cd_secs, 120.0)
            except Exception:
                pass
        else:
            _cd_secs = min(_free_429_cooldown_seconds(retry_after), 30.0)
        # [2026-11-06] Le plafond s'applique APRÈS le `max` trial-mort (6 h par
        # défaut) : sinon une IP sans header resterait parkée 6 h et le plafond
        # du ledger ne changerait rien à la disponibilité réelle.
        _cd_cap = _free_cooldown_cap_seconds()
        if _cd_cap > 0:
            _cd_secs = min(_cd_secs, _cd_cap)
        if _action_429 != "rotate":
            _set_free_cooldown(free_model, _cd_secs, station, scope=_scope if quota_flag else "transient")
        # [quota-ledger 2026-11-01] Le bucket est (IP, jour UTC) : changer
        # version/UA/ses_/project SUR LA MÊME IP ne rend aucun quota. On ne
        # rotale donc plus l'installation ici — la seule remédiation est la
        # rotation d'egress ci-dessous (nouvelle IP = nouveau bucket).
        # `rotate_installation()` reste disponible pour un changement de
        # linkage/version explicite, jamais pour échapper à un 429.
        # [fix rotation-storm] rotation SEULEMENT pour un vrai quota (ou body absent).
        # [fix quota-vs-breaker] On appelle AUSSI le pool pour un 429 transitoire
        # (quota=False) : il n'y rotationne pas, mais il alimente le log corrélé
        # (vraie surcharge amont). Sans cet appel, le seul producteur 429 du
        # breaker était le quota per-IP — exactement le mauvais signal.
        if _action_429 != "cooldown" and _free_ip_pool:
            try:
                _free_ip_pool.on_quota_exhausted(station, forced_pool=forced_pool, quota=quota_flag)
            except TypeError:
                try:
                    _free_ip_pool.on_quota_exhausted(station, quota=quota_flag)
                except TypeError:
                    # Doubles à l'ancienne signature (station seule) : on ne
                    # perd jamais la rotation sur une incompatibilité de kwargs.
                    _free_ip_pool.on_quota_exhausted(station)


def _free_failover_exhausted(free_model: str, retry_after: str = "", stations=None) -> None:
    """[PLAN-corrections-429 G4] Cooldown "sentinelle" épuisement-compte.

    En routing=failover la sticky station reçoit tout le trafic : ≥3 429
    consécutifs sur des IPs DIFFÉRENTES = quota épuisé au niveau COMPTE,
    pas per-IP — une rotation de plus ne servirait à rien. On pose donc un
    cooldown couvrant TOUTES les stations connues (chaque station reçoit
    sa propre clé (modèle, IP)), d'une durée honnête
    (``_free_429_cooldown_seconds``). Enregistrée comme callback pool via
    ``set_failover_exhausted_cb`` (la pool appelle ``cb(station)`` — le
    modèle est porté par closure) ; appelable aussi directement.
    """
    cands = list(stations) if stations else []
    if _free_ip_pool and getattr(_free_ip_pool, "_stations", None):
        for st in _free_ip_pool._stations:
            if st is not None and all(st is not c for c in cands):
                cands.append(st)
    if not cands:
        cands = [_free_attempt_station()]
    secs = _free_429_cooldown_seconds(retry_after)
    for station in cands:
        if station is None:
            continue
        try:
            _set_free_cooldown(free_model, secs, station)
        except Exception:
            pass
    _log(
        f"  FREE {free_model!r} FAILOVER-CASCADE: épuisement compte présumé → cooldown {secs:.0f}s sur {len([s for s in cands if s is not None])} station(s)"
    )


def _register_failover_exhausted_cb(free_model_getter=None) -> None:
    """[PLAN-corrections-429 G4] Branche le hook pool→opencode.

    La pool appelle ``cb(station)`` sans connaître le modèle free ; la
    closure résout le modèle courant (getter) ou reçoit ``cb(station,
    free_model)`` — on accepte les deux signatures par robustesse.
    Idempotent (ré-appelable à chaque requête sans effet de bord).
    """
    pool = _free_ip_pool
    if pool is None or not hasattr(pool, "set_failover_exhausted_cb"):
        return

    def _cb(station, free_model=""):
        try:
            model = free_model
            if not model and callable(free_model_getter):
                model = free_model_getter() or ""
            if not model:
                return
            _free_failover_exhausted(str(model), "", stations=[station])
        except Exception:
            pass

    try:
        pool.set_failover_exhausted_cb(_cb)
    except Exception:
        pass


def _on_free_429_stream(
    free_model: str,
    retry_after: str = "",
    forced_pool=None,
    failed_stations=None,
    record_global: bool = True,
    body=None,
) -> bool:
    """Free endpoint 429 during streaming: cooldown + paid fallback.

    Returns True when the request must be REFUSED (strict_free mode and
    both stations exhausted) — the caller then answers 429/503 to the
    client instead of falling back to paid. Returns False → paid
    fallback (default behavior).

    [0]/[42] restored: a 429 ALSO triggers an IP rotation in the
    background (single-flight via FreeIPPool.on_quota_exhausted; the
    calling request falls back to paid immediately). The cooldown is
    keyed per (model, IP) ([4]) so the fresh IP starts with a fresh key
    — the next free attempt on the new IP is NOT blocked by this 429.

    Axe B: ``forced_pool`` is propagated to the background rotation so
    the rotated station stays within geo-allowed countries.

    [PLAN-corrections-429 G3] ``failed_stations`` porte les stations
    échouées (hedge N stations) — défaut : la station courante.

    [fix rotation-storm] ``body`` = corps du 429 amont (lu quand possible),
    transmis à ``_mark_free_stations_429`` pour distinguer un vrai quota
    (rotation utile) d'une surcharge transitoire (rotation inutile).
    ``body=None`` → comportement historique (quota présumé).

    No-op when VPN rotation is off.
    """
    _mark_free_stations_429(
        free_model,
        retry_after,
        stations=failed_stations if failed_stations else [_free_attempt_station()],
        forced_pool=forced_pool,
        record_global=record_global,
        body=body,
    )
    strict_free = IP_ROTATION.get("strict_free", False)
    if strict_free and _free_exception_fallback_mode() == "direct":
        return False
    return bool(strict_free) and _free_stations_exhausted(free_model)


def _free_usage_ip(station=None) -> str:
    """Best-effort egress IP for free-model usage logging ([9]).

    Never does network I/O — prefers the live VPN IP of the station
    used (or station 1 as before), falls back to the cached ipify result
    from the last non-stream probe.
    """
    vpn = station or (_free_ip_pool.active_station if _free_ip_pool else None) or _vpn_manager
    if station is None and _free_proxy_mode() == "direct":
        # Mode direct : l'égress free est l'IP publique de la machine.
        # Renvoyer l'IP d'une station encore connectée fausserait le ledger
        # et le vault d'identités (bucket free différent de l'IP réelle).
        for _cache in (_direct_ip_cache, _direct_country_cache):
            try:
                _ip = str(_cache.get("ip") or "")
                if _ip and time.monotonic() - float(_cache.get("ts") or 0.0) < 600:
                    return _ip
            except Exception:
                pass
        try:
            _pub = _public_ip_cache
            if _pub.get("ip") and not _pub.get("via_tunnel"):
                return str(_pub["ip"])
        except Exception:
            pass
        return ""
    if vpn is not None and getattr(vpn, "pid", None):
        # [Axe 3.1] Static SOCKS5 proxy: no docker IP to report — its
        # host:port identity is the correct usage label.
        return f"socks5:{vpn.pid}"
    if vpn and vpn.current_ip:
        return vpn.current_ip
    return _public_ip_cache.get("ip", "") or ""


# [Phase 9 refonte] Refus free véridiques extraits vers core/errors.py (purs).
# `FreeRefusal` est importé une fois en tête (ligne ~5970) : le masque
# fail-closed en a besoin dès `_free_mask_official_prompt`.
from core.errors import FreeQuotaExhausted  # noqa: E402
from core.errors import free_refusal_response as _free_refusal_response_impl  # noqa: E402


def _free_refusal_response(exc: FreeRefusal, protocol: str):
    """[PLAN_CORRECTION_FAUX_429 Lot A1] Réponse HTTP véridique (non-stream)."""
    reason = _client_429_reason()
    return _free_refusal_response_impl(
        exc,
        protocol,
        anthropic_error_fn=_anthropic_error,
        openai_error_fn=_openai_error,
        redact_fn=_redact,
        reason=reason,
        on_429=_count_client_429,
    )


def _free_quota_exhausted_response(exc: FreeQuotaExhausted, protocol: str):
    """Wrapper legacy → _free_refusal_response (comportement véridique)."""
    return _free_refusal_response(exc, protocol)


def _free_retry_delay_seconds(attempt: int) -> float:
    """[PLAN_CORRECTION_FAUX_429 Lot B2 + PLAN_STABILISATION_VPN §5.2] Délai
    court plafonné entre tentatives free consécutives (≈2 s max).

    0.5 s × attempt, plafonné à 2.0 s. 0 en tests (PYTEST_CURRENT_TEST)
    pour garder la suite hermétique et rapide.

    [anti-corrélation 2026-10-24] gigue ±30 % : sans elle, les cadences de
    retry sont bit-identiques sur toutes les IPs — des rafales synchronisées
    même-corps/même-délai sont corrélables entre egress. Bornes inchangées
    ([0, 2.0] : aucun surcoût de latence structurel).
    """
    try:
        if under_test():
            return 0.0
    except Exception:
        pass
    try:
        base = max(0.0, min(2.0, 0.5 * max(1, int(attempt))))
        return max(0.0, min(2.0, base * random.uniform(0.7, 1.3)))
    except Exception:
        return 0.5


def _collect_responses_sse_object(raw: str) -> dict:
    """Reconstruit l'objet Responses complet porte par un flux SSE."""
    complet: dict = {}
    dernier: dict = {}
    for ligne in (raw or "").splitlines():
        if not ligne.startswith("data:"):
            continue
        charge = ligne[5:].strip()
        if not charge or charge == "[DONE]":
            continue
        try:
            evt = json.loads(charge)
        except (ValueError, TypeError):
            continue
        if not isinstance(evt, dict):
            continue
        objet = evt.get("response")
        if isinstance(objet, dict):
            if evt.get("type") == "response.completed":
                complet = objet
            elif "output" in objet:
                dernier = objet
    return complet or dernier


async def _free_responses_body_object(resp) -> dict:
    """Objet Responses d'une reponse free, JSON **ou** flux SSE.

    [TROU 6 - defaut D2] Quand on demande `stream: true` a `/responses`, la
    reponse est un flux SSE (`text/event-stream`) : `resp.json()` n'y trouve
    rien, et une reponse 200 etait classee « vide » avant un repli payant.
    On collecte donc le corps (.text ; a defaut les lignes asynchrones, cas
    d'un flux reellement diffuse) puis on reconstruit l'objet complet.
    """
    corps = ""
    texte = getattr(resp, "text", "")
    if isinstance(texte, str) and texte:
        corps = texte
    else:
        contenu = getattr(resp, "content", b"")
        if isinstance(contenu, bytes) and contenu:
            corps = contenu.decode("utf-8", "replace")
    if not corps:
        lignes: list[str] = []
        aiter = getattr(resp, "aiter_lines", None)
        if callable(aiter):
            try:
                async for ligne in aiter():
                    lignes.append(ligne)
            except Exception as err:  # noqa: BLE001
                _debug(f"  [free] collecte du flux SSE impossible: {err}")
        if lignes:
            corps = "\n".join(lignes)
    return _collect_responses_sse_object(corps)


def _mark_requested_model(model_id: str) -> None:
    """Pose le modèle demandé et son tier pour les en-têtes de la réponse.

    Premier appel gagnant : un handler pose l'id **client** avant le remap
    ``ROUTES`` ; les appels suivants (modèle routé, cible free) ne doivent pas
    écraser ce que le client a réellement demandé.
    """
    try:
        if _current_requested_model.get() is None:
            _current_requested_model.set(str(model_id))
        if _current_requested_tier.get() is None:
            _current_requested_tier.set(_model_tier_for(str(model_id)).get("tier"))
    except Exception:
        pass


def _mark_actual_free(free_model: str, *, response=None, transport_response=None) -> None:
    """Mark the free response and record attributable non-stream content."""
    tunnel_stamp = getattr(transport_response if transport_response is not None else response, "station_tunnel", None)
    if tunnel_stamp is not None and getattr(response, "status_code", None) == 200:
        station, tunnel, dispatched_model = tunnel_stamp
        if dispatched_model and dispatched_model == free_model:
            try:
                if _station_evidence.has_content(response.json()):
                    _station_evidence.record(station, tunnel, free_model)
            except (TypeError, ValueError):
                pass
    try:
        _current_actual_tier.set("free")
        _current_actual_model.set(str(free_model or ""))
        if _current_requested_tier.get() == "paid":
            _current_fallback.set("paid_to_free")
    except Exception:
        pass


def _mark_stream_start(model_id: str) -> None:
    """Pré-annonce la jambe d'un flux avant l'envoi des en-têtes.

    Un ``StreamingResponse`` envoie ``http.response.start`` AVANT d'itérer son
    générateur : marquer le tier dans le générateur serait trop tard. On pose
    donc la jambe attendue au retour du handler. Si le flux bascule ensuite,
    les en-têtes déjà partis ne peuvent plus être réécrits (limite documentée).
    """
    try:
        _mark_requested_model(model_id)
        free_model = _resolve_free_model(model_id)
    except Exception:
        free_model = None
    if free_model:
        _mark_actual_free(free_model)
        return
    try:
        _current_actual_tier.set("paid")
        _current_actual_model.set(str(model_id))
    except Exception:
        pass


def _mark_actual_stream(use_free: bool, body, resp) -> None:
    """Pose la jambe réellement servie pour un flux (200 seulement).

    Un flux free en 429/5xx ne doit pas être annoncé ``free`` : le handler va
    retomber sur le payant, qui posera son propre tier. On ne marque donc que
    les réponses 200.
    """
    try:
        if int(getattr(resp, "status_code", 0) or 0) != 200:
            return
        actual = str((body or {}).get("model") or "") or None
        _current_actual_model.set(actual)
        if use_free:
            _current_actual_tier.set("free")
            if _current_requested_tier.get() == "paid":
                _current_fallback.set("paid_to_free")
        else:
            _current_actual_tier.set("paid")
            if _current_free_attempted.get():
                _current_fallback.set("free_to_paid")
    except Exception:
        pass


def _official_cli_fast_path_applies(
    original_model: str, target: str | None, body: dict
) -> bool:
    """Décide si la requête peut partir par le fast path `official_cli`.

    Le CLI officiel ne transporte que le dernier message utilisateur en texte
    brut : il ne transmet ni outils, ni historique, ni paramètres de génération.
    Une requête agentique (avec `tools`) doit donc suivre le chemin HTTP free
    complet pour produire de vrais `tool_calls`."""
    if not isinstance(body, dict):
        return False
    return (
        str(original_model or "").strip().lower().endswith("-free")
        and bool(target)
        and not str(target).lower().startswith("jev-")
        and not body.get("tools")
    )


async def _official_cli_free_attempt(body, free_model):
    """[2026-12-10] Opt-in `free.official_cli` : émettre la requête free via le
    client officiel à travers une station, pour un format réellement client.
    Retourne un objet compatible réponse HTTP, ou None (repli voie normale).
    Sur succès, la jambe réelle est marquée ``free`` comme les autres chemins :
    le middleware d'en-têtes peut ainsi publier tier/modèle réels."""
    try:
        from free.official_cli import enabled as _enabled
        from free.official_cli import run as _run
    except Exception:
        return None
    if not _enabled():
        return None
    pool = _free_ip_pool
    stations = list(getattr(pool, "_stations", None) or []) if pool is not None else []
    if not stations:
        return None
    station = None
    if pool is not None:
        # Only a station that the model ledger marks usable can prove a 200
        # with the official client; a 429 station makes the CLI hang until
        # its timeout instead of answering.
        try:
            usable = [
                item
                for item in stations
                if pool.station_usable(item, model=free_model)
            ]
        except Exception:
            usable = []
        if not usable:
            # Right after a restart the health probes are still pending and
            # station_usable is false even though a real 200 is recorded for
            # this exact IP/model. Trust the ledger proof.
            try:
                ledger = pool._get_ledger()
                for item in stations:
                    ip = str(getattr(item, "current_ip", "") or "")
                    if not ip:
                        continue
                    ok, _why = ledger.usable(ip, free_model)
                    if ok:
                        usable.append(item)
            except Exception:
                pass
        if usable:
            station = usable[0]
    if station is None:
        _log("  [official-cli] aucune station usable pour ce modèle — pas d'essai")
        return None
    text = ""
    try:
        msgs = list((body or {}).get("messages") or [])
        for msg in reversed(msgs):
            if isinstance(msg, dict) and msg.get("role") == "user":
                c = msg.get("content")
                text = c if isinstance(c, str) else ""
                break
        if not isinstance(body, dict) or body.get("input"):
            text = text or ""
    except Exception:
        text = ""
    if not text:
        return None
    station_id = max(1, int(getattr(station, "_station", 0) or 1))
    # The official client was proven through the station's HTTP proxy
    # (8887+n), not its SOCKS port.
    proxy_port = 8887 + station_id
    code, out = _run(
        text,
        str(free_model),
        proxy_port,
        timeout_s=35.0,
        station=station_id,
    )
    if code != 0 or not out.strip():
        _log(f"  [official-cli] echec rc={code} — repli voie normale")
        return None
    class _CliResponse:
        status_code = 200
        headers = {"content-type": "application/json"}
        def __init__(self, text_out, model_out=""):
            self._t = text_out
            self._model = str(model_out or "")
        @property
        def text(self):
            return self._t
        def json(self):
            import time as _time

            return {
                "id": "chatcmpl-official-cli",
                "object": "chat.completion",
                "created": int(_time.time()),
                "model": self._model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": self._t},
                        "finish_reason": "stop",
                    }
                ],
                # Le CLI officiel ne rend aucun compteur : on omet le champ
                # plutôt que de publier un faux zéro (même contrat que les
                # chemins sans usage amont marqué « absent »).
                "usage": None,
            }
        async def aclose(self):
            return None
        async def aiter_bytes(self):
            import json as _json
            import time as _time

            payload = {
                "id": "chatcmpl-official-cli",
                "object": "chat.completion.chunk",
                "created": int(_time.time()),
                "model": self._model,
                "choices": [
                    {
                        "index": 0,
                        "delta": {"role": "assistant", "content": self._t},
                        "finish_reason": None,
                    }
                ],
            }
            yield ("data: " + _json.dumps(payload) + "\n\n").encode("utf-8")
            stop_payload = {
                "id": "chatcmpl-official-cli",
                "object": "chat.completion.chunk",
                "created": int(_time.time()),
                "model": self._model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }
            yield ("data: " + _json.dumps(stop_payload) + "\n\n").encode("utf-8")
            yield b"data: [DONE]\n\n"
    clean_lines = [
        line
        for line in out.strip().splitlines()
        if not line.lstrip().startswith(">") and "build ·" not in line
    ]
    import re as _re

    clean_out = _re.sub(r"\x1b\[[0-9;]*m", "", "\n".join(clean_lines)).strip()
    clean_out = clean_out or _re.sub(r"\x1b\[[0-9;]*m", "", out).strip()
    _log(f"  [official-cli] reponse emise par le client officiel (station {station_id})")
    _mark_actual_free(free_model)
    return _CliResponse(clean_out, free_model), str(getattr(station, "current_ip", "") or "")


# [026/US1] Le CLI officiel ne sert plus les handlers API : il ne transporte
# que le dernier message utilisateur, ignore historique/parametres/outils et
# execute ses propres outils shell sur l'hote. Les sondes internes
# appellent ``free.official_cli.run()`` directement en code.


async def _try_free_model_first(body, headers, protocol, model_id, forced_pool=None, req_id=None, is_compaction="auto"):
    """Try the free model equivalent before falling back to paid.

    If the model has a free equivalent in FREE_MODEL_MAP, attempt the request
    via the free endpoint first. On 429 (quota exhausted) or any other
    non-200, returns None to signal the caller should use the paid model
    instead, and sets a per-(model, IP) cooldown ([4]).

    [plan 19/08 §1] max_free_attempts free strikes per request, each on a
    DIFFERENT station: a 429 or dead tunnel consumes one attempt and the
    next lands on a fresh station (fresh IP = fresh quota). Only after the
    budget is spent does the request fall back to paid (or to the
    residential-IP direct fallback on tunnel failure, station-first mode).

    When VPN rotation is enabled, free requests go through a VPN tunnel.
    [0]/[42] restored: a 429 answers with a background IP rotation
    (single-flight) so the next free attempt lands on a fresh IP with a
    fresh cooldown key — exactly the path that unblocks the model.

    Every attempt is logged to free_model_usage table for quota analysis.

    Returns (response, headers, actual_model_name, free_ip) if free model succeeded,
    or None if fallback needed.

    ⚠️ Le créneau ``headers`` vaut **None** sur le chemin nominal (hedge) : la jambe free
    ne s'authentifie pas (cf. ``resp_headers`` initialisé à None et le commentaire
    « resp_headers stays None for hedge »). Il n'est renseigné que lorsque l'aide a
    elle-même basculé sur le payant. **Ne jamais écrire** ``resp, headers, ... =
    free_result`` : cela écraserait des en-têtes payants valides par ``None``, et toute
    lecture ultérieure en ``.get()`` levait ``AttributeError`` avalée par le
    ``except Exception`` du handler — soit un **HTTP 500** sur ``/v1/chat/completions``
    non-stream mesuré en réel le 14/09/2026 (A27). Les 14 sites de dépouillement
    utilisent donc ``_`` pour ce créneau.
    """
    try:
        _mark_requested_model(model_id)
    except Exception:
        pass
    # [audit 2026-10-30] summary_paid_bypass (opt-in): a detected client
    # compaction request skips the free leg entirely so strict_free cannot
    # refuse it; the caller falls back to paid as configured.
    try:
        if _summary_paid_bypass_enabled(body):
            _debug(f"  [compaction] summary_paid_bypass → paid leg for {model_id!r}")
            return None
    except Exception:
        pass
    global _free_ip_pool

    # [Compaction summary-lean] Sur trafic compactage détecté uniquement :
    # sorties d'outils tronquées (l'amont free digère mal les résumés de
    # plusieurs Mo). Jamais sur tours normaux (risque sémantique).
    # is_compaction=True forcé par l'appelant, "auto" = détection locale.
    try:
        _lean_on = get_server_compaction("summary_lean", True)
    except Exception:
        _lean_on = True
    if _lean_on:
        try:
            _is_comp = bool(is_compaction) if isinstance(is_compaction, bool) else bool(_is_compaction_shape(body))
        except Exception:
            _is_comp = False
        if _is_comp:
            try:
                _mc = get_server_compaction("summary_lean_max_chars", 2000)
            except Exception:
                _mc = 2000
            try:
                from app.compaction.lean import lean_summary_body as _lean_fn

                body, _cut = _lean_fn(body, max_chars=_mc)
                if _cut:
                    _debug(f"  [compaction] summary-lean: {_cut} chars d'outputs d'outils tronqués")
            except Exception:
                pass
            # [Compaction official-cap] même gate : sortie plafonnée comme
            # l'officiel (min(outputLimit,4096)) — borne les générations
            # runaway qui font thrasher les clients en attente.
            try:
                from app.compaction.summarizer import cap_summary_max_tokens as _cap_fn
                from app.compaction.summarizer import should_clamp_summary as _should_cap_fn

                try:
                    _cc = get_server_compaction("summary_clamp_max_tokens", 32000)
                except Exception:
                    _cc = 4096
                if _should_cap_fn(body, _cc):
                    body, _capped = _cap_fn(body, _cc)
                    if _capped:
                        _debug("  [compaction] summary max_tokens clampé (cap officiel)")
            except Exception:
                pass

    free_model = _resolve_free_model(model_id)
    if not free_model:
        return None  # No free equivalent, proceed with paid
    try:
        _current_free_attempted.set(True)
    except Exception:
        pass

    # [strict_free 2026-10-24 no-block] Si TOUTE la chaîne (primaire +
    # candidats même endpoint) est trial-morte sur toutes les stations :
    # changer d'IP (rotations) et re-tenter au lieu de bloquer — une IP
    # neuve = un bucket neuf. Refus honnête avec le vrai Retry-After
    # seulement si rien n'a bougé (jambe paid interdite en strict_free,
    # l'amont dit non partout — attendre n'y changerait rien).
    try:
        _chain = _free_candidate_chain(model_id, free_model)
        _pool_ok = bool(
            _free_ip_pool is not None
            and getattr(_free_ip_pool, "enabled", False)
            and list(getattr(_free_ip_pool, "_stations", None) or [])
        )
        if _pool_ok and IP_ROTATION.get("strict_free", False) and _free_proxy_mode() in ("vpn", "socks5"):
            # Fail-open si la chaîne est vide : c'est un défaut de résolution,
            # pas une preuve d'épuisement. L'ancien `_all_dead = True` initial
            # fabriquait un 429 « toutes stations épuisées » sans aucun appel
            # upstream (big-pickle, 2026-10-29).
            if not _chain:
                _log(
                    f"  [free] req_id={req_id} chaîne de candidats VIDE pour {free_model!r} "
                    f"— tentative directe (fail-open, pas de 429 fabriqué)"
                )
            _all_dead = bool(_chain)
            for _cm in _chain:
                try:
                    if not _free_stations_exhausted(_cm):
                        _all_dead = False
                        break
                except Exception:
                    _all_dead = False
                    break
            if _all_dead:
                _log(
                    f"  [free] req_id={req_id} chaîne épuisée {free_model!r} "
                    f"(+{max(0, len(_chain) - 1)} candidats) — rotation + nouvelle tentative (pas de blocage)"
                )
                if await _wait_for_fresh_free(_chain):
                    _debug(f"  [free] req_id={req_id} clé fraîche apparue — on retente l'amont")
                    free_model = _resolve_free_model(model_id) or free_model
                else:
                    _ra = _free_min_retry_after(_chain)
                    _log(
                        f"  [free] req_id={req_id} toujours épuisé après attente — "
                        f"refus honnête, Retry-After={_ra or '?'}s"
                    )
                    try:
                        _fallback_ctx_push(req_id, free_model, 429)
                    except Exception:
                        pass
                    raise FreeQuotaExhausted(
                        _free_bucket_retry_after(free_model, _ra),
                        status=429,
                        body="FreeUsageLimitError: all free candidates trial-dead",
                    )
    except FreeQuotaExhausted:
        raise
    except Exception:
        pass

    free_endpoint = _cfg_settings._free_endpoint_for(free_model)
    if API_BASE_FREE != _cfg_settings.API_BASE_FREE:
        if "/responses" in free_endpoint:
            free_endpoint = (
                API_BASE_FREE.replace("/chat/completions", "/responses").replace(
                    "/v1/chat/completions", "/v1/responses"
                )
                if "/chat/completions" in API_BASE_FREE
                else free_endpoint
            )
        else:
            free_endpoint = API_BASE_FREE

    # [plan 19/08 §1] pre-flight: ANY station with a fresh (model, IP) key?
    # A hot key on the best station is not a dead end — each other station
    # carries a different IP = a fresh key. The legacy check (best station
    # hot → paid) leaked paid traffic whenever the fleet carried another
    # warm station; only a request whose EVERY station is hot/bad/down must
    # skip the free path. No pool (or VPN off) → legacy direct-mode attempt
    # (residential IP), no gating.
    #
    # [fix 20/08] Gate removed — the multi-attempt loop already handles
    # station exhaustion naturally (tries each station, falls back to paid
    # after budget). The pre-flight gate caused non-streaming to skip free
    # while streaming (no gate) worked fine.
    # if _free_ip_pool and _free_ip_pool.enabled and _free_stations_exhausted(free_model):
    #     _debug(f"  [free] skipping free model {free_model!r} (no station with a fresh key)")
    #     return None

    _debug(f"  [free] req_id={req_id} trying free model {free_model!r} instead of {model_id!r}")
    # [PLAN-corrections-429 G4] branche le hook pool→opencode avec le modèle
    # courant en closure (la pool appelle cb(station) sans connaître le modèle).
    try:
        _register_failover_exhausted_cb(lambda: free_model)
    except Exception:
        pass

    if _free_proxy_mode() == "direct":
        # Mode direct : aucune station ne porte la requête. Sortir sur l'IP
        # publique de la machine et ne jamais toucher au pool (sinon le 200
        # vient d'une IP VPN qui n'est pas celle du mode choisi).
        station = None
    else:
        try:
            station = (
                _pool_best_station(_free_ip_pool, forced_pool, model=free_model)
                if _free_ip_pool
                else None
            )
        except TypeError:
            station = _free_ip_pool._best_station() if _free_ip_pool else None

    # Get current public IP for logging (VPN or direct)
    free_ip = ""
    if _free_proxy_mode() == "direct":
        free_ip = await _free_direct_egress_ip()
    else:
        vpn = station or _vpn_manager
        if vpn and vpn.current_ip:
            free_ip = vpn.current_ip
        else:
            free_ip = await _get_cached_public_ip()

    # Ensure VPN is connected if rotation is enabled; on_request returns
    # the BEST station (may differ from the pre-flight pick — e.g. the
    # preferred one rotated while we were fetching the public IP).
    # [free_parallel hedge] skip pre-increment when hedge will race —
    # winner-only compta (loser not counted).
    _hedge_pre = False
    try:
        if (
            _free_proxy_mode() != "direct"
            and _free_ip_pool
            and _free_ip_pool.enabled
            and _free_parallel_should_hedge(body, forced_pool)
        ):
            _hedge_pre = True
            _debug("  [free] hedge pre-check true — skipping on_request")
    except Exception:
        _hedge_pre = False
    if _free_proxy_mode() != "direct" and _free_ip_pool and _free_ip_pool.enabled and not _hedge_pre:
        try:
            _, station = await _free_ip_pool.on_request(
                forced_pool, model=free_model, conversation_key=_free_affinity_key(body)
            )
        except TypeError:
            _, station = await _free_ip_pool.on_request()
        vpn = station or _vpn_manager
        if vpn and vpn.current_ip:
            free_ip = vpn.current_ip

    # [gate 2026-09-17 + copie exacte 2026-09-18] La jambe free parle en
    # client officiel anonyme (Bearer public + IDs ses_/msg_ par IP) —
    # jamais avec la clé payante du client. UNE installation par IP
    # (vault : UA versionnée + ses_/msg_/project isolés — cf. free.identities).
    # Le profil reste informatif (porteur TLS + UA officiel de la jambe geo).
    free_profile = _current_free_identity(station)
    try:
        _fi_snap = {}
        _vv0 = _ip_vault()
        if _vv0 is not None and _per_ip_identity_enabled() and free_ip:
            _fi_snap = _vv0.snapshot(free_ip)
    except Exception:
        _fi_snap = {}
    _current_free_attempt.set(
        {
            "ip": free_ip,
            "identity": free_profile.get("impersonate") or "",
            "wire_version": (_fi_snap or {}).get("version"),
            "wire_client": (_fi_snap or {}).get("client"),
            "station": station,
            "instance": _fi_snap,
        }
    )
    try:
        if _fi_snap:
            _debug(
                f"  [free-identity] ip={free_ip} wire={_fi_snap.get('version')}/{_fi_snap.get('client')} "
                f"carrier={free_profile.get('impersonate')} proj={str(_fi_snap.get('project'))[:12]}... ses={str(_fi_snap.get('ses'))[:12]}..."
            )
    except Exception:
        pass
    # Session par conversation quand le corps porte un chaînage (parité request.ts),
    # scopée à l'IP d'egress (vault).
    free_headers = _official_free_headers(free_endpoint or "", _body_conversation_key(body), free_ip or None)
    free_api_key = "free (no auth)"
    free_workspace = "free (no auth)"

    _is_responses = "/responses" in free_endpoint
    if _is_responses:
        if "input" in body:
            free_body = dict(body)
            free_body["model"] = free_model
            # Sanitize-aller branche verbatim (client déjà en format Responses) :
            # helper commun tools[] + historique function_call + tool_choice
            # (P0-1/P0-2), map transportée par requête (clé privée
            # _tool_name_map), stripée avant envoi wire.
            free_body = _sanitize_native_responses_request(free_body)
        elif protocol == "anthropic":
            free_body = _anthropic_to_responses_request({**body, "model": free_model})
        else:
            free_body = _chat_to_responses_request({**body, "model": free_model})
    else:
        if protocol == "anthropic":
            # [Parité protocole — défaut mesuré, lot L1/P1] Le client parle
            # Anthropic mais l'endpoint free parle Chat. Sans conversion, le
            # corps partait verbatim : un endpoint Chat ne lit pas le `system`
            # top-level (system prompt PERDU) ni `tools[].input_schema`
            # (attendu : `tools[].function.parameters`) — et la réponse Chat
            # `choices` était rendue telle quelle à un client Anthropic.
            _conv_body = anthropic_to_openai({**body, "model": free_model}, free_model)
            free_body = {k: v for k, v in _conv_body.items() if k != _HAS_SYNTHETIC_REASONING_KEY}
        else:
            free_body = dict(body)
            free_body["model"] = free_model
    # [TROU 7 volet « effort »] Le champ d'effort ci-dessus a été posé pour le
    # modèle **payant** (ex. ``chat_completions`` → ``_resolve_effort(body,
    # model_id)``). La jambe free ne le recalculait jamais : dès que le plafond
    # du modèle free est plus bas que celui du payant (cas vivant
    # ``deepseek-v4-flash`` → ``deepseek-v4-flash-free``, ``max`` → ``high``),
    # l'amont free recevait un ``reasoning_effort`` hors plafond. Recalcul avec
    # le modèle free, **même source unique** ``config.effort_policy`` — aucune
    # table locale. Le corps de référence est celui reçu par la fonction (celui
    # sur lequel la décision payante a été prise) : on y réinjecte la valeur
    # payante déjà appliquée, de sorte que la décision free ne puisse que
    # **rabaisser** (jamais relever) le niveau réellement demandé. Aucun effort
    # n'est inventé : sans ``reasoning_effort`` d'entrée, on ne touche à rien.
    _paid_effort = body.get("reasoning_effort") if isinstance(body, dict) else None
    if _paid_effort is None:
        # Forme « effort » top-level, ou ``reasoning_effort`` posé seulement sur
        # la copie de travail : on lit le corps réellement construit.
        _paid_decision = _resolve_effort(body if isinstance(body, dict) else {}, model_id)
        if _paid_decision.wants and _paid_decision.level:
            # [correctif Muse 2026-12-11] Forme Responses native
            # (`reasoning.effort`) ou `thinking`/`effort` converti : la
            # décision payante est la référence même sans `reasoning_effort`
            # top-level. Sans cela, la jambe free ne la recalculait jamais.
            _paid_effort = _paid_decision.level
        else:
            _paid_effort = free_body.get("reasoning_effort") if isinstance(free_body, dict) else None
    if _paid_effort is not None:
        # La sonde ne porte QUE la decision payante : `_resolve_effort` donne la
        # priorite a `effort` / `output_config.effort` sur `reasoning_effort`, donc
        # recopier le corps laissait une forme plus prioritaire l'emporter et
        # pouvait RELEVER le niveau au-dessus de la decision payante.
        _free_effort_body = {"reasoning_effort": _paid_effort}
        _free_decision = _resolve_effort(_free_effort_body, free_model)
        if _free_decision.wants and _free_decision.level:
            free_body["reasoning_effort"] = _free_decision.level
            # [correctif Muse 2026-12-11] Corps Responses natif : l'effort vit
            # dans `reasoning.effort`, pas dans `reasoning_effort`. Sans ce
            # réalignement, un client Responses gardait son niveau d'origine
            # (ex. `max` sur Spark, plafond xhigh).
            _free_reasoning = free_body.get("reasoning")
            if isinstance(_free_reasoning, dict) and _free_reasoning.get("effort"):
                _adjusted = dict(_free_reasoning)
                _adjusted["effort"] = _free_decision.level
                free_body["reasoning"] = _adjusted
            if _free_decision.level != _paid_effort:
                _debug(
                    f"  [free] effort: {model_id} → {free_model} : "
                    f"reasoning_effort={_paid_effort} rabaissé à {_free_decision.level} "
                    f"(plafond du modèle free)"
                )
        # Plafond free à « désactivé » : le champ ne doit pas partir du tout.
        elif not _free_decision.wants:
            free_body.pop("reasoning_effort", None)
            _free_reasoning = free_body.get("reasoning")
            if isinstance(_free_reasoning, dict) and _free_reasoning.get("effort"):
                free_body.pop("reasoning", None)

    # [tool-names ≤64] strip de la clé privée AVANT tout envoi wire : la map
    # est conservée pour le restore-retour, jamais sérialisée à l'upstream.
    _tool_name_map = free_body.pop(_TOOL_NAME_MAP_KEY, None)
    free_body = ensure_min_tokens(free_body)
    _free_is_responses = _is_responses

    t0 = time.monotonic()

    # Determine routing based on proxy mode
    proxy_mode = "direct"
    if _vpn_manager:
        proxy_mode = _vpn_manager.proxy_mode

    # [fix 2026-10-24] défini hors branche : le handling partagé (429/5xx)
    # lit `_hedge_done` dans TOUS les modes — en direct sans hedge il
    # n'était jamais assigné → UnboundLocalError au lieu du repli payant.
    _hedge_done = False
    if proxy_mode in _FREE_POOL_MODES and _free_ip_pool and _free_ip_pool.enabled:
        # VPN/socks5 mode: use curl_cffi for TLS fingerprint evasion,
        # routed through the chosen station's tunnel or static SOCKS5
        # proxy for a fresh IP — station.socks5_url guarantees the
        # request egresses the same endpoint stamped in the contextvar.
        #
        # [plan 19/08 §1] multi-attempt loop: up to max_free_attempts free
        # strikes per request, each on a DIFFERENT station (cumulative
        # exclusion — never re-strike the same IP twice). A 429 or a dead
        # tunnel consumes one attempt and the loop continues on the next
        # station (fresh IP = fresh quota); only after the budget is spent
        # does the request fall back to paid (or to the residential-IP
        # direct fallback on tunnel failure — its bucket is long consumed,
        # so direct is reached only when every tunnel is down: paid
        # fallback is correct behaviour then).
        free_max = effective_free_max_attempts(forced_pool)
        station_first = _free_exception_fallback_mode() == "station-first"
        # [free_parallel hedge] N-wide race, first wins, winner-only compta, streaming OFF
        resp = resp_headers = None
        _cli_tried = False
        _hedge_cands = []
        try:
            if (
                _free_proxy_mode() != "direct"
                and not free_body.get("stream")
                and _free_ip_pool
                and _free_parallel_should_hedge(free_body, forced_pool)
            ):
                _hedge_cands = _pool_pick_candidates(
                    _free_ip_pool, forced_pool, model=free_model
                )
                # bound already in _hedged_fetch via hedge_max, but we check length
                if len(_hedge_cands) >= 2:
                    _debug(
                        f"  [free] hedge start N={len(_hedge_cands)} stagger={getattr(_free_ip_pool, '_free_parallel_hedge_delay_ms', '?')}ms"
                    )
                    try:
                        resp, winner = await _hedged_fetch(
                            _hedge_cands, free_body, free_headers, free_endpoint, forced_pool
                        )
                        # hedged_fetch already did note_hedge_winner + _current_free_attempt
                        # [PLAN-corrections-429 G1] filet 429 = TOUTES les stations
                        # hedged ont 429 → bad-mark chacune (le handling partagé
                        # ci-dessous reste idempotent sur la gagnante-filet).
                        if resp is not None and getattr(resp, "status_code", 500) == 429:
                            try:
                                _ra_all = (
                                    resp.headers.get("retry-after", "") if getattr(resp, "headers", None) else ""
                                ) or ""
                            except Exception:
                                _ra_all = ""
                            # [fix rotation-storm générique] corps threadé : pas de
                            # rotation sur une surcharge transitoire amont
                            # partagée par toutes les stations.
                            try:
                                _b_all = (getattr(resp, "text", "") or "")[:2000]
                            except Exception:
                                _b_all = ""
                            _mark_free_stations_429(
                                free_model, _ra_all, stations=list(_hedge_cands), forced_pool=forced_pool, body=_b_all
                            )
                        station = winner
                        if winner and getattr(winner, "current_ip", None):
                            free_ip = winner.current_ip
                        elif winner and getattr(winner, "pid", None):
                            free_ip = winner.pid
                        try:
                            if winner is not None and getattr(
                                _free_ip_pool, "socks5_mode", False
                            ):
                                _free_ip_pool.pin_socks5_conversation(
                                    _free_affinity_key(free_body), winner
                                )
                        except Exception:
                            pass
                        # set headers for outer shared handling (resp_headers stays None for hedge)
                        _hedge_done = True
                        _debug(
                            f"  [free] hedge winner station {getattr(winner, '_station', '?')} status={resp.status_code if resp else '?'}"
                        )
                    except Exception as he:
                        # [P0] Admission saturée : refus immédiat, pas de
                        # repli séquentiel qui re-brûlerait le budget.
                        if _is_model_slot_timeout(he):
                            raise _free_admission_refusal(he) from he
                        _debug(f"  [free] hedge failed, fallback sequential: {he}")
                        resp = None
                        _hedge_done = False
        except Exception as he:
            if _is_model_slot_timeout(he):
                raise _free_admission_refusal(he) from he
            _debug(f"  [free] hedge check failed: {he}")
        # if hedge succeeded (resp is HTTP response, even 429), skip sequential loop and go to shared handling
        # if hedge failed or not enabled, run sequential multi-attempt loop
        tried: set = set()
        _ledger_skipped: set = set()
        _preselected_skipped = False
        # [PLAN_CORRECTION_FAUX_429 Lot A3] cause terminale mémorisée : le bloc
        # resp-is-None ne doit JAMAIS inventer un 429 — il rejoue la dernière
        # cause réelle (dernier HTTP vu ou dernière erreur tunnel).
        _last_free_status: int | None = None
        _last_retry_after: str = ""
        _last_body: str = ""
        _last_tunnel_exc: Exception | None = None
        if not _hedge_done:
            if station is not None:
                tried.add(station)  # on_request pick = first strike (dual-clutch)
            _free_used = 0
        else:
            # hedge consumed 1 logical attempt; shared handling below will treat resp
            _free_used = 1
            tried = set(_hedge_cands)  # mark all hedged candidates as tried to avoid re-strike in fallback
        # [cross-provider] Quand toutes les stations Docker sont épuisées
        # (429/quota), la MÊME requête doit pouvoir essayer WARP/proxys avant
        # de rendre un 429 alors qu'un autre egress est sain.
        _cross_provider = False
        _free_budget = free_max
        while not _hedge_done and resp is None and _free_used < _free_budget:
            if _cross_provider and _free_ip_pool is not None:
                try:
                    _dead = _trial_dead_stations(free_model)
                except Exception:
                    _dead = set()
                _excl = (set(tried) if tried else set()) | _dead
                attempt = _free_ip_pool._socks5_next(
                    excluded=_excl, model=free_model
                )
                if attempt is None and _dead:
                    attempt = _free_ip_pool._socks5_next(
                        excluded=tried, model=free_model
                    )
            elif (
                _free_used == 0
                and station is not None
                and not _preselected_skipped
                and not _free_trial_dead_active(free_model, station)
            ):
                # [trial-dead] la clé (modèle, IP) de la station pré-choisie
                # est cliniquement morte : ne pas y brûler le 1er essai quand
                # d'autres egress vivent (repli ci-dessous sinon — jamais de
                # fail-closed inventé : au pire on retente comme avant).
                attempt = station
            elif _free_ip_pool and _free_proxy_mode() != "direct":
                if getattr(_free_ip_pool, "socks5_mode", False):
                    # [Axe 3.1] Static list — next round-robin proxy NOT in
                    # ``tried`` (never re-strike the same proxy twice). The
                    # two-pass walk admits an at-quota proxy on the second
                    # pass so a request still gets its free shot.
                    # [trial-dead] les proxies morts d'abord, repli legacy
                    # si rien d'autre (pas de stranding).
                    try:
                        _dead = _trial_dead_stations(free_model)
                    except Exception:
                        _dead = set()
                    _excl = (set(tried) if tried else set()) | _dead
                    attempt = _free_ip_pool._socks5_next(excluded=_excl)
                    if attempt is None and _dead:
                        attempt = _free_ip_pool._socks5_next(excluded=tried)
                else:
                    # [trial-dead] même discipline côté docker : les clés
                    # (modèle, IP) mortes sont sautées en premier, retentées
                    # en repli (early-recovery toujours possible).
                    try:
                        _dead = _trial_dead_stations(free_model)
                    except Exception:
                        _dead = set()
                    _excl = (set(tried) if tried else set()) | _dead
                    if _excl:
                        attempt = _pool_best_station_excluding_many(
                            _free_ip_pool,
                            _excl,
                            forced_pool,
                            model=free_model,
                        )
                        if attempt is None and _dead:
                            attempt = (
                                _pool_best_station_excluding_many(
                                    _free_ip_pool,
                                    tried,
                                    forced_pool,
                                    model=free_model,
                                )
                                if tried
                                else _pool_best_station(
                                    _free_ip_pool,
                                    forced_pool,
                                    model=free_model,
                                )
                            )
                    else:
                        attempt = _pool_best_station(
                            _free_ip_pool,
                            forced_pool,
                            model=free_model,
                        )
                if attempt is not None:
                    tried.add(attempt)
            else:
                attempt = None
            if attempt is None:
                if (
                    not _cross_provider
                    and _free_ip_pool is not None
                    and _free_proxy_mode() != "direct"
                    and not getattr(_free_ip_pool, "socks5_mode", False)
                ):
                    # Toutes les stations Docker sont épuisées : deux essais
                    # WARP/proxys dans la même requête, puis repli normal.
                    _cross_provider = True
                    _free_budget = _free_used + 2
                    continue
                break  # no station left → direct fallback below
            # [P0 2026-11-10] Garde ledger AU DISPATCH : une IP dont le bucket
            # journalier est déjà 429 n'est jamais re-strikée, même si la
            # sélection a couru entre-temps (rotation, hedge, course d'IP).
            if _free_ip_pool is not None and hasattr(_free_ip_pool, "model_bucket_usable"):
                try:
                    _dispatch_ok = bool(
                        _free_ip_pool.model_bucket_usable(free_model, attempt)
                    )
                except Exception:
                    _dispatch_ok = True
                if not _dispatch_ok:
                    _log(
                        f"  FREE ledger: station {getattr(attempt, '_station', '?')} "
                        f"bucket exhausted for {free_model!r} — dispatch skipped"
                    )
                    if attempt is station:
                        _preselected_skipped = True
                    if attempt in _ledger_skipped:
                        break
                    _ledger_skipped.add(attempt)
                    tried.add(attempt)
                    continue
            _free_used += 1
            _free_elapsed = int((time.monotonic() - t0) * 1000)
            try:
                async with _free_model_slot(free_model, attempt):
                    resp = await _do_free_request_curl_cffi(
                        free_body,
                        free_headers,
                        attempt.socks5_url,
                        station=attempt,
                        endpoint=free_endpoint,
                    )
                if attempt.current_ip:
                    free_ip = attempt.current_ip
                elif getattr(attempt, "pid", None):
                    # [Axe 3.1] Static proxy: no docker IP — log its id so
                    # usage rows distinguish the proxies.
                    free_ip = attempt.pid
                try:
                    _seq_inst = _ip_vault().snapshot(free_ip) if _per_ip_identity_enabled() else {}
                except Exception:
                    _seq_inst = {}
                _current_free_attempt.set(
                    {
                        "ip": free_ip,
                        "identity": _current_free_identity(attempt).get("impersonate") or "",
                        "station": attempt,
                        "instance": _seq_inst,
                    }
                )
                station = attempt  # cooldown key + on_quota_exhausted must target THIS IP
                if resp.status_code == 429 and _free_used < free_max:
                    # 429 = quota OU surcharge transitoire — le corps lu
                    # ci-dessous distingue (cf. is_free_quota_failure) : on ne
                    # rotate que pour un vrai quota.
                    _log_free_model_usage(
                        model_id,
                        free_model,
                        free_api_key,
                        free_workspace,
                        429,
                        0,
                        0,
                        _free_elapsed,
                        ip=free_ip,
                    )
                    try:
                        _body_429_seq = (getattr(resp, "text", "") or "")[:2000]
                    except Exception:
                        _body_429_seq = ""
                    _mark_free_stations_429(
                        free_model,
                        resp.headers.get("retry-after", "") or "",
                        stations=[attempt],
                        forced_pool=forced_pool,
                        body=_body_429_seq,
                    )
                    _log(
                        f"  FREE {free_model!r} RATE LIMITED (429) on station {attempt._station} → "
                        f"retry station fraîche (essai {_free_used + 1}/{free_max})"
                    )
                    # [PLAN_CORRECTION_FAUX_429 A3] mémorise la cause (vrai 429)
                    _last_free_status = 429
                    try:
                        _last_retry_after = resp.headers.get("retry-after", "") or ""
                    except Exception:
                        _last_retry_after = ""
                    try:
                        _last_body = (getattr(resp, "text", "") or "")[:2000]
                    except Exception:
                        _last_body = ""
                    _last_tunnel_exc = None
                    # [official-cli 2026-12-12] La requête reconstruite est
                    # refusée (429) sur des IP où le client officiel réel
                    # répond encore 200 : l'amont limite l'identité de la
                    # requête, pas l'IP d'egress. Essai unique via le client
                    # officiel (format/session réels) avant la rotation.
                    # Même limite que le fast path : le CLI ne transporte pas
                    # les outils, donc une requête agentique ne doit pas
                    # dégrader un 429 en réponse texte sans tool_calls.
                    if (
                        not _cli_tried
                        and protocol == "openai"
                        and not str(free_model).startswith("jev-")
                        and not (
                            free_body.get("tools")
                            if isinstance(free_body, dict)
                            else None
                        )
                    ):
                        _cli_tried = True
                        try:
                            _cli_result = await _official_cli_free_attempt(
                                free_body, free_model
                            )
                        except Exception:
                            _cli_result = None
                        if _cli_result is not None:
                            _cli_resp, _cli_ip = _cli_result
                            _log(
                                "  [official-cli] 429 contourné via le client officiel"
                            )
                            return (
                                _cli_resp,
                                None,
                                free_model,
                                (_cli_ip or free_ip),
                            )
                    # 429 sur la première station : ne pas brûler tout le
                    # budget sur les autres stations du même provider alors
                    # que WARP/proxys peuvent servir CE modèle. La boucle
                    # bascule sur _socks5_next au prochain tour.
                    if (
                        not _cross_provider
                        and _free_used >= 1
                        and _free_proxy_mode() != "direct"
                        and not getattr(_free_ip_pool, "socks5_mode", False)
                    ):
                        _cross_provider = True
                        _free_budget = _free_used + 2
                    resp = None
                    # [reliability P0] 429 sur plusieurs IP = limite modèle
                    # globale : arrêter d'essayer les stations restantes.
                    try:
                        if (
                            _free_ip_pool is not None
                            and hasattr(_free_ip_pool, "model_global_remaining")
                            and _free_ip_pool.model_global_remaining(free_model) > 0
                            and not _cross_provider
                        ):
                            break
                    except Exception:
                        pass
                    try:
                        _dly = _free_retry_delay_seconds(_free_used)
                        if _dly > 0:
                            await asyncio.sleep(_dly)
                    except Exception:
                        pass
                    continue
                # V4 100% : 403/400 DataPolicyError → retry station fraîche sans pause_key (body déjà corrigé)
                if _is_retriable_datapolicy(resp) and _free_used < free_max:
                    _debug(
                        f"  [datapolicy] {resp.status_code} DataPolicyError on station {attempt._station} → retry fraîche"
                    )
                    _log(
                        f"  FREE {free_model!r} DataPolicyError (403/400) on station {attempt._station} → retry station fraîche (essai {_free_used + 1}/{free_max})"
                    )
                    _log_free_model_usage(
                        model_id,
                        free_model,
                        free_api_key,
                        free_workspace,
                        resp.status_code,
                        0,
                        0,
                        _free_elapsed,
                        ip=free_ip,
                    )
                    resp = None
                    continue
                # [fix msg_6cfde942e100-106c] 37x 400 deepseek-v4-flash-free meme IP
                # 19:48-19:50 -> fallback payant silencieux 401 Insufficient balance.
                # Le 400 n'etait jamais classe retriable hors DataPolicyError, donc
                # le multi-station ne re-tentait pas et consommait un seul strike.
                # Instrumentation: body pour trier validation vs quota deguise.
                if resp.status_code == 400 and _free_used < free_max:
                    try:
                        _b400 = (getattr(resp, "text", "") or "")[:512]
                    except Exception:
                        _b400 = ""
                    _debug(
                        f"  [free-400] req_id={req_id} leg=free {free_model!r} 400 station {attempt._station} ({_free_used}/{free_max}) body={_b400!r} -> retry fraiche"
                    )
                    _log_free_model_usage(
                        model_id, free_model, free_api_key, free_workspace, 400, 0, 0, _free_elapsed, ip=free_ip
                    )
                    # [PLAN_CORRECTION_FAUX_429 A3] mémorise la cause (400 réel)
                    _last_free_status = 400
                    try:
                        _last_retry_after = resp.headers.get("retry-after", "") or ""
                    except Exception:
                        _last_retry_after = ""
                    _last_body = _b400
                    _last_tunnel_exc = None
                    resp = None
                    try:
                        _dly = _free_retry_delay_seconds(_free_used)
                        if _dly > 0:
                            await asyncio.sleep(_dly)
                    except Exception:
                        pass
                    continue
                # [PLAN_CORRECTION_FAUX_429 Lot B1] 5xx transitoire (502/503/504…)
                # → retry station fraîche tant que le budget dure (miroir du
                # comportement streaming 9920-9944). Un 503 de tunnel qui flap
                # ne doit pas tuer la requête au premier essai.
                try:
                    _code5 = int(getattr(resp, "status_code", 0) or 0)
                except Exception:
                    _code5 = 0
                if 500 <= _code5 <= 599 and _free_used < free_max:
                    try:
                        _b5 = (getattr(resp, "text", "") or "")[:512]
                    except Exception:
                        _b5 = ""
                    _log_free_model_usage(
                        model_id, free_model, free_api_key, free_workspace, _code5, 0, 0, _free_elapsed, ip=free_ip
                    )
                    _log(
                        f"  FREE {free_model!r} upstream {_code5} on station {attempt._station} → "
                        f"retry station fraîche (essai {_free_used + 1}/{free_max})"
                    )
                    _debug(
                        f"  [free-5xx] req_id={req_id} leg=free {free_model!r} {_code5} station {attempt._station} ({_free_used}/{free_max}) body={_b5!r} -> retry fraiche"
                    )
                    _last_free_status = _code5
                    try:
                        _last_retry_after = resp.headers.get("retry-after", "") or ""
                    except Exception:
                        _last_retry_after = ""
                    _last_body = _b5
                    _last_tunnel_exc = None
                    resp = None
                    try:
                        _dly = _free_retry_delay_seconds(_free_used)
                        if _dly > 0:
                            await asyncio.sleep(_dly)
                    except Exception:
                        pass
                    continue
                break  # 200, final-429 or other status → shared handling below
            except _EmptyAfterToolDropError:
                # [Cas l2/c8] Contribution amont valide mais tour vide après
                # retrait : ce n'est pas un tunnel mort. Ne pas bad-mark la
                # station ni épuiser le budget d'essais sur les autres IP —
                # échouer explicitement (502) au client.
                raise
            except Exception as e:
                # [P0 2026-11-10] Admission fail-closed : ne jamais la traiter
                # comme un tunnel mort (elle n'a envoyé AUCUNE requête).
                if _is_model_slot_timeout(e):
                    _log(
                        f"  FREE admission saturated model={free_model!r} "
                        f"station {getattr(attempt, '_station', '?')} — refus 503 "
                        f"(retry-after {getattr(e, 'retry_after_s', 2)}s)"
                    )
                    raise _free_admission_refusal(e) from e
                _debug(f"  [free] curl_cffi error (station {attempt._station}): {e}")
                # [PLAN_CORRECTION_FAUX_429 A3] mémorise l'erreur tunnel (cause terminale)
                _last_tunnel_exc = e
                # [proxy_mode] in vpn/socks5 mode a dead tunnel NEVER falls
                # back to the residential-IP direct path — retry another
                # station while the budget lasts, then return None (paid) or
                # FreeQuotaExhausted (strict_free) via the resp-is-None block
                # below. free_exception_fallback only applies in direct mode.
                if (station_first or proxy_mode in _FREE_POOL_MODES) and _free_used < free_max:
                    # [plan 19/08 §2] station-first: a dead tunnel retries
                    # another station BEFORE the residential-IP direct
                    # fallback (whose bucket is long exhausted).
                    _log(
                        f"  FREE via station {attempt._station} tunnel FAILED ({e}) → "
                        f"retry station fraîche (essai {_free_used + 1}/{free_max})"
                    )
                    try:
                        _dly = _free_retry_delay_seconds(_free_used)
                        if _dly > 0:
                            await asyncio.sleep(_dly)
                    except Exception:
                        pass
                    continue
                # station-first budget spent, or direct mode → legacy fallback
                # (reachable in direct proxy_mode only)
                if proxy_mode in _FREE_POOL_MODES:
                    _log(
                        f"  FREE via station {attempt._station} tunnel FAILED ({e}) — attempts exhausted, no direct fallback (proxy_mode={proxy_mode}) → paid"
                    )
                else:
                    _log(
                        f"  FREE via station {attempt._station} tunnel FAILED ({e}) → direct fallback (residential IP)"
                    )
                resp = None
                break
        if resp is None:
            # [proxy_mode] vpn/socks5 never falls back to direct here — this
            # block is also reached after the 400/datapolicy retry budget is
            # exhausted, not only on dead tunnels: paid (or strict_free refus).
            if proxy_mode in _FREE_POOL_MODES:
                _log(f"  FREE attempts exhausted — no direct fallback (proxy_mode={proxy_mode}) → paid fallback")
                # [GUI strict_free] tunnels épuisés + strict/refuser → refus
                # local, ZÉRO jambe paid (même avec clés payantes valides).
                # [PLAN_CORRECTION_FAUX_429 Lot A3] refus VÉRIDIQUE : rejoue la
                # dernière cause réelle — jamais de « quota » sans 429 vu.
                if IP_ROTATION.get("strict_free", False):
                    if _last_free_status == 429:
                        raise FreeQuotaExhausted(
                            _free_bucket_retry_after(free_model, _last_retry_after),
                            status=429,
                            body=_last_body,
                        )
                    if _last_free_status is not None:
                        raise FreeRefusal(
                            status=_last_free_status,
                            body=_last_body,
                            retry_after=_last_retry_after,
                        )
                    _tun_msg = (
                        f"no usable VPN station/tunnel: {_last_tunnel_exc}"
                        if _last_tunnel_exc is not None
                        else "no usable VPN station/tunnel"
                    )
                    # [docker-autostart 2026-10-07] daemon down connu →
                    # message actionnable au lieu du curl brut.
                    try:
                        from vpn.manager import docker_daemon_status as _dd_status

                        if _dd_status().get("reachable") is False:
                            _tun_msg = (
                                "Docker daemon unreachable (Docker Desktop arrêté ?) — "
                                "relance automatique en cours, réessayez dans ~1 min"
                            )
                    except Exception:
                        pass
                    try:
                        _fallback_ctx_push(req_id, free_model, 503)
                    except Exception:
                        pass
                    raise FreeRefusal(status=503, body=_tun_msg, retry_after="")
                return None
            # [PC-16] fail-closed optionnel : jamais de sortie hors tunnel.
            if not _direct_fallback_allowed():
                _log("  [POLICY] direct fallback refusé (enforce_vpn_only) → paid fallback")
                return None
            _log("  FREE via VPN tunnels FAILED → direct fallback (residential IP)")
            try:
                # [gate body 2026-09-18] envoi free-only : grille tools +
                # stream forcé + collecte (le sender partagé paid doit rester
                # non-stream — jamais de stream ici).
                resp, resp_headers = await _do_free_direct_request(free_endpoint, free_body, free_headers)
            except UpstreamError:
                _log_free_model_usage(model_id, free_model, free_api_key, free_workspace, 502, ip=free_ip)
                return None
    else:
        try:
            resp, resp_headers = await _do_free_direct_request(free_endpoint, free_body, free_headers)
        except UpstreamError:
            _log_free_model_usage(model_id, free_model, free_api_key, free_workspace, 502, ip=free_ip)
            return None

    elapsed_ms = int((time.monotonic() - t0) * 1000)

    if _free_is_responses and resp.status_code == 200:
        try:
            _ctype = resp.headers.get("content-type", "")
            if _ctype.startswith("application/json"):
                rdata = resp.json()
            elif "text/event-stream" in _ctype or not _ctype:
                # [TROU 6 - D2] Flux SSE : le corps n'est pas du JSON. Sans ce
                # chemin, une reponse 200 du free etait classee « vide » et
                # remplacee par un repli payant (503 si les cles sont en pause).
                rdata = await _free_responses_body_object(resp)
            else:
                rdata = {}
            _debug(f"  [free] raw response keys: {list(rdata.keys()) if isinstance(rdata, dict) else 'not dict'}")
            # Guard empty response (131x observed -> 0 tokens success should be treated as failure)
            if not isinstance(rdata, dict) or not rdata:
                _debug("  [free] empty JSON response — treating as failure, fallback to paid")
                _log_free_model_usage(model_id, free_model, free_api_key, free_workspace, 502, ip=free_ip)
                return None
            if isinstance(rdata, dict) and "output" in rdata:
                _debug(f"  [free] output items: {len(rdata.get('output', []))} items")
                for i, item in enumerate(rdata.get("output", [])[:3]):
                    if isinstance(item, dict):
                        itype = item.get("type", "?")
                        ikeys = list(item.keys())
                        # log reasoning summary lengths for debug (the user issue: incomplete thinking)
                        if itype == "reasoning":
                            summ = item.get("summary", [])
                            if isinstance(summ, list):
                                total_len = sum(len(s.get("text", "")) for s in summ if isinstance(s, dict))
                                _debug(
                                    f"  [free] item {i}: type={itype}, keys={ikeys} summary_len={total_len} summary_parts={len(summ)} encrypted={bool(item.get('encrypted_content'))}"
                                )
                            else:
                                _debug(
                                    f"  [free] item {i}: type={itype}, keys={ikeys} summary_nolist encrypted={bool(item.get('encrypted_content'))}"
                                )
                        else:
                            _debug(f"  [free] item {i}: type={itype}, keys={ikeys}")
                        if itype == "message":
                            # also log text length
                            txt_len = 0
                            for blk in item.get("content", []) or []:
                                if isinstance(blk, dict) and blk.get("type") == "output_text":
                                    txt_len += len(blk.get("text", ""))
                            if txt_len:
                                _debug(f"  [free] item {i} message text_len={txt_len}")
                if not rdata.get("output"):
                    _debug("  [free] empty output array — treating as failure, fallback to paid")
                    _log_free_model_usage(model_id, free_model, free_api_key, free_workspace, 502, ip=free_ip)
                    return None
            if protocol == "anthropic":
                cdata = _responses_to_anthropic_response(rdata, free_model, _tool_name_map)
                usage = cdata.get("usage", {})
                tokens_in = usage.get("input_tokens", 0)
                tokens_out = usage.get("output_tokens", 0)
            else:
                cdata = _responses_to_chat_response(rdata, free_model, _tool_name_map)
                usage = cdata.get("usage", {})
                tokens_in = usage.get("prompt_tokens", 0)
                tokens_out = usage.get("completion_tokens", 0)
            _log_free_model_usage(
                model_id,
                free_model,
                free_api_key,
                free_workspace,
                resp.status_code,
                tokens_in,
                tokens_out,
                elapsed_ms,
                ip=free_ip,
            )
            _debug(f"  [free] {free_model!r} succeeded ({tokens_in}+{tokens_out} tokens) via /responses")
            wrapped = _CurlCffiResponse.__new__(_CurlCffiResponse)
            wrapped._resp = resp._resp if hasattr(resp, "_resp") else resp
            wrapped.status_code = 200
            wrapped.headers = dict(resp.headers)
            wrapped._converted = cdata
            orig_json = wrapped._resp.json if hasattr(wrapped._resp, "json") else (lambda: cdata)
            wrapped.json = lambda: cdata
            # [C3 perf] un seul dump : content (bytes) puis text = decode()
            _c3_bytes = _json_dumps(cdata)
            wrapped.content = _c3_bytes
            wrapped.text = _c3_bytes.decode()
            _mark_actual_free(free_model, response=wrapped, transport_response=resp)
            return wrapped, resp_headers, free_model, free_ip
        except Exception as e:
            _debug(f"  [free] /responses conversion failed: {e}")

    if not _free_is_responses and protocol == "anthropic" and resp.status_code == 200:
        # [Parité protocole — défaut mesuré, lot L1/P1] Symétrique de la
        # conversion d'aller : l'endpoint free parle Chat, le client parle
        # Anthropic. Sans ce bloc, la réponse Chat (`choices`) était rendue
        # verbatim au client Anthropic sous un HTTP 200 — ni `content`, ni
        # `stop_reason`, ni `usage.input_tokens`.
        try:
            rdata = resp.json()
            cdata = openai_to_anthropic(rdata, free_model, _tool_name_map)
            wrapped = _CurlCffiResponse.__new__(_CurlCffiResponse)
            wrapped._resp = resp._resp if hasattr(resp, "_resp") else resp
            wrapped.status_code = 200
            wrapped.headers = dict(resp.headers)
            wrapped._converted = cdata
            wrapped.json = lambda: cdata
            # [C3 perf] un seul dump : content (bytes) puis text = decode()
            _c3_bytes = _json_dumps(cdata)
            wrapped.content = _c3_bytes
            wrapped.text = _c3_bytes.decode()
            _mark_actual_free(free_model, response=wrapped, transport_response=resp)
            return wrapped, resp_headers, free_model, free_ip
        except Exception as e:
            _debug(f"  [free] chat→anthropic conversion failed: {e}")

    tokens_in = tokens_out = 0
    if resp.status_code == 200:
        try:
            data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
            usage = data.get("usage", {})
            tokens_in = usage.get("prompt_tokens", 0) or usage.get("input_tokens", 0)
            tokens_out = usage.get("completion_tokens", 0) or usage.get("output_tokens", 0)
        except Exception:
            pass

    _log_free_model_usage(
        model_id,
        free_model,
        free_api_key,
        free_workspace,
        resp.status_code,
        tokens_in,
        tokens_out,
        elapsed_ms,
        ip=free_ip,
    )

    # [plan v10 §3.6.1 Lot 3] mesure latence-adaptive par (station, ip) —
    # succès ET échec ; décision soft/hard + garde-fous (anti-flap, paused,
    # global_degraded) appliqués par le moteur/superviseur, fail-soft total.
    try:
        import shared_state as _ss_lat

        _eng = getattr(_ss_lat, "latency_engine", None)
        if _eng is None:
            from latency_rotation import get_engine as _get_eng

            _eng = _get_eng()
            _ss_lat.latency_engine = _eng
        if isinstance(station, object) and getattr(station, "_station", None) is not None:
            _sid = int(station._station)
            _dec = _eng.record_request(_sid, str(free_ip or "direct"), float(elapsed_ms), free_model, resp.status_code)
            _record_station_quality(
                station,
                str(free_ip or "direct"),
                float(elapsed_ms),
                resp.status_code,
                latency=False,
                model=free_model,
            )
            # [v10 §12.1.3] alerte proactive SSE : une lente avant le seuil
            if _dec.get("action") == "warn":
                try:
                    from dashboard.events import get_event_manager as _gem

                    _gem().publish(
                        "vpn_event",
                        {
                            "reason": "slow_ip_warn",
                            "station": _sid,
                            "ip": str(free_ip or ""),
                            "ewma_ms": _dec.get("ewma"),
                            "consecutive_slow": 1,
                        },
                    )
                except Exception:
                    pass
            if _dec.get("action") in ("soft", "hard"):
                for _sup in getattr(_ss_lat, "station_supervisors", None) or []:
                    if _sup.station == _sid:
                        await _sup.react_to_decision(_dec, station_obj=station)
                        break
    except Exception as _e_lat:
        _debug(f"  [free] latency engine skip: {_e_lat}")

    if resp.status_code == 200:
        _debug(f"  [free] {free_model!r} succeeded ({tokens_in}+{tokens_out} tokens)")
        _log(f"  FREE {free_model!r} OK ({tokens_in}+{tokens_out} tokens, saved paid quota)")
        _mark_actual_free(free_model, response=resp)
        return resp, resp_headers, free_model, free_ip

    # 429 = vrai quota OU surcharge transitoire amont (cf. is_free_quota_failure) →
    # cooldown (+ rotation seulement si quota) puis repli silencieux sur le payant.
    if resp.status_code == 429:
        # Read and log the 429 response body for quota analysis
        try:
            body_429 = resp.text[:500] if hasattr(resp, "text") else ""
        except Exception:
            body_429 = ""
        # Extract retry-after header (seconds until quota resets)
        retry_after = resp.headers.get("retry-after", "")
        # Also log response headers (may contain X-RateLimit-*)
        headers_429 = {
            k: v
            for k, v in resp.headers.items()
            if k.lower()
            in (
                "retry-after",
                "x-ratelimit-limit",
                "x-ratelimit-remaining",
                "x-ratelimit-reset",
                "content-type",
            )
        }
        _debug(f"  [free] {free_model!r} 429 body={_redact(body_429)!r} headers={headers_429}")
        _log(f"  FREE {free_model!r} RATE LIMITED (429) retry-after={retry_after}s → falling back to paid {model_id!r}")

        # [PLAN-corrections-429 G1/G3/G5] Action immédiate sur LA station
        # concernée (helper unifié : cooldown et/ou rotation selon
        # on_429_action). Idempotent avec la boucle multi-attempt.
        # Sauf sortie de hedge : le câblage G1 a DÉJÀ bad-marké les N
        # stations hedged — re-marquer ici re-rotaterait la gagnante-filet
        # (le cooldown est idempotent, la rotation ne l'est pas).
        if not _hedge_done:
            # [fix rotation-storm] ``body_429`` distingue un vrai quota
            # (rotation utile) d'une surcharge transitoire (pas de rotation).
            _mark_free_stations_429(free_model, retry_after, stations=[station], forced_pool=forced_pool, body=body_429)

        if IP_ROTATION.get("strict_free", False):
            # [audit 2026-10-30] En tunnel (vpn/socks5), strict_free ne doit
            # JAMAIS tomber sur la jambe payante : l'ancien code le faisait
            # si `free_exception_fallback == direct` (mode non v?rifi?) ou si
            # une rotation ?tait en vol (_free_stations_exhausted()==False).
            # Le chemin stream avait d?j? ce garde-fou ; le non-stream non.
            _sf_mode = _free_proxy_mode()
            if _sf_mode in ("vpn", "socks5"):
                try:
                    _full429 = (getattr(resp, "text", "") or "")[:2000]
                except Exception:
                    _full429 = body_429
                raise FreeQuotaExhausted(
                    _free_bucket_retry_after(free_model, retry_after), status=429, body=_full429
                )
            if _free_exception_fallback_mode() == "direct":
                return None
            if _free_stations_exhausted(free_model):
                try:
                    _full429 = (getattr(resp, "text", "") or "")[:2000]
                except Exception:
                    _full429 = body_429
                raise FreeQuotaExhausted(
                    _free_bucket_retry_after(free_model, retry_after), status=429, body=_full429
                )
        return None

    # Other errors → cooldown (60 s) so the next request doesn't retry the
    # free model immediately, then fall back to paid
    try:
        _dbg_body = _truncate(free_body) if "free_body" in locals() else ""
        _dbg_resp = _redact(getattr(resp, "text", "")[:2000]) if hasattr(resp, "text") else ""
    except Exception:
        _dbg_body, _dbg_resp = "", ""
    # [LOT0-400] wire complet du 400 non-stream (dump disque + structure log).
    try:
        if resp.status_code == 400 and "free_body" in locals():
            _persist_free_400_wire(req_id, free_model, "free-nonstream", free_body, 400)
    except Exception:
        pass
    # [GUI strict_free] Activer les modèles gratuits = ON + mode épuisement
    # strict/refuser → TOUT échec free non-429 refuse, ZÉRO jambe paid, même
    # avec des clés payantes valides. Seul le fallback-payant autorise paid.
    if IP_ROTATION.get("strict_free", False):
        # [Étape 2A — A2] + [GUI strict_free] : refus au lieu du fallback
        # paid silencieux (bruit trompeur « model/region »).
        # [PLAN_CORRECTION_FAUX_429 Lot A2/D1/D2] refus VÉRIDIQUE : statut +
        # body upstream réels, Retry-After réel uniquement (jamais « or 60 »),
        # log du body tronqué + push ctx pour persistance free_status en DB.
        try:
            _ref_body = (getattr(resp, "text", "") or "")[:2000]
        except Exception:
            _ref_body = ""
        try:
            _ref_ra = resp.headers.get("retry-after", "") or ""
        except Exception:
            _ref_ra = ""
        _debug(
            f"  [free] req_id={req_id} leg=free→refuse {free_model!r} free_status={resp.status_code} body={_redact(_ref_body, 300)!r} (strict_free, no paid leg)"
        )
        _log(
            f"  [free] req_id={req_id} leg=free→refuse {free_model!r} free_status={resp.status_code} (strict_free, no paid leg)"
        )
        try:
            _fallback_ctx_push(req_id, free_model, resp.status_code)
        except Exception:
            pass
        try:
            _log_fallback(req_id, "free→refuse", free_model, resp.status_code, model_id)
        except Exception:
            pass
        _set_free_cooldown(free_model, 60, station)
        raise FreeRefusal(status=resp.status_code, body=_ref_body, retry_after=_ref_ra)
    _debug(
        f"  [free] req_id={req_id} leg=free→paid {free_model!r} free_status={resp.status_code} body={_redact(_dbg_body, 500)} resp={_redact(_dbg_resp, 500)} → falling back to paid"
    )
    _log_fallback(req_id, "free→paid", free_model, resp.status_code, model_id)  # [O1] unifié
    _fallback_ctx_push(
        req_id, free_model, resp.status_code
    )  # [O1] push C1 au tail non-stream (uniforme stream/non-stream)
    _set_free_cooldown(free_model, 60, station)
    return None


def _unwrap_responses_envelope(data: dict) -> dict:
    """V5.1 best-practice : déplie {"type":"response.created","response":{...}} → {...} (copy, idempotent)."""
    if not isinstance(data, dict):
        return data
    if data.get("type", "").startswith("response.") and isinstance(data.get("response"), dict):
        return dict(data["response"])
    if isinstance(data.get("response"), dict) and "output" in data["response"] and "output" not in data:
        return dict(data["response"])
    return data


def _is_retriable_datapolicy(resp) -> bool:
    """[Étape 2B — B2/C3] UNIFIÉ : DataPolicyError = garde pré-forward, JAMAIS retriable.

    Historique V4 : 403/400 DataPolicyError → retry same-key 1x (free : station
    fraîche ; paid : même clé). Verdict Étape 2 : un opt-in workspace manquant
    ne se répare JAMAIS par retry — la MÊME requête est vouée à l'échec
    (prouvé : 97/97 bodies identiques, MODE B). Le retry aveugle double la
    latence du 403 sans aucun bénéfice. Retourne donc toujours False ; la
    détection du body vit dans _datapolicy_optin_info() (B1), consommée par la
    garde pré-forward _check_datapolicy_guard() (B2) AVANT tout appel paid.
    Conservé comme prédicat (et non supprimé) pour garder les call sites
    compilables en mode garde désactivée — mais aucun chemin ne doit le
    traiter comme "retryable" : tout retry DataPolicyError est supprimé.
    """
    return False


def _datapolicy_optin_info(resp_or_text) -> str | None:
    """[Étape 2B — B1] Extrait l'URL d'opt-in workspace d'un body DataPolicyError.

    Retourne l'URL complète (https://opencode.ai/workspace/<id>/go) si le body
    contient un DataPolicyError, sinon None. Accepte un objet response (avec
    .text) ou une str. Cap 2000 chars — jamais de log du body entier.
    """
    try:
        if hasattr(resp_or_text, "text"):
            txt = (getattr(resp_or_text, "text", "") or "")[:2000]
        else:
            txt = (resp_or_text or "")[:2000]
        low = txt.lower()
        if "datapolicy" not in low and "illegal invocation" not in low:
            return None
        import re

        m = re.search(r"https://opencode\.ai/workspace/\S+?/go", txt)
        if m:
            return m.group(0).rstrip(".,)\"'}]")
        return "opt-in requis (URL non extraite du body)"
    except Exception:
        return None


def _datapolicy_client_message(optin_url: str | None, account_alias: str = "") -> str:
    """[Étape 2B — B1] Message client explicite pour un 403 DataPolicyError.

    Remplace le trompeur « model/region may be restricted » quand le body
    upstream PROUVE un opt-in workspace manquant : cause exacte + URL
    d'activation + alias de compte. Le fix réel reste côté compte opencode.ai.
    """
    alias = f" (compte {account_alias})" if account_alias else ""
    url = optin_url or "opt-in requis (URL non extraite du body)"
    # [FIX classement harness] Le code HTTP amont n'apparaît PAS dans le texte client :
    # `classifyPiAiError()` (dsh-llm-pi-ai) teste `/\b(?:401|403)\b/` sur le TEXTE du
    # message, AVANT tous les autres cas, et en déduit « AUTH » → l'UI affiche
    # « API key is invalid ». Un refus de politique contenant « 403 » était donc présenté
    # comme une clé invalide, en masquant la cause réelle ET l'URL d'opt-in. Le statut
    # reste dans les logs ([datapolicy-guard] url=…) et dans le code HTTP.
    return (
        "Upstream DataPolicyError — ce modèle exige l'opt-in data du "
        f"workspace{alias} : {url}. Activez l'opt-in côté compte opencode.ai, "
        "puis réessayez. Le retry ne peut pas réparer ce cas."
    )


def _check_datapolicy_guard(resp, account_alias: str = "") -> str | None:
    """[Étape 2B — B2] Garde pré-forward DataPolicyError : body → message local.

    À appeler sur TOUT 403 paid AVANT tout retry/failover : si le body prouve
    un DataPolicyError, retourne le message client explicite (B1) — l'appelant
    doit répondre immédiatement, SANS retry same-key ni bascule alt-key
    (requête condamnée, C3 unifié). Retourne None si pas DataPolicyError
    (vrai 403 région → texte région conservé + failover normal).
    """
    try:
        if getattr(resp, "status_code", 0) != 403:
            return None
        url = _datapolicy_optin_info(resp)
        if url is None:
            return None
        _debug(f"  [datapolicy-guard] 403 DataPolicyError → garde pré-forward (pas de retry) url={url}")
        return _datapolicy_client_message(url, account_alias)
    except Exception:
        return None


# ── Étape 2C — C1 : contexte fallback corrélé par req_id ─────────────
# Threadé du site swap/fallback (jambe free) vers le site d'émission B1
# (jambe paid 403) : le message client dit les deux jambes au lieu du seul
# trompeur « model/region may be restricted ». Stockage clé = req_id
# (même granularité que _save_request/_stream_error_response). Cap mémoire :
# entrée pop() à la consommation + TTL implicite via _fallback_ctx_trim
# (une requête fallback = une entrée, pas de croissance). Logging-only :
# jamais de body brut, statuts + alias seulement.

# [025 T026] Les registres _FALLBACK_CTX/_FALLBACK_CTX_MAX/_FALLBACK_CTX_LAST
# vivent dans app.db.writer (lus par _save_request, peek O2 « émission 403
# avant persistance ») et sont ré-exportés ici en tête de module.


def _fallback_ctx_trim() -> None:
    """Borne la taille des registres C1/O2 (plus vieilles entrées d'abord)."""
    try:
        while len(_FALLBACK_CTX) > _FALLBACK_CTX_MAX:
            _FALLBACK_CTX.pop(next(iter(_FALLBACK_CTX)), None)
        while len(_FALLBACK_CTX_LAST) > _FALLBACK_CTX_MAX:
            _FALLBACK_CTX_LAST.pop(next(iter(_FALLBACK_CTX_LAST)), None)
    except Exception:
        pass


def _fallback_ctx_push(req_id, free_model, free_status) -> None:
    """Enregistre la jambe free au moment du swap free→paid (C1)."""
    try:
        if not req_id:
            return
        _FALLBACK_CTX[str(req_id)] = {
            "free_model": str(free_model or "?"),
            "free_status": int(free_status) if free_status is not None else "?",
        }
        _fallback_ctx_trim()
    except Exception:
        pass


def _fallback_ctx_pop(req_id):
    """Consomme le contexte C1 (émission B1 403) — one-shot par requête.

    [O2] la valeur poppée est aussi copiée dans _FALLBACK_CTX_LAST pour la
    persistance : l'émission 403 précède toujours _save_request, le peek O2
    y retrouvera free_model/free_status (pop SANS copy = free_status None).
    """
    try:
        if not req_id:
            return None
        _ctx = _FALLBACK_CTX.pop(str(req_id), None)
        if _ctx is not None:
            _FALLBACK_CTX_LAST[str(req_id)] = dict(_ctx)
            _fallback_ctx_trim()
        return _ctx
    except Exception:
        return None


# [Étape 2 — O3] Compteurs fallback/failover par cause (Prometheus + /metrics).
# Registres en mémoire, thread-safe (threading.Lock — mix sync/async, cf F-H3),
# logging-only : aucun effet sur le routage. Familles exposées :
#   proxy_fallback_total{leg="free_to_paid",cause="..."}
#   proxy_failover_total{leg="paid",cause="...",outcome="alt_key|guard_skip"}
# Causes free bornées (labels stables) : quota_429 / payload_400 /
# upstream_5xx / tunnel_vide / other.
_FB_METRICS_LOCK = threading.Lock()
_FB_FALLBACK_COUNTS: dict[tuple[str, str], int] = {}
_FB_FAILOVER_COUNTS: dict[tuple[str, str, str], int] = {}


# [Phase 3 refonte] Compteurs/bucketisation extraits vers
# observability/metrics.py (pur, état passé en paramètre). Les REGISTRES
# restent possédés ici (lus/mutés directement par test_o3_fallback_metrics.py,
# dont injection None en fail-soft) ; les wrappers lisent les globaux À
# L'APPEL.
from observability import metrics as _metrics_mod  # noqa: E402
from observability.metrics import fallback_cause as _fallback_cause  # noqa: E402
from upstream import quotas as _quotas_mod  # noqa: E402


def _bump_fallback_counter(leg: str, cause: str) -> None:
    """Incrémente un compteur fallback — fail-soft total (jamais de raise)."""
    _metrics_mod.bump_fallback_counter(_FB_FALLBACK_COUNTS, _FB_METRICS_LOCK, leg, cause)


def _bump_failover_counter(leg: str, cause: str, outcome: str) -> None:
    """Incrémente un compteur failover/garde paid — fail-soft total."""
    _metrics_mod.bump_failover_counter(_FB_FAILOVER_COUNTS, _FB_METRICS_LOCK, leg, cause, outcome)


def _reset_fallback_metrics() -> None:
    """Remise à zéro des compteurs O3 (tests uniquement) — jamais en runtime."""
    _metrics_mod.reset_fallback_metrics(_FB_FALLBACK_COUNTS, _FB_FAILOVER_COUNTS, _FB_METRICS_LOCK)


# ── [plan Lot 0] Métriques de diagnostic perf ──────────────────────────────
# Registres en mémoire (mêmes garanties que _FB_* : thread-safe via
# _FB_METRICS_LOCK, fail-soft, observabilité seule — aucune incidence sur le
# routage). Latences : ring buffer borné par métrique (deque maxlen), rendu
# Prometheus en gauge p50/p95/p99 + count sous /metrics.
_lat_rings: dict[str, "deque[float]"] = {}
_MISC_COUNTERS: dict[str, int] = {}


def _observe_latency_ms(name: str, ms: float) -> None:
    """Alimente le ring de latence ``name`` — fail-soft, jamais de raise."""
    _metrics_mod.observe_latency_ms(_lat_rings, _FB_METRICS_LOCK, name, ms)


def _bump_misc_counter(name: str) -> None:
    """Compteur simple (db_queuefull, fetch_quotas_429, …) — fail-soft."""
    _metrics_mod.bump_misc_counter(_MISC_COUNTERS, _FB_METRICS_LOCK, name)


# ── [plan-perf Lot 0/2] fetch_quotas sur 429 : compteur + cache court ───────
# Sans cache, une rafale de 429 sur le même workspace spammait l'endpoint de
# quotas (un fetch par 429). TTL 30 s (reco §5 du plan) : le reset_in_sec
# retourné évolue lentement, l'erreur induite sur la pause est négligeable et
# le 429 suivant re-valide après expiration. Pas de flag config : pure
# observabilité (compteur /metrics) + réduction de charge, rollback = TTL 0.
_FETCH_QUOTAS_429_TTL_S = 30.0
_fetch_quotas_429_cache: dict[str, tuple[float, dict]] = {}


def _bump_fetch_quotas_429() -> None:
    """Compteur proxy_misc_total{name="fetch_quotas_429"} — fail-soft."""
    _bump_misc_counter("fetch_quotas_429")


async def _fetch_quotas_429_cached(wid: str, cookie: str) -> dict:
    """fetch_quotas avec cache court (30 s) par workspace — anti-burst 429.

    [Phase 3] Mécanique extraite vers upstream/quotas.fetch_quotas_cached ;
    wrapper (cache possédé ici + import tardif dashboard.quota injecté en
    fetch_fn, comme avant). Fail-soft côté cache uniquement : toute erreur
    du fetch remonte à l'appelant (pause par défaut, historique).
    """
    from dashboard.quota import fetch_quotas  # import tardif : évite le cycle

    return await _quotas_mod.fetch_quotas_cached(
        _fetch_quotas_429_cache, wid, cookie, fetch_quotas, ttl_s=_FETCH_QUOTAS_429_TTL_S
    )


# ── [plan-perf Lot 2] Watchdog TTFB paid ─────────────────────────────────────
# Chemin paid sans station : une connexion TCP « demi-morte » peut retenir les
# headers indéfiniment (read 600s). Le watchdog coupe à ``timeout_s`` SANS
# premier byte, puis failover : 1) même clé, connexion neuve garantie (client
# jetable) ; 2) clé alternative enabled non-pausée. Borne dure : 2 tentatives
# max, ensuite UpstreamError 504 (comportement client existant). Jamais en
# cours de stream (bytes reçus = watchdog désarmé) — sinon faux positifs sur
# reasoning long / gros tool calls. Rollback : ttfb_watchdog.enabled=false.


# [Phase 3 refonte] Signal TTFB extrait vers upstream/quotas.py.
from upstream.clients import build_fresh_client as _build_fresh_client  # noqa: E402
from upstream.quotas import TTFBWatchdogTimeout as _TTFBWatchdogTimeout  # noqa: E402

_TTFB_FAILOVER_COUNTS: dict[tuple[str, str], int] = {}


def _bump_ttfb_failover(key_alias: str, stage: str) -> None:
    """Métrique proxy_ttfb_failover_total{key_alias, retry_stage} — fail-soft."""
    _quotas_mod.bump_ttfb_failover(_TTFB_FAILOVER_COUNTS, _FB_METRICS_LOCK, key_alias, stage)


def _upstream_max_retries() -> int:
    """[PLAN_ALIGNEMENT_CLIENT_OFFICIEL G2] Budget de reprises amont.

    SEUL point de lecture de ce réglage dans tout le fichier : les cinq sites
    (relais payant non-stream + les quatre bornes de flux) l'appellent au lieu
    de lire chacun leur ``yaml_get``, pour qu'augmenter le budget à 3-4
    tentatives sur les 502 reste une décision de configuration et pas une
    chasse à cinq endroits.

    Ordre de résolution — la rétro-compatibilité d'abord :
    ``upstream.max_retries`` (nouveau, absent aujourd'hui), puis l'historique
    ``streaming.retry_attempts`` (``2`` dans ``config.yaml``), puis ``2``.
    Tant que la nouvelle clé n'est pas écrite, la valeur effective est donc
    EXACTEMENT celle d'avant. Une clé nouvelle présente mais VIDE
    (``max_retries:`` → ``None``, ou ``max_retries: ''``) compte comme non
    écrite : sinon un YAML à moitié rempli ferait tomber sur ``2`` en dur au
    lieu de laisser l'historique s'exprimer.

    Le bornage et le refus des valeurs illisibles vivent dans
    ``upstream.retry.resolve_max_retries`` (module pur, testé seul).
    """
    try:
        _raw = yaml_get("upstream", "max_retries", None)
        if isinstance(_raw, str) and not _raw.strip():
            _raw = None
        if _raw is None:
            _raw = yaml_get("streaming", "retry_attempts", None)
        return _resolve_max_retries(_raw, default=2)
    except Exception:
        return 2


def _ttfb_watchdog_enabled() -> bool:
    try:
        _tw = yaml_get("circuit_breaker", "ttfb_watchdog", {}) or {}
        return bool(_tw.get("enabled", True)) if isinstance(_tw, dict) else True
    except Exception:
        return True


def _ttfb_watchdog_timeout_s() -> float:
    # Défaut 300 s = headerTimeout du client officiel (provider.ts) : le proxy
    # ne doit pas tuer (504) une requête que le client officiel attendrait.
    try:
        _tw = yaml_get("circuit_breaker", "ttfb_watchdog", {}) or {}
        _v = _tw.get("timeout_s", 300) if isinstance(_tw, dict) else 300
        v = float(_v or 300)
        return max(5.0, min(600.0, v))
    except Exception:
        return 300.0


def _alias_for_api_key(api_key: str) -> str:
    """Alias lisible d'une clé (métriques TTFB) — "?" si inconnue."""
    return _quotas_mod.alias_for_api_key(API_KEYS, api_key)


def _fresh_http_client() -> "httpx.AsyncClient":
    """Client jetable « connexion neuve » (retentative stage-1 du watchdog) —
    même config que le client partagé, garanti sans connexion demi-morte
    réutilisée. Le caller doit l'aclose().

    [Phase 3] Construction extraite vers upstream/clients.build_fresh_client ;
    wrapper (PROXY + builders possédés ici ; patché par
    test_perf_lot3_regressions.py).
    """
    return _build_fresh_client(proxy=PROXY, limits=_build_http_limits(), timeout=_build_http_timeout())


def _latency_snapshot() -> dict[str, tuple[int, float, float, float]]:
    """name -> (n, p50, p95, p99) en ms. Snapshot sous lock, tri hors lock."""
    return _metrics_mod.latency_snapshot(_lat_rings, _FB_METRICS_LOCK)


def _log_fallback(req_id, leg, free_model, free_status, paid_model, account_alias=None) -> None:
    """[O1] Log fallback unifié free→paid — même forme sur les 5 sites.

    Logging-only : statuts + alias seulement, jamais de body brut (C0).
    Le tag [fallback] commun rend le fallback requêtable en un grep.
    [O3] + incrément du compteur proxy_fallback_total par cause.
    """
    try:
        _alias = f" account={account_alias}" if account_alias else ""
        _debug(
            f"  [fallback] req_id={req_id} leg={leg} free {free_model!r} "
            f"free_status={free_status} → paid {paid_model!r}{_alias}"
        )
        _bump_fallback_counter("free_to_paid", _fallback_cause(free_status))
    except Exception:
        pass


def _status_word(code) -> str:
    """[FIX classement harness] Rend un statut amont en MOTS pour le texte client.

    `classifyPiAiError()` (dsh-llm-pi-ai) teste `/\b(?:401|403)\b/` sur le TEXTE du
    message AVANT tout le reste et en déduit « AUTH » → l'UI affiche « API key is
    invalid ». Un refus de politique (DataPolicy, free tier) annoncé avec « 403 »
    était donc présenté comme une clé invalide, en masquant la cause réelle. Les
    codes numériques restent dans les logs (`free_status=…`, `paid_status=…`).
    """
    try:
        n = int(code)
    except (TypeError, ValueError):
        return str(code)
    return {
        400: "requête refusée par l'amont",
        401: "authentification refusée par l'amont",
        403: "accès refusé par l'amont",
        404: "modèle introuvable en amont",
        429: "quota amont atteint",
    }.get(n, "échec amont")


def _correlated_403_message(msg, req_id):
    """[Étape 2C — C1] Préfixe corrélé free→paid sur un message 403/503 payant.

    msg = message B1 déjà calculé (DataPolicyError explicite OU texte région
    conservé) ; préfixe « free <modèle> → <cause>, paid fallback → »
    seulement si un contexte C1 existe pour ce req_id (requête réellement
    passée par le fallback). Sinon retourne msg inchangé (paid direct,
    pas de corrélation à affirmer). Ne touche JAMAIS au statut HTTP — seul
    le texte client est enrichi.
    """
    try:
        ctx = _fallback_ctx_pop(req_id)
        if not ctx:
            return msg
        # [FIX classement harness] statut rendu en mots : un « 403 » littéral dans le
        # texte faisait classer cette panne de POLITIQUE en « AUTH » par DSH
        # (« API key is invalid »), masquant l'URL d'opt-in qui est la vraie action.
        prefix = (
            f"free {ctx.get('free_model', '?')} → "
            f"{_status_word(ctx.get('free_status', '?'))} (échec jambe free), paid fallback → "
        )
        return prefix + (msg or "")
    except Exception:
        return msg


async def _do_request_with_retry(endpoint, body, headers, protocol, retry_on_429=True):
    """POST request with automatic 429/401 key failover and 5xx retry with backoff.

    Key failover (429/401) does NOT consume a retry attempt — it's a key change,
    not a retry. Only 5xx errors consume retries.

    Returns (response, final_headers) -- headers may differ after retry.
    Raises UpstreamError on connection/timeout/protocol failures.
    """
    # [Tier headers] La jambe payante est celle qui part ici ; si une tentative
    # free a échoué juste avant, le client voit le repli free→paid.
    try:
        _current_actual_tier.set("paid")
        if isinstance(body, dict):
            _current_actual_model.set(str(body.get("model") or "") or None)
        if _current_free_attempted.get():
            _current_fallback.set("free_to_paid")
    except Exception:
        pass
    # ── Orphan guard (defense in depth) ──
    # Garde chaînage : vers /responses avec previous_response_id/conversation,
    # l'appariement vit côté serveur — aucun filtrage (pas d'amputation).
    _chain_guard = body if (isinstance(body, dict) and "/responses" in (endpoint or "")) else None
    if isinstance(body, dict):
        if "messages" in body:
            body["messages"] = _drop_orphan_tool_messages(body["messages"], _chain_guard)
        elif "input" in body:
            body["input"] = _drop_orphan_responses_input(body["input"], _chain_guard)
            # [Correctif parité multi-tours] marqueur interne jamais envoyé à
            # l'upstream — consommé par le retry-once du caller.
            body.pop("_has_synthetic_reasoning_items", None)
    # [ALIGNEMENT 2026-10-20] Statuts rejouables = ceux du client officiel
    # (`packages/llm/src/route/executor.ts` : 429/503/504/529 + tout 5xx).
    # Avant : {500,502,503,504,499,408,409,425,529} — 409 et les statuts de
    # transport étaient rejoués, 429 et les 5xx hors liste ne l'étaient pas.
    # Source unique : `upstream.retry.RETRYABLE_STATUSES`.
    _RETRYABLE_STATUSES = set(RETRYABLE_STATUSES)
    # [G2] budget centralisé (upstream.max_retries, défaut inchangé)
    max_retries = _upstream_max_retries()
    attempt = 0
    # [plan-perf Lot 2] étape du watchdog TTFB (0=jamais déclenché,
    # 1=retentative même clé sur connexion neuve, 2=clé alternative).
    _ttfb_stage = 0
    _ttfb_on = _ttfb_watchdog_enabled()
    # Corps pré-sérialisé UNE fois — les bytes sont réutilisés entre tentatives
    _body_bytes = _serialize_json_body(body)
    headers = _with_json_content_type(headers)

    while attempt < max_retries:
        # [Parité client] la jambe paid parle comme le client officiel (UA +
        # x-opencode-*) sur les endpoints OpenAI-protocol. Setdefault : le
        # failover (qui remplace headers) reste intact, ré-enrichi ici.
        # Session par conversation quand le corps porte un chaînage.
        headers = _enrich_paid_wire_headers(headers, endpoint, _body_conversation_key(body))
        if protocol == "anthropic":
            headers = _ensure_anthropic_beta(headers, body)
        if DEBUG:
            _debug(
                f"  → upstream POST {endpoint} attempt {attempt + 1}/{max_retries} headers={_sanitize_headers(headers)}"
            )
        t0 = time.monotonic()
        _ttfb_fc = None
        try:
            if _ttfb_on:
                # [plan-perf Lot 2] Watchdog TTFB paid : borne le temps SANS
                # premier byte (= réponse complète ici, non-stream). Silences
                # intra-stream non concernés. stage 0 = client partagé ;
                # stages 1-2 = client jetable « connexion neuve » garantie.
                _pc = _ensure_http_client()
                if _ttfb_stage >= 1:
                    _pc = _fresh_http_client()
                    _ttfb_fc = _pc
                try:
                    resp = await asyncio.wait_for(
                        _pc.post(endpoint, content=_body_bytes, headers=headers),
                        timeout=_ttfb_watchdog_timeout_s(),
                    )
                except TimeoutError as _te:
                    raise _TTFBWatchdogTimeout(
                        f"TTFB watchdog : aucune réponse upstream en {_ttfb_watchdog_timeout_s():.3g}s"
                    ) from _te
            else:
                resp = await _ensure_http_client().post(endpoint, content=_body_bytes, headers=headers)
            # [plan Lot 0] TTFB upstream paid → alimente le recalibrage du seuil
            _observe_latency_ms("proxy_ttfb_upstream_ms", (time.monotonic() - t0) * 1000.0)
        except httpx.ConnectError as e:
            _debug(f"  ✗ connect error after {(time.monotonic() - t0) * 1000:.0f}ms: {e}")
            _log(f"  UPSTREAM CONNECT ERROR: {type(e).__name__}: {e}")
            raise UpstreamError(f"Cannot connect to upstream: {e}", status_code=502, original=e) from e
        except httpx.TimeoutException as e:
            _debug(f"  ✗ timeout after {(time.monotonic() - t0) * 1000:.0f}ms: {e}")
            _log(f"  UPSTREAM TIMEOUT: {type(e).__name__}: {e}")
            raise UpstreamError(f"Upstream request timed out: {e}", status_code=504, original=e) from e
        except httpx.RequestError as e:
            _debug(f"  ✗ request error after {(time.monotonic() - t0) * 1000:.0f}ms: {e}")
            _log(f"  UPSTREAM REQUEST ERROR: {type(e).__name__}: {e}")
            raise UpstreamError(f"Upstream request failed: {type(e).__name__}: {e}", status_code=502, original=e) from e
        except _TTFBWatchdogTimeout as _we:
            # [plan-perf Lot 2] Borne dure : 2 retentatives max (ne consomme ni
            # 429-failover ni les retries 5xx), ensuite 504 client.
            if _ttfb_stage >= 2:
                _bump_ttfb_failover("exhausted", "abort_504")
                raise UpstreamError(f"Upstream TTFB watchdog: {_we}", status_code=504, original=_we) from _we
            _ttfb_stage += 1
            _cur_key = _key_from_headers(headers, protocol)
            if _ttfb_stage == 1:
                _bump_ttfb_failover(_alias_for_api_key(_cur_key), "same_key_new_conn")
                _log(f"  TTFB watchdog → retentative même clé, connexion neuve ({_we})")
            else:
                _alt = _find_alternative_key(_cur_key)
                if not _alt:
                    _bump_ttfb_failover(_alias_for_api_key(_cur_key), "no_alt_504")
                    raise UpstreamError(
                        f"Upstream TTFB watchdog (aucune clé alternative): {_we}",
                        status_code=504,
                        original=_we,
                    ) from _we
                _bump_ttfb_failover(str(_alt.get("alias", "?")), "alt_key")
                _log(f"  TTFB watchdog → retentative clé alternative alias={_alt.get('alias', '?')}")
                headers = _get_auth_headers(protocol, entry=_alt)
            continue
        finally:
            if _ttfb_fc is not None:
                try:
                    await _ttfb_fc.aclose()
                except Exception:
                    pass

        elapsed_ms = (time.monotonic() - t0) * 1000
        _debug(
            f"  ← upstream {resp.status_code} in {elapsed_ms:.0f}ms | content-type={resp.headers.get('content-type', '?')}"
        )

        # Key failover on 429 — does NOT consume a retry attempt
        if retry_on_429 and resp.status_code == 429:
            failed_key = _key_from_headers(headers, protocol)
            # Fetch fresh quotas and pause key until exact reset time
            await _pause_key_for_quota_reset(failed_key)
            alt = _find_alternative_key(failed_key)
            if alt:
                _debug(f"  ⟳ 429 failover: {failed_key[:8]}… → alias={alt.get('alias', '?')}")
                _log("  429 on key, retrying with alternative key")
                _bump_failover_counter("paid", "quota_429", "alt_key")  # [O3]
                headers = _get_auth_headers(protocol, entry=alt)
                continue  # retry immediately without incrementing attempt
            # Mono-key / all paused: return the real 429 instead of replaying
            # the same paused key through the generic retry loop.
            return resp, headers

        # Key failover on 529 overloaded — parité officielle : l'officiel file
        # d'attente sur 529, nous on bascule de clé immédiatement (mieux que
        # l'officiel, sans changer le contrat client qui voit 529+overloaded
        # si toutes les clés sont surchargées).
        if retry_on_429 and resp.status_code == 529 and len(API_KEYS) > 1:
            failed_key = _key_from_headers(headers, protocol)
            try:
                _key_pauser.pause_key(failed_key, 60, "529 Overloaded (temporary)")
            except Exception:
                pass
            alt = _find_alternative_key(failed_key)
            if alt:
                _debug(f"  ⟳ 529 failover: {failed_key[:8]}… → alias={alt.get('alias', '?')}")
                _log("  529 overloaded on key, retrying with alternative key")
                try:
                    _bump_failover_counter("paid", "overloaded_529", "alt_key")
                except Exception:
                    pass
                headers = _get_auth_headers(protocol, entry=alt)
                continue

        # Key failover on 401 — does NOT consume a retry attempt.
        # [2026-10-29] Pause MÊME avec une clé unique : sinon une clé morte
        # n'était jamais marquée, `_has_usable_paid_key()` restait vrai et
        # chaque requête rejouait le 401 au lieu de basculer sur la jambe
        # gratuite. Le nombre de clés ne change pas la validité de la clé.
        if resp.status_code == 401:
            failed_key = _key_from_headers(headers, protocol)
            # Log the 401 response body to help diagnose dead/revoked keys
            try:
                _err_body = resp.text[:500] if hasattr(resp, "text") else str(resp.content[:500])
            except Exception:
                _err_body = "(unable to read response body)"
            _debug(f"  [auth] 401 response body: {_redact(_err_body, 500)}")
            # 401 = key temporarily unavailable (quota exhausted) → pause 1h
            if failed_key:
                _key_pauser.pause_key(failed_key, KEY_PAUSE_401_SEC, "401 Unauthorized (temporary)")
            alt = _find_alternative_key(failed_key)
            if alt:
                _debug(f"  ⟳ 401 failover: {failed_key[:8]}… → alias={alt.get('alias', '?')}")
                _log("  401 on key (invalid/revoked), retrying with alternative key")
                _bump_failover_counter("paid", "auth_401", "alt_key")  # [O3]
                headers = _get_auth_headers(protocol, entry=alt)
                continue  # retry immediately without incrementing attempt

        # Key failover on 403 — does NOT consume a retry attempt
        # 403 = region/model blocked for the key (e.g. RegionError). Pause the
        # key and try another account before surfacing anything to the client.
        if retry_on_429 and resp.status_code == 403 and len(API_KEYS) > 1:
            # [Étape 2B — B2/C3] UNIFIÉ : DataPolicyError = JAMAIS retryable.
            # _is_retriable_datapolicy() retourne toujours False : le body policy
            # hit se résout côté compte (opt-in workspace), pas en rejouant la
            # même requête. La garde pré-forward _check_datapolicy_guard() aux
            # sites d'émission (B1) produit le message client explicite avec URL.
            # → pas de pause, pas de failover alt-key : remonter tel quel pour
            # que le site B1 émette le message explicite immédiatement.
            if _datapolicy_optin_info(resp) is not None:
                _debug("  [datapolicy-guard] paid 403 DataPolicyError → pas de failover (requête condamnée)")
                _bump_failover_counter("paid", "datapolicy_403", "guard_skip")  # [O3]
                return resp, headers
            failed_key = _key_from_headers(headers, protocol)
            try:
                _err_body = resp.text[:500] if hasattr(resp, "text") else str(resp.content[:500])
            except Exception:
                _err_body = "(unable to read response body)"
            _debug(f"  [auth] 403 response body: {_redact(_err_body, 500)}")
            # Parité config : pause 403 configurable comme 401 (défaut 1800s),
            # lue live pour hot-reload.
            try:
                _pause_403 = float(yaml_get("key_pause", "key_pause_403_sec", 1800) or 1800)
            except Exception:
                _pause_403 = 1800
            _model_for_key = str(
                _current_requested_model.get()
                or ((body or {}).get("model") if isinstance(body, dict) else "")
                or ""
            )
            _key_pauser.pause_key(
                failed_key,
                _pause_403,
                "403 Forbidden (region/model not allowed)",
                model=_model_for_key,
            )
            alt = _find_alternative_key(failed_key, model=_model_for_key)
            if alt:
                _debug(f"  ⟳ 403 failover: {failed_key[:8]}… → alias={alt.get('alias', '?')}")
                _log("  403 on key, retrying with alternative key")
                _bump_failover_counter("paid", "region_403", "alt_key")  # [O3]
                headers = _get_auth_headers(protocol, entry=alt)
                continue  # retry immediately without incrementing attempt

        # [Étape 2B — B2/C3] UNIFIÉ : le retry same-key DataPolicyError (V4,
        # multi-clé comme single-clé) est SUPPRIMÉ — _is_retriable_datapolicy()
        # retourne toujours False. Rejouer la même requête ne résout jamais un
        # policy hit : fix côté compte (opt-in workspace, voir message B1).

        # Retry on 502/503/504 (+408/409/425/529 parité SDK) with backoff — DOES consume a retry attempt
        # Parité officielle : honore Retry-After upstream + jitter (évite thundering herd).
        # [P0-5] Politique centralisée upstream.retry (même comportement : exp
        # 1s/2s, Retry-After jusqu'à max_pause 600s, jitter ±25%).
        # [G1] Lecture du CORPS, pas seulement du statut : un statut ambigu
        # (400/404/408/409/422/425) dont le corps déclare une surcharge
        # transitoire (`server_is_overloaded` / `server_error`) se rejoue.
        # Borné par `max_retries` comme les autres, et jamais sur
        # 401/403/429/499 (failover de clé / fenêtre auth, géré plus haut).
        _motif_retry = False
        if resp.status_code not in _RETRYABLE_STATUSES:
            try:
                _motif_retry = _motif_retryable(resp.status_code, resp.text[:4000])
            except Exception:
                _motif_retry = False
        if (resp.status_code in _RETRYABLE_STATUSES or _motif_retry) and attempt < max_retries - 1:
            _ra = (
                (resp.headers.get("retry-after") or resp.headers.get("Retry-After") or "").strip()
                if hasattr(resp, "headers")
                else ""
            )
            # Parité officielle : honorer la consigne amont jusqu'à max_pause
            # (600s défaut), pas 120s tronqués. Au-delà → backoff local pour
            # ne pas bloquer un worker.
            _ra_f = _parse_retry_after(_ra, max_s=600.0)
            wait = _compute_retry_delay(attempt, retry_after=_ra_f, base=1.0, cap=600.0)
            _debug(f"  ⟳ retry {resp.status_code} in {wait:.1f}s")
            _log(f"  RETRY {resp.status_code} after {wait:.1f}s (attempt {attempt + 1}/{max_retries})")
            await asyncio.sleep(wait)
            attempt += 1
            continue

        return resp, headers

    # Should not reach here, but safety fallback
    return resp, headers


def _update_token_usage(model_id, inp, out, cache, cache_creation=0):
    """Thread-safe update of in-memory token counters.

    `cache_creation` (tokens d'écriture cache — la part la plus chère) :
    avant, extrait mais jamais compté (F3). Clé `cache_write` (setdefault :
    les snapshots existants sans la clé restent valides).
    """
    try:
        # [audit 2026-10-30] Upstreams occasionally send nulls/negatives
        # (cached-only usage, gateway bugs). Clamp before summing so the
        # dashboard never shows a negative input total.
        def _nn(value):
            try:
                return max(0, int(value or 0))
            except (TypeError, ValueError):
                return 0

        _inp = _nn(inp)
        _out = _nn(out)
        _cache = _nn(cache)
        _cache_creation = _nn(cache_creation)
        with _token_lock:
            if model_id not in _token_usage:
                _token_usage[model_id] = {"input": 0, "output": 0, "cache": 0, "cache_write": 0}
            _token_usage[model_id].setdefault("cache_write", 0)
            _token_usage[model_id]["input"] += _inp
            _token_usage[model_id]["output"] += _out
            _token_usage[model_id]["cache"] += _cache
            _token_usage[model_id]["cache_write"] += _cache_creation
        _debug(
            f"  [tokens] _update_token_usage: model={model_id} +{_inp} in +{_out} out +{_cache} cache +{_cache_creation} cache_write | totals: {_token_usage[model_id]}"
        )
    except Exception as e:
        _debug(f"  ✗ _update_token_usage failed: {type(e).__name__}: {e}")
        _log(f"  WARN: _update_token_usage failed for {model_id!r}: {type(e).__name__}: {e}")


async def _save_and_log_request(
    req_id,
    model_id,
    original_model,
    start_time,
    inp,
    out,
    cache,
    protocol,
    is_stream,
    thinking_type,
    effort,
    client_ip,
    account_alias,
    tools,
    log_tag="",
    tools_used=None,
    request_body=None,
    response_body=None,
    free_model_ip=None,
    identity=None,
    free_status=None,
    paid_status=None,
    success=True,
    error=None,
    response_preview=None,
    ttfb_ms=None,
    stop_reason=None,
    aborted=False,
    station_override=None,
    server_host=None,
):
    """Log success and save to DB (success=False si tour agent vide suspect)."""
    # [suspect_tiny_output P0] Un tour « énorme input + micro output + aucun
    # tool call » est inutilisable pour le harness mais arrivait en
    # success=True. Bascule en échec typé (stats honnêtes, filtrable).
    if success and _is_suspect_tiny_output(inp, out, tools_used):
        success = False
        error = error or _SUSPECT_TINY_ERROR
        log_tag = f"{log_tag} suspect_tiny_output".strip()
        _log(
            f"  WARN suspect_tiny_output: {model_id} in={inp} out={out} "
            f"(tour agent vide → marqué échec, CB non récompensé)"
        )
        # [preview P0-obs] post-mortem du tour vide : le response_body des
        # streams est volontairement NULL (volumétrie) — on n'y stocke que ce
        # preview borné, uniquement sur suspect (surcoût stockage ~nul).
        if not response_body and response_preview:
            response_body = "[stream-preview] " + str(response_preview)[:500]
    # Free-channel stamp first: the IP/identity of the free attempt beats the
    # current IP (mid-stream 429 + background rotation must keep the pre-rotation
    # IP). Falls back to auto-detect for -free models when no stamp exists.
    if free_model_ip is None or identity is None:
        _attempt = _current_free_attempt.get()
        if _attempt:
            if free_model_ip is None:
                free_model_ip = _attempt.get("ip") or None
            if identity is None:
                identity = _attempt.get("identity") or None
    if free_model_ip is None and "-free" in (model_id or ""):
        # Station actually used by the free attempt (dual station) beats
        # station 1's IP — a mid-stream 429 + background rotation must
        # keep the pre-rotation station IP.
        _station = _free_ip_pool.active_station if _free_ip_pool else None
        vpn = _station or _vpn_manager
        if vpn and vpn.current_ip:
            free_model_ip = vpn.current_ip
        else:
            free_model_ip = await _get_cached_public_ip()

    alias_tag = f" | account={account_alias}" if account_alias else ""
    if free_model_ip:
        alias_tag = f" | vpn_ip={free_model_ip}"
    _log(f"  ← {model_id} | +{inp} in{log_tag} | +{out} out{log_tag} | +{cache} cache{alias_tag}")
    try:
        await _save_request(
            req_id,
            model_id,
            original_model,
            _elapsed_ms(start_time),
            inp,
            out,
            cache,
            success=success,
            error=error,
            protocol=protocol,
            is_stream=is_stream,
            thinking=thinking_type,
            effort=effort,
            client_ip=client_ip,
            account_alias=account_alias,
            tools=tools,
            tools_used=tools_used,
            request_body=request_body,
            response_body=response_body,
            free_model_ip=free_model_ip,
            identity=identity,
            free_status=free_status,
            paid_status=paid_status,
            ttfb_ms=ttfb_ms,
            stop_reason=stop_reason,
            aborted=aborted,
            station=station_override,
            server_host=server_host,
        )
    except Exception as e:
        _debug(f"  ✗ save_request failed: {type(e).__name__}: {e}")
        _log(f"  WARN: save_request failed: {type(e).__name__}: {e}")


async def _log_and_save_error(
    req_id,
    model_id,
    original_model,
    start_time,
    status_code,
    resp_text,
    protocol,
    is_stream,
    thinking_type,
    effort,
    client_ip,
    account_alias,
    tools,
    tools_used=None,
    request_body=None,
    response_body=None,
    free_status=None,
    paid_status=None,
):
    """Log error and save to DB with success=False."""
    _log(f"  ERROR {status_code}: {_redact(resp_text, 300)}")
    try:
        await _save_request(
            req_id,
            model_id,
            original_model,
            _elapsed_ms(start_time),
            0,
            0,
            0,
            success=False,
            error=f"HTTP {status_code}",
            protocol=protocol,
            is_stream=is_stream,
            thinking=thinking_type,
            effort=effort,
            client_ip=client_ip,
            account_alias=account_alias,
            tools=tools,
            tools_used=tools_used,
            request_body=request_body,
            response_body=response_body,
            free_status=free_status,
            paid_status=paid_status,
        )
    except Exception as e:
        _debug(f"  ✗ save_request (error path) failed: {type(e).__name__}: {e}")
        _log(f"  WARN: save_request (error path) failed: {type(e).__name__}: {e}")


# ── Streaming helpers ───────────────────────────────────────────


def _make_stream_retry_loop(protocol):
    """Return a retry function for streaming 429/401 handling.

    Returns (attempt_headers, should_retry) where should_retry=True means
    the caller should `continue` the outer loop.
    """

    async def _handle_429(headers, status_code, attempt, resp_headers=None, resp_text=None, model=""):
        # B4 idempotence: 400 never retries here (param=name would pause_key uselessly).
        # Credit 400 retry is handled explicitly in the non-stream caller after checking
        # "Insufficient balance" / "Monthly usage limit" in resp.text (see messages() P2).
        # [Étape 2C — C3] DataPolicyError 403 = requête condamnée (opt-in workspace
        # manquant) : JAMAIS de pause ni de failover alt-key — un retry ne répare
        # rien (prouvé : 97/97 bodies identiques, MODE B) et pauserait à tort une
        # clé saine 1800 s. Retour (headers, False) : l'appelant tombe sur le site
        # d'émission B1 qui répond le message opt-in explicite. Garde unifiée avec
        # le non-stream (_do_request_with_retry : même short-circuit, Étape 2B).
        # NOTE : resp_text est normalisé bytes→str ici pour que les 4 sites
        # d'appel puissent passer (await resp.aread()) brut sans décoder.
        if status_code == 403 and resp_text:
            _txt = resp_text.decode("utf-8", "replace") if isinstance(resp_text, (bytes, bytearray)) else resp_text
            if isinstance(_txt, str) and _datapolicy_optin_info(_txt) is not None:
                _debug("  [datapolicy-guard] stream 403 DataPolicyError → pas de pause/failover (requête condamnée)")
                _bump_failover_counter("paid", "datapolicy_403", "guard_skip")  # [O3]
                return headers, False
        # [Lot B2] failover étendu au-delà de attempt==0 : chaque clé en
        # échec est pausée avant la recherche d'alternative, donc chaque
        # failover progresse vers une clé fraîche (P6).
        # [2026-10-29] 401 : pause même avec une clé unique. Sinon une clé
        # morte n'était jamais marquée et le stream rejouait le 401 à chaque
        # requête au lieu de laisser la jambe gratuite prendre le relais.
        # [audit 2026-10-30] 429 quota exhausts the key whether or not another
        # key exists: pause it even in mono-key mode. 403 stays failover-only
        # (a region/model refusal must not freeze a still-valid key).
        _pause_or_failover = status_code in (401, 429) or (len(API_KEYS) > 1 and status_code == 403)
        if _pause_or_failover:
            failed_key = _key_from_headers(headers, protocol)
            _model_for_key = str(_current_requested_model.get() or model or "")
            if status_code == 429:
                # Fetch fresh quotas and pause key until exact reset time
                await _pause_key_for_quota_reset(failed_key)
            elif status_code == 401:
                # [§14.1.15 v10] aligné sur le non-stream : même code HTTP =
                # même pause (l'ancien 24h créait une incohérence stream/non).
                if failed_key:
                    _key_pauser.pause_key(failed_key, KEY_PAUSE_401_SEC, "401 Unauthorized (temporary)")
            elif status_code == 403:
                # 403 = region/model blocked for key → pause configurable
                # (parité avec le non-stream ; l'ancien 1800 s était figé).
                try:
                    _pause_403 = float(yaml_get("key_pause", "key_pause_403_sec", 1800) or 1800)
                except Exception:
                    _pause_403 = 1800
                _key_pauser.pause_key(
                    failed_key,
                    _pause_403,
                    "403 Forbidden (region/model not allowed)",
                    model=_model_for_key,
                )
            alt = _find_alternative_key(failed_key, model=_model_for_key)
            if alt:
                _log(f"  {status_code} on key, retrying with alternative key")
                # [O3] cause bornée par statut (labels stables) : 429 quota,
                # 401 auth, 403 région (le datapolicy short-circuite plus haut).
                _cause = {429: "quota_429", 401: "auth_401", 403: "region_403"}.get(status_code, "other")
                _bump_failover_counter("paid", _cause, "alt_key")
                return _get_auth_headers(protocol, entry=alt), True
        return headers, False

    return _handle_429


async def _stream_error_response(
    req_id,
    model_id,
    original_model,
    start_time,
    status_code,
    resp_body,
    protocol,
    thinking_type,
    effort,
    client_ip,
    account_alias,
    tools,
    error_payload,
    tools_used=None,
    request_body=None,
    free_status=None,
    paid_status=None,
    error_label=None,
    client_protocol=None,
):
    """Handle streaming error: log, save DB, yield error SSE event. Returns the error event bytes."""
    _log(f"  ERROR {status_code}: {_redact(resp_body, 300)}")
    await _save_request(
        req_id,
        model_id,
        original_model,
        _elapsed_ms(start_time),
        0,
        0,
        0,
        success=False,
        error=error_label or f"HTTP {status_code}",
        protocol=protocol,
        is_stream=True,
        thinking=thinking_type,
        effort=effort,
        client_ip=client_ip,
        account_alias=account_alias,
        tools=tools,
        tools_used=tools_used,
        request_body=request_body,
        free_status=free_status,
        paid_status=paid_status,
    )
    # Parité protocole : sur route OpenAI le client attend `data: {"error":...}`
    # + `[DONE]`, jamais `event: error` Anthropic (erreur invisible sinon).
    #
    # [V5.2] La forme suit le protocole du CLIENT, pas celui de l'amont. Bug
    # mesuré : un client Anthropic (`/v1/messages`) servant un modèle free
    # (amont chat) recevait `data: {"error":…}` + `data: [DONE]` — du JSON
    # OpenAI dans un flux Anthropic. Le SDK Anthropic n'y voit pas une erreur :
    # il ignore les lignes sans `event:` et le client conclut à un flux vide.
    try:
        _proto = str(client_protocol or protocol or "").lower()
    except Exception:
        _proto = ""
    if _proto in ("openai", "chat", "responses"):
        try:
            _em = error_payload.get("error", {}) if isinstance(error_payload, dict) else {}
            _emsg = _em.get("message", "upstream error") if isinstance(_em, dict) else str(error_payload)[:500]
            _etype = _em.get("type", "api_error") if isinstance(_em, dict) else "api_error"
        except Exception:
            _emsg, _etype = "upstream error", "api_error"
        return (
            b"data: "
            + _json_dumps_str({"error": {"message": _emsg, "type": _etype}}, ensure_ascii=False).encode()
            + b"\n\ndata: [DONE]\n\n"
        )
    return _sse("error", error_payload)


async def _safe_aread(resp, timeout: float = 4.0) -> bytes:
    """Lecture du body d'une réponse en erreur, bornée dans le temps.

    curl_cffi n'est PAS fiable sur un second ``aread()`` : une fois le body
    consommé (capture-400-stream), le second appel peut attendre
    indéfiniment. Observé le 22/10 18:27Z : un 429 sur ``glm-5.3-flash-free``
    a bloqué la requête 96 s, sans aucune ligne de log, avant le retry.
    Toute lecture best-effort sur le chemin d'erreur doit donc être bornée.
    """
    # [fix 22/10 19:04Z] Ne JAMAIS relire un body déjà lu : curl_cffi peut
    # suspendre le second ``aread()`` indéfiniment (observé 119 s, zéro log,
    # boucle asyncio vivante). ``asyncio.wait_for`` ne suffit pas si la
    # coroutine ignore l'annulation. On mémorise donc le premier résultat sur
    # la réponse : capture-400 → décision 429 → refus réutilisent le même
    # body, une seule lecture réseau.
    _cached = getattr(resp, "_oc_read_body", None)
    if _cached is not None:
        return _cached
    try:
        _b = await asyncio.wait_for(resp.aread(), timeout=timeout)
    except Exception:
        _b = b""
    if isinstance(_b, (bytes, bytearray)):
        _data = bytes(_b)
    else:
        _data = str(_b or "").encode("utf-8", "replace")
    try:
        resp._oc_read_body = _data
    except Exception:
        pass
    return _data


async def _capture_free_stream_error_body(resp, req_id, free_model, tag, attempt):
    """[capture-400-stream] persister le body d'erreur upstream sur la voie
    streaming — sinon aveugle (mémoire panneau 200 lignes + DB sans body).
    Lecture seule, appelée uniquement sur les tentatives RETENTÉES (budget
    non épuisé) : le payload étant rejoué à l'identique, la tentative finale
    (refuse/paid) garde un body vierge — aucun double-aread, aucun changement
    de comportement."""
    _b = await _safe_aread(resp)
    _t = _b.decode("utf-8", "replace")
    _debug(
        f"  [free-400-stream] req_id={req_id} leg=free {free_model!r} status={resp.status_code} attempt={attempt} ({tag}) body={_t[:512]!r}"
    )


def _persist_free_400_wire(req_id, free_model, tag, wire_body, status=400) -> str:
    """[LOT0-400] Persiste le body wire COMPLET d'un 400 free pour analyse.

    Lecture seule : dump disque logs/free400_<req_id>.json (body upstream
    exact, non tronqué) + ligne debug structurée (clés racine, types
    input[], tailles, sha256). Jamais de Mutation de comportement —
    tout est best-effort (try/except), retourne le sha ou "".
    Le dump est supprimé après analyse (contient le contexte utilisateur).
    """
    try:
        import hashlib as _hl

        try:
            _raw = _serialize_json_body(wire_body)
        except Exception:
            _raw = b""
        _sha = _hl.sha256(_raw).hexdigest()[:16] if _raw else ""
        _keys: list = []
        _types: dict = {}
        _sizes: dict = {}  # int (compteurs) et str (extraits ≤80c) — debug only
        try:
            if isinstance(wire_body, dict):
                _keys = sorted(wire_body.keys())
                _inp = wire_body.get("input")
                if isinstance(_inp, list):
                    from collections import Counter as _Ct

                    _types = dict(_Ct(it.get("type", "?") if isinstance(it, dict) else "?" for it in _inp))
                    _sizes["n_input"] = len(_inp)
                    try:
                        _sizes["reasoning_items"] = sum(
                            1 for it in _inp if isinstance(it, dict) and it.get("type") == "reasoning"
                        )
                        _sizes["fn_call"] = sum(
                            1 for it in _inp if isinstance(it, dict) and it.get("type") == "function_call"
                        )
                        _sizes["fn_output"] = sum(
                            1 for it in _inp if isinstance(it, dict) and it.get("type") == "function_call_output"
                        )
                    except Exception:
                        pass
                _tools = wire_body.get("tools")
                if isinstance(_tools, list):
                    _sizes["n_tools"] = len(_tools)
                for _k in (
                    "reasoning",
                    "tool_choice",
                    "max_output_tokens",
                    "temperature",
                    "top_p",
                    "stream",
                    "stream_options",
                ):
                    if _k in wire_body:
                        try:
                            _sizes[_k] = str(wire_body.get(_k))[:80]
                        except Exception:
                            pass
        except Exception:
            pass
        _debug(
            f"  [free-400-wire] req_id={req_id} leg=free {free_model!r} "
            f"status={status} ({tag}) sha={_sha} wire_bytes={len(_raw)} "
            f"keys={_keys} input_types={_types} sizes={_sizes}"
        )
        if _raw:
            try:
                _fn = os.path.join(LOG_DIR, f"free400_{str(req_id).replace('/', '_')}.json")
                # C1 : le dump disque ne persiste pas les ses_/msg_ en clair
                # (le sha reste calculé sur le wire brut pour corrélation).
                try:
                    _scrubbed = _redact(_raw.decode("utf-8", "replace")).encode("utf-8")
                except Exception:
                    _scrubbed = _raw
                with open(_fn, "wb") as _fh:
                    _fh.write(_scrubbed)
            except Exception:
                pass
        return _sha
    except Exception:
        return ""


async def _free_stream_refuse_bytes(
    resp,
    req_id,
    free_model,
    original_model,
    start_time,
    protocol,
    thinking_type,
    effort,
    client_ip,
    tool_names,
    request_body,
    client_protocol=None,
):
    # C1c : le refus dit VRAI — vrai statut upstream + vrai message (tronqué).
    # Le refus reste un refus (strict respecté), mais 400 → 400, jamais 429 fabriqué.
    # [PLAN_CORRECTION_FAUX_429 Lot A1/E6] Retry-After réel uniquement (omis si absent).
    _status = resp.status_code
    _body = await _safe_aread(resp)
    # [capture-400-stream] le body d'erreur upstream n'était persisté nulle
    # part en streaming (_log = mémoire panneau 200 lignes, DB = "HTTP 400"
    # sans body) : tout 400 stream restait aveugle. Parité avec le non-stream
    # [free-400] (body tronqué + redacté, jamais de Mutation de comportement).
    try:
        _cap = _body.decode("utf-8", "replace") if isinstance(_body, (bytes, bytearray)) else str(_body)
    except Exception:
        _cap = ""
    _debug(f"  [free-400-stream] req_id={req_id} leg=free {free_model!r} status={_status} body={_cap[:512]!r}")
    try:
        import logging as _logging

        _logging.getLogger("vpn_gate").warning(
            "[free-400-stream] status=%s model=%r body=%r",
            _status,
            free_model,
            _cap[:512],
        )
    except Exception:
        pass
    _retry_after = (resp.headers.get("retry-after", "") or "").strip()
    # [fix faux-429 stream] Miroir de free_refusal_response (non-stream) : on ne
    # brandit « quota épuisé » que pour un VRAI quota (motif dans le corps).
    # Un 429 « Endpoint is unavailable » = surcharge serveur transitoire :
    # message véridique + type overloaded_error (jamais rate_limit_error).
    if _status == 429 and _is_free_quota_failure(_status, _cap):
        _reason429 = _client_429_reason()
        _count_client_429(_reason429)
        if _retry_after:
            _msg429 = f"Free quota exhausted on all VPN stations. Retry after {_retry_after}s."
        else:
            _msg429 = "Free quota exhausted on all VPN stations."
        _payload = {
            "type": "error",
            "error": {
                "type": "rate_limit_error",
                "message": _msg429,
                "reason": _reason429,
            },
        }
    else:
        # [fix faux-429 stream] Branch transitoire : 429 SANS motif quota
        # (« Endpoint is unavailable ») ou autre statut. Parité non-stream
        # (classify_upstream_error) : type déduit du corps — overloaded_error
        # pour la surcharge, api_error sinon — et message véridique portant
        # le vrai corps (tronqué + redacté), jamais « quota épuisé ».
        _, _etype = _classify_upstream_error(_status, _cap)  # statut déjà porté par _status
        # [V5.2] Si l'amont nomme lui-même son type d'erreur (et qu'il est au
        # vocabulaire Anthropic), on le relaie : « tel quel » veut dire tel quel.
        # Un `api_error` fourre-tout alors que l'amont disait `server_error` est
        # une information perdue. Les motifs de surcharge/quota gardent la
        # priorité (ils viennent d'être calculés ci-dessus).
        if _etype == "api_error":
            _vocab = (
                "openai"
                if str(client_protocol or protocol or "").lower()
                in (
                    "openai",
                    "chat",
                    "responses",
                )
                else "anthropic"
            )
            _etype = _extract_upstream_error_type(_cap, _vocab) or _etype
        _payload = {
            "type": "error",
            "error": {
                "type": _etype,
                "message": f"Free model request failed: {_status_word(_status)} — {_redact(_body, 300)}",
            },
        }
    # [V8.1] Le client verra 200 (le flux SSE est déjà ouvert) ; la métrique doit
    # voir le vrai statut amont. Sans ça, `/api/free-health` déclarait
    # `jev-1.13-free` servi alors que l'amont le refusait à chaque appel.
    try:
        _current_free_refusal.set((free_model, int(_status)))
    except Exception:
        pass
    return await _stream_error_response(
        req_id,
        free_model,
        original_model,
        start_time,
        _status,
        _body,
        protocol,
        thinking_type,
        effort,
        client_ip,
        "free (no auth)",
        tool_names,
        _payload,
        request_body=request_body,
        free_status=_status,
        client_protocol=client_protocol,
    )


async def _free_429_stream_decision(free_model, resp, _attempt, forced_pool, track_model):
    # [fix rotation-storm] On lit le corps du 429 (best-effort) pour
    # distinguer un VRAI quota per-IP (rotation d'IP utile) d'une surcharge
    # serveur transitoire (« Endpoint is unavailable » → rotation INUTILE :
    # l'IP neuve serait rejetée pareil, on consumerait IP + handshake AUTH
    # NordVPN pour rien). ``resp.aread()`` est idempotent : le ``await
    # resp.aread()`` du relais d'erreur plus bas renverra le cache.
    # Corps illisible ou vide → "" → ``is_free_quota_failure=False`` → PAS de
    # rotation (défaut storm-safe : mieux vaut manquer une rotation que
    # re-déclencher la rafale auto-destructrice).
    try:
        _raw = await _safe_aread(resp)
        _body = _raw.decode("utf-8", "ignore")
    except Exception:
        _body = ""
    refuse = _on_free_429_stream(
        free_model,
        resp.headers.get("retry-after", ""),
        forced_pool=forced_pool,
        body=_body,
    )
    if not refuse and _attempt + 1 < effective_free_max_attempts(forced_pool):
        # [fix quota-vs-breaker] Marque la tentative comme quota 429 : le
        # prochain _open_free_stream(fresh_station=True) transmettra
        # rate_limited=True au pool (pas de faux signal timeout corrélé).
        try:
            _att = dict(_current_free_attempt.get() or {})
            _att["rate_limited"] = True
            _current_free_attempt.set(_att)
        except Exception:
            pass
        _log_free_model_usage(
            track_model,
            free_model,
            "free (no auth)",
            "free (no auth)",
            resp.status_code,
            ip=_free_usage_ip(),
        )
        _log(
            f"  FREE {free_model!r} RATE LIMITED (429) → retry station fraîche (essai {_attempt + 2}/{effective_free_max_attempts(forced_pool)})"
        )
        return "retry_free", refuse
    # [fix strict_free 429] Budget d'essais free épuisé : en mode tunnel
    # (vpn/socks5) + strict_free, refuser honnêtement au lieu de lancer une
    # jambe payante. Le chemin historique ne refusait que si
    # ``_free_stations_exhausted()`` était vrai — or il renvoie False dès
    # qu'une rotation est en vol, ce qui faisait tomber un 429 quota sur la
    # clé payante (expirée) au lieu du refus strict attendu.
    if not refuse and IP_ROTATION.get("strict_free", False) and _free_proxy_mode() in ("vpn", "socks5"):
        _log(
            f"  FREE {free_model!r} 429 quota — budget d'essais épuisé "
            f"({_attempt + 1}/{effective_free_max_attempts(forced_pool)}) → refus strict (aucune jambe payante)"
        )
        refuse = True
    return "fallback_paid", refuse


async def _free_non429_cooldown_strict(
    resp,
    free_model,
    req_id,
    original_model,
    start_time,
    protocol,
    thinking_type,
    effort,
    client_ip,
    tool_names,
    request_body,
    tag,
    client_protocol=None,
):
    _set_free_cooldown(free_model, 60, _free_attempt_station())
    if IP_ROTATION.get("strict_free", False):
        # C1d : le chemin refuse-avant-bookkeep ne passe jamais par
        # _free_fallback_bookkeep → pousser le ctx ici pour que
        # free_status soit persisté (sinon NULL en DB). Log en _log
        # (diagnostic sans DEBUG).
        _fallback_ctx_push(req_id, free_model, resp.status_code)
        _log(
            f"  [{tag}] req_id={req_id} leg=free→refuse free_status={resp.status_code} free_model={free_model!r} (strict_free GUI)"
        )
        return True, await _free_stream_refuse_bytes(
            resp,
            req_id,
            free_model,
            original_model,
            start_time,
            protocol,
            thinking_type,
            effort,
            client_ip,
            tool_names,
            request_body,
            # [V5.2] sans ce relais, le refus émis ici repartait en forme
            # OpenAI (`data: {"error"}` + [DONE]) même pour un client
            # Anthropic : c'est exactement le défaut mesuré en direct.
            client_protocol=client_protocol,
        )
    return False, None


def _free_fallback_bookkeep(
    req_id,
    free_model,
    status_code,
    track_model,
    tag,
    with_host=False,
    paid_endpoint=None,
    refused=False,
):
    # [fix log-mensonger] Quand le refuse strict est déjà décidé (_refuse=True),
    # aucune jambe payée ne part : le log doit dire free→refuse, pas free→paid.
    _leg = "free→refuse" if refused else "free→paid"
    _arrow = "refused (strict_free, no paid leg)" if refused else f"→ paid {track_model!r}"
    _fallback_ctx_push(req_id, free_model, status_code)
    _log_fallback(req_id, _leg, free_model, status_code, track_model)
    if with_host:
        _debug(
            f"  [{tag}] req_id={req_id} leg={_leg} free_status={status_code} free_model={free_model!r} {_arrow} host={urllib.parse.urlparse(paid_endpoint).hostname}"
        )
    else:
        _debug(f"  [{tag}] req_id={req_id} leg={_leg} free_status={status_code} free_model={free_model!r} {_arrow}")
    if refused:
        _log(f"  FREE model {status_code} → refused (strict_free, no paid leg)")
    else:
        _log(f"  FREE model {status_code} → falling back to paid {track_model!r}")
    _log_free_model_usage(
        track_model,
        free_model,
        "free (no auth)",
        "free (no auth)",
        status_code,
        ip=_free_usage_ip(),
    )


def _finalize_stream_tokens(
    model_id,
    est_input,
    stream_in,
    stream_out,
    stream_cache,
    actual_usage,
    _token_usage,
    _token_lock,
):
    """Reconcile estimated vs actual token counts after stream ends.

    Returns (final_in, final_out, final_cache, final_cache_write, log_tag).
    """
    final_in = stream_in if stream_in is not None else est_input
    final_out = stream_out
    final_cache = stream_cache
    final_cache_write = 0
    log_tag = ""

    try:
        if actual_usage:
            final_in = actual_usage.get("prompt_tokens") or final_in
            final_out = actual_usage.get("completion_tokens")
            if final_out is None:
                total = actual_usage.get("total_tokens")
                prompt = actual_usage.get("prompt_tokens")
                if total is not None and prompt is not None:
                    final_out = total - prompt
            final_out = final_out or stream_out
            final_cache = _extract_cache_tokens(actual_usage)
            final_cache_write = _extract_cache_creation_tokens(actual_usage)
            log_tag = ""
            with _token_lock:
                _token_usage[model_id]["input"] -= est_input
                _token_usage[model_id]["input"] += final_in
                _token_usage[model_id]["output"] += final_out
                if final_cache:
                    _token_usage[model_id]["cache"] += final_cache
                if final_cache_write:
                    _token_usage[model_id].setdefault("cache_write", 0)
                    _token_usage[model_id]["cache_write"] += final_cache_write
        else:
            log_tag = " (est)"
            with _token_lock:
                _token_usage[model_id]["output"] += stream_out
            _debug(
                f"  [tokens] _finalize_stream_tokens: model={model_id} fallback (no actual_usage) est_in={est_input} stream_out={stream_out}"
            )
    except Exception as e:
        _debug(f"  ✗ _finalize_stream_tokens failed: {type(e).__name__}: {e}")
        _log(f"  WARN: _finalize_stream_tokens failed for {model_id!r}: {type(e).__name__}: {e}")

    # [P0 2026-11-20] T014 — `final_cache_write` était calculé puis jeté :
    # le tuple ne le contenait pas, donc l'appelant le recalculait (ou
    # l'omettait), et le client Anthropic recevait `cache_creation_input_tokens`
    # à 0. Le retourner rend la réconciliation unique et exacte.
    return final_in, final_out, final_cache, final_cache_write, log_tag


# ── Détection « tour agent vide » (suspect_tiny_output, P0) ──────────
# Signature : input énorme + output minuscule + aucun tool call. Pour un
# harness agentique, un tel tour est une impasse (la tâche s'arrête sans
# finir) alors que le proxy répondait success=1 + stop/[DONE] nominal.
# Seuils surchargeables sans restart via config.yaml :
#   suspect_tiny_output: {input_min: 40000, output_max: 100}
# (custom_routes / mapping perso NON touché — détection seule, jamais de
# re-routage ici. Le client a déjà reçu ses octets à ce stade : pas de
# retry ici, seulement vérité DB + CB non récompensé + log WARN.)
_SUSPECT_TINY_ERROR = "upstream_tiny_output"


def _is_suspect_tiny_output(inp, out, tools_used) -> bool:
    """True si le tour ressemble à un tour agent vide (pur, jamais de raise)."""
    try:
        in_min = int(yaml_get("suspect_tiny_output", "input_min", 40000))
        out_max = int(yaml_get("suspect_tiny_output", "output_max", 100))
    except Exception:
        in_min, out_max = 40000, 100
    try:
        if tools_used:
            return False
        return (inp or 0) >= in_min and (out or 0) < out_max
    except Exception:
        return False


def _should_retry_empty_stream(has_yielded: bool, stream_out, *, content_yielded=None) -> bool:
    """True si RIEN d'exploitable n'est parti au client : un retry est sûr.

    Pur, jamais de raise. Couvre deux cas amont :
    - EOF sans terminal ni usage (flux nu) ;
    - complétion NOMINALE (usage présent) mais zéro delta visible — ex. tour
      reasoning-only chiffré/skippé : le client n'a reçu que du vide.

    [2026-10-26] ``content_yielded`` : quand l'appelant sait distinguer un
    vrai contenu (texte, raisonnement, tool call) d'une simple enveloppe,
    il le passe. Un chunk `role` seul ne rend pas le flux exploitable : sans
    cette distinction, un EOF après le seul `role` partait en erreur
    « truncated without terminal » au lieu d'un retry (mesuré : dsh affichait
    « the turn stopped while a tool result was still pending »).
    """
    try:
        if content_yielded is not None:
            return not content_yielded and (stream_out or 0) == 0
        return not has_yielded and (stream_out or 0) == 0
    except Exception:
        return False


def _stream_content_started(stream_out, seen_tool_indices) -> bool:
    """Un VRAI contenu (texte, raisonnement, tool call) est-il déjà parti ?

    Distinct de ``_oai_has_yielded``, qui passe à True dès le chunk `role` :
    une enveloppe seule ne doit pas interdire un retry. Sans cette
    distinction, un amont qui ouvre le flux puis meurt avant le premier
    delta faisait émettre « stream interrupted » au client alors qu'un
    retry était sûr (mesuré 2026-10-30 : tour agentique perdu).

    Fail-safe : en cas de valeur illisible, on considère que du contenu est
    parti (ne jamais rejouer un flux pour éviter une concaténation).
    """
    try:
        return (stream_out or 0) > 0 or bool(seen_tool_indices)
    except Exception:
        return True


def _stream_cache_delta(usage, current) -> tuple | None:
    """[F2] Cache réel porté par un `message_delta` → `(nouveau, delta)`.

    Pur, jamais de raise. `None` quand le chunk n'apporte rien
    d'utilisable : clé absente, valeur non entière (str, float, bool, None)
    ou identique au courant — dans ce cas l'appelant ne touche à rien.

    Pourquoi le delta et pas la valeur nue : le `usage` de plusieurs
    gateways est CUMULATIF d'un bout à l'autre du flux. Le `message_start`
    en porte déjà une première fois, le delta final le répète en entier.
    Le crédit doit suivre la DIFFÉRENCE (`nouveau - courant`) : ce qui a
    déjà été porté au crédit au start est déduit, donc un `usage` cumulatif
    n'est compté qu'une fois. Additionner la valeur double-compterait.
    """
    try:
        value = usage.get("cache_read_input_tokens")
        if not isinstance(value, int) or isinstance(value, bool):
            return None
        current = current or 0
        if value == current:
            return None
        return value, value - current
    except Exception:
        return None








# Keepalive comment that is harmless to clients: every 15s during idle periods
_SSE_KEEPALIVE_INTERVAL = yaml_get("streaming", "sse_keepalive_interval", 15)  # seconds

# [FIX gel silencieux] Borne d'inactivité AMONT. Sans elle, un amont qui ouvre la
# connexion puis se tait (tunnel mort, fournisseur figé) est attendu jusqu'au timeout
# de lecture TCP — `upstream.timeout.read` = 600 s dans config.yaml — pendant que la pompe
# envoie des `: ping` toutes les 15 s : le client voit un flux VIVANT mais VIDE, sans
# erreur ni log. 300 s = aligné sur le chunkTimeout du client officiel (provider.ts) :
# un raisonnement long ne doit pas être coupé par le proxy avant que le client
# officiel lui-même n'abandonne. Réglable : `streaming.sse_idle_timeout`
# (0 ou absent = désactivé).
_SSE_IDLE_TIMEOUT = float(yaml_get("streaming", "sse_idle_timeout", 300) or 0)


# [Phase 7 refonte] Pompe extraite vers streaming/sse.py (pur asyncio).
# Les wrappers fins restent ici (défauts lus depuis config.yaml + seams tests).
from streaming.sse import sse_pump as _sse_pump  # noqa: E402


async def _sse_keepalive(
    stream_gen,
    interval: float = _SSE_KEEPALIVE_INTERVAL,
    on_error=None,
    error_event: bytes | None = None,
    idle_timeout: float | None = None,
):
    """Wrapper fin pour compat tests — ping seul, pas de coalesce.

    [P0-1] ``idle_timeout=None`` (défaut historique) retombe sur
    ``_SSE_IDLE_TIMEOUT`` (``streaming.sse_idle_timeout``, parité 300 s) au
    lieu de désactiver la borne : aucun flux sans watchdog. Passer
    explicitement ``0`` ou une valeur pour surcharger/désactiver.
    """
    if idle_timeout is None:
        idle_timeout = _SSE_IDLE_TIMEOUT or None
    async for chunk in _sse_pump(
        stream_gen,
        ping_interval=interval,
        coalesce_max=0,
        on_error=on_error,
        error_event=error_event,
        idle_timeout=idle_timeout,
    ):
        yield chunk


_SSE_COALESCE_MAX_BYTES = 64 * 1024


def _note_sse_abort(exc: BaseException) -> None:
    """[FIX cause n°1] Rend VISIBLE une erreur de lecture amont autrefois avalée.

    ``streaming.sse.sse_pump`` terminait silencieusement sur exception : un flux
    amont coupé (tunnel mort, reset, timeout de lecture) était indiscernable d'une
    fin normale — le client recevait un flux tronqué SANS erreur et les logs n'en
    portaient aucune trace. Ce rappel est branché sur tous les points d'appel de
    la pompe (``on_error=``).
    """
    try:
        _log(f"  upstream stream aborted: {type(exc).__name__}: {exc}")
        _debug(f"  [sse] upstream read error → {type(exc).__name__}: {exc}")
    except Exception:
        pass


# Erreurs protocolaires émises par la pompe quand le flux amont meurt en cours de
# route. La pompe ignore le protocole du client : celui-ci lui est fourni
# pré-formaté (``error_event=``), ce qui la garde protocol-agnostique.
_SSE_ERR_ANTHROPIC = _sse(
    "error",
    {"type": "error", "error": {"type": "api_error", "message": "upstream stream aborted"}},
)
_SSE_ERR_OPENAI = (
    b"data: "
    + _json_dumps_str(
        {"error": {"message": "upstream stream aborted", "type": "api_error"}},
        ensure_ascii=False,
    ).encode()
    + b"\n\ndata: [DONE]\n\n"
)


def _stream_error_detail(status, payload, *, is_compaction: bool = False) -> tuple[str, str]:
    """Message/type d'erreur d'un stream non-200, overflow reconnaissable.

    Un 400-overflow rendu en `HTTP 400` nu cachait le motif au client : le
    client officiel ne pouvait pas le classifier et ne compactait pas. On
    relaie le texte amont (tronqué) et `invalid_request_error` quand
    `is_overflow` le reconnaît, ce qui déclenche sa compaction.
    """
    try:
        if isinstance(payload, (bytes, bytearray)):
            text = bytes(payload).decode("utf-8", errors="replace")
        else:
            text = str(payload or "")
    except Exception:
        text = ""
    if not is_compaction:
        try:
            markers = get_server_compaction("overflow_markers", None)
        except Exception:
            markers = None
        try:
            if _is_overflow(status, text, markers):
                return (text.strip()[:1000] or f"HTTP {status}", "invalid_request_error")
        except Exception:
            pass
    return (f"HTTP {status}", "api_error")


async def _sse_coalesce(
    stream,
    max_group_bytes: int = _SSE_COALESCE_MAX_BYTES,
    on_error=None,
    error_event: bytes | None = None,
    idle_timeout: float | None = None,
):
    """Wrapper fin pour compat tests — coalesce seul, pas de ping.

    [P0-1] Même retombée que ``_sse_keepalive`` : ``None`` → borne
    ``_SSE_IDLE_TIMEOUT`` (jamais de flux sans watchdog).
    """
    if idle_timeout is None:
        idle_timeout = _SSE_IDLE_TIMEOUT or None
    async for chunk in _sse_pump(
        stream,
        ping_interval=0,
        coalesce_max=max_group_bytes,
        on_error=on_error,
        error_event=error_event,
        idle_timeout=idle_timeout,
    ):
        yield chunk


# ── Routing fast cache (O(1) exact + substring) ──
_route_cache: dict[str, dict | None] = {}
_ROUTE_CACHE_MAX = 2048
# Dernière génération de routes vue par ce cache : une divergence avec
# _cfg_settings.ROUTE_VERSION (incrémenté par save_custom_routes / le reload
# mtime / save_env) déclenche un clear unique du cache.
_seen_route_version = -1


def _route_for(model_name: str) -> dict | None:
    """[P5 tranche 3] logique déléguée à app/router.route_for — l'état
    (_route_cache, _seen_route_version) et les globales restent ici, lus À
    L'APPEL : monkeypatch.setattr(oc, "DISABLE_MAPPING"|...) coule toujours."""
    global _seen_route_version
    # [V2.5] Une famille que le catalogue nomme mais que le proxy ne convertit
    # pas (gemini) doit être refusée ICI, en la nommant — jamais routée vers un
    # endpoint dont le dialecte ne correspond pas. Le refus vaut 501.
    try:
        _unsupported_family = _cfg_settings.CATALOG_UNSUPPORTED.get(model_name)
    except Exception:
        _unsupported_family = None
    if _unsupported_family:
        raise UnsupportedModelFamily(model_name, _unsupported_family)
    res, _seen_route_version = _app_router_route_for(
        model_name,
        models=MODELS,
        custom_routes=CUSTOM_ROUTES,
        disable_mapping=DISABLE_MAPPING,
        route_cache=_route_cache,
        route_cache_max=_ROUTE_CACHE_MAX,
        seen_version=_seen_route_version,
        current_version=_cfg_settings.ROUTE_VERSION,
        reload_fn=maybe_reload_custom_routes,
        # listes + version lus À FRAIS après le reload throttlé (sinon le
        # snapshot kwargs précéderait la détection d'édition externe)
        snapshot_fn=lambda: (
            _cfg_settings.SORTED_ROUTES,
            _cfg_settings.SORTED_CUSTOM_ROUTES,
            _cfg_settings.ROUTE_VERSION,
        ),
        debug_fn=_debug,
    )
    # [LIVE-MODELS] Un alias/custom route peut encore viser un id que le
    # relevé vivant vient de retirer. On refuse ici plutôt que d'envoyer une
    # requête à un modèle qui n'existe plus en amont : le handler produira un
    # 404/410 explicite (et le middleware de notice prévient le client).
    if isinstance(res, dict):
        target = str(res.get("model") or "").strip()
        if target and _cfg_live.is_removed(target):
            _debug(f"  [route] removed model target: {target!r}")
            return None
    return res


def _deprecated_model_response(model_name: str, protocol: str):
    """410 explicite si ``model_name`` (ou sa cible) a été retiré.

    Retourne ``None`` quand le modèle n'est pas connu comme retiré : le
    handler garde alors son 404 historique.
    """
    target = model_name if _cfg_live.is_removed(model_name) else None
    if target is None:
        # Un alias (`sonnet`, route custom) peut viser un id retiré : le
        # refus doit nommer la cible réelle, pas seulement l'alias.
        try:
            name = str(model_name or "").lower().strip()
            for route in list(_cfg_settings.SORTED_ROUTES) + list(_cfg_settings.SORTED_CUSTOM_ROUTES):
                if not isinstance(route, dict) or route.get("enabled") is False:
                    continue
                if not any(str(m).lower() in name for m in route.get("match", [])):
                    continue
                candidate = str(route.get("model") or "")
                if candidate and _cfg_live.is_removed(candidate):
                    target = candidate
                    break
        except Exception:
            target = None
    if target is None:
        return None
    try:
        active = [mid for mid in sorted(MODELS) if not _cfg_live.is_removed(mid)][:8]
    except Exception:
        active = []
    return _model_deprecated_error(target, protocol, available=active)


def _extract_tool_names(body: dict) -> list:
    """Extract tool names from request body (Anthropic or OpenAI format)."""
    tools = body.get("tools", [])
    if not isinstance(tools, list):
        return []
    names = []
    for t in tools:
        if isinstance(t, dict):
            if "name" in t and isinstance(t["name"], str):
                names.append(t["name"])
            elif "function" in t and isinstance(t["function"], dict):
                fn = t["function"]
                if "name" in fn and isinstance(fn["name"], str):
                    names.append(fn["name"])
    _debug(f"  [tools] extracted {len(names)} tool names: {names}")
    return names


def _install_client_tool_schemas(body) -> None:
    """Pose les schémas client (noms + clé de chemin) pour le middleware SSE."""
    try:
        from streaming.tool_paths import set_client_tool_schemas

        tools = body.get("tools") if isinstance(body, dict) else None
        set_client_tool_schemas(tools if isinstance(tools, list) else [])
    except Exception:
        pass


# ── Web Search / Web Fetch Handler (v3.3) ───────────────────────────────


def _normalize_tool_name(t: dict) -> str:
    raw = t.get("name") or t.get("function", {}).get("name") or ""
    if not raw:
        tp = t.get("type", "")
        if tp.startswith("web_search"):
            raw = "web_search"
        elif tp.startswith("web_fetch"):
            raw = "web_fetch"
        else:
            return ""
    low = raw.strip().lower()
    low = _re_norm.sub(r"_20\d{2}_\d{2}_\d{2}$", "", low)
    if low in ("websearch", "web_search"):
        return "web_search"
    if low in ("webfetch", "web_fetch"):
        return "web_fetch"
    return low


def _has_tool(body: dict, name: str) -> bool:
    return any(_normalize_tool_name(t) == name for t in body.get("tools", []) if isinstance(t, dict))


def _is_tool_choice_auto(body: dict) -> bool:
    tc = body.get("tool_choice")
    if tc is None:
        return True
    if tc == "auto" or tc == "any":
        return True
    if isinstance(tc, dict) and tc.get("type") in ("auto", "any"):
        return True
    return False




def _extract_search_query(body: dict) -> str:
    """Extract the search query from the last user message. Q6B F6: takes last 500 chars, not first."""
    messages = body.get("messages", [])
    for msg in reversed(messages):
        if msg.get("role") == "user":
            content = msg.get("content", "")
            text = ""
            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        text = block.get("text", "")
                        break
            if not text:
                continue
            # Look for "Perform a web search for the query: ..." pattern
            if "web search" in text.lower():
                for line in text.split("\n"):
                    if "query:" in line.lower():
                        return line.split(":", 1)[1].strip()[-500:]
            # general: last 500 chars, not first
            return text.strip()[-500:] if len(text) > 500 else text.strip()
    return ""


# [Phase 7 refonte] Helpers purs extraits vers server/websearch.py.
from server import websearch as _ws_mod  # noqa: E402
from server.websearch import format_ddg as _format_ddg  # noqa: E402
from server.websearch import normalize_query as _normalize_query  # noqa: E402


async def _is_safe_fetch_url(url: str) -> bool:
    """SSRF guard — wrapper (état _BLOCKED_NETS possédé ici ; patché par tests)."""
    return await _ws_mod.is_safe_fetch_url(url, _BLOCKED_NETS)


async def _execute_ddg_search(query: str, max_results: int = 5, timeout: int = 10, proxy=None) -> str:
    """Execute DDG with cache, semaphore, lock per key, wait_for budget unique."""
    return await _ws_mod.execute_ddg_search(
        query,
        max_results,
        timeout,
        proxy,
        cache=_DDG_CACHE,
        locks=_DDG_LOCKS,
        sem=_DDG_SEM,
        normalize_fn=_normalize_query,
        format_fn=_format_ddg,
        log_fn=_log,
    )


async def _execute_web_fetch(
    url: str, prompt: str = "", timeout: int = 15, max_bytes: int = 12000, via_vpn: bool = False
) -> str:
    """Fetch URL with SSRF guard, redirect re-validation, content guards, sem.

    [P2-12] singleflight + TTL 120 s via _FETCH_CACHE/_FETCH_LOCKS.
    """
    return await _ws_mod.execute_web_fetch(
        url,
        prompt,
        timeout,
        max_bytes,
        via_vpn,
        role_client_fn=_role_client,
        safe_fn=_is_safe_fetch_url,
        sem=FETCH_SEM,
        cache=_FETCH_CACHE,
        locks=_FETCH_LOCKS,
    )


def _inject_as_user_prefix(body: dict, content: str, protocol: str, tag: str):
    """Inject as user prefix split protocol R5: anthropic pos0, openai pos1 if system."""
    # [P4 correctesse] contenu injecté NON-DÉTERMINISTE (résultats DDG,
    # extraction web) : la clé de cache conversion raw-bytes ne reflète plus
    # le corps réel → les sites de conversion re-clent sur le contenu courant.
    _web_nondet_injected.set(True)
    block = f"<{tag}>\n{content}\n</{tag}>"
    msgs = body.get("messages", [])
    if not isinstance(msgs, list):
        msgs = []
        body["messages"] = msgs
    if protocol == "anthropic":
        pos = 0
    else:
        pos = 1 if msgs and isinstance(msgs[0], dict) and msgs[0].get("role") == "system" else 0
    if protocol == "anthropic":
        msgs.insert(pos, {"role": "user", "content": [{"type": "text", "text": block}]})
    else:
        msgs.insert(pos, {"role": "user", "content": block})
    body["messages"] = msgs


def _strip_web_tool(body: dict, protocol: str, name: str):
    """Remove web_* tool and forced tool_choice."""
    _ws_mod.strip_web_tool(body, protocol, name, normalize_fn=_normalize_tool_name, debug_fn=_debug)




def _is_web_tool_native(model_id: str) -> bool:
    """Check if model natively supports web_search (capabilities + allowlist)."""
    # allowlist fallback
    try:
        from config.settings import WEB_SEARCH_NATIVE_MODELS as _ALLOW
    except ImportError:
        _ALLOW = [
            "muse-spark-1.2-contributor",
            "muse-spark-1.3-contributor",
            "muse-spark-1.3-contributor-free",
        ]
    if model_id in _ALLOW:
        return True
    # capabilities live
    try:
        cfg = get_model_config(model_id)
        caps = cfg.get("capabilities") if isinstance(cfg, dict) else None
        if isinstance(caps, dict) and caps.get("web-search"):
            return True
        # also check dashboard/quota capabilities if available
        try:
            from dashboard.quota import get_model_capabilities_for_all

            # [fix mypy 26/08 - vrai bug] l'appel sans argument levait
            # TypeError (models requis), avalé par except-pass : les caps
            # web-search du quota étaient silencieusement ignorées.
            all_caps = get_model_capabilities_for_all({model_id: {}})
            if isinstance(all_caps, dict):
                mc: Any = all_caps.get(model_id, {})
                if isinstance(mc, dict) and mc.get("web-search"):
                    return True
        except Exception:
            pass
    except Exception:
        pass
    return False


async def _handle_web_search(body: dict, model_id: str, protocol: str) -> bool:
    """Handle web_search tool (Q1A auto + passthrough)."""
    # R6 kill-switch
    if not yaml_get("web_search", "enabled", True):
        if _has_tool(body, "web_search"):
            _strip_web_tool(body, protocol, "web_search")
            _log("  WEB SEARCH: disabled via config → stripped")
        return False
    if not _has_tool(body, "web_search"):
        return False
    # [plan v10 §14.4.15] branches mortes purgées : is_forced/is_auto étaient
    # calculés mais jamais lus (le passthrough Q4A utilise mode/target_model).
    # passthrough if native
    mode = yaml_get("web_search", "mode", "duckduckgo")
    target_model = yaml_get("web_search", "target_model", None)
    max_results = yaml_get("web_search", "max_results", 5)
    timeout = yaml_get("web_search", "timeout", 10)
    via_vpn = bool(yaml_get("web_search", "via_vpn", False))
    # validate target_model
    if target_model and target_model not in MODELS:
        _log(f"  WEB SEARCH: target_model {target_model!r} not in MODELS → ignore")
        target_model = None
    if mode not in ("duckduckgo", "model", "ddg_then_model", "model_then_ddg"):
        _log(f"  WEB SEARCH: invalid mode {mode!r} → strip")
        _strip_web_tool(body, protocol, "web_search")
        return False
    # passthrough decision Q4A
    is_native = _is_web_tool_native(model_id)
    if is_native:
        _log(f"  WEB SEARCH: passthrough to native model {model_id}")
        return False
    # non-native → local or model routing
    # if mode == model → route
    if mode == "model":
        if target_model and not _is_web_tool_native(target_model):
            _log(f"  WEB SEARCH: target {target_model} also non-native but routing anyway")
        if target_model:
            body["model"] = target_model
            _log(f"  WEB SEARCH: routed to {target_model} for web_search")
        else:
            _strip_web_tool(body, protocol, "web_search")
            _log("  WEB SEARCH: stripped (model mode but no target)")
        return False
    if mode == "model_then_ddg":
        if target_model:
            body["model"] = target_model
        _log("  WEB SEARCH: model-first for web_search (fallback=DDG)")
        return False
    # duckduckgo and ddg_then_model → local execution
    query = _extract_search_query(body)
    if not query.strip():
        _log("  WEB SEARCH: empty query → stripped")
        _strip_web_tool(body, protocol, "web_search")
        return False
    _debug(f"  [web-search] mode={mode} model={model_id} query={query[:80]}...")
    # clamp
    try:
        max_results = max(1, min(10, int(max_results)))
    except Exception:
        max_results = 5
    try:
        timeout = max(5, min(30, int(timeout)))
    except Exception:
        timeout = 10
    proxy = get_socks5_proxy_url() if via_vpn else None
    # execute with retry 1x TimeoutError
    for attempt in range(2):
        try:
            results = await _execute_ddg_search(query, max_results, timeout, proxy)
            # success
            _inject_as_user_prefix(body, results, protocol, "local_search_results")
            _strip_web_tool(body, protocol, "web_search")
            _log(f"  WEB SEARCH: DuckDuckGo query='{query[:60]}' → injected results")
            return False
        except TimeoutError:
            if attempt == 0:
                await asyncio.sleep(0.3)
                continue
            _log(f"  WEB SEARCH: DDG TimeoutError query='{query[:60]}' → stripped (on_error: strip)")
            _strip_web_tool(body, protocol, "web_search")
            return False
        except ImportError as e:
            _log(f"  WEB SEARCH: ImportError {e} → strip/fallback")
            if target_model and mode == "ddg_then_model":
                body["model"] = target_model
                _log(f"  WEB SEARCH: DDG import failed, routed to {target_model}")
            else:
                _strip_web_tool(body, protocol, "web_search")
            return False
        except Exception as e:
            # check if ddg_then_model fallback
            if mode == "ddg_then_model" and target_model:
                body["model"] = target_model
                _log(f"  WEB SEARCH: DDG failed ({e}), routed to {target_model}")
                return False
            _log(f"  WEB SEARCH: DDG error {type(e).__name__}: {e} → stripped")
            _strip_web_tool(body, protocol, "web_search")
            return False
    _strip_web_tool(body, protocol, "web_search")
    return False


def _extract_fetch_url(body: dict) -> str:
    """Extract URL for web_fetch Q2A: tool_use.input.url priority, else last user http."""
    # check tool_use input
    for msg in body.get("messages", []) or []:
        content = msg.get("content", "")
        if isinstance(content, list):
            for block in content:
                if (
                    isinstance(block, dict)
                    and block.get("type") == "tool_use"
                    and _normalize_tool_name(block) == "web_fetch"
                ):
                    url = block.get("input", {}).get("url", "")
                    if isinstance(url, str) and url.strip().startswith("http"):
                        return url.strip()
        # also check assistant tool_calls
        if msg.get("tool_calls"):
            for tc in msg.get("tool_calls", []):
                fn = tc.get("function", {})
                if _normalize_tool_name(fn) == "web_fetch":
                    try:
                        args = json.loads(fn.get("arguments", "{}"))
                        url = args.get("url", "")
                        if isinstance(url, str) and url.strip().startswith("http"):
                            return url.strip()
                    except Exception:
                        pass
    # fallback: last user message http
    for msg in reversed(body.get("messages", []) or []):
        if msg.get("role") == "user":
            c = msg.get("content", "")
            txt = ""
            if isinstance(c, str):
                txt = c
            elif isinstance(c, list):
                for b in c:
                    if isinstance(b, dict) and b.get("type") == "text":
                        txt = b.get("text", "")
                        break
            if txt:
                m = re.search(r"https?://\S+", txt)
                if m:
                    return m.group(0).strip().rstrip(".,)\"'")
    return ""


async def _handle_web_fetch(body: dict, model_id: str, protocol: str) -> bool:
    """Handle web_fetch Q2A URL-gated."""
    if not yaml_get("web_fetch", "enabled", True):
        if _has_tool(body, "web_fetch"):
            _strip_web_tool(body, protocol, "web_fetch")
            _log("  WEB FETCH: disabled via config → stripped")
        return False
    if not _has_tool(body, "web_fetch"):
        return False
    # [plan v10 §14.4.15] branche morte purgée : is_forced calculé jamais lu.
    # is_auto, lui, EST consommé par la décision URL-gated Q2A ci-dessous.
    is_auto = _is_tool_choice_auto(body)
    # URL-gated for auto
    url = _extract_fetch_url(body)
    prompt = ""
    # extract prompt from tool_use input if present
    for msg in body.get("messages", []) or []:
        content = msg.get("content", "")
        if isinstance(content, list):
            for block in content:
                if (
                    isinstance(block, dict)
                    and block.get("type") == "tool_use"
                    and _normalize_tool_name(block) == "web_fetch"
                ):
                    prompt = block.get("input", {}).get("prompt", "") or ""
    if not url and is_auto:
        # Q2A: no URL in last user → passthrough (strip)
        _log("  WEB FETCH: auto but no URL found → stripped (Q2A)")
        _strip_web_tool(body, protocol, "web_fetch")
        return False
    if not url:
        # try extract from last user anyway for forced
        url = _extract_fetch_url(body)
        if not url:
            _log("  WEB FETCH: no URL → stripped")
            _strip_web_tool(body, protocol, "web_fetch")
            return False
    mode = yaml_get("web_fetch", "mode", "direct")
    target_model = yaml_get("web_fetch", "target_model", None)
    timeout = yaml_get("web_fetch", "timeout", 15)
    max_bytes = yaml_get("web_fetch", "max_bytes", 12000)
    via_vpn = bool(yaml_get("web_fetch", "via_vpn", False))
    if target_model and target_model not in MODELS:
        _log(f"  WEB FETCH: target_model {target_model!r} not in MODELS → ignore")
        target_model = None
    if mode not in ("direct", "model", "direct_then_model"):
        _log(f"  WEB FETCH: invalid mode {mode!r} → strip")
        _strip_web_tool(body, protocol, "web_fetch")
        return False
    # passthrough if native? For fetch, assume not native unless allowlist
    is_native = _is_web_tool_native(model_id)  # reuse same
    if is_native and mode != "direct":
        _log(f"  WEB FETCH: passthrough to native model {model_id}")
        return False
    if mode == "model":
        if target_model:
            body["model"] = target_model
            _log(f"  WEB FETCH: routed to {target_model}")
        else:
            _strip_web_tool(body, protocol, "web_fetch")
        return False
    # direct and direct_then_model → local
    try:
        timeout = max(5, min(30, int(timeout)))
    except Exception:
        timeout = 15
    try:
        max_bytes = max(2000, min(50000, int(max_bytes)))
    except Exception:
        max_bytes = 12000

    # outer wait_for budget unique
    async def _inner():
        return await _execute_web_fetch(url, prompt, timeout, max_bytes, via_vpn)

    try:
        content = await asyncio.wait_for(_inner(), timeout + 2)
        _inject_as_user_prefix(body, content, protocol, "local_fetch_content")
        _strip_web_tool(body, protocol, "web_fetch")
        _log(f"  WEB FETCH: fetched {url[:60]} → injected {len(content)} chars")
        return False
    except TimeoutError:
        _log(f"  WEB FETCH: TimeoutError url={url[:60]} → stripped")
        _strip_web_tool(body, protocol, "web_fetch")
        return False
    except Exception as e:
        _log(f"  WEB FETCH: error {type(e).__name__}: {e} → stripped (on_error: strip)")
        if mode == "direct_then_model" and target_model:
            body["model"] = target_model
            _log(f"  WEB FETCH: direct failed, routed to {target_model}")
            return False
        _strip_web_tool(body, protocol, "web_fetch")
        return False


# ── Protocol mapping (single source: app/protocol/mapping.py) ──
# This block was deduplicated: all conversions live in app/protocol/mapping.py
# ([Phase 4] déplacé depuis protocol_mapping.py — shim conservé). Imported
# here to preserve 'from opencode import ...' compatibility for tests.
from app.protocol import (  # noqa: E402
    mapping as _mapping_facade,  # facade injection dynamique (globals()[_name]) : invisible pour mypy
)

THINKING_MODELS = _mapping_facade.THINKING_MODELS  # type: ignore[attr-defined]  # noqa: E402
ResponsesSseState = _mapping_facade.ResponsesSseState  # type: ignore[attr-defined]  # noqa: E402
_HAS_SYNTHETIC_REASONING_KEY = _mapping_facade._HAS_SYNTHETIC_REASONING_KEY  # type: ignore[attr-defined]  # noqa: E402
_TOOL_NAME_MAP_KEY = _mapping_facade._TOOL_NAME_MAP_KEY  # type: ignore[attr-defined]  # noqa: E402
_anthropic_to_responses_request = _mapping_facade._anthropic_to_responses_request  # type: ignore[attr-defined]  # noqa: E402
_chat_to_responses_request = _mapping_facade._chat_to_responses_request  # type: ignore[attr-defined]  # noqa: E402
_drop_orphan_responses_input = _mapping_facade._drop_orphan_responses_input  # type: ignore[attr-defined]  # noqa: E402
_drop_orphan_tool_messages = _mapping_facade._drop_orphan_tool_messages  # type: ignore[attr-defined]  # noqa: E402
_ensure_encrypted_content_include = _mapping_facade._ensure_encrypted_content_include  # type: ignore[attr-defined]  # noqa: E402
_extract_cache_creation_tokens = _mapping_facade._extract_cache_creation_tokens  # type: ignore[attr-defined]  # noqa: E402
_extract_cache_tokens = _mapping_facade._extract_cache_tokens  # type: ignore[attr-defined]  # noqa: E402
_extract_text = _mapping_facade._extract_text  # type: ignore[attr-defined]  # noqa: E402
_local_signature = _mapping_facade._local_signature  # type: ignore[attr-defined]  # noqa: E402
_relay_responses_optional_fields = _mapping_facade._relay_responses_optional_fields  # type: ignore[attr-defined]  # noqa: E402
_relay_responses_storage_fields = _mapping_facade._relay_responses_storage_fields  # type: ignore[attr-defined]  # noqa: E402
_responses_sse_to_chat_deltas = _mapping_facade._responses_sse_to_chat_deltas  # type: ignore[attr-defined]  # noqa: E402
_responses_to_anthropic_response = _mapping_facade._responses_to_anthropic_response  # type: ignore[attr-defined]  # noqa: E402
_responses_to_chat_response = _mapping_facade._responses_to_chat_response  # type: ignore[attr-defined]  # noqa: E402
_sanitize_native_responses_request = _mapping_facade._sanitize_native_responses_request  # type: ignore[attr-defined]  # noqa: E402
_sorted_chat_tools = _mapping_facade._sorted_chat_tools  # type: ignore[attr-defined]  # noqa: E402
responses_stream_events = _mapping_facade.responses_stream_events  # type: ignore[attr-defined]  # noqa: E402
responses_stream_sse = _mapping_facade.responses_stream_sse  # type: ignore[attr-defined]  # noqa: E402
restore_chat_response_tool_names = _mapping_facade.restore_chat_response_tool_names  # type: ignore[attr-defined]  # noqa: E402
sanitize_chat_tool_names = _mapping_facade.sanitize_chat_tool_names  # type: ignore[attr-defined]  # noqa: E402
anthropic_input_tokens = _mapping_facade.anthropic_input_tokens  # type: ignore[attr-defined]  # noqa: E402
anthropic_to_openai = _mapping_facade.anthropic_to_openai  # type: ignore[attr-defined]  # noqa: E402
anthropic_to_openai_response = _mapping_facade.anthropic_to_openai_response  # type: ignore[attr-defined]  # noqa: E402
anthropic_to_openai_responses = _mapping_facade.anthropic_to_openai_responses  # type: ignore[attr-defined]  # noqa: E402
openai_chat_to_responses = _mapping_facade.openai_chat_to_responses  # type: ignore[attr-defined]  # noqa: E402
openai_responses_to_anthropic = _mapping_facade.openai_responses_to_anthropic  # type: ignore[attr-defined]  # noqa: E402
openai_to_anthropic = _mapping_facade.openai_to_anthropic  # type: ignore[attr-defined]  # noqa: E402
openai_to_anthropic_request = _mapping_facade.openai_to_anthropic_request  # type: ignore[attr-defined]  # noqa: E402
restore_tool_name = _mapping_facade.restore_tool_name  # type: ignore[attr-defined]  # noqa: E402
strip_synthetic_thinking = _mapping_facade.strip_synthetic_thinking  # type: ignore[attr-defined]  # noqa: E402

from app.protocol.tool_aliases import (  # noqa: E402,I001  # re-export after function defs for compat
    adapt_chat_completion,  # noqa: F401
    adapt_tool_call,
    adapt_tool_name,
    build_tool_alias_map,
    detect_shell_kind,
    dropped_tool_call_text,
    needs_argument_rewrite,
    needs_shell_fallback,
    tool_call_supported,
    tool_call_target,  # noqa: F401
)

# [Parité protocole — défaut mesuré, lot L1/P1] Convertisseur de flux Chat →
# Anthropic, utilisé par la jambe free de `anthropic_stream` quand l'équivalent
# free s'adresse à un endpoint /chat/completions alors que le client parle
# Anthropic (cf. le corps converti et la boucle de relais).
from app.protocol.chat_sse_to_anthropic import (  # noqa: E402
    ChatSseToAnthropicState,  # noqa: F401
    chat_sse_to_anthropic_events,  # noqa: F401
)

# [025 T023] Ré-exports lus par le proxy runtime du handler messages extrait :
# l'import local du même nom dans une fonction ne doit pas passer pour mort.
_T023_HANDLER_EXPORTS = (ChatSseToAnthropicState, chat_sse_to_anthropic_events)

# [Lot L2] Source unique de vérité pour l'effort — remplace le mapping local
# par famille de modèle du handler /v1/chat/completions (A1).
from config.effort_policy import resolve_effort as _resolve_effort  # noqa: E402

# ── [fix tour vide /v1/responses] Rejeu SSE d'un corps JSON tamponné ──────
#
# La jambe free recolle TOUJOURS son flux amont en OBJET JSON avant de le
# rendre au wrapper : ``_WireJsonResponse`` (ligne 5402, SSE forcé déjà
# collecté) et les deux conversions de ``_try_free_model_first`` (lignes 7894
# et 7918, Chat / Anthropic). ``_CurlCffiResponse.content`` porte donc un
# objet JSON, jamais des lignes ``data:``.
#
# Or les QUATRE consommateurs streaming commencent tous par
# ``if not line.startswith("data:"): continue`` :
#   - ``/v1/responses``        lignes 17091 et 17212
#   - ``/v1/chat/completions`` ligne 14150
#   - ``/v1/messages``         ligne 12398
# Un corps JSON rejoué tel quel traversait donc ces boucles sans produire un
# seul delta → HTTP 200 au texte VIDE (le « tour vide » observé sur
# ``muse-spark-1.3-contributor-free``). Le rejeu doit donc SYNTHÉTISER les
# frames qu'un vrai flux Chat aurait émises : c'est la monnaie commune que
# les quatre consommateurs savent déjà convertir (deltas Chat / Responses).
#
# Les consommateurs NON streaming (``.json()``, ``.text``, ``.content``) ne
# passent jamais par ``aiter_lines`` et gardent leur contrat inchangé.


def _lines_are_sse(raw_lines) -> bool:
    """Ces lignes (déjà découpées) portent-elles du SSE ``data:`` ?

    Distingue les deux provenances du wrapper : un upstream réellement SSE
    (posté en ``stream=False`` alors que le client demandait ``stream:true``)
    se rejoue verbatim ; un objet JSON recollé par la jambe free se synthétise.

    Prend les lignes DÉJÀ découpées par ``aiter_lines`` (évite un second
    ``split`` sur des corps de plusieurs dizaines de Ko).
    """
    if not raw_lines:
        return False
    _f = raw_lines[0]
    if isinstance(_f, bytes):
        return any(line.startswith(b"data:") for line in raw_lines)
    if isinstance(_f, str):
        return any(line.startswith("data:") for line in raw_lines)
    return False


def _chat_completion_from_any_json(obj: dict, model: str = "") -> dict | None:
    """Normalise un objet JSON free (Chat / Responses / Anthropic) en Chat.

    Réutilise les convertisseurs déjà testés du module de mapping : aucune
    ré-implémentation de la sémantique texte / raisonnement / tool_calls.
    """
    if isinstance(obj.get("choices"), list) and obj["choices"]:
        return obj  # déjà au format Chat Completions
    if isinstance(obj.get("output"), list):
        return _responses_to_chat_response(obj, model)
    if isinstance(obj.get("content"), list):
        return anthropic_to_openai_response(obj, model)
    return None


def _sse_lines_from_buffered_json(raw, model: str = "") -> list[str] | None:
    """Frames SSE Chat reconstituées depuis un corps JSON tamponné.

    Retourne ``None`` quand le corps n'est pas exploitable (objet vide, JSON
    illisible, forme inconnue) : l'appelant rejoue alors le corps tel quel,
    exactement comme avant ce correctif.
    """
    try:
        obj = _json_loads(raw)
    except Exception:
        return None
    if not isinstance(obj, dict) or not obj:
        return None
    if not model and isinstance(obj.get("model"), str):
        model = obj["model"]
    try:
        chat = _chat_completion_from_any_json(obj, model)
    except Exception as err:  # noqa: BLE001 — jamais de 500 sur un rejeu
        _debug(f"  [free-replay] normalisation JSON→Chat impossible: {err}")
        return None
    if not isinstance(chat, dict):
        return None
    _choices = chat.get("choices") if isinstance(chat.get("choices"), list) else []
    _ch0 = _choices[0] if _choices and isinstance(_choices[0], dict) else {}
    _ch_msg = _ch0.get("message")
    _msg: dict = _ch_msg if isinstance(_ch_msg, dict) else {}
    _finish = _ch0.get("finish_reason") or "stop"
    _usage = chat.get("usage") if isinstance(chat.get("usage"), dict) else {}
    _mid = chat.get("id") if isinstance(chat.get("id"), str) else f"chatcmpl-free-{int(time.time() * 1000):x}"

    frames: list[str] = []

    def _emit(delta: dict, finish_reason=None, with_usage=None):
        payload: dict = {
            "id": _mid,
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }
        if with_usage is not None:
            payload["usage"] = with_usage
        frames.append("data: " + _json_dumps_str(payload))

    _reasoning = _msg.get("reasoning_content") or _msg.get("reasoning")
    if isinstance(_reasoning, str) and _reasoning:
        _emit({"reasoning_content": _reasoning})
    _content = _msg.get("content")
    if isinstance(_content, str) and _content:
        _emit({"content": _content})
    _emitted_tool_call = False
    for _i, _tc in enumerate(_msg.get("tool_calls") or []):
        if not isinstance(_tc, dict):
            continue
        _fn_raw = _tc.get("function")
        _fn: dict = _fn_raw if isinstance(_fn_raw, dict) else {}
        # Un tool_call SANS nom serait rejete par le client : on l'ecarte
        # (meme regle que la collecte de la route /v1/responses).
        if not _fn.get("name"):
            _debug(f"  [free-replay] tool_call {_i} sans nom — ecarte")
            continue
        _emitted_tool_call = True
        _emit(
            {
                "tool_calls": [
                    {
                        "index": _i,
                        "id": _tc.get("id") or f"call_free_{_i}",
                        "type": "function",
                        "function": {"name": _fn["name"], "arguments": _fn.get("arguments") or "{}"},
                    }
                ]
            }
        )
    # Un tour d'outil doit s'annoncer comme tel : un « stop » ferait croire au
    # client que le tour est termine alors qu'un outil doit etre execute.
    if _emitted_tool_call and _finish in (None, "", "stop"):
        _finish = "tool_calls"
    _emit({}, finish_reason=_finish, with_usage=_usage or None)
    frames.append("data: [DONE]")
    return frames


def _responses_output_has_visible_content(obj: dict) -> bool:
    """L'objet Responses porte-t-il au moins un contenu affichable ?

    Sert à décider si un flux ``/v1/responses`` réduit au seul cycle de vie
    peut être rejoué, ou s'il faut retenter en non-streaming. On ne compte ni
    ``response.created`` ni ``in_progress`` : ce sont des transitions, pas du
    contenu.
    """
    if not isinstance(obj, dict):
        return False
    for item in obj.get("output") or []:
        if not isinstance(item, dict):
            continue
        itype = item.get("type")
        if itype == "message":
            for part in item.get("content") or []:
                if isinstance(part, dict) and part.get("type") in ("output_text", "text"):
                    if part.get("text"):
                        return True
            if isinstance(item.get("text"), str) and item["text"]:
                return True
        elif itype in ("function_call", "custom_tool_call", "local_shell_call"):
            if item.get("name") or item.get("arguments"):
                return True
        elif itype == "reasoning":
            for part in item.get("summary") or []:
                if isinstance(part, dict) and part.get("text"):
                    return True
            if isinstance(item.get("text"), str) and item["text"]:
                return True
        elif isinstance(item.get("text"), str) and item["text"]:
            return True
    return False


async def _responses_nonstream_payload(
    endpoint: str,
    body: dict,
    headers: dict,
    original_model: str,
    tool_name_map: dict | None = None,
) -> dict | None:
    """Rejoue la même requête en non-streaming et renvoie l'objet Responses.

    Dernier filet quand un amont ne rend, en SSE ``/v1/responses``, que des
    événements de cycle de vie sans contenu (alors qu'il répond correctement
    en non-streaming). ``None`` si le rejeu échoue ou reste vide : l'appelant
    émet alors un ``response.failed`` explicite.
    """
    if not isinstance(body, dict):
        return None
    ns_body = {k: v for k, v in body.items() if k not in ("stream", "stream_options")}
    ns_body["stream"] = False
    try:
        resp, _ = await _do_request_with_retry(endpoint, ns_body, headers, "openai")
    except Exception:
        return None
    try:
        if getattr(resp, "status_code", 0) != 200:
            return None
        data = None
        _json_fn = getattr(resp, "json", None)
        if callable(_json_fn):
            try:
                data = _json_fn()
            except Exception:
                data = None
        if not isinstance(data, dict):
            raw = getattr(resp, "text", "")
            if isinstance(raw, str) and raw:
                data = _json_loads(raw)
        if not isinstance(data, dict):
            return None
        if isinstance(data.get("output"), list):
            obj = data
        elif isinstance(data.get("choices"), list):
            obj = openai_chat_to_responses(data, original_model, tool_name_map)
        else:
            return None
        if not _responses_output_has_visible_content(obj):
            return None
        return obj
    except Exception:
        return None


async def _finalize_and_close_stream(
    started,
    open_blocks,
    text_block_idx,
    reasoning_block_idx,
    tool_block_idx,
    stream_out_tokens,
    actual_usage,
    model_id,
    stream_in_est,
    msg_id,
    original_model,
    _token_usage,
    _token_lock,
    _using_free,
    _paid_model_id,
    free_model,
    start_time,
    req_id,
    _req_model_id,
    protocol,
    thinking_type,
    effort,
    client_ip,
    hdrs,
    tool_names,
    used_tools,
    request_body,
    log_tag="",
    reasoning_signature="",
    deferred_args=None,
    tool_aliases=None,
    shell_kind="powershell",
    path_map=None,
    dropped_tools=None,
):
    """Yield closing SSE events for a stream and persist the request.

    Extracted so both the [DONE] path and the Responses-API
    response.completed path can share the same finalization logic.
    """
    final_in, final_out, final_cache, final_cache_write, log_tag = _finalize_stream_tokens(
        model_id, stream_in_est, None, stream_out_tokens, 0, actual_usage, _token_usage, _token_lock
    )
    # Usage CLIENT Anthropic : `input_tokens` exclut le cache, que le client
    # additionne séparément. `final_in` reste le total OpenAI pour la DB.
    client_in = anthropic_input_tokens(final_in, final_cache, final_cache_write)
    if not started:
        started = True
        yield _sse(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": msg_id,
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": original_model,
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {
                        "input_tokens": client_in,
                        "output_tokens": 0,
                        "cache_read_input_tokens": final_cache,
                        "cache_creation_input_tokens": final_cache_write,
                    },
                },
            },
        )
    has_tools = bool(tool_block_idx)
    _debug(
        f"  [stream-oai] summary: text={text_block_idx is not None} thinking={reasoning_block_idx is not None} tools={list(tool_block_idx.keys())} stop={'tool_use' if has_tools else 'end_turn'} out_tokens={final_out}"
    )
    if reasoning_block_idx is None and thinking_type != "none":
        _debug(
            f"  [stream-oai] WARNING: thinking requested (type={thinking_type}, effort={effort}) but upstream returned no reasoning_content"
        )
    # [2026-11-14] Le tour ne contenait que des appels retirés (outil absent du
    # client) : on rend la liste de tâches en texte si elle existe.
    # [026/T010] Jamais de note « tried to call » : rendu vide ⇒ aucun bloc.
    _dropped_note = dropped_tool_call_text(*dropped_tools[0]) if dropped_tools and not open_blocks else ""
    if _dropped_note:
        _note = _dropped_note
        yield _sse(
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
        )
        yield _sse(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": _note},
            },
        )
        open_blocks = [0]
    for idx in open_blocks:
        # [2026-11-12] Appel dont la famille n'existe pas chez le client
        # (``webfetch`` chez Claude Code) : les arguments ont été retenus, on
        # émet ici la commande shell complète avant de fermer le bloc.
        if deferred_args and idx in deferred_args:
            _raw_name, _raw_args = deferred_args[idx]
            # [2026-11-13] Le JSON est complet ici : on remappe enfin les
            # racines factices ``/workspace/...`` vers le cwd réel du client
            # (un chemin coupé entre deux fragments ne pouvait pas l'être).
            _raw_args = _heal_tool_call_paths(
                _raw_name, _raw_args, path_map or {}
            )
            _adapted_name, _adapted_args = adapt_tool_call(
                _raw_name, _raw_args, tool_aliases, shell_kind=shell_kind
            )
            _adapted_text = (
                _adapted_args
                if isinstance(_adapted_args, str)
                else _json_dumps_str(_adapted_args)
            )
            if _adapted_text:
                yield _sse(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": idx,
                        "delta": {
                            "type": "input_json_delta",
                            "partial_json": _adapted_text,
                        },
                    },
                )
        if idx == reasoning_block_idx and reasoning_signature:
            # [PLAN-raisonnement Phase C.1] signature locale AVANT le stop du
            # bloc thinking : ordre contractuel thinking_delta* → signature_delta
            # → content_block_stop (sinon les clients Anthropic-compatibles
            # abandonnent le bloc en multi-tours).
            yield _sse(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": idx,
                    "delta": {"type": "signature_delta", "signature": reasoning_signature},
                },
            )
        yield _sse("content_block_stop", {"type": "content_block_stop", "index": idx})
    yield _sse(
        "message_delta",
        {
            "type": "message_delta",
            "delta": {"stop_reason": "tool_use" if has_tools else "end_turn"},
            "usage": {
                # Le client remplace l'estimation du start par ce total réel
                # non caché (input + cache = prompt total OpenAI).
                "input_tokens": client_in,
                "output_tokens": final_out,
                "cache_read_input_tokens": final_cache,
                "cache_creation_input_tokens": final_cache_write,
            },
        },
    )
    yield _sse("message_stop", {"type": "message_stop"})
    ak_h = _alias_for_key(_key_from_headers(hdrs, "openai"))
    if _using_free:
        _log_free_model_usage(
            _paid_model_id,
            free_model,
            "free (no auth)",
            "free (no auth)",
            200,
            final_in or 0,
            final_out or 0,
            _elapsed_ms(start_time),
            ip=_free_usage_ip(),
        )
    await _save_and_log_request(
        req_id,
        _req_model_id,
        original_model,
        start_time,
        final_in,
        final_out,
        final_cache,
        protocol,
        True,
        thinking_type,
        effort,
        client_ip,
        ak_h,
        tool_names,
        log_tag,
        tools_used=used_tools if used_tools else None,
        request_body=request_body,
    )


def _clamp_native_output_limit(body: dict, model_id: str) -> dict:
    """[audit 2026-10-30] Apply models.<id>.output_limit + 256k absolute cap
    on NATIVE passthrough bodies (Chat->Chat, Anthropic->Anthropic). The
    conversion paths already called _set_output_token_limit; a native client
    could send max_tokens=500000 and bypass both limits."""
    try:
        from config.limits import clamp_output_token_limit as _clamp

        for _key in ("max_tokens", "max_completion_tokens", "max_output_tokens"):
            if _key in body:
                body[_key] = _clamp(body[_key], model_id)
    except Exception:
        pass
    return body


def ensure_min_tokens(body: dict, default: int = None) -> dict:
    if default is None:
        default = yaml_get("thinking", "default_min_tokens", 256)
    """Ajuste max_output_tokens pour les modèles thinking afin qu'il
    reste des tokens pour la réponse après le reasoning."""
    model = body.get("model", "")
    min_tokens = default
    if _cfg_settings.DEBUG:
        _debug(
            f"  [thinking] ensure_min_tokens: model={model!r} THINKING_MODELS={THINKING_MODELS} keys={list(body.keys())}"
        )
    for prefix, tokens in THINKING_MODELS.items():
        if model.startswith(prefix) or model == prefix:
            min_tokens = max(min_tokens, tokens)
            break
    # [Lot L16 — A4] Le relevé se fait **par champ**, jamais en écrasant.
    #
    # Avant : `current` prenait la première forme présente (`max_output_tokens`
    # sinon `max_tokens`) et, si elle était sous le minimum, les deux champs
    # étaient ramenés au minimum. Un client demandant `max_tokens=100000`
    # accompagné d'un petit `max_output_tokens` voyait donc sa limite
    # **abaissée** à 256 : le budget de sortie qu'il avait posé pour ne pas être
    # tronqué était silencieusement détruit. On ne relève désormais que les
    # champs réellement sous le minimum, et on n'abaisse jamais.
    present = {
        k: body[k]
        for k in ("max_output_tokens", "max_tokens", "max_completion_tokens")
        if isinstance(body.get(k), int) and body[k] > 0
    }
    current = min(present.values()) if present else None
    _debug(
        f"  [thinking] ensure_min_tokens: current={current} min_tokens={min_tokens} will_bump={current is not None and current < min_tokens}"
    )
    if current is not None and current < min_tokens:
        bumped = [k for k, v in present.items() if v < min_tokens]
        for k in bumped:
            body[k] = min_tokens
        _log(f"  ⚠️ {model}: {', '.join(bumped)} ajusté(s) {current} → {min_tokens}")
    return body


# [Phase 9 refonte] Estimation tokens extraite vers protocol/tokens.py.
from protocol.tokens import elapsed_ms as _elapsed_ms  # noqa: E402
from protocol.tokens import estimate_input_tokens as _estimate_input_tokens_impl  # noqa: E402
from protocol.tokens import estimate_tokens as _estimate_tokens  # noqa: E402, F401


def _estimate_input_tokens(body: dict) -> int:
    """Estimate input tokens from message content, tools, and tool_results."""
    return _estimate_input_tokens_impl(
        body,
        encoding=_get_encoding(),
        extract_fn=_extract_text,
        debug_fn=_debug,
        log_fn=_log,
    )


def _extract_usage_tool_names(data: dict) -> list:
    """Extract tool call names from an OpenAI chat response, tolerating
    missing choices / message / tool_calls (upstream may return null).

    Distinct from _extract_tool_names() (request side): a duplicate
    definition here used to shadow the request-side helper at module
    scope, breaking request-side tool extraction ([43])."""
    choices = data.get("choices") or []
    if not choices or not isinstance(choices, list):
        return []
    msg = choices[0].get("message") if isinstance(choices[0], dict) else None
    if not msg or not isinstance(msg, dict):
        return []
    return [
        tc["function"]["name"]
        for tc in (msg.get("tool_calls") or [])
        if isinstance(tc, dict) and isinstance(tc.get("function"), dict)
    ]


# ── Shared helpers for endpoint handlers ──────────────────────────


def _get_client_ip(request: Request) -> str:
    """Extract client IP from the socket peer only.

    X-Forwarded-For is spoofable by any direct client and is never
    trusted (CRITIC 10). Trusted-proxy deployments can re-enable it
    behind a dedicated reverse proxy.
    """
    return request.client.host if request.client else "unknown"


# [025 T023] Handler /v1/messages (+ alias anthropic) extrait vers app/handlers/messages.py.
from app.handlers.messages import messages as _messages_handler  # noqa: E402

messages = app.api_route("/v1/messages", methods=["POST"])(_messages_handler)
messages = app.api_route("/anthropic/v1/messages", methods=["POST"])(messages)


_health_cache: tuple[float, bool] | None = None  # (timestamp, upstream_ok)
_health_lock = asyncio.Lock()  # sérialise le check upstream caché (§14.3.16 garde le writer lock séparé)


# [V8.2] Canary : deux sondes courtes (une par protocole client) qui vérifient
# que la jambe répond VRAIMENT. La leçon du 2026-10-22 : `jev-1.13-free`
# répondait 200 en 4 s sans rien produire. Un canary qui ne lit que le statut
# aurait dit « tout va bien » pendant toute la panne.


def _canary_verdict(raw: str) -> tuple[bool, str]:
    """(succès, raison) — un flux n'est un succès que s'il porte du **contenu**."""
    text = raw or ""
    if "Free model request failed" in text or '"type":"error"' in text or "event: error" in text:
        return False, "trame d'erreur dans le flux"
    if '"text_delta"' in text or '"thinking_delta"' in text or '"content_block_delta"' in text or '"delta"' in text:
        return True, ""
    return False, "flux sans contenu"


async def _canary_probe_once(probe: str, path: str, model: str, timeout_s: float) -> dict:
    """Une sonde : requête courte sur NOTRE proxy (chemin client complet)."""
    started = time.monotonic()
    payload = {
        "model": model,
        "stream": True,
        "max_tokens": 16,
        "messages": [{"role": "user", "content": "Réponds: OK"}],
    }
    ok, detail, status_code = False, "", None
    chunks: list[str] = []
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            async with client.stream("POST", f"http://127.0.0.1:{PORT}{path}", json=payload) as resp:
                status_code = resp.status_code
                async for chunk in resp.aiter_text():
                    chunks.append(chunk)
                    joined = "".join(chunks)
                    # Arrêt dès qu'on sait : inutile de lire tout le flux.
                    if "text_delta" in joined or "thinking_delta" in joined or "event: error" in joined:
                        break
                    if "Free model request failed" in joined:
                        break
        if status_code is not None and status_code >= 400:
            ok, detail = False, f"HTTP {status_code}"
        else:
            ok, detail = _canary_verdict("".join(chunks))
    except Exception as exc:  # noqa: BLE001 — une sonde ne casse jamais le proxy
        ok, detail = False, f"{type(exc).__name__}: {str(exc)[:120]}"
    latency_ms = (time.monotonic() - started) * 1000.0
    try:
        from observability import canary as _canary_mod

        _canary_mod.record(probe, ok, latency_ms=latency_ms, detail=detail)
    except Exception:
        pass
    return {"ok": ok, "ms": round(latency_ms, 1), "detail": detail, "status": status_code}


async def _canary_cycle(model_override: str = "") -> dict:
    """Les deux protocoles clients, un modèle de référence, un verdict chacun."""
    model = str(model_override or yaml_get("canary", "model", "big-pickle") or "big-pickle")
    timeout_s = float(yaml_get("canary", "timeout_s", 90) or 90)
    # [storm-guard 2026-10-24] Si toute la chaîne free du modèle canary est
    # trial-morte sur toutes les stations, les 2 sondes streaming brûleraient
    # ~2×N appels amont + rotations pour un verdict connu d'avance — en pleine
    # tempête AUTH ça aggrave le throttling NordVPN. Verdict degraded SANS
    # trafic (la récupération reste détectée : dès qu'un cooldown expire, la
    # prochaine sonde repasse par le réseau).
    try:
        _cf = _resolve_free_model(model) or model
        _chain = _free_candidate_chain(model, _cf)
        _pool_ok = bool(
            _free_ip_pool is not None
            and getattr(_free_ip_pool, "enabled", False)
            and list(getattr(_free_ip_pool, "_stations", None) or [])
        )
        if _pool_ok and _chain and all(_free_stations_exhausted(_m) for _m in _chain):
            from observability import canary as _canary_mod

            out = {}
            for probe, _path in (
                ("free.messages", "/v1/messages"),
                ("free.chat", "/v1/chat/completions"),
            ):
                _canary_mod.record(probe, False, latency_ms=0.0, detail="skip trial-dead (no upstream call)")
                out[probe] = {
                    "ok": False,
                    "ms": 0.0,
                    "detail": "skip trial-dead (no upstream call)",
                    "status": None,
                }
            _debug(f"  [canary] cycle skipped (trial-dead) {model!r}")
            return {"model": model, "probes": out}
    except Exception:
        pass
    out = {}
    for probe, path in (
        ("free.messages", "/v1/messages"),
        ("free.chat", "/v1/chat/completions"),
    ):
        out[probe] = await _canary_probe_once(probe, path, model, timeout_s)
    _debug(f"  [canary] cycle {out}")
    return {"model": model, "probes": out}


def _post_rotation_probe_ok(status, verdict) -> bool:
    """Verdict de la sonde post-rotation : 200/pass ou 429 (egress joignable)."""
    try:
        code = int(status or 0)
    except (TypeError, ValueError):
        return False
    if code == 429:
        return True
    return code == 200 and str(verdict or "") == "pass"


def _post_rotation_capture_target(capture, *, api_base: str | None = None):
    """Extrait ``(body, url)`` d'une capture, quel que soit son schéma.

    [T007] Les captures 2.3.0/2.4.1 portent ``body_raw`` (chaîne JSON) et
    ``endpoint`` (chemin relatif), pas ``body``/``url``. Lire les deux formes
    évite un ``KeyError`` systématique et un ``return False`` à chaque
    rotation (3 jours sans rotation réussie mesurés). L'URL est dérivée de
    l'origine de ``api_base`` + le chemin relatif, jamais concaténée à
    l'URL complète (qui produisait ``…/chat/completions/v1/chat/completions``).
    """
    if not isinstance(capture, dict):
        raise ValueError("capture is not an object")
    raw_body = capture.get("body_raw") or capture.get("_body_raw")
    if raw_body:
        body = _json_loads(raw_body) if isinstance(raw_body, (str, bytes)) else copy.deepcopy(raw_body)
    else:
        body = copy.deepcopy(capture["body"])
    if not isinstance(body, dict):
        raise ValueError("capture body is not an object")
    url = str(capture.get("url") or "")
    if not url:
        endpoint_path = str(capture.get("endpoint") or "").strip()
        if endpoint_path:
            if endpoint_path.startswith("http"):
                url = endpoint_path
            else:
                base = str(api_base or API_BASE_FREE or "")
                # `API_BASE_FREE` porte déjà le chemin complet : ne garder que
                # l'origine avant `/v1/`, puis ajouter le chemin RELATIF de la
                # capture (sinon `…/chat/completions/v1/chat/completions`).
                origin = base.split("/v1/", 1)[0] if "/v1/" in base else base
                url = f"{origin.rstrip('/')}{endpoint_path}"
    if not url:
        url = str(api_base or API_BASE_FREE or "")
    return body, url


def _free_post_rotation_probe(endpoint) -> bool:
    """Sonde `post_rotation_probe` : valide le nouvel egress après rotation.

    Envoyée dans le thread de rotation WARP (synchrone), avec l'identité et le
    profil vérifié de la station. `enabled=false` → no-op. En échec après
    `max_attempts`, l'endpoint est bad-marké pour laisser le pool servir une
    autre station. Ne lève jamais.
    """
    try:
        cfg = IP_ROTATION.get("post_rotation_probe") or {}
    except Exception:
        cfg = {}
    if not isinstance(cfg, dict) or not cfg.get("enabled"):
        return True
    try:
        max_attempts = max(1, min(5, int(cfg.get("max_attempts", 2) or 2)))
        max_tokens = max(1, min(64, int(cfg.get("max_tokens", 4) or 4)))
    except (TypeError, ValueError):
        max_attempts, max_tokens = 2, 4
    try:
        runtime = _station_identity_runtime(endpoint)
    except Exception:
        runtime = None
    if runtime is None or runtime.profile is None:
        _log("  [post-rotation-probe] aucun profil vérifié — sonde ignorée")
        return False
    profile = runtime.profile
    label = str(getattr(endpoint, "label", "") or "")
    capture_path = str(getattr(profile, "body_capture", "") or "")
    if not capture_path:
        return False
    if not os.path.isabs(capture_path):
        capture_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), capture_path)
    try:
        with open(capture_path, encoding="utf-8") as fh:
            capture = json.load(fh)
        body, url = _post_rotation_capture_target(capture)
    except Exception as exc:
        _log(f"  [post-rotation-probe] capture illisible: {exc}")
        return False
    if not url:
        return False
    # [mimo 2026-11-06] Sonder le modèle réellement demandé : un egress
    # frais peut déjà être épuisé côté upstream. Sans cela, la station
    # revient « with_quota » et le premier client se prend le 429.
    try:
        _last_model = str(getattr(_free_ip_pool, "_last_model", "") or "").strip()
    except Exception:
        _last_model = ""
    body["model"] = _last_model or str(body.get("model") or "")
    if "max_completion_tokens" in body:
        body["max_completion_tokens"] = max_tokens
    elif "max_tokens" in body:
        body["max_tokens"] = max_tokens
    else:
        body["max_tokens"] = max_tokens
    proxy = str(getattr(endpoint, "socks5_url", "") or "")
    if proxy.startswith("socks5://"):
        proxy = "socks5h://" + proxy[len("socks5://") :]
    if not proxy:
        return False
    header_order = _OPENCODE_HEADER_ORDER_225
    try:
        from free.profile_live import IdentityProfileSender
        from free.profile_transport import CurlCffiTransport

        transport = CurlCffiTransport(
            proxies={label: proxy},
            impersonate="chrome131",
            ja3=str(getattr(profile, "ja3", "") or ""),
            sigalgs=list(getattr(profile, "sigalgs", ()) or ()),
            header_order=header_order,
            ipv6=bool(getattr(endpoint, "ipv6", False)),
            timeout_s=30.0,
        )
        sender = IdentityProfileSender(runtime.identity, profile, body, url, transport)
        evidence = None
        for _attempt in range(max_attempts):
            evidence = sender(profile, label)
            status = int(getattr(evidence, "status", 0) or 0)
            verdict = str(getattr(evidence, "verdict", ""))
            # Alimente le ledger avec le résultat réel : une IP fraîche
            # mais déjà épuisée pour ce modèle ne doit pas être comptée
            # « with_quota » jusqu'à la première requête client.
            try:
                if _free_ip_pool is not None and _last_model:
                    if status == 429:
                        # [2026-12-13 — contrat provider] Aucun Retry-After
                        # synthétique (ni 1200 s, ni plafond config) : le
                        # pool/ledger enregistre l'IP avec l'échéance
                        # donnée par le provider (Retry-After explicite de
                        # la réponse, sinon reset journalier 00:00 UTC).
                        _ra_probe = None
                        try:
                            _ra_probe = _free_429_provider_retry_seconds(
                                str(getattr(evidence, "retry_after", "") or ""),
                                getattr(evidence, "body", None)
                                if isinstance(getattr(evidence, "body", None), str)
                                else None,
                            )
                        except Exception:
                            _ra_probe = None
                        _free_ip_pool.note_model_ip(
                            _last_model,
                            endpoint,
                            429,
                            error_type="FreeUsageLimitError",
                            retry_after=_ra_probe if (_ra_probe or 0) > 0 else None,
                            body=getattr(evidence, "body", None) or None,
                        )
                    elif 200 <= status < 300:
                        _free_ip_pool.note_model_ip(_last_model, endpoint, 200)
            except Exception:
                pass
            if status == 429 and _last_model:
                # Quota réel du modèle sur ce bloc : inutile d'insister sur
                # la même IP, la rotation doit essayer un autre /64.
                _log(
                    f"  [post-rotation-probe] {label}: quota {_last_model} — "
                    f"bloc rejeté, rotation suivante"
                )
                return False
            if _post_rotation_probe_ok(status, verdict):
                if status == 429:
                    _log(
                        f"  [post-rotation-probe] {label}: egress OK, quota modèle "
                        f"({getattr(evidence, 'latency_ms', '?')} ms)"
                    )
                else:
                    _log(
                        f"  [post-rotation-probe] {label}: 200 pass "
                        f"({getattr(evidence, 'latency_ms', '?')} ms)"
                    )
                return True
            time.sleep(0.5)
        _log(
            f"  [post-rotation-probe] {label}: échec après {max_attempts} essai(s) "
            f"(status={getattr(evidence, 'status', '?')})"
        )
        try:
            if _free_ip_pool is not None:
                per = _free_ip_pool._per_station(endpoint)
                per["bad_until"] = time.monotonic() + 120.0
                per["bad_cause"] = "post_rotation_probe"
        except Exception:
            pass
        return False
    except Exception as exc:
        _log(f"  [post-rotation-probe] erreur: {type(exc).__name__}: {exc}")
        return False


def _trial_dead_managed_labels() -> set[str]:
    """Labels WARP managés dont l'IP courante est trial-dead (tous modèles).

    Utilisé par `rotate_exhausted_managed` : un trial-dead de 6 h ne doit pas
    immobiliser une station managée alors qu'une rotation rend une IP fraîche.
    """
    labels: set[str] = set()
    pool = _free_ip_pool
    if pool is None:
        return labels
    try:
        now = time.monotonic()
        with _free_cooldown_lock:
            keys = [key for key, expiry in _free_model_cooldowns.items() if expiry > now]
        if not keys:
            return labels
        from free.quota_ledger import server_ip_key

        wanted: set[str] = set()
        for key in keys:
            if "|" not in key:
                continue
            ip = key.split("|", 1)[1].strip()
            if not ip or ip.startswith("socks5:"):
                continue
            try:
                ip = server_ip_key(ip)
            except Exception:
                pass
            wanted.add(ip)
        if not wanted:
            return labels
        for endpoint in pool._socks5_enabled_eps():
            if not getattr(endpoint, "managed", False):
                continue
            raw = str(getattr(endpoint, "current_ip", "") or "").strip()
            if not raw or raw.startswith("socks5:"):
                continue
            try:
                norm = server_ip_key(raw)
            except Exception:
                norm = raw
            if norm in wanted:
                labels.add(str(getattr(endpoint, "label", "") or ""))
    except Exception:
        return labels
    return labels


async def _free_prewarm_once() -> bool:
    """Établit TCP+TLS vers la station courante, sans consommer de quota.

    Le pool curl évince une session après ``_CURL_POOL_IDLE_TTL`` (600 s) ;
    la requête suivante repayait alors ~600 ms de handshake à travers le
    tunnel (mesuré). On garde la connexion chaude avec un GET minuscule sur
    une ressource statique — jamais l'endpoint d'inférence.

    L'URL est dérivée de ``API_BASE_FREE`` (résolveur de config) ou de
    ``free_prewarm.url`` : aucun littéral d'amont en dur ici.

    Fail-soft : n'importe quelle erreur -> False, jamais d'exception.
    """
    pool = _free_ip_pool
    if pool is None or not getattr(pool, "enabled", False):
        return False
    try:
        proxy = pool.proxy_url
    except Exception:
        proxy = None
    if not proxy:
        return False
    try:
        url = str(yaml_get("free_prewarm", "url", "") or "").strip()
    except Exception:
        url = ""
    if not url:
        try:
            from urllib.parse import urlsplit

            base = str(getattr(_cfg_settings, "API_BASE_FREE", "") or "")
            parts = urlsplit(base)
            if parts.scheme and parts.netloc:
                url = f"{parts.scheme}://{parts.netloc}/robots.txt"
        except Exception:
            url = ""
    if not url:
        return False
    try:
        st = getattr(pool, "active_station", None)
        ip = str(getattr(st, "current_ip", "") or "")
    except Exception:
        ip = ""
    try:
        imp, fp = _get_free_fp_kwargs()
        p, slot = await _get_pooled_curl_session(proxy, imp, fp, egress_ip=ip or None)
    except Exception:
        return False
    try:
        r = await slot.sess.get(url, timeout=(5, 15))
        close = getattr(r, "aclose", None)
        if close is not None:
            try:
                await close()
            except Exception:
                pass
        return True
    except Exception:
        return False
    finally:
        try:
            await p.checkin(slot)
        except Exception:
            pass


async def _station_quality_probe_loop() -> None:
    """Sonde active légère (score qualité), désactivée par défaut."""
    if under_test():
        return
    try:
        from free.probe import probe_once
        from free.quality import QualityConfig

        while True:
            cfg = QualityConfig.from_yaml()
            if not cfg.enabled:
                await asyncio.sleep(30.0)
                continue
            managers = list(getattr(__import__("shared_state"), "vpn_managers", None) or [])
            if managers:
                try:
                    await probe_once(managers, cfg=cfg, concurrency=2)
                except Exception as exc:
                    _debug(f"  [free-quality] probe error {type(exc).__name__}: {exc}")
            await asyncio.sleep(max(5.0, float(cfg.probe_interval_s)))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _debug(f"  [free-quality] probe loop disabled: {exc}")


def _reconcile_free_ledger_once(db_path: str) -> int:
    """[022] Un 200 réel de probe efface un 429 plus ancien.

    Les probes écrivent ``registry.db`` ; l'app peut rater le POST
    ``/api/free/quota/mark`` quand elle redémarre. Sans cette réconciliation,
    un 429 de 19 min garde une IP saine exclue alors que la chaîne vient
    d'obtenir 200. Retourne le nombre de buckets débloqués.
    """

    import sqlite3 as _sqlite3

    try:
        import shared_state as _ss
    except Exception:
        return 0
    pool = getattr(_ss, "free_ip_pool", None)
    ledger = pool._get_ledger() if pool is not None and hasattr(pool, "_get_ledger") else None
    managers = list(getattr(_ss, "vpn_managers", None) or [])
    if ledger is None or not managers:
        return 0
    now = time.time()
    cleared = 0
    try:
        conn = _sqlite3.connect(db_path, timeout=5.0)
    except Exception:
        return 0
    try:
        for manager in managers:
            ip = str(getattr(manager, "current_ip", "") or "").strip()
            if not ip:
                continue
            try:
                row = conn.execute(
                    "SELECT status, tested_at FROM observations "
                    "WHERE ip=? ORDER BY tested_at DESC LIMIT 1",
                    (ip,),
                ).fetchone()
            except Exception:
                continue
            if not row or int(row[0] or 0) != 200:
                continue
            tested_at = float(row[1] or 0.0)
            if now - tested_at > 1800.0:
                continue
            try:
                exhausted = bool(ledger.is_exhausted(ip, None))
            except Exception:
                exhausted = False
            if not exhausted:
                continue  # rien à débloquer
            try:
                ledger.note_result(ip, None, 200)
                cleared += 1
            except Exception:
                continue
    finally:
        conn.close()
    return cleared


async def _free_ledger_reconcile_loop() -> None:
    """Boucle de réconciliation ledger ↔ observations (toutes les 60 s)."""

    if under_test():
        return
    db_path = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "logs", "registry.db"
    )
    await asyncio.sleep(20.0)
    while True:
        try:
            cleared = await asyncio.to_thread(
                _reconcile_free_ledger_once, db_path
            )
            if cleared:
                _debug(
                    f"  [free-ledger] {cleared} IP(s) débloquée(s) par un "
                    "200 de probe plus récent"
                )
        except Exception as exc:
            _debug(f"  [free-ledger] réconciliation ignorée: {exc}")
        await asyncio.sleep(60.0)


async def _station_egress_probe_loop() -> None:
    """Maintient la santé des stations sans superviseur externe.

    Un GET statique (robots.txt, zéro quota d'inférence) via le SOCKS de
    chaque station alimente ``StationHealthRegistry``. Sans ce loop, une
    station saine mais inactive devient ``egress-stale`` après
    ``station_health.max_effective_age_s``, et une station marquée ``suspect``
    après un 429 n'a plus aucun probe pour revenir ``usable``.
    """
    if under_test():
        return
    try:
        interval = float(yaml_get("ip_rotation", "station_health.probe_interval_s", 120) or 0)
    except Exception:
        interval = 120.0
    if interval <= 0:
        _debug("  [station-probe] interval<=0 : sonde désactivée")
        return
    interval = max(30.0, interval)
    try:
        timeout = float(yaml_get("ip_rotation", "station_health.probe_timeout_s", 8) or 8.0)
    except Exception:
        timeout = 8.0
    await asyncio.sleep(min(30.0, interval))
    while True:
        try:
            from free.probe import probe_station

            _shared = __import__("shared_state")
            managers = list(getattr(_shared, "vpn_managers", None) or [])
            pool = getattr(_shared, "free_ip_pool", None)
            targets = [m for m in managers if getattr(m, "socks5_url", None)]
            results = await asyncio.gather(
                *(probe_station(m, timeout=timeout) for m in targets),
                return_exceptions=True,
            )
            by_sid = {int(getattr(m, "_station", -1)): m for m in targets}
            for res in results:
                if isinstance(res, BaseException):
                    continue
                sid = int(res.get("station", -1))
                mgr = by_sid.get(sid)
                if mgr is None:
                    continue
                ok = bool(res.get("ok"))
                cause = None if ok else f"probe-{res.get('error') or '?'}"
                try:
                    if pool is not None and hasattr(pool, "note_station_probe"):
                        pool.note_station_probe(mgr, ok, cause=cause)
                except Exception:
                    pass
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            _debug(f"  [station-probe] erreur {type(exc).__name__}: {exc}")
        await asyncio.sleep(interval)


async def _free_prewarm_loop() -> None:
    """Préchauffage périodique (par défaut toutes les 5 min)."""
    try:
        interval = float(yaml_get("free_prewarm", "interval_s", 300) or 300)
    except Exception:
        interval = 300.0
    interval = max(30.0, interval)
    # Premier passage dès que la flotte est up (laisse les tunnels se monter).
    await asyncio.sleep(min(15.0, interval))
    failures = 0
    while True:
        try:
            ok = await _free_prewarm_once()
            _debug(f"  [free-prewarm] connexion {'chaude' if ok else 'non établie'}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            ok = False
            _debug(f"  [free-prewarm] erreur {type(exc).__name__}: {exc}")
        if ok:
            failures = 0
            await asyncio.sleep(interval)
        else:
            # Au démarrage, les tunnels peuvent ne pas être prêts : on réessaie
            # toutes les 20 s pendant ~2 min, puis on retombe sur l'intervalle.
            failures += 1
            await asyncio.sleep(20.0 if failures < 6 else interval)


async def _free_canary_loop() -> None:
    """Sonde périodique. Silencieuse : elle mesure, elle ne répare rien."""
    interval = float(yaml_get("canary", "interval_s", 1800) or 1800)
    if interval <= 0:
        _debug("  [canary] interval<=0 : sonde desactivee")
        return
    # Laisse le proxy finir de démarrer (tunnels, découverte) avant de sonder.
    await asyncio.sleep(min(60.0, interval))
    while True:
        try:
            await _canary_cycle()
        except Exception as exc:  # noqa: BLE001
            _debug(f"  [canary] cycle error: {type(exc).__name__}: {exc}")
        await asyncio.sleep(interval)


@app.post("/api/canary/run")
async def api_canary_run(model: str = ""):
    """Déclenche un cycle immédiatement (vérification manuelle, tests).

    ``?model=`` permet de sonder un modèle précis — utile pour constater qu'un
    modèle refusé en amont fait bien basculer le canary en `failing`.
    """
    result = await _canary_cycle(model)
    try:
        from observability import canary as _canary_mod

        return {"run": result, "state": _canary_mod.snapshot()}
    except Exception:
        return {"run": result, "state": {}}


def _health_status_reasons(
    *,
    upstream_ok: bool,
    open_breakers: list[str] | tuple[str, ...] = (),
    pauses: dict | None = None,
    canary_status: str | None = None,
) -> tuple[str, list[str]]:
    """[V8.7] Pourquoi `/health` dit `degraded` — la raison, pas seulement l'état.

    Constaté en vrai : `/health` répondait `degraded` avec `upstream: ok`, aucun
    circuit ouvert, et un chat free en 1,5 s. La cause était un **pause de clé
    oublié** (`reason: "test"`, 275 s restantes) hérité d'une vérification. Un
    statut sans raison oblige à deviner — et on devine mal.

    Fonction pure : le statut et ses raisons se testent sans réseau.
    """
    raisons: list[str] = []
    if not upstream_ok:
        raisons.append("upstream unreachable")
    for endpoint in open_breakers or ():
        raisons.append(f"circuit open: {endpoint}")
    for cle, info in (pauses or {}).items():
        info = info if isinstance(info, dict) else {}
        motif = info.get("reason") or "?"
        restant = info.get("remaining_seconds")
        if isinstance(restant, (int, float)):
            raisons.append(f"key paused: {cle} ({motif}, {int(restant)}s left)")
        else:
            raisons.append(f"key paused: {cle} ({motif})")
    if canary_status == "failing":
        raisons.append("canary failing")
    return ("degraded" if raisons else "ok"), raisons


@app.get("/health")
async def health(detail: str = "lite"):
    # [plan 30/08 Lot B3] Payload léger par défaut : la sérialisation de
    # l'usage ~40 modèles + clés coûtait du CPU à CHAQUE check Uptime Kuma
    # (30 s). ``GET /health?detail=full`` restitue la vue complète (usage
    # inclus) pour le debug ciblé.
    _detail_full = str(detail or "").strip().lower() == "full"
    _debug("  [health] health check started")

    def _health_probe():
        # [2026-10-29] Sonde sur une connexion read-only SÉPARÉE, sans le
        # `_db_commit_lock` du writer. Avec le lock partagé, un gros commit
        # (requêtes 90–100 Ko, WAL de plusieurs Go) bloquait `/health` plus de
        # 30 s : le proxy servait normalement mais les moniteurs le croyaient
        # mort. SQLite WAL autorise les lecteurs concurrents.
        _ro = None
        try:
            _ro = sqlite3.connect(f"file:{_db_path}?mode=ro", uri=True, timeout=2.0)
            _ro.execute("SELECT 1").fetchone()
            return True, ""
        except Exception as e:
            return False, str(e)
        finally:
            if _ro is not None:
                try:
                    _ro.close()
                except Exception:
                    pass

    db_ok, db_error = await asyncio.to_thread(_health_probe)
    if not db_ok:
        _debug(f"  [health] DB probe busy/failed: {db_error}")
    else:
        _debug("  [health] DB connectivity OK")

    usage = (
        {model: {"input": d["input"], "output": d["output"], "cache": d["cache"]} for model, d in _token_usage.items()}
        if _detail_full
        else {}
    )

    # Check circuit breaker status
    cb_status = {}
    any_open = False
    for endpoint, cb in _circuit_breakers.items():
        cb_status[endpoint] = cb.get_status()
        if cb.state == "open":
            any_open = True
    _debug(f"  [health] circuit breakers: {len(_circuit_breakers)} total, any_open={any_open}")

    # Quick upstream connectivity check (5s timeout, cached for 15s)
    global _health_cache
    upstream_ok = True
    now = time.monotonic()
    async with _health_lock:
        if _health_cache and (now - _health_cache[0]) < yaml_get("background", "health_cache_ttl", 15):
            upstream_ok = _health_cache[1]
            _debug(f"  [health] upstream check (cached): {'ok' if upstream_ok else 'unreachable'}")
        else:
            # Cache miss — perform actual check
            try:
                resp = await _ensure_http_client().get(
                    "https://opencode.ai",
                    timeout=float(yaml_get("background", "health_timeout", 5)),
                )
                upstream_ok = resp.status_code < 500
            except Exception:
                upstream_ok = False
            _health_cache = (now, upstream_ok)
            _debug(f"  [health] upstream check (fresh): {'ok' if upstream_ok else 'unreachable'}")

    status = "ok"
    if not upstream_ok or any_open:
        status = "degraded"

    # Check key pause status
    key_pause_status = _key_pauser.get_all_status()
    # [V8.7] Le statut est calculé une seule fois, avec ses raisons : le payload
    # dit `degraded` ET pourquoi. Un pause de clé oublié (`reason: "test"`) a
    # déjà fait croire à une panne du proxy.
    _open_endpoints = [ep for ep, cb in _circuit_breakers.items() if cb.state == "open"]
    status, status_reasons = _health_status_reasons(
        upstream_ok=upstream_ok,
        open_breakers=_open_endpoints,
        pauses=key_pause_status,
    )
    if not db_ok:
        status = "degraded"
        status_reasons.append("db: probe busy")
    # [P1] Capacité free honnête : une station connectée sans quota n'est pas
    # disponible. On dégrade /health quand la capacité effective baisse.
    _free_capacity: dict = {}
    try:
        if _free_ip_pool is not None and hasattr(_free_ip_pool, "capacity_snapshot"):
            _free_capacity = _free_ip_pool.capacity_snapshot()
            if _free_capacity.get("capacity_degraded"):
                status = "degraded"
                status_reasons.append(f"free: {_free_capacity.get('capacity_reason') or 'capacity degraded'}")
    except Exception:
        _free_capacity = {}
    _debug(f"  [health] key pauses: {len(key_pause_status)} active, status={status}")

    _debug(f"  [health] overall status={status}")
    payload: dict = {
        "status": status,
        "status_reasons": status_reasons,
        "db": "ok" if db_ok else "busy",
        "usage": usage,
        "upstream": "ok" if upstream_ok else "unreachable",
        "circuit_breakers": cb_status,
        "key_pauses": key_pause_status,
        "free_capacity": _free_capacity,
    }
    # [V5.1] Incidents « flux amont vide » — seulement en vue complète : le
    # payload léger est appelé toutes les 30 s par la supervision et ne doit
    # pas grossir (cf. note ci-dessus sur le coût de sérialisation).
    if _detail_full:
        # [2026-10-25] Santé de la copie officielle : sans elle, TOUTE la jambe
        # free repasse en 403. Le champ rend l'état visible sans lire les logs.
        try:
            _fp = _official_free_payload()
            payload["free_payload"] = {
                "tools": len(_fp.get("tools") or []),
                "system_chars": len(((_fp.get("system") or {}).get("content")) or ""),
                "ok": len(_fp.get("tools") or []) >= 10 and bool((_fp.get("system") or {}).get("content")),
            }
        except Exception as _e:
            payload["free_payload"] = {"ok": False, "error": str(_e)[:200]}
        # [audit watchdog 2026-10-30] Le heartbeat ne vivait que dans les logs.
        # Exposé en vue complète : âge du heartbeat, skips de rotation, action
        # courante et budget de restarts par station.
        try:
            import shared_state as _ss_wd

            _wd_rows = []
            for _m in getattr(_ss_wd, "vpn_managers", None) or []:
                try:
                    _st = _m.get_status()
                    _w = _st.get("watchdog") or {}
                    _wd_rows.append(
                        {
                            "station": int(getattr(_m, "_station", -1)),
                            "status": _st.get("status"),
                            "heartbeat_age_s": _w.get("heartbeat_age_s"),
                            "skipped_ticks": _w.get("skipped_ticks"),
                            "egress_failures": _w.get("egress_failures"),
                            "egress_threshold": _w.get("egress_threshold"),
                            "last_action": _w.get("watchdog_last_action"),
                            "restarts_1h": _w.get("watchdog_restarts_1h"),
                            "interval_s": _w.get("interval"),
                        }
                    )
                except Exception:
                    continue
            payload["watchdog"] = _wd_rows
        except Exception:
            payload["watchdog"] = []
        payload["empty_stream_incidents"] = empty_stream_stats()
        # [V6.3.1] Répartition des échecs free par cause : c'est la mesure qui
        # dira si la politique de reprise dépense ses rotations sur des refus
        # de forme (403), où tourner ne sert à rien.
        payload["free_failure_kinds"] = free_failure_stats()
        # [V6.1.2] `gate` dit qu'un facteur a refusé ; ce compteur dit lequel.
        payload["gate_factors"] = gate_factor_stats()
        # [V6.3.2] Pannes imputées à une station : « 3:egress » se lit
        # « la station 3 a été refusée 3 fois sur sa sortie ».
        payload["station_faults"] = station_fault_stats()
        # [V8.3] Latence par jambe ET par modèle. Le snapshot de latence existait
        # déjà mais n'était rendu qu'en Prometheus sur une liste fermée de séries :
        # les clés `leg_ms:*` n'y apparaissaient pas. Ici on les expose telles
        # quelles, avec n / p50 / p95, pour répondre à « quel modèle est lent ».
        try:
            _leg_series = {
                _k: {"n": int(_v[0]), "p50_ms": round(float(_v[1]), 1), "p95_ms": round(float(_v[2]), 1)}
                for _k, _v in (_latency_snapshot() or {}).items()
                if str(_k).startswith("leg_ms:")
            }
            if _leg_series:
                payload["latency_by_leg"] = _leg_series
                # [V6.3.4] Verdict SLO : plus besoin qu'un humain lise les
                # percentiles pour savoir si « c'est lent ». La cible du plan est
                # p50 < 4 s et p95 < 12 s ; une série jeune reste `unknown`
                # (moins de 5 mesures ne fait pas une médiane).
                try:
                    from observability.slo import evaluate as _slo_evaluate

                    # [2026-10-25] Cibles pilotées par la config : la série
                    # `leg_ms` mesure la COMPLÉTION COMPLÈTE, alors que la cible
                    # historique (p50 4 s / p95 12 s) visait une première
                    # réponse sur prompt court. La jambe free porte désormais
                    # ~11k tokens d'entrée (copie officielle du client), donc
                    # 4 s est structurellement inatteignable et le SLO restait
                    # « breached » en permanence sur du trafic sain.
                    _slo_targets = yaml_get("observability", "slo_targets", None)
                    _slo_by_model = yaml_get("observability", "slo_targets_by_model", None)
                    payload["slo"] = _slo_evaluate(_leg_series, targets=_slo_targets, targets_by_model=_slo_by_model)
                except Exception:
                    pass
        except Exception:
            pass
        # [V8.2] Canary : « la jambe répond-elle vraiment ? ». Verdict par sonde,
        # avec `failing` après trois échecs consécutifs. Un canary qui ne lit que
        # le statut aurait déclaré `jev-1.13-free` sain pendant toute la panne.
        try:
            from observability import canary as _canary_mod

            _canary_state = _canary_mod.snapshot()
            payload["canary"] = _canary_state
            if _canary_state.get("status") == "failing" and status == "ok":
                status, raisons = _health_status_reasons(
                    upstream_ok=upstream_ok,
                    open_breakers=_open_endpoints,
                    pauses=key_pause_status,
                    canary_status="failing",
                )
                payload["status"] = status
                payload["status_reasons"] = raisons
        except Exception:
            pass
    return payload


@app.get("/api/circuit-breakers")
async def circuit_breakers():
    """Return status of all circuit breakers."""
    return {endpoint: cb.get_status() for endpoint, cb in _circuit_breakers.items()}


@app.post("/api/circuit-breakers/reset")
async def circuit_breakers_reset(request: Request):
    """Reset one or all circuit breakers to closed state.

    Body (JSON, optional):
      - {"endpoint": "https://..."} → reset one
      - {} or no body → reset all
    """
    try:
        body = await request.json()
    except Exception:
        body = {}
    target = body.get("endpoint")
    if target:
        cb = _circuit_breakers.get(target)
        if cb is None:
            return _anthropic_error(404, f"No circuit breaker for {target}")
        cb.record_success()
        _log(f"  CIRCUIT BREAKER RESET: {target}")
        return {"reset": target, "status": cb.get_status()}
    # Reset all
    count = 0
    for _endpoint, cb in _circuit_breakers.items():
        cb.record_success()
        count += 1
    _log(f"  CIRCUIT BREAKERS RESET: all ({count} endpoints)")
    return {"reset": "all", "count": count}


@app.get("/api/key-pauses")
async def key_pauses():
    """Return status of all paused API keys."""
    return _key_pauser.get_all_status()


@app.post("/api/key-pauses/reset")
async def key_pauses_reset():
    """Annule tous les pauses de clé **et persiste** l'annulation.

    [V8.8] Avant : vidait les dicts en mémoire sans `_save()`, donc le fichier
    de pauses gardait les entrées et le redémarrage les rechargeait — un
    `reason: "test"` oublié revenait à chaque boot et maintenait `/health` en
    `degraded`.
    """
    try:
        count = _key_pauser.unpause_all()
    except AttributeError:
        # compat si une sous-classe locale ne fournit pas encore unpause_all
        _key_pauser.cleanup_expired()
        with _key_pauser._lock:
            count = len(_key_pauser._paused)
            _key_pauser._paused.clear()
            _key_pauser._reasons.clear()
        _key_pauser._save()
    _log(f"  KEY PAUSES RESET: {count} pauses cleared (persisted)")
    return {"reset": "all", "count": count}


@app.get("/api/drift")
async def api_drift():
    """[V8.1] Écart entre le catalogue de l'éditeur et ce que le proxy route.

    Deux listes, et une seule est actionnable sans mesure :

    * ``orphans`` — routé mais absent du catalogue : l'éditeur ne le propose
      plus, la requête partira pour un modèle mort. **Actionnable.**
    * ``candidates`` — dans le catalogue mais non routé : ce n'est pas un
      manque. Sur 81 ids free non exposés, la mesure n'en a trouvé qu'un de
      servable (`big-pickle`). Une liste de candidats est une invitation à
      mesurer, pas un défaut.
    """
    try:
        from observability.drift import compute as _drift_compute
        from observability.drift import summarise as _drift_summarise

        sections = []
        routes = dict(getattr(_cfg_settings, "MODELS", {}) or {})
        # [audit 2026-10-30] Leg truth comes from the server-computed
        # route_leg/catalog_legs, not from a `-free` suffix heuristic. A
        # Claude/GPT id without suffix routed on the free leg was classified
        # paid and reported as a paid orphan (54 false positives live).
        fmap = dict(getattr(_cfg_settings, "FREE_MODEL_MAP", None) or {})

        def _legs_of(meta) -> set:
            try:
                return {str(x).lower() for x in (meta.get("catalog_legs") or ())}
            except Exception:
                return set()

        free_routed_raw = {
            name
            for name, meta in routes.items()
            if str((meta or {}).get("route_leg") or "").lower() == "free"
            or "free" in _legs_of(meta or {})
            or _is_free_model_route(name)
        }
        paid_routed_raw = {
            name
            for name, meta in routes.items()
            if str((meta or {}).get("route_leg") or "").lower() == "paid"
            or "paid" in _legs_of(meta or {})
        }

        def _internal_route(name: str) -> bool:
            try:
                return bool(_cfg_settings._live_is_internal(name, routes.get(name) or {}))
            except Exception:
                return False

        # [audit 2026-10-30] Internal/non-catalogue routes (jev-*) are not
        # publisher orphans: they are deliberate local endpoints.
        free_routed_raw = {name for name in free_routed_raw if not _internal_route(name)}
        paid_routed_raw = {name for name in paid_routed_raw if not _internal_route(name)}
        # [V8.1] Les noms routés ne sont pas les noms *envoyés* : un alias comme
        # `jev-1.13` part en `jev-1.13-free`. Comparer les alias au catalogue
        # fabriquait huit faux orphelins — le genre de bruit qui rend un tableau
        # de bord inutilisable. On compare donc ce qui part réellement.
        free_routed = {fmap.get(name, name) for name in free_routed_raw}
        paid_routed = {fmap.get(name, name) for name in paid_routed_raw}
        snapshot = getattr(_cfg_settings, "CATALOG_ROUTES", None) or {}
        # [audit 2026-10-30] CATALOG_ROUTES is a generated cache that can lag
        # the live /models poll by days. Union it with the live per-leg
        # catalog so the endpoint stops reporting stale-snapshot ids as
        # actionable orphans (54 false positives observed live).
        try:
            from config import live_models as _lm

            _live_by_leg = _lm.by_leg()
        except Exception:
            _live_by_leg = {}
        # [audit 2026-10-30] live_models keys its legs `opencode`/`opencode-go`
        # while drift speaks `free`/`paid`: the old `.get(leg)` was always
        # empty, so the live union never suppressed stale orphans. Union both
        # live legs (a model offered on EITHER leg is not dead), whatever the
        # drift leg name.
        _live_union = set()
        for _ids in (_live_by_leg or {}).values():
            _live_union |= set(_ids or ())
        try:
            last = _cfg_settings.CATALOG_ROUTES_FILE.stat().st_mtime
            generated_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(last))
        except Exception:
            generated_at = None
        for leg, catalog, routed in (
            ("free", snapshot.get("opencode") or {}, free_routed),
            ("paid", snapshot.get("opencode-go") or {}, paid_routed),
        ):
            _catalog = set(catalog) | _live_union
            sections.append(_drift_compute(_catalog, routed, leg))
        # [V8.1] Un id absent du snapshot mais **dont le dernier appel a réussi**
        # ne prouve pas qu'il est mort : il prouve que le snapshot a vieilli.
        # On n'annote qu'avec des succès — `jev-1.13-free` a été « observé »
        # pendant des heures en échouant à chaque fois, ce qui n'est pas une
        # preuve de service.
        try:
            from observability.drift import annotate as _drift_annotate
            from observability.metrics import leg_ok_models as _leg_ok_models

            _observed = _leg_ok_models()
            sections = [_drift_annotate(section, _observed) for section in sections]
        except Exception:
            pass
        payload = _drift_summarise(sections)
        payload["snapshot_at"] = generated_at
        return payload
    except Exception as exc:
        return {"status": "unknown", "error": str(exc), "legs": []}


@app.get("/api/free-egress/diag")
async def api_free_egress_diag():
    """Diagnostic sélection/cooldown des endpoints socks5 (lecture seule)."""
    pool = _free_ip_pool
    if pool is None:
        return {"ok": False, "error": "pool_unavailable"}
    model = "mimo-v2.6-flash-free"
    rows = []
    try:
        for endpoint in pool._socks5_enabled_eps():
            per = pool._per_station(endpoint)
            rows.append(
                {
                    "label": getattr(endpoint, "label", ""),
                    "current_ip": getattr(endpoint, "current_ip", ""),
                    "cooldown_key": _free_cooldown_key(model, endpoint),
                    "cooldown": _free_cooldown_active(model, endpoint),
                    "trial_dead": _free_trial_dead_active(model, endpoint),
                    "usable": bool(pool._socks5_usable(endpoint, exclude_approaching=False)),
                    "request_count": int(per.get("request_count", 0) or 0),
                    "inflight": len(per.get("stream_tasks") or ()),
                    "bad_until": per.get("bad_until"),
                    "bad_remaining_s": (
                        round(max(0.0, float(per.get("bad_until") or 0.0) - time.monotonic()), 1)
                        if per.get("bad_until")
                        else 0.0
                    ),
                    "bad_cause": per.get("bad_cause"),
                }
            )
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    # [feature 007] Expose l'état park/reset du dernier scan de rotation.
    try:
        _scan = {
            str(item.get("label") or ""): item
            for item in (pool.rotation_scan() if hasattr(pool, "rotation_scan") else [])
        }
        for row in rows:
            item = _scan.get(str(row.get("label") or ""), {})
            for key in ("parked", "reset_at", "next_probe_at"):
                row[key] = item.get(key)
    except Exception:
        pass
    try:
        dead = sorted(str(getattr(st, "label", getattr(st, "_station", "?"))) for st in _trial_dead_stations(model))
    except Exception:
        dead = []
    affinity = []
    try:
        now = __import__("time").monotonic()
        for conv_key, (pid, expires) in list(getattr(pool, "_socks5_affinity", {}).items())[-20:]:
            affinity.append(
                {
                    "key": str(conv_key)[:16],
                    "pid": pid,
                    "remaining_s": max(0.0, float(expires) - now),
                }
            )
    except Exception:
        affinity = []
    timeout_pairs = 0
    try:
        _now = time.monotonic()
        _win = float(getattr(pool, "_socks5_timeout_window_s", 60.0) or 60.0)
        timeout_pairs = len(
            {
                (sid, ip)
                for ts, sid, ip in (getattr(pool, "_socks5_timeout_log", None) or ())
                if _now - float(ts) <= _win
            }
        )
    except Exception:
        timeout_pairs = 0
    return {
        "ok": True,
        "enabled": bool(getattr(pool, "enabled", False)),
        "proxy_mode": getattr(pool, "proxy_mode", ""),
        "socks5_mode": bool(getattr(pool, "socks5_mode", False)),
        "model": model,
        "dead": dead,
        "affinity": affinity,
        "routing": {
            "socks5_auto_rotate": bool(getattr(pool, "_socks5_auto_rotate", False)),
            "free_parallel_enabled": bool(getattr(pool, "_free_parallel_enabled", False)),
            "free_parallel_routing": str(getattr(pool, "_free_parallel_routing", "")),
            "free_parallel_mode": str(getattr(pool, "_free_parallel_mode", "")),
            "hedge_delay_ms": int(getattr(pool, "_free_parallel_hedge_delay_ms", 0) or 0),
            "hedge_max_attempts": int(getattr(pool, "_free_parallel_hedge_max", 0) or 0),
            "hedge_ready": bool(
                str(getattr(pool, "_free_parallel_mode", "")) == "hedge"
                and sum(1 for row in rows if row.get("usable")) >= 2
            ),
            "quality_rotation": bool(
                (getattr(pool, "_quality_rotation", {}) or {}).get("enabled")
            ),
            "latency_rotation": bool(
                getattr(
                    getattr(getattr(pool, "latency_engine", None), "cfg", None),
                    "enabled",
                    False,
                )
            ),
            "post_rotation_probe": dict(
                getattr(pool, "_post_rotation_probe", {}) or {}
            ),
            "free_attempts": {
                "auto": bool(IP_ROTATION.get("auto_max_free_attempts", True)),
                "manual": int(IP_ROTATION.get("max_free_attempts", 2) or 2),
                "effective": int(effective_free_max_attempts()),
            },
            "timeout_guard": {
                "distinct_pairs": timeout_pairs,
                "window_s": float(getattr(pool, "_socks5_timeout_window_s", 60.0) or 60.0),
                "threshold": int(getattr(pool, "_socks5_timeout_threshold", 3) or 3),
            },
            "spread": bool(pool._socks5_spread_enabled()),
        },
        "rotation_scan": (
            pool.rotation_scan() if hasattr(pool, "rotation_scan") else []
        ),
        "fallback": (
            pool.fallback_snapshot() if hasattr(pool, "fallback_snapshot") else {}
        ),
        "endpoints": rows,
    }


@app.post("/api/free-egress/reset-cooldowns")
async def api_reset_free_cooldowns():
    """Reset opérationnel des cooldowns (model, IP) et bad-marks socks5."""
    cleared = 0
    try:
        with _free_cooldown_lock:
            cleared = len(_free_model_cooldowns)
            _free_model_cooldowns.clear()
            _free_cooldown_scope.clear()
    except Exception:
        pass
    pool = _free_ip_pool
    if pool is not None:
        try:
            for endpoint in pool._socks5_enabled_eps():
                per = pool._per_station(endpoint)
                per["bad_until"] = 0.0
                per["bad_cause"] = ""
                per["consec_429"] = 0
        except Exception:
            pass
    _log(f"  [free] cooldowns reset ({cleared} clés)")
    return {"ok": True, "cleared": cleared}


@app.get("/api/free-health")
async def api_free_health():
    """[V8.1] Quels modèles free ont réellement servi depuis le démarrage.

    Un `200` du proxy ne prouve rien : quand l'amont refuse un modèle, le proxy
    renvoie `200` avec une trame d'erreur. Ne compte donc ici que les séries
    dont le **dernier** appel a réussi.

    [V8.5] Les modèles **SystemOne** (`jev-*`) sont comptés à part : ils ne
    parlent pas le protocole de chat, donc un échec en chat ne dit rien de leur
    santé. Les mélanger faisait passer un mauvais protocole pour une panne
    d'amont — l'erreur d'analyse qui a coûté une soirée.
    """
    try:
        from observability.metrics import leg_ok_models as _leg_ok_models

        ok = _leg_ok_models()
    except Exception:
        ok = set()
    routes = dict(getattr(_cfg_settings, "MODELS", {}) or {})

    def _is_systemone(name: str) -> bool:
        try:
            endpoint = (routes.get(name) or {}).get("endpoint") or ""
        except Exception:
            endpoint = ""
        return "systemone" in endpoint

    free_routed = sorted({name for name in routes if _is_free_model_route(name)})
    chat_routed = [name for name in free_routed if not _is_systemone(name)]
    systemone = [name for name in free_routed if _is_systemone(name)]
    served = sorted(name for name in chat_routed if name in ok)
    unproven = sorted(name for name in chat_routed if name not in ok)
    model_ip_health = []
    model_global_backoff = []
    capacity: dict = {}
    station_health: dict = {}
    quota_leases: list = []
    quota_ledger: dict = {}
    rotation_planner: dict = {}
    last_selection: dict = {}
    canary: dict = {}
    slot_wait: dict = {}
    # [T322 / XVIII] IPs en quarantaine 24 h après un 429 de format.
    format_blocked_ips = 0
    try:
        from free import ip_state as _ipst_fmt

        format_blocked_ips = sum(
            1
            for _st in _ipst_fmt.store().list()
            if str(getattr(_st, "state", "")) == "burned"
            and not _st.reset_elapsed()
        )
    except Exception:
        format_blocked_ips = 0
    try:
        if _free_ip_pool is not None and hasattr(_free_ip_pool, "model_ip_status"):
            model_ip_health = _free_ip_pool.model_ip_status(40)
        if _free_ip_pool is not None and hasattr(_free_ip_pool, "model_global_status"):
            model_global_backoff = _free_ip_pool.model_global_status()
        if _free_ip_pool is not None:
            if hasattr(_free_ip_pool, "capacity_snapshot"):
                capacity = _free_ip_pool.capacity_snapshot()
            if hasattr(_free_ip_pool, "_station_health"):
                station_health = _free_ip_pool._station_health.snapshot()
            if hasattr(_free_ip_pool, "_quota"):
                quota_leases = _free_ip_pool._quota.snapshot(80)
            if hasattr(_free_ip_pool, "quota_bucket_status"):
                quota_ledger = _free_ip_pool.quota_bucket_status(getattr(_free_ip_pool, "_last_model", None))
            if hasattr(_free_ip_pool, "_rotation_planner"):
                rotation_planner = _free_ip_pool._rotation_planner.snapshot()
            if hasattr(_free_ip_pool, "_best_ip"):
                last_selection = _free_ip_pool._best_ip.snapshot()
            if hasattr(_free_ip_pool, "_canary"):
                canary = _free_ip_pool._canary.snapshot()
            if hasattr(_free_ip_pool, "slot_wait_stats"):
                slot_wait = _free_ip_pool.slot_wait_stats()
    except Exception:
        model_ip_health, model_global_backoff = [], []
    return {
        "routed": len(free_routed),
        "served": served,
        "unproven": unproven,
        "systemone": systemone,
        "quotas": _free_quota_states(),
        "model_ip_health": model_ip_health,
        "model_global_backoff": model_global_backoff,
        "capacity": capacity,
        "station_health": station_health,
        "quota_leases": quota_leases,
        "format_blocked_ips": format_blocked_ips,
        "quota_ledger": quota_ledger,
        "rotation_planner": rotation_planner,
        "last_selection": last_selection,
        "canary": canary,
        "slot_wait": slot_wait,
        "note": (
            "`unproven` = aucun succès observé depuis le démarrage : soit le "
            "modèle n'a pas été appelé, soit il est refusé en amont. Un 200 du "
            "proxy ne suffit pas à conclure. `systemone` = autre protocole "
            "(/v1/systemone), jamais jugé sur le chat. `quotas` = clés "
            "(modèle, IP) en cooldown avec scope et retour estimé. "
            "`quota_ledger` = buckets (IP, jour UTC) avec reset 00:00 UTC. "
            "`capacity` = stations réellement usable + quota, pas un faux 6/6."
        ),
    }


# ── Idle managed endpoints : prouver les buckets pour maximiser les points ──


def _idle_probe_outcome_status(outcome) -> int:
    """Statut à reporter au ledger : 200 avec contenu, ou 429 réel.

    Un 200 qui porte une trame d'erreur n'est pas une preuve (principe VII).
    """
    status = int(getattr(outcome, "status", 0) or 0)
    if status == 429:
        return 429
    if status != 200:
        return 0
    body = str(getattr(outcome, "body", "") or "")
    if (
        "Free model request failed" in body
        or '"type":"error"' in body
        or "event: error" in body
    ):
        return 0
    return 200


async def _probe_unproven_managed_endpoints(
    *, limit: int = 4, timeout: float = 20.0
) -> dict:
    """Sonde les endpoints managés sans preuve ledger du jour.

    Objectif [max-points] : un bucket /64 prouvé 200 devient un point
    utilisable ; un 429 réel est enregistré honnêtement. Aucun endpoint
    n'est désactivé ni supprimé. Réutilise la sonde free-gate du catalogue.
    """
    pool = _free_ip_pool
    if pool is None:
        return {"ok": False, "error": "pool indisponible", "probed": []}
    try:
        from free.egress_probes import DEFAULT_PROBE_MODEL, probe_proxy_free_gate
    except Exception as exc:
        return {"ok": False, "error": str(exc), "probed": []}
    ledger = None
    try:
        ledger = pool._get_ledger()
    except Exception:
        ledger = None
    if ledger is None:
        return {"ok": True, "skipped": "ledger_disabled", "probed": []}
    try:
        limit = max(1, min(32, int(limit)))
    except (TypeError, ValueError):
        limit = 4
    model = DEFAULT_PROBE_MODEL
    candidates = []
    for ep in pool._socks5_enabled_eps():
        if not bool(getattr(ep, "managed", False)):
            continue
        try:
            raw = pool._ledger_ip(ep)
        except Exception:
            raw = ""
        if not raw or raw == "unknown":
            continue
        try:
            ok, why = ledger.usable(raw, model)
        except Exception:
            continue
        if ok or why != "unproven":
            continue
        candidates.append(ep)
        if len(candidates) >= limit:
            break
    # [2026-12-13 — contrat provider] Aucun Retry-After synthétique : pour
    # chaque candidat 429, l'échéance enregistrée est celle donnée par le
    # provider dans SA réponse (Retry-After explicite sinon reset
    # journalier), calculée par le pool/ledger au moment du note_model_ip.
    results = []
    for ep in candidates:
        label = str(getattr(ep, "label", "") or "")
        egress = str(
            getattr(ep, "egress_ip", "") or getattr(ep, "current_ip", "") or ""
        )
        try:
            outcome = await probe_proxy_free_gate(
                str(getattr(ep, "socks5_url", "") or ""),
                provider=str(getattr(ep, "provider", "") or "warp"),
                egress_ip=egress,
                label=f"idle:{label}",
                model=model,
                timeout=timeout,
            )
        except Exception as exc:
            results.append(
                {
                    "label": label,
                    "status": 0,
                    "proof": 0,
                    "error": str(exc)[:200],
                }
            )
            continue
        status = _idle_probe_outcome_status(outcome)
        if status:
            try:
                kwargs = {
                    "ip": egress or None,
                    "body": getattr(outcome, "body", None) or None,
                }
                if status == 429:
                    kwargs["error_type"] = "FreeUsageLimitError"
                    # Échéance provider de CETTE réponse uniquement :
                    # Retry-After explicite s'il existe, sinon le
                    # pool/ledger applique le reset journalier provider.
                    _ra_idle = None
                    try:
                        _ra_idle = _free_429_provider_retry_seconds(
                            str(getattr(outcome, "retry_after", "") or ""),
                            kwargs.get("body") if isinstance(kwargs.get("body"), str) else None,
                        )
                    except Exception:
                        _ra_idle = None
                    kwargs["retry_after"] = _ra_idle if (_ra_idle or 0) > 0 else None
                pool.note_model_ip(model, ep, status, **kwargs)
            except Exception:
                pass
        results.append(
            {
                "label": label,
                "status": int(getattr(outcome, "status", 0) or 0),
                "proof": status,
                "latency_ms": round(
                    float(getattr(outcome, "latency_ms", 0) or 0), 1
                ),
                "error": str(getattr(outcome, "error", "") or ""),
            }
        )
    return {
        "ok": True,
        "model": model,
        "candidates": len(candidates),
        "probed": results,
    }


@app.post("/api/free/probe-idle")
async def api_free_probe_idle(request: Request, limit: int = 4):
    """Prouve les buckets des endpoints managés inactifs (max de points).

    Route admin bornée : une sonde free-gate par endpoint sans preuve du
    jour. Aucun endpoint n'est désactivé. Idempotente dans la journée.
    """
    _dash = os.getenv("DASHBOARD_TOKEN", "").strip()
    if _dash:
        provided = request.headers.get("X-Dashboard-Token", "")
        if not provided or not hmac.compare_digest(provided, _dash):
            return JSONResponse(
                status_code=401,
                content={
                    "error": "unauthorized",
                    "message": "Valid X-Dashboard-Token header required (DASHBOARD_TOKEN env).",
                },
            )
    return await _probe_unproven_managed_endpoints(limit=limit)


async def _free_idle_probe_loop() -> None:
    """Prouve en continu les buckets inactifs pour maximiser les points.

    Au changement de jour UTC, tous les buckets repassent `unproven` : sans
    cette boucle, les endpoints silencieux resteraient exclus de la
    sélection (verrou circulaire « aucune preuve → jamais sélectionné »)
    et /health perdrait des points de capacité réels.
    """
    first = True
    while True:
        try:
            interval = float(
                yaml_get("ip_rotation", "ip_quota.idle_probe_interval_s", 900) or 900
            )
        except (TypeError, ValueError):
            interval = 900.0
        if interval <= 0:
            return
        await asyncio.sleep(60.0 if first else interval)
        first = False
        if not bool(yaml_get("ip_rotation", "ip_quota.idle_probe_enabled", True)):
            continue
        try:
            limit = int(
                yaml_get("ip_rotation", "ip_quota.idle_probe_max_per_cycle", 4) or 4
            )
        except (TypeError, ValueError):
            limit = 4
        try:
            result = await _probe_unproven_managed_endpoints(limit=limit)
            if result.get("probed"):
                _debug(
                    "  [idle-probe] %d endpoint(s) sondé(s): %s"
                    % (
                        len(result["probed"]),
                        ", ".join(
                            f"{row['label']}={row['status']}"
                            for row in result["probed"]
                        ),
                    )
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _debug(f"  [idle-probe] error: {type(exc).__name__}: {exc}")
            await asyncio.sleep(30.0)


# ── Connexion : une seule preuve client par tunnel ──────────────────────────

_CONNECTION_PROOFS: dict[int, dict] = {}
_CONNECTION_PROOF_MAX_ATTEMPTS = 3
_CONNECTION_PROOF_RETRY_S = 30.0
# [stations-fix] Re-sonde des leases bloqués : un 429 pose un blocage horloge
# (quota 300 s, bad-ip 900 s, ledger plafonné 1200 s) mais aucun mécanisme ne
# re-testait ces leases — la station restait affichée non utilisable alors
# que son tunnel répondait 200 en live. On re-sonde le modèle réellement
# évalué (statut client). Seul un vrai 200 lève le blocage (note_model_ip) ;
# un 429 réel le repose. Les échecs locaux (0, timeout, « aucun profil
# vérifié ») ne consomment rien et ne touchent jamais au ledger : seul un
# 429 amont prouvé réalimente un blocage.
#
# [stations-recovery] Perpétuelle mais bornée : l'ancien plafond dur
# (5 essais concluants par identité) abandonnait définitivement une IP
# bloquée — au bout de 5 re-sondes 429, plus rien ne la re-testait jamais,
# et quand le blocage expirait, `blocked` repassait à faux donc la re-sonde
# ne se déclenchait même plus : la station restait non utilisable pour
# toujours malgré un tunnel sain (observé en live). Désormais : espacement
# croissant entre re-sondes (300 s, ×2 à chaque 429, plafonné à 1800 s),
# aucun plafond d'essais tant que l'identité du tunnel ne change pas, et
# après 3 re-sondes 429 consécutives sur la même IP, on demande une
# rotation d'IP au pool (une IP prouvée épuisée ne se « re-sonde » plus :
# elle se remplace, puis la nouvelle identité est prouvée normalement).
_CONNECTION_REPROBE_RETRY_S = 300.0
_CONNECTION_REPROBE_RETRY_MAX_S = 1800.0
# Nombre de re-sondes 429 consécutives sur la même identité avant de
# demander au pool une rotation d'IP (une IP neuve = un bucket quota neuf).
_CONNECTION_REPROBE_ROTATE_AFTER = 3
# Garde-fou anti-tempête : une rotation demandée depuis la re-sonde ne peut
# pas se répéter avant ce délai sur la même station (le pool est en plus
# single-flight par station).
_CONNECTION_REPROBE_ROTATE_COOLDOWN_S = 600.0


def _connection_proof_state(station: int) -> dict:
    state = _CONNECTION_PROOFS.get(station)
    if state is None:
        state = {
            "identity": None,
            "attempts": 0,
            "last_at": 0.0,
            "models": {},
        }
        _CONNECTION_PROOFS[station] = state
    elif not isinstance(state.get("models"), dict):
        state["models"] = {}
    return state


def _connection_proof_model_state(state: dict, model: str) -> dict:
    per_model = state.setdefault("models", {})
    entry = per_model.get(model)
    if entry is None:
        entry = {
            "attempts": 0,
            "last_at": 0.0,
            "reprobe_attempts": 0,
            "last_reprobe_at": 0.0,
            "reprobe_429_streak": 0,
            "reprobe_retry_s": _CONNECTION_REPROBE_RETRY_S,
            "last_rotate_request_at": 0.0,
        }
        per_model[model] = entry
    else:
        # États écrits avant [stations-recovery] (ou fixtures anciennes) :
        # compléter sans perdre les compteurs existants.
        entry.setdefault("reprobe_429_streak", 0)
        entry.setdefault("reprobe_retry_s", _CONNECTION_REPROBE_RETRY_S)
        entry.setdefault("last_rotate_request_at", 0.0)
    return entry


def _reprobe_due(entry: dict, now_m: float) -> bool:
    """Re-sonde due ? Espacement croissant, mais jamais abandonné.

    Le délai courant (`reprobe_retry_s`, doublé à chaque 429, plafonné)
    borne le rythme ; il n'y a plus de plafond d'essais : tant que le
    tunnel garde la même identité, la station bloquée est re-testée
    indéfiniment à ce rythme borné. Un 200 remet le délai de base.
    """
    retry_s = float(entry.get("reprobe_retry_s") or _CONNECTION_REPROBE_RETRY_S)
    return now_m - float(entry.get("last_reprobe_at") or 0.0) >= retry_s


def _request_reprobe_rotation(pool, mgr, entry: dict, now_m: float, *, reason: str) -> bool:
    """Demande au pool une IP neuve après épuisement prouvé de l'actuelle.

    Trois re-sondes 429 consécutives sur la même IP = l'IP est épuisée pour
    ce modèle (le quota est par IP) : insister ne sert à rien, il faut une
    IP fraîche. On délègue au pool (`on_quota_exhausted(quota=True)`, le
    chemin qui bad-mark + rotate en arrière-plan, single-flight par
    station) plutôt que de piloter le conteneur ici. Garde anti-tempête :
    au plus une demande par station et par cooldown, quel que soit le
    modèle. Fail-soft : toute erreur → False, la re-sonde continue.
    """
    try:
        if now_m - float(entry.get("last_rotate_request_at") or 0.0) < _CONNECTION_REPROBE_ROTATE_COOLDOWN_S:
            return False
        entry["last_rotate_request_at"] = now_m
        callback = getattr(pool, "on_quota_exhausted", None) if pool is not None else None
        if not callable(callback):
            return False
        callback(mgr, quota=True)
        _debug(
            "  [conn-probe] station %s : %s — rotation d'IP demandée au pool"
            % (getattr(mgr, "_station", "?"), reason)
        )
        return True
    except Exception:
        return False


def _connection_probe_models(pool) -> list[str]:
    """Modèles à prouver/re-sonder : celui du statut client, puis le défaut.

    La preuve à la connexion ne sondait que ``deepseek-v4.1-flash-free``
    alors que le verdict client évalue souvent ``muse-ember-1.1-free`` (ou le
    premier ``probe_models``) : des tunnels sains restaient « non utilisables »
    faute de preuve pour le modèle évalué. Ordre dédupliqué, borné à 2.
    """
    from free.egress_probes import DEFAULT_PROBE_MODEL

    candidates: list[str] = []
    try:
        getter = getattr(pool, "_station_status_model", None)
        if callable(getter):
            picked = getter()
            if picked:
                candidates.append(str(picked).strip().lower())
    except Exception:
        pass
    candidates.append(DEFAULT_PROBE_MODEL)
    out: list[str] = []
    for mid in candidates:
        if mid and mid not in out:
            out.append(mid)
    return out[:2]


async def _prove_connected_stations_once(
    *, limit: int = 2, timeout: float = 20.0
) -> dict:
    """Prouve une fois chaque tunnel qui vient de se connecter.

    Un tunnel n'est sondé qu'à l'apparition d'une identité nouvelle (IP +
    démarrage + epoch), au plus ``_CONNECTION_PROOF_MAX_ATTEMPTS`` fois pour
    cette identité, puis plus jamais tant qu'elle ne change pas. Le succès
    écrit la preuve client qui vaut pour toute la vie du tunnel ; un 429 réel
    alimente le ledger. Aucun sondage périodique d'un tunnel déjà prouvé.

    [stations-fix] Deux déclencheurs par (station, modèle, identité) : la
    preuve initiale (ci-dessus), et une re-sonde des leases bloqués
    (``pool.model_blocked``). [stations-recovery] La re-sonde est
    perpétuelle mais bornée en rythme (espacement croissant, voir
    ``_reprobe_due``) — aucun plafond d'essais : une station bloquée n'est
    jamais abandonnée tant que son tunnel garde la même identité. Après
    3 re-sondes 429 consécutives sur la même IP, une rotation d'IP est
    demandée au pool (l'IP est prouvée épuisée ; le quota est par IP).
    Un vrai 200 réadmet la station via ``note_model_ip`` (qui lève lease
    quota, état spent/burned et bad-mark) et remet le rythme de base ; un
    429 réel repose le blocage et double l'espacement. Les échecs locaux
    (statut 0) n'écrivent rien et ne comptent pas comme verdict amont.
    """
    import shared_state
    from free import station_evidence as _se
    from free.egress_probes import DEFAULT_PROBE_MODEL, probe_proxy_free_gate

    managers = list(getattr(shared_state, "vpn_managers", None) or [])
    pool = _free_ip_pool
    model = DEFAULT_PROBE_MODEL
    try:
        limit = max(1, min(6, int(limit)))
    except (TypeError, ValueError):
        limit = 2
    now_m = time.monotonic()
    probed: list[dict] = []
    for mgr in managers:
        if len(probed) >= limit:
            break
        try:
            station = int(getattr(mgr, "_station", 0) or 0)
            status = str(
                (mgr.get_status() or {}).get("status")
                or (mgr.get_status() or {}).get("vpn_status")
                or ""
            ).strip().lower()
        except Exception:
            continue
        if station <= 0 or status not in ("connected", "degraded"):
            continue
        identity = _se.tunnel_identity(mgr)
        if identity is None:
            continue
        state = _connection_proof_state(station)
        if state["identity"] != identity:
            state.update(
                identity=identity,
                attempts=0,
                last_at=0.0,
                models={},
            )
        for mid in _connection_probe_models(pool):
            if len(probed) >= limit:
                break
            entry = _connection_proof_model_state(state, mid)
            # [stations-recovery D2] Le blocage se juge AVANT le court-circuit
            # « preuve existante » : une preuve 200 ancienne ne doit pas
            # masquer un (modèle, IP) re-bloqué depuis (429 client) — sinon
            # la station prouvée puis bloquée n'est jamais re-sondée, et le
            # sélecteur l'excluant, aucun vrai trafic ne peut la réadmettre.
            blocked = False
            recovery_due = False
            try:
                if pool is not None and callable(getattr(pool, "model_recovery_due", None)):
                    recovery_due, _recovery_reason = pool.model_recovery_due(
                        mid, mgr, ip=identity.ip
                    )
                    blocked = bool(recovery_due)
                elif pool is not None and callable(getattr(pool, "model_blocked", None)):
                    blocked = bool(pool.model_blocked(mid, mgr, ip=identity.ip))
            except Exception:
                blocked = False
            if not blocked and _se.get(mgr, mid) is not None:
                continue
            initial_due = (
                int(state.get("attempts") or 0) < _CONNECTION_PROOF_MAX_ATTEMPTS
                and now_m - float(state.get("last_at") or 0.0)
                >= _CONNECTION_PROOF_RETRY_S
            )
            reprobe_due = blocked and _reprobe_due(entry, now_m)
            if not initial_due and not reprobe_due:
                continue
            try:
                outcome = await probe_proxy_free_gate(
                    str(getattr(mgr, "socks5_url", "") or ""),
                    provider=str(getattr(mgr, "provider", "") or "nordvpn"),
                    egress_ip=identity.ip,
                    label=f"connect:s{station}",
                    model=mid,
                    timeout=timeout,
                )
            except Exception as exc:
                probed.append({"station": station, "status": 0, "error": str(exc)[:160]})
                continue
            proof = _idle_probe_outcome_status(outcome)
            if proof == 200:
                try:
                    _se.record(mgr, identity, mid)
                except Exception:
                    pass
            elif proof == 0:
                # Échec local (timeout, profil non vérifié, trame d'erreur) :
                # ce n'est pas un verdict amont. On espace le prochain essai
                # sans compter de verdict amont (ni série de 429, ni budget),
                # et on n'écrit rien dans le ledger.
                entry["last_at"] = now_m
                entry["last_reprobe_at"] = now_m
                probed.append(
                    {
                        "station": station,
                        # proof (0/200/429), never the raw HTTP status: a 200 that
                        # carries an error frame is not a proof (principe VII).
                        "status": proof,
                    }
                )
                continue
            # Verdict amont concluant (200 ou 429 réel) : seuls ces essais
            # consomment les budgets bornés.
            state["attempts"] = int(state.get("attempts") or 0) + 1
            state["last_at"] = now_m
            entry["attempts"] = int(entry.get("attempts") or 0) + 1
            entry["last_at"] = now_m
            if blocked:
                entry["reprobe_attempts"] = int(entry.get("reprobe_attempts") or 0) + 1
                entry["last_reprobe_at"] = now_m
                if proof == 200:
                    # IP réadmise : série et rythme repartent de la base.
                    entry["reprobe_429_streak"] = 0
                    entry["reprobe_retry_s"] = _CONNECTION_REPROBE_RETRY_S
                elif proof == 429:
                    entry["reprobe_429_streak"] = int(entry.get("reprobe_429_streak") or 0) + 1
                    entry["reprobe_retry_s"] = min(
                        float(entry.get("reprobe_retry_s") or _CONNECTION_REPROBE_RETRY_S) * 2.0,
                        _CONNECTION_REPROBE_RETRY_MAX_S,
                    )
                    if int(entry.get("reprobe_429_streak") or 0) >= _CONNECTION_REPROBE_ROTATE_AFTER:
                        # IP prouvée épuisée pour ce modèle : on arrête
                        # d'insister, le pool obtient une IP neuve (nouvelle
                        # identité = nouvelle preuve initiale, rythme remis
                        # à zéro par le changement d'identité ci-dessus).
                        entry["reprobe_429_streak"] = 0
                        _request_reprobe_rotation(
                            pool,
                            mgr,
                            entry,
                            now_m,
                            reason=(
                                f"{_CONNECTION_REPROBE_ROTATE_AFTER} re-sondes 429 "
                                f"sur {identity.ip} (modèle {mid})"
                            ),
                        )
            try:
                if pool is not None and proof:
                    kwargs = {
                        "ip": identity.ip,
                        "body": getattr(outcome, "body", None) or None,
                    }
                    if proof == 429:
                        kwargs["error_type"] = "FreeUsageLimitError"
                        # [2026-12-13 — contrat provider] Aucun Retry-After
                        # synthétique (ni 1200 s, ni 0 s raccourci) : le
                        # pool/ledger enregistre l'IP avec l'échéance
                        # donnée par le provider pour CETTE réponse —
                        # Retry-After explicite s'il existe, sinon reset
                        # journalier 00:00 UTC. Un 200 antérieur sur l'IP
                        # ne raccourcit pas l'échéance.
                        _ra_reprobe = None
                        try:
                            _ra_reprobe = _free_429_provider_retry_seconds(
                                str(getattr(outcome, "retry_after", "") or ""),
                                kwargs.get("body")
                                if isinstance(kwargs.get("body"), str)
                                else None,
                            )
                        except Exception:
                            _ra_reprobe = None
                        kwargs["retry_after"] = (
                            _ra_reprobe if (_ra_reprobe or 0) > 0 else None
                        )
                    pool.note_model_ip(mid, mgr, proof, **kwargs)
                    if proof == 200:
                        # [stations-recovery D8] Un 200 de re-sonde doit aussi
                        # réparer la santé de station (bad-mark + probes
                        # « good ») : sinon, sous santé stricte, la station
                        # reste exclue « probing » juste après sa preuve.
                        _msok = getattr(pool, "mark_station_ok", None)
                        if callable(_msok):
                            try:
                                _msok(mgr, cause="reprobe-200", model=mid, ip=identity.ip)
                            except Exception:
                                pass
            except Exception:
                pass
            probed.append(
                {
                    "station": station,
                    # proof (0/200/429), never the raw HTTP status: a 200 that
                    # carries an error frame is not a proof (principe VII).
                    "status": proof,
                }
            )
    return {"ok": True, "model": model, "probed": probed}


async def _free_connection_probe_loop() -> None:
    """Une preuve par tunnel, au moment où il se connecte, puis silence."""
    while True:
        try:
            interval = float(
                yaml_get("ip_rotation", "ip_quota.connection_probe_interval_s", 15)
                or 15
            )
        except (TypeError, ValueError):
            interval = 15.0
        if interval <= 0:
            return
        await asyncio.sleep(interval)
        if not bool(
            yaml_get("ip_rotation", "ip_quota.connection_probe_enabled", True)
        ):
            continue
        try:
            limit = int(
                yaml_get("ip_rotation", "ip_quota.connection_probe_max_per_cycle", 2)
                or 2
            )
        except (TypeError, ValueError):
            limit = 2
        try:
            result = await _prove_connected_stations_once(limit=limit)
            if result.get("probed"):
                _debug(
                    "  [conn-probe] %d tunnel(s): %s"
                    % (
                        len(result["probed"]),
                        ", ".join(
                            f"s{row['station']}={row['status']}"
                            for row in result["probed"]
                        ),
                    )
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _debug(f"  [conn-probe] error: {type(exc).__name__}: {exc}")
            await asyncio.sleep(10.0)


def _free_quota_states(limit: int = 200) -> list:
    """État des cooldowns (modèle, IP) : scope + retour estimé.

    Alimenté par les 429 amont (scope = trial-exhausted / rate-limited /
    transient). `retry_in_s` = secondes restantes, `retry_at` = heure
    locale estimée du prochain essai. Borné, trié par retour croissant,
    fail-soft (jamais de 500 pour de l'observabilité).
    """
    try:
        import datetime as _dt

        now_m = time.monotonic()
        with _free_cooldown_lock:
            items = [(k, t, _free_cooldown_scope.get(k, "")) for k, t in _free_model_cooldowns.items() if t > now_m]
        out = []
        for key, expiry, scope in items:
            try:
                model, _, ip = key.partition("|")
                remain = max(0.0, expiry - now_m)
                _eta = _dt.datetime.now(_dt.UTC) + _dt.timedelta(seconds=remain)
                out.append(
                    {
                        "model": model,
                        "ip": ip,
                        "scope": scope or "unknown",
                        "retry_in_s": round(remain, 1),
                        "retry_at": _eta.isoformat(timespec="seconds") + "Z",
                    }
                )
            except Exception:
                continue
        out.sort(key=lambda e: float(str(e.get("retry_in_s") or 0)))
        return out[: max(1, int(limit))]
    except Exception:
        return []


@app.get("/api/live-models")
async def live_models_api():
    """État du catalogue vivant (modèles réellement disponibles + efforts).

    Expose aussi les événements récents et les notices agrégées : le dashboard
    s'en sert pour afficher le pop-up même s'il n'était pas connecté au moment
    exact du changement.
    """
    payload = _cfg_live.snapshot_for_api()
    payload.update(
        {
            "enabled": bool(_cfg_settings.LIVE_MODELS_ENABLED),
            "interval": int(_cfg_settings.LIVE_MODELS_INTERVAL),
            "catalog_interval": int(_cfg_settings.LIVE_MODELS_CATALOG_INTERVAL),
            "remove_deprecated": bool(_cfg_settings.LIVE_MODELS_REMOVE_DEPRECATED),
            "notify_clients": bool(_cfg_settings.LIVE_MODELS_NOTIFY_CLIENTS),
        }
    )
    return payload


@app.post("/api/live-models/refresh")
async def live_models_refresh(request: Request):
    """Force un relevé immédiat du catalogue vivant."""
    _dash = os.getenv("DASHBOARD_TOKEN", "").strip()
    if _dash:
        provided = request.headers.get("X-Dashboard-Token", "")
        if not provided or not hmac.compare_digest(provided, _dash):
            return JSONResponse(
                status_code=401,
                content={
                    "error": "unauthorized",
                    "message": "Valid X-Dashboard-Token header required (DASHBOARD_TOKEN env).",
                },
            )
    result = await _live_models_refresh_once(force_catalog=True)
    if not result.get("ok"):
        return JSONResponse(status_code=502, content=result)
    return result


def _free_model_inventory() -> tuple[list[dict], dict]:
    """Inventaire des modèles gratuits : détecté, routé, servi, en cooldown.

    ``detected`` (``FREE_MODELS``) n'est pas ``routed`` : un id découvert mais
    absent de ``MODELS`` n'est pas servi par le proxy. On expose les deux, plus
    la provenance du tier et les payants qui retombent dessus (``mapped_from``).
    """
    free_models: set = getattr(_cfg_settings, "FREE_MODELS", set()) or set()
    free_map = getattr(_cfg_settings, "FREE_MODEL_MAP", {}) or {}
    state = getattr(_cfg_settings, "_FREE_DISCOVERY_STATE", {}) or {}
    probe = dict((state.get("probe") or {}).get("results") or {})
    try:
        from observability.metrics import leg_ok_models as _leg_ok_models

        served = set(_leg_ok_models())
    except Exception:
        served = set()
    cooldown: dict[str, dict] = {}
    for row in _free_quota_states():
        mid = str(row.get("model") or "")
        if mid and mid not in cooldown:
            cooldown[mid] = row

    ids: list[str] = []
    for mid in list(MODELS) + sorted(free_models):
        if mid not in ids:
            ids.append(mid)

    rows: list[dict] = []
    candidates = 0
    for mid in ids:
        verdict = _model_tier_for(mid)
        if verdict.get("tier") != "free":
            if mid in MODELS and (
                mid in free_models or verdict.get("route_leg") == "free"
            ):
                candidates += 1
            continue
        effective = str(verdict.get("route_target") or mid)
        probe_row = probe.get(effective)
        probe_verdict = probe_row.get("verdict") if isinstance(probe_row, dict) else None
        if mid in cooldown:
            status = "cooldown"
        elif effective in served:
            status = "served"
        elif probe_verdict == "alive":
            status = "probe_alive"
        elif probe_verdict == "limited":
            status = "limited"
        elif probe_verdict == "dead":
            status = "dead"
        elif probe_verdict == "not_free":
            status = "not_free"
        elif probe_verdict == "not_probeable":
            status = "systemone"
        else:
            status = "unproven"
        rows.append(
            {
                "id": mid,
                "detected": mid in free_models,
                "routed": mid in MODELS,
                "tier": "free",
                "tier_source": verdict.get("tier_source"),
                "route_leg": verdict.get("route_leg"),
                "route_target": verdict.get("route_target"),
                "free_first": verdict.get("free_first"),
                "free_target": verdict.get("free_target"),
                "status": status,
                "probe": probe_row,
                "cooldown": cooldown.get(mid),
                "mapped_from": sorted(key for key, target in free_map.items() if target == mid and key != mid),
            }
        )

    counts = {
        "detected": len(free_models),
        "listed": len(rows),
        "candidates": candidates,
        "routed": sum(1 for row in rows if row["routed"]),
        "not_routed": sum(1 for row in rows if not row["routed"]),
        "served": sum(1 for row in rows if row["status"] == "served"),
        "probe_alive": sum(1 for row in rows if row["status"] == "probe_alive"),
        "unproven": sum(1 for row in rows if row["status"] == "unproven"),
        "limited": sum(1 for row in rows if row["status"] == "limited"),
        "dead": sum(1 for row in rows if row["status"] == "dead"),
        "not_free": sum(1 for row in rows if row["status"] == "not_free"),
        "systemone": sum(1 for row in rows if row["status"] == "systemone"),
        "cooldown": sum(1 for row in rows if row["status"] == "cooldown"),
    }
    return rows, counts


@app.get("/api/free-models")
async def free_models():
    """Observability for auto free discovery (GET /api/free-models)."""
    st = _cfg_settings._FREE_DISCOVERY_STATE
    models, counts = _free_model_inventory()
    return {
        "detected": sorted(_cfg_settings.FREE_MODELS),
        "mapped": dict(_cfg_settings.FREE_MODEL_MAP),
        "pool": list(_cfg_settings.FREE_MODEL_POOL),
        "removed": list(st.get("removed", []) or []),
        "last_refresh": st.get("last_refresh"),
        "next_refresh": st.get("next_refresh"),
        "source": st.get("source", "none"),
        "consecutive_failures": int(st.get("consecutive_failures", 0) or 0),
        # [Lot A] sonde active de servabilité — verdicts par id
        "probe": dict(st.get("probe", {}) or {}),
        # [Tier] inventaire routé : gratuit détecté ≠ gratuit servi
        "models": models,
        "counts": counts,
        "policy": _cfg_settings.get_free_substitution_policy(),
    }


@app.get("/api/free/hunter")
async def free_hunter_status():
    """Statut du Fresh IP Hunter (process séparé, activable GUI)."""
    from free import hunter

    return hunter.status()


@app.get("/api/free/chain")
async def free_chain_status():
    """Statut des chaînes d'IP fraîches (state, PID, progression)."""
    base = os.path.dirname(os.path.abspath(__file__))
    logs = os.path.join(base, "logs")
    total = 0
    for name in (
        "fresh_chain_candidates_auto.json",
        "fresh_chain_candidates.json",
        "fresh_chain_candidates_wireguard.json",
    ):
        try:
            with open(os.path.join(logs, name), encoding="utf-8") as handle:
                total = max(total, len(json.load(handle) or []))
        except Exception:
            continue
    next_candidate = None
    sweep: dict = {}
    quota: dict = {}
    try:
        import sqlite3 as _sqlite3

        conn = _sqlite3.connect(
            os.path.join(logs, "registry.db"), timeout=5.0
        )
        conn.row_factory = _sqlite3.Row
        try:
            now_ts = time.time()
            row = conn.execute(
                "SELECT c.hostname, c.country FROM catalog c "
                "LEFT JOIN claims cl ON cl.hostname=c.hostname "
                "WHERE cl.hostname IS NULL "
                "   OR (cl.status='claimed' AND cl.lease_until < ?) "
                "   OR (cl.status IN ('no_egress','bind_error','duplicate','abandoned','country_backoff') "
                "       AND cl.lease_until <= ?) "
                "   OR (cl.status='ok' AND cl.lease_until <= ?) "
                "   OR (cl.status='429' AND cl.reset_at <= ?) "
                "ORDER BY COALESCE(cl.fail_count,0), c.priority, c.hostname LIMIT 1",
                (now_ts, now_ts, now_ts, now_ts),
            ).fetchone()
            catalog = int(
                conn.execute("SELECT COUNT(*) FROM catalog").fetchone()[0] or 0
            )
            attempted = int(
                conn.execute(
                    "SELECT COUNT(*) FROM claims "
                    "WHERE status NOT IN ('abandoned','country_backoff')"
                ).fetchone()[0] or 0
            )
            statuses = {
                str(item["status"]): int(item["n"])
                for item in conn.execute(
                    "SELECT status, COUNT(*) AS n FROM claims GROUP BY status"
                )
            }
            sweep = {
                "catalog": catalog,
                "attempted": attempted,
                "remaining": max(0, catalog - attempted),
                "percent": round(
                    (100.0 * attempted / catalog) if catalog else 0.0, 1
                ),
                "statuses": statuses,
            }
            exhausted = int(
                conn.execute(
                    "SELECT COUNT(*) FROM egress_ips WHERE state='exhausted'"
                ).fetchone()[0] or 0
            )
            reset_row = conn.execute(
                "SELECT MIN(reset_at) FROM egress_ips "
                "WHERE last_429_at IS NOT NULL AND reset_at > ?",
                (time.time(),),
            ).fetchone()
            reset_at = float(reset_row[0]) if reset_row and reset_row[0] else None
            quota = {
                "exhausted_ips": exhausted,
                "next_reset_at": reset_at,
                "next_reset_in_s": (
                    round(max(0.0, reset_at - time.time()), 1)
                    if reset_at
                    else None
                ),
            }
        finally:
            conn.close()
        if row is not None:
            next_candidate = {
                "host": str(row["hostname"]),
                "country": str(row["country"]),
            }
    except Exception:
        next_candidate = None
        sweep = {}
        quota = {}
    try:
        from config.settings import yaml_get

        station_count = max(
            1, int(yaml_get("ip_rotation", "station_count", 6) or 6)
        )
    except Exception:
        station_count = 6
    chains = []
    for sid in range(1, station_count + 1):
        state = {}
        transport = "auto"
        try:
            from free.chain_state import load_state as _load_chain_state

            for suffix, label in (
                ("_auto", "auto"),
                ("", "wireguard"),
                ("_openvpn-udp", "openvpn-udp"),
                ("_openvpn-tcp", "openvpn-tcp"),
            ):
                candidate = _load_chain_state(
                    os.path.join(
                        logs, f"fresh_chain_state_{sid}{suffix}.json"
                    )
                )
                if candidate.get("results") or candidate.get("winner"):
                    state = candidate
                    transport = label
                    break
        except Exception:
            state = {}
        pid = None
        try:
            with open(os.path.join(logs, f"fresh_chain_{sid}.lock"), encoding="utf-8") as handle:
                pid = int((json.load(handle) or {}).get("pid") or 0) or None
        except Exception:
            pid = None
        results = state.get("results") or []
        last = results[-1] if results else {}
        recent = [item for item in results[-20:] if item.get("tested_at")]
        rate_per_min = 0.0
        eta_s = None
        if len(recent) >= 2:
            span = float(recent[-1]["tested_at"]) - float(recent[0]["tested_at"])
            if span > 0:
                rate_per_min = (len(recent) - 1) * 60.0 / span
                remaining = max(0, total - len(results))
                if rate_per_min > 0:
                    eta_s = int(remaining * 60.0 / rate_per_min)
        chains.append(
            {
                "station": sid,
                "transport": transport,
                "index": int(state.get("index") or 0),
                "total": total,
                "winner": state.get("winner"),
                "pid": pid,
                "results": results[-5:],
                "tested": len(results),
                "remaining": max(0, total - len(results)),
                "rate_per_min": round(rate_per_min, 2),
                "eta_s": eta_s,
                "last_status": last.get("status"),
                "last_host": last.get("host"),
                "last_country": last.get("country"),
                "reason": last.get("error") or last.get("status"),
            }
        )
    tail = []
    try:
        with open(os.path.join(logs, "fresh_chain_supervisor.log"), encoding="utf-8", errors="replace") as handle:
            tail = [line.rstrip("\n") for line in handle.readlines()[-10:]]
    except Exception:
        tail = []
    return {
        "chains": chains,
        "next_candidate": next_candidate,
        "sweep": sweep,
        "quota": quota,
        "supervisor_log_tail": tail,
    }


@app.post("/api/free/hunter")
async def free_hunter_toggle(request: Request):
    """Active/désactive le Fresh IP Hunter et persiste le choix."""
    _dash = os.getenv("DASHBOARD_TOKEN", "").strip()
    if _dash:
        provided = request.headers.get("X-Dashboard-Token", "")
        if not provided or not hmac.compare_digest(provided, _dash):
            return JSONResponse(
                status_code=401,
                content={
                    "error": "unauthorized",
                    "message": "Valid X-Dashboard-Token header required (DASHBOARD_TOKEN env).",
                },
            )
    try:
        body = await request.json()
    except Exception:
        body = {}
    enabled = bool((body or {}).get("enabled"))
    from free import hunter

    return await asyncio.to_thread(hunter.set_enabled, enabled)


@app.post("/api/free/quota/clear")
async def free_quota_clear(request: Request):
    """Efface le ledger de quota (tous, une IP ou un bucket modèle)."""
    _dash = os.getenv("DASHBOARD_TOKEN", "").strip()
    if _dash:
        provided = request.headers.get("X-Dashboard-Token", "")
        if not provided or not hmac.compare_digest(provided, _dash):
            return JSONResponse(
                status_code=401,
                content={
                    "error": "unauthorized",
                    "message": "Valid X-Dashboard-Token header required (DASHBOARD_TOKEN env).",
                },
            )
    try:
        body = await request.json()
    except Exception:
        body = {}
    ip = str((body or {}).get("ip") or "").strip() or None
    model = str((body or {}).get("model") or "").strip() or None
    scope = str((body or {}).get("scope") or "").strip().lower()
    pool = _free_ip_pool
    if pool is None or not hasattr(pool, "clear_quota_buckets"):
        return JSONResponse(status_code=503, content={"error": "free pool unavailable"})
    cleared = await asyncio.to_thread(pool.clear_quota_buckets, ip, model)
    cleared_model_global = 0
    # ``clear_quota_buckets`` ne vide que le ledger d'IP. Le backoff modèle
    # global vit en mémoire et doit être purgé explicitement, sinon le proxy
    # continue à fabriquer des 429 locaux après le clear.
    clear_global = scope in ("model_global", "all") or bool(model and scope != "ledger")
    if clear_global and hasattr(pool, "clear_model_global"):
        cleared_model_global = await asyncio.to_thread(pool.clear_model_global, model)
    return {
        "ok": True,
        "cleared": cleared,
        "cleared_model_global": cleared_model_global,
        "ip": ip,
        "model": model,
        "scope": scope or "default",
    }


@app.post("/api/free/quota/mark")
async def free_quota_mark(request: Request):
    """Enregistre un résultat de probe (429/200) dans le ledger du pool.

    Utilisé par un scanner externe (``scripts/nordvpn_scan.py``) pour que la
    sélection de station du proxy voie les IPs déjà épuisées et leur date de
    reset exacte (``observation + Retry-After``).
    """
    _dash = os.getenv("DASHBOARD_TOKEN", "").strip()
    if _dash:
        provided = request.headers.get("X-Dashboard-Token", "")
        if not provided or not hmac.compare_digest(provided, _dash):
            return JSONResponse(
                status_code=401,
                content={
                    "error": "unauthorized",
                    "message": "Valid X-Dashboard-Token header required (DASHBOARD_TOKEN env).",
                },
            )
    try:
        body = await request.json()
    except Exception:
        body = {}
    ip = str((body or {}).get("ip") or "").strip()
    if not ip:
        return JSONResponse(status_code=400, content={"error": "'ip' requis"})
    model = str((body or {}).get("model") or "").strip() or None
    try:
        status = int((body or {}).get("status") or 0)
    except (TypeError, ValueError):
        status = 0
    try:
        retry_after = float((body or {}).get("retry_after") or 0.0)
    except (TypeError, ValueError):
        retry_after = 0.0
    try:
        station_id = int((body or {}).get("station") or 0)
    except (TypeError, ValueError):
        station_id = 0
    hostname = str((body or {}).get("hostname") or "").strip()
    transport = str((body or {}).get("transport") or "").strip().lower()
    pool = _free_ip_pool
    if pool is None or not hasattr(pool, "_get_ledger"):
        return JSONResponse(status_code=503, content={"error": "free pool unavailable"})
    ledger = pool._get_ledger()
    if ledger is None:
        return JSONResponse(status_code=503, content={"error": "quota ledger unavailable"})
    try:
        ledger.note_result(
            ip,
            model,
            status,
            error_type="FreeUsageLimitError" if status == 429 else "",
            retry_after=retry_after if status == 429 else None,
        )
        reset_at = ledger.reset_at(ip, model)
    except Exception as exc:
        return JSONResponse(status_code=500, content={"error": str(exc)[:200]})
    reset_iso = (
        time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(reset_at))
        if reset_at
        else None
    )
    station_usable = None
    model_usable = None
    if status == 200 and station_id:
        # A proven 200 must also clear the station health/bad-mark, otherwise
        # the pool excludes it forever (the scanner bypasses the pool).
        mgr = None
        try:
            import shared_state as _ss_mark

            mgr = next(
                (
                    m
                    for m in (getattr(_ss_mark, "vpn_managers", None) or [])
                    if int(getattr(m, "_station", -1)) == station_id
                ),
                None,
            )
        except Exception:
            mgr = None
        if mgr is not None:
            # The scanner just proved a real 200 through this tunnel. Do NOT
            # call health_check() here: it can mark/disconnect a tunnel that is
            # actually up, and the scan already has the authoritative answer.
            try:
                mgr._current_ip = ip
                mgr._status = "connected"
                mgr._egress_state = "tunnel_up_full"
                mgr._auth_failed = False
                mgr._desired_connected = True
                # A real 200 disproves every stale repair failure: the old
                # rotation error and the repair/park flags must not keep the
                # station excluded after the tunnel answered.
                mgr._last_rotation_error = None
                mgr._last_rotation_failed_at = None
                mgr._repairing = False
                mgr._parked_until = 0.0
                mgr._last_effective_ok_at = time.monotonic()
                if hostname:
                    # The chain rebound the station to a new hostname; the
                    # manager must know it so the rotation guard and status
                    # reflect the new pin.
                    mgr._pinned_hostname = hostname
                    mgr._current_host = hostname
                if transport in ("wireguard", "openvpn-udp", "openvpn-tcp"):
                    # The chain owns the real bind; keep the manager's status
                    # in sync so dashboard/transport_effective do not lie.
                    try:
                        if transport.startswith("openvpn"):
                            mgr._stack_effective = "openvpn"
                            proto = transport.split("-", 1)[1]
                            mgr._ovpn_protocol = proto
                            mgr._ovpn_protocol_effective = proto
                            mgr._ovpn_endpoint_port_effective = (
                                "443" if proto == "tcp" else "1194"
                            )
                        else:
                            mgr._stack_effective = "wireguard"
                        mgr._transport_effective = transport
                    except Exception:
                        pass
            except Exception:
                pass
            try:
                pool.mark_station_ok(mgr, cause="scan-200", model=model, ip=ip)
            except Exception:
                pass
            try:
                station_usable = bool(pool.station_usable(mgr, model=model))
                model_usable = (
                    bool(pool.model_usable(model, mgr)) if model else station_usable
                )
            except Exception:
                pass
    return {
        "ok": True,
        "ip": ip,
        "model": model,
        "status": status,
        "station": station_id or None,
        "reset_at": reset_at,
        "reset_at_iso": reset_iso,
        "station_usable": station_usable,
        "model_usable": model_usable,
    }


@app.post("/api/free-discovery/refresh")
async def free_discovery_refresh(request: Request):
    """Manual refresh of free discovery (POST /api/free-discovery/refresh).

    Guards (plan hardening):
    - DASHBOARD_TOKEN opt-in via X-Dashboard-Token (constant-time) → 401
    - control_enabled without control_api_key → 403
    - Rate-limit 1/min per IP → 429 with Retry-After
    - Singleflight via app.state._free_discovery_lock
    """
    # DASHBOARD_TOKEN guard (same contract as dashboard/api.py)
    _dash = os.getenv("DASHBOARD_TOKEN", "").strip()
    if _dash:
        provided = request.headers.get("X-Dashboard-Token", "")
        if not provided or not hmac.compare_digest(provided, _dash):
            return JSONResponse(
                status_code=401,
                content={
                    "error": "unauthorized",
                    "message": "Valid X-Dashboard-Token header required (DASHBOARD_TOKEN env).",
                },
            )
    # control_api guard (ip_rotation.control_enabled requires a key)
    _ctrl_enabled = bool(yaml_get("ip_rotation", "control_enabled", False))
    _ctrl_key = str(yaml_get("ip_rotation", "control_api_key", "") or "").strip()
    if _ctrl_enabled and not _ctrl_key:
        return JSONResponse(
            status_code=403,
            content={
                "error": "forbidden",
                "message": "control_enabled requires control_api_key — set ip_rotation.control_api_key",
            },
        )
    # Rate-limit 1/min per IP
    ip = request.client.host if request.client else "unknown"
    _rl = getattr(app.state, "_free_refresh_last_minute", None)
    if _rl is None:
        app.state._free_refresh_last_minute = {}
        _rl = app.state._free_refresh_last_minute
    now_m = time.monotonic()
    last = _rl.get(ip, 0)
    if last and (now_m - last) < 60:
        retry = int(60 - (now_m - last)) + 1
        return JSONResponse(
            status_code=429,
            content={"error": "rate_limited", "retry_after": retry},
            headers={"Retry-After": str(retry)},
        )
    # Singleflight
    lock = getattr(app.state, "_free_discovery_lock", None)
    if lock is None:
        app.state._free_discovery_lock = asyncio.Lock()
        lock = app.state._free_discovery_lock
    async with lock:
        # Re-check rate-limit inside lock (concurrent POSTs)
        now2 = time.monotonic()
        last2 = _rl.get(ip, 0)
        if last2 and (now2 - last2) < 60:
            retry = int(60 - (now2 - last2)) + 1
            return JSONResponse(
                status_code=429,
                content={"error": "rate_limited", "retry_after": retry},
                headers={"Retry-After": str(retry)},
            )
        added = await asyncio.to_thread(_cfg_settings._ensure_free_models_sync)
        _rl[ip] = time.monotonic()
        try:
            from dashboard.events import get_event_manager

            get_event_manager().publish(
                "free_models_updated",
                {
                    "detected": sorted(_cfg_settings.FREE_MODELS),
                    "source": _cfg_settings._FREE_DISCOVERY_STATE.get("source", "none"),
                },
            )
        except Exception:
            pass
    return {
        "refreshed": True,
        "added": int(added or 0),
        "detected": sorted(_cfg_settings.FREE_MODELS),
        "source": _cfg_settings._FREE_DISCOVERY_STATE.get("source", "none"),
    }


def _live_model_entry(model_id: str) -> dict | None:
    try:
        return _cfg_live.get_model_entry(model_id)
    except Exception:
        return None


def _model_effort_levels(model_id: str) -> list | None:
    """Niveaux d'effort réels : catalogue vivant, sinon table de config."""
    try:
        levels = _cfg_live.effort_levels(model_id)
    except Exception:
        levels = None
    if levels is not None:
        try:
            from config.effort_caps import get_effort_order

            order = get_effort_order()
            levels = [str(x).strip().lower() for x in levels if str(x).strip().lower() in order]
        except Exception:
            levels = [str(x).strip().lower() for x in levels]
        return list(levels)
    try:
        from config.reasoning_options import get_allowed_variants

        variants = get_allowed_variants(model_id)
        return list(variants) if variants else None
    except Exception:
        return None


def _effort_capability(model_id: str) -> dict:
    """Objet ``capabilities.effort`` au format Anthropic Models API.

    ``max.supported`` est vrai **seulement** si le catalogue vivant (ou la
    table de repli) liste réellement ``max``. Un modèle plafonné à ``high``
    expose donc ``max: {supported: false}`` — le client sait qu'il ne doit pas
    proposer le cran maximal.
    """
    levels = _model_effort_levels(model_id) or []
    normalized = {"low" if str(x).strip().lower() == "minimal" else str(x).strip().lower() for x in levels}
    out: dict[str, Any] = {"supported": bool(normalized)}
    for level in ("low", "medium", "high", "xhigh", "max"):
        out[level] = {"supported": level in normalized}
    if "minimal" in normalized:
        out["minimal"] = {"supported": True}
    return out


def _thinking_capability(model_id: str, cfg: dict) -> dict:
    live = None
    try:
        live = _cfg_live.thinking_capability(model_id)
    except Exception:
        live = None
    if isinstance(live, dict):
        _raw_types = live.get("types")
        types = _raw_types if isinstance(_raw_types, dict) else {}
        return {
            "supported": bool(live.get("supported")),
            "types": {
                name: {"supported": bool(types.get(name))}
                for name in ("adaptive", "enabled", "disabled", "between_tools")
            },
        }
    caps = cfg.get("capabilities", {}) if isinstance(cfg, dict) else {}
    if not isinstance(caps, dict):
        caps = {}
    reasoning = bool(caps.get("reasoning")) or bool(_model_effort_levels(model_id))
    return {
        "supported": reasoning,
        "types": {
            "adaptive": {"supported": reasoning},
            "enabled": {"supported": reasoning},
            "disabled": {"supported": False},
            "between_tools": {"supported": reasoning},
        },
    }


def _model_capabilities(model_id: str, cfg: dict, entry: dict | None) -> dict:
    _entry_meta = (entry or {}).get("metadata")
    meta = _entry_meta if isinstance(_entry_meta, dict) else {}
    _raw_modalities = meta.get("modalities")
    modalities = _raw_modalities if isinstance(_raw_modalities, dict) else {}
    inputs = [str(x).strip().lower() for x in (modalities.get("input") or [])]
    _proto = str((cfg or {}).get("protocol") or "").lower()
    _ep = str((cfg or {}).get("endpoint") or "")
    # Anthropic Messages et Responses natifs savent porter context_management
    # (le proxy le relaie + ajoute le beta compact) ; Chat/Gemini non.
    _native_ctx = _proto == "anthropic" or "/responses" in _ep
    # [026/FR-010] Capacité `tools` déclarée = comportement réel : outil
    # transmis ou refus explicite, jamais de texte substitut. Source unique :
    # `toolcall` des capabilities internes (famille/config). Jev/SystemOne
    # (décision-only) restent à False.
    try:
        _tools_supported = bool(
            (_cfg_settings.get_model_capabilities(model_id, cfg) or {}).get("toolcall")
        )
    except Exception:
        _tools_supported = False
    cap = {
        "batch": {"supported": False},
        "citations": {"supported": False},
        "code_execution": {"supported": False},
        "context_management": {"supported": bool(_native_ctx)},
        "tools": {"supported": _tools_supported},
        "effort": _effort_capability(model_id),
        "image_input": {"supported": "image" in inputs},
        "pdf_input": {"supported": "pdf" in inputs},
        "server_tools": {
            "supported": False,
            "web_search": {"supported": False},
            "code_execution": {"supported": False},
        },
        "structured_outputs": {"supported": bool(meta.get("structured_output"))},
        "thinking": _thinking_capability(model_id, cfg),
    }
    return cap


def _release_epoch(meta: dict, fallback: int) -> int:
    raw = meta.get("release_date") if isinstance(meta, dict) else None
    if isinstance(raw, str) and raw.strip():
        try:
            dt = datetime.datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.UTC)
            return int(dt.timestamp())
        except Exception:
            pass
    return fallback


def _model_tier_for(model_id: str, cfg: dict | None = None, entry: dict | None = None) -> dict:
    """Verdict Gratuit/Payant, fail-soft : jamais d'échec de ``/v1/models``."""
    try:
        # Un alias de route (``glm-5.1`` → ``glm-5.3-flash-free``) est ce que
        # le handler sert réellement : classer l'alias, pas son endpoint
        # d'origine. Une seule résolution, comme le chemin de requête.
        try:
            _route = _route_for(model_id)
            _route_target = str(_route.get("model") or "").strip() if isinstance(_route, dict) else ""
        except Exception:
            _route_target = ""
        if _route_target and _route_target != model_id:
            return _classify_route_alias(
                model_id,
                _route_target,
                cfg=cfg if cfg is not None else get_model_config(model_id),
                entry=entry if entry is not None else _live_model_entry(model_id),
                target_cfg=get_model_config(_route_target),
                target_entry=_live_model_entry(_route_target),
                free_models=getattr(_cfg_settings, "FREE_MODELS", None),
                free_model_map=FREE_MODEL_MAP,
                policy=_cfg_settings.get_free_substitution_policy(),
            )
        return _classify_model_tier(
            model_id,
            cfg if cfg is not None else get_model_config(model_id),
            entry if entry is not None else _live_model_entry(model_id),
            free_models=getattr(_cfg_settings, "FREE_MODELS", None),
            free_model_map=FREE_MODEL_MAP,
            policy=_cfg_settings.get_free_substitution_policy(),
        )
    except Exception:
        return {
            "tier": "unknown",
            "tier_source": "unknown",
            "route_leg": "unknown",
            "catalog_legs": [],
            "free_first": False,
            "free_target": None,
            "free_mapping": None,
            "free_mapping_active": False,
            "route_mismatch": False,
            "catalog_mismatch": False,
            "route_target": None,
        }


def _probe_result_for(model_id: str, tier: dict | None = None) -> dict | None:
    """Dernier verdict free-leg connu pour un id (ou sa cible réelle)."""
    try:
        state = getattr(_cfg_settings, "_FREE_DISCOVERY_STATE", {}) or {}
        results = (state.get("probe") or {}).get("results") or {}
        effective = str((tier or {}).get("route_target") or model_id)
        row = results.get(effective) or results.get(model_id)
        return dict(row) if isinstance(row, dict) else None
    except Exception:
        return None


def _min_positive(*values):
    """Plus petite valeur entière > 0, ou None."""
    out = None
    for value in values:
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if number > 0:
            out = number if out is None else min(out, number)
    return out


def _effective_model_limits(model_id: str, tier: dict | None, own_limit: dict) -> tuple:
    """(max_input, max_output) réellement servis par le proxy.

    OpenCode officiel utilise `limit.input || limit.context` et `limit.output`
    du modèle. Quand le proxy route free-first, la fenêtre effective est le
    **min** du modèle demandé et de sa cible free : annoncer 1M/128k alors que
    la jambe free sert 200k/32k fausse la décision de compaction du client.
    """
    own_in = own_limit.get("input") or own_limit.get("context")
    own_out = own_limit.get("output")
    try:
        from config.limits import context_limit as _ctx
        from config.limits import output_limit as _out
    except Exception:
        _ctx = _out = None  # type: ignore[assignment]
    if not own_in and callable(_ctx):
        own_in = _ctx(model_id)
    if not own_out and callable(_out):
        own_out = _out(model_id)
    target = str((tier or {}).get("free_target") or "").strip()
    if target and target != model_id and bool((tier or {}).get("free_first")):
        _entry = _live_model_entry(target) or {}
        _meta = _entry.get("metadata") if isinstance(_entry.get("metadata"), dict) else {}
        _limit = (_meta or {}).get("limit") if isinstance((_meta or {}).get("limit"), dict) else {}
        free_in = (_limit or {}).get("input") or (_limit or {}).get("context")  # type: ignore[union-attr]
        free_out = (_limit or {}).get("output")  # type: ignore[union-attr]
        if not free_in and callable(_ctx):
            free_in = _ctx(target)
        if not free_out and callable(_out):
            free_out = _out(target)
        own_in = _min_positive(own_in, free_in)
        own_out = _min_positive(own_out, free_out)
    return own_in, own_out


def _model_api_item(model_id: str, lifecycle: str, now: int) -> dict:
    cfg = get_model_config(model_id)
    entry = _live_model_entry(model_id)
    tier = _model_tier_for(model_id, cfg, entry)
    _raw_meta = (entry or {}).get("metadata")
    meta = _raw_meta if isinstance(_raw_meta, dict) else {}
    endpoint = cfg.get("endpoint", "")
    cb = _circuit_breakers.get(endpoint)
    cb_state = cb.state if cb else "unknown"
    usage = _token_usage.get(model_id, {})
    created = _release_epoch(meta, now)
    release = meta.get("release_date")
    created_at = (
        f"{str(release).strip()}T00:00:00Z"
        if isinstance(release, str) and str(release).strip()
        else datetime.datetime.fromtimestamp(created, datetime.UTC).isoformat()
    )
    _raw_limit = meta.get("limit")
    limit = _raw_limit if isinstance(_raw_limit, dict) else {}
    # `max_input_tokens` = limite d'ENTRÉE réellement servie ; si la route est
    # free-first, on expose le min (modèle demandé, cible free).
    max_input, max_tokens = _effective_model_limits(model_id, tier, limit)
    return {
        "id": model_id,
        "object": "model",
        "type": "model",
        "created": created,
        "created_at": created_at,
        "display_name": meta.get("name") or model_id,
        "owned_by": "opencode",
        "status": cb_state,
        "lifecycle": lifecycle,
        "deprecated_at": None,
        "retires_at": None,
        "line": None,
        "tier": tier["tier"],
        "free": tier["tier"] == "free",
        "max_input_tokens": max_input,
        "max_tokens": max_tokens,
        "capabilities": _model_capabilities(model_id, cfg, entry),
        "reasoning_options": (entry or {}).get("reasoning_options"),
        "proxy": {
            "leg": (entry or {}).get("leg"),
            "protocol": cfg.get("protocol"),
            "source": (entry or {}).get("status") or "config",
            "tier": tier["tier"],
            "tier_source": tier["tier_source"],
            "route_leg": tier["route_leg"],
            "catalog_legs": tier["catalog_legs"],
            "free_first": tier["free_first"],
            "free_target": tier["free_target"],
            "free_mapping": tier["free_mapping"],
            "free_mapping_active": tier["free_mapping_active"],
            "route_mismatch": tier["route_mismatch"],
            "catalog_mismatch": tier["catalog_mismatch"],
            "route_target": tier["route_target"],
            "probe": _probe_result_for(model_id, tier),
        },
        "requests": {
            "input": usage.get("input", 0),
            "output": usage.get("output", 0),
            "cache": usage.get("cache", 0),
            # Phase 2 chantier boot : compteurs à 0 le temps du
            # rattrapage GROUP BY en fond sur grosse DB.
            "stale": bool(_token_counters_stale),
        },
    }


@app.get("/v1/models")
async def list_models(
    request: Request = None,
    limit: int | None = None,
    after_id: str | None = None,
    before_id: str | None = None,
    lifecycle: Annotated[list[str] | None, Query()] = None,
    tier: str | None = None,
    free_first: bool | None = None,
):
    """Liste les modèles **réellement servis**, avec capacités d'effort.

    Compatible OpenAI (``object: list`` / ``data[].object: model``) et
    Anthropic Models API (``type``, ``display_name``, ``capabilities``,
    pagination ``after_id``/``before_id``, filtre ``lifecycle``).

    Le catalogue vivant fait foi : un id retiré n'apparaît plus par défaut.
    ``?lifecycle=deprecated`` permet de le consulter explicitement (le client
    qui l'utilisait reçoit par ailleurs une notice/410 explicite).

    Le drapeau ``requests.stale`` de chaque entrée est construit à partir de
    ``_token_counters_stale`` (voir ``_model_api_item``) et émis sous la forme
    "stale": bool(_token_counters_stale).
    """
    now = int(time.time())
    ready = False
    try:
        ready = _cfg_live.is_ready()
    except Exception:
        ready = False

    requested = {str(x).strip().lower() for x in (lifecycle or ()) if str(x).strip()}
    include_active = not requested or "active" in requested
    include_deprecated = "deprecated" in requested
    include_retired = "retired" in requested

    active_ids: list[str] = []
    deprecated_ids: list[str] = []
    retired_ids: list[str] = []
    if ready:
        try:
            state = _cfg_live.get_state()
            available_map = state.get("available") or {}
            available = set(available_map)
            deprecated = set(state.get("deprecated") or ())
            deprecated.update(
                mid for mid, row in available_map.items() if isinstance(row, dict) and row.get("status") == "deprecated"
            )
            retired = set(state.get("retired") or ())
        except Exception:
            available_map, available, deprecated, retired = {}, set(MODELS), set(), set()
        active_ids = [
            mid
            for mid in list(MODELS)
            if mid in available
            and not _cfg_live.is_removed(mid)
            and str((available_map.get(mid) or {}).get("status") or "active") != "deprecated"
        ]
        deprecated_ids = [mid for mid in sorted(set(MODELS) | deprecated) if mid in deprecated]
        retired_ids = [mid for mid in sorted(set(MODELS) | retired) if mid in retired and mid not in deprecated]
    else:
        active_ids = list(MODELS)

    ids: list[str] = []
    if include_active:
        ids.extend(active_ids)
    if include_deprecated:
        ids.extend(deprecated_ids)
    if include_retired:
        ids.extend(retired_ids)
    # Déduplication + ordre stable, du plus récent au plus ancien (par date de
    # sortie quand le catalogue la connaît).
    seen: set[str] = set()
    unique: list[str] = []
    for mid in ids:
        if mid not in seen:
            seen.add(mid)
            unique.append(mid)
    items = {
        mid: _model_api_item(
            mid, "deprecated" if mid in deprecated_ids else "retired" if mid in retired_ids else "active", now
        )
        for mid in unique
    }
    wanted_tier = str(tier or "").strip().lower()
    if wanted_tier in ("free", "paid"):
        unique = [mid for mid in unique if items[mid].get("tier") == wanted_tier]
    if free_first is not None:
        unique = [mid for mid in unique if bool((items[mid].get("proxy") or {}).get("free_first")) == bool(free_first)]
    counts = _tier_counts([{"tier": items[mid].get("tier"), **(items[mid].get("proxy") or {})} for mid in unique])
    unique.sort(key=lambda mid: (items[mid].get("created") or 0, mid), reverse=True)

    total = len(unique)
    start = 0
    end = total
    if after_id:
        for idx, mid in enumerate(unique):
            if mid == str(after_id):
                start = idx + 1
                break
    if before_id:
        for idx, mid in enumerate(unique):
            if mid == str(before_id):
                end = idx
                break
    page = unique[start:end]
    if limit is not None:
        try:
            lim = max(1, min(1000, int(limit)))
        except (TypeError, ValueError):
            lim = total
        # `before_id` pagine vers l'arrière : on garde la fin de la fenêtre.
        if before_id:
            start = max(start, end - lim)
        else:
            end = min(end, start + lim)
        page = unique[start:end]
    data = [items[mid] for mid in page]
    payload = {
        "object": "list",
        "data": data,
        "first_id": data[0]["id"] if data else None,
        "last_id": data[-1]["id"] if data else None,
        "has_more": bool(start > 0 if before_id else end < total),
        "counts": counts,
        "cache": _response_cache.stats(),
    }
    # [026/US2] Aucun modele demande sur /v1/models : pas de notice cliente
    # par IP (la synthese operateur reste sur l'endpoint dashboard).
    return payload


@app.post("/v1/messages/count_tokens")
async def count_tokens(request: Request):
    try:
        body = _json_loads(await request.body())
    except Exception:
        return _anthropic_error(400, "invalid json")
    tokens = await asyncio.to_thread(_estimate_input_tokens, body)
    return {"input_tokens": tokens}


# [025 T023] Handler /v1/chat/completions extrait vers app/handlers/chat_completions.py.
from app.handlers.chat_completions import chat_completions as _chat_completions_handler  # noqa: E402

chat_completions = app.post("/v1/chat/completions")(_chat_completions_handler)


# [025 T023] Handlers SystemOne + compact extraits vers app/handlers/.
from app.handlers import _runtime as _handler_runtime  # noqa: E402
from app.handlers.responses_compact import responses_compact as _responses_compact_handler  # noqa: E402
from app.handlers.systemone import _systemone_free_via_pool as _systemone_free_via_pool  # noqa: E402
from app.handlers.systemone import systemone as _systemone_handler  # noqa: E402

_handler_runtime.bind_runtime(_handler_runtime.HandlerRuntime(globals()))

systemone = app.post("/v1/systemone")(_systemone_handler)
responses_compact = app.post("/v1/responses/compact")(_responses_compact_handler)






def _responses_chain_refusal(body, endpoint) -> str:
    """Refus explicite d'un chaînage serveur impossible sur une cible stateless.

    `previous_response_id`, `conversation` et `item_reference` demandent au
    serveur de résoudre l'historique. Le proxy ne le stocke pas : les ignorer
    produisait une réponse plausible SANS contexte. Les cibles Responses
    natives les relaient telles quelles ; Chat/Anthropic/Gemini doivent
    recevoir l'historique complet et sont refusées sinon.
    """
    try:
        if "/responses" in str(endpoint or ""):
            return ""
        if not isinstance(body, dict):
            return ""
        chained = bool(body.get("previous_response_id") or body.get("conversation"))
        item_ref = any(
            isinstance(item, dict) and item.get("type") == "item_reference"
            for item in (body.get("input") or [])
        )
        if chained or item_ref:
            return (
                "previous_response_id/conversation/item_reference are not "
                "supported on a stateless target: the proxy cannot resolve "
                "server-side history. Send the full input history instead."
            )
    except Exception:
        return ""
    return ""


# [025 T023] Handler /v1/responses extrait vers app/handlers/responses.py.
from app.handlers.responses import responses as _responses_handler  # noqa: E402

responses = app.post("/v1/responses")(_responses_handler)


class ServerManager:
    """Manages uvicorn server lifecycle for start/stop/restart."""

    #: Attente synchrone du socket dans start(). Au-delà, le démarrage
    #: continue en arrière-plan : le lifespan FastAPI peut dépasser 5 s
    #: (boot complet mesuré ~8,5 s). L'ancien code concluait « FAILED » puis
    #: laissait is_running=False POUR TOUJOURS alors qu'uvicorn écoutait bel
    #: et bien (incident 10/11 : dashboard « le proxy demarre encore » alors
    #: que /health répondait 200).
    _START_WAIT_S = 5.0
    #: Budget de la surveillance de démarrage en arrière-plan.
    _READY_WATCHDOG_S = 300.0

    @staticmethod
    def _dualstack_socket(host, port):
        """Socket d'écoute dual-stack (IPv4 + IPv6) pour un host wildcard.

        Hôte explicite (127.0.0.1, 192.0.2.1…) → None : uvicorn écoute en
        mono-pile comme avant. Hôte wildcard (0.0.0.0 / ::) → socket AF_INET6
        avec IPV6_V6ONLY=0 (accepte IPv4 et IPv6) ; None si IPv6 indisponible
        sur la plateforme (repli mono-pile uvicorn).
        """
        import socket as _socket

        h = str(host or "").strip()
        if h not in ("0.0.0.0", "::", ""):
            return None
        try:
            sock = _socket.socket(_socket.AF_INET6, _socket.SOCK_STREAM)
        except OSError:
            return None
        try:
            sock.setsockopt(_socket.SOL_SOCKET, _socket.SO_REUSEADDR, 1)
            try:
                sock.setsockopt(_socket.IPPROTO_IPV6, _socket.IPV6_V6ONLY, 0)
            except (AttributeError, OSError):
                pass
            sock.bind(("::", int(port), 0, 0))
            sock.listen(128)
            return sock
        except OSError:
            try:
                sock.close()
            except Exception:
                pass
            return None

    def __init__(self, app, host, port):
        self.app = app
        self.host = host
        self.port = port
        self._server = None
        self._thread = None
        self._lock = threading.Lock()
        # Incrémenté à chaque start/stop : tout watchdog de démarrage d'une
        # génération précédente devient inerte (pas de résurrection après
        # stop/restart).
        self._generation = 0
        self.is_running = False

    def start(self):
        from uvicorn import Config, Server

        # [021 T004] Le guard socket recrée le serveur dans le processus au
        # lieu de tuer l'app. Fallback vers le superviseur après 3 échecs.
        try:
            from observability.socket_guard import set_restart_callback

            set_restart_callback(self.restart)
        except Exception:
            pass

        with self._lock:
            if self.is_running:
                _debug(f"  [server] start skipped — already running on {self.host}:{self.port}")
                return True
            # Une tentative précédente est encore en cours de boot (lifespan
            # lent) : ne JAMAIS empiler un second uvicorn sur le même port.
            # On re-surveille simplement celle qui existe déjà.
            if self._server is not None and self._thread is not None and self._thread.is_alive():
                server, thread, generation = self._server, self._thread, self._generation
                _debug(f"  [server] start skipped — boot already in progress on {self.host}:{self.port}")
            else:
                h = RichLogHandler()
                for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
                    lg = logging.getLogger(name)
                    lg.handlers = [h]
                    lg.propagate = False
                # [46] VPN logs were stderr-only (no handler attached) — route
                # them into the same rich log panel as the rest of the app.
                # Append, don't replace: attach_module_logger() at startup put a
                # debug.log FileHandler on these loggers, and replacing handlers
                # + propagate=False made [vpn]/[vpn-watchdog] lines invisible in
                # logs/debug.log exactly during AUTH_FAILED incidents.
                for name in ("vpn_manager", "free_ip_pool", "egress-catalog"):
                    attach_panel_logger(name, h)

                try:
                    import uvloop  # noqa: F401

                    _loop = "uvloop"
                except ImportError:
                    _loop = "asyncio"
                config = Config(
                    self.app,
                    host=self.host,
                    port=self.port,
                    # [Phase 9 plan boot] « prod » = pas de GUI ni de DEBUG : le
                    # access log uvicorn n'apporte rien au dashboard (qui a son
                    # propre historique SQLite + traffic capture) et coûte une
                    # ligne par requête, y compris les SSE de longue durée.
                    log_level="warning" if _PROD_RUNTIME else "info",
                    log_config=None,
                    timeout_keep_alive=15,
                    backlog=4096,
                    limit_concurrency=2000,
                    loop=_loop,
                    http="httptools",
                    ws="none",
                    # [Phase 9] 30 s (au lieu de 5) : les streams SSE en vol ont le
                    # temps de se terminer proprement avant que le serveur ne coupe
                    # (le lifespan cancel déjà ses tâches de fond de son côté).
                    timeout_graceful_shutdown=30,
                    # [Phase 9] garde le flag access log piloté par le niveau :
                    # uvicorn n'active le logger d'accès que si log_level l'inclut.
                    access_log=not _PROD_RUNTIME,
                    # [Phase 9] pas d'en-tête « server: uvicorn » exposé.
                    server_header=not _PROD_RUNTIME,
                )
                self._generation += 1
                generation = self._generation
                # [021 T004/T005] Le socket d'écoute peut être invalidé par un
                # changement réseau (WinError 64). Le guard sort volontairement
                # pour que le superviseur relance en ~2 s.
                try:
                    from observability.socket_guard import (
                        install_server_patch as _install_socket_guard,
                    )

                    _install_socket_guard()
                except Exception:
                    pass
                server = Server(config)
                thread = threading.Thread(
                    target=server.run,
                    daemon=True,
                    name="opencode-uvicorn",
                )
                self._server = server
                self._thread = thread
                thread.start()
        # Attente HORS verrou : un stop() explicite doit pouvoir interrompre
        # un boot lent sans rester bloqué derrière start().
        return self._await_ready(server, thread, generation)

    def _await_ready(self, server, thread, generation) -> bool:
        """Attend le socket _START_WAIT_S, puis bascule en surveillance.

        Ne jamais conclure à l'échec sur un simple dépassement de délai :
        uvicorn met `started=True` seulement APRÈS le lifespan FastAPI, qui
        peut prendre plusieurs dizaines de secondes (bootstrap VPN, DB...).
        """
        deadline = time.monotonic() + self._START_WAIT_S
        while time.monotonic() < deadline:
            if getattr(server, "started", False):
                return self._mark_ready(server, thread, generation)
            if not thread.is_alive():
                # Le thread uvicorn est mort avant d'écouter : échec réel
                # (port occupé, lifespan en erreur...). On le signale sans
                # jamais mentir sur l'état.
                return self._mark_failed(server, thread, generation, "thread exited before listening")
            time.sleep(0.1)
        _debug(
            f"  [server] toujours en démarrage après {self._START_WAIT_S:.0f}s "
            f"sur {self.host}:{self.port} — surveillance en arrière-plan"
        )
        log_boot_phase(f"server still starting after {self._START_WAIT_S:.0f}s (watchdog)")
        self._spawn_ready_watchdog(server, thread, generation)
        return False

    def _mark_ready(self, server, thread, generation) -> bool:
        """Passe is_running à True — uniquement si c'est toujours NOTRE serveur."""
        with self._lock:
            if server is not self._server or generation != self._generation:
                return False
            if not getattr(server, "started", False) or not thread.is_alive():
                return False
            already = self.is_running
            self.is_running = True
        if not already:
            _debug(f"  [server] started on {self.host}:{self.port}")
            log_boot_phase(f"server started (listening {self.host}:{self.port})")
        return True

    def _mark_failed(self, server, thread, generation, reason: str) -> bool:
        """Échec réel : le thread est mort ou le budget de boot est épuisé."""
        with self._lock:
            if server is not self._server or generation != self._generation:
                return False
            self.is_running = False
        _debug(f"  [server] FAILED to listen on {self.host}:{self.port} ({reason})")
        log_boot_phase(f"server FAILED to listen on {self.host}:{self.port} ({reason})")
        return False

    def _spawn_ready_watchdog(self, server, thread, generation) -> None:
        """Surveille en fond un démarrage plus long que _START_WAIT_S."""

        def _watch() -> None:
            deadline = time.monotonic() + self._READY_WATCHDOG_S
            while time.monotonic() < deadline:
                if getattr(server, "started", False):
                    self._mark_ready(server, thread, generation)
                    return
                if not thread.is_alive():
                    self._mark_failed(server, thread, generation, "thread exited before listening")
                    return
                with self._lock:
                    stale = server is not self._server or generation != self._generation
                if stale:
                    return
                time.sleep(0.25)
            self._mark_failed(
                server,
                thread,
                generation,
                f"not listening after {self._READY_WATCHDOG_S:.0f}s",
            )

        threading.Thread(
            target=_watch,
            daemon=True,
            name="opencode-uvicorn-ready",
        ).start()

    def refresh_state(self) -> bool:
        """Réconcilie is_running avec l'état réel (self-heal).

        Appelé par /api/proxy/status et le tray : un boot plus lent que
        _START_WAIT_S ne doit pas laisser le flag bloqué à False alors
        qu'uvicorn écoute. On ne promeut que si `started` est vrai (jamais
        sur une simple sonde de port : un autre processus pourrait écouter).
        """
        server = self._server
        thread = self._thread
        if server is None or thread is None:
            if self.is_running:
                with self._lock:
                    if self._server is server and self._thread is thread:
                        self.is_running = False
            return False
        if not thread.is_alive():
            with self._lock:
                if self._server is server:
                    self.is_running = False
            return False
        if self.is_running:
            return True
        if not getattr(server, "started", False):
            return False
        return self._mark_ready(server, thread, self._generation)

    def is_listening(self, timeout=0.3) -> bool:
        """True si le port TCP accepte une connexion (sonde locale)."""
        host = (self.host or "").strip()
        if host in ("", "0.0.0.0", "*"):
            host = "127.0.0.1"
        elif host == "::":
            host = "::1"
        try:
            with socket.create_connection((host, int(self.port)), timeout=timeout):
                return True
        except (OSError, ValueError):
            return False

    def stop(self, timeout=10):
        """Graceful stop: signal uvicorn to stop, then wait for in-flight requests."""
        with self._lock:
            server = self._server
            thread = self._thread
            if server is None and not self.is_running:
                _debug("  [server] stop skipped — not running")
                return
            if not self.is_running:
                # Boot encore en cours : on signale quand même l'arrêt, sinon
                # le serveur finirait par écouter après un clic « Arrêter ».
                _debug(f"  [server] stop requested during startup on {self.host}:{self.port}")
            _debug(f"  [server] stopping on {self.host}:{self.port}...")
            # Invalide tout watchdog de démarrage : plus personne ne doit
            # repasser is_running à True après un stop explicite.
            self._generation += 1
            self.is_running = False
            self._server = None
            self._thread = None
            if server is not None:
                server.should_exit = True
        if thread is not None and thread.is_alive():
            if thread is threading.current_thread():
                # [fix ticket P1 incident 25/08] appel DEPUIS le thread serveur
                # lui-même (handler HTTP sur la boucle) : join(current_thread)
                # lèverait RuntimeError et tuerait restart() avant start()
                # (« shutdown OK, startup jamais relancé »). On signale
                # seulement — le should_exit ci-dessus termine le serveur seul.
                _debug("  [server] stop() depuis le thread serveur : join ignoré")
            else:
                thread.join(timeout=timeout)
        _debug("  [server] stopped")

    def restart(self, port=None, host=None):
        """Hot-restart: graceful stop + update host/port + start."""
        _debug(f"  [server] restart requested: host={host} port={port}")
        self.stop()
        if host is not None:
            self.host = host
        if port is not None:
            self.port = int(port)
        self.start()
        _debug(f"  [server] restarted on {self.host}:{self.port}")

    def full_restart(self):
        """Full process restart — re-executes Python to reload all code.

        Uses os.execv() to replace the current process in-place,
        avoiding zombie child processes from subprocess.Popen + os._exit.
        """
        import sys

        _log("Full restart: replacing process...")
        # Flush all output before exec. En mode pythonw (GUI Windows),
        # sys.stdout/sys.stderr peuvent être None : l'ancien flush() nu levait
        # AttributeError dans le thread de restart, qui mourait silencieusement
        # et le processus restait sur l'ancien code.
        for stream in (sys.stdout, sys.stderr):
            try:
                if stream is not None:
                    stream.flush()
            except Exception:
                pass
        # pythonw sibling sur Windows : execv remplace l'image courante ;
        # si le service tournait sous python.exe console, jamais de fenêtre
        # pythonw. argv[0] suit le nouvel exécutable.
        from core.process import python_executable as _py_hidden

        _exe = _py_hidden()
        os.execv(_exe, [_exe] + list(sys.argv[1:]))


# ── Mono-instance lock [CRITIC(7)] ────────────────────────────────────
# [Phase 8 refonte] Implémentation extraite vers ops/lock.py (pur, DI :
# log_fn/debug_fn injectés au site d'appel __main__ ci-dessous).
# ALIAS nu (pas de wrapper) : `inspect.getsource(oc._acquire_instance_lock)`
# doit contenir le message FATAL figé (contrat test_phase0_contracts.py).
from ops.lock import acquire_instance_lock as _acquire_instance_lock  # noqa: E402


# [A11] Parse du corps amont hors boucle. [P0 2026-11-20] T001 — definition
# placee AVANT le bloc `__main__` : en execution `python opencode.py`, le bloc
# demarre le serveur et la definition situee apres n'est jamais atteinte, d'ou
# `NameError` sur `/v1/responses` non-stream (502 mesures). La placer juste
# avant `async def responses` la mettrait entre le decorateur et sa fonction ;
# la position ici, au niveau module, est sûre.
async def _resp_json_hors_boucle(resp):
    """[A11] Parse le corps amont **hors de la boucle d'evenements**.

    Le corps concerne peut etre tout un flux SSE accumule : le parse synchrone gelait la
    boucle proportionnellement a sa taille (un harnais ASGI a ete fige par cet appel).
    `asyncio.to_thread` deplace le parse dans un thread de travail ; le resultat et les
    exceptions sont identiques, seul le gel disparait.

    Le comportement content-type non JSON -> {} est preserve a l'identique.
    """
    if not resp.headers.get("content-type", "").startswith("application/json"):
        return {}
    return await asyncio.to_thread(resp.json)


if __name__ == "__main__":
    import argparse
    import signal
    import sys
    import traceback as _traceback

    # [Console Windows] La console hérite souvent de cp1252 : tout print d'un
    # contenu modèle (emoji, ✓, →, CJK) levait UnicodeEncodeError 'charmap'.
    # Convention repo (scripts/*) : stdout/stderr en UTF-8 avec replace.
    try:
        _reconf_out = getattr(sys.stdout, "reconfigure", None)
        if callable(_reconf_out):
            _reconf_out(encoding="utf-8", errors="replace")
        _reconf_err = getattr(sys.stderr, "reconfigure", None)
        if callable(_reconf_err):
            _reconf_err(encoding="utf-8", errors="replace")
    except Exception:
        pass

    parser = argparse.ArgumentParser(description="OpenCode Proxy")
    parser.add_argument("--no-gui", action="store_true", help="Force terminal mode (no system tray)")
    parser.add_argument("--gui", action="store_true", help="(default, no-op for backward compat)")
    parser.add_argument("--port", type=int, default=None, help=f"API port (default: {PORT})")
    # [Phase 6 plan boot] modes dégradés explicites pour le debug : le proxy
    # démarre sans tenter Docker ni la flotte VPN. Les routes dépendantes
    # répondent alors leur erreur habituelle (« no usable VPN station »).
    parser.add_argument(
        "--no-docker",
        action="store_true",
        help="Ne jamais sonder/lancer Docker au boot (debug boot)",
    )
    parser.add_argument("--no-vpn", action="store_true", help="Ne pas booter la flotte VPN (proxy direct only)")
    parser.add_argument(
        "--ready-timeout",
        type=float,
        default=0.0,
        metavar="SEC",
        help="Budget d'attente des gates de fond au boot (0 = illimité, défaut)",
    )
    _cli_args = parser.parse_args()
    if _cli_args.port is not None:
        PORT = _cli_args.port
    BOOT_OPTS["no_docker"] = bool(_cli_args.no_docker)
    BOOT_OPTS["no_vpn"] = bool(_cli_args.no_vpn)
    BOOT_OPTS["ready_timeout"] = float(_cli_args.ready_timeout or 0.0)

    # [Phase 9] --no-gui = runtime « prod » (pas de tray, pas de rich, access
    # log uvicorn inutile) → log level warning + access log coupé.
    _PROD_RUNTIME = bool(_cli_args.no_gui)

    _acquire_instance_lock(
        # [v10 incident 25/08] chemin ANCRÉ au projet : un chemin relatif
        # dépendait du CWD du lanceur — deux lancements depuis des CWD
        # différents créaient deux locks distincts et deux instances vives.
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", f"opencode-{PORT}.lock"),
        # [V8.6] host/port pour que le message FATAL dise si le détenteur du
        # verrou sert encore quelque chose, ou n'est qu'un zombie.
        host=HOST,
        port=PORT,
        # [Phase 8] DI explicite (ops/lock.py pur).
        log_fn=_log,
        debug_fn=_debug,
    )

    # GUI by default (system tray + dashboard window); --no-gui forces terminal mode.
    use_gui = not _cli_args.no_gui

    mgr = ServerManager(app, HOST, PORT)
    _server_manager = mgr

    # Signal handler for clean shutdown on SIGINT/SIGTERM
    def _shutdown_handler(signum, frame):
        _log(f"Signal {signum} received, shutting down...")
        try:
            mgr.stop()
        except Exception:
            pass
        _db_flush()
        sys.exit(0)

    signal.signal(signal.SIGINT, _shutdown_handler)
    try:
        signal.signal(signal.SIGTERM, _shutdown_handler)
    except (OSError, AttributeError):
        pass  # SIGTERM not available on Windows

    # ── [Phase 7 plan boot] GUI d'abord, serveur en fond ──────────────
    # Historique : mgr.start() bloquait ici (attente du socket, jusqu'à 5 s)
    # AVANT que le tray ne soit créé → tray invisible pendant tout le boot.
    # Désormais, en mode GUI, le tray part tout de suite (icône rouge
    # « demarrage... ») et le serveur monte dans un thread de fond ; l'icône
    # passe au vert seule dès que le socket écoute (TrayApp._state_poll_loop).
    # En mode terminal (--no-gui), l'ordre historique est conservé : aucun
    # tray à afficher, on veut le log de boot synchrone.
    if use_gui:
        try:
            from gui import run_gui
        except ImportError:
            # GUI is the default — fall back to terminal mode instead of exiting.
            print("GUI dependencies not installed (pystray Pillow pywebview). Falling back to terminal mode.")
            print("Install with: pip install pystray Pillow pywebview  (or use --no-gui to skip this check)")
            use_gui = False

    if use_gui:

        def _start_server_bg():
            try:
                ready = mgr.start()
                if ready:
                    log_boot_phase("server listen confirmed (__main__, bg)")
                else:
                    # Lifespan plus long que le délai synchrone : le watchdog
                    # de ServerManager logguera le vrai passage à l'écoute.
                    log_boot_phase("server readiness handed to watchdog (__main__, bg)")
                _log(f"API: http://localhost:{PORT}")
            except Exception as _e_start:
                _log(f"FATAL: server start failed: {type(_e_start).__name__}: {_e_start}")
                _debug(f"  [FATAL] traceback:\n{_traceback.format_exc()}")

        threading.Thread(target=_start_server_bg, name="server-start", daemon=True).start()
        log_boot_phase("tray first (server starting in bg)")
        run_gui(mgr, HOST, PORT)
    else:
        mgr.start()
        log_boot_phase("server listen confirmed (__main__)")
        _log(f"API: http://localhost:{PORT}")
        try:
            run_terminal_loop(ROUTES, _token_usage, _token_lock)
        except KeyboardInterrupt:
            _log("Interrupted by user (Ctrl+C)")
        except Exception as e:
            _log(f"FATAL: terminal loop crashed: {type(e).__name__}: {e}")
            _debug(f"  [FATAL] traceback:\n{_traceback.format_exc()}")
        finally:
            _debug("  [main] cleaning up after terminal loop exit...")
            try:
                mgr.stop()
            except Exception:
                pass
            _db_flush()
