"""[025 T028] Cycle de vie de la station VPN.

start/stop, connect/connect_next/_connect_next_impl, disconnect, rotation storm, publication d'événements, statut et
branchement docker.
"""

from __future__ import annotations

import asyncio

from vpn._runtime import get_runtime


class VpnLifecycleMixin:
    """Cycle de vie de la station VPN"""

    async def start(self) -> None:
        """Startup: load persisted state, reconcile with container reality,
        and bring the tunnel up automatically when it is expected to be up.

        ``refresh_status()`` only inspects the container — on a fresh boot or
        a Docker daemon restart the container is absent and the status stays
        disconnected. Nothing else issues ``docker compose up -d`` at boot
        (the old lazy path waited for the first free request). So, when the
        VPN is enabled, run ``connect()`` (compose up + wait healthy + IP
        probe) unless the container is already connected. Fail-soft: if
        docker is down or the compose file is missing, log a warning and
        continue — the server still starts, and recovery happens via the
        watchdog / lazy ``ensure_connected`` on the first free request, or
        the manual dashboard button. A single startup failure neither opens
        the circuit breaker (threshold 3) nor arms ``connect_next``'s
        fail-fast cooldown (``_last_rotation_failed_at`` is only set by
        ``connect_next``), so a later retry is not gated.
        """
        rt = get_runtime()
        VPNState = rt.VPNState
        asyncio = rt.asyncio
        logger = rt.logger
        time = rt.time
        self._started = True
        self.load_state()
        if self._enabled:
            self._desired_connected = True
        if self._watchdog_event is None:
            self._watchdog_event = asyncio.Event()
        await self.refresh_status()
        # [audit 2026-09-09] Fast-path boot : refresh_status() a déjà adopté
        # tout conteneur sain (CONNECTED/DEGRADED routable, 0 AUTH) quand il
        # porte du trafic — y compris après un simple restart du proxy, où
        # les conteneurs survivent (stop() ne fait que persister). Le chemin
        # lourd _startup_connect() ne doit donc partir QUE si refresh n'a
        # pas ramené une station déjà routable : avant, la garde
        # ``!= CONNECTED`` forçait un reconnect complet (re-pin PUT = AUTH
        # côté NordVPN + rotation forcée) même pour une station DEGRADED
        # saine — d'où la rafale de 6 AUTH + throttle compte à chaque
        # restart du proxy alors que les 6 tunnels étaient montés.
        _up = VPNState.is_up(self._status) and bool(self._current_ip)
        _keep_usable = False
        if _up:
            try:
                _keep_usable, _keep_reason = self._keep_usable_verdict()
            except Exception as _e_guard:
                _keep_usable, _keep_reason = False, f"guard-error:{type(_e_guard).__name__}"
            if _keep_usable:
                logger.info(
                    "[keep-usable] station %s conservée (ip=%s)",
                    self._station,
                    self._current_ip,
                )
            else:
                logger.debug(
                    "[keep-usable] station %s non conservée au boot (%s)",
                    self._station,
                    _keep_reason,
                )
        if (
            self._enabled
            and self._proxy_mode == "vpn"
            and not _up
            and not _keep_usable
            and getattr(self, "_repair_owner", "manager") != "supervisor"
        ):
            # Startup must NOT block the HTTP server: compose up +
            # wait_healthy (≤120s) + up to 3 _finalize_ip rotation rounds can
            # take minutes. Connect in a background task — the watchdog and
            # the lazy ensure_connected on the first free request overlap it
            # safely (connect is single-flight under self._lock).
            self._startup_connect_task = asyncio.create_task(self._startup_connect())
            self._startup_connect_started_at = time.monotonic()
        if not self._watchdog_task or self._watchdog_task.done():
            self._watchdog_task = asyncio.create_task(self._watchdog_loop())
        # [roadmap] Un seul updater de flotte (station 1). Les autres managers
        # ne doivent plus pull/compare le même tag partagé en parallèle.
        if self._update_enabled and not self._update_task and int(getattr(self, "_station", 1)) == 1:
            self._update_task = asyncio.create_task(self._updater_loop())

    def ensure_watchdog(self) -> None:
        """Garantit que la boucle watchdog tourne pour cette station.

        Les managers créés à chaud (``station_count`` 1→6) peuvent être
        connectés via ``FleetController.connect_all()`` sans passer par
        ``start()``. Sans ce garde-fou, la machine à états santé ne reçoit
        jamais ses probes et la station reste ``probing`` indéfiniment.
        """
        rt = get_runtime()
        asyncio = rt.asyncio
        if self._watchdog_event is None:
            self._watchdog_event = asyncio.Event()
        if not self._watchdog_task or self._watchdog_task.done():
            self._watchdog_task = asyncio.create_task(self._watchdog_loop())

    async def _startup_connect(self) -> None:
        """Background boot connect (see start()). Failure is recorded by
        connect() itself (ERROR status, circuit/backoff) — the server stays
        up and the watchdog / lazy ensure_connected retries."""
        rt = get_runtime()
        VPNState = rt.VPNState
        logger = rt.logger
        if VPNState.is_up(self._status) and bool(self._current_ip):
            try:
                _keep, _why = self._keep_usable_verdict()
            except Exception as exc:
                _keep, _why = False, f"guard-error:{type(exc).__name__}"
            if _keep:
                logger.info(
                    "[keep-usable] station %s conservée (ip=%s)",
                    self._station,
                    self._current_ip,
                )
                self._startup_connect_started_at = None
                return
            logger.debug(
                "[keep-usable] station %s non conservée avant startup connect (%s)",
                self._station,
                _why,
            )
        try:
            await self.connect()
        except Exception as e:
            logger.warning(
                "[vpn] startup connect failed (docker compose up) — retried on first free request / manual connect: %s",
                e,
            )
        finally:
            self._startup_connect_started_at = None

    async def stop(self) -> None:
        """Shutdown: persist state only. The tunnel is left running
        (it is compose-managed and survives proxy restarts).

        [Revue 19/08] ``_enabled`` is flipped to False: on the downscale
        path (stop() then stop_container()) a rotation still aimed at this
        manager — a shielded orphan, or a 429 that raced the pool-side
        retire — must refuse any docker work. ``_connect_next_impl`` raises
        RotationFailed when ``not self._enabled`` (VPN disabled gate), so
        this makes the existing guard effective for retiring managers. A
        fresh upscale builds NEW VPNManager instances (opencode
        ``_apply_station_count``), so the retired manager is never
        re-enabled."""
        rt = get_runtime()
        asyncio = rt.asyncio
        # [audit 2026-10-30] Arrêt ordonné : couper d'abord les intentions,
        # abandonner coopérativement une rotation en vol, puis attendre les
        # tâches avant de laisser l'appelant supprimer le conteneur.
        self._desired_connected = False
        self._enabled = False
        self._started = False
        try:
            await self.request_rotation_cancel(cap=2.0)
        except Exception:
            pass

        async def _cancel_task(task) -> None:
            if task is None or task is asyncio.current_task():
                return
            task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
            except (asyncio.CancelledError, TimeoutError, Exception):
                pass

        for _attr in (
            "_startup_connect_task",
            "_watchdog_task",
            "_update_task",
            "_server_issue_recheck_task",
            "_socks_catchup_task",
            "_save_state_task",
            # [audit watchdog 2026-10-30] Si la rotation n'a pas quitté
            # proprement après le cap coopératif, on l'annule vraiment.
            "_rotation_task",
        ):
            _task = getattr(self, _attr, None)
            await _cancel_task(_task)
            try:
                setattr(self, _attr, None)
            except Exception:
                pass
        # Écriture synchrone : ne pas recréer une `_save_state_task` après
        # l'annulation de toutes les tâches.
        try:
            self._save_state_sync()
        except Exception:
            self.save_state()

    async def stop_container(self) -> None:
        """Downscale path only: stop the service, then DELETE the container."""
        rt = get_runtime()
        _auth_session_closed = rt._auth_session_closed
        asyncio = rt.asyncio
        logger = rt.logger
        self._docker_op_begin()
        try:
            compose_file = self._compose_file_path()
            result = await asyncio.to_thread(
                self._docker_run,
                ["compose", "-f", compose_file, "stop", self._compose_service],
                120,
                env=self._compose_env(),
            )
            if result.returncode != 0:
                logger.warning(
                    "[vpn] compose stop failed (continuing to rm): %s",
                    result.stderr.strip() or result.stdout.strip(),
                )
            rm = await asyncio.to_thread(self._docker_run, ["rm", "-f", self._docker_container], 120)
            if rm.returncode != 0 and "No such container" not in (rm.stderr or ""):
                raise RuntimeError(f"\u00e9chec suppression docker : {rm.stderr.strip() or rm.stdout.strip()}")
        finally:
            # [T108] Le conteneur est supprimé : la session NordVPN est fermée.
            # Sans cela, le compteur resterait haut et bloquerait les ouvertures
            # suivantes (plafond 7).
            _auth_session_closed(self._docker_container)
            self._docker_op_end()

    async def connect(self) -> None:
        """Bring the tunnel up: compose up + wait healthy + record IP."""
        rt = get_runtime()
        VPNState = rt.VPNState
        _auth_connect_done = rt._auth_connect_done
        _auth_gate = rt._auth_gate
        _auth_record_failure = rt._auth_record_failure
        logger = rt.logger
        time = rt.time
        # [audit 2026-10-30] A station disabled by config/stop must not be
        # recreated by heal/toggle/connect. Explicit start/connect endpoints
        # clear _disabled first (FleetController).
        if getattr(self, "_disabled", False):
            raise RuntimeError(f"station {getattr(self, '_station', '?')} is disabled")
        self._desired_connected = True
        async with self._lock:
            # [graceful-aurora LOT C] auth_cooling : le pilotage se tait
            # (la renégo spontanée suit son cours en tâche de fond).
            self._check_auth_cooldown_gate()
            if VPNState.is_up(self._status) and self._current_ip:
                return
            if not VPNState.can_transition(self._status, VPNState.CONNECTING):
                raise RuntimeError(f"Transition impossible de {self._status} vers connecting")
            self._set_status(VPNState.CONNECTING)
            self._error = None
            # [plan 30/08 Lot A1] ouvre la fenêtre warm-up : les sondes du boot
            # (tunnel pas encore établi derrière le SOCKS5 répondeur) ne doivent
            # pas charger le breaker.
            self._warmup_until = time.monotonic() + self._breaker_warmup_grace_s
            await _auth_gate(self._docker_container)
            try:
                await self._compose_up()
            finally:
                # [fix 2026-11-01] The slot covers the AUTH handshake, not
                # the health poll. Holding it through `_wait_healthy` (up to
                # 120 s) starved the other stations at boot: with 2 slots
                # and 6 stations, stations 3-6 waited minutes before their
                # compose even started and the watchdog cancelled them
                # ("startup connect bloqué > 180s"). Same contract as the
                # rotation path (_ensure_container releases right after the
                # docker primitive).
                _auth_connect_done()
            try:
                started_at = await self._wait_healthy(timeout=120)
                if started_at is None:
                    raise RuntimeError("gluetun non sain dans les 120s")
                if await self._check_auth_failed(started_at):
                    self._auth_failed = True
                    self._current_ip = None  # stale IP must not be served ([5])
                    _auth_record_failure()
                    raise RuntimeError("AUTH_FAILED - identifiants NordVPN rejetés")
                self._auth_failed = False
                # Boot with country rotation: pin the next country via the
                # control server — the SAME machine as rotation ([plan] A).
                # On failure the tunnel is already healthy and _finalize_ip
                # validates whatever country gluetun picked; the first
                # rotation re-pins.
                await self._pin_country_for_rotation()
                # Validate + commit a fresh IP (never recent on either
                # station): boot with containers still up forces a rotation
                # here, so the very first IP is recorded with a NEW identity
                # ([plan] C.1 — the old code never journalized the boot IP).
                # allow_stale=True arms the last-attempt acceptance inside
                # _finalize_ip: after two full container recreations a still-
                # recent IP is accepted rather than failing boot outright —
                # the safety valve that stops a constrained boot from
                # looping forever (the watchdog/update paths instead escalate
                # or roll back on False, so they must stay strict).
                if not await self._finalize_ip(allow_stale=True):
                    raise RuntimeError("impossible de finaliser une nouvelle IP via le tunnel")
                self._connected_at = time.monotonic()
                self._set_status(VPNState.CONNECTED)
                self._current_server = {
                    "name": self._docker_container,
                    "country": self._current_country or self._assigned_country(),
                }
                self._breaker_charge_success()  # ferme la fenêtre warm-up (A1)
                self._backoff.record_success()
                self._last_rotation_failed_at = None  # tunnel is up: clear cooldown
                self._last_rotation_error = None
                self._record_last_good()
                self._note_pool_health(True, cause="connected")
                self.save_state()
                logger.info("[vpn] connected — IP %s", self._current_ip)
            except asyncio.CancelledError:
                # Client disconnect mid-connect must not leave the state
                # stuck in CONNECTING ([17]).
                self._set_status(VPNState.ERROR)
                self._error = "connexion annulée"
                raise
            except Exception as e:
                self._set_status(VPNState.ERROR)
                self._error = str(e)
                # [plan 30/08 Lot A1] pendant la fenêtre warm-up (boot en
                # cours), l'échec ne charge pas le breaker — backoff conservé.
                self._breaker_charge_failure("connect")
                self._backoff.record_failure()
                logger.error("[vpn] connect failed: %s", e)
                raise

    def _check_rotation_storm(self) -> None:
        """[plan 30/08 Lot A4] Anti-churn : fenêtre glissante 1 h des
        rotations DÉMARRÉES. Au-delà de station_max_rotations_per_hour →
        cooldown storm (rotation_storm_cooldown_s) au lieu d'armer le breaker
        (tempête de 15 rotations en 18 min, incident station 3 du 30/08).

        Lève RotationFailed si un cooldown est actif ou si le seuil est
        dépassé ; sinon journalise le démarrage courant et retourne."""
        rt = get_runtime()
        RotationFailed = rt.RotationFailed
        logger = rt.logger
        time = rt.time
        now_mono = time.monotonic()
        if now_mono < self._storm_cooldown_until:
            remaining = self._storm_cooldown_until - now_mono
            logger.warning(
                "[vpn] rotation refusée — storm cooldown station %s (%.0fs restantes)",
                self._station,
                remaining,
                extra={"storm_cooldown_until": self._storm_cooldown_until},
            )
            raise RotationFailed(f"rotation storm cooldown ({int(remaining)}s restant)")
        self._rotation_history = [t for t in self._rotation_history if now_mono - t < 3600.0]
        self._rotation_history.append(now_mono)
        if len(self._rotation_history) > self._max_rotations_per_hour:
            self._storm_cooldown_until = now_mono + self._rotation_storm_cooldown_s
            logger.warning(
                "[vpn] ROTATION STORM station %s : %d rotations/heure > %d —"
                " cooldown forcé %.0fs (anti-churn, plan 30/08 A4)",
                self._station,
                len(self._rotation_history),
                self._max_rotations_per_hour,
                self._rotation_storm_cooldown_s,
                extra={"storm_cooldown_until": self._storm_cooldown_until},
            )
            raise RotationFailed(
                f"rotation storm ({len(self._rotation_history)}/h > "
                f"{self._max_rotations_per_hour}) — cooldown {int(self._rotation_storm_cooldown_s)}s"
            )

    async def connect_next(self) -> str:
        """Rotate to a fresh IP — single-flight.

        Concurrent callers (429 bursts, quota-exhausted, manual
        /api/vpn/next) share one rotation: the first caller starts it, the
        others await the same task. One rotation at a time — no more
        cascades of docker restarts (previously up to N concurrent callers
        × 3 attempts each). The stored task reference also prevents
        mid-flight GC.

        Raises:
            RotationFailed: rotation refused (fail-fast cooldown after a
                recent failed rotation (CRITIC(6)) or circuit breaker open
                ([25])) or all attempts failed (CRITIC(5)). Callers must
                treat this as a real failure, never as a silent success.

        Returns:
            The new IP on success.
        """
        rt = get_runtime()
        RotationFailed = rt.RotationFailed
        asyncio = rt.asyncio
        time = rt.time
        if self._rotation_task and not self._rotation_task.done():
            return await asyncio.shield(self._rotation_task)
        # [graceful-aurora LOT C] auth_cooling : pas de pilotage (la renégo
        # spontanée suit son cours) — AuthCoolingDownError ⊂ RotationFailed.
        self._check_auth_cooldown_gate()
        # Fail-fast cooldown: after a total rotation failure, refuse new
        # rotations for 300 s. Covers every rotation path (ensure_connected,
        # switch_ip, on_quota_exhausted, manual) instead of the old
        # per-caller timer in free_ip_pool only (CRITIC(6)).
        if self._last_rotation_failed_at is not None:
            since = time.monotonic() - self._last_rotation_failed_at
            if since < self._ROTATION_FAIL_COOLDOWN:
                raise RotationFailed(f"cooldown rotation actif ({self._ROTATION_FAIL_COOLDOWN - int(since)}s restant)")
        # Circuit breaker gate ([25]): no rotation while the breaker is open.
        if not self._circuit_breaker.is_available(self._docker_container):
            raise RotationFailed("circuit breaker ouvert — rotation ignorée")
        # [plan 30/08 Lot A4] Anti-churn : fenêtre glissante 1 h des rotations
        # DÉMARRÉES. Au-delà de station_max_rotations_per_hour → cooldown storm
        # (rotation_storm_cooldown_s) au lieu d'armer le breaker (tempête de
        # 15 rotations en 18 min, incident station 3 du 30/08).
        self._check_rotation_storm()
        task = asyncio.create_task(self._connect_next_impl())
        self._rotation_task = task
        self._rotation_started_at = time.monotonic()
        try:
            return await asyncio.shield(task)
        finally:
            if self._rotation_task is task:
                if task.done():
                    self._rotation_task = None
                    self._rotation_started_at = None
                else:
                    # [audit 2026-10-30] The caller was cancelled (client
                    # disconnect) but the shielded rotation is still running.
                    # Clearing the reference here made request_rotation_cancel
                    # blind: a downscale could delete the container while the
                    # detached job recreated it. Keep the reference until the
                    # task really finishes.
                    task.add_done_callback(self._clear_rotation_task_ref)

    def _clear_rotation_task_ref(self, task) -> None:
        if getattr(self, "_rotation_task", None) is task:
            self._rotation_task = None
            self._rotation_started_at = None

    async def request_rotation_cancel(self, cap: float = 5.0) -> None:
        """[v10 §14.1.2] Appelé par le downscale AVANT stop_container : pose
        le flag coopératif (checké aux checkpoints de _connect_next_impl) puis
        attend la fin de la rotation en vol (cap `cap` s). Aucun CancelledError
        sauvage chez les callers 429 — la rotation sort par RotationFailed."""
        rt = get_runtime()
        asyncio = rt.asyncio
        self._rotation_cancel_requested = True
        task = getattr(self, "_rotation_task", None)
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=cap)
            except Exception:
                pass  # timeout/RotationFailed/cancel : on rend la main au teardown
        self._rotation_cancel_requested = False

    async def _connect_next_impl(self) -> str:
        """Actual rotation: compose up if the container is absent,
        else restart it. Validates the new IP (different from current and
        not in the last 10) with 3 attempts + backoff.

        Returns the new IP on success; raises RotationFailed otherwise
        (CRITIC(5)).
        """
        rt = get_runtime()
        RotationFailed = rt.RotationFailed
        VPNState = rt.VPNState
        _auth_connect_done = rt._auth_connect_done
        _auth_gate = rt._auth_gate
        _auth_record_failure = rt._auth_record_failure
        asyncio = rt.asyncio
        logger = rt.logger
        random = rt.random
        time = rt.time
        under_test = rt.under_test
        # [audit 2026-10-30] A new egress means a new peer hostname. Never
        # carry the previous host into the quality ledger; re-resolve it from
        # the logs once the tunnel is up.
        self._current_host = None
        self._last_host_resolve_at = 0.0
        async with self._lock:
            # [plan 30/08 Lot A1] ouvre la fenêtre warm-up AVANT la 1re
            # tentative : les probes du/nouveau tunnel naissant ne doivent pas
            # charger le breaker (incident 30/08 : 3 misses → station gelée).
            self._warmup_until = time.monotonic() + self._breaker_warmup_grace_s
            if not self._enabled:
                raise RotationFailed("VPN désactivé — rotation impossible")
            if not VPNState.can_transition(self._status, VPNState.CONNECTING):
                raise RuntimeError(f"Transition impossible de {self._status} vers connecting")

            old_ip = self._current_ip
            last_error: Exception | None = None
            # [plan 18/08 §C] per-rotation reset — the flag lives only for
            # this rotation's lifetime.
            self._rotation_probe_dead = False
            # [plan 18/08 §D] global wall: the whole rotation (all 3
            # attempts) burns at most rotation_max_duration before giving
            # up — the dead-tunnel incident ran 10-13 min with no bound.
            # Per-attempt floor of 1 s (max(1.0, remaining)) keeps a
            # near-deadline essay from being starved mid-primitive.
            deadline = self._now_fn() + self._rotation_max_duration
            # am.8 rotation-scoped op accounting: _docker_run's funnel
            # counts in-flight docker threads against this event so a
            # deadline can wait for their REAL end (asyncio.to_thread is
            # not cancellable) before the next attempt — a second
            # pin/compose must never race the first. Torn down in the
            # finally below (success, exhaustion, or client cancel).
            self._rotation_loop = asyncio.get_running_loop()
            self._rotation_op_event = asyncio.Event()
            self._rotation_op_count = 0

            async def _attempt() -> str:
                # [plan v10 §14.1.2] checkpoint d'abandon coopératif : un
                # downscale en cours ne doit pas voir sa station recréée.
                if self._rotation_cancel_requested:
                    raise RotationFailed("rotation annulée (downscale en cours)")
                # One rotation attempt: pin country via the control server
                # (a real reconnect when it works), else the legacy
                # container-restart branch; then probe a REAL IP through the
                # tunnel. Returns the new IP on success; raises on failure
                # (dead probe / unchanged / recent). Extracted so each
                # attempt can run under asyncio.wait_for(deadline).
                # Country rotation first: the control-server pin IS the
                # reconnect (PUT settings -> stop+start) and the cursor
                # always advances, so consecutive pins never repeat a
                # country. When the pin is unavailable or fails, fall
                # through to the legacy container-restart branch.
                pinned = await self._pin_country_for_rotation()
                if self._rotation_cancel_requested:
                    raise RotationFailed("rotation annulée (downscale en cours)")
                if pinned is None:
                    # [fiab 09/09] branche legacy COMPTÉE sous la gate : le
                    # restart container fait un vrai AUTH NordVPN, il prend
                    # un slot et le libère dès le restart lancé (le handshake
                    # AUTH part au start ; le wait_healthy ne fait que poller
                    # et ne doit pas bloquer un slot des minutes). Le pin
                    # control est gaté dans _control_pin_country — jamais deux
                    # slots tenus pour une seule rotation.
                    await _auth_gate()
                    try:
                        await self._ensure_container()
                    finally:
                        _auth_connect_done()
                    started_at = await self._wait_healthy(timeout=120)
                    if self._rotation_cancel_requested:
                        raise RotationFailed("rotation annulée (downscale en cours)")
                    if started_at is None:
                        raise RuntimeError("gluetun non sain après redémarrage")
                    if await self._check_auth_failed(started_at):
                        self._auth_failed = True
                        self._current_ip = None  # stale IP must not be served ([5])
                        _auth_record_failure()
                        raise RuntimeError("AUTH_FAILED après redémarrage")
                    self._auth_failed = False
                else:
                    # The pin polled status:running inside the control
                    # server — the tunnel is up; no container action.
                    self._auth_failed = False

                # Let the new tunnel stabilize before probing the IP
                await asyncio.sleep(
                    self._switch_delay * (random.uniform(0.8, 1.2) if not under_test() else 1.0)
                )  # [P3.5] jitter ±20% healthy

                new_ip = await self.get_public_ip()
                if not new_ip:
                    raise RuntimeError("impossible de déterminer l'IP publique")
                if self._rotation_cancel_requested:
                    raise RotationFailed("rotation annulée (downscale en cours)")
                # [review 18/08 §C] the probe ANSWERED — the tunnel
                # lives. Clear the latch: a later "IP unchanged"/
                # "recently used" failure is the lottery, not death,
                # and must not arm behind an earlier dead probe (the
                # final WARN would overstate — attempt 1 did answer).
                self._rotation_probe_dead = False
                if old_ip and new_ip == old_ip:
                    raise RuntimeError(f"IP inchangée après redémarrage ({new_ip})")
                if self._ip_recent(new_ip) and attempt < 2:
                    raise RuntimeError(f"IP {new_ip} récemment utilisée")

                # Success — advance the identity BEFORE journalizing so
                # the history entry carries the NEW face ([plan] C.2 —
                # the old order logged the pre-advance identity).
                self._current_ip = new_ip
                self._current_server = {
                    "name": self._docker_container,
                    "country": self._current_country or self._assigned_country(),
                }
                self._connected_at = time.monotonic()
                self._set_status(VPNState.CONNECTED)
                self._total_switches += 1
                self._record_ip_change(new_ip)
                self._advance_identity()
                self._ip_history.append(
                    {
                        "ip": new_ip,
                        "server": self._docker_container,
                        "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        "identity": self._live_identity.get("impersonate") or "",
                        "identity_index": self._identity_index,
                    }
                )
                self._ip_history = self._ip_history[-100:]
                # [plan 30/08 Lot A1] symétrie warm-up : 1er probe réussi →
                # record_success immédiat + fermeture de la fenêtre de grâce.
                self._breaker_charge_success()
                self._backoff.record_success()
                self._last_rotation_failed_at = None  # success: clear cooldown
                self._last_rotation_error = None
                self._rotation_probe_dead = False  # success: tunnel answers
                self.save_state()
                logger.info("[vpn] rotated → IP %s (switch #%d)", new_ip, self._total_switches)
                return new_ip

            deadline_hit = False
            try:
                for attempt in range(3):
                    if self._now_fn() >= deadline:
                        # The wall is gone — a new attempt could only
                        # overshoot it. last_error may still be None when
                        # the wall expired before the first attempt.
                        deadline_hit = True
                        last_error = last_error or RuntimeError("délai de rotation dépassé")
                        break
                    remaining = deadline - self._now_fn()
                    self._set_status(VPNState.CONNECTING)
                    self._error = None
                    try:
                        new_ip = await asyncio.wait_for(_attempt(), max(1.0, remaining))
                    except asyncio.CancelledError:
                        # Client disconnect mid-rotation must not leave the
                        # state stuck in CONNECTING ([17]).
                        self._set_status(VPNState.ERROR)
                        self._error = "rotation annulée par déconnexion client"
                        raise
                    except TimeoutError:
                        # The attempt burnt its budget. am.8: whatever
                        # docker op it left running is NOT finished
                        # (to_thread cannot be cancelled) — wait for its
                        # real end so the next attempt (or the repair rung)
                        # never races it. The loop-top check then decides:
                        # budget left → next attempt, else bail.
                        deadline_hit = True
                        last_error = RuntimeError("délai de rotation dépassé")
                        # [plan 30/08 Lot A1] timeout pendant la fenêtre
                        # warm-up (boot lent) → ignoré par le breaker.
                        self._breaker_charge_failure(f"rotation attempt {attempt + 1} timeout")
                        self._backoff.record_failure()
                        logger.warning(
                            "[vpn] rotation attempt %d/3 hit the %.0f s wall — draining in-flight docker op",
                            attempt + 1,
                            self._rotation_max_duration,
                        )
                        await self._await_rotation_ops_drained()
                    except Exception as e:
                        last_error = e
                        if "could not determine public IP" in str(e) or "impossible de déterminer l'IP publique" in str(
                            e
                        ):
                            # The rotation died asking for a REAL IP through
                            # the tunnel — the tunnel itself is dead (the
                            # 445 s stall class, incident 18/08 S2). NOT set
                            # on "IP unchanged"/"recently used": those prove
                            # the tunnel answers.
                            self._rotation_probe_dead = True
                        # [plan 30/08 Lot A1] ignoré par le breaker pendant
                        # la fenêtre warm-up (backoff toujours armé).
                        self._breaker_charge_failure(f"rotation attempt {attempt + 1}")
                        self._backoff.record_failure()
                        logger.warning("[vpn] rotation attempt %d/3 failed: %s", attempt + 1, e)
                        if attempt < 2:
                            # Cap the retry pause to the remaining wall so a
                            # late backoff (≤ 60 s) cannot push the rotation
                            # past its deadline. Recompute against the LIVE
                            # wall: the pre-try `remaining` predates this
                            # failed attempt and could overshoot it by up to
                            # the attempt's own duration (review 18/08).
                            remaining = max(0.0, deadline - self._now_fn())
                            await asyncio.sleep(min(self._backoff.delay, max(0.05, remaining)))
                    else:
                        return new_ip
            finally:
                # [plan 18/08 §D] tear down the rotation-scoped op
                # accounting (success, exhaustion, or client cancel). A
                # racing thread's funnel keeps its own loop/event refs and
                # call_soon_threadsafe is safe after this (no-op loop).
                self._rotation_loop = None
                self._rotation_op_event = None
                self._rotation_op_count = 0
                # [review 18/08] bump the funnel generation: any thread that
                # is STILL inside subprocess.run belongs to this rotation and
                # must not decrement into the next rotation's accounting.
                self._rotation_op_generation += 1

            self._set_status(VPNState.ERROR)
            if deadline_hit:
                self._error = (
                    f"Rotation IP abandonnée après {self._rotation_max_duration:.0f}s"
                    f" (délai dépassé ; dernier : {last_error})"
                )
            else:
                self._error = f"Échec rotation IP après 3 tentatives (dernier : {last_error})"
            logger.error("[vpn] %s", self._error)
            # CRITIC(5): a failed rotation is a failure, not a silent None —
            # raise so callers can react honestly. Also arm the fail-fast
            # cooldown (CRITIC(6)) so we don't hammer a dead tunnel.
            self._last_rotation_failed_at = time.monotonic()
            self._last_rotation_error = f"{type(last_error).__name__}: {last_error}"
            # [plan 18/08 §C] the rotation gave up AND the tunnel never
            # answered the IP probe: hand off to the egress watchdog —
            # arm it + wake it so the repair starts on the next tick
            # (~1 s), not after N idle ticks (the incident's 11 min 45 s
            # stall: the dead rotation then went silent). max() keeps the
            # counter monotone (idempotent — an already-armed counter
            # stays where it is); no manual reset: the tick's light probe
            # is the single authority and clears it on recovery. No
            # skipped-tick trace reset needed — the guard is per-ROTATION
            # task (_skipped_rotation_task, commit 1), and this arm runs
            # inside the dying rotation itself.
            if self._rotation_probe_dead:
                # [audit 2026-10-30] Passer par le chemin d'armement commun :
                # compteur, timestamp de signal et event sont ainsi cohérents
                # avec un échec de requête free (l'ancien code sautait
                # `_last_conn_failure_at` et `_conn_failure_signal_count`).
                self.arm_egress_watchdog()
                logger.warning(
                    "[vpn] rotation died on a dead tunnel - egress watchdog armed (real IP probe never answered)"
                )
            raise RotationFailed(self._error)

    # [P6] connect_wait supprimé : 0 appelant prod (audit 2026-08-26) —
    # le chemin externe passe par _wait_healthy / _finalize_ip.

    async def disconnect(self) -> None:
        """Disconnect: update state + persist. Never stops the container —
        the tunnel is owned by docker-compose and stays up.

        [roadmap] ``_desired_connected=False`` empêche le watchdog/refresh de
        repasser immédiatement en CONNECTED : un disconnect explicite est un
        état voulu, pas une simple photo mémoire.
        """
        rt = get_runtime()
        VPNState = rt.VPNState
        logger = rt.logger
        self._desired_connected = False
        async with self._lock:
            if self._status == VPNState.DISCONNECTED:
                self.save_state()
                return
            self._set_status(VPNState.DISCONNECTING, force=True)
            self._current_ip = None
            self._connected_at = None
            self._set_status(VPNState.DISCONNECTED, force=True)
            self.save_state()
            logger.info("[vpn] disconnected (tunnel left running, compose-managed)")

    # ── State transitions + events ─────────────────────────────

    def _set_status(self, status, *, force: bool = False) -> None:
        """Transition to ``status``, publishing a vpn_event on change
        (dashboard SSE). No-op when the status is unchanged — only REAL
        transitions surface, so kill/restart bursts coalesce naturally.

        [roadmap] Anti-flap : ``StatusDebouncer`` retarde les transitions
        error/degraded quand le tunnel est déjà routable. ``force=True`` est
        réservé aux opérations explicites (stop/disconnect) et aux tests qui
        veulent l'état immédiat.
        """
        rt = get_runtime()
        VPNState = rt.VPNState
        time = rt.time
        raw = str(status)
        debouncer = getattr(self, "_status_debouncer", None)
        if debouncer is not None:
            # Les tests/anciens appelants peuvent avoir écrit _status
            # directement : resynchronise la base du debouncer.
            if debouncer.stable != str(self._status):
                debouncer.stable = str(self._status)
            if force:
                debouncer.force(raw, time.monotonic())
                status = raw
            else:
                target = debouncer.observe(raw, time.monotonic())
                if target == str(self._status):
                    return
                status = target
        if (
            not force
            and str(status) == VPNState.CONNECTED
            and str(self._status) == VPNState.DEGRADED
            and time.monotonic() < float(getattr(self, "_degraded_hold_until", 0.0))
        ):
            # [roadmap] Hold-down anti-flap : un degraded récent ne doit pas
            # repasser connected sur un simple clear de stale error.
            return
        if status == self._status:
            return
        if str(status) == VPNState.DEGRADED:
            try:
                _hold = float(getattr(getattr(self, "_health_policy", None), "degraded_hold_s", 0.0) or 0.0)
            except Exception:
                _hold = 0.0
            self._degraded_hold_until = time.monotonic() + _hold if _hold > 0 else 0.0
        self._status = status
        if not VPNState.is_up(str(status)):
            self._evidence_epoch = getattr(self, "_evidence_epoch", 0) + 1
        if str(status) == VPNState.CONNECTING:
            if getattr(self, "_connect_started_at", None) is None:
                self._connect_started_at = time.monotonic()
        else:
            self._connect_started_at = None
        # [stabilité 25/08] chrono de connexion : démarre à la PREMIÈRE
        # transition vers connected après une déconnexion (monotone — pas de
        # reset à chaque clignotement ERROR↔CONNECTED, sinon "connecté 0s").
        # [graceful-aurora] degraded = up : arme aussi le chrono (sinon
        # "connecté 0s" permanent sur une station durablement dégradée).
        if status in (VPNState.CONNECTED, VPNState.DEGRADED) and self._connected_at is None:
            self._connected_at = time.monotonic()
        self._publish_vpn_event()

    def _publish_vpn_event(self) -> None:
        """Broadcast the VPN event to SSE subscribers. Fail-open:
        dashboard module import or publish errors must never crash a VPN
        state transition.

        [P4.4 perf] payload compact {station,status,ip,server} au lieu du
        `get_status()` complet — consommateur vérifié `app.js:2692-2718`
        garde `station||status||vpn_status` puis re-fetch, donc compact sûr."""
        rt = get_runtime()
        logger = rt.logger
        try:
            from dashboard.events import get_event_manager

            compact = {
                "station": self._station,
                "status": str(self._status),
                "ip": self._current_ip,
                "server": self._current_server.get("name")
                if isinstance(self._current_server, dict) and self._current_server
                else None,
            }
            get_event_manager().publish("vpn_event", compact)
        except Exception as e:
            logger.debug("[vpn] vpn_event publish skipped: %s", e)

    def _on_container_event(self, event: dict) -> None:
        """Handle a docker event for THIS station's container (loop context).

        Every status change wakes the watchdog so recovery starts
        immediately instead of on the next interval tick. A die/stop/kill
        of a CONNECTED container flips the state to ERROR right away --
        guarded so an in-flight rotation (CONNECTING) keeps its own
        outcome instead of being corrupted by the event.
        """
        rt = get_runtime()
        VPNState = rt.VPNState
        logger = rt.logger
        try:
            # [P3 perf] compteur d'events depuis le dernier tick watchdog :
            # 0 → le tick sain saute le refresh docker lourd (inspect+logs),
            # la détection temps réel restant assurée par CE watcher.
            self._docker_events_since_tick = getattr(self, "_docker_events_since_tick", 0) + 1
            if self._watchdog_event is not None:
                self._watchdog_event.set()  # not awaited -- simply wake the loop
            status = event.get("status")
            if status in ("die", "stop", "kill") and VPNState.is_up(self._status):
                if getattr(self, "_docker_ops_in_flight", 0) > 0:
                    logger.debug("[vpn] ignoring self-induced container event %s (ops in flight)", status)
                else:
                    self._set_status(VPNState.ERROR)
                    self._error = f"événement conteneur {status} -- VPN hors ligne"
        except Exception as e:
            logger.debug("[vpn] container event handling failed: %s", e)

    # ── Status & health ────────────────────────────────────────

    def _auth_check_supports_text(self) -> bool:
        """[v10 §14.1.10] True si ``_check_auth_failed`` accepte le kwarg
        ``text`` (fetch partagé). Mémoïsé par instance — les stubs de test
        sans le paramètre déclenchent le chemin historique automatiquement."""
        flag = getattr(self, "_auth_check_text_flag", None)
        if flag is None:
            import inspect as _inspect

            try:
                flag = "text" in _inspect.signature(self._check_auth_failed).parameters
            except (TypeError, ValueError):
                flag = False
            try:
                self._auth_check_text_flag = bool(flag)
            except Exception:
                pass
        return bool(flag)
