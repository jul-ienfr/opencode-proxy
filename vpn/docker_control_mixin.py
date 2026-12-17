"""[025 T028] Docker et contrôle Gluetun.

Exécution docker/compose, inspection, redémarrage, opérations docker auto-marquées, API de contrôle Gluetun (exec,
status, IP publique, pin pays) et pin gated.
"""

from __future__ import annotations

import subprocess

from vpn._runtime import get_runtime


class VpnDockerControlMixin:
    """Docker et contrôle Gluetun"""

    # ── Docker helpers (all blocking — run via asyncio.to_thread) ──

    def _docker_run(self, args: list[str], timeout: int = 30, env: dict | None = None) -> subprocess.CompletedProcess:
        """Run a docker CLI command (blocking — call via asyncio.to_thread).

        ``env`` [plan 18/08 §2.1]: explicit child environment for `docker
        compose` invocations (see _compose_env). A child process's explicit
        env wins over BOTH the inherited parent env AND the .env file next
        to the compose file — the deterministic half of the 19/08 fix.

        [plan 18/08 §D am.8] Rotation-op funnel: while a rotation is in
        flight (_rotation_loop set by _connect_next_impl), count in-flight
        docker threads and signal their REAL end via the rotation op event
        (call_soon_threadsafe from the worker). asyncio.to_thread is NOT
        cancellable — a rotation deadline must wait for the thread to
        actually finish before launching the next attempt, or a second
        pin/compose would race the first. Reads/writes of the count are
        single-word ops (GIL-stable) and the increment happens before
        subprocess.run (which releases the GIL anyway).

        [review 18/08] funnel generation: the worker captures the rotation
        generation at op-start and only decrements if it still matches —
        the rotation teardown bumps the generation, so a thread left over
        from a cancelled rotation finishing while the NEXT rotation runs
        can no longer zero the new rotation's count.
        """
        rt = get_runtime()
        CREATE_NO_WINDOW = rt.CREATE_NO_WINDOW
        _is_mutating_docker_op = rt._is_mutating_docker_op
        subprocess = rt.subprocess
        loop = self._rotation_loop
        op_ev = self._rotation_op_event
        gen = self._rotation_op_generation
        if loop is not None and op_ev is not None:
            self._rotation_op_count += 1
        # [extern-detect] horodate nos ops mutantes (début ET fin : un
        # compose lent ne doit pas faire accuser un changement à tort).
        _mut = _is_mutating_docker_op(args)
        if _mut:
            try:
                self._last_own_docker_op_at = self._now_fn()
            except Exception:
                pass
        try:
            return subprocess.run(
                ["docker", *args],
                capture_output=True,
                text=True,
                timeout=timeout,
                creationflags=CREATE_NO_WINDOW,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
        except FileNotFoundError as _fnf:
            raise RuntimeError("CLI docker introuvable dans le PATH") from _fnf
        finally:
            if _mut:
                try:
                    self._last_own_docker_op_at = self._now_fn()
                except Exception:
                    pass
            if loop is not None and op_ev is not None:
                # Stale-decrement guard: the rotation's teardown bumped the
                # generation, so this op belongs to a dead rotation — leave
                # the (new) count untouched. max(0, …) is belt-and-braces.
                if self._rotation_op_generation == gen:
                    self._rotation_op_count = max(0, self._rotation_op_count - 1)
                try:
                    loop.call_soon_threadsafe(op_ev.set)
                except RuntimeError:
                    pass  # loop already closed at shutdown — nothing to wake

    def _read_live_compose_pin(self, station: int) -> tuple[str, str, bool, bool]:
        """Read the supervisor-written pin from `.env` before every compose.

        The allocator writes ``SERVER_HOSTNAMES_STATIONn`` in `.env`, but the
        proxy process inherited the boot-time value in ``os.environ``; compose
        children give the parent env precedence, so a manager recreate could
        silently revert to the old hostname (and a different NAT egress).
        `.env` is the authoritative local pin source here, with os.environ as
        the fallback when the key is absent.
        """
        rt = get_runtime()
        os = rt.os
        host_key = f"SERVER_HOSTNAMES_STATION{int(station)}"
        country_key = f"SERVER_COUNTRIES_STATION{int(station)}"
        host = country = None
        env_path = os.path.join(os.path.dirname(self._compose_file_path()), ".env")
        try:
            with open(env_path, encoding="utf-8") as fh:
                for raw in fh:
                    line = raw.strip()
                    if line.startswith(host_key + "="):
                        host = line.split("=", 1)[1].strip().strip('"').strip("'")
                    elif line.startswith(country_key + "="):
                        country = line.split("=", 1)[1].strip().strip('"').strip("'")
        except OSError:
            pass
        host_present = host is not None
        country_present = country is not None
        if host is None:
            host = (os.getenv(host_key, "") or "").strip()
        if country is None:
            country = (os.getenv(country_key, "") or "").strip()
        return host or "", country or "", host_present, country_present

    def _compose_env(self, *, stations: list | None = None, stack: str | None = None) -> dict:
        """Explicit environment for `docker compose` children.

        [plan 18/08 §2.1] The 19/08 root cause: settings.load_env_file()
        only fills os.environ when a key is ABSENT, so a parent env loaded
        at boot wins over the .env file for every compose child — a sed on
        the file was invisible until the process restarted. The fix here is
        deterministic: the child gets the FULL parent env PLUS the
        per-station VPN_TYPE_STATION{n} values, overriding whatever stale
        value the parent carries. The compose interpolation is
        ``${VPN_TYPE_STATION{n}:-openvpn}`` (docker-compose.yml) — this is
        the ONLY surface that decides a station's stack.

        ``stations`` defaults to this manager's own station; ``stack``
        defaults to the current effective stack (compose's own default when
        unknown). During a stack flip, _apply_stack passes the TARGET stack
        so the child recreates in the requested mode even if the parent env
        still carries the previous one.
        """
        rt = get_runtime()
        os = rt.os
        env = dict(os.environ)
        # [2026-11-30] Docker Desktop ne crée pas tun0 en kernelspace ; sans
        # cette force, WireGuard "monte" sans interface et tout bind sort
        # en control-no-egress. Les overlays la posent aussi, mais un compose
        # up direct (apply_update, canary) doit la conserver.
        env.setdefault("WIREGUARD_IMPLEMENTATION", "userspace")
        # [2026-11-03 any-country] The parent os.environ carries the
        # BOOT-TIME SERVER_COUNTRIES (e.g. Albania) and docker compose gives
        # the parent env precedence over .env. A hot-reloaded perimeter was
        # therefore silently reverted to the old country on every recreate.
        # Re-read the authoritative .env and pass it explicitly, exactly like
        # the per-station hostname pin below.
        try:
            _env_path = os.path.join(os.path.dirname(self._compose_file_path()), ".env")
            _global_sc = ""
            _station_sc: dict[int, str] = {}
            with open(_env_path, encoding="utf-8") as _fh:
                for _raw in _fh:
                    _line = _raw.strip()
                    if _line.startswith("SERVER_COUNTRIES="):
                        _global_sc = _line.split("=", 1)[1].strip().strip('"').strip("'")
                    elif _line.startswith("SERVER_COUNTRIES_STATION"):
                        _k, _, _v = _line.partition("=")
                        try:
                            _station_sc[int(_k.rsplit("STATION", 1)[1])] = _v.strip().strip('"').strip("'")
                        except (ValueError, IndexError):
                            pass
            if _global_sc:
                env["SERVER_COUNTRIES"] = _global_sc
            for _s in stations or [self._station]:
                env[f"SERVER_COUNTRIES_STATION{_s}"] = _station_sc.get(int(_s), "")
        except OSError:
            pass
        if stack is None:
            stack = self._stack_effective or "openvpn"
        for s in stations or [self._station]:
            env[f"VPN_TYPE_STATION{s}"] = stack
            # The allocator may have rewritten the pin in .env after this
            # process booted; carry it explicitly so a stale parent env can
            # never send the recreate back to the previous hostname.
            _host, _country, _host_present, _country_present = (
                self._read_live_compose_pin(s)
            )
            if _host or _host_present:
                env[f"SERVER_HOSTNAMES_STATION{s}"] = _host
                if s == self._station:
                    self._pinned_hostname = _host or None
            if _country or _country_present:
                env[f"SERVER_COUNTRIES_STATION{s}"] = _country
            if stack == "openvpn":
                _proto = getattr(self, "_ovpn_protocol_effective", "udp")
                if _proto not in ("udp", "tcp"):
                    _proto = "udp"
                env[f"OPENVPN_PROTOCOL_STATION{s}"] = _proto
                env["OPENVPN_PROTOCOL"] = _proto
                if self._config.get("custom_ovpn_file"):
                    _port = getattr(self, "_ovpn_endpoint_port_effective", "1194" if _proto == "udp" else "443")
                    try:
                        _port = str(int(_port))
                        if _port not in ("1194", "443"):
                            _port = "1194" if _proto == "udp" else "443"
                    except Exception:
                        _port = "1194" if _proto == "udp" else "443"
                    env[f"OPENVPN_ENDPOINT_PORT_STATION{s}"] = _port
                    env["OPENVPN_ENDPOINT_PORT"] = _port
        # [fix 20/08][Axe 3.1] Custom .ovpn (dashboard upload): compose's
        # volume block bind-mounts vpn_configs/custom/ → /vpn-custom (ro)
        # and stanzas interpolate ${OPENVPN_CUSTOM_CONFIG:-}. The uploaded
        # path is persisted compose-ROOT-relative (upload endpoint) — resolve
        # it next to the compose file and point the env at its in-container
        # mirror. OpenVPN stack only: a stale custom path must never leak
        # into a WireGuard stanza, and gluetun ignores it under WG anyway.
        custom_ovpn = self._config.get("custom_ovpn_file")
        if stack == "openvpn" and custom_ovpn:
            cu_path = os.path.join(os.path.dirname(self._compose_file_path()), str(custom_ovpn).replace("/", os.sep))
            if os.path.isfile(cu_path):
                env["OPENVPN_CUSTOM_CONFIG"] = f"/vpn-custom/{os.path.basename(cu_path)}"
        # [011] Garder `.env` synchronisé avec le stack réellement passé à
        # compose : le reconcile de boot lit ce fichier. Sans cette écriture,
        # un flip mémoire pouvait laisser `.env` stale et recréer une boucle
        # de divergence (F-01/G2).
        try:
            from ops.env_store import update_env

            _env_path = os.path.join(
                os.path.dirname(self._compose_file_path()), ".env"
            )
            update_env(
                _env_path,
                {
                    f"VPN_TYPE_STATION{s}": stack
                    for s in (stations or [self._station])
                },
            )
        except Exception:
            pass
        return env

    async def _await_rotation_ops_drained(self) -> None:
        """[plan 18/08 §D am.8] Wait for in-flight docker threads to end.

        Called when a rotation attempt hits the wall — the worker thread is
        inside asyncio.to_thread and CANNOT be cancelled, so a subsequent
        attempt (or the repair rung) must wait for its real finish before
        issuing another docker primitive, or two pins/composes would race
        each other. Level-triggered hazard: op_ev may already be set when
        we look (the real end raced our drain) — clear BEFORE each wait so
        a stale set cannot return us early while an op is still running.
        """
        while self._rotation_op_count > 0:
            _op_ev = self._rotation_op_event
            if _op_ev is None:
                break  # boucle de rotation arrêtée : plus rien à attendre
            _op_ev.clear()
            if self._rotation_op_count > 0:
                await _op_ev.wait()

    async def _docker_inspect(self) -> dict:
        """Inspect the gluetun container. Returns {} if absent or docker unavailable."""
        rt = get_runtime()
        _container_transport_from_inspect = rt._container_transport_from_inspect
        asyncio = rt.asyncio
        json = rt.json
        logger = rt.logger
        try:
            result = await asyncio.to_thread(self._docker_run, ["inspect", self._docker_container], 15)
        except RuntimeError as e:
            logger.warning("[vpn] %s", e)
            return {}
        if result.returncode != 0:
            return {}
        try:
            info = json.loads(result.stdout)[0]
        except (json.JSONDecodeError, IndexError):
            return {}
        state = info.get("State", {})
        return {
            "running": state.get("Running", False),
            "healthy": state.get("Health", {}).get("Status") == "healthy",
            "restarting": state.get("Restarting", False),
            "started_at": state.get("StartedAt", ""),
            "container_transport": _container_transport_from_inspect(info),
            "mounts": info.get("Mounts", []),
        }

    async def restart(self) -> None:
        """[v10 §9.4] Redémarrage léger du conteneur — API publique utilisée
        par le dashboard et StationSupervisor.restart().
        [graceful-aurora LOT H] garde réentrance par station (appels directs
        hors superviseur : dashboard, watchdog) — un second appel pendant un
        restart est no-op ; jamais de lock global.
        [PC-2/F1] tout restart effectif compte au budget watchdog
        (superviseur + dashboard + watchdog partagent le compteur ; le no-op
        ci-dessus ne compte pas, la voie light note déjà la sienne)."""
        rt = get_runtime()
        _auth_connect_done = rt._auth_connect_done
        _auth_gate = rt._auth_gate
        logger = rt.logger
        if getattr(self, "_restart_in_progress", False):
            logger.info(
                "[vpn] restart déjà en cours — no-op (station %s)",
                getattr(self, "_station", "?"),
            )
            return
        # [fiab 09/09] `docker restart` relance gluetun/openvpn dans le
        # conteneur = nouveau handshake AUTH NordVPN = VRAI AUTH : passe la
        # gate anti-rafale (slot libéré dès le restart lancé, le wait qui
        # suivra chez l'appelant ne fait que poller).
        _rlock = getattr(self, "_restart_lock", None)
        if _rlock is None:
            self._note_watchdog_restart()
            await _auth_gate()
            try:
                await self._docker_restart()
            finally:
                _auth_connect_done()
            return
        async with _rlock:
            if getattr(self, "_restart_in_progress", False):
                return
            self._restart_in_progress = True
            try:
                self._note_watchdog_restart()
                await _auth_gate()
                try:
                    await self._docker_restart()
                finally:
                    _auth_connect_done()
            finally:
                self._restart_in_progress = False

    def _docker_op_begin(self) -> None:
        """[audit 2026-10-30] Mark a self-induced docker operation.

        ``_on_container_event`` ignores die/stop/kill while this counter is
        positive; it was read but never incremented, so a restart/stop could
        flip a connected station to ERROR mid-operation.
        """
        self._docker_ops_in_flight = int(getattr(self, "_docker_ops_in_flight", 0)) + 1

    def _docker_op_end(self) -> None:
        self._docker_ops_in_flight = max(0, int(getattr(self, "_docker_ops_in_flight", 0)) - 1)

    async def _docker_restart(self) -> None:
        """Restart the gluetun container to get a fresh IP."""
        rt = get_runtime()
        asyncio = rt.asyncio
        self._docker_op_begin()
        try:
            result = await asyncio.to_thread(self._docker_run, ["restart", self._docker_container], 60)
            if result.returncode != 0:
                raise RuntimeError(f"\u00e9chec red\u00e9marrage docker "
                f": {result.stderr.strip() or result.stdout.strip()}")
        finally:
            self._docker_op_end()

    # ── gluetun control server client ────────────────────────────
    #
    # All access is via `docker exec <ctn> sh -c 'wget ...'`. The control
    # key comes from the CONTAINER's OWN env ($VPN_CONTROL_API_KEY, set by
    # compose credentials.env and used by the healthcheck) — wget doesn't
    # expand env vars inside --header values and docker exec never
    # propagates host env, so sh does the expansion inside the container.
    # The key therefore never appears in host argv, `ps`, or logs.
    # Port 8000 is gluetun's default control-server port, never published.
    # Routes (v3.41.3): GET /v1/vpn/status -> {"status": running|stopped},
    # GET /v1/publicip/ip -> {"public_ip": ...}, PUT /v1/vpn/settings (partial
    # merge -> validate -> stop+start). NEVER call GET /v1/vpn/settings — it
    # discloses credentials; we track the country in our own state.

    async def _control_exec(self, method: str, path: str, body: str | None = None, timeout: float = 10.0) -> list[str]:
        """Run one wget call against gluetun's control server inside the
        container. Returns the decoded stdout lines on success, [] on any
        failure (non-zero exit, wget absent, control server down, timeout).
        Never logs the key. A 204 (no body) is still a success -> [].
        """
        rt = get_runtime()
        _sh_quote = rt._sh_quote
        asyncio = rt.asyncio
        logger = rt.logger
        time = rt.time
        key_var = "VPN_CONTROL_API_KEY"
        cmd = ["exec", self._docker_container]
        script = f'wget -q -O - -T {int(timeout)} --header="X-API-Key: ${key_var}"'
        if method != "GET":
            script += f" --method={method}"
            if body:
                script += f" --body-data={_sh_quote(body)}"
        script += f" http://127.0.0.1:8000{path}"
        cmd += ["sh", "-c", script]
        try:
            result = await asyncio.to_thread(self._docker_run, cmd, int(timeout) + 5)
        except RuntimeError as e:
            logger.debug("[vpn] control server call %s %s failed: %s", method, path, e)
            return []
        combined = (result.stderr or "") + (result.stdout or "")
        if result.returncode != 0:
            # warm-avalanche Q3+Q8: 401 = clé désynchronisée → resync + arm watchdog immédiat
            if "401" in combined or "Unauthorized" in combined:
                self._control_last_401_at = time.time()
                self._control_last_error = combined.strip()[:200]
                logger.warning(
                    "[vpn] control 401 — clé désynchronisée station %s, resync credentials.env (egress %d/%d)",
                    self._station,
                    self._egress_failures,
                    self._auto_wg_egress_ticks,
                )
                self.arm_egress_watchdog()
                try:
                    if self._watchdog_event is not None:
                        self._watchdog_event.set()
                except Exception:
                    pass
            logger.debug(
                "[vpn] control server %s %s rc=%d: %s",
                method,
                path,
                result.returncode,
                combined.strip()[:200],
            )
            return []
        # même en rc 0, wget peut avoir rendu un body 401 JSON
        if "401" in combined or "Unauthorized" in combined:
            self._control_last_401_at = time.time()
            self._control_last_error = combined.strip()[:200]
            logger.warning("[vpn] control 401 (body) station %s — arm watchdog", self._station)
            self.arm_egress_watchdog()
            try:
                if self._watchdog_event is not None:
                    self._watchdog_event.set()
            except Exception:
                pass
        out = (result.stdout or "").splitlines()
        return [ln.strip() for ln in out if ln.strip()]

    async def _control_status(self, retries: int = 2) -> bool | None:
        """True when gluetun reports the VPN running, False when stopped,
        None when the control server is unreachable (fail toward the
        SOCKS5/status fallback chain).

        [hardening] retries absorb transient control-server failures on
        Docker Desktop Win (loopback flakiness, occasional 401/auth race,
        wget timeout): a single failed GET must NOT be read as 'not
        running' and churn/reboot a live tunnel. Only a *persistent* failure
        (every attempt empty/timeout/401) returns None."""
        rt = get_runtime()
        asyncio = rt.asyncio
        json = rt.json
        if not self._control_enabled:
            return None
        for _i in range(max(1, retries)):
            lines = await self._control_exec("GET", "/v1/vpn/status", timeout=5)
            for ln in lines:
                try:
                    _st = json.loads(ln).get("status")
                except (json.JSONDecodeError, AttributeError):
                    continue
                if _st in ("running", "stopped"):
                    return _st == "running"
            # transient (empty/timeout/401) — retry once more before giving up
            if _i < max(1, retries) - 1:
                await asyncio.sleep(0.3)
        return None

    async def _control_public_ip(self) -> str | None:
        """IP as reported BY gluetun (self-reported, not a tunnel probe)."""
        rt = get_runtime()
        json = rt.json
        if not self._control_enabled:
            return None
        lines = await self._control_exec("GET", "/v1/publicip/ip", timeout=5)
        for ln in lines:
            try:
                ip = json.loads(ln).get("public_ip")
            except (json.JSONDecodeError, AttributeError):
                continue
            if ip:
                return str(ip)
        return None

    async def _control_pin_country(self, country: str, timeout: float = 60.0, catchup: float = 0.0) -> bool:
        """Ask gluetun to connect through ``country`` (PUT settings -> real
        stop+start reconnect). Polls ``status: running`` at the healthy-poll
        cadence until ``timeout``. Returns True only when the VPN came back
        up (the IP itself is validated separately by the rotation path).

        ``catchup`` (am.3/am.12): once status flips to 'running', keep
        waiting up to ``catchup`` seconds for a REAL public IP to answer
        THROUGH the tunnel (cheap probe on the same SOCKS5 stack the request
        path uses). A tunnel that reports running but never answers is the
        445 s stall class — the catch-up abandons it early on an auth/TLS
        signature but otherwise yields True at the wall (running is the pin
        verdict; the IP is a speed bonus, not a gate — catchup=0 preserves
        the exact legacy behavior).

        [incident 17/08] A pin that lands on an auth/TLS-failing server
        NEVER recovers on its own (openvpn SIGUSR1-retries forever). We
        fail fast by scanning the container logs since the pin started: an
        AUTH_FAILED / TLS-negotiation line aborts the pin within
        ``_wait_healthy_poll`` so the rotation cursor advances to the next
        country immediately — instead of sitting in ``timeout`` (outage
        was ~2 min before this fix).
        """
        rt = get_runtime()
        _auth_connect_done = rt._auth_connect_done
        _auth_gate = rt._auth_gate
        if not self._control_enabled or not country:
            return False
        # [fiab 09/09] VRAI reconnect = VRAI AUTH NordVPN : le pin prend un
        # slot de la gate anti-rafale AVANT le PUT settings (le PUT stop+start
        # déclenche le handshake AUTH ; le poll qui suit ne fait que lire le
        # statut). Le slot est libéré dès le PUT parti — tenir un slot pendant
        # tout le poll bloquerait les autres stations des minutes.
        await _auth_gate()
        self._pin_auth_released = False
        try:
            return await self._control_pin_country_gated(country, timeout, catchup)
        finally:
            if not getattr(self, "_pin_auth_released", False):
                _auth_connect_done()

    def _release_pin_auth(self) -> None:
        """[audit 2026-10-30] Release the AUTH slot as soon as the PUT is
        sent; the status/IP poll does not hold a NordVPN session."""
        rt = get_runtime()
        _auth_connect_done = rt._auth_connect_done
        if not getattr(self, "_pin_auth_released", False):
            self._pin_auth_released = True
            try:
                _auth_connect_done()
            except Exception:
                pass

    async def _control_pin_country_gated(self, country: str, timeout: float = 60.0, catchup: float = 0.0) -> bool:
        """Corps du pin control, appelé SOUS slot de la gate _auth_gate
        (voir _control_pin_country) — ne jamais appeler directement."""
        rt = get_runtime()
        VPNManager = rt.VPNManager
        _host_ttl_seconds = rt._host_ttl_seconds
        _normalize_country = rt._normalize_country
        asyncio = rt.asyncio
        json = rt.json
        logger = rt.logger
        time = rt.time
        if not self._control_enabled or not country:
            return False
        country = _normalize_country(country)
        # [PC-11 — audit 2026-09-08] périmètre d'egress (F4 : sorties Brésil /
        # NZ / Afrique du Sud alors que server_countries = de/nl/fr/se/ch) :
        # jamais de pin hors périmètre sauf opt-out explicite.
        if not self._country_in_perimeter(country) and not bool(getattr(self, "_egress_allow_any_country", False)):
            logger.warning(
                "[POLICY] pays refusé hors périmètre s%s: %s (server_countries=%s) — "
                "pin ignoré (egress_allow_any_country: true pour autoriser)",
                self._station,
                country,
                getattr(self, "_server_countries", ""),
            )
            return False
        hostnames: list = []
        # [phase 1] mode "gluetun" : pays seul, gluetun choisit le serveur
        # (pas de fetch loads, pas de hostnames imposés).
        if self._least_loaded_enabled and getattr(self, "_server_pick_mode", "proxy") == "proxy":
            try:
                await self._fetch_nord_loads()
                hostnames = self._least_loaded_hostnames(country)
            except Exception as e:
                logger.warning(
                    "[least-loaded] selection failed for %s — pinning by country: %s",
                    country,
                    e,
                )
                hostnames = []
        # WireGuard: never pin hostnames (gluetun picks internally)
        if getattr(self, "_stack_effective", None) == "wireguard":
            hostnames = []
        sel = {"countries": [country]}
        if hostnames:
            # [audit 2026-10-30] gluetun picks among top-K: hostnames[0] is
            # only a candidate, not the chosen server. Keep it unknown until
            # the logs confirm the real peer, otherwise quality/quota tiers
            # are attributed to the wrong hostname.
            self._current_host = None
            self._last_host_resolve_at = 0.0
            sel["hostnames"] = hostnames
            logger.info(
                "[least-loaded] s%s pinning %s top-%d load: %s",
                self._station,
                country,
                len(hostnames),
                hostnames,
            )
        payload = json.dumps({"provider": {"server_selection": sel}}, separators=(",", ":"))
        lines = await self._control_exec("PUT", "/v1/vpn/settings", body=payload, timeout=10)
        self._release_pin_auth()
        # [17/08 live] gluetun v3.41.3 answers a SUCCESSFUL settings PUT
        # with "200 OK" + body "running" (7 bytes, text/plain) — NOT 204
        # No Content. We must not treat that body as a rejection, or every
        # successful pin falls back to the slow --force-recreate path.
        # Only a non-"running" body is an error response.
        if lines:
            if lines[0].strip().lower() == "running":
                pass  # accepted — proceed to the status/auth poll below
            else:
                body_low = lines[0].lower()
                if ("choices" in body_low or "hostnames" in body_low) and hostnames:
                    for h in hostnames:
                        try:
                            VPNManager._recent_servers.pop(h, None)
                        except Exception:
                            pass
                        # Blacklist rejected hostnames so next fetch skips them
                        # [plan 30/08 Lot A2] TTL progressif configuré (plus de 24 h en dur)
                        try:
                            _now_ts = time.time()
                            self._failed_hosts[h] = {
                                "failures": 1,
                                "first_failed_at": _now_ts,
                                "bad_until": _now_ts + _host_ttl_seconds(1, self._config),
                            }
                        except Exception:
                            pass
                    logger.warning(
                        "[vpn] control pin %s rejected (choices/hostnames): %s — blacklisted %d hosts, retrying "
                        "filtered",
                        country,
                        lines[0][:200],
                        len(hostnames),
                    )
                    # One filtered retry: refetch loads with tech filter (cache bust) and try next candidates
                    try:
                        self._nord_loads_cache = None
                        await self._fetch_nord_loads()
                        retry_hosts = self._least_loaded_hostnames(country)
                        if retry_hosts:
                            sel2 = {"countries": [country], "hostnames": retry_hosts}
                            payload2 = json.dumps({"provider": {"server_selection": sel2}}, separators=(",", ":"))
                            lines2 = await self._control_exec("PUT", "/v1/vpn/settings", body=payload2, timeout=10)
                            if lines2 and lines2[0].strip().lower() == "running":
                                hostnames = retry_hosts
                                self._current_host = str(retry_hosts[0])
                            else:
                                if lines2 and ("choices" in lines2[0].lower() or "hostnames" in lines2[0].lower()):
                                    logger.warning(
                                        "[vpn] retry pin also rejected: %s — falling back to country-only",
                                        lines2[0][:200],
                                    )
                                # Fall back to country-only
                                sel3 = {"countries": [country]}
                                payload3 = json.dumps({"provider": {"server_selection": sel3}}, separators=(",", ":"))
                                lines3 = await self._control_exec("PUT", "/v1/vpn/settings", body=payload3, timeout=10)
                                if lines3 and lines3[0].strip().lower() not in ("running", ""):
                                    if "choices" not in lines3[0].lower() and "hostnames" not in lines3[0].lower():
                                        logger.warning("[vpn] country-only pin rejected: %s", lines3[0][:200])
                                        return False
                                lines = lines3 if lines3 else lines
                                hostnames = []
                                if not lines or lines[0].strip().lower() == "running":
                                    pass
                                else:
                                    return False
                        else:
                            # No retry hosts -> country-only
                            sel3 = {"countries": [country]}
                            payload3 = json.dumps({"provider": {"server_selection": sel3}}, separators=(",", ":"))
                            lines3 = await self._control_exec("PUT", "/v1/vpn/settings", body=payload3, timeout=10)
                            if lines3 and lines3[0].strip().lower() not in ("running", ""):
                                if "choices" not in lines3[0].lower() and "hostnames" not in lines3[0].lower():
                                    logger.warning("[vpn] country-only pin rejected: %s", lines3[0][:200])
                                    return False
                            lines = lines3 if lines3 else lines
                            hostnames = []
                            if lines and lines[0].strip().lower() != "running" and lines[0].strip():
                                return False
                    except Exception as e:
                        logger.warning("[vpn] pin retry failed: %s", e)
                        return False
                else:
                    hint = ""
                    if "choices" in body_low:
                        hint = (
                            " (gluetun reported this country name as "
                            'invalid / "not in choices" — check '
                            "server_countries)"
                        )
                    logger.warning("[vpn] control pin %s rejected: %s%s", country, lines[0][:200], hint)
                    return False
        # Bound the failure scan to logs written AFTER the pin — a stale
        # AUTH_FAILED from an earlier reconnect in the same container must
        # not abort a healthy pin.
        since_pin = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        deadline = time.monotonic() + timeout
        stopped_warned = False  # [incident 17/08] one WARN per pin — 59/line spam

        async def _scan_auth_tls() -> bool:
            """[P3 perf] UN SEUL ``docker logs`` par itération de pin : le
            texte est partagé entre les scans AUTH_FAILED et TLS (l'ancien
            code lançait un subprocess par check, à chaque poll de 0,5 s).
            Stubs sans kwarg ``text`` → chemin historique (seam §14.1.10)."""
            if not self._auth_check_supports_text():
                if await self._check_auth_failed(since_pin):
                    return True
                return await self._check_server_issue(since_pin)
            result = await asyncio.to_thread(
                self._docker_run,
                ["logs", "--since", since_pin, "--tail", "1000", self._docker_container],
                30,
            )
            if result.returncode != 0:
                return False
            text = result.stdout
            if await self._check_auth_failed(since_pin, text=text):
                return True
            return await self._check_server_issue(since_pin, text=text)

        # [roadmap] Ne PAS marquer toute la short-list top-5 comme « récente » :
        # c'était le bug qui faisait descendre le pinner dans la liste de
        # charge à chaque rotation. On retient le premier choix (le moins
        # chargé) ; le hostname réel reste visible via _current_hostname dans
        # les chemins de recovery, sans payer un docker logs supplémentaire à
        # chaque pin réussi.
        async def _on_success():
            if not hostnames:
                return
            chosen = hostnames[0]
            try:
                self._record_used_server(chosen)
            except Exception:
                pass
            try:
                _cache = getattr(self, "_nord_loads_cache", None)
                _entries = (_cache[1].get(country) if _cache else None) or []
                for _h, _load in _entries:
                    if _h == chosen:
                        self._server_load = float(_load)
                        break
            except Exception:
                pass

        while time.monotonic() < deadline:
            # Scan BEFORE leaning on the status reply: gluetun can report
            # "running" while openvpn is caught in an AUTH_FAILED retry
            # loop, so the auth scan is the decisive signal.
            if await _scan_auth_tls():
                logger.warning(
                    "[vpn] control pin %s: auth/TLS failure since pin start "
                    "— abandoning, the next country will be pinned "
                    "immediately",
                    country,
                )
                return False
            status = await self._control_status()
            if status is True:
                if catchup > 0:
                    # [plan 18/08 §B] "running" is not enough: a tunnel that
                    # never answers a real IP probe is the 445 s stall class
                    # (SOCKS5 CONNECT accepted but no data). Local loop,
                    # never _wait_healthy (its fail-fast "not running" is a
                    # false friend mid-reconnect, piège 7). Abort at once on
                    # an auth/TLS signature; otherwise yield True at the
                    # catch-up wall (running is the pin verdict).
                    catchup_deadline = time.monotonic() + catchup
                    while time.monotonic() < catchup_deadline:
                        if await _scan_auth_tls():
                            # [audit 18/08] same WARN as the pre-status scan —
                            # a TLS failure mid-catch-up was silent before
                            # (the incident was diagnosed through logs).
                            logger.warning(
                                "[vpn] control pin %s: auth/TLS failure during catch-up — abandoning",
                                country,
                            )
                            return False
                        try:
                            if await self.get_public_ip() is not None:
                                await _on_success()
                                return True  # a real IP through the tunnel
                        except Exception:
                            pass  # probe slipped — keep waiting
                        await asyncio.sleep(self._pin_scan_interval)
                await _on_success()
                return True
            if status is False:
                if not stopped_warned:
                    logger.warning("[vpn] control pin %s: VPN reports stopped", country)
                    stopped_warned = True
            await asyncio.sleep(self._pin_scan_interval)
        logger.warning("[vpn] control pin %s: not running after %.0fs", country, timeout)
        return False
