"""[025 T028] Vue agrégée get_status du pool pour le dashboard.

Construction du rapport get_status (stations, quotas, identités, capacité) agrégé pour le dashboard.
"""

from __future__ import annotations

import contextlib
from typing import Any

from free.pool._mixin_base import PoolMixinBase
from free.pool._runtime import get_runtime


class PoolStatusMixin(PoolMixinBase):
    """Vue agrégée get_status du pool pour le dashboard"""

    def get_status(self) -> dict:
        """Return pool status for the dashboard (aggregated over stations).

        Legacy top-level fields (vpn_status, current_ip, ...) report
        station 1 for backward compatibility; the dashboard's dual-station
        view reads ``stations`` + ``active_station``.
        """
        rt = get_runtime()
        VPNState = rt.VPNState
        _yaml_get = rt._yaml_get
        quota_block = rt.quota_block
        time = rt.time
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
                    "non_routable_reason": self._non_routable_reason(st, _model or None),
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
                    **self.client_station_verdict(st, _model),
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

        # [prancy-unicorn Phase1] agrégat honnête N/M healthy — connected si une station l'est, error seulement si
        # toutes error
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
            with contextlib.suppress(Exception):
                _auth_failures_30m += int(_vpn_s.get("auth_fail_30min", 0) or 0)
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
            _server_ip_key: Any = None
            with contextlib.suppress(Exception):
                from free.quota_ledger import server_ip_key as _server_ip_key_impl

                _server_ip_key = _server_ip_key_impl
            _bucket_for_endpoint: Any = None
            with contextlib.suppress(Exception):
                from free.egress_reconcile import bucket_for_endpoint as _bucket_for_endpoint_impl

                _bucket_for_endpoint = _bucket_for_endpoint_impl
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
                            real_ips.add(_server_ip_key(raw_ip) if _server_ip_key else raw_ip)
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
                            quota_ips.add(_server_ip_key(raw_ip) if _server_ip_key else raw_ip)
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
