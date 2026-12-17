"""[025 T028] Sondes egress VPN et fenêtres de pin/contrôle de ``VPNManager``.

Dé-substitution de ``vpn/manager.py`` (FR-023) : le bloc continu des sondes
egress (SOCKS5/HTTP, IP publique, ``_probe_connect``) et des fenêtres de
pin/contrôle (``_feed_pin_windows``, ``_control_put_countries``,
``_maybe_pin_widen``/``_restore``, ``_note_effective_ok``,
``_secondary_path_active``) est déplacé verbatim dans ``EgressProbeMixin``.
``VPNManager`` hérite du mixin ; les globales de module sont liées à l'appel
via ``vpn._runtime`` (patchs de test actifs).
"""

from __future__ import annotations

from vpn._runtime import get_runtime


class EgressProbeMixin:
    """Sondes egress, fenêtres de pin/contrôle et preuves d'egress (ex-VPNManager)."""

    def _get_probe_client(self):
        """[P3 perf] httpx client RÉUTILISABLE par socks5_url pour les probes
        IP — l'ancien code recréait un AsyncClient (handshake SOCKS5+TLS) par
        GET. Caché par instance ; les vieux clients d'une URL remplacée sont
        fermés en fire-and-forget."""
        rt = get_runtime()
        asyncio = rt.asyncio
        import httpx

        cache = getattr(self, "_probe_clients", None)
        if cache is None:
            cache = {}
            self._probe_clients = cache
        key = self.socks5_url or ""
        c = cache.get(key)
        if c is not None and getattr(c, "is_closed", False):
            c = None
        if c is None:
            c = httpx.AsyncClient(timeout=5, proxy=self.socks5_url or None)
            cache[key] = c
            # borne le cache (rotations multi-URL) — ferme les anciens
            while len(cache) > 4:
                old_url, old_c = next(iter(cache.items()))
                if old_url == key:
                    break
                try:
                    del cache[old_url]
                    asyncio.get_running_loop().create_task(old_c.aclose())
                except Exception:
                    break
        return c

    async def _probe_url(self, url: str, *, per_attempt: float = 2.0) -> str | None:
        """[plan 18/08 §A / prancy-unicorn §2] One bounded IP GET through the
        SOCKS5 tunnel — the parallel unit of get_public_ip. [P3 perf] client
        partagé réutilisable : plus de handshake SOCKS5+TLS par probe.
        [unicorn] per-probe wait_for(min(2.0, budget)) so a stuck SOCKS
        CONNECT (445 s stall) never leaks past httpx timeout=5.
        Returns the IP text (None on any failure)."""
        rt = get_runtime()
        asyncio = rt.asyncio
        logger = rt.logger
        try:
            # cap per attempt at 6s (plan v5 g)
            per_attempt = max(0.5, min(6.0, float(per_attempt or 6.0)))
            client = self._get_probe_client()
            resp = await asyncio.wait_for(client.get(url), timeout=per_attempt)
            ip = resp.text.strip()
            if ip:
                logger.debug("[vpn] probe ok %s via %s", url, self.socks5_url)
            return ip or None
        except TimeoutError:
            logger.debug("[vpn] probe timeout %s (%.1fs) via %s", url, per_attempt, self.socks5_url)
            return None
        except Exception as e:
            logger.debug("[vpn] probe fail %s via %s: %s", url, self.socks5_url, e)
            return None

    @staticmethod
    def _valid_ip(text: object) -> str | None:
        """Garde-fous : un body d'erreur HTML ne doit jamais être commité comme IP."""
        try:
            import ipaddress

            t = str(text or "").strip()
            if not t or len(t) > 64:
                return None
            ipaddress.ip_address(t)
            return t
        except Exception:
            return None

    async def _socks_public_ip(self) -> str | None:
        """Source SOCKS5 : sticky-first + sweep parallèle borné (ex-corps de get_public_ip).

        Sémantique préservée : succès sticky → index inchangé ; succès en
        sweep → index avancé ; échec complet → index reset à 0. Rend None
        quand la chaîne SOCKS est inutilisable (l'orchestrateur essaie
        alors les autres sources).
        """
        rt = get_runtime()
        asyncio = rt.asyncio
        urls = self._ip_check_urls or [self._ip_check_url]
        base = self._ip_check_idx % len(urls)
        # 1) Endpoint sticky seul — le cas nominal (tunnel sain, endpoint up)
        # coûte exactement UN GET.
        ip = await self._probe_url(urls[base])
        if ip:
            return self._valid_ip(ip)
        # 2) Fallback : sweep des AUTRES endpoints en parallèle, budget borné.
        others = [(base + i) % len(urls) for i in range(1, len(urls))]
        if not others:
            self._ip_check_idx = 0
            return None
        try:
            results = await asyncio.wait_for(
                asyncio.gather(*(self._probe_url(urls[j]) for j in others)),
                max(2.0, self._ip_probe_budget),
            )
        except TimeoutError:
            self._ip_check_idx = 0  # sweep annulé → reset, échec total SOCKS
            return None
        for k, j in enumerate(others):
            if k >= len(results):
                break  # cancelled sweep → the total-failure tail
            if results[k]:
                valid = self._valid_ip(results[k])
                if valid:
                    self._ip_check_idx = j
                    return valid
        self._ip_check_idx = 0  # full sweep failed — restart at the top next call
        return None

    async def _http_public_ip(self, budget: float | None = None) -> str | None:
        """Source HTTP-proxy (:8888) : GET ip_check via le proxy HTTP gluetun.

        Couvre le cas Docker Desktop Windows où le serveur SOCKS5 loopback
        refuse les connexions alors que le tunnel porte du trafic (le HTTP
        proxy est la voie d'egress documentée hôte/LAN). Sticky-first puis
        balayage séquentiel borné ; rend None si le proxy HTTP est absent
        ou si rien ne répond.
        """
        rt = get_runtime()
        logger = rt.logger
        try:
            proxy = getattr(self, "proxy_url", None)
        except Exception:
            proxy = None
        if not proxy:
            return None
        urls = list(self._ip_check_urls or []) or [self._ip_check_url]
        try:
            base = int(getattr(self, "_ip_check_idx", 0) or 0) % len(urls)
        except Exception:
            base = 0
        try:
            budget = max(1.0, min(15.0, float(budget if budget is not None else self._ip_probe_budget)))
        except Exception:
            budget = 8.0
        # import LOCAL (convention : httpx stubé en tests via sys.modules).
        try:
            import httpx
        except Exception:
            return None
        ordered = [urls[(base + i) % len(urls)] for i in range(len(urls))]
        per = max(1.0, budget / max(1, len(ordered)))
        for url in ordered:
            try:
                async with httpx.AsyncClient(timeout=per, proxy=proxy) as client:
                    r = await client.get(url, follow_redirects=True)
                if 200 <= r.status_code < 400:
                    valid = self._valid_ip(r.text)
                    if valid:
                        logger.debug("[vpn] probe ok %s via http-proxy", url)
                        return valid
            except Exception:
                continue
        return None

    async def get_public_ip(self) -> str | None:
        """IP publique via 3 sources en rotation (control / SOCKS5 / HTTP-proxy).

        Tries the ordered ``ip_check_urls`` chain (``ip_check_url`` stays
        the legacy alias — entry 1 when no chain is configured), every
        endpoint through the SAME tunnel: resolving outside it would
        falsify rotation validation.
        [P3 perf] endpoint STICKY d'abord en séquentiel (1 seul GET dans le
        cas nominal) ; le sweep parallèle borné par ``ip_probe_budget`` ne
        sert qu'en fallback quand l'endpoint sticky échoue. Le sticky index
        reste la source d'ordre ; un échec complet réinitialise l'index.
        [multi-source 2026-10-24] la PRIORITÉ des sources tourne à chaque
        appel (``_ip_method_idx``) : control (pas d'egress, ~1 s, couvre le
        SOCKS loopback KO), SOCKS (preuve d'egress complète), HTTP-proxy
        (voie documentée Docker Desktop). Une source en panne ne bloque
        plus systématiquement la confirmation d'IP — une IP invalide
        (HTML d'erreur) est rejetée par ``_valid_ip`` et ne finit jamais
        dans ``_current_ip``.
        Returns None only when every source failed — never "unknown" as
        a success value.
        """
        rt = get_runtime()
        logger = rt.logger
        time = rt.time
        try:
            _m = int(getattr(self, "_ip_method_idx", 0) or 0) % 3
        except Exception:
            _m = 0
        try:
            self._ip_method_idx = (_m + 1) % 3
        except Exception:
            pass
        # Ordres tournants : control d'abord 2 fois sur 3 (rapide, sans
        # egress — il couvre le cas SOCKS loopback KO), SOCKS d'abord
        # 1 fois sur 3 (preuve d'egress complète, contrat sticky testé).
        if _m == 1:
            order = ("socks", "control", "http")
        elif _m == 2:
            order = ("control", "http", "socks")
        else:
            order = ("control", "socks", "http")
        try:
            deadline = time.monotonic() + max(2.0, float(self._ip_probe_budget or 20.0))
        except Exception:
            deadline = time.monotonic() + 20.0
        for method in order:
            try:
                remaining = deadline - time.monotonic()
            except Exception:
                remaining = 0.0
            if remaining <= 0.5:
                break
            try:
                if method == "control":
                    ctrl_ip = await self._control_public_ip()
                    valid = self._valid_ip(ctrl_ip) if ctrl_ip else None
                    if valid:
                        logger.debug("[vpn] public IP from control (order=%s)", order)
                        return valid
                elif method == "socks":
                    socks_ip = await self._socks_public_ip()
                    if socks_ip:
                        return socks_ip
                else:
                    http_ip = await self._http_public_ip(budget=remaining)
                    if http_ip:
                        return http_ip
            except Exception:
                continue
        logger.error("[vpn] public IP probe failed on all sources (control/socks/http)")
        return None

    async def _egress_route_ok(self) -> bool:
        """True when this station can actually route egress traffic.

        Prefer the SOCKS5 path (``_socks_egress_ok``). On Docker Desktop
        Windows the loopback SOCKS5 listener can refuse or stall while the
        sibling HTTP proxy on the same tunnel works (live-proven 2026-12-09:
        HTTP ``:8889`` answers while SOCKS5 ``:1081`` times out, and the
        reverse intermittent on ``:1085``). A station whose tunnel carries
        traffic through either gluetun proxy is alive; declaring it dead
        from the SOCKS5 name-resolution failure alone churns healthy
        tunnels and blocks the manager's egress proof.
        """

        try:
            if await self._socks_egress_ok():
                return True
        except Exception:
            pass
        try:
            return bool(await self._http_proxy_egress_ok())
        except Exception:
            return False

    async def _socks_egress_ok(self) -> bool:
        """[graceful-aurora LOT F] Egress SOCKS5 seul (sans fallback).

        Sweep SOCKS5 handshake+CONNECT (``_probe_connect``, pas de GET) sur
        la chaîne ip_check — True dès qu'un endpoint répond. Contrairement à
        ``get_public_ip`` (qui replie sur le control-server), False ici
        signifie vraiment « SOCKS5 KO », même quand le tunnel porte du
        trafic (cas S6 : HTTP-proxy ESTABLISHED + IP via exec, port 1086
        exit 7).
        [2026-09-08] deux passes : 3 s d'abord (mort franche vite
        détectée), puis UNE repasse à 8 s si tous les verdicts sont des
        timeouts — un handshake SOCKS froid via tunnel chargé prend
        1-2,2 s à vide (mesuré 6/6 en prod) et dépasse 3 s en charge,
        ce qui marquait « socks down » des tunnels sains (faux dégradé
        collant, GUI rouge à tort).
        [fiab 09/09] enveloppe GLOBALE : la double-passe historique
        (n×3 s + n×8 s ≈ 44 s à 4 URLs) explosait ``ip_probe_budget``
        (20 s live) et le timeout 2 s de /api/vpn-status — le tick
        restait bloqué en sonde et le dashboard servait du stale. Pire
        cas désormais ≤ budget : passe 1 en n×min(3, budget/n), repasse
        UNIQUE sur le sticky avec le temps RESTANT (> 0,5 s), comme la
        grâce de ``_probe_tunnel_light``."""
        try:
            urls = list(getattr(self, "_ip_check_urls", None) or [self._ip_check_url])
            if not urls:
                return False
            try:
                budget = max(1.0, float(getattr(self, "_ip_probe_budget", 8.0) or 8.0))
            except (TypeError, ValueError):
                budget = 8.0
            n = len(urls)
            base = int(getattr(self, "_ip_check_idx", 0) or 0)
            per_attempt = min(3.0, budget / n)
            all_timeout = True
            for i in range(n):
                try:
                    verdict = await self._probe_connect(urls[(base + i) % n], per_attempt=per_attempt)
                except Exception:
                    continue
                if verdict == "ok":
                    return True
                if verdict != "timeout":
                    all_timeout = False
            if not all_timeout:
                return False
            # Tous timeouts : possible lenteur, pas mort — UNE repasse sur
            # le sticky avec le temps RESTANT (jamais au-delà du budget).
            remaining = budget - n * per_attempt
            if remaining > 0.5:
                try:
                    verdict = await self._probe_connect(urls[base % n], per_attempt=min(8.0, remaining))
                except Exception:
                    verdict = "timeout"
                if verdict == "ok":
                    return True
            return False
        except Exception:
            return False

    def _needs_egress_check(self) -> bool:
        """Doute egress ? (LOT F : ne sonder le SOCKS que sur doute — le
        chemin nominal sain reste à 2 docker-exec, zéro régression perf)."""
        try:
            if bool(getattr(self, "_egress_socks_pending", False)):
                return True
            if int(getattr(self, "_egress_failures", 0) or 0) > 0:
                return True
            if bool(getattr(self, "_server_issue_pending", False)):
                return True
            if self._auth_cooling():
                return True
            if bool(getattr(self, "_auth_repin_needed", False)):
                return True
        except Exception:
            pass
        return False

    def _feed_pin_windows(self, auth_live: bool, issue_live: bool) -> None:
        """[graceful-aurora LOT E] Compteurs resets/AUTH par station (1 h).

        Alimenté ICI (une fois par refresh, jamais dans les scans — sinon
        un même reset vu par 3 scans/tick compterait triple et élargirait
        à tort). Écart documenté vs plan (qui proposait _check_*)."""
        try:
            now = self._now_fn()
            if issue_live:
                store = getattr(self, "_pin_resets_1h", None)
                if store is not None:
                    store.append(now)
                    del store[:-200]
                    while store and now - store[0] > 3600.0:
                        store.pop(0)
            if auth_live:
                store = getattr(self, "_pin_auths_1h", None)
                if store is not None:
                    store.append(now)
                    del store[:-200]
                    while store and now - store[0] > 3600.0:
                        store.pop(0)
        except Exception:
            pass

    _pin_widen_in_flight: dict = {}

    async def _control_put_countries(self, countries: list, timeout: float = 30.0) -> bool:
        """PUT /v1/vpn/settings avec une liste COMPLÈTE de pays (élargissement
        LOT E — sans hostnames : gluetun re-choisit librement). Retourne True
        quand le VPN est revenu ``running`` avant le timeout."""
        rt = get_runtime()
        asyncio = rt.asyncio
        logger = rt.logger
        time = rt.time
        if not bool(getattr(self, "_control_enabled", False)) or not countries:
            return False
        try:
            payload = __import__("json").dumps(
                {"provider": {"server_selection": {"countries": list(countries)}}},
                separators=(",", ":"),
            )
            lines = await self._control_exec("PUT", "/v1/vpn/settings", body=payload, timeout=10)
            if lines:
                first = (lines[0] or "").strip().lower()
                if first not in ("running", ""):
                    logger.warning("[vpn] pin widen rejeté: %s", lines[0][:200])
                    return False
            deadline = time.monotonic() + max(5.0, timeout)
            while time.monotonic() < deadline:
                try:
                    if await self._control_status(retries=1) is True:
                        return True
                except Exception:
                    pass
                await asyncio.sleep(2.0)
            return False
        except Exception as e:
            logger.debug("[vpn] pin widen failed: %s", e)
            return False

    async def _maybe_pin_widen(self) -> None:
        """[graceful-aurora LOT E] Épinglage réversible : station épinglée
        instable (seuils/h) → 30 min en liste complète puis re-pin.

        No-op quand : non épinglée (``_current_country`` None), déjà élargie,
        seuils non atteints, kill-switch (``pin_widen_resets: 999``), control
        désactivé. Stagger : si une AUTRE station vient d'élargir (<
        ``pin_widen_stagger_s``), on saute ce refresh (retry au suivant)."""
        rt = get_runtime()
        VPNManager = rt.VPNManager
        VPNState = rt.VPNState
        logger = rt.logger
        try:
            if float(getattr(self, "_pin_widened_until", 0.0)) > self._now_fn():
                return  # déjà élargie — la restauration vit dans _maybe_pin_restore
            original = getattr(self, "_current_country", None)
            if not original:
                return  # non épinglée (profil S2/S3 sain) → jamais élargie
            full = self._countries_list()
            if len(full) < 2:
                return
            try:
                n_r = sum(1 for t in getattr(self, "_pin_resets_1h", []) if self._now_fn() - t < 3600.0)
                n_a = sum(1 for t in getattr(self, "_pin_auths_1h", []) if self._now_fn() - t < 3600.0)
            except Exception:
                return
            if n_r < int(getattr(self, "_pin_widen_resets", 6)) and n_a < int(getattr(self, "_pin_widen_auths", 8)):
                return
            try:
                stagger = float(getattr(self, "_pin_widen_stagger_s", 60.0))
            except Exception:
                stagger = 60.0
            try:
                now_m = self._now_fn()
                for sid, at in list(VPNManager._pin_widen_in_flight.items()):
                    if sid != getattr(self, "_station", None) and now_m - at < stagger:
                        logger.info(
                            "[vpn] pin widen reporté (station %s vient d'élargir, stagger %.0fs)",
                            sid,
                            stagger,
                        )
                        return
            except Exception:
                pass
            logger.warning(
                "[vpn] pin_widened s%s : %s instable (%d resets/h, %d auths/h) — élargissement %s min vers %s",
                getattr(self, "_station", "?"),
                original,
                n_r,
                n_a,
                getattr(self, "_pin_widen_minutes", 30.0),
                full,
            )
            try:
                VPNManager._pin_widen_in_flight[int(getattr(self, "_station", 0))] = self._now_fn()
            except Exception:
                pass
            if await self._control_put_countries(full, timeout=30.0):
                try:
                    mins = float(getattr(self, "_pin_widen_minutes", 30.0))
                except Exception:
                    mins = 30.0
                self._pin_widen_original = original
                self._current_country = None
                self._pin_widened_until = self._now_fn() + max(600.0, mins * 60.0)
                self._pin_widen_extended = False
                try:
                    self._degraded_reason = "pin-widened"
                    if VPNState.can_transition(self._status, VPNState.DEGRADED):
                        self._set_status(VPNState.DEGRADED)
                except Exception:
                    pass
        except Exception as e:
            logger.debug("[vpn] pin widen skipped: %s", e)

    async def _maybe_pin_restore(self) -> None:
        """[graceful-aurora LOT E] Fin d'élargissement : re-pin du pays
        d'origine, prolongation unique si compteurs toujours hauts, sinon
        escalade ``auth_cooling``."""
        rt = get_runtime()
        logger = rt.logger
        try:
            until = float(getattr(self, "_pin_widened_until", 0.0) or 0.0)
        except Exception:
            return
        if not until or self._now_fn() < until:
            return
        try:
            n_r = sum(1 for t in getattr(self, "_pin_resets_1h", []) if self._now_fn() - t < 3600.0)
            n_a = sum(1 for t in getattr(self, "_pin_auths_1h", []) if self._now_fn() - t < 3600.0)
        except Exception:
            n_r = n_a = 0
        over = n_r >= int(getattr(self, "_pin_widen_resets", 6)) or n_a >= int(getattr(self, "_pin_widen_auths", 8))
        if over and not bool(getattr(self, "_pin_widen_extended", False)):
            try:
                mins = float(getattr(self, "_pin_widen_minutes", 30.0))
            except Exception:
                mins = 30.0
            self._pin_widened_until = self._now_fn() + max(600.0, mins * 60.0)
            self._pin_widen_extended = True
            logger.warning("[vpn] pin widen prolongé une fois (compteurs toujours hauts)")
            return
        original = getattr(self, "_pin_widen_original", None)
        self._pin_widened_until = 0.0
        self._pin_widen_original = None
        self._pin_widen_extended = False
        if over:
            try:
                self._auth_cool_until = self._now_fn() + float(getattr(self, "_ov_auth_cool_s", 300.0))
            except Exception:
                pass
            logger.warning("[vpn] pin widen expiré, toujours instable — escalade auth_cooling")
        if original:
            try:
                if await self._control_pin_country(
                    original,
                    timeout=float(getattr(self, "_control_pin_timeout", 60.0)),
                    catchup=float(getattr(self, "_control_pin_catchup", 0.0)),
                ):
                    self._current_country = original
                    logger.warning("[vpn] pin re-serré sur %s après élargissement", original)
            except Exception as e:
                logger.debug("[vpn] pin restore failed: %s", e)

    def _note_effective_ok(self) -> None:
        """Horodate une preuve d'egress réelle (frontière de guérison).

        [P2] C'est aussi la seule preuve qui met à jour le dernier bon
        serveur/pays/IP : un tunnel qui répond vraiment, pas un statut
        auto-déclaré.
        """
        rt = get_runtime()
        _STATION_AUTH_GUARD = rt._STATION_AUTH_GUARD
        shared_state = rt.shared_state
        time = rt.time
        ts = time.monotonic()
        self._last_effective_ok_at = ts
        # [P0 2026-11-11] A real egress proof is the strongest possible
        # success: drop the AUTH pause/escalation for this transport only. An
        # OpenVPN storm must not keep a healthy WireGuard path paused.
        try:
            _STATION_AUTH_GUARD.clear(transport=self._auth_transport())
        except Exception:
            pass
        # [P2b] Une preuve d'egress réelle clôt la séquence de récupération.
        self._egress_dead_since = None
        self._egress_flip_done = False
        self._egress_recreate_done = False
        try:
            _pool = getattr(shared_state, "free_ip_pool", None)
            if _pool is not None and hasattr(_pool, "clear_egress_park"):
                _pool.clear_egress_park(self)
        except Exception:
            pass
        if getattr(self, "_egress_parked", False):
            # Un egress réel prouve que le park egress n'a plus lieu d'être.
            self._egress_parked = False
            self._parked_until = 0.0
            try:
                self._repair_state.parked_until = 0.0
                self._repair_state.next_retry_at = 0.0
                self._repair_state.action_required = False
            except Exception:
                pass
            self._mark_pool_repaired()
            self._note_pool_health(True, cause="egress-recovered")
        try:
            country = getattr(self, "_current_country", None)
            host = getattr(self, "_current_host", None)
            ip = getattr(self, "_current_ip", None)
            if country or host or ip:
                self._last_good_country = str(country) if country else self._last_good_country
                self._last_good_host = str(host) if host else self._last_good_host
                self._last_good_ip = str(ip) if ip else self._last_good_ip
                self._last_good_at = ts
                self._repair_state.mark_last_good(country=country, host=host, ip=ip, now=ts)
        except Exception:
            pass

    def _secondary_path_active(self) -> bool:
        """Marqueur voie secondaire encore dans sa fenêtre de maintien."""
        rt = get_runtime()
        time = rt.time
        try:
            return time.monotonic() < float(self._secondary_path_issue_until)
        except Exception:
            return False

    async def _probe_tunnel_light(self) -> bool:
        """[plan 18/08 §E1/am.10 / Axe 1.3] Light egress probe — SOCKS5
        handshake + CONNECT to the ip_check endpoint (same chain as
        get_public_ip). NO GET: dead/alive is all we need — _finalize_ip
        does the full check once the tunnel is back. Single authority for
        egress_dead on BOTH stacks: the incident OV tunnel was "connected"
        with no AUTH_FAILED/TLS marker, invisible without a probe. Never
        called without an explicit wait_for budget: an httpx timeout does
        NOT bound the SOCKS5 CONNECT (the 445 s stall bug class).

        [Axe 1.3] Two-phase: phase 1 = quick rotated sweep (per_attempt
        min(3.0, budget)) that distinguishes CONNECT-REFUSED (tunnel dead,
        definitive) from TIMEOUT (tunnel slow — may still be alive). On
        timeout-only failure, phase 2 = one grace attempt (remaining
        budget, only if > 0.5 s) on the sticky-first endpoint before
        declaring death — a slow-but-alive tunnel is no longer bad-marked
        as dead.
        """
        rt = get_runtime()
        VPNManager = rt.VPNManager

        try:
            urls = self._ip_check_urls or [self._ip_check_url]
            # [review F2] the single-endpoint probe would false-death a
            # healthy tunnel when the ip_check endpoint itself is down.
            # Rotated sweep over ALL endpoints, sticky-first, bounded PER
            # attempt: `min(3.0, budget)` keeps the worst case under budget
            # across the sweep (n endpoints × per_attempt).
            per_attempt = min(3.0, self._ip_probe_budget)
            base = self._ip_check_idx
            timeout_seen = False
            for i in range(len(urls)):
                url = urls[(base + i) % len(urls)]
                verdict = await self._probe_connect(url, per_attempt=per_attempt)
                if verdict == "ok":
                    if i > 0:
                        self._ip_check_idx = (base + i) % len(urls)
                    VPNManager._note_effective_ok(self)
                    return True
                if verdict == "timeout":
                    timeout_seen = True
                # "refused"/"error" are definitive — no grace phase for
                # them (full sweep continues; a later endpoint may be ok).
            if timeout_seen:
                # Grace: one attempt on the sticky-first endpoint with the
                # REMAINING budget (leftover > 0.5 s is worth a try). A
                # slow tunnel that answers here was never dead.
                used = len(urls) * per_attempt
                remaining = self._ip_probe_budget - used
                if remaining > 0.5:
                    verdict = await self._probe_connect(urls[(base + 0) % len(urls)], per_attempt=remaining)
                    if verdict == "ok":
                        VPNManager._note_effective_ok(self)
                        return True
            # SOCKS5 probe failed but gluetun may still be healthy — the
            # loopback SOCKS5 server can refuse connections while the tunnel
            # is actually up. Trust gluetun's own control report, then the
            # HTTP proxy (works on Docker Desktop Windows where SOCKS5 loopback
            # is refused) as a last egress liveness signal.
            if await self._control_status() and await self._control_public_ip():
                VPNManager._note_effective_ok(self)
                return True
            if await self._http_proxy_egress_ok():
                VPNManager._note_effective_ok(self)
                return True
            return False
        except Exception:
            return False

    async def _http_proxy_egress_ok(self, retries: int = 2) -> bool:
        """[Axe 1.3 / Docker Desktop Win] Last-resort egress liveness when the
        loopback SOCKS5 server refuses connections (known Docker Desktop
        limitation — see gluetun wiki "Connect a LAN device to Gluetun": the
        HTTP proxy on :8888 is the documented host/LAN egress path, SOCKS5 is
        not). Probes ip_check endpoints through the HTTP CONNECT proxy
        (``self.proxy_url``); a 2xx/3xx response means the tunnel is genuinely
        up and routing egress. Used only as a fallback after the SOCKS5 sweep
        and the gluetun control report both fail.

        [hardening] retries the full URL set to absorb a transient proxy
        ReadTimeout (observed on Docker Desktop Win): a single failed GET must
        not be read as 'tunnel dead' and trigger a needless reboot of a live
        tunnel. Only a *persistent* failure (every attempt on every URL) returns
        False.
        """
        rt = get_runtime()
        asyncio = rt.asyncio
        urls = list(self._ip_check_urls or []) or [self._ip_check_url]
        # import LOCAL volontaire (jamais module-level) : les tests stubent
        # httpx dans sys.modules (test_vpn_freshness._FakeHttpx, piège 4) et
        # un rebind module-level les rendrait aveugles (vrai réseau).
        import httpx

        for _attempt in range(max(1, retries)):
            for url in urls:
                try:
                    async with httpx.AsyncClient(timeout=5, proxy=self.proxy_url) as client:
                        r = await client.get(url, follow_redirects=True)
                    if 200 <= r.status_code < 400:
                        return True
                except Exception:
                    continue
            if _attempt < max(1, retries) - 1:
                await asyncio.sleep(0.3)
        return False

    async def _probe_connect(self, url: str, *, per_attempt: float) -> str:
        """[review F2 + Axe 1.3] One bounded SOCKS5 handshake + CONNECT
        toward ``url``. NO GET: dead/alive is all we need — _finalize_ip
        does the full check once the tunnel is back. Never called without
        an explicit wait_for budget: an httpx timeout does NOT bound the
        SOCKS5 CONNECT (the 445 s stall bug class).

        Returns a VERDICT string instead of bool [Axe 1.3]:
        - "ok"      — CONNECT succeeded (tunnel alive)
        - "refused" — connection refused (definitive dead)
        - "timeout" — slow/unresponsive (may just be slow — grace applies)
        - "error"   — anything else (treated as dead, no grace: the
          classification is structural on type-name/cause-chain so the F2
          tests' fake httpx module (no httpx exception types) still works.
        """
        rt = get_runtime()
        _classify_probe_exc = rt._classify_probe_exc
        asyncio = rt.asyncio
        logger = rt.logger
        time = rt.time
        import httpx

        # warm-avalanche Etape2: GET via socks5 (laisse httpcore[socks] faire SOCKS handshake)
        # Ne jamais utiliser CONNECT via proxy=socks5:// (double sémantique HTTP proxy vs SOCKS)
        # Un seul wait_for (pas de double httpx.Timeout + asyncio.wait_for)
        try:
            # vérifie httpcore[socks] installé, sinon proxy=socks5 ouvre TCP direct (faux positif)
            import httpcore  # noqa: F401

            _has_socks = True
        except ImportError:
            _has_socks = False
            logger.debug("[vpn] httpcore[socks] non installé — probe via socks5 peut être direct")
        # [P2.6+P3.3 perf] réutilise le client poolé (_get_probe_client) — plus de handshake SOCKS5+TLS par probe
        # Le bornage par tentative passe déjà par wait_for(per_attempt) (outer), timeout du client reste 5 s.
        client = self._get_probe_client()
        try:
            # GET via SOCKS (httpcore fait SOCKS handshake + DNS via proxy) — compatible FakeHttpx.send
            resp = await asyncio.wait_for(client.send(httpx.Request("GET", url)), timeout=per_attempt)
            if getattr(resp, "status_code", 200) < 500:
                return "ok"
            return "error"
        except Exception as e:
            verdict = _classify_probe_exc(e)
            # filets supplémentaires pour tunnel mort DNS (second mode)
            _msg = str(e).lower()
            if "server misbehaving" in _msg or "i/o timeout" in _msg:
                verdict = "refused"
            if verdict == "refused" and ("eof" in _msg or "reading header" in _msg):
                try:
                    now = time.time()
                    self._socks5_eof_window.append(now)
                    self._socks5_eof_window = [t for t in self._socks5_eof_window if now - t < 300]
                    self._socks5_eof_count = len(self._socks5_eof_window)
                    if self._socks5_eof_count >= 4:
                        # [stay-with-HTTP] SOCKS5 loopback refusal is EXPECTED on
                        # Docker Desktop Windows — the HTTP proxy egress is the
                        # real path. Only declare egress dead when the HTTP proxy
                        # is ALSO down; otherwise tolerate (don't churn the host's
                        # working tunnel).
                        # getattr x2 (pas self._eof_tolerated_at direct) : l'attribut
                        # n'est posé qu'en cas de burst (mypy has-type sinon).
                        if (
                            not getattr(self, "_eof_tolerated_at", 0)
                            or now - getattr(self, "_eof_tolerated_at", 0) > 300
                        ):
                            logger.warning(
                                "[vpn] socks5 EOF burst x%d station %s — tolerated, HTTP egress check",
                                self._socks5_eof_count,
                                self._station,
                            )
                            self._eof_tolerated_at = now
                        try:
                            if not await self._http_proxy_egress_ok():
                                logger.warning(
                                    "[vpn] socks5 EOF + HTTP egress down station %s — egress dead", self._station
                                )
                                self.arm_egress_watchdog()
                                if self._watchdog_event is not None:
                                    self._watchdog_event.set()
                        except Exception:
                            pass
                except Exception:
                    pass
            return verdict
