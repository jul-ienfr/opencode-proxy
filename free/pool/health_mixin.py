"""[025 T028] Santé des stations, seuils et planning proactif de rotation.

Marques de santé (probe, réparation, ok, parking), seuils de rotation par quota, plan de rotation des doublons et ticker proactif, gestion du spare.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from vpn.manager import VPNManager

from free.pool._runtime import get_runtime


class PoolHealthMixin:
    """Santé des stations, seuils et planning proactif de rotation"""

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
        rt = get_runtime()
        time = rt.time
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
        """
        rt = get_runtime()
        _yaml_get = rt._yaml_get
        time = rt.time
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
        rt = get_runtime()
        logger = rt.logger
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
                    headroom = lease.headroom if lease is not None else 0
                except Exception:
                    headroom = 0
                return (1 if self._is_spare(st) else 0, -headroom, self._station_id(st))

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
        rt = get_runtime()
        asyncio = rt.asyncio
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
        rt = get_runtime()
        _yaml_get = rt._yaml_get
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
        rt = get_runtime()
        _yaml_get = rt._yaml_get
        asyncio = rt.asyncio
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
        rt = get_runtime()
        logger = rt.logger
        if not getattr(self, "_rotation_planner_enabled", False) or not model:
            return
        try:
            if self._plan_duplicate_rotation(model):
                return
            leases = self._quota.leases_for_model(model)
            if not leases:
                return
            active_count = 0
            for lease in leases:
                lease.refresh(self._quota_profile)
                if lease.selectable and lease.headroom > self._quota_profile.reserve_for(model):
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
