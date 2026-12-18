"""[025 T028] Proxys statiques SOCKS5 et HTTPS du pool.

Endpoints statiques SOCKS5/HTTPS : éligibilité, affinité de conversation, sélection round-robin / moins chargée,
configuration set_socks5_proxies / set_https_proxies et reconstruction des listes.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from free.pool._mixin_base import PoolMixinBase

if TYPE_CHECKING:
    from free.pool import HttpsProxyEndpoint, Socks5Endpoint

from free.pool._runtime import get_runtime


class StaticProxyMixin(PoolMixinBase):
    """Proxys statiques SOCKS5 et HTTPS du pool"""

    # [Axe 3.1] Static SOCKS5 proxies (socks5 mode — NO docker is ever
    # touched). The proxy list is an alternative backend to the docker
    # stations: negative sids (-1 - index) keep them outside ``_stations``
    # and ``_launch_rotation``'s ``_station_ids`` guard, so the whole docker
    # rotation/watchdog machinery is inert in socks5 mode.

    def _socks5_enabled_eps(self) -> list:
        return [ep for ep in self._socks5_eps if ep.enabled]

    def _socks5_usable(
        self, ep, *, exclude_approaching: bool, ignore_latency_cool: bool = False,
        model: str | None = None,
    ) -> bool:
        """Like ``_station_usable`` but for a static SOCKS5 endpoint — same
        counters and bad-until checks keyed by its negative sid.

        [Revue 19/08] A DISABLED proxy is never usable: ``_station_usable``
        has no notion of ``enabled`` (it was built for VPNManager), so the
        stick branch of ``on_request`` would otherwise keep serving a proxy
        the operator just toggled off (or re-resolve one disabled by a
        config hot-reload)."""
        if not ep.enabled:
            return False
        return self._station_usable(
            ep,
            exclude_approaching=exclude_approaching,
            ignore_latency_cool=ignore_latency_cool,
            model=model,
        )

    def _socks5_client_usable(self, endpoint) -> bool:
        """WARP/proxy client-usable : sélection + egress réel + santé non parkée.

        Le health strict 2-probes est pensé pour les tunnels Docker. Pour un
        endpoint SOCKS5, la preuve d'egress réelle est la mesure `egress_ip` ;
        on refuse seulement un endpoint en réparation/park ou sans IP.

        [013] Un endpoint **non managed** (proxy public) n'a aucun chemin de
        réparation : un 429 le laisse en ``repairing`` pour toujours, donc le
        compter ``unusable`` figeait ``proxies`` à 0 dans la carte Capacité et
        dans le routage alors qu'une preuve 200 existe. Le verrou réel d'un 429
        est le bucket modèle (``_ledger_usable``/``model_usable``), évalué dans
        ``_station_usable(model=...)`` — pas la santé du tunnel.
        """
        try:
            if not self._socks5_usable(endpoint, exclude_approaching=False):
                return False
        except Exception:
            return False
        egress = str(getattr(endpoint, "egress_ip", "") or "").strip()
        if not egress:
            # ADR-017-01 : une IP sans preuve n'est jamais servie.
            return False
        if not bool(getattr(endpoint, "managed", False)):
            # Pas de réparation possible : la preuve d'egress suffit.
            return True
        try:
            health = self._station_health.get(int(getattr(endpoint, "_station", 0)))
        except Exception:
            health = None
        if health is None:
            # Pas encore de preuve : la sélection reste l'autorité (compat).
            return True
        return str(getattr(health, "state", "")) in ("usable", "probing")

    def pin_socks5_conversation(self, key: str | None, endpoint) -> None:
        """Épingle le gagnant d'un hedge SOCKS5 à sa conversation.

        Sans cela, le tour suivant d'une conversation hedgée repartirait en
        course sur deux stations (et pourrait changer d'egress en cours de
        route). Le hedge ne sert donc qu'au premier tour ; ensuite l'affinité
        normale reprend la main.
        """
        rt = get_runtime()
        time = rt.time
        key = str(key or "").strip()
        if not key or endpoint is None:
            return
        if not getattr(endpoint, "pid", None):
            return
        self._socks5_affinity[key] = (
            str(endpoint.pid),
            time.monotonic() + float(self._socks5_affinity_ttl),
        )
        self._socks5_current = endpoint

    def _socks5_spread_enabled(self) -> bool:
        """Round-robin SOCKS5 seulement si la GUI l'a demandé.

        Trois conditions : le toggle SOCKS5 « rotation auto » est actif, le
        routage `free_parallel` est activé dans la GUI, et son mode est
        `round-robin` (pas `failover`). Sinon on reste sticky sur la station
        courante et on ne bascule qu'en cas de panne/quota.
        """
        if not getattr(self, "_socks5_auto_rotate", False):
            return False
        if not getattr(self, "_free_parallel_enabled", False):
            return False
        return str(getattr(self, "_free_parallel_routing", "round-robin")) == "round-robin"

    def _socks5_least_loaded(self, excluded=None, model: str | None = None) -> Socks5Endpoint | None:
        """Endpoint usable le moins chargé (mode `load-balance` de la GUI).

        Trois passes : seuil de rotation, admission au seuil, puis admission
        d'un endpoint hard-cooled par `latency_rotation` (jamais zéro candidat).
        """
        eps = self._socks5_enabled_eps()
        if not eps:
            return None
        # Respecter la sélection de providers : un pool limité à `proxies`
        # ne doit jamais retomber sur un endpoint WARP (et inversement).
        _providers = [
            str(p or "").strip().lower()
            for p in (getattr(self, "_egress_providers", None) or [])
            if str(p or "").strip() in ("warp", "proxies")
        ]
        if _providers:
            eps = [
                ep
                for ep in eps
                if any(self._provider_matches(ep, p) for p in _providers)
            ]
            if not eps:
                return None
        excluded = excluded or set()
        n = len(eps)
        start = (self._socks5_rr + 1) % n
        for exclude_approaching, ignore_latency_cool in (
            (True, False),
            (False, False),
            (False, True),
        ):
            candidates = []
            for i in range(n):
                idx = (start + i) % n
                ep = eps[idx]
                if ep in excluded:
                    continue
                if not self._socks5_usable(
                    ep,
                    exclude_approaching=exclude_approaching,
                    ignore_latency_cool=ignore_latency_cool,
                    model=model,
                ):
                    continue
                try:
                    per = self._per_station(ep)
                    used = int(per.get("request_count", 0) or 0)
                    inflight = len(per.get("stream_tasks") or ())
                except Exception:
                    used, inflight = 0, 0
                candidates.append((used, inflight, i, idx, ep))
            if candidates:
                candidates.sort(key=lambda row: (row[0], row[1], row[2]))
                chosen = candidates[0]
                self._socks5_rr = chosen[3]
                return chosen[4]
        return None

    def _socks5_pick(self, excluded=None, conversation_key: str | None = None, model: str | None = None):
        """Choisit un endpoint SOCKS5 avec affinité de conversation.

        Une clé de conversation déjà épinglée réutilise la même station tant
        qu'elle reste usable et non exclue. Le TTL est **glissant** : chaque
        tour réarme l'expiration. Si le TTL est dépassé mais que la station
        est toujours saine, elle est réutilisée (spec : « la station existante
        est réutilisée si elle est saine ») ; le failover ne se déclenche que
        si elle est devenue inutilisable.

        Pour les **nouvelles** conversations, le round-robin n'est appliqué
        que si la GUI le demande : toggle SOCKS5 « rotation auto » actif,
        `free_parallel.enabled=true` et `free_parallel.routing=round-robin`.
        En `failover` (ou parallélisation désactivée), on reste sticky sur la
        station courante et on ne bascule qu'en cas de panne/quota.
        """
        rt = get_runtime()
        time = rt.time
        key = str(conversation_key or "").strip()
        now = time.monotonic()
        if key:
            pinned = self._socks5_affinity.get(key)
            if pinned is not None:
                pid, _expires = pinned
                ep = next(
                    (
                        candidate
                        for candidate in self._socks5_enabled_eps()
                        if candidate.pid == pid
                        and candidate not in (excluded or set())
                        and self._socks5_usable(
                            candidate,
                            exclude_approaching=False,
                            model=model,
                        )
                    ),
                    None,
                )
                if ep is not None:
                    self._socks5_current = ep
                    self._socks5_affinity[key] = (
                        ep.pid,
                        now + float(self._socks5_affinity_ttl),
                    )
                    return ep
                self._socks5_affinity.pop(key, None)
        if self._socks5_spread_enabled():
            # La GUI a explicitement coché « round-robin » : strict = compteur
            # 1,2,3…, load-balance/hedge = station la moins chargée.
            self._socks5_sticky = None
            if str(getattr(self, "_free_parallel_mode", "load-balance")) == "strict":
                ep = self._socks5_next(excluded=excluded, model=model)
            else:
                ep = self._socks5_least_loaded(excluded=excluded, model=model)
        else:
            # Failover / parallélisation désactivée / rotation SOCKS5 off :
            # sticky sur le primaire dédié, jamais déplacé par une ancienne
            # conversation épinglée. Bascule uniquement si panne/quota.
            ep = self._socks5_sticky
            enabled_eps = self._socks5_enabled_eps()
            if (
                ep is None
                or ep not in enabled_eps
                or ep in (excluded or set())
                or not self._socks5_usable(
                    ep, exclude_approaching=False, model=model
                )
            ):
                ep = self._socks5_next(excluded=excluded, model=model)
                self._socks5_sticky = ep
        if ep is None and excluded:
            ep = self._socks5_next()
        if ep is not None:
            self._socks5_current = ep
            if key:
                self._socks5_affinity[key] = (
                    ep.pid,
                    now + float(self._socks5_affinity_ttl),
                )
                cutoff = now
                for stale in [
                    k
                    for k, (_pid, exp) in self._socks5_affinity.items()
                    if exp <= cutoff and k != key
                ]:
                    # La clé qui vient d'être épinglée porte une expiration
                    # future ; les autres entrées expirées sont élaguées.
                    self._socks5_affinity.pop(stale, None)
        return ep

    def _socks5_next(self, excluded=None, model: str | None = None) -> Socks5Endpoint | None:
        """Next static proxy in round-robin order, provider-scoped.

        Two passes (like ``_best_station_excluding``): the preferred pass
        skips proxies at/over their rotation threshold, the second pass
        admits them so a request still gets a shot at the free tier instead
        of falling back to paid while every proxy is mid-quota. A third pass
        ignores the latency hard-cool (GUI `latency_rotation`) so a cooled
        fleet still serves instead of returning zero candidates. Advances
        ``_socks5_rr`` to the chosen index so the following request rotates
        on.
        """
        eps = self._socks5_enabled_eps()
        if not eps:
            return None
        # Respecter la sélection de providers : un pool limité à `proxies`
        # ne doit jamais retomber sur un endpoint WARP (et inversement).
        _providers = [
            str(p or "").strip().lower()
            for p in (getattr(self, "_egress_providers", None) or [])
            if str(p or "").strip() in ("warp", "proxies")
        ]
        if _providers:
            eps = [
                ep
                for ep in eps
                if any(self._provider_matches(ep, p) for p in _providers)
            ]
            if not eps:
                return None
        excluded = excluded or set()
        n = len(eps)
        start = (self._socks5_rr + 1) % n
        for exclude_approaching, ignore_latency_cool in (
            (True, False),
            (False, False),
            (False, True),
        ):
            for i in range(n):
                idx = (start + i) % n
                ep = eps[idx]
                if ep in excluded:
                    continue
                if self._socks5_usable(
                    ep,
                    exclude_approaching=exclude_approaching,
                    ignore_latency_cool=ignore_latency_cool,
                    model=model,
                ):
                    self._socks5_rr = idx
                    return ep
        return None

    def _socks5_fallback_next(self, excluded=None) -> Socks5Endpoint | None:
        """Next usable SOCKS5-only endpoint for the vpn-mode fallback tier.

        Explicitly excludes ``HttpsProxyEndpoint`` (a subclass): the HTTPS
        tier has its own selector and its own config flag, and keeping the
        two ordered avoids surprising protocol switches.
        """
        rt = get_runtime()
        HttpsProxyEndpoint = rt.HttpsProxyEndpoint
        eps = [
            ep
            for ep in self._socks5_enabled_eps()
            if not isinstance(ep, HttpsProxyEndpoint)
        ]
        if not eps:
            return None
        excluded = excluded or set()
        n = len(eps)
        start = (self._socks5_fallback_rr + 1) % n
        for i in range(n):
            idx = (start + i) % n
            ep = eps[idx]
            if ep in excluded:
                continue
            if self._socks5_usable(ep, exclude_approaching=False):
                self._socks5_fallback_rr = idx
                return ep
        return None

    def _https_enabled_eps(self) -> list:
        rt = get_runtime()
        HttpsProxyEndpoint = rt.HttpsProxyEndpoint
        return [ep for ep in self._socks5_enabled_eps() if isinstance(ep, HttpsProxyEndpoint)]

    def _https_next(self, excluded=None) -> HttpsProxyEndpoint | None:
        """Next usable HTTPS proxy (third path), or None."""
        eps = self._https_enabled_eps()
        if not eps:
            return None
        excluded = excluded or set()
        n = len(eps)
        start = (self._https_rr + 1) % n
        for i in range(n):
            idx = (start + i) % n
            ep = eps[idx]
            if ep in excluded:
                continue
            if self._socks5_usable(ep, exclude_approaching=False):
                self._https_rr = idx
                return ep
        return None

    def _socks5_any_other(self, ep) -> bool:
        """True when at least one OTHER enabled proxy is usable (C1 guard
        applied to the static list — never bad-mark the last proxy)."""
        for other in self._socks5_enabled_eps():
            if other is ep:
                continue
            if self._station_usable(other, exclude_approaching=False):
                return True
        return False

    def set_socks5_proxies(self, proxies: list) -> None:
        """[Axe 3.1] Replace the static SOCKS5 list from config.yaml
        ``ip_rotation.socks5_proxies``.

        Validates host/port, carries per-proxy request/bad state across the
        rebuild by pid (so a hot-reload keeps counters instead of resetting
        quota walls), prunes the state of removed proxies, resets the
        round-robin cursor and re-resolves the current endpoint by pid.
        """
        rt = get_runtime()
        logger = rt.logger
        new_rows = []
        for row in proxies:
            host = str(row.get("host") or "").strip()
            try:
                port = int(row.get("port"))
            except (TypeError, ValueError):
                port = 0
            if not host or not (1 <= port <= 65535):
                logger.warning("[free-ip] skipping invalid socks5 proxy %r", row)
                continue
            label = str(row.get("label") or row.get("name") or "").strip()
            new_rows.append(
                {
                    "host": host,
                    "port": port,
                    "username": row.get("username"),
                    "password": row.get("password"),
                    "enabled": bool(row.get("enabled", True)),
                    "label": label,
                    # [2026-11-06] WARP IPv4 et IPv6 peuvent partager le même
                    # host:port ; le label + ipv6 les distinguent.
                    "ipv6": bool(row.get("ipv6", False)),
                    "egress_ip": str(row.get("egress_ip") or "").strip(),
                    "managed": bool(row.get("managed", False)),
                    "container": str(row.get("container") or "").strip(),
                    "image": str(row.get("image") or "").strip(),
                    "block": str(row.get("block") or "").strip(),
                    "provider": str(row.get("provider") or "").strip(),
                    "transport_url": str(row.get("transport_url") or "").strip(),
                }
            )
        # Un label vide est autorisé (pid host:port historique), mais deux
        # labels non vides identiques collisionneraient le state/ledger.
        _labels = [row["label"] for row in new_rows if row["label"]]
        if len(_labels) != len(set(_labels)):
            logger.warning("[free-ip] duplicate socks5 label in config; check socks5_proxies")
        self._socks5_proxies = new_rows
        self._rebuild_static_eps()

    def set_https_proxies(self, proxies: list) -> None:
        """Replace the static HTTPS CONNECT proxies (NordVPN ``:89``).

        Rows use the same shape as ``socks5_proxies`` (host, port, username,
        password, enabled). They are kept in a separate list so the operator
        can enable them as a third path without touching the SOCKS5 list.
        """
        rt = get_runtime()
        logger = rt.logger
        new_rows = []
        for row in proxies:
            host = str(row.get("host") or "").strip()
            try:
                port = int(row.get("port"))
            except (TypeError, ValueError):
                port = 0
            if not host or not (1 <= port <= 65535):
                logger.warning("[free-ip] skipping invalid https proxy %r", row)
                continue
            label = str(row.get("label") or row.get("name") or "").strip()
            new_rows.append(
                {
                    "host": host,
                    "port": port,
                    "username": row.get("username"),
                    "password": row.get("password"),
                    "enabled": bool(row.get("enabled", True)),
                    "label": label,
                    "ipv6": bool(row.get("ipv6", False)),
                    "egress_ip": str(row.get("egress_ip") or "").strip(),
                    "managed": bool(row.get("managed", False)),
                    "container": str(row.get("container") or "").strip(),
                    "image": str(row.get("image") or "").strip(),
                    "block": str(row.get("block") or "").strip(),
                    "provider": str(row.get("provider") or "").strip(),
                    "transport_url": str(row.get("transport_url") or "").strip(),
                }
            )
        self._manual_https_proxies = new_rows
        self._rebuild_https_list()

    def _rebuild_https_list(self) -> None:
        """Fusionne les proxys HTTPS manuels et les endpoints publics."""
        self._https_proxies = [*self._manual_https_proxies, *self._public_https_proxies]
        self._rebuild_static_eps()
