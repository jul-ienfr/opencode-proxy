"""Le provider `proxies` ne doit jamais servir un endpoint WARP."""

from __future__ import annotations

from types import SimpleNamespace

from free.pool import FreeIPPool


def _pool() -> FreeIPPool:
    return FreeIPPool.__new__(FreeIPPool)


def test_proxies_never_matches_managed_warp_without_provider() -> None:
    endpoint = SimpleNamespace(provider="", managed=True)
    assert _pool()._provider_matches(endpoint, "proxies") is False


def test_proxies_never_matches_explicit_warp() -> None:
    endpoint = SimpleNamespace(provider="warp", managed=True)
    assert _pool()._provider_matches(endpoint, "proxies") is False


def test_proxies_matches_public_and_static() -> None:
    pool = _pool()
    assert pool._provider_matches(SimpleNamespace(provider="public", managed=False), "proxies") is True
    assert pool._provider_matches(SimpleNamespace(provider="static", managed=False), "proxies") is True


def test_warp_still_matches_managed_without_provider() -> None:
    endpoint = SimpleNamespace(provider="", managed=True)
    assert _pool()._provider_matches(endpoint, "warp") is True


class _Endpoint:
    def __init__(self, provider: str, *, managed: bool, pid: str) -> None:
        self.provider = provider
        self.managed = managed
        self.enabled = True
        self.pid = pid


def _socks5_pool(providers: list[str]):
    pool = FreeIPPool.__new__(FreeIPPool)
    warp = _Endpoint("warp", managed=True, pid="warp")
    proxy = _Endpoint("public", managed=False, pid="proxy")
    pool._socks5_eps = [warp, proxy]
    pool._socks5_rr = 0
    pool._egress_providers = list(providers)
    pool._socks5_enabled_eps = lambda: list(pool._socks5_eps)
    pool._socks5_usable = lambda ep, **kwargs: True
    return pool, warp, proxy


def test_socks5_next_proxies_never_picks_warp() -> None:
    pool, _warp, proxy = _socks5_pool(["proxies"])
    assert pool._socks5_next() is proxy


def test_socks5_next_warp_never_picks_proxy() -> None:
    pool, warp, _proxy = _socks5_pool(["warp"])
    assert pool._socks5_next() is warp
