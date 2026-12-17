"""[025 T028] Streams en vol, rotation des stations et fermeture.

Suivi des streams en vol (register/unregister/cancel), attente de rotation, fermeture ordonnée (close), file de rotation
(_launch_rotation/_rotation_worker/_rotate_station), set_stations, cancel_rotations et retrait des stations.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from vpn.manager import VPNManager

from free.pool._runtime import get_runtime


class RotationFlowMixin:
    """Streams en vol, rotation des stations et fermeture"""

    # ── In-flight free stream registry (plan 18/08 §am.22) ──────

    def register_stream(self, station, task) -> None:
        """Record an in-flight free stream served over ``station``'s tunnel.

        [plan 18/08 §am.22] when the tick CONFIRMS egress death (``egress_dead``
        after the threshold), these streams are canceled — a client currently
        reading a dead tunnel would otherwise sit on the keepalive-bridged
        silence for up to the 600 s read timeout. Registration happens once
        the tunnel POST succeeded (the real fire-and-forget signal already
        covered the connect stage)."""
        rt = get_runtime()
        Socks5Endpoint = rt.Socks5Endpoint
        if station is None or isinstance(station, Socks5Endpoint):
            return  # [Axe 3.1] socks5 mode registers nothing (no docker tunnel)
        self._per_station(station).setdefault("stream_tasks", set()).add(task)

    def unregister_stream(self, station, task) -> None:
        """Drop ``task`` from the registry once its stream is done."""
        rt = get_runtime()
        Socks5Endpoint = rt.Socks5Endpoint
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
        rt = get_runtime()
        weakref = rt.weakref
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
        _cancelled_ws: weakref.WeakSet = weakref.WeakSet()
        _cancelled_ws.update(tasks)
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
        rt = get_runtime()
        _station_is_up = rt._station_is_up
        asyncio = rt.asyncio
        time = rt.time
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
        rt = get_runtime()
        asyncio = rt.asyncio
        self._closing = True
        # [public-proxies] arrêt déterministe du worker isolé et des anciens
        # workers en période de grâce.
        _public_refresh = getattr(self, "_public_refresh_task", None)
        if _public_refresh is not None and not _public_refresh.done():
            _public_refresh.cancel()
        self._public_refresh_task = None
        _public_handles = [
            handle
            for handle in [
                getattr(self, "_public_worker", None),
                *(getattr(self, "_public_worker_retired", None) or []),
            ]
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
        rt = get_runtime()
        asyncio = rt.asyncio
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
        rt = get_runtime()
        asyncio = rt.asyncio
        logger = rt.logger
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
            verdict = self.client_station_verdict(station, model)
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
        remaining = (
            max(0, quota - int(per.get("request_count", 0) or 0)) if quota > 0 else None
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
            "quota_headroom": getattr(lease, "headroom", None) if lease is not None else None,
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
        rt = get_runtime()
        _ROTATION_FROZEN = rt._ROTATION_FROZEN
        _SUPERVISOR_STALL_S = rt._SUPERVISOR_STALL_S
        _fresh_chain_supervisor_alive = rt._fresh_chain_supervisor_alive
        _fresh_chain_supervisor_paused = rt._fresh_chain_supervisor_paused
        _supervisor_stalled = rt._supervisor_stalled
        logger = rt.logger
        rotation_block_reason = rt.rotation_block_reason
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
        rt = get_runtime()
        asyncio = rt.asyncio
        logger = rt.logger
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
        rt = get_runtime()
        asyncio = rt.asyncio
        logger = rt.logger
        time = rt.time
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
        rt = get_runtime()
        asyncio = rt.asyncio
        time = rt.time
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
