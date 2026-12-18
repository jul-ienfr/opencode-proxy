"""Journal des buckets de quota free — ``(IP, jour UTC, bucket)``.

Le quota free du provider est un compteur serveur :

* clé primaire ``(ip, interval)`` dans ``ip_rate_limit`` ;
* ``interval = YYYYMMDD`` pour les modèles « default » ;
* ``interval = YYYYMMDD + model_id[:2]`` pour les modèles à ``rateLimit``
  explicite ;
* reset à **00:00 UTC** (``getRetryAfterDay``), pas un timestamp par
  utilisateur.

Ce module est la couche *autoritaire* du bucket journalier. Il ne remplace pas
``free.ip_quota`` (latence, headroom estimé, quarantaine qualité) : il ajoute
la mémoire du bucket serveur, partagée entre redémarrages, avec une règle
conservatrice — tant que le mode ``model_prefix`` n'est pas prouvé, tous les
modèles free partagent le bucket ``default``.

Aucun réseau, aucun import projet : le pool pousse les résultats réels.
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import os
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from core.testing import under_test

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_PATH = os.path.join(ROOT, "logs", "quota_ledger.json")
_DAY_S = 86_400.0
_UNKNOWN_IP = "unknown"


def server_ip_key(raw: Any) -> str:
    """Reproduit la clé IP du handler.

    ``handler.ts`` fait exactement :

    ``rawIp.includes(":") ? rawIp.split(":").slice(0, 4).join(":") : rawIp``

    On applique la même transformation, sans canonicaliser l'IPv6 : le but est
    de produire la même clé que le serveur, pas une jolie adresse. Pour une
    valeur ``x-real-ip`` simple (cas Cloudflare), la clé est identique. Les
    valeurs multiples (``X-Forwarded-For``) prennent le premier élément et les
    crochets d'un ``[addr]:port`` sont retirés : normalisation défensive pour
    les IPs internes, sans effet sur le cas réel.
    """
    s = str(raw or "").strip().strip('"').strip("'")
    if "," in s:
        s = s.split(",", 1)[0].strip()
    if s.startswith("[") and "]" in s:
        s = s[1 : s.index("]")]
    if not s:
        return _UNKNOWN_IP
    if ":" in s:
        return ":".join(s.split(":")[:4]) or _UNKNOWN_IP
    return s


def quota_block(raw: Any) -> str | None:
    """Normalise une IP d'egress en bucket de quota.

    IPv6 → ``/64``, IPv4 → ``/32``. Accepte aussi les clés ledger tronquées
    (``a:b:c:d``) produites par ``server_ip_key``. Une valeur invalide retourne
    ``None`` ; aucun appelant ne doit inventer un bucket.
    """
    s = str(raw or "").strip().strip('"').strip("'")
    if not s or s == _UNKNOWN_IP:
        return None
    if s.startswith("[") and "]" in s:
        s = s[1 : s.index("]")]
    try:
        if ":" in s:
            if s.count(":") == 3 and "::" not in s:
                s = f"{s}::"
            parsed = ipaddress.ip_address(s)
            return str(ipaddress.ip_network(f"{parsed}/64", strict=False))
        parsed = ipaddress.ip_address(s)
        return str(ipaddress.ip_network(f"{parsed}/32", strict=False))
    except ValueError:
        return None


def is_logical_proxy_key(raw: Any) -> bool:
    """``socks5:<label>`` est un identifiant de station, pas une IP d'egress.

    Les anciennes versions du pool l'ont utilisé comme clé de ledger, créant
    des buckets ``socks5:warp-*`` qui restaient épuisés après une rotation
    vers une IP fraîche. On purge ces clés au chargement.
    """
    return str(raw or "").strip().startswith("socks5:")


def utc_day(now: float | None = None) -> str:
    """``YYYYMMDD`` UTC, comme ``buildYYYYMMDD`` côté serveur."""
    ts = float(now if now is not None else time.time())
    return time.strftime("%Y%m%d", time.gmtime(ts))


def next_utc_midnight(now: float | None = None) -> float:
    """Timestamp du prochain 00:00 UTC (formule exacte de ``getRetryAfterDay``)."""
    ts = float(now if now is not None else time.time())
    return ts - (ts % _DAY_S) + _DAY_S


_CAPPED_RETRY_AFTER_S = 1200.0


def provider_reset_at(
    retry_after: float | None,
    *,
    now: float,
) -> float:
    """Date/heure de réutilisation donnée par le provider pour une IP bloquée.

    Contrat opérateur (2026-12-13) : l'IP est enregistrée avec la date et
    l'heure de nouveau utilisable **données par le provider**, et ne peut
    être réutilisée qu'à ce moment — jamais avant, jamais sur un minuteur
    local inventé :

    * ``Retry-After`` explicite du provider (> 0) → ``now + retry_after``,
      sans plafond ni raccourci ;
    * aucun ``Retry-After`` → le reset journalier du provider, prochain
      00:00 UTC (``getRetryAfterDay``).
    """
    ts = float(now)
    try:
        ra = float(retry_after or 0.0)
    except (TypeError, ValueError):
        ra = 0.0
    if ra > 0:
        return ts + ra
    return next_utc_midnight(ts)


def bucket_for(model: str | None, mode: str = "default") -> str:
    """Bucket serveur pour un modèle.

    ``default``      → ``"default"`` (tous les free sans rateLimit explicite) ;
    ``model_prefix`` → ``model_id[:2]`` (modèles à rateLimit explicite).
    """
    mid = str(model or "").strip().lower()
    if mode == "model_prefix" and mid:
        return mid[:2]
    return "default"


@dataclass
class BucketState:
    ip: str
    day: str
    bucket: str
    requests: int = 0
    successes: int = 0
    failures: int = 0
    transient_429: int = 0
    last_status: int = 0
    last_error: str = ""
    retry_after: float = 0.0
    reset_at: float = 0.0
    exhausted: bool = False
    first_seen: float = 0.0
    last_seen: float = 0.0
    last_ok_at: float = 0.0
    source: str = "inferred"
    # [T309 — P0/025 T003] Échecs transport consécutifs depuis le dernier
    # 200 (status 0 ou 5xx). Trois échecs = verdict "dead" (voir verdict()).
    # Un 200 remet à zéro. Persisté avec le bucket (to_dict/from_dict).
    transport_failures: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ip": self.ip,
            "day": self.day,
            "bucket": self.bucket,
            "requests": self.requests,
            "successes": self.successes,
            "failures": self.failures,
            "transient_429": self.transient_429,
            "last_status": self.last_status,
            "last_error": self.last_error,
            "retry_after": self.retry_after,
            "reset_at": self.reset_at,
            "exhausted": self.exhausted,
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
            "last_ok_at": self.last_ok_at,
            "source": self.source,
            "transport_failures": self.transport_failures,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> BucketState | None:
        if not isinstance(raw, dict):
            return None
        try:
            ip = server_ip_key(raw.get("ip"))
            day = str(raw.get("day") or "").strip()
            bucket = str(raw.get("bucket") or "default").strip() or "default"
            if not day:
                return None
            return cls(
                ip=ip,
                day=day,
                bucket=bucket,
                requests=max(0, int(raw.get("requests", 0) or 0)),
                successes=max(0, int(raw.get("successes", 0) or 0)),
                failures=max(0, int(raw.get("failures", 0) or 0)),
                transient_429=max(0, int(raw.get("transient_429", 0) or 0)),
                last_status=max(0, int(raw.get("last_status", 0) or 0)),
                last_error=str(raw.get("last_error") or ""),
                retry_after=max(0.0, float(raw.get("retry_after", 0.0) or 0.0)),
                reset_at=max(0.0, float(raw.get("reset_at", 0.0) or 0.0)),
                exhausted=bool(raw.get("exhausted", False)),
                first_seen=max(0.0, float(raw.get("first_seen", 0.0) or 0.0)),
                last_seen=max(0.0, float(raw.get("last_seen", 0.0) or 0.0)),
                last_ok_at=max(0.0, float(raw.get("last_ok_at", 0.0) or 0.0)),
                source=str(raw.get("source") or "inferred"),
                transport_failures=max(0, int(raw.get("transport_failures", 0) or 0)),
            )
        except (TypeError, ValueError):
            return None


@dataclass
class EgressBlock:
    """Bloc d'egress provider-aware (feature 007).

    Distinct de ``BucketState`` : le bucket est journalier et lié au modèle,
    le bloc décrit la ressource d'egress (provider, reset, preuve).
    """

    block: str
    provider: str = ""
    first_seen_at: float = 0.0
    last_seen_at: float = 0.0
    reset_at: float = 0.0
    exhausted: bool = False
    source: str = "observed"
    last_error: str = ""
    evidence_ref: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "block": self.block,
            "provider": self.provider,
            "first_seen_at": self.first_seen_at,
            "last_seen_at": self.last_seen_at,
            "reset_at": self.reset_at,
            "exhausted": self.exhausted,
            "source": self.source,
            "last_error": self.last_error,
            "evidence_ref": self.evidence_ref,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> EgressBlock | None:
        if not isinstance(raw, dict):
            return None
        block = str(raw.get("block") or "").strip()
        if not block:
            return None
        def _num(name: str) -> float:
            try:
                return max(0.0, float(raw.get(name, 0.0) or 0.0))
            except (TypeError, ValueError):
                return 0.0

        return cls(
            block=block,
            provider=str(raw.get("provider") or ""),
            first_seen_at=_num("first_seen_at"),
            last_seen_at=_num("last_seen_at"),
            reset_at=_num("reset_at"),
            exhausted=bool(raw.get("exhausted", False)),
            source=str(raw.get("source") or "observed"),
            last_error=str(raw.get("last_error") or ""),
            evidence_ref=str(raw.get("evidence_ref") or ""),
        )


@dataclass
class QuotaObservation:
    """Observation append-only d'un quota (feature 007)."""

    model: str
    block: str
    provider: str = ""
    status: int = 0
    error_class: str = ""
    retry_after_s: float = 0.0
    reset_at: float = 0.0
    observed_at: float = 0.0
    evidence_ref: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "block": self.block,
            "provider": self.provider,
            "status": self.status,
            "error_class": self.error_class,
            "retry_after_s": self.retry_after_s,
            "reset_at": self.reset_at,
            "observed_at": self.observed_at,
            "evidence_ref": self.evidence_ref,
        }


