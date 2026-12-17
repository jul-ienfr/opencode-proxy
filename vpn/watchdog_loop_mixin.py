"""[025 T028] Boucle watchdog de la station.

Armement egress watchdog, récupération et tick watchdog (_watchdog_tick_impl), escalade, détection de changement
externe, volume Gluetun et refresh serveurs.
"""

from __future__ import annotations

from vpn._runtime import get_runtime


class VpnWatchdogLoopMixin:
    """Boucle watchdog de la station"""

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
        rt = get_runtime()
        VPNState = rt.VPNState
        logger = rt.logger
        time = rt.time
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
        rt = get_runtime()
        asyncio = rt.asyncio
        logger = rt.logger
        random = rt.random
        under_test = rt.under_test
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
        rt = get_runtime()
        _own_ops_marker_path = rt._own_ops_marker_path
        logger = rt.logger
        time = rt.time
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
        rt = get_runtime()
        VPNManager = rt.VPNManager
        VPNState = rt.VPNState
        _auth_connect_done = rt._auth_connect_done
        _auth_cooldown_remaining = rt._auth_cooldown_remaining
        _auth_gate = rt._auth_gate
        asyncio = rt.asyncio
        is_daemon_unreachable_error = rt.is_daemon_unreachable_error
        logger = rt.logger
        request_docker_autostart = rt.request_docker_autostart
        shared_state = rt.shared_state
        time = rt.time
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
                        # container absent/stopped → heal synchrone (FIX always functional: was create_task + return →
                        # s1 restait arrêté 30s)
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
                        "[vpn-watchdog] s%s control=running (egress dead, transient eg_fail=%d) — clearing stale "
                        "error, set CONNECTED",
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
        rt = get_runtime()
        _auth_connect_done = rt._auth_connect_done
        _auth_gate = rt._auth_gate
        logger = rt.logger
        time = rt.time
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
        rt = get_runtime()
        asyncio = rt.asyncio
        logger = rt.logger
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
