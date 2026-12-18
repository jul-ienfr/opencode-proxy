"""[025 T028] Catalogue egress, providers et état IP.

Compteurs et inventaire des endpoints, providers (WARP/publics/direct), disjoncteur et buckets libres, état
egress_ip_state (quota dépensé, succès), santé adaptative et sélection du provider.
"""

from __future__ import annotations

import contextlib
from typing import Any

from free.pool._mixin_base import PoolMixinBase
from free.pool._runtime import get_runtime


class EgressProviderMixin(PoolMixinBase):
    """Catalogue egress, providers et état IP"""

    def _provider_matches(self, endpoint, provider: str) -> bool:
        name = str(getattr(endpoint, "provider", "") or "").strip().lower()
        if provider == "warp":
            return name == "warp" or (not name and bool(getattr(endpoint, "managed", False)))
        if provider == "proxies":
            # Un endpoint WARP sans `provider` explicite ne doit jamais être
            # servi comme proxy public : forcer `proxies` renvoyait du WARP.
            if name == "warp":
                return False
            return not (not name and bool(getattr(endpoint, "managed", False)))
        return True

    def duplicate_egress_groups(self, endpoints: list | None = None) -> dict[str, list[str]]:
        """Buckets partagés par plusieurs endpoints actifs (WARP/proxys)."""
        from free.egress_reconcile import duplicate_bucket_groups

        eps = list(endpoints if endpoints is not None else self._socks5_enabled_eps())
        return duplicate_bucket_groups(eps)

    def unique_egress_buckets(self, endpoints: list | None = None) -> int:
        """Nombre de buckets d'egress uniques (pas d'endpoints)."""
        from free.egress_reconcile import unique_bucket_count

        eps = list(endpoints if endpoints is not None else self._socks5_enabled_eps())
        return unique_bucket_count(eps)

    def refresh_socks5_egress(self, *, force: bool = False, timeout_s: float = 6.0) -> list[dict]:
        """Réconcilie l'egress live des endpoints WARP/proxys managés.

        Throttlé à 300 s sauf ``force``. Ne touche pas aux endpoints non
        managés (proxys statiques dont l'IP peut être fixe).
        """
        rt = get_runtime()
        time = rt.time
        now = time.monotonic()
        last = float(getattr(self, "_last_socks5_egress_refresh", 0.0) or 0.0)
        if not force and now - last < 300.0:
            return []
        self._last_socks5_egress_refresh = now
        from free.egress_reconcile import reconcile_endpoint

        results: list[dict] = []
        for endpoint in list(getattr(self, "_socks5_eps", None) or []):
            if not bool(getattr(endpoint, "enabled", True)):
                continue
            if not bool(getattr(endpoint, "managed", False)):
                continue
            try:
                result = reconcile_endpoint(
                    endpoint,
                    persist=self._persist_socks5_egress,
                    timeout_s=timeout_s,
                )
                if result.get("ok") and result.get("reason") == "changed":
                    with contextlib.suppress(Exception):
                        health = self._station_health.get(
                            int(getattr(endpoint, "_station", 0))
                        )
                        if health is not None:
                            health.repair_succeeded()
                results.append(result)
            except Exception:  # noqa: S112
                continue
        return results

    def egress_endpoint_counts(self) -> dict[str, dict[str, int]]:
        """Compte les endpoints WARP/proxys pour le conseiller de capacité."""
        rt = get_runtime()
        _egress_endpoint_counts = rt._egress_endpoint_counts
        return _egress_endpoint_counts(self)

    def provider_request_counts(self) -> dict[str, int]:
        """Requêtes assignées par provider (cumul depuis le démarrage)."""
        rt = get_runtime()
        _provider_request_counts = rt._provider_request_counts
        return _provider_request_counts(self)

    def endpoint_request_counts(self) -> list[dict[str, Any]]:
        """Compteurs par endpoint (cumul) pour détecter un point chaud."""
        rt = get_runtime()
        _endpoint_request_counts = rt._endpoint_request_counts
        return _endpoint_request_counts(self)

    def endpoint_inventory(self) -> list[dict[str, Any]]:
        """Inventaire des endpoints WARP/proxys pour la carte Capacité.

        ``index`` est l'index de la ligne dans ``_socks5_proxies``, donc
        directement utilisable par ``/api/vpn/socks5/toggle``.
        """
        rt = get_runtime()
        HttpsProxyEndpoint = rt.HttpsProxyEndpoint
        out: list[dict[str, Any]] = []
        for fallback_index, endpoint in enumerate(
            list(getattr(self, "_socks5_eps", None) or [])
        ):
            if isinstance(endpoint, HttpsProxyEndpoint):
                continue
            try:
                index = -1 - int(getattr(endpoint, "_station", -1))
            except (TypeError, ValueError):
                index = fallback_index
            if index < 0:
                index = fallback_index
            provider = "warp" if self._provider_matches(endpoint, "warp") else "proxies"
            usable = False
            try:
                usable = bool(self._socks5_usable(endpoint, exclude_approaching=False))
            except Exception:
                usable = bool(getattr(endpoint, "enabled", False))
            out.append(
                {
                    "index": index,
                    "provider": provider,
                    "label": str(
                        getattr(endpoint, "label", "")
                        or getattr(endpoint, "pid", "")
                        or ""
                    ),
                    "host": str(getattr(endpoint, "host", "") or ""),
                    "port": int(getattr(endpoint, "port", 0) or 0),
                    "enabled": bool(getattr(endpoint, "enabled", False)),
                    "usable": usable,
                    "egress_ip": str(getattr(endpoint, "egress_ip", "") or ""),
                    "managed": bool(getattr(endpoint, "managed", False)),
                }
            )
        return out

    def _socks5_pick_for(
        self, provider: str | None, *, excluded=None, conversation_key: str | None = None,
        model: str | None = None,
    ):
        """Choisit un endpoint SOCKS5 du provider demandé (warp/proxies)."""
        if provider not in ("warp", "proxies"):
            return self._socks5_pick(
                excluded=excluded, conversation_key=conversation_key, model=model
            )
        key = str(conversation_key or "").strip()
        excluded_set = set(excluded or ())
        for _ in range(len(self._socks5_enabled_eps()) + 1):
            ep = self._socks5_pick(
                excluded=excluded_set, conversation_key=conversation_key, model=model
            )
            if ep is None:
                return None
            if self._provider_matches(ep, provider):
                return ep
            excluded_set.add(ep)
            if key:
                self._socks5_affinity.pop(key, None)
            conversation_key = None
        return None

    def set_egress_config(
        self,
        *,
        providers: list[str] | None = None,
        strategy: str | None = None,
        weights: dict[str, int] | None = None,
    ) -> None:
        if providers is not None:
            self._egress_providers = [
                str(p or "").strip().lower() for p in providers if str(p or "").strip()
            ]
        if strategy in ("fallback", "balance"):
            self._egress_strategy = strategy
        if isinstance(weights, dict):
            self._egress_weights = {
                str(k).strip().lower(): max(0, int(v))
                for k, v in weights.items()
                if str(k).strip()
            }
        self._egress_swrr.reset()

    def _provider_recently_refused(
        self, provider: str, *, now: float | None = None, window_s: float = 300.0
    ) -> bool:
        """Provider-level circuit breaker from real upstream outcomes.

        A fresh IP is not always a fresh bucket: when every recent attempt
        from one provider returned 429 and none returned 200, its ranges are
        refused upstream. Rotating inside it only burns time and auth.
        """
        rt = get_runtime()
        time = rt.time
        log = getattr(self, "_egress_outcome_log", None) or ()
        # Entries are stamped with time.monotonic() by _note_egress_outcome.
        ts = time.monotonic() if now is None else float(now)
        attempts = 0
        ok = 0
        for entry in list(log):
            try:
                created_at, name, status = entry
            except (TypeError, ValueError):
                continue
            if str(name) != provider:
                continue
            try:
                if ts - float(created_at) > window_s:
                    continue
            except (TypeError, ValueError):
                continue
            attempts += 1
            if int(status) == 200:
                ok += 1
        return attempts >= 3 and ok == 0

    def _provider_has_free_bucket(
        self, provider: str, excluded=None, model: str | None = None
    ) -> bool:
        """Un provider a-t-il au moins un bucket non bloqué pour ce modèle ?

        La simple santé du tunnel ne suffit pas : une station peut être
        « usable » mais avoir son bucket (modèle, IP) en quarantaine. Sans ce
        filtre, le préflight voit une capacité globale et le client reçoit un
        429 alors qu'un autre provider (WARP/public) est sain.
        """
        if self._provider_recently_refused(provider):
            # The upstream refused every recent request from this provider:
            # its IP ranges are burned even though individual buckets still
            # look pending. Do not pin a client request on it.
            return False
        excluded = excluded or set()
        if provider == "nordvpn":
            for station in list(getattr(self, "_stations", None) or []):
                if station in excluded:
                    continue
                try:
                    if not self._station_usable(station, exclude_approaching=False):
                        continue
                    if model:
                        if self.model_ip_block_remaining(model, station) > 0:
                            continue
                        if not self.model_bucket_usable(model, station):
                            continue
                        # [2026-11-30] Le bootstrap de preuve est cassé par
                        # construction : exiger une preuve CLIENT pour choisir
                        # NordVPN, alors que la preuve client ne peut naître que
                        # d'une requête routée vers NordVPN, crée un cercle
                        # vicieux dès que WARP existe. `model_bucket_usable` est
                        # déjà adossé à un vrai 200 (sonde free-gate du
                        # catalogue) : c'est une preuve suffisante pour
                        # l'éligibilité du provider. La première requête cliente
                        # qui passe produira ensuite la preuve `client_usable`.
                    return True
                except Exception:  # noqa: S112
                    continue
            return False
        if provider in ("warp", "proxies"):
            for endpoint in self._socks5_enabled_eps():
                if endpoint in excluded or not self._provider_matches(endpoint, provider):
                    continue
                try:
                    if not self._socks5_usable(endpoint, exclude_approaching=False):
                        continue
                    if model:
                        if self.model_ip_block_remaining(model, endpoint) > 0:
                            continue
                        if not self.model_bucket_usable(model, endpoint):
                            continue
                    return True
                except Exception:  # noqa: S112
                    continue
            return False
        return True

    def _direct_allowed(self) -> bool:
        """[022 T008] Le direct n'est utilisé que s'il est explicitement permis.

        ``proxy_mode=direct`` (choix opérateur) ou ``direct_allowed=1`` (GUI /
        ``DIRECT_ALLOWED``). Sinon le provider `direct` est ignoré, même s'il
        figure dans la liste configurée.
        """

        with contextlib.suppress(Exception):
            from free.reserve_settings import get_bool

            if get_bool("direct_allowed", False):
                return True
        try:
            return (
                str(getattr(self._vpn, "proxy_mode", "") or "").lower()
                == "direct"
            )
        except Exception:
            return False

    def _available_egress_providers(
        self, excluded=None, model: str | None = None
    ) -> list[str]:
        out: list[str] = []
        for name in self._egress_providers:
            if name in ("nordvpn", "warp", "proxies"):
                if self._provider_has_free_bucket(name, excluded, model=model):
                    out.append(name)
            elif name == "direct" and self._direct_allowed():
                out.append(name)
        return out

    def _provider_for_sid(self, sid: int) -> str:
        if sid > 0:
            return "nordvpn"
        try:
            endpoints = self._socks5_enabled_eps()
        except Exception:
            return ""
        for endpoint in endpoints:
            try:
                if int(getattr(endpoint, "_station", 0) or 0) != sid:
                    continue
            except (TypeError, ValueError):
                continue
            try:
                return "warp" if self._provider_matches(endpoint, "warp") else "proxies"
            except Exception:
                return "proxies"
        return ""

    def _provider_for_station(self, station) -> str:
        provider = str(getattr(station, "provider", "") or "").strip().lower()
        if provider == "public":
            return "proxies"
        if provider in ("warp", "nordvpn", "proxies", "direct"):
            return provider
        try:
            return self._provider_for_sid(int(getattr(station, "_station", 0) or 0))
        except Exception:
            return ""

    def _note_egress_outcome(self, station, status: int) -> None:
        """Fail-soft : les pools hermétiques de tests n'ont pas ce journal."""
        rt = get_runtime()
        deque = rt.deque
        time = rt.time
        try:
            provider = self._provider_for_station(station)
            if not provider:
                return
            log = getattr(self, "_egress_outcome_log", None)
            if log is None:
                log = deque(maxlen=512)
                self._egress_outcome_log = log
            log.append((time.monotonic(), provider, int(status)))
        except Exception:
            return

    def _ipstate_store(self):
        """Store ``egress_ip_state`` du pool — injectable pour les tests.

        Défaut hors test : le singleton de production. Sous pytest sans store
        injecté, on n'écrit rien : les bases de test ne doivent pas polluer
        ``registry.db`` (même garde que ``QuotaLedger.__post_init__``). Un test
        qui veut exercer ce chemin injecte ``pool._ipstate_store_override``.
        """
        override = getattr(self, "_ipstate_store_override", None)
        if override is not None:
            return override
        with contextlib.suppress(Exception):
            from core.testing import under_test

            if under_test():
                return None
        try:
            from free import ip_state as _ipstate

            return _ipstate.store()
        except Exception:
            return None

    def _note_ip_state_quota(
        self,
        model,
        station,
        ip,
        body,
        error_type: str,
        retry_after,
        *,
        format_ok: bool = True,
        status: int | None = None,
    ) -> None:
        """[024 Phase 1.5 / T316] Un 429 quota marque l'IP ``spent`` (principe IV).

        Écrit dans ``egress_ip_state`` (lu par ``wire_admission.admit_ip``) :
        l'IP est refusée jusqu'à son ``reset_at``. Idempotent, fail-soft ; ne
        s'applique qu'à un vrai quota (``FreeUsageLimitError``), jamais à un 429
        transitoire.
        """
        rt = get_runtime()
        time = rt.time
        try:
            quota = str(error_type or "") == "FreeUsageLimitError" or (
                body is not None and "free usage limit" in str(body).lower()
            )
            is_429 = int(status or 0) == 429
            # [T322 / XVIII] Sur un wire NON vérifié, un 429 ne prouve ni le
            # quota ni le format : on ne touche pas à l'état de l'IP (c'est
            # notre requête qu'il faut corriger). C'est la leçon des 181 faux
            # burns. Un `FreeUsageLimitError` sur un wire vérifié reste un
            # quota ; un rejet de forme explicite (`FreeTierError`…) sur un
            # wire vérifié brûle l'IP 24 h.
            if is_429 and not format_ok:
                return
            is_format = False
            if is_429 and format_ok:
                try:
                    from free.classify_429 import FORMAT, classify_429 as _classify_429  # noqa: I001

                    _verdict = _classify_429(
                        429, body=body, ip_proven=True, wire_fp_match=True
                    )
                    is_format = str(_verdict.cls) == str(FORMAT)
                except Exception:
                    is_format = False
            if not (quota or is_format):
                return
            ip_s = str(ip or "").strip() or str(
                getattr(station, "current_ip", "") or ""
            ).strip()
            if not ip_s:
                return
            provider = self._provider_for_station(station)
            if not provider:
                return
            store = self._ipstate_store()
            if store is None:
                return
            if is_format:
                store.note_format_burn(
                    provider,
                    ip_s,
                    reason=f"format 429 ({model})",
                )
                return
            if not quota:
                return
            # [correctif Muse Ember 2026-12-15] Même échéance que le
            # ledger : Retry-After explicite du provider, sinon parc
            # court de re-test (120 s) juste après un 200 récent,
            # sinon reset journalier (prochain 00:00 UTC). Sans ce
            # alignement, une IP « spent » restait exclue jusqu'à
            # minuit UTC alors même que le ledger la ré-testait.
            try:
                _ra_spent = float(retry_after or 0.0)
            except (TypeError, ValueError):
                _ra_spent = 0.0
            _now_spent = time.time()
            _recent_ok = False
            try:
                _st_spent = self._model_ip_state(model, station, ip_s)
                _last_ok_spent = float(_st_spent.get("last_ok_at") or 0.0)
                _recent_ok = _last_ok_spent > 0 and (
                    time.monotonic() - _last_ok_spent
                ) <= 300.0
            except Exception:
                _recent_ok = False
            if _ra_spent <= 0 and _recent_ok:
                reset_at = _now_spent + 120.0
            else:
                try:
                    from free.quota_ledger import provider_reset_at as _pra_spent

                    reset_at = _pra_spent(_ra_spent, now=_now_spent)
                except Exception:
                    from free.classify_429 import next_utc_midnight

                    reset_at = (
                        _now_spent + _ra_spent
                        if _ra_spent > 0
                        else next_utc_midnight()
                    )
            store.note_quota(
                provider,
                ip_s,
                reset_at=reset_at,
                reason=f"client 429 quota ({model})",
            )
        except Exception:
            return

    def _clear_ip_state_quota_on_success(self, station, ip) -> None:
        """[024 option 2] Un 200 réel lève un ``spent`` périmé (principe VII).

        Le ledger efface déjà l'exhaustion sur un 200 observé ; ``egress_ip_state``
        doit suivre, sinon la barrière dure T317 (``_spent_egress_ips``) continue
        d'exclure une IP qui vient de répondre 200 — la preuve de qualification
        serait annulée par un 429 antérieur. Retour à ``unproven`` (jamais
        directement ``proven`` sans ``wire_fp``), idempotent et fail-soft.
        """
        try:
            ip_s = str(ip or "").strip() or str(
                getattr(station, "current_ip", "") or ""
            ).strip()
            if not ip_s:
                return
            provider = self._provider_for_station(station)
            if not provider:
                return
            store = self._ipstate_store()
            if store is None:
                return
            current = store.get(provider, ip_s)
            # [T322 / XVIII] Un 200 avec wire validé lève aussi la quarantaine
            # `burned` (24 h), pas seulement un `spent` de quota.
            if current is None or str(getattr(current, "state", "")) not in (
                "spent",
                "burned",
            ):
                return
            from free.ip_state import UNPROVEN

            store.transition(provider, ip_s, UNPROVEN, reason="observed 200 proof")
            self._spent_egress_cache = None
        except Exception:
            return

    def _spent_egress_ips(self, *, now: float | None = None) -> set[str]:
        """[024 T317 / T316] IPs d'egress ``spent`` non expirées.

        Une IP dont le quota est épuisé (429, T316) n'est pas servie avant son
        ``reset_at`` : la sélection la refuse et la chaîne bascule sur
        WARP/proxys/direct. Cache 2 s. ``None`` (aucun store — sous pytest sans
        override) → ensemble vide : aucun effet sur les tests hermétiques.
        """
        rt = get_runtime()
        time = rt.time
        ts = time.time() if now is None else now
        cached = getattr(self, "_spent_egress_cache", None)
        if cached is not None:
            with contextlib.suppress(Exception):
                expires, cached_ips = cached
                if ts < float(expires):
                    return set(cached_ips)
        store = self._ipstate_store()
        if store is None:
            self._spent_egress_cache = (ts + 2.0, frozenset())
            return set()
        ips: set[str] = set()
        with contextlib.suppress(Exception):
            for st in store.list():
                # [T322 / XVIII] `burned` = 429 de format sur IP non prouvée :
                # exclue au moins 24 h, exactement comme une IP `spent`.
                if str(getattr(st, "state", "")) not in ("spent", "burned"):
                    continue
                with contextlib.suppress(Exception):
                    if st.reset_elapsed(ts):
                        continue
                ip = str(getattr(st, "ip", "") or "")
                if ip:
                    ips.add(ip)
        self._spent_egress_cache = (ts + 2.0, frozenset(ips))
        return set(ips)

    def _adaptive_health(self, available: list[str]) -> dict[str, dict]:
        """Agrège les 429/succès récents par provider (journal provider-level)."""
        rt = get_runtime()
        time = rt.time
        now = time.monotonic()
        adaptive = getattr(self, "_egress_adaptive", None) or {}
        try:
            window = float(adaptive.get("window_s", 300.0) or 300.0)
        except (TypeError, ValueError):
            window = 300.0
        stats: dict[str, dict[str, Any]] = {
            name: {
                "ok": 0,
                "n429": 0,
                "recent_429": 0,
                "blocked": 0,
                "states": 0,
            }
            for name in available
        }
        for created_at, provider, status in list(getattr(self, "_egress_outcome_log", ())):
            if now - float(created_at) > window:
                continue
            bucket = stats.get(str(provider))
            if bucket is None:
                continue
            if int(status) == 429:
                bucket["n429"] += 1
                bucket["recent_429"] += 1
            elif int(status) == 200:
                bucket["ok"] += 1
        # Le blocage dur reste lu sur l'état (modèle, IP) : un bucket bloqué
        # plusieurs heures ne doit pas redevenir prioritaire sous prétexte que
        # le journal a oublié le 429.
        for (_mid, sid, _ip), state in list(getattr(self, "_model_ip_health", {}).items()):
            try:
                name = self._provider_for_sid(int(sid))
            except (TypeError, ValueError):
                continue
            bucket = stats.get(name)
            if bucket is None:
                continue
            if float(state.get("blocked_until") or 0.0) > now:
                bucket["blocked"] += 1
            bucket["states"] += 1
        for bucket in stats.values():
            bucket["blocked_ratio"] = bucket["blocked"] / max(1, bucket["states"])
        return stats

    def _select_egress_provider(self, available: list[str]) -> str | None:
        rt = get_runtime()
        compute_adaptive_weights = rt.compute_adaptive_weights
        normalize_weights = rt.normalize_weights
        if not available:
            return None
        if self._egress_strategy != "balance":
            return available[0]
        if len(available) == 1:
            return available[0]
        weights = normalize_weights(self._egress_weights, available)
        adaptive = getattr(self, "_egress_adaptive", None) or {}
        if adaptive.get("enabled"):
            weights = compute_adaptive_weights(
                weights,
                self._adaptive_health(available),
                min_samples=int(adaptive.get("min_samples", 3) or 3),
                recent_429_penalty=float(adaptive.get("recent_429_penalty", 0.25) or 0.25),
                min_weight_pct=int(adaptive.get("min_weight_pct", 2) or 0),
            )
        return self._egress_swrr.pick(weights) or available[0]
