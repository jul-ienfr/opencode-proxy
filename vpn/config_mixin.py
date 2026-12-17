"""[025 T028] Configuration et statut de la station.

get_config, update_config à chaud, update_health_policy, pays d'hôte et get_status pour le dashboard.
"""

from __future__ import annotations

from vpn._runtime import get_runtime


class VpnConfigMixin:
    """Configuration et statut de la station"""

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
        rt = get_runtime()
        BackoffTimer = rt.BackoffTimer
        CircuitBreaker = rt.CircuitBreaker
        RepairPolicy = rt.RepairPolicy
        _build_identity_pool = rt._build_identity_pool
        _clamp_cfg_number = rt._clamp_cfg_number
        _normalize_identity_profiles = rt._normalize_identity_profiles
        logger = rt.logger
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
        rt = get_runtime()
        logger = rt.logger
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
        rt = get_runtime()
        ROOT = rt.ROOT
        _COUNTRY_BY_HOST_CACHE = rt._COUNTRY_BY_HOST_CACHE
        os = rt.os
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
        rt = get_runtime()
        _classify_error_kind = rt._classify_error_kind
        time = rt.time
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
