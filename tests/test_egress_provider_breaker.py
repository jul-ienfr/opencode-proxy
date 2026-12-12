"""Provider-level circuit breaker from real upstream outcomes."""

from __future__ import annotations

import time
from collections import deque

from free.pool import FreeIPPool


def _pool(entries):
    pool = object.__new__(FreeIPPool)
    pool._egress_outcome_log = deque(entries, maxlen=512)
    return pool


def test_provider_with_only_429_is_refused():
    now = time.monotonic()
    pool = _pool([(now - i, "nordvpn", 429) for i in range(3)])
    assert pool._provider_recently_refused("nordvpn", now=now) is True


def test_any_recent_success_keeps_the_provider():
    now = time.monotonic()
    pool = _pool([(now - 1, "nordvpn", 429), (now - 2, "nordvpn", 200)])
    assert pool._provider_recently_refused("nordvpn", now=now) is False


def test_old_refusals_expire_and_other_providers_are_untouched():
    now = time.monotonic()
    pool = _pool([(now - 900, "nordvpn", 429) for _ in range(5)] + [(now - 1, "warp", 200)])
    assert pool._provider_recently_refused("nordvpn", now=now) is False
    assert pool._provider_recently_refused("warp", now=now) is False
