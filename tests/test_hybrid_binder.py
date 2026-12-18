"""HybridBinder routing tests (no Docker, no network)."""

from __future__ import annotations

from free.ip_registry.adapters.hybrid_binder import HybridBinder, transport_name
from free.ip_registry.domain import BindResult


class FakeControl:
    def __init__(self, transport: str, result: BindResult) -> None:
        self.transport = transport
        self.result = result
        self.calls: list[tuple] = []

    def current_transport(self) -> str:
        return self.transport

    async def assign(self, station, hostname, country=None, **kwargs):
        self.calls.append((station, hostname, country, kwargs))
        return self.result

    async def release(self, station):
        return None

    async def current(self, station):
        return "186.247.44.61"


class FakeCompose:
    def __init__(
        self,
        result: BindResult,
        credentials_stale: bool = False,
        image_stale: bool = False,
        dns_ladder_stale: bool = False,
        transport_timeouts_stale: bool = False,
        egress_sources_stale: bool = False,
    ) -> None:
        self.result = result
        self.calls: list[tuple] = []
        self.stale = credentials_stale
        self._image_stale = image_stale
        self._dns_stale = dns_ladder_stale
        self._timeouts_stale = transport_timeouts_stale
        self._egress_stale = egress_sources_stale

    def credentials_stale(self, station: int) -> bool:
        return self.stale

    def image_stale(self, station: int) -> bool:
        return self._image_stale

    def dns_ladder_stale(self, station: int) -> bool:
        return self._dns_stale

    def transport_timeouts_stale(self, station: int) -> bool:
        return self._timeouts_stale

    def egress_sources_stale(self, station: int) -> bool:
        return self._egress_stale

    async def assign(self, station, hostname, country=None, **kwargs):
        self.calls.append((station, hostname, country, kwargs))
        return self.result


class FakeControlPlane(FakeControl):
    is_control_plane = True

    def current_transport(self, station: int) -> str:
        return self.transport


def test_transport_name_covers_the_three_stacks():
    assert transport_name("wireguard") == "wireguard"
    assert transport_name("openvpn", "udp") == "openvpn-udp"
    assert transport_name("openvpn", "tcp") == "openvpn-tcp"
    assert transport_name(None) == "wireguard"


async def test_same_transport_uses_the_control_api():
    control = FakeControl("wireguard", BindResult(True, "a", egress_ip="1.1.1.1"))
    compose = FakeCompose(BindResult(True, "a", egress_ip="2.2.2.2"))
    binder = HybridBinder(control=control, compose=compose)

    result = await binder.assign(2, "a.nordvpn.com", vpn_type="wireguard")

    assert result.egress_ip == "1.1.1.1"
    assert len(control.calls) == 1
    assert compose.calls == []


async def test_control_no_egress_falls_back_to_a_compose_recreate():
    """Un ``control-no-egress`` n'est pas une preuve définitive : le recreate
    Compose obtient l'egress réel au lieu de sauter le candidat."""
    control = FakeControl(
        "wireguard", BindResult(False, "a", error="control-no-egress")
    )
    compose = FakeCompose(BindResult(True, "a", egress_ip="2.2.2.2"))
    binder = HybridBinder(control=control, compose=compose)

    result = await binder.assign(2, "a.nordvpn.com", vpn_type="wireguard")

    assert result.ok
    assert result.egress_ip == "2.2.2.2"
    assert len(compose.calls) == 1


async def test_control_unavailable_falls_back_to_compose():
    control = FakeControl(
        "wireguard", BindResult(False, "a", error="control-unavailable:put")
    )
    compose = FakeCompose(BindResult(True, "a", egress_ip="2.2.2.2"))
    binder = HybridBinder(control=control, compose=compose)

    result = await binder.assign(2, "a.nordvpn.com", vpn_type="wireguard")

    assert result.ok
    assert result.egress_ip == "2.2.2.2"
    assert len(compose.calls) == 1


async def test_transport_change_goes_straight_to_compose():
    control = FakeControl("wireguard", BindResult(True, "a", egress_ip="1.1.1.1"))
    compose = FakeCompose(BindResult(True, "a", egress_ip="2.2.2.2"))
    binder = HybridBinder(control=control, compose=compose)

    result = await binder.assign(
        2, "a.nordvpn.com", vpn_type="openvpn", openvpn_protocol="tcp"
    )

    assert result.egress_ip == "2.2.2.2"
    assert control.calls == []
    assert len(compose.calls) == 1


async def test_stale_credentials_force_a_compose_recreate():
    control = FakeControlPlane(
        "wireguard", BindResult(True, "a", egress_ip="1.1.1.1")
    )
    compose = FakeCompose(
        BindResult(True, "a", egress_ip="2.2.2.2"), credentials_stale=True
    )
    binder = HybridBinder(control=control, compose=compose)

    result = await binder.assign(2, "a.nordvpn.com", vpn_type="wireguard")

    assert result.egress_ip == "2.2.2.2"
    assert control.calls == []
    assert len(compose.calls) == 1


