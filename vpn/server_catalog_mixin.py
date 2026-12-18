"""[025 T028] Compose, catalogue serveurs Nord et chargement.

Compose up/ensure container, clés et fichier de pin compose, refresh de la liste serveurs, API Nord (loads, ip map),
filtres tech et choix des hostnames les moins chargés.
"""

from __future__ import annotations

import contextlib

from vpn._mixin_base import VpnMixinBase
from vpn._runtime import get_runtime


class VpnServerCatalogMixin(VpnMixinBase):
    """Compose, catalogue serveurs Nord et chargement"""

    async def _compose_up(self, force_recreate: bool = False) -> None:
        """Start the gluetun service via docker compose (idempotent)."""
        self._docker_op_begin()
        try:
            await self._compose_up_impl(force_recreate)
        finally:
            self._docker_op_end()

    def _station_compose_command(self, compose_file: str, stations: list[int]) -> list[str]:
        rt = get_runtime()
        Path = rt.Path
        required_control_plane_overlay = rt.required_control_plane_overlay
        command = ["compose", "-f", compose_file]
        for station in sorted(set(stations)):
            # [P1.D/025, INV-6] Overlay obligatoire : sans lui la station
            # démarrerait sur l'image upstream sans control plane. Erreur
            # explicite au boot plutôt qu'un compose silencieux dégradé.
            overlay = required_control_plane_overlay(Path(compose_file).parent, station)
            command += ["-f", str(overlay)]
        return command

    async def _compose_up_impl(self, force_recreate: bool = False) -> None:
        rt = get_runtime()
        asyncio = rt.asyncio
        cmd = self._station_compose_command(self._compose_file_path(), [self._station])
        cmd += ["up", "-d", "--no-deps"]
        if force_recreate:
            # A plain `docker restart` does not apply changed environment.
            cmd.append("--force-recreate")
        cmd.append(self._compose_service)
        result = await asyncio.to_thread(self._docker_run, cmd, 120, env=self._compose_env())
        if result.returncode != 0:
            # [plan 05/09 §1.4] conflit de nom (« already in use » / Conflict) :
            # conteneur stale hors compose — rm -f puis UN retry.
            err_txt = f"{result.stderr or ''} {result.stdout or ''}"
            if "already in use" in err_txt or "Conflict" in err_txt:
                rm = await asyncio.to_thread(self._docker_run, ["rm", "-f", self._docker_container], 60)
                if rm.returncode == 0 or "No such container" in (rm.stderr or ""):
                    result = await asyncio.to_thread(self._docker_run, cmd, 120, env=self._compose_env())
        if result.returncode != 0:
            raise RuntimeError(f"échec docker compose up : {result.stderr.strip() or result.stdout.strip()}")

    async def _ensure_container(self, force_recreate: bool | None = None) -> None:
        """Compose up if the container is absent, else restart it.

        ``force_recreate``: None → recreate when the last restart was a
        failure (AUTH_FAILED / server issue), so the changed compose
        definition is re-read via ``--force-recreate``; True → always
        recreate; False → plain ``docker restart``.
        """
        if force_recreate is None:
            force_recreate = bool(self._auth_failed or self._server_issue)
        info = await self._docker_inspect()
        if not info:
            await self._compose_up()
        elif force_recreate:
            # [force-update] A server_issue (TLS negotiation failure) means the
            # cached server list is stale/dead — wipe it so the recreate
            # re-downloads a FRESH list (a plain recreate reuses the volume
            # cache). Auth-failure recreates do NOT need this.
            if self._server_issue:
                await self._refresh_server_list()
            # [PC-2/F1 — audit routabilité 2026-09-08] toute recréation
            # compose = un restart : le MÊME compteur que la voie light
            # (budget watchdog_max_restarts_per_hour toutes voies).
            self._note_watchdog_restart()
            await self._compose_up(force_recreate=True)
        else:
            # [audit 2026-10-30] Le restart « plain » est un vrai redémarrage
            # lui aussi : l'ancien code ne le comptait pas dans le budget.
            self._note_watchdog_restart()
            await self._docker_restart()

    def _compose_pin_key(self) -> str:
        return f"SERVER_HOSTNAMES_STATION{self._station}"

    def _compose_country_key(self) -> str:
        return f"SERVER_COUNTRIES_STATION{self._station}"

    def _clear_compose_pin_file(self) -> None:
        """Persist ``SERVER_HOSTNAMES_STATIONn=`` next to the compose file.

        The proxy process env is updated by the caller; the file is what
        the next boot reads (compose interpolation). Best-effort: a read-only
        checkout must never block the runtime recovery.
        """
        rt = get_runtime()
        os = rt.os
        env_path = os.path.join(os.path.dirname(self._compose_file_path()), ".env")
        try:
            with open(env_path, encoding="utf-8") as fh:
                lines = fh.read().splitlines()
        except OSError:
            return
        key = self._compose_pin_key()
        country_key = self._compose_country_key()
        changed = False
        out: list[str] = []
        for line in lines:
            stripped = line.strip()
            if stripped.startswith(key + "="):
                if stripped != key + "=":
                    line = key + "="
                    changed = True
            elif stripped.startswith(country_key + "="):  # noqa: SIM102
                # [2026-11-03] A hostname pin and its country pin are one
                # unit: dropping the dead host must also drop the country,
                # otherwise the station stays trapped in the exhausted
                # country instead of re-picking from the global perimeter.
                if stripped != country_key + "=":
                    line = country_key + "="
                    changed = True
            out.append(line)
        if not changed:
            return
        tmp = env_path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8", newline="") as fh:
                fh.write("\n".join(out) + "\n")
            os.replace(tmp, env_path)
        except OSError:
            with contextlib.suppress(OSError):
                os.unlink(tmp)

    async def _escape_dead_compose_pin(self, reason: str = "egress dead") -> bool:
        """Drop a dead compose-pinned server and recreate on the same country.

        A station pinned through ``SERVER_HOSTNAMES_STATIONn`` and running
        with ``country_rotation: false`` has no recovery path when that
        server dies: every restart reconnects to the same host and the
        gluetun healthcheck loop never ends. After one failed recovery
        cycle the watchdog calls this to blank the pin (process env + .env),
        then recreates so gluetun picks a live server inside
        ``SERVER_COUNTRIES``. Rate-limited so a genuinely broken country
        does not churn compose every tick.
        """
        rt = get_runtime()
        _auth_connect_done = rt._auth_connect_done
        _auth_gate = rt._auth_gate
        logger = rt.logger
        os = rt.os
        pin = str(getattr(self, "_pinned_hostname", "") or "").strip()
        if not pin:
            return False
        now = self._now_fn()
        if self._last_pin_escape_at is not None and now - self._last_pin_escape_at < 1800.0:
            return False
        self._last_pin_escape_at = now
        logger.warning(
            "[vpn] s%s compose pin %s dead (%s) — clearing pin, gluetun will re-pick in %s",
            self._station,
            pin,
            reason,
            self._server_countries or "the configured country",
        )
        with contextlib.suppress(Exception):
            os.environ[self._compose_pin_key()] = ""
        with contextlib.suppress(Exception):
            os.environ[self._compose_country_key()] = ""
        try:
            self._clear_compose_pin_file()
        except Exception as e:
            logger.debug("[vpn] s%s pin clear persist failed: %s", self._station, e)
        self._pinned_hostname = None
        self._watchdog_last_action = "pin-escape"
        with contextlib.suppress(Exception):
            self._note_watchdog_restart()
        await _auth_gate()
        try:
            await self._compose_up(force_recreate=True)
        finally:
            _auth_connect_done()
        return True

    async def _refresh_server_list(self) -> None:
        """[force-update] Wipe gluetun's cached provider server list so the
        next container start re-downloads a FRESH list.

        The list lives in the ``gluetunN`` volume (``/gluetun/servers.json`` +
        ``/gluetun/servers/``) and gluetun REUSES it across ``docker restart``
        — and even across ``compose up --force-recreate``, which only
        recreates the container, never the named volume. A TLS negotiation
        failure ("tls key negotiation failed") means the cached list points at
        dead/stale server IPs, so a plain restart cannot recover: the list
        must be refreshed.

        Strategy (best-effort, all errors swallowed):
          1. ``docker exec`` a ``rm -rf`` inside the (running) container — the
             normal case for a server_issue (openvpn is still retrying).
          2. If the container is DOWN (exec fails), resolve the volume name
             via ``docker inspect`` and wipe it through an ephemeral
             ``alpine`` container that mounts the same volume.
        """
        rt = get_runtime()
        asyncio = rt.asyncio
        logger = rt.logger
        wiped = False
        try:
            await asyncio.to_thread(
                self._docker_run,
                ["exec", self._docker_container, "sh", "-c", "rm -rf /gluetun/servers.json /gluetun/servers"],
                30,
            )
            wiped = True
        except Exception as e:
            logger.warning(
                "[vpn] s%s server-list cache wipe via exec failed (%s) — trying volume fallback",
                self._station,
                e,
            )
        if not wiped:
            try:
                vol = await asyncio.to_thread(
                    self._docker_run,
                    [
                        "inspect",
                        "-f",
                        '{{range .Mounts}}{{if eq .Destination "/gluetun"}}{{.Name}}{{end}}{{end}}',
                        self._docker_container,
                    ],
                    30,
                )
                vol_name = vol.stdout.strip()
                if vol_name:
                    await asyncio.to_thread(
                        self._docker_run,
                        [
                            "run",
                            "--rm",
                            "-v",
                            f"{vol_name}:/gluetun",
                            "alpine",
                            "sh",
                            "-c",
                            "rm -rf /gluetun/servers.json /gluetun/servers",
                        ],
                        60,
                    )
                    wiped = True
            except Exception as e:
                logger.warning(
                    "[vpn] s%s server-list cache wipe via volume fallback failed (continuing): %s",
                    self._station,
                    e,
                )
        if wiped:
            logger.warning(
                "[vpn] s%s server-list cache wiped — next start re-fetches fresh list",
                self._station,
            )

    # ------------------------------------------------------------------
    # [least-loaded] Pin to the LOWEST-LOAD NordVPN servers in the chosen
    # country. NordVPN's /v1/servers/recommendations API returns servers
    # sorted by score (load-aware) with a `load` field; we pin the top-K by
    # load. Any failure degrades gracefully to the legacy country-only pin.
    # ------------------------------------------------------------------
    _NORD_COUNTRY_IDS_FALLBACK = {
        "Germany": 81,
        "Netherlands": 153,
        "France": 74,
        "Sweden": 208,
        "Switzerland": 209,
    }

    async def _http_get_json(self, url: str, timeout: int = 8):
        """stdlib JSON GET that BYPASSES any HTTP(S)_PROXY env so the host's
        direct egress is used (the app is itself a proxy and may have proxy
        env set). Runs in a thread; raises on network error."""
        rt = get_runtime()
        asyncio = rt.asyncio
        import json as _json
        import urllib.request as _ur

        def _get() -> object:
            req = _ur.Request(url, headers={"User-Agent": "opencode-proxy/1.0"})  # noqa: S310
            opener = _ur.build_opener(_ur.ProxyHandler({}))
            with opener.open(req, timeout=timeout) as resp:
                return _json.loads(resp.read().decode("utf-8", "replace"))

        return await asyncio.to_thread(_get)

    async def _nord_country_id(self, name: str) -> int | None:
        if self._nord_country_ids is None:
            await self._load_nord_country_ids()
        # Relecture locale : un await a eu lieu, une autre coroutine a pu
        # réinitialiser l'attribut entre-temps (mypy narrowing + réalité).
        _ids = self._nord_country_ids
        if _ids is None:
            return None
        return _ids.get(name)

    async def _load_nord_country_ids(self) -> None:
        rt = get_runtime()
        logger = rt.logger
        self._nord_country_ids = dict(self._NORD_COUNTRY_IDS_FALLBACK)
        try:
            data = await self._http_get_json("https://api.nordvpn.com/v1/servers/countries", 15)
            if isinstance(data, list):
                for c in data:
                    if c.get("name") and c.get("id"):
                        self._nord_country_ids[str(c["name"])] = int(c["id"])
        except Exception as e:
            logger.warning("[least-loaded] country-id fetch failed (fallback): %s", e)

    def _nord_tech_filter(self) -> str | None:
        """Tech filter for NordVPN recommendations API based on effective stack/proto.

        WireGuard: no hostname pinning needed (gluetun picks internally) -> None.
        OpenVPN UDP/TCP -> openvpn_udp / openvpn_tcp (ids 3/5).
        """
        if getattr(self, "_stack_effective", None) == "wireguard":
            return None
        # OpenVPN effective
        proto = getattr(self, "_ovpn_protocol_effective", "udp")
        return "openvpn_tcp" if proto == "tcp" else "openvpn_udp"

    async def _fetch_nord_loads(self) -> dict:
        """Return {country: [(hostname, load), ...] sorted by load asc},
        cached for _least_loaded_cache_s. Fetched per-country in parallel;
        on per-country failure the previous cache (if any) is kept. Empty
        dict on total failure -> caller falls back to country pinning.

        Cache key includes tech filter; tech change invalidates cache."""
        rt = get_runtime()
        _normalize_country = rt._normalize_country
        asyncio = rt.asyncio
        logger = rt.logger
        time = rt.time
        now = time.time()
        tech = self._nord_tech_filter()
        if self._nord_loads_cache is not None and (
            now - self._nord_loads_cache[0] < self._least_loaded_cache_s
            and getattr(self, "_nord_loads_cache_tech", None) == tech
        ):
            return self._nord_loads_cache[1]
        countries = self._countries_list() or []
        ids = {}
        for c in countries:
            cid = await self._nord_country_id(_normalize_country(c))
            if cid:
                ids[_normalize_country(c)] = cid

        async def _one(c: str, cid: int):
            try:
                tech_q = ""
                if tech:
                    tech_q = f"&filters%5Bservers_technologies%5D%5Bidentifier%5D={tech}"
                url = (
                    f"https://api.nordvpn.com/v1/servers/recommendations?filters%5Bcountry_id%5D={cid}&limit=50{tech_q}"
                )
                data = await self._http_get_json(url, 8)
                entries = [
                    (s["hostname"], s["load"])
                    for s in (data or [])
                    if s.get("status") == "online" and s.get("hostname") and isinstance(s.get("load"), (int, float))
                ]
                # [qualité hostname] mémorise entry IP → hostname (OpenVPN et
                # WireGuard partagent la même IP d'entrée NordVPN).
                with contextlib.suppress(Exception):
                    for s in data or []:
                        h = str(s.get("hostname") or "").strip().lower()
                        if not h:
                            continue
                        cand = [s.get("station")]
                        for ip_obj in s.get("ips") or []:
                            if isinstance(ip_obj, dict):
                                cand.append((ip_obj.get("ip") or {}).get("ip"))  # noqa: PERF401
                        for ip in cand:
                            if ip:
                                self._nord_ip_hosts[str(ip)] = h
                    if len(self._nord_ip_hosts) > 4096:
                        self._nord_ip_hosts = dict(list(self._nord_ip_hosts.items())[-4096:])
                return c, entries
            except Exception as e:
                logger.warning("[least-loaded] %s load fetch failed: %s", c, e)
                return c, None

        results = await asyncio.gather(*[_one(c, cid) for c, cid in ids.items()])
        result: dict = {}
        for c, entries in results:
            if entries is None:
                if self._nord_loads_cache is not None:
                    result[c] = self._nord_loads_cache[1].get(c, [])
                continue
            entries.sort(key=lambda x: x[1])
            result[c] = entries
        self._nord_loads_cache = (now, result)
        self._nord_loads_cache_tech = tech
        return result

    async def _fetch_nord_ip_map(self) -> None:
        """Carte complète entry-IP → hostname (WireGuard ne loggue que l'IP).

        L'API recommendations ne renvoie que le top-50 par pays : un pair
        WireGuard peut être hors fenêtre. La liste complète (~7 200 serveurs)
        est donc récupérée au plus une fois par heure, uniquement quand un
        hostname manque réellement.
        """
        rt = get_runtime()
        logger = rt.logger
        time = rt.time
        now = time.time()
        if self._nord_ip_hosts and now - float(getattr(self, "_nord_ip_map_at", 0.0)) < 3600.0:
            return
        try:
            data = await self._http_get_json(
                "https://api.nordvpn.com/v1/servers?limit=8000", 30
            )
        except Exception as e:
            logger.debug("[quality] full NordVPN IP map fetch failed: %s", e)
            return
        if not isinstance(data, list):
            return
        mapping: dict[str, str] = {}
        for s in data:
            if not isinstance(s, dict):
                continue
            h = str(s.get("hostname") or "").strip().lower()
            if not h:
                continue
            if s.get("station"):
                mapping[str(s["station"])] = h
            for ip_obj in s.get("ips") or []:
                if isinstance(ip_obj, dict):
                    _ip = (ip_obj.get("ip") or {}).get("ip")
                    if _ip:
                        mapping[str(_ip)] = h
        if mapping:
            self._nord_ip_hosts.update(mapping)
            self._nord_ip_map_at = now
            logger.info("[quality] NordVPN IP→hostname map: %d entries", len(mapping))

    def _least_loaded_hostnames(self, country: str) -> list:
        """Top-K online lowest-load hostnames for `country`, excluding the
        auth-failure blacklist AND recently-used servers (cooldown). The
        candidate window (top-50 by load) is large enough that excluding a
        few recently-used still yields a full top-K of FRESHER servers.
        [] when disabled or no data."""
        if not self._least_loaded_enabled or self._nord_loads_cache is None:
            return []
        entries = self._nord_loads_cache[1].get(country, [])
        qcfg = self._config.get("quality_preselection") if isinstance(self._config, dict) else None
        qenabled = isinstance(qcfg, dict) and bool(qcfg.get("enabled", True))
        fn = getattr(self, "_host_quality_fn", None)
        try:
            fast = float((qcfg or {}).get("fast_tps", 50.0))
            slow = float((qcfg or {}).get("slow_tps", 20.0))
            max_load = float((qcfg or {}).get("max_load", 80.0))
        except (TypeError, ValueError):
            fast, slow, max_load = 50.0, 20.0, 80.0
        ranked: list[tuple] = []
        for h, load in entries:
            if self._host_blacklisted(h) or self._server_recent(h):
                continue
            if max_load > 0 and float(load) > max_load:
                continue
            tier = 1  # B : inconnu / moyen → load
            tps = None
            if qenabled and callable(fn):
                try:
                    q = fn(h)
                except Exception:
                    q = None
                if isinstance(q, dict) and int(q.get("n") or 0) >= 3 and q.get("tps") is not None:
                    tps = float(q["tps"])
                    if q.get("slow") or tps < slow:
                        tier = 2  # C : lent connu
                    elif tps >= fast:
                        tier = 0  # A : prouvé rapide
            ranked.append((tier, -(tps if tps is not None else 0.0), float(load), h))
        if not qenabled:
            # [audit 2026-10-30] Rebuilding the list here used to drop the
            # max_load filter and the IP/hostname blacklist, so a >80 % load
            # server could be pinned when quality preselection was disabled.
            ranked = [
                (1, 0.0, float(load), h)
                for h, load in entries
                if not (self._host_blacklisted(h) or self._server_recent(h))
                and (max_load <= 0 or float(load) <= max_load)
            ]
        ranked.sort()
        return [h for _, _, _, h in ranked[: self._least_loaded_topk]]
