"""Rotation binder backed by the 016 control plane client.

The binder is deliberately thin: it forwards the ordered candidate list to the
fork and maps the terminal job to :class:`BindResult`.  It never calls
``docker exec``/``docker cp`` and never re-scores a candidate.  The legacy
:class:`~free.ip_registry.adapters.gluetun_control.GluetunControlBinder` stays
available as the cold fallback when the control plane is unreachable.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from free.control_plane.client import GluetunControlClient, legacy_fallback_reason
from free.control_plane.errors import (
    ActiveJob,
    ControlPlaneError,
    ControlPlaneTimeout,
    ControlPlaneUnavailable,
    Exhausted,
    UnknownTarget,
)
from free.control_plane.models import (
    Attempt,
    Constraints,
    ServerCandidate,
    SwitchJob,
    TunnelTarget,
)

from ..domain import BindResult


@dataclass(frozen=True, slots=True)
class RotationOutcome:
    """Terminal view of ``POST /v1/vpn/rotate``.

    ``exhausted`` and ``rolled_back`` are ordinary outcomes, never exceptions
    the caller must translate into a station disable: the station stays
    repairable by the next cycle.
    """

    station: int
    state: str
    ok: bool = False
    exhausted: bool = False
    rolled_back: bool = False
    hostname: str = ""
    egress_ip: str | None = None
    attempts: tuple[Attempt, ...] = ()
    error: str = ""
    job: SwitchJob | None = field(default=None, repr=False)


class GluetunControlV2Binder:
    """Async binder that drives ``POST /v1/vpn/switch`` and ``/rotate``."""

    # The hybrid binder uses this marker to give the control plane the first
    # attempt and to collapse the per-transport chain loop into one call.
    is_control_plane = True

    def __init__(
        self,
        client: GluetunControlClient,
        *,
        station: int,
        cycle_id: str,
        transport_policy: str | list[str] | None = None,
        legacy: object | None = None,
        on_fallback: Callable[[str], None] | None = None,
        hot_wait_s: float = 45.0,
        hot_poll_s: float = 1.0,
        to_thread: Callable[..., Awaitable[Any]] = asyncio.to_thread,
    ) -> None:
        self._client = client
        self._station = int(station)
        self._cycle_id = str(cycle_id or "").strip()
        if not self._cycle_id:
            raise ValueError("cycle_id must not be empty")
        self._transport_policy = transport_policy
        self._legacy = legacy
        self._on_fallback = on_fallback
        self._hot_wait_s = max(1.0, float(hot_wait_s))
        self._hot_poll_s = max(0.05, float(hot_poll_s))
        self._to_thread = to_thread

    async def assign(
        self,
        station: int,
        hostname: str,
        country: str | None = None,
        *,
        expected_egress_ip: str | None = None,
        idempotency_key: str | None = None,
        vpn_type: str | None = None,
        openvpn_protocol: str | None = None,
        **_: object,
    ) -> BindResult:
        hostname = str(hostname or "").strip()
        if not hostname:
            return BindResult(False, hostname, error="empty-hostname")

        # Hot path: the chain already resolved the transport per candidate.
        # Apply type + protocol + hostname through the fork's in-place
        # settings endpoint. This changes the VPN loop without recreating nor
        # restarting the container, and it is the only path that can cross
        # OpenVPN <-> WireGuard while the fork executor still remembers the
        # startup VPN type.
        hot_type = str(vpn_type or "").strip().lower()
        if hot_type in ("auto", "wireguard", "openvpn"):
            if hot_type == "auto":
                hot_type = "wireguard"
            body = self._hot_settings_body(hostname, hot_type, openvpn_protocol)
            egress = ""
            _hot_failed = False
            try:
                egress = await self._to_thread(
                    self._hot_settings_bind, hostname, body
                )
            except Exception as exc:  # noqa: BLE001 - transport-grade hot failure
                # [fix assign 2026-12-14] The hot-settings PUT timed out on
                # every candidate (10 s) while a direct fork ``switch``
                # committed in ~1.5 s (proven live on station 1). A timeout
                # here is a transport failure of the settings route, not a
                # candidate refusal: fall through to the switch path below
                # instead of burning the host. Genuine 4xx-style rejections
                # keep the old candidate-refusal behaviour.
                if isinstance(exc, ControlPlaneTimeout) or "timed out" in str(exc).lower():
                    self._trace(f"hot-settings-timeout:{type(exc).__name__}")
                    _hot_failed = True
                else:
                    return BindResult(
                        False,
                        hostname,
                        error=f"hot-settings:{type(exc).__name__}:{exc}",
                    )
            if not _hot_failed:
                expected = str(expected_egress_ip or "").strip()
                if expected and egress and egress != expected:
                    return BindResult(
                        False,
                        hostname,
                        egress_ip=egress,
                        error="egress-mismatch",
                        mismatch=True,
                    )
                if not egress:
                    # A crashed fork loop accepts the settings PUT but never
                    # reconnects: public_ip stays empty (or pinned to the old
                    # IP). Report a distinct, repairable failure so the hybrid
                    # binder recovers/restarts the loop instead of silently
                    # burning the whole catalog as "no-egress".
                    return BindResult(False, hostname, error="control-loop-crashed")
                with contextlib.suppress(Exception):
                    from free.hot_settings import save as _save_hot

                    _save_hot(self._station, hot_type, hostname, openvpn_protocol)
                return BindResult(True, hostname, egress_ip=egress)

        target = TunnelTarget(
            hostname=hostname,
            expected_egress_ip=str(expected_egress_ip or ""),
        )
        key = idempotency_key or self._key("switch", station, hostname)
        try:
            job = await self._to_thread(
                self._client.switch,
                target,
                Constraints(),
                idempotency_key=key,
                wait=True,
                transport_policy=self._transport_policy,
            )
        except ActiveJob as exc:
            return await self._wait_active(exc, hostname)
        except ControlPlaneError as exc:
            return await self._fallback_or_error(exc, station, hostname, country)
        result = self._bind_result(job, hostname)
        if not result.ok and "failed_degraded" in str(result.error or ""):  # noqa: SIM102
            # The fork refuses every switch while its VPN loop is crashed.
            # Stop/start that loop in place, then retry the same hostname.
            if await self._recover_loop():
                self._trace("recover-loop")
                try:
                    job = await self._to_thread(
                        self._client.switch,
                        target,
                        Constraints(),
                        idempotency_key=self._key("switch-retry", station, hostname),
                        wait=True,
                        transport_policy=self._transport_policy,
                    )
                    result = self._bind_result(job, hostname)
                except (ActiveJob, ControlPlaneError):
                    pass
        if (
            not result.ok
            and str(result.error or "").startswith("control-rolled_back")
            and self._legacy is not None
        ):
            # The fork rolled the switch back because its own egress verifier
            # did not answer in time. The Python chain owns the final proof:
            # apply the hostname with the legacy in-place settings call (no
            # verify, no Docker recreate) and let the model probe decide.
            self._trace("rolled_back-egress")
            legacy_assign = getattr(self._legacy, "assign", None)
            if legacy_assign is not None:
                legacy_result = await legacy_assign(
                    station,
                    hostname,
                    country=country,
                )
                if legacy_result.ok:
                    return legacy_result
                legacy_error = str(legacy_result.error or "")
                if legacy_error.startswith(
                    ("control-no-egress", "control-unavailable")
                ):
                    # Do NOT let the hybrid turn this into a Compose recreate:
                    # a catalog scan must stay in place. The station probe
                    # decides, and the chain moves to the next hostname.
                    return BindResult(False, hostname, error="no-egress")
                return legacy_result
        return result

    @staticmethod
    def _hot_settings_body(
        hostname: str, vpn_type: str, openvpn_protocol: str | None
    ) -> dict[str, object]:
        """Body for the in-place settings PUT (type + protocol + hostname)."""
        selection: dict[str, object] = {
            "vpn": vpn_type,
            "hostnames": [hostname],
        }
        # A pinned hostname must not keep the previous server's endpoint IP:
        # the fork's server selection intersects the hostname with that IP and
        # answers "target IP address not found" when the hostname moved.
        if vpn_type == "wireguard":
            selection["wireguard"] = {
                "endpoint_ip": "0.0.0.0",  # noqa: S104
                "endpoint_port": 0,
                "public_key": "",
            }
        else:
            protocol = str(openvpn_protocol or "udp").strip().lower()
            if protocol not in ("udp", "tcp"):
                protocol = "udp"
            selection["openvpn"] = {
                "protocol": protocol,
                "endpoint_ip": "0.0.0.0",  # noqa: S104
                "custom_port": 0,
            }
        return {"type": vpn_type, "provider": {"server_selection": selection}}

    def _hot_settings_bind(
        self, hostname: str, body: dict[str, object]
    ) -> str:
        """Apply settings in place and wait for a fresh egress IP."""
        before = ""
        try:
            before = self._client.public_ip()
        except Exception:
            before = ""
        self._trace(
            f"hot-settings {body.get('type')} {hostname}"
        )
        self._client.set_settings(body)
        deadline = time.monotonic() + self._hot_wait_s
        last = ""
        while time.monotonic() < deadline:
            time.sleep(self._hot_poll_s)
            try:
                ip = self._client.public_ip()
            except Exception:  # noqa: S112
                continue
            if not ip:
                continue
            last = ip
            if ip != before:
                return ip
        return last if last and last != before else ""

    async def _wait_active(self, error: ActiveJob, hostname: str) -> BindResult:
        busy = f"control-busy:{error.active_job_id or 'unknown'}"
        try:
            job = await self._to_thread(
                self._client.wait_for_active_job,
                error,
            )
        except ControlPlaneError:
            return BindResult(False, hostname, error=busy)
        if not job.terminal:
            return BindResult(False, hostname, error=busy)
        return self._bind_result(job, hostname)

    async def _fallback_or_error(
        self,
        error: ControlPlaneError,
        station: int,
        hostname: str,
        country: str | None,
    ) -> BindResult:
        # [P0 2026-11-30] Le fork répond « settings left unchanged » quand les
        # réglages demandés sont DÉJÀ actifs. Ce n'est pas un échec : c'est un
        # no-op réussi. Le traiter comme une erreur faisait passer la chaîne au
        # host suivant et perdait un candidat valide (boucle observée sur les
        # stations 2/4/5). Le probe modèle décide ensuite.
        if "settings left unchanged" in str(error).lower():
            return BindResult(True, hostname)
        # [P0 2026-11-30] « already stopping » : le loop VPN du fork est en
        # cours d'arrêt (switch/recover précédent). Ce n'est pas un candidat
        # invalide : attendre qu'il se stabilise puis réessayer le MÊME
        # hostname, au lieu de brûler le candidat suivant.
        if "already stopping" in str(error).lower():
            for _ in range(3):
                await asyncio.sleep(2.0)
                try:
                    job = await self._to_thread(
                        self._client.switch,
                        TunnelTarget(hostname=hostname),
                        Constraints(),
                        idempotency_key=self._key(
                            "switch-retry-stopping", station, hostname
                        ),
                        wait=True,
                        transport_policy=self._transport_policy,
                    )
                except ActiveJob as exc:
                    return await self._wait_active(exc, hostname)
                except ControlPlaneError:
                    continue
                return self._bind_result(job, hostname)
            return BindResult(False, hostname, error="control-busy:already-stopping")
        # A broken station often cannot resolve a new hostname because its
        # DNS is down. The fork cannot fix that from inside the dead tunnel;
        # recreating the container lets the runtime ladder resolve through the
        # provider catalogue instead. The hybrid binder sees the
        # control-unavailable prefix and falls back to Compose.
        if "resolution" in str(error).lower():
            return BindResult(
                False, hostname,
                error="control-unavailable:resolution-failed",
            )

        reason = legacy_fallback_reason(error)
        if not reason:
            return BindResult(False, hostname, error=self._error_text(error))

        active_id = await self._active_job_id()
        if active_id:
            active = ActiveJob(
                "an active job already owns the tunnel",
                active_job_id=active_id,
            )
            return await self._wait_active(active, hostname)

        if self._legacy is None:
            return BindResult(False, hostname, error=self._error_text(error))

        self._trace(reason)
        assign = getattr(self._legacy, "assign", None)
        if assign is None:
            return BindResult(False, hostname, error=self._error_text(error))
        return await assign(station, hostname, country=country)

    async def _active_job_id(self) -> str:
        try:
            state = await self._to_thread(self._client.state)
        except ControlPlaneError:
            return ""
        return str(getattr(state, "active_job_id", "") or "").strip()

    async def _recover_loop(self) -> bool:
        set_status = getattr(self._client, "set_status", None)
        if set_status is None:
            return False
        try:
            await self._to_thread(set_status, "stopped")
            await self._to_thread(set_status, "running")
            return True
        except (ControlPlaneError, ValueError):
            return False

    def _trace(self, reason: str) -> None:
        if self._on_fallback is None:
            return
        with contextlib.suppress(Exception):
            self._on_fallback(reason)

    async def rotate(
        self,
        candidates: list[ServerCandidate],
        constraints: Constraints | None = None,
        *,
        wait: bool = True,
    ) -> SwitchJob:
        return await self._to_thread(
            self._client.rotate,
            list(candidates),
            constraints or Constraints(),
            idempotency_key=self._rotate_key(candidates),
            wait=wait,
            transport_policy=self._transport_policy,
        )

    async def rotate_outcome(
        self,
        candidates: list[ServerCandidate],
        constraints: Constraints | None = None,
        *,
        wait: bool = True,
    ) -> RotationOutcome:
        """Rotate and normalize the terminal state without touching the registry."""

        ordered = [candidate for candidate in candidates if str(candidate.hostname or "").strip()]
        if not ordered:
            return RotationOutcome(
                station=self._station,
                state="rejected",
                error="no-candidates",
            )
        try:
            job = await self.rotate(ordered, constraints, wait=wait)
        except ActiveJob as exc:
            try:
                job = await self._to_thread(
                    self._client.wait_for_active_job, exc
                )
            except ControlPlaneError as wait_exc:
                return RotationOutcome(
                    station=self._station,
                    state="error",
                    error=self._error_text(wait_exc),
                )
        except Exhausted as exc:
            return RotationOutcome(
                station=self._station,
                state="exhausted",
                exhausted=True,
                attempts=tuple(exc.attempts),
                error=str(exc)[:160],
            )
        except ControlPlaneError as exc:
            return RotationOutcome(
                station=self._station,
                state="error",
                error=self._error_text(exc),
            )

        state = job.state or "unknown"
        outcome = RotationOutcome(
            station=self._station,
            state=state,
            attempts=job.attempts,
            error=job.error[:160],
            job=job,
        )
        if job.committed:
            # [fix rotate 2026-12-14] The fork can answer ``committed`` for
            # the host the station ALREADY sits on (fresh-egress-proof of
            # the current tunnel, proven live even with foreign-only
            # candidates + require_new_ip + exclude_hostnames) when its
            # switch rate-limit window forbids a real move. Reporting that
            # as ok=True made the chain re-accept the same exhausted IP
            # forever. A commit whose target is not one of the ordered
            # candidates is not a move: surface it as a non-moving commit
            # (ok=False, state="committed-current") so the chain burns the
            # batch and takes the next one instead of probing the dead
            # egress as if it were fresh.
            committed_host = str(job.target_hostname or "").strip()
            candidate_hosts = {str(c.hostname or "").strip() for c in ordered}
            if committed_host and committed_host not in candidate_hosts:
                return RotationOutcome(
                    station=self._station,
                    state="committed-current",
                    ok=False,
                    hostname=committed_host,
                    egress_ip=(job.verification.ip if job.verification else None) or None,
                    attempts=job.attempts,
                    error=f"rotate committed current host {committed_host} (no move)",
                    job=job,
                )
            return RotationOutcome(
                station=self._station,
                state=state,
                ok=True,
                hostname=job.target_hostname or ordered[0].hostname,
                egress_ip=(job.verification.ip if job.verification else None) or None,
                attempts=job.attempts,
                job=job,
            )
        if state == "exhausted":
            return RotationOutcome(
                station=self._station,
                state=state,
                exhausted=True,
                attempts=job.attempts,
                error=outcome.error,
                job=job,
            )
        if state == "rolled_back":
            return RotationOutcome(
                station=self._station,
                state=state,
                rolled_back=True,
                attempts=job.attempts,
                error=outcome.error,
                job=job,
            )
        return outcome

    async def release(self, station: int) -> None:
        return None

    async def current(self, station: int) -> str | None:
        try:
            verification = await self._to_thread(self._client.egress)
        except ControlPlaneError:
            return None
        return str(verification.ip or "").strip() or None

    def current_transport(self, station: int) -> str:
        try:
            return str(self._client.state().transport or "")
        except ControlPlaneError:
            return ""

    def _bind_result(self, job: SwitchJob, hostname: str) -> BindResult:
        if job.state == "noop":
            # The target is already the active tunnel; this is success, not a
            # rejection. The chain then probes the model normally.
            return BindResult(True, hostname)
        if job.committed:
            ip = job.verification.ip if job.verification else ""
            return BindResult(True, hostname, egress_ip=ip or None)
        error_text = str(job.error or "").lower()
        if "resolution" in error_text:
            # Compose fallback: a fresh container resolves the target from the
            # provider catalogue, without depending on the dead tunnel's DNS.
            return BindResult(
                False, hostname,
                error="control-unavailable:resolution-failed",
            )
        if job.state in ("failed_degraded", "rolled_back") and (
            "crashed" in error_text or "awaiting tunnel" in error_text
        ):
            # The in-place switch cannot repair a station whose VPN loop is
            # crashed or whose ladder needs a fresh process. Recreate it with
            # the current image and let the runtime ladder own the transports.
            return BindResult(
                False, hostname,
                error="control-unavailable:station-degraded",
            )
        return BindResult(
            False,
            hostname,
            error=f"control-{job.state or 'unknown'}:{job.error[:120]}",
        )

    def _key(self, action: str, station: int, target: str = "") -> str:
        # The key must be stable for one request and different for another
        # target: reusing a chain-wide key made the fork answer
        # ``idempotency_conflict`` on every hostname after the first.
        suffix = f"-{target}" if target else ""
        return f"{action}-{int(station)}-{self._cycle_id}{suffix}"

    def _rotate_key(self, candidates: list[ServerCandidate]) -> str:
        hostnames = ",".join(
            str(candidate.hostname or "") for candidate in candidates
        )
        digest = hashlib.sha256(hostnames.encode("utf-8")).hexdigest()[:12]
        # [anti-replay 2026-12-14] The fork dedupes on this key for the whole
        # cycle: a batch that re-selects the same hosts (claim churn after a
        # burned commit) replays the *committed* job back onto the host the
        # station already sits on, forever — the chain never actually moved
        # (live loop on tr79/fr1279: "rotate committed" every ~60 s on the
        # same exhausted IP). A fresh nonce per call keeps idempotency for
        # transport retries of one request without replaying across cycles.
        nonce = hashlib.sha256(
            f"{time.time_ns()}-{id(candidates)}".encode()
        ).hexdigest()[:8]
        return f"rotate-{self._station}-{self._cycle_id}-{digest}-{nonce}"

    @staticmethod
    def _error_text(error: ControlPlaneError) -> str:
        if isinstance(error, ControlPlaneUnavailable):
            reason = error.code or "unavailable"
            return f"control-unavailable:{reason}"
        if isinstance(error, UnknownTarget):
            return f"control-invalid-target:{error.code or 'unknown-target'}"
        if isinstance(error, ActiveJob):
            return f"control-active-job:{error.active_job_id}"
        return f"control-error:{error.code or 'error'}:{str(error)[:120]}"


__all__ = ["GluetunControlV2Binder", "RotationOutcome"]
