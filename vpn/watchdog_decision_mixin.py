"""[025 T028] Décision watchdog et incidents serveur.

Seuils egress/watchdog, décision _decide_watchdog_action, blacklist d'hôte, circuit breaker, détection d'incident
serveur/TLS, churn de redémarrage, rattrapage SOCKS et attente healthy.
"""

from __future__ import annotations

from vpn._runtime import get_runtime


class VpnWatchdogDecisionMixin:
    """Décision watchdog et incidents serveur"""

    # ── [graceful-aurora LOT D] Watchdog : grâce + budget ─────────

    def _egress_dead_threshold(self) -> int:
        """Seuil egress_dead : la fenêtre de grâce du watchdog uniquement.

        [audit 2026-10-30] Ne PAS réutiliser ``auto_wg_egress_ticks`` ici :
        ce dernier pilote le flip automatique WireGuard (20 ticks avec la
        config actuelle), pas la santé du tunnel. Le mélanger au seuil
        d'egress repoussait la recovery à 40 ticks (~10 min à 15 s/tick).
        Le compteur est remis à zéro dès qu'un seul probe réussit.
        """
        try:
            grace = int(getattr(self, "_watchdog_egress_grace_ticks", 6))
        except Exception:
            grace = 6
        return max(1, min(20, grace))

    def _egress_repair_threshold(self) -> int:
        """Seuil de déclenchement de la réparation egress (2 si activée)."""
        if getattr(self, "_station_repair_enabled", False):
            return 2
        return self._egress_dead_threshold()

    def _watchdog_restarts_recent(self) -> list:
        """Restarts watchdog des 60 dernières minutes (fenêtre glissante)."""
        try:
            now = self._now_fn()
            store = getattr(self, "_watchdog_restarts_1h", None)
            if store is None:
                return []
            kept = [t for t in store if now - t < 3600.0]
            try:
                store.clear()
                store.extend(kept)
            except Exception:
                pass
            return kept
        except Exception:
            return []

    def _watchdog_budget_exhausted(self) -> bool:
        try:
            mx = int(getattr(self, "_watchdog_max_restarts_per_hour", 3))
        except Exception:
            mx = 3
        return len(self._watchdog_restarts_recent()) >= max(1, mx)

    def _note_watchdog_restart(self) -> None:
        # [audit 2026-10-30] Un seul crédit par tick watchdog : le light
        # restart, l'escalade compose et la recovery d'IP d'une même passe
        # décrivent le même incident, pas trois incidents.
        if getattr(self, "_watchdog_tick_active", False) and getattr(
            self, "_watchdog_tick_restart_counted", False
        ):
            return
        try:
            store = getattr(self, "_watchdog_restarts_1h", None)
            if store is not None:
                store.append(self._now_fn())
                self._watchdog_restarts_recent()
                if getattr(self, "_watchdog_tick_active", False):
                    self._watchdog_tick_restart_counted = True
        except Exception:
            pass

    def _decide_watchdog_action(self, kind: str) -> tuple[str, str]:
        """[PC-3/F2 — audit routabilité 2026-09-08] Décision watchdog UNIQUE.

        synchrone et sans effet de bord : retourne ``(action, reason)`` où
        action ∈ {"restart", "auth-cooling", "grace", "grace-first",
        "recheck", "budget-exhausted"}. Le tick applique l'action et ne log
        qu'UNE seule ligne — plus jamais « restarting X » PUIS « pas de
        restart » à la même seconde (F2 : les deux voies ne partageaient
        pas l'état ``auth_cooling``).

        "recheck" = grâce AUTH expirée : le tick doit encore vérifier en
        async (AUTH frais dans les logs ? cooldown AUTH global ?) avant de
        restarter. Toutes les autres actions sont terminales.
        """
        rt = get_runtime()
        _STATION_AUTH_GUARD = rt._STATION_AUTH_GUARD
        # [P2b] Voie egress : elle ne doit PAS attendre le budget auth 3/h ni
        # un cooling de 15 min. Objectif : secondes si fast-pin/restart passe,
        # 4 min maximum, puis park + alerte.
        try:
            _egress_path = (kind == "egress dead") or (
                str(getattr(self, "_egress_state", "") or "") == "tunnel_down"
                and not bool(getattr(self, "_auth_failed", False))
            )
            if _egress_path and getattr(self, "_station_repair_enabled", False):
                now = self._now_fn()
                if getattr(self, "_egress_dead_since", None) is None:
                    self._egress_dead_since = now
                elapsed = max(0.0, now - float(self._egress_dead_since))
                deadline = float(getattr(self._repair_policy, "egress_recovery_deadline_s", 240.0))
                if elapsed >= deadline:
                    return ("egress-park", f"deadline {int(deadline)}s")
                try:
                    _cool_rem = self._auth_cool_remaining_s()
                except Exception:
                    _cool_rem = 0
                _cool_max = float(getattr(self._repair_policy, "egress_auth_cool_max_wait_s", 30.0))
                if _cool_rem > _cool_max:
                    return ("auth-cooling", f"{_cool_rem}s")
                if (
                    elapsed >= float(getattr(self._repair_policy, "egress_flip_after_s", 60.0))
                    and not getattr(self, "_egress_flip_done", False)
                ):
                    return ("egress-flip", f"{int(elapsed)}s")
                if (
                    elapsed >= float(getattr(self._repair_policy, "egress_recreate_after_s", 120.0))
                    and not getattr(self, "_egress_recreate_done", False)
                ):
                    return ("egress-recreate", f"{int(elapsed)}s")
                if self._egress_restart_budget_ok():
                    return ("egress-restart", f"{int(elapsed)}s")
                return ("egress-park", "egress restart budget")
        except Exception:
            pass
        # [audit 2026-10-30] Un cooldown AUTH local protège TOUTES les voies :
        # un tick classé `egress dead` ne doit pas redémarrer la station
        # pendant la fenêtre de refroidissement AUTH.
        try:
            if self._auth_cooling():
                try:
                    _rem_all = int(self._auth_cool_remaining_s())
                except Exception:
                    _rem_all = 0
                return ("auth-cooling", f"{_rem_all}s")
        except Exception:
            pass
        auth_path = (kind == "AUTH_FAILED") or bool(getattr(self, "_auth_failed", False))
        if auth_path:
            # [P2] Nouvelle politique : restart immédiat, puis arrêts réels
            # 5/15 min, pin, recreate, stack, park. Le flag OFF conserve
            # exactement l'ancienne grâce/cooldown (rollback).
            if getattr(self, "_station_repair_enabled", False):
                now = self._now_fn()
                if getattr(self, "_credentials_suspect", False) or self._all_peers_auth_failed():
                    self._credentials_suspect = True
                    return ("credentials-parked", "all-stations-auth-failed")
                if float(getattr(self, "_auth_park_until", 0.0) or 0.0) > now:
                    return ("auth-parked", f"{int(self._auth_park_until - now)}s")
                task = getattr(self, "_auth_repair_task", None)
                if task is not None and not task.done():
                    return ("repairing", "auth-repair-in-flight")
                try:
                    _transport = self._auth_transport()
                    if _STATION_AUTH_GUARD.remaining(
                        now, transport=_transport
                    ) > 0 and not _STATION_AUTH_GUARD.allow_probe(
                        self._station, now, transport=_transport
                    ):
                        return (
                            "global-pause",
                            f"{int(_STATION_AUTH_GUARD.remaining(now, transport=_transport))}s",
                        )
                except Exception:
                    pass
                return ("auth-repair", "auth-throttle")
            try:
                _cooling = self._auth_cooling()
            except Exception:
                _cooling = False
            if _cooling:
                try:
                    _rem = int(self._auth_cool_remaining_s())
                except Exception:
                    _rem = 0
                return ("auth-cooling", f"{_rem}s")
            try:
                _grace_until = float(getattr(self, "_auth_grace_until", 0.0))
            except Exception:
                _grace_until = 0.0
            _now = self._now_fn()
            if _now < _grace_until:
                return ("grace", f"{_grace_until - _now:.0f}s")
            if not _grace_until:
                try:
                    _g = float(getattr(self, "_watchdog_auth_grace_s", 240.0))
                except Exception:
                    _g = 240.0
                if _g > 0:
                    return ("grace-first", f"{_g:.0f}s")
                # _g == 0 → rollback : restart immédiat historique.
                return ("restart", kind)
            return ("recheck", "grace-expired-verify")
        if self._watchdog_budget_exhausted():
            try:
                _n = len(self._watchdog_restarts_recent())
            except Exception:
                _n = 0
            return ("budget-exhausted", f"{_n}/h")
        return ("restart", kind)

    def _record_auth_failure(self, text: str, *, kind: str = "auth") -> None:
        """Blacklist le serveur fautif après un rejet LIVE (AUTH_FAILED ou
        server_issue).

        ``kind="server"`` vient de ``_check_server_issue`` : il ne doit PAS
        écrire « AUTH_FAILED » (les logs conteneurs n'en contenaient pas ;
        c'était une fausse alerte AUTH comptée à chaque tick).

        L'appelant a déjà établi que le rejet est vivant (pas de
        "Initialization Sequence Completed" postérieur). La blacklist est
        consommée UNIQUEMENT par le fast-pin (Phase 1c) — free_ip_pool ne la
        voit jamais.
        [plan 30/08 Lot A2] TTL progressif et configuré (`bad_ttl` minutes ×
        `bad_ttl_factor` par re-échec, plafond `bad_ttl_max`) — plus de 24 h
        codé en dur ; à défaut de clés, le défaut 1440 min = 24 h reproduit
        exactement le comportement historique.
        [incident st1 12/10] blackliste AUSSI l'IP distante [AF_INET] : le
        chunk d'un serveur qui refuse peut ne contenir AUCUN hostname (boucle
        SIGUSR1 précoce) — avant ce fix la blacklist restait silencieuse et
        le fast-pin pouvait retomber sur le même serveur mort."""
        rt = get_runtime()
        _GLOBAL_FAILED_HOSTS = rt._GLOBAL_FAILED_HOSTS
        _extract_current_hostname = rt._extract_current_hostname
        _extract_current_ip = rt._extract_current_ip
        _host_ttl_seconds = rt._host_ttl_seconds
        logger = rt.logger
        time = rt.time
        now = time.time()
        host = _extract_current_hostname(text)
        if host:
            entry = self._failed_hosts.get(host)
            if entry is None:
                entry = {"failures": 0, "first_failed_at": now, "bad_until": 0.0}
                self._failed_hosts[host] = entry
            entry["failures"] += 1
            ttl_s = _host_ttl_seconds(entry["failures"], self._config)
            entry["bad_until"] = now + ttl_s
            # [P0.5] Blacklist PARTAGÉE entre stations : sans elle, chaque
            # manager re-tentait le même serveur (failure #1 en boucle) et la
            # rafale AUTH_FAILED pouvait faire rate-limiter le compte.
            _GLOBAL_FAILED_HOSTS[host] = dict(entry)
            logger.warning(
                "[vpn] s%s %s on %s (failure #%d, TTL %.0fmin) — fast-pin will skip it",
                getattr(self, "_station", "?"),
                "AUTH_FAILED" if kind == "auth" else "server-refused",
                host,
                entry["failures"],
                ttl_s / 60.0,
            )
        ip = _extract_current_ip(text)
        if ip:
            entry = self._failed_hosts.get(ip)
            if entry is None:
                entry = {"failures": 0, "first_failed_at": now, "bad_until": 0.0}
                self._failed_hosts[ip] = entry
            entry["failures"] += 1
            ttl_s = _host_ttl_seconds(entry["failures"], self._config)
            entry["bad_until"] = now + ttl_s
            _GLOBAL_FAILED_HOSTS[ip] = dict(entry)
            logger.warning(
                "[vpn] s%s server-refused on %s (failure #%d, TTL %.0fmin) — fast-pin will avoid it",
                getattr(self, "_station", "?"),
                ip,
                entry["failures"],
                ttl_s / 60.0,
            )
        # [P0.5] Ne PAS alimenter le throttle AUTH global ici : ces lignes
        # proviennent du scan de logs (parfois stale alors que le tunnel est
        # sain, cf. s4 connected / auth_fail_30min=0). Le throttle reste
        # alimenté par les chemins de connexion réels (L2035/L2263/L7921).

    def _host_blacklisted(self, host: str) -> bool:
        """True while a host is inside its blacklist window (TTL progressif
        A2 : `bad_ttl`/`bad_ttl_factor`/`bad_ttl_max`, défaut 24 h). Prunes
        the entry when it expires, so the dict never grows unbounded."""
        rt = get_runtime()
        _GLOBAL_FAILED_HOSTS = rt._GLOBAL_FAILED_HOSTS
        time = rt.time
        _g = _GLOBAL_FAILED_HOSTS.get(host)
        if _g is not None:
            if time.time() >= _g.get("bad_until", 0):
                _GLOBAL_FAILED_HOSTS.pop(host, None)
            else:
                return True
        entry = self._failed_hosts.get(host)
        if entry is None:
            return False
        if time.time() >= entry.get("bad_until", 0):
            del self._failed_hosts[host]
            return False
        return True

    def _breaker_charge_failure(self, reason: str) -> bool:
        """[plan 30/08 Lot A1] Compte un échec dans le circuit breaker — SAUF
        pendant la fenêtre de grâce warm-up post-rotation.

        Incident 30/08 station 3 : après un restart/rotation, le conteneur
        gluetun met ~15 s à monter (SOCKS5 OK quelques secondes avant le
        tunnel). Trois « public IP probe failed » pendant ce warm-up mettaient
        3 points au breaker (seuil 3) → station gelée 300 s (recovery_time)
        alors que le tunnel était sain. Le backoff exponentiel continue de
        s'armer (pas cher), seule l'alimentation du breaker est filtrée.

        Retourne True si le breaker a été informé."""
        rt = get_runtime()
        logger = rt.logger
        time = rt.time
        if self._warmup_until and time.monotonic() < self._warmup_until:
            # [audit 2026-10-30] A half-open probe MUST always deliver its
            # verdict. Ignoring its failure left _half_open_probe armed
            # forever, so the breaker refused every later rotation.
            try:
                _state = (self._circuit_breaker.get_status().get(self._docker_container) or {}).get("state")
            except Exception:
                _state = None
            if _state != "half-open":
                remaining = self._warmup_until - time.monotonic()
                logger.info(
                    "[breaker] warm-up grace — échec ignoré (%s), fenêtre restante %.0fs",
                    reason,
                    remaining,
                )
                return False
            logger.warning("[breaker] half-open probe failed during warm-up — recording failure")
        # Any failure ends the boot grace: a second failure must not be
        # silently absorbed by an ever-extending warm-up window.
        self._warmup_until = 0.0
        self._circuit_breaker.record_failure(self._docker_container)
        return True

    def _breaker_charge_success(self) -> None:
        """[plan 30/08 Lot A1] Symétrie du warm-up : le premier probe réussi
        (garant de santé tunnel) apprend l'événement immédiatement au breaker
        (reset direct) et ferme la fenêtre de grâce."""
        self._warmup_until = 0.0
        self._circuit_breaker.record_success(self._docker_container)

    async def _check_server_issue(self, started_at: str = "", text: str | None = None) -> bool:
        """Scan container logs for a TLS negotiation failure (stale server
        IP or crashed server — gluetun's 🔌 'server no longer valid'
        guidance), a hard "Connection reset" from a dead/rejecting server,
        OR an openvpn "Connection refused" loop (saturated/offline server,
        [incident st1 12/10]).
        [stabilité 25/08] "Connection reset, restarting" = serveur qui coupe
        la connexion (down/maintenance/firewall) — même traitement que
        TLS-negotiation : re-pin + refresh liste, et blacklist du host pour
        que le re-pin ne le reprenne pas. Same recovery-aware bounding as
        _check_auth_failed: a failure superseded by a later successful
        connection is stale, not live. [v10 §14.1.10] ``text`` partagé.
        [graceful-aurora LOT A] le parsing fin vit dans
        ``_parse_server_issue_detail`` ; cette méthode garde le contrat
        historique ``-> bool`` (stubs de test inclus) et renseigne
        ``_last_reset_age_s`` / ``_last_init_ok_at``."""
        rt = get_runtime()
        _extract_current_hostname = rt._extract_current_hostname
        _extract_current_ip = rt._extract_current_ip
        _parse_server_issue_detail = rt._parse_server_issue_detail
        asyncio = rt.asyncio
        if text is None:
            since = started_at if started_at else "10m"
            result = await asyncio.to_thread(
                self._docker_run, ["logs", "--since", since, "--tail", "2000", self._docker_container], 30
            )
            if result.returncode != 0:
                return False
            raw = result.stdout
        else:
            raw = text
            result = None  # type: ignore[assignment]
        live, age_s, healed, init_ok_at = _parse_server_issue_detail(raw)
        try:
            self._last_reset_age_s = age_s
            if init_ok_at:
                self._last_init_ok_at = init_ok_at
        except Exception:
            pass
        if live:
            # blacklist the offending host so fast-pin / re-pin skips it
            try:
                _h = _extract_current_hostname(raw) or ""
                _ip = _extract_current_ip(raw) or ""
                _known = bool((_h and self._host_blacklisted(_h)) or (_ip and self._host_blacklisted(_ip)))
                if _known:
                    # Même hôte déjà blacklisté : ne pas re-signaler « live »
                    # (sinon re-pin → server-refused → re-scan en boucle).
                    return False
                self._record_auth_failure(raw, kind="server")
            except Exception:
                pass
        return live

    def _server_issue_grace_info(self, text: str | None) -> tuple:
        """[graceful-aurora LOT A] (age_s, healed) pour la voie degraded.

        Pur-lecture sur le chunk partagé ; sans texte (stubs, fetch
        séparé) → (0.0, False) = reset frais, jamais collé en error."""
        rt = get_runtime()
        _parse_server_issue_detail = rt._parse_server_issue_detail
        if not text:
            return (0.0, False)
        try:
            _live, _age, _healed, _init_at = _parse_server_issue_detail(text)
            if _init_at:
                try:
                    self._last_init_ok_at = _init_at
                except Exception:
                    pass
            if _age is not None:
                try:
                    self._last_reset_age_s = _age
                except Exception:
                    pass
            return (_age if _age is not None else 0.0, bool(_healed))
        except Exception:
            return (0.0, False)

    def _schedule_server_issue_recheck(self) -> None:
        """[graceful-aurora LOT A] Une seule ré-évaluation différée par station.

        Dort ``server_issue_grace_s`` puis rappelle ``refresh_status`` une
        fois (single-flight : la précédente est annulée si un nouveau reset
        arrive). Rollback : ``server_issue_recheck: false``."""
        rt = get_runtime()
        asyncio = rt.asyncio
        try:
            if not getattr(self, "_server_issue_recheck", True):
                return
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            prev = getattr(self, "_server_issue_recheck_task", None)
            try:
                if prev is not None and not prev.done():
                    prev.cancel()
            except Exception:
                pass

            async def _recheck() -> None:
                try:
                    await asyncio.sleep(float(getattr(self, "_server_issue_grace_s", 25.0)))
                except asyncio.CancelledError:
                    return
                try:
                    await self.refresh_status(force=True)
                except Exception:
                    pass

            self._server_issue_recheck_task = loop.create_task(_recheck())
        except Exception:
            pass

    async def _check_restart_churn(self, window_min: int = 10) -> bool:
        """Scan container logs for a gluetun healthcheck-restart LOOP.

        [plan 20/08] A marginal WG tunnel makes gluetun's internal healthcheck
        (HEALTH_RESTART_VPN=on) restart the VPN every ~12 s — the
        'restarting VPN because it failed to pass the healthcheck' marker —
        while the SOCKS5 egress probe samples the live windows and sees
        nothing. Unlike _check_auth_failed there is no per-attempt success
        marker to bound to (gluetun logs 'wireguard setup is complete' on
        EVERY attempt, even the ones killed 11 s later), so the bounding
        event is OUR last successful recovery (_restart_churn_recovered_at):
        the scan window snaps to after it, exactly like docker's own
        filtering — markers written BEFORE it are stale, new ones re-arm.

        Self-resolving: when the restarts stop, a scan sees no fresh markers
        and the flag clears — no separate 'resolved' event needed.
        """
        rt = get_runtime()
        asyncio = rt.asyncio
        logger = rt.logger
        time = rt.time
        # [roadmap] Fenêtre bornée. L'ancienne version utilisait tout le temps
        # écoulé depuis la dernière recovery : 4 restarts sur 14 h étaient
        # comptés comme un churn toutes les 60 s. On garde le bénéfice de la
        # frontière de recovery, mais jamais au-delà de churn_scan_max_min.
        _hp = getattr(self, "_health_policy", None)
        _max_min = max(2, int(getattr(_hp, "churn_scan_max_min", 10)))
        if self._restart_churn_recovered_at is not None:
            elapsed = max(1.0, time.time() - self._restart_churn_recovered_at)
            window_s = min(float(window_min * 60), float(_max_min * 60), elapsed)
            since = f"{max(1, int(window_s))}s"
        else:
            since = f"{max(2, int(window_min))}m"
        result = await asyncio.to_thread(
            self._docker_run,
            [
                "logs",
                "--since",
                since,
                "--tail",
                str(max(100, int(getattr(self._health_policy, "log_scan_tail", 2000)))),
                self._docker_container,
            ],
            30,
        )
        if result.returncode != 0:
            return False
        count = result.stdout.count("restarting VPN because it failed to pass the healthcheck")
        if count >= self._restart_churn_threshold:
            _now = time.monotonic()
            if _now - float(getattr(self, "_last_churn_log_at", 0.0)) >= 300.0:
                self._last_churn_log_at = _now
                logger.warning(
                    "[vpn] healthcheck-restart churn: %d restarts in the last "
                    "%s (threshold %d) — arming egress watchdog",
                    count,
                    since,
                    self._restart_churn_threshold,
                )
            return True
        return False

    async def _tunnel_up_via_control(self) -> bool:
        """[graceful-aurora LOT B] Signal santé tunnel SANS egress SOCKS5.

        running (inspect) ET control-server ``/v1/vpn/status == running`` ET
        publicip control-server non vide — le même signal que le healthcheck
        docker (control-server :8000, pas l'egress). False si le control est
        désactivé/indisponible (repli historique par l'appelant)."""
        try:
            if not bool(getattr(self, "_control_enabled", False)):
                return False
            ctl = await self._control_status(retries=1)
            if ctl is not True:
                return False
            ip = await self._control_public_ip()
            return bool(ip)
        except Exception:
            return False

    def _launch_socks_catchup(self) -> None:
        """[graceful-aurora LOT B] Vérification egress différée, sans bloquer.

        Single-flight, budget ``socks_catchup_s`` : sonde le chemin egress
        réel (SOCKS5 d'abord, proxy HTTP du même tunnel en repli via
        ``_egress_route_ok``) toutes les 5 s ; au premier succès efface
        ``egress_socks_pending``, sinon log d'avertissement à l'expiration
        (LOT F prend le relais). Sur Docker Desktop Windows le listener
        SOCKS5 loopback peut refuser alors que le proxy HTTP du même tunnel
        route : les deux chemins comptent comme egress vivant."""
        rt = get_runtime()
        asyncio = rt.asyncio
        logger = rt.logger
        time = rt.time
        try:
            prev = getattr(self, "_socks_catchup_task", None)
            if prev is not None and not prev.done():
                return
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            budget = float(getattr(self, "_socks_catchup_s", 90.0))

            async def _catch() -> None:
                deadline = time.monotonic() + max(10.0, budget)
                while time.monotonic() < deadline:
                    try:
                        socks_ok = await asyncio.wait_for(
                            self._egress_route_ok(), timeout=max(0.01, deadline - time.monotonic())
                        )
                    except Exception:
                        socks_ok = False
                    if socks_ok:
                        self._egress_socks_pending = False
                        logger.info("[vpn] socks catch-up OK — egress revenu (SOCKS5 ou proxy HTTP)")
                        return
                    await asyncio.sleep(max(0.0, min(5.0, deadline - time.monotonic())))
                logger.warning("[vpn] socks catch-up expiré — egress toujours KO sur SOCKS5 et HTTP (tunnel UP, voir "
                "egress_state)")

            self._socks_catchup_task = loop.create_task(_catch())
        except Exception:
            pass

    async def _wait_healthy(self, timeout: float = 120.0) -> str | None:
        """Wait until the container runs AND the tunnel answers.

        [graceful-aurora LOT B] tolérant : le signal primaire est le TUNNEL
        (running + control-server running + publicip control) — le SOCKS5
        n'est plus bloquant (flag ``egress_socks_pending`` + catch-up de
        fond). ``wait_healthy_require_socks: true`` exige un succès
        sur SOCKS5, sans repli vers le plan de contrôle.

        Returns the container's StartedAt on success — callers bind their
        AUTH_FAILED scan to it, so a pre-restart AUTH_FAILED still in the
        logs cannot flip state (docker logs span container restarts, [15]).
        Returns None on failure/timeout.
        [P3 perf] backoff exponentiel poll×1.5 plafonné à 2 s : un gluetun
        met typiquement 5-30 s à devenir sain ; sonder docker+IP toutes les
        500 ms pendant toute la fenêtre n'accélère rien et multiplie les
        subprocess ×4 stations. L'IP-sweep ne tourne déjà qu'une fois le
        conteneur ``running`` (court-circuit du and).
        """
        rt = get_runtime()
        asyncio = rt.asyncio
        logger = rt.logger
        time = rt.time
        require_socks = bool(getattr(self, "_wait_healthy_require_socks", False))
        deadline = time.monotonic() + timeout
        empty_inspects = 0
        delay = max(0.1, float(self._wait_healthy_poll))
        while time.monotonic() < deadline:
            info = await self._docker_inspect()
            if info.get("running"):
                if require_socks:
                    if await self._egress_route_ok():
                        try:
                            self._egress_socks_pending = False
                        except Exception:
                            pass
                        return info.get("started_at", "")
                elif await self._tunnel_up_via_control():
                    try:
                        socks_ok = await self._egress_route_ok()
                    except Exception:
                        socks_ok = None
                    if socks_ok:
                        try:
                            self._egress_socks_pending = False
                        except Exception:
                            pass
                    else:
                        try:
                            self._egress_socks_pending = True
                            if not getattr(self, "_degraded_reason", None):
                                self._degraded_reason = "socks-down"
                        except Exception:
                            pass
                        self._launch_socks_catchup()
                    return info.get("started_at", "")
                elif await self._egress_route_ok():
                    # Sans plan de contrôle utilisable, exiger un chemin egress
                    # réel (SOCKS5 d'abord, proxy HTTP du même tunnel en repli).
                    try:
                        self._egress_socks_pending = False
                    except Exception:
                        pass
                    return info.get("started_at", "")
            # Fail fast: AUTH_FAILED (rejected credentials) and TLS negotiation
            # failures (dead server) never recover on their own — do not sit
            # out the timeout, report immediately (TLS fails in ~20 s).
            # [plan v10 §14.3.14] inspect VIDE (glitch CLI docker, daemon busy)
            # = transitoire : 3 tolérés avant de déclarer mort — l'ancien code
            # tuait la rotation sur un simple inspect raté.
            if not info:
                empty_inspects += 1
                if empty_inspects >= 3:
                    break
                await asyncio.sleep(self._wait_healthy_poll)
                continue
            empty_inspects = 0
            if (
                not info.get("running")
                or await self._check_auth_failed(info.get("started_at", ""))
                or await self._check_server_issue(info.get("started_at", ""))
            ):
                return None
            await asyncio.sleep(delay)
            delay = min(2.0, delay * 1.5)  # [P3 perf] backoff exponentiel
        # [graceful-aurora LOT B] retry tardif : le tunnel qui répond JUSTE
        # après le timeout (cas S1 : running + IP valide ~130 s) ne doit plus
        # coller ``RuntimeError("gluetun non sain après redémarrage")``.
        # Une seule rallonge, sondage control-server seul toutes les 2 s.
        try:
            late_retry = float(getattr(self, "_wait_healthy_late_retry_s", 30.0))
        except Exception:
            late_retry = 30.0
        if not require_socks and late_retry > 0:
            late_deadline = time.monotonic() + late_retry
            while time.monotonic() < late_deadline:
                try:
                    info = await self._docker_inspect()
                except Exception:
                    info = {}
                try:
                    if info.get("running") and await self._tunnel_up_via_control():
                        logger.warning("[vpn] late_healthy_recovered — tunnel UP après timeout, RuntimeError effacé")
                        try:
                            self._last_rotation_error = None
                        except Exception:
                            pass
                        try:
                            socks_ok = await self._egress_route_ok()
                        except Exception:
                            socks_ok = None
                        try:
                            self._egress_socks_pending = not bool(socks_ok)
                            if socks_ok:
                                if getattr(self, "_degraded_reason", None) == "socks-down":
                                    self._degraded_reason = None
                            elif not getattr(self, "_degraded_reason", None):
                                self._degraded_reason = "socks-down"
                        except Exception:
                            pass
                        if not socks_ok:
                            self._launch_socks_catchup()
                        return info.get("started_at", "")
                except Exception:
                    pass
                await asyncio.sleep(2.0)
        return None
