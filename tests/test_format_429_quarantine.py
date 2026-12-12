"""[T322 / constitution XVIII] Un 429 de format brûle l'IP 24 h.

Un `FreeUsageLimitError` peut venir d'un quota réel **ou** d'un wire non
conforme. Le quota marque `spent` jusqu'au reset fournisseur ; un 429 de format
marque `burned` 24 h, sans toucher au quota. Ces tests verrouillent les deux
chemins et la porte de sélection.
"""

from __future__ import annotations

import time

import pytest

import free.pool as fp
from free.ip_state import BURNED, SPENT, UNPROVEN, IPStateStore


class _Station:
    def __init__(self, sid: int, ip: str):
        self._station = sid
        self.current_ip = ip
        self.provider = "nordvpn"
        self._config = {}
        self.status = "connected"
        self._egress_state = "tunnel_up_full"
        self._last_effective_ok_at = time.monotonic()
        self.pid = None
        self._quota_per_ip = 200
        self.enabled = True
        self.proxy_mode = "vpn"
        self.current_server = None
        self.socks5_url = f"socks5://127.0.0.1:{1080 + sid}"

    def get_status(self) -> dict:
        return {"station": self._station, "status": self.status}

    def note_free_request(self) -> None:
        pass

    def arm_egress_watchdog(self) -> None:
        pass


@pytest.fixture
def pool_and_store(tmp_path):
    store = IPStateStore(tmp_path / "registry.db")
    station = _Station(4, "187.13.196.24")
    pool = fp.FreeIPPool(station)
    pool._ipstate_store = lambda: store
    pool._ledger_enabled = False
    pool._spent_egress_cache = None
    yield pool, store, station


def test_note_format_burn_marks_burned_for_24h(tmp_path):
    store = IPStateStore(tmp_path / "registry.db")
    try:
        now = 1_000.0
        state = store.note_format_burn(
            "nordvpn", "1.2.3.4", reason="format 429 (m)", now=now
        )
        assert state is not None
        assert state.state == BURNED
        assert state.burned_at == now
        assert "format 429" in state.reason
        # 24 h pile : encore bloquée ; une seconde plus tard : levée.
        assert state.reset_elapsed(now + 86_399) is False
        assert state.reset_elapsed(now + 86_400) is True
    finally:
        pass


def test_note_format_burn_forces_burned_over_spent(tmp_path):
    store = IPStateStore(tmp_path / "registry.db")
    try:
        store.note_quota("nordvpn", "1.2.3.4", reset_at=2_000.0, now=1_000.0)
        assert store.get("nordvpn", "1.2.3.4").state == SPENT
        state = store.note_format_burn(
            "nordvpn", "1.2.3.4", reason="format 429 (m)", now=1_100.0
        )
        assert state.state == BURNED
        assert state.burned_at == 1_100.0
        # Le reset quota est conservé : reset_elapsed prend le max des deux.
        assert state.reset_at == 2_000.0
    finally:
        pass


def test_format_429_burns_the_ip_and_does_not_touch_quota(pool_and_store):
    pool, store, station = pool_and_store
    now = time.time()
    pool.note_model_ip(
        "m",
        station,
        429,
        ip="1.2.3.4",
        body='{"type":"error","error":{"type":"FreeTierError",'
             '"message":"free tier can only be used from within OpenCode"}}',
        error_type="FreeTierError",
        retry_after=46_000.0,
        format_ok=True,
    )
    state = store.get("nordvpn", "1.2.3.4")
    assert state is not None
    assert state.state == BURNED
    assert state.reset_at in (None, 0.0)  # aucun reset quota inventé
    assert "1.2.3.4" in pool._spent_egress_ips(now=now + 1)


def test_quota_429_still_marks_spent(pool_and_store):
    pool, store, station = pool_and_store
    now = time.time()
    pool.note_model_ip(
        "m",
        station,
        429,
        ip="5.6.7.8",
        body='{"type":"error","error":{"type":"FreeUsageLimitError"}}',
        error_type="FreeUsageLimitError",
        retry_after=3_600.0,
        format_ok=True,
    )
    state = store.get("nordvpn", "5.6.7.8")
    assert state is not None
    assert state.state == SPENT
    assert state.reset_at is not None and state.reset_at > now
    assert "5.6.7.8" in pool._spent_egress_ips(now=now + 1)


def test_a_validated_200_lifts_the_format_burn(pool_and_store):
    pool, store, station = pool_and_store
    store.note_format_burn("nordvpn", "1.2.3.4", reason="format 429 (m)")
    assert store.get("nordvpn", "1.2.3.4").state == BURNED
    pool._clear_ip_state_quota_on_success(station, "1.2.3.4")
    assert store.get("nordvpn", "1.2.3.4").state == UNPROVEN


def test_mark_free_stations_429_routes_format_429_without_rotation(monkeypatch):
    """[T322] Un wire non conforme → note_model_ip(format_ok=False), quota=False."""
    import opencode as oc

    captured: dict = {}

    class _Pool:
        def note_model_ip(self, *args, **kwargs):
            captured["note"] = kwargs

        def model_global_remaining(self, _model):
            return 0.0

        def on_quota_exhausted(self, *args, **kwargs):
            captured["quota"] = kwargs.get("quota")

    monkeypatch.setattr(oc, "_free_ip_pool", _Pool())
    token = oc._free_format_ok.set(False)
    try:
        oc._mark_free_stations_429(
            "m",
            retry_after="46000",
            stations=[_Station(4, "1.2.3.4")],
            body='{"type":"error","error":{"type":"FreeUsageLimitError"}}',
        )
    finally:
        oc._free_format_ok.reset(token)

    assert captured["note"]["format_ok"] is False
    assert captured["quota"] is False


def test_unverified_wire_429_does_not_touch_the_ip(pool_and_store):
    """[XVIII/VII] Sans wire vérifié, ni quota ni burn : on ne conclut pas."""
    pool, store, station = pool_and_store
    pool.note_model_ip(
        "m",
        station,
        429,
        ip="9.9.9.9",
        body='{"error":{"type":"RateLimitError"}}',
        error_type="Transient429",
        retry_after=30.0,
        format_ok=False,
    )
    assert store.get("nordvpn", "9.9.9.9") is None


def test_explicit_format_error_on_a_verified_wire_burns(pool_and_store):
    """[XVIII] `FreeTierError` + wire vérifié = format_429 → 24 h."""
    pool, store, station = pool_and_store
    pool.note_model_ip(
        "m",
        station,
        429,
        ip="8.8.8.8",
        body='{"error":{"type":"FreeTierError",'
             '"message":"free tier can only be used from within OpenCode"}}',
        error_type="FreeTierError",
        format_ok=True,
    )
    state = store.get("nordvpn", "8.8.8.8")
    assert state is not None
    assert state.state == BURNED
