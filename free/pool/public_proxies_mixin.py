"""[025 T028] Proxys publics, connectivité et service SOCKS5.

Worker et cycle de vie des proxys publics (set_public_proxies, revalidation, statut), rebuild des endpoints statiques,
rotation SOCKS5 manuelle, connexion à la demande et service _serve_socks5.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from free.pool._mixin_base import PoolMixinBase

if TYPE_CHECKING:
    from vpn.manager import VPNManager

import contextlib

from free.pool._runtime import get_runtime


class PublicProxyMixin(PoolMixinBase):
    """Proxys publics, connectivité et service SOCKS5"""

    def _stop_public_worker(self, handle, delay_s: float = 0.0) -> None:
        rt = get_runtime()
        threading = rt.threading
        if handle is None:
            return

        def _stop() -> None:
            try:
                handle.stop()
            finally:
                with contextlib.suppress(ValueError):
                    self._public_worker_retired.remove(handle)

        if delay_s <= 0:
            _stop()
            return
        timer = threading.Timer(float(delay_s), _stop)
        timer.daemon = True
        timer.start()
        self._public_worker_retired.append(handle)

    def clear_public_proxies(self, *, stop_worker: bool = True) -> None:
        """Retire les endpoints publics et arrête le worker (différé)."""
        refresh = getattr(self, "_public_refresh_task", None)
        if refresh is not None and not refresh.done():
            refresh.cancel()
        self._public_refresh_task = None
        old = self._public_worker
        self._public_worker = None
        self._public_signature = ""
        self._public_https_proxies = []
        self._rebuild_https_list()
        if stop_worker:
            self._stop_public_worker(old, delay_s=300.0)

    @staticmethod
    def _public_subnet(value: str) -> str:
        rt = get_runtime()
        public_subnet = rt.public_subnet
        return public_subnet(value)

    def _select_public_rows(self, rows: list, *, max_active: int, max_per_24: int) -> list:
        rt = get_runtime()
        select_public_rows = rt.select_public_rows
        return select_public_rows(rows, max_active=max_active, max_per_24=max_per_24)

    def set_public_proxies(
        self,
        rows: list,
        *,
        max_active: int = 24,
        max_per_24: int = 2,
        isolation: str = "process",
        container_image: str = "python:3.12-slim",
    ) -> int:
        """Démarre le worker isolé et publie ses URLs locales dans le pool.

        Le worker est lancé AVANT le swap : si son démarrage échoue, l'ancien
        pool public reste intact. L'ancien worker est arrêté avec un délai de
        grâce pour laisser finir les requêtes en vol.
        """
        rt = get_runtime()
        json = rt.json
        logger = rt.logger
        urllib = rt.urllib
        max_active = max(1, min(64, int(max_active or 24)))
        max_per_24 = max(1, min(32, int(max_per_24 or 2)))
        mode = "container" if str(isolation or "").strip().lower() in ("container", "docker") else "process"
        image = str(container_image or "python:3.12-slim").strip() or "python:3.12-slim"
        selected = self._select_public_rows(rows, max_active=max_active, max_per_24=max_per_24)
        if not selected:
            self.clear_public_proxies()
            return 0
        known_status = self._load_public_status()
        for row in selected:
            entry = known_status.get(str(row.get("url") or ""))
            if isinstance(entry, dict):
                if not row.get("last_status"):
                    row["last_status"] = int(entry.get("last_status") or 0)
                if not row.get("last_checked_at"):
                    row["last_checked_at"] = float(entry.get("last_checked_at") or 0)
        signature = json.dumps(
            {
                "isolation": mode,
                "image": image,
                "rows": [
                    [str(row["url"]), str(row.get("egress_ip") or "")]
                    for row in selected
                ],
            },
            ensure_ascii=False,
        )
        current = self._public_worker
        alive = False
        if current is not None:
            probe = getattr(current, "is_alive", None)
            if callable(probe):
                try:
                    alive = bool(probe())
                except Exception:
                    alive = False
        if signature == getattr(self, "_public_signature", "") and alive:
            return len(self._public_https_proxies)

        upstreams = {f"p{index}": str(row["url"]) for index, row in enumerate(selected)}
        handle: Any
        if mode == "container":
            from free.public_egress_container import start_worker_container

            handle = start_worker_container(upstreams, image=image)
        else:
            from free.public_egress_worker import start_worker_process

            handle = start_worker_process(upstreams)
        try:
            new_rows = []
            for index, row in enumerate(selected):
                parsed = urllib.parse.urlsplit(str(row["url"]))
                host = parsed.hostname or ""
                port = int(parsed.port or (443 if parsed.scheme == "https" else 80))
                egress = str(row.get("egress_ip") or "").strip()
                new_rows.append(
                    {
                        "url": str(row["url"]),
                        "host": host,
                        "port": port,
                        "username": urllib.parse.unquote(parsed.username) if parsed.username else None,
                        "password": urllib.parse.unquote(parsed.password) if parsed.password else None,
                        "enabled": True,
                        "label": f"public:{egress or host}:{port}",
                        "ipv6": bool(row.get("ipv6")),
                        "egress_ip": egress,
                        "managed": False,
                        "container": "",
                        "image": "",
                        "block": str(row.get("block") or "").strip(),
                        "provider": "public",
                        "transport_url": handle.local_proxy_url(f"p{index}"),
                        "last_status": int(row.get("last_status") or 0),
                        "last_checked_at": float(row.get("last_checked_at") or 0),
                    }
                )
        except Exception:
            handle.stop()
            raise
        old = self._public_worker
        self._public_worker = handle
        self._public_signature = signature
        self._public_https_proxies = new_rows
        self._rebuild_https_list()
        self._seed_public_ledger_proofs()
        self._stop_public_worker(old, delay_s=300.0)
        logger.info(
            "[public-proxies] active=%s isolation=%s worker_port=%s max_per_24=%s",
            len(new_rows),
            mode,
            handle.port,
            max_per_24,
        )
        return len(new_rows)

    def _seed_public_ledger_proofs(self) -> None:
        """[013] Une preuve 200 du catalogue public vaut preuve ledger.

        ``_provider_has_free_bucket('proxies')`` interroge le ledger du jour :
        une IP publique jamais servie y est ``unproven``, donc le provider est
        exclu de la sélection et aucune requête n'y passe — le bucket ne peut
        jamais naître. Verrou circulaire observé en live (``observed=0`` sur
        des centaines de requêtes alors que le catalogue avait une preuve
        200). On enregistre cette preuve réelle via le chemin canonique
        ``note_model_ip`` ; une preuve d'un autre jour UTC n'est pas reportée
        (le ledger est journalier).
        """
        rt = get_runtime()
        time = rt.time
        rows = [
            row
            for row in (getattr(self, "_public_https_proxies", None) or [])
            if int(row.get("last_status") or 0) == 200
        ]
        if not rows:
            return
        cfg = dict(getattr(self, "_public_cfg", None) or {})
        model = str(cfg.get("free_probe_model") or "deepseek-v4.1-flash-free")
        from free.quota_ledger import utc_day

        today = utc_day(time.time())
        by_pid = {
            str(getattr(ep, "pid", "") or ""): ep
            for ep in (getattr(self, "_socks5_eps", None) or [])
            if str(getattr(ep, "provider", "") or "").strip().lower() == "public"
        }
        for row in rows:
            endpoint = by_pid.get(str(row.get("label") or ""))
            if endpoint is None or not getattr(endpoint, "egress_ip", None):
                continue
            try:
                proof_day = utc_day(float(row.get("last_checked_at") or 0))
            except (TypeError, ValueError):
                continue
            if proof_day != today:
                continue
            try:
                self.note_model_ip(model, endpoint, 200)
            except Exception:  # noqa: S112
                continue

    @staticmethod
    def _load_public_feed(path: str) -> list:
        rt = get_runtime()
        _ROOT = rt._ROOT
        json = rt.json
        logger = rt.logger
        os = rt.os
        value = str(path or "").strip()
        if not value:
            return []
        if not os.path.isabs(value):
            value = os.path.join(
                _ROOT,
                value,
            )
        rows: list = []
        try:
            with open(value, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(row, dict):
                        rows.append(row)
        except OSError as exc:
            logger.warning("[public-proxies] feed illisible %s: %s", value, exc)
        return rows

    def set_public_validator(self, callback) -> None:
        """Branche le validateur free réel (opencode) sur le scheduler."""
        self._public_validator = callback if callable(callback) else None

    def _load_public_status(self) -> dict:
        rt = get_runtime()
        json = rt.json
        try:
            with open(self._PUBLIC_STATUS_PATH, encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _persist_public_status(self) -> None:
        rt = get_runtime()
        json = rt.json
        logger = rt.logger
        os = rt.os
        path = self._PUBLIC_STATUS_PATH
        data = {
            str(row.get("url")): {
                "last_status": int(row.get("last_status") or 0),
                "last_checked_at": float(row.get("last_checked_at") or 0),
            }
            for row in self._public_https_proxies
            if row.get("url")
        }
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = f"{path}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False)
            os.replace(tmp, path)
        except OSError as exc:
            logger.debug("[public-proxies] statut non persisté: %s", exc)

    async def revalidate_public_proxies(self) -> int:
        """Re-teste les endpoints publics via le worker et retire les morts.

        Le validateur est fourni par opencode (wire free réel, capture 2.4.1).
        Un 200 ou un 429 garde l'endpoint (429 = bucket épuisé, pas proxy mort) ;
        timeout/403/5xx le retire. Si tout est mort, on conserve l'ancien pool
        plutôt que de le vider.
        """
        rt = get_runtime()
        logger = rt.logger
        time = rt.time
        validator = getattr(self, "_public_validator", None)
        if not callable(validator):
            return len(self._public_https_proxies)
        endpoints = [
            ep
            for ep in self._socks5_eps
            if str(getattr(ep, "provider", "") or "").strip().lower() == "public"
        ]
        if not endpoints:
            return 0
        cfg = dict(getattr(self, "_public_cfg", None) or {})
        try:
            model = str(cfg.get("free_probe_model") or "deepseek-v4.1-flash-free")
            concurrency = int(cfg.get("free_probe_concurrency", 4) or 4)
        except (TypeError, ValueError):
            model, concurrency = "deepseek-v4.1-flash-free", 4
        try:
            statuses = await validator(
                endpoints,
                model=model,
                concurrency=max(1, min(12, concurrency)),
            )
        except Exception as exc:
            logger.warning("[public-proxies] revalidation échouée: %s", exc)
            return len(self._public_https_proxies)
        if not isinstance(statuses, dict):
            return len(self._public_https_proxies)
        quota_body = '{"error":{"type":"FreeUsageLimitError","message":"Free usage limit reached"}}'
        for endpoint in endpoints:
            status = statuses.get(str(getattr(endpoint, "pid", "") or ""))
            if status is None or int(status) not in (200, 429):
                continue
            try:
                # Alimente le health (modèle, IP) ET le journal provider-level :
                # un 429 de revalidation doit retirer l'endpoint de la
                # sélection pour CE modèle, pas seulement du dashboard.
                self.note_model_ip(
                    model,
                    endpoint,
                    int(status),
                    body=quota_body if int(status) == 429 else None,
                )
            except TypeError:
                with contextlib.suppress(Exception):
                    self.note_model_ip(model, endpoint, int(status))
            except Exception:  # noqa: S110
                pass
        now = time.time()
        kept = []
        for row in self._public_https_proxies:
            pid = str(row.get("label") or "")
            status = statuses.get(pid)
            if status is not None:
                row["last_status"] = int(status)
            row["last_checked_at"] = now
            if status is None or int(status) in (200, 429):
                kept.append(row)
        self._persist_public_status()
        if not kept:
            logger.warning("[public-proxies] revalidation: aucun endpoint sain, pool conservé")
            return len(self._public_https_proxies)
        return self.set_public_proxies(
            kept,
            max_active=int(cfg.get("max_active", 24) or 24),
            max_per_24=int(cfg.get("max_per_24", 2) or 2),
            isolation=str(cfg.get("isolation") or "process"),
            container_image=str(cfg.get("container_image") or "python:3.12-slim"),
        )

    def _ensure_public_refresh_ticker(self) -> None:
        rt = get_runtime()
        asyncio = rt.asyncio
        task = getattr(self, "_public_refresh_task", None)
        if task is not None and not task.done():
            return
        cfg = getattr(self, "_public_cfg", None) or {}
        if not bool(cfg.get("enabled", False)):
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._public_refresh_task = asyncio.create_task(self._public_refresh_loop())

    async def _public_refresh_loop(self) -> None:
        rt = get_runtime()
        asyncio = rt.asyncio
        logger = rt.logger
        while not getattr(self, "_closing", False):
            cfg = dict(getattr(self, "_public_cfg", None) or {})
            if not bool(cfg.get("enabled", False)):
                break
            try:
                interval = max(300.0, float(cfg.get("refresh_interval_s", 21600) or 21600))
            except (TypeError, ValueError):
                interval = 21600.0
            try:
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                break
            if getattr(self, "_closing", False):
                break
            cfg = dict(getattr(self, "_public_cfg", None) or {})
            if not bool(cfg.get("enabled", False)):
                break
            # Avec un validateur free réel, on re-teste le pool courant sans
            # recharger le feed (sinon les endpoints morts reviennent à chaque
            # cycle). Le rechargement du feed reste l'action manuelle/API.
            if callable(getattr(self, "_public_validator", None)):
                try:
                    await self.revalidate_public_proxies()
                except Exception as exc:
                    logger.warning("[public-proxies] revalidation feed échouée: %s", exc)
            else:
                try:
                    self.configure_public_proxies(cfg)
                except Exception as exc:
                    logger.warning("[public-proxies] refresh feed échoué: %s", exc)

    def configure_public_proxies(self, cfg: dict) -> None:
        """Applique ``ip_rotation.public_proxies`` (boot et hot-reload)."""
        rt = get_runtime()
        logger = rt.logger
        if not isinstance(cfg, dict):
            return
        self._public_cfg = dict(cfg)
        if not bool(cfg.get("enabled", False)):
            if self._public_worker is not None or self._public_https_proxies:
                self.clear_public_proxies()
            return
        provider = getattr(self, "_public_rows_provider", None)
        if callable(provider):
            # [013] Le catalogue est autoritaire : le feed legacy ne doit pas
            # réinjecter des endpoints non validés lors d'un hot-reload.
            try:
                rows = list(provider() or [])
            except Exception as exc:
                logger.warning("[public-proxies] catalogue indisponible: %s", exc)
                rows = []
            if not rows:
                logger.info("[public-proxies] catalogue sans option usable : pool courant conservé")
                return
        else:
            _raw_rows = cfg.get("proxies")
            rows = (
                _raw_rows
                if isinstance(_raw_rows, list)
                else self._load_public_feed(str(cfg.get("feed_path") or ""))
            )
        if not rows:
            logger.warning("[public-proxies] enabled mais aucune ligne/feed")
            if self._public_worker is not None or self._public_https_proxies:
                self.clear_public_proxies()
            return
        try:
            max_active = int(cfg.get("max_active", 24) or 24)
            max_per_24 = int(cfg.get("max_per_24", 2) or 2)
        except (TypeError, ValueError):
            max_active, max_per_24 = 24, 2
        isolation = str(cfg.get("isolation") or "process").strip().lower()
        container_image = str(cfg.get("container_image") or "python:3.12-slim").strip()
        try:
            self.set_public_proxies(
                rows,
                max_active=max_active,
                max_per_24=max_per_24,
                isolation=isolation,
                container_image=container_image,
            )
        except Exception as exc:
            logger.warning("[public-proxies] démarrage worker impossible: %s", exc)
        else:
            self._ensure_public_refresh_ticker()

    def _rebuild_static_eps(self) -> None:
        """Rebuild the combined static endpoint list (SOCKS5 + HTTPS)."""
        rt = get_runtime()
        HttpsProxyEndpoint = rt.HttpsProxyEndpoint
        Socks5Endpoint = rt.Socks5Endpoint
        rows = [dict(row, scheme="socks5") for row in self._socks5_proxies]
        rows += [dict(row, scheme="https") for row in self._https_proxies]
        old_by_pid = {}
        for ep in self._socks5_eps:
            old_by_pid[ep.pid] = (ep, self._per.get(ep._station))
        # [audit 2026-10-30] SIDs are index-based: a reorder/insert shifts
        # every endpoint. Remove ALL old static state first, then reattach
        # by pid; the old code only pruned removed pids and left duplicate
        # state objects on shifted sids (two proxies sharing a counter).
        for pid, (ep, per) in old_by_pid.items():
            if per is not None:
                self._per.pop(ep._station, None)
        eps = []
        for i, row in enumerate(rows):
            pid = str(row.get("label") or "").strip() or f"{row['host']}:{row['port']}"
            cls = HttpsProxyEndpoint if row.get("scheme") == "https" else Socks5Endpoint
            ep = cls(
                row["host"],
                row["port"],
                username=row.get("username"),
                password=row.get("password"),
                enabled=row.get("enabled", True),
                index=i,
                label=row.get("label"),
                ipv6=bool(row.get("ipv6", False)),
                egress_ip=row.get("egress_ip"),
                managed=bool(row.get("managed", False)),
                container=row.get("container"),
                image=row.get("image"),
                block=row.get("block"),
                provider=row.get("provider"),
                transport_url=row.get("transport_url"),
            )
            ep._quota_per_ip = getattr(self._vpn, "_quota_per_ip", 0)
            old = old_by_pid.get(pid)
            if old is not None and old[1] is not None:
                # Carry counters across the rebuild (same proxy, new sid).
                self._per[ep._station] = old[1]
            eps.append(ep)
        self._socks5_eps = eps
        _valid_sids = {e._station for e in eps}
        for _sid in list(self._per):
            if _sid < 0 and _sid not in _valid_sids:
                self._per.pop(_sid, None)
        if self._socks5_rr >= len(eps) or not eps:
            self._socks5_rr = 0
        if self._https_rr >= len(eps) or not eps:
            self._https_rr = 0
        if self._socks5_current is not None:
            cur_pid = self._socks5_current.pid
            # [Revue 19/08] Re-resolve only to an ENABLED endpoint: a config
            # hot-reload may have toggled the current proxy off — keeping it
            # current would make the stick branch serve a disabled proxy.
            # When the pid disappeared or is disabled, advance round-robin
            # to the next enabled/usable one instead (None if every proxy
            # is disabled — the request falls back to paid).
            self._socks5_current = next((e for e in eps if e.pid == cur_pid and e.enabled), None) or self._socks5_next()

    def rotate_socks5_now(self):
        """[Axe 3.1] Manual rotate — pick the next usable proxy and make it
        current (used by the dashboard rotate endpoint and the GUI throttle).
        Returns the new endpoint, or None when no alternative is usable."""
        if self._socks5_spread_enabled():
            # Already round-robining — a manual turn just advances the cursor.
            self._socks5_sticky = None
            self._socks5_current = self._socks5_next()
            return self._socks5_current
        cur = self._socks5_sticky or self._socks5_current
        ep = self._socks5_next(excluded={cur} if cur is not None else None)
        if ep is None:
            return None
        self._socks5_sticky = ep
        self._socks5_current = ep
        return ep

    # ── Connection / rotation ──────────────────────────────────

    async def ensure_connected(self):
        """Ensure every station is connected (demand-driven, NON-blocking).

        (C6) The request path never awaits a docker operation: a station
        whose tunnel is down gets a BACKGROUND reconnect — throttled per
        station by ``connect_retry_interval`` and serialized through the
        same rotation queue (C4) — and requests fall back to paid
        immediately until it is back. ``connect_next`` can raise
        ``RotationFailed`` (CRITIC(5)): the background task logs it, it
        never propagates into the request path (fail-open by design).
        """
        rt = get_runtime()
        _station_is_up = rt._station_is_up
        if not self._vpn.enabled:
            return
        if self._vpn.proxy_mode == "socks5":
            # [Axe 3.1] socks5 mode: the static proxies have no docker
            # container to reconnect — nothing to ensure (and any docker
            # kick here would violate the "NO docker in socks5 mode"
            # invariant).
            return
        for st in self._stations:
            if st.proxy_mode == "vpn" and not _station_is_up(st):
                self._kick_connect(st)

    def _kick_connect(self, station: VPNManager, forced_pool=None) -> bool:
        """Launch a background reconnect for a down station (C6).

        Throttled per station by ``connect_retry_interval`` (C2) and
        serialized through the same rotation queue as 429 rotations (C4) —
        a reconnect IS a rotation (fresh IP). Never awaited from the
        request path.

        [P0 2026-11-20] Propage le retour de ``_launch_rotation`` : les
        appelants qui marquent ``_draining_stations`` ne doivent le faire que
        si une rotation a réellement été enfilée."""
        rt = get_runtime()
        time = rt.time
        per = self._per_station(station)
        now = time.monotonic()
        if per["last_connect_attempt"] and now - per["last_connect_attempt"] < self._connect_retry_interval:
            return False
        per["last_connect_attempt"] = now
        return bool(self._launch_rotation(station, forced_pool=forced_pool))

    async def _serve_socks5(self, ep, model: str | None):
        """Comptabilise et retourne un endpoint SOCKS5 (WARP/proxy)."""
        rt = get_runtime()
        asyncio = rt.asyncio
        logger = rt.logger
        time = rt.time
        if not getattr(ep, "_egress_probe_attempted", False):
            ep._egress_probe_attempted = True
            try:
                await asyncio.to_thread(ep.refresh_egress, 6.0)
                if ep.egress_ip:
                    logger.info(
                        "[free-ip] %s egress resolved %s",
                        "ipv6" if getattr(ep, "ipv6", False) else "ipv4",
                        ep.egress_ip,
                    )
            except Exception:
                logger.debug(
                    "[free-ip] egress probe failed for %s", ep.pid, exc_info=True
                )
        self._active_station = ep
        per = self._per_station(ep)
        if (
            per["last_quota_per_ip"] is not None
            and per["last_quota_per_ip"] != ep._quota_per_ip
        ):
            logger.info(
                "[free-ip] socks5 quota_per_ip changed %s → %s — resetting request counter",
                per["last_quota_per_ip"],
                ep._quota_per_ip,
            )
            per["request_count"] = 0
        per["last_quota_per_ip"] = ep._quota_per_ip
        async with self._pool_pick_lock:
            per["request_count"] += 1
        self._note_model_request(model, ep)
        self._dirty_state = True
        ep.note_free_request()
        ip = ep.current_ip or ep.pid
        if ip not in per["ip_stats"]:
            per["ip_stats"][ip] = {
                "requests": 0,
                "start": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "server": "socks5",
            }
        per["ip_stats"][ip]["requests"] += 1
        self._socks5_current = ep
        return ep.socks5_url, ep
