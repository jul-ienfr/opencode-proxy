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
import asyncio  # noqa: F401 — ré-exporté (proxy runtime des mixins)
import contextlib
import itertools  # noqa: F401 — ré-exporté (proxy runtime des mixins)
import json
import logging
import os
import random  # noqa: F401 — ré-exporté (proxy runtime des mixins)
import subprocess
import sys
import threading  # noqa: F401 — ré-exporté (proxy runtime des mixins)
import time
import urllib.parse
import weakref  # noqa: F401 — ré-exporté (proxy runtime des mixins)
from collections import deque  # noqa: F401 — ré-exporté (proxy runtime des mixins)
from typing import Any, cast  # noqa: F401 — ré-exporté (proxy runtime des mixins)

from core.testing import under_test  # noqa: F401 — ré-exporté (proxy runtime des mixins)
from free.adaptive_weights import (
    adaptive_weights as compute_adaptive_weights,  # noqa: F401 — ré-exporté (proxy runtime des mixins)
)
from free.adaptive_weights import (
    parse_config as parse_adaptive_config,  # noqa: F401 — ré-exporté (proxy runtime des mixins)
)
from free.auto_egress import (  # noqa: F401 — ré-exporté (proxy runtime des mixins)
    SmoothWeightedRoundRobin,
    normalize_weights,
)
from free.best_ip import BestIpSelector  # noqa: F401 — ré-exporté (proxy runtime des mixins)
from free.egress_provider import block_for_egress, family_for_egress
from free.ip_quota import IpQuotaRegistry, QuotaProfile  # noqa: F401 — ré-exporté (proxy runtime des mixins)
from free.quota_ledger import QuotaLedger, quota_block  # noqa: F401 — ré-exporté (proxy runtime des mixins)
from free.quota_ledger import bucket_for as bucket_for
from free.quota_ledger import is_free_usage_error as is_free_usage_error
from free.reliability_canary import CanaryConfig, CanaryRouter  # noqa: F401 — ré-exporté (proxy runtime des mixins)
from free.rotation_planner import RotationPlanner  # noqa: F401 — ré-exporté (proxy runtime des mixins)
from free.station_evidence import get as _get_client_evidence  # noqa: F401 — ré-exporté (proxy runtime des mixins)
from free.station_health import (  # noqa: F401 — ré-exporté (proxy runtime des mixins)
    StationHealthRegistry,
    station_contract,
)
from station_repair import RepairPolicy  # noqa: F401 — ré-exporté (proxy runtime des mixins)
from vpn.manager import RotationFailed, VPNManager, VPNState  # noqa: F401 — ré-exporté (proxy runtime des mixins)

from .accounting import (
    egress_endpoint_counts as _egress_endpoint_counts,  # noqa: F401 — ré-exporté (proxy runtime des mixins)
)
from .accounting import (
    endpoint_request_counts as _endpoint_request_counts,  # noqa: F401 — ré-exporté (proxy runtime des mixins)
)
from .accounting import (
    provider_request_counts as _provider_request_counts,  # noqa: F401 — ré-exporté (proxy runtime des mixins)
)
from .bad_mark_mixin import PoolBadMarkMixin
from .config import clamp_seconds as _clamp_seconds  # noqa: F401 — ré-exporté (proxy runtime des mixins)
from .egress_mixin import EgressProviderMixin
from .health_mixin import PoolHealthMixin
from .persistence_mixin import PoolPersistenceMixin
from .public_pool import public_subnet as public_subnet
from .public_pool import select_public_rows as select_public_rows
from .public_proxies_mixin import PublicProxyMixin
from .quota import apply_quota_config as _apply_quota_config  # noqa: F401 — ré-exporté (proxy runtime des mixins)
from .quota import ledger_ip as ledger_ip
from .quota_state import ModelSlotTimeout as ModelSlotTimeout
from .quota_state import QuotaStateMixin
from .request_flow_mixin import RequestFlowMixin
from .rotation import FROZEN as _ROTATION_FROZEN  # noqa: F401 — ré-exporté (proxy runtime des mixins)
from .rotation import rotation_block_reason as rotation_block_reason
from .rotation_mixin import RotationFlowMixin
from .routing_mixin import PoolRoutingMixin
from .selection import dedupe_by_ip as dedupe_by_ip
from .selection import degraded_rank as degraded_rank
from .selection import egress_rank as egress_rank
from .selection import prefer_healthy as _prefer_healthy_impl  # noqa: F401 — ré-exporté (proxy runtime des mixins)
from .selection import quality_stats as _quality_stats_impl  # noqa: F401 — ré-exporté (proxy runtime des mixins)
from .selection import (
    selection_latency as _selection_latency_impl,  # noqa: F401 — ré-exporté (proxy runtime des mixins)
)
from .selection import station_id as _station_id_impl  # noqa: F401 — ré-exporté (proxy runtime des mixins)
from .settings_mixin import PoolSettingsMixin
from .socks5_mixin import StaticProxyMixin
from .state_mixin import PoolStateMixin
from .status_mixin import PoolStatusMixin
from .warm_pool import consume_warm_pool_entry as consume_warm_pool_entry

_egress_rank = egress_rank

_PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_PACKAGE_DIR))

# The stale-egress window must exceed the watchdog cadence (20 s in config)
# and its worst-case tick delay. A 60 s window produced false
# "egress-stale" rotations on idle but healthy stations.
_MIN_EFFECTIVE_AGE_S = 180.0


def _fresh_chain_supervisor_alive() -> bool:
    """True when the fresh-chain supervisor lock points to a live PID.

    The pool skips quota rotation on a compose-pinned station because the
    fresh-chain supervisor owns the hostname rebind. If that supervisor is
    dead, skipping leaves the station pinned to an exhausted IP forever —
    the exact 0/6 failure. The pool must then take ownership of the rebind.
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
        if pid <= 0:
            return False
        if sys.platform == "win32":
            r = subprocess.run(  # noqa: S603
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],  # noqa: S607
                capture_output=True,
                text=True,
                timeout=5,
                creationflags=0x08000000,
            )
            return str(pid) in (r.stdout or "")
        os.kill(pid, 0)
        return True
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
        with contextlib.suppress(Exception):
            expires, cached_ips = cached
            if ts < float(expires):
                return set(cached_ips)
    ips: set[str] = set()
    with contextlib.suppress(Exception):
        from free.client_reserve import reserved_ips

        ips.update(str(ip) for ip in reserved_ips() if ip)
    with contextlib.suppress(Exception):
        from free import ip_state as _ip_state_mod

        for state in _ip_state_mod.store().list():
            if str(getattr(state, "state", "")) in ("proven", "serving"):
                ip = str(getattr(state, "ip", "") or "")
                if ip:
                    ips.add(ip)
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


class FreeIPPool(
    QuotaStateMixin,
    PoolStateMixin,
    PoolHealthMixin,
    PoolBadMarkMixin,
    PoolRoutingMixin,
    StaticProxyMixin,
    PublicProxyMixin,
    EgressProviderMixin,
    RequestFlowMixin,
    RotationFlowMixin,
    PoolSettingsMixin,
    PoolPersistenceMixin,
    PoolStatusMixin,
):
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
