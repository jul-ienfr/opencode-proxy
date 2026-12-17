"""[025 T028] Pays, géo-egress et hostname courant.

Listes de pays (rotation, périmètre, pool), geo egress, pin/unpin pays, hostname/distante courants et récupération rapide via control.
"""

from __future__ import annotations

from vpn._runtime import get_runtime


class VpnCountryMixin:
    """Pays, géo-egress et hostname courant"""

    def _countries_list(self) -> list[str]:
        """Ordered rotation list from config server_countries (normalized to
        gluetun's canonical names via _normalize_country — "United_Kingdom"
        → "United Kingdom", "Czechia" → "Czech Republic"), or [] when unset."""
        rt = get_runtime()
        _normalize_country = rt._normalize_country
        raw = getattr(self, "_server_countries", "") or ""
        if not isinstance(raw, str):
            raw = str(raw)
        names = [c.strip() for c in raw.split(",") if c.strip()]
        out = []
        for c in names:
            c = _normalize_country(c)
            if c and c not in out:
                out.append(c)
        return out

    def _local_next_country(self, previous: str | None) -> str | None:
        """Deterministic local fallback when the shared state / control
        server isn't available: walk the config list from the last pinned
        country. Never returns the same country twice in a row."""
        countries = self._countries_list()
        if not countries:
            return None
        self._country_index = self._country_index % len(countries)
        nxt = countries[self._country_index]
        if countries[self._country_index] == previous:
            self._country_index = (self._country_index + 1) % len(countries)
            nxt = countries[self._country_index]
        self._country_index = (self._country_index + 1) % len(countries)
        return nxt

    def _country_in_perimeter(self, country: str | None) -> bool:
        """[PC-11 — audit 2026-09-08] True si `country` ∈ server_countries.

        [T021] Une liste vide signifie « tous les pays » : le périmètre n’est
        plus une porte par défaut. Une allowlist GUI non vide reste
        appliquée.
        """
        rt = get_runtime()
        _normalize_country = rt._normalize_country
        try:
            if not country:
                return False
            countries = self._countries_list()
            if not countries:
                return True
            return _normalize_country(country) in countries
        except Exception:
            return False

    def _assigned_country(self) -> str | None:
        """[PC-11 — audit 2026-09-08] pays d'attache DÉTERMINISTE de la station.

        Quand len(server_countries) < station_count, ≥ 2 stations partagent
        un pays : le partage est explicite (station → pays par modulo,
        loggé `[countries]`) au lieu d'une collision implicite.
        """
        try:
            countries = self._countries_list()
            if not countries:
                return None
            return countries[(int(getattr(self, "_station", 1)) - 1) % len(countries)]
        except Exception:
            return None

    def _countries_list_for_pool(self, forced_pool: set | None = None) -> list:
        """Countries list filtered to forced_pool when provided (P3 geo).

        Axe B: also intersects with geo_strict_union() when GEO strict
        policies exist and forced_pool is not explicitly provided — ensures
        background rotations never pin outside strict-allowed countries.
        """
        base = self._countries_list()
        if forced_pool is not None:
            # forced_pool is already normalized via _normalize_country
            return [c for c in base if c in forced_pool]
        # Axe B: when no forced_pool but GEO strict policies exist, narrow
        # to the union of all strict-allowed countries
        try:
            from config.settings import geo_strict_union

            _gsu = geo_strict_union()
            if _gsu:
                return [c for c in base if c in _gsu]
        except Exception:
            pass
        return base

    _geo_coalesce: dict = {}  # class-level: frozenset(allowed) -> Future

    async def ensure_geo_egress(self, allowed: set, timeout: float = 8.0) -> bool:
        """P2/P3 geo: ensure egress country is in allowed (budget ≤ min(8s, ip_probe_budget)).

        Isolation: does NOT advance SharedRotationState cursor; pins via
        forced_pool on this station only (bail court). Coalescing via
        frozenset(allowed) — N concurrent same-allowed share 1 pin. Queue
        max 8 → caller gets 503. Histogram + breaker (pays,station).
        """
        rt = get_runtime()
        VPNManager = rt.VPNManager
        asyncio = rt.asyncio
        if not allowed:
            return False
        # [plan v10 §14.3.3] clé de coalescing AVEC la station : l'ancien
        # frozenset(allowed) seul faisait coalescer deux stations sur UN pin
        # exécuté par l'autre tunnel (résultat qui ne concerne pas sa propre
        # sortie géo). getattr défensif (instances de test via __new__).
        key = frozenset(allowed) | {f"__station_{getattr(self, '_station', 0)}"}
        # Coalescing: share in-flight pin for same allowed set
        existing = VPNManager._geo_coalesce.get(key)
        if existing is not None and not existing.done():
            try:
                return await asyncio.wait_for(existing, timeout=timeout + 1.0)
            except Exception:
                pass
        # Queue max guard
        if len(VPNManager._geo_coalesce) >= 8:
            raise RuntimeError("file d'attente geo pin saturée (503)")
        loop = asyncio.get_event_loop()
        fut = loop.create_future()
        VPNManager._geo_coalesce[key] = fut
        try:
            result = await self._ensure_geo_egress_inner(set(allowed), timeout)
            if not fut.done():
                fut.set_result(result)
            return result
        except Exception as e:
            if not fut.done():
                fut.set_exception(e)
            raise
        finally:
            VPNManager._geo_coalesce.pop(key, None)

    async def _ensure_geo_egress_inner(self, allowed: set, timeout: float) -> bool:
        rt = get_runtime()
        asyncio = rt.asyncio
        logger = rt.logger
        if self._current_country and self._current_country in allowed:
            try:
                budget = min(float(timeout), float(getattr(self, "_ip_probe_budget", 8.0) or 8.0))
            except Exception:
                budget = 2.0
            probe_ok = (
                await asyncio.wait_for(self._probe_tunnel_light(), timeout=min(2.0, budget))
                if hasattr(self, "_probe_tunnel_light")
                else True
            )  # type: ignore
            if probe_ok:
                return True
        candidates = set(self._countries_list()) & set(allowed)
        # Axe B: intersect with geo_strict_union() when GEO strict policies
        # exist — prevents pinning to countries outside all strict-allowed sets
        try:
            from config.settings import geo_strict_union

            _gsu = geo_strict_union()
            if _gsu:
                candidates &= _gsu
        except Exception:
            pass
        # [plan v10 §14.3.34] _host_blacklisted appliqué aux PAYS = no-op
        # dangereux : la blacklist ne contient que des HOSTNAMES NordVPN
        # (_record_auth_failure), jamais des noms de pays. Filtre retiré.
        if not candidates:
            return False
        try:
            budget = min(float(timeout), float(getattr(self, "_ip_probe_budget", 8.0) or 8.0))
        except Exception:
            budget = 8.0
        max_tries = min(len(candidates), 3)
        for _ in range(max_tries):
            pick = None
            for c in sorted(candidates):
                pick = c
                break
            if pick is None:
                pick = sorted(candidates)[0]
            try:
                ok = await asyncio.wait_for(
                    self._control_pin_country(pick, timeout=min(20, budget), catchup=min(25, budget)),
                    timeout=budget,
                )
                if ok:
                    self._current_country = pick
                    return True
            except TimeoutError:
                logger.debug("[vpn] ensure_geo_egress timeout for %s", pick)
                return False
            except Exception as e:
                logger.debug("[vpn] ensure_geo_egress pin %s failed: %s", pick, e)
            candidates.discard(pick)
            if not candidates:
                break
        return False

    async def pin_country(self, country: str, timeout: float = 30.0) -> bool:
        """[v10 ?12.1.5] Pin MANUEL d'un pays pour cette station (dashboard).

        Réutilise _control_pin_country (PUT settings + scan auth/TLS fail-fast).
        Le pays est épinglé jusqu'à unpin_country() ou la prochaine rotation."""
        rt = get_runtime()
        _normalize_country = rt._normalize_country
        time = rt.time
        ok = await self._control_pin_country(country, timeout=timeout)
        if ok:
            # [audit 2026-10-30] A manual pin must update the state used by
            # get_status/_station_usable/next-country, otherwise the
            # selection filters on the OLD country until a rotation.
            try:
                self._current_country = _normalize_country(country)
                self._country_pinned_at = time.time()
                self._current_host = None
                self._last_host_resolve_at = 0.0
            except Exception:
                pass
        return ok

    async def unpin_country(self) -> bool:
        """[v10 §12.1.5] Restaure la sélection complète (SERVER_COUNTRIES) :
        met fin au pin manuel. Le curseur de rotation reprend son cours."""
        rt = get_runtime()
        _normalize_country = rt._normalize_country
        json = rt.json
        logger = rt.logger
        if not self._control_enabled:
            return False
        try:
            countries = [str(c) for c in (self._countries_list() or [])]
        except Exception:
            countries = []
        if not countries:
            logger.warning("[vpn] unpin: aucune liste de pays configurée")
            return False
        payload = json.dumps(
            {"provider": {"server_selection": {"countries": [_normalize_country(c) for c in countries]}}},
            separators=(",", ":"),
        )
        lines = await self._control_exec("PUT", "/v1/vpn/settings", body=payload, timeout=15)
        ok = bool(lines) and lines[0].strip().lower() == "running"
        if ok:
            self._current_country = None
            self._country_pinned_at = None
            logger.info("[vpn] unpin: sélection multi-pays restaurée (%d pays)", len(countries))
        return ok

    async def _pin_country_for_rotation(
        self,
        timeout: float | None = None,
        catchup: float | None = None,
        forced_pool: set | None = None,
    ) -> str | None:
        """Advance the shared country cursor and pin the next country via
        the control server (PUT /v1/vpn/settings — a real reconnect).

        ``timeout``/``catchup`` (am.3): explicit budgets override the
        configured attrs — None keeps the config defaults (60/0 = legacy).
        The fast-recover path threads 15/15 so ITS pins hit the 30 s/pin,
        120 s/4-pin wall without touching normal rotation behavior.

        Returns the pinned country name when the control server accepted
        it and the VPN came back up; None when country rotation is off,
        the control server is unavailable, or the pin failed — callers
        then fall through to the legacy restart path. On success the
        cursor has advanced (the next pin differs), so a "settings left
        unchanged" reply can never repeat a country.
        """
        rt = get_runtime()
        logger = rt.logger
        time = rt.time
        if not self._country_rotation or not self._control_enabled:
            return None
        # Axe B: fallback to station-level geo constraint set by _open_via_pool
        # when forced_pool is not passed explicitly (background rotations from
        # on_quota_exhausted / on_disconnect_retry)
        if forced_pool is None:
            forced_pool = getattr(self, "_geo_forced_pool", None)
        countries = self._countries_list_for_pool(forced_pool)
        if len(countries) < 2:
            # forced_pool single-country pin still allowed
            if forced_pool and len(self._countries_list_for_pool(forced_pool)) == 1:
                nxt = self._countries_list_for_pool(forced_pool)[0]
                if nxt != self._current_country:
                    pin_timeout = self._control_pin_timeout if timeout is None else timeout
                    pin_catchup = self._control_pin_catchup if catchup is None else catchup
                    if await self._control_pin_country(nxt, timeout=pin_timeout, catchup=pin_catchup):
                        self._current_country = nxt
                        self._country_pinned_at = time.monotonic()
                        return nxt
            return None
        idx = None
        if forced_pool is None and self._shared is not None and hasattr(self._shared, "next_country"):
            try:
                idx = self._shared.next_country(self._station, self._country_offset, len(countries))
            except Exception as e:
                logger.debug("[vpn] shared country cursor failed: %s", e)
        nxt = countries[idx] if idx is not None else self._local_next_country(self._current_country)
        # forced_pool: pick first not-current
        if forced_pool is not None and (nxt is None or nxt == self._current_country):
            for c in countries:
                if c != self._current_country:
                    nxt = c
                    break
        if nxt is None or nxt == self._current_country:
            return None
        pin_timeout = self._control_pin_timeout if timeout is None else timeout
        pin_catchup = self._control_pin_catchup if catchup is None else catchup
        if await self._control_pin_country(nxt, timeout=pin_timeout, catchup=pin_catchup):
            self._current_country = nxt
            self._country_pinned_at = time.monotonic()
            logger.info("[vpn] station %d pinned country %s", self._station, nxt)
            return nxt
        return None

    async def _current_hostname(self, since: str) -> str | None:
        """Hostname gluetun is currently trying — the LAST "[<host>] Peer
        Connection Initiated with [AF_INET]<ip>:1194" line (M_INFO, visible
        from the DEFAULT verbosity 1) in container logs written since
        ``since``. [audit 18/08] that IS the OpenVPN hostname line — never
        "Connecting to [...]". The SIGUSR1 retry loop re-logs the same
        remote every ~11 s, so the last occurrence is the host in play.
        None when the container is absent or no hostname is logged."""
        rt = get_runtime()
        _extract_current_hostname = rt._extract_current_hostname
        asyncio = rt.asyncio
        result = await asyncio.to_thread(
            self._docker_run, ["logs", "--since", since, "--tail", "2000", self._docker_container], 30
        )
        if result.returncode != 0:
            return None
        return _extract_current_hostname(result.stdout)

    async def _resolve_current_host(self) -> None:
        """Complète ``_current_host`` depuis les logs après un boot sans pin.

        Au démarrage, les conteneurs peuvent être lancés par compose (pays
        seul) : aucun hostname n'est alors mémorisé. On lit le dernier
        "[host] Peer Connection Initiated" une fois par minute, jamais en
        boucle serrée (docker logs = subprocess coûteux).
        """
        rt = get_runtime()
        VPNState = rt.VPNState
        logger = rt.logger
        time = rt.time
        if self._current_host:
            return
        now = time.monotonic()
        if now - float(getattr(self, "_last_host_resolve_at", 0.0)) < 60.0:
            return
        self._last_host_resolve_at = now
        if self._status not in (VPNState.CONNECTED, VPNState.DEGRADED):
            return
        try:
            since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 21600))
            host = await self._current_hostname(since)
            if not host:
                # [2026-11-03 any-country] The full IP→hostname map is ONE
                # API call (/v1/servers?limit=8000). The per-country
                # least-loaded fetch is 150 calls with a 150-country
                # perimeter and rate-limits the NordVPN API (observed
                # HTTP 429 on every country). Prefer the single map; only
                # fall back to the per-country fetch if it is still empty.
                if not self._nord_ip_hosts:
                    try:
                        await self._fetch_nord_ip_map()
                    except Exception:
                        pass
                if not self._nord_ip_hosts:
                    try:
                        await self._fetch_nord_loads()
                    except Exception:
                        pass
                ip = await self._current_remote_ip(since)
                if ip:
                    host = self._nord_ip_hosts.get(str(ip))
                    if not host:
                        await self._fetch_nord_ip_map()
                        host = self._nord_ip_hosts.get(str(ip))
        except Exception:
            return
        if host:
            self._current_host = host
            logger.info("[vpn] s%s current hostname resolved: %s", self._station, host)

    async def _current_remote_ip(self, since: str) -> str | None:
        """Remote IP gluetun is currently trying — the LAST "[AF_INET]<ip>"
        occurrence in container logs written since ``since``.

        [incident st1 12/10] quand le chunk ne contient aucun hostname
        (boucle SIGUSR1 précoce sur un serveur qui refuse), l'IP reste
        lisible et permet au fast-pin de sauter un serveur blacklisté."""
        rt = get_runtime()
        _extract_current_ip = rt._extract_current_ip
        asyncio = rt.asyncio
        result = await asyncio.to_thread(
            self._docker_run, ["logs", "--since", since, "--tail", "2000", self._docker_container], 30
        )
        if result.returncode != 0:
            return None
        return _extract_current_ip(result.stdout)

    async def _fast_recover_via_control(self, max_skips: int = 3, timeout: float = 15.0, catchup: float = 15.0) -> bool:
        """Recover an AUTH_FAILED/TLS tunnel WITHOUT compose: re-pin the
        next country via the control API (PUT /v1/vpn/settings — a real
        stop+start reconnect, ~8-15 s, vs minutes for --force-recreate).

        ``timeout=15, catchup=15`` (am.3): every pin here is 30 s max and
        the loop is bounded at ``max_skips+1`` pins → 120 s absolute wall
        for the watchdog escalation (vs 60 s wall per pin before). Normal
        rotation paths keep the configured 20/25 → 45 s wall.

        Skips blacklisted hosts without waiting for their ~11 s SIGUSR1
        retry cycle: after a successful pin the current hostname is
        extracted from logs, and a blacklisted host triggers an immediate
        re-pin (the shared cursor guarantees a different country). A FAILED
        pin is retried only when a live auth/TLS rejection is visible since
        the pin (dead-host case — the next country can work); infrastructure
        failures (control server unreachable, timeout) fall through to the
        compose path right away instead of burning the remaining attempts.

        Returns True when the tunnel is healthy on a fresh IP; False lets
        the watchdog's compose path (unchanged) be the escalation. Never
        calls compose itself — callers run under the same lock, so at most
        one recovery per tick.
        """
        rt = get_runtime()
        VPNState = rt.VPNState
        logger = rt.logger
        random = rt.random
        time = rt.time
        under_test = rt.under_test
        if not self._country_rotation or not self._control_enabled:
            return False
        for attempt in range(max_skips + 1):
            since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            nxt = await self._pin_country_for_rotation(timeout=timeout, catchup=catchup)
            if nxt is None:
                if await self._check_auth_failed(since) or await self._check_server_issue(since):
                    logger.warning(
                        "[vpn] fast-pin: still rejecting (attempt %d/%d) — re-pinning a different country",
                        attempt + 1,
                        max_skips + 1,
                    )
                    # Backoff: hammering NordVPN with 5 rapid auth attempts
                    # triggers throttling/AUTH_FAILED storms. Space the pins.
                    # [graceful-aurora LOT C] en rafale (≥ 3 AUTH / 5 min) la
                    # pause pilotée passe à ov_auth_backoff_s (×2 plafonné),
                    # TOUJOURS via _auth_gate (throttle global jamais contourné).
                    _bo = float(getattr(self, "_auth_backoff_delay", 0.0) or 0.0)
                    # [fiab 09/09] jitter ±20% (même motif que switch_delay :
                    # 6 stations qui dorment 15 s pile repartent en rafale
                    # synchronisée → le jitter désynchronise les handshakes).
                    _raw = _bo if _bo > 0 else 15.0
                    if not under_test():
                        _raw *= random.uniform(0.8, 1.2)
                    # Injectable clock: the offline control suites replace
                    # `_sleep_fn` with a no-op. Bypassing it made a single
                    # fast-pin test wall 6 × 15 s (92 s measured).
                    await self._sleep_fn(_raw)
                    continue  # dead host: the next country can work
                return False  # infra failure: compose path is the escalation
            host = await self._current_hostname(since)
            if host:
                self._current_host = host
            # [phase 1] en mode "gluetun" la blacklist n'est pas appliquée
            # aux pins (gluetun choisit) — seul le re-pin pays sur AUTH
            # persiste, sans boucle d'évitement de host.
            # [incident st1 12/10] le serveur fautif peut n'être connu que par
            # son IP (chunk sans hostname) : le skip couvre host ET IP.
            _bad_server: str | None = None
            if getattr(self, "_server_pick_mode", "proxy") == "proxy":
                if host and self._host_blacklisted(host):
                    _bad_server = host
                else:
                    _rip = await self._current_remote_ip(since)
                    if _rip and self._host_blacklisted(_rip):
                        _bad_server = _rip
            if _bad_server:
                logger.warning(
                    "[vpn] fast-pin: %s blacklisted — skipping it (attempt %d/%d)",
                    _bad_server,
                    attempt + 1,
                    max_skips + 1,
                )
                # [fiab 09/09] jitter ±20% : désync les re-pins parallèles.
                _skip_delay = 5.0
                if not under_test():
                    _skip_delay *= random.uniform(0.8, 1.2)
                await self._sleep_fn(_skip_delay)
                continue
            if await self._finalize_ip(allow_stale=False):
                self._watchdog_backoff.record_success()
                self._set_status(VPNState.CONNECTED)
                self._error = None
                self._watchdog_mark_recovered()
                # [plan 20/08] Mark the recovery boundary BEFORE the internal
                # refresh re-scans the churn window: docker logs span
                # recoveries, so pre-recovery churn markers are stale — the
                # scan snaps to after this instant.
                self._restart_churn_recovered_at = time.time()
                self._churn_next_due = 0.0  # [v10 §14.1.10] re-scan frais immédiat
                await self.refresh_status(force=True)
                self.save_state()
                logger.info("[vpn] fast-pin: recovered — tunnel healthy (IP %s)", self._current_ip)
                return True
            # Finalize failed to land a fresh IP — try the next country.
        return False

    def _next_country_preview(self) -> str | None:
        """Best-effort preview of the next pinned country for the dashboard
        (the 'next country' cell). Mirrors _pin_country_for_rotation's pick
        WITHOUT advancing the shared cursor or the local fallback cursor."""
        if not self._country_rotation or not self._control_enabled:
            return None
        countries = self._countries_list()
        if len(countries) < 2:
            return None
        idx = None
        if self._shared is not None and hasattr(self._shared, "peek_next_country"):
            try:
                idx = self._shared.peek_next_country(self._station, self._country_offset, len(countries))
            except Exception:
                idx = None
        if idx is not None:
            nxt = countries[idx]
        else:
            # Local mirror of _local_next_country's walk — read-only.
            cursor = self._country_index % len(countries)
            nxt = countries[cursor]
            if nxt == self._current_country:
                nxt = countries[(cursor + 1) % len(countries)]
        return nxt if nxt != self._current_country else None
