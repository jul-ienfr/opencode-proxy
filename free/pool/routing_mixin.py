"""[025 T028] Sélection de station et routage des requêtes free.

Persistance SOCKS5, correspondance IP→station, slow lane, _station_usable/_non_routable_reason/usability_report, choix
des meilleures stations et pick_candidates.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from free.pool._mixin_base import PoolMixinBase

if TYPE_CHECKING:
    from vpn.manager import VPNManager

import contextlib

from free.pool._runtime import get_runtime


class PoolRoutingMixin(PoolMixinBase):
    """Sélection de station et routage des requêtes free"""

    def _persist_socks5_egress(self, label: str, egress_ip: str, block: str) -> None:
        rt = get_runtime()
        logger = rt.logger
        if not label or not egress_ip:
            return
        for row in self._socks5_proxies:
            if str(row.get("label") or "") == label:
                row["egress_ip"] = egress_ip
                if block:
                    row["block"] = block
                break
        try:
            from config.settings import yaml_set

            yaml_set("ip_rotation", "socks5_proxies", self._socks5_proxies)
        except Exception as exc:
            logger.warning("[warp-rotate] config persist failed for %s: %s", label, exc)

    def station_for_ip(self, ip: str):
        """Retrouve la station qui a servi une IP (courante ou historique).

        Utilisé pour l'attribution DB quand le ContextVar de l'attempt a déjà
        été réinitialisé au moment du save. Best-effort, sans I/O.
        """
        ip = str(ip or "")
        if not ip:
            return None
        for st in self._stations:
            if str(getattr(st, "current_ip", "") or "") == ip:
                return st
            try:
                per = self._per_station(st)
                if ip in (per.get("ip_stats") or {}):
                    return st
            except Exception:  # noqa: S112
                continue
        return None

    def _fleet_slow_lane(self) -> bool:
        """True quand presque toutes les stations sont en slow lane.

        Dans ce cas, une rotation qualité ne répare rien : l'upstream est
        globalement lent. On évite la tempête de rotations (et la consommation
        du budget NordVPN) en laissant le trafic sur les IP actuelles.
        """
        rt = get_runtime()
        time = rt.time
        try:
            from free.quality import get_quality_registry

            q = get_quality_registry()
            now = time.monotonic()
            stations = [
                st
                for st in self._stations
                if int(getattr(st, "_station", 0) or 0) > 0 and not getattr(st, "_disabled", False)
            ]
            if len(stations) < 2:
                return False
            slow = sum(
                1
                for st in stations
                if q.is_slow_lane(
                    int(getattr(st, "_station", 0) or 0),
                    str(getattr(st, "current_ip", "") or ""),
                    now,
                )
            )
            return slow >= max(2, len(stations) - 1)
        except Exception:
            return False

    def _station_usable(
        self,
        station: VPNManager,
        *,
        exclude_approaching: bool,
        forced_pool=None,
        ignore_latency_cool: bool = False,
        ignore_supervisor_breaker: bool = False,
        model: str | None = None,
        now: float | None = None,
        enforce_reserve: bool = True,
    ) -> bool:
        """A station is usable when its tunnel is up and it is not marked
        bad by a recent 429. ``exclude_approaching`` also rules out stations
        at (or beyond) their rotation threshold (preferred pass) — the
        second pass admits them so the request still gets a shot at the
        free tier instead of falling back to paid while a background
        rotation is in flight.
        [plan v10 §3.6.4 Lot 3] ``ignore_latency_cool`` = passe de secours
        LRU : admet une station dont l'IP courante est hard-cooled quand
        AUCUNE autre n'est disponible (jamais zéro candidat)."""
        rt = get_runtime()
        Socks5Endpoint = rt.Socks5Endpoint
        _reserve_allows = rt._reserve_allows
        _station_is_up = rt._station_is_up
        station_contract = rt.station_contract
        time = rt.time
        if getattr(station, "_disabled", False):
            return False
        # [2026-11-01] Distinct-IP invariant, enforced at selection time too:
        # a boot race can connect two stations to the same server before the
        # manager's `_commit_ip` guard runs (observed s5 == s1 == .90). The
        # higher station id yields to the lower one; the duplicate gets no
        # traffic and will rotate on its next selection.
        _ip = str(getattr(station, "current_ip", "") or "")
        _sid = int(getattr(station, "_station", 0) or 0)
        if _ip and _sid > 0:
            for _other in getattr(self, "_stations", None) or []:
                if _other is station:
                    continue
                _osid = int(getattr(_other, "_station", 0) or 0)
                if 0 < _osid < _sid and str(getattr(_other, "current_ip", "") or "") == _ip:
                    return False
        # [024 T317 / T316] Une IP d'egress `spent` (429 quota, T316) n'est pas
        # servie avant son `reset_at` : passe dure, jamais ré-admise par les
        # passes de secours, de sorte que la chaîne bascule sur WARP/proxys/direct.
        if _ip and _ip in self._spent_egress_ips():
            return False
        # [022 T004] Réserve client : si elle n'est pas vide, seules ses IPs
        # sont servies. Une IP non réservée n'est jamais exposée au client.
        # Le périmètre est celui des stations Docker (`_sid > 0`) : une IP
        # WARP/proxy n'entre jamais dans `client_reserve` (les preuves de la
        # table sont des 200 de chaîne NordVPN, pas des egress SOCKS5). La
        # filtrer rendait toute la jambe WARP « unusable » dès qu'une IP
        # NordVPN était valide, et WARP ne revenait qu'à 0/6 — précisément
        # quand on en a besoin. WARP garde ses propres preuves (egress_ip,
        # bad_until, ledger) plus bas dans cette fonction.
        # `enforce_reserve=False` sert à évaluer la santé/le quota d'une
        # station qui vient de sortir de la réserve : sans cela, elle ne peut
        # plus redevenir `model_usable`, donc le superviseur ne peut plus la
        # réinscrire — verrou mortel observé sur la station 3.
        if enforce_reserve and _sid > 0 and not _reserve_allows(_ip):
            return False
        if forced_pool is not None:
            cc = getattr(station, "_current_country", None) or getattr(station, "current_country", None)
            if cc is None:
                # [audit 2026-10-30] Unknown country must NOT satisfy a strict
                # geo policy. The old code only filtered when cc was known,
                # so with country_rotation:false (cc=None) a request bounded
                # to e.g. meta-muse-spark countries could egress anywhere.
                # Return False so on_request() runs ensure_geo_egress().
                return False
            if cc is not None:
                try:
                    from vpn_manager import _normalize_country as _nc

                    if _nc(cc) not in forced_pool:
                        return False
                except Exception:
                    if cc not in forced_pool:
                        return False
        per = self._per_station(station)
        # [roadmap] Le breaker superviseur est maintenant alimenté par les
        # résultats réels : une station qui accumule des 5xx sort du routage
        # jusqu'à sa demi-ouverture.
        with contextlib.suppress(Exception):
            import shared_state as _ss_br

            _sid = int(getattr(station, "_station", -1))
            if not ignore_supervisor_breaker:
                for _sup in getattr(_ss_br, "station_supervisors", None) or []:
                    if int(getattr(_sup, "station", -2)) == _sid and _sup.breaker_open():
                        return False
        if per.get("bad_until") and time.monotonic() < per["bad_until"]:  # noqa: SIM102
            # [PC-10] servable dégradé : le marqueur est posé mais la garde
            # N-2 impose de continuer à servir (dernier recours au tri).
            if not per.get("degraded_override"):
                return False
        # [PC-9] rotation sans coupure : station en connecting avec une
        # dernière IP saine connue et une rotation récente (<
        # rotation_wait_timeout) → servie sur son ancienne IP (cut-over
        # sans trou). Le bad-mark ci-dessus reste prioritaire.
        try:
            _pc9_status = str(getattr(station, "status", "") or "")
        except Exception:
            _pc9_status = ""
        if _pc9_status == "connecting":
            try:
                _rot_at = per.get("rotation_started_at")
                _last_good = per.get("last_confirmed_ip") or getattr(station, "current_ip", None)
                _grace = max(1.0, float(getattr(self, "_rotation_wait_timeout", 5.0) or 5.0))
            except Exception:
                _rot_at, _last_good, _grace = None, None, 5.0
            if _rot_at is not None and _last_good and (time.monotonic() - _rot_at) < _grace:
                return True
        # [P1] Contrat strict : auth OK, egress vérifié, pas de réparation/park,
        # dernier egress pas trop vieux. Flag OFF = comportement historique.
        # Les endpoints SOCKS5 statiques n'ont ni auth ni tunnel Docker : le
        # contrat station les déclarait tous inutilisables (`usable:false`),
        # donc le pool ne sélectionnait plus aucune station WARP. Leur état
        # est déjà couvert par bad_until/quota ci-dessus.
        _ts = float(now if now is not None else time.monotonic())
        if getattr(self, "_strict_health", False) and not isinstance(station, Socks5Endpoint):
            _h = None
            try:
                _h = self._station_health.get(int(getattr(station, "_station", -1)))
                if _h is not None:
                    _h.resume_if_due(_ts)
            except Exception:
                _h = None
            _ok, _why = station_contract(
                station,
                health=_h,
                now=_ts,
                max_effective_age_s=float(getattr(self, "_max_effective_age_s", 60.0) or 60.0),
            )
            if not _ok:
                return False
        # [graceful-aurora] degraded routable (LOT A/C/F) : up = connected +
        # degraded. Le second-pass LRU reste inchangé (ignore_latency_cool).
        if not _station_is_up(station):
            return False
        # [audit 2026-10-30] Le watchdog peut remettre une station en
        # ``connected`` alors que la sonde egress est morte (control serveur
        # debout, SOCKS/données injoignables). Sans cette garde, le pool
        # envoie du trafic dans un tunnel mort : la requête part en timeout
        # au lieu d'être servie par une autre station. La grâce PC-9
        # ci-dessus reste prioritaire (rotation douce sur l'ancienne IP).
        if str(getattr(station, "_egress_state", "") or "") == "tunnel_down":
            return False
        if not ignore_latency_cool:
            with contextlib.suppress(Exception):
                from latency_rotation import get_engine

                eng = getattr(self, "latency_engine", None) or get_engine()
                cur_ip = str(getattr(station, "current_ip", "") or "")
                # Garde cfg.enabled : un moteur latence désactivé (toggle GUI,
                # état importé…) ne filtre RIEN, même si des cooldowns ont
                # survécu à la purge de update_config.
                if cur_ip and eng.cfg.enabled and eng.ip_hard_cooled(int(station._station), cur_ip):
                    return False
        if exclude_approaching and per["request_count"] >= self._rotation_threshold(station, model):
            return False
        # [P3] Une IP sans quota (ou en quarantaine) n'est jamais sélectionnable
        # pour ce modèle, même en second passage. Le fallback paid/strict gère
        # l'absence de candidat.
        if model is not None and getattr(self, "_quota_enabled", False):
            _qok, _qwhy = self._quota.model_usable(model, station, now=_ts)
            if not _qok:
                return False
        if model is not None:
            _lok, _lwhy = self._ledger_usable(model, station)
            if not _lok:
                return False
        return True

    def _non_routable_reason(self, station, model: str | None = None) -> str | None:
        """[fiabilisation 05/09 Lot 0] Pourquoi ``station`` n'est pas routable
        (base : mêmes branches et même ordre que ``_station_usable`` avec
        ``exclude_approaching=False``, sans ``forced_pool``). ``None`` =
        routable. Lecture seule : aucun effet sur la sélection."""
        rt = get_runtime()
        _reserve_allows = rt._reserve_allows
        _station_is_up = rt._station_is_up
        station_contract = rt.station_contract
        time = rt.time
        try:
            per = self._per_station(station)
        except Exception:
            return "no-per-state"
        with contextlib.suppress(Exception):
            _bu = per.get("bad_until")
            # [PC-10] servable dégradé : marquée mais servie → pas de motif.
            if _bu and time.monotonic() < _bu and not per.get("degraded_override"):
                return f"bad_until {int(_bu - time.monotonic())}s"
        # [PC-9] même grâce que _station_usable : rotation en douceur = routable.
        with contextlib.suppress(Exception):
            if str(getattr(station, "status", "") or "") == "connecting":
                _rot_at = per.get("rotation_started_at")
                _last_good = per.get("last_confirmed_ip") or getattr(station, "current_ip", None)
                _grace = max(1.0, float(getattr(self, "_rotation_wait_timeout", 5.0) or 5.0))
                if _rot_at is not None and _last_good and (time.monotonic() - _rot_at) < _grace:
                    return None
        try:
            _st = str(getattr(station, "status", "unknown") or "unknown")
            if not _station_is_up(station):
                # [graceful-aurora LOT C] cooling sans tunnel → motif dédié.
                try:
                    _cool = station._auth_cooling() if hasattr(station, "_auth_cooling") else False
                except Exception:
                    _cool = False
                if _cool:
                    return "auth-cooling"
                return f"status={_st}"
        except Exception:
            return "status=unknown"
        # [audit watchdog 2026-10-30] Le breaker superviseur n'apparaissait
        # nulle part : le dashboard affichait « routable » alors que le pool
        # refusait la station. Lecture pure (pas de bail consommé).
        with contextlib.suppress(Exception):
            import shared_state as _ss_brr

            _sid_r = int(getattr(station, "_station", -1))
            for _sup_r in getattr(_ss_brr, "station_supervisors", None) or []:
                if int(getattr(_sup_r, "station", -2)) == _sid_r:
                    _ro = getattr(_sup_r, "breaker_open_readonly", None)
                    if callable(_ro) and _ro():
                        return "supervisor-breaker"
                    break
        # [audit 2026-10-30] Même garde que ``_station_usable`` : un statut
        # ``connected`` avec une sonde egress morte n'est pas routable.
        if str(getattr(station, "_egress_state", "") or "") == "tunnel_down":
            return "egress=tunnel_down"
        with contextlib.suppress(Exception):
            from latency_rotation import get_engine

            eng = getattr(self, "latency_engine", None) or get_engine()
            cur_ip = str(getattr(station, "current_ip", "") or "")
            if cur_ip and eng.cfg.enabled and eng.ip_hard_cooled(int(station._station), cur_ip):
                return "latency-hard-cool"
        if getattr(self, "_strict_health", False):
            try:
                _h = self._station_health.get(int(getattr(station, "_station", -1)))
            except Exception:
                _h = None
            _ok, _why = station_contract(
                station,
                health=_h,
                max_effective_age_s=float(getattr(self, "_max_effective_age_s", 60.0) or 60.0),
            )
            if not _ok:
                return _why
        if model and getattr(self, "_quota_enabled", False):
            _qok, _qwhy = self._quota.model_usable(model, station)
            if not _qok:
                return f"quota={_qwhy}"
        if model:
            _lok, _lwhy = self._ledger_usable(model, station)
            if not _lok:
                return f"quota={_lwhy}"
        ip = str(getattr(station, "current_ip", "") or "")
        if ip and ip in self._spent_egress_ips():
            # [T322 / XVIII] Distinguer une IP brûlée par un 429 de format
            # d'une IP dont le quota est réellement épuisé.
            with contextlib.suppress(Exception):
                _prov = self._provider_for_station(station)
                _store = self._ipstate_store()
                _ip_state_record = _store.get(_prov, ip) if (_prov and _store is not None) else None
                if (
                    _ip_state_record is not None
                    and str(getattr(_ip_state_record, "state", "")) == "burned"
                    and not _ip_state_record.reset_elapsed()
                ):
                    return "format=blocked"
            return "quota=quota-blocked"
        if int(getattr(station, "_station", 0) or 0) > 0 and not _reserve_allows(ip):
            return "quota=reserve"
        return None

    def usability_report(self, model: str | None = None) -> dict:
        """[fiabilisation 05/09 Lot 0] N/M routable + raison par station,
        pour le dashboard et le diagnostic « 1 seule station routable ».
        [graceful-aurora LOT F/J] + ``egress_state`` par station."""
        report = {}
        for st in list(self._stations):
            try:
                sid = int(getattr(st, "_station", -1))
            except Exception:
                sid = -1
            try:
                _egr = str(getattr(st, "_egress_state", "unknown") or "unknown")
            except Exception:
                _egr = "unknown"
            report[sid] = {
                "reason": self._non_routable_reason(st, model) or "routable",
                "egress_state": _egr,
            }
        return report

    def _free_parallel_is_rr(self) -> bool:
        """True when free_parallel enabled + routing round-robin (tout mode sauf failover)."""
        return bool(self._free_parallel_enabled) and self._free_parallel_routing == "round-robin"

    def _best_station(self, forced_pool=None, model: str | None = None) -> VPNManager | None:
        """Best station for the next request.

        - enabled==false  → sticky station 1
        - enabled==true + failover → sticky 1..N (premier usable)
        - enabled==true + round-robin + load-balance → least-loaded (min request_count)
        - enabled==true + round-robin + strict → compteur strict 1,2,3… change à chaque requête
        - enabled==true + round-robin + hedge → primaire strict (hedge en course)
        Approaching quota NOT excluded here (dual-clutch géré dans on_request).

        [P3] Avec ``ip_quota.enabled`` + un modèle, la sélection passe par
        ``BestIpSelector`` (quota restant > latence). Sans modèle, le chemin
        historique reste intact (compat tests/dashboard).
        """
        rt = get_runtime()
        _egress_rank = rt._egress_rank
        logger = rt.logger
        random = rt.random
        self._maybe_demote_spare(forced_pool, model)
        _stations_for_pick = self._selection_stations()
        usable = [
            st
            for st in _stations_for_pick
            if self._station_usable(
                st, exclude_approaching=False, forced_pool=forced_pool, model=model
            )
        ]
        _spare_id = int(getattr(self, "_spare_station", 0) or 0)
        if not usable and _spare_id and not getattr(self, "_spare_promoted", False):
            # Toutes les stations actives sont indisponibles : le spare chaud
            # devient la dernière capacité utilisable.
            self._spare_promoted = True
            _stations_for_pick = self._selection_stations()
            usable = [
                st
                for st in _stations_for_pick
                if self._station_usable(
                    st, exclude_approaching=False, forced_pool=forced_pool, model=model
                )
            ]
        if not usable:
            # [P3] Ne jamais ré-admettre une station sans quota via les passes
            # de secours : elles existent pour le breaker/latence, pas pour
            # servir une IP épuisée.
            if model is not None and getattr(self, "_quota_enabled", False):
                return None
            # [fiabilisation 05/09] second pass ignorant le hard-cool latence
            # (miroir de pick_candidates §3.6.5) : sans ça, le chemin
            # on_request (qui passe par _best_station, pas pick_candidates)
            # rendait (None, None) alors qu'une station servable existait —
            # effondrement artificiel N→0/1 sur refroidissement seul.
            usable = [
                st
                for st in _stations_for_pick
                if self._station_usable(
                    st,
                    exclude_approaching=False,
                    forced_pool=forced_pool,
                    ignore_latency_cool=True,
                    model=model,
                )
            ]
        if not usable:
            # [audit watchdog 2026-10-30] Dernier recours : si TOUS les
            # breakers superviseur sont ouverts, refuser toutes les stations
            # rendait (None, None) et coupait la jambe free. Une station
            # encore up doit rester tentable ; son échec réel la remettra en
            # breaker, mais le client obtient une vraie réponse/429.
            usable = [
                st
                for st in _stations_for_pick
                if self._station_usable(
                    st,
                    exclude_approaching=False,
                    forced_pool=forced_pool,
                    ignore_latency_cool=True,
                    ignore_supervisor_breaker=True,
                    model=model,
                )
            ]
        if not usable:
            return None
        # Une seule station par IP : deux stations sur la même IP consomment le
        # même quota et ne doivent jamais être sélectionnées ensemble.
        usable = self._dedupe_by_ip(usable)
        # [P3] Sélection lexicographique par quota restant. En shadow, le
        # calcul est exposé sans changer le routage (P0/P6).
        _best_ip = getattr(self, "_best_ip", None)
        _use_new = True
        _canary_on = False
        try:
            _canary = getattr(self, "_canary", None)
            if _canary is not None and _canary.cfg.enabled:
                _canary_on = True
                _use_new = _canary.use_new(self._total_free_requests)
                if _canary.cfg.shadow:
                    _use_new = False
        except Exception:
            _use_new = True
            _canary_on = False
        if _best_ip is not None and model is not None and (
            getattr(self, "_quota_enabled", False)
            or getattr(self, "_shadow_selector", False)
            or _canary_on
        ):
            try:
                ranked = _best_ip.rank(self._prefer_healthy(usable), model)
            except Exception:
                ranked = []
            if ranked:
                if getattr(self, "_shadow_selector", False):
                    with contextlib.suppress(Exception):
                        logger.info(
                            "[shadow-selector] %s",
                            ranked[0].snapshot(),
                        )
                if _use_new and not getattr(self, "_shadow_selector", False):
                    return ranked[0].station
            elif getattr(self, "_quota_enabled", False) and _use_new:
                return None
        # [roadmap] Sélection par score mesuré quand activée. Le legacy reste
        # le fallback exact (flag OFF, tests, rollback).
        _selector = getattr(self, "selector", None)
        if _selector is not None and _selector.enabled:
            # [audit 2026-10-30] The selector reads station._requests_this_ip,
            # an attribute VPNManager never had: every tie-break saw 0 and
            # station 1 always won. Publish the real per-IP count first.
            for _st in usable:
                with contextlib.suppress(Exception):
                    _st._requests_this_ip = int(self._per_station(_st).get("request_count", 0) or 0)
            chosen = _selector.choose(self._prefer_healthy(usable))
            if chosen is not None:
                return chosen
        if not self._free_parallel_is_rr():
            # failover → sticky 1..N, full d'abord (LOT F second choix).
            usable.sort(key=lambda s: (_egress_rank(s), self._degraded_rank(s), s._station))
            return usable[0]
        # round-robin : selon mode
        if self._free_parallel_mode == "strict":
            usable.sort(key=lambda s: (_egress_rank(s), self._degraded_rank(s), s._station))
            try:
                idx = self._rr_idx % len(usable)
                self._rr_idx = (self._rr_idx + 1) % 1000000
                return usable[idx]
            except Exception:
                return usable[0]
        if self._free_parallel_mode == "hedge":
            # hedge primaire = strict aussi (course)
            usable.sort(key=lambda s: (_egress_rank(s), self._degraded_rank(s), s._station))
            try:
                idx = self._rr_idx % len(usable)
                self._rr_idx = (self._rr_idx + 1) % 1000000
                return usable[idx]
            except Exception:
                return usable[0]
        # load-balance (défaut) → least-loaded, full d'abord (LOT F),
        # [PC-10] saines d'abord, servables dégradées en dernier recours.
        try:
            _full = [st for st in usable if _egress_rank(st) == 0 and self._degraded_rank(st) == 0]
            if not _full:
                _full = [st for st in usable if _egress_rank(st) == 0] or list(usable)
            min_cnt = min(self._per_station(st)["request_count"] for st in _full)
            least = [st for st in _full if self._per_station(st)["request_count"] == min_cnt]
            if len(least) == 1:
                return least[0]
            return random.choice(least)
        except Exception:
            return usable[0]

    def _best_station_excluding(
        self, station: VPNManager, forced_pool=None, model: str | None = None
    ) -> VPNManager | None:
        """Best station other than ``station`` (for an immediate dual-clutch
        switch when the current one approaches quota)."""
        rt = get_runtime()
        _best_station_excluding_impl = rt._best_station_excluding_impl
        _ordered = _best_station_excluding_impl(
            self, station, forced_pool, selector=getattr(self, "selector", None), model=model
        )
        if _ordered is not None and self._is_spare(_ordered):
            self._spare_promoted = True
        return _ordered

    def _best_station_excluding_many(
        self, excluded: set, forced_pool=None, model: str | None = None
    ) -> VPNManager | None:
        """Best station NOT in ``excluded`` (cumulative retries: never
        re-strike an IP/bucket already used in this request's free attempts)."""
        rt = get_runtime()
        _best_station_excluding_many_impl = rt._best_station_excluding_many_impl
        result = _best_station_excluding_many_impl(
            self, excluded, forced_pool, selector=getattr(self, "selector", None), model=model
        )
        if result is not None and self._is_spare(result):
            self._spare_promoted = True
        return result

    def _any_other_usable(self, station: VPNManager, forced_pool=None, model: str | None = None) -> bool:
        """True when at least one OTHER station is usable right now (C1 —
        the "never bad-mark the last standing station" guard)."""
        for st in self._stations:
            if st is station:
                continue
            if self._station_usable(st, exclude_approaching=False, forced_pool=forced_pool, model=model):
                return True
        return False

    def pick_candidates(self, forced_pool=None, model: str | None = None) -> list:
        """[free_parallel] Return up to N usable stations sorted by routing.

        - enabled==false or N==1 → 1 seule (pas de hedge)
        - round-robin → least-loaded d'abord (tri par request_count)
        - failover → ordre 1..N (sticky)
        Filtre bad_until/status/geo via _station_usable(exclude_approaching=False
        si hedge pour brûler 1 slot mais prendre le premier qui répond).
        Borne à N = len(_stations) (1..10). Si N>=2 et enabled+mode hedge,
        l'appelant peut hedger sur len(cands) candidates.

        [2026-11-06] En mode SOCKS5 (`_stations` vide), la même contrat GUI
        s'applique aux endpoints statiques : enabled=false → 1 seul, failover
        → courant d'abord, round-robin+strict → compteur, load-balance/hedge
        → moins chargé d'abord. Sans cette branche, `free_parallel.mode=hedge`
        et `hedge_delay_ms` étaient inertes en SOCKS5.
        """
        rt = get_runtime()
        _egress_rank = rt._egress_rank
        if not self._stations:
            # SOCKS5 mode: same GUI contract as Docker stations. Without
            # this branch `pick_candidates` returned [] and the GUI's
            # `free_parallel.mode=hedge` / `hedge_delay_ms` were silently
            # inert, even though the SOCKS5 hedge path is wired below.
            if not getattr(self, "socks5_mode", False):
                return []
            eps = [
                ep
                for ep in self._socks5_enabled_eps()
                if self._socks5_usable(ep, exclude_approaching=False)
            ]
            if not eps:
                # GUI latency cool : ne jamais rendre zéro candidat si un
                # endpoint existe encore, même hard-cooled.
                eps = [
                    ep
                    for ep in self._socks5_enabled_eps()
                    if self._socks5_usable(
                        ep, exclude_approaching=False, ignore_latency_cool=True
                    )
                ]
            if not eps:
                return []
            if not getattr(self, "_free_parallel_enabled", False):
                cur = getattr(self, "_socks5_current", None)
                return [cur] if cur in eps else [eps[0]]
            routing = str(getattr(self, "_free_parallel_routing", "round-robin"))
            if routing != "round-robin":
                # failover = sticky current first, then config order.
                cur = getattr(self, "_socks5_current", None)
                if cur in eps:
                    eps = [cur] + [ep for ep in eps if ep is not cur]
                return eps
            mode = str(getattr(self, "_free_parallel_mode", "load-balance"))
            if mode == "strict":
                primary = self._socks5_next()
                if primary in eps:
                    eps = [primary] + [ep for ep in eps if ep is not primary]
                return eps
            # load-balance / hedge: least-loaded first.
            positions = {id(ep): i for i, ep in enumerate(eps)}

            def _load(ep):
                try:
                    per = self._per_station(ep)
                    return (
                        int(per.get("request_count", 0) or 0),
                        len(per.get("stream_tasks") or ()),
                        positions.get(id(ep), 0),
                    )
                except Exception:
                    return (0, 0, positions.get(id(ep), 0))

            eps.sort(key=_load)
            return eps
        # if disabled and single station, still return 1 usable (fallback seq)
        # collect usable with exclude_approaching=False (hedge veut même au seuil)
        self._maybe_demote_spare(forced_pool, model)
        _stations_for_pick = self._selection_stations()
        usable = [
            st
            for st in _stations_for_pick
            if self._station_usable(
                st, exclude_approaching=False, forced_pool=forced_pool, model=model
            )
        ]
        _spare_id = int(getattr(self, "_spare_station", 0) or 0)
        if not usable and _spare_id and not getattr(self, "_spare_promoted", False):
            self._spare_promoted = True
            _stations_for_pick = self._selection_stations()
            usable = [
                st
                for st in _stations_for_pick
                if self._station_usable(
                    st, exclude_approaching=False, forced_pool=forced_pool, model=model
                )
            ]
        if not usable:
            # [plan v10 §3.6.5 GARANTIE LRU] toutes hard-cooled/indisponibles →
            # second pass ignorant le cooldown latence : on sert quand même la
            # moins mauvaise (jamais de fallback paid par refroidissement seul).
            # [P3] Mais jamais une IP sans quota.
            if model is not None and getattr(self, "_quota_enabled", False):
                return []
            usable = [
                st
                for st in _stations_for_pick
                if self._station_usable(
                    st,
                    exclude_approaching=False,
                    forced_pool=forced_pool,
                    ignore_latency_cool=True,
                    model=model,
                )
            ]
            if not usable:
                return []
            with contextlib.suppress(Exception):
                from latency_rotation import get_engine

                eng = getattr(self, "latency_engine", None) or get_engine()
                usable.sort(
                    key=lambda st: (
                        _egress_rank(st),
                        eng.cooldown_kind(int(st._station), str(getattr(st, "current_ip", "") or "")) == "hard",
                        st._station,
                    )
                )
            return [usable[0]]
        # Une seule station par IP (quota partagé sinon).
        usable = self._dedupe_by_ip(usable)
        # [P3] Sélection lexicographique quota si activée.
        _best_ip = getattr(self, "_best_ip", None)
        if _best_ip is not None and model is not None and (
            getattr(self, "_quota_enabled", False) or getattr(self, "_shadow_selector", False)
        ):
            try:
                ranked = _best_ip.rank(self._prefer_healthy(usable), model)
            except Exception:
                ranked = []
            if ranked:
                if not getattr(self, "_shadow_selector", False):
                    stations_ranked = [row.station for row in ranked]
                    if not self._free_parallel_enabled:
                        return stations_ranked[:1]
                    return stations_ranked
            elif getattr(self, "_quota_enabled", False):
                return []
        _selector = getattr(self, "selector", None)
        if _selector is not None and _selector.enabled:
            ranked = _selector.rank(self._prefer_healthy(usable))
            if not self._free_parallel_enabled:
                return ranked[:1]
            return ranked
        # if free_parallel disabled, return only best (no hedge)
        if not self._free_parallel_enabled:
            # LOT F : full d'abord même sans parallélisation.
            with contextlib.suppress(Exception):
                usable.sort(key=lambda st: (_egress_rank(st), self._degraded_rank(st), st._station))
            return [usable[0]] if usable else []
        if len(usable) == 1:
            return usable
        # sort according to routing (LOT F : rang egress en tête)
        if self._free_parallel_is_rr():
            # least-loaded first
            with contextlib.suppress(Exception):
                usable.sort(
                    key=lambda st: (_egress_rank(st), self._degraded_rank(st), self._per_station(st)["request_count"])
                )
        else:
            # failover: already in _station order, keep sticky
            usable.sort(key=lambda st: (_egress_rank(st), self._degraded_rank(st), st._station))
        # cap to N (all) — caller may hedge on all, but limit burst to 3 for N=10
        # plan: staggers évite burst simultané; on retourne toutes, l'appelant borne
        return usable
