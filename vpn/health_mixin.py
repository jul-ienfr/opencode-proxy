"""[025 T028] Rafraîchissement d'état, health check et identité IP.

refresh_status, health_check, historique IP récent, identité courante, commit/adoption d'IP.
"""

from __future__ import annotations

from typing import Any

from vpn._runtime import get_runtime


class VpnHealthMixin:
    """Rafraîchissement d'état, health check et identité IP"""

    async def refresh_status(self, force: bool = False) -> dict:
        """Reconcile state with container reality:
        - container absent          → disconnected
        - container not running     → error
        - AUTH_FAILED in recent logs → error + auth_failed
        - tunnel answering          → connected (IP refreshed)

        Cache ([37]): within _STATUS_CACHE_SECONDS of a completed refresh,
        return the live in-memory state instead of re-probing docker —
        get_status() reads current fields, so only the docker/network probe
        is deferred (≤5 s staleness, fine for the dashboard's 10 s poll).
        Pass force=True from paths that must see reality immediately
        (startup reconcile, image update apply/rollback).
        """
        rt = get_runtime()
        VPNState = rt.VPNState
        asyncio = rt.asyncio
        logger = rt.logger
        time = rt.time
        if not getattr(self, "_desired_connected", True):
            return self.get_status()
        if (
            not force
            and self._last_status_refresh_at is not None
            and time.monotonic() - self._last_status_refresh_at < self._STATUS_CACHE_SECONDS
        ):
            return self.get_status()
        self._last_status_refresh_at = time.monotonic()
        info = await self._docker_inspect()
        # [extern-detect] zéro coût : inspect déjà payé ci-dessus.
        try:
            self._detect_external_container_change(info)
        except Exception:
            pass
        if not info:
            _confirmed_absent = False
            for _ in range(2):
                await asyncio.sleep(1)
                info2 = await self._docker_inspect()
                if info2:
                    info = info2
                    break
            else:
                try:
                    ps = await asyncio.to_thread(self._docker_run, ["ps", "-a", "--format", "{{.Names}}"], 10)
                    names = [ln.strip() for ln in (ps.stdout or "").splitlines() if ln.strip()]
                    _confirmed_absent = self._docker_container not in names and ps.returncode == 0
                except Exception:
                    _confirmed_absent = False
                if not _confirmed_absent:
                    logger.debug(
                        "[vpn] docker inspect transient failure for %s — keeping %s",
                        self._docker_container,
                        self._status,
                    )
                    return self.get_status()
            if not info and _confirmed_absent:
                if self._status != VPNState.DISCONNECTED:
                    logger.warning("[vpn] container %s not found (confirmed via ps -a)", self._docker_container)
                try:
                    self._egress_state = "tunnel_down"
                except Exception:
                    pass
                self._set_status(VPNState.DISCONNECTED)
                self._current_ip = None
                self._error = None
                return self.get_status()
            if not info:
                return self.get_status()

        if not info.get("running"):
            try:
                self._egress_state = "tunnel_down"
            except Exception:
                pass
            self._set_status(VPNState.ERROR)
            self._error = "conteneur arrêté"
            return self.get_status()

        # [plan v10 §14.1.10] un SEUL docker logs pour auth+server_issue
        # (même fenêtre started_at) — budget subprocess watchdog ÷2.
        # Détection de signature : les sous-classes/stubs qui n'exposent pas
        # ``text`` retombent sur les appels séparés historiques.
        _started_at = info.get("started_at", "")
        if _started_at and self._auth_check_supports_text():
            _res = await asyncio.to_thread(
                self._docker_run,
                [
                    "logs",
                    "--since",
                    _started_at,
                    "--tail",
                    str(max(100, int(getattr(self._health_policy, "log_scan_tail", 2000)))),
                    self._docker_container,
                ],
                30,
            )
            _shared_log = _res.stdout if _res.returncode == 0 else None
            auth_failed = await self._check_auth_failed(_started_at, text=_shared_log)
            server_issue = await self._check_server_issue(_started_at, text=_shared_log) if not auth_failed else False
        else:
            auth_failed = await self._check_auth_failed(_started_at)
            server_issue = await self._check_server_issue(_started_at) if not auth_failed else False
        if auth_failed or server_issue:
            # [graceful-aurora LOT E] compteurs pin. Les AUTH restent
            # comptées par refresh ; les RESETS sont dédupliqués par
            # timestamp d'événement plus bas — sinon le même log ancien,
            # relu à chaque refresh, gonflait `_pin_resets_1h` (6-7/h
            # artificiels) et déclenchait un widen + degraded perpétuel.
            if auth_failed:
                try:
                    self._feed_pin_windows(True, False)
                except Exception:
                    pass
            # [graceful-aurora LOT A] reset récent (≤ grace) + pas de AUTH :
            # micro-coupure ~10 s → degraded routable + recheck différé,
            # jamais error collé. Rollback : server_issue_recheck=false.
            _stale_issue = False
            if server_issue and not auth_failed:
                try:
                    _grace = float(getattr(self, "_server_issue_grace_s", 25.0))
                except Exception:
                    _grace = 25.0
                _shared_txt = None
                try:
                    _shared_txt = _shared_log  # type: ignore[name-defined]
                except Exception:
                    _shared_txt = None
                _age, _healed = self._server_issue_grace_info(_shared_txt)
                # Dédup : un reset n'est compté qu'une fois, quand son
                # timestamp d'événement avance réellement.
                _event_at = None
                try:
                    _event_at = self._now_fn() - float(_age)
                    _last_event = getattr(self, "_last_pin_reset_event_at", None)
                    _new_reset = _last_event is None or _event_at > float(_last_event) + 2.0
                except Exception:
                    _new_reset = True
                if _new_reset and not _healed:
                    if _event_at is not None:
                        self._last_pin_reset_event_at = _event_at
                    try:
                        self._feed_pin_windows(False, True)
                    except Exception:
                        pass
                # Un reset VIEUX de plus que la grâce et jamais ré-émis ne
                # doit pas condamner la station à un degraded perpétuel :
                # il sera arbitré par l'egress réel plus bas (OK → guéri,
                # KO → error inchangé).
                _stale_issue = bool(_age is not None and _age > _grace)
                try:
                    self._last_reset_age_s = _age
                except Exception:
                    pass
                if _healed:
                    # INIT postérieur = guérison prouvée → pas d'error du tout,
                    # on retombe sur le chemin nominal ci-dessous.
                    server_issue = False
                elif _age is not None and _age <= _grace and bool(getattr(self, "_server_issue_recheck", True)):
                    self._auth_failed = False
                    self._server_issue = True
                    self._server_issue_pending = True
                    try:
                        self._degraded_reason = "reset-recent"
                        self._egress_state = self._egress_state or "unknown"
                    except Exception:
                        pass
                    # L'IP courante reste servable (renégo ~10 s) : ne pas la
                    # purger comme sur le chemin error.
                    self._error = "serveur VPN instable (reset récent) — ré-évaluation en cours"
                    try:
                        if VPNState.can_transition(self._status, VPNState.DEGRADED):
                            self._set_status(VPNState.DEGRADED)
                        else:
                            self._set_status(VPNState.DEGRADED)
                    except Exception:
                        self._set_status(VPNState.DEGRADED)
                    logger.warning(
                        "[vpn] server_issue récent (âge %.0fs ≤ %.0fs) — degraded, recheck programmé",
                        _age,
                        _grace,
                    )
                    self._schedule_server_issue_recheck()
                    return self.get_status()
            if auth_failed or server_issue:
                self._auth_failed = auth_failed
                self._server_issue = server_issue
                try:
                    self._server_issue_pending = False
                except Exception:
                    pass
                # [audit 2026-09-09 P0-1/P0-3] voie TLS NON-auth : le scan
                # docker logs peut voir des resets de la voie secondaire OV
                # (cascade/pin) alors que le stack effectif porte du trafic
                # (cas s4 : WG up + egress OK, 189 resets/h). Avant de coller
                # error + purger l'IP, sonder l'egress réel :
                #  - egress OK → DEGRADED routable "pin-loop", IP gardée, et
                #    on laisse _maybe_pin_widen() casser la boucle (P0-2) ;
                #  - egress KO → error historique inchangé (vrai tunnel down).
                # AUTH_FAILED garde toujours le chemin error strict (P0-3 ne
                # s'applique qu'au non-auth).
                if not auth_failed:
                    try:
                        _egress_ok = await self._egress_route_ok()
                    except Exception:
                        _egress_ok = False
                    try:
                        _n_recent_resets = sum(
                            1 for _t in (getattr(self, "_pin_resets_1h", None) or []) if self._now_fn() - _t < 3600.0
                        )
                    except Exception:
                        _n_recent_resets = 0
                    _pin_loop_active = _n_recent_resets >= int(getattr(self, "_pin_widen_resets", 6))
                    if _egress_ok and _stale_issue and not _pin_loop_active:
                        # Reset ancien (> grâce), jamais ré-émis, egress réel
                        # OK et aucun compteur de boucle : la station est
                        # guérie. Sans cette branche, le même log restait
                        # dans la fenêtre et ré-armait le marqueur secondaire
                        # à chaque refresh → degraded perpétuel (s6, 31 min
                        # observées).
                        self._egress_state = "tunnel_up_full"
                        self._last_effective_ok_at = time.monotonic()
                        self._server_issue = False
                        self._server_issue_pending = False
                        self._secondary_path_issue = False
                        # On conserve `_secondary_path_issue_until` : le hold
                        # anti-flap restant doit expirer avant le retour à
                        # CONNECTED (fait par le watchdog au tick suivant).
                        self._error = None
                        self._degraded_reason = None
                        try:
                            self._egress_socks_pending = False
                        except Exception:
                            pass
                        # Le même log ancien est relu à chaque refresh : INFO
                        # seulement au premier événement, debug ensuite (sinon
                        # ~12 lignes/min par station guérie).
                        _heal_log = logger.info if _new_reset else logger.debug
                        _heal_log(
                            "[vpn] s%s reset ancien (>%.0fs) + egress OK — guéri",
                            getattr(self, "_station", "?"),
                            _grace,
                        )
                        # Si le hold anti-flap est encore actif, on laisse le
                        # watchdog repasser CONNECTED à son expiration. Sinon
                        # on rétablit immédiatement (preuve egress réelle).
                        if not self._secondary_path_active():
                            self._set_status(VPNState.CONNECTED, force=True)
                        # Return obligatoire : le code egress-KO ci-dessous
                        # collerait sinon ERROR sur un tunnel qui sert.
                        return self.get_status()
                    elif _egress_ok:
                        self._egress_state = "tunnel_up_full"
                        self._last_effective_ok_at = time.monotonic()
                        try:
                            self._degraded_reason = "pin-loop"
                            self._egress_socks_pending = False
                        except Exception:
                            pass
                        self._error = "resets voie secondaire (pin instable) — tunnel effectif OK, dégradé routable"
                        try:
                            if VPNState.can_transition(self._status, VPNState.DEGRADED):
                                self._set_status(VPNState.DEGRADED)
                            else:
                                self._set_status(VPNState.DEGRADED)
                        except Exception:
                            self._set_status(VPNState.DEGRADED)
                        # [roadmap] Marqueur explicite : tant que la voie
                        # secondaire produit des resets, le watchdog ne doit
                        # pas effacer l'état degraded à chaque tick.
                        self._secondary_path_issue = bool(str(getattr(self, "_stack_effective", "") or "") != "openvpn")
                        try:
                            _hold = float(
                                getattr(
                                    getattr(self, "_health_policy", None),
                                    "secondary_path_hold_s",
                                    0.0,
                                )
                                or 0.0
                            )
                        except Exception:
                            _hold = 0.0
                        self._secondary_path_issue_until = time.monotonic() + _hold if _hold > 0 else 0.0
                        self._current_server = {
                            "name": self._docker_container,
                            "country": self._current_country or self._assigned_country(),
                        }
                        # [roadmap] bruit : ces resets sont une information de
                        # voie secondaire, pas une erreur du tunnel effectif.
                        logger.debug(
                            "[vpn] s%s resets voie secondaire mais egress OK (stack %s) — degraded pin-loop, IP gardée",
                            getattr(self, "_station", "?"),
                            getattr(self, "_stack_effective", "?"),
                        )
                        # [P0-2] la voie error court-circuitait
                        # _maybe_pin_widen() (appelée plus bas, chemin nominal
                        # uniquement) : seuils atteints mais widen jamais
                        # déclenché. On l'appelle ici pour casser la boucle.
                        try:
                            await self._maybe_pin_restore()
                            await self._maybe_pin_widen()
                        except Exception:
                            pass
                        return self.get_status()
                    # [P0-3] egress KO : qualifier le message selon le stack
                    # effectif — un reset OV sur une station WG n'est pas un
                    # "serveur injoignable" du tunnel effectif.
                    self._secondary_path_issue = False
                    self._secondary_path_issue_until = 0.0
                    try:
                        _stack_eff = str(getattr(self, "_stack_effective", "") or "")
                    except Exception:
                        _stack_eff = ""
                    _qual = (
                        " (resets voie secondaire OV, stack effectif %s — tunnel effectif down)" % _stack_eff
                        if _stack_eff and _stack_eff != "openvpn"
                        else ""
                    )
                    self._set_status(VPNState.ERROR)
                    self._error = (
                        "Serveur VPN injoignable - échec négociation TLS (liste serveurs obsolète ?)%s" % _qual
                    )
                    self._current_ip = None  # stale IP must not be served ([5])
                    logger.error("[vpn] %s", self._error)
                    return self.get_status()
                self._set_status(VPNState.ERROR)
                self._error = "AUTH_FAILED - identifiants NordVPN rejetés"
                self._current_ip = None  # stale IP must not be served ([5])
                logger.error("[vpn] %s", self._error)
                return self.get_status()
        self._auth_failed = False
        self._server_issue = False
        if not self._secondary_path_active():
            self._secondary_path_issue = False
        try:
            # Guérison : un refresh réussi efface le pending (le statut
            # error historique restait collé ; ici on ne touche PAS à
            # _last_rotation_error — cf. LOT B pour son effacement ciblé).
            self._server_issue_pending = False
        except Exception:
            pass

        # [plan 20/08] Gluetun healthcheck-restart churn: the SOCKS5 egress
        # probe samples the LIVE windows of a marginal tunnel and stays
        # silent while the internal healthcheck loops restarts (~12 s).
        # The log scan sees the loop; arming the egress watchdog routes it
        # into the existing recovery chain (fresh IP/country → restart →
        # flip). Not an ERROR state: the tunnel may be answering right now.
        # [v10 §14.1.10] scan CADENCÉ à 60 s (le plus coûteux : full logs) —
        # un recovery force un re-scan immédiat via _churn_next_due=0.
        if self._now_fn() >= self._churn_next_due:
            churn = await self._check_restart_churn(self._restart_churn_window_min)
            self._churn_next_due = self._now_fn() + 60.0
        else:
            churn = self._restart_churn  # état courant conservé entre scans
        self._restart_churn = churn
        if churn:
            self.arm_egress_watchdog()

        # Control server first: 2 short docker-exec calls, self-reported
        # truth from gluetun itself — no egress needed, answers even when
        # the tunnel is half-dead. Country comes from OUR pinned state (the
        # control API discloses credentials via GET /v1/vpn/settings — we
        # never call it). SOCKS5 probe remains the fallback.
        # [graceful-aurora LOT E] élargissement/restauration du pin pays.
        try:
            await self._maybe_pin_restore()
            await self._maybe_pin_widen()
        except Exception:
            pass
        if self._control_enabled:
            ctl = await self._control_status()
            if ctl is True:
                ctl_ip = await self._control_public_ip()
                if ctl_ip:
                    # [audit 2026-09-09 — fast-path boot] une IP servie sans
                    # trace (ni registre partagé anti-réutilisation, ni entrée
                    # d'historique avec sa vraie identité) est une IP
                    # fantôme : le pool peut la réattribuer ailleurs et la
                    # durée connectée dérive d'un repli instable. La voie
                    # connect() historique journalise via _finalize_ip →
                    # _commit_ip ; on journalise ici de la même façon, SANS
                    # avancer l'identité (pas de rotation au boot — on
                    # constate le tunnel existant, on ne le fait pas tourner).
                    if ctl_ip != self._current_ip:
                        # [tâche 2 — fast-path boot] journaliser l'IP adoptée :
                        # _adopt_boot_ip() = même contrat que _commit_ip()
                        # (registre + historique + persist) SANS _advance_identity
                        # (pas de rotation au boot — on constate, on ne tourne
                        # pas). Le fallback try/except garde l'affectation
                        # nue si une frontière (registre partagé, disque)
                        # lève : refresh_status reste fail-soft.
                        try:
                            if not self._adopt_boot_ip(ctl_ip):
                                self._current_ip = None
                                self._error = f"duplicate IP {ctl_ip}"
                                self._set_status(VPNState.ERROR)
                        except Exception:
                            self._current_ip = ctl_ip
                    # [stabilité 25/08] NE PAS remettre le chrono à zéro ici :
                    # refresh_status tourne à chaque tick. Le chrono est piloté
                    # par _set_status (transition -> CONNECTED) uniquement.
                    # [graceful-aurora LOT F] ordre de sondage :
                    # tunnel → publicip → SOCKS (le HTTP est déjà couvert par
                    # le reconcile watchdog ; son verdict ne change pas la
                    # classification). Kill-switch : socks_down_routable=false
                    # = chemin historique (CONNECTED direct, zéro sonde extra).
                    _routable_socks_down = bool(getattr(self, "_socks_down_routable", True))
                    if _routable_socks_down and self._needs_egress_check():
                        try:
                            _socks_ok = await self._egress_route_ok()
                        except Exception:
                            _socks_ok = True  # doute → pas de dégradation
                        if _socks_ok:
                            self._egress_state = "tunnel_up_full"
                            try:
                                self._egress_socks_pending = False
                                if getattr(self, "_degraded_reason", None) == "socks-down":
                                    self._degraded_reason = None
                            except Exception:
                                pass
                        else:
                            # tunnel UP + SOCKS5 KO (cas S6) : grace light
                            # avant de declarer — un handshake froid isole
                            # (timeouts) ne rougit pas la GUI : confirmation
                            # legere bornee par le budget (pattern watchdog).
                            try:
                                _pending_at_entry = bool(getattr(self, "_egress_socks_pending", False))
                            except Exception:
                                _pending_at_entry = False
                            try:
                                _light_alive = await asyncio.wait_for(
                                    self._probe_tunnel_light(),
                                    self._ip_probe_budget,
                                )
                            except Exception:
                                _light_alive = False
                            if _light_alive and not _pending_at_entry:
                                # Premier doute, tunnel vivant : rester
                                # CONNECTED avec pending — le fond confirmera
                                # au prochain tick, pas de degradation GUI.
                                try:
                                    self._egress_socks_pending = True
                                except Exception:
                                    pass
                                try:
                                    self._launch_socks_catchup()
                                except Exception:
                                    pass
                                self._egress_state = "tunnel_up_full"
                            else:
                                # Doute confirme 2 ticks de suite, ou tunnel
                                # vraiment KO : dégradé routable — l'IP reste
                                # servie, jamais d'error. Le fond fait
                                # retomber le pending sans bloquer les ticks.
                                self._egress_state = "tunnel_up_socks_down"
                                try:
                                    self._egress_socks_pending = True
                                    self._degraded_reason = "socks-down"
                                except Exception:
                                    pass
                                try:
                                    self._launch_socks_catchup()
                                except Exception:
                                    pass
                                self._error = "tunnel UP mais egress SOCKS5 KO — dégradé routable"
                                try:
                                    if VPNState.can_transition(self._status, VPNState.DEGRADED):
                                        self._set_status(VPNState.DEGRADED)
                                    else:
                                        self._set_status(VPNState.DEGRADED)
                                except Exception:
                                    self._set_status(VPNState.DEGRADED)
                                self._current_server = {
                                    "name": self._docker_container,
                                    "country": self._current_country or self._assigned_country(),
                                }
                                return self.get_status()
                    else:
                        self._egress_state = "tunnel_up_full"
                    # [graceful-aurora LOT C] auth_cooling + IP servie →
                    # degraded/auth_cooling routable (le pilotage est gelé,
                    # le trafic continue).
                    if self._auth_cooling():
                        try:
                            self._degraded_reason = "auth-cooling"
                        except Exception:
                            pass
                        self._error = "cooldown AUTH local — dégradé routable"
                        try:
                            if VPNState.can_transition(self._status, VPNState.DEGRADED):
                                self._set_status(VPNState.DEGRADED)
                            else:
                                self._set_status(VPNState.DEGRADED)
                        except Exception:
                            self._set_status(VPNState.DEGRADED)
                        self._current_server = {
                            "name": self._docker_container,
                            "country": self._current_country or self._assigned_country(),
                        }
                        return self.get_status()
                    try:
                        if getattr(self, "_degraded_reason", None) in (
                            "socks-down",
                            "auth-cooling",
                        ):
                            self._degraded_reason = None
                    except Exception:
                        pass
                    self._set_status(VPNState.CONNECTED)
                    self._error = None
                    self._current_server = {
                        "name": self._docker_container,
                        "country": self._current_country or self._assigned_country(),
                    }
                    return self.get_status()
            elif ctl is False:
                # gluetun itself reports the VPN stopped — honest error, no
                # SOCKS5 probe needed.
                try:
                    self._egress_state = "tunnel_down"
                except Exception:
                    pass
                self._set_status(VPNState.ERROR)
                self._error = "serveur de contrôle gluetun signale VPN arrêté"
                return self.get_status()
            # ctl is None (control server unreachable) → fall through to the
            # SOCKS5 probe below; "can't ask" must not read as "stopped".
            # warm-avalanche Q8 garde défensive: 401 récent (<30s) arme watchdog même si ctl is None
            if self._control_last_401_at and time.time() - self._control_last_401_at < 30:
                logger.debug("[vpn] refresh_status ctl None but 401 <30s → arm watchdog station %s", self._station)
                self.arm_egress_watchdog()
                try:
                    if self._watchdog_event is not None:
                        self._watchdog_event.set()
                except Exception:
                    pass

        ip = await self.get_public_ip()
        if ip:
            self._current_ip = ip
            # [stabilité 25/08] voir ci-dessus : le chrono est piloté par
            # _set_status (transition -> CONNECTED), pas par refresh_status.
            # [graceful-aurora LOT C] même mapping auth_cooling qu'au-dessus.
            if self._auth_cooling():
                try:
                    self._egress_state = "tunnel_up_full"
                    self._degraded_reason = "auth-cooling"
                except Exception:
                    pass
                self._error = "cooldown AUTH local — dégradé routable"
                try:
                    if VPNState.can_transition(self._status, VPNState.DEGRADED):
                        self._set_status(VPNState.DEGRADED)
                    else:
                        self._set_status(VPNState.DEGRADED)
                except Exception:
                    self._set_status(VPNState.DEGRADED)
                self._current_server = {
                    "name": self._docker_container,
                    "country": self._current_country or self._assigned_country(),
                }
                return self.get_status()
            try:
                self._egress_state = "tunnel_up_full"
            except Exception:
                pass
            self._set_status(VPNState.CONNECTED)
            self._error = None
            self._current_server = {
                "name": self._docker_container,
                "country": self._current_country or self._assigned_country(),
            }
        else:
            try:
                self._egress_state = "tunnel_down"
            except Exception:
                pass
            self._set_status(VPNState.ERROR)
            self._error = "conteneur actif mais tunnel sans réponse"
        return self.get_status()

    async def health_check(self) -> dict:
        """Probe the tunnel through SOCKS5 and measure latency."""
        rt = get_runtime()
        VPNState = rt.VPNState
        asyncio = rt.asyncio
        logger = rt.logger
        time = rt.time
        result: dict[str, Any] = {"ok": False, "ip_changed": False, "latency_ms": None, "error": None}
        if not VPNState.is_up(self._status):
            result["error"] = "Non connecté"
            return result
        try:
            import httpx

            start = time.monotonic()
            new_ip = None
            elapsed_ms = None
            async with httpx.AsyncClient(timeout=15, proxy=self.socks5_url) as client:
                # [plan 18/08 §A] same stall class as get_public_ip: an
                # httpx timeout does NOT bound a stuck SOCKS5 CONNECT —
                # wait_for ip_probe_budget; the except below absorbs the
                # TimeoutError into the error result.
                # [plan v10 §14.3.4] même CHAÎNE sticky que get_public_ip
                # (fallback complet) au lieu d'un endpoint legacy unique qui
                # déclarait la station morte dès que CE endpoint tombait.
                urls = list(getattr(self, "_ip_check_urls", None) or [self._ip_check_url])
                for _url in urls:
                    try:
                        resp = await asyncio.wait_for(client.get(_url), max(1.0, self._ip_probe_budget / len(urls)))
                    except Exception:
                        continue
                    candidate = resp.text.strip()
                    if candidate:
                        new_ip = candidate
                        elapsed_ms = int((time.monotonic() - start) * 1000)
                        break
            result["latency_ms"] = elapsed_ms
            if new_ip:
                result["ok"] = True
                # Network probe above stays outside the lock; only the state
                # mutation is guarded ([23]). The ip_changed COMPARISON is
                # made under the same lock: an unlocked read could observe the
                # old IP, then a concurrent rotation (single-flight ... next)
                # advances the identity while we wait for the lock, and we'd
                # advance it a SECOND time for the same IP (finding j).
                async with self._lock:
                    if new_ip != self._current_ip:
                        result["ip_changed"] = True
                        logger.warning("[vpn] health check: IP changed %s → %s", self._current_ip, new_ip)
                        self._current_ip = new_ip
                        # The tunnel re-picked an IP outside a rotation — keep
                        # the shared registry and identity in sync so the next
                        # rotation never re-enters it and the history shows the
                        # new face ([plan] C.5).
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
                        self.save_state()
            else:
                result["error"] = "Impossible de déterminer l'IP"
        except Exception as e:
            result["error"] = str(e)
            logger.error("[vpn] health check failed: %s", e)
        return result

    # ── IP freshness + identity advance (cross-station) ─────────

    def _ip_recent(self, ip: str) -> bool:
        """True when ``ip`` was used recently by EITHER station.

        Shared registry when present (cross-station anti-reuse); else the
        per-station history tail — exact backward-compatible local behavior.
        """
        if not ip:
            return False
        if self._shared is not None:
            try:
                if self._shared.is_recent(ip):
                    return True
            except Exception:
                pass
        # [audit 2026-10-30] OR, not exclusive: an empty/corrupted shared
        # registry must not disable the station's own recent-IP guard.
        return ip in [s.get("ip") for s in self._ip_history[-10:]]

    def _ip_in_use_by_other(self, ip: str) -> int | None:
        """Retourne l'id d'une autre station qui sert DÉJÀ cette IP.

        Une IP partagée = quota partagé et corrélation 429. L'unicité est
        vérifiée à chaque commit/adoption, pas seulement à la sélection.
        """
        rt = get_runtime()
        VPNState = rt.VPNState
        shared_state = rt.shared_state
        if not ip:
            return None
        try:
            peers = getattr(shared_state, "vpn_managers", None) or []
        except Exception:
            peers = []
        for peer in peers:
            if peer is self:
                continue
            try:
                if not VPNState.is_up(str(getattr(peer, "status", "") or "")):
                    continue
                if str(getattr(peer, "current_ip", "") or "") == ip:
                    return int(getattr(peer, "_station", -1))
            except Exception:
                continue
        return None

    def _record_ip_change(self, ip: str) -> None:
        """Register ``ip`` as now-active for this station (shared registry)."""
        rt = get_runtime()
        logger = rt.logger
        if self._shared is None:
            return
        try:
            self._shared.record_ip(ip, self._station)
        except Exception as e:
            logger.debug("[vpn] shared IP record failed: %s", e)

    def _advance_identity(self) -> int:
        """Move this station's identity index to a NEW profile.

        Cross-station via the shared absolute cursor (guarantees the two
        connected stations never hold the same live index at once — the skip
        loop in shared_rotation.next_identity); local ``(idx+1) % n``
        otherwise. Sets and returns the new index.
        """
        rt = get_runtime()
        logger = rt.logger
        if not self._identity_rotation_enabled or self._proxy_mode != "vpn":
            return self._identity_index
        n = len(self._identity_profiles)
        if n <= 1:
            return 0
        if self._shared is not None:
            try:
                self._identity_index = self._shared.next_identity(self._station, n)
                return self._identity_index
            except Exception as e:
                logger.debug("[vpn] shared identity advance failed: %s", e)
        self._identity_index = (self._identity_index + 1) % n
        return self._identity_index

    async def _finalize_ip(self, allow_stale: bool = False) -> bool:
        """Validate + commit a fresh tunnel IP (up to 3 recovery rounds).

        Probes the public IP inside try/except — a dead network is a failed
        ATTEMPT, never an exception escaping to ``_watchdog_tick``. On a
        fresh IP (not recent on either station): commit the new face —
        registry, identity advance, history entry carrying the NEW identity,
        persist. When the IP is missing/recent: force a container restart
        (``_ensure_container`` — re-picks a server) and probe again.
        ``allow_stale`` accepts a recent IP on the last attempt (legacy
        recent_ips semantics) so a constrained boot cannot loop forever.
        """
        rt = get_runtime()
        _auth_connect_done = rt._auth_connect_done
        _auth_gate = rt._auth_gate
        asyncio = rt.asyncio
        logger = rt.logger
        random = rt.random
        under_test = rt.under_test
        for attempt in range(3):
            try:
                new_ip = await self.get_public_ip()
            except Exception as e:
                new_ip = None
                logger.debug("[vpn] finalize probe %d failed: %s", attempt, e)
            if new_ip:
                _peer = self._ip_in_use_by_other(new_ip)
                if _peer is not None:
                    logger.warning(
                        "[vpn] s%s refuse l'IP %s déjà utilisée par s%s — nouvelle rotation",
                        self._station,
                        new_ip,
                        _peer,
                    )
                    new_ip = None
            if new_ip and not self._ip_recent(new_ip):
                return self._commit_ip(new_ip)
            if new_ip and self._ip_recent(new_ip) and allow_stale and attempt == 2:
                return self._commit_ip(new_ip)
            if attempt < 2:
                try:
                    # [fiab 09/09] recovery = VRAI restart = VRAI AUTH :
                    # compté sous la gate, slot libéré dès le restart lancé
                    # (le wait qui suit ne fait que poller).
                    await _auth_gate()
                    try:
                        await self._ensure_container()
                    finally:
                        _auth_connect_done()
                    # [plan 18/08 §A/am.14] per-round bound, not the old
                    # flat 120 s: 3 recovery rounds × _wait_healthy(120) +
                    # _ensure_container legs summed to the measured 445 s
                    # stall. The budget is carried over from the rotation
                    # config (no new knob — rotation_max_duration is the
                    # global wall).
                    started_at = await self._wait_healthy(timeout=self._rotation_recovery_timeout)
                    if started_at:
                        auth = await self._check_auth_failed(started_at)
                        tls = await self._check_server_issue(started_at)
                        if auth or tls:
                            self._auth_failed = auth
                            self._server_issue = tls
                            logger.warning(
                                "[vpn] finalize recovery blocked: %s",
                                "AUTH_FAILED" if auth else "TLS negotiation timeout",
                            )
                    # The container action reset the country pool — re-pin so
                    # the recovery doesn't undo the rotation ([plan] A). The
                    # cursor always advances, so this picks a NEW country.
                    await self._pin_country_for_rotation()
                    await asyncio.sleep(
                        self._switch_delay * (random.uniform(0.8, 1.2) if not under_test() else 1.0)
                    )  # [P3.5] jitter ±20% healthy
                except Exception as e:
                    logger.debug("[vpn] finalize recovery round failed: %s", e)
        return False

    def _commit_ip(self, new_ip: str) -> bool:
        """Commit a chosen IP: current IP, shared registry, identity advance
        BEFORE the history append (the entry must carry the NEW face — the
        old order logged the pre-advance identity), persist.

        [P3] Refuse une IP déjà servie par une autre station : le quota est
        partagé, la doubler ne crée aucune capacité.
        """
        rt = get_runtime()
        logger = rt.logger
        time = rt.time
        _peer = self._ip_in_use_by_other(new_ip)
        if _peer is not None:
            logger.warning(
                "[vpn] s%s commit refusé : IP %s déjà servie par s%s",
                self._station,
                new_ip,
                _peer,
            )
            self._last_rotation_error = f"duplicate IP {new_ip} (s{_peer})"
            return False
        self._current_ip = new_ip
        self._auth_failed = False
        self._server_issue = False
        # [stabilité 25/08] le chrono de connexion (connected_seconds) est
        # piloté par _set_status (transition -> CONNECTED), PAS par _commit_ip.
        # Sinon chaque confirmation d'egress / rotation d'IP le remettrait à
        # zéro (connecté 0s en continu). On n'y touche pas ici.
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
        self.save_state()
        return True

    def _adopt_boot_ip(self, ip: str) -> bool:
        """Journalise une IP déjà servie par le tunnel existant (fast-path
        boot) : registre partagé anti-réutilisation + entrée d'historique
        avec l'identité LIVE (sans avance — refresh_status constate le
        tunnel, _commit_ip fait tourner) + persist. Le chrono connecté est
        piloté par _set_status, jamais touché ici ([stabilité 25/08]).
        [virgin-client 2026-10-24] IP adoptée = client vierge : si un fichier
        d'identité traîne pour cette IP (bucket peut-être épuisé), on le
        remplace par une installation neuve — même règle qu'en rotation,
        best-effort, jamais de raise.

        [P3] Une IP déjà utilisée par une autre station n'est jamais adoptée.
        """
        rt = get_runtime()
        logger = rt.logger
        time = rt.time
        _peer = self._ip_in_use_by_other(ip)
        if _peer is not None:
            logger.warning(
                "[vpn] s%s adoption refusée : IP %s déjà servie par s%s",
                self._station,
                ip,
                _peer,
            )
            self._last_rotation_error = f"duplicate IP {ip} (s{_peer})"
            return False
        self._current_ip = ip
        try:
            from free.identities import get_vault as _get_identity_vault

            _vv = _get_identity_vault()
            if _vv is not None and hasattr(_vv, "rotate_installation"):
                _vv.rotate_installation(ip)
        except Exception:
            pass
        self._record_ip_change(ip)
        self._ip_history.append(
            {
                "ip": ip,
                "server": self._docker_container,
                "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "identity": self._live_identity.get("impersonate") or "",
                "identity_index": self._identity_index,
            }
        )
        self._ip_history = self._ip_history[-100:]
        self.save_state()
        return True
