"""[025 T028 / FR-023] Dé-substitution de ``free/pool`` et ``vpn/manager``.

Tranche 1 — preuves verrouillées :
- ``free.pool.FreeIPPool`` hérite de ``QuotaStateMixin`` (quota ledger,
  cooldowns modèle/IP, slots d'admission, ``ModelSlotTimeout``) : méthodes
  déplacées verbatim, ancien chemin ``free.pool.FreeIPPool.<méthode>`` et
  ré-export ``ModelSlotTimeout`` conservés ;
- ``vpn.manager.VPNManager`` hérite de ``StackLifecycleMixin`` (flip de pile,
  canari WireGuard, cascade, pin de protocole) et de ``EgressProbeMixin``
  (sondes egress, fenêtres de pin/contrôle, preuves d'egress) ;
- les globales de module des mixins sont liées À L'APPEL (``free.pool`` pour
  les helpers patchés par les tests, ``vpn.manager`` via ``vpn._runtime``),
  donc les monkeypatches restent actifs ;
- les nouveaux modules respectent le gate de taille (≤ 1 500 lignes).
"""

from __future__ import annotations

import time
from pathlib import Path

from free.pool import FreeIPPool, ModelSlotTimeout, quota_state
from vpn import _runtime as vpn_runtime
from vpn.probe_mixin import EgressProbeMixin
from vpn.stack_mixin import StackLifecycleMixin

ROOT = Path(__file__).resolve().parents[1]

POOL_MOVED = [
    "quota_lease", "_get_ledger", "_ledger_cooling_remaining", "_ledger_note_result",
    "quota_bucket_reset", "model_bucket_usable", "all_usable_buckets_exhausted",
    "clear_quota_buckets", "_model_ip_state", "note_model_ip", "model_blocked",
    "note_model_global_cooldown", "model_global_remaining", "model_ip_status",
    "_model_slot_limit", "_model_slot", "acquire_model_slot", "release_model_slot",
    "slot_wait_stats", "model_slot",
]
STACK_MOVED = [
    "_wg_key_present", "_canary_probe_once", "_wg_canary_alive",
    "_cancel_wg_flip_if_canary_dead", "_apply_stack", "_apply_stack_impl",
    "_sync_stack_env", "_apply_ovpn_protocol", "_cascade_start", "_cascade_elapsed",
    "_cascade_is_active", "_cascade_next_step", "_cascade_reset", "set_stack", "stack_info",
]
PROBE_MOVED = [
    "_get_probe_client", "_probe_url", "_valid_ip", "_socks_public_ip", "_http_public_ip",
    "get_public_ip", "_egress_route_ok", "_socks_egress_ok", "_needs_egress_check",
    "_probe_tunnel_light", "_http_proxy_egress_ok", "_probe_connect",
    "_feed_pin_windows", "_control_put_countries", "_maybe_pin_widen",
    "_maybe_pin_restore", "_note_effective_ok", "_secondary_path_active",
]


def test_pool_free_ip_pool_inherits_quota_state_mixin():
    assert "QuotaStateMixin" in [c.__name__ for c in FreeIPPool.__mro__]
    for name in POOL_MOVED:
        assert name in quota_state.QuotaStateMixin.__dict__, name
        assert name not in FreeIPPool.__dict__, name
        assert getattr(FreeIPPool, name) is getattr(quota_state.QuotaStateMixin, name), name
    assert FreeIPPool.note_model_ip.__module__ == "free.pool.quota_state"
    assert FreeIPPool.acquire_model_slot.__module__ == "free.pool.quota_state"


def test_model_slot_timeout_reexported_from_mixin():
    assert ModelSlotTimeout is quota_state.ModelSlotTimeout
    exc = ModelSlotTimeout("muse", type("St", (), {"_station": 3})(), wait_s=2.0, retry_after_s=2.0)
    assert exc.model == "muse" and exc.station == 3 and exc.retry_after_s == 2.0


def test_pool_late_bound_helpers_follow_facade_monkeypatch(monkeypatch):
    import free.pool as pool_pkg

    monkeypatch.setattr(
        pool_pkg, "_yaml_get", lambda section, key=None, default=None: ("patched", section, key, default)
    )
    assert quota_state._yaml_get("ip_rotation", "k", 3) == ("patched", "ip_rotation", "k", 3)
    monkeypatch.setattr(pool_pkg, "_reserve_allows", lambda ip: ip == "1.2.3.4")
    assert quota_state._reserve_allows("1.2.3.4") is True
    assert quota_state._reserve_allows("5.6.7.8") is False
    monkeypatch.setattr(pool_pkg, "_station_is_up", lambda st: st == "up")
    assert quota_state._station_is_up("up") is True
    assert quota_state._station_is_up("down") is False


def test_moved_slots_and_global_cooldown_work_on_hermetic_pool():
    pool = FreeIPPool.__new__(FreeIPPool)
    pool._model_global_until = {"muse": time.monotonic() + 30.0}
    remaining = pool.model_global_remaining("muse")
    assert 0.0 < remaining <= 30.0
    pool._slot_wait_ms = [10.0, 20.0, 30.0, 40.0]
    pool._slot_timeouts = 2
    pool._slot_rejections = 1
    stats = pool.slot_wait_stats()
    assert stats["samples"] == 4
    assert stats["p50_ms"] == 30.0
    assert stats["p95_ms"] == 40.0
    assert stats["max_ms"] == 40.0
    assert stats["timeouts"] == 2 and stats["rejections"] == 1
    assert isinstance(stats["limit"], int) and 1 <= stats["limit"] <= 8


def test_vpn_manager_inherits_stack_and_probe_mixins():
    import vpn.manager as vm

    assert issubclass(vm.VPNManager, StackLifecycleMixin)
    assert issubclass(vm.VPNManager, EgressProbeMixin)
    for mixin, names in ((StackLifecycleMixin, STACK_MOVED), (EgressProbeMixin, PROBE_MOVED)):
        for name in names:
            assert name in mixin.__dict__, name
            assert name not in vm.VPNManager.__dict__, name
            assert getattr(vm.VPNManager, name) is getattr(mixin, name), name
    assert vm.VPNManager.set_stack.__module__ == "vpn.stack_mixin"
    assert vm.VPNManager.get_public_ip.__module__ == "vpn.probe_mixin"
    # Constantes de classe parties avec le canari (accès hérité inchangé).
    assert StackLifecycleMixin._WG_CANARY_SERVICE == "vpn-wg-test"
    assert StackLifecycleMixin._WG_CANARY_PORT == 1090
    assert "logger" not in EgressProbeMixin.__dict__, "logger doit passer par le proxy runtime"


def test_vpn_manager_runtime_proxy_reads_live_module(monkeypatch):
    import vpn.manager as vm

    runtime = vpn_runtime.get_runtime()
    sentinel = object()
    monkeypatch.setattr(vm, "_t028_probe", sentinel, raising=False)
    assert runtime._t028_probe is sentinel
    runtime.set("_t028_probe", 42)
    assert vm._t028_probe == 42


def test_t028_new_modules_respect_size_gate():
    for rel in (
        "free/pool/quota_state.py",
        "vpn/stack_mixin.py",
        "vpn/probe_mixin.py",
        "vpn/_runtime.py",
    ):
        lines = len((ROOT / rel).read_text(encoding="utf-8").splitlines())
        assert 0 < lines <= 1500, (rel, lines)
