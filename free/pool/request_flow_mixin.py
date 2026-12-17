"""[025 T028] Cycle de vie des requêtes free du pool.

on_request, switch_ip, suivi des événements upstream (429/timeout/auth), demande de réparation, on_quota_exhausted,
on_disconnect_retry, notifications de panne et callback d'épuisement.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from free.pool import Socks5Endpoint
    from vpn.manager import VPNManager

from free.pool._runtime import get_runtime


class RequestFlowMixin:
    """Cycle de vie des requêtes free du pool"""

    async def on_request(
        self,
        forced_pool=None,
        excluded=None,
        model: str | None = None,
        conversation_key: str | None = None,
    ) -> tuple[str | None, VPNManager | Socks5Endpoint | None]:
        """Called before each free model request.

        Returns ``(proxy_url, station)`` — the SOCKS5 URL of the best
        station and that station itself (opencode.py keys the (model, IP)
        cooldown on the station's IP and marks THAT station on 429).
        ``(None, None)`` when disabled or no tunnel — caller falls back to
        direct/paid as before.

        ``excluded`` ([2026-10-29]) : stations dont la clé (modèle, IP) est
        déjà en cooldown trial-exhausted. Le pool ne connaît pas les modèles ;
        l'appelant lui passe l'ensemble pour ne pas re-striker une IP morte
        alors qu'une station fraîche existe. ``None`` = comportement historique.

        Dual-clutch: never wait for a rotation. If the best station is
        approaching quota and another station is usable, switch to the
        other station IMMEDIATELY and let the departed station rotate in
        the background.
        """
        rt = get_runtime()
        _station_is_up = rt._station_is_up
        _yaml_get = rt._yaml_get
        asyncio = rt.asyncio
        logger = rt.logger
        time = rt.time
        if not self.enabled:
            return None, None

        if not model:
            # Éviter de re-striker une IP dont le bucket journalier est épuisé
            # même quand l'appelant n'a pas fourni le modèle (retry, hedge).
            model = getattr(self, "_last_model", None)

        await self.ensure_connected()

        if self._vpn.proxy_mode in ("socks5", "auto_egress"):
            # [P0 2026-11-14] In `vpn` mode the WARP endpoints are not the
            # egress: scanning and rotating them on every request only spammed
            # `[warp-rotate] on_request` and added network churn.
            try:
                # [P1 2026-11-20] T130 — pas de log par requête : 23 598
                # lignes `[warp-rotate]` mesurées dans le debug.log. On ne
                # journalise qu'au CHANGEMENT d'état, en DEBUG.
                _wr_state = (
                    bool(getattr(self._vpn, "enabled", False)),
                    str(getattr(self._vpn, "proxy_mode", "") or ""),
                )
                if getattr(self, "_warp_on_request_state", None) != _wr_state:
                    self._warp_on_request_state = _wr_state
                    logger.debug(
                        "[warp-rotate] on_request enabled=%s mode=%s (changement d'état)",
                        _wr_state[0],
                        _wr_state[1],
                    )
                self.rotate_exhausted_managed()
            except Exception:
                pass

        # Backward-compatible launch wrappers: tests/doubles historically
        # expose _launch_rotation(station)/_kick_connect(station) only.
        def _rot(_st):
            if forced_pool is None:
                return self._launch_rotation(_st)
            return self._launch_rotation(_st, forced_pool=forced_pool)

        def _kick(_st):
            if forced_pool is None:
                return self._kick_connect(_st)
            return self._kick_connect(_st, forced_pool=forced_pool)

        self._total_free_requests += 1
        if model:
            self._last_model = str(model)

        runtime_mode = self._vpn.proxy_mode
        mode = runtime_mode
        preferred_socks: str | None = None
        order = [
            str(p or "").strip().lower()
            for p in (getattr(self, "_egress_providers", None) or [])
            if str(p or "").strip()
        ]
        if runtime_mode in ("vpn", "auto_egress") and order:
            available = self._available_egress_providers(excluded, model=model)
            chosen = self._select_egress_provider(available)
            logger.debug(
                "[free-ip] on_request runtime=%s order=%s available=%s chosen=%s",
                runtime_mode,
                order,
                available,
                chosen,
            )
            if chosen == "nordvpn":
                mode = "vpn"
                preferred_socks = None
            elif chosen in ("warp", "proxies"):
                mode = "socks5"
                preferred_socks = chosen
            elif chosen == "direct":
                mode = "direct"
        if mode == "direct":
            # [proxy_mode] all free traffic goes direct (residential IP) —
            # uniform with muse-spark: no tunnel attempt. Debug-level to
            # avoid per-request spam.
            logger.debug("[free-ip] proxy_mode=direct → free served direct (no tunnel pick)")
        if mode == "socks5":
            # [Axe 3.1] Static SOCKS5 list — NO docker.
            # [2026-11-06] Affinité par conversation ; le round-robin des
            # nouvelles conversations n'est actif que si la GUI le demande
            # (`_socks5_spread_enabled` : toggle SOCKS5 + free_parallel/routing).
            ep = self._socks5_pick_for(
                preferred_socks,
                excluded=excluded,
                conversation_key=conversation_key,
                model=model,
            )
            if ep is not None:
                return await self._serve_socks5(ep, model)
            # Try the other SOCKS5 provider before falling back to NordVPN:
            # a refused Docker provider must not shadow a healthy WARP fleet.
            for _alt in ("warp", "proxies"):
                if _alt == preferred_socks or _alt not in order:
                    continue
                _alt_ep = self._socks5_pick_for(
                    _alt,
                    excluded=excluded,
                    conversation_key=conversation_key,
                    model=model,
                )
                if _alt_ep is not None:
                    logger.info("[free-ip] SOCKS5 fallback provider %s", _alt)
                    return await self._serve_socks5(_alt_ep, model)
            if runtime_mode in ("vpn", "auto_egress") and order:
                # Auto-Egress : le provider SOCKS5 prioritaire n'a rien donné
                # → on retombe sur le provider suivant (NordVPN).
                mode = runtime_mode
            else:
                return None, None

        if (
            mode in ("vpn", "auto_egress")
            and self._socks5_fallback_enabled
            and forced_pool is None
            and self.usable_station_count_excluding(excluded, model=model) == 0
        ):
            ep = self._socks5_fallback_next(excluded)
            if ep is not None:
                if not ep.egress_ip:
                    try:
                        await asyncio.to_thread(ep.refresh_egress, 6.0)
                    except Exception:
                        pass
                logger.info(
                    "[free-ip] no usable docker station - SOCKS5 fallback %s", ep.pid
                )
                self._socks5_current = ep
                return ep.socks5_url, ep

        if (
            mode in ("vpn", "auto_egress")
            and self._https_fallback_enabled
            and forced_pool is None
            and self.usable_station_count_excluding(excluded, model=model) == 0
        ):
            ep = self._https_next(excluded)
            if ep is not None:
                if not ep.egress_ip:
                    try:
                        await asyncio.to_thread(ep.refresh_egress, 6.0)
                    except Exception:
                        pass
                logger.info("[free-ip] no usable docker station — HTTPS fallback %s", ep.pid)
                self._socks5_current = ep
                return ep.socks5_url, ep

        if mode in ("vpn", "auto_egress"):
            # [v6 P1-4] pick+increment race — lock <50µs, pas sur ensure_connected
            async with self._pool_pick_lock:
                if excluded:
                    station = self._best_station_excluding_many(excluded, forced_pool, model=model)
                    if station is None:
                        # [2026-10-29] Toutes les stations sont trial-dead :
                        # on retente l'une d'elles plutôt que de rendre None.
                        # Un 429 amont réel déclenche la rotation de cette
                        # station ; None produisait un 502 vide sans rotation.
                        station = self._best_station(forced_pool, model=model)
                else:
                    station = self._best_station(forced_pool, model=model)
            if station is None and forced_pool is not None:
                for st in self._stations:
                    if not _station_is_up(st):
                        continue
                    try:
                        # [P3.2] bail court — 2s au lieu de 10s, au-delà on sert direct/paid et le pin finit en
                        # background si possible
                        _geo_timeout = float(_yaml_get("geo", "pin_inline_timeout_s", 2) or 2)
                        ok = await st.ensure_geo_egress(forced_pool, timeout=_geo_timeout)
                        if ok:
                            station = (
                                self._best_station_excluding_many(excluded, forced_pool, model=model)
                                if excluded
                                else self._best_station(forced_pool, model=model)
                            )
                            if station is None and excluded:
                                station = self._best_station(forced_pool, model=model)
                            if station is not None:
                                self._active_station = station
                                per = self._per_station(station)
                                per["last_quota_per_ip"] = station._quota_per_ip
                                # [plan v10 §14.3.10] la branche geo incrémentait
                                # request_count SANS jamais consulter le seuil :
                                # une station au seuil servait indéfiniment sous
                                # geo-pool. Même logique que le chemin normal.
                                per["request_count"] += 1
                                self._note_model_request(model, station)
                                self._dirty_state = True
                                self._plan_proactive_rotation(model, station)
                                if per["request_count"] >= self._rotation_threshold(station, model):
                                    logger.info(
                                        "[free-ip] st%d geo-branch over quota threshold (%d/%d) — rotation kick",
                                        station._station,
                                        per["request_count"],
                                        station._quota_per_ip,
                                    )
                                    if self._rotation_threshold(station, model) <= 1:
                                        _kick(station)
                                    else:
                                        _rot(station)
                                station.note_free_request()
                                ip = station.current_ip or "unknown"
                                if ip not in per["ip_stats"]:
                                    per["ip_stats"][ip] = {
                                        "requests": 0,
                                        "start": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                        "server": station.current_server.get("name", "?")
                                        if station.current_server
                                        else "?",
                                    }
                                per["ip_stats"][ip]["requests"] += 1
                                return station.socks5_url, station
                            break
                    except Exception:
                        continue
                # [fiabilisation 05/09] refus geo explicite : quelles stations
                # existent et pourquoi aucune ne passe (évite le « 1 routable »
                # incompréhensible côté client — voir usability_report).
                try:
                    _states = ",".join(
                        f"{getattr(s, '_station', '?')}:{getattr(s, 'status', '?')}" for s in self._stations
                    )
                    logger.warning(
                        "[free-ip] geo-mismatch forced_pool=%s stations=[%s] — aucune station compatible",
                        sorted(forced_pool) if forced_pool else None,
                        _states,
                    )
                except Exception:
                    pass
                return None, None
            if station is None:
                return None, None
            self._active_station = station
            per = self._per_station(station)
            # Hot-reload guard (CRITIC(11)): when quota_per_ip changed via
            # config, the counter refers to the OLD quota — reset lazily so
            # the new quota applies from the next request on.
            if per["last_quota_per_ip"] is not None and per["last_quota_per_ip"] != station._quota_per_ip:
                logger.info(
                    "[free-ip] quota_per_ip changed %s → %s — resetting request counter",
                    per["last_quota_per_ip"],
                    station._quota_per_ip,
                )
                per["request_count"] = 0
            per["last_quota_per_ip"] = station._quota_per_ip

            # Approaching quota (C3 threshold — station 2 crosses first):
            # switch to the other station NOW (rotation of the departed one
            # runs in the background — zero wait, zero paid fallback). When
            # no other station is usable, keep serving on this one and
            # rotate it in the background — the request path never blocks
            # on a docker rotation (C6).
            if per["request_count"] >= self._rotation_threshold(station, model):
                _dual_excl = set(excluded or ()) | {station}
                other = self._best_station_excluding_many(_dual_excl, forced_pool, model=model)
                if other is None:
                    other = self._best_station_excluding(station, forced_pool, model=model)
                if other is not None:
                    logger.info(
                        "[free-ip] station %d approaching quota (%d/%d) — "
                        "dual-clutch switch to station %d, rotating in background",
                        station._station,
                        per["request_count"],
                        station._quota_per_ip,
                        other._station,
                    )
                    # [Revue 19/08] Degenerate threshold (= 1, quota headroom
                    # collapsed — the floor in _rotation_threshold): every
                    # request crosses it, so an UNTHROTTLED _launch_rotation
                    # would re-queue a rotation per request (churn, docker
                    # hot-loop). The throttled kick (last_connect_attempt /
                    # _connect_retry_interval) paces rotation attempts; the
                    # request still passes to `other` with zero wait.
                    if self._rotation_threshold(station, model) <= 1:
                        _queued = _kick(station)
                    else:
                        _queued = _rot(station)
                    if self._is_spare(other):
                        self._spare_promoted = True
                    # [P0 2026-11-20] Marquer `_draining` seulement si une
                    # rotation a été enfilée — sinon la station resterait
                    # exclue de la sélection à vie. Seul un `False` explicite
                    # empêche le marquage.
                    if _queued is not False:
                        self._draining_stations.add(int(station._station))
                    station = other
                    self._active_station = station
                    per = self._per_station(station)
                    per["last_quota_per_ip"] = station._quota_per_ip
                else:
                    # [17/08] No other station usable and THIS one is over
                    # threshold. Serving its current IP would be a burned IP —
                    # the free request would 429 → paid on every request while
                    # the rotation crawls. Kick the rotation and WAIT for it
                    # (bounded by rotation_wait_timeout): serve the fresh IP
                    # if it lands (switch_ip resets the counter), else return
                    # (None, None) → paid now, never a guaranteed 429.
                    logger.info(
                        "[free-ip] station %d at threshold (%d/%d), "
                        "waiting ≤%.0fs for rotation (no other station usable)",
                        station._station,
                        per["request_count"],
                        station._quota_per_ip,
                        self._rotation_wait_timeout,
                    )
                    _kick(station)
                    # [P3.1-B] hedge opt-in — après paid_hedge_after_ms sans IP fraîche, rendre paid early
                    # [PLAN-corrections-429 G2] strict_free : ZÉRO jambe paid —
                    # paid early refusé (le caller _try_free_model_first refuse
                    # en local via FreeQuotaExhausted).
                    if getattr(self, "_strict_free", False):
                        return None, None
                    if getattr(self, "_paid_hedge_after_ms", 0) and self._paid_hedge_after_ms > 0:
                        try:
                            ok = await asyncio.wait_for(
                                self._await_rotation(station), timeout=self._paid_hedge_after_ms / 1000.0
                            )
                        except TimeoutError:
                            return None, None
                        if not ok:
                            return None, None
                    else:
                        if not await self._await_rotation(station):
                            return None, None
                    # Keep the station that just landed the fresh IP —
                    # switch_ip reset its counter, so this request counts
                    # as the first on the new (model, IP) cooldown key.
                    self._active_station = station
                    per = self._per_station(station)
                    per["last_quota_per_ip"] = station._quota_per_ip

            # Only count requests that actually went through the tunnel —
            # when the VPN is down, requests go direct on a residential IP
            # and must not advance the rotation counter ([5]).
            # [v6 P1-4] increment sous lock (évite sur-quota 429)
            async with self._pool_pick_lock:
                per["request_count"] += 1
            self._note_model_request(model, station)
            self._dirty_state = True
            self._plan_proactive_rotation(model, station)
            # [roadmap] Rotation proactive pilotée par le score mesuré :
            # seulement après N scores bas consécutifs, et en arrière-plan.
            try:
                _sel = getattr(self, "selector", None)
                if _sel is not None and _sel.enabled and _sel.should_rotate(station):
                    # [audit 2026-10-30] Quality-driven rotation must obey the
                    # same anti-flap/maintenance guards as latency rotation.
                    _blocked = False
                    _eng = getattr(self, "latency_engine", None)
                    if _eng is not None:
                        try:
                            if getattr(_eng, "paused", False):
                                _blocked = True
                            if time.monotonic() < float(getattr(_eng, "_global_paused_until", 0.0) or 0.0):
                                _blocked = True
                            if not _blocked and getattr(_eng.cfg, "enabled", False):
                                _ok, _why = _eng.can_soft_rotate(
                                    int(station._station), len(self._stations)
                                )
                                _blocked = not _ok
                        except Exception:
                            pass
                    if _blocked or self._fleet_slow_lane():
                        # Upstream globalement lent / maintenance : tourner ne
                        # répare rien et consommerait une IP.
                        try:
                            station._quality_low_count = 0
                        except Exception:
                            pass
                    else:
                        self._launch_rotation(
                            station,
                            forced_pool=getattr(station, "_geo_forced_pool", None),
                        )
            except Exception:
                pass
            # Track activity for opportune update timing
            station.note_free_request()
            # Track stats for the current station IP
            # [audit-2026-10-24 Phase2] borne anti-fuite : 200 IPs/station max,
            # éviction oldest-first (avant : croissance illimitée 24/7).
            ip = station.current_ip or "unknown"
            _ip_stats = per["ip_stats"]
            if ip not in _ip_stats:
                if len(_ip_stats) >= 200:
                    try:
                        _oldest = next(iter(_ip_stats))
                        _ip_stats.pop(_oldest, None)
                    except Exception:
                        pass
                _ip_stats[ip] = {
                    "requests": 0,
                    "start": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "server": station.current_server.get("name", "?") if station.current_server else "?",
                }
            _ip_stats[ip]["requests"] += 1

            return station.socks5_url, station

        return None, None

    async def switch_ip(self, station: VPNManager | Socks5Endpoint | None = None) -> str:
        """Switch the given station (default: the active/last used one) to
        a fresh VPN IP — honest single attempt (CRITIC(5)).

        The retry/backoff logic lives in ``VPNManager.connect_next`` (3
        attempts + exponential backoff + fail-fast cooldown after a total
        failure). A wrap-retry loop here would either duplicate that work or
        immediately hit the cooldown — so this is ONE call that either
        returns the new IP or raises ``RotationFailed``.

        Raises:
            RotationFailed: rotation failed or was gated (circuit breaker
                open, fail-fast cooldown, tunnel down). Never a silent
                success.
        """
        rt = get_runtime()
        RotationFailed = rt.RotationFailed
        Socks5Endpoint = rt.Socks5Endpoint
        asyncio = rt.asyncio
        logger = rt.logger
        time = rt.time
        station = station or self._active_station or self._vpn
        if isinstance(station, Socks5Endpoint):
            # [Axe 3.1] Static proxies have no docker rotation — nothing to
            # switch. A stray call is a programming error, fail loudly.
            raise RotationFailed(f"proxy socks5 {station.pid} n'a pas de rotation docker")
        if station is None:  # pragma: no cover — self._vpn toujours posé
            raise RotationFailed("switch_ip sans station")
        # [2026-11-01] A Compose-pinned station must never go through the
        # manager's rotation path: restarting the same hostname returns the
        # same egress (three attempts × ~20 s, then error) and can leave the
        # station unusable. Fresh IPs are the fresh-chain's job (Compose
        # hostname rebind), not a manager restart.
        if getattr(station, "_pinned_hostname", None):
            raise RotationFailed(
                f"station {getattr(station, '_station', '?')} pinned to "
                f"{station._pinned_hostname} — rotation owned by the fresh-IP chain"
            )
        new_ip = await station.connect_next()
        if not new_ip:
            # Defensive: connect_next is typed to return str now, but a
            # None would silently reset counters below — fail loudly instead.
            raise RotationFailed("connect_next n'a retourné aucune IP")
        # [audit-rotation] Ligne d'arrivée (jointure avec la ligne QUOTA de
        # on_quota_exhausted par n° de station) : old → new.
        try:
            logger.info(
                "[free-ip] ROTATED station %s %s → %s",
                getattr(station, "_station", "?"),
                getattr(station, "current_ip", "?"),
                new_ip,
            )
        except Exception:
            pass
        per = self._per_station(station)
        per["request_count"] = 0
        try:
            station._quality_low_count = 0
            station._server_load = None
        except Exception:
            pass
        # [PLAN-corrections-429 G4] IP fraîche = nouveau bucket → reset
        # du compteur cascade (les 429 précédents portaient sur l'ancien).
        per["consec_429"] = 0
        per["consec_429_ips"] = []
        per["session_start"] = time.monotonic()
        # [review F1b] the rotation anchor: notify_connection_failure diffs
        # station.current_ip against this to detect a MANAGER repair (re-pin
        # with no pool rotation involved) and absorb its late-signal tail.
        per["last_confirmed_ip"] = new_ip
        # [virgin-client 2026-10-24] IP neuve = client vierge : nouvelle
        # installation (version/UA/ses_/project) SANS toucher au tunnel.
        # Une IP recyclée qui rechargeait son ancienne identité héritait
        # d'un bucket peut-être épuisé — désormais chaque IP fraîche part
        # avec un client neuf (zéro AUTH NordVPN, zéro requête amont).
        # Best-effort, jamais de raise (la rotation a déjà réussi).
        try:
            from free.identities import get_vault as _get_identity_vault

            _vv = _get_identity_vault()
            if _vv is not None and hasattr(_vv, "rotate_installation"):
                _new_face = _vv.rotate_installation(new_ip)
                try:
                    logger.info(
                        "[free-ip] station %s virgin client for %s (%s/%s gen %s)",
                        getattr(station, "_station", "?"),
                        new_ip,
                        (_new_face or {}).get("version"),
                        (_new_face or {}).get("client"),
                        (_new_face or {}).get("generation"),
                    )
                except Exception:
                    pass
        except Exception:
            pass
        # [plan v10 §3.6.5 Lot 3] warm-up post-rotation : reset consecutive_slow
        # du superviseur + note rotation au moteur (anti-flap/global_degraded).
        try:
            eng = getattr(self, "latency_engine", None)
            if eng is not None:
                eng._note_rotation(int(station._station))
                try:
                    eng.on_rotation_done(int(station._station), str(new_ip))
                except Exception:
                    pass
            import shared_state as _ss

            for sup in getattr(_ss, "station_supervisors", None) or []:
                if sup.station == station._station:
                    sup.on_ip_finalized(new_ip)
                    break
        except Exception:
            pass
        # [audit-2026-10-24 Phase0] swap-and-close curl pools post-rotation :
        # l'ancien wrapper opencode._flush_curl_pools_for_proxy n'était jamais
        # appelé → +1-3s systématique 1er POST post-rotation. Callback injecté
        # par l'hôte (pas d'import cycle), fail-soft.
        try:
            _flush_cb = getattr(self, "_post_rotation_flush_cb", None)
            if callable(_flush_cb):
                try:
                    _proxy_url = getattr(station, "http_proxy_url", None)
                    if callable(_proxy_url):
                        _proxy_url = _proxy_url()
                    elif _proxy_url is None:
                        _proxy_url = getattr(station, "_proxy_url", None)
                    _flush_cb(_proxy_url)
                except Exception:
                    pass
        except Exception:
            pass
        try:
            self.save_pool_state(force=True)
        except Exception:
            pass
        # [roadmap] Pré-chauffage de la nouvelle IP : un GET statique évite
        # de payer le handshake à la première requête d'inférence.
        try:
            warm = getattr(self, "_post_rotation_prewarm_cb", None)
            if callable(warm):
                asyncio.create_task(warm())
        except Exception:
            pass
        return new_ip

    # ── [phase 1] Événement amont (429 corrélés) ────────────────

    def _upstream_event_active(self) -> bool:
        """True pendant un événement amont déclaré (gel des rotations 429)."""
        rt = get_runtime()
        time = rt.time
        try:
            return time.monotonic() < float(getattr(self, "_upstream_event_until", 0.0))
        except Exception:
            return False

    def _upstream_event_remaining_s(self) -> int:
        rt = get_runtime()
        time = rt.time
        try:
            rem = float(getattr(self, "_upstream_event_until", 0.0)) - time.monotonic()
            return max(0, int(rem))
        except Exception:
            return 0

    def _note_upstream_429(self, station) -> bool:
        """Enregistre un 429 (station, IP). Retourne True si l'enregistrement
        DÉCLARE un événement amont (seuil de paires distinctes atteint).

        Seules des paires (station, IP) DISTINCTES comptent : 3× 429 sur le
        même bucket = quota per-IP réel (rotation légitime), pas un
        événement. Fenêtre glissante, mémoire seule."""
        return self._note_upstream(station, "429")

    def _note_upstream_timeout(self, station) -> bool:
        """[fiab 09/09 phase 2] Enregistre un timeout/disconnect (station,
        IP) dans le même log corrélé que les 429 : N timeouts sur des
        couples distincts / fenêtre = cause commune (réseau/NordVPN),
        pas N tunnels morts isolés → gel des rotations."""
        return self._note_upstream(station, "timeout")

    def _note_upstream_auth(self, station) -> bool:
        """[fiab 09/09 phase 2] Enregistre un refus AUTH (station, IP) dans
        le même log corrélé : N AUTH_FAILED sur des couples distincts /
        fenêtre = throttle/limite sessions côté NordVPN (storm auto-infligé
        ou limite de compte), rotationner brûlerait des IP neuves + des
        handshakes AUTH pour rien → gel des rotations."""
        return self._note_upstream(station, "auth")

    def _note_upstream(self, station, kind: str = "429") -> bool:
        """[fiab 09/09 phase 2] Cœur corrélé multi-causes : 429, timeouts et
        AUTH alimentent le MÊME log — une vague amont mixte (429 + timeouts
        + AUTH_FAILED) déclare comme une vague homogène. Seuls des couples
        (station, IP) DISTINCTS comptent, toutes causes confondues : des
        répétitions sur le même bucket = cause per-IP/station réelle
        (rotation légitime), pas un événement. Fenêtre glissante, mémoire
        seule. Entrées (now, sid, ip, kind) — les 3-tuples historiques
        (now, sid, ip) restent lisibles (compat phase 1)."""
        rt = get_runtime()
        logger = rt.logger
        time = rt.time
        try:
            now = time.monotonic()
            try:
                sid = int(getattr(station, "_station", -1))
            except Exception:
                sid = -1
            ip = str(getattr(station, "current_ip", "") or "") or "unknown"
            log = getattr(self, "_upstream_429_log", None)
            if log is None:
                return False
            try:
                win = float(getattr(self, "_upstream_event_window_s", 60.0))
            except Exception:
                win = 60.0
            try:
                thr = int(getattr(self, "_upstream_event_threshold", 3))
            except Exception:
                thr = 3
            log.append((now, sid, ip, kind))
            while log and now - log[0][0] > win:
                log.popleft()
            if len(log) > 64:
                for _ in range(len(log) - 64):
                    log.popleft()
            if self._upstream_event_active():
                return False  # déjà déclaré — pas de re-log
            # [fiab 09/09 phase 2] déclare sur couples DISTINCTS toutes
            # causes confondues, OU sur stations distinctes ≥ seuil quand
            # les IPs sont inconnues (doubles/timeouts précoces : ip="unknown"
            # identique partout — les sids distincts portent la corrélation).
            # Les 3-tuples phase 1 (now, sid, ip) restent lisibles : kind="429".
            try:
                kinds = {(e[3] if len(e) > 3 else "429") for e in log}
            except Exception:
                kinds = {"429"}
            distinct = set()
            try:
                for e in log:
                    distinct.add((e[1], e[2]))
            except Exception:
                pass
            try:
                distinct_sids = {e[1] for e in log}
            except Exception:
                distinct_sids = set()
            if len(distinct) >= max(2, thr) or len(distinct_sids) >= max(2, thr):
                try:
                    cool = float(getattr(self, "_upstream_event_cool_s", 180.0))
                except Exception:
                    cool = 180.0
                self._upstream_event_until = now + max(30.0, cool)
                try:
                    _kinds_str = "+".join(sorted(kinds))
                except Exception:
                    _kinds_str = "mixte"
                logger.warning(
                    "[free-ip] ÉVÉNEMENT AMONT : %d signaux (%s) sur %d couples (station,IP) distincts / %.0fs — "
                    "gel des rotations pendant %.0fs (refus honnête, pas de churn)",
                    len(log),
                    _kinds_str,
                    len(distinct),
                    win,
                    cool,
                )
                return True
            return False
        except Exception:
            return False

    def _request_repair(
        self,
        station: VPNManager,
        reason: str,
        *,
        model: str | None = None,
        ip: str | None = None,
        hostname: str | None = None,
    ) -> None:
        """Publish an explicit per-station repair need for the supervisor."""
        rt = get_runtime()
        logger = rt.logger
        try:
            queue = getattr(self, "_repair_queue_store", None)
            if queue is None:
                from free.repair_queue import RepairQueue

                queue = RepairQueue()
                self._repair_queue_store = queue
            queue.request(
                int(getattr(station, "_station", 0) or 0),
                reason,
                model=model or getattr(self, "_last_model", None),
                ip=ip or getattr(station, "current_ip", None),
                hostname=hostname
                or getattr(station, "_pinned_hostname", None)
                or getattr(station, "_current_host", None),
            )
        except Exception:
            logger.debug("[free-ip] repair request failed", exc_info=True)

    def on_quota_exhausted(
        self, station: VPNManager | Socks5Endpoint | None = None, forced_pool: set | None = None, quota: bool = True
    ):
        """Free quota exhausted (429): mark the station bad and rotate it
        in the background — the next request lands on the other station.

        [0]/[42] restored: a 429 is answered with an IP rotation, NOT just a
        paid fallback. Fire-and-forget and single-flight — concurrent 429s
        share ONE rotation per station (``_rotation_tasks``, and
        ``VPNManager.connect_next`` is itself single-flight on top). The
        calling request falls back to paid immediately; the next free
        attempt lands on the fresh IP.

        The cooldown is keyed per (model, IP) ([4]), so the rotation gives
        the model a FRESH cooldown key — the new IP is not blocked by the
        429 that triggered this rotation.

        Double embrayage: the 429 also marks this station bad for
        `bad_ttl` seconds, so requests switch to the other station
        instead of burning attempts on a (model, IP) key that is still
        cooling down. When the background rotation succeeds, the station
        becomes eligible again immediately (fresh IP = fresh key).

        C1 — never bad-mark the last standing station: the bad-mark is only
        set when ANOTHER station is usable right now. On a sole station
        (single-station mode, or the other one already down) the mark is
        SKIPPED — it would remove the only usable station and free traffic
        would fall back DIRECT on the residential IP (violates [0]: quota
        resets on IP change). The background rotation still runs; the
        (model, IP) cooldown gate keeps repeat free requests off the
        cooling IP meanwhile.

        Axe B: ``forced_pool`` is propagated to the background rotation so
        the rotated station stays within geo-allowed countries.

        [fix faux-429] ``quota=False`` : l'appelant a classé le 429 comme une
        erreur serveur TRANSITOIRE (ex. « Endpoint is unavailable » →
        overloaded_error), pas un quota per-IP. On saute la rotation (et le
        bad-mark) : l'IP neuve serait rejetée pareil, la rotation ne ferait
        que brûler des IP + des handshakes AUTH NordVPN (tempête de rotation).

        [fix quota-vs-breaker] Un VRAI quota per-IP (``quota=True``) n'alimente
        PAS le breaker corrélé : c'est une limite quotidienne propre à l'IP,
        pas une preuve de panne amont. L'alimenter faisait déclarer un
        « événement amont » après 3 stations épuisées et gelait TOUTES les
        rotations 180 s — donc un « quota exceeded » permanent alors que le
        pool avait des IP fraîches à essayer. Seul un 429 TRANSITOIRE
        (``quota=False``) alimente ``_note_upstream_429`` : lui seul signale
        un amont qui rejette indépendamment de l'IP.

        No-op when VPN is disabled or in direct mode.
        """
        rt = get_runtime()
        Socks5Endpoint = rt.Socks5Endpoint
        _fresh_chain_supervisor_alive = rt._fresh_chain_supervisor_alive
        _fresh_chain_supervisor_paused = rt._fresh_chain_supervisor_paused
        _supervisor_stalled = rt._supervisor_stalled
        cast = rt.cast
        logger = rt.logger
        from config.settings import normalize_429_action as _norm_429

        action = _norm_429(getattr(self, "_on_429_action", None))
        if not self._vpn.enabled:
            return
        if self._vpn.proxy_mode == "socks5":
            # [Axe 3.1] Static list, NO docker: bad-mark the current proxy
            # (C1-guarded) only for cooldown/both; rotate alone is no-op.
            ep = station if isinstance(station, Socks5Endpoint) else self._socks5_current
            if ep is None:
                return
            # [2026-11-06] WARP managé : le 429 doit recréer le conteneur même
            # si c'est la dernière station (le bad-mark C1, lui, peut être
            # sauté). Le rotateur est single-flight par label.
            if getattr(ep, "managed", False):
                try:
                    self._request_warp_rotation(ep, "rate_limit")
                except Exception:
                    pass
            if action in ("cooldown", "both"):
                if self._socks5_any_other(ep):
                    self._apply_bad_mark(ep, "rate_limit")
            return
        if self._vpn.proxy_mode != "vpn":
            return
        station = station or self._active_station or self._vpn
        # cast (PAS d'isinstance) : en mode vpn, station est un VPNManager —
        # la branche socks5 est sortie plus haut. Les doubles de test sont
        # duck-typés (ni VPNManager ni Socks5Endpoint) et DOIVENT passer ici
        # (régression 2026-09-07 : un garde isinstance retournait tôt et
        # tuait les rotations forcées des tests).
        station = cast("VPNManager", station)
        # A real quota 429 is a per-station repair need, even when the station
        # is pinned and even when another model's probe still has quota. The
        # supervisor reads this queue and owns the rebind.
        if quota:
            self._request_repair(station, "quota-429")
        # [phase 1] alimente le breaker corrélé (TOUS modes, pas seulement
        # failover) AVANT d'agir — un événement déclaré par CET appel gèle
        # la rotation ci-dessous (l'IP neuve 429erait aussi).
        # [fix quota-vs-breaker] UNIQUEMENT un 429 transitoire : un vrai
        # quota per-IP est une limite quotidienne de l'IP, pas un signal
        # d'amont. L'y inclure déclarait un événement après 3 stations
        # épuisées et gelait toutes les rotations 180 s (quota « permanent »).
        if not quota:
            try:
                self._note_upstream_429(station)
            except Exception:
                pass
        if action in ("cooldown", "both") and quota:
            if self.dual_station:
                if self._any_other_usable(station, model=getattr(self, "_last_model", None)):
                    self._apply_bad_mark(station, "rate_limit")
        if action in ("rotate", "both") and quota:
            if self._upstream_event_active():
                # Événement amont : l'IP neuve serait rejetée aussi — on ne
                # brûle ni IP ni AUTH NordVPN. Le cooldown ci-dessus suffit ;
                # la prochaine rotation partira à la fin de l'événement.
                # Vaut aussi pour la dernière-servable : aucune rotation
                # forcée pendant l'événement (elle continue de servir ; un
                # 429 isolé hors événement rotationne normalement).
                logger.info(
                    "[free-ip] station %s 429 pendant événement amont (%ds restants) — rotation gelée, cooldown seul",
                    getattr(station, "_station", "?"),
                    self._upstream_event_remaining_s(),
                )
            else:
                # [audit-rotation] Une ligne par rotation quota : station, IP
                # AVANT rotation, cause. L'IP APRÈS est loggée par switch_ip à
                # l'arrivée (join des deux lignes par n° de station).
                try:
                    logger.info(
                        "[free-ip] QUOTA station %s ip=%s cause=quota-429 action=%s — "
                        "rotation enfilée (autres stations intactes)",
                        getattr(station, "_station", "?"),
                        getattr(station, "current_ip", "?"),
                        action,
                    )
                except Exception:
                    pass
                # [2026-11-01] A Compose-pinned station must not self-rotate:
                # restarting the same server usually returns the same egress
                # (three failed attempts, ~20 s each, delayed client requests).
                # Fresh IPs are the job of `scripts/fresh_chain.py`, which
                # changes the hostname instead of restarting the same one.
                pinned = getattr(station, "_pinned_hostname", None)
                if pinned:
                    paused = _fresh_chain_supervisor_paused()
                    live_host = str(
                        getattr(station, "current_host", "") or ""
                    ).strip()
                    stale_pin = bool(live_host and pinned != live_host)
                    _stalled = False
                    try:
                        _stalled = bool(_supervisor_stalled(station))
                    except Exception:
                        _stalled = False
                    if _stalled:
                        stale_pin = True
                    if (
                        _fresh_chain_supervisor_alive()
                        and not paused
                        and not stale_pin
                    ):
                        logger.info(
                            "[free-ip] station %s pinned to %s — quota rotation skipped "
                            "(fresh-IP chain owns the rebind)",
                            getattr(station, "_station", "?"),
                            pinned,
                        )
                        return
                    # [2026-11-03] Nobody owns the rebind: the supervisor is
                    # dead, paused by the account-wide AUTH cooldown, or the
                    # pin no longer matches the live host. Leaving the pin
                    # keeps the station on an exhausted egress forever.
                    reason = (
                        "paused"
                        if paused
                        else ("stale pin" if stale_pin else "dead")
                    )
                    logger.warning(
                        "[free-ip] station %s pinned to %s but fresh-IP supervisor is "
                        "%s — escaping pin (pool takes over the rebind)",
                        getattr(station, "_station", "?"),
                        pinned,
                        reason,
                    )
                    self._launch_pin_escape(
                        station, f"quota-429, supervisor {reason}"
                    )
                    return
                self._launch_rotation(station, forced_pool=forced_pool)
        # [PLAN-corrections-429 G4] failover cascade : en routing=failover,
        # la sticky station reçoit TOUT le trafic — ≥3 429 consécutifs sur
        # des IPs DIFFÉRENTES = épuisement au niveau COMPTE (pas per-IP).
        # → callback compte-épuisé (opencode.py l'enregistre via
        # set_failover_exhausted_cb : cooldown "sentinelle" couvrant toutes
        # les stations pour ce modèle). Pas d'import opencode ici (cycle) :
        # le callback est poussé, jamais tiré. Succès/rotation fraîche =
        # reset (voir note_hedge_winner + switch_ip) ; même IP répétée =
        # compteur inchangé (même bucket).
        try:
            if (
                # [audit 2026-10-30] Only a REAL quota 429 may feed the
                # account-exhausted cascade. A transient 429 ("Endpoint is
                # unavailable") says nothing about the account and used to
                # impose a 120 s global cooldown on the wrong model.
                quota
                and not self._free_parallel_is_rr()
                and self._free_parallel_enabled
                and getattr(station, "_station", None) is not None
            ):
                per = self._per_station(station)
                ip = str(getattr(station, "current_ip", "") or "") or "unknown"
                ips = per.get("consec_429_ips") or []
                if ip not in ips:
                    ips.append(ip)
                    per["consec_429_ips"] = ips[-4:]
                    per["consec_429"] = int(per.get("consec_429") or 0) + 1
                if int(per.get("consec_429") or 0) >= 3:
                    per["consec_429"] = 0
                    per["consec_429_ips"] = []
                    cb = getattr(self, "_failover_exhausted_cb", None)
                    if callable(cb):
                        try:
                            cb(station)
                        except Exception:
                            pass
        except Exception:
            pass

    def set_failover_exhausted_cb(self, cb) -> None:
        """[PLAN-corrections-429 G4] Enregistre le callback "épuisement
        compte" appelé par on_quota_exhausted en cascade failover (≥3 429
        sur IPs distinctes). Poussé par opencode.py au boot (pas d'import
        inverse — cycle opencode↔pool interdit). ``None`` = désarme."""
        self._failover_exhausted_cb = cb if callable(cb) or cb is None else None

    async def on_disconnect_retry(
        self,
        failed: VPNManager | None = None,
        forced_pool=None,
        rate_limited: bool = False,
        excluded=None,
        model: str | None = None,
    ) -> tuple[str | None, VPNManager | Socks5Endpoint | None]:
        """Pick a DIFFERENT station for a retry after an upstream disconnect.

        The stream retry loop used to re-strike the SAME station/proxy that
        just died — under the per-IP quota model a dead IP is a guaranteed
        failure. It surfaced as a ✘ dashboard row ("Server disconnected
        without sending a response", 17/08 21:44). A retry is NOT a new
        request: no counter advance (the failed attempt already consumed its
        per-IP slot) — this is where it differs from `on_request`.

        ``rate_limited=True`` ([fix quota-vs-breaker]) means the previous
        free attempt ended in a 429 quota, not a dead tunnel. In that case
        the failure is NOT fed into the correlated upstream breaker
        (``_note_upstream_timeout``): a per-IP daily quota says nothing
        about upstream health, and feeding it made the breaker declare an
        event and freeze the very rotations this retry needs. The station
        is still bad-marked (cause ``rate_limit``) and rotated, and the
        retry still lands on another station.

        ``excluded`` ([2026-10-29]) : stations dont la clé (modèle, IP) est
        trial-exhausted. Elles sont évitées en plus de ``failed`` ; ``None``
        conserve le comportement historique.

        Mirrors `on_quota_exhausted`:
          * no-op when disabled or not in vpn mode → (None, None)
          * the failed station is bad-marked (C1 guard: only when ANOTHER
            station is usable, never the last standing one) and rotated in
            the background — a fresh IP for it, ready for the next request
          * the retry lands on ``_best_station_excluding(failed)`` — a
            different station = a different, likely-fresh (model, IP) key
          * ``failed=None`` (no station known, e.g. a direct fallback) →
            best station across the pool

        Returns ``(proxy_url, station)``; ``(None, None)`` when no other
        station is usable right now — the caller falls back to direct/paid
        instead of burning another attempt on a dead IP.
        """
        rt = get_runtime()
        Socks5Endpoint = rt.Socks5Endpoint
        logger = rt.logger
        if not self._vpn.enabled:
            return None, None
        model = model or getattr(self, "_last_model", None)
        if self._vpn.proxy_mode == "socks5":
            # [Axe 3.1] Static list, NO docker: bad-mark the failed proxy
            # (C1-guarded by _socks5_any_other) and pick the next one. No
            # _launch_rotation, no dual_station check.
            target = failed if isinstance(failed, Socks5Endpoint) else self._socks5_current
            if target is not None and self._socks5_any_other(target):
                self._apply_bad_mark(target, "rate_limit" if rate_limited else "timeout")
            # `st` couvre les deux modes (endpoint SOCKS5 OU manager VPN).
            _socks_excl = set(excluded or ())
            if target is not None:
                _socks_excl.add(target)
            st: VPNManager | Socks5Endpoint | None = (
                self._socks5_next(excluded=_socks_excl) if _socks_excl else self._socks5_next()
            )
            if st is None and excluded:
                st = self._socks5_next(excluded={target} if target is not None else None)
            if st is None:
                return None, None
            self._active_station = st
            # st est toujours un endpoint ici (les deux sources le sont) ;
            # l'isinstance satisfait mypy (narrowing vers Socks5Endpoint).
            if isinstance(st, Socks5Endpoint):
                self._socks5_current = st
            return st.socks5_url, st
        if self._vpn.proxy_mode != "vpn":
            return None, None
        await self.ensure_connected()
        if failed is not None:
            if self.dual_station:
                if self._any_other_usable(failed, model=getattr(self, "_last_model", None)):
                    self._apply_bad_mark(failed, "rate_limit" if rate_limited else "timeout")
            # [fiab 09/09 phase 2] alimente le breaker corrélé AVANT d'agir
            # (même règle que on_quota_exhausted : un événement déclaré par
            # CET appel gèle la rotation ci-dessous — l'IP neuve mourrait
            # aussi si la cause est commune). Mode vpn uniquement (la
            # branche socks5 est sortie plus haut).
            # [fix quota-vs-breaker] SAUF si le retry fait suite à un 429
            # quota : ce n'est pas un timeout tunnel, et l'alimenter gelait
            # les rotations nécessaires au renouvellement d'IP.
            if not rate_limited:
                try:
                    self._note_upstream_timeout(failed)
                except Exception:
                    pass
            # [plan-perf Lot 2] URGENT (-1) : ce retry sert une requête qui
            # attend déjà (budget rotation_wait_timeout) — il passe devant
            # les rotations de fond 429 en attente (pas de préemption des
            # rotations en vol, seulement l'ordre de la file).
            if self._upstream_event_active():
                # Événement amont : le bad-mark/ci-dessus suffit, la
                # requête retry atterrit ci-dessous sur une autre station ;
                # rotationner maintenant brûlerait une IP neuve + un AUTH.
                logger.info(
                    "[free-ip] station %s disconnect pendant événement amont (%ds restants) — "
                    "rotation gelée, cooldown seul",
                    getattr(failed, "_station", "?"),
                    self._upstream_event_remaining_s(),
                )
            else:
                self._launch_rotation(failed, forced_pool=forced_pool, priority=-1)
        _vpn_excl = set(excluded or ())
        if failed is not None:
            _vpn_excl.add(failed)
        st = (
            self._best_station_excluding_many(_vpn_excl, forced_pool, model=model)
            if _vpn_excl
            else self._best_station(forced_pool, model=model)
        )
        if st is None and failed is not None and excluded:
            # [2026-10-29] Toutes les autres stations sont trial-dead :
            # retenter l'une d'elles (pas la station qui vient d'échouer)
            # plutôt que rendre None — le 429 amont la fera tourner.
            st = self._best_station_excluding(failed, forced_pool, model=model)
        if st is None:
            return None, None
        self._active_station = st
        # [audit 2026-10-30] The retry lands on a DIFFERENT egress: that
        # station really sends an upstream request and must consume its own
        # quota slot. The old comment ("the failed attempt already consumed
        # its slot") was true only for the failed station, not for this one.
        try:
            per = self._per_station(st)
            async with self._pool_pick_lock:
                per["request_count"] = int(per.get("request_count", 0) or 0) + 1
            self._dirty_state = True
            st.note_free_request()
        except Exception:
            pass
        return st.socks5_url, st

    def _socks5_healthy_others(self, target) -> int:
        """Endpoints SOCKS5 enabled non bad-markés, hors ``target``."""
        rt = get_runtime()
        time = rt.time
        now = time.monotonic()
        count = 0
        for ep in self._socks5_enabled_eps():
            if ep is target:
                continue
            try:
                per = self._per_station(ep)
                bu = per.get("bad_until")
                if bu and now < float(bu) and not per.get("degraded_override"):
                    continue
            except Exception:
                pass
            count += 1
        return count

    def notify_connection_failure(self, station) -> None:
        """[plan 18/08 §1b] A real connection failure on ``station``'s tunnel
        (SOCKS5 dead — seen in the request path, invisible to the pool).

        [étage 0] bad-mark immediately → _station_usable refuses it → the
        next request switches to the other station instantly instead of
        re-striking a known-dead tunnel. C1 guard first: never bad-mark the
        last standing station (mono-station keeps serving; the request path
        adopts the 10 s connect timeout — am.21).

        [étage 1] the manager arms its egress watchdog and wakes it (~0-2 s)
        → the live tick probes and repairs. NO rotation kick here (am.7):
        a pool kick + the tick's fast-recover would race — the lock orders
        but does not cancel, and a queued rotation would pin a second time
        after the repair. The wake IS the repair.

        Late-signal guard (am.18): a request launched BEFORE a successful
        rotation may fail after it landed — its failure must not bad-mark a
        freshly rotated (healthy) station.
        """
        rt = get_runtime()
        Socks5Endpoint = rt.Socks5Endpoint
        logger = rt.logger
        time = rt.time
        if self._vpn.proxy_mode == "socks5":
            # [Axe 3.1] Static list, NO docker: bad-mark the failing proxy
            # (C1-guarded by _socks5_any_other) so the next request skips
            # it. ``station`` may be None (a direct fallback) — fall back to
            # the current endpoint; do NOT call _per_station(station) first
            # (it would crash on None). No egress watchdog (no docker).
            target = station if isinstance(station, Socks5Endpoint) else self._socks5_current
            if target is None:
                return
            # [fiab 2026-11-06] Garde corrélée dédiée SOCKS5 : N timeouts sur
            # des (station, IP) distincts = événement amont/réseau, pas N
            # proxies morts. Sans elle, une vague de lenteur bad-markait tous
            # les endpoints et le proxy tombait à 1-2 candidats. On ne touche
            # pas au log 429/rotation : la rotation quota reste libre.
            try:
                now = time.monotonic()
                log = self._socks5_timeout_log
                log.append(
                    (
                        now,
                        int(getattr(target, "_station", -1)),
                        str(getattr(target, "current_ip", "") or "unknown"),
                    )
                )
                win = float(getattr(self, "_socks5_timeout_window_s", 60.0) or 60.0)
                while log and now - log[0][0] > win:
                    log.popleft()
                distinct = {(sid, ip) for _t, sid, ip in log}
                threshold = max(2, int(getattr(self, "_socks5_timeout_threshold", 3) or 3))
                if len(distinct) >= threshold:
                    logger.info(
                        "[free-ip] socks5 %s timeout — %d couples distincts/%0.fs "
                        "(événement amont) : cooldown court par endpoint",
                        getattr(target, "pid", "?"),
                        len(distinct),
                        win,
                    )
                    # Pas de bad-mark de flotte, mais CE proxy ne doit pas être
                    # re-striké à chaque requête : cooldown court local.
                    try:
                        _per_ep = self._per_station(target)
                        _per_ep["bad_until"] = now + float(
                            getattr(self, "_socks5_timeout_cooldown_s", 120.0)
                            or 120.0
                        )
                    except Exception:
                        pass
                    return
            except Exception:
                pass
            # [fiab 2026-11-06] Plancher de redondance : ne jamais bad-mark
            # au point de laisser moins de 3 endpoints sains (ou n-1 si la
            # flotte est plus petite). Évite l'effondrement à 1-2 candidats
            # sous une vague de lenteur qui dépasse la fenêtre corrélée.
            try:
                _enabled = self._socks5_enabled_eps()
                _floor = min(3, max(1, len(_enabled) - 1))
                _healthy = self._socks5_healthy_others(target)
                if _healthy < _floor:
                    logger.info(
                        "[free-ip] socks5 %s timeout — plancher de redondance "
                        "(%d sains < %d) : pas de bad-mark",
                        getattr(target, "pid", "?"),
                        _healthy,
                        _floor,
                    )
                    return
            except Exception:
                pass
            if self._socks5_any_other(target):
                self._apply_bad_mark(target, "timeout")
            return
        per = self._per_station(station)
        _reanchored_at = per.pop("_ip_reanchored_at", None)
        if _reanchored_at is not None and time.monotonic() - _reanchored_at <= 5.0:
            # _per_station() just detected a manager repair re-pin. Refresh
            # the late-signal grace window so the repair tail is absorbed.
            per["session_start"] = time.monotonic()
        cur_ip = getattr(station, "current_ip", None)
        # [review F1b] the repair anchor. The manager's repair path re-pins a
        # FRESH IP without any pool rotation (session_start untouched) — a
        # late signal from a pre-repair request must not bad-mark the repaired
        # healthy tunnel. Two branches:
        #   (a) no baseline yet: record the current IP WITHOUT touching
        #       session_start — the FIRST genuine failure still bad-marks
        #       (étage 0 alive from day one, never silently absorbed by a
        #       baseline-establishing refresh);
        #   (b) baseline exists and the IP changed → a repair landed: refresh
        #       the anchor AND session_start so its late-signal tail is
        #       absorbed by the grace guard below.
        if per["last_confirmed_ip"] is None:
            if cur_ip is not None:
                per["last_confirmed_ip"] = cur_ip
        elif cur_ip != per["last_confirmed_ip"]:
            per["last_confirmed_ip"] = cur_ip
            per["session_start"] = time.monotonic()
        # [review F1a] the late-signal absorption window is the SHORT
        # `_late_signal_grace` (20 s), NOT the full bad_ttl (60 s): a signal
        # past the dial queue (connect timeout ~10-15 s + SOCKS5/TLS
        # handshake) + teardown recv is genuine — the dead freshly-rotated
        # tunnel is bad-marked NOW (étage 0) instead of being re-struck for a
        # full bad_ttl.
        if self._any_other_usable(station, model=getattr(self, "_last_model", None)) and (
            per["session_start"] is None or time.monotonic() - per["session_start"] >= self._late_signal_grace
        ):
            self._apply_bad_mark(station, "timeout")
            # [fiab 09/09 phase 2] feed genuine-only : le bad-mark étage 0
            # vient d'être appliqué (ni late-signal absorbé par la grâce
            # 20 s, ni refresh d'ancre repair) → le tunnel est vraiment
            # mort côté requête → signal timeout corrélé. Mode vpn
            # uniquement (la branche socks5 est sortie plus haut).
            try:
                self._note_upstream_timeout(station)
            except Exception:
                pass
        station.arm_egress_watchdog()
