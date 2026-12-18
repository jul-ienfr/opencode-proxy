"""
Free IP pool for rotating IP addresses on free model requests.

Each VPN session gives a fresh IP = fresh free model quota.
Routes free requests through the compose-managed gluetun tunnel (SOCKS5).

Multi-station ("double embrayage"): when the resolved ip_rotation
station count (resolved_station_count — station_count (1-10), legacy
`dual_station: true` ⇒ 2, absent ⇒ 1) is >= 2, N gluetun stations run
in parallel (stations 1..N) like a dual-clutch gearbox — one gear
always engaged. A request lands on the best available station; as soon
as a station is bad (recent 429), at quota, or its tunnel is down, the
NEXT best takes over immediately while the bad one rotates in the
background. A good IP is always available, so free quota is always
spent on a fresh (model, IP) cooldown key. The active set is
hot-swappable with set_stations (GUI 1-10 dropdown, no proxy restart),
the worker is never cancelled. The 429 rotation behavior itself is
unchanged ([0]/[42]): rotate in background + paid fallback, with the
strict-free GUI option refusing to pay when every station is
exhausted.

[Phase 6 refonte — chantier 1] Domicile CANONIQUE (déplacement pur depuis
``free_ip_pool.py`` — contenu identique à l'octet près, seul cet en-tête
change ; zéro ``global`` dans ce module : tout l'état vit dans les
instances, donc le shim partage tout sans divergence). ``free_ip_pool.py``
reste un shim de re-export jusqu'à la Phase 9 ; le nouveau code importe
``free.pool``. ``vpn_manager`` déplacé au chantier 3 (``vpn.manager``) :
les imports ci-dessous suivent le domicile canonique.

[quota-ledger 2026-11-01] Le quota **serveur** free est un bucket
``(IP, jour UTC)``, partagé par les modèles « default » (cf.
``free/quota_ledger.py``). Le lease ``(modèle, IP)`` de ``free.ip_quota``
reste la couche qualité/headroom estimé ; le ledger est la couche
autoritaire « cette IP a-t-elle déjà été 429 aujourd'hui ? ».
"""

import asyncio
import itertools
import json
import logging
import os
import random
import subprocess
import sys
import threading
import time
import urllib.parse
import weakref
from collections import deque
from contextlib import asynccontextmanager
from typing import Any, cast

from core.testing import under_test
from free.adaptive_weights import adaptive_weights as compute_adaptive_weights
from free.adaptive_weights import parse_config as parse_adaptive_config
from free.auto_egress import SmoothWeightedRoundRobin, normalize_weights
from free.best_ip import BestIpSelector
from free.egress_provider import block_for_egress, family_for_egress
from free.ip_quota import IpQuotaRegistry, QuotaProfile
from free.quota_ledger import QuotaLedger, bucket_for, is_free_usage_error, quota_block
from free.reliability_canary import CanaryConfig, CanaryRouter
from free.rotation_planner import RotationPlanner
from free.station_evidence import get as _get_client_evidence
from free.station_health import StationHealthRegistry, station_contract
from station_repair import RepairPolicy
from vpn.manager import RotationFailed, VPNManager, VPNState

from .accounting import egress_endpoint_counts as _egress_endpoint_counts
from .accounting import endpoint_request_counts as _endpoint_request_counts
from .accounting import provider_request_counts as _provider_request_counts
from .config import clamp_seconds as _clamp_seconds
from .public_pool import public_subnet as public_subnet
from .public_pool import select_public_rows as select_public_rows
from .quota import apply_quota_config as _apply_quota_config
from .quota import ledger_ip as ledger_ip
from .rotation import FROZEN as _ROTATION_FROZEN
from .rotation import rotation_block_reason as rotation_block_reason
from .selection import dedupe_by_ip as dedupe_by_ip
from .selection import degraded_rank as degraded_rank
from .selection import egress_rank as egress_rank
from .selection import prefer_healthy as _prefer_healthy_impl
from .selection import quality_stats as _quality_stats_impl
from .selection import selection_latency as _selection_latency_impl
from .selection import station_id as _station_id_impl
from .warm_pool import consume_warm_pool_entry as consume_warm_pool_entry

_egress_rank = egress_rank

_PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_PACKAGE_DIR))

# The stale-egress window must exceed the watchdog cadence (20 s in config)
# and its worst-case tick delay. A 60 s window produced false
# "egress-stale" rotations on idle but healthy stations.
_MIN_EFFECTIVE_AGE_S = 180.0


class ModelSlotTimeout(RuntimeError):
    """Admission refusée : aucune place (modèle, station) libre à temps.

    [P0 admission fail-closed 2026-11-10] Historiquement ``acquire_model_slot``
    rendait ``None`` après ``model_slot_wait_s`` et l'appelant continuait
    (fail-open) : sous rafale, 160 flux partaient sur deux IP et les 429
    arrivaient plus vite que la rotation. Le pool refuse maintenant la
    tentative et le call-site rend un 429/503 + ``Retry-After`` au client.
    """

    def __init__(self, model: str, station: Any, wait_s: float, retry_after_s: float = 2.0):
        self.model = str(model or "")
        try:
            self.station = int(getattr(station, "_station", 0) or 0)
        except (TypeError, ValueError):
            self.station = 0
        self.wait_s = float(wait_s or 0.0)
        self.retry_after_s = max(1.0, float(retry_after_s or 1.0))
        super().__init__(
            "model slot saturated for "
            f"{self.model!r} on station {self.station} after {self.wait_s:.1f}s"
        )


# The supervisor logs a heartbeat at least every 60 s. A live PID whose log
# went silent for longer is a wedged loop: the pool must take ownership of the
# rebind instead of waiting on a supervisor that no longer repairs anything.
_SUPERVISOR_HEARTBEAT_STALE_S = 180.0


def _supervisor_pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        r = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=0x08000000,
        )
        return str(pid) in (r.stdout or "")
    os.kill(pid, 0)
    return True


def _fresh_chain_supervisor_alive() -> bool:
    """True when the supervisor is alive and its heartbeat log is fresh.

    The pool skips quota rotation on a compose-pinned station because the
    fresh-chain supervisor owns the hostname rebind. If that supervisor is
    dead or wedged (PID alive, heartbeat silent), skipping leaves the station
    pinned to an exhausted IP — the exact 0/6 failure. The pool must then take
    ownership of the rebind.
    """
    try:
        lock = os.path.join(
            _ROOT,
            "logs",
            "fresh_chain_supervisor.lock",
        )
        if not os.path.exists(lock):
            return False
        with open(lock, encoding="utf-8") as fh:
            data = json.load(fh)
        pid = int(data.get("pid") or 0)
        if pid <= 0 or not _supervisor_pid_running(pid):
            return False
        log_path = os.path.join(_ROOT, "logs", "fresh_chain_supervisor.log")
        age = time.time() - os.path.getmtime(log_path)
        return age <= _SUPERVISOR_HEARTBEAT_STALE_S
    except Exception:
        return False


# [anti-loop watchdog] Un superviseur « vivant » mais improductif (même IP
# bloquée re-claimée en boucle, aucun changement d'identité) ne doit pas
# garder le monopole de la rotation indéfiniment : passé ce délai sans
# changement d'IP sur la station, le pool reprend la main malgré la
# délégation. Borne simple, mesurée en temps monotonique par station/IP.
_SUPERVISOR_STALL_S = 600.0


def _supervisor_stalled(station) -> bool:
    """True if this station kept the same blocked IP beyond the stall bound.

    Tracking lives on the pool instance (``_supervisor_watch``) when
    available; the module-level helper only reads/writes plain attributes
    on the station object so it stays usable from duck-typed doubles.
    Fail-soft: any error -> False (delegation continues).
    """
    try:
        ip = str(getattr(station, "current_ip", "") or "").strip()
        if not ip:
            return False
        now = time.monotonic()
        watch = getattr(station, "_supervisor_watch", None)
        if not isinstance(watch, dict):
            watch = {"ip": ip, "since": now}
            try:
                station._supervisor_watch = watch  # type: ignore[attr-defined]
            except Exception:
                return False
        if watch.get("ip") != ip:
            watch["ip"] = ip
            watch["since"] = now
            return False
        since = float(watch.get("since") or now)
        return (now - since) >= _SUPERVISOR_STALL_S
    except Exception:
        return False


def _fresh_chain_supervisor_paused() -> bool:
    """True while the supervisor holds the account-wide AUTH pause."""

    try:
        path = os.path.join(_ROOT, "logs", "auth_global_pause.json")
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return float(data.get("until") or 0.0) > time.time()
    except Exception:
        return False


def _station_is_up(station) -> bool:
    """[graceful-aurora] Routable = connected + degraded (duck-typé : les
    stubs de test et Socks5Endpoint exposent ``status`` en string)."""
    try:
        return VPNState.is_up(str(getattr(station, "status", "disconnected") or "disconnected"))
    except Exception:
        return False


#: [T318 / 023 US1] Cache court des IPs prouvées 200 servables (réserve client
#: ∪ état ``proven``/``serving`` de ``free.ip_state``). 2 s : éviter un scan à
#: chaque appel de sélection sans servir une preuve périmée.
_PROVEN_RESERVE_CACHE: tuple[float, frozenset[str]] | None = None
_PROVEN_RESERVE_TTL_S = 2.0



def _proven_reserve_ips(*, now: float | None = None) -> set[str]:
    """[T318 / 023 US1] IPs prouvées 200 servables.

    Union de la réserve client (``client_reserve.reserved_ips()``) et des IP
    ``proven``/``serving`` de la machine à états (``free.ip_state``). Le repli
    ``ip_state`` couvre le cas « table ``client_reserve`` vide mais preuve 200
    persistée » (redémarrage, purge). Cache 2 s ; fail-soft (ensemble partiel).
    """
    global _PROVEN_RESERVE_CACHE
    ts = time.time() if now is None else now
    cached = _PROVEN_RESERVE_CACHE
    if cached is not None:
        try:
            expires, ips = cached
            if ts < float(expires):
                return set(ips)
        except Exception:
            pass
    ips: set[str] = set()
    try:
        from free.client_reserve import reserved_ips

        ips.update(str(ip) for ip in reserved_ips() if ip)
    except Exception:
        pass
    try:
        from free import ip_state as _ip_state_mod

        for state in _ip_state_mod.store().list():
            if str(getattr(state, "state", "")) in ("proven", "serving"):
                ip = str(getattr(state, "ip", "") or "")
                if ip:
                    ips.add(ip)
    except Exception:
        pass
    _PROVEN_RESERVE_CACHE = (ts + _PROVEN_RESERVE_TTL_S, frozenset(ips))
    return set(ips)


def reserve_health(*, now: float | None = None) -> dict:
    """[024 T318] Santé de la réserve prouvée : ``count`` vs ``min``/``target``.

    Alimente l'observabilité (`client_reserve_proven`, `client_reserve_below_min`).
    ``min``/``target`` viennent de ``free.reserve_settings``. Fail-soft : rend un
    compte (éventuellement partiel), jamais une exception.
    """
    try:
        from free.reserve_settings import get_int

        _min = int(get_int("min", 2))
        _target = int(get_int("target", 6))
    except Exception:
        _min, _target = 2, 6
    count = len(_proven_reserve_ips(now=now))
    return {
        "count": count,
        "min": _min,
        "target": _target,
        "below_min": count < _min,
    }


def _reserve_allows(ip: str) -> bool:
    """[022 T004] Le pool client ne sert que la réserve quand elle existe.

    Fonction pure pour être testable sans VPNManager : elle ne décide que de
    l'appartenance à la réserve, pas de l'état du tunnel.
    """

    try:
        from free.client_reserve import enabled, reserved_ips

        if not enabled():
            return True
        reserved = reserved_ips()
    except Exception:
        return True
    # [T008] Réserve vide ⇒ les fallbacks reprennent la main (tout est
    # autorisé). ``_proven_reserve_ips`` reste le lecteur de preuve utilisé par
    # la surveillance de réserve (T318), jamais une porte de sélection ici.
    return not reserved or str(ip or "") in reserved


def _best_station_excluding_impl(pool, station, forced_pool, selector=None, model=None):
    """Sélection « autre station » : score si activé, sinon ordre legacy."""
    _ordered = sorted(
        (st for st in pool._stations if st is not station),
        key=lambda s: (_egress_rank(s), pool._degraded_rank(s), s._station),
    )
    for exclude_approaching in (True, False):
        usable = [
            st
            for st in _ordered
            if pool._station_usable(
                st, exclude_approaching=exclude_approaching, forced_pool=forced_pool, model=model
            )
        ]
        if usable:
            if selector is not None and selector.enabled:
                ranked = selector.rank(pool._prefer_healthy(usable))
                if ranked:
                    return ranked[0]
            return usable[0]
    # [audit watchdog 2026-10-30] Dernier recours : breaker superviseur ouvert
    # ne doit pas rendre zéro candidat.
    usable = [
        st
        for st in _ordered
        if pool._station_usable(
            st,
            exclude_approaching=False,
            forced_pool=forced_pool,
            ignore_latency_cool=True,
            ignore_supervisor_breaker=True,
            model=model,
        )
    ]
    if usable:
        if selector is not None and selector.enabled:
            ranked = selector.rank(pool._prefer_healthy(usable))
            if ranked:
                return ranked[0]
        return usable[0]
    return None


def _best_station_excluding_many_impl(pool, excluded, forced_pool, selector=None, model=None):
    """Sélection « pas dans excluded » : score si activé, sinon legacy."""
    _ordered = sorted(
        (st for st in pool._stations if st not in excluded),
        key=lambda s: (_egress_rank(s), pool._degraded_rank(s), s._station),
    )
    for exclude_approaching in (True, False):
        usable = [
            st
            for st in _ordered
            if pool._station_usable(
                st, exclude_approaching=exclude_approaching, forced_pool=forced_pool, model=model
            )
        ]
        if usable:
            if selector is not None and selector.enabled:
                ranked = selector.rank(pool._prefer_healthy(usable))
                if ranked:
                    return ranked[0]
            return usable[0]
    # [audit watchdog 2026-10-30] Même dernier recours pour la sélection
    # « pas dans excluded ».
    usable = [
        st
        for st in _ordered
        if pool._station_usable(
            st,
            exclude_approaching=False,
            forced_pool=forced_pool,
            ignore_latency_cool=True,
            ignore_supervisor_breaker=True,
            model=model,
        )
    ]
    if usable:
        if selector is not None and selector.enabled:
            ranked = selector.rank(pool._prefer_healthy(usable))
            if ranked:
                return ranked[0]
        return usable[0]
    return None


try:
    from config.settings import yaml_get as _yaml_get
except Exception:

    def _yaml_get(section: str, key: str = None, default=None) -> Any:  # noqa: UP045 — signature miroir de config.settings.yaml_get exigée par mypy (conditional def)
        return default


logger = logging.getLogger("free.pool")


class Socks5Endpoint:
    """[Axe 3.1] One static SOCKS5 proxy, duck-typed to look like a VPNManager
    station to the pool's request/selection machinery.

    Lives OUTSIDE ``_stations``: its ``_station`` is a negative id
    (``-1 - index``) so it can never collide with docker stations 1..10, and
    ``_launch_rotation``'s ``_station_ids`` guard rejects it — a static proxy
    has no docker container to rotate. ``status`` is "connected" by
    definition (the URL is reachable until the request path says otherwise);
    ``current_ip``/``current_server`` stay None until the request path has
    actually been served through it. ``note_free_request`` and
    ``arm_egress_watchdog`` are no-ops (no docker activity, no watchdog to
    arm — the pool's bad-mark handles a dead proxy).
    """

    def __init__(
        self,
        host,
        port,
        username=None,
        password=None,
        enabled=True,
        index=0,
        label=None,
        ipv6=False,
        egress_ip=None,
        managed=False,
        container=None,
        image=None,
        block=None,
        provider=None,
        transport_url=None,
    ):
        self.host = str(host)
        self.port = int(port)
        self.username = username
        self.password = password
        self.enabled = bool(enabled)
        # [2026-11-06] Deux endpoints peuvent partager host:port et ne
        # différer que par la famille d'egress (WARP IPv4 vs IPv6 forcé).
        # `label` donne un pid distinct pour le state/ledger ; sans label on
        # garde l'ancien pid host:port.
        self.label = str(label or "").strip()
        self.ipv6 = bool(ipv6)
        self.egress_ip: str | None = str(egress_ip or "").strip() or None
        self.managed = bool(managed)
        self.container = str(container or "").strip() or None
        self.image = str(image or "").strip() or None
        self.block = str(block or "").strip() or None
        # [feature 007] Provider logique : WARP par défaut pour un endpoint
        # managé, `static` pour un proxy configuré à la main.
        self.provider = str(provider or ("warp" if self.managed else "static")).strip().lower()
        # [public-proxies] URL locale du worker isolé. Le processus principal
        # ne parle qu'à 127.0.0.1 ; le worker relaie vers le proxy public.
        self.transport_url = str(transport_url or "").strip() or None
        self.block_key = self.block or block_for_egress(self.egress_ip)
        self.quota_axis = family_for_egress(self.egress_ip) or ("ipv6" if self.ipv6 else "ipv4")
        self.reset_at = 0.0
        self._station = -1 - int(index)  # negative — never a docker station
        self.pid = self.label or f"{self.host}:{self.port}"
        self._quota_per_ip = 0  # filled by set_socks5_proxies / update_config
        self.status = "connected"
        # [audit-2026-10-24 Phase3] identité stable PAR PROXY (avant : None →
        # vault singleton 'direct' partagé entre tous les proxies statiques +
        # impersonation chrome131 partagée). Le pid sert d'IP logique.
        self.current_ip = self.egress_ip or f"socks5:{self.pid}"
        self.current_server = {
            "name": f"socks5:{self.pid}",
            "static": True,
            "ipv6": self.ipv6,
        }
        self.current_identity = {"impersonate": "chrome131", "per_proxy": True}
        # Un egress configuré n'a pas besoin de sonde ; sinon on tentera UNE
        # fois refresh_egress (forcé IPv6) pour keyer le ledger sur le /64.
        self._egress_probe_attempted = bool(self.egress_ip)

    @property
    def has_password(self) -> bool:
        return bool(self.password)

    @property
    def socks5_url(self) -> str:
        """socks5://[user:pass@]host:port — auth URL-escaped."""
        if self.transport_url:
            return self.transport_url
        if self.username or self.password:
            user = urllib.parse.quote(self.username or "", safe="")
            pwd = urllib.parse.quote(self.password or "", safe="")
            auth = f"{user}:{pwd}@"
        else:
            auth = ""
        return f"socks5://{auth}{self.host}:{self.port}"

    def note_free_request(self) -> None:
        pass  # nothing to account for on a static proxy

    def arm_egress_watchdog(self) -> None:
        pass  # no docker watchdog — the pool bad-mark owns recovery

    def refresh_egress(self, timeout: float = 6.0) -> str:
        """Resolve the real egress IP behind this SOCKS5 proxy.

        The quota ledger and the distinct-IP guard must key on the IP the
        upstream sees, not on the logical ``socks5:host:port`` id. Best-effort:
        an unreachable proxy returns "" and the pool bad-marks it on the first
        failed request.
        """
        try:
            from free.egress_probe import resolve_egress

            ip = resolve_egress(
                proxy_url=self.socks5_url,
                ipv6=bool(self.ipv6),
                timeout_s=float(timeout),
            ) or ""
        except Exception:
            return ""
        if ip:
            self.egress_ip = ip
            self.current_ip = ip
            self.current_server = {
                "name": f"socks5:{self.pid}",
                "static": True,
                "ipv6": self.ipv6,
                "egress_ip": ip,
            }
        return ip

    def get_status(self) -> dict:
        return {
            "provider": self.provider,
            "slot_id": self._station,
            "generation": 0,
            "state": "connected" if self.enabled else "disabled",
            "client_usable": bool(self.enabled and self.egress_ip),
            "egress_ip": self.egress_ip,
            "block": self.block_key or self.block,
            "quota_state": "unknown",
            "reset_at": self.reset_at,
            "last_evidence": None,
            "reason": None,
            "next_action": "none",
            "provider_details": {
                "container": self.container,
                "managed": self.managed,
                "ipv6": self.ipv6,
                "label": self.label,
                "transport": "worker" if self.transport_url else "direct",
            },
            "pid": self.pid,
            "host": self.host,
            "port": self.port,
            "enabled": self.enabled,
            "has_password": self.has_password,
            "quota_per_ip": self._quota_per_ip,
            "label": self.label,
            "ipv6": self.ipv6,
        }


class HttpsProxyEndpoint(Socks5Endpoint):
    """Static HTTPS CONNECT proxy (NordVPN ``:89``), duck-typed as a station.

    The NordVPN proxy certificate does not match the server hostname or its
    IP (verified 2026-11-01), so the request path must disable *proxy* TLS
    verification (``CurlOpt.PROXY_SSL_VERIFYPEER`` / ``VERIFYHOST``) or pin a
    CA. It has no container and no rotation: the pool bad-mark owns recovery.
    """

    scheme = "https"
    proxy_tls_verify = False

    def __init__(self, host, port, username=None, password=None, enabled=True, index=0, **kwargs):
        super().__init__(
            host,
            port,
            username=username,
            password=password,
            enabled=enabled,
            index=index,
            **kwargs,
        )
        self.current_ip = self.egress_ip or f"https:{self.pid}"
        self.current_server = {
            "name": f"https:{self.pid}",
            "static": True,
            "tls": True,
            "ipv6": self.ipv6,
        }

    def refresh_egress(self, timeout: float = 6.0) -> str:
        """Resolve the real egress IP behind the proxy (best-effort).

        The ledger and distinct-IP guard need the actual IP, not the logical
        ``https:host:port`` id. Called once, off the event loop, before the
        first fallback request.
        """
        try:
            from curl_cffi import requests as curl_requests
            from curl_cffi.const import CurlOpt

            proxy = self.socks5_url
            response = curl_requests.get(
                "https://api.ipify.org",
                proxies={"http": proxy, "https": proxy},
                timeout=float(timeout),
                curl_options={
                    CurlOpt.PROXY_SSL_VERIFYPEER: 0,
                    CurlOpt.PROXY_SSL_VERIFYHOST: 0,
                },
            )
            ip = str(getattr(response, "text", "") or "").strip()
        except Exception:
            return ""
        if ip:
            self.egress_ip = ip
            self.current_ip = ip
            self.current_server = {
                "name": f"https:{self.host}:{self.port}",
                "static": True,
                "tls": True,
                "egress_ip": ip,
            }
        return ip

    @property
    def socks5_url(self) -> str:
        """https://[user:pass@]host:port — proxy credentials URL-escaped."""
        if self.transport_url:
            return self.transport_url
        if self.username or self.password:
            user = urllib.parse.quote(self.username or "", safe="")
            pwd = urllib.parse.quote(self.password or "", safe="")
            auth = f"{user}:{pwd}@"
        else:
            auth = ""
        return f"https://{auth}{self.host}:{self.port}"


# [GUI qualité] Valeurs par défaut des blocs pilotables par config.yaml.
# Module-level pour que `_seed_quality_cfg` puisse les utiliser même sur une
# instance reconstruite via `__new__` (tests, hot-reload partiel).
_QUALITY_PRESELECTION_DEFAULTS = {
    "enabled": True,
    "fast_tps": 50.0,
    "slow_tps": 20.0,
    "max_load": 80,
    "tier_b_quota": 250,
    "tier_c_quota": 60,
}
_QUALITY_ROTATION_DEFAULTS = {
    "enabled": False,
    "min_requests": 10,
    "min_samples": 3,
    "trend_pct": 25.0,
    "ttfb_ceiling_ms": 8000.0,
    "max_per_hour": 6,
    "global_slow_guard": 2,
}
_POST_ROTATION_PROBE_DEFAULTS = {
    "enabled": False,
    "max_attempts": 2,
    "max_tokens": 4,
}



def _state_sid_kept(sid, known: set[int]) -> bool:
    """[024 T102] Garde les sid positifs configurés (les sid négatifs sont des
    proxys éphémères ; flotte inconnue → tout positif est gardé pour la reprise)."""
    try:
        sid_i = int(sid)
    except Exception:
        return False
    if sid_i <= 0:
        return False
    if not known:
        return True
    return sid_i in known

class FreeIPPool:
    """Manages IP rotation for free model requests.

    Routes free model requests through the gluetun SOCKS5 tunnel(s)
    (compose-managed Docker containers). With station_count >= 2, holds
    N stations [1..N] and picks the best one per request — never waits
    for a rotation. The active set is hot-swappable (set_stations).
    """

    _CONNECT_RETRY_INTERVAL = 300  # min seconds between docker reconnect attempts when down
    _BAD_TTL = 60  # seconds a 429 keeps a station out of rotation before it can be retried
    _on_429_action = "both"  # class fallback for object.__new__ hermetic pools ("cooldown"|"rotate"|"both")
    # [Axe 1.1] Rotation concurrency: how many stations may rotate at the
    # same time. Bounded — a single blocked rotation (budget up to
    # rotation_wait_timeout, plus docker ops) must not freeze the fleet.
    _ROTATION_CONCURRENCY = 2
    # [Axe 1.2] Consecutive post-commit-probe failures that trigger an
    # IMMEDIATE re-rotation. After the cap the watchdog owns recovery —
    # a persistently flapping tunnel must not hot-loop the docker stack.
    _POST_COMMIT_RETRY_MAX = 2

    _PUBLIC_STATUS_PATH = os.path.join(
        _ROOT,
        "logs",
        "proxy_lists",
        "public_status.json",
    )

    def __init__(self, vpn_manager: VPNManager, vpn_manager_2: VPNManager | None = None):
        self._vpn = vpn_manager  # station 1 (legacy attribute — always present)
        self._stations = [vpn_manager]
        if vpn_manager_2 is not None:
            self._stations.append(vpn_manager_2)
        # [plan 18/08 §2.3] Station-number set mirroring ``_stations`` —
        # O(1) "is this station known?" check for _launch_rotation (a
        # request handler holding a RETIRED manager must not re-queue it
        # after a downscale).
        self._station_ids = {m._station for m in self._stations}
        # [v6 P1-4] pick+increment race — 2 on_request concurrentes sur même snapshot
        self._pool_pick_lock = asyncio.Lock()
        self._active_station: VPNManager | Socks5Endpoint | None = (
            None  # last station used by on_request (vpn OU socks5)
        )
        self._total_free_requests = 0
        # Per-station state (request counters, IP stats, 429-bad TTL...)
        self._per: dict[int, dict] = {}
        # [audit-2026-10-24] persistance quota/ip_stats (évite quota wall
        # oublié → 429 immédiat post-restart). Chargée par l'hôte après
        # set_stations, sauvée débouncée sur rotation/bad-mark.
        self._last_pool_persist_at: float = 0.0
        self._dirty_state: bool = False
        # Single-flight background rotation PER STATION: concurrent 429s
        # (stream + non-stream, 4 stream handlers) share ONE rotation per
        # station (and ``VPNManager.connect_next`` is itself single-flight
        # on top).
        self._rotation_tasks: dict[int, asyncio.Task] = {}
        # [2026-11-03 supervisor-dead fallback] Pin escapes in flight. A
        # compose-pinned station whose fresh-IP supervisor died has no
        # rebind owner; the pool drops the dead pin itself (single-flight
        # per station so concurrent 429s do not churn compose).
        self._pin_escape_tasks: dict[int, asyncio.Task] = {}
        # Timing attrs — seeded from the class defaults (= comportement
        # historique), overridden by update_config() (config.yaml
        # `ip_rotation`, hot-reloadable).
        # [plan 30/08 — constantes → config] clés dédiées (comportement
        # exact inchangé à défaut) :
        #   station_connect_retry_interval_s (défaut 300 s) remplace
        #     _CONNECT_RETRY_INTERVAL codé en dur — la clé historique
        #     ``connect_retry_interval`` reste lue tel quel plus bas.
        #   station_bad_ttl_s (défaut 60 s) remplace _BAD_TTL codé en dur
        #     (les 429 gardent une station hors rotation). On ne recycle PAS
        #     la clé ``bad_ttl`` : elle porte la sémantique blacklist fast-pin
        #     en MINUTES côté vpn_manager (lot A2) depuis le 30/08.
        self._connect_retry_interval = float(self._CONNECT_RETRY_INTERVAL)
        self._bad_ttl = float(self._BAD_TTL)
        try:
            _cfg_seed = getattr(vpn_manager, "_config", None) or {}
            for _key, _attr in (
                ("station_connect_retry_interval_s", "_connect_retry_interval"),
                ("station_bad_ttl_s", "_bad_ttl"),
            ):
                _v = _clamp_seconds(_cfg_seed, _key, 1.0, 3600.0)
                if _v is not None:
                    setattr(self, _attr, _v)
        except Exception:
            pass
        self._on_429_action = "both"
        # [PC-10 audit 2026-09-08] table cause → TTL (seed + hot-reload via
        # update_config) ; absente → 100 % legacy (_bad_ttl partout).
        self._bad_ttl_by_cause: dict = {}
        try:
            self._load_bad_ttl_by_cause(getattr(vpn_manager, "_config", None) or {})
        except Exception:
            pass
        # [PLAN-corrections-429 G2] miroir de IP_ROTATION["strict_free"] —
        # la pool ne peut pas importer opencode (cycle), elle reçoit la
        # valeur via update_config() (config.yaml au boot + hot-reload).
        self._strict_free = False
        # [PLAN-corrections-429 G4] callback épuisement-compte failover,
        # poussé par opencode.py (set_failover_exhausted_cb) — jamais importé.
        self._failover_exhausted_cb = None
        # [phase 1] Breaker « 429 corrélés » TOUS modes : 3+ 429 sur des
        # (station, IP) distinctes / fenêtre = événement amont (l'amont
        # rejette tout — rotationner brûlerait des IP neuves + des AUTH
        # NordVPN pour rien). Pendant l'événement : cooldowns conservés
        # (C1), rotations 429 GELÉES, refus honnête via le chemin strict_free
        # existant. Rollback : upstream_event_threshold: 999 (= jamais).
        from collections import deque as _deque

        self._upstream_429_log: Any = _deque()
        self._upstream_event_until = 0.0
        self._upstream_event_threshold = 3
        self._upstream_event_window_s = 60.0
        self._upstream_event_cool_s = 180.0
        try:
            _cfg_seed = getattr(vpn_manager, "_config", None) or {}
            _thr_raw = _cfg_seed.get("upstream_event_threshold", 3)
            try:
                _thr_f = float(_thr_raw)
            except (TypeError, ValueError):
                _thr_f = 3.0
            self._upstream_event_threshold = 10**9 if _thr_f >= 999 else max(2, int(_thr_f))
            _w = _clamp_seconds(_cfg_seed, "upstream_event_window_s", 10.0, 900.0)
            if _w is not None:
                self._upstream_event_window_s = _w
            _c = _clamp_seconds(_cfg_seed, "upstream_event_cool_s", 30.0, 3600.0)
            if _c is not None:
                self._upstream_event_cool_s = _c
        except Exception:
            pass
        # [plan v10 §3.6 Lot 3] Moteur de rotation latence-adaptive — partagé
        # (singleton), config canonique `ip_rotation.latency_rotation`.
        # Any : import local (module optionnel) + duck-typing à l'usage.
        self.latency_engine: Any = None
        try:
            from latency_rotation import get_engine

            self.latency_engine = get_engine()
        except Exception:
            self.latency_engine = None
        # [roadmap] Score de qualité mesuré : désactivé par défaut, activable
        # par `stations.quality.enabled` (canary). Le pool garde le legacy
        # tant que le flag est false.
        self.quality_cfg: Any = None
        self.quality: Any = None
        self.selector: Any = None
        try:
            from free.quality import QualityConfig, get_quality_registry
            from free.selector import StationSelector

            self.quality_cfg = QualityConfig.from_yaml()
            self.quality = get_quality_registry() if self.quality_cfg.enabled else None
            if self.quality is not None:
                self.quality.cfg = self.quality_cfg
            self.selector = (
                StationSelector(self.quality, self.quality_cfg, stats_provider=self._quality_stats)
                if self.quality is not None
                else None
            )
        except Exception:
            self.quality_cfg = None
            self.quality = None
            self.selector = None
        # [GUI qualité] Blocs de présélection / rotation anticipée / sonde.
        # Valeurs par défaut sûres ; seed depuis config.yaml puis hot-reload
        # via update_config(body). Les consommateurs lisent ces dicts.
        self._quality_preselection: dict = dict(_QUALITY_PRESELECTION_DEFAULTS)
        self._quality_rotation: dict = dict(_QUALITY_ROTATION_DEFAULTS)
        self._post_rotation_probe: dict = dict(_POST_ROTATION_PROBE_DEFAULTS)
        try:
            from config.settings import IP_ROTATION as _ip_cfg_seed

            self._seed_quality_cfg(_ip_cfg_seed)
        except Exception:
            pass
        # Fenêtre glissante des rotations déclenchées par la qualité (cap
        # `quality_rotation.max_per_hour`, en plus de l'anti-flap du moteur).
        self._quality_rotations: list[float] = []
        self._quality_rot_last_sid: dict[int, float] = {}
        # [reliability P0] Santé par (modèle, station, IP) : distinguer une
        # mauvaise IP (0 succès) d'un quota réellement consommé. Le pool ne
        # change jamais de modèle ; il ne fait que choisir/protéger l'egress.
        self._model_ip_health: dict[tuple[str, int, str], dict[str, Any]] = {}
        # [adaptive-429] Journal provider-level : capte les 429 réels ET les
        # revalidations publiques, indépendamment du couple (modèle, IP).
        self._egress_outcome_log: deque = deque(maxlen=512)
        self._model_429_events: dict[str, deque] = {}
        self._model_global_until: dict[str, float] = {}
        # [fix deadlock 2026-12-18] RLock : ``note_model_ip`` tient ce verrou
        # (l.2579) puis appelle ``_recent_200_proof`` sur un 429 quota sans
        # Retry-After fiable → ``_model_ip_state`` ré-acquiert le verrou sur
        # le MÊME thread. Avec un ``Lock`` non réentrant : interblocage infini
        # de la boucle asyncio (uvicorn figé dans _model_ip_state, /health
        # timeout, redémarrages superviseur toutes les 2-4 min). RLock rend
        # la ré-entrée même-thread inoffensive sans changer l'exclusion
        # entre threads.
        self._model_ip_lock = threading.RLock()
        # [reliability P0] Porte de concurrence par (modèle, station/IP) :
        # évite les rafales de 40 requêtes sur une IP déjà au mur.
        self._model_slots: dict[tuple[str, int, int], asyncio.Semaphore] = {}
        # [012 T026] Distribution des attentes de slot pour l'observabilité.
        self._slot_wait_ms: deque = deque(maxlen=200)
        self._slot_timeouts = 0
        self._slot_rejections = 0
        # [P1/P3] Couche fiabilité : santé station, lease IP/quota, sélection
        # lexicographique et planification de rotation. Toutes les briques sont
        # instanciées, mais les flags décident de leur application (rollback).
        _rel_cfg = getattr(vpn_manager, "_config", None) or {}
        _health_cfg = _rel_cfg.get("station_health") if isinstance(_rel_cfg.get("station_health"), dict) else {}
        _quota_cfg = _rel_cfg.get("ip_quota") if isinstance(_rel_cfg.get("ip_quota"), dict) else {}
        _rotation_cfg = (
            _rel_cfg.get("rotation_planner") if isinstance(_rel_cfg.get("rotation_planner"), dict) else {}
        )
        self._strict_health = bool(_health_cfg.get("strict", False))
        self._shadow_selector = bool(_health_cfg.get("shadow", False))
        self._max_effective_age_s = max(
            _MIN_EFFECTIVE_AGE_S,
            float(_health_cfg.get("max_effective_age_s", 60) or 60),
        )
        self._quota_enabled = bool(_quota_cfg.get("enabled", False))
        self._rotation_planner_enabled = bool(_rotation_cfg.get("enabled", False))
        self._repair_owner = str(
            _rel_cfg.get("repair_owner", "manager") or "manager"
        ).strip().lower()
        self._spare_station = int(_rotation_cfg.get("spare_station", 0) or 0)
        self._spare_promoted = False
        self._draining_stations: set[int] = set()
        self._station_health = StationHealthRegistry()
        self._quota_profile = QuotaProfile.from_config(_rel_cfg)
        self._quota = IpQuotaRegistry(self._quota_profile)
        # [quota-ledger 2026-11-01] Bucket serveur (IP, jour UTC, bucket) :
        # le quota free est journalier et partagé par les modèles « default ».
        # Le lease ci-dessus reste la couche qualité/latence ; le ledger est la
        # couche autoritaire « cette IP a-t-elle déjà été 429 aujourd'hui ? ».
        self._ledger: QuotaLedger | None = None
        self._ledger_enabled = bool(_quota_cfg.get("ledger_enabled", True))
        if self._ledger_enabled:
            try:
                _ledger_path = str(_quota_cfg.get("ledger_path", "") or "")
                if _ledger_path and not os.path.isabs(_ledger_path):
                    _ledger_path = os.path.join(
                        _ROOT,
                        _ledger_path,
                    )
                self._ledger = QuotaLedger(
                    path=_ledger_path or None,
                    bucket_mode=str(_quota_cfg.get("ledger_bucket_mode", "default") or "default"),
                    daily_limit=max(0, int(_quota_cfg.get("ledger_daily_limit", 0) or 0)),
                    reserve_pct=max(
                        0.0,
                        min(
                            0.9,
                            float(_quota_cfg.get("quota_reserve_pct", 10) or 10) / 100.0,
                        ),
                    ),
                    # [2026-12-13] Plus aucun plafond : ``ledger_max_block_s``
                    # raccourcissait le blocage sous l'échéance provider
                    # et réutilisait l'IP trop tôt. Le reset_at stocké vaut
                    # toujours l'échéance donnée par le provider
                    # (cf. ``provider_reset_at``). La clé config reste lue
                    # pour compat mais ne change rien.
                )
            except Exception:
                self._ledger = None
        self._best_ip = BestIpSelector(
            self._quota,
            self._station_health,
            inflight_provider=lambda st: len(self._per_station(st).get("stream_tasks") or ()),
            latency_provider=self._selection_latency,
            max_effective_age_s=self._max_effective_age_s,
        )
        self._rotation_planner = RotationPlanner(
            enabled=self._rotation_planner_enabled,
            profile=self._quota_profile,
            min_active=1,
        )
        self._repair_policy = RepairPolicy.from_config(_rel_cfg)
        self._canary = CanaryRouter(CanaryConfig.from_config(_rel_cfg))
        self._last_model: str | None = None
        self._last_repair: dict[str, Any] = {}
        # [review 18/08 F1a] Late-signal absorption window — SHORT on
        # purpose (20 s, NOT bad_ttl): long enough for the dial queue of a
        # request launched before a rotation (connect timeout 10 s +
        # SOCKS5/TLS handshake) + the teardown recv of in-flight streams,
        # short enough that a genuinely dead freshly-rotated tunnel is
        # bad-marked within seconds (étage 0 must not re-strike it for a
        # full bad_ttl). Stragglers older than this are assumed real.
        self._late_signal_grace = 20.0
        self._rotation_stagger = 10  # C3: station N rotates (N-1)*stagger earlier
        # [17/08] Max seconds on_request waits for a background rotation
        # when the best station is over-threshold and no other station is
        # usable. Bounded: on timeout the request falls back to paid (None,
        # None) instead of serving the burned IP (guaranteed 429 → paid).
        # [P3.1-A perf] défaut 20 s → 5 s : le repli paid garanti existe déjà
        # (l.869-870) ; au-delà de 5 s d'attente d'IP fraîche, TTFB pire cas.
        self._rotation_wait_timeout = 5.0
        # [P3.1-B] hedge paid après rotation wait — 0 = désactivé, sinon ms
        self._paid_hedge_after_ms = 0.0
        # [Axe 1.1] Bounded rotation coordinator: up to _ROTATION_CONCURRENCY
        # workers drain the queue in parallel, so a blocked rotation on one
        # station (budget wait + docker ops) no longer freezes the fleet.
        # `_pending` dedups stations already queued (single-flight per
        # station, alongside `_rotation_tasks` for in-flight ones).
        # [plan-perf Lot 2] File PRIORITAIRE (plus de FIFO simple) : les
        # rotations qui servent une requête en attente (disconnect-retry,
        # priorité -1) passent devant les rotations de fond 429 (priorité
        # 0). Items (priorité, seq, station) — seq monotone = FIFO strict
        # à priorité égale, donc comportement IDENTIQUE à avant quand tout
        # est en priorité 0 (défaut). Pas de préemption : la priorité
        # n'ordonne que les items EN ATTENTE (2 workers inchangés).
        self._rotation_queue: asyncio.PriorityQueue = asyncio.PriorityQueue()
        self._rotation_seq = itertools.count()
        self._pending: set[int] = set()
        self._worker_tasks: list = []  # rotation workers, pruned lazily
        # [2026-11-03] Periodic proactive rotation ticker (DRAINING leases).
        self._proactive_task: asyncio.Task | None = None
        self._closing = False  # [audit watchdog 2026-10-30] arrêt déterministe

        # [Axe 3.1] Static SOCKS5 proxies (socks5 mode — list of curated
        # proxies instead of docker stations; NO docker is ever touched).
        self._socks5_proxies: list = []  # validated config rows {host, port, ...}
        self._https_proxies: list = []  # static HTTPS CONNECT proxies (NordVPN :89)
        # [public-proxies] Liste manuelle séparée de la liste publique : le
        # worker isolé est remplacé sans perdre les proxys HTTPS de l'opérateur.
        self._manual_https_proxies: list = []
        self._public_https_proxies: list = []
        self._public_worker = None  # WorkerHandle du worker public-egress
        self._public_worker_retired: list = []
        self._public_signature = ""
        self._public_cfg: dict = {}
        self._public_refresh_task: asyncio.Task | None = None
        self._public_validator = None  # callback async fourni par opencode
        self._socks5_eps: list = []  # parsed Socks5Endpoint/HttpsProxyEndpoint list
        self._socks5_rr = 0  # round-robin cursor (index into _socks5_eps)
        self._https_rr = 0  # round-robin cursor for the HTTPS subset
        self._socks5_fallback_rr = 0  # cursor for the SOCKS5-only fallback subset
        self._socks5_current: Socks5Endpoint | None = None  # last endpoint used by on_request
        # [2026-11-06] Failover/sticky primary. Distinct de `_socks5_current` :
        # une conversation ancienne épinglée sur une autre station ne doit pas
        # déplacer le primaire des NOUVELLES conversations en mode failover.
        self._socks5_sticky: Socks5Endpoint | None = None
        # [2026-11-06] Affinité de conversation : une conversation garde la
        # même station (donc la même identité P0) ; le round-robin ne sert
        # qu'aux nouvelles conversations.
        self._socks5_affinity: dict[str, tuple[str, float]] = {}
        self._socks5_affinity_ttl = 3600.0
        # [fiab 2026-11-06] Garde corrélée des timeouts SOCKS5 : N couples
        # (station, IP) distincts dans la fenêtre = événement amont/réseau,
        # pas N proxies morts. Évite de bad-mark toute la flotte.
        self._socks5_timeout_log: deque = deque(maxlen=64)
        self._socks5_timeout_window_s = 60.0
        self._socks5_timeout_threshold = 3
        self._socks5_fallback_enabled = False  # SOCKS5 fallback when no docker station is usable
        self._https_fallback_enabled = False  # use HTTPS proxies only when no docker station is usable
        # [Axe 3.1] True (default) = round-robin on every request; False =
        # stick to the current proxy while usable (rotation only via
        # bad-mark or the manual rotate endpoint).
        self._socks5_auto_rotate = True
        try:
            from free.warp_rotation import RotationBudgetStore, WarpRotator

            _max_rot = int(_rel_cfg.get("station_max_rotations_per_hour", 10) or 10)
            _min_rot = float(_rel_cfg.get("station_min_rotation_interval_s", 600) or 600)
            self._warp_rotator = WarpRotator(
                budget_store=RotationBudgetStore(),
                max_rotations_per_hour=_max_rot,
                min_interval_s=_min_rot,
            )
        except Exception:
            try:
                from free.warp_rotation import WarpRotator

                self._warp_rotator = WarpRotator()
            except Exception:
                self._warp_rotator = None
        try:
            from free.fallback import FallbackConfig, FallbackPolicy

            _fb_cfg = _yaml_get("ip_rotation", "fallback", {}) or {}
            self._fallback_policy = FallbackPolicy(FallbackConfig.from_mapping(_fb_cfg))
        except Exception:
            self._fallback_policy = None
        self._last_fallback_decision: dict[str, Any] = {}
        try:
            self._egress_providers = [
                str(p).strip().lower()
                for p in (_yaml_get("ip_rotation", "egress_providers", []) or [])
                if str(p).strip()
            ]
        except Exception:
            self._egress_providers = []
        try:
            self._egress_strategy = str(
                _yaml_get("ip_rotation", "egress_strategy", "fallback") or "fallback"
            ).strip().lower()
            if self._egress_strategy not in ("fallback", "balance"):
                self._egress_strategy = "fallback"
            self._egress_weights = dict(
                _yaml_get("ip_rotation", "egress_weights", {}) or {}
            )
        except Exception:
            self._egress_strategy = "fallback"
            self._egress_weights = {}
        self._egress_swrr = SmoothWeightedRoundRobin()
        # [adaptive-429] Poids dynamiques : les 429 récents réduisent la part
        # du provider concerné au profit des providers sains.
        try:
            self._egress_adaptive = parse_adaptive_config(
                _yaml_get("ip_rotation", "egress_adaptive", {}) or {}
            )
        except Exception:
            self._egress_adaptive = parse_adaptive_config({})

        # [free_parallel] Deux routings découplés — (B) Stations free
        # enabled=false → pas de parallélisation (sticky), routing
        # round-robin = strict tour 1,2,3… (change à chaque requête), failover = sticky 1..N
        self._free_parallel_enabled = False
        self._free_parallel_routing = "round-robin"
        self._free_parallel_mode = "load-balance"
        self._free_parallel_hedge_delay_ms = 300
        self._free_parallel_hedge_max = 1
        self._rr_idx = 0  # strict round-robin compteur
        # observability hedge_wins counter
        self._hedge_wins = {"primary": 0, "hedge": 0, "total": 0}

    # ── Properties ─────────────────────────────────────────────

    @property
    def enabled(self) -> bool:
        # Le pool n'est pas seulement le manager Docker : les endpoints
        # SOCKS5/WARP statiques sont une jambe free à part entière. Parquer les
        # stations NordVPN ne doit pas désactiver le pool qui porte WARP.
        if self._vpn is not None and bool(getattr(self._vpn, "enabled", False)):
            return True
        for endpoint in getattr(self, "_socks5_eps", None) or []:
            if bool(getattr(endpoint, "enabled", False)):
                return True
        return False

    @property
    def proxy_mode(self) -> str:
        """Return the current proxy mode: vpn, socks5, or direct."""
        return self._vpn.proxy_mode

    @property
    def socks5_mode(self) -> bool:
        """True when free traffic routes through the static SOCKS5 list
        (proxy_mode == "socks5" and the pool is enabled)."""
        return self._vpn.enabled and self._vpn.proxy_mode == "socks5"

    @property
    def dual_station(self) -> bool:
        """True when a second station was supplied (dual-clutch active)."""
        return len(self._stations) > 1

    @property
    def proxy_url(self) -> str | None:
        """Return the SOCKS5 proxy URL of the best available station.

        Gluetun is the only backend (compose-managed Docker): free requests
        are routed via SOCKS5 (the HTTP proxy is not routed on Windows
        Docker Desktop). Returns None when not connected or disabled.

        [Axe 3.1] socks5 mode: the last-used static proxy (or the next
        round-robin one) — NO docker ever involved.
        """
        if not self._vpn.enabled:
            return None
        if self._vpn.proxy_mode == "socks5":
            ep = self._socks5_current or self._socks5_next()
            return ep.socks5_url if ep is not None else None
        if self._vpn.proxy_mode != "vpn":
            return None
        best = self._best_station()
        if best is None or not _station_is_up(best):
            return None
        return best.socks5_url

    @property
    def active_station(self) -> VPNManager | None:
        """The station used by the last ``on_request()`` call.

        ``None`` when no free request went through the pool yet, or the
        pool is disabled/direct — callers fall back to station 1
        (``self._vpn``) as before.
        """
        # NOTE (dette typage, gate Lot 0) : en mode socks5, _active_station
        # peut être un Socks5Endpoint (duck-typé) — les consommateurs
        # (rotation dashboard, switch_ip) attendent un VPNManager. Ne pas
        # élargir sans traiter dashboard/api.py:3514 + opencode.py:4516.
        return self._active_station  # type: ignore[return-value]

    # ── Station selection (double embrayage) ───────────────────

    def _per_station(self, station: VPNManager | Socks5Endpoint) -> dict:
        """Per-station mutable state, created lazily (clé = ``station._station``,
        négatif pour les endpoints SOCKS5 statiques — jamais de collision)."""
        sid = station._station
        per = self._per.get(sid)
        if per is None:
            per = self._per[sid] = {
                "request_count": 0,
                "session_start": None,
                "last_confirmed_ip": None,  # [review F1b] repair anchor (current_ip)
                "ip_stats": {},
                "last_connect_attempt": None,
                "last_quota_per_ip": None,  # hot-reload detection (CRITIC(11))
                "bad_until": None,  # set by a 429 (double embrayage)
                # [PC-10 audit 2026-09-08] bad-mark par cause + garde N-2.
                "bad_cause": None,  # dernière cause ("rate_limit"|"timeout"|...)
                "degraded_override": False,  # servie malgré le marqueur (garde N-2)
                # [PC-9 audit 2026-09-08] rotation sans coupure : début de la
                # rotation en vol (None = aucune) — la station en connecting
                # reste servie sur son ancienne IP pendant la grâce.
                # [Axe 1.2] Consecutive dead probes right after a rotation
                # commit (fresh tunnel committed but not egressing). Reset
                # on any alive probe; capped at _POST_COMMIT_RETRY_MAX
                # before the watchdog owns recovery (no docker hot-loop).
                "post_commit_retry_count": 0,
                # [PLAN-corrections-429 G4] failover cascade : 429 consécutifs
                # sur IPs différentes → épuisement compte (cooldown global).
                "consec_429": 0,
                "consec_429_ips": [],
            }
        # [roadmap] Un compteur restauré appartient à l'IP sauvegardée. Si le
        # tunnel a changé d'IP pendant l'arrêt (ou si le state contenait une
        # valeur de test), on ne doit pas imputer l'ancien quota à la nouvelle.
        try:
            _cur_ip = str(getattr(station, "current_ip", "") or "")
            # ``socks5:<label>`` est un identifiant logique, pas une IP : ne
            # jamais l'ancrer comme ``last_confirmed_ip`` (sinon le ledger
            # fabrique un bucket ``socks5:*`` et la station reste bloquée
            # après rotation).
            if _cur_ip.startswith("socks5:"):
                _cur_ip = ""
            _last_ip = str(per.get("last_confirmed_ip") or "")
            if _cur_ip and not _last_ip:
                # Ancien état sans ancre : ne jamais imputer un compteur
                # restauré à une IP inconnue (risque de réutilisation). Ce
                # n'est PAS une réparation : aucun marqueur de grâce, le
                # premier échec réel doit bad-mark.
                per["request_count"] = 0
                per["last_confirmed_ip"] = _cur_ip
                self._dirty_state = True
            elif _cur_ip and _cur_ip != _last_ip:
                # [audit 2026-10-30] Ancre mise à jour OBLIGATOIREMENT. Sans
                # elle, la condition restait vraie à chaque appel : le
                # compteur était remis à 0 en boucle (seuil proactif jamais
                # atteint) et le bad-mark 429 posé juste avant était effacé
                # par le simple appel `_station_usable()` de `_apply_bad_mark`.
                # Une lecture `/api/vpn-status` ou `/metrics` suffisait à
                # réarmer une station épuisée.
                per["request_count"] = 0
                per["bad_until"] = None
                per["bad_cause"] = None
                per["degraded_override"] = False
                per["post_commit_retry_count"] = 0
                # NB: keep consec_429/consec_429_ips: the failover cascade
                # deliberately counts 429s across DISTINCT IPs to detect an
                # account-level exhaustion.
                per["last_confirmed_ip"] = _cur_ip
                # Marker consumed by notify_connection_failure(): a failure
                # signal from a request launched before the repair must not
                # bad-mark the fresh tunnel.
                per["_ip_reanchored_at"] = time.monotonic()
                self._dirty_state = True
        except Exception:
            pass
        return per

    def _prefer_healthy(self, usable: list) -> list:
        """Les stations saines passent avant les servables dégradées."""
        return _prefer_healthy_impl(
            usable,
            degraded_rank=self._degraded_rank,
        )

    def _dedupe_by_ip(self, stations: list) -> list:
        """Garde une seule station par IP (le quota est une propriété de l'IP)."""
        return dedupe_by_ip(
            stations,
            sort_key=lambda st: (
                _egress_rank(st),
                self._degraded_rank(st),
                self._station_id(st),
            ),
        )

    def _quality_stats(self, station) -> tuple[int, int, float | None, float | None]:
        """(requêtes sur l'IP, quota, charge serveur, in-flight) pour le sélecteur."""
        return _quality_stats_impl(station, per_station=self._per_station)

    def _selection_latency(self, station) -> float | None:
        """Latence observée pour la sélection (qualité si disponible)."""
        return _selection_latency_impl(
            station,
            quality=getattr(self, "quality", None),
        )

    def _station_id(self, station) -> int:
        return _station_id_impl(station)

    def station_usable(self, station, *, model: str | None = None, now: float | None = None) -> bool:
        """Contrat public ``station_usable`` (avec quota si ``model`` fourni)."""
        return self._station_usable(
            station,
            exclude_approaching=False,
            model=model,
            now=now,
        )

    def _station_status_model(self, probe_models=()) -> str | None:
        model = getattr(self, "_last_model", None)
        if model:
            return model
        return next(iter(probe_models), None) or next(iter(getattr(self, "_model_429_events", {})), None)

    def _station_status_probe_models(self) -> list[str]:
        try:
            return [
                str(item).strip()
                for item in (_yaml_get("ip_registry", "allocator.probe_models", []) or [])
                if str(item).strip()
            ]
        except Exception:
            return []

    def _station_verdict_models(self, station=None) -> list[str]:
        """Modèles à évaluer pour le verdict client d'une station.

        [verdict multi-modèles 2026-12-16] Le verdict ne doit pas s'effondrer
        quand UN modèle s'épuise par IP : une station saine qui sert encore un
        autre modèle free prouvé reste utilisable pour le client. Ordre :
        dernier modèle demandé, modèles déjà prouvés sur l'identité de tunnel
        courante, modèles de sonde configurés, puis modèle par défaut. Borné à
        4 pour garder ``/api/vpn-status`` réactif (appelé toutes les secondes).
        """
        candidates: list[str] = []
        last = getattr(self, "_last_model", None)
        if last:
            candidates.append(str(last).strip().lower())
        if station is not None:
            try:
                from free.station_evidence import tunnel_identity

                identity = tunnel_identity(station)
                if (
                    identity is not None
                    and getattr(station, "_client_evidence_identity", None) == identity
                ):
                    candidates.extend(
                        str(key).strip().lower()
                        for key in (getattr(station, "_client_evidence", {}) or {})
                    )
            except Exception:
                pass
        try:
            candidates.extend(
                str(mid).strip().lower()
                for mid in self._station_status_probe_models()
            )
        except Exception:
            pass
        try:
            from free.egress_probes import DEFAULT_PROBE_MODEL

            candidates.append(str(DEFAULT_PROBE_MODEL).strip().lower())
        except Exception:
            pass
        out: list[str] = []
        for mid in candidates:
            if mid and mid not in out:
                out.append(mid)
        return out[:4]

    def client_station_verdict(self, station, model: str | None = None) -> dict:
        # Un modèle explicite garde la sémantique historique (un seul bucket).
        if model:
            routable = self.station_usable(station, model=model)
            evidence = _get_client_evidence(station, model)
            reason = None
            if not routable:
                reason = self._non_routable_reason(station, model) or "not-routable"
            elif evidence is None:
                reason = "awaiting-client-proof"
            return {
                "model": model,
                "routable": routable,
                "client_usable": routable and evidence is not None,
                "last_evidence": evidence,
                "client_usable_reason": reason,
            }
        # Sans modèle explicite : la station est utilisable si AU MOINS un
        # modèle free est routable ET porte une preuve 200 réelle sur
        # l'identité de tunnel courante. Un seul modèle épuisé ne suffit plus
        # à condamner une station qui sert encore (Muse Ember via stations).
        models = self._station_verdict_models(station)
        if not models:
            fallback = self._station_status_model(self._station_status_probe_models())
            models = [fallback] if fallback else []
        routable_any = False
        routable_model: str | None = None
        proof_model: str | None = None
        first_reason: str | None = None
        for mid in models:
            try:
                routable = self.station_usable(station, model=mid)
            except Exception:
                routable = False
            if routable:
                routable_any = True
                if routable_model is None:
                    routable_model = mid
                evidence = _get_client_evidence(station, mid)
                if evidence is not None and proof_model is None:
                    proof_model = mid
            elif first_reason is None:
                first_reason = self._non_routable_reason(station, mid) or "not-routable"
        chosen = proof_model or routable_model or (models[0] if models else None)
        evidence_out = _get_client_evidence(station, chosen) if chosen else None
        reason = None
        if not routable_any:
            reason = first_reason or "not-routable"
        elif proof_model is None:
            reason = "awaiting-client-proof"
        return {
            "model": chosen,
            "routable": routable_any,
            "client_usable": proof_model is not None,
            "last_evidence": evidence_out,
            "client_usable_reason": reason,
        }

    def model_usable(
        self,
        model: str,
        station,
        *,
        now: float | None = None,
        allow_draining: bool = False,
    ) -> tuple[bool, str | None]:
        """Contrat public ``model_usable(model, station)``."""
        if not self._station_usable(
            station,
            exclude_approaching=False,
            model=None,
            now=now,
            enforce_reserve=False,
        ):
            return False, "station-unusable"
        _lok, _lwhy = self._ledger_usable(model, station)
        if not _lok:
            return False, _lwhy
        if not getattr(self, "_quota_enabled", False):
            return True, None
        return self._quota.model_usable(
            model,
            station,
            now=now,
            allow_draining=allow_draining,
        )

    def usable_station_count(self, *, model: str | None = None) -> int:
        """Nombre de stations réellement routables MAINTENANT.

        Même filtre que la sélection (``_station_usable``) : c'est la seule
        réponse honnête à « puis-je servir un free tout de suite ? ». Utilisé
        par le gate de warmup : tant qu'au moins une station est routable, une
        requête free ne doit JAMAIS être rejetée en 503 — même si les autres
        stations finissent encore leur boot.

        Lecture seule ; ``model=None`` ignore le quota par modèle (on veut
        savoir s'il existe un tunnel utilisable, pas si CE modèle a du quota).
        """
        count = 0
        for station in list(getattr(self, "_stations", None) or []):
            try:
                if self._station_usable(station, exclude_approaching=False, model=model):
                    count += 1
            except Exception:
                continue
        return count

    def usable_station_count_excluding(
        self, excluded=None, *, model: str | None = None
    ) -> int:
        """Comme ``usable_station_count`` mais ignore les endpoints déjà
        trial-dead pour ce modèle. Le fallback proxy ne doit pas attendre
        qu'une station *physiquement* utilisable soit aussi *utile* pour la
        requête courante."""
        excluded = excluded or set()
        count = 0
        for station in list(getattr(self, "_stations", None) or []):
            if station in excluded:
                continue
            try:
                if self._station_usable(station, exclude_approaching=False, model=model):
                    count += 1
            except Exception:
                continue
        return count

    def has_usable_station(self, *, model: str | None = None) -> bool:
        """Raccourci booléen de ``usable_station_count`` (sortie anticipée)."""
        for station in list(getattr(self, "_stations", None) or []):
            try:
                if self._station_usable(station, exclude_approaching=False, model=model):
                    return True
            except Exception:
                continue
        return False

    def capacity_snapshot(self) -> dict:
        """Vue capacité légère pour ``/health`` (sans get_status lourd)."""
        _providers = {
            str(p).strip().lower()
            for p in (getattr(self, "_egress_providers", None) or [])
            if str(p).strip()
        }
        # [011] En auto_egress/vpn avec WARP/proxies sélectionnés, la capacité
        # réelle est celle des endpoints SOCKS5, pas celle des conteneurs
        # NordVPN. Sans cette branche, /api/vpn-status affichait 0/6 alors que
        # six stations WARP servaient le client (F-32).
        _socks_capacity = bool(_providers & {"warp", "proxies"}) and bool(
            self._socks5_enabled_eps()
        )
        if getattr(self, "socks5_mode", False) or _socks_capacity:
            # [fiab 2026-11-06] En SOCKS5, la capacité suit les endpoints
            # statiques, pas les `_stations` Docker (vides). Sans cette
            # branche, /health restait `degraded` avec « 0/1 stations usable »
            # alors que 7/7 WARP répondaient.
            eps = self._socks5_enabled_eps()
            configured = len(eps)
            usable = 0
            transport_usable = 0
            usable_ips: set[str] = set()
            quota_ips: set[str] = set()
            with_quota = 0
            repairing = 0
            parked = 0
            now = time.monotonic()
            model = str(getattr(self, "_last_model", None) or "")
            probe_models = _yaml_get("ip_registry", "allocator.probe_models", []) or []
            try:
                from free.egress_probes import DEFAULT_PROBE_MODEL as _dpm
            except Exception:
                _dpm = ""
            models = [
                str(item).strip()
                for item in dict.fromkeys([model, _dpm, *list(probe_models)])
                if str(item).strip()
            ]
            # [max-points 2026-11-24] Un bucket d'egress UNIQUE est un point
            # utilisable. Quatre aliases WARP IPv4 derrière le même NAT
            # Cloudflare partagent un seul bucket : les compter quatre fois
            # gonfle `configured` sans ajouter de point, et dégrader /health
            # pour ce doublon fait perdre de la visibilité sur la capacité
            # réelle. On mesure donc les buckets distincts, on les compare au
            # SLO `target_slots`, et les doublons restent exposés comme note.
            try:
                from free.egress_reconcile import bucket_for_endpoint as _bucket_for_endpoint
            except Exception:
                _bucket_for_endpoint = None
            usable_blocks: set[str] = set()
            quota_blocks: set[str] = set()
            for ep in eps:
                try:
                    per = self._per_station(ep)
                    bu = per.get("bad_until")
                    if bu and now < float(bu):
                        repairing += 1
                except Exception:
                    pass
                health = None
                try:
                    health = self._station_health.get(int(getattr(ep, "_station", 0)))
                except Exception:
                    health = None
                if health is not None and health.state == "parked":
                    parked += 1
                try:
                    if self._socks5_client_usable(ep):
                        transport_usable += 1
                        ip = str(getattr(ep, "current_ip", "") or "")
                        block = None
                        if _bucket_for_endpoint is not None:
                            try:
                                block = _bucket_for_endpoint(ep)
                            except Exception:
                                block = None
                        if not block and ip and ip != "unknown" and not ip.startswith("socks5:"):
                            block = quota_block(ip)
                        quota_ok = True
                        if models:
                            quota_ok = any(
                                self.model_usable(item, ep)[0] for item in models
                            )
                        if quota_ok:
                            with_quota += 1
                            if ip and ip != "unknown" and not ip.startswith("socks5:"):
                                quota_ips.add(ip)
                            if block:
                                quota_blocks.add(block)
                        # [2026-11-30] `usable` exige une preuve 200 (bucket
                        # modèle), pas seulement un egress joignable.
                        proven = bool(models) and any(
                            self.model_bucket_usable(item, ep) for item in models
                        )
                        if proven:
                            usable += 1
                            if ip and ip != "unknown" and not ip.startswith("socks5:"):
                                usable_ips.add(ip)
                            if block:
                                usable_blocks.add(block)
                except Exception:
                    continue
            duplicate_groups = self.duplicate_egress_groups(eps)
            duplicate_stations = sum(
                max(0, len(labels) - 1) for labels in duplicate_groups.values()
            )
            unique_buckets = self.unique_egress_buckets(eps)
            try:
                target_slots = int(
                    _yaml_get("ip_rotation", "egress_capacity.target_slots", 6) or 6
                )
            except Exception:
                target_slots = 6
            target_slots = max(1, target_slots)
            # [2026-11-30] Seul un bucket PROUVÉ 200 compte comme capacité
            # utilisable. Un bucket « avec quota » mais sans preuve n'est pas
            # utilisable ; il reste exposé séparément.
            degraded = configured > 0 and len(usable_blocks) < target_slots
            reason = None
            if degraded:
                reason = (
                    f"{len(usable_blocks)}/{target_slots} buckets prouvés 200 "
                    f"({len(quota_blocks)} avec quota, non prouvés)"
                )
            elif len(quota_blocks) < target_slots:
                reason = f"{len(quota_blocks)}/{target_slots} buckets avec quota"
            return {
                "configured_stations": configured,
                "stations_total": configured,
                "usable_stations": usable,
                "transport_usable_stations": transport_usable,
                "unique_usable_ips": len(usable_ips),
                "unique_buckets": unique_buckets,
                "unique_usable_buckets": len(usable_blocks),
                "unique_buckets_with_quota": len(quota_blocks),
                "target_slots": target_slots,
                "active_stations_with_quota": with_quota,
                "unique_ips_with_quota": len(quota_ips),
                "duplicate_ip_groups": len(duplicate_groups),
                "duplicate_stations": duplicate_stations,
                "capacity_notes": (
                    [f"{duplicate_stations} endpoint(s) partagent un bucket"]
                    if duplicate_stations > 0
                    else []
                ),
                "warm_spare_ready": False,
                "spare_station": None,
                "spare_promoted": False,
                "repairing_stations": repairing,
                "parked_stations": parked,
                "capacity_degraded": degraded,
                "capacity_reason": reason,
            }
        all_stations = list(getattr(self, "_stations", None) or [])
        spare_id = int(getattr(self, "_spare_station", 0) or 0)
        promoted = bool(getattr(self, "_spare_promoted", False))
        active = [
            st for st in all_stations if not (spare_id and self._station_id(st) == spare_id)
        ]
        configured = len(active)
        usable = 0
        transport_usable = 0
        with_quota = 0
        usable_ips: set[str] = set()
        quota_ips: set[str] = set()
        repairing = 0
        parked = 0
        model = getattr(self, "_last_model", None) or ""
        probe_models = _yaml_get("ip_registry", "allocator.probe_models", []) or []
        models = [
            str(item).strip()
            for item in dict.fromkeys([model, *list(probe_models)])
            if str(item).strip()
        ]
        no_quota = 0
        for st in active:
            try:
                ip = str(getattr(st, "current_ip", "") or "")
                # [2026-11-30] `transport_usable` = tunnel qui porte du trafic.
                # Le quota free est une autre dimension (`usable`).
                _st_status = str(getattr(st, "status", "") or "").lower()
                _st_egress = str(getattr(st, "_egress_state", "") or "").lower()
                if (
                    ip
                    and _st_status in ("connected", "degraded")
                    and _st_egress != "tunnel_down"
                ):
                    transport_usable += 1
                station_ok = self.station_usable(st)
                if station_ok:
                    # [2026-11-30] `usable` = preuve 200 (client ou bucket
                    # modèle), jamais un tunnel up seul.
                    proven = False
                    try:
                        if bool(
                            self.client_station_verdict(
                                st, model=model or None
                            ).get("client_usable")
                        ):
                            proven = True
                    except Exception:
                        proven = False
                    if not proven:
                        proven = bool(models) and any(
                            self.model_bucket_usable(item, st) for item in models
                        )
                    if proven:
                        usable += 1
                        if ip and ip != "unknown":
                            usable_ips.add(ip)
                if models:
                    # A station is useful when at least one free bucket still
                    # has quota.  Testing only the last requested model made
                    # the fleet look 4/6 while every IP had a fresh DeepSeek
                    # bucket.
                    quota_ok = any(
                        self.model_usable(item, st)[0] for item in models
                    )
                else:
                    quota_ok = station_ok
                if quota_ok:
                    with_quota += 1
                    if ip and ip != "unknown":
                        quota_ips.add(ip)
                else:
                    no_quota += 1
                h = self._station_health.get(self._station_id(st)) if hasattr(self, "_station_health") else None
                if h is not None and h.state in ("repairing", "probing"):
                    repairing += 1
                elif h is not None and h.state == "parked":
                    parked += 1
            except Exception:
                continue
        duplicate_stations = self._duplicate_station_count()
        duplicate_groups = len(self._duplicate_ip_groups())
        degraded = usable < configured or duplicate_stations > 0
        reason = None
        if duplicate_stations > 0:
            reason = f"{duplicate_stations} station(s) partagent une IP"
        elif degraded:
            reason = f"{usable}/{configured} stations usable"
        elif no_quota > 0:
            reason = f"{no_quota} station(s) sans quota"
        return {
            "configured_stations": configured,
            "stations_total": len(all_stations),
            "usable_stations": usable,
            "transport_usable_stations": transport_usable,
            "unique_usable_ips": len(usable_ips),
            "active_stations_with_quota": with_quota,
            "unique_ips_with_quota": len(quota_ips),
            "duplicate_ip_groups": duplicate_groups,
            "duplicate_stations": duplicate_stations,
            "warm_spare_ready": self._spare_qualified(model or None),
            "spare_station": spare_id or None,
            "spare_promoted": promoted,
            "repairing_stations": repairing,
            "parked_stations": parked,
            "capacity_degraded": bool(degraded or no_quota > 0),
            "capacity_reason": reason,
        }

    def quota_lease(self, model: str, station, *, ip: str | None = None):
        try:
            return self._quota.lease_for(model, station, ip=ip)
        except Exception:
            return None

    # ── quota ledger (bucket serveur IP × jour UTC) ───────────────────────

    def _ledger_ip(self, station, ip: str | None = None) -> str:
        return ledger_ip(station, ip, per_station=self._per_station)

    def _get_ledger(self):
        """Ledger de l'instance ; ``__new__`` (doubles/tests) → ledger mémoire."""
        ledger = getattr(self, "_ledger", None)
        if ledger is not None:
            return ledger
        if hasattr(self, "_ledger"):
            return None
        try:
            self._ledger = QuotaLedger(persist=False)
            self._ledger_enabled = True
        except Exception:
            self._ledger = None
            self._ledger_enabled = False
        return self._ledger

    def _ledger_usable(self, model: str | None, station, *, ip: str | None = None) -> tuple[bool, str | None]:
        """Le bucket journalier de cette IP est-il encore utilisable ?

        Fail-open : une erreur du ledger ne doit jamais couper la jambe free.
        """
        ledger = self._get_ledger()
        if not model or ledger is None or not getattr(self, "_ledger_enabled", False):
            return True, None
        raw = self._ledger_ip(station, ip)
        if not raw or raw == "unknown":
            return True, None
        try:
            return ledger.usable(raw, model)
        except Exception:
            return True, None

    def _ledger_note_request(self, model: str | None, station, *, ip: str | None = None) -> None:
        ledger = self._get_ledger()
        if not model or ledger is None or not getattr(self, "_ledger_enabled", False):
            return
        raw = self._ledger_ip(station, ip)
        if not raw or raw == "unknown":
            return
        try:
            ledger.note_request(raw, model)
        except Exception:
            pass

    def _ledger_note_result(
        self,
        model: str | None,
        station,
        status: int | None,
        *,
        ip: str | None = None,
        body=None,
        error_type: str = "",
        retry_after: float | None = None,
        format_ok: bool = True,
    ) -> float | None:
        """Enregistre le résultat dans le ledger autoritaire.

        Retourne la date/heure de réutilisation provider (``reset_at``
        wall-clock) quand le ledger a parké l'IP, sinon ``None``. L'appelant
        l'aligne sur ses échéances locales (pool + lease) : c'est la seule
        échéance qui compte, jamais un minuteur inventé.
        """
        reset_at: float | None = None
        # [T322] Un 429 de format ne doit pas polluer le bucket quota : il ne
        # prouve rien sur le quota de l'IP, seulement que notre requête est
        # refusée. Laisser la quarantaine 24 h faire son travail.
        if int(status or 0) == 429 and not format_ok:
            return None
        ledger = self._get_ledger()
        if not model or ledger is None or not getattr(self, "_ledger_enabled", False):
            return None
        raw = self._ledger_ip(station, ip)
        if not raw or raw == "unknown":
            return None
        err = str(error_type or "")
        if not err and body:
            try:
                from core.errors import free_quota_scope

                scope = free_quota_scope(status, body)
                if scope == "trial-exhausted":
                    err = "FreeUsageLimitError"
                elif scope == "rate-limited":
                    err = "RateLimitError"
                elif scope == "transient":
                    err = "Transient429"
            except Exception:
                pass
        ra = retry_after
        if ra is None and body:
            try:
                from core.errors import parse_body_retry_seconds

                ra = parse_body_retry_seconds(body)
            except Exception:
                ra = None
        try:
            reset_at = ledger.note_result(
                raw,
                model,
                status,
                error_type=err,
                retry_after=ra,
                body=body,
            )
        except Exception:
            reset_at = None
        if int(status or 0) == 429 and getattr(station, "managed", False):
            try:
                self._request_warp_rotation(station, "quota")
            except Exception:
                pass
        return reset_at

    def quota_bucket_snapshot(self, limit: int = 80) -> list[dict[str, Any]]:
        ledger = self._get_ledger()
        if ledger is None:
            return []
        try:
            return ledger.snapshot(limit)
        except Exception:
            return []

    def quota_bucket_reset(self, model: str | None = None) -> float | None:
        """Prochain reset du bucket journalier (timestamp Unix), ou None."""
        ledger = self._get_ledger()
        if ledger is None:
            return None
        try:
            bucket = bucket_for(model, getattr(ledger, "bucket_mode", "default"))
            return ledger.earliest_reset(bucket=bucket)
        except Exception:
            return None

    def quota_bucket_exhausted(self, model: str | None = None) -> bool:
        try:
            return self.quota_bucket_reset(model) is not None
        except Exception:
            return False

    def model_bucket_usable(self, model: str | None, station, *, ip: str | None = None) -> bool:
        """Le bucket journalier de cette IP autorise-t-il encore ce modèle ?"""
        try:
            ok, _ = self._ledger_usable(model, station, ip=ip)
            return bool(ok)
        except Exception:
            return True

    def all_usable_buckets_exhausted(self, model: str | None) -> bool:
        """Toutes les stations tunnel-usable ont-elles un bucket épuisé ?

        Sert au gate de warmup : inutile d'attendre 45 s un tunnel si le
        bucket journalier de toutes les IPs déjà routables est épuisé. Une
        rotation en vol peut certes apporter une IP fraîche, mais elle sera
        essayée à la requête suivante ; on ne bloque pas celle-ci.
        """
        if not model or self._get_ledger() is None:
            return False
        try:
            stations = [
                st
                for st in (getattr(self, "_stations", None) or [])
                if self._station_usable(st, exclude_approaching=False, model=None)
            ]
            # [011] En mode mixte (auto_egress/vpn), les endpoints SOCKS5 WARP
            # sont aussi des buckets. Les ignorer faisait dire « tous les
            # buckets épuisés » alors que WARP avait encore du quota.
            try:
                stations.extend(
                    ep
                    for ep in self._socks5_enabled_eps()
                    if self._socks5_usable(ep, exclude_approaching=False)
                )
            except Exception:
                pass
        except Exception:
            return False
        if not stations:
            return False
        for st in stations:
            try:
                if self._ledger_usable(model, st)[0]:
                    return False
            except Exception:
                return False
        return True

    def quota_bucket_status(self, model: str | None = None) -> dict[str, Any]:
        ts = self.quota_bucket_reset(model)
        return {
            "enabled": bool(getattr(self, "_ledger_enabled", False)) and getattr(self, "_ledger", None) is not None,
            "exhausted": ts is not None,
            "earliest_reset_at": ts,
            "earliest_reset_iso": (
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)) if ts else None
            ),
            "buckets": self.quota_bucket_snapshot(40),
        }

    def clear_quota_buckets(self, ip: str | None = None, model: str | None = None) -> int:
        """Efface le ledger (tous, une IP ou un bucket modèle)."""
        ledger = self._get_ledger()
        if ledger is None:
            return 0
        try:
            return int(ledger.clear(ip=ip, model=model))
        except Exception:
            return 0

    def _note_health_probe(self, station, ok: bool, *, cause: str | None = None) -> None:
        try:
            self._station_health.observe(
                self._station_id(station),
                bool(ok),
                good_needed=int(getattr(self._repair_policy, "good_probes", 2) or 2),
                bad_needed=int(getattr(self._repair_policy, "bad_probes", 2) or 2),
            )
            if not ok and cause:
                item = self._station_health.get(self._station_id(station))
                if item is not None:
                    item.last_error = cause
        except Exception:
            pass

    def note_station_probe(self, station, ok: bool, *, cause: str | None = None) -> None:
        """Point d'entrée watchdog : alimente la machine à états santé."""
        self._note_health_probe(station, ok, cause=cause)

    def mark_station_repairing(self, station, *, cause: str | None = None) -> None:
        try:
            item = self._station_health.get(self._station_id(station))
            if item is not None:
                item.begin_repair(cause=cause)
        except Exception:
            pass

    def mark_station_repaired(self, station) -> None:
        try:
            item = self._station_health.get(self._station_id(station))
            if item is not None:
                item.repair_succeeded()
        except Exception:
            pass

    def mark_station_ok(
        self,
        station,
        *,
        cause: str = "scan-200",
        model: str | None = None,
        ip: str | None = None,
    ) -> None:
        """A real 200 proves the station is healthy again.

        Clears the rate-limit/timeout bad-mark and feeds enough good probes
        for ``station_contract`` to return usable. Without this bridge a
        station found by the external scanner stays ``station-unusable``
        forever even though its tunnel answers 200.
        """
        try:
            per = self._per_station(station)
            per["bad_until"] = 0.0
            per["bad_cause"] = None
            per["degraded_override"] = False
        except Exception:
            pass
        if model:
            try:
                self._quota.note_result(model, station, 200, ip=ip)
            except Exception:
                pass
        try:
            good_needed = int(getattr(self._repair_policy, "good_probes", 2) or 2)
        except Exception:
            good_needed = 2
        # [fix 2026-11-01] `repair_succeeded()` remet la machine à zéro et
        # repasse en PROBING : il doit donc passer AVANT les bons probes.
        # L'ancien ordre (probes puis repair_succeeded) laissait la station
        # collée en `probing` avec `good_probes=0`, donc exclue du routage
        # alors que son tunnel venait de répondre 200.
        try:
            station._last_effective_ok_at = time.monotonic()
        except Exception:
            pass
        self.clear_egress_park(station)
        self.mark_station_repaired(station)
        for _ in range(max(1, good_needed)):
            self.note_station_probe(station, True, cause=cause)
        try:
            self._dirty_state = True
            self.save_pool_state()
        except Exception:
            pass

    def clear_egress_park(self, station) -> None:
        try:
            item = self._station_health.get(self._station_id(station))
            if item is not None:
                item.clear_egress_park()
        except Exception:
            pass

    def mark_station_parked(self, station, *, cause: str | None = None, seconds: float = 1800.0) -> None:
        try:
            item = self._station_health.get(self._station_id(station))
            if item is not None:
                item.park(seconds=seconds, cause=cause)
        except Exception:
            pass

    def _note_model_request(self, model: str | None, station) -> None:
        if not model or station is None:
            return
        try:
            self._quota.note_request(model, station)
        except Exception:
            pass
        self._ledger_note_request(model, station)

    def _rotation_threshold(self, station: VPNManager, model: str | None = None) -> int:
        """Quota-per-IP at which a station should rotate (C3).

        Station N rotates ``rotation_stagger * (N - 1)`` requests earlier
        than station 1, so the two stations' quota walls never coincide —
        station 2 always crosses its threshold first and rotates while
        station 1 keeps serving (and vice versa on the next cycle).

        [Revue 19/08] The floor is 1, NEVER 0: with a small quota
        (quota_per_ip 15, stagger 2 → stations 4-6 compute a negative
        headroom) the old ``max(0, ...)`` made every request cross the
        threshold and re-queue a rotation per request. The floor keeps the
        quota wall at a sane distance; the caller (``on_request``) routes a
        degenerate threshold (== 1) through the THROTTLED kick instead of
        the unthrottled dual-clutch launch — pacing rotations instead of
        hot-looping them.

        [reliability P0] ``quota_per_ip`` (GUI « Quota / IP ») is the
        operator-controlled profile. An optional ``quota_per_ip_by_model``
        map can still cap a specific model when present, but it is no longer
        configured by default: the GUI value is the single proactive budget.

        [P3] Quand ``ip_quota.enabled`` est actif, le seuil est dynamique :
        ``profil - 20 %`` (le point où le headroom atteint la réserve de
        rotation). Le seuil fixe 150 n'est plus jamais utilisé.

        [quota-provider-only 2026-12-19] En mode ``provider`` (défaut),
        retourne 0 = aucun seuil local estimé : la rotation ne part que sur
        un refus réel du provider (429 / ledger), jamais sur un compteur.
        """
        try:
            _profile = self._quota.profile
        except Exception:
            _profile = getattr(self, "_quota_profile", None)
        if _profile is not None and not getattr(_profile, "estimate_enabled", False):
            return 0
        if getattr(self, "_quota_enabled", False):
            try:
                return max(1, int(self._quota.profile.rotation_at_used(model)))
            except Exception:
                pass
        base = station._quota_per_ip
        try:
            _mid = str(model or "").strip().lower()
            _profile = _yaml_get("ip_rotation", "quota_per_ip_by_model", {}) or {}
            if _mid and isinstance(_profile, dict):
                _raw = _profile.get(_mid)
                if _raw is not None:
                    _cap = int(_raw)
                    if _cap > 0:
                        base = min(base, _cap)
        except Exception:
            pass
        _qp = getattr(self, "_quality_preselection", None) or {}
        try:
            if _qp.get("enabled") and getattr(self, "quality", None) is not None:
                _host = str(getattr(station, "_current_host", "") or "")
                _q = self.quality.host_quality(_host) if _host else None
                if not _q:
                    # Fallback IP : WireGuard ne fournit pas toujours le
                    # hostname, mais la mesure tok/s par IP reste valable.
                    try:
                        _item = self.quality.get(
                            int(station._station), str(getattr(station, "_current_ip", "") or "unknown")
                        )
                        if _item.tps_n >= 3 and _item.tps_ewma is not None:
                            _q = {
                                "n": _item.tps_n,
                                "tps": _item.tps_ewma,
                                "slow": _item.is_slow_lane(time.monotonic()),
                            }
                    except Exception:
                        _q = None
                if isinstance(_q, dict) and int(_q.get("n") or 0) >= 3 and _q.get("tps") is not None:
                    _tps = float(_q["tps"])
                    _slow = float(_qp.get("slow_tps", 20.0))
                    _fast = float(_qp.get("fast_tps", 50.0))
                    if _q.get("slow") or _tps < _slow:
                        base = min(base, int(_qp.get("tier_c_quota", base)))
                    elif _tps < _fast:
                        base = min(base, int(_qp.get("tier_b_quota", base)))
        except Exception:
            pass
        return max(1, base - 10 - self._rotation_stagger * max(0, station._station - 1))

    def _plan_duplicate_rotation(self, model: str | None) -> bool:
        """Une IP partagée = quota partagé : on rotate tout sauf la meilleure."""
        groups = self._duplicate_ip_groups()
        if not groups:
            return False
        for _ip, stations in groups.items():
            candidates = [
                st for st in stations if self._station_id(st) not in getattr(self, "_draining_stations", set())
            ]
            if len(candidates) < 2:
                continue

            def _keep_key(st):
                try:
                    lease = self._quota.lease_for(model, st) if model else None
                except Exception:
                    lease = None
                spare_rank = 1 if self._is_spare(st) else 0
                if lease is None:
                    return (spare_rank, 0.0, 0.0, self._station_id(st))
                if getattr(self._quota.profile, "estimate_enabled", False):
                    return (spare_rank, -float(lease.headroom), 0.0, self._station_id(st))
                # Provider-only : le headroom estimé n'ordonne plus ; on garde
                # la station la plus fiable / rapide du groupe dupliqué.
                latency = float(lease.latency_ms) if lease.latency_ms is not None else 5000.0
                return (spare_rank, -float(lease.success_rate), latency, self._station_id(st))

            keeper = min(candidates, key=_keep_key)
            for st in candidates:
                if st is keeper:
                    continue
                sid = self._station_id(st)
                task = self._rotation_tasks.get(sid)
                if sid in self._pending or (task is not None and not task.done()):
                    # This station is already being rotated; another station
                    # in the same duplicate group can still be queued.
                    continue
                # [P0 2026-11-20] Ne marquer `_draining` QUE si la rotation
                # est réellement enfilée : `_launch_rotation` peut sortir sans
                # rien enfiler (délégation superviseur, rotation gelée,
                # single-flight), et le seul nettoyage est le `finally` de
                # `_rotate_station` — qui ne tourne que si une rotation part.
                # Seul un `False` explicite empêche le marquage (`None` =
                # double de test / sous-classe legacy, comportement historique).
                _queued = self._launch_rotation(st)
                if _queued is not False:
                    self._draining_stations.add(sid)
                    logger.warning(
                        "[free-ip] s%s partage l'IP %s avec s%s — rotation pour IP distincte",
                        sid,
                        getattr(st, "current_ip", "?"),
                        self._station_id(keeper),
                    )
                    return True
                logger.info(
                    "[free-ip] s%s: rotation non enfilée — station laissée en sélection",
                    sid,
                )
        return False

    def _ensure_proactive_ticker(self) -> None:
        """Start the periodic DRAINING-lease rotation ticker (idempotent).

        The planner used to run only after a served request, so an idle fleet
        never rotated: the next request could wake up on a fully exhausted
        pool (the 0/6 incident). This ticker closes that gap and makes
        rotation happen BEFORE the 429, as the correction plan requires.
        """
        task = getattr(self, "_proactive_task", None)
        if task is not None and not task.done():
            return
        if getattr(self, "_closing", False) or not getattr(
            self, "_rotation_planner_enabled", False
        ):
            return
        # ``set_stations`` is also called from synchronous tests/tools. There
        # is no ticker to start without a running loop; the next async start
        # will create it.
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._proactive_task = asyncio.create_task(self._proactive_loop())

    def _proactive_models(self) -> list[str]:
        """Models whose leases the ticker should evaluate."""
        models: list[str] = []
        last = str(getattr(self, "_last_model", "") or "").strip()
        if last:
            models.append(last)
        try:
            probe = _yaml_get("ip_registry", "allocator.probe_models", []) or []
        except Exception:
            probe = []
        for item in probe:
            name = str(item).strip()
            if name and name not in models:
                models.append(name)
        return models

    async def _proactive_loop(self) -> None:
        """Rotate DRAINING leases even when no request is flowing."""
        while not self._closing:
            try:
                interval = float(_yaml_get("ip_rotation", "proactive_tick_s", 60) or 60)
            except (TypeError, ValueError):
                interval = 60.0
            try:
                await asyncio.sleep(max(10.0, interval))
            except asyncio.CancelledError:
                return
            if self._closing:
                return
            try:
                for model in self._proactive_models():
                    self._plan_proactive_rotation(model)
            except asyncio.CancelledError:
                return
            except Exception:
                continue

    def _plan_proactive_rotation(self, model: str | None, station=None) -> None:
        """Applique le RotationPlanner (P4) après une requête servie.

        Le planner ne choisit que des IP ``draining``/au seuil. Sans spare, il
        impose une rotation à la fois ; avec spare, il demande une promotion
        (le pool reste honnête : pas de 7e egress configuré = pas de spare).
        """
        if not getattr(self, "_rotation_planner_enabled", False) or not model:
            return
        try:
            if self._plan_duplicate_rotation(model):
                return
            leases = self._quota.leases_for_model(model)
            if not leases:
                return
            active_count = 0
            _provider_only = not self._quota_profile.estimate_enabled
            _now_p = time.monotonic()
            for lease in leases:
                lease.refresh(self._quota_profile)
                if _provider_only:
                    if lease.selectable and not (
                        lease.blocked_until and lease.blocked_until > _now_p
                    ):
                        active_count += 1
                elif lease.selectable and lease.headroom > self._quota_profile.reserve_for(model):
                    active_count += 1
            decision = self._rotation_planner.plan(
                leases,
                active_count=max(1, active_count),
                qualified_spares=1 if self._spare_qualified(model) else 0,
                rotation_in_flight=self.any_rotation_in_flight(),
            )
            if decision is None:
                return
            target = self._station_by_id(decision.station)
            if target is None:
                return
            if decision.spare_used:
                self._spare_promoted = True
            # [P0 2026-11-20] Marquer `_draining` seulement si la rotation
            # part réellement (cf. le site duplicate-IP). Seul un `False`
            # explicite empêche le marquage (`None` = double de test).
            _queued = self._launch_rotation(target)
            if _queued is not False:
                self._draining_stations.add(int(decision.station))
            logger.info(
                "[free-ip] rotation planifiée s%s action=%s model=%s headroom=%d spare=%s queued=%s",
                decision.station,
                decision.action,
                decision.model,
                decision.headroom,
                decision.spare_used,
                _queued,
            )
            self._last_repair = decision.snapshot()
        except Exception:
            return

    def _station_by_id(self, sid: int):
        for st in self._stations:
            if self._station_id(st) == int(sid):
                return st
        return None

    def _is_spare(self, station) -> bool:
        try:
            return bool(getattr(self, "_spare_station", 0)) and self._station_id(station) == int(
                self._spare_station
            )
        except Exception:
            return False

    def _selection_stations(self) -> list:
        """Stations routables : spare exclu tant qu'il n'est pas promu."""
        out = []
        for st in self._stations:
            sid = self._station_id(st)
            if sid in getattr(self, "_draining_stations", set()):
                continue
            if self._is_spare(st) and not getattr(self, "_spare_promoted", False):
                continue
            out.append(st)
        return out

    def _spare_qualified(self, model: str | None = None) -> bool:
        if not getattr(self, "_spare_station", 0):
            return False
        st = self._station_by_id(self._spare_station)
        if st is None:
            return False
        if not self.station_usable(st, model=None):
            return False
        # Un spare qui partage l'IP d'une station active n'apporte aucun quota
        # neuf : il n'est pas « chaud » au sens quota.
        try:
            spare_ip = str(getattr(st, "current_ip", "") or "")
            if spare_ip and spare_ip != "unknown":
                for other in self._stations:
                    if other is st:
                        continue
                    if str(getattr(other, "current_ip", "") or "") == spare_ip:
                        return False
        except Exception:
            pass
        if model:
            ok, _ = self.model_usable(model, st)
            return ok
        return True

    def _duplicate_ip_groups(self) -> dict[str, list]:
        groups: dict[str, list] = {}
        for st in self._stations:
            try:
                ip = str(getattr(st, "current_ip", "") or "")
            except Exception:
                ip = ""
            if not ip or ip == "unknown":
                continue
            groups.setdefault(ip, []).append(st)
        return {ip: sts for ip, sts in groups.items() if len(sts) > 1}

    def _duplicate_station_count(self) -> int:
        return sum(max(0, len(sts) - 1) for sts in self._duplicate_ip_groups().values())

    def _maybe_demote_spare(self, forced_pool=None, model: str | None = None) -> None:
        """Le spare n'est promu que tant qu'aucune station active ne peut servir."""
        if not getattr(self, "_spare_promoted", False):
            return
        if getattr(self, "_draining_stations", None):
            return
        try:
            for st in self._stations:
                if self._is_spare(st):
                    continue
                if self._station_usable(
                    st, exclude_approaching=False, forced_pool=forced_pool, model=model
                ):
                    self._spare_promoted = False
                    return
        except Exception:
            pass

    # ── [reliability P0] santé IP par modèle ─────────────────────────────
    def _model_ip_state(
        self, model: str, station, ip: str | None = None, *, now: float | None = None, create: bool = True
    ) -> dict:
        """État borné par (modèle, station, IP). Fail-soft, jamais bloquant."""
        mid = str(model or "").strip().lower()
        try:
            sid = int(getattr(station, "_station", 0) or 0)
        except (TypeError, ValueError):
            sid = 0
        if ip is not None:
            ip = str(ip).strip()
            if ip.startswith("socks5:"):
                ip = None
        if ip is None:
            # [mimo 2026-11-06] Ne jamais indexer la santé modèle sur
            # ``socks5:<label>`` (identifiant logique, pas une IP). Tant que
            # l'egress n'est pas résolu, on renvoie un état éphémère : la
            # quarantaine sera posée dès qu'une IP réelle sera connue.
            try:
                ip = self._ledger_ip(station)
            except Exception:
                ip = ""
        if not ip or str(ip) == "unknown":
            if not create:
                return {}
            return {
                "ok": 0,
                "n429": 0,
                "consecutive_429": 0,
                "last_ok_at": 0.0,
                "last_429_at": 0.0,
                "blocked_until": 0.0,
                "last_status": None,
            }
        key = (mid, sid, str(ip))
        lock = getattr(self, "_model_ip_lock", None)
        health = getattr(self, "_model_ip_health", None)
        if not isinstance(health, dict):
            health = {}
            self._model_ip_health = health
        if lock is None:
            lock = threading.RLock()
            self._model_ip_lock = lock
        with lock:
            st = health.get(key)
            if not isinstance(st, dict):
                if not create:
                    return {}
                st = {
                    "ok": 0,
                    "n429": 0,
                    "consecutive_429": 0,
                    "last_ok_at": 0.0,
                    "last_429_at": 0.0,
                    "blocked_until": 0.0,
                    "last_status": None,
                }
                health[key] = st
                while len(health) > 4096:
                    health.pop(next(iter(health)))
            if now is not None:
                st["_test_now"] = float(now)
            return st

    def _recent_200_proof(
        self, model, station, ip=None, *, window_s: float = 300.0
    ) -> bool:
        """Un 200 réel récent existe-t-il pour ce couple (modèle, IP) ?

        [429-client 2026-12-17] Un 429 quota sans Retry-After fiable qui
        suit un 200 prouvé est un refus de rafale, pas un bucket journalier
        épuisé : la règle du ledger (cooldown court 120 s) doit aussi
        s'appliquer au lease et à ``egress_ip_state``. On lit du plus frais
        au plus persistant : état mémoire du pool, ledger persisté (survit
        au redémarrage), preuve client persistée. Fail-soft : toute erreur
        = pas de preuve (comportement historique).
        """
        mid = str(model or "").strip().lower()
        if not mid:
            return False
        try:
            state = self._model_ip_state(mid, station, ip, create=False)
            ok_at = float((state or {}).get("last_ok_at") or 0.0)
            if ok_at > 0 and (time.monotonic() - ok_at) <= window_s:
                return True
        except Exception:
            pass
        try:
            ledger = self._get_ledger()
            if ledger is not None:
                raw = self._ledger_ip(station, ip)
                if raw and raw != "unknown":
                    verdict = ledger.verdict(raw, mid) or {}
                    ok_wall = float(verdict.get("last_ok_at") or 0.0)
                    if ok_wall > 0 and (time.time() - ok_wall) <= window_s:
                        return True
        except Exception:
            pass
        try:
            from free import station_evidence as _evidence

            proof = _evidence.get(station, mid)
            if isinstance(proof, dict):
                at = float(proof.get("at") or 0.0)
                if at > 0 and (time.time() - at) <= window_s:
                    return True
        except Exception:
            pass
        return False

    def note_model_ip(
        self,
        model: str,
        station,
        status: int | None,
        *,
        ip: str | None = None,
        body=None,
        error_type: str = "",
        retry_after: float | None = None,
        format_ok: bool = True,
    ) -> None:
        """Enregistre un résultat réel pour un couple (modèle, IP).

        Règles P0 :
        * 200 : l'IP redevient saine, le compteur de 429 consécutifs repart à 0.
        * 429 : l'IP est enregistrée avec la date/heure de réutilisation
          **donnée par le provider** (ledger : ``Retry-After`` explicite,
          sinon reset journalier 00:00 UTC) et ne redevient jouable qu'à
          cette échéance. Aucun minuteur local ne la remplace
          (``bad_ip_ttl_s`` / ``quota_ip_block_s`` ne fixent plus la durée).

        [quota-ledger 2026-11-01] Le résultat alimente aussi le bucket
        journalier ``(IP, jour UTC)`` : un ``FreeUsageLimitError`` bloque
        l'IP jusqu'à son reset, un 429 transitoire sans Retry-After ne la
        bloque pas (aucune échéance connue).
        """
        mid = str(model or "").strip().lower()
        if not mid or station is None:
            return
        _provider_reset_at = self._ledger_note_result(
            mid,
            station,
            status,
            ip=ip,
            body=body,
            error_type=error_type,
            retry_after=retry_after,
            format_ok=format_ok,
        )
        # [024 Phase 1.5 / T316] Un vrai quota 429 marque l'IP `spent` dans
        # `egress_ip_state` (refus d'admission jusqu'au reset). [T322] Un 429
        # dont la requête est non conforme marque l'IP `burned` 24 h, sans
        # toucher au quota (constitution XVIII). Fail-soft.
        self._note_ip_state_quota(
            mid,
            station,
            ip,
            body,
            error_type,
            retry_after,
            format_ok=format_ok,
            status=status,
        )
        try:
            now = time.monotonic()
            st = self._model_ip_state(mid, station, ip, now=now)
            code = int(status or 0)
            if code in (200, 429):
                self._note_egress_outcome(station, code)
            with (getattr(self, "_model_ip_lock", None) or threading.Lock()):
                st["last_status"] = code
                if 200 <= code < 300:
                    st["ok"] = int(st.get("ok") or 0) + 1
                    st["consecutive_429"] = 0
                    st["last_ok_at"] = now
                    st["blocked_until"] = 0.0
                    # [stations-fix] Un 200 observé sur l'IP courante lève aussi
                    # le bad-mark par station (`bad_until`) : sinon une station
                    # dont le tunnel répond restait affichée non utilisable
                    # jusqu'à l'expiration du marqueur (34-36 s observés en
                    # live), alors même que la preuve client venait d'être
                    # renouvelée. On ne touche pas un marqueur posé pour une
                    # IP précédente (le 200 porte sur l'IP résolue ici).
                    try:
                        _eff_ip = str(
                            ip or getattr(station, "current_ip", "") or ""
                        ).strip()
                        # Lecture directe de l'état par station : `_per_station`
                        # ré-ancre l'IP et lève lui-même le marqueur d'une IP
                        # précédente, ce qui masquerait la portée du 200.
                        _sid = int(getattr(station, "_station", 0) or 0)
                        _per = (getattr(self, "_per", None) or {}).get(_sid)
                        if _per is None and _sid:
                            _per = self._per_station(station)
                        if (
                            _eff_ip
                            and _per is not None
                            and str(_per.get("last_confirmed_ip") or "") == _eff_ip
                            and (_per.get("bad_until") or _per.get("bad_cause"))
                        ):
                            _per["bad_until"] = 0.0
                            _per["bad_cause"] = None
                            _per["degraded_override"] = False
                            self._dirty_state = True
                    except Exception:
                        pass
                    # [fleet-guard 2026-11-03] A real client 200 is the
                    # strongest egress proof there is. It must clear a
                    # ``tunnel_down`` set by a synthetic probe that timed out
                    # because the tunnel was busy generating. Without this,
                    # a burst of concurrent requests made the watchdog kill
                    # the only healthy station and rotate away a live IP.
                    try:
                        station._egress_state = "tunnel_up_full"
                        station._last_effective_ok_at = now
                        station._egress_failures = 0
                        station._egress_dead_since = None
                    except Exception:
                        pass
                    try:
                        self.clear_egress_park(station)
                    except Exception:
                        pass
                    self._note_health_probe(station, True)
                    # [024 option 2] La preuve 200 la plus récente prime sur un
                    # `spent` antérieur : lever la barrière dure T317 pour que
                    # l'IP prouvée redevienne sélectionnable tout de suite.
                    self._clear_ip_state_quota_on_success(station, ip)
                    try:
                        self._quota.note_success(mid, station, ip=str(ip or ""), now=now)
                    except Exception:
                        pass
                    # Une réussite prouve que le modèle répond : on lève le
                    # backoff global et on purge les vieux 429 du modèle.
                    try:
                        self._model_global_until.pop(mid, None)
                        self._model_429_events.pop(mid, None)
                    except Exception:
                        pass
                    return
                if code != 429:
                    return
                st["n429"] = int(st.get("n429") or 0) + 1
                st["consecutive_429"] = int(st.get("consecutive_429") or 0) + 1
                st["last_429_at"] = now
                # [2026-12-13 — contrat provider] L'IP est enregistrée avec
                # la date/heure de réutilisation donnée par le provider
                # (``_provider_reset_at``, wall-clock renvoyé par le
                # ledger) et ne redevient jouable qu'à cette échéance.
                # Même échéance convertie sur l'horloge monotone pour le
                # lease quota et la quarantaine pool. Aucun minuteur local
                # (``bad_ip_ttl_s`` / ``quota_ip_block_s``) ne fixe la
                # durée : sans échéance provider connue, pas de blocage
                # temporel inventé (le lease passe seulement non
                # sélectionnable ; la rotation change d'IP immédiatement).
                _quota_429 = False
                try:
                    _quota_429 = bool(is_free_usage_error(str(error_type or ""), body))
                except Exception:
                    _quota_429 = False
                _reset_mono: float | None = None
                if _provider_reset_at is not None:
                    try:
                        _reset_mono = now + max(
                            0.0, float(_provider_reset_at) - time.time()
                        )
                    except (TypeError, ValueError):
                        _reset_mono = None
                elif _quota_429:
                    # Ledger absent/désactivé mais quota prouvé par le
                    # corps : échéance provider de repli (Retry-After
                    # explicite, sinon reset journalier 00:00 UTC).
                    try:
                        _ra_fb = float(retry_after or 0.0)
                    except (TypeError, ValueError):
                        _ra_fb = 0.0
                    # [429-client 2026-12-17] Un Retry-After absent ou
                    # tronqué au plafond opencode (1200 s) ne distingue
                    # plus un reset journalier d'un refus de rafale. Si
                    # l'IP vient de servir (200 prouvé ≤300 s), re-test
                    # court (120 s) au lieu d'un parcage 1200 s/minuit.
                    try:
                        from free.quota_ledger import (
                            _CAPPED_RETRY_AFTER_S as _CAP_FB,
                            provider_reset_at as _pra,
                        )
                    except Exception:
                        _CAP_FB, _pra = 1200.0, None
                    _ra_untrusted_fb = _ra_fb <= 0 or _ra_fb >= float(_CAP_FB)
                    try:
                        _recent_fb = bool(
                            self._recent_200_proof(mid, station, ip)
                        )
                    except Exception:
                        _recent_fb = False
                    if _ra_untrusted_fb and _recent_fb:
                        _reset_mono = now + 120.0
                    elif _pra is None:
                        _reset_mono = None
                    else:
                        try:
                            _reset_mono = now + max(
                                0.0, _pra(_ra_fb, now=time.time()) - time.time()
                            )
                        except Exception:
                            _reset_mono = None
                elif retry_after:
                    # 429 transitoire avec Retry-After explicite : même
                    # échéance provider, convertie en monotone.
                    try:
                        _reset_mono = now + max(0.0, float(retry_after))
                    except (TypeError, ValueError):
                        _reset_mono = None
                if _reset_mono is not None:
                    st["blocked_until"] = max(
                        float(st.get("blocked_until") or 0.0), _reset_mono
                    )
                self._note_health_probe(station, False, cause="429")
                # [quota-provider-only] Un 429 transitoire sans échéance
                # provider ni motif quota ne prouve rien sur le quota de
                # l'IP : ne pas empoisonner le lease (le prochain essai
                # prouve). Tout refus provider (quota ou Retry-After) passe.
                if _reset_mono is not None or _quota_429:
                    try:
                        self._quota.note_429(
                            mid,
                            station,
                            ip=str(ip or ""),
                            now=now,
                            reset_at_monotonic=_reset_mono,
                        )
                    except Exception:
                        pass
                # Détection modèle global : 429 sur plusieurs IP distinctes
                # dans une fenêtre courte. Une IP neuve ne réglera rien.
                try:
                    window = float(_yaml_get("ip_rotation", "model_global_429_window_s", 60) or 60)
                except (TypeError, ValueError):
                    window = 60.0
                try:
                    min_ips = int(_yaml_get("ip_rotation", "model_global_429_min_ips", 3) or 3)
                except (TypeError, ValueError):
                    min_ips = 3
                try:
                    cooldown = float(_yaml_get("ip_rotation", "model_global_cooldown_s", 60) or 60)
                except (TypeError, ValueError):
                    cooldown = 60.0
                events = self._model_429_events.get(mid)
                if not isinstance(events, deque):
                    events = deque(maxlen=128)
                    self._model_429_events[mid] = events
                _ip = str(ip or getattr(station, "current_ip", "") or "unknown")
                events.append((now, _ip))
                while events and now - float(events[0][0]) > max(1.0, window):
                    events.popleft()
                distinct = {str(e[1]) for e in events if now - float(e[0]) <= max(1.0, window)}
                if len(distinct) >= max(2, min_ips):
                    # [2026-11-01] Do not impose a model-global cooldown while
                    # at least one usable station still has a fresh bucket:
                    # the 429s may all come from exhausted IPs (the fresh-IP
                    # chain probes many of them), and a global cooldown would
                    # block the one station that can still serve.
                    try:
                        if getattr(self, "_stations", None) and not self.all_usable_buckets_exhausted(mid):
                            return
                    except Exception:
                        pass
                    self._model_global_until[mid] = now + max(1.0, cooldown)
        except Exception:
            return

    def model_ip_block_remaining(self, model: str, station, *, ip: str | None = None) -> float:
        """Secondes de quarantaine restantes pour (modèle, station/IP)."""
        try:
            st = self._model_ip_state(model, station, ip, create=False)
            return max(0.0, float(st.get("blocked_until") or 0.0) - time.monotonic())
        except Exception:
            return 0.0

    def model_ip_bad(self, model: str, station, *, ip: str | None = None) -> bool:
        return self.model_ip_block_remaining(model, station, ip=ip) > 0.0

    def model_recovery_due(
        self, model: str, station, *, ip: str | None = None
    ) -> tuple[bool, str]:
        """Recovery candidate for a station tunnel that is up but not serving.

        The public usability verdict is intentionally strict. Recovery needs
        a broader, selector-independent question: is there a real model/IP
        block worth testing through this station's own tunnel, or is this
        station merely awaiting its first client proof? This deliberately
        includes the client-reserve gate, because a reserve-held IP can be
        proven through the tunnel without being exposed to client traffic.
        It excludes a station whose tunnel is not up.

        Returns ``(due, reason)``. Fail-soft per gate.
        """
        try:
            if not _station_is_up(station):
                return False, "tunnel-not-up"
        except Exception:
            return False, "tunnel-not-up"
        _mid = str(model or "").strip().lower()
        if not _mid:
            return False, "model-empty"
        _ip = str(ip or getattr(station, "current_ip", "") or "").strip()

        # Reserve is a serving restriction, not evidence that the IP is bad.
        # A tunnel-up station outside the reserve still needs a bounded
        # recovery probe; a 200 proves allocation quality without admitting
        # traffic while the reserve gate remains in _station_usable().
        try:
            if int(getattr(station, "_station", 0) or 0) > 0 and _ip and not _reserve_allows(_ip):
                return True, "quota=reserve"
        except Exception:
            pass

        try:
            if self.model_blocked(_mid, station, ip=_ip or None):
                return True, "model-blocked"
        except Exception:
            pass
        try:
            _ok, _why = self.model_usable(_mid, station)
            if not _ok and _why not in ("station-unusable",):
                return True, str(_why or "model-unusable")
            if not _ok and _why == "station-unusable":
                # model_usable() collapses the model=None usable check into
                # this reason. Ask for the precise reason before deciding.
                _reason = self._non_routable_reason(station, _mid)
                if _reason:
                    return True, str(_reason)
        except Exception:
            pass
        return False, "not-due"

    def model_blocked(self, model: str, station, *, ip: str | None = None) -> bool:
        """Vrai si (modèle, IP) est fermé par un blocage horloge/ledger.

        Couvre la quarantaine pool (``blocked_until``), le lease quota
        (``quota-blocked``/``bad-ip``), le bucket journalier épuisé, le
        bad-mark par station (``bad_until`` encore actif) et l'IP
        spent/burned — toutes les portes de ``_station_usable`` qui
        excluent silencieusement la station : si la re-sonde ne les voit
        pas, plus personne ne re-teste l'IP et la station reste non
        utilisable indéfiniment malgré un tunnel sain (observé en live).
        ``unproven`` (aucune preuve ledger) n'est PAS un blocage : une IP
        jamais testée doit être sondée par la preuve à la connexion, pas
        re-sondée en boucle. Fail-soft : chaque porte est évaluée dans son
        propre garde ; une erreur sur l'une ne masque pas les autres.
        (La sélection reste autoritaire ; ceci ne fait que déclencher
        une sonde.)
        """
        try:
            if self.model_ip_bad(model, station, ip=ip):
                return True
        except Exception:
            pass
        try:
            if getattr(self, "_quota_enabled", False):
                _src = getattr(self, "_quota", None)
                if _src is not None:
                    _ok, _why = _src.model_usable(model, station, ip=ip)
                    if not _ok and _why in ("quota-blocked", "bad-ip", "exhausted"):
                        return True
        except Exception:
            pass
        try:
            _lok, _lwhy = self._ledger_usable(model, station, ip=ip)
            if not _lok and _lwhy == "daily-bucket-exhausted":
                return True
        except Exception:
            pass
        # Bad-mark par station encore actif : porte de `_station_usable`
        # (sauf override dégradé). Sans ceci, une station bad-markée pour
        # une cause que le lease/ledger ne voient pas n'est jamais re-sondée.
        try:
            _per = self._per_station(station)
            _bu = float(_per.get("bad_until") or 0.0)
            if _bu and _bu > time.monotonic() and not _per.get("degraded_override"):
                return True
        except Exception:
            pass
        # IP spent/burned : porte dure de `_station_usable` (jusqu'à
        # minuit UTC pour le quota). La re-sonde tranche : un 200 lève le
        # spent (note_model_ip), un 429 le confirme — dans les deux cas
        # l'IP re-testée est la seule juge, jamais une autre.
        try:
            _ip = str(ip or getattr(station, "current_ip", "") or "").strip()
            if _ip and _ip in self._spent_egress_ips():
                return True
        except Exception:
            pass
        return False

    def note_model_global_cooldown(self, model: str, seconds: float) -> None:
        """Pose/étend un cooldown global pour un modèle.

        [fix 2026-11-01] Un `FreeUsageLimitError` upstream porte souvent un
        `Retry-After` long (heures). L'ancien backoff global ne retenait que
        60 s : le proxy relançait des rotations/AUTH toutes les minutes alors
        que l'amont avait explicitement dit « quota épuisé ». On honore le
        délai annoncé (borné 24 h) pour arrêter le churn, comme le client
        officiel qui affiche le refus sans tourner en boucle.
        """
        mid = str(model or "").strip().lower()
        if not mid:
            return
        try:
            sec = max(0.0, min(86400.0, float(seconds or 0.0)))
        except (TypeError, ValueError):
            return
        if sec <= 0:
            return
        try:
            until = getattr(self, "_model_global_until", None)
            if not isinstance(until, dict):
                until = {}
                self._model_global_until = until
            now = time.monotonic()
            until[mid] = max(float(until.get(mid, 0.0) or 0.0), now + sec)
        except Exception:
            pass

    def model_global_remaining(self, model: str) -> float:
        """Secondes de backoff modèle global restantes (0 si aucun)."""
        mid = str(model or "").strip().lower()
        try:
            until = float((getattr(self, "_model_global_until", {}) or {}).get(mid, 0.0) or 0.0)
        except (TypeError, ValueError):
            return 0.0
        now = time.monotonic()
        if until <= now:
            try:
                (getattr(self, "_model_global_until", {}) or {}).pop(mid, None)
            except Exception:
                pass
            return 0.0
        return max(0.0, until - now)

    def model_global_status(self) -> list[dict]:
        """Backoffs modèle globaux actifs (429 sur plusieurs IP)."""
        out: list[dict] = []
        try:
            now = time.monotonic()
            for mid, until in list((getattr(self, "_model_global_until", {}) or {}).items()):
                rem = max(0.0, float(until or 0.0) - now)
                if rem > 0:
                    out.append({"model": mid, "remaining_s": round(rem, 1)})
        except Exception:
            return []
        return out

    def clear_model_global(self, model: str | None = None) -> int:
        """Purge le backoff modèle global (tous ou un modèle).

        ``clear_quota_buckets`` ne touche que le ledger d'IP ; ce backoff-ci
        vit en mémoire et peut continuer à fabriquer des 429 locaux après un
        clear. Rend le nombre d'entrées supprimées.
        """
        until = getattr(self, "_model_global_until", None)
        if not isinstance(until, dict):
            return 0
        mid = str(model or "").strip().lower()
        try:
            if mid:
                return 1 if until.pop(mid, None) is not None else 0
            count = len(until)
            until.clear()
            return count
        except Exception:
            return 0

    def model_ip_status(self, limit: int = 40) -> list[dict]:
        """Vue bornée pour l'observabilité (modèle, station, IP, état)."""
        out: list[dict] = []
        try:
            now = time.monotonic()
            health = getattr(self, "_model_ip_health", {}) or {}
            # Purge défensive des anciennes clés ``socks5:*`` (créées avant
            # le correctif d'indexation) : elles ne doivent plus apparaître
            # dans la vue santé ni dans les décisions de rotation.
            for old_key in [k for k in health if len(k) >= 3 and str(k[2]).startswith("socks5:")]:
                health.pop(old_key, None)
            items = list(health.items())[-max(1, int(limit)) :]
            for (mid, sid, ip), st in items:
                out.append(
                    {
                        "model": mid,
                        "station": sid,
                        "ip": ip,
                        "ok": int(st.get("ok") or 0),
                        "n429": int(st.get("n429") or 0),
                        "consecutive_429": int(st.get("consecutive_429") or 0),
                        "blocked_s": max(0.0, float(st.get("blocked_until") or 0.0) - now),
                        "last_status": st.get("last_status"),
                    }
                )
        except Exception:
            return []
        return out

    # ── [reliability P0] concurrence par (modèle, station) ───────────────
    def _model_slot_limit(self) -> int:
        try:
            return max(1, min(int(_yaml_get("ip_rotation", "max_inflight_per_model_ip", 2) or 2), 8))
        except (TypeError, ValueError):
            return 2

    def _model_slot(self, model: str, station) -> asyncio.Semaphore:
        mid = str(model or "").strip().lower()
        try:
            sid = int(getattr(station, "_station", 0) or 0)
        except (TypeError, ValueError):
            sid = 0
        limit = self._model_slot_limit()
        key = (mid, sid, limit)
        slots = getattr(self, "_model_slots", None)
        if not isinstance(slots, dict):
            slots = {}
            self._model_slots = slots
        sem = slots.get(key)
        if sem is None:
            sem = asyncio.Semaphore(limit)
            slots[key] = sem
        return sem

    async def acquire_model_slot(self, model: str, station):
        """Acquiert une place de concurrence (modèle, station).

        [P0 2026-11-10] Fail-closed par défaut : au timeout, lève
        ``ModelSlotTimeout`` au lieu de rendre ``None``. Le fail-open
        contournait ``max_inflight_per_model_ip`` sous rafale (160 flux
        observés sur deux IP) et brûlait le quota plus vite que la rotation.
        ``ip_rotation.model_slot_fail_closed: false`` restaure l'ancien
        comportement pour un déploiement qui en dépend.
        """
        _t0 = time.monotonic()
        try:
            sem = self._model_slot(model, station)
            try:
                timeout = float(_yaml_get("ip_rotation", "model_slot_wait_s", 20) or 20)
            except (TypeError, ValueError):
                timeout = 20.0
            await asyncio.wait_for(sem.acquire(), timeout=max(0.1, timeout))
            _waited = time.monotonic() - _t0
            try:
                self._slot_wait_ms.append(round(_waited * 1000.0, 1))
            except Exception:
                pass
            if _waited >= 2.0:
                logger.info(
                    "[free-ip] model slot wait %.1fs model=%s station=%s",
                    _waited,
                    model,
                    getattr(station, "_station", "?"),
                )
            return sem
        except TimeoutError:
            _waited = time.monotonic() - _t0
            try:
                self._slot_timeouts += 1
                self._slot_wait_ms.append(round(_waited * 1000.0, 1))
            except Exception:
                pass
            try:
                fail_closed = bool(
                    _yaml_get("ip_rotation", "model_slot_fail_closed", True)
                )
            except Exception:
                fail_closed = True
            if fail_closed:
                try:
                    self._slot_rejections = int(
                        getattr(self, "_slot_rejections", 0) or 0
                    ) + 1
                except Exception:
                    pass
                try:
                    retry_after = float(
                        _yaml_get("ip_rotation", "model_slot_retry_after_s", 2) or 2
                    )
                except (TypeError, ValueError):
                    retry_after = 2.0
                logger.warning(
                    "[free-ip] model slot timeout %.1fs model=%s station=%s "
                    "→ admission refusée (fail-closed, retry-after %ss)",
                    _waited,
                    model,
                    getattr(station, "_station", "?"),
                    int(max(1.0, retry_after)),
                )
                raise ModelSlotTimeout(model, station, _waited, retry_after) from None
            logger.warning(
                "[free-ip] model slot timeout %.1fs model=%s station=%s → fail-open",
                _waited,
                model,
                getattr(station, "_station", "?"),
            )
            return None
        except Exception:
            return None

    def release_model_slot(self, token) -> None:
        if token is None:
            return
        try:
            token.release()
        except Exception:
            pass

    def slot_wait_stats(self) -> dict[str, Any]:
        """Distribution des attentes de slot (T026)."""
        try:
            values = sorted(float(v) for v in getattr(self, "_slot_wait_ms", None) or [])
        except Exception:
            values = []

        def _pct(p: float) -> float | None:
            if not values:
                return None
            idx = min(len(values) - 1, int(len(values) * p))
            return round(values[idx], 1)

        return {
            "samples": len(values),
            "p50_ms": _pct(0.50),
            "p95_ms": _pct(0.95),
            "max_ms": round(values[-1], 1) if values else None,
            "timeouts": int(getattr(self, "_slot_timeouts", 0) or 0),
            "rejections": int(getattr(self, "_slot_rejections", 0) or 0),
            "limit": int(self._model_slot_limit()),
        }

    @asynccontextmanager
    async def model_slot(self, model: str, station):
        """Contexte de concurrence par (modèle, station).

        [P0] Le timeout lève ``ModelSlotTimeout`` (fail-closed) sauf si
        ``ip_rotation.model_slot_fail_closed`` est explicitement false.
        """
        token = await self.acquire_model_slot(model, station)
        try:
            yield token
        finally:
            self.release_model_slot(token)

    def on_quality_completion(self, station: VPNManager, ip: str, *, success: bool = True) -> None:
        """Rotation anticipée sur perte de débit (GUI `quality_rotation`).

        Appelé en fin de flux après `QualityRegistry.observe_completion`.
        Déclencheurs : slow lane (tok/s < floor ou TTFB > plafond après N
        mesures), ou tendance tok/s en baisse. Garde-fous : min_requests,
        anti-flap du moteur latence, et pause si la flotte entière est lente.
        """
        cfg = self._quality_rotation
        if not isinstance(cfg, dict) or not cfg.get("enabled"):
            return
        if not success or self.quality is None:
            return
        try:
            sid = int(station._station)
        except Exception:
            return
        ip = str(ip or "unknown")
        try:
            per = self._per_station(station)
            if int(per.get("request_count") or 0) < int(cfg.get("min_requests", 10)):
                return
            _item = self.quality.get(sid, ip)
            if max(int(_item.tps_n), int(_item.ttfb_n)) < int(cfg.get("min_samples", 3)):
                return
        except Exception:
            return
        try:
            slow = self.quality.is_slow_lane(sid, ip)
            trend = self.quality.is_degrading(sid, ip, float(cfg.get("trend_pct", 25.0)))
            ttfb_high = self.quality.is_ttfb_high(sid, ip, float(cfg.get("ttfb_ceiling_ms", 8000.0)))
        except Exception:
            return
        if not (slow or trend or ttfb_high):
            return
        if isinstance(station, Socks5Endpoint) and not getattr(station, "managed", False):
            # Un proxy statique non managé n'a pas d'egress à tourner : la
            # rotation qualité ne peut pas s'appliquer.
            logger.debug(
                "[quality-rotate] %s non managed — rotation ignorée", getattr(station, "pid", "?")
            )
            return
        try:
            _socks5 = bool(getattr(self, "socks5_mode", False))
            if _socks5:
                active = [
                    ep
                    for ep in self._socks5_enabled_eps()
                    if self._socks5_usable(ep, exclude_approaching=False)
                ]
            else:
                active = [
                    s for s in self._stations if self._station_usable(s, exclude_approaching=False)
                ]
        except Exception:
            active = (
                list(self._socks5_enabled_eps())
                if bool(getattr(self, "socks5_mode", False))
                else list(self._stations)
            )
        active_n = max(1, len(active))
        try:
            slow_n = 0
            for s in active:
                _active_ip = getattr(s, "current_ip", None) or getattr(s, "_current_ip", None)
                if _active_ip and self.quality.is_slow_lane(
                    int(s._station), str(_active_ip)
                ):
                    slow_n += 1
        except Exception:
            slow_n = 0
        # Pause si toute la flotte (ou tout sauf une) est lente : le goulot
        # est l'upstream, pas l'IP ; rotationner ne ferait que brûler du quota.
        _guard = max(1, int(cfg.get("global_slow_guard", 2)))
        if slow_n >= max(_guard, active_n - 1):
            logger.debug(
                "[quality-rotate] s%s paused — global slow %d/%d", sid, slow_n, active_n
            )
            return
        _now = time.monotonic()
        _cap = max(0, int(cfg.get("max_per_hour", 6)))
        self._quality_rotations = [t for t in self._quality_rotations if _now - t < 3600.0]
        if _cap and len(self._quality_rotations) >= _cap:
            logger.debug(
                "[quality-rotate] s%s skipped — cap %d/h atteint", sid, _cap
            )
            return
        # Cooldown par station : même si le moteur latence est désactivé (cas
        # par défaut, les deux options sont indépendantes), une station ne
        # peut pas être tournée en boucle sur le même signal lent.
        if not isinstance(getattr(self, "_quality_rot_last_sid", None), dict):
            self._quality_rot_last_sid = {}
        _last_sid = float(self._quality_rot_last_sid.get(sid, 0.0) or 0.0)
        if _last_sid and _now - _last_sid < 600.0:
            logger.debug("[quality-rotate] s%s skipped — cooldown qualité", sid)
            return
        eng = getattr(self, "latency_engine", None)
        _eng_on = bool(getattr(getattr(eng, "cfg", None), "enabled", False))
        if _eng_on and eng is not None and hasattr(eng, "can_soft_rotate"):
            try:
                ok, reason = eng.can_soft_rotate(sid, active_n)
            except Exception:
                ok, reason = True, ""
            if not ok:
                logger.debug("[quality-rotate] s%s skipped — %s", sid, reason)
                return
        self._quality_rotations.append(_now)
        self._quality_rot_last_sid[sid] = _now
        logger.info(
            "[quality-rotate] s%s ip=%s slow=%s trend=%s ttfb=%s req=%d/%d → rotation",
            sid,
            ip,
            slow,
            trend,
            ttfb_high,
            int(per.get("request_count") or 0),
            int(station._quota_per_ip or 0),
        )
        if isinstance(station, Socks5Endpoint):
            # WARP managé : la rotation qualité réutilise le rotateur WARP
            # (même single-flight/cooldown que la rotation quota).
            try:
                started = self._request_warp_rotation(station, "quality")
            except Exception:
                started = False
            logger.info(
                "[quality-rotate] %s rotation WARP %s",
                getattr(station, "pid", "?"),
                "demandée" if started else "non démarrée",
            )
            return
        _geo = getattr(station, "_geo_forced_pool", None)
        if _geo is None:
            self._launch_rotation(station)
        else:
            self._launch_rotation(station, forced_pool=_geo)

    # ── [PC-10 audit 2026-09-08] bad-mark par cause + garde N-2 ──

    def _load_bad_ttl_by_cause(self, cfg: dict) -> None:
        """Charge ``bad_ttl_by_cause`` : cause → TTL secondes (None = legacy).

        Invalide → warning + entrée ignorée (jamais d'écrasement silencieux).
        """
        table: dict = {}
        try:
            raw = (cfg or {}).get("bad_ttl_by_cause")
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if v is None:
                        table[str(k)] = None
                        continue
                    try:
                        table[str(k)] = max(0.0, min(3600.0, float(v)))
                    except (TypeError, ValueError):
                        logger.warning(
                            "[pool-config] bad_ttl_by_cause[%r]=%r invalide — ignoré",
                            k,
                            v,
                        )
        except Exception:
            pass
        self._bad_ttl_by_cause = table

    def _bad_ttl_for(self, cause) -> float:
        """TTL du bad-mark selon la cause ; ``_bad_ttl`` legacy sinon."""
        try:
            table = getattr(self, "_bad_ttl_by_cause", None) or {}
            if cause is not None and cause in table:
                v = table[cause]
                if v is None:
                    return self._bad_ttl
                return max(0.0, float(v))
        except Exception:
            pass
        return self._bad_ttl

    def _pool_floor(self) -> int:
        """Éligibles minimums : max(2, N-2) borné à [1, N] (garde anti-1/6)."""
        try:
            # [audit 2026-10-30] Disabled stations are not part of the floor:
            # 4 stations with 2 disabled used to require 2/2 eligible, so a
            # single 429 forced degraded_override and served the burned IP.
            n = sum(1 for st in self._stations if not getattr(st, "_disabled", False))
        except Exception:
            n = 1
        if n < 1:
            return 1
        return max(1, min(n, max(2, n - 2)))

    def _degraded_rank(self, station) -> int:
        """0 = saine, 1 = servable dégradée (dernier recours au tri).

        [fix 2026-11-01] ``SUSPECT`` (un probe raté, pas encore en réparation)
        reste servable mais ne doit pas passer devant une station ``USABLE``.
        """
        return degraded_rank(
            station,
            per_state=getattr(self, "_per", None),
            health_registry=getattr(self, "_station_health", None),
        )

    def _apply_bad_mark(self, target, cause: str) -> None:
        """Pose un bad-mark par cause + garde N-2 (jamais < floor éligibles).

        La station marquée qui ferait passer le pool sous le plancher est
        convertie en « servable dégradé » : le marqueur est posé (traçable
        via bad_cause) mais la station reste servie — dernier recours au
        tri (cf. _degraded_rank). Log ``[pool] invariant_n2``.
        Voie SOCKS5 statique : pas de garde inter-familles (C1 dédié déjà
        appliqué par les appelants), marqueur + cause seulement.
        """
        try:
            per = self._per_station(target)
        except Exception:
            return
        try:
            ttl = self._bad_ttl_for(cause)
        except Exception:
            ttl = self._bad_ttl
        _socks5_override = False
        if isinstance(target, Socks5Endpoint) and cause == "timeout":
            # [fiab 2026-11-06] Même garde N-2 que les stations Docker : au
            # plancher, le marqueur reste traçable mais la station continue
            # d'être servie (degraded_override), sinon une vague de timeouts
            # peut encore réduire la flotte à 1 candidat.
            try:
                _enabled = self._socks5_enabled_eps()
                _floor = min(3, max(1, len(_enabled) - 1))
                _healthy = self._socks5_healthy_others(target)
                _socks5_override = _healthy < _floor
            except Exception:
                _socks5_override = False
        per["bad_until"] = time.monotonic() + ttl
        per["bad_cause"] = cause
        per["degraded_override"] = _socks5_override
        self._dirty_state = True
        if isinstance(target, Socks5Endpoint):
            if _socks5_override:
                try:
                    logger.warning(
                        "[pool] invariant_n2 socks5 gardé sur %s (cause=%s) — %d/%d sains",
                        getattr(target, "pid", "?"),
                        cause,
                        self._socks5_healthy_others(target),
                        min(3, max(1, len(self._socks5_enabled_eps()) - 1)),
                    )
                except Exception:
                    pass
            if getattr(target, "managed", False) and (
                cause in ("rate_limit", "quota")
                or (bool(getattr(self, "socks5_mode", False)) and cause == "timeout")
            ):
                try:
                    self._request_warp_rotation(target, cause)
                except Exception:
                    pass
            return
        # [6/6] Un timeout pendant que la station prouve encore des 200
        # (preuves client fraîches, ledger chaud) ne doit JAMAIS la retirer
        # du routage : les signaux tardifs d'une rafale morte la re-marquent
        # en boucle après chaque 200 qui lève le marqueur, et elle clignote
        # non-utilisable alors qu'elle sert. Le compteur d'échecs du ledger
        # gardera la vérité (3 échecs consécutifs = dead) : ici, un 200
        # récent sur l'IP courante vaut preuve de vie — on garde le marqueur
        # traçable mais dégradé (servable en dernier recours), jamais bloquant.
        if cause == "timeout":
            try:
                _cur_ip = str(getattr(target, "current_ip", "") or "").strip()
                _fresh_proof = False
                for _m in ("deepseek-v4.1-flash-free", "muse-ember-1.1-free", "mimo-v2.6-flash-free"):
                    _lok, _lwhy = self._ledger_usable(_m, target)
                    if _lok:
                        _fresh_proof = True
                        break
                if _fresh_proof and _cur_ip:
                    per["degraded_override"] = True
                    try:
                        self.save_pool_state()
                    except Exception:
                        pass
                    return
            except Exception:
                pass
        # Éligibilité APRÈS marque (sans l'override courant : il est recalculé).
        per["degraded_override"] = False
        try:
            elig = sum(1 for st in self._stations if self._station_usable(st, exclude_approaching=False))
        except Exception:
            return
        floor = self._pool_floor()
        if elig < floor:
            per["degraded_override"] = True
            try:
                sid = getattr(target, "_station", "?")
            except Exception:
                sid = "?"
            logger.warning(
                "[pool] invariant_n2 gardé sur s%s (cause=%s) — %d/%d éligibles (plancher %d)",
                sid,
                cause,
                elig,
                len(self._stations),
                floor,
            )
        else:
            per["degraded_override"] = False
        try:
            self.save_pool_state()
        except Exception:
            pass

    def _request_warp_rotation(self, endpoint: Socks5Endpoint, cause: str) -> bool:
        rotator = getattr(self, "_warp_rotator", None)
        if rotator is None:
            return False
        # WARP IPv4 sort d'un pool NAT partagé : recréer le conteneur pour
        # chercher un autre /32 est inefficace et détruit aussi le /64 IPv6
        # unique de la station. La famille IPv6 porte la rotation.
        if bool(getattr(endpoint, "managed", False)) and not bool(
            getattr(endpoint, "ipv6", False)
        ):
            logger.debug(
                "[warp-rotate] skip IPv4 NAT endpoint %s (rotation owned by IPv6 sibling)",
                getattr(endpoint, "label", "?"),
            )
            return False
        return rotator.request_rotation(endpoint, self, self._persist_socks5_egress)

    def _available_fallback_providers(self) -> set[str]:
        """Providers de repli réellement servables (hors WARP/static)."""
        out: set[str] = set()
        try:
            for ep in self._socks5_enabled_eps():
                provider = str(getattr(ep, "provider", "") or "").strip().lower()
                if provider in ("", "warp", "static"):
                    continue
                try:
                    if not self._socks5_usable(ep, exclude_approaching=False):
                        continue
                except Exception:
                    pass
                out.add(provider)
        except Exception:
            return set()
        return out

    def fallback_snapshot(self) -> dict[str, Any]:
        policy = getattr(self, "_fallback_policy", None)
        return policy.snapshot() if policy is not None else {}

    def _other_managed_usable(self, endpoint, ledger) -> bool:
        """Au moins un autre endpoint managé est encore servable.

        Sert à la politique park : on ne parke pas si l'endpoint est le seul
        disponible. Lecture seule, fail-open (True) en cas d'erreur.
        """
        try:
            for other in self._socks5_enabled_eps():
                if other is endpoint or not getattr(other, "managed", False):
                    continue
                if not self._socks5_usable(other, exclude_approaching=False):
                    continue
                try:
                    ip = self._ledger_ip(other)
                    if ip and ledger is not None and ledger.is_exhausted(ip, None):
                        continue
                except Exception:
                    pass
                return True
        except Exception:
            return True
        return False

    def rotate_exhausted_managed(self) -> int:
        """Déclenche la rotation des WARP managés dont le bucket est épuisé.

        Appelé avant la sélection : même si toutes les stations sont déjà
        marquées bad (donc aucune requête ne les touche), la rotation part.
        Politique park : si le reset est proche et qu'un autre endpoint est
        servable, on laisse le ledger parker le bloc au lieu de recréer.
        """
        if not self._socks5_enabled_eps():
            self._last_rotation_scan = []
            return 0
        if not (
            self.socks5_mode
            or str(getattr(self._vpn, "proxy_mode", "")) in ("vpn", "auto_egress")
        ):
            self._last_rotation_scan = []
            return 0
        started = 0
        scan: list[dict[str, Any]] = []
        eps = self._socks5_enabled_eps()
        try:
            _fallback_cfg = _yaml_get("ip_rotation", "fallback", {}) or {}
            _park_window = float(_fallback_cfg.get("park_window_s", 1800) or 1800)
            _rotation_cap = max(
                1, int(_fallback_cfg.get("max_rotations_per_scan", 2) or 2)
            )
        except Exception:
            _park_window = 1800.0
            _rotation_cap = 2
        _now_wall = time.time()
        managed = [ep for ep in eps if getattr(ep, "managed", False)]
        logger.debug(
            "[warp-rotate] scan mode=%s eps=%d managed=%d",
            getattr(self._vpn, "proxy_mode", "?"),
            len(eps),
            len(managed),
        )
        # Modèles vus par le pool : un (modèle, IP) bloqué après 429 doit
        # tourner la station même si le ledger journalier n'est pas épuisé.
        try:
            _models = {
                str(key[0])
                for key in getattr(self, "_model_ip_health", {})
                if isinstance(key, tuple) and key
            }
        except Exception:
            _models = set()
        try:
            _trial_dead_labels = set(
                (getattr(self, "_trial_dead_labels_cb", None) or (lambda: set()))() or ()
            )
        except Exception:
            _trial_dead_labels = set()
        # [EP-06] Invariant blocs distincts : si deux endpoints managés
        # partagent le même /64 (course de rotation), on garde le premier et
        # on tourne les suivants.
        duplicate_labels: set[str] = set()
        try:
            from free.egress_reconcile import duplicate_bucket_groups

            _groups = duplicate_bucket_groups(list(managed))
            for _labels in _groups.values():
                duplicate_labels.update(_labels[1:])
        except Exception:
            duplicate_labels = set()
        for ep in managed:
            trial_dead = str(getattr(ep, "label", "") or "") in _trial_dead_labels
            duplicate = str(getattr(ep, "label", "") or "") in duplicate_labels
            ledger = None
            raw = ""
            try:
                ledger = self._get_ledger()
                raw = self._ledger_ip(ep)
                exhausted = bool(ledger is not None and raw and ledger.is_exhausted(raw, None))
            except Exception:
                exhausted = False
            model_blocked = False
            _bad_check = getattr(self, "model_ip_bad", None)
            if callable(_bad_check):
                for _mid in _models:
                    try:
                        if _bad_check(_mid, ep):
                            model_blocked = True
                            break
                    except Exception:
                        continue
            per = self._per_station(ep)
            bad_cause = str(per.get("bad_cause") or "")
            try:
                selectable = bool(self._socks5_usable(ep, exclude_approaching=False))
            except Exception:
                selectable = True
            reset_at = 0.0
            parked = False
            if exhausted and ledger is not None and raw:
                try:
                    reset_at = float(ledger.reset_at(raw, None) or 0.0)
                except Exception:
                    reset_at = 0.0
                parked = bool(
                    reset_at > _now_wall
                    and (reset_at - _now_wall) <= _park_window
                    and self._other_managed_usable(ep, ledger)
                )
            logger.debug(
                "[warp-rotate] candidate label=%s exhausted=%s model_blocked=%s "
                "trial_dead=%s duplicate_block=%s selectable=%s bad_cause=%s",
                getattr(ep, "label", "?"),
                exhausted,
                model_blocked,
                trial_dead,
                duplicate,
                selectable,
                bad_cause,
            )
            entry = {
                "label": str(getattr(ep, "label", "") or ""),
                "exhausted": bool(exhausted),
                "model_blocked": bool(model_blocked),
                "trial_dead": bool(trial_dead),
                "duplicate_block": bool(duplicate),
                "selectable": bool(selectable),
                "bad_cause": bad_cause,
                "parked": bool(parked),
                "reset_at": (
                    time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(reset_at))
                    if reset_at > 0
                    else None
                ),
                "next_probe_at": (
                    time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(reset_at))
                    if parked and reset_at > 0
                    else None
                ),
                "requested": False,
                "cause": None,
            }
            scan.append(entry)
            if parked:
                entry["cause"] = "parked"
                continue
            # [mimo 2026-11-06] ``rotation_rejected`` / ``post_rotation_probe``
            # signifient que la dernière IP a été refusée par la sonde quota.
            # Sans ce trigger, la station reste « selectable » sur un bloc dont
            # on sait déjà qu'il répond 429, et aucune rotation ne repart.
            _retry_causes = {"rate_limit", "rotation_rejected", "post_rotation_probe"}
            if (
                not exhausted
                and not model_blocked
                and not trial_dead
                and not duplicate
                and selectable
                and bad_cause not in _retry_causes
            ):
                continue
            try:
                if duplicate:
                    cause = "duplicate_block"
                elif model_blocked:
                    cause = "model_ip"
                elif trial_dead:
                    cause = "trial_dead"
                else:
                    cause = "exhausted"
                entry["cause"] = cause
                # [feature 007] Si un repli gratuit est disponible, on le
                # laisse servir au lieu de recréer WARP : la politique décide
                # et l'endpoint de repli est déjà dans le pool.
                if cause == "exhausted" and getattr(self, "_fallback_policy", None) is not None:
                    try:
                        from free.fallback import FallbackTrigger

                        _decision = self._fallback_policy.evaluate(
                            entry["label"],
                            FallbackTrigger.QUOTA,
                            self._available_fallback_providers(),
                            now=time.time(),
                        )
                        self._last_fallback_decision = _decision.as_dict()
                        entry["fallback"] = _decision.as_dict()
                        if _decision.action == "fallback":
                            entry["cause"] = "fallback"
                            continue
                    except Exception:
                        pass
                # [011] Ne jamais lancer toute la flotte en rotation sur un
                # même scan : chaque rotation recrée un conteneur et le rend
                # momentanément suspect. Deux au plus par scan, le reste part
                # au scan suivant une fois les premiers revenus sains.
                if started >= _rotation_cap:
                    entry["cause"] = f"{cause}_deferred"
                    continue
                if self._request_warp_rotation(ep, cause):
                    entry["requested"] = True
                    started += 1
            except Exception:
                pass
        self._last_rotation_scan = scan
        return started

    def rotation_scan(self) -> list[dict[str, Any]]:
        """Dernier scan de rotation (label + raisons), pour le diagnostic."""
        return list(getattr(self, "_last_rotation_scan", []) or [])

    def _persist_socks5_egress(self, label: str, egress_ip: str, block: str) -> None:
        if not label or not egress_ip:
            return
        for row in self._socks5_proxies:
            if str(row.get("label") or "") == label:
                row["egress_ip"] = egress_ip
                if block:
                    row["block"] = block
                break
        try:
            from config.settings import yaml_set

            yaml_set("ip_rotation", "socks5_proxies", self._socks5_proxies)
        except Exception as exc:
            logger.warning("[warp-rotate] config persist failed for %s: %s", label, exc)

    def station_for_ip(self, ip: str):
        """Retrouve la station qui a servi une IP (courante ou historique).

        Utilisé pour l'attribution DB quand le ContextVar de l'attempt a déjà
        été réinitialisé au moment du save. Best-effort, sans I/O.
        """
        ip = str(ip or "")
        if not ip:
            return None
        for st in self._stations:
            if str(getattr(st, "current_ip", "") or "") == ip:
                return st
            try:
                per = self._per_station(st)
                if ip in (per.get("ip_stats") or {}):
                    return st
            except Exception:
                continue
        return None

    def _fleet_slow_lane(self) -> bool:
        """True quand presque toutes les stations sont en slow lane.

        Dans ce cas, une rotation qualité ne répare rien : l'upstream est
        globalement lent. On évite la tempête de rotations (et la consommation
        du budget NordVPN) en laissant le trafic sur les IP actuelles.
        """
        try:
            from free.quality import get_quality_registry

            q = get_quality_registry()
            now = time.monotonic()
            stations = [
                st
                for st in self._stations
                if int(getattr(st, "_station", 0) or 0) > 0 and not getattr(st, "_disabled", False)
            ]
            if len(stations) < 2:
                return False
            slow = sum(
                1
                for st in stations
                if q.is_slow_lane(
                    int(getattr(st, "_station", 0) or 0),
                    str(getattr(st, "current_ip", "") or ""),
                    now,
                )
            )
            return slow >= max(2, len(stations) - 1)
        except Exception:
            return False

    def _station_usable(
        self,
        station: VPNManager,
        *,
        exclude_approaching: bool,
        forced_pool=None,
        ignore_latency_cool: bool = False,
        ignore_supervisor_breaker: bool = False,
        model: str | None = None,
        now: float | None = None,
        enforce_reserve: bool = True,
    ) -> bool:
        """A station is usable when its tunnel is up and it is not marked
        bad by a recent 429. ``exclude_approaching`` also rules out stations
        at (or beyond) their rotation threshold (preferred pass) — the
        second pass admits them so the request still gets a shot at the
        free tier instead of falling back to paid while a background
        rotation is in flight.
        [plan v10 §3.6.4 Lot 3] ``ignore_latency_cool`` = passe de secours
        LRU : admet une station dont l'IP courante est hard-cooled quand
        AUCUNE autre n'est disponible (jamais zéro candidat)."""
        if getattr(station, "_disabled", False):
            return False
        # [2026-11-01] Distinct-IP invariant, enforced at selection time too:
        # a boot race can connect two stations to the same server before the
        # manager's `_commit_ip` guard runs (observed s5 == s1 == .90). The
        # higher station id yields to the lower one; the duplicate gets no
        # traffic and will rotate on its next selection.
        _ip = str(getattr(station, "current_ip", "") or "")
        _sid = int(getattr(station, "_station", 0) or 0)
        if _ip and _sid > 0:
            for _other in getattr(self, "_stations", None) or []:
                if _other is station:
                    continue
                _osid = int(getattr(_other, "_station", 0) or 0)
                if 0 < _osid < _sid and str(getattr(_other, "current_ip", "") or "") == _ip:
                    return False
        # [024 T317 / T316] Une IP d'egress `spent` (429 quota, T316) n'est pas
        # servie avant son `reset_at` : passe dure, jamais ré-admise par les
        # passes de secours, de sorte que la chaîne bascule sur WARP/proxys/direct.
        if _ip and _ip in self._spent_egress_ips():
            return False
        # [022 T004] Réserve client : si elle n'est pas vide, seules ses IPs
        # sont servies. Une IP non réservée n'est jamais exposée au client.
        # Le périmètre est celui des stations Docker (`_sid > 0`) : une IP
        # WARP/proxy n'entre jamais dans `client_reserve` (les preuves de la
        # table sont des 200 de chaîne NordVPN, pas des egress SOCKS5). La
        # filtrer rendait toute la jambe WARP « unusable » dès qu'une IP
        # NordVPN était valide, et WARP ne revenait qu'à 0/6 — précisément
        # quand on en a besoin. WARP garde ses propres preuves (egress_ip,
        # bad_until, ledger) plus bas dans cette fonction.
        # `enforce_reserve=False` sert à évaluer la santé/le quota d'une
        # station qui vient de sortir de la réserve : sans cela, elle ne peut
        # plus redevenir `model_usable`, donc le superviseur ne peut plus la
        # réinscrire — verrou mortel observé sur la station 3.
        if enforce_reserve and _sid > 0 and not _reserve_allows(_ip):
            return False
        if forced_pool is not None:
            cc = getattr(station, "_current_country", None) or getattr(station, "current_country", None)
            if cc is None:
                # [audit 2026-10-30] Unknown country must NOT satisfy a strict
                # geo policy. The old code only filtered when cc was known,
                # so with country_rotation:false (cc=None) a request bounded
                # to e.g. meta-muse-spark countries could egress anywhere.
                # Return False so on_request() runs ensure_geo_egress().
                return False
            if cc is not None:
                try:
                    from vpn_manager import _normalize_country as _nc

                    if _nc(cc) not in forced_pool:
                        return False
                except Exception:
                    if cc not in forced_pool:
                        return False
        per = self._per_station(station)
        # [roadmap] Le breaker superviseur est maintenant alimenté par les
        # résultats réels : une station qui accumule des 5xx sort du routage
        # jusqu'à sa demi-ouverture.
        try:
            import shared_state as _ss_br

            _sid = int(getattr(station, "_station", -1))
            if not ignore_supervisor_breaker:
                for _sup in getattr(_ss_br, "station_supervisors", None) or []:
                    if int(getattr(_sup, "station", -2)) == _sid and _sup.breaker_open():
                        return False
        except Exception:
            pass
        if per.get("bad_until") and time.monotonic() < per["bad_until"]:
            # [PC-10] servable dégradé : le marqueur est posé mais la garde
            # N-2 impose de continuer à servir (dernier recours au tri).
            if not per.get("degraded_override"):
                return False
        # [PC-9] rotation sans coupure : station en connecting avec une
        # dernière IP saine connue et une rotation récente (<
        # rotation_wait_timeout) → servie sur son ancienne IP (cut-over
        # sans trou). Le bad-mark ci-dessus reste prioritaire.
        try:
            _pc9_status = str(getattr(station, "status", "") or "")
        except Exception:
            _pc9_status = ""
        if _pc9_status == "connecting":
            try:
                _rot_at = per.get("rotation_started_at")
                _last_good = per.get("last_confirmed_ip") or getattr(station, "current_ip", None)
                _grace = max(1.0, float(getattr(self, "_rotation_wait_timeout", 5.0) or 5.0))
            except Exception:
                _rot_at, _last_good, _grace = None, None, 5.0
            if _rot_at is not None and _last_good and (time.monotonic() - _rot_at) < _grace:
                return True
        # [P1] Contrat strict : auth OK, egress vérifié, pas de réparation/park,
        # dernier egress pas trop vieux. Flag OFF = comportement historique.
        # Les endpoints SOCKS5 statiques n'ont ni auth ni tunnel Docker : le
        # contrat station les déclarait tous inutilisables (`usable:false`),
        # donc le pool ne sélectionnait plus aucune station WARP. Leur état
        # est déjà couvert par bad_until/quota ci-dessus.
        _ts = float(now if now is not None else time.monotonic())
        if getattr(self, "_strict_health", False) and not isinstance(station, Socks5Endpoint):
            _h = None
            try:
                _h = self._station_health.get(int(getattr(station, "_station", -1)))
                if _h is not None:
                    _h.resume_if_due(_ts)
            except Exception:
                _h = None
            _ok, _why = station_contract(
                station,
                health=_h,
                now=_ts,
                max_effective_age_s=float(getattr(self, "_max_effective_age_s", 60.0) or 60.0),
            )
            if not _ok:
                return False
        # [graceful-aurora] degraded routable (LOT A/C/F) : up = connected +
        # degraded. Le second-pass LRU reste inchangé (ignore_latency_cool).
        if not _station_is_up(station):
            return False
        # [audit 2026-10-30] Le watchdog peut remettre une station en
        # ``connected`` alors que la sonde egress est morte (control serveur
        # debout, SOCKS/données injoignables). Sans cette garde, le pool
        # envoie du trafic dans un tunnel mort : la requête part en timeout
        # au lieu d'être servie par une autre station. La grâce PC-9
        # ci-dessus reste prioritaire (rotation douce sur l'ancienne IP).
        if str(getattr(station, "_egress_state", "") or "") == "tunnel_down":
            return False
        if not ignore_latency_cool:
            try:
                from latency_rotation import get_engine

                eng = getattr(self, "latency_engine", None) or get_engine()
                cur_ip = str(getattr(station, "current_ip", "") or "")
                # Garde cfg.enabled : un moteur latence désactivé (toggle GUI,
                # état importé…) ne filtre RIEN, même si des cooldowns ont
                # survécu à la purge de update_config.
                if cur_ip and eng.cfg.enabled and eng.ip_hard_cooled(int(station._station), cur_ip):
                    return False
            except Exception:
                pass
        if exclude_approaching:
            _thr = self._rotation_threshold(station, model)
            if _thr > 0 and per["request_count"] >= _thr:
                return False
        # [P3] Une IP sans quota (ou en quarantaine) n'est jamais sélectionnable
        # pour ce modèle, même en second passage. Le fallback paid/strict gère
        # l'absence de candidat.
        if model is not None and getattr(self, "_quota_enabled", False):
            _qok, _qwhy = self._quota.model_usable(model, station, now=_ts)
            if not _qok:
                return False
        if model is not None:
            _lok, _lwhy = self._ledger_usable(model, station)
            if not _lok:
                return False
        return True

    def _non_routable_reason(self, station, model: str | None = None) -> str | None:
        """[fiabilisation 05/09 Lot 0] Pourquoi ``station`` n'est pas routable
        (base : mêmes branches et même ordre que ``_station_usable`` avec
        ``exclude_approaching=False``, sans ``forced_pool``). ``None`` =
        routable. Lecture seule : aucun effet sur la sélection."""
        try:
            per = self._per_station(station)
        except Exception:
            return "no-per-state"
        try:
            _bu = per.get("bad_until")
            # [PC-10] servable dégradé : marquée mais servie → pas de motif.
            if _bu and time.monotonic() < _bu and not per.get("degraded_override"):
                return f"bad_until {int(_bu - time.monotonic())}s"
        except Exception:
            pass
        # [PC-9] même grâce que _station_usable : rotation en douceur = routable.
        try:
            if str(getattr(station, "status", "") or "") == "connecting":
                _rot_at = per.get("rotation_started_at")
                _last_good = per.get("last_confirmed_ip") or getattr(station, "current_ip", None)
                _grace = max(1.0, float(getattr(self, "_rotation_wait_timeout", 5.0) or 5.0))
                if _rot_at is not None and _last_good and (time.monotonic() - _rot_at) < _grace:
                    return None
        except Exception:
            pass
        try:
            _st = str(getattr(station, "status", "unknown") or "unknown")
            if not _station_is_up(station):
                # [graceful-aurora LOT C] cooling sans tunnel → motif dédié.
                try:
                    _cool = station._auth_cooling() if hasattr(station, "_auth_cooling") else False
                except Exception:
                    _cool = False
                if _cool:
                    return "auth-cooling"
                return f"status={_st}"
        except Exception:
            return "status=unknown"
        # [audit watchdog 2026-10-30] Le breaker superviseur n'apparaissait
        # nulle part : le dashboard affichait « routable » alors que le pool
        # refusait la station. Lecture pure (pas de bail consommé).
        try:
            import shared_state as _ss_brr

            _sid_r = int(getattr(station, "_station", -1))
            for _sup_r in getattr(_ss_brr, "station_supervisors", None) or []:
                if int(getattr(_sup_r, "station", -2)) == _sid_r:
                    _ro = getattr(_sup_r, "breaker_open_readonly", None)
                    if callable(_ro) and _ro():
                        return "supervisor-breaker"
                    break
        except Exception:
            pass
        # [audit 2026-10-30] Même garde que ``_station_usable`` : un statut
        # ``connected`` avec une sonde egress morte n'est pas routable.
        if str(getattr(station, "_egress_state", "") or "") == "tunnel_down":
            return "egress=tunnel_down"
        try:
            from latency_rotation import get_engine

            eng = getattr(self, "latency_engine", None) or get_engine()
            cur_ip = str(getattr(station, "current_ip", "") or "")
            if cur_ip and eng.cfg.enabled and eng.ip_hard_cooled(int(station._station), cur_ip):
                return "latency-hard-cool"
        except Exception:
            pass
        if getattr(self, "_strict_health", False):
            try:
                _h = self._station_health.get(int(getattr(station, "_station", -1)))
            except Exception:
                _h = None
            _ok, _why = station_contract(
                station,
                health=_h,
                max_effective_age_s=float(getattr(self, "_max_effective_age_s", 60.0) or 60.0),
            )
            if not _ok:
                return _why
        if model and getattr(self, "_quota_enabled", False):
            _qok, _qwhy = self._quota.model_usable(model, station)
            if not _qok:
                return f"quota={_qwhy}"
        if model:
            _lok, _lwhy = self._ledger_usable(model, station)
            if not _lok:
                return f"quota={_lwhy}"
        ip = str(getattr(station, "current_ip", "") or "")
        if ip and ip in self._spent_egress_ips():
            # [T322 / XVIII] Distinguer une IP brûlée par un 429 de format
            # d'une IP dont le quota est réellement épuisé.
            try:
                _prov = self._provider_for_station(station)
                _store = self._ipstate_store()
                _st = _store.get(_prov, ip) if (_prov and _store is not None) else None
                if (
                    _st is not None
                    and str(getattr(_st, "state", "")) == "burned"
                    and not _st.reset_elapsed()
                ):
                    return "format=blocked"
            except Exception:
                pass
            return "quota=quota-blocked"
        if int(getattr(station, "_station", 0) or 0) > 0 and not _reserve_allows(ip):
            return "quota=reserve"
        return None

    def usability_report(self, model: str | None = None) -> dict:
        """[fiabilisation 05/09 Lot 0] N/M routable + raison par station,
        pour le dashboard et le diagnostic « 1 seule station routable ».
        [graceful-aurora LOT F/J] + ``egress_state`` par station."""
        report = {}
        for st in list(self._stations):
            try:
                sid = int(getattr(st, "_station", -1))
            except Exception:
                sid = -1
            try:
                _egr = str(getattr(st, "_egress_state", "unknown") or "unknown")
            except Exception:
                _egr = "unknown"
            report[sid] = {
                "reason": self._non_routable_reason(st, model) or "routable",
                "egress_state": _egr,
            }
        return report

    def _free_parallel_is_rr(self) -> bool:
        """True when free_parallel enabled + routing round-robin (tout mode sauf failover)."""
        return bool(self._free_parallel_enabled) and self._free_parallel_routing == "round-robin"

    def _best_station(self, forced_pool=None, model: str | None = None) -> VPNManager | None:
        """Best station for the next request.

        - enabled==false  → sticky station 1
        - enabled==true + failover → sticky 1..N (premier usable)
        - enabled==true + round-robin + load-balance → least-loaded (min request_count)
        - enabled==true + round-robin + strict → compteur strict 1,2,3… change à chaque requête
        - enabled==true + round-robin + hedge → primaire strict (hedge en course)
        Approaching quota NOT excluded here (dual-clutch géré dans on_request).

        [P3] Avec ``ip_quota.enabled`` + un modèle, la sélection passe par
        ``BestIpSelector`` (quota restant > latence). Sans modèle, le chemin
        historique reste intact (compat tests/dashboard).
        """
        self._maybe_demote_spare(forced_pool, model)
        _stations_for_pick = self._selection_stations()
        usable = [
            st
            for st in _stations_for_pick
            if self._station_usable(
                st, exclude_approaching=False, forced_pool=forced_pool, model=model
            )
        ]
        if not usable and getattr(self, "_spare_station", 0) and not getattr(self, "_spare_promoted", False):
            # Toutes les stations actives sont indisponibles : le spare chaud
            # devient la dernière capacité utilisable.
            self._spare_promoted = True
            _stations_for_pick = self._selection_stations()
            usable = [
                st
                for st in _stations_for_pick
                if self._station_usable(
                    st, exclude_approaching=False, forced_pool=forced_pool, model=model
                )
            ]
        if not usable:
            # [P3] Ne jamais ré-admettre une station sans quota via les passes
            # de secours : elles existent pour le breaker/latence, pas pour
            # servir une IP épuisée.
            if model is not None and getattr(self, "_quota_enabled", False):
                return None
            # [fiabilisation 05/09] second pass ignorant le hard-cool latence
            # (miroir de pick_candidates §3.6.5) : sans ça, le chemin
            # on_request (qui passe par _best_station, pas pick_candidates)
            # rendait (None, None) alors qu'une station servable existait —
            # effondrement artificiel N→0/1 sur refroidissement seul.
            usable = [
                st
                for st in _stations_for_pick
                if self._station_usable(
                    st,
                    exclude_approaching=False,
                    forced_pool=forced_pool,
                    ignore_latency_cool=True,
                    model=model,
                )
            ]
        if not usable:
            # [audit watchdog 2026-10-30] Dernier recours : si TOUS les
            # breakers superviseur sont ouverts, refuser toutes les stations
            # rendait (None, None) et coupait la jambe free. Une station
            # encore up doit rester tentable ; son échec réel la remettra en
            # breaker, mais le client obtient une vraie réponse/429.
            usable = [
                st
                for st in _stations_for_pick
                if self._station_usable(
                    st,
                    exclude_approaching=False,
                    forced_pool=forced_pool,
                    ignore_latency_cool=True,
                    ignore_supervisor_breaker=True,
                    model=model,
                )
            ]
        if not usable:
            return None
        # Une seule station par IP : deux stations sur la même IP consomment le
        # même quota et ne doivent jamais être sélectionnées ensemble.
        usable = self._dedupe_by_ip(usable)
        # [P3] Sélection lexicographique par quota restant. En shadow, le
        # calcul est exposé sans changer le routage (P0/P6).
        _best_ip = getattr(self, "_best_ip", None)
        _use_new = True
        _canary_on = False
        try:
            _canary = getattr(self, "_canary", None)
            _canary_on = bool(_canary is not None and _canary.cfg.enabled)
            if _canary_on:
                _use_new = _canary.use_new(self._total_free_requests)
                if _canary.cfg.shadow:
                    _use_new = False
        except Exception:
            _use_new = True
            _canary_on = False
        if _best_ip is not None and model is not None and (
            getattr(self, "_quota_enabled", False)
            or getattr(self, "_shadow_selector", False)
            or _canary_on
        ):
            try:
                ranked = _best_ip.rank(self._prefer_healthy(usable), model)
            except Exception:
                ranked = []
            if ranked:
                if getattr(self, "_shadow_selector", False):
                    # [perf 2026-12-18] Échantillonné (1/10 s max) : un log
                    # INFO par sélection produisait ~10 lignes/s (34 Mo de
                    # stderr) et noyait les vraies alertes.
                    try:
                        import time as _tm_sh

                        _now_sh = _tm_sh.monotonic()
                        if _now_sh - float(getattr(self, "_shadow_log_last", 0.0) or 0.0) >= 10.0:
                            self._shadow_log_last = _now_sh
                            logger.info(
                                "[shadow-selector] %s",
                                ranked[0].snapshot(),
                            )
                    except Exception:
                        pass
                if _use_new and not getattr(self, "_shadow_selector", False):
                    return ranked[0].station
            elif getattr(self, "_quota_enabled", False) and _use_new:
                return None
        # [roadmap] Sélection par score mesuré quand activée. Le legacy reste
        # le fallback exact (flag OFF, tests, rollback).
        _selector = getattr(self, "selector", None)
        if _selector is not None and _selector.enabled:
            # [audit 2026-10-30] The selector reads station._requests_this_ip,
            # an attribute VPNManager never had: every tie-break saw 0 and
            # station 1 always won. Publish the real per-IP count first.
            for _st in usable:
                try:
                    _st._requests_this_ip = int(self._per_station(_st).get("request_count", 0) or 0)
                except Exception:
                    pass
            chosen = _selector.choose(self._prefer_healthy(usable))
            if chosen is not None:
                return chosen
        if not self._free_parallel_is_rr():
            # failover → sticky 1..N, full d'abord (LOT F second choix).
            usable.sort(key=lambda s: (_egress_rank(s), self._degraded_rank(s), s._station))
            return usable[0]
        # round-robin : selon mode
        if self._free_parallel_mode == "strict":
            usable.sort(key=lambda s: (_egress_rank(s), self._degraded_rank(s), s._station))
            try:
                idx = self._rr_idx % len(usable)
                self._rr_idx = (self._rr_idx + 1) % 1000000
                return usable[idx]
            except Exception:
                return usable[0]
        if self._free_parallel_mode == "hedge":
            # hedge primaire = strict aussi (course)
            usable.sort(key=lambda s: (_egress_rank(s), self._degraded_rank(s), s._station))
            try:
                idx = self._rr_idx % len(usable)
                self._rr_idx = (self._rr_idx + 1) % 1000000
                return usable[idx]
            except Exception:
                return usable[0]
        # load-balance (défaut) → least-loaded, full d'abord (LOT F),
        # [PC-10] saines d'abord, servables dégradées en dernier recours.
        try:
            _full = [st for st in usable if _egress_rank(st) == 0 and self._degraded_rank(st) == 0]
            if not _full:
                _full = [st for st in usable if _egress_rank(st) == 0] or list(usable)
            min_cnt = min(self._per_station(st)["request_count"] for st in _full)
            least = [st for st in _full if self._per_station(st)["request_count"] == min_cnt]
            if len(least) == 1:
                return least[0]
            return random.choice(least)
        except Exception:
            return usable[0]

    def _best_station_excluding(
        self, station: VPNManager, forced_pool=None, model: str | None = None
    ) -> VPNManager | None:
        """Best station other than ``station`` (for an immediate dual-clutch
        switch when the current one approaches quota)."""
        _ordered = _best_station_excluding_impl(
            self, station, forced_pool, selector=getattr(self, "selector", None), model=model
        )
        if _ordered is not None and self._is_spare(_ordered):
            self._spare_promoted = True
        return _ordered

    def _best_station_excluding_many(
        self, excluded: set, forced_pool=None, model: str | None = None
    ) -> VPNManager | None:
        """Best station NOT in ``excluded`` (cumulative retries: never
        re-strike an IP/bucket already used in this request's free attempts)."""
        result = _best_station_excluding_many_impl(
            self, excluded, forced_pool, selector=getattr(self, "selector", None), model=model
        )
        if result is not None and self._is_spare(result):
            self._spare_promoted = True
        return result

    def _any_other_usable(self, station: VPNManager, forced_pool=None, model: str | None = None) -> bool:
        """True when at least one OTHER station is usable right now (C1 —
        the "never bad-mark the last standing station" guard)."""
        for st in self._stations:
            if st is station:
                continue
            if self._station_usable(st, exclude_approaching=False, forced_pool=forced_pool, model=model):
                return True
        return False

    def pick_candidates(self, forced_pool=None, model: str | None = None) -> list:
        """[free_parallel] Return up to N usable stations sorted by routing.

        - enabled==false or N==1 → 1 seule (pas de hedge)
        - round-robin → least-loaded d'abord (tri par request_count)
        - failover → ordre 1..N (sticky)
        Filtre bad_until/status/geo via _station_usable(exclude_approaching=False
        si hedge pour brûler 1 slot mais prendre le premier qui répond).
        Borne à N = len(_stations) (1..10). Si N>=2 et enabled+mode hedge,
        l'appelant peut hedger sur len(cands) candidates.

        [2026-11-06] En mode SOCKS5 (`_stations` vide), la même contrat GUI
        s'applique aux endpoints statiques : enabled=false → 1 seul, failover
        → courant d'abord, round-robin+strict → compteur, load-balance/hedge
        → moins chargé d'abord. Sans cette branche, `free_parallel.mode=hedge`
        et `hedge_delay_ms` étaient inertes en SOCKS5.
        """
        if not self._stations:
            # SOCKS5 mode: same GUI contract as Docker stations. Without
            # this branch `pick_candidates` returned [] and the GUI's
            # `free_parallel.mode=hedge` / `hedge_delay_ms` were silently
            # inert, even though the SOCKS5 hedge path is wired below.
            if not getattr(self, "socks5_mode", False):
                return []
            eps = [
                ep
                for ep in self._socks5_enabled_eps()
                if self._socks5_usable(ep, exclude_approaching=False)
            ]
            if not eps:
                # GUI latency cool : ne jamais rendre zéro candidat si un
                # endpoint existe encore, même hard-cooled.
                eps = [
                    ep
                    for ep in self._socks5_enabled_eps()
                    if self._socks5_usable(
                        ep, exclude_approaching=False, ignore_latency_cool=True
                    )
                ]
            if not eps:
                return []
            if not getattr(self, "_free_parallel_enabled", False):
                cur = getattr(self, "_socks5_current", None)
                return [cur] if cur in eps else [eps[0]]
            routing = str(getattr(self, "_free_parallel_routing", "round-robin"))
            if routing != "round-robin":
                # failover = sticky current first, then config order.
                cur = getattr(self, "_socks5_current", None)
                if cur in eps:
                    eps = [cur] + [ep for ep in eps if ep is not cur]
                return eps
            mode = str(getattr(self, "_free_parallel_mode", "load-balance"))
            if mode == "strict":
                primary = self._socks5_next()
                if primary in eps:
                    eps = [primary] + [ep for ep in eps if ep is not primary]
                return eps
            # load-balance / hedge: least-loaded first.
            positions = {id(ep): i for i, ep in enumerate(eps)}

            def _load(ep):
                try:
                    per = self._per_station(ep)
                    return (
                        int(per.get("request_count", 0) or 0),
                        len(per.get("stream_tasks") or ()),
                        positions.get(id(ep), 0),
                    )
                except Exception:
                    return (0, 0, positions.get(id(ep), 0))

            eps.sort(key=_load)
            return eps
        # if disabled and single station, still return 1 usable (fallback seq)
        # collect usable with exclude_approaching=False (hedge veut même au seuil)
        self._maybe_demote_spare(forced_pool, model)
        _stations_for_pick = self._selection_stations()
        usable = [
            st
            for st in _stations_for_pick
            if self._station_usable(
                st, exclude_approaching=False, forced_pool=forced_pool, model=model
            )
        ]
        if not usable and getattr(self, "_spare_station", 0) and not getattr(self, "_spare_promoted", False):
            self._spare_promoted = True
            _stations_for_pick = self._selection_stations()
            usable = [
                st
                for st in _stations_for_pick
                if self._station_usable(
                    st, exclude_approaching=False, forced_pool=forced_pool, model=model
                )
            ]
        if not usable:
            # [plan v10 §3.6.5 GARANTIE LRU] toutes hard-cooled/indisponibles →
            # second pass ignorant le cooldown latence : on sert quand même la
            # moins mauvaise (jamais de fallback paid par refroidissement seul).
            # [P3] Mais jamais une IP sans quota.
            if model is not None and getattr(self, "_quota_enabled", False):
                return []
            usable = [
                st
                for st in _stations_for_pick
                if self._station_usable(
                    st,
                    exclude_approaching=False,
                    forced_pool=forced_pool,
                    ignore_latency_cool=True,
                    model=model,
                )
            ]
            if not usable:
                return []
            try:
                from latency_rotation import get_engine

                eng = getattr(self, "latency_engine", None) or get_engine()
                usable.sort(
                    key=lambda st: (
                        _egress_rank(st),
                        eng.cooldown_kind(int(st._station), str(getattr(st, "current_ip", "") or "")) == "hard",
                        st._station,
                    )
                )
            except Exception:
                pass
            return [usable[0]]
        # Une seule station par IP (quota partagé sinon).
        usable = self._dedupe_by_ip(usable)
        # [P3] Sélection lexicographique quota si activée.
        _best_ip = getattr(self, "_best_ip", None)
        if _best_ip is not None and model is not None and (
            getattr(self, "_quota_enabled", False) or getattr(self, "_shadow_selector", False)
        ):
            try:
                ranked = _best_ip.rank(self._prefer_healthy(usable), model)
            except Exception:
                ranked = []
            if ranked:
                if not getattr(self, "_shadow_selector", False):
                    stations_ranked = [row.station for row in ranked]
                    if not self._free_parallel_enabled:
                        return stations_ranked[:1]
                    return stations_ranked
            elif getattr(self, "_quota_enabled", False):
                return []
        _selector = getattr(self, "selector", None)
        if _selector is not None and _selector.enabled:
            ranked = _selector.rank(self._prefer_healthy(usable))
            if not self._free_parallel_enabled:
                return ranked[:1]
            return ranked
        # if free_parallel disabled, return only best (no hedge)
        if not self._free_parallel_enabled:
            # LOT F : full d'abord même sans parallélisation.
            try:
                usable.sort(key=lambda st: (_egress_rank(st), self._degraded_rank(st), st._station))
            except Exception:
                pass
            return [usable[0]] if usable else []
        if len(usable) == 1:
            return usable
        # sort according to routing (LOT F : rang egress en tête)
        if self._free_parallel_is_rr():
            # least-loaded first
            try:
                usable.sort(
                    key=lambda st: (_egress_rank(st), self._degraded_rank(st), self._per_station(st)["request_count"])
                )
            except Exception:
                pass
        else:
            # failover: already in _station order, keep sticky
            usable.sort(key=lambda st: (_egress_rank(st), self._degraded_rank(st), st._station))
        # cap to N (all) — caller may hedge on all, but limit burst to 3 for N=10
        # plan: staggers évite burst simultané; on retourne toutes, l'appelant borne
        return usable

    # [Axe 3.1] Static SOCKS5 proxies (socks5 mode — NO docker is ever
    # touched). The proxy list is an alternative backend to the docker
    # stations: negative sids (-1 - index) keep them outside ``_stations``
    # and ``_launch_rotation``'s ``_station_ids`` guard, so the whole docker
    # rotation/watchdog machinery is inert in socks5 mode.

    def _socks5_enabled_eps(self) -> list:
        return [ep for ep in self._socks5_eps if ep.enabled]

    def _socks5_usable(
        self, ep, *, exclude_approaching: bool, ignore_latency_cool: bool = False,
        model: str | None = None,
    ) -> bool:
        """Like ``_station_usable`` but for a static SOCKS5 endpoint — same
        counters and bad-until checks keyed by its negative sid.

        [Revue 19/08] A DISABLED proxy is never usable: ``_station_usable``
        has no notion of ``enabled`` (it was built for VPNManager), so the
        stick branch of ``on_request`` would otherwise keep serving a proxy
        the operator just toggled off (or re-resolve one disabled by a
        config hot-reload)."""
        if not ep.enabled:
            return False
        return self._station_usable(
            ep,
            exclude_approaching=exclude_approaching,
            ignore_latency_cool=ignore_latency_cool,
            model=model,
        )

    def _socks5_client_usable(self, endpoint) -> bool:
        """WARP/proxy client-usable : sélection + egress réel + santé non parkée.

        Le health strict 2-probes est pensé pour les tunnels Docker. Pour un
        endpoint SOCKS5, la preuve d'egress réelle est la mesure `egress_ip` ;
        on refuse seulement un endpoint en réparation/park ou sans IP.

        [013] Un endpoint **non managed** (proxy public) n'a aucun chemin de
        réparation : un 429 le laisse en ``repairing`` pour toujours, donc le
        compter ``unusable`` figeait ``proxies`` à 0 dans la carte Capacité et
        dans le routage alors qu'une preuve 200 existe. Le verrou réel d'un 429
        est le bucket modèle (``_ledger_usable``/``model_usable``), évalué dans
        ``_station_usable(model=...)`` — pas la santé du tunnel.
        """
        try:
            if not self._socks5_usable(endpoint, exclude_approaching=False):
                return False
        except Exception:
            return False
        egress = str(getattr(endpoint, "egress_ip", "") or "").strip()
        if not egress:
            # ADR-017-01 : une IP sans preuve n'est jamais servie.
            return False
        if not bool(getattr(endpoint, "managed", False)):
            # Pas de réparation possible : la preuve d'egress suffit.
            return True
        try:
            health = self._station_health.get(int(getattr(endpoint, "_station", 0)))
        except Exception:
            health = None
        if health is None:
            # Pas encore de preuve : la sélection reste l'autorité (compat).
            return True
        return str(getattr(health, "state", "")) in ("usable", "probing")

    def pin_socks5_conversation(self, key: str | None, endpoint) -> None:
        """Épingle le gagnant d'un hedge SOCKS5 à sa conversation.

        Sans cela, le tour suivant d'une conversation hedgée repartirait en
        course sur deux stations (et pourrait changer d'egress en cours de
        route). Le hedge ne sert donc qu'au premier tour ; ensuite l'affinité
        normale reprend la main.
        """
        key = str(key or "").strip()
        if not key or endpoint is None:
            return
        if not getattr(endpoint, "pid", None):
            return
        self._socks5_affinity[key] = (
            str(endpoint.pid),
            time.monotonic() + float(self._socks5_affinity_ttl),
        )
        self._socks5_current = endpoint

    def _socks5_spread_enabled(self) -> bool:
        """Round-robin SOCKS5 seulement si la GUI l'a demandé.

        Trois conditions : le toggle SOCKS5 « rotation auto » est actif, le
        routage `free_parallel` est activé dans la GUI, et son mode est
        `round-robin` (pas `failover`). Sinon on reste sticky sur la station
        courante et on ne bascule qu'en cas de panne/quota.
        """
        if not getattr(self, "_socks5_auto_rotate", False):
            return False
        if not getattr(self, "_free_parallel_enabled", False):
            return False
        return str(getattr(self, "_free_parallel_routing", "round-robin")) == "round-robin"

    def _socks5_least_loaded(self, excluded=None, model: str | None = None) -> Socks5Endpoint | None:
        """Endpoint usable le moins chargé (mode `load-balance` de la GUI).

        Trois passes : seuil de rotation, admission au seuil, puis admission
        d'un endpoint hard-cooled par `latency_rotation` (jamais zéro candidat).
        """
        eps = self._socks5_enabled_eps()
        if not eps:
            return None
        # Respecter la sélection de providers : un pool limité à `proxies`
        # ne doit jamais retomber sur un endpoint WARP (et inversement).
        _providers = [
            str(p or "").strip().lower()
            for p in (getattr(self, "_egress_providers", None) or [])
            if str(p or "").strip() in ("warp", "proxies")
        ]
        if _providers:
            eps = [
                ep
                for ep in eps
                if any(self._provider_matches(ep, p) for p in _providers)
            ]
            if not eps:
                return None
        excluded = excluded or set()
        n = len(eps)
        start = (self._socks5_rr + 1) % n
        for exclude_approaching, ignore_latency_cool in (
            (True, False),
            (False, False),
            (False, True),
        ):
            candidates = []
            for i in range(n):
                idx = (start + i) % n
                ep = eps[idx]
                if ep in excluded:
                    continue
                if not self._socks5_usable(
                    ep,
                    exclude_approaching=exclude_approaching,
                    ignore_latency_cool=ignore_latency_cool,
                    model=model,
                ):
                    continue
                try:
                    per = self._per_station(ep)
                    used = int(per.get("request_count", 0) or 0)
                    inflight = len(per.get("stream_tasks") or ())
                except Exception:
                    used, inflight = 0, 0
                candidates.append((used, inflight, i, idx, ep))
            if candidates:
                candidates.sort(key=lambda row: (row[0], row[1], row[2]))
                chosen = candidates[0]
                self._socks5_rr = chosen[3]
                return chosen[4]
        return None

    def _socks5_pick(self, excluded=None, conversation_key: str | None = None, model: str | None = None):
        """Choisit un endpoint SOCKS5 avec affinité de conversation.

        Une clé de conversation déjà épinglée réutilise la même station tant
        qu'elle reste usable et non exclue. Le TTL est **glissant** : chaque
        tour réarme l'expiration. Si le TTL est dépassé mais que la station
        est toujours saine, elle est réutilisée (spec : « la station existante
        est réutilisée si elle est saine ») ; le failover ne se déclenche que
        si elle est devenue inutilisable.

        Pour les **nouvelles** conversations, le round-robin n'est appliqué
        que si la GUI le demande : toggle SOCKS5 « rotation auto » actif,
        `free_parallel.enabled=true` et `free_parallel.routing=round-robin`.
        En `failover` (ou parallélisation désactivée), on reste sticky sur la
        station courante et on ne bascule qu'en cas de panne/quota.
        """
        key = str(conversation_key or "").strip()
        now = time.monotonic()
        if key:
            pinned = self._socks5_affinity.get(key)
            if pinned is not None:
                pid, _expires = pinned
                ep = next(
                    (
                        candidate
                        for candidate in self._socks5_enabled_eps()
                        if candidate.pid == pid
                        and candidate not in (excluded or set())
                        and self._socks5_usable(
                            candidate,
                            exclude_approaching=False,
                            model=model,
                        )
                    ),
                    None,
                )
                if ep is not None:
                    self._socks5_current = ep
                    self._socks5_affinity[key] = (
                        ep.pid,
                        now + float(self._socks5_affinity_ttl),
                    )
                    return ep
                self._socks5_affinity.pop(key, None)
        if self._socks5_spread_enabled():
            # La GUI a explicitement coché « round-robin » : strict = compteur
            # 1,2,3…, load-balance/hedge = station la moins chargée.
            self._socks5_sticky = None
            if str(getattr(self, "_free_parallel_mode", "load-balance")) == "strict":
                ep = self._socks5_next(excluded=excluded, model=model)
            else:
                ep = self._socks5_least_loaded(excluded=excluded, model=model)
        else:
            # Failover / parallélisation désactivée / rotation SOCKS5 off :
            # sticky sur le primaire dédié, jamais déplacé par une ancienne
            # conversation épinglée. Bascule uniquement si panne/quota.
            ep = self._socks5_sticky
            enabled_eps = self._socks5_enabled_eps()
            if (
                ep is None
                or ep not in enabled_eps
                or ep in (excluded or set())
                or not self._socks5_usable(
                    ep, exclude_approaching=False, model=model
                )
            ):
                ep = self._socks5_next(excluded=excluded, model=model)
                self._socks5_sticky = ep
        if ep is None and excluded:
            ep = self._socks5_next()
        if ep is not None:
            self._socks5_current = ep
            if key:
                self._socks5_affinity[key] = (
                    ep.pid,
                    now + float(self._socks5_affinity_ttl),
                )
                cutoff = now
                for stale in [
                    k
                    for k, (_pid, exp) in self._socks5_affinity.items()
                    if exp <= cutoff and k != key
                ]:
                    # La clé qui vient d'être épinglée porte une expiration
                    # future ; les autres entrées expirées sont élaguées.
                    self._socks5_affinity.pop(stale, None)
        return ep

    def _socks5_next(self, excluded=None, model: str | None = None) -> Socks5Endpoint | None:
        """Next static proxy in round-robin order, provider-scoped.

        Two passes (like ``_best_station_excluding``): the preferred pass
        skips proxies at/over their rotation threshold, the second pass
        admits them so a request still gets a shot at the free tier instead
        of falling back to paid while every proxy is mid-quota. A third pass
        ignores the latency hard-cool (GUI `latency_rotation`) so a cooled
        fleet still serves instead of returning zero candidates. Advances
        ``_socks5_rr`` to the chosen index so the following request rotates
        on.
        """
        eps = self._socks5_enabled_eps()
        if not eps:
            return None
        # Respecter la sélection de providers : un pool limité à `proxies`
        # ne doit jamais retomber sur un endpoint WARP (et inversement).
        _providers = [
            str(p or "").strip().lower()
            for p in (getattr(self, "_egress_providers", None) or [])
            if str(p or "").strip() in ("warp", "proxies")
        ]
        if _providers:
            eps = [
                ep
                for ep in eps
                if any(self._provider_matches(ep, p) for p in _providers)
            ]
            if not eps:
                return None
        excluded = excluded or set()
        n = len(eps)
        start = (self._socks5_rr + 1) % n
        for exclude_approaching, ignore_latency_cool in (
            (True, False),
            (False, False),
            (False, True),
        ):
            for i in range(n):
                idx = (start + i) % n
                ep = eps[idx]
                if ep in excluded:
                    continue
                if self._socks5_usable(
                    ep,
                    exclude_approaching=exclude_approaching,
                    ignore_latency_cool=ignore_latency_cool,
                    model=model,
                ):
                    self._socks5_rr = idx
                    return ep
        return None

    def _socks5_fallback_next(self, excluded=None) -> Socks5Endpoint | None:
        """Next usable SOCKS5-only endpoint for the vpn-mode fallback tier.

        Explicitly excludes ``HttpsProxyEndpoint`` (a subclass): the HTTPS
        tier has its own selector and its own config flag, and keeping the
        two ordered avoids surprising protocol switches.
        """
        eps = [
            ep
            for ep in self._socks5_enabled_eps()
            if not isinstance(ep, HttpsProxyEndpoint)
        ]
        if not eps:
            return None
        excluded = excluded or set()
        n = len(eps)
        start = (self._socks5_fallback_rr + 1) % n
        for i in range(n):
            idx = (start + i) % n
            ep = eps[idx]
            if ep in excluded:
                continue
            if self._socks5_usable(ep, exclude_approaching=False):
                self._socks5_fallback_rr = idx
                return ep
        return None

    def _https_enabled_eps(self) -> list:
        return [ep for ep in self._socks5_enabled_eps() if isinstance(ep, HttpsProxyEndpoint)]

    def _https_next(self, excluded=None) -> HttpsProxyEndpoint | None:
        """Next usable HTTPS proxy (third path), or None."""
        eps = self._https_enabled_eps()
        if not eps:
            return None
        excluded = excluded or set()
        n = len(eps)
        start = (self._https_rr + 1) % n
        for i in range(n):
            idx = (start + i) % n
            ep = eps[idx]
            if ep in excluded:
                continue
            if self._socks5_usable(ep, exclude_approaching=False):
                self._https_rr = idx
                return ep
        return None

    def _socks5_any_other(self, ep) -> bool:
        """True when at least one OTHER enabled proxy is usable (C1 guard
        applied to the static list — never bad-mark the last proxy)."""
        for other in self._socks5_enabled_eps():
            if other is ep:
                continue
            if self._station_usable(other, exclude_approaching=False):
                return True
        return False

    def set_socks5_proxies(self, proxies: list) -> None:
        """[Axe 3.1] Replace the static SOCKS5 list from config.yaml
        ``ip_rotation.socks5_proxies``.

        Validates host/port, carries per-proxy request/bad state across the
        rebuild by pid (so a hot-reload keeps counters instead of resetting
        quota walls), prunes the state of removed proxies, resets the
        round-robin cursor and re-resolves the current endpoint by pid.
        """
        new_rows = []
        for row in proxies:
            host = str(row.get("host") or "").strip()
            try:
                port = int(row.get("port"))
            except (TypeError, ValueError):
                port = 0
            if not host or not (1 <= port <= 65535):
                logger.warning("[free-ip] skipping invalid socks5 proxy %r", row)
                continue
            label = str(row.get("label") or row.get("name") or "").strip()
            new_rows.append(
                {
                    "host": host,
                    "port": port,
                    "username": row.get("username"),
                    "password": row.get("password"),
                    "enabled": bool(row.get("enabled", True)),
                    "label": label,
                    # [2026-11-06] WARP IPv4 et IPv6 peuvent partager le même
                    # host:port ; le label + ipv6 les distinguent.
                    "ipv6": bool(row.get("ipv6", False)),
                    "egress_ip": str(row.get("egress_ip") or "").strip(),
                    "managed": bool(row.get("managed", False)),
                    "container": str(row.get("container") or "").strip(),
                    "image": str(row.get("image") or "").strip(),
                    "block": str(row.get("block") or "").strip(),
                    "provider": str(row.get("provider") or "").strip(),
                    "transport_url": str(row.get("transport_url") or "").strip(),
                }
            )
        # Un label vide est autorisé (pid host:port historique), mais deux
        # labels non vides identiques collisionneraient le state/ledger.
        _labels = [row["label"] for row in new_rows if row["label"]]
        if len(_labels) != len(set(_labels)):
            logger.warning("[free-ip] duplicate socks5 label in config; check socks5_proxies")
        self._socks5_proxies = new_rows
        self._rebuild_static_eps()

    def set_https_proxies(self, proxies: list) -> None:
        """Replace the static HTTPS CONNECT proxies (NordVPN ``:89``).

        Rows use the same shape as ``socks5_proxies`` (host, port, username,
        password, enabled). They are kept in a separate list so the operator
        can enable them as a third path without touching the SOCKS5 list.
        """
        new_rows = []
        for row in proxies:
            host = str(row.get("host") or "").strip()
            try:
                port = int(row.get("port"))
            except (TypeError, ValueError):
                port = 0
            if not host or not (1 <= port <= 65535):
                logger.warning("[free-ip] skipping invalid https proxy %r", row)
                continue
            label = str(row.get("label") or row.get("name") or "").strip()
            new_rows.append(
                {
                    "host": host,
                    "port": port,
                    "username": row.get("username"),
                    "password": row.get("password"),
                    "enabled": bool(row.get("enabled", True)),
                    "label": label,
                    "ipv6": bool(row.get("ipv6", False)),
                    "egress_ip": str(row.get("egress_ip") or "").strip(),
                    "managed": bool(row.get("managed", False)),
                    "container": str(row.get("container") or "").strip(),
                    "image": str(row.get("image") or "").strip(),
                    "block": str(row.get("block") or "").strip(),
                    "provider": str(row.get("provider") or "").strip(),
                    "transport_url": str(row.get("transport_url") or "").strip(),
                }
            )
        self._manual_https_proxies = new_rows
        self._rebuild_https_list()

    def _rebuild_https_list(self) -> None:
        """Fusionne les proxys HTTPS manuels et les endpoints publics."""
        self._https_proxies = [*self._manual_https_proxies, *self._public_https_proxies]
        self._rebuild_static_eps()

    def _stop_public_worker(self, handle, delay_s: float = 0.0) -> None:
        if handle is None:
            return

        def _stop() -> None:
            try:
                handle.stop()
            finally:
                try:
                    self._public_worker_retired.remove(handle)
                except ValueError:
                    pass

        if delay_s <= 0:
            _stop()
            return
        timer = threading.Timer(float(delay_s), _stop)
        timer.daemon = True
        timer.start()
        self._public_worker_retired.append(handle)

    def clear_public_proxies(self, *, stop_worker: bool = True) -> None:
        """Retire les endpoints publics et arrête le worker (différé)."""
        refresh = getattr(self, "_public_refresh_task", None)
        if refresh is not None and not refresh.done():
            refresh.cancel()
        self._public_refresh_task = None
        old = self._public_worker
        self._public_worker = None
        self._public_signature = ""
        self._public_https_proxies = []
        self._rebuild_https_list()
        if stop_worker:
            self._stop_public_worker(old, delay_s=300.0)

    @staticmethod
    def _public_subnet(value: str) -> str:
        return public_subnet(value)

    def _select_public_rows(self, rows: list, *, max_active: int, max_per_24: int) -> list:
        return select_public_rows(rows, max_active=max_active, max_per_24=max_per_24)

    def set_public_proxies(
        self,
        rows: list,
        *,
        max_active: int = 24,
        max_per_24: int = 2,
        isolation: str = "process",
        container_image: str = "python:3.12-slim",
    ) -> int:
        """Démarre le worker isolé et publie ses URLs locales dans le pool.

        Le worker est lancé AVANT le swap : si son démarrage échoue, l'ancien
        pool public reste intact. L'ancien worker est arrêté avec un délai de
        grâce pour laisser finir les requêtes en vol.
        """
        max_active = max(1, min(64, int(max_active or 24)))
        max_per_24 = max(1, min(32, int(max_per_24 or 2)))
        mode = "container" if str(isolation or "").strip().lower() in ("container", "docker") else "process"
        image = str(container_image or "python:3.12-slim").strip() or "python:3.12-slim"
        selected = self._select_public_rows(rows, max_active=max_active, max_per_24=max_per_24)
        if not selected:
            self.clear_public_proxies()
            return 0
        known_status = self._load_public_status()
        for row in selected:
            entry = known_status.get(str(row.get("url") or ""))
            if isinstance(entry, dict):
                if not row.get("last_status"):
                    row["last_status"] = int(entry.get("last_status") or 0)
                if not row.get("last_checked_at"):
                    row["last_checked_at"] = float(entry.get("last_checked_at") or 0)
        signature = json.dumps(
            {
                "isolation": mode,
                "image": image,
                "rows": [
                    [str(row["url"]), str(row.get("egress_ip") or "")]
                    for row in selected
                ],
            },
            ensure_ascii=False,
        )
        current = self._public_worker
        alive = False
        if current is not None:
            probe = getattr(current, "is_alive", None)
            if callable(probe):
                try:
                    alive = bool(probe())
                except Exception:
                    alive = False
        if signature == getattr(self, "_public_signature", "") and alive:
            return len(self._public_https_proxies)

        upstreams = {f"p{index}": str(row["url"]) for index, row in enumerate(selected)}
        if mode == "container":
            from free.public_egress_container import start_worker_container

            handle = start_worker_container(upstreams, image=image)
        else:
            from free.public_egress_worker import start_worker_process

            handle = start_worker_process(upstreams)
        try:
            new_rows = []
            for index, row in enumerate(selected):
                parsed = urllib.parse.urlsplit(str(row["url"]))
                host = parsed.hostname or ""
                port = int(parsed.port or (443 if parsed.scheme == "https" else 80))
                egress = str(row.get("egress_ip") or "").strip()
                new_rows.append(
                    {
                        "url": str(row["url"]),
                        "host": host,
                        "port": port,
                        "username": urllib.parse.unquote(parsed.username) if parsed.username else None,
                        "password": urllib.parse.unquote(parsed.password) if parsed.password else None,
                        "enabled": True,
                        "label": f"public:{egress or host}:{port}",
                        "ipv6": bool(row.get("ipv6")),
                        "egress_ip": egress,
                        "managed": False,
                        "container": "",
                        "image": "",
                        "block": str(row.get("block") or "").strip(),
                        "provider": "public",
                        "transport_url": handle.local_proxy_url(f"p{index}"),
                        "last_status": int(row.get("last_status") or 0),
                        "last_checked_at": float(row.get("last_checked_at") or 0),
                    }
                )
        except Exception:
            handle.stop()
            raise
        old = self._public_worker
        self._public_worker = handle
        self._public_signature = signature
        self._public_https_proxies = new_rows
        self._rebuild_https_list()
        self._seed_public_ledger_proofs()
        self._stop_public_worker(old, delay_s=300.0)
        logger.info(
            "[public-proxies] active=%s isolation=%s worker_port=%s max_per_24=%s",
            len(new_rows),
            mode,
            handle.port,
            max_per_24,
        )
        return len(new_rows)

    def _seed_public_ledger_proofs(self) -> None:
        """[013] Une preuve 200 du catalogue public vaut preuve ledger.

        ``_provider_has_free_bucket('proxies')`` interroge le ledger du jour :
        une IP publique jamais servie y est ``unproven``, donc le provider est
        exclu de la sélection et aucune requête n'y passe — le bucket ne peut
        jamais naître. Verrou circulaire observé en live (``observed=0`` sur
        des centaines de requêtes alors que le catalogue avait une preuve
        200). On enregistre cette preuve réelle via le chemin canonique
        ``note_model_ip`` ; une preuve d'un autre jour UTC n'est pas reportée
        (le ledger est journalier).
        """
        rows = [
            row
            for row in (getattr(self, "_public_https_proxies", None) or [])
            if int(row.get("last_status") or 0) == 200
        ]
        if not rows:
            return
        cfg = dict(getattr(self, "_public_cfg", None) or {})
        model = str(cfg.get("free_probe_model") or "deepseek-v4.1-flash-free")
        from free.quota_ledger import utc_day

        today = utc_day(time.time())
        by_pid = {
            str(getattr(ep, "pid", "") or ""): ep
            for ep in (getattr(self, "_socks5_eps", None) or [])
            if str(getattr(ep, "provider", "") or "").strip().lower() == "public"
        }
        for row in rows:
            endpoint = by_pid.get(str(row.get("label") or ""))
            if endpoint is None or not getattr(endpoint, "egress_ip", None):
                continue
            try:
                proof_day = utc_day(float(row.get("last_checked_at") or 0))
            except (TypeError, ValueError):
                continue
            if proof_day != today:
                continue
            try:
                self.note_model_ip(model, endpoint, 200)
            except Exception:
                continue

    @staticmethod
    def _load_public_feed(path: str) -> list:
        value = str(path or "").strip()
        if not value:
            return []
        if not os.path.isabs(value):
            value = os.path.join(
                _ROOT,
                value,
            )
        rows: list = []
        try:
            with open(value, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(row, dict):
                        rows.append(row)
        except OSError as exc:
            logger.warning("[public-proxies] feed illisible %s: %s", value, exc)
        return rows

    def set_public_validator(self, callback) -> None:
        """Branche le validateur free réel (opencode) sur le scheduler."""
        self._public_validator = callback if callable(callback) else None

    def _load_public_status(self) -> dict:
        try:
            with open(self._PUBLIC_STATUS_PATH, encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _persist_public_status(self) -> None:
        path = self._PUBLIC_STATUS_PATH
        data = {
            str(row.get("url")): {
                "last_status": int(row.get("last_status") or 0),
                "last_checked_at": float(row.get("last_checked_at") or 0),
            }
            for row in self._public_https_proxies
            if row.get("url")
        }
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = f"{path}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False)
            os.replace(tmp, path)
        except OSError as exc:
            logger.debug("[public-proxies] statut non persisté: %s", exc)

    async def revalidate_public_proxies(self) -> int:
        """Re-teste les endpoints publics via le worker et retire les morts.

        Le validateur est fourni par opencode (wire free réel, capture 2.4.1).
        Un 200 ou un 429 garde l'endpoint (429 = bucket épuisé, pas proxy mort) ;
        timeout/403/5xx le retire. Si tout est mort, on conserve l'ancien pool
        plutôt que de le vider.
        """
        validator = getattr(self, "_public_validator", None)
        if not callable(validator):
            return len(self._public_https_proxies)
        endpoints = [
            ep
            for ep in self._socks5_eps
            if str(getattr(ep, "provider", "") or "").strip().lower() == "public"
        ]
        if not endpoints:
            return 0
        cfg = dict(getattr(self, "_public_cfg", None) or {})
        try:
            model = str(cfg.get("free_probe_model") or "deepseek-v4.1-flash-free")
            concurrency = int(cfg.get("free_probe_concurrency", 4) or 4)
        except (TypeError, ValueError):
            model, concurrency = "deepseek-v4.1-flash-free", 4
        try:
            statuses = await validator(
                endpoints,
                model=model,
                concurrency=max(1, min(12, concurrency)),
            )
        except Exception as exc:
            logger.warning("[public-proxies] revalidation échouée: %s", exc)
            return len(self._public_https_proxies)
        if not isinstance(statuses, dict):
            return len(self._public_https_proxies)
        quota_body = '{"error":{"type":"FreeUsageLimitError","message":"Free usage limit reached"}}'
        for endpoint in endpoints:
            status = statuses.get(str(getattr(endpoint, "pid", "") or ""))
            if status is None or int(status) not in (200, 429):
                continue
            try:
                # Alimente le health (modèle, IP) ET le journal provider-level :
                # un 429 de revalidation doit retirer l'endpoint de la
                # sélection pour CE modèle, pas seulement du dashboard.
                self.note_model_ip(
                    model,
                    endpoint,
                    int(status),
                    body=quota_body if int(status) == 429 else None,
                )
            except TypeError:
                try:
                    self.note_model_ip(model, endpoint, int(status))
                except Exception:
                    pass
            except Exception:
                pass
        now = time.time()
        kept = []
        for row in self._public_https_proxies:
            pid = str(row.get("label") or "")
            status = statuses.get(pid)
            if status is not None:
                row["last_status"] = int(status)
            row["last_checked_at"] = now
            if status is None or int(status) in (200, 429):
                kept.append(row)
        self._persist_public_status()
        if not kept:
            logger.warning("[public-proxies] revalidation: aucun endpoint sain, pool conservé")
            return len(self._public_https_proxies)
        return self.set_public_proxies(
            kept,
            max_active=int(cfg.get("max_active", 24) or 24),
            max_per_24=int(cfg.get("max_per_24", 2) or 2),
            isolation=str(cfg.get("isolation") or "process"),
            container_image=str(cfg.get("container_image") or "python:3.12-slim"),
        )

    def _ensure_public_refresh_ticker(self) -> None:
        task = getattr(self, "_public_refresh_task", None)
        if task is not None and not task.done():
            return
        cfg = getattr(self, "_public_cfg", None) or {}
        if not bool(cfg.get("enabled", False)):
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._public_refresh_task = asyncio.create_task(self._public_refresh_loop())

    async def _public_refresh_loop(self) -> None:
        while not getattr(self, "_closing", False):
            cfg = dict(getattr(self, "_public_cfg", None) or {})
            if not bool(cfg.get("enabled", False)):
                break
            try:
                interval = max(300.0, float(cfg.get("refresh_interval_s", 21600) or 21600))
            except (TypeError, ValueError):
                interval = 21600.0
            try:
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                break
            if getattr(self, "_closing", False):
                break
            cfg = dict(getattr(self, "_public_cfg", None) or {})
            if not bool(cfg.get("enabled", False)):
                break
            # Avec un validateur free réel, on re-teste le pool courant sans
            # recharger le feed (sinon les endpoints morts reviennent à chaque
            # cycle). Le rechargement du feed reste l'action manuelle/API.
            if callable(getattr(self, "_public_validator", None)):
                try:
                    await self.revalidate_public_proxies()
                except Exception as exc:
                    logger.warning("[public-proxies] revalidation feed échouée: %s", exc)
            else:
                try:
                    self.configure_public_proxies(cfg)
                except Exception as exc:
                    logger.warning("[public-proxies] refresh feed échoué: %s", exc)

    def configure_public_proxies(self, cfg: dict) -> None:
        """Applique ``ip_rotation.public_proxies`` (boot et hot-reload)."""
        if not isinstance(cfg, dict):
            return
        self._public_cfg = dict(cfg)
        if not bool(cfg.get("enabled", False)):
            if self._public_worker is not None or self._public_https_proxies:
                self.clear_public_proxies()
            return
        provider = getattr(self, "_public_rows_provider", None)
        if callable(provider):
            # [013] Le catalogue est autoritaire : le feed legacy ne doit pas
            # réinjecter des endpoints non validés lors d'un hot-reload.
            try:
                rows = list(provider() or [])
            except Exception as exc:
                logger.warning("[public-proxies] catalogue indisponible: %s", exc)
                rows = []
            if not rows:
                logger.info("[public-proxies] catalogue sans option usable : pool courant conservé")
                return
        else:
            rows = cfg.get("proxies")
            if not isinstance(rows, list):
                rows = self._load_public_feed(str(cfg.get("feed_path") or ""))
        if not rows:
            logger.warning("[public-proxies] enabled mais aucune ligne/feed")
            if self._public_worker is not None or self._public_https_proxies:
                self.clear_public_proxies()
            return
        try:
            max_active = int(cfg.get("max_active", 24) or 24)
            max_per_24 = int(cfg.get("max_per_24", 2) or 2)
        except (TypeError, ValueError):
            max_active, max_per_24 = 24, 2
        isolation = str(cfg.get("isolation") or "process").strip().lower()
        container_image = str(cfg.get("container_image") or "python:3.12-slim").strip()
        try:
            self.set_public_proxies(
                rows,
                max_active=max_active,
                max_per_24=max_per_24,
                isolation=isolation,
                container_image=container_image,
            )
        except Exception as exc:
            logger.warning("[public-proxies] démarrage worker impossible: %s", exc)
        else:
            self._ensure_public_refresh_ticker()

    def _rebuild_static_eps(self) -> None:
        """Rebuild the combined static endpoint list (SOCKS5 + HTTPS)."""
        rows = [dict(row, scheme="socks5") for row in self._socks5_proxies]
        rows += [dict(row, scheme="https") for row in self._https_proxies]
        old_by_pid = {}
        for ep in self._socks5_eps:
            old_by_pid[ep.pid] = (ep, self._per.get(ep._station))
        # [audit 2026-10-30] SIDs are index-based: a reorder/insert shifts
        # every endpoint. Remove ALL old static state first, then reattach
        # by pid; the old code only pruned removed pids and left duplicate
        # state objects on shifted sids (two proxies sharing a counter).
        for pid, (ep, per) in old_by_pid.items():
            if per is not None:
                self._per.pop(ep._station, None)
        eps = []
        for i, row in enumerate(rows):
            pid = str(row.get("label") or "").strip() or f"{row['host']}:{row['port']}"
            cls = HttpsProxyEndpoint if row.get("scheme") == "https" else Socks5Endpoint
            ep = cls(
                row["host"],
                row["port"],
                username=row.get("username"),
                password=row.get("password"),
                enabled=row.get("enabled", True),
                index=i,
                label=row.get("label"),
                ipv6=bool(row.get("ipv6", False)),
                egress_ip=row.get("egress_ip"),
                managed=bool(row.get("managed", False)),
                container=row.get("container"),
                image=row.get("image"),
                block=row.get("block"),
                provider=row.get("provider"),
                transport_url=row.get("transport_url"),
            )
            ep._quota_per_ip = getattr(self._vpn, "_quota_per_ip", 0)
            old = old_by_pid.get(pid)
            if old is not None and old[1] is not None:
                # Carry counters across the rebuild (same proxy, new sid).
                self._per[ep._station] = old[1]
            eps.append(ep)
        self._socks5_eps = eps
        _valid_sids = {e._station for e in eps}
        for _sid in list(self._per):
            if _sid < 0 and _sid not in _valid_sids:
                self._per.pop(_sid, None)
        if self._socks5_rr >= len(eps) or not eps:
            self._socks5_rr = 0
        if self._https_rr >= len(eps) or not eps:
            self._https_rr = 0
        if self._socks5_current is not None:
            cur_pid = self._socks5_current.pid
            # [Revue 19/08] Re-resolve only to an ENABLED endpoint: a config
            # hot-reload may have toggled the current proxy off — keeping it
            # current would make the stick branch serve a disabled proxy.
            # When the pid disappeared or is disabled, advance round-robin
            # to the next enabled/usable one instead (None if every proxy
            # is disabled — the request falls back to paid).
            self._socks5_current = next((e for e in eps if e.pid == cur_pid and e.enabled), None) or self._socks5_next()

    def rotate_socks5_now(self):
        """[Axe 3.1] Manual rotate — pick the next usable proxy and make it
        current (used by the dashboard rotate endpoint and the GUI throttle).
        Returns the new endpoint, or None when no alternative is usable."""
        if self._socks5_spread_enabled():
            # Already round-robining — a manual turn just advances the cursor.
            self._socks5_sticky = None
            self._socks5_current = self._socks5_next()
            return self._socks5_current
        cur = self._socks5_sticky or self._socks5_current
        ep = self._socks5_next(excluded={cur} if cur is not None else None)
        if ep is None:
            return None
        self._socks5_sticky = ep
        self._socks5_current = ep
        return ep

    # ── Connection / rotation ──────────────────────────────────

    async def ensure_connected(self):
        """Ensure every station is connected (demand-driven, NON-blocking).

        (C6) The request path never awaits a docker operation: a station
        whose tunnel is down gets a BACKGROUND reconnect — throttled per
        station by ``connect_retry_interval`` and serialized through the
        same rotation queue (C4) — and requests fall back to paid
        immediately until it is back. ``connect_next`` can raise
        ``RotationFailed`` (CRITIC(5)): the background task logs it, it
        never propagates into the request path (fail-open by design).
        """
        if not self._vpn.enabled:
            return
        if self._vpn.proxy_mode == "socks5":
            # [Axe 3.1] socks5 mode: the static proxies have no docker
            # container to reconnect — nothing to ensure (and any docker
            # kick here would violate the "NO docker in socks5 mode"
            # invariant).
            return
        for st in self._stations:
            if st.proxy_mode == "vpn" and not _station_is_up(st):
                self._kick_connect(st)

    def _kick_connect(self, station: VPNManager, forced_pool=None) -> bool:
        """Launch a background reconnect for a down station (C6).

        Throttled per station by ``connect_retry_interval`` (C2) and
        serialized through the same rotation queue as 429 rotations (C4) —
        a reconnect IS a rotation (fresh IP). Never awaited from the
        request path.

        [P0 2026-11-20] Propage le retour de ``_launch_rotation`` : les
        appelants qui marquent ``_draining_stations`` ne doivent le faire que
        si une rotation a réellement été enfilée."""
        per = self._per_station(station)
        now = time.monotonic()
        if per["last_connect_attempt"] and now - per["last_connect_attempt"] < self._connect_retry_interval:
            return False
        per["last_connect_attempt"] = now
        return bool(self._launch_rotation(station, forced_pool=forced_pool))

    async def _serve_socks5(self, ep, model: str | None):
        """Comptabilise et retourne un endpoint SOCKS5 (WARP/proxy)."""
        if not getattr(ep, "_egress_probe_attempted", False):
            ep._egress_probe_attempted = True
            try:
                await asyncio.to_thread(ep.refresh_egress, 6.0)
                if ep.egress_ip:
                    logger.info(
                        "[free-ip] %s egress resolved %s",
                        "ipv6" if getattr(ep, "ipv6", False) else "ipv4",
                        ep.egress_ip,
                    )
            except Exception:
                logger.debug(
                    "[free-ip] egress probe failed for %s", ep.pid, exc_info=True
                )
        self._active_station = ep
        per = self._per_station(ep)
        if (
            per["last_quota_per_ip"] is not None
            and per["last_quota_per_ip"] != ep._quota_per_ip
        ):
            logger.info(
                "[free-ip] socks5 quota_per_ip changed %s → %s — resetting request counter",
                per["last_quota_per_ip"],
                ep._quota_per_ip,
            )
            per["request_count"] = 0
        per["last_quota_per_ip"] = ep._quota_per_ip
        async with self._pool_pick_lock:
            per["request_count"] += 1
        self._note_model_request(model, ep)
        self._dirty_state = True
        ep.note_free_request()
        ip = ep.current_ip or ep.pid
        if ip not in per["ip_stats"]:
            per["ip_stats"][ip] = {
                "requests": 0,
                "start": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "server": "socks5",
            }
        per["ip_stats"][ip]["requests"] += 1
        self._socks5_current = ep
        return ep.socks5_url, ep

    def _provider_matches(self, endpoint, provider: str) -> bool:
        name = str(getattr(endpoint, "provider", "") or "").strip().lower()
        if provider == "warp":
            return name == "warp" or (not name and bool(getattr(endpoint, "managed", False)))
        if provider == "proxies":
            # Un endpoint WARP sans `provider` explicite ne doit jamais être
            # servi comme proxy public : forcer `proxies` renvoyait du WARP.
            if name == "warp":
                return False
            if not name and bool(getattr(endpoint, "managed", False)):
                return False
            return True
        return True

    def duplicate_egress_groups(self, endpoints: list | None = None) -> dict[str, list[str]]:
        """Buckets partagés par plusieurs endpoints actifs (WARP/proxys)."""
        from free.egress_reconcile import duplicate_bucket_groups

        eps = list(endpoints if endpoints is not None else self._socks5_enabled_eps())
        return duplicate_bucket_groups(eps)

    def unique_egress_buckets(self, endpoints: list | None = None) -> int:
        """Nombre de buckets d'egress uniques (pas d'endpoints)."""
        from free.egress_reconcile import unique_bucket_count

        eps = list(endpoints if endpoints is not None else self._socks5_enabled_eps())
        return unique_bucket_count(eps)

    def refresh_socks5_egress(self, *, force: bool = False, timeout_s: float = 6.0) -> list[dict]:
        """Réconcilie l'egress live des endpoints WARP/proxys managés.

        Throttlé à 300 s sauf ``force``. Ne touche pas aux endpoints non
        managés (proxys statiques dont l'IP peut être fixe).
        """
        now = time.monotonic()
        last = float(getattr(self, "_last_socks5_egress_refresh", 0.0) or 0.0)
        if not force and now - last < 300.0:
            return []
        self._last_socks5_egress_refresh = now
        from free.egress_reconcile import reconcile_endpoint

        results: list[dict] = []
        for endpoint in list(getattr(self, "_socks5_eps", None) or []):
            if not bool(getattr(endpoint, "enabled", True)):
                continue
            if not bool(getattr(endpoint, "managed", False)):
                continue
            try:
                result = reconcile_endpoint(
                    endpoint,
                    persist=self._persist_socks5_egress,
                    timeout_s=timeout_s,
                )
                if result.get("ok") and result.get("reason") == "changed":
                    try:
                        health = self._station_health.get(
                            int(getattr(endpoint, "_station", 0))
                        )
                        if health is not None:
                            health.repair_succeeded()
                    except Exception:
                        pass
                results.append(result)
            except Exception:
                continue
        return results

    def egress_endpoint_counts(self) -> dict[str, dict[str, int]]:
        """Compte les endpoints WARP/proxys pour le conseiller de capacité."""
        return _egress_endpoint_counts(self)

    def provider_request_counts(self) -> dict[str, int]:
        """Requêtes assignées par provider (cumul depuis le démarrage)."""
        return _provider_request_counts(self)

    def endpoint_request_counts(self) -> list[dict[str, Any]]:
        """Compteurs par endpoint (cumul) pour détecter un point chaud."""
        return _endpoint_request_counts(self)

    def endpoint_inventory(self) -> list[dict[str, Any]]:
        """Inventaire des endpoints WARP/proxys pour la carte Capacité.

        ``index`` est l'index de la ligne dans ``_socks5_proxies``, donc
        directement utilisable par ``/api/vpn/socks5/toggle``.
        """
        out: list[dict[str, Any]] = []
        for fallback_index, endpoint in enumerate(
            list(getattr(self, "_socks5_eps", None) or [])
        ):
            if isinstance(endpoint, HttpsProxyEndpoint):
                continue
            try:
                index = -1 - int(getattr(endpoint, "_station", -1))
            except (TypeError, ValueError):
                index = fallback_index
            if index < 0:
                index = fallback_index
            provider = "warp" if self._provider_matches(endpoint, "warp") else "proxies"
            usable = False
            try:
                usable = bool(self._socks5_usable(endpoint, exclude_approaching=False))
            except Exception:
                usable = bool(getattr(endpoint, "enabled", False))
            out.append(
                {
                    "index": index,
                    "provider": provider,
                    "label": str(
                        getattr(endpoint, "label", "")
                        or getattr(endpoint, "pid", "")
                        or ""
                    ),
                    "host": str(getattr(endpoint, "host", "") or ""),
                    "port": int(getattr(endpoint, "port", 0) or 0),
                    "enabled": bool(getattr(endpoint, "enabled", False)),
                    "usable": usable,
                    "egress_ip": str(getattr(endpoint, "egress_ip", "") or ""),
                    "managed": bool(getattr(endpoint, "managed", False)),
                }
            )
        return out

    def _socks5_pick_for(
        self, provider: str | None, *, excluded=None, conversation_key: str | None = None,
        model: str | None = None,
    ):
        """Choisit un endpoint SOCKS5 du provider demandé (warp/proxies)."""
        if provider not in ("warp", "proxies"):
            return self._socks5_pick(
                excluded=excluded, conversation_key=conversation_key, model=model
            )
        key = str(conversation_key or "").strip()
        excluded_set = set(excluded or ())
        for _ in range(len(self._socks5_enabled_eps()) + 1):
            ep = self._socks5_pick(
                excluded=excluded_set, conversation_key=conversation_key, model=model
            )
            if ep is None:
                return None
            if self._provider_matches(ep, provider):
                return ep
            excluded_set.add(ep)
            if key:
                self._socks5_affinity.pop(key, None)
            conversation_key = None
        return None

    def set_egress_config(
        self,
        *,
        providers: list[str] | None = None,
        strategy: str | None = None,
        weights: dict[str, int] | None = None,
    ) -> None:
        if providers is not None:
            self._egress_providers = [
                str(p or "").strip().lower() for p in providers if str(p or "").strip()
            ]
        if strategy in ("fallback", "balance"):
            self._egress_strategy = strategy
        if isinstance(weights, dict):
            self._egress_weights = {
                str(k).strip().lower(): max(0, int(v))
                for k, v in weights.items()
                if str(k).strip()
            }
        self._egress_swrr.reset()

    def _provider_recently_refused(
        self, provider: str, *, now: float | None = None, window_s: float = 300.0
    ) -> bool:
        """Provider-level circuit breaker from real upstream outcomes.

        A fresh IP is not always a fresh bucket: when every recent attempt
        from one provider returned 429 and none returned 200, its ranges are
        refused upstream. Rotating inside it only burns time and auth.
        """
        log = getattr(self, "_egress_outcome_log", None) or ()
        # Entries are stamped with time.monotonic() by _note_egress_outcome.
        ts = time.monotonic() if now is None else float(now)
        attempts = 0
        ok = 0
        for entry in list(log):
            try:
                created_at, name, status = entry
            except (TypeError, ValueError):
                continue
            if str(name) != provider:
                continue
            try:
                if ts - float(created_at) > window_s:
                    continue
            except (TypeError, ValueError):
                continue
            attempts += 1
            if int(status) == 200:
                ok += 1
        return attempts >= 3 and ok == 0

    def _provider_has_free_bucket(
        self, provider: str, excluded=None, model: str | None = None
    ) -> bool:
        """Un provider a-t-il au moins un bucket non bloqué pour ce modèle ?

        La simple santé du tunnel ne suffit pas : une station peut être
        « usable » mais avoir son bucket (modèle, IP) en quarantaine. Sans ce
        filtre, le préflight voit une capacité globale et le client reçoit un
        429 alors qu'un autre provider (WARP/public) est sain.
        """
        if self._provider_recently_refused(provider):
            # The upstream refused every recent request from this provider:
            # its IP ranges are burned even though individual buckets still
            # look pending. Do not pin a client request on it.
            return False
        excluded = excluded or set()
        if provider == "nordvpn":
            for station in list(getattr(self, "_stations", None) or []):
                if station in excluded:
                    continue
                try:
                    if not self._station_usable(station, exclude_approaching=False):
                        continue
                    if model:
                        if self.model_ip_block_remaining(model, station) > 0:
                            continue
                        if not self.model_bucket_usable(model, station):
                            continue
                        # [2026-11-30] Le bootstrap de preuve est cassé par
                        # construction : exiger une preuve CLIENT pour choisir
                        # NordVPN, alors que la preuve client ne peut naître que
                        # d'une requête routée vers NordVPN, crée un cercle
                        # vicieux dès que WARP existe. `model_bucket_usable` est
                        # déjà adossé à un vrai 200 (sonde free-gate du
                        # catalogue) : c'est une preuve suffisante pour
                        # l'éligibilité du provider. La première requête cliente
                        # qui passe produira ensuite la preuve `client_usable`.
                    return True
                except Exception:
                    continue
            return False
        if provider in ("warp", "proxies"):
            for endpoint in self._socks5_enabled_eps():
                if endpoint in excluded or not self._provider_matches(endpoint, provider):
                    continue
                try:
                    if not self._socks5_usable(endpoint, exclude_approaching=False):
                        continue
                    if model:
                        if self.model_ip_block_remaining(model, endpoint) > 0:
                            continue
                        if not self.model_bucket_usable(model, endpoint):
                            continue
                    return True
                except Exception:
                    continue
            return False
        return True

    def _direct_allowed(self) -> bool:
        """[022 T008] Le direct n'est utilisé que s'il est explicitement permis.

        ``proxy_mode=direct`` (choix opérateur) ou ``direct_allowed=1`` (GUI /
        ``DIRECT_ALLOWED``). Sinon le provider `direct` est ignoré, même s'il
        figure dans la liste configurée.
        """

        try:
            from free.reserve_settings import get_bool

            if get_bool("direct_allowed", False):
                return True
        except Exception:
            pass
        try:
            return (
                str(getattr(self._vpn, "proxy_mode", "") or "").lower()
                == "direct"
            )
        except Exception:
            return False

    def _available_egress_providers(
        self, excluded=None, model: str | None = None
    ) -> list[str]:
        out: list[str] = []
        for name in self._egress_providers:
            if name in ("nordvpn", "warp", "proxies"):
                if self._provider_has_free_bucket(name, excluded, model=model):
                    out.append(name)
            elif name == "direct" and self._direct_allowed():
                out.append(name)
        return out

    def _provider_for_sid(self, sid: int) -> str:
        if sid > 0:
            return "nordvpn"
        try:
            endpoints = self._socks5_enabled_eps()
        except Exception:
            return ""
        for endpoint in endpoints:
            try:
                if int(getattr(endpoint, "_station", 0) or 0) != sid:
                    continue
            except (TypeError, ValueError):
                continue
            try:
                return "warp" if self._provider_matches(endpoint, "warp") else "proxies"
            except Exception:
                return "proxies"
        return ""

    def _provider_for_station(self, station) -> str:
        provider = str(getattr(station, "provider", "") or "").strip().lower()
        if provider == "public":
            return "proxies"
        if provider in ("warp", "nordvpn", "proxies", "direct"):
            return provider
        try:
            return self._provider_for_sid(int(getattr(station, "_station", 0) or 0))
        except Exception:
            return ""

    def _note_egress_outcome(self, station, status: int) -> None:
        """Fail-soft : les pools hermétiques de tests n'ont pas ce journal."""
        try:
            provider = self._provider_for_station(station)
            if not provider:
                return
            log = getattr(self, "_egress_outcome_log", None)
            if log is None:
                log = deque(maxlen=512)
                self._egress_outcome_log = log
            log.append((time.monotonic(), provider, int(status)))
        except Exception:
            return

    def _ipstate_store(self):
        """Store ``egress_ip_state`` du pool — injectable pour les tests.

        Défaut hors test : le singleton de production. Sous pytest sans store
        injecté, on n'écrit rien : les bases de test ne doivent pas polluer
        ``registry.db`` (même garde que ``QuotaLedger.__post_init__``). Un test
        qui veut exercer ce chemin injecte ``pool._ipstate_store_override``.
        """
        override = getattr(self, "_ipstate_store_override", None)
        if override is not None:
            return override
        try:
            from core.testing import under_test

            if under_test():
                return None
        except Exception:
            pass
        try:
            from free import ip_state as _ipstate

            return _ipstate.store()
        except Exception:
            return None

    def _note_ip_state_quota(
        self,
        model,
        station,
        ip,
        body,
        error_type: str,
        retry_after,
        *,
        format_ok: bool = True,
        status: int | None = None,
    ) -> None:
        """[024 Phase 1.5 / T316] Un 429 quota marque l'IP ``spent`` (principe IV).

        Écrit dans ``egress_ip_state`` (lu par ``wire_admission.admit_ip``) :
        l'IP est refusée jusqu'à son ``reset_at``. Idempotent, fail-soft ; ne
        s'applique qu'à un vrai quota (``FreeUsageLimitError``), jamais à un 429
        transitoire.
        """
        try:
            quota = str(error_type or "") == "FreeUsageLimitError" or (
                body is not None and "free usage limit" in str(body).lower()
            )
            is_429 = int(status or 0) == 429
            # [T322 / XVIII] Sur un wire NON vérifié, un 429 ne prouve ni le
            # quota ni le format : on ne touche pas à l'état de l'IP (c'est
            # notre requête qu'il faut corriger). C'est la leçon des 181 faux
            # burns. Un `FreeUsageLimitError` sur un wire vérifié reste un
            # quota ; un rejet de forme explicite (`FreeTierError`…) sur un
            # wire vérifié brûle l'IP 24 h.
            if is_429 and not format_ok:
                return
            is_format = False
            if is_429 and format_ok:
                try:
                    from free.classify_429 import FORMAT, classify_429 as _classify_429  # noqa: I001

                    _verdict = _classify_429(
                        429, body=body, ip_proven=True, wire_fp_match=True
                    )
                    is_format = str(_verdict.cls) == str(FORMAT)
                except Exception:
                    is_format = False
            if not (quota or is_format):
                return
            ip_s = str(ip or "").strip() or str(
                getattr(station, "current_ip", "") or ""
            ).strip()
            if not ip_s:
                return
            provider = self._provider_for_station(station)
            if not provider:
                return
            store = self._ipstate_store()
            if store is None:
                return
            if is_format:
                store.note_format_burn(
                    provider,
                    ip_s,
                    reason=f"format 429 ({model})",
                )
                return
            if not quota:
                return
            # [correctif Muse Ember 2026-12-15] Même échéance que le
            # ledger : Retry-After explicite du provider, sinon parc
            # court de re-test (120 s) juste après un 200 récent,
            # sinon reset journalier (prochain 00:00 UTC). Sans ce
            # alignement, une IP « spent » restait exclue jusqu'à
            # minuit UTC alors même que le ledger la ré-testait.
            try:
                _ra_spent = float(retry_after or 0.0)
            except (TypeError, ValueError):
                _ra_spent = 0.0
            _now_spent = time.time()
            # [429-client 2026-12-17] Preuve 200 récente lue en mémoire,
            # dans le ledger persisté et dans station_evidence (survit au
            # redémarrage). Un RA absent ou tronqué au plafond opencode
            # (1200 s) ne distingue plus un reset journalier d'un refus de
            # rafale : re-test court 120 s, comme le ledger.
            try:
                _recent_ok = bool(self._recent_200_proof(model, station, ip_s))
            except Exception:
                # Doubles/tests partiels : repli sur l'état mémoire seul.
                try:
                    _st_spent = self._model_ip_state(model, station, ip_s)
                    _last_ok_spent = float(_st_spent.get("last_ok_at") or 0.0)
                    _recent_ok = _last_ok_spent > 0 and (
                        time.monotonic() - _last_ok_spent
                    ) <= 300.0
                except Exception:
                    _recent_ok = False
            try:
                from free.quota_ledger import _CAPPED_RETRY_AFTER_S as _CAP_SPENT
            except Exception:
                _CAP_SPENT = 1200.0
            _ra_untrusted = _ra_spent <= 0 or _ra_spent >= float(_CAP_SPENT)
            if _ra_untrusted and _recent_ok:
                reset_at = _now_spent + 120.0
            else:
                try:
                    from free.quota_ledger import provider_reset_at as _pra_spent

                    reset_at = _pra_spent(_ra_spent, now=_now_spent)
                except Exception:
                    from free.classify_429 import next_utc_midnight

                    reset_at = (
                        _now_spent + _ra_spent
                        if _ra_spent > 0
                        else next_utc_midnight()
                    )
            store.note_quota(
                provider,
                ip_s,
                reset_at=reset_at,
                reason=f"client 429 quota ({model})",
            )
        except Exception:
            return

    def _clear_ip_state_quota_on_success(self, station, ip) -> None:
        """[024 option 2] Un 200 réel lève un ``spent`` périmé (principe VII).

        Le ledger efface déjà l'exhaustion sur un 200 observé ; ``egress_ip_state``
        doit suivre, sinon la barrière dure T317 (``_spent_egress_ips``) continue
        d'exclure une IP qui vient de répondre 200 — la preuve de qualification
        serait annulée par un 429 antérieur. Retour à ``unproven`` (jamais
        directement ``proven`` sans ``wire_fp``), idempotent et fail-soft.
        """
        try:
            ip_s = str(ip or "").strip() or str(
                getattr(station, "current_ip", "") or ""
            ).strip()
            if not ip_s:
                return
            provider = self._provider_for_station(station)
            if not provider:
                return
            store = self._ipstate_store()
            if store is None:
                return
            current = store.get(provider, ip_s)
            # [T322 / XVIII] Un 200 avec wire validé lève aussi la quarantaine
            # `burned` (24 h), pas seulement un `spent` de quota.
            if current is None or str(getattr(current, "state", "")) not in (
                "spent",
                "burned",
            ):
                return
            from free.ip_state import UNPROVEN

            store.transition(provider, ip_s, UNPROVEN, reason="observed 200 proof")
            self._spent_egress_cache = None
        except Exception:
            return

    def _spent_egress_ips(self, *, now: float | None = None) -> set[str]:
        """[024 T317 / T316] IPs d'egress ``spent`` non expirées.

        Une IP dont le quota est épuisé (429, T316) n'est pas servie avant son
        ``reset_at`` : la sélection la refuse et la chaîne bascule sur
        WARP/proxys/direct. Cache 2 s. ``None`` (aucun store — sous pytest sans
        override) → ensemble vide : aucun effet sur les tests hermétiques.
        """
        ts = time.time() if now is None else now
        cached = getattr(self, "_spent_egress_cache", None)
        if cached is not None:
            try:
                expires, ips = cached
                if ts < float(expires):
                    return set(ips)
            except Exception:
                pass
        store = self._ipstate_store()
        if store is None:
            self._spent_egress_cache = (ts + 2.0, frozenset())
            return set()
        ips: set[str] = set()
        try:
            for st in store.list():
                # [T322 / XVIII] `burned` = 429 de format sur IP non prouvée :
                # exclue au moins 24 h, exactement comme une IP `spent`.
                if str(getattr(st, "state", "")) not in ("spent", "burned"):
                    continue
                try:
                    if st.reset_elapsed(ts):
                        continue
                except Exception:
                    pass
                ip = str(getattr(st, "ip", "") or "")
                if ip:
                    ips.add(ip)
        except Exception:
            pass
        self._spent_egress_cache = (ts + 2.0, frozenset(ips))
        return set(ips)

    def _adaptive_health(self, available: list[str]) -> dict[str, dict]:
        """Agrège les 429/succès récents par provider (journal provider-level)."""
        now = time.monotonic()
        adaptive = getattr(self, "_egress_adaptive", None) or {}
        try:
            window = float(adaptive.get("window_s", 300.0) or 300.0)
        except (TypeError, ValueError):
            window = 300.0
        stats = {
            name: {
                "ok": 0,
                "n429": 0,
                "recent_429": 0,
                "blocked": 0,
                "states": 0,
            }
            for name in available
        }
        for created_at, provider, status in list(getattr(self, "_egress_outcome_log", ())):
            if now - float(created_at) > window:
                continue
            bucket = stats.get(str(provider))
            if bucket is None:
                continue
            if int(status) == 429:
                bucket["n429"] += 1
                bucket["recent_429"] += 1
            elif int(status) == 200:
                bucket["ok"] += 1
        # Le blocage dur reste lu sur l'état (modèle, IP) : un bucket bloqué
        # plusieurs heures ne doit pas redevenir prioritaire sous prétexte que
        # le journal a oublié le 429.
        for (_mid, sid, _ip), state in list(getattr(self, "_model_ip_health", {}).items()):
            try:
                name = self._provider_for_sid(int(sid))
            except (TypeError, ValueError):
                continue
            bucket = stats.get(name)
            if bucket is None:
                continue
            if float(state.get("blocked_until") or 0.0) > now:
                bucket["blocked"] += 1
            bucket["states"] += 1
        for bucket in stats.values():
            bucket["blocked_ratio"] = bucket["blocked"] / max(1, bucket["states"])
        return stats

    def _select_egress_provider(self, available: list[str]) -> str | None:
        if not available:
            return None
        if self._egress_strategy != "balance":
            return available[0]
        if len(available) == 1:
            return available[0]
        weights = normalize_weights(self._egress_weights, available)
        adaptive = getattr(self, "_egress_adaptive", None) or {}
        if adaptive.get("enabled"):
            weights = compute_adaptive_weights(
                weights,
                self._adaptive_health(available),
                min_samples=int(adaptive.get("min_samples", 3) or 3),
                recent_429_penalty=float(adaptive.get("recent_429_penalty", 0.25) or 0.25),
                min_weight_pct=int(adaptive.get("min_weight_pct", 2) or 0),
            )
        return self._egress_swrr.pick(weights) or available[0]

    async def on_request(
        self,
        forced_pool=None,
        excluded=None,
        model: str | None = None,
        conversation_key: str | None = None,
    ) -> tuple[str | None, VPNManager | Socks5Endpoint | None]:
        """Called before each free model request.

        Returns ``(proxy_url, station)`` — the SOCKS5 URL of the best
        station and that station itself (opencode.py keys the (model, IP)
        cooldown on the station's IP and marks THAT station on 429).
        ``(None, None)`` when disabled or no tunnel — caller falls back to
        direct/paid as before.

        ``excluded`` ([2026-10-29]) : stations dont la clé (modèle, IP) est
        déjà en cooldown trial-exhausted. Le pool ne connaît pas les modèles ;
        l'appelant lui passe l'ensemble pour ne pas re-striker une IP morte
        alors qu'une station fraîche existe. ``None`` = comportement historique.

        Dual-clutch: never wait for a rotation. If the best station is
        approaching quota and another station is usable, switch to the
        other station IMMEDIATELY and let the departed station rotate in
        the background.
        """
        if not self.enabled:
            return None, None

        if not model:
            # Éviter de re-striker une IP dont le bucket journalier est épuisé
            # même quand l'appelant n'a pas fourni le modèle (retry, hedge).
            model = getattr(self, "_last_model", None)

        await self.ensure_connected()

        if self._vpn.proxy_mode in ("socks5", "auto_egress"):
            # [P0 2026-11-14] In `vpn` mode the WARP endpoints are not the
            # egress: scanning and rotating them on every request only spammed
            # `[warp-rotate] on_request` and added network churn.
            try:
                # [P1 2026-11-20] T130 — pas de log par requête : 23 598
                # lignes `[warp-rotate]` mesurées dans le debug.log. On ne
                # journalise qu'au CHANGEMENT d'état, en DEBUG.
                _wr_state = (
                    bool(getattr(self._vpn, "enabled", False)),
                    str(getattr(self._vpn, "proxy_mode", "") or ""),
                )
                if getattr(self, "_warp_on_request_state", None) != _wr_state:
                    self._warp_on_request_state = _wr_state
                    logger.debug(
                        "[warp-rotate] on_request enabled=%s mode=%s (changement d'état)",
                        _wr_state[0],
                        _wr_state[1],
                    )
                self.rotate_exhausted_managed()
            except Exception:
                pass

        # Backward-compatible launch wrappers: tests/doubles historically
        # expose _launch_rotation(station)/_kick_connect(station) only.
        def _rot(_st):
            if forced_pool is None:
                return self._launch_rotation(_st)
            return self._launch_rotation(_st, forced_pool=forced_pool)

        def _kick(_st):
            if forced_pool is None:
                return self._kick_connect(_st)
            return self._kick_connect(_st, forced_pool=forced_pool)

        self._total_free_requests += 1
        if model:
            self._last_model = str(model)

        runtime_mode = self._vpn.proxy_mode
        mode = runtime_mode
        preferred_socks: str | None = None
        order = [
            str(p or "").strip().lower()
            for p in (getattr(self, "_egress_providers", None) or [])
            if str(p or "").strip()
        ]
        if runtime_mode in ("vpn", "auto_egress") and order:
            available = self._available_egress_providers(excluded, model=model)
            chosen = self._select_egress_provider(available)
            logger.debug(
                "[free-ip] on_request runtime=%s order=%s available=%s chosen=%s",
                runtime_mode,
                order,
                available,
                chosen,
            )
            if chosen == "nordvpn":
                mode = "vpn"
                preferred_socks = None
            elif chosen in ("warp", "proxies"):
                mode = "socks5"
                preferred_socks = chosen
            elif chosen == "direct":
                mode = "direct"
        if mode == "direct":
            # [proxy_mode] all free traffic goes direct (residential IP) —
            # uniform with muse-spark: no tunnel attempt. Debug-level to
            # avoid per-request spam.
            logger.debug("[free-ip] proxy_mode=direct → free served direct (no tunnel pick)")
        if mode == "socks5":
            # [Axe 3.1] Static SOCKS5 list — NO docker.
            # [2026-11-06] Affinité par conversation ; le round-robin des
            # nouvelles conversations n'est actif que si la GUI le demande
            # (`_socks5_spread_enabled` : toggle SOCKS5 + free_parallel/routing).
            ep = self._socks5_pick_for(
                preferred_socks,
                excluded=excluded,
                conversation_key=conversation_key,
                model=model,
            )
            if ep is not None:
                return await self._serve_socks5(ep, model)
            # Try the other SOCKS5 provider before falling back to NordVPN:
            # a refused Docker provider must not shadow a healthy WARP fleet.
            for _alt in ("warp", "proxies"):
                if _alt == preferred_socks or _alt not in order:
                    continue
                _alt_ep = self._socks5_pick_for(
                    _alt,
                    excluded=excluded,
                    conversation_key=conversation_key,
                    model=model,
                )
                if _alt_ep is not None:
                    logger.info("[free-ip] SOCKS5 fallback provider %s", _alt)
                    return await self._serve_socks5(_alt_ep, model)
            if runtime_mode in ("vpn", "auto_egress") and order:
                # Auto-Egress : le provider SOCKS5 prioritaire n'a rien donné
                # → on retombe sur le provider suivant (NordVPN).
                mode = runtime_mode
            else:
                return None, None

        if (
            mode in ("vpn", "auto_egress")
            and self._socks5_fallback_enabled
            and forced_pool is None
            and self.usable_station_count_excluding(excluded, model=model) == 0
        ):
            ep = self._socks5_fallback_next(excluded)
            if ep is not None:
                if not ep.egress_ip:
                    try:
                        await asyncio.to_thread(ep.refresh_egress, 6.0)
                    except Exception:
                        pass
                logger.info(
                    "[free-ip] no usable docker station - SOCKS5 fallback %s", ep.pid
                )
                self._socks5_current = ep
                return ep.socks5_url, ep

        if (
            mode in ("vpn", "auto_egress")
            and self._https_fallback_enabled
            and forced_pool is None
            and self.usable_station_count_excluding(excluded, model=model) == 0
        ):
            ep = self._https_next(excluded)
            if ep is not None:
                if not ep.egress_ip:
                    try:
                        await asyncio.to_thread(ep.refresh_egress, 6.0)
                    except Exception:
                        pass
                logger.info("[free-ip] no usable docker station — HTTPS fallback %s", ep.pid)
                self._socks5_current = ep
                return ep.socks5_url, ep

        if mode in ("vpn", "auto_egress"):
            # [v6 P1-4] pick+increment race — lock <50µs, pas sur ensure_connected
            async with self._pool_pick_lock:
                if excluded:
                    station = self._best_station_excluding_many(excluded, forced_pool, model=model)
                    if station is None:
                        # [2026-10-29] Toutes les stations sont trial-dead :
                        # on retente l'une d'elles plutôt que de rendre None.
                        # Un 429 amont réel déclenche la rotation de cette
                        # station ; None produisait un 502 vide sans rotation.
                        station = self._best_station(forced_pool, model=model)
                else:
                    station = self._best_station(forced_pool, model=model)
            if station is None and forced_pool is not None:
                for st in self._stations:
                    if not _station_is_up(st):
                        continue
                    try:
                        # [P3.2] bail court — 2s au lieu de 10s, au-delà on sert direct/paid et le pin finit en background si possible
                        _geo_timeout = float(_yaml_get("geo", "pin_inline_timeout_s", 2) or 2)
                        ok = await st.ensure_geo_egress(forced_pool, timeout=_geo_timeout)
                        if ok:
                            station = (
                                self._best_station_excluding_many(excluded, forced_pool, model=model)
                                if excluded
                                else self._best_station(forced_pool, model=model)
                            )
                            if station is None and excluded:
                                station = self._best_station(forced_pool, model=model)
                            if station is not None:
                                self._active_station = station
                                per = self._per_station(station)
                                per["last_quota_per_ip"] = station._quota_per_ip
                                # [plan v10 §14.3.10] la branche geo incrémentait
                                # request_count SANS jamais consulter le seuil :
                                # une station au seuil servait indéfiniment sous
                                # geo-pool. Même logique que le chemin normal.
                                per["request_count"] += 1
                                self._note_model_request(model, station)
                                self._dirty_state = True
                                self._plan_proactive_rotation(model, station)
                                _thr = self._rotation_threshold(station, model)
                                if _thr > 0 and per["request_count"] >= _thr:
                                    logger.info(
                                        "[free-ip] st%d geo-branch over quota threshold (%d/%d) — rotation kick",
                                        station._station,
                                        per["request_count"],
                                        station._quota_per_ip,
                                    )
                                    if _thr <= 1:
                                        _kick(station)
                                    else:
                                        _rot(station)
                                station.note_free_request()
                                ip = station.current_ip or "unknown"
                                if ip not in per["ip_stats"]:
                                    per["ip_stats"][ip] = {
                                        "requests": 0,
                                        "start": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                        "server": station.current_server.get("name", "?")
                                        if station.current_server
                                        else "?",
                                    }
                                per["ip_stats"][ip]["requests"] += 1
                                return station.socks5_url, station
                            break
                    except Exception:
                        continue
                # [fiabilisation 05/09] refus geo explicite : quelles stations
                # existent et pourquoi aucune ne passe (évite le « 1 routable »
                # incompréhensible côté client — voir usability_report).
                try:
                    _states = ",".join(
                        f"{getattr(s, '_station', '?')}:{getattr(s, 'status', '?')}" for s in self._stations
                    )
                    logger.warning(
                        "[free-ip] geo-mismatch forced_pool=%s stations=[%s] — aucune station compatible",
                        sorted(forced_pool) if forced_pool else None,
                        _states,
                    )
                except Exception:
                    pass
                return None, None
            if station is None:
                return None, None
            self._active_station = station
            per = self._per_station(station)
            # Hot-reload guard (CRITIC(11)): when quota_per_ip changed via
            # config, the counter refers to the OLD quota — reset lazily so
            # the new quota applies from the next request on.
            if per["last_quota_per_ip"] is not None and per["last_quota_per_ip"] != station._quota_per_ip:
                logger.info(
                    "[free-ip] quota_per_ip changed %s → %s — resetting request counter",
                    per["last_quota_per_ip"],
                    station._quota_per_ip,
                )
                per["request_count"] = 0
            per["last_quota_per_ip"] = station._quota_per_ip

            # Approaching quota (C3 threshold — station 2 crosses first):
            # switch to the other station NOW (rotation of the departed one
            # runs in the background — zero wait, zero paid fallback). When
            # no other station is usable, keep serving on this one and
            # rotate it in the background — the request path never blocks
            # on a docker rotation (C6).
            _thr = self._rotation_threshold(station, model)
            if _thr > 0 and per["request_count"] >= _thr:
                _dual_excl = set(excluded or ()) | {station}
                other = self._best_station_excluding_many(_dual_excl, forced_pool, model=model)
                if other is None:
                    other = self._best_station_excluding(station, forced_pool, model=model)
                if other is not None:
                    logger.info(
                        "[free-ip] station %d approaching quota (%d/%d) — "
                        "dual-clutch switch to station %d, rotating in background",
                        station._station,
                        per["request_count"],
                        station._quota_per_ip,
                        other._station,
                    )
                    # [Revue 19/08] Degenerate threshold (= 1, quota headroom
                    # collapsed — the floor in _rotation_threshold): every
                    # request crosses it, so an UNTHROTTLED _launch_rotation
                    # would re-queue a rotation per request (churn, docker
                    # hot-loop). The throttled kick (last_connect_attempt /
                    # _connect_retry_interval) paces rotation attempts; the
                    # request still passes to `other` with zero wait.
                    if _thr <= 1:
                        _queued = _kick(station)
                    else:
                        _queued = _rot(station)
                    if self._is_spare(other):
                        self._spare_promoted = True
                    # [P0 2026-11-20] Marquer `_draining` seulement si une
                    # rotation a été enfilée — sinon la station resterait
                    # exclue de la sélection à vie. Seul un `False` explicite
                    # empêche le marquage.
                    if _queued is not False:
                        self._draining_stations.add(int(station._station))
                    station = other
                    self._active_station = station
                    per = self._per_station(station)
                    per["last_quota_per_ip"] = station._quota_per_ip
                else:
                    # [17/08] No other station usable and THIS one is over
                    # threshold. Serving its current IP would be a burned IP —
                    # the free request would 429 → paid on every request while
                    # the rotation crawls. Kick the rotation and WAIT for it
                    # (bounded by rotation_wait_timeout): serve the fresh IP
                    # if it lands (switch_ip resets the counter), else return
                    # (None, None) → paid now, never a guaranteed 429.
                    logger.info(
                        "[free-ip] station %d at threshold (%d/%d), "
                        "waiting ≤%.0fs for rotation (no other station usable)",
                        station._station,
                        per["request_count"],
                        station._quota_per_ip,
                        self._rotation_wait_timeout,
                    )
                    _kick(station)
                    # [P3.1-B] hedge opt-in — après paid_hedge_after_ms sans IP fraîche, rendre paid early
                    # [PLAN-corrections-429 G2] strict_free : ZÉRO jambe paid —
                    # paid early refusé (le caller _try_free_model_first refuse
                    # en local via FreeQuotaExhausted).
                    if getattr(self, "_strict_free", False):
                        return None, None
                    if getattr(self, "_paid_hedge_after_ms", 0) and self._paid_hedge_after_ms > 0:
                        try:
                            ok = await asyncio.wait_for(
                                self._await_rotation(station), timeout=self._paid_hedge_after_ms / 1000.0
                            )
                        except TimeoutError:
                            return None, None
                        if not ok:
                            return None, None
                    else:
                        if not await self._await_rotation(station):
                            return None, None
                    # Keep the station that just landed the fresh IP —
                    # switch_ip reset its counter, so this request counts
                    # as the first on the new (model, IP) cooldown key.
                    self._active_station = station
                    per = self._per_station(station)
                    per["last_quota_per_ip"] = station._quota_per_ip

            # Only count requests that actually went through the tunnel —
            # when the VPN is down, requests go direct on a residential IP
            # and must not advance the rotation counter ([5]).
            # [v6 P1-4] increment sous lock (évite sur-quota 429)
            async with self._pool_pick_lock:
                per["request_count"] += 1
            self._note_model_request(model, station)
            self._dirty_state = True
            self._plan_proactive_rotation(model, station)
            # [roadmap] Rotation proactive pilotée par le score mesuré :
            # seulement après N scores bas consécutifs, et en arrière-plan.
            try:
                _sel = getattr(self, "selector", None)
                if _sel is not None and _sel.enabled and _sel.should_rotate(station):
                    # [audit 2026-10-30] Quality-driven rotation must obey the
                    # same anti-flap/maintenance guards as latency rotation.
                    _blocked = False
                    _eng = getattr(self, "latency_engine", None)
                    if _eng is not None:
                        try:
                            if getattr(_eng, "paused", False):
                                _blocked = True
                            if time.monotonic() < float(getattr(_eng, "_global_paused_until", 0.0) or 0.0):
                                _blocked = True
                            if not _blocked and getattr(_eng.cfg, "enabled", False):
                                _ok, _why = _eng.can_soft_rotate(
                                    int(station._station), len(self._stations)
                                )
                                _blocked = not _ok
                        except Exception:
                            pass
                    if _blocked or self._fleet_slow_lane():
                        # Upstream globalement lent / maintenance : tourner ne
                        # répare rien et consommerait une IP.
                        try:
                            station._quality_low_count = 0
                        except Exception:
                            pass
                    else:
                        self._launch_rotation(
                            station,
                            forced_pool=getattr(station, "_geo_forced_pool", None),
                        )
            except Exception:
                pass
            # Track activity for opportune update timing
            station.note_free_request()
            # Track stats for the current station IP
            # [audit-2026-10-24 Phase2] borne anti-fuite : 200 IPs/station max,
            # éviction oldest-first (avant : croissance illimitée 24/7).
            ip = station.current_ip or "unknown"
            _ip_stats = per["ip_stats"]
            if ip not in _ip_stats:
                if len(_ip_stats) >= 200:
                    try:
                        _oldest = next(iter(_ip_stats))
                        _ip_stats.pop(_oldest, None)
                    except Exception:
                        pass
                _ip_stats[ip] = {
                    "requests": 0,
                    "start": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "server": station.current_server.get("name", "?") if station.current_server else "?",
                }
            _ip_stats[ip]["requests"] += 1

            return station.socks5_url, station

        return None, None

    async def switch_ip(self, station: VPNManager | Socks5Endpoint | None = None) -> str:
        """Switch the given station (default: the active/last used one) to
        a fresh VPN IP — honest single attempt (CRITIC(5)).

        The retry/backoff logic lives in ``VPNManager.connect_next`` (3
        attempts + exponential backoff + fail-fast cooldown after a total
        failure). A wrap-retry loop here would either duplicate that work or
        immediately hit the cooldown — so this is ONE call that either
        returns the new IP or raises ``RotationFailed``.

        Raises:
            RotationFailed: rotation failed or was gated (circuit breaker
                open, fail-fast cooldown, tunnel down). Never a silent
                success.
        """
        station = station or self._active_station or self._vpn
        if isinstance(station, Socks5Endpoint):
            # [Axe 3.1] Static proxies have no docker rotation — nothing to
            # switch. A stray call is a programming error, fail loudly.
            raise RotationFailed(f"proxy socks5 {station.pid} n'a pas de rotation docker")
        if station is None:  # pragma: no cover — self._vpn toujours posé
            raise RotationFailed("switch_ip sans station")
        # [2026-11-01] A Compose-pinned station must never go through the
        # manager's rotation path: restarting the same hostname returns the
        # same egress (three attempts × ~20 s, then error) and can leave the
        # station unusable. Fresh IPs are the fresh-chain's job (Compose
        # hostname rebind), not a manager restart.
        if getattr(station, "_pinned_hostname", None):
            raise RotationFailed(
                f"station {getattr(station, '_station', '?')} pinned to "
                f"{station._pinned_hostname} — rotation owned by the fresh-IP chain"
            )
        new_ip = await station.connect_next()
        if not new_ip:
            # Defensive: connect_next is typed to return str now, but a
            # None would silently reset counters below — fail loudly instead.
            raise RotationFailed("connect_next n'a retourné aucune IP")
        # [audit-rotation] Ligne d'arrivée (jointure avec la ligne QUOTA de
        # on_quota_exhausted par n° de station) : old → new.
        try:
            logger.info(
                "[free-ip] ROTATED station %s %s → %s",
                getattr(station, "_station", "?"),
                getattr(station, "current_ip", "?"),
                new_ip,
            )
        except Exception:
            pass
        per = self._per_station(station)
        per["request_count"] = 0
        try:
            station._quality_low_count = 0
            station._server_load = None
        except Exception:
            pass
        # [PLAN-corrections-429 G4] IP fraîche = nouveau bucket → reset
        # du compteur cascade (les 429 précédents portaient sur l'ancien).
        per["consec_429"] = 0
        per["consec_429_ips"] = []
        per["session_start"] = time.monotonic()
        # [review F1b] the rotation anchor: notify_connection_failure diffs
        # station.current_ip against this to detect a MANAGER repair (re-pin
        # with no pool rotation involved) and absorb its late-signal tail.
        per["last_confirmed_ip"] = new_ip
        # [virgin-client 2026-10-24] IP neuve = client vierge : nouvelle
        # installation (version/UA/ses_/project) SANS toucher au tunnel.
        # Une IP recyclée qui rechargeait son ancienne identité héritait
        # d'un bucket peut-être épuisé — désormais chaque IP fraîche part
        # avec un client neuf (zéro AUTH NordVPN, zéro requête amont).
        # Best-effort, jamais de raise (la rotation a déjà réussi).
        try:
            from free.identities import get_vault as _get_identity_vault

            _vv = _get_identity_vault()
            if _vv is not None and hasattr(_vv, "rotate_installation"):
                _new_face = _vv.rotate_installation(new_ip)
                try:
                    logger.info(
                        "[free-ip] station %s virgin client for %s (%s/%s gen %s)",
                        getattr(station, "_station", "?"),
                        new_ip,
                        (_new_face or {}).get("version"),
                        (_new_face or {}).get("client"),
                        (_new_face or {}).get("generation"),
                    )
                except Exception:
                    pass
        except Exception:
            pass
        # [plan v10 §3.6.5 Lot 3] warm-up post-rotation : reset consecutive_slow
        # du superviseur + note rotation au moteur (anti-flap/global_degraded).
        try:
            eng = getattr(self, "latency_engine", None)
            if eng is not None:
                eng._note_rotation(int(station._station))
                try:
                    eng.on_rotation_done(int(station._station), str(new_ip))
                except Exception:
                    pass
            import shared_state as _ss

            for sup in getattr(_ss, "station_supervisors", None) or []:
                if sup.station == station._station:
                    sup.on_ip_finalized(new_ip)
                    break
        except Exception:
            pass
        # [audit-2026-10-24 Phase0] swap-and-close curl pools post-rotation :
        # l'ancien wrapper opencode._flush_curl_pools_for_proxy n'était jamais
        # appelé → +1-3s systématique 1er POST post-rotation. Callback injecté
        # par l'hôte (pas d'import cycle), fail-soft.
        try:
            _flush_cb = getattr(self, "_post_rotation_flush_cb", None)
            if callable(_flush_cb):
                try:
                    _proxy_url = getattr(station, "http_proxy_url", None)
                    if callable(_proxy_url):
                        _proxy_url = _proxy_url()
                    elif _proxy_url is None:
                        _proxy_url = getattr(station, "_proxy_url", None)
                    _flush_cb(_proxy_url)
                except Exception:
                    pass
        except Exception:
            pass
        try:
            self.save_pool_state(force=True)
        except Exception:
            pass
        # [roadmap] Pré-chauffage de la nouvelle IP : un GET statique évite
        # de payer le handshake à la première requête d'inférence.
        try:
            warm = getattr(self, "_post_rotation_prewarm_cb", None)
            if callable(warm):
                asyncio.create_task(warm())
        except Exception:
            pass
        return new_ip

    # ── [phase 1] Événement amont (429 corrélés) ────────────────

    def _upstream_event_active(self) -> bool:
        """True pendant un événement amont déclaré (gel des rotations 429)."""
        try:
            return time.monotonic() < float(getattr(self, "_upstream_event_until", 0.0))
        except Exception:
            return False

    def _upstream_event_remaining_s(self) -> int:
        try:
            rem = float(getattr(self, "_upstream_event_until", 0.0)) - time.monotonic()
            return max(0, int(rem))
        except Exception:
            return 0

    def _note_upstream_429(self, station) -> bool:
        """Enregistre un 429 (station, IP). Retourne True si l'enregistrement
        DÉCLARE un événement amont (seuil de paires distinctes atteint).

        Seules des paires (station, IP) DISTINCTES comptent : 3× 429 sur le
        même bucket = quota per-IP réel (rotation légitime), pas un
        événement. Fenêtre glissante, mémoire seule."""
        return self._note_upstream(station, "429")

    def _note_upstream_timeout(self, station) -> bool:
        """[fiab 09/09 phase 2] Enregistre un timeout/disconnect (station,
        IP) dans le même log corrélé que les 429 : N timeouts sur des
        couples distincts / fenêtre = cause commune (réseau/NordVPN),
        pas N tunnels morts isolés → gel des rotations."""
        return self._note_upstream(station, "timeout")

    def _note_upstream_auth(self, station) -> bool:
        """[fiab 09/09 phase 2] Enregistre un refus AUTH (station, IP) dans
        le même log corrélé : N AUTH_FAILED sur des couples distincts /
        fenêtre = throttle/limite sessions côté NordVPN (storm auto-infligé
        ou limite de compte), rotationner brûlerait des IP neuves + des
        handshakes AUTH pour rien → gel des rotations."""
        return self._note_upstream(station, "auth")

    def _note_upstream(self, station, kind: str = "429") -> bool:
        """[fiab 09/09 phase 2] Cœur corrélé multi-causes : 429, timeouts et
        AUTH alimentent le MÊME log — une vague amont mixte (429 + timeouts
        + AUTH_FAILED) déclare comme une vague homogène. Seuls des couples
        (station, IP) DISTINCTS comptent, toutes causes confondues : des
        répétitions sur le même bucket = cause per-IP/station réelle
        (rotation légitime), pas un événement. Fenêtre glissante, mémoire
        seule. Entrées (now, sid, ip, kind) — les 3-tuples historiques
        (now, sid, ip) restent lisibles (compat phase 1)."""
        try:
            now = time.monotonic()
            try:
                sid = int(getattr(station, "_station", -1))
            except Exception:
                sid = -1
            ip = str(getattr(station, "current_ip", "") or "") or "unknown"
            log = getattr(self, "_upstream_429_log", None)
            if log is None:
                return False
            try:
                win = float(getattr(self, "_upstream_event_window_s", 60.0))
            except Exception:
                win = 60.0
            try:
                thr = int(getattr(self, "_upstream_event_threshold", 3))
            except Exception:
                thr = 3
            # [429-client 2026-12-16] Le client à l'origine du signal : un
            # même client qui rejoue sur N stations produit N signaux mais
            # UNE seule vague vue côté client. Sans cette colonne, trois
            # rejeux internes suffisaient à déclarer un « événement amont »
            # et gelaient les rotations du service entier.
            crid = ""
            try:
                from streaming.retry_until_success import client_request_id_var

                crid = str(client_request_id_var.get() or "")
            except Exception:
                crid = ""
            log.append((now, sid, ip, kind, crid))
            while log and now - log[0][0] > win:
                log.popleft()
            if len(log) > 64:
                for _ in range(len(log) - 64):
                    log.popleft()
            if self._upstream_event_active():
                return False  # déjà déclaré — pas de re-log
            # [fiab 09/09 phase 2] déclare sur couples DISTINCTS toutes
            # causes confondues, OU sur stations distinctes ≥ seuil quand
            # les IPs sont inconnues (doubles/timeouts précoces : ip="unknown"
            # identique partout — les sids distincts portent la corrélation).
            # Les 3-tuples phase 1 (now, sid, ip) restent lisibles : kind="429".
            try:
                kinds = {(e[3] if len(e) > 3 else "429") for e in log}
            except Exception:
                kinds = {"429"}
            distinct = set()
            try:
                for e in log:
                    distinct.add((e[1], e[2]))
            except Exception:
                pass
            try:
                distinct_sids = {e[1] for e in log}
            except Exception:
                distinct_sids = set()
            # Un événement amont est une cause COMMUNE : elle doit être vue
            # par au moins deux sources distinctes. Les signaux internes à
            # une requête client (même client_request_id) comptent pour une
            # seule source ; les signaux de fond (probes, rotations) restent
            # indépendants et gardent la détection historique.
            sources: set[str] = set()
            try:
                for e in log:
                    _crid = e[4] if len(e) > 4 else ""
                    sources.add(_crid or f"bg:{e[1]}:{e[2]}:{e[0]:.3f}")
            except Exception:
                sources = set(distinct)
            if (len(distinct) >= max(2, thr) or len(distinct_sids) >= max(2, thr)) and len(sources) >= 2:
                try:
                    cool = float(getattr(self, "_upstream_event_cool_s", 180.0))
                except Exception:
                    cool = 180.0
                self._upstream_event_until = now + max(30.0, cool)
                try:
                    _kinds_str = "+".join(sorted(kinds))
                except Exception:
                    _kinds_str = "mixte"
                logger.warning(
                    "[free-ip] ÉVÉNEMENT AMONT : %d signaux (%s) sur %d couples (station,IP) distincts / %.0fs — "
                    "gel des rotations pendant %.0fs (refus honnête, pas de churn)",
                    len(log),
                    _kinds_str,
                    len(distinct),
                    win,
                    cool,
                )
                return True
            return False
        except Exception:
            return False

    def _request_repair(
        self,
        station: VPNManager,
        reason: str,
        *,
        model: str | None = None,
        ip: str | None = None,
        hostname: str | None = None,
    ) -> None:
        """Publish an explicit per-station repair need for the supervisor."""
        try:
            queue = getattr(self, "_repair_queue_store", None)
            if queue is None:
                from free.repair_queue import RepairQueue

                queue = RepairQueue()
                self._repair_queue_store = queue
            queue.request(
                int(getattr(station, "_station", 0) or 0),
                reason,
                model=model or getattr(self, "_last_model", None),
                ip=ip or getattr(station, "current_ip", None),
                hostname=hostname
                or getattr(station, "_pinned_hostname", None)
                or getattr(station, "_current_host", None),
            )
        except Exception:
            logger.debug("[free-ip] repair request failed", exc_info=True)

    def on_quota_exhausted(
        self, station: VPNManager | Socks5Endpoint | None = None, forced_pool: set | None = None, quota: bool = True
    ):
        """Free quota exhausted (429): mark the station bad and rotate it
        in the background — the next request lands on the other station.

        [0]/[42] restored: a 429 is answered with an IP rotation, NOT just a
        paid fallback. Fire-and-forget and single-flight — concurrent 429s
        share ONE rotation per station (``_rotation_tasks``, and
        ``VPNManager.connect_next`` is itself single-flight on top). The
        calling request falls back to paid immediately; the next free
        attempt lands on the fresh IP.

        The cooldown is keyed per (model, IP) ([4]), so the rotation gives
        the model a FRESH cooldown key — the new IP is not blocked by the
        429 that triggered this rotation.

        Double embrayage: the 429 also marks this station bad for
        `bad_ttl` seconds, so requests switch to the other station
        instead of burning attempts on a (model, IP) key that is still
        cooling down. When the background rotation succeeds, the station
        becomes eligible again immediately (fresh IP = fresh key).

        C1 — never bad-mark the last standing station: the bad-mark is only
        set when ANOTHER station is usable right now. On a sole station
        (single-station mode, or the other one already down) the mark is
        SKIPPED — it would remove the only usable station and free traffic
        would fall back DIRECT on the residential IP (violates [0]: quota
        resets on IP change). The background rotation still runs; the
        (model, IP) cooldown gate keeps repeat free requests off the
        cooling IP meanwhile.

        Axe B: ``forced_pool`` is propagated to the background rotation so
        the rotated station stays within geo-allowed countries.

        [fix faux-429] ``quota=False`` : l'appelant a classé le 429 comme une
        erreur serveur TRANSITOIRE (ex. « Endpoint is unavailable » →
        overloaded_error), pas un quota per-IP. On saute la rotation (et le
        bad-mark) : l'IP neuve serait rejetée pareil, la rotation ne ferait
        que brûler des IP + des handshakes AUTH NordVPN (tempête de rotation).

        [fix quota-vs-breaker] Un VRAI quota per-IP (``quota=True``) n'alimente
        PAS le breaker corrélé : c'est une limite quotidienne propre à l'IP,
        pas une preuve de panne amont. L'alimenter faisait déclarer un
        « événement amont » après 3 stations épuisées et gelait TOUTES les
        rotations 180 s — donc un « quota exceeded » permanent alors que le
        pool avait des IP fraîches à essayer. Seul un 429 TRANSITOIRE
        (``quota=False``) alimente ``_note_upstream_429`` : lui seul signale
        un amont qui rejette indépendamment de l'IP.

        No-op when VPN is disabled or in direct mode.
        """
        from config.settings import normalize_429_action as _norm_429

        action = _norm_429(getattr(self, "_on_429_action", None))
        if not self._vpn.enabled:
            return
        if self._vpn.proxy_mode == "socks5":
            # [Axe 3.1] Static list, NO docker: bad-mark the current proxy
            # (C1-guarded) only for cooldown/both; rotate alone is no-op.
            ep = station if isinstance(station, Socks5Endpoint) else self._socks5_current
            if ep is None:
                return
            # [2026-11-06] WARP managé : le 429 doit recréer le conteneur même
            # si c'est la dernière station (le bad-mark C1, lui, peut être
            # sauté). Le rotateur est single-flight par label.
            if getattr(ep, "managed", False):
                try:
                    self._request_warp_rotation(ep, "rate_limit")
                except Exception:
                    pass
            if action in ("cooldown", "both"):
                if self._socks5_any_other(ep):
                    self._apply_bad_mark(ep, "rate_limit")
            return
        if self._vpn.proxy_mode != "vpn":
            return
        station = station or self._active_station or self._vpn
        # cast (PAS d'isinstance) : en mode vpn, station est un VPNManager —
        # la branche socks5 est sortie plus haut. Les doubles de test sont
        # duck-typés (ni VPNManager ni Socks5Endpoint) et DOIVENT passer ici
        # (régression 2026-09-07 : un garde isinstance retournait tôt et
        # tuait les rotations forcées des tests).
        station = cast("VPNManager", station)
        # A real quota 429 is a per-station repair need, even when the station
        # is pinned and even when another model's probe still has quota. The
        # supervisor reads this queue and owns the rebind.
        if quota:
            self._request_repair(station, "quota-429")
        # [phase 1] alimente le breaker corrélé (TOUS modes, pas seulement
        # failover) AVANT d'agir — un événement déclaré par CET appel gèle
        # la rotation ci-dessous (l'IP neuve 429erait aussi).
        # [fix quota-vs-breaker] UNIQUEMENT un 429 transitoire : un vrai
        # quota per-IP est une limite quotidienne de l'IP, pas un signal
        # d'amont. L'y inclure déclarait un événement après 3 stations
        # épuisées et gelait toutes les rotations 180 s (quota « permanent »).
        if not quota:
            try:
                self._note_upstream_429(station)
            except Exception:
                pass
        if action in ("cooldown", "both") and quota:
            if self.dual_station:
                if self._any_other_usable(station, model=getattr(self, "_last_model", None)):
                    self._apply_bad_mark(station, "rate_limit")
        if action in ("rotate", "both") and quota:
            if self._upstream_event_active():
                # Événement amont : l'IP neuve serait rejetée aussi — on ne
                # brûle ni IP ni AUTH NordVPN. Le cooldown ci-dessus suffit ;
                # la prochaine rotation partira à la fin de l'événement.
                # Vaut aussi pour la dernière-servable : aucune rotation
                # forcée pendant l'événement (elle continue de servir ; un
                # 429 isolé hors événement rotationne normalement).
                logger.info(
                    "[free-ip] station %s 429 pendant événement amont (%ds restants) — rotation gelée, cooldown seul",
                    getattr(station, "_station", "?"),
                    self._upstream_event_remaining_s(),
                )
            else:
                # [audit-rotation] Une ligne par rotation quota : station, IP
                # AVANT rotation, cause. L'IP APRÈS est loggée par switch_ip à
                # l'arrivée (join des deux lignes par n° de station).
                try:
                    logger.info(
                        "[free-ip] QUOTA station %s ip=%s cause=quota-429 action=%s — "
                        "rotation enfilée (autres stations intactes)",
                        getattr(station, "_station", "?"),
                        getattr(station, "current_ip", "?"),
                        action,
                    )
                except Exception:
                    pass
                # [2026-11-01] A Compose-pinned station must not self-rotate:
                # restarting the same server usually returns the same egress
                # (three failed attempts, ~20 s each, delayed client requests).
                # Fresh IPs are the job of `scripts/fresh_chain.py`, which
                # changes the hostname instead of restarting the same one.
                pinned = getattr(station, "_pinned_hostname", None)
                if pinned:
                    paused = _fresh_chain_supervisor_paused()
                    live_host = str(
                        getattr(station, "current_host", "") or ""
                    ).strip()
                    stale_pin = bool(live_host and pinned != live_host)
                    _stalled = False
                    try:
                        _stalled = bool(_supervisor_stalled(station))
                    except Exception:
                        _stalled = False
                    if _stalled:
                        stale_pin = True
                    if (
                        _fresh_chain_supervisor_alive()
                        and not paused
                        and not stale_pin
                    ):
                        logger.info(
                            "[free-ip] station %s pinned to %s — quota rotation skipped "
                            "(fresh-IP chain owns the rebind)",
                            getattr(station, "_station", "?"),
                            pinned,
                        )
                        return
                    # [2026-11-03] Nobody owns the rebind: the supervisor is
                    # dead, paused by the account-wide AUTH cooldown, or the
                    # pin no longer matches the live host. Leaving the pin
                    # keeps the station on an exhausted egress forever.
                    reason = (
                        "paused"
                        if paused
                        else ("stale pin" if stale_pin else "dead")
                    )
                    logger.warning(
                        "[free-ip] station %s pinned to %s but fresh-IP supervisor is "
                        "%s — escaping pin (pool takes over the rebind)",
                        getattr(station, "_station", "?"),
                        pinned,
                        reason,
                    )
                    self._launch_pin_escape(
                        station, f"quota-429, supervisor {reason}"
                    )
                    return
                self._launch_rotation(station, forced_pool=forced_pool)
        # [PLAN-corrections-429 G4] failover cascade : en routing=failover,
        # la sticky station reçoit TOUT le trafic — ≥3 429 consécutifs sur
        # des IPs DIFFÉRENTES = épuisement au niveau COMPTE (pas per-IP).
        # → callback compte-épuisé (opencode.py l'enregistre via
        # set_failover_exhausted_cb : cooldown "sentinelle" couvrant toutes
        # les stations pour ce modèle). Pas d'import opencode ici (cycle) :
        # le callback est poussé, jamais tiré. Succès/rotation fraîche =
        # reset (voir note_hedge_winner + switch_ip) ; même IP répétée =
        # compteur inchangé (même bucket).
        try:
            if (
                # [audit 2026-10-30] Only a REAL quota 429 may feed the
                # account-exhausted cascade. A transient 429 ("Endpoint is
                # unavailable") says nothing about the account and used to
                # impose a 120 s global cooldown on the wrong model.
                quota
                and not self._free_parallel_is_rr()
                and self._free_parallel_enabled
                and getattr(station, "_station", None) is not None
            ):
                per = self._per_station(station)
                ip = str(getattr(station, "current_ip", "") or "") or "unknown"
                ips = per.get("consec_429_ips") or []
                if ip not in ips:
                    ips.append(ip)
                    per["consec_429_ips"] = ips[-4:]
                    per["consec_429"] = int(per.get("consec_429") or 0) + 1
                if int(per.get("consec_429") or 0) >= 3:
                    per["consec_429"] = 0
                    per["consec_429_ips"] = []
                    cb = getattr(self, "_failover_exhausted_cb", None)
                    if callable(cb):
                        try:
                            cb(station)
                        except Exception:
                            pass
        except Exception:
            pass

    def set_failover_exhausted_cb(self, cb) -> None:
        """[PLAN-corrections-429 G4] Enregistre le callback "épuisement
        compte" appelé par on_quota_exhausted en cascade failover (≥3 429
        sur IPs distinctes). Poussé par opencode.py au boot (pas d'import
        inverse — cycle opencode↔pool interdit). ``None`` = désarme."""
        self._failover_exhausted_cb = cb if callable(cb) or cb is None else None

    async def on_disconnect_retry(
        self,
        failed: VPNManager | None = None,
        forced_pool=None,
        rate_limited: bool = False,
        excluded=None,
        model: str | None = None,
    ) -> tuple[str | None, VPNManager | Socks5Endpoint | None]:
        """Pick a DIFFERENT station for a retry after an upstream disconnect.

        The stream retry loop used to re-strike the SAME station/proxy that
        just died — under the per-IP quota model a dead IP is a guaranteed
        failure. It surfaced as a ✘ dashboard row ("Server disconnected
        without sending a response", 17/08 21:44). A retry is NOT a new
        request: no counter advance (the failed attempt already consumed its
        per-IP slot) — this is where it differs from `on_request`.

        ``rate_limited=True`` ([fix quota-vs-breaker]) means the previous
        free attempt ended in a 429 quota, not a dead tunnel. In that case
        the failure is NOT fed into the correlated upstream breaker
        (``_note_upstream_timeout``): a per-IP daily quota says nothing
        about upstream health, and feeding it made the breaker declare an
        event and freeze the very rotations this retry needs. The station
        is still bad-marked (cause ``rate_limit``) and rotated, and the
        retry still lands on another station.

        ``excluded`` ([2026-10-29]) : stations dont la clé (modèle, IP) est
        trial-exhausted. Elles sont évitées en plus de ``failed`` ; ``None``
        conserve le comportement historique.

        Mirrors `on_quota_exhausted`:
          * no-op when disabled or not in vpn mode → (None, None)
          * the failed station is bad-marked (C1 guard: only when ANOTHER
            station is usable, never the last standing one) and rotated in
            the background — a fresh IP for it, ready for the next request
          * the retry lands on ``_best_station_excluding(failed)`` — a
            different station = a different, likely-fresh (model, IP) key
          * ``failed=None`` (no station known, e.g. a direct fallback) →
            best station across the pool

        Returns ``(proxy_url, station)``; ``(None, None)`` when no other
        station is usable right now — the caller falls back to direct/paid
        instead of burning another attempt on a dead IP.
        """
        if not self._vpn.enabled:
            return None, None
        model = model or getattr(self, "_last_model", None)
        if self._vpn.proxy_mode == "socks5":
            # [Axe 3.1] Static list, NO docker: bad-mark the failed proxy
            # (C1-guarded by _socks5_any_other) and pick the next one. No
            # _launch_rotation, no dual_station check.
            target = failed if isinstance(failed, Socks5Endpoint) else self._socks5_current
            if target is not None and self._socks5_any_other(target):
                self._apply_bad_mark(target, "rate_limit" if rate_limited else "timeout")
            # `st` couvre les deux modes (endpoint SOCKS5 OU manager VPN).
            _socks_excl = set(excluded or ())
            if target is not None:
                _socks_excl.add(target)
            st: VPNManager | Socks5Endpoint | None = (
                self._socks5_next(excluded=_socks_excl) if _socks_excl else self._socks5_next()
            )
            if st is None and excluded:
                st = self._socks5_next(excluded={target} if target is not None else None)
            if st is None:
                return None, None
            self._active_station = st
            # st est toujours un endpoint ici (les deux sources le sont) ;
            # l'isinstance satisfait mypy (narrowing vers Socks5Endpoint).
            if isinstance(st, Socks5Endpoint):
                self._socks5_current = st
            return st.socks5_url, st
        if self._vpn.proxy_mode != "vpn":
            return None, None
        await self.ensure_connected()
        if failed is not None:
            if self.dual_station:
                if self._any_other_usable(failed, model=getattr(self, "_last_model", None)):
                    self._apply_bad_mark(failed, "rate_limit" if rate_limited else "timeout")
            # [fiab 09/09 phase 2] alimente le breaker corrélé AVANT d'agir
            # (même règle que on_quota_exhausted : un événement déclaré par
            # CET appel gèle la rotation ci-dessous — l'IP neuve mourrait
            # aussi si la cause est commune). Mode vpn uniquement (la
            # branche socks5 est sortie plus haut).
            # [fix quota-vs-breaker] SAUF si le retry fait suite à un 429
            # quota : ce n'est pas un timeout tunnel, et l'alimenter gelait
            # les rotations nécessaires au renouvellement d'IP.
            if not rate_limited:
                try:
                    self._note_upstream_timeout(failed)
                except Exception:
                    pass
            # [plan-perf Lot 2] URGENT (-1) : ce retry sert une requête qui
            # attend déjà (budget rotation_wait_timeout) — il passe devant
            # les rotations de fond 429 en attente (pas de préemption des
            # rotations en vol, seulement l'ordre de la file).
            if self._upstream_event_active():
                # Événement amont : le bad-mark/ci-dessus suffit, la
                # requête retry atterrit ci-dessous sur une autre station ;
                # rotationner maintenant brûlerait une IP neuve + un AUTH.
                logger.info(
                    "[free-ip] station %s disconnect pendant événement amont (%ds restants) — "
                    "rotation gelée, cooldown seul",
                    getattr(failed, "_station", "?"),
                    self._upstream_event_remaining_s(),
                )
            else:
                self._launch_rotation(failed, forced_pool=forced_pool, priority=-1)
        _vpn_excl = set(excluded or ())
        if failed is not None:
            _vpn_excl.add(failed)
        st = (
            self._best_station_excluding_many(_vpn_excl, forced_pool, model=model)
            if _vpn_excl
            else self._best_station(forced_pool, model=model)
        )
        if st is None and failed is not None and excluded:
            # [2026-10-29] Toutes les autres stations sont trial-dead :
            # retenter l'une d'elles (pas la station qui vient d'échouer)
            # plutôt que rendre None — le 429 amont la fera tourner.
            st = self._best_station_excluding(failed, forced_pool, model=model)
        if st is None:
            return None, None
        self._active_station = st
        # [audit 2026-10-30] The retry lands on a DIFFERENT egress: that
        # station really sends an upstream request and must consume its own
        # quota slot. The old comment ("the failed attempt already consumed
        # its slot") was true only for the failed station, not for this one.
        try:
            per = self._per_station(st)
            async with self._pool_pick_lock:
                per["request_count"] = int(per.get("request_count", 0) or 0) + 1
            self._dirty_state = True
            st.note_free_request()
        except Exception:
            pass
        return st.socks5_url, st

    def _socks5_healthy_others(self, target) -> int:
        """Endpoints SOCKS5 enabled non bad-markés, hors ``target``."""
        now = time.monotonic()
        count = 0
        for ep in self._socks5_enabled_eps():
            if ep is target:
                continue
            try:
                per = self._per_station(ep)
                bu = per.get("bad_until")
                if bu and now < float(bu) and not per.get("degraded_override"):
                    continue
            except Exception:
                pass
            count += 1
        return count

    def notify_connection_failure(self, station) -> None:
        """[plan 18/08 §1b] A real connection failure on ``station``'s tunnel
        (SOCKS5 dead — seen in the request path, invisible to the pool).

        [étage 0] bad-mark immediately → _station_usable refuses it → the
        next request switches to the other station instantly instead of
        re-striking a known-dead tunnel. C1 guard first: never bad-mark the
        last standing station (mono-station keeps serving; the request path
        adopts the 10 s connect timeout — am.21).

        [étage 1] the manager arms its egress watchdog and wakes it (~0-2 s)
        → the live tick probes and repairs. NO rotation kick here (am.7):
        a pool kick + the tick's fast-recover would race — the lock orders
        but does not cancel, and a queued rotation would pin a second time
        after the repair. The wake IS the repair.

        Late-signal guard (am.18): a request launched BEFORE a successful
        rotation may fail after it landed — its failure must not bad-mark a
        freshly rotated (healthy) station.
        """
        if self._vpn.proxy_mode == "socks5":
            # [Axe 3.1] Static list, NO docker: bad-mark the failing proxy
            # (C1-guarded by _socks5_any_other) so the next request skips
            # it. ``station`` may be None (a direct fallback) — fall back to
            # the current endpoint; do NOT call _per_station(station) first
            # (it would crash on None). No egress watchdog (no docker).
            target = station if isinstance(station, Socks5Endpoint) else self._socks5_current
            if target is None:
                return
            # [fiab 2026-11-06] Garde corrélée dédiée SOCKS5 : N timeouts sur
            # des (station, IP) distincts = événement amont/réseau, pas N
            # proxies morts. Sans elle, une vague de lenteur bad-markait tous
            # les endpoints et le proxy tombait à 1-2 candidats. On ne touche
            # pas au log 429/rotation : la rotation quota reste libre.
            try:
                now = time.monotonic()
                log = self._socks5_timeout_log
                log.append(
                    (
                        now,
                        int(getattr(target, "_station", -1)),
                        str(getattr(target, "current_ip", "") or "unknown"),
                    )
                )
                win = float(getattr(self, "_socks5_timeout_window_s", 60.0) or 60.0)
                while log and now - log[0][0] > win:
                    log.popleft()
                distinct = {(sid, ip) for _t, sid, ip in log}
                threshold = max(2, int(getattr(self, "_socks5_timeout_threshold", 3) or 3))
                if len(distinct) >= threshold:
                    logger.info(
                        "[free-ip] socks5 %s timeout — %d couples distincts/%0.fs "
                        "(événement amont) : cooldown court par endpoint",
                        getattr(target, "pid", "?"),
                        len(distinct),
                        win,
                    )
                    # Pas de bad-mark de flotte, mais CE proxy ne doit pas être
                    # re-striké à chaque requête : cooldown court local.
                    try:
                        _per_ep = self._per_station(target)
                        _per_ep["bad_until"] = now + float(
                            getattr(self, "_socks5_timeout_cooldown_s", 120.0)
                            or 120.0
                        )
                    except Exception:
                        pass
                    return
            except Exception:
                pass
            # [fiab 2026-11-06] Plancher de redondance : ne jamais bad-mark
            # au point de laisser moins de 3 endpoints sains (ou n-1 si la
            # flotte est plus petite). Évite l'effondrement à 1-2 candidats
            # sous une vague de lenteur qui dépasse la fenêtre corrélée.
            try:
                _enabled = self._socks5_enabled_eps()
                _floor = min(3, max(1, len(_enabled) - 1))
                _healthy = self._socks5_healthy_others(target)
                if _healthy < _floor:
                    logger.info(
                        "[free-ip] socks5 %s timeout — plancher de redondance "
                        "(%d sains < %d) : pas de bad-mark",
                        getattr(target, "pid", "?"),
                        _healthy,
                        _floor,
                    )
                    return
            except Exception:
                pass
            if self._socks5_any_other(target):
                self._apply_bad_mark(target, "timeout")
            return
        per = self._per_station(station)
        _reanchored_at = per.pop("_ip_reanchored_at", None)
        if _reanchored_at is not None and time.monotonic() - _reanchored_at <= 5.0:
            # _per_station() just detected a manager repair re-pin. Refresh
            # the late-signal grace window so the repair tail is absorbed.
            per["session_start"] = time.monotonic()
        cur_ip = getattr(station, "current_ip", None)
        # [review F1b] the repair anchor. The manager's repair path re-pins a
        # FRESH IP without any pool rotation (session_start untouched) — a
        # late signal from a pre-repair request must not bad-mark the repaired
        # healthy tunnel. Two branches:
        #   (a) no baseline yet: record the current IP WITHOUT touching
        #       session_start — the FIRST genuine failure still bad-marks
        #       (étage 0 alive from day one, never silently absorbed by a
        #       baseline-establishing refresh);
        #   (b) baseline exists and the IP changed → a repair landed: refresh
        #       the anchor AND session_start so its late-signal tail is
        #       absorbed by the grace guard below.
        if per["last_confirmed_ip"] is None:
            if cur_ip is not None:
                per["last_confirmed_ip"] = cur_ip
        elif cur_ip != per["last_confirmed_ip"]:
            per["last_confirmed_ip"] = cur_ip
            per["session_start"] = time.monotonic()
        # [review F1a] the late-signal absorption window is the SHORT
        # `_late_signal_grace` (20 s), NOT the full bad_ttl (60 s): a signal
        # past the dial queue (connect timeout ~10-15 s + SOCKS5/TLS
        # handshake) + teardown recv is genuine — the dead freshly-rotated
        # tunnel is bad-marked NOW (étage 0) instead of being re-struck for a
        # full bad_ttl.
        if self._any_other_usable(station, model=getattr(self, "_last_model", None)) and (
            per["session_start"] is None or time.monotonic() - per["session_start"] >= self._late_signal_grace
        ):
            self._apply_bad_mark(station, "timeout")
            # [fiab 09/09 phase 2] feed genuine-only : le bad-mark étage 0
            # vient d'être appliqué (ni late-signal absorbé par la grâce
            # 20 s, ni refresh d'ancre repair) → le tunnel est vraiment
            # mort côté requête → signal timeout corrélé. Mode vpn
            # uniquement (la branche socks5 est sortie plus haut).
            try:
                self._note_upstream_timeout(station)
            except Exception:
                pass
        station.arm_egress_watchdog()

    # ── In-flight free stream registry (plan 18/08 §am.22) ──────

    def register_stream(self, station, task) -> None:
        """Record an in-flight free stream served over ``station``'s tunnel.

        [plan 18/08 §am.22] when the tick CONFIRMS egress death (``egress_dead``
        after the threshold), these streams are canceled — a client currently
        reading a dead tunnel would otherwise sit on the keepalive-bridged
        silence for up to the 600 s read timeout. Registration happens once
        the tunnel POST succeeded (the real fire-and-forget signal already
        covered the connect stage)."""
        if station is None or isinstance(station, Socks5Endpoint):
            return  # [Axe 3.1] socks5 mode registers nothing (no docker tunnel)
        self._per_station(station).setdefault("stream_tasks", set()).add(task)

    def unregister_stream(self, station, task) -> None:
        """Drop ``task`` from the registry once its stream is done."""
        if station is None or isinstance(station, Socks5Endpoint):
            return  # [Axe 3.1] socks5 mode never registered anything
        per = self._per_station(station)
        tasks = per.get("stream_tasks")
        if tasks:
            tasks.discard(task)

    def cancel_streams(self, station) -> None:
        """Cancel every in-flight free stream over ``station``'s tunnel.

        Called by the manager's tick at ``egress_dead`` — the tunnel is CONFIRMED
        dead by the light probe, so the streams on it cannot recover: giving the
        clients the error NOW (instead of after the keepalive/read timeout) is
        the whole point. The network-error classifier in opencode.py re-raises
        genuine client disconnects (uvicorn cancels the request task the same
        way); those task IDs were never registered here, so only tunnels that
        are truly mid-stream get a cancel.

        [piège 19] the retry loop must treat the watchdog cancel as a NETWORK
        failure — redirect into the failover (bad-mark → ``on_disconnect_retry``
        picks another station), never re-strike the dead one.

        C1 guard on the bad-mark (as in `notify_connection_failure`): never
        bad-mark the last standing station — but the CANCEL itself is
        unconditional (a confirmed-dead tunnel cannot carry a stream).
        """
        if station is None:
            return  # [Axe 3.1] socks5 mode has no docker tunnel to cancel
        per = self._per_station(station)
        tasks = per.get("stream_tasks")
        if not tasks:
            return
        # Bounded overwrite, not append: the cancelled set is per burst — a
        # stream of a PREVIOUS burst has either propagated already (re-raised
        # or retried to another station) or re-registered, so carrying stale
        # IDs forward would only risk misclassifying a genuine client cancel.
        # [plan v10 §14.3.9] WeakSet d'OBJETS et plus {id(t)} : un id réutilisé
        # par une nouvelle tâche post-GC était classé à tort "watchdog-cancelled".
        # Les entrées du registre peuvent être des poignées (StreamReadHandle
        # de sse_pump, qui suit la tâche de lecture courante) : on mémorise la
        # tâche réelle sous-jacente pour la classification.
        _cancelled_ws: weakref.WeakSet = weakref.WeakSet()
        for t in list(tasks):
            _cancelled_ws.add(getattr(t, "task", t))
        per["watchdog_cancelled"] = _cancelled_ws
        for t in list(tasks):
            t.cancel()

    def is_watchdog_cancelled(self, station, task) -> bool:
        """True when ``task`` was cancelled by ``cancel_streams`` (not by a
        genuine client disconnect). The marker lives OUTSIDE the live registry
        (``stream_tasks``): unregister runs during CancelledError propagation,
        BEFORE the handler's ``except asyncio.CancelledError`` inspects the
        task, so the decision must not depend on the task still being listed."""
        return any(
            task in (per.get("watchdog_cancelled") or set())
            for per in self._per.values()
            if per.get("watchdog_cancelled")
        )

    async def _await_rotation(self, station: VPNManager) -> bool:
        """Wait (bounded by ``rotation_wait_timeout``) for a background
        rotation to finish and land a NEW IP on ``station``.

        Network truth over self-report: the rotation succeeded only when
        ``station.current_ip`` CHANGED (connect_next's final step, resetting
        ``request_count`` to 0). A rotation that failed — or never started
        (still queued behind the other station's rotation) — ends this
        routine uncleanly. Returns False on timeout/failure; the caller then
        returns ``(None, None)`` → paid, never the burned IP.

        Concurrent callers share the same in-flight rotation task
        (``_rotation_tasks`` single-flight), so they all wake on its
        completion.
        """
        burned_ip = station.current_ip
        deadline = time.monotonic() + self._rotation_wait_timeout
        while time.monotonic() < deadline:
            # [audit 2026-10-30] ``_rotation_tasks[sid]`` is the PERSISTENT
            # worker task (while True), not the rotation job. Awaiting it
            # always hit the deadline even when the rotation had already
            # landed a fresh IP. Poll the network truth instead: the IP
            # changed (switch_ip resets request_count) => success.
            if (
                station.current_ip is not None
                and station.current_ip != burned_ip
                and _station_is_up(station)
                and self._station_usable(station, exclude_approaching=False)
            ):
                return True
            # A rotation may be queued (bounded workers) or in flight; both
            # are reflected by _pending / _rotation_tasks. Keep waiting
            # until the deadline; a terminal failure simply times out and
            # the caller falls back cleanly (never the burned IP).
            await asyncio.sleep(0.05)
        return False

    async def close(self) -> None:
        """[audit watchdog 2026-10-30] Arrêt déterministe des workers.

        Le pool n'avait aucun shutdown : les workers ``while True`` et les
        rotations en vol survivaient au lifespan. On pose le drapeau, on vide
        la file et on attend les annulations (borné).
        """
        self._closing = True
        # [public-proxies] arrêt déterministe du worker isolé et des anciens
        # workers en période de grâce.
        _public_refresh = getattr(self, "_public_refresh_task", None)
        if _public_refresh is not None and not _public_refresh.done():
            _public_refresh.cancel()
        self._public_refresh_task = None
        _public_handles = [
            handle
            for handle in [getattr(self, "_public_worker", None), *(getattr(self, "_public_worker_retired", None) or [])]
            if handle is not None
        ]
        self._public_worker = None
        self._public_worker_retired = []
        for handle in _public_handles:
            try:
                handle.stop()
            except Exception:
                pass
        _proactive = getattr(self, "_proactive_task", None)
        if _proactive is not None and not _proactive.done():
            _proactive.cancel()
        for task in list(getattr(self, "_worker_tasks", None) or []):
            if task is not None and not task.done():
                task.cancel()
        workers = list(getattr(self, "_worker_tasks", None) or [])
        if workers:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*workers, return_exceptions=True),
                    timeout=5.0,
                )
            except Exception:
                pass
        self._worker_tasks = []
        try:
            while True:
                self._rotation_queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
        except Exception:
            pass
        # [P1 2026-11-20] T135 — fermer la file de réparation. `RepairQueue`
        # ouvre une connexion SQLite et le pool la met en cache au premier
        # 429, mais ne la fermait jamais au shutdown : la connexion restait
        # ouverte après la fin du lifespan.
        _repair_queue = getattr(self, "_repair_queue_store", None)
        self._repair_queue_store = None
        if _repair_queue is not None:
            try:
                _repair_queue.close()
            except Exception:
                pass
        # [P1 2026-11-20] T129 — vider le ledger au shutdown : sinon le
        # dernier 429 d'une rafale est perdu et l'IP est re-testée au boot.
        _ledger = getattr(self, "_ledger", None)
        if _ledger is not None:
            try:
                _ledger.flush()
            except Exception:
                pass

    def _ensure_workers(self) -> None:
        """[Axe 1.1] Prune finished workers and top the pool back up to
        ``_ROTATION_CONCURRENCY``. Workers are persistent (while-True queue
        drains), so this is near-no-op in steady state — it only matters
        after a worker died from a bug (guard in ``_rotation_worker``)."""
        self._worker_tasks = [t for t in self._worker_tasks if not t.done()]
        if self._closing:
            return
        for _ in range(self._ROTATION_CONCURRENCY - len(self._worker_tasks)):
            self._worker_tasks.append(asyncio.create_task(self._rotation_worker()))

    def _launch_pin_escape(self, station: VPNManager, reason: str = "quota exhausted") -> None:
        """Drop a dead compose pin when the fresh-IP supervisor is gone.

        Normally hostname rebinds belong to ``scripts/fresh_chain_supervisor``;
        the pool deliberately leaves pinned stations alone. But when that
        process is dead the pin has no owner, and the station would sit on an
        exhausted egress until an operator intervenes. Escaping the pin makes
        the manager blank ``SERVER_HOSTNAMES_STATIONn`` and recreate, so
        gluetun picks a fresh server inside ``SERVER_COUNTRIES``.

        Fire-and-forget, single-flight per station: concurrent 429s share one
        escape. The manager's own ``_last_pin_escape_at`` rate limit (30 min)
        is the second guard against compose churn.
        """
        sid = self._station_id(station)
        tasks = getattr(self, "_pin_escape_tasks", None)
        if not isinstance(tasks, dict):
            tasks = {}
            self._pin_escape_tasks = tasks
        task = tasks.get(sid)
        if task is not None and not task.done():
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # Appel synchrone (tests/tools) : pas de boucle pour porter la
            # tâche. Le pin reste en place ; l'opérateur ou le prochain tour
            # asynchrone le libérera.
            logger.debug(
                "[free-ip] station %s pin escape sans event loop (%s) — ignoré",
                sid,
                reason,
            )
            return

        async def _run() -> None:
            try:
                escaped = await station._escape_dead_compose_pin(reason)
                if escaped:
                    logger.warning(
                        "[free-ip] station %s pin escaped (%s) — pool took over the rebind",
                        sid,
                        reason,
                    )
                else:
                    logger.info(
                        "[free-ip] station %s pin escape skipped (%s; rate-limited or no pin)",
                        sid,
                        reason,
                    )
            except Exception as e:
                logger.warning("[free-ip] station %s pin escape failed: %s", sid, e)
            finally:
                self._pin_escape_tasks.pop(sid, None)

        self._pin_escape_tasks[sid] = asyncio.create_task(_run())

    def _keep_usable_verdict(self, station: VPNManager) -> tuple[bool, str]:
        """Single guard input for a station: tunnel, proof and quota truth."""
        try:
            from free.ip_registry.domain import tunnel_must_be_kept
            from free.station_evidence import has_valid_proof
        except Exception as exc:  # pragma: no cover — import failure is fail-open
            return False, f"guard-import-error:{type(exc).__name__}"

        per = self._per_station(station)
        model = self._last_model
        try:
            # [verdict multi-modèles 2026-12-16] Garder le tunnel vivant si un
            # autre modèle free prouvé le sert encore, même quand le dernier
            # modèle demandé est épuisé par IP.
            verdict = self.client_station_verdict(station)
        except Exception:
            verdict = {}
        model = verdict.get("model") or model
        lease = None
        if model:
            try:
                lease = self._quota.lease_for(model, station)
            except Exception:
                lease = None
        try:
            quota = int(getattr(station, "_quota_per_ip", 0) or 0)
        except (TypeError, ValueError):
            quota = 0
        try:
            _estimate_mode = bool(self._quota_profile.estimate_enabled)
        except Exception:
            _estimate_mode = True
        # [quota-provider-only] En mode provider, le compteur local estimé
        # n'est plus une preuve d'épuisement : ne pas transmettre remaining /
        # quota_headroom nuls à ``tunnel_must_be_kept``.
        remaining = (
            max(0, quota - int(per.get("request_count", 0) or 0))
            if quota > 0 and _estimate_mode
            else None
        )
        ip = str(getattr(station, "current_ip", "") or "")
        try:
            spent = bool(ip) and ip in self._spent_egress_ips()
        except Exception:
            spent = False
        try:
            non_routable = self._non_routable_reason(station, model)
        except Exception:
            non_routable = None
        state = {
            "vpn_status": getattr(station, "status", ""),
            "current_ip": ip,
            "egress_state": getattr(station, "_egress_state", ""),
            "client_usable": bool(verdict.get("client_usable")),
            "proof_valid": bool(has_valid_proof(station)),
            "last_evidence": verdict.get("last_evidence"),
            "remaining": remaining,
            "quota_headroom": (
                getattr(lease, "headroom", None)
                if lease is not None and _estimate_mode
                else None
            ),
            "quota_exhausted": spent,
            "non_routable_reason": non_routable or "",
        }
        return tunnel_must_be_kept(state)

    def _launch_rotation(self, station: VPNManager, forced_pool: set | None = None, priority: int = 0) -> bool:
        """Queue a background rotation for one station (C4/C5).

        [P0 2026-11-20] Retourne ``True`` si la rotation a été **enfilée**,
        ``False`` si l'appel est sorti sans rien enfiler (délégation
        superviseur, rotation gelée, single-flight). Les appelants qui
        marquent la station ``_draining_stations`` DOIVENT tester ce retour :
        marquer une station dont la rotation n'est jamais partie l'exclut de
        la sélection **définitivement** (le seul nettoyage est le ``finally``
        de ``_rotate_station``, qui ne s'exécute que si une rotation tourne).

        Bounded concurrency [Axe 1.1]: up to ``_ROTATION_CONCURRENCY``
        workers drain the queue in parallel, so a rotation blocked on one
        station (budget wait + docker ops) no longer freezes the fleet.
        Dedup both ways: a station with a rotation already queued
        (``_pending``) or already in flight (``_rotation_tasks``) is never
        queued twice — concurrent 429s on the same station share one
        rotation.

        ``priority`` (Lot 2 plan-perf) : 0 = fond (défaut, tous les
        producteurs historiques), négatif = urgent (seul
        ``on_disconnect_retry`` utilise -1 : une requête attend déjà).
        À priorité égale, le seq monotone garantit le FIFO historique.

        Axe B: ``forced_pool`` is stored on the station as
        ``_geo_forced_pool`` so the background rotation stays within
        geo-allowed countries.

        [fiab 09/09 phase 2] Gel centralisé événement amont : TOUS les
        producteurs (429 fond, disconnect retry URGENT -1, re-queue
        post-commit) passent ici — pendant un événement corrélé
        (429/timeouts/AUTH sur couples distincts), aucune rotation ne part :
        l'IP neuve mourrait de la même cause commune. Refus honnête
        (log), pas de churn. Le cooldown/bad-mark posé par l'appelant
        suffit ; la prochaine rotation part à la fin de l'événement."""
        # [keep-usable 2026-12-13] Un tunnel réellement utilisable ne doit
        # jamais être tourné par une décision automatique (seuil quota,
        # qualité, duplicate, retry). Seules les stations non utilisables
        # (erreur, tunnel down, quota épuisé/spent, pas de preuve) passent.
        try:
            _keep_usable, _keep_reason = self._keep_usable_verdict(station)
        except Exception as _e_keep:
            _keep_usable, _keep_reason = False, f"guard-error:{type(_e_keep).__name__}"
        if _keep_usable:
            logger.info(
                "[keep-usable] rotation s%s ignorée: usable (ip=%s)",
                getattr(station, "_station", "?"),
                getattr(station, "current_ip", "?"),
            )
            return False
        try:
            # [2026-11-05] Single repair owner: when station_repair is off,
            # the allocator/supervisor owns rotation. The pool only marks the
            # station bad and publishes the need; it must never call
            # connect_next itself (the two used to recreate the same station
            # concurrently and destroy each other's fresh bind).
            if getattr(self, "_repair_owner", "manager") == "supervisor":
                # [P0 2026-11-20] MAIS seulement si le superviseur est VIVANT.
                # La délégation inconditionnelle était le scénario 0/6 : avec
                # `repair_owner: supervisor` (config livrée) et un superviseur
                # mort, le pool écrivait une demande puis sortait — personne
                # ne rotationnait, et `strict_free: true` refuse le payant.
                _sup_alive = _fresh_chain_supervisor_alive() and not _fresh_chain_supervisor_paused()
                _stalled = False
                if _sup_alive:
                    try:
                        _stalled = bool(_supervisor_stalled(station))
                    except Exception:
                        _stalled = False
                if _sup_alive and not _stalled:
                    self._request_repair(station, "rotation-delegated")
                    logger.debug(
                        "[free-ip] station %s rotation delegated to supervisor",
                        getattr(station, "_station", "?"),
                    )
                    return False
                # Superviseur absent, en pause, ou vivant mais improductif
                # (même IP bloquée inchangée au-delà du délai) : le pool
                # reprend la main au lieu de déléguer indéfiniment à une
                # boucle qui re-claime la même IP épuisée.
                logger.warning(
                    "[free-ip] station %s: repair_owner=supervisor mais le "
                    "superviseur est %s — rotation reprise par le pool",
                    getattr(station, "_station", "?"),
                    "bloqué >%ds sur ip=%s" % (int(_SUPERVISOR_STALL_S), getattr(station, "current_ip", "?"))
                    if _stalled
                    else ("en pause" if _fresh_chain_supervisor_paused() else "absent"),
                )
        except Exception:
            pass
        try:
            _upstream_active = bool(self._upstream_event_active())
        except Exception:
            _upstream_active = False
        sid = station._station
        task = self._rotation_tasks.get(sid)
        _blocked = rotation_block_reason(
            upstream_active=_upstream_active,
            station_id=sid,
            station_ids=self._station_ids,
            pending=self._pending,
            task_running=bool(task and not task.done()),
        )
        if _blocked is not None:
            if _blocked == _ROTATION_FROZEN:
                try:
                    _remaining = self._upstream_event_remaining_s()
                except Exception:
                    _remaining = 0.0
                logger.info(
                    "[free-ip] station %s rotation gelée — événement amont (%ds restants), cooldown seul",
                    getattr(station, "_station", "?"),
                    _remaining,
                )
            # [plan 18/08 §2.3] A retired station (downscale) and a
            # single-flight duplicate are silent no-ops: no queue entry, no
            # docker work on a container that stop_container is deleting.
            return False
        # Axe B: tag the station with geo constraint for the background
        # rotation so _pin_country_for_rotation filters correctly
        if forced_pool is not None:
            station._geo_forced_pool = forced_pool
        self._pending.add(sid)
        self._ensure_workers()
        self._rotation_queue.put_nowait((priority, next(self._rotation_seq), station))
        return True

    async def _rotation_worker(self) -> None:
        """Drain the rotation queue — up to ``_ROTATION_CONCURRENCY`` of
        these run in parallel [Axe 1.1], so N stations rotate concurrently
        (bounded) instead of serially. Per-station single-flight is kept
        by ``_rotation_tasks`` registration before the first await."""
        while not self._closing:
            _, _, station = await self._rotation_queue.get()
            self._pending.discard(station._station)
            if station not in self._stations:
                # [plan 18/08 §4] station downscaled while queued — no-op;
                # its per-station state was pruned by set_stations. The
                # single-flight guarantee stays intact: the entry was
                # already dequeued, nothing else touches this station.
                continue
            try:
                await self._rotate_station(station)
            except asyncio.CancelledError:
                # [audit watchdog 2026-10-30] Au shutdown, l'annulation doit
                # terminer le worker ; en marche normale (downscale), elle
                # reste absorbée pour laisser la file se vider.
                if self._closing:
                    break
                # [plan 18/08 §2.3] A downscale cancelled this rotation
                # (cancel_rotations). Do NOT die: the remaining queue must
                # still drain (_ensure_workers would only re-pay the price
                # on the next launch). _rotate_station's finally already
                # popped its _rotation_tasks registration.
                # 3.12: the cancellation was delivered and consumed — clear
                # the pending-cancel marker so the worker leaves the
                # "cancelling" state (else `cancelled()`/`cancelling()`
                # stay sticky and shutdown-time cancels stack up).
                t = asyncio.current_task()
                if t is not None and hasattr(t, "uncancel"):
                    t.uncancel()
                continue
            except Exception as e:
                # _rotate_station swallows its own errors; this guard keeps
                # the worker alive against any programming mistake.
                logger.warning("[free-ip] rotation worker error: %s", e)

    async def _rotate_station(self, station: VPNManager):
        sid = station._station
        _planner = getattr(self, "_rotation_planner", None)
        if _planner is not None:
            try:
                _planner.note_started()
            except Exception:
                _planner = None
        # Register in-flight BEFORE the first await: the worker is the only
        # task that ever rotates, so ``current_task()`` is exactly the
        # "rotation running" marker `_launch_rotation` checks — a re-launch
        # of the same station while this one runs is deduped, another
        # station's rotation queues behind it.
        # current_task() est toujours posée ici (on est dans le worker) ;
        # le garde-None satisfait mypy et équivaut à l'absence de marqueur
        # (le check `task and not task.done()` de _launch_rotation).
        _current = asyncio.current_task()
        if _current is not None:
            self._rotation_tasks[sid] = _current
        # [PC-9] rotation sans coupure : horodate le début du vol — tant que
        # la station est en connecting avec une IP saine connue, le sélecteur
        # la sert sur son ancienne IP (cut-over sans trou).
        try:
            self._per_station(station)["rotation_started_at"] = time.monotonic()
        except Exception:
            pass
        needs_retry = False  # [Axe 1.2] re-queue after finally-pop (dedup)
        _geo_pool_for_retry = getattr(station, "_geo_forced_pool", None)
        try:
            await self.switch_ip(station=station)
            per = self._per_station(station)
            # Rotation succeeded: the station has a fresh IP (fresh
            # (model, IP) cooldown key) — make it eligible again now,
            # without waiting out the bad TTL.
            per["bad_until"] = None
            # [PC-10] la garde N-2 n'a plus lieu d'être sur IP neuve.
            per["bad_cause"] = None
            per["degraded_override"] = False
            if station.proxy_mode == "vpn":
                # [Axe 1.2] Fresh probe AFTER the commit (direct call = not
                # the watchdog's tick, no status cache): a committed-but-dead
                # tunnel must re-rotate NOW instead of waiting for the
                # watchdog to notice on a later tick.
                try:
                    alive = await station._probe_tunnel_light()
                except Exception as e:
                    # A probe bug must not turn a good rotation into a
                    # failed one — log, assume dead (watchdog will confirm).
                    logger.warning("[free-ip] station %d post-commit probe error: %s", station._station, e)
                    alive = False
                if alive:
                    per["post_commit_retry_count"] = 0
                    self._note_health_probe(station, True)
                    try:
                        station._note_effective_ok()
                    except Exception:
                        pass
                else:
                    per["post_commit_retry_count"] += 1
                    self._note_health_probe(station, False, cause="post-commit-egress")
                    logger.warning(
                        "[free-ip] station %d fresh IP not egressing "
                        "(post-commit probe dead, attempt %d/%d) — "
                        "re-rotating immediately",
                        station._station,
                        per["post_commit_retry_count"],
                        self._POST_COMMIT_RETRY_MAX,
                    )
                    # The watchdog must hear about the dead fresh tunnel on
                    # EVERY probe failure, cap or not — at the cap it owns
                    # the recovery escalation (no hot-loop of the stack).
                    station.arm_egress_watchdog()
                    if per["post_commit_retry_count"] < self._POST_COMMIT_RETRY_MAX:
                        # C1: never bad-mark the ONLY usable station.
                        if self._any_other_usable(station, model=getattr(self, "_last_model", None)):
                            self._apply_bad_mark(station, "timeout")
                        needs_retry = True
                    # At the cap: give up on immediate re-rotation — the
                    # watchdog owns recovery (escalation, not hot-loop).
        except Exception as e:
            # CRITIC(5): a failed background rotation must be logged, not
            # swallowed — the next free request will fall back to paid and
            # retry the rotation later (or not, if the fail-fast cooldown
            # is active in VPNManager).
            logger.warning("[free-ip] station %d background rotation failed: %s", station._station, e)
            # [fiab 09/09 phase 2] feed _rotate_station : un except ici =
            # switch_ip a levé (AUTH/gate/timeout/docker) — pas un simple
            # bad-mark. AuthCoolingDownError (sous-classe de RotationFailed,
            # testée en premier — duck-typé par nom pour les doubles de
            # test) → signal "auth" ; les autres RotationFailed/délais/
            # timeouts → signal "timeout". Tout le reste (docker, bugs) ne
            # nourrit PAS le breaker (local, pas amont). try/except pass,
            # vpn-only (les endpoints SOCKS5 ne passent jamais ici).
            try:
                _ename = type(e).__name__
                _emro = [c.__name__ for c in type(e).__mro__]
                _emsg = str(e) or ""
                if _ename == "AuthCoolingDownError" or (
                    "AuthCoolingDownError" in _emro
                    or "AuthCoolingDown" in _ename
                    or "auth-cooling" in _emsg.lower()
                    or "auth cooling" in _emsg.lower()
                ):
                    self._note_upstream_auth(station)
                elif any(
                    _tok in _emsg.lower()
                    for _tok in ("timed out", "timeout", "d?lai", "delai")
                ):
                    # [audit 2026-10-30] Only a REAL timeout feeds the
                    # upstream-event detector. RotationFailed also covers
                    # local refusals (storm cooldown, breaker open, fail-fast,
                    # disabled, downscale cancel); treating those as upstream
                    # failures froze the whole fleet for 180 s.
                    self._note_upstream_timeout(station)
            except Exception:
                pass
        finally:
            self._rotation_tasks.pop(sid, None)
            try:
                self._draining_stations.discard(int(sid))
                self._spare_promoted = False
            except Exception:
                pass
            if _planner is not None:
                try:
                    _planner.note_finished()
                except Exception:
                    pass
            # [plan v10 §14.1.8] le tag géo était posé par _launch_rotation et
            # JAMAIS nettoyé : après UN 429 géo, toutes les rotations futures
            # de la station restaient verrouillées sur ces pays jusqu'au
            # restart process. Le pin a consommé le tag — on le lève ici.
            try:
                if getattr(station, "_geo_forced_pool", None) is not None:
                    station._geo_forced_pool = None
                    logger.info("[free-ip] st%d _geo_forced_pool cleared after rotation", sid)
            except Exception:
                pass
        if needs_retry:
            # [Axe 1.2] Re-queue AFTER the finally-pop: _launch_rotation
            # dedups on _rotation_tasks, which is still registered until
            # here — queuing inside the try would be swallowed.
            self._launch_rotation(station, forced_pool=_geo_pool_for_retry)

        # ── Station set (hot-reload) ───────────────────────────────

    def set_stations(self, stations: list) -> None:
        """[plan 18/08 §4] Atomically swap the active station set (GUI
        dropdown 1-10, hot reload — no proxy restart, no worker stop).

        Effect: ``self._stations`` is replaced (sorted by station number,
        so station 1 stays the preferred pass); per-station state of
        removed stations is pruned (request counters + IP stats) so
        ``get_status()`` / ``ips_used`` stay honest; their queued or
        in-flight rotation entries are dropped from ``_pending`` /
        ``_rotation_tasks``.

        The worker is deliberately NOT cancelled: the single C4/C5 drain
        loop survives, stale queue entries become no-ops (guard inside
        ``_rotation_worker``), and a rotation already in flight finishes
        harmlessly on the retired manager — the single-flight guarantee
        is preserved without killing work mid-run.
        """
        stations = [s for s in stations if s is not None]
        removed = {s._station for s in self._stations} - {s._station for s in stations}
        self._stations = sorted(stations, key=lambda s: s._station)
        self._station_ids = {s._station for s in self._stations}
        # [GUI qualité] Le manager trie ses hostnames candidats avec la qualité
        # mesurée par hostname (callback pool → registre), sans import croisé.
        for _st in self._stations:
            try:
                _st._host_quality_fn = self._host_quality
            except Exception:
                pass
        try:
            _max_sid = max(self._station_ids) if self._station_ids else 0
            _eng = getattr(self, "latency_engine", None)
            if _eng is not None and hasattr(_eng, "prune_stations"):
                _eng.prune_stations(_max_sid)
            try:
                from free.quality import get_quality_registry

                get_quality_registry().prune_sids(_max_sid)
            except Exception:
                pass
        except Exception:
            pass
        for sid in removed:
            self._per.pop(sid, None)
            self._pending.discard(sid)
            self._rotation_tasks.pop(sid, None)
            try:
                self._station_health.remove(sid)
                self._quota.prune_station(sid)
                self._draining_stations.discard(int(sid))
                if int(sid) == int(getattr(self, "_spare_station", 0) or 0):
                    self._spare_station = 0
                    self._spare_promoted = False
            except Exception:
                pass
        # [prancy-unicorn Phase1 P1] prune ghost sids >N in shared_rotation
        try:
            import shared_state as _ss_prune

            _sr = getattr(_ss_prune, "shared_rotation", None)
            if _sr is not None and hasattr(_sr, "prune_stations"):
                # [plan v10 §14.3.12] passer le MAX des sids ACTIFS, pas le
                # count : un ensemble non contigu {1,3} avec count=2 ferait
                # prune_stations(2) supprimer l'état de la station 3 active.
                if self._station_ids:
                    _sr.prune_stations(max(self._station_ids))
        except Exception:
            pass
        # [plan 18/08 §2.3] Sweep any stale registrations whose sid is not in
        # the new set (belt-and-braces: an entry can outlive the removed-set
        # computation if a station object was swapped mid-reload) — unknown
        # stations are ignored, never acted on.
        for sid in list(self._pending):
            if sid not in self._station_ids:
                self._pending.discard(sid)
        for sid in list(self._rotation_tasks):
            if sid not in self._station_ids:
                self._rotation_tasks.pop(sid, None)
        # [2026-11-03] Ensure the proactive quota ticker runs for this fleet.
        self._ensure_proactive_ticker()

    async def cancel_rotations(self, sids) -> None:
        """[plan 18/08 §2.3] Cancel + await (5 s cap) the in-flight
        rotations of stations a downscale is about to remove.

        A rotation must NOT finish on a container that stop_container is
        about to delete (compose stop + docker rm -f) — it would resurrect
        the retired station or leave it half-rotated. Called BEFORE
        set_stations in the downscale branch of _apply_station_count.

        Task identity: _rotate_station registers the WORKER task
        (current_task()) as the rotation task, so cancelling it cancels the
        worker's current _rotate_station call — vpn_manager's rotation-op
        funnel (op count + generation) was designed for this, and
        _rotate_station's finally pops its own registration. The worker
        itself SURVIVES (it catches CancelledError and keeps draining the
        queue), so it never completes — awaiting it would always hit the
        cap. The real "rotation unwound" signal is the registration
        popping, hence the poll below instead of wait_for on the task.

        A rotation STUCK inside asyncio.to_thread cannot be killed (threads
        are not cancellable): the poll caps at 5 s and lets the downscale
        proceed anyway (best-effort — the op funnel guards the subsequent
        docker sequencing). Unknown station ids are ignored.

        [Revue 19/08] After cancel + await, the ids are RETIRED here —
        dropped from ``_station_ids`` / ``_stations`` / ``_pending`` /
        ``_rotation_tasks`` (+ per-station state pruned), so the pool's
        guards close IMMEDIATELY. Without this, the sids stayed live until
        the caller's later ``set_stations`` — and a 429 arriving DURING the
        stop_container teardown window (opencode ``_apply_station_count``:
        ``stop()`` + ``stop_container()`` awaiting docker, seconds) re-queued
        a rotation through ``_launch_rotation``'s sid guard, landing docker
        work on a container that was being deleted. ``set_stations`` stays
        idempotent on already-retired sids (its ``removed`` set computes
        from ``self._stations``, which is already shrunk)."""
        if not sids:
            return
        wanted = set(sids)
        tasks = [t for sid, t in self._rotation_tasks.items() if sid in wanted and t is not None and not t.done()]
        if not tasks:
            # No in-flight rotation: still retire eagerly (a degenerate
            # threshold or a late 429 could re-queue otherwise).
            self._retire_stations(wanted)
            return
        for t in tasks:
            t.cancel()
        deadline = time.monotonic() + 5.0
        while self._rotation_tasks.keys() & wanted and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        self._retire_stations(wanted)

    def _retire_stations(self, sids) -> None:
        """[Revue 19/08] Eager pool-side retirement of stations being
        downscaled — called by ``cancel_rotations`` so the teardown window
        (stop() + stop_container() awaiting docker) sees the sid guards
        closed. Mirrors set_stations' prune: state dropped, queued/in-flight
        rotation entries removed, no docker work accepted afterwards."""
        for sid in sids:
            self._station_ids.discard(sid)
            self._stations[:] = [s for s in self._stations if s._station != sid]
            self._pending.discard(sid)
            self._rotation_tasks.pop(sid, None)
            self._per.pop(sid, None)
            try:
                self._station_health.remove(sid)
                self._quota.prune_station(sid)
                self._draining_stations.discard(int(sid))
                if int(sid) == int(getattr(self, "_spare_station", 0) or 0):
                    self._spare_station = 0
                    self._spare_promoted = False
            except Exception:
                pass
            try:
                _eng = getattr(self, "latency_engine", None)
                if _eng is not None and hasattr(_eng, "prune_stations"):
                    _eng.prune_stations(max(self._station_ids) if self._station_ids else 0)
                from free.quality import get_quality_registry

                get_quality_registry().prune_sids(max(self._station_ids) if self._station_ids else 0)
            except Exception:
                pass

    def _host_quality(self, host: str) -> dict | None:
        """Callback qualité par hostname pour le manager (présélection)."""
        try:
            if self.quality is None:
                return None
            return self.quality.host_quality(host)
        except Exception:
            return None

    def _seed_quality_cfg(self, cfg: dict) -> None:
        """Fusionne les blocs qualité de ``ip_rotation`` (bornes + types).

        Partiel accepté : une clé absente garde sa valeur courante. Appelé au
        boot et à chaque ``update_config`` (GUI). Fail-soft : une valeur
        invalide est ignorée, jamais propagée.
        """
        if not isinstance(cfg, dict):
            return
        specs = (
            (
                "quality_preselection",
                "_quality_preselection",
                _QUALITY_PRESELECTION_DEFAULTS,
                {
                    "enabled": (bool, None, None),
                    "fast_tps": (float, 0.1, 1000.0),
                    "slow_tps": (float, 0.1, 1000.0),
                    "max_load": (int, 0, 100),
                    "tier_b_quota": (int, 1, 500),
                    "tier_c_quota": (int, 1, 500),
                },
            ),
            (
                "quality_rotation",
                "_quality_rotation",
                _QUALITY_ROTATION_DEFAULTS,
                {
                    "enabled": (bool, None, None),
                    "min_requests": (int, 1, 500),
                    "min_samples": (int, 1, 20),
                    "trend_pct": (float, 0.0, 100.0),
                    "ttfb_ceiling_ms": (float, 100.0, 60000.0),
                    "max_per_hour": (int, 0, 60),
                    "global_slow_guard": (int, 1, 10),
                },
            ),
            (
                "post_rotation_probe",
                "_post_rotation_probe",
                _POST_ROTATION_PROBE_DEFAULTS,
                {
                    "enabled": (bool, None, None),
                    "max_attempts": (int, 1, 5),
                    "max_tokens": (int, 1, 32),
                },
            ),
        )
        for block, attr, defaults, keys in specs:
            target = getattr(self, attr, None)
            if not isinstance(target, dict):
                # Instance partielle (__new__ en test, hot-reload) : on repart
                # des défauts avant d'appliquer les overrides valides.
                target = dict(defaults)
                setattr(self, attr, target)
            data = cfg.get(block)
            if not isinstance(data, dict):
                continue
            for key, (typ, lo, hi) in keys.items():
                if key not in data:
                    continue
                raw = data[key]
                try:
                    if typ is bool:
                        if not isinstance(raw, bool):
                            continue
                        target[key] = raw
                        continue
                    if typ is int:
                        if isinstance(raw, bool):
                            continue
                        num = int(float(raw))
                    else:
                        num = float(raw)
                    if lo is not None and not lo <= num <= hi:
                        continue
                    target[key] = num
                except (TypeError, ValueError):
                    continue
        # Cohérence : slow < fast. Incohérent → on garde les valeurs valides
        # précédentes (pas de rotation sur un seuil absurde).
        if float(self._quality_preselection["slow_tps"]) >= float(self._quality_preselection["fast_tps"]):
            self._quality_preselection["slow_tps"] = max(
                0.1, float(self._quality_preselection["fast_tps"]) - 0.1
            )

    def update_config(self, cfg: dict) -> None:
        """Apply timing overrides from config.yaml ``ip_rotation`` (hot-reload,
        same body the dashboard sends to the VPN managers)."""
        if not isinstance(cfg, dict):
            return
        self._seed_quality_cfg(cfg)
        if "connect_retry_interval" in cfg:
            self._connect_retry_interval = max(5.0, float(cfg["connect_retry_interval"] or 0))
        if "on_429_action" in cfg:
            from config.settings import normalize_429_action as _norm_429

            self._on_429_action = _norm_429(cfg["on_429_action"])
        if "bad_ttl" in cfg:
            try:
                _bt = int(float(cfg["bad_ttl"] if cfg["bad_ttl"] is not None else 60))
            except (TypeError, ValueError):
                _bt = None  # invalid → ignore (keep current)
            if _bt is not None:
                self._bad_ttl = float(max(1, min(3600, _bt)))
        # [plan 30/08] clés dédiées (secondes, sans collision avec bad_ttl
        # minutes du fast-pin vpn_manager). Présentes → prioritaires ;
        # absentes/invalides → inchangé (défauts = comportement actuel).
        _v = _clamp_seconds(cfg, "station_connect_retry_interval_s", 5.0, 3600.0)
        if _v is not None:
            self._connect_retry_interval = _v
        _v = _clamp_seconds(cfg, "station_bad_ttl_s", 1.0, 3600.0)
        if _v is not None:
            self._bad_ttl = _v
        # [PC-10] bad-mark par cause (hot-reloadable).
        if "bad_ttl_by_cause" in cfg:
            self._load_bad_ttl_by_cause(cfg)
        # [phase 1] breaker 429 corrélés (hot-reload, mêmes règles qu'à
        # l'__init__ ; 999 = désactivé/rollback).
        if "upstream_event_threshold" in cfg:
            try:
                _t = float(cfg.get("upstream_event_threshold", 3))
                self._upstream_event_threshold = 10**9 if _t >= 999 else max(2, int(_t))
            except (TypeError, ValueError):
                pass
        _v = _clamp_seconds(cfg, "upstream_event_window_s", 10.0, 900.0)
        if _v is not None:
            self._upstream_event_window_s = _v
        _v = _clamp_seconds(cfg, "upstream_event_cool_s", 30.0, 3600.0)
        if _v is not None:
            self._upstream_event_cool_s = _v
        if "rotation_stagger" in cfg:
            self._rotation_stagger = max(0, int(cfg["rotation_stagger"] or 0))
        if "rotation_wait_timeout" in cfg:
            self._rotation_wait_timeout = max(1.0, float(cfg["rotation_wait_timeout"] or 0))
        if "paid_hedge_after_ms" in cfg:
            # [P3.1-B] opt-in hedge — 0 = désactivé, sinon ms
            self._paid_hedge_after_ms = max(0.0, float(cfg["paid_hedge_after_ms"] or 0))
        # [PLAN-corrections-429 G2] strict_free hot-reloadable (config.yaml
        # au boot + dashboard). Voir on_request : en strict, la jambe paid
        # early est refusée (None, None) → le caller refuse en local.
        if "strict_free" in cfg:
            self._strict_free = bool(cfg["strict_free"])
        # [Axe 1.1] Bounded rotation concurrency (config.yaml
        # `ip_rotation.rotation_concurrency`, hot-reloadable).
        if "rotation_concurrency" in cfg:
            self._ROTATION_CONCURRENCY = max(1, int(cfg["rotation_concurrency"] or 0))
        # [Axe 3.1] Static SOCKS5 list + quota refresh (config.yaml
        # `ip_rotation.socks5_proxies` / `quota_per_ip`, hot-reloadable).
        if "socks5_proxies" in cfg and isinstance(cfg["socks5_proxies"], list):
            self.set_socks5_proxies(cfg["socks5_proxies"])
        # [2026-11-01] Third path: static NordVPN HTTPS CONNECT proxies
        # (`https_proxies`). Used only when no docker station is usable.
        if "https_proxies" in cfg and isinstance(cfg["https_proxies"], list):
            self.set_https_proxies(cfg["https_proxies"])
        if "socks5_fallback_enabled" in cfg:
            self._socks5_fallback_enabled = bool(cfg["socks5_fallback_enabled"])
        if "https_fallback_enabled" in cfg:
            self._https_fallback_enabled = bool(cfg["https_fallback_enabled"])
        # [adaptive-429] WARP/proxies/NordVPN : les 429 récents réduisent la
        # part du provider concerné, sans changer les poids configurés.
        if "egress_adaptive" in cfg:
            self._egress_adaptive = parse_adaptive_config(cfg.get("egress_adaptive") or {})
        # [public-proxies] worker isolé + feed validé. Désactivé par défaut ;
        # n'ouvre le provider `proxies` que si `egress_providers` le contient.
        if "public_proxies" in cfg:
            try:
                self.configure_public_proxies(cfg.get("public_proxies") or {})
            except Exception as exc:
                logger.warning("[public-proxies] config ignorée: %s", exc)
        # [plan v10 §3.6.2 Lot 3] bloc canonique latency_rotation → moteur
        # (hot-reload, même corps que le dashboard envoie aux managers).
        if "latency_rotation" in cfg:
            eng = getattr(self, "latency_engine", None)
            if eng is not None:
                try:
                    # [audit 2026-10-30] A partial GUI toggle ({"enabled": x})
                    # used to reset every threshold to EngineConfig defaults.
                    # Merge over the current config before rebuilding.
                    from dataclasses import asdict, is_dataclass

                    _base = asdict(eng.cfg) if is_dataclass(eng.cfg) else {}
                    if isinstance(cfg.get("latency_rotation"), dict):
                        _base.update(cfg["latency_rotation"])
                    eng.update_config(_base)
                except Exception:
                    pass
        # [Axe 3.1] Auto-rotate OFF = stick to the current proxy while
        # usable (rotation only via bad-mark or the rotate endpoint).
        if "socks5_auto_rotate" in cfg:
            self._socks5_auto_rotate = bool(cfg["socks5_auto_rotate"])
        if any(
            k in cfg
            for k in (
                "quota_per_ip",
                "quota_per_ip_by_model",
                "quota_mode",
                "estimate_enabled",
                "ip_quota",
            )
        ):
            _apply_quota_config(
                self._quota.profile,
                cfg,
                socks5_eps=self._socks5_eps,
                per=self._per,
                vpn=self._vpn,
            )
            try:
                self._quota.apply_profile(self._quota.profile)
            except Exception:
                pass
        # [free_parallel] hot-reload (nested dict + flat keys for dashboard compat)
        if "free_parallel" in cfg and isinstance(cfg["free_parallel"], dict):
            fp = cfg["free_parallel"]
            try:
                self._free_parallel_enabled = bool(fp.get("enabled", False))
            except Exception:
                self._free_parallel_enabled = False
            routing = str(fp.get("routing", "round-robin") or "round-robin").lower()
            self._free_parallel_routing = routing if routing in ("round-robin", "failover") else "round-robin"
            mode = str(fp.get("mode", "load-balance") or "load-balance").lower()
            self._free_parallel_mode = mode if mode in ("load-balance", "strict", "hedge") else "load-balance"
            try:
                self._free_parallel_hedge_delay_ms = max(0, min(2000, int(fp.get("hedge_delay_ms", 300))))
            except Exception:
                self._free_parallel_hedge_delay_ms = 300
            # [v10 Lot 5] hedge_delay per-model (§12.1.2 v6) — optionnel
            pmap = fp.get("hedge_delay_ms_per_model")
            self._free_parallel_hedge_delay_ms_per_model = (
                {str(k): float(v) for k, v in pmap.items()} if isinstance(pmap, dict) and pmap else None
            )
            try:
                self._free_parallel_hedge_max = max(1, min(3, int(fp.get("hedge_max_attempts", 1))))
            except Exception:
                self._free_parallel_hedge_max = 1
        # flat keys (dashboard sends free_parallel_routing plat)
        if "free_parallel_enabled" in cfg:
            try:
                self._free_parallel_enabled = bool(cfg["free_parallel_enabled"])
            except Exception:
                pass
        if "free_parallel_routing" in cfg:
            r = str(cfg["free_parallel_routing"] or "round-robin").lower()
            if r in ("round-robin", "failover"):
                self._free_parallel_routing = r
        if "free_parallel_mode" in cfg:
            m = str(cfg["free_parallel_mode"] or "load-balance").lower()
            if m in ("load-balance", "strict", "hedge"):
                self._free_parallel_mode = m
        if "free_parallel_hedge_delay_ms" in cfg:
            try:
                self._free_parallel_hedge_delay_ms = max(0, min(2000, int(cfg["free_parallel_hedge_delay_ms"])))
            except Exception:
                pass
        # [P1/P3/P4] Hot-reload des blocs de fiabilité. Le body du dashboard
        # peut être partiel : on le fusionne sur la config connue du manager.
        if any(
            k in cfg
            for k in (
                "station_health",
                "ip_quota",
                "rotation_planner",
                "station_repair",
                "quota_per_ip",
                "quota_per_ip_by_model",
            )
        ):
            try:
                _rel_cfg = dict(getattr(self._vpn, "_config", {}) or {})
                _rel_cfg.update(cfg)
                _health_cfg = (
                    _rel_cfg.get("station_health") if isinstance(_rel_cfg.get("station_health"), dict) else {}
                )
                _quota_cfg = _rel_cfg.get("ip_quota") if isinstance(_rel_cfg.get("ip_quota"), dict) else {}
                _rotation_cfg = (
                    _rel_cfg.get("rotation_planner")
                    if isinstance(_rel_cfg.get("rotation_planner"), dict)
                    else {}
                )
                self._strict_health = bool(_health_cfg.get("strict", False))
                self._shadow_selector = bool(_health_cfg.get("shadow", False))
                self._max_effective_age_s = max(
                    _MIN_EFFECTIVE_AGE_S,
                    float(_health_cfg.get("max_effective_age_s", 60) or 60),
                )
                self._quota_enabled = bool(_quota_cfg.get("enabled", False))
                self._rotation_planner_enabled = bool(_rotation_cfg.get("enabled", False))
                self._spare_station = int(_rotation_cfg.get("spare_station", 0) or 0)
                self._spare_promoted = False
                self._draining_stations.clear()
                self._quota_profile = QuotaProfile.from_config(_rel_cfg)
                self._quota.apply_profile(self._quota_profile)
                self._best_ip.quota = self._quota
                self._best_ip.max_effective_age_s = self._max_effective_age_s
                self._rotation_planner.profile = self._quota_profile
                self._rotation_planner.enabled = self._rotation_planner_enabled
                self._repair_policy = RepairPolicy.from_config(_rel_cfg)
                self._canary = CanaryRouter(CanaryConfig.from_config(_rel_cfg))
            except Exception:
                pass
        # [roadmap] Recharge le flag qualité (canary / rollback à chaud).
        try:
            from free.quality import QualityConfig, get_quality_registry
            from free.selector import StationSelector

            self.quality_cfg = QualityConfig.from_yaml()
            if self.quality_cfg.enabled:
                self.quality = self.quality or get_quality_registry()
                self.quality.cfg = self.quality_cfg
                self.selector = StationSelector(self.quality, self.quality_cfg, stats_provider=self._quality_stats)
            else:
                self.selector = None
        except Exception:
            pass

    def note_hedge_winner(self, winner, primary=None) -> None:
        """Record hedge winner — compta winner-only (loser not counted).

        Increments per["request_count"], ip_stats, note_free_request(),
        and hedge_wins counter. Called AFTER _hedged_fetch picks winner.
        """
        if winner is None:
            return
        try:
            per = self._per_station(winner)
            # [PLAN-corrections-429 G4] un 200 = la station sert → reset du
            # compteur cascade (l'épuisement compte supposé est infirmé).
            per["consec_429"] = 0
            per["consec_429_ips"] = []
            # hot-reload guard like on_request
            if per["last_quota_per_ip"] is not None and per["last_quota_per_ip"] != getattr(winner, "_quota_per_ip", 0):
                per["request_count"] = 0
            per["last_quota_per_ip"] = getattr(winner, "_quota_per_ip", 0)
            per["request_count"] += 1
            self._note_model_request(getattr(self, "_last_model", None), winner)
            self._note_health_probe(winner, True)
            self._dirty_state = True
            try:
                winner.note_free_request()
            except Exception:
                pass
            ip = getattr(winner, "current_ip", None) or getattr(winner, "pid", "unknown") or "unknown"
            if ip not in per["ip_stats"]:
                per["ip_stats"][ip] = {
                    "requests": 0,
                    "start": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "server": getattr(winner, "current_server", {}).get("name", "?")
                    if getattr(winner, "current_server", None)
                    else "?",
                }
                # socks5 server
                if getattr(winner, "pid", None) and not getattr(winner, "current_server", None):
                    per["ip_stats"][ip]["server"] = "socks5"
            per["ip_stats"][ip]["requests"] += 1
            self._active_station = winner
            if getattr(winner, "pid", None) and isinstance(winner, Socks5Endpoint):
                self._socks5_current = winner
            # hedge observability
            try:
                self._hedge_wins["total"] += 1
                if primary is not None and winner is primary:
                    self._hedge_wins["primary"] += 1
                elif primary is not None:
                    self._hedge_wins["hedge"] += 1
                else:
                    self._hedge_wins["primary"] += 1
            except Exception:
                pass
        except Exception as e:
            logger.debug("[free-ip] note_hedge_winner failed: %s", e)

    def note_hedge_loser(self, loser) -> None:
        """[audit 2026-10-30] A hedge LOSER still sent a request upstream and
        consumed its IP quota. The old accounting only counted the winner."""
        if loser is None:
            return
        try:
            per = self._per_station(loser)
            if per["last_quota_per_ip"] is not None and per["last_quota_per_ip"] != getattr(loser, "_quota_per_ip", 0):
                per["request_count"] = 0
            per["last_quota_per_ip"] = getattr(loser, "_quota_per_ip", 0)
            per["request_count"] += 1
            self._note_model_request(getattr(self, "_last_model", None), loser)
            self._dirty_state = True
            try:
                loser.note_free_request()
            except Exception:
                pass
            ip = getattr(loser, "current_ip", None) or getattr(loser, "pid", "unknown") or "unknown"
            if ip not in per["ip_stats"]:
                per["ip_stats"][ip] = {
                    "requests": 0,
                    "start": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "server": getattr(loser, "current_server", {}).get("name", "?")
                    if getattr(loser, "current_server", None)
                    else ("socks5" if getattr(loser, "pid", None) else "?"),
                }
            per["ip_stats"][ip]["requests"] += 1
        except Exception as e:
            logger.debug("[free-ip] note_hedge_loser failed: %s", e)

    def any_rotation_in_flight(self) -> bool:
        """[Axe 1.4] True while at least one station rotation is running.

        Called by ``_free_stations_exhausted`` (opencode.py) to decide
        whether the pool is genuinely exhausted: a rotation in flight is
        about to land a fresh (model, IP) key, so the request should WAIT
        for it instead of falling back to paid. No lock needed — asyncio
        runs this single-threaded and ``_rotation_tasks`` is mutated only
        synchronously (registered before the rotation's first await, popped
        in the same task's finally)."""
        # [audit 2026-10-30] A rotation queued behind the bounded workers
        # (_pending) is also about to land a fresh IP. Ignoring it made
        # strict_free refuse while a fresh station was seconds away.
        # [2026-11-03] A pin escape is a rebind too: the station is being
        # recreated on a fresh server, so treat it like a rotation in flight.
        return (
            bool(self._pending)
            or any(t is not None and not t.done() for t in self._rotation_tasks.values())
            or any(t is not None and not t.done() for t in self._pin_escape_tasks.values())
        )

    def _pool_state_file(self) -> str:
        try:
            import os as _os

            root = _ROOT
            return _os.path.join(root, "logs", "free_pool.json")
        except Exception:
            return "logs/free_pool.json"

    def _known_station_sids(self) -> set[int]:
        sids: set[int] = set()
        for st in list(getattr(self, "_stations", []) or []):
            try:
                sid = int(getattr(st, "_station", 0) or 0)
            except Exception:
                continue
            if sid > 0:
                sids.add(sid)
        return sids

    def save_pool_state(self, force: bool = False) -> None:
        """Persiste compteurs quota + ip_stats (débouncée 60s, fail-soft)."""
        try:
            import time as _tm

            if not force and not bool(getattr(self, "_dirty_state", False)):
                return
            # [audit 2026-10-30] The persist loop runs every 30 s; a 60 s
            # debounce made the real flush cadence 60-90 s (README says 30 s).
            if not force and (_tm.monotonic() - float(getattr(self, "_last_pool_persist_at", 0.0))) < 25.0:
                return
            self._last_pool_persist_at = _tm.monotonic()
            known = self._known_station_sids()
            data: dict[str, dict] = {}
            for sid, per in list(self._per.items()):
                try:
                    if not _state_sid_kept(sid, known):
                        continue
                    ip_stats = dict(list((per.get("ip_stats") or {}).items())[-200:])
                    bu = per.get("bad_until")
                    rem = float(bu - _tm.monotonic()) if bu else 0.0
                    data[str(int(sid))] = {
                        "request_count": int(per.get("request_count", 0) or 0),
                        "ip_stats": ip_stats,
                        "last_confirmed_ip": per.get("last_confirmed_ip"),
                        "bad_remaining": max(0.0, rem),
                        "bad_cause": per.get("bad_cause"),
                    }
                except Exception:
                    continue
            health_raw = self._station_health.export_state() if hasattr(self, "_station_health") else {}
            health = {k: v for k, v in health_raw.items() if _state_sid_kept(k, known)} if isinstance(health_raw, dict) else {}
            quota_raw = self._quota.export_state() if hasattr(self, "_quota") else []
            quota = [item for item in (quota_raw or [])
                     if isinstance(item, dict) and _state_sid_kept(item.get("station"), known)]
            fp = self._pool_state_file()
            payload = {
                "per": data,
                "health": health,
                "quota": quota,
            }
            from free.chain_state import save_json_state

            save_json_state(fp, payload)
            self._dirty_state = False
        except Exception as e:
            logger.debug("[free-ip] save pool state KO: %s", e)

    def load_pool_state(self) -> None:
        """Restaure compteurs au boot (fail-open, borné, jamais de 500)."""
        try:
            if under_test():
                return
            from free.chain_state import load_json_state

            raw = load_json_state(self._pool_state_file(), default={}) or {}
            known = self._known_station_sids()
            for sid_s, st in (raw.get("per") or {}).items():
                try:
                    if not _state_sid_kept(sid_s, known):
                        continue
                    sid = int(sid_s)
                    per = self._per_station_by_sid(sid)
                    per["request_count"] = max(0, int(st.get("request_count", 0)))
                    if isinstance(st.get("ip_stats"), dict):
                        per["ip_stats"] = dict(list(st["ip_stats"].items())[-200:])
                    if st.get("last_confirmed_ip"):
                        per["last_confirmed_ip"] = str(st["last_confirmed_ip"])
                    # [fiab 2026-11-06] Ne JAMAIS restaurer un bad-mark
                    # transitoire au boot : après un redémarrage, les tunnels
                    # WARP/SOCKS5 doivent être immédiatement retentés. Les
                    # quotas journaliers sont persistés séparément dans le
                    # ledger ; garder un `bad_remaining` de timeout laissait
                    # 2-3 stations inutilisables pendant 60 s au démarrage.
                    if st.get("bad_remaining"):
                        logger.debug(
                            "[free-ip] bad-mark transitoire ignoré au boot: sid=%s rem=%s cause=%s",
                            sid,
                            st.get("bad_remaining"),
                            st.get("bad_cause"),
                        )
                except Exception:
                    continue
            if hasattr(self, "_station_health"):
                health_raw = raw.get("health")
                if isinstance(health_raw, dict):
                    health_raw = {k: v for k, v in health_raw.items() if _state_sid_kept(k, known)}
                self._station_health.restore_state(health_raw)
            if hasattr(self, "_quota"):
                quota_raw = raw.get("quota")
                if isinstance(quota_raw, list):
                    quota_raw = [
                        item for item in quota_raw
                        if isinstance(item, dict) and _state_sid_kept(item.get("station"), known)
                    ]
                self._quota.restore_state(quota_raw)
            self._dirty_state = False
            logger.info("[free-ip] pool state restauré (%d stations)", len(raw.get("per") or {}))
        except Exception as e:
            logger.debug("[free-ip] load pool state KO: %s", e)

    def _per_station_by_sid(self, sid: int) -> dict:
        for st in self._stations:
            if int(getattr(st, "_station", -999)) == int(sid):
                return self._per_station(st)
        per = self._per.get(int(sid))
        if per is None:
            per = self._per[int(sid)] = {
                "request_count": 0,
                "session_start": None,
                "last_confirmed_ip": None,
                "ip_stats": {},
                "last_connect_attempt": None,
                "last_quota_per_ip": None,
                "bad_until": None,
                "bad_cause": None,
                "degraded_override": False,
                "rotation_started_at": None,
                "post_commit_retry_count": 0,
                "consec_429": 0,
                "consec_429_ips": [],
            }
        return per

    def _wire_snapshot_for(self, station) -> dict:
        """Snapshot vault Bun pour l'IP courante (fail-soft, jamais de 500)."""
        try:
            ip = getattr(station, "current_ip", None) or getattr(station, "pid", None)
            if not ip:
                return {}
            from free.identities import get_vault

            return get_vault().snapshot(str(ip))
        except Exception:
            return {}

    def get_status(self) -> dict:
        """Return pool status for the dashboard (aggregated over stations).

        Legacy top-level fields (vpn_status, current_ip, ...) report
        station 1 for backward compatibility; the dashboard's dual-station
        view reads ``stations`` + ``active_station``.
        """
        stations = []
        _probe_models = self._station_status_probe_models()
        _model = self._station_status_model(_probe_models)
        for st in self._stations:
            per = self._per_station(st)
            sid = self._station_id(st)
            _health = self._station_health.get(sid)
            _health_snap = _health.snapshot() if _health is not None else {}
            try:
                _lease = self._quota.lease_for(_model, st) if _model else None
            except Exception:
                _lease = None
            _lease_snap = _lease.snapshot() if _lease is not None else {}
            _station_ok = self.station_usable(st)
            _model_ok, _model_why = self.model_usable(_model, st) if _model else (_station_ok, None)
            try:
                _egr = str(getattr(st, "_egress_state", "unknown") or "unknown")
            except Exception:
                _egr = "unknown"
            _stack = str(getattr(st, "_stack_effective", "") or "")
            _proto = str(getattr(st, "_ovpn_protocol_effective", "") or "")
            _container_transport = getattr(st, "_container_transport", None)
            _transport = _container_transport or (
                f"openvpn-{_proto}" if _stack == "openvpn" else (_stack or None)
            )
            _model_map: dict[str, dict] = {}
            for _m in _probe_models:
                try:
                    _ok, _why = self.model_usable(_m, st)
                except Exception:
                    _ok, _why = False, "error"
                _model_map[_m] = {"usable": bool(_ok), "reason": _why}
            # [verdict multi-modèles 2026-12-16] Le statut GUI évalue tous les
            # modèles free réellement servables : un seul bucket épuisé (ex.
            # deepseek par IP) ne doit plus faire basculer la station en
            # « non utilisable » alors qu'elle sert encore muse-ember.
            _verdict = self.client_station_verdict(st)
            stations.append(
                {
                    "station": st._station,
                    "vpn_status": st.status,
                    "current_ip": st.current_ip,
                    "current_server": st.current_server.get("name") if st.current_server else None,
                    "requests_this_ip": per["request_count"],
                    "quota_per_ip": st._quota_per_ip,
                    "rotation_threshold": self._rotation_threshold(st),
                    "remaining": max(0, st._quota_per_ip - per["request_count"]),
                    "bad_until": per["bad_until"],
                    # seconds left of the post-429 cooldown (dashboard display)
                    "bad_remaining": max(0, per["bad_until"] - time.monotonic()) if per["bad_until"] else 0,
                    # [PC-10] cause du marquage + servable dégradé (garde N-2).
                    "bad_cause": per.get("bad_cause"),
                    "degraded_override": bool(per.get("degraded_override")),
                    # [PC-9] rotation en douceur (cut-over sans trou).
                    "rotation_in_progress": per.get("rotation_started_at") is not None
                    and str(getattr(st, "status", "") or "") == "connecting",
                    "last_good_ip": per.get("last_confirmed_ip"),
                    # [fiabilisation 05/09 Lot 0] raison lisible quand la
                    # station n'est pas servable (None = routable).
                    "non_routable_reason": None
                    if _verdict.get("routable")
                    else (_verdict.get("client_usable_reason") or "not-routable"),
                    # [graceful-aurora LOT F/J] état egress distingué.
                    "egress_state": _egr,
                    "last_rotation_error": getattr(st, "_last_rotation_error", None),
                    # [P0/P1/P3] instrumentation station/IP/quota.
                    "station_usable": bool(_station_ok),
                    # [2026-11-30] Tunnel qui porte du trafic, sans le quota.
                    "tunnel_up": bool(
                        str(getattr(st, "status", "") or "").lower()
                        in ("connected", "degraded")
                        and (getattr(st, "_egress_state", "") or "") != "tunnel_down"
                        and str(getattr(st, "current_ip", "") or "")
                    ),
                    "model_usable": bool(_model_ok),
                    **_verdict,
                    "model_usable_reason": _model_why,
                    "model_usable_by_model": _model_map,
                    "transport_effective": _transport,
                    "health": _health_snap,
                    "ip_state": _lease_snap.get("state"),
                    "quota_headroom": _lease_snap.get("headroom"),
                    "quota_estimate": _lease_snap.get("quota_estimate", st._quota_per_ip),
                    "quota_used": _lease_snap.get("used"),
                    "quality_score": _lease_snap.get("success_rate"),
                    "quota_lease": _lease_snap,
                    "vpn": st.get_status(),
                    # [audit-2026-10-24] wire identity réelle (vault Bun par IP)
                    # à côté du profil d'identité (porteur TLS + UA officiel).
                    # Fini l'observabilité mensongère : dashboard lit les deux.
                    "wire_identity": self._wire_snapshot_for(st),
                }
            )
        active = self._active_station or self._vpn
        # [plan v10 §14.3.8] stations[0] sans garde → IndexError (500 sur
        # /api/pool-status) dès que la registry est vide (retrait total).
        if not stations:
            s1: dict = {
                "station": None,
                "vpn_status": "error",
                "current_ip": None,
                "current_server": None,
                "requests_this_ip": 0,
                "quota_per_ip": 0,
                "rotation_threshold": 0,
                "remaining": 0,
                "bad_until": None,
                "bad_remaining": 0,
                "last_rotation_error": "no station configured",
                "vpn": {},
            }
        else:
            s1 = stations[0]

        # [prancy-unicorn Phase1] agrégat honnête N/M healthy — connected si une station l'est, error seulement si toutes error
        # [graceful-aurora LOT J] up = connected + degraded (statut routable).
        def _is_up_status(_v: object) -> bool:
            try:
                return VPNState.is_up(str(_v or ""))
            except Exception:
                return False

        _healthy = sum(1 for _s in stations if _is_up_status(_s.get("vpn_status")))
        _total = len(stations)
        # [v6 P1-0b] healthy_routable — up - cooldown 429 (60s) - hard latency 1800s
        # (- auth_cooling sans tunnel, cf. _non_routable_reason).
        try:
            _eng = getattr(self, "latency_engine", None)
            _healthy_routable = 0
            _degraded_routable = 0
            for _s in stations:
                if not _is_up_status(_s.get("vpn_status")):
                    continue
                # [PC-10] une servable dégradée (garde N-2) reste routable.
                if _s.get("bad_remaining", 0) > 0 and not _s.get("degraded_override"):
                    continue
                if _s.get("non_routable_reason") is not None:
                    continue
                _ip = _s.get("current_ip")
                if _ip and _eng and _eng.ip_hard_cooled(int(_s["station"]), str(_ip)):
                    continue
                _healthy_routable += 1
                if str(_s.get("vpn_status") or "") == "degraded":
                    _degraded_routable += 1
        except Exception:
            _healthy_routable = _healthy
            _degraded_routable = sum(1 for _s in stations if str(_s.get("vpn_status") or "") == "degraded")
        if _healthy > 0:
            # degraded seul (sans connected) → agrégat degraded, pas connected.
            _agg_status = "connected" if any(_s.get("vpn_status") == "connected" for _s in stations) else "degraded"
        elif all(_s.get("vpn_status") == "error" for _s in stations):
            _agg_status = "error"
        else:
            _agg_status = s1["vpn_status"]

        # [Axe 3.1] Static SOCKS5 view (socks5 mode — no docker stations).
        socks5_proxies = []
        for ep in self._socks5_eps:
            per = self._per.get(ep._station, {})
            bad_until = per.get("bad_until")
            socks5_proxies.append(
                {
                    "pid": ep.pid,
                    "host": ep.host,
                    "port": ep.port,
                    "username": ep.username,
                    "has_password": ep.has_password,
                    "enabled": ep.enabled,
                    "current": self._socks5_current is ep,
                    "requests_this_ip": per.get("request_count", 0),
                    "quota_per_ip": ep._quota_per_ip,
                    "bad_until": bad_until,
                    "bad_remaining": (max(0, bad_until - time.monotonic()) if bad_until else 0),
                }
            )

        # [audit 2026-10-30] ``dual_station`` is a legacy config flag; with
        # N stations it must not be derived from len(stations)>1 (config.yaml
        # says false, runtime said true). Expose the real count separately.
        _dual_cfg = False
        try:
            _dual_cfg = bool((getattr(self._vpn, "_config", {}) or {}).get("dual_station", False))
        except Exception:
            _dual_cfg = False
        # [P0] Agrégats capacité / quota / réparation. Le spare chaud n'est
        # pas compté dans la capacité active tant qu'il n'est pas promu.
        _spare_id = int(getattr(self, "_spare_station", 0) or 0)
        _promoted = bool(getattr(self, "_spare_promoted", False))
        _active_rows = [
            _s for _s in stations if not (_spare_id and _s.get("station") == _spare_id)
        ]
        _configured = len(_active_rows)
        # [2026-11-03 client-usable] A connected station whose upstream free
        # bucket is 429 is NOT usable for a client. Count it only when the
        # tunnel is healthy AND the model has quota (station_usable &&
        # model_usable), otherwise the dashboard showed 4/6 while every
        # client request was refused.
        # [2026-11-30] `usable` = preuve 200 (`client_usable`), pas seulement
        # station_usable + model_usable. Un tunnel up sans preuve reste routable.
        _usable_n = sum(1 for _s in _active_rows if _s.get("client_usable"))
        _with_quota_n = sum(1 for _s in _active_rows if _s.get("model_usable"))
        _usable_ips = {
            str(_s.get("current_ip"))
            for _s in _active_rows
            if _s.get("client_usable") and _s.get("current_ip")
        }
        _quota_ips = {
            str(_s.get("current_ip"))
            for _s in _active_rows
            if _s.get("model_usable") and _s.get("current_ip")
        }
        _duplicate_groups = self._duplicate_ip_groups()
        _duplicate_stations = sum(max(0, len(_v) - 1) for _v in _duplicate_groups.values())
        _repairing_n = sum(
            1 for _s in _active_rows if (_s.get("health") or {}).get("state") in ("repairing", "probing")
        )
        _parked_n = sum(1 for _s in _active_rows if (_s.get("health") or {}).get("state") == "parked")
        # [011] En auto_egress/vpn avec WARP/proxies, la capacité réelle est
        # celle des endpoints SOCKS5. Les agrégats ci-dessus ne voient que les
        # conteneurs NordVPN et affichaient 0/6 alors que six stations WARP
        # servaient le client (F-32).
        _status_providers = {
            str(p).strip().lower()
            for p in (getattr(self, "_egress_providers", None) or [])
            if str(p).strip()
        }
        _socks_capacity = bool(_status_providers & {"warp", "proxies"}) and bool(
            self._socks5_enabled_eps()
        )
        if _socks_capacity:
            _eps = self._socks5_enabled_eps()
            _models_for_quota = [
                str(m).strip()
                for m in dict.fromkeys(
                    [getattr(self, "_last_model", None), *_probe_models]
                )
                if str(m or "").strip()
            ]
            _configured = len(_eps)
            _usable_eps = [ep for ep in _eps if self._socks5_client_usable(ep)]
            _usable_n = len(_usable_eps)
            _quota_eps = []
            for _ep in _eps:
                try:
                    if not _models_for_quota or any(
                        self.model_usable(_m, _ep)[0] for _m in _models_for_quota
                    ):
                        _quota_eps.append(_ep)
                except Exception:
                    _quota_eps.append(_ep)
            _with_quota_n = len(_quota_eps)
            _usable_ips = {
                str(getattr(_ep, "egress_ip", "") or getattr(_ep, "current_ip", "") or "")
                for _ep in _usable_eps
            } - {""}
            _quota_ips = {
                str(getattr(_ep, "egress_ip", "") or getattr(_ep, "current_ip", "") or "")
                for _ep in _quota_eps
            } - {""}
            try:
                _duplicate_groups = self.duplicate_egress_groups()
            except Exception:
                _duplicate_groups = {}
            _duplicate_stations = sum(
                max(0, len(_v) - 1) for _v in _duplicate_groups.values()
            )
            _repairing_n = 0
            _parked_n = 0
            for _ep in _eps:
                try:
                    _h = self._station_health.get(self._station_id(_ep))
                except Exception:
                    _h = None
                _state = getattr(_h, "state", None)
                if _state in ("repairing", "probing"):
                    _repairing_n += 1
                elif _state == "parked":
                    _parked_n += 1
        _auth_failures_30m = 0
        _repair_attempts_n = 0
        _repair_success_n = 0
        _repair_parked_n = 0
        _last_errors: list[str] = []
        _causes: list[str] = []
        _retry_in = 0.0
        _action_required = False
        for _s in stations:
            _vpn_s = _s.get("vpn") or {}
            _h = _s.get("health") or {}
            try:
                _auth_failures_30m += int(_vpn_s.get("auth_fail_30min", 0) or 0)
            except Exception:
                pass
            _repair_attempts_n += int(_h.get("repair_attempts", 0) or 0)
            _repair_success_n += int(_h.get("repair_successes", 0) or 0)
            if _h.get("state") == "parked":
                _repair_parked_n += 1
            if _h.get("last_error"):
                _last_errors.append(str(_h["last_error"]))
            if _h.get("cause"):
                _causes.append(str(_h["cause"]))
            _retry_in = max(_retry_in, float(_h.get("next_retry_in_s", 0) or 0))
            _action_required = _action_required or bool(_h.get("action_required", False))
        _capacity_reason = None
        if _duplicate_stations > 0:
            _capacity_reason = f"{_duplicate_stations} station(s) partagent une IP"
        elif _configured and _usable_n < _configured:
            _capacity_reason = f"{_usable_n}/{_configured} stations usable"
        elif _configured and len(_quota_ips) < _configured:
            _capacity_reason = f"{len(_quota_ips)}/{_configured} IP avec quota"
        _planner_snap = self._rotation_planner.snapshot() if hasattr(self, "_rotation_planner") else {}
        _result = {
            "enabled": self.enabled,
            "proxy_mode": self._vpn.proxy_mode,
            "dual_station": _dual_cfg,
            "station_count": len(self._stations),
            "active_station": active._station,
            "stations": stations,
            "healthy": _healthy,
            "healthy_routable": _healthy_routable,
            # [P0] capacité honnête : une station connectée sans quota n'est
            # pas comptée comme disponible.
            "configured_stations": _configured,
            "stations_total": len(stations),
            "usable_stations": _usable_n,
            "unique_usable_ips": len(_usable_ips),
            "active_stations_with_quota": _with_quota_n,
            "unique_ips_with_quota": len(_quota_ips),
            "duplicate_ip_groups": len(_duplicate_groups),
            "duplicate_stations": _duplicate_stations,
            "warm_spare_ready": self._spare_qualified(getattr(self, "_last_model", None)),
            "spare_station": _spare_id or None,
            "spare_promoted": _promoted,
            "repairing_stations": _repairing_n,
            "parked_stations": _parked_n,
            "auth_failures_30m": _auth_failures_30m,
            "repair_attempts": _repair_attempts_n,
            "repair_success": _repair_success_n,
            "repair_parked": _repair_parked_n,
            "last_repair_attempt": (self._last_repair or {}).get("last_action"),
            "next_retry_in_s": _retry_in,
            "last_error": (_last_errors[-1] if _last_errors else None),
            "cause": (_causes[-1] if _causes else None),
            "action_required": _action_required,
            "capacity_degraded": bool(_capacity_reason),
            "capacity_reason": _capacity_reason,
            "rotation_planner": _planner_snap,
            "rotation_planner_enabled": bool(getattr(self, "_rotation_planner_enabled", False)),
            "slot_wait": self.slot_wait_stats(),
            "canary": self._canary.snapshot() if hasattr(self, "_canary") else {},
            "shadow_selector": bool(getattr(self, "_shadow_selector", False)),
            "last_selection": self._best_ip.snapshot()
            if hasattr(self, "_best_ip")
            else {},
            "quota_leases": self._quota.snapshot(40) if hasattr(self, "_quota") else [],
            "quota_ledger": self.quota_bucket_status(getattr(self, "_last_model", None)),
            "quota_profile": {
                "reserve_pct": round(float(getattr(self._quota_profile, "reserve_pct", 0.0)) * 100.0, 1),
                "rotation_pct": round(float(getattr(self._quota_profile, "rotation_pct", 0.0)) * 100.0, 1),
                "quota_mode": str(getattr(self._quota_profile, "quota_mode", "provider")),
            },
            "station_health": self._station_health.snapshot() if hasattr(self, "_station_health") else {},
            "repair_policy": {
                "enabled": bool(getattr(self._repair_policy, "enabled", False)),
                "park_after_failures": int(getattr(self._repair_policy, "park_after_failures", 3)),
                "park_s": float(getattr(self._repair_policy, "park_s", 1800.0)),
            },
            # [graceful-aurora LOT J] dégradées mais routables (ambre).
            "degraded_routable": _degraded_routable,
            # [phase 1] événement amont 429 corrélés (gel rotations).
            "upstream_event_active": self._upstream_event_active(),
            "upstream_event_remaining_s": self._upstream_event_remaining_s(),
            # [fiabilisation 05/09 Lot 0] alias top-level pour le dashboard N/M.
            "routable": _healthy_routable,
            "total": _total,
            "socks5_mode": self.socks5_mode,
            "socks5_current": (self._socks5_current.pid if self._socks5_current is not None else None),
            "socks5_proxies": socks5_proxies,
            # Aggregated banner (N/M healthy) — legacy s1 fields kept for compat but vpn_status/status is aggregated
            "status": _agg_status,
            "vpn_status": _agg_status,
            "current_ip": s1["current_ip"],
            "current_server": s1["current_server"],
            "requests_this_ip": s1["requests_this_ip"],
            "quota_per_ip": s1["quota_per_ip"],
            "remaining": s1["remaining"],
            "total_free_requests": self._total_free_requests,
            # Timings/hot-reload state (dashboard panel + tests)
            "connect_retry_interval": self._connect_retry_interval,
            "bad_ttl": self._bad_ttl,
            "on_429_action": str(getattr(self, "_on_429_action", "both") or "both"),
            "rotation_stagger": self._rotation_stagger,
            "rotation_concurrency": self._ROTATION_CONCURRENCY,
            "rotate_pending": sorted(self._pending),
            "ips_used": len({ip for p in self._per.values() for ip in p["ip_stats"]}),
            "ip_stats": {ip: st for p in self._per.values() for ip, st in p["ip_stats"].items()},
            "vpn": self._vpn.get_status(),
            # [audit-2026-10-24] wire top-level (s1) pour compat dashboard legacy.
            "wire_identity": (stations[0].get("wire_identity") if stations else {}),
            # [free_parallel] observability
            "free_parallel": {
                "enabled": self._free_parallel_enabled,
                "routing": self._free_parallel_routing,
                "mode": self._free_parallel_mode,
                "hedge_delay_ms": self._free_parallel_hedge_delay_ms,
                "hedge_max_attempts": self._free_parallel_hedge_max,
            },
            "hedge_wins": dict(self._hedge_wins),
        }
        if self.socks5_mode:
            # [fiab 2026-11-06] /api/vpn-status doit suivre le mode actif :
            # en WARP, la capacité et les lignes viennent des endpoints, pas
            # des stations Docker vides (sinon « Error 0/1 » à la GUI).
            eps = self._socks5_enabled_eps()
            usable_eps = []
            rows = []
            repairing = 0
            real_ips: set[str] = set()
            quota_ips: set[str] = set()
            with_quota = 0
            model = str(getattr(self, "_last_model", None) or "")
            probe_models = _yaml_get("ip_registry", "allocator.probe_models", []) or []
            try:
                from free.egress_probes import DEFAULT_PROBE_MODEL as _dpm
            except Exception:
                _dpm = ""
            models = [
                str(item).strip()
                for item in dict.fromkeys([model, _dpm, *list(probe_models)])
                if str(item).strip()
            ]
            now = time.monotonic()
            try:
                from free.quota_ledger import server_ip_key
            except Exception:
                server_ip_key = None
            try:
                from free.egress_reconcile import bucket_for_endpoint as _bucket_for_endpoint
            except Exception:
                _bucket_for_endpoint = None
            usable_blocks: set[str] = set()
            quota_blocks: set[str] = set()
            for ep in eps:
                per = self._per_station(ep)
                bad_until = per.get("bad_until")
                bad_remaining = max(0.0, float(bad_until) - now) if bad_until else 0.0
                try:
                    health = self._station_health.get(int(getattr(ep, "_station", 0)))
                except Exception:
                    health = None
                usable = bool(self._socks5_client_usable(ep))
                if bad_remaining > 0:
                    repairing += 1
                raw_ip = str(getattr(ep, "current_ip", "") or "")
                block = None
                if _bucket_for_endpoint is not None:
                    try:
                        block = _bucket_for_endpoint(ep)
                    except Exception:
                        block = None
                if (
                    not block
                    and raw_ip
                    and raw_ip != "unknown"
                    and not raw_ip.startswith("socks5:")
                ):
                    block = quota_block(raw_ip)
                if usable:
                    usable_eps.append(ep)
                    if block:
                        usable_blocks.add(block)
                    if raw_ip and raw_ip != "unknown" and not raw_ip.startswith("socks5:"):
                        try:
                            real_ips.add(server_ip_key(raw_ip) if server_ip_key else raw_ip)
                        except Exception:
                            real_ips.add(raw_ip)
                quota_ok, quota_why = True, None
                if models:
                    try:
                        quota_ok = any(
                            self.model_usable(item, ep)[0] for item in models
                        )
                        quota_why = None if quota_ok else "quota"
                    except Exception:
                        quota_ok, quota_why = True, None
                else:
                    quota_ok = usable
                if usable and quota_ok:
                    with_quota += 1
                    if block:
                        quota_blocks.add(block)
                    if raw_ip and raw_ip != "unknown" and not raw_ip.startswith("socks5:"):
                        try:
                            quota_ips.add(server_ip_key(raw_ip) if server_ip_key else raw_ip)
                        except Exception:
                            quota_ips.add(raw_ip)
                rows.append(
                    {
                        "station": ep._station,
                        "vpn_status": "connected" if ep.enabled else "disabled",
                        "current_ip": ep.current_ip,
                        "current_server": ep.label or ep.pid,
                        "requests_this_ip": int(per.get("request_count", 0) or 0),
                        "quota_per_ip": int(ep._quota_per_ip or 0),
                        "remaining": max(
                            0, int(ep._quota_per_ip or 0) - int(per.get("request_count", 0) or 0)
                        ),
                        "bad_until": bad_until,
                        "bad_remaining": bad_remaining,
                        "bad_cause": per.get("bad_cause"),
                        "degraded_override": bool(per.get("degraded_override")),
                        "station_usable": usable,
                        "model_usable": bool(quota_ok),
                        # [2026-11-30] Preuve 200 requise (bucket modèle),
                        # pas seulement egress + quota amont.
                        "client_usable": bool(
                            usable
                            and bool(models)
                            and any(
                                self.model_bucket_usable(item, ep)
                                for item in models
                            )
                        ),
                        "model_usable_reason": None
                        if quota_ok
                        else (quota_why or "quota"),
                        "non_routable_reason": None if usable else (per.get("bad_cause") or "unusable"),
                        "egress_state": "tunnel_up_full" if usable else "tunnel_down",
                        "ip_state": "active" if ep is self._socks5_current else None,
                        "quota_headroom": max(
                            0, int(ep._quota_per_ip or 0) - int(per.get("request_count", 0) or 0)
                        ),
                        "quota_estimate": int(ep._quota_per_ip or 0),
                        "health": {
                            "state": (
                                getattr(health, "state", None)
                                if health is not None
                                else ("healthy" if usable else "repairing")
                            )
                        },
                        "wire_identity": {},
                        "vpn": ep.get_status() if hasattr(ep, "get_status") else {},
                    }
                )
            configured = len(eps)
            # [2026-11-30] `usable_stations` = preuve 200, pas egress seul.
            usable_n = sum(1 for _row in rows if _row.get("client_usable"))
            current = self._socks5_current
            if current not in eps:
                current = usable_eps[0] if usable_eps else (eps[0] if eps else None)
            current_per = self._per_station(current) if current is not None else {}
            duplicate_groups = self.duplicate_egress_groups(eps)
            duplicate_stations = sum(
                max(0, len(labels) - 1) for labels in duplicate_groups.values()
            )
            unique_buckets = self.unique_egress_buckets(eps)
            parked_n = 0
            for ep in eps:
                try:
                    health = self._station_health.get(int(getattr(ep, "_station", 0)))
                except Exception:
                    health = None
                if health is not None and health.state == "parked":
                    parked_n += 1
            try:
                target_slots = int(
                    _yaml_get("ip_rotation", "egress_capacity.target_slots", 6) or 6
                )
            except Exception:
                target_slots = 6
            target_slots = max(1, target_slots)
            # Même contrat que `capacity_snapshot` : la capacité se mesure en
            # buckets d'egress distincts, pas en aliases d'un même NAT. Un
            # doublon IPv4 WARP ne retire aucun point et ne dégrade plus.
            degraded = configured > 0 and (
                len(usable_blocks) < target_slots
                or len(quota_blocks) < target_slots
            )
            if len(quota_blocks) < target_slots:
                _reason = f"{len(quota_blocks)}/{target_slots} buckets avec quota"
            elif len(usable_blocks) < target_slots:
                _reason = f"{len(usable_blocks)}/{target_slots} buckets utilisables"
            else:
                _reason = None
            _result.update(
                {
                    "station_count": configured,
                    "active_station": getattr(current, "_station", 0) or 0,
                    "stations": rows,
                    "healthy": usable_n,
                    "healthy_routable": usable_n,
                    "total": configured,
                    "configured_stations": configured,
                    "stations_total": configured,
                    "usable_stations": usable_n,
                    "unique_usable_ips": len(real_ips),
                    "unique_buckets": unique_buckets,
                    "unique_usable_buckets": len(usable_blocks),
                    "unique_buckets_with_quota": len(quota_blocks),
                    "target_slots": target_slots,
                    "active_stations_with_quota": with_quota,
                    "unique_ips_with_quota": len(quota_ips),
                    "duplicate_ip_groups": len(duplicate_groups),
                    "duplicate_stations": duplicate_stations,
                    "capacity_notes": (
                        [f"{duplicate_stations} endpoint(s) partagent un bucket"]
                        if duplicate_stations > 0
                        else []
                    ),
                    "warm_spare_ready": False,
                    "spare_station": None,
                    "spare_promoted": False,
                    "repairing_stations": repairing,
                    "parked_stations": parked_n,
                    "capacity_degraded": degraded,
                    "capacity_reason": _reason,
                    "status": "connected" if usable_n else "error",
                    "vpn_status": "connected" if usable_n else "error",
                    "degraded_routable": 0,
                    "routable": usable_n,
                    "current_ip": getattr(current, "current_ip", None),
                    "current_server": getattr(current, "label", None)
                    or getattr(current, "pid", None),
                    "requests_this_ip": int(current_per.get("request_count", 0) or 0),
                    "quota_per_ip": int(getattr(current, "_quota_per_ip", 0) or 0),
                    "remaining": max(
                        0,
                        int(getattr(current, "_quota_per_ip", 0) or 0)
                        - int(current_per.get("request_count", 0) or 0),
                    ),
                    "rotation_planner_enabled": False,
                    "wire_identity": {},
                }
            )
        return _result