async def test_stale_image_forces_a_compose_recreate():
    control = FakeControlPlane(
        "wireguard", BindResult(True, "a", egress_ip="1.1.1.1")
    )
    compose = FakeCompose(
        BindResult(True, "a", egress_ip="2.2.2.2"), image_stale=True
    )
    binder = HybridBinder(control=control, compose=compose)

    result = await binder.assign(2, "a.nordvpn.com", vpn_type="wireguard")

    assert result.egress_ip == "2.2.2.2"
    assert control.calls == []
    assert len(compose.calls) == 1


async def test_failed_degraded_falls_back_to_compose():
    control = FakeControl(
        "wireguard", BindResult(False, "a", error="control-failed_degraded:")
    )
    compose = FakeCompose(BindResult(True, "a", egress_ip="2.2.2.2"))
    binder = HybridBinder(control=control, compose=compose)

    result = await binder.assign(2, "a.nordvpn.com", vpn_type="wireguard")

    assert result.ok
    assert result.egress_ip == "2.2.2.2"
    assert len(compose.calls) == 1


async def test_stale_environment_is_rechecked_after_a_compose_recreate():
    control = FakeControl(
        "wireguard", BindResult(False, "a", error="control-unavailable")
    )
    compose = FakeCompose(
        BindResult(False, "a", error="compose-no-egress"),
        transport_timeouts_stale=True,
    )
    binder = HybridBinder(control=control, compose=compose)

    assert binder.needs_recreate(2) is True

    result = await binder.assign(2, "a.nordvpn.com", vpn_type="wireguard")
    assert not result.ok
    compose._timeouts_stale = False
    assert binder.needs_recreate(2) is False


async def test_control_plane_owns_the_tri_stack_before_compose():
    control = FakeControlPlane(
        "openvpn-udp", BindResult(True, "a", egress_ip="1.1.1.1")
    )
    compose = FakeCompose(BindResult(True, "a", egress_ip="2.2.2.2"))
    binder = HybridBinder(control=control, compose=compose)

    assert binder.tri_stack
    result = await binder.assign(2, "a.nordvpn.com", vpn_type="wireguard")

    assert result.egress_ip == "1.1.1.1"
    assert len(control.calls) == 1
    assert compose.calls == []


async def test_current_transport_is_exposed_to_the_chain():
    control = FakeControl("openvpn-tcp", BindResult(True, "a"))
    compose = FakeCompose(BindResult(True, "a"))
    binder = HybridBinder(control=control, compose=compose)
    assert binder.current_transport(2) == "openvpn-tcp"
    assert binder.current_transport(3) == "openvpn-tcp"


async def test_compose_success_updates_the_transport_cache():
    control = FakeControl("wireguard", BindResult(True, "a", egress_ip="1.1.1.1"))
    compose = FakeCompose(BindResult(True, "a", egress_ip="2.2.2.2"))
    binder = HybridBinder(control=control, compose=compose)

    first = await binder.assign(
        2, "a.nordvpn.com", vpn_type="openvpn", openvpn_protocol="udp"
    )
    second = await binder.assign(
        2, "b.nordvpn.com", vpn_type="openvpn", openvpn_protocol="udp"
    )

    assert first.ok and second.ok
    assert len(compose.calls) == 1
    assert len(control.calls) == 1


async def test_in_place_only_uses_control_plane_with_a_stale_image():
    control = FakeControlPlane(
        "wireguard", BindResult(True, "a", egress_ip="1.1.1.1")
    )
    compose = FakeCompose(
        BindResult(True, "a", egress_ip="2.2.2.2"), image_stale=True
    )
    binder = HybridBinder(control=control, compose=compose, allow_compose=False)

    result = await binder.assign(2, "a.nordvpn.com", vpn_type="wireguard")

    assert result.ok
    assert result.egress_ip == "1.1.1.1"
    assert len(control.calls) == 1
    assert compose.calls == []


async def test_in_place_only_uses_control_plane_despite_dns_mode():
    control = FakeControlPlane(
        "wireguard", BindResult(True, "a", egress_ip="1.1.1.1")
    )
    compose = FakeCompose(BindResult(True, "a", egress_ip="2.2.2.2"))
    binder = HybridBinder(control=control, compose=compose, allow_compose=False)

    result = await binder.assign(
        2, "a.nordvpn.com", vpn_type="wireguard", dns_mode="plain"
    )

    assert result.ok
    assert result.egress_ip == "1.1.1.1"
    assert len(control.calls) == 1
    assert compose.calls == []


async def test_in_place_only_keeps_the_control_failure_cause_visible():
    control = FakeControlPlane(
        "wireguard", BindResult(False, "a", error="control-no-egress")
    )
    compose = FakeCompose(BindResult(True, "a", egress_ip="2.2.2.2"))
    binder = HybridBinder(control=control, compose=compose, allow_compose=False)

    result = await binder.assign(2, "a.nordvpn.com", vpn_type="wireguard")

    assert not result.ok
    assert result.error == "in-place-only:control-no-egress"
    assert len(control.calls) == 1
    assert compose.calls == []
