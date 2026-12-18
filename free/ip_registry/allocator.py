"""Station allocator: needs → claim → bind → probe → assign/freeze.

The allocator is deliberately small and dependency-injected.  It never talks
to Docker, curl or SQLite directly: it uses the ports.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from .domain import GeoFilter, NeedReason
from .ports import IpRegistry, ProbeClient, StationBinder


@dataclass(frozen=True, slots=True)
class StationNeed:
    station: int
    reason: NeedReason
    geo: GeoFilter | None = None


@dataclass(frozen=True, slots=True)
class AllocationOutcome:
    station: int
    ok: bool
    egress_ip: str | None = None
    hostname: str | None = None
    attempts: int = 0
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class AllocationReport:
    outcomes: tuple[AllocationOutcome, ...] = field(default_factory=tuple)

    @property
    def ok_count(self) -> int:
        return sum(1 for outcome in self.outcomes if outcome.ok)

    @property
    def failed(self) -> tuple[AllocationOutcome, ...]:
        return tuple(outcome for outcome in self.outcomes if not outcome.ok)


class IpAllocator:
    """Allocate one IP per station that needs it."""

    def __init__(
        self,
        registry: IpRegistry,
        binder: StationBinder,
        probe: ProbeClient,
        *,
        model: str,
        lease_ttl_s: float = 300.0,
        max_attempts: int = 20,
        clock: Callable[[], float] = time.time,
        preflight: Any | None = None,
        preflight_timeout_s: float = 3.0,
        preflight_budget_s: float = 30.0,
    ) -> None:
        self._registry = registry
        self._binder = binder
        self._probe = probe
        self._model = model
        self._lease_ttl_s = max(1.0, float(lease_ttl_s))
        self._max_attempts = max(1, int(max_attempts))
        self._clock = clock
        # [P0 2026-11-20] T106 — filtre optionnel des endpoints injoignables
        # avant claim/bind (cf. `allocate`). `None` = comportement historique,
        # ce qui garde les doubles de test et les appelants existants valides.
        self._preflight = preflight
        self._preflight_timeout_s = max(0.1, float(preflight_timeout_s))
        self._preflight_budget_s = max(0.1, float(preflight_budget_s))

    async def run(self, needs: Iterable[StationNeed]) -> AllocationReport:
        outcomes = tuple([await self.allocate(need) for need in needs])
        return AllocationReport(outcomes=outcomes)

    async def _preflight_filter(
        self,
        candidates: list[Any],
        need: StationNeed,
        now: float,
    ) -> list[Any]:
        """Écarte les candidats dont l'endpoint est injoignable (T106).

        Fail-open : toute erreur du preflight (module absent, exception,
        forme inattendue) rend la liste **inchangée**. Un filtre de confort
        ne doit jamais empêcher une allocation qui aurait pu réussir.
        """
        try:
            rows = [
                {
                    "hostname": str(getattr(c, "hostname", "") or ""),
                    "transport": str(getattr(c, "transport", "") or "wireguard"),
                }
                for c in candidates
            ]
            if not any(row["hostname"] for row in rows):
                return candidates
            transport = rows[0]["transport"] or "wireguard"
            preflight = self._preflight
            if preflight is None:
                return candidates
            results = await preflight.preflight_many(
                rows,
                transport,
                timeout=self._preflight_timeout_s,
                budget_s=self._preflight_budget_s,
            )
            ok_hosts = {
                str(getattr(r, "hostname", "") or "")
                for r in (results or ())
                if bool(getattr(r, "ok", False))
            }
            if not ok_hosts:
                # Rien ne passe : le preflight n'apporte pas d'information
                # utile (réseau local en panne ?) → on ne filtre pas.
                return candidates
            kept = [c for c in candidates if str(getattr(c, "hostname", "") or "") in ok_hosts]
            return kept or candidates
        except Exception:
            return candidates

    async def allocate(self, need: StationNeed) -> AllocationOutcome:
        now = self._clock()
        candidates = self._registry.eligible(
            geo=need.geo,
            now=now,
            limit=self._max_attempts,
        )
        # [P0 2026-11-20] T106 — PREFLIGHT avant claim/bind.
        #
        # Mesure de l'audit : 81,9 % des tentatives mouraient en `bind_error`
        # (33 383 sur 40 761), et chaque échec consommait un lease puis le
        # relâchait. Le preflight existait déjà (câblé dans la qualification)
        # mais n'était pas appelé ici — le seul chemin qui produit ces échecs.
        # Il ne décide pas la qualité (un candidat qui passe doit quand même
        # être bind et sondé) : il filtre les endpoints injoignables (DNS,
        # port, handshake) en 3 s chacun, sans ouvrir de tunnel.
        if self._preflight is not None and candidates:
            candidates = await self._preflight_filter(candidates, need, now)
            now = self._clock()
        attempts = 0
        last_reason = "no-candidate" if not candidates else "all-candidates-failed"
        for candidate in candidates:
            attempts += 1
            lease = self._registry.claim(
                candidate.egress_ip,
                station=need.station,
                ttl_s=self._lease_ttl_s,
                now=now,
            )
            if lease is None:
                last_reason = "claim-lost"
                continue
            try:
                bind = await self._binder.assign(need.station, candidate.hostname)
            except Exception as exc:
                self._registry.release(lease, "bind_exception", now)
                last_reason = f"bind_exception:{type(exc).__name__}"
                now = self._clock()
                continue
            if not bind.ok:
                self._registry.release(lease, "bind_error", now)
                last_reason = f"bind_error:{bind.error or 'unknown'}"
                now = self._clock()
                continue
            if bind.egress_ip and bind.egress_ip != candidate.egress_ip:
                self._registry.release(lease, "egress_mismatch", now)
                last_reason = (
                    f"egress_mismatch:{candidate.egress_ip}->{bind.egress_ip}"
                )
                now = self._clock()
                continue
            try:
                result = await self._probe.probe(need.station, self._model)
            except Exception as exc:
                self._registry.release(lease, "probe_exception", now)
                last_reason = f"probe_exception:{type(exc).__name__}"
                now = self._clock()
                continue
            self._registry.record(lease, result)
            if result.ok:
                assigned = self._registry.assign(lease, now)
                if assigned is not None:
                    return AllocationOutcome(
                        station=need.station,
                        ok=True,
                        egress_ip=assigned.egress_ip,
                        hostname=assigned.hostname,
                        attempts=attempts,
                    )
                self._registry.release(lease, "assign_error", now)
                last_reason = "assign_error"
            elif result.status == 429:
                self._registry.release(lease, "quota_429", now)
                last_reason = "quota_429"
            else:
                self._registry.release(lease, "probe_error", now)
                last_reason = f"probe_error:{result.status}"
            now = self._clock()
        return AllocationOutcome(
            station=need.station,
            ok=False,
            attempts=attempts,
            reason=last_reason,
        )
