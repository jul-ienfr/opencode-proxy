"""[025 T028 / FR-023] Dé-substitution complète de ``free/pool`` et ``vpn/manager``.

Preuves verrouillées :
- ``free.pool.FreeIPPool`` et ``vpn.manager.VPNManager`` ne portent plus aucune
  méthode : toutes vivent dans des mixins par responsabilité (hérités par les
  classes hôtes), déplacées verbatim ; les anciens chemins
  ``free.pool.FreeIPPool.<méthode>`` et ``vpn.manager.VPNManager.<méthode>``
  restent identiques, comme ``ModelSlotTimeout`` et les shims ;
- les globales de module des mixins sont liées À L'APPEL (``free.pool`` via
  ``free.pool._runtime``, ``vpn.manager`` via ``vpn._runtime``), donc les
  monkeypatches de test restent actifs ;
- aucun fichier de production ``free/pool`` ou ``vpn`` ne dépasse 1 500 lignes.
"""

from __future__ import annotations

import time
from pathlib import Path

from free.pool import FreeIPPool, ModelSlotTimeout, quota_state
from free.pool import _runtime as pool_runtime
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
POOL_MIXIN_MODULES = [
    "state_mixin", "health_mixin", "bad_mark_mixin", "routing_mixin", "socks5_mixin",
    "public_proxies_mixin", "egress_mixin", "request_flow_mixin", "rotation_mixin",
    "settings_mixin", "persistence_mixin", "status_mixin",
]
VPN_MIXIN_MODULES = [
    "core_mixin", "lifecycle_mixin", "health_mixin", "config_mixin",
    "docker_control_mixin", "country_mixin", "server_catalog_mixin", "auto_flip_mixin",
    "auth_mixin", "watchdog_decision_mixin", "activity_mixin", "update_mixin",
    "watchdog_loop_mixin", "state_mixin",
]


def test_pool_free_ip_pool_inherits_quota_state_mixin():
    assert "QuotaStateMixin" in [c.__name__ for c in FreeIPPool.__mro__]
    for name in POOL_MOVED:
        assert name in quota_state.QuotaStateMixin.__dict__, name
        assert name not in FreeIPPool.__dict__, name
        assert getattr(FreeIPPool, name) is getattr(quota_state.QuotaStateMixin, name), name
    assert FreeIPPool.note_model_ip.__module__ == "free.pool.quota_state"
    assert FreeIPPool.acquire_model_slot.__module__ == "free.pool.quota_state"


def _class_own_methods(path: str, class_name: str) -> list[str]:
    import ast

    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name)
    return [m.name for m in cls.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))]


def test_pool_all_methods_live_in_responsibility_mixins():
    assert _class_own_methods("free/pool/__init__.py", "FreeIPPool") == []
    expected = {
        "__init__": "free.pool.state_mixin",
        "enabled": "free.pool.state_mixin",
        "capacity_snapshot": "free.pool.state_mixin",
        "mark_station_ok": "free.pool.health_mixin",
        "_apply_bad_mark": "free.pool.bad_mark_mixin",
        "rotate_exhausted_managed": "free.pool.bad_mark_mixin",
        "_best_station": "free.pool.routing_mixin",
        "pick_candidates": "free.pool.routing_mixin",
        "set_socks5_proxies": "free.pool.socks5_mixin",
        "set_public_proxies": "free.pool.public_proxies_mixin",
        "_serve_socks5": "free.pool.public_proxies_mixin",
        "_note_ip_state_quota": "free.pool.egress_mixin",
        "on_request": "free.pool.request_flow_mixin",
        "on_quota_exhausted": "free.pool.request_flow_mixin",
        "notify_connection_failure": "free.pool.request_flow_mixin",
        "register_stream": "free.pool.rotation_mixin",
        "_rotate_station": "free.pool.rotation_mixin",
        "set_stations": "free.pool.rotation_mixin",
        "update_config": "free.pool.settings_mixin",
        "note_hedge_winner": "free.pool.settings_mixin",
        "save_pool_state": "free.pool.persistence_mixin",
        "load_pool_state": "free.pool.persistence_mixin",
        "get_status": "free.pool.status_mixin",
    }
    for name, module in expected.items():
        fn = getattr(FreeIPPool, name)
        if isinstance(fn, property):
            fn = fn.fget
        assert fn.__module__ == module, (name, fn.__module__)
    for mod in POOL_MIXIN_MODULES:
        __import__(f"free.pool.{mod}")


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
    sentinel = object()
    monkeypatch.setattr(pool_pkg, "_t028_probe", sentinel, raising=False)
    assert pool_runtime.get_runtime()._t028_probe is sentinel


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


