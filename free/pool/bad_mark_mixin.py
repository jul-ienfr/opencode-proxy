"""[025 T028] Qualité, bad-marks et rotation des WARP managés.

Rotation anticipée sur perte de débit, TTL de bad-mark par cause, application des bad-marks avec plancher de flotte,
repli providers et rotation des WARP managés épuisés.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from free.pool import Socks5Endpoint
    from vpn.manager import VPNManager

from free.pool._runtime import get_runtime


class PoolBadMarkMixin:
    """Qualité, bad-marks et rotation des WARP managés"""

    def on_quality_completion(self, station: VPNManager, ip: str, *, success: bool = True) -> None:
        """Rotation anticipée sur perte de débit (GUI `quality_rotation`).

        Appelé en fin de flux après `QualityRegistry.observe_completion`.
        Déclencheurs : slow lane (tok/s < floor ou TTFB > plafond après N
        mesures), ou tendance tok/s en baisse. Garde-fous : min_requests,
        anti-flap du moteur latence, et pause si la flotte entière est lente.
        """
        rt = get_runtime()
        Socks5Endpoint = rt.Socks5Endpoint
        logger = rt.logger
        time = rt.time
        cfg = self._quality_rotation
        if not isinstance(cfg, dict) or not cfg.get("enabled"):
            return
        if not success or self.quality is None:
            return
        try:
            sid = int(station._station)
        except Exception:
            return
        ip = str(ip or "unknown")
        try:
            per = self._per_station(station)
            if int(per.get("request_count") or 0) < int(cfg.get("min_requests", 10)):
                return
            _item = self.quality.get(sid, ip)
            if max(int(_item.tps_n), int(_item.ttfb_n)) < int(cfg.get("min_samples", 3)):
                return
        except Exception:
            return
        try:
            slow = self.quality.is_slow_lane(sid, ip)
            trend = self.quality.is_degrading(sid, ip, float(cfg.get("trend_pct", 25.0)))
            ttfb_high = self.quality.is_ttfb_high(sid, ip, float(cfg.get("ttfb_ceiling_ms", 8000.0)))
        except Exception:
            return
        if not (slow or trend or ttfb_high):
            return
        if isinstance(station, Socks5Endpoint) and not getattr(station, "managed", False):
            # Un proxy statique non managé n'a pas d'egress à tourner : la
            # rotation qualité ne peut pas s'appliquer.
            logger.debug(
                "[quality-rotate] %s non managed — rotation ignorée", getattr(station, "pid", "?")
            )
            return
        try:
            _socks5 = bool(getattr(self, "socks5_mode", False))
            if _socks5:
                active = [
                    ep
                    for ep in self._socks5_enabled_eps()
                    if self._socks5_usable(ep, exclude_approaching=False)
                ]
            else:
                active = [
                    s for s in self._stations if self._station_usable(s, exclude_approaching=False)
                ]
        except Exception:
            active = (
                list(self._socks5_enabled_eps())
                if bool(getattr(self, "socks5_mode", False))
                else list(self._stations)
            )
        active_n = max(1, len(active))
        try:
            slow_n = 0
            for s in active:
                _active_ip = getattr(s, "current_ip", None) or getattr(s, "_current_ip", None)
                if _active_ip and self.quality.is_slow_lane(
                    int(s._station), str(_active_ip)
                ):
                    slow_n += 1
        except Exception:
            slow_n = 0
        # Pause si toute la flotte (ou tout sauf une) est lente : le goulot
        # est l'upstream, pas l'IP ; rotationner ne ferait que brûler du quota.
        _guard = max(1, int(cfg.get("global_slow_guard", 2)))
        if slow_n >= max(_guard, active_n - 1):
            logger.debug(
                "[quality-rotate] s%s paused — global slow %d/%d", sid, slow_n, active_n
            )
            return
        _now = time.monotonic()
        _cap = max(0, int(cfg.get("max_per_hour", 6)))
        self._quality_rotations = [t for t in self._quality_rotations if _now - t < 3600.0]
        if _cap and len(self._quality_rotations) >= _cap:
            logger.debug(
                "[quality-rotate] s%s skipped — cap %d/h atteint", sid, _cap
            )
            return
        # Cooldown par station : même si le moteur latence est désactivé (cas
        # par défaut, les deux options sont indépendantes), une station ne
        # peut pas être tournée en boucle sur le même signal lent.
        if not isinstance(getattr(self, "_quality_rot_last_sid", None), dict):
            self._quality_rot_last_sid = {}
        _last_sid = float(self._quality_rot_last_sid.get(sid, 0.0) or 0.0)
        if _last_sid and _now - _last_sid < 600.0:
            logger.debug("[quality-rotate] s%s skipped — cooldown qualité", sid)
            return
        eng = getattr(self, "latency_engine", None)
        _eng_on = bool(getattr(getattr(eng, "cfg", None), "enabled", False))
        if _eng_on and eng is not None and hasattr(eng, "can_soft_rotate"):
            try:
                ok, reason = eng.can_soft_rotate(sid, active_n)
            except Exception:
                ok, reason = True, ""
            if not ok:
                logger.debug("[quality-rotate] s%s skipped — %s", sid, reason)
                return
        self._quality_rotations.append(_now)
        self._quality_rot_last_sid[sid] = _now
        logger.info(
            "[quality-rotate] s%s ip=%s slow=%s trend=%s ttfb=%s req=%d/%d → rotation",
            sid,
            ip,
            slow,
            trend,
            ttfb_high,
            int(per.get("request_count") or 0),
            int(station._quota_per_ip or 0),
        )
        if isinstance(station, Socks5Endpoint):
            # WARP managé : la rotation qualité réutilise le rotateur WARP
            # (même single-flight/cooldown que la rotation quota).
            try:
                started = self._request_warp_rotation(station, "quality")
            except Exception:
                started = False
            logger.info(
                "[quality-rotate] %s rotation WARP %s",
                getattr(station, "pid", "?"),
                "demandée" if started else "non démarrée",
            )
            return
        _geo = getattr(station, "_geo_forced_pool", None)
        if _geo is None:
            self._launch_rotation(station)
        else:
            self._launch_rotation(station, forced_pool=_geo)

    # ── [PC-10 audit 2026-09-08] bad-mark par cause + garde N-2 ──

    def _load_bad_ttl_by_cause(self, cfg: dict) -> None:
        """Charge ``bad_ttl_by_cause`` : cause → TTL secondes (None = legacy).

        Invalide → warning + entrée ignorée (jamais d'écrasement silencieux).
        """
        rt = get_runtime()
        logger = rt.logger
        table: dict = {}
        try:
            raw = (cfg or {}).get("bad_ttl_by_cause")
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if v is None:
                        table[str(k)] = None
                        continue
                    try:
                        table[str(k)] = max(0.0, min(3600.0, float(v)))
                    except (TypeError, ValueError):
                        logger.warning(
                            "[pool-config] bad_ttl_by_cause[%r]=%r invalide — ignoré",
                            k,
                            v,
                        )
        except Exception:
            pass
        self._bad_ttl_by_cause = table

    def _bad_ttl_for(self, cause) -> float:
        """TTL du bad-mark selon la cause ; ``_bad_ttl`` legacy sinon."""
        try:
            table = getattr(self, "_bad_ttl_by_cause", None) or {}
            if cause is not None and cause in table:
                v = table[cause]
                if v is None:
                    return self._bad_ttl
                return max(0.0, float(v))
        except Exception:
            pass
        return self._bad_ttl

    def _pool_floor(self) -> int:
        """Éligibles minimums : max(2, N-2) borné à [1, N] (garde anti-1/6)."""
        try:
            # [audit 2026-10-30] Disabled stations are not part of the floor:
            # 4 stations with 2 disabled used to require 2/2 eligible, so a
            # single 429 forced degraded_override and served the burned IP.
            n = sum(1 for st in self._stations if not getattr(st, "_disabled", False))
        except Exception:
            n = 1
        if n < 1:
            return 1
        return max(1, min(n, max(2, n - 2)))

    def _degraded_rank(self, station) -> int:
        """0 = saine, 1 = servable dégradée (dernier recours au tri).

        [fix 2026-11-01] ``SUSPECT`` (un probe raté, pas encore en réparation)
        reste servable mais ne doit pas passer devant une station ``USABLE``.
        """
        rt = get_runtime()
        degraded_rank = rt.degraded_rank
        return degraded_rank(
            station,
            per_state=getattr(self, "_per", None),
            health_registry=getattr(self, "_station_health", None),
        )

    def _apply_bad_mark(self, target, cause: str) -> None:
        """Pose un bad-mark par cause + garde N-2 (jamais < floor éligibles).

        La station marquée qui ferait passer le pool sous le plancher est
        convertie en « servable dégradé » : le marqueur est posé (traçable
        via bad_cause) mais la station reste servie — dernier recours au
        tri (cf. _degraded_rank). Log ``[pool] invariant_n2``.
        Voie SOCKS5 statique : pas de garde inter-familles (C1 dédié déjà
        appliqué par les appelants), marqueur + cause seulement.
        """
        rt = get_runtime()
        Socks5Endpoint = rt.Socks5Endpoint
        logger = rt.logger
        time = rt.time
        try:
            per = self._per_station(target)
        except Exception:
            return
        try:
            ttl = self._bad_ttl_for(cause)
        except Exception:
            ttl = self._bad_ttl
        _socks5_override = False
        if isinstance(target, Socks5Endpoint) and cause == "timeout":
            # [fiab 2026-11-06] Même garde N-2 que les stations Docker : au
            # plancher, le marqueur reste traçable mais la station continue
            # d'être servie (degraded_override), sinon une vague de timeouts
            # peut encore réduire la flotte à 1 candidat.
            try:
                _enabled = self._socks5_enabled_eps()
                _floor = min(3, max(1, len(_enabled) - 1))
                _healthy = self._socks5_healthy_others(target)
                _socks5_override = _healthy < _floor
            except Exception:
                _socks5_override = False
        per["bad_until"] = time.monotonic() + ttl
        per["bad_cause"] = cause
        per["degraded_override"] = _socks5_override
        self._dirty_state = True
        if isinstance(target, Socks5Endpoint):
            if _socks5_override:
                try:
                    logger.warning(
                        "[pool] invariant_n2 socks5 gardé sur %s (cause=%s) — %d/%d sains",
                        getattr(target, "pid", "?"),
                        cause,
                        self._socks5_healthy_others(target),
                        min(3, max(1, len(self._socks5_enabled_eps()) - 1)),
                    )
                except Exception:
                    pass
            if getattr(target, "managed", False) and (
                cause in ("rate_limit", "quota")
                or (bool(getattr(self, "socks5_mode", False)) and cause == "timeout")
            ):
                try:
                    self._request_warp_rotation(target, cause)
                except Exception:
                    pass
            return
        # [6/6] Un timeout pendant que la station prouve encore des 200
        # (preuves client fraîches, ledger chaud) ne doit JAMAIS la retirer
        # du routage : les signaux tardifs d'une rafale morte la re-marquent
        # en boucle après chaque 200 qui lève le marqueur, et elle clignote
        # non-utilisable alors qu'elle sert. Le compteur d'échecs du ledger
        # gardera la vérité (3 échecs consécutifs = dead) : ici, un 200
        # récent sur l'IP courante vaut preuve de vie — on garde le marqueur
        # traçable mais dégradé (servable en dernier recours), jamais bloquant.
        if cause == "timeout":
            try:
                _cur_ip = str(getattr(target, "current_ip", "") or "").strip()
                _fresh_proof = False
                for _m in ("deepseek-v4.1-flash-free", "muse-ember-1.1-free", "mimo-v2.6-flash-free"):
                    _lok, _lwhy = self._ledger_usable(_m, target)
                    if _lok:
                        _fresh_proof = True
                        break
                if _fresh_proof and _cur_ip:
                    per["degraded_override"] = True
                    try:
                        self.save_pool_state()
                    except Exception:
                        pass
                    return
            except Exception:
                pass
        # Éligibilité APRÈS marque (sans l'override courant : il est recalculé).
        per["degraded_override"] = False
        try:
            elig = sum(1 for st in self._stations if self._station_usable(st, exclude_approaching=False))
        except Exception:
            return
        floor = self._pool_floor()
        if elig < floor:
            per["degraded_override"] = True
            try:
                sid = getattr(target, "_station", "?")
            except Exception:
                sid = "?"
            logger.warning(
                "[pool] invariant_n2 gardé sur s%s (cause=%s) — %d/%d éligibles (plancher %d)",
                sid,
                cause,
                elig,
                len(self._stations),
                floor,
            )
        else:
            per["degraded_override"] = False
        try:
            self.save_pool_state()
        except Exception:
            pass

    def _request_warp_rotation(self, endpoint: Socks5Endpoint, cause: str) -> bool:
        rt = get_runtime()
        logger = rt.logger
        rotator = getattr(self, "_warp_rotator", None)
        if rotator is None:
            return False
        # WARP IPv4 sort d'un pool NAT partagé : recréer le conteneur pour
        # chercher un autre /32 est inefficace et détruit aussi le /64 IPv6
        # unique de la station. La famille IPv6 porte la rotation.
        if bool(getattr(endpoint, "managed", False)) and not bool(
            getattr(endpoint, "ipv6", False)
        ):
            logger.debug(
                "[warp-rotate] skip IPv4 NAT endpoint %s (rotation owned by IPv6 sibling)",
                getattr(endpoint, "label", "?"),
            )
            return False
        return rotator.request_rotation(endpoint, self, self._persist_socks5_egress)

    def _available_fallback_providers(self) -> set[str]:
        """Providers de repli réellement servables (hors WARP/static)."""
        out: set[str] = set()
        try:
            for ep in self._socks5_enabled_eps():
                provider = str(getattr(ep, "provider", "") or "").strip().lower()
                if provider in ("", "warp", "static"):
                    continue
                try:
                    if not self._socks5_usable(ep, exclude_approaching=False):
                        continue
                except Exception:
                    pass
                out.add(provider)
        except Exception:
            return set()
        return out

    def fallback_snapshot(self) -> dict[str, Any]:
        policy = getattr(self, "_fallback_policy", None)
        return policy.snapshot() if policy is not None else {}

    def _other_managed_usable(self, endpoint, ledger) -> bool:
        """Au moins un autre endpoint managé est encore servable.

        Sert à la politique park : on ne parke pas si l'endpoint est le seul
        disponible. Lecture seule, fail-open (True) en cas d'erreur.
        """
        try:
            for other in self._socks5_enabled_eps():
                if other is endpoint or not getattr(other, "managed", False):
                    continue
                if not self._socks5_usable(other, exclude_approaching=False):
                    continue
                try:
                    ip = self._ledger_ip(other)
                    if ip and ledger is not None and ledger.is_exhausted(ip, None):
                        continue
                except Exception:
                    pass
                return True
        except Exception:
            return True
        return False

    def rotate_exhausted_managed(self) -> int:
        """Déclenche la rotation des WARP managés dont le bucket est épuisé.

        Appelé avant la sélection : même si toutes les stations sont déjà
        marquées bad (donc aucune requête ne les touche), la rotation part.
        Politique park : si le reset est proche et qu'un autre endpoint est
        servable, on laisse le ledger parker le bloc au lieu de recréer.
        """
        rt = get_runtime()
        _yaml_get = rt._yaml_get
        logger = rt.logger
        time = rt.time
        if not self._socks5_enabled_eps():
            self._last_rotation_scan = []
            return 0
        if not (
            self.socks5_mode
            or str(getattr(self._vpn, "proxy_mode", "")) in ("vpn", "auto_egress")
        ):
            self._last_rotation_scan = []
            return 0
        started = 0
        scan: list[dict[str, Any]] = []
        eps = self._socks5_enabled_eps()
        try:
            _fallback_cfg = _yaml_get("ip_rotation", "fallback", {}) or {}
            _park_window = float(_fallback_cfg.get("park_window_s", 1800) or 1800)
            _rotation_cap = max(
                1, int(_fallback_cfg.get("max_rotations_per_scan", 2) or 2)
            )
        except Exception:
            _park_window = 1800.0
            _rotation_cap = 2
        _now_wall = time.time()
        managed = [ep for ep in eps if getattr(ep, "managed", False)]
        logger.debug(
            "[warp-rotate] scan mode=%s eps=%d managed=%d",
            getattr(self._vpn, "proxy_mode", "?"),
            len(eps),
            len(managed),
        )
        # Modèles vus par le pool : un (modèle, IP) bloqué après 429 doit
        # tourner la station même si le ledger journalier n'est pas épuisé.
        try:
            _models = {
                str(key[0])
                for key in getattr(self, "_model_ip_health", {})
                if isinstance(key, tuple) and key
            }
        except Exception:
            _models = set()
        try:
            _trial_dead_labels = set(
                (getattr(self, "_trial_dead_labels_cb", None) or (lambda: set()))() or ()
            )
        except Exception:
            _trial_dead_labels = set()
        # [EP-06] Invariant blocs distincts : si deux endpoints managés
        # partagent le même /64 (course de rotation), on garde le premier et
        # on tourne les suivants.
        duplicate_labels: set[str] = set()
        try:
            from free.egress_reconcile import duplicate_bucket_groups

            _groups = duplicate_bucket_groups(list(managed))
            for _labels in _groups.values():
                duplicate_labels.update(_labels[1:])
        except Exception:
            duplicate_labels = set()
        for ep in managed:
            trial_dead = str(getattr(ep, "label", "") or "") in _trial_dead_labels
            duplicate = str(getattr(ep, "label", "") or "") in duplicate_labels
            ledger = None
            raw = ""
            try:
                ledger = self._get_ledger()
                raw = self._ledger_ip(ep)
                exhausted = bool(ledger is not None and raw and ledger.is_exhausted(raw, None))
            except Exception:
                exhausted = False
            model_blocked = False
            _bad_check = getattr(self, "model_ip_bad", None)
            if callable(_bad_check):
                for _mid in _models:
                    try:
                        if _bad_check(_mid, ep):
                            model_blocked = True
                            break
                    except Exception:
                        continue
            per = self._per_station(ep)
            bad_cause = str(per.get("bad_cause") or "")
            try:
                selectable = bool(self._socks5_usable(ep, exclude_approaching=False))
            except Exception:
                selectable = True
            reset_at = 0.0
            parked = False
            if exhausted and ledger is not None and raw:
                try:
                    reset_at = float(ledger.reset_at(raw, None) or 0.0)
                except Exception:
                    reset_at = 0.0
                parked = bool(
                    reset_at > _now_wall
                    and (reset_at - _now_wall) <= _park_window
                    and self._other_managed_usable(ep, ledger)
                )
            logger.debug(
                "[warp-rotate] candidate label=%s exhausted=%s model_blocked=%s "
                "trial_dead=%s duplicate_block=%s selectable=%s bad_cause=%s",
                getattr(ep, "label", "?"),
                exhausted,
                model_blocked,
                trial_dead,
                duplicate,
                selectable,
                bad_cause,
            )
            entry = {
                "label": str(getattr(ep, "label", "") or ""),
                "exhausted": bool(exhausted),
                "model_blocked": bool(model_blocked),
                "trial_dead": bool(trial_dead),
                "duplicate_block": bool(duplicate),
                "selectable": bool(selectable),
                "bad_cause": bad_cause,
                "parked": bool(parked),
                "reset_at": (
                    time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(reset_at))
                    if reset_at > 0
                    else None
                ),
                "next_probe_at": (
                    time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(reset_at))
                    if parked and reset_at > 0
                    else None
                ),
                "requested": False,
                "cause": None,
            }
            scan.append(entry)
            if parked:
                entry["cause"] = "parked"
                continue
            # [mimo 2026-11-06] ``rotation_rejected`` / ``post_rotation_probe``
            # signifient que la dernière IP a été refusée par la sonde quota.
            # Sans ce trigger, la station reste « selectable » sur un bloc dont
            # on sait déjà qu'il répond 429, et aucune rotation ne repart.
            _retry_causes = {"rate_limit", "rotation_rejected", "post_rotation_probe"}
            if (
                not exhausted
                and not model_blocked
                and not trial_dead
                and not duplicate
                and selectable
                and bad_cause not in _retry_causes
            ):
                continue
            try:
                if duplicate:
                    cause = "duplicate_block"
                elif model_blocked:
                    cause = "model_ip"
                elif trial_dead:
                    cause = "trial_dead"
                else:
                    cause = "exhausted"
                entry["cause"] = cause
                # [feature 007] Si un repli gratuit est disponible, on le
                # laisse servir au lieu de recréer WARP : la politique décide
                # et l'endpoint de repli est déjà dans le pool.
                if cause == "exhausted" and getattr(self, "_fallback_policy", None) is not None:
                    try:
                        from free.fallback import FallbackTrigger

                        _decision = self._fallback_policy.evaluate(
                            entry["label"],
                            FallbackTrigger.QUOTA,
                            self._available_fallback_providers(),
                            now=time.time(),
                        )
                        self._last_fallback_decision = _decision.as_dict()
                        entry["fallback"] = _decision.as_dict()
                        if _decision.action == "fallback":
                            entry["cause"] = "fallback"
                            continue
                    except Exception:
                        pass
                # [011] Ne jamais lancer toute la flotte en rotation sur un
                # même scan : chaque rotation recrée un conteneur et le rend
                # momentanément suspect. Deux au plus par scan, le reste part
                # au scan suivant une fois les premiers revenus sains.
                if started >= _rotation_cap:
                    entry["cause"] = f"{cause}_deferred"
                    continue
                if self._request_warp_rotation(ep, cause):
                    entry["requested"] = True
                    started += 1
            except Exception:
                pass
        self._last_rotation_scan = scan
        return started

    def rotation_scan(self) -> list[dict[str, Any]]:
        """Dernier scan de rotation (label + raisons), pour le diagnostic."""
        return list(getattr(self, "_last_rotation_scan", []) or [])
