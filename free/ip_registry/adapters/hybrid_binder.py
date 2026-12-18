"""Hybrid station binder: control API when safe, Compose otherwise.

A hostname switch on the transport already configured in the container is
applied in a few seconds by Gluetun's control server. A transport change still
requires a Compose recreate, because a container restart re-reads its
environment. The hybrid keeps the fast path for same-transport retries and
falls back to one Compose recreate when the control plane reports a missing
egress (fresh route install / cached state), so a real failure is proven
instead of skipped.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from ..domain import BindResult
from .compose_binder import ComposeHostnameBinder


def transport_name(
    vpn_type: str | None, openvpn_protocol: str | None = None
) -> str:
    value = str(vpn_type or "wireguard").strip().lower()
    if value.startswith("openvpn"):
        protocol = str(openvpn_protocol or "udp").strip().lower()
        return f"openvpn-{protocol if protocol in ('udp', 'tcp') else 'udp'}"
    return "wireguard"


class HybridBinder:
    def __init__(
        self,
        *,
        control: object,
        compose: ComposeHostnameBinder,
        clock: Callable[[], float] = time.monotonic,
        cache_s: float = 300.0,
        allow_compose: bool = True,
    ) -> None:
        """``allow_compose=False`` keeps a catalog scan fully in place: a
        failed control switch skips the candidate instead of recreating the
        container (~2 min each)."""
        self._control = control
        self._compose = compose
        self._allow_compose = bool(allow_compose)
        self._clock = clock
        self._cache_s = max(0.0, float(cache_s))
        self._known: dict[int, str] = {}
        self._known_at: dict[int, float] = {}
        self._credentials_checked: dict[int, bool] = {}
        # One-shot escape hatch for a crashed loop during an in-place scan:
        # set once, consumed by the recreate below, never repeated.
        self._allow_compose_once = False

    @property
    def tri_stack(self) -> bool:
        """True when the control plane owns the transport ladder."""
        return bool(getattr(self._control, "is_control_plane", False))

    async def assign(
        self,
        station: int,
        hostname: str,
        country: str | None = None,
        *,
        vpn_type: str | None = None,
        openvpn_protocol: str | None = None,
        dns_mode: str | None = None,
    ) -> BindResult:
        requested = transport_name(vpn_type, openvpn_protocol)
        current = "" if self.tri_stack else self._current(station)
        in_place_only = not self._allow_compose
        control_error = ""
        # A DNS mode change or stale credentials are environment changes: the
        # control API cannot apply them, so a full bind recreates the container.
        # An in-place-only catalog scan has no recreate alternative: it must
        # still try the control switch so a stale image (or a DNS env mismatch)
        # does not reject every candidate without even calling the fork.
        if in_place_only or (not dns_mode and self._environment_fresh(station)):
            control_first = self.tri_stack or current == requested
            if control_first:
                result = await self._control.assign(
                    station,
                    hostname,
                    country,
                    vpn_type=vpn_type,
                    openvpn_protocol=openvpn_protocol,
                )
                if result.ok:
                    return result
                error = str(result.error or "")
                control_error = error
                if not error.startswith(
                    (
                        "control-unavailable",
                        "control-failed_degraded",
                        # The control plane can report no egress while the
                        # tunnel is actually up (fresh route install, cached
                        # state). A Compose recreate is the only way to get a
                        # real egress proof instead of skipping the candidate.
                        "control-no-egress",
                        # A crashed fork loop accepts settings but never
                        # reconnects. Recreating the container restarts the
                        # loop; leaving it crashed means every later bind
                        # fails the same way forever.
                        "control-loop-crashed",
                    )
                ):
                    # The host itself is unreachable; recreating the same
                    # transport would only burn another two minutes. A
                    # failed_degraded station loop is different: a recreate is
                    # the only way to reset it.
                    return result
                if error.startswith("control-loop-crashed") and in_place_only:
                    # Catalog scans stay in place for ordinary failures, but
                    # a dead loop cannot be fixed in place: recover-loop first,
                    # then let Compose recreate only this station once.
                    recovered = False
                    recover = getattr(self._control, "_recover_loop", None)
                    if recover is not None:
                        try:
                            recovered = bool(await recover())
                        except Exception:
                            recovered = False
                    if recovered:
                        retry = await self._control.assign(
                            station,
                            hostname,
                            country,
                            vpn_type=vpn_type,
                            openvpn_protocol=openvpn_protocol,
                        )
                        if retry.ok:
                            return retry
                        error = str(retry.error or "")
                        control_error = error
                        if not error.startswith("control-loop-crashed"):
                            return retry
                    # Fall through to the single Compose recreate below.
                    self._allow_compose_once = True
        if in_place_only and not self._allow_compose_once:
            # In-place-only scan: the caller probes the candidate itself and
            # moves on; recreating the container would defeat the sweep. Keep
            # the real control failure visible so a dead path is diagnosable.
            detail = control_error or "transport-mismatch"
            return BindResult(False, hostname, error=f"in-place-only:{detail}")
        self._allow_compose_once = False
        result = await self._compose.assign(
            station,
            hostname,
            country,
            vpn_type=vpn_type,
            openvpn_protocol=openvpn_protocol,
            dns_mode=dns_mode,
        )
        # The Compose assign may have recreated the container with the current
        # environment; re-inspect it before deciding to recreate it again.
        self._credentials_checked.pop(int(station), None)
        if result.ok:
            self._remember(station, requested)
            self._credentials_checked[int(station)] = True
        return result

    def current_transport(self, station: int) -> str:
        """Transport the container is configured for, or ``""`` if unknown."""
        return self._current(int(station))

    async def release(self, station: int) -> None:
        await self._control.release(station)

    async def current(self, station: int) -> str | None:
        return await self._control.current(station)

    async def rotate_outcome(
        self,
        candidates,
        constraints=None,
        *,
        wait: bool = True,
    ):
        """Delegate an ordered batch rotation to the control plane.

        The legacy binder has no batch rotation; returning ``None`` lets the
        chain fall back to its per-host assign path.
        """

        rotate = getattr(self._control, "rotate_outcome", None)
        if rotate is None:
            return None
        return await rotate(candidates, constraints, wait=wait)

    def needs_recreate(self, station: int) -> bool:
        """True when image or credentials differ from the current files."""

        return not self._environment_fresh(station)

    # ── internals ─────────────────────────────────────────────────────
    def _environment_fresh(self, station: int) -> bool:
        station = int(station)
        cached = self._credentials_checked.get(station)
        if cached is not None:
            return cached
        fresh = not (
            self._compose.credentials_stale(station)
            or self._compose.image_stale(station)
            or self._compose.dns_ladder_stale(station)
            or self._compose.transport_timeouts_stale(station)
            or self._compose.egress_sources_stale(station)
        )
        # Cache only a positive result: a stale environment must be re-read
        # after the Compose recreate, otherwise the chain recreates it again
        # for the next candidate.
        if fresh:
            self._credentials_checked[station] = True
        return fresh

    def _current(self, station: int) -> str:
        now = self._clock()
        cached = self._known.get(station, "")
        if cached and now - self._known_at.get(station, 0.0) < self._cache_s:
            return cached
        try:
            live_value = self._control.current_transport(station)
        except TypeError:
            # The legacy binder takes no station argument.
            live_value = self._control.current_transport()
        live = str(live_value or "").strip()
        if live:
            self._remember(station, live)
        return live

    def _remember(self, station: int, transport: str) -> None:
        self._known[int(station)] = str(transport)
        self._known_at[int(station)] = self._clock()