def test_vpn_all_methods_live_in_responsibility_mixins():
    import vpn.manager as vm

    assert _class_own_methods("vpn/manager.py", "VPNManager") == []
    expected = {
        "__init__": "vpn.core_mixin",
        "enabled": "vpn.core_mixin",
        "proxy_url": "vpn.core_mixin",
        "start": "vpn.lifecycle_mixin",
        "_connect_next_impl": "vpn.lifecycle_mixin",
        "health_check": "vpn.health_mixin",
        "get_config": "vpn.config_mixin",
        "get_status": "vpn.config_mixin",
        "update_config": "vpn.config_mixin",
        "_docker_run": "vpn.docker_control_mixin",
        "_control_pin_country_gated": "vpn.docker_control_mixin",
        "ensure_geo_egress": "vpn.country_mixin",
        "pin_country": "vpn.country_mixin",
        "_fetch_nord_loads": "vpn.server_catalog_mixin",
        "_least_loaded_hostnames": "vpn.server_catalog_mixin",
        "apply_mixed_slot": "vpn.auto_flip_mixin",
        "_auto_flip_decision": "vpn.auto_flip_mixin",
        "_auth_repair_loop": "vpn.auth_mixin",
        "_note_live_auth": "vpn.auth_mixin",
        "_decide_watchdog_action": "vpn.watchdog_decision_mixin",
        "_wait_healthy": "vpn.watchdog_decision_mixin",
        "note_free_request": "vpn.activity_mixin",
        "check_update": "vpn.update_mixin",
        "apply_update": "vpn.update_mixin",
        "arm_egress_watchdog": "vpn.watchdog_loop_mixin",
        "_watchdog_tick_impl": "vpn.watchdog_loop_mixin",
        "save_state": "vpn.state_mixin",
        "load_state": "vpn.state_mixin",
    }
    for name, module in expected.items():
        fn = getattr(vm.VPNManager, name)
        if isinstance(fn, property):
            fn = fn.fget
        assert fn.__module__ == module, (name, fn.__module__)
    # refresh_status vit dans le mixin santé ; en façade il reste enveloppé
    # par _serialized_refresh (assignation module-level après la classe).
    from vpn.health_mixin import VpnHealthMixin

    assert "refresh_status" in VpnHealthMixin.__dict__
    assert callable(vm.VPNManager.refresh_status)
    for mod in VPN_MIXIN_MODULES:
        __import__(f"vpn.{mod}")
    # Les propriétés (getter + setter) restent des propriétés fonctionnelles.
    for prop in ("enabled", "proxy_mode", "status", "current_ip", "proxy_url", "socks5_url"):
        assert isinstance(getattr(vm.VPNManager, prop), property), prop


def test_vpn_manager_runtime_proxy_reads_live_module(monkeypatch):
    import vpn.manager as vm

    runtime = vpn_runtime.get_runtime()
    sentinel = object()
    monkeypatch.setattr(vm, "_t028_probe", sentinel, raising=False)
    assert runtime._t028_probe is sentinel
    runtime.set("_t028_probe", 42)
    assert vm._t028_probe == 42


def test_t028_all_production_modules_under_1500_lines():
    paths = [ROOT / "free" / "pool" / "__init__.py", ROOT / "vpn" / "manager.py"]
    paths += sorted((ROOT / "free" / "pool").glob("*.py"))
    paths += sorted((ROOT / "vpn").glob("*.py"))
    for path in sorted(set(paths)):
        lines = len(path.read_text(encoding="utf-8").splitlines())
        assert 0 < lines <= 1500, (path.relative_to(ROOT), lines)
