"""[025 T028] Quota, cooldowns (modèle, IP) et slots d'admission de FreeIPPool.

Dé-substitution de ``free/pool/__init__.py`` (FR-023) : les méthodes de
``QuotaStateMixin`` sont déplacées verbatim ; ``FreeIPPool`` hérite du mixin,
donc ``free.pool.FreeIPPool.<méthode>`` reste le même point d'entrée. Les
helpers monkeypatchés par les tests (``_yaml_get``, ``_station_is_up``,
``_reserve_allows``) sont résolus à l'appel dans ``free.pool`` pour que les
patchs restent actifs. ``ModelSlotTimeout`` vit ici et est ré-exporté.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from typing import Any

from free.quota_ledger import QuotaLedger, bucket_for, is_free_usage_error

from .quota import ledger_ip

logger = logging.getLogger("free.pool")


def _pkg_attr(name: str) -> Any:
    from free import pool as _pool

    return getattr(_pool, name)


def _yaml_get(section: str, key: str | None = None, default: Any = None) -> Any:
    return _pkg_attr("_yaml_get")(section, key, default)


def _station_is_up(station) -> bool:
    return _pkg_attr("_station_is_up")(station)


def _reserve_allows(ip: str) -> bool:
    return _pkg_attr("_reserve_allows")(ip)


class ModelSlotTimeout(RuntimeError):
    """Admission refusée : aucune place (modèle, station) libre à temps.

    [P0 admission fail-closed 2026-11-10] Historiquement ``acquire_model_slot``
    rendait ``None`` après ``model_slot_wait_s`` et l'appelant continuait
    (fail-open) : sous rafale, 160 flux partaient sur deux IP et les 429
    arrivaient plus vite que la rotation. Le pool refuse maintenant la
    tentative et le call-site rend un 429/503 + ``Retry-After`` au client.
    """

    def __init__(self, model: str, station: Any, wait_s: float, retry_after_s: float = 2.0):
        self.model = str(model or "")
        try:
            self.station = int(getattr(station, "_station", 0) or 0)
        except (TypeError, ValueError):
            self.station = 0
        self.wait_s = float(wait_s or 0.0)
        self.retry_after_s = max(1.0, float(retry_after_s or 1.0))
        super().__init__(
            "model slot saturated for "
            f"{self.model!r} on station {self.station} after {self.wait_s:.1f}s"
        )


class QuotaStateMixin:
    """Quota ledger, cooldowns modèle/IP et admission (extrait de FreeIPPool)."""

    # ---- ledger --------------------------------------------------------------
    def quota_lease(self, model: str, station, *, ip: str | None = None):
        try:
            return self._quota.lease_for(model, station, ip=ip)
        except Exception:
            return None

    # ── quota ledger (bucket serveur IP × jour UTC) ───────────────────────

    def _ledger_ip(self, station, ip: str | None = None) -> str:
        return ledger_ip(station, ip, per_station=self._per_station)

    def _get_ledger(self):
        """Ledger de l'instance ; ``__new__`` (doubles/tests) → ledger mémoire."""
        ledger = getattr(self, "_ledger", None)
        if ledger is not None:
            return ledger
        if hasattr(self, "_ledger"):
            return None
        try:
            self._ledger = QuotaLedger(persist=False)
            self._ledger_enabled = True
        except Exception:
            self._ledger = None
            self._ledger_enabled = False
        return self._ledger

    def _ledger_cooling_remaining(
        self, model: str | None, station, *, ip: str | None = None
    ) -> float | None:
        """Borne de libération ledger pour (modèle, IP), ou ``None``.

        ``None`` = pas de verdict de cooldown explicite (bucket inconnu,
        jamais prouvé, cooling expiré, ledger absent/erreur) : aucun
        plafond ne s'applique. Sinon « secondes jusqu'au reset » mural que
        le blocage pool local ne doit jamais dépasser (INV-7).
        """
        ledger = self._get_ledger()
        if not model or ledger is None or not getattr(self, "_ledger_enabled", False):
            return None
        try:
            raw = self._ledger_ip(station, ip)
        except Exception:
            return None
        if not raw or raw == "unknown":
            return None
        try:
            fn = getattr(ledger, "cooling_remaining", None)
            if fn is None:
                return None
            return fn(raw, model)
        except Exception:
            return None

    def _ledger_usable(self, model: str | None, station, *, ip: str | None = None) -> tuple[bool, str | None]:
        """Le bucket journalier de cette IP est-il encore utilisable ?

        Fail-open : une erreur du ledger ne doit jamais couper la jambe free.
        """
        ledger = self._get_ledger()
        if not model or ledger is None or not getattr(self, "_ledger_enabled", False):
            return True, None
        raw = self._ledger_ip(station, ip)
        if not raw or raw == "unknown":
            return True, None
        try:
            return ledger.usable(raw, model)
        except Exception:
            return True, None

    def _ledger_note_request(self, model: str | None, station, *, ip: str | None = None) -> None:
        ledger = self._get_ledger()
        if not model or ledger is None or not getattr(self, "_ledger_enabled", False):
            return
        raw = self._ledger_ip(station, ip)
        if not raw or raw == "unknown":
            return
        try:
            ledger.note_request(raw, model)
        except Exception:
            pass

    def _ledger_note_result(
        self,
        model: str | None,
        station,
        status: int | None,
        *,
        ip: str | None = None,
        body=None,
        error_type: str = "",
        retry_after: float | None = None,
        format_ok: bool = True,
    ) -> float | None:
        """Enregistre le résultat dans le ledger autoritaire.

        Retourne la date/heure de réutilisation provider (``reset_at``
        wall-clock) quand le ledger a parké l'IP, sinon ``None``. L'appelant
        l'aligne sur ses échéances locales (pool + lease) : c'est la seule
        échéance qui compte, jamais un minuteur inventé.
        """
        reset_at: float | None = None
        # [T322] Un 429 de format ne doit pas polluer le bucket quota : il ne
        # prouve rien sur le quota de l'IP, seulement que notre requête est
        # refusée. Laisser la quarantaine 24 h faire son travail.
        if int(status or 0) == 429 and not format_ok:
            return None
        ledger = self._get_ledger()
        if not model or ledger is None or not getattr(self, "_ledger_enabled", False):
            return None
        raw = self._ledger_ip(station, ip)
        if not raw or raw == "unknown":
            return None
        err = str(error_type or "")
        if not err and body:
            try:
                from core.errors import free_quota_scope

                scope = free_quota_scope(status, body)
                if scope == "trial-exhausted":
                    err = "FreeUsageLimitError"
                elif scope == "rate-limited":
                    err = "RateLimitError"
                elif scope == "transient":
                    err = "Transient429"
            except Exception:
                pass
        ra = retry_after
        if ra is None and body:
            try:
                from core.errors import parse_body_retry_seconds

                ra = parse_body_retry_seconds(body)
            except Exception:
                ra = None
        try:
            reset_at = ledger.note_result(
                raw,
                model,
                status,
                error_type=err,
                retry_after=ra,
                body=body,
            )
        except Exception:
            reset_at = None
        if int(status or 0) == 429 and getattr(station, "managed", False):
            try:
                self._request_warp_rotation(station, "quota")
            except Exception:
                pass
        return reset_at

    def quota_bucket_snapshot(self, limit: int = 80) -> list[dict[str, Any]]:
        ledger = self._get_ledger()
        if ledger is None:
            return []
        try:
            return ledger.snapshot(limit)
        except Exception:
            return []

    def quota_bucket_reset(self, model: str | None = None) -> float | None:
        """Prochain reset du bucket journalier (timestamp Unix), ou None."""
        ledger = self._get_ledger()
        if ledger is None:
            return None
        try:
            bucket = bucket_for(model, getattr(ledger, "bucket_mode", "default"))
            return ledger.earliest_reset(bucket=bucket)
        except Exception:
            return None

    def quota_bucket_exhausted(self, model: str | None = None) -> bool:
        try:
            return self.quota_bucket_reset(model) is not None
        except Exception:
            return False

    def model_bucket_usable(self, model: str | None, station, *, ip: str | None = None) -> bool:
        """Le bucket journalier de cette IP autorise-t-il encore ce modèle ?"""
        try:
            ok, _ = self._ledger_usable(model, station, ip=ip)
            return bool(ok)
        except Exception:
            return True

    def all_usable_buckets_exhausted(self, model: str | None) -> bool:
        """Toutes les stations tunnel-usable ont-elles un bucket épuisé ?

        Sert au gate de warmup : inutile d'attendre 45 s un tunnel si le
        bucket journalier de toutes les IPs déjà routables est épuisé. Une
        rotation en vol peut certes apporter une IP fraîche, mais elle sera
        essayée à la requête suivante ; on ne bloque pas celle-ci.
        """
        if not model or self._get_ledger() is None:
            return False
        try:
            stations = [
                st
                for st in (getattr(self, "_stations", None) or [])
                if self._station_usable(st, exclude_approaching=False, model=None)
            ]
            # [011] En mode mixte (auto_egress/vpn), les endpoints SOCKS5 WARP
            # sont aussi des buckets. Les ignorer faisait dire « tous les
            # buckets épuisés » alors que WARP avait encore du quota.
            try:
                stations.extend(
                    ep
                    for ep in self._socks5_enabled_eps()
                    if self._socks5_usable(ep, exclude_approaching=False)
                )
            except Exception:
                pass
        except Exception:
            return False
        if not stations:
            return False
        for st in stations:
            try:
                if self._ledger_usable(model, st)[0]:
                    return False
            except Exception:
                return False
        return True

    def quota_bucket_status(self, model: str | None = None) -> dict[str, Any]:
        ts = self.quota_bucket_reset(model)
        return {
            "enabled": bool(getattr(self, "_ledger_enabled", False)) and getattr(self, "_ledger", None) is not None,
            "exhausted": ts is not None,
            "earliest_reset_at": ts,
            "earliest_reset_iso": (
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)) if ts else None
            ),
            "buckets": self.quota_bucket_snapshot(40),
        }

    def clear_quota_buckets(self, ip: str | None = None, model: str | None = None) -> int:
        """Efface le ledger (tous, une IP ou un bucket modèle)."""
        ledger = self._get_ledger()
        if ledger is None:
            return 0
        try:
            return int(ledger.clear(ip=ip, model=model))
        except Exception:
            return 0

    # ---- model_ip ------------------------------------------------------------
    # ── [reliability P0] santé IP par modèle ─────────────────────────────
    def _model_ip_state(
        self, model: str, station, ip: str | None = None, *, now: float | None = None, create: bool = True
    ) -> dict:
        """État borné par (modèle, station, IP). Fail-soft, jamais bloquant."""
        mid = str(model or "").strip().lower()
        try:
            sid = int(getattr(station, "_station", 0) or 0)
        except (TypeError, ValueError):
            sid = 0
        if ip is not None:
            ip = str(ip).strip()
            if ip.startswith("socks5:"):
                ip = None
        if ip is None:
            # [mimo 2026-11-06] Ne jamais indexer la santé modèle sur
            # ``socks5:<label>`` (identifiant logique, pas une IP). Tant que
            # l'egress n'est pas résolu, on renvoie un état éphémère : la
            # quarantaine sera posée dès qu'une IP réelle sera connue.
            try:
                ip = self._ledger_ip(station)
            except Exception:
                ip = ""
        if not ip or str(ip) == "unknown":
            if not create:
                return {}
            return {
                "ok": 0,
                "n429": 0,
                "consecutive_429": 0,
                "last_ok_at": 0.0,
                "last_429_at": 0.0,
                "blocked_until": 0.0,
                "last_status": None,
            }
        key = (mid, sid, str(ip))
        lock = getattr(self, "_model_ip_lock", None)
        health = getattr(self, "_model_ip_health", None)
        if not isinstance(health, dict):
            health = {}
            self._model_ip_health = health
        if lock is None:
            lock = threading.Lock()
            self._model_ip_lock = lock
        with lock:
            st = health.get(key)
            if not isinstance(st, dict):
                if not create:
                    return {}
                st = {
                    "ok": 0,
                    "n429": 0,
                    "consecutive_429": 0,
                    "last_ok_at": 0.0,
                    "last_429_at": 0.0,
                    "blocked_until": 0.0,
                    "last_status": None,
                }
                health[key] = st
                while len(health) > 4096:
                    health.pop(next(iter(health)))
            if now is not None:
                st["_test_now"] = float(now)
            return st

    def note_model_ip(
        self,
        model: str,
        station,
        status: int | None,
        *,
        ip: str | None = None,
        body=None,
        error_type: str = "",
        retry_after: float | None = None,
        format_ok: bool = True,
    ) -> None:
        """Enregistre un résultat réel pour un couple (modèle, IP).

        Règles P0 :
        * 200 : l'IP redevient saine, le compteur de 429 consécutifs repart à 0.
        * 429 : l'IP est enregistrée avec la date/heure de réutilisation
          **donnée par le provider** (ledger : ``Retry-After`` explicite,
          sinon reset journalier 00:00 UTC) et ne redevient jouable qu'à
          cette échéance. Aucun minuteur local ne la remplace
          (``bad_ip_ttl_s`` / ``quota_ip_block_s`` ne fixent plus la durée).

        [quota-ledger 2026-11-01] Le résultat alimente aussi le bucket
        journalier ``(IP, jour UTC)`` : un ``FreeUsageLimitError`` bloque
        l'IP jusqu'à son reset, un 429 transitoire sans Retry-After ne la
        bloque pas (aucune échéance connue).
        """
        mid = str(model or "").strip().lower()
        if not mid or station is None:
            return
        _provider_reset_at = self._ledger_note_result(
            mid,
            station,
            status,
            ip=ip,
            body=body,
            error_type=error_type,
            retry_after=retry_after,
            format_ok=format_ok,
        )
        # [024 Phase 1.5 / T316] Un vrai quota 429 marque l'IP `spent` dans
        # `egress_ip_state` (refus d'admission jusqu'au reset). [T322] Un 429
        # dont la requête est non conforme marque l'IP `burned` 24 h, sans
        # toucher au quota (constitution XVIII). Fail-soft.
        self._note_ip_state_quota(
            mid,
            station,
            ip,
            body,
            error_type,
            retry_after,
            format_ok=format_ok,
            status=status,
        )
        try:
            now = time.monotonic()
            st = self._model_ip_state(mid, station, ip, now=now)
            code = int(status or 0)
            if code in (200, 429):
                self._note_egress_outcome(station, code)
            with (getattr(self, "_model_ip_lock", None) or threading.Lock()):
                st["last_status"] = code
                if 200 <= code < 300:
                    st["ok"] = int(st.get("ok") or 0) + 1
                    st["consecutive_429"] = 0
                    st["last_ok_at"] = now
                    st["blocked_until"] = 0.0
                    # [stations-fix] Un 200 observé sur l'IP courante lève aussi
                    # le bad-mark par station (`bad_until`) : sinon une station
                    # dont le tunnel répond restait affichée non utilisable
                    # jusqu'à l'expiration du marqueur (34-36 s observés en
                    # live), alors même que la preuve client venait d'être
                    # renouvelée. On ne touche pas un marqueur posé pour une
                    # IP précédente (le 200 porte sur l'IP résolue ici).
                    try:
                        _eff_ip = str(
                            ip or getattr(station, "current_ip", "") or ""
                        ).strip()
                        # Lecture directe de l'état par station : `_per_station`
                        # ré-ancre l'IP et lève lui-même le marqueur d'une IP
                        # précédente, ce qui masquerait la portée du 200.
                        _sid = int(getattr(station, "_station", 0) or 0)
                        _per = (getattr(self, "_per", None) or {}).get(_sid)
                        if _per is None and _sid:
                            _per = self._per_station(station)
                        if (
                            _eff_ip
                            and _per is not None
                            and str(_per.get("last_confirmed_ip") or "") == _eff_ip
                            and (_per.get("bad_until") or _per.get("bad_cause"))
                        ):
                            _per["bad_until"] = 0.0
                            _per["bad_cause"] = None
                            _per["degraded_override"] = False
                            self._dirty_state = True
                    except Exception:
                        pass
                    # [fleet-guard 2026-11-03] A real client 200 is the
                    # strongest egress proof there is. It must clear a
                    # ``tunnel_down`` set by a synthetic probe that timed out
                    # because the tunnel was busy generating. Without this,
                    # a burst of concurrent requests made the watchdog kill
                    # the only healthy station and rotate away a live IP.
                    try:
                        station._egress_state = "tunnel_up_full"
                        station._last_effective_ok_at = now
                        station._egress_failures = 0
                        station._egress_dead_since = None
                    except Exception:
                        pass
                    try:
                        self.clear_egress_park(station)
                    except Exception:
                        pass
                    self._note_health_probe(station, True)
                    # [024 option 2] La preuve 200 la plus récente prime sur un
                    # `spent` antérieur : lever la barrière dure T317 pour que
                    # l'IP prouvée redevienne sélectionnable tout de suite.
                    self._clear_ip_state_quota_on_success(station, ip)
                    try:
                        self._quota.note_success(mid, station, ip=str(ip or ""), now=now)
                    except Exception:
                        pass
                    # [025 P1.E INV-7] Confirmation en 2 temps : un seul 200
                    # ne purge NI le cooldown global NI l'historique 429 du
                    # modèle. Il faut deux 200 sur deux IP distinctes.
                    try:
                        _ok_ip = str(ip or getattr(station, "current_ip", "") or "unknown")
                        _confirm = getattr(self, "_model_global_ok_confirm", None)
                        if not isinstance(_confirm, dict):
                            _confirm = {}
                            self._model_global_ok_confirm = _confirm
                        _seen = _confirm.setdefault(mid, set())
                        _seen.add(_ok_ip)
                        if len(_seen) >= 2:
                            self._model_global_until.pop(mid, None)
                            self._model_429_events.pop(mid, None)
                            _confirm.pop(mid, None)
                    except Exception:
                        pass
                    return
                if code != 429:
                    return
                # [025 P1.E INV-7] Un nouveau 429 réarme la confirmation en
                # 2 temps : les 200 précédents ne comptent plus.
                try:
                    _confirm = getattr(self, "_model_global_ok_confirm", None)
                    if isinstance(_confirm, dict):
                        _confirm.pop(mid, None)
                except Exception:
                    pass
                st["n429"] = int(st.get("n429") or 0) + 1
                st["consecutive_429"] = int(st.get("consecutive_429") or 0) + 1
                st["last_429_at"] = now
                # [2026-12-13 — contrat provider] L'IP est enregistrée avec
                # la date/heure de réutilisation donnée par le provider
                # (``_provider_reset_at``, wall-clock renvoyé par le
                # ledger) et ne redevient jouable qu'à cette échéance.
                # Même échéance convertie sur l'horloge monotone pour le
                # lease quota et la quarantaine pool. Aucun minuteur local
                # (``bad_ip_ttl_s`` / ``quota_ip_block_s``) ne fixe la
                # durée : sans échéance provider connue, pas de blocage
                # temporel inventé (le lease passe seulement non
                # sélectionnable ; la rotation change d'IP immédiatement).
                _quota_429 = False
                try:
                    _quota_429 = bool(is_free_usage_error(str(error_type or ""), body))
                except Exception:
                    _quota_429 = False
                # [2026-12-13 contrat provider + 025 P1.E] L'échéance
                # d'autorité reste celle rendue par le ledger
                # (``_provider_reset_at``) : Retry-After explicite sinon
                # reset journalier, avec le parc court 120 s du ledger
                # quand un 200 récent le précède. Sans échéance provider
                # connue (429 nu/transitoire), aucun minuteur local n'est
                # inventé (ni ``bad_ip_ttl_s`` ni ``quota_ip_block_s``) —
                # le lease passe seulement non sélectionnable et la
                # rotation change d'IP ; le plafond ledger à la lecture
                # (``model_ip_block_remaining``) borne le reste (INV-7 :
                # jamais bloqué au-delà du verdict ledger).
                # La conversion wall→monotone utilise l'horloge du ledger
                # (``time.time`` en prod) pour rester cohérente avec le
                # ``reset_at`` qu'il a rendu.
                _wall_now = time.time()
                try:
                    _led = self._get_ledger()
                    if _led is not None:
                        _wall_now = float(_led._now())
                except Exception:
                    pass
                _reset_mono: float | None = None
                if _provider_reset_at is not None:
                    try:
                        _reset_mono = now + max(
                            0.0, float(_provider_reset_at) - _wall_now
                        )
                    except (TypeError, ValueError):
                        _reset_mono = None
                elif _quota_429:
                    # Ledger absent/désactivé mais quota prouvé par le
                    # corps : échéance provider de repli (Retry-After
                    # explicite, sinon reset journalier 00:00 UTC).
                    try:
                        _ra_fb = float(retry_after or 0.0)
                    except (TypeError, ValueError):
                        _ra_fb = 0.0
                    try:
                        from free.quota_ledger import provider_reset_at as _pra

                        _reset_mono = now + max(
                            0.0, _pra(_ra_fb, now=_wall_now) - _wall_now
                        )
                    except Exception:
                        _reset_mono = None
                elif retry_after:
                    # 429 transitoire avec Retry-After explicite : même
                    # échéance provider, convertie en monotone.
                    try:
                        _reset_mono = now + max(0.0, float(retry_after))
                    except (TypeError, ValueError):
                        _reset_mono = None
                if _reset_mono is not None:
                    st["blocked_until"] = max(
                        float(st.get("blocked_until") or 0.0), _reset_mono
                    )
                self._note_health_probe(station, False, cause="429")
                try:
                    self._quota.note_429(
                        mid,
                        station,
                        ip=str(ip or ""),
                        now=now,
                        reset_at_monotonic=_reset_mono,
                    )
                except Exception:
                    pass
                # Détection modèle global : 429 sur plusieurs IP distinctes
                # dans une fenêtre courte. Une IP neuve ne réglera rien.
                try:
                    window = float(_yaml_get("ip_rotation", "model_global_429_window_s", 60) or 60)
                except (TypeError, ValueError):
                    window = 60.0
                try:
                    _cfg_min_ips = int(_yaml_get("ip_rotation", "model_global_429_min_ips", 2) or 2)
                except (TypeError, ValueError):
                    _cfg_min_ips = 2
                # [025 P1.E INV-7] Le cooldown modèle exige ≥ 2 IP distinctes
                # confirmées — jamais 1 (un seul IP ne gèle pas le modèle),
                # jamais 3 exigées (le seuil historique retardait la
                # protection). La config ne peut que relever ce plancher.
                min_ips = max(2, _cfg_min_ips)
                try:
                    cooldown = float(_yaml_get("ip_rotation", "model_global_cooldown_s", 60) or 60)
                except (TypeError, ValueError):
                    cooldown = 60.0
                events = self._model_429_events.get(mid)
                if not isinstance(events, deque):
                    events = deque(maxlen=128)
                    self._model_429_events[mid] = events
                _ip = str(ip or getattr(station, "current_ip", "") or "unknown")
                events.append((now, _ip))
                while events and now - float(events[0][0]) > max(1.0, window):
                    events.popleft()
                distinct = {str(e[1]) for e in events if now - float(e[0]) <= max(1.0, window)}
                if len(distinct) >= 2 and len(distinct) >= min_ips:
                    # [2026-11-01] Do not impose a model-global cooldown while
                    # at least one usable station still has a fresh bucket:
                    # the 429s may all come from exhausted IPs (the fresh-IP
                    # chain probes many of them), and a global cooldown would
                    # block the one station that can still serve.
                    try:
                        if getattr(self, "_stations", None) and not self.all_usable_buckets_exhausted(mid):
                            return
                    except Exception:
                        pass
                    self._model_global_until[mid] = now + max(1.0, cooldown)
        except Exception:
            return

    def model_ip_block_remaining(self, model: str, station, *, ip: str | None = None) -> float:
        """Secondes de quarantaine restantes pour (modèle, station/IP).

        [025 P1.E INV-7] Plafond ledger à la lecture : si le ledger a déjà
        libéré le bucket (cooling expiré) ou le libère plus tôt que
        l'horizon pool local, la quarantaine effective suit le ledger —
        jamais l'inverse. Sans verdict de cooldown explicite, l'horizon
        pool reste l'autorité.
        """
        try:
            st = self._model_ip_state(model, station, ip, create=False)
            rem = max(0.0, float(st.get("blocked_until") or 0.0) - time.monotonic())
            if rem <= 0:
                return 0.0
            try:
                _cap = self._ledger_cooling_remaining(model, station, ip=ip)
            except Exception:
                _cap = None
            if _cap is not None:
                return min(rem, max(0.0, _cap))
            # Sans verdict de cooldown explicite, trois cas : bucket PROUVÉ
            # et libéré (`hot`/`recent-200` ou `cooling-expired-retest` : le
            # ledger ne bloque plus → la quarantaine locale tombe, INV-7)
            # vs bucket jamais prouvé/inconnu (`unproven`/`unknown` : la
            # durée pool historique reste l'autorité, sinon `unproven`
            # libérerait tout).
            try:
                _ledger = self._get_ledger()
                if _ledger is not None and getattr(self, "_ledger_enabled", False) and model:
                    try:
                        _raw = self._ledger_ip(station, ip)
                    except Exception:
                        _raw = str(ip or getattr(station, "current_ip", "") or "")
                    if _raw and _raw != "unknown":
                        _v = _ledger.verdict(_raw, model)
                        if _v.get("evidence") in ("cooling-expired-retest", "recent-200"):
                            return 0.0
            except Exception:
                pass
            return rem
        except Exception:
            return 0.0

    def model_ip_bad(self, model: str, station, *, ip: str | None = None) -> bool:
        return self.model_ip_block_remaining(model, station, ip=ip) > 0.0

    def model_recovery_due(
        self, model: str, station, *, ip: str | None = None
    ) -> tuple[bool, str]:
        """Recovery candidate for a station tunnel that is up but not serving.

        The public usability verdict is intentionally strict. Recovery needs
        a broader, selector-independent question: is there a real model/IP
        block worth testing through this station's own tunnel, or is this
        station merely awaiting its first client proof? This deliberately
        includes the client-reserve gate, because a reserve-held IP can be
        proven through the tunnel without being exposed to client traffic.
        It excludes a station whose tunnel is not up.

        Returns ``(due, reason)``. Fail-soft per gate.
        """
        try:
            if not _station_is_up(station):
                return False, "tunnel-not-up"
        except Exception:
            return False, "tunnel-not-up"
        _mid = str(model or "").strip().lower()
        if not _mid:
            return False, "model-empty"
        _ip = str(ip or getattr(station, "current_ip", "") or "").strip()

        # Reserve is a serving restriction, not evidence that the IP is bad.
        # A tunnel-up station outside the reserve still needs a bounded
        # recovery probe; a 200 proves allocation quality without admitting
        # traffic while the reserve gate remains in _station_usable().
        try:
            if int(getattr(station, "_station", 0) or 0) > 0 and _ip and not _reserve_allows(_ip):
                return True, "quota=reserve"
        except Exception:
            pass

        try:
            if self.model_blocked(_mid, station, ip=_ip or None):
                return True, "model-blocked"
        except Exception:
            pass
        try:
            _ok, _why = self.model_usable(_mid, station)
            if not _ok and _why not in ("station-unusable",):
                return True, str(_why or "model-unusable")
            if not _ok and _why == "station-unusable":
                # model_usable() collapses the model=None usable check into
                # this reason. Ask for the precise reason before deciding.
                _reason = self._non_routable_reason(station, _mid)
                if _reason:
                    return True, str(_reason)
        except Exception:
            pass
        return False, "not-due"

    def model_blocked(self, model: str, station, *, ip: str | None = None) -> bool:
        """Vrai si (modèle, IP) est fermé par un blocage horloge/ledger.

        Couvre la quarantaine pool (``blocked_until``), le lease quota
        (``quota-blocked``/``bad-ip``), le bucket journalier épuisé, le
        bad-mark par station (``bad_until`` encore actif) et l'IP
        spent/burned — toutes les portes de ``_station_usable`` qui
        excluent silencieusement la station : si la re-sonde ne les voit
        pas, plus personne ne re-teste l'IP et la station reste non
        utilisable indéfiniment malgré un tunnel sain (observé en live).
        ``unproven`` (aucune preuve ledger) n'est PAS un blocage : une IP
        jamais testée doit être sondée par la preuve à la connexion, pas
        re-sondée en boucle. Fail-soft : chaque porte est évaluée dans son
        propre garde ; une erreur sur l'une ne masque pas les autres.
        (La sélection reste autoritaire ; ceci ne fait que déclencher
        une sonde.)
        """
        try:
            if self.model_ip_bad(model, station, ip=ip):
                return True
        except Exception:
            pass
        try:
            if getattr(self, "_quota_enabled", False):
                _src = getattr(self, "_quota", None)
                if _src is not None:
                    _ok, _why = _src.model_usable(model, station, ip=ip)
                    if not _ok and _why in ("quota-blocked", "bad-ip", "exhausted"):
                        return True
        except Exception:
            pass
        try:
            _lok, _lwhy = self._ledger_usable(model, station, ip=ip)
            if not _lok and _lwhy == "daily-bucket-exhausted":
                return True
        except Exception:
            pass
        # Bad-mark par station encore actif : porte de `_station_usable`
        # (sauf override dégradé). Sans ceci, une station bad-markée pour
        # une cause que le lease/ledger ne voient pas n'est jamais re-sondée.
        try:
            _per = self._per_station(station)
            _bu = float(_per.get("bad_until") or 0.0)
            if _bu and _bu > time.monotonic() and not _per.get("degraded_override"):
                return True
        except Exception:
            pass
        # IP spent/burned : porte dure de `_station_usable` (jusqu'à
        # minuit UTC pour le quota). La re-sonde tranche : un 200 lève le
        # spent (note_model_ip), un 429 le confirme — dans les deux cas
        # l'IP re-testée est la seule juge, jamais une autre.
        try:
            _ip = str(ip or getattr(station, "current_ip", "") or "").strip()
            if _ip and _ip in self._spent_egress_ips():
                return True
        except Exception:
            pass
        return False

    def note_model_global_cooldown(self, model: str, seconds: float) -> None:
        """Pose/étend un cooldown global pour un modèle.

        [fix 2026-11-01] Un `FreeUsageLimitError` upstream porte souvent un
        `Retry-After` long (heures). L'ancien backoff global ne retenait que
        60 s : le proxy relançait des rotations/AUTH toutes les minutes alors
        que l'amont avait explicitement dit « quota épuisé ». On honore le
        délai annoncé (borné 24 h) pour arrêter le churn, comme le client
        officiel qui affiche le refus sans tourner en boucle.
        """
        mid = str(model or "").strip().lower()
        if not mid:
            return
        try:
            sec = max(0.0, min(86400.0, float(seconds or 0.0)))
        except (TypeError, ValueError):
            return
        if sec <= 0:
            return
        try:
            until = getattr(self, "_model_global_until", None)
            if not isinstance(until, dict):
                until = {}
                self._model_global_until = until
            now = time.monotonic()
            until[mid] = max(float(until.get(mid, 0.0) or 0.0), now + sec)
        except Exception:
            pass

    def model_global_remaining(self, model: str) -> float:
        """Secondes de backoff modèle global restantes (0 si aucun)."""
        mid = str(model or "").strip().lower()
        try:
            until = float((getattr(self, "_model_global_until", {}) or {}).get(mid, 0.0) or 0.0)
        except (TypeError, ValueError):
            return 0.0
        now = time.monotonic()
        if until <= now:
            try:
                (getattr(self, "_model_global_until", {}) or {}).pop(mid, None)
            except Exception:
                pass
            return 0.0
        return max(0.0, until - now)

    def model_global_status(self) -> list[dict]:
        """Backoffs modèle globaux actifs (429 sur plusieurs IP)."""
        out: list[dict] = []
        try:
            now = time.monotonic()
            for mid, until in list((getattr(self, "_model_global_until", {}) or {}).items()):
                rem = max(0.0, float(until or 0.0) - now)
                if rem > 0:
                    out.append({"model": mid, "remaining_s": round(rem, 1)})
        except Exception:
            return []
        return out

    def clear_model_global(self, model: str | None = None) -> int:
        """Purge le backoff modèle global (tous ou un modèle).

        ``clear_quota_buckets`` ne touche que le ledger d'IP ; ce backoff-ci
        vit en mémoire et peut continuer à fabriquer des 429 locaux après un
        clear. Rend le nombre d'entrées supprimées.
        """
        until = getattr(self, "_model_global_until", None)
        if not isinstance(until, dict):
            return 0
        mid = str(model or "").strip().lower()
        try:
            if mid:
                return 1 if until.pop(mid, None) is not None else 0
            count = len(until)
            until.clear()
            return count
        except Exception:
            return 0

    def model_ip_status(self, limit: int = 40) -> list[dict]:
        """Vue bornée pour l'observabilité (modèle, station, IP, état)."""
        out: list[dict] = []
        try:
            now = time.monotonic()
            health = getattr(self, "_model_ip_health", {}) or {}
            # Purge défensive des anciennes clés ``socks5:*`` (créées avant
            # le correctif d'indexation) : elles ne doivent plus apparaître
            # dans la vue santé ni dans les décisions de rotation.
            for old_key in [k for k in health if len(k) >= 3 and str(k[2]).startswith("socks5:")]:
                health.pop(old_key, None)
            items = list(health.items())[-max(1, int(limit)) :]
            for (mid, sid, ip), st in items:
                _raw_rem = max(0.0, float(st.get("blocked_until") or 0.0) - now)
                _blocked_s = _raw_rem
                try:
                    _c = self._ledger_cooling_remaining(mid, None, ip=str(ip))  # type: ignore[arg-type]
                except Exception:
                    _c = None
                if _c is not None:
                    _blocked_s = min(_raw_rem, max(0.0, _c))
                out.append(
                    {
                        "model": mid,
                        "station": sid,
                        "ip": ip,
                        "ok": int(st.get("ok") or 0),
                        "n429": int(st.get("n429") or 0),
                        "consecutive_429": int(st.get("consecutive_429") or 0),
                        "blocked_s": _blocked_s,
                        "last_status": st.get("last_status"),
                    }
                )
        except Exception:
            return []
        return out

    # ---- slots ---------------------------------------------------------------
    # ── [reliability P0] concurrence par (modèle, station) ───────────────
    def _model_slot_limit(self) -> int:
        try:
            return max(1, min(int(_yaml_get("ip_rotation", "max_inflight_per_model_ip", 2) or 2), 8))
        except (TypeError, ValueError):
            return 2

    def _model_slot(self, model: str, station) -> asyncio.Semaphore:
        mid = str(model or "").strip().lower()
        try:
            sid = int(getattr(station, "_station", 0) or 0)
        except (TypeError, ValueError):
            sid = 0
        limit = self._model_slot_limit()
        key = (mid, sid, limit)
        slots = getattr(self, "_model_slots", None)
        if not isinstance(slots, dict):
            slots = {}
            self._model_slots = slots
        sem = slots.get(key)
        if sem is None:
            sem = asyncio.Semaphore(limit)
            slots[key] = sem
        return sem

    async def acquire_model_slot(self, model: str, station):
        """Acquiert une place de concurrence (modèle, station).

        [P0 2026-11-10] Fail-closed par défaut : au timeout, lève
        ``ModelSlotTimeout`` au lieu de rendre ``None``. Le fail-open
        contournait ``max_inflight_per_model_ip`` sous rafale (160 flux
        observés sur deux IP) et brûlait le quota plus vite que la rotation.
        ``ip_rotation.model_slot_fail_closed: false`` restaure l'ancien
        comportement pour un déploiement qui en dépend.
        """
        _t0 = time.monotonic()
        try:
            sem = self._model_slot(model, station)
            try:
                timeout = float(_yaml_get("ip_rotation", "model_slot_wait_s", 20) or 20)
            except (TypeError, ValueError):
                timeout = 20.0
            await asyncio.wait_for(sem.acquire(), timeout=max(0.1, timeout))
            _waited = time.monotonic() - _t0
            try:
                self._slot_wait_ms.append(round(_waited * 1000.0, 1))
            except Exception:
                pass
            if _waited >= 2.0:
                logger.info(
                    "[free-ip] model slot wait %.1fs model=%s station=%s",
                    _waited,
                    model,
                    getattr(station, "_station", "?"),
                )
            return sem
        except TimeoutError:
            _waited = time.monotonic() - _t0
            try:
                self._slot_timeouts += 1
                self._slot_wait_ms.append(round(_waited * 1000.0, 1))
            except Exception:
                pass
            try:
                fail_closed = bool(
                    _yaml_get("ip_rotation", "model_slot_fail_closed", True)
                )
            except Exception:
                fail_closed = True
            if fail_closed:
                try:
                    self._slot_rejections = int(
                        getattr(self, "_slot_rejections", 0) or 0
                    ) + 1
                except Exception:
                    pass
                try:
                    retry_after = float(
                        _yaml_get("ip_rotation", "model_slot_retry_after_s", 2) or 2
                    )
                except (TypeError, ValueError):
                    retry_after = 2.0
                logger.warning(
                    "[free-ip] model slot timeout %.1fs model=%s station=%s "
                    "→ admission refusée (fail-closed, retry-after %ss)",
                    _waited,
                    model,
                    getattr(station, "_station", "?"),
                    int(max(1.0, retry_after)),
                )
                raise ModelSlotTimeout(model, station, _waited, retry_after) from None
            logger.warning(
                "[free-ip] model slot timeout %.1fs model=%s station=%s → fail-open",
                _waited,
                model,
                getattr(station, "_station", "?"),
            )
            return None
        except Exception:
            return None

    def release_model_slot(self, token) -> None:
        if token is None:
            return
        try:
            token.release()
        except Exception:
            pass

    def slot_wait_stats(self) -> dict[str, Any]:
        """Distribution des attentes de slot (T026)."""
        try:
            values = sorted(float(v) for v in getattr(self, "_slot_wait_ms", None) or [])
        except Exception:
            values = []

        def _pct(p: float) -> float | None:
            if not values:
                return None
            idx = min(len(values) - 1, int(len(values) * p))
            return round(values[idx], 1)

        return {
            "samples": len(values),
            "p50_ms": _pct(0.50),
            "p95_ms": _pct(0.95),
            "max_ms": round(values[-1], 1) if values else None,
            "timeouts": int(getattr(self, "_slot_timeouts", 0) or 0),
            "rejections": int(getattr(self, "_slot_rejections", 0) or 0),
            "limit": int(self._model_slot_limit()),
        }

    @asynccontextmanager
    async def model_slot(self, model: str, station):
        """Contexte de concurrence par (modèle, station).

        [P0] Le timeout lève ``ModelSlotTimeout`` (fail-closed) sauf si
        ``ip_rotation.model_slot_fail_closed`` est explicitement false.
        """
        token = await self.acquire_model_slot(model, station)
        try:
            yield token
        finally:
            self.release_model_slot(token)
