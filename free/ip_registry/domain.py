"""Pure domain objects for the IP registry and allocator.

No I/O, no provider import, no database import.  Everything here is testable
in isolation and safe to use from any adapter.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any


class IpState(StrEnum):
    """Lifecycle of an observed egress IP."""

    FRESH = "fresh"
    CANDIDATE = "candidate"
    CLAIMED = "claimed"
    ASSIGNED = "assigned"
    EXHAUSTED = "exhausted"
    ERROR = "error"
    RETIRED = "retired"


class NeedReason(StrEnum):
    """Why a station needs a new IP."""

    NO_IP = "no_ip"
    DISCONNECTED = "disconnected"
    UNHEALTHY = "unhealthy"
    QUOTA_429 = "quota_429"
    ROTATION = "rotation"
    CYCLE = "cycle"
    MANUAL = "manual"


@dataclass(frozen=True, slots=True)
class Server:
    """One NordVPN server from the catalog (not an observed egress).

    ``source_id`` names the registry that supplied the row and ``stale``
    marks data that did not come from a fresh primary snapshot (fallback
    source, supplementary static catalog or failed refresh).  Both travel
    with the row so the SQLite ``servers`` table keeps provenance instead of
    silently flattening every source into one list.
    """

    hostname: str
    country: str
    server_ip: str | None = None
    city: str | None = None
    load: float = 0.0
    technologies: tuple[str, ...] = ()
    source_id: str = ""
    stale: bool = False
    catalog_fetched_at: float | None = None


@dataclass(frozen=True, slots=True)
class GeoFilter:
    """Optional geography constraint.  Empty countries == no constraint."""

    countries: frozenset[str] = field(default_factory=frozenset)
    require: bool = False

    def allows(self, country: str) -> bool:
        if not self.require or not self.countries:
            return True
        return country in self.countries


@dataclass(frozen=True, slots=True)
class IpRecord:
    """Materialized state for one observed egress IP.

    ``egress_ip`` is the public IP observed upstream (the quota key).
    ``hostname`` is the NordVPN server to reconnect to (the binder key).
    """

    egress_ip: str
    hostname: str
    country: str
    state: IpState = IpState.FRESH
    score: float = 50.0
    last_status: int | None = None
    last_tested_at: float | None = None
    last_ok_at: float | None = None
    reset_at: float | None = None
    error_until: float | None = None
    latency_ms: float | None = None
    tests: int = 0
    successes: int = 0
    failures: int = 0
    assigned_station: int | None = None
    assigned_at: float | None = None
    lease_id: str | None = None
    lease_expires_at: float | None = None
    version: int = 0

    def is_leased(self, now: float) -> bool:
        return bool(self.lease_id) and self.lease_expires_at is not None and now < self.lease_expires_at

    def is_exhausted(self, now: float) -> bool:
        return self.reset_at is not None and now < self.reset_at

    def is_in_error_cooldown(self, now: float) -> bool:
        return self.error_until is not None and now < self.error_until

    def is_assigned(self) -> bool:
        return self.assigned_station is not None

    def with_state(self, state: IpState, *, version: int | None = None) -> IpRecord:
        return replace(
            self,
            state=state,
            version=(self.version + 1 if version is None else version),
        )


@dataclass(frozen=True, slots=True)
class Lease:
    lease_id: str
    egress_ip: str
    hostname: str
    station: int
    expires_at: float

    def is_valid(self, now: float) -> bool:
        return now < self.expires_at


@dataclass(frozen=True, slots=True)
class ProbeResult:
    """Result of one official free probe."""

    status: int
    tested_at: float
    retry_after_s: float = 0.0
    latency_ms: float | None = None
    error: str | None = None
    # A 200 is only a recovery when the stream actually produced content.
    # ``valid`` stays True for the legacy/status-only path; the scanner turns
    # on SSE validation and sets it to False on an error/empty first frame.
    valid: bool = True
    validation: str | None = None
    # Stable template fingerprint (body + header order + UA/client/version).
    # The full byte-exact body test remains the source of truth; this makes
    # every live probe auditable without logging session values.
    request_fingerprint: str = ""
    # 429 taxonomy from the response body: daily | rate_limit | transient |
    # unknown. The scanner must not blacklist an IP until midnight for a
    # transient upstream overload.
    quota_scope: str = ""

    @property
    def ok(self) -> bool:
        return self.status == 200 and self.valid

    @property
    def is_quota_429(self) -> bool:
        return self.status == 429 and self.retry_after_s > 0


@dataclass(frozen=True, slots=True)
class RuntimeResult:
    """A 429/error observed while an assigned IP is serving a request."""

    request_id: str
    station: int
    hostname: str
    egress_ip: str
    observed_at: float
    status: int
    retry_after_s: float = 0.0
    error_type: str | None = None
    content_started: bool = False

    @property
    def is_quota_429(self) -> bool:
        return self.status == 429 and self.retry_after_s > 0


@dataclass(frozen=True, slots=True)
class BindResult:
    """Result of binding a station to a server hostname."""

    ok: bool
    hostname: str
    egress_ip: str | None = None
    error: str | None = None
    mismatch: bool = False


_ALLOWED_TRANSITIONS: dict[IpState, frozenset[IpState]] = {
    IpState.FRESH: frozenset({IpState.CANDIDATE, IpState.CLAIMED, IpState.ERROR, IpState.RETIRED}),
    IpState.CANDIDATE: frozenset({IpState.CLAIMED, IpState.EXHAUSTED, IpState.ERROR, IpState.RETIRED}),
    IpState.CLAIMED: frozenset({IpState.ASSIGNED, IpState.CANDIDATE, IpState.EXHAUSTED, IpState.ERROR}),
    IpState.ASSIGNED: frozenset({IpState.CANDIDATE, IpState.EXHAUSTED, IpState.ERROR, IpState.RETIRED}),
    IpState.EXHAUSTED: frozenset({IpState.CANDIDATE, IpState.RETIRED}),
    IpState.ERROR: frozenset({IpState.CANDIDATE, IpState.RETIRED}),
    IpState.RETIRED: frozenset(),
}


def can_transition(
    source: IpState,
    target: IpState,
    *,
    now: float,
    record: IpRecord | None = None,
) -> bool:
    """Validate a lifecycle transition, including time-based guards.

    ``EXHAUSTED -> CANDIDATE`` is allowed only once ``reset_at`` is reached.
    ``ERROR -> CANDIDATE`` is allowed only once ``error_until`` is reached.
    """

    if target not in _ALLOWED_TRANSITIONS.get(source, frozenset()):
        return False
    if source is IpState.EXHAUSTED and target is IpState.CANDIDATE:
        return record is not None and record.reset_at is not None and now >= record.reset_at
    if source is IpState.ERROR and target is IpState.CANDIDATE:
        return record is not None and record.error_until is not None and now >= record.error_until
    return True


def _station_field(state: Any, *names: str, default: Any = None) -> Any:
    """Read the first present value from a mapping or an object.

    ``None`` is treated as "unknown" and falls through to the next alias;
    explicit ``False``/``0`` are kept so a caller can veto a keep decision.
    """

    for name in names:
        if isinstance(state, Mapping):
            if name in state and state[name] is not None:
                return state[name]
        else:
            value = getattr(state, name, None)
            if value is not None:
                return value
    return default


def _as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _valid_client_evidence(evidence: Any, ip: str) -> bool:
    """A proof is a real 200 tied to this egress IP, never a mere tunnel-up."""

    if evidence is True:
        return True
    if not isinstance(evidence, Mapping):
        return False
    status = evidence.get("status")
    if status is not None:
        try:
            if int(status) != 200:
                return False
        except (TypeError, ValueError):
            return False
    evidence_ip = str(evidence.get("egress_ip") or evidence.get("ip") or "").strip()
    if evidence_ip and ip and evidence_ip != ip:
        return False
    at = evidence.get("at")
    if at is not None and _as_float(at) is None:
        return False
    # A 200 without a timestamp is still a persisted proof (older rows);
    # any explicit status/source/model marker is enough to accept it.
    return bool(at is not None or evidence.get("source") or evidence.get("model") or status == 200)


def tunnel_must_be_kept(
    station_state: Any,
    *,
    proven_ips: set[str] | None = None,
) -> tuple[bool, str]:
    """Un tunnel utilisable est conservé tel quel (pas de rebind ni rotation).

    A station is kept only when *all* observable conditions say it can serve:
    tunnel status up (``connected``/``degraded``), an egress IP, a client proof
    (live ``client_usable``, recorded evidence, or a persisted proven IP), and
    no known quota exhaustion. Unknown quota stays conservative: the tunnel is
    kept rather than restarted.

    Returns ``(True, "usable")`` when the caller must leave the station alone,
    otherwise ``(False, reason)`` so the normal repair path may run.
    """

    vpn = _station_field(station_state, "vpn", default={})
    vpn = vpn if isinstance(vpn, Mapping) else {}

    status = str(
        _station_field(
            station_state,
            "vpn_status",
            "status",
            default=vpn.get("status") or vpn.get("vpn_status") or "",
        )
        or ""
    ).strip().lower()
    ip = str(
        _station_field(
            station_state,
            "current_ip",
            "ip",
            "egress_ip",
            default=vpn.get("current_ip") or vpn.get("ip") or vpn.get("egress_ip") or "",
        )
        or ""
    ).strip()
    egress = str(
        _station_field(
            station_state,
            "egress_state",
            default=vpn.get("egress_state") or "",
        )
        or ""
    ).strip().lower()

    if _station_field(station_state, "tunnel_down", default=False):
        return False, "tunnel_down"
    if status in ("error", "disconnected", "stopped", "tunnel_down", "dead"):
        return False, f"status={status or 'unknown'}"
    if status not in ("connected", "degraded"):
        return False, f"status={status or 'unknown'}"
    if egress == "tunnel_down":
        return False, "tunnel_down"
    if not ip or ip.lower() in ("none", "unknown", "null"):
        return False, "no-ip"

    # Authoritative exhaustion markers beat an optimistic counter.
    for key in ("quota_exhausted", "quota_spent", "spent"):
        if bool(_station_field(station_state, key, default=False)):
            return False, "quota-exhausted"
    ip_state = str(_station_field(station_state, "ip_state", default="") or "").strip().lower()
    if ip_state in ("spent", "exhausted", "burned"):
        return False, f"ip-state={ip_state}"

    reasons = " ".join(
        str(_station_field(station_state, key, default="") or "")
        for key in (
            "non_routable_reason",
            "client_usable_reason",
            "model_usable_reason",
            "quota_reason",
        )
    ).lower()
    exhausted_markers = (
        "daily-bucket-exhausted",
        "quota=quota-blocked",
        "quota=exhausted",
        "quota=bad-ip",
        "quota-blocked",
    )
    if any(marker in reasons for marker in exhausted_markers):
        return False, "quota-exhausted"

    # Any known zero headroom (station quota or (model, IP) lease) means the
    # station may rotate. ``quota=reserve``/``draining`` stay usable: the
    # reserve is not an exhausted bucket.
    quota_values: list[float] = []
    for key in (
        "remaining",
        "quota_remaining",
        "remaining_quota",
        "headroom",
        "quota_headroom",
    ):
        value = _as_float(_station_field(station_state, key))
        if value is not None:
            quota_values.append(value)
    lease = _station_field(station_state, "quota_lease")
    if isinstance(lease, Mapping):
        value = _as_float(lease.get("headroom"))
        if value is not None:
            quota_values.append(value)
    if any(value <= 0 for value in quota_values):
        return False, "quota-exhausted"

    client_usable = bool(_station_field(station_state, "client_usable", default=False))
    proof_valid = bool(
        _station_field(station_state, "proof_valid", "has_client_proof", default=False)
    )
    evidence = _station_field(
        station_state,
        "last_evidence",
        "client_evidence",
        "evidence",
    )
    if not (client_usable or proof_valid or _valid_client_evidence(evidence, ip)):  # noqa: SIM102
        if not (proven_ips and ip in {str(item).strip() for item in proven_ips if item}):
            return False, "no-client-proof"

    return True, "usable"
