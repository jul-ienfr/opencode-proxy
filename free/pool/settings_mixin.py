"""[025 T028] Configuration à chaud et comptabilité hedge.

Callbacks qualité par host, fusion des blocs qualité (seed), update_config à chaud, comptabilité des gagnants/perdants
hedge et état des rotations en cours.
"""

from __future__ import annotations

import contextlib

from free.pool._mixin_base import PoolMixinBase
from free.pool._runtime import get_runtime


class PoolSettingsMixin(PoolMixinBase):
    """Configuration à chaud et comptabilité hedge"""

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
        rt = get_runtime()
        _POST_ROTATION_PROBE_DEFAULTS = rt._POST_ROTATION_PROBE_DEFAULTS
        _QUALITY_PRESELECTION_DEFAULTS = rt._QUALITY_PRESELECTION_DEFAULTS
        _QUALITY_ROTATION_DEFAULTS = rt._QUALITY_ROTATION_DEFAULTS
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
                    num: float
                    if typ is int:
                        if isinstance(raw, bool):
                            continue
                        num = int(float(raw))
                    else:
                        num = float(raw)
                    if lo is not None and hi is not None and not lo <= num <= hi:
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
        rt = get_runtime()
        CanaryConfig = rt.CanaryConfig
        CanaryRouter = rt.CanaryRouter
        QuotaProfile = rt.QuotaProfile
        RepairPolicy = rt.RepairPolicy
        _MIN_EFFECTIVE_AGE_S = rt._MIN_EFFECTIVE_AGE_S
        _apply_quota_config = rt._apply_quota_config
        _clamp_seconds = rt._clamp_seconds
        logger = rt.logger
        parse_adaptive_config = rt.parse_adaptive_config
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
                with contextlib.suppress(Exception):
                    # [audit 2026-10-30] A partial GUI toggle ({"enabled": x})
                    # used to reset every threshold to EngineConfig defaults.
                    # Merge over the current config before rebuilding.
                    from dataclasses import asdict, is_dataclass

                    _cfg_obj = eng.cfg
                    _base = (
                        asdict(_cfg_obj)
                        if is_dataclass(_cfg_obj) and not isinstance(_cfg_obj, type)
                        else {}
                    )
                    if isinstance(cfg.get("latency_rotation"), dict):
                        _base.update(cfg["latency_rotation"])
                    eng.update_config(_base)
        # [Axe 3.1] Auto-rotate OFF = stick to the current proxy while
        # usable (rotation only via bad-mark or the rotate endpoint).
        if "socks5_auto_rotate" in cfg:
            self._socks5_auto_rotate = bool(cfg["socks5_auto_rotate"])
        if "quota_per_ip" in cfg or "quota_per_ip_by_model" in cfg:
            _apply_quota_config(
                self._quota.profile,
                cfg,
                socks5_eps=self._socks5_eps,
                per=self._per,
                vpn=self._vpn,
            )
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
            with contextlib.suppress(Exception):
                self._free_parallel_enabled = bool(cfg["free_parallel_enabled"])
        if "free_parallel_routing" in cfg:
            r = str(cfg["free_parallel_routing"] or "round-robin").lower()
            if r in ("round-robin", "failover"):
                self._free_parallel_routing = r
        if "free_parallel_mode" in cfg:
            m = str(cfg["free_parallel_mode"] or "load-balance").lower()
            if m in ("load-balance", "strict", "hedge"):
                self._free_parallel_mode = m
        if "free_parallel_hedge_delay_ms" in cfg:
            with contextlib.suppress(Exception):
                self._free_parallel_hedge_delay_ms = max(0, min(2000, int(cfg["free_parallel_hedge_delay_ms"])))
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
            with contextlib.suppress(Exception):
                _rel_cfg = dict(getattr(self._vpn, "_config", {}) or {})
                _rel_cfg.update(cfg)
                _raw_health = _rel_cfg.get("station_health")
                _health_cfg = _raw_health if isinstance(_raw_health, dict) else {}
                _raw_quota = _rel_cfg.get("ip_quota")
                _quota_cfg = _raw_quota if isinstance(_raw_quota, dict) else {}
                _raw_rotation = _rel_cfg.get("rotation_planner")
                _rotation_cfg = _raw_rotation if isinstance(_raw_rotation, dict) else {}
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
        # [roadmap] Recharge le flag qualité (canary / rollback à chaud).
        with contextlib.suppress(Exception):
            from free.quality import QualityConfig, get_quality_registry
            from free.selector import StationSelector

            self.quality_cfg = QualityConfig.from_yaml()
            if self.quality_cfg.enabled:
                self.quality = self.quality or get_quality_registry()
                self.quality.cfg = self.quality_cfg
                self.selector = StationSelector(self.quality, self.quality_cfg, stats_provider=self._quality_stats)
            else:
                self.selector = None

    def note_hedge_winner(self, winner, primary=None) -> None:
        """Record hedge winner — compta winner-only (loser not counted).

        Increments per["request_count"], ip_stats, note_free_request(),
        and hedge_wins counter. Called AFTER _hedged_fetch picks winner.
        """
        rt = get_runtime()
        Socks5Endpoint = rt.Socks5Endpoint
        logger = rt.logger
        time = rt.time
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
            with contextlib.suppress(Exception):
                winner.note_free_request()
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
            with contextlib.suppress(Exception):
                self._hedge_wins["total"] += 1
                if primary is not None and winner is primary:
                    self._hedge_wins["primary"] += 1
                elif primary is not None:
                    self._hedge_wins["hedge"] += 1
                else:
                    self._hedge_wins["primary"] += 1
        except Exception as e:
            logger.debug("[free-ip] note_hedge_winner failed: %s", e)

    def note_hedge_loser(self, loser) -> None:
        """[audit 2026-10-30] A hedge LOSER still sent a request upstream and
        consumed its IP quota. The old accounting only counted the winner."""
        rt = get_runtime()
        logger = rt.logger
        time = rt.time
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
            with contextlib.suppress(Exception):
                loser.note_free_request()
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
