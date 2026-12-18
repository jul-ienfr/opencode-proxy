"""[025 T028] État, propriétés et capacité de FreeIPPool.

Quote-part état/instanciation : __init__, propriétés (enabled, proxy_mode, stations actives), _per_station, contrôles
d'utilisabilité des stations et capacity_snapshot.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from free.pool._mixin_base import PoolMixinBase

if TYPE_CHECKING:
    import asyncio as _asyncio
    from collections import deque as _deque
    from typing import Any as _Any

    from free.pool import Socks5Endpoint
    from free.quota_ledger import QuotaLedger as _QuotaLedger
    from vpn.manager import VPNManager

import contextlib

from free.pool._runtime import get_runtime


class PoolStateMixin(PoolMixinBase):
    """État, propriétés et capacité de FreeIPPool"""

    def __init__(self, vpn_manager: VPNManager, vpn_manager_2: VPNManager | None = None):
        rt = get_runtime()
        BestIpSelector = rt.BestIpSelector
        CanaryConfig = rt.CanaryConfig
        CanaryRouter = rt.CanaryRouter
        IpQuotaRegistry = rt.IpQuotaRegistry
        QuotaLedger = rt.QuotaLedger
        QuotaProfile = rt.QuotaProfile
        RepairPolicy = rt.RepairPolicy
        RotationPlanner = rt.RotationPlanner
        SmoothWeightedRoundRobin = rt.SmoothWeightedRoundRobin
        StationHealthRegistry = rt.StationHealthRegistry
        _MIN_EFFECTIVE_AGE_S = rt._MIN_EFFECTIVE_AGE_S
        _POST_ROTATION_PROBE_DEFAULTS = rt._POST_ROTATION_PROBE_DEFAULTS
        _QUALITY_PRESELECTION_DEFAULTS = rt._QUALITY_PRESELECTION_DEFAULTS
        _QUALITY_ROTATION_DEFAULTS = rt._QUALITY_ROTATION_DEFAULTS
        _ROOT = rt._ROOT
        _clamp_seconds = rt._clamp_seconds
        _yaml_get = rt._yaml_get
        asyncio = rt.asyncio
        deque = rt.deque
        itertools = rt.itertools
        os = rt.os
        parse_adaptive_config = rt.parse_adaptive_config
        threading = rt.threading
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
        self._rotation_tasks: dict[int, _asyncio.Task] = {}
        # [2026-11-03 supervisor-dead fallback] Pin escapes in flight. A
        # compose-pinned station whose fresh-IP supervisor died has no
        # rebind owner; the pool drops the dead pin itself (single-flight
        # per station so concurrent 429s do not churn compose).
        self._pin_escape_tasks: dict[int, _asyncio.Task] = {}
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
        with contextlib.suppress(Exception):
            _cfg_seed = getattr(vpn_manager, "_config", None) or {}
            for _key, _attr in (
                ("station_connect_retry_interval_s", "_connect_retry_interval"),
                ("station_bad_ttl_s", "_bad_ttl"),
            ):
                _v = _clamp_seconds(_cfg_seed, _key, 1.0, 3600.0)
                if _v is not None:
                    setattr(self, _attr, _v)
        self._on_429_action = "both"
        # [PC-10 audit 2026-09-08] table cause → TTL (seed + hot-reload via
        # update_config) ; absente → 100 % legacy (_bad_ttl partout).
        self._bad_ttl_by_cause: dict = {}
        with contextlib.suppress(Exception):
            self._load_bad_ttl_by_cause(getattr(vpn_manager, "_config", None) or {})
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

        self._upstream_429_log: _Any = _deque()
        self._upstream_event_until = 0.0
        self._upstream_event_threshold = 3
        self._upstream_event_window_s = 60.0
        self._upstream_event_cool_s = 180.0
        with contextlib.suppress(Exception):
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
        # [plan v10 §3.6 Lot 3] Moteur de rotation latence-adaptive — partagé
        # (singleton), config canonique `ip_rotation.latency_rotation`.
        # Any : import local (module optionnel) + duck-typing à l'usage.
        self.latency_engine: _Any = None
        try:
            from latency_rotation import get_engine

            self.latency_engine = get_engine()
        except Exception:
            self.latency_engine = None
        # [roadmap] Score de qualité mesuré : désactivé par défaut, activable
        # par `stations.quality.enabled` (canary). Le pool garde le legacy
        # tant que le flag est false.
        self.quality_cfg: _Any = None
        self.quality: _Any = None
        self.selector: _Any = None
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
        with contextlib.suppress(Exception):
            from config.settings import IP_ROTATION as _ip_cfg_seed

            self._seed_quality_cfg(_ip_cfg_seed)
        # Fenêtre glissante des rotations déclenchées par la qualité (cap
        # `quality_rotation.max_per_hour`, en plus de l'anti-flap du moteur).
        self._quality_rotations: list[float] = []
        self._quality_rot_last_sid: dict[int, float] = {}
        # [reliability P0] Santé par (modèle, station, IP) : distinguer une
        # mauvaise IP (0 succès) d'un quota réellement consommé. Le pool ne
        # change jamais de modèle ; il ne fait que choisir/protéger l'egress.
        self._model_ip_health: dict[tuple[str, int, str], dict[str, _Any]] = {}
        # [adaptive-429] Journal provider-level : capte les 429 réels ET les
        # revalidations publiques, indépendamment du couple (modèle, IP).
        self._egress_outcome_log: _deque = deque(maxlen=512)
        self._model_429_events: dict[str, _deque] = {}
        self._model_global_until: dict[str, float] = {}
        # [025 P1.E INV-7] Confirmation en 2 temps d'un retour au calme modèle :
        # un seul 200 ne purge ni le cooldown global ni l'historique 429 ;
        # il faut deux 200 sur deux IP distinctes.
        self._model_global_ok_confirm: dict[str, set[str]] = {}
        self._model_ip_lock: _Any = threading.Lock()
        # [reliability P0] Porte de concurrence par (modèle, station/IP) :
        # évite les rafales de 40 requêtes sur une IP déjà au mur.
        self._model_slots: dict[tuple[str, int, int], _asyncio.Semaphore] = {}
        # [012 T026] Distribution des attentes de slot pour l'observabilité.
        self._slot_wait_ms: _deque = deque(maxlen=200)
        self._slot_timeouts = 0
        self._slot_rejections: int = 0
        # [P1/P3] Couche fiabilité : santé station, lease IP/quota, sélection
        # lexicographique et planification de rotation. Toutes les briques sont
        # instanciées, mais les flags décident de leur application (rollback).
        _rel_cfg = getattr(vpn_manager, "_config", None) or {}
        _raw_health = _rel_cfg.get("station_health")
        _health_cfg = _raw_health if isinstance(_raw_health, dict) else {}
        _raw_quota = _rel_cfg.get("ip_quota")
        _quota_cfg = _raw_quota if isinstance(_raw_quota, dict) else {}
        _raw_rotation = _rel_cfg.get("rotation_planner")
        _rotation_cfg = _raw_rotation if isinstance(_raw_rotation, dict) else {}
        self._strict_health: bool = bool(_health_cfg.get("strict", False))
        self._shadow_selector: bool = bool(_health_cfg.get("shadow", False))
        self._max_effective_age_s: float = max(
            _MIN_EFFECTIVE_AGE_S,
            float(_health_cfg.get("max_effective_age_s", 60) or 60),
        )
        self._quota_enabled: bool = bool(_quota_cfg.get("enabled", False))
        self._rotation_planner_enabled: bool = bool(_rotation_cfg.get("enabled", False))
        self._repair_owner = str(
            _rel_cfg.get("repair_owner", "manager") or "manager"
        ).strip().lower()
        self._spare_station = int(_rotation_cfg.get("spare_station", 0) or 0)
        self._spare_promoted: bool = False
        self._draining_stations: set[int] = set()
        self._station_health = StationHealthRegistry()
        self._quota_profile = QuotaProfile.from_config(_rel_cfg)
        self._quota = IpQuotaRegistry(self._quota_profile)
        # [quota-ledger 2026-11-01] Bucket serveur (IP, jour UTC, bucket) :
        # le quota free est journalier et partagé par les modèles « default ».
        # Le lease ci-dessus reste la couche qualité/latence ; le ledger est la
        # couche autoritaire « cette IP a-t-elle déjà été 429 aujourd'hui ? ».
        self._ledger: _QuotaLedger | None = None
        self._ledger_enabled: bool = bool(_quota_cfg.get("ledger_enabled", True))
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
        self._last_repair: dict[str, _Any] = {}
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
        self._rotation_queue: _asyncio.PriorityQueue = asyncio.PriorityQueue()
        self._rotation_seq = itertools.count()
        self._pending: set[int] = set()
        self._worker_tasks: list = []  # rotation workers, pruned lazily
        # [2026-11-03] Periodic proactive rotation ticker (DRAINING leases).
        self._proactive_task: _asyncio.Task | None = None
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
        self._public_signature: str = ""
        self._public_cfg: dict = {}
        self._public_refresh_task = None
        self._public_validator: _Any = None  # callback async fourni par opencode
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
        self._socks5_timeout_log: _deque = deque(maxlen=64)
        self._socks5_timeout_window_s = 60.0
        self._socks5_timeout_threshold = 3
        self._socks5_fallback_enabled = False  # SOCKS5 fallback when no docker station is usable
        self._https_fallback_enabled = False  # use HTTPS proxies only when no docker station is usable
        # [Axe 3.1] True (default) = round-robin on every request; False =
        # stick to the current proxy while usable (rotation only via
        # bad-mark or the manual rotate endpoint).
        self._socks5_auto_rotate: bool = True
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
        self._last_fallback_decision: dict[str, _Any] = {}
        try:
            self._egress_providers: list[str] = [
                str(p).strip().lower()
                for p in (_yaml_get("ip_rotation", "egress_providers", []) or [])
                if str(p).strip()
            ]
        except Exception:
            self._egress_providers = []
        try:
            self._egress_strategy: str = str(
                _yaml_get("ip_rotation", "egress_strategy", "fallback") or "fallback"
            ).strip().lower()
            if self._egress_strategy not in ("fallback", "balance"):
                self._egress_strategy = "fallback"
            self._egress_weights: dict[str, _Any] = dict(
                _yaml_get("ip_rotation", "egress_weights", {}) or {}
            )
        except Exception:
            self._egress_strategy = "fallback"
            self._egress_weights = {}
        self._egress_swrr = SmoothWeightedRoundRobin()
        # [adaptive-429] Poids dynamiques : les 429 récents réduisent la part
        # du provider concerné au profit des providers sains.
        try:
            self._egress_adaptive: _Any = parse_adaptive_config(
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
        return any(bool(getattr(endpoint, "enabled", False)) for endpoint in getattr(self, "_socks5_eps", None) or [])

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
        rt = get_runtime()
        _station_is_up = rt._station_is_up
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
        rt = get_runtime()
        time = rt.time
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
        with contextlib.suppress(Exception):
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
        return per

    def _prefer_healthy(self, usable: list) -> list:
        """Les stations saines passent avant les servables dégradées."""
        rt = get_runtime()
        _prefer_healthy_impl = rt._prefer_healthy_impl
        return _prefer_healthy_impl(
            usable,
            degraded_rank=self._degraded_rank,
        )

    def _dedupe_by_ip(self, stations: list) -> list:
        """Garde une seule station par IP (le quota est une propriété de l'IP)."""
        rt = get_runtime()
        _egress_rank = rt._egress_rank
        dedupe_by_ip = rt.dedupe_by_ip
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
        rt = get_runtime()
        _quality_stats_impl = rt._quality_stats_impl
        return _quality_stats_impl(station, per_station=self._per_station)

    def _selection_latency(self, station) -> float | None:
        """Latence observée pour la sélection (qualité si disponible)."""
        rt = get_runtime()
        _selection_latency_impl = rt._selection_latency_impl
        return _selection_latency_impl(
            station,
            quality=getattr(self, "quality", None),
        )

    def _station_id(self, station) -> int:
        rt = get_runtime()
        _station_id_impl = rt._station_id_impl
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
        rt = get_runtime()
        _yaml_get = rt._yaml_get
        try:
            return [
                str(item).strip()
                for item in (_yaml_get("ip_registry", "allocator.probe_models", []) or [])
                if str(item).strip()
            ]
        except Exception:
            return []

    def client_station_verdict(self, station, model: str | None = None) -> dict:
        rt = get_runtime()
        _get_client_evidence = rt._get_client_evidence
        model = model or self._station_status_model(self._station_status_probe_models())
        routable = self.station_usable(station, model=model)
        evidence = _get_client_evidence(station, model) if model else None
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
            except Exception:  # noqa: S112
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
            except Exception:  # noqa: S112
                continue
        return count

    def has_usable_station(self, *, model: str | None = None) -> bool:
        """Raccourci booléen de ``usable_station_count`` (sortie anticipée)."""
        for station in list(getattr(self, "_stations", None) or []):
            try:
                if self._station_usable(station, exclude_approaching=False, model=model):
                    return True
            except Exception:  # noqa: S112
                continue
        return False

    def capacity_snapshot(self) -> dict:
        """Vue capacité légère pour ``/health`` (sans get_status lourd)."""
        rt = get_runtime()
        _yaml_get = rt._yaml_get
        quota_block = rt.quota_block
        time = rt.time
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
            _bucket_for_endpoint: _Any = None
            with contextlib.suppress(Exception):
                from free.egress_reconcile import bucket_for_endpoint as _bucket_for_endpoint
            usable_blocks: set[str] = set()
            quota_blocks: set[str] = set()
            for ep in eps:
                with contextlib.suppress(Exception):
                    per = self._per_station(ep)
                    bu = per.get("bad_until")
                    if bu and now < float(bu):
                        repairing += 1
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
                except Exception:  # noqa: S112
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
        usable_ips = set()
        quota_ips = set()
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
                # A station is useful when at least one free bucket still
                # has quota.  Testing only the last requested model made
                # the fleet look 4/6 while every IP had a fresh DeepSeek
                # bucket.
                quota_ok = any(self.model_usable(item, st)[0] for item in models) if models else station_ok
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
            except Exception:  # noqa: S112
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