def is_free_usage_error(error_type: str, body: Any) -> bool:
    et = str(error_type or "").strip().lower()
    if et in (
        "freeusagelimiterror",
        "free_usage_limit",
        "free-usage-limit",
        "daily-ip",
        "trial-exhausted",
    ):
        return True
    if not isinstance(body, str) or not body:
        return False
    low = body.lower()
    compact = low.replace(" ", "").replace("_", "").replace("-", "")
    return "freeusagelimiterror" in compact or "free usage limit" in low


@dataclass
class QuotaLedger:
    """Registre persisté des buckets ``(ip_norm, jour, bucket)``."""

    path: str = field(default=DEFAULT_PATH)
    bucket_mode: str = "default"
    daily_limit: int = 0
    reserve_pct: float = 0.10
    max_age_days: int = 3
    max_entries: int = 8192
    persist: bool = True
    save_interval_s: float = 2.0
    # [2026-12-13] ``max_block_s`` (anciennement ``ledger_max_block_s``) est
    # **déprécié et ignoré** : il raccourcissait le blocage sous la date
    # donnée par le provider, donc réutilisait l'IP avant son échéance.
    # Le champ reste accepté à la construction (compat des appelants) mais
    # ne plafonne plus rien : ``reset_at`` vaut toujours
    # ``provider_reset_at(retry_after, now)``.
    max_block_s: float = 0.0
    clock: Callable[[], float] = time.time
    _items: dict[tuple[str, str, str], BucketState] = field(default_factory=dict, init=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False)
    _save_lock: threading.Lock = field(default_factory=threading.Lock, init=False)
    _last_save: float = field(default=0.0, init=False)
    _dirty: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        self._path = str(self.path or DEFAULT_PATH)
        self._sqlite = self._path.lower().endswith(
            (".db", ".sqlite", ".sqlite3")
        )
        if self._sqlite:
            self._ensure_sqlite()
        # Les tests qui construisent un pool ne doivent pas écrire dans le
        # ledger de production. Un test de persistance passe un chemin
        # explicite (ou persist=True + path=tmp) et garde l'écriture.
        with contextlib.suppress(Exception):
            if under_test() and self._path == DEFAULT_PATH:
                self.persist = False
        self._load()

    # ── horloge / clés ─────────────────────────────────────────────────────

    def _now(self, now: float | None = None) -> float:
        try:
            return float(now) if now is not None else float(self.clock())
        except (TypeError, ValueError):
            return float(time.time())

    def _key(self, ip: Any, model: str | None, now: float | None = None) -> tuple[str, str, str]:
        ts = self._now(now)
        return (server_ip_key(ip), utc_day(ts), bucket_for(model, self.bucket_mode))

    def _get(self, key: tuple[str, str, str], now: float, *, create: bool = True) -> BucketState | None:
        state = self._items.get(key)
        if state is None and create:
            state = BucketState(
                ip=key[0],
                day=key[1],
                bucket=key[2],
                first_seen=now,
                last_seen=now,
            )
            self._items[key] = state
            self._enforce_cap_locked()
        if state is not None:
            self._refresh(state, now)
        return state

    def _refresh(self, state: BucketState, now: float) -> None:
        if not state.exhausted:
            return
        if state.reset_at <= 0:
            state.reset_at = next_utc_midnight(now)
        if now >= state.reset_at:
            state.exhausted = False
            state.retry_after = 0.0
            state.reset_at = 0.0
            state.source = "expired"

    def _enforce_cap_locked(self) -> None:
        try:
            cap = max(1, int(self.max_entries))
        except (TypeError, ValueError):
            cap = 8192
        while len(self._items) > cap:
            oldest = min(self._items, key=lambda k: float(self._items[k].last_seen or 0.0))
            self._items.pop(oldest, None)

    # ── mutations ──────────────────────────────────────────────────────────

    def note_request(self, ip: Any, model: str | None, now: float | None = None) -> None:
        """Compte une tentative d'envoi (le serveur ``track()`` après réponse)."""
        ts = self._now(now)
        with self._lock:
            state = self._get(self._key(ip, model, ts), ts)
            if state is None:
                return
            state.requests += 1
            state.last_seen = ts
            self._dirty = True
        self._maybe_save()

    def note_result(
        self,
        ip: Any,
        model: str | None,
        status: int | None,
        *,
        error_type: str = "",
        retry_after: float | None = None,
        body: Any = None,
        now: float | None = None,
    ) -> float | None:
        """Enregistre un résultat réel (200, 429, autre).

        Retourne la date/heure de réutilisation provider enregistrée pour
        cette IP (``reset_at`` wall-clock) après un 429 bloquant, sinon
        ``None``. Les appelants (pool, lease quota) alignent leurs propres
        échéances sur cette valeur au lieu d'inventer un minuteur.
        """
        ts = self._now(now)
        code = int(status or 0)
        _reset_out: float | None = None
        with self._lock:
            state = self._get(self._key(ip, model, ts), ts)
            if state is None:
                return None
            state.last_status = code
            state.last_seen = ts
            if 200 <= code < 300:
                state.successes += 1
                # [T309] Un 200 remet le compteur d'échecs transport à zéro.
                state.transport_failures = 0
                # Un 200 observé est plus fort qu'un 429 antérieur : le bucket
                # est utilisable, on lève l'exhaustion.
                state.exhausted = False
                state.retry_after = 0.0
                state.reset_at = 0.0
                state.last_ok_at = ts
                state.source = "observed-ok"
            elif code == 429:
                state.failures += 1
                # [2026-12-13] Un Retry-After explicite du provider borne
                # TOUJOURS la réutilisation de l'IP, même sur un 429 non
                # classé quota : l'échéance donnée par le provider est
                # enregistrée et respectée. Sans Retry-After explicite, un
                # 429 transitoire ne parque pas l'IP (aucune échéance
                # connue : le prochain essai prouve).
                try:
                    _ra_transient = float(retry_after or 0.0)
                except (TypeError, ValueError):
                    _ra_transient = 0.0
                if not is_free_usage_error(error_type, body) and _ra_transient > 0:
                    state.exhausted = True
                    state.last_error = str(error_type or "429")
                    state.source = "provider-retry-after"
                    state.retry_after = max(0.0, _ra_transient)
                    state.reset_at = provider_reset_at(_ra_transient, now=ts)
                elif is_free_usage_error(error_type, body):
                    state.exhausted = True
                    state.last_error = "FreeUsageLimitError"
                    state.source = "observed"
                    try:
                        ra = float(retry_after or 0.0)
                    except (TypeError, ValueError):
                        ra = 0.0
                    state.retry_after = max(0.0, ra)
                    # [correctif Muse Ember 2026-12-15] Un 429 juste
                    # après un 200 (≤300 s, même éclat de trafic) prouve un
                    # refus transitoire (rafale/concurrence), pas un bucket
                    # journalier épuisé : parc court de re-test (120 s).
                    # Sans Retry-After explicite OU avec un Retry-After
                    # tronqué au plafond opencode (1200 s, cf. borne
                    # ``free.cooldown_cap_s`` appliquée en amont dans
                    # opencode.py) : le RA reçu vaut alors souvent
                    # exactement le plafond et ne distingue plus un vrai
                    # reset journalier d'un refus de rafale — l'IP restait
                    # bloquée ~1200 s, toutes les stations NordVPN
                    # tombaient en même temps et Muse Ember ne servait
                    # plus que via WARP. Sans 200 récent, le Retry-After
                    # explicite reste l'échéance provider exacte, sinon
                    # le reset journalier. Un nouveau 200 lève toujours
                    # le parc (branche 200 ci-dessus).
                    _recent_ok = (
                        state.last_ok_at > 0
                        and (ts - state.last_ok_at) <= 300.0
                    )
                    if _recent_ok and (ra <= 0 or ra >= _CAPPED_RETRY_AFTER_S):
                        state.reset_at = ts + 120.0
                        state.source = "rate-limited-after-200"
                    elif ra > 0:
                        state.reset_at = provider_reset_at(ra, now=ts)
                        state.source = "provider-retry-after"
                    else:
                        state.reset_at = provider_reset_at(ra, now=ts)
                        state.source = "provider-daily-reset"
                else:
                    state.transient_429 += 1
                    state.last_error = str(error_type or "429")
            else:
                state.failures += 1
                # [T309] Échec transport (0/réseau ou 5xx) : compte pour le
                # verdict "dead" après 3 échecs consécutifs sans 200 entre.
                state.transport_failures += 1
                state.last_error = str(error_type or code or "error")
            self._dirty = True
            # Un 200 est une preuve plus forte qu'un 429 : il doit être
            # persisté immédiatement, sinon un redémarrage avant le flush
            # recharge l'ancien 429 et re-bloque une IP qui servait.
            _force = bool(state.exhausted) or 200 <= code < 300
            if state.exhausted and state.reset_at > 0:
                _reset_out = float(state.reset_at)
        self._maybe_save(force=_force)
        return _reset_out

    def mark_exhausted(
        self,
        ip: Any,
        model: str | None,
        *,
        retry_after: float | None = None,
        error_type: str = "FreeUsageLimitError",
        now: float | None = None,
    ) -> float | None:
        return self.note_result(
            ip,
            model,
            429,
            error_type=error_type,
            retry_after=retry_after,
            now=now,
        )

    # ── lectures ───────────────────────────────────────────────────────────

    def verdict(self, ip: Any, model: str | None, now: float | None = None) -> dict[str, Any]:
        """Verdict explicite du bucket (feature 019 / T309).

        ``ours_used`` (notre compteur de requêtes) reste **informatif** : il
        ne décide jamais du verdict. Seuls comptent :

        - ``cooling`` : un 429 quota observé avec un `reset_at` futur
          (`evidence="429-quota"`, `cooling_until=reset_at`) ;
        - ``dead`` : trois échecs transport consécutifs sans 200 entre
          (`transport_failures >= 3`) ;
        - ``hot`` : un 200 récent prouvé (`last_ok_at` présent, bucket non
          épuisé, < 3 échecs transport) — notre compteur à 1 ne change rien ;
        - ``unknown`` : bucket inconnu, ou cooling expiré à re-tester
          (`evidence="cooling-expired-retest"`, `cooling_until=None`).

        Ne crée jamais de bucket (lecture seule, principe VII).
        """
        ts = self._now(now)
        with self._lock:
            # _get → _refresh lève `exhausted` et pose source="expired" quand
            # reset_at est passé : capturer AVANT pour distinguer un cooling
            # expiré (à re-tester) d'un bucket jamais prouvé.
            _pre = self._items.get(self._key(ip, model, ts))
            _was_exhausted_expired = bool(
                _pre is not None
                and _pre.exhausted
                and 0 < float(_pre.reset_at or 0.0) <= ts
            )
            state = self._get(self._key(ip, model, ts), ts, create=False)
            if state is None:
                return {
                    "verdict": "unknown",
                    "ours_used": 0,
                    "transport_failures": 0,
                    "cooling_until": None,
                    "evidence": "unknown",
                    "last_ok_at": 0.0,
                    "ip": server_ip_key(ip),
                    "model": model,
                }
            ours_used = int(state.requests)
            transport_failures = int(getattr(state, "transport_failures", 0) or 0)
            base = {
                "ours_used": ours_used,
                "transport_failures": transport_failures,
                "cooling_until": None,
                "evidence": "",
                "last_ok_at": float(state.last_ok_at or 0.0),
                "ip": state.ip,
                "model": model,
            }
            if state.exhausted and state.reset_at > ts:
                return {**base, "verdict": "cooling", "cooling_until": float(state.reset_at),
                        "evidence": "429-quota"}
            if transport_failures >= 3:
                return {**base, "verdict": "dead", "evidence": "transport-failures"}
            if state.last_ok_at > 0 and not state.exhausted:
                return {**base, "verdict": "hot", "evidence": "recent-200"}
            if state.exhausted or _was_exhausted_expired or str(state.source or "") == "expired":
                # Cooling expiré (ou reset_at passé) : à re-tester, pas chaud.
                return {**base, "verdict": "unknown", "evidence": "cooling-expired-retest"}
            return {**base, "verdict": "unknown", "evidence": "unproven"}

    def is_exhausted(self, ip: Any, model: str | None, now: float | None = None) -> bool:
        ts = self._now(now)
        with self._lock:
            state = self._get(self._key(ip, model, ts), ts, create=False)
            return bool(state and state.exhausted)

    def cooling_remaining(self, ip: Any, model: str | None, now: float | None = None) -> float | None:
        """Secondes avant libération du cooldown quota, ou ``None``.

        ``None`` = aucun verdict de cooldown explicite (bucket inconnu,
        jamais prouvé, ou cooling déjà expiré à re-tester) : l'appelant ne
        doit appliquer aucun plafond. Sinon, ce « jusqu'à » mural est la
        borne que plus aucune couche ne doit dépasser (025 INV-7 : le pool
        ne bloque pas au-delà du verdict ledger).
        """
        ts = self._now(now)
        with self._lock:
            state = self._get(self._key(ip, model, ts), ts, create=False)
            if state is None or not state.exhausted:
                return None
            reset_at = float(state.reset_at or 0.0)
            if reset_at <= 0.0:
                reset_at = next_utc_midnight(ts)
            if reset_at <= ts:
                # _refresh lève `exhausted` au prochain accès : expiré.
                return None
            return max(0.0, reset_at - ts)

    def usable(self, ip: Any, model: str | None, now: float | None = None) -> tuple[bool, str | None]:
        ts = self._now(now)
        with self._lock:
            state = self._get(self._key(ip, model, ts), ts, create=False)
            if state is None:
                # Principe VII : aucune preuve, aucun succès. Une IP jamais
                # testée n'est pas « usable » — c'est ce faux positif qui
                # faisait croire 2/6 à l'app et arrêtait les chaînes avant
                # leur premier probe.
                return False, "unproven"
            if state.exhausted:
                return False, "daily-bucket-exhausted"
            limit = max(0, int(self.daily_limit or 0))
            if limit > 0:
                reserve = max(1, int(round(limit * max(0.0, min(0.9, self.reserve_pct)))))
                if state.requests >= max(1, limit - reserve):
                    return False, "daily-bucket-reserve"
            return True, None

    def headroom(self, ip: Any, model: str | None, now: float | None = None) -> int:
        ts = self._now(now)
        with self._lock:
            state = self._get(self._key(ip, model, ts), ts, create=False)
            if state is None:
                return max(0, int(self.daily_limit or 0)) or 10**9
            if state.exhausted:
                return 0
            limit = max(0, int(self.daily_limit or 0))
            return max(0, limit - state.requests) if limit > 0 else 10**9

    def reset_at(self, ip: Any, model: str | None, now: float | None = None) -> float | None:
        ts = self._now(now)
        with self._lock:
            state = self._get(self._key(ip, model, ts), ts, create=False)
            if state is None or not state.exhausted or state.reset_at <= 0:
                return None
            return float(state.reset_at)

    def earliest_reset(self, now: float | None = None, *, bucket: str | None = None) -> float | None:
        ts = self._now(now)
        with self._lock:
            resets = []
            for state in self._items.values():
                self._refresh(state, ts)
                if bucket is not None and state.bucket != bucket:
                    continue
                if state.exhausted and state.reset_at > 0:
                    resets.append(float(state.reset_at))
            return min(resets) if resets else None

    def exhausted_ips(self, now: float | None = None) -> set[str]:
        """Clés IP stockées (``server_ip_key``) dont le bucket est épuisé.

        Les clés ne sont pas encore des blocs : les appelants les normalisent
        via ``quota_block`` (IPv4 → /32, IPv6 → /64). Utilisé par la rotation
        WARP pour éviter de recréer un conteneur dans un bloc dont le quota
        est déjà connu comme consommé.
        """
        ts = self._now(now)
        out: set[str] = set()
        with self._lock:
            for state in self._items.values():
                self._refresh(state, ts)
                if state.exhausted:
                    out.add(state.ip)
        return out

    def parked_ips(
        self, now: float | None = None, *, window_s: float = 1800.0
    ) -> set[str]:
        """IPs épuisées dont le reset est proche (park plutôt que rotation)."""
        ts = self._now(now)
        try:
            window = max(1.0, float(window_s))
        except (TypeError, ValueError):
            window = 1800.0
        out: set[str] = set()
        with self._lock:
            for state in self._items.values():
                self._refresh(state, ts)
                if (
                    state.exhausted
                    and state.reset_at > ts
                    and (state.reset_at - ts) <= window
                ):
                    out.add(state.ip)
        return out

    def snapshot(self, limit: int = 80, now: float | None = None) -> list[dict[str, Any]]:
        ts = self._now(now)
        with self._lock:
            for state in self._items.values():
                self._refresh(state, ts)
            items = sorted(self._items.values(), key=lambda s: float(s.last_seen or 0.0), reverse=True)
            out = []
            for state in items[: max(1, int(limit))]:
                row = state.to_dict()
                row["retry_in_s"] = round(max(0.0, state.reset_at - ts), 1) if state.exhausted else 0.0
                row["reset_at_iso"] = (
                    time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(state.reset_at))
                    if state.reset_at > 0
                    else None
                )
                out.append(row)
            return out

    # ── persistance ────────────────────────────────────────────────────────

    def _ensure_sqlite(self) -> None:
        with contextlib.suppress(Exception):
            from rotation.infrastructure.db.migrate import (
                apply_schema,
                connect,
            )

            conn = connect(self._path)
            try:
                apply_schema(conn)
            finally:
                conn.close()

    def _load_sqlite(self) -> None:
        try:
            conn = sqlite3.connect(self._path, timeout=10.0)
            conn.row_factory = sqlite3.Row
            try:
                rows = conn.execute(
                    "SELECT ip, day, bucket, used, successes, failures, "
                    "last_status, last_error, reset_at, source, "
                    "first_seen_at, last_seen_at, last_ok_at FROM quota_buckets"
                ).fetchall()
            finally:
                conn.close()
        except Exception:
            return
        now = self._now(None)
        for row in rows:
            ip_key = server_ip_key(row["ip"])
            if is_logical_proxy_key(ip_key):
                continue
            status = int(row["last_status"] or 0)
            reset_at = float(row["reset_at"] or 0.0)
            state = BucketState(
                ip=ip_key,
                day=str(row["day"]),
                bucket=str(row["bucket"] or "default"),
                requests=max(0, int(row["used"] or 0)),
                successes=max(0, int(row["successes"] or 0)),
                failures=max(0, int(row["failures"] or 0)),
                last_status=max(0, status),
                last_error=str(row["last_error"] or ""),
                reset_at=max(0.0, reset_at),
                exhausted=status == 429 and reset_at > now,
                first_seen=max(0.0, float(row["first_seen_at"] or 0.0)),
                last_seen=max(0.0, float(row["last_seen_at"] or 0.0)),
                # Le vrai dernier 200 survit au restart (colonne additive).
                last_ok_at=max(0.0, float(row["last_ok_at"] or 0.0)),
                source=str(row["source"] or "observed"),
            )
            # [2026-12-13] Le ``reset_at`` relu est l'échéance provider
            # enregistrée : on le respecte tel quel. L'ancien rattrapage
            # « grace-after-200 » (+120 s) réutilisait l'IP avant son
            # échéance provider — supprimé.
            self._items[(state.ip, state.day, state.bucket)] = state
        self._enforce_cap_locked()
        self._prune_locked(now)
        # Purge durable des buckets hérités ``socks5:*`` (identifiants de
        # station utilisés à tort comme IP par les anciennes versions).
        with contextlib.suppress(Exception):
            conn = sqlite3.connect(self._path, timeout=10.0)
            try:
                conn.execute("DELETE FROM quota_buckets WHERE ip LIKE 'socks5:%'")
                conn.commit()
            finally:
                conn.close()

    def _load(self) -> None:
        if not self.persist:
            return
        if self._sqlite:
            self._load_sqlite()
            return
        try:
            with open(self._path, encoding="utf-8") as f:
                raw = json.load(f) or {}
            items = raw.get("items") if isinstance(raw, dict) else raw
            if not isinstance(items, list):
                return
            for rec in items:
                state = BucketState.from_dict(rec)
                if state is None or is_logical_proxy_key(state.ip):
                    continue
                self._items[(state.ip, state.day, state.bucket)] = state
            self._enforce_cap_locked()
            self._prune_locked(self._now(None))
        except FileNotFoundError:
            return
        except Exception:
            return

    def _prune_locked(self, now: float) -> None:
        try:
            days = max(1, int(self.max_age_days))
        except (TypeError, ValueError):
            days = 3
        cutoff = utc_day(now - days * _DAY_S)
        for key in list(self._items):
            if key[1] < cutoff:
                self._items.pop(key, None)
        self._enforce_cap_locked()

    def prune(self, now: float | None = None) -> int:
        ts = self._now(now)
        with self._lock:
            before = len(self._items)
            self._prune_locked(ts)
            return before - len(self._items)

    def _save_sqlite(self) -> None:
        with self._lock:
            states = list(self._items.values())
            saved_at = self._now(None)
        try:
            conn = sqlite3.connect(self._path, timeout=10.0)
            try:
                for state in states:
                    conn.execute(
                        "INSERT OR IGNORE INTO egress_ips("
                        "ip, first_seen_at, last_seen_at, state"
                        ") VALUES(?,?,?,'fresh')",
                        (
                            state.ip,
                            state.first_seen or saved_at,
                            state.last_seen or saved_at,
                        ),
                    )
                    conn.execute(
                        "INSERT INTO quota_buckets("
                        "ip, model, day, bucket, used, successes, failures, "
                        "last_status, last_error, reset_at, last_ok_at, source, "
                        "first_seen_at, last_seen_at"
                        ") VALUES(?,'default',?,?,?,?,?,?,?,?,?,?,?,?) "
                        "ON CONFLICT(ip, model, day, bucket) DO UPDATE SET "
                        "used=excluded.used, successes=excluded.successes, "
                        "failures=excluded.failures, "
                        "last_status=excluded.last_status, "
                        "last_error=excluded.last_error, "
                        "reset_at=excluded.reset_at, "
                        "last_ok_at=excluded.last_ok_at, source=excluded.source, "
                        "last_seen_at=excluded.last_seen_at",
                        (
                            state.ip,
                            state.day,
                            state.bucket,
                            int(state.requests),
                            int(state.successes),
                            int(state.failures),
                            int(state.last_status),
                            state.last_error,
                            state.reset_at or None,
                            state.last_ok_at or None,
                            state.source,
                            state.first_seen or saved_at,
                            state.last_seen or saved_at,
                        ),
                    )
                conn.commit()
            finally:
                conn.close()
            self._last_save = saved_at
            self._dirty = False
        except Exception:
            return

    def _save(self) -> None:
        if not self.persist:
            return
        if self._sqlite:
            self._save_sqlite()
            return
        with self._lock:
            payload: dict[str, Any] = {
                "version": 1,
                "saved_at": self._now(None),
                "items": [state.to_dict() for state in self._items.values()],
            }
        try:
            with self._save_lock:
                os.makedirs(os.path.dirname(self._path), exist_ok=True)
                tmp = self._path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
                os.replace(tmp, self._path)
            self._last_save = payload["saved_at"]
            self._dirty = False
        except Exception:
            return

    def _maybe_save(self, *, force: bool = False) -> None:
        if not self.persist:
            return
        now = self._now(None)
        try:
            interval = max(0.0, float(self.save_interval_s))
        except (TypeError, ValueError):
            interval = 2.0
        if not force and (now - self._last_save) < interval:
            return
        self._save()

    def flush(self) -> None:
        self._save()

    def export_state(self) -> list[dict[str, Any]]:
        with self._lock:
            return [state.to_dict() for state in self._items.values()]

    def restore_state(self, data: Any) -> None:
        if not isinstance(data, list):
            return
        with self._lock:
            for rec in data:
                state = BucketState.from_dict(rec)
                if state is None or is_logical_proxy_key(state.ip):
                    continue
                self._items[(state.ip, state.day, state.bucket)] = state
            self._enforce_cap_locked()

    def clear(self, ip: Any = None, model: str | None = None) -> int:
        """Efface des buckets (tous, une IP, ou un bucket modèle).

        Utile après une correction de corps : des 429 « faux quota » ont pu
        marquer des IPs saines. Le prochain passage les re-teste.
        """
        with self._lock:
            if ip is None and model is None:
                count = len(self._items)
                self._items.clear()
            else:
                key_ip = server_ip_key(ip) if ip is not None else None
                key_bucket = bucket_for(model, self.bucket_mode) if model is not None else None
                keys = [
                    key
                    for key in self._items
                    if (key_ip is None or key[0] == key_ip)
                    and (key_bucket is None or key[2] == key_bucket)
                ]
                count = len(keys)
                for key in keys:
                    self._items.pop(key, None)
            self._dirty = True
        self._maybe_save(force=True)
        return count


__all__ = [
    "BucketState",
    "QuotaLedger",
    "bucket_for",
    "next_utc_midnight",
    "provider_reset_at",
    "server_ip_key",
    "utc_day",
]
