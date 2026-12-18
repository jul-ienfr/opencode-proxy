"""Planificateur de rotation proactive (drain, spare, rotations concurrentes).

Il ne lance aucune rotation : il décide *quand* et *laquelle*, à partir des
leases IP/quota. Le pool applique la décision via ``_launch_rotation``.

Règles :

- rotations concurrentes par station, bornées par ``max_concurrent`` ;
- jamais la dernière station active sans spare ;
- avec un spare qualifié : promotion du spare avant drain (zéro trou) ;
- sans spare : capacité N-1 visible, une rotation par station à la fois.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from free.ip_quota import BAD, DRAINING, EXHAUSTED, IpQuotaLease, QuotaProfile


@dataclass
class RotationDecision:
    station: int
    action: str
    reason: str
    model: str
    ip: str
    headroom: int
    spare_used: bool = False
    state: str = DRAINING

    def snapshot(self) -> dict[str, Any]:
        return {
            "station": self.station,
            "action": self.action,
            "reason": self.reason,
            "model": self.model,
            "ip": self.ip,
            "headroom": self.headroom,
            "spare_used": self.spare_used,
            "state": self.state,
        }


@dataclass
class RotationPlanner:
    enabled: bool = True
    max_concurrent: int = 6
    min_active: int = 1
    profile: QuotaProfile = field(default_factory=QuotaProfile)
    in_flight: int = 0
    rotations: deque[float] = field(default_factory=lambda: deque(maxlen=512))
    last_decision: RotationDecision | None = None
    last_defer_reason: str | None = None

    def _active_rotations(self, now: float) -> int:
        return max(0, int(self.in_flight))

    def note_started(self, now: float | None = None) -> None:
        self.in_flight = max(0, int(self.in_flight)) + 1
        self.rotations.append(float(now if now is not None else time.monotonic()))

    def note_finished(self) -> None:
        self.in_flight = max(0, int(self.in_flight) - 1)

    def rotations_last_hour(self, now: float | None = None) -> int:
        ts = float(now if now is not None else time.monotonic())
        while self.rotations and ts - self.rotations[0] > 3600.0:
            self.rotations.popleft()
        return len(self.rotations)

    def should_rotate(self, lease: IpQuotaLease, *, now: float | None = None) -> bool:
        if self.profile.estimate_enabled:
            if lease.state in (DRAINING, EXHAUSTED):
                return True
            # A 429 must not trigger a rotation here: the ledger already marks the
            # IP and the station allocator owns the egress repair. Rotating on
            # every 429 (3 recent) burned the fresh-IP inventory in minutes.
            return False
        # [quota-provider-only] En mode provider, seul un vrai blocage
        # provider (429 avec échéance ou 429 sans échéance en attente d'un
        # 200 réel) justifie une rotation ; le headroom estimé est ignoré.
        ts = float(now if now is not None else time.monotonic())
        lease.refresh(self.profile, ts)
        if lease.state == BAD:
            return True
        return bool(lease.blocked_until and lease.blocked_until > ts)

    def plan(
        self,
        leases: Iterable[IpQuotaLease],
        *,
        active_count: int,
        qualified_spares: int = 0,
        rotation_in_flight: bool = False,
        now: float | None = None,
    ) -> RotationDecision | None:
        if not self.enabled:
            self.last_defer_reason = "disabled"
            return None
        ts = float(now if now is not None else time.monotonic())
        active = max(
            self._active_rotations(ts),
            int(rotation_in_flight) if isinstance(rotation_in_flight, int) else 0,
        )
        if active >= max(1, int(self.max_concurrent)):
            self.last_defer_reason = "rotation-in-flight"
            return None
        if int(active_count) <= max(1, int(self.min_active)):
            self.last_defer_reason = "last-active"
            return None
        # Même horloge injectée partout : ``now=ts`` (sinon un test/plan à
        # échéance fournie comparerait ``blocked_until`` au monotone réel).
        candidates = [lease for lease in leases if self.should_rotate(lease, now=ts)]
        if not candidates:
            self.last_defer_reason = "no-draining"
            return None
        # La pire IP d'abord : moins de headroom, plus de 429 récents, puis
        # l'identifiant de station pour un ordre déterministe. En mode
        # provider, le headroom estimé n'ordonne plus : 429 récents d'abord.
        if self.profile.estimate_enabled:
            candidates.sort(key=lambda l: (l.headroom, -l.recent_429, l.station, l.model))
        else:
            candidates.sort(
                key=lambda l: (
                    -int(l.recent_429),
                    -float(l.blocked_until or 0.0),
                    l.station,
                    l.model,
                )
            )
        target = candidates[0]
        spare = int(qualified_spares) > 0
        if not spare and int(active_count) <= 1:
            self.last_defer_reason = "no-qualified-spare"
            return None
        if self.profile.estimate_enabled:
            reason = "quota-draining" if target.state == DRAINING else "quota-threshold"
        else:
            reason = "provider-429"
        decision = RotationDecision(
            station=int(target.station),
            action="promote_spare" if spare else "rotate_one",
            reason=reason,
            model=target.model,
            ip=target.ip,
            headroom=target.headroom,
            spare_used=spare,
            state=target.state,
        )
        self.last_decision = decision
        self.last_defer_reason = None
        return decision

    def snapshot(self, now: float | None = None) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "in_flight": self.in_flight,
            "max_concurrent": self.max_concurrent,
            "min_active": self.min_active,
            "rotations_last_hour": self.rotations_last_hour(now),
            "last_decision": self.last_decision.snapshot() if self.last_decision else None,
            "last_defer_reason": self.last_defer_reason,
        }


__all__ = ["RotationDecision", "RotationPlanner"]
