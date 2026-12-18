"""[025 T030] Contrat typé des mixins de ``FreeIPPool``.

Contrat d'attributs partagés par les mixins de ``FreeIPPool``.

Les méthodes et l'état de ``FreeIPPool`` sont répartis entre ``free/pool/*_mixin.py`` :
chaque mixin est type-checké seul et ne voit pas les attributs définis par un
mixin frère ou par ``FreeIPPool``. Ce fichier les déclare pour mypy
(``Any`` : l'état est dynamique et partagé entre mixins ; les signatures fines
restent dans ``free/pool/__init__.py``).
"""

from __future__ import annotations

from typing import Any


class PoolMixinBase:
    """Attributs et méthodes fournis par les autres mixins de ``FreeIPPool``."""

    # [025 T030] attributs croisés complétés
    _BAD_TTL: Any
    _CONNECT_RETRY_INTERVAL: Any
    _POST_COMMIT_RETRY_MAX: Any
    _PUBLIC_STATUS_PATH: Any
    _ROTATION_CONCURRENCY: Any
    _active_station: Any
    _any_other_usable: Any
    _apply_bad_mark: Any
    _available_egress_providers: Any
    _await_rotation: Any
    _bad_ttl: Any
    _best_ip: Any
    _best_station: Any
    _best_station_excluding: Any
    _best_station_excluding_many: Any
    _canary: Any
    _clear_ip_state_quota_on_success: Any
    _closing: Any
    _connect_retry_interval: Any
    _dedupe_by_ip: Any
    _degraded_rank: Any
    _draining_stations: Any
    _duplicate_ip_groups: Any
    _duplicate_station_count: Any
    _egress_swrr: Any
    _ensure_proactive_ticker: Any
    _fallback_policy: Any
    _fleet_slow_lane: Any
    _free_parallel_enabled: Any
    _free_parallel_hedge_delay_ms: Any
    _free_parallel_hedge_max: Any
    _free_parallel_is_rr: Any
    _free_parallel_mode: Any
    _free_parallel_routing: Any
    _get_ledger: Any
    _hedge_wins: Any
    _host_quality: Any
    _https_fallback_enabled: Any
    _https_next: Any
    _https_proxies: Any
    _https_rr: Any
    _ipstate_store: Any
    _is_spare: Any
    _kick_connect: Any
    _last_model: Any
    _last_repair: Any
    _last_rotation_scan: Any
    _late_signal_grace: Any
    _launch_pin_escape: Any
    _launch_rotation: Any
    _ledger_ip: Any
    _ledger_note_request: Any
    _ledger_usable: Any
    _load_bad_ttl_by_cause: Any
    _maybe_demote_spare: Any
    _model_429_events: Any
    _model_ip_state: Any
    _non_routable_reason: Any
    _note_egress_outcome: Any
    _note_health_probe: Any
    _note_ip_state_quota: Any
    _note_model_request: Any
    _note_upstream_auth: Any
    _note_upstream_timeout: Any
    _paid_hedge_after_ms: Any
    _pending: Any
    _per: Any
    _per_station: Any
    _persist_socks5_egress: Any
    _pin_escape_tasks: Any
    _plan_proactive_rotation: Any
    _pool_pick_lock: Any
    _prefer_healthy: Any
    _provider_for_station: Any
    _provider_matches: Any
    _public_https_proxies: Any
    _public_refresh_task: Any
    _public_worker: Any
    _public_worker_retired: Any
    _quality_preselection: Any
    _quality_rot_last_sid: Any
    _quality_rotation: Any
    _quality_rotations: Any
    _quality_stats: Any
    _quota: Any
    _quota_profile: Any
    _rebuild_https_list: Any
    _rebuild_static_eps: Any
    _repair_policy: Any
    _repair_queue_store: Any
    _request_repair: Any
    _request_warp_rotation: Any
    _rotation_planner: Any
    _rotation_queue: Any
    _rotation_seq: Any
    _rotation_stagger: Any
    _rotation_tasks: Any
    _rotation_threshold: Any
    _rotation_wait_timeout: Any
    _rr_idx: Any
    _seed_quality_cfg: Any
    _select_egress_provider: Any
    _selection_stations: Any
    _serve_socks5: Any
    _slot_timeouts: Any
    _slot_wait_ms: Any
    _socks5_affinity: Any
    _socks5_affinity_ttl: Any
    _socks5_any_other: Any
    _socks5_client_usable: Any
    _socks5_current: Any
    _socks5_enabled_eps: Any
    _socks5_eps: Any
    _socks5_fallback_enabled: Any
    _socks5_fallback_next: Any
    _socks5_fallback_rr: Any
    _socks5_healthy_others: Any
    _socks5_next: Any
    _socks5_pick: Any
    _socks5_pick_for: Any
    _socks5_proxies: Any
    _socks5_rr: Any
    _socks5_spread_enabled: Any
    _socks5_timeout_log: Any
    _socks5_usable: Any
    _spare_qualified: Any
    _spare_station: Any
    _spent_egress_cache: Any
    _spent_egress_ips: Any
    _station_health: Any
    _station_id: Any
    _station_ids: Any
    _station_status_model: Any
    _station_status_probe_models: Any
    _station_usable: Any
    _stations: Any
    _total_free_requests: Any
    _upstream_event_active: Any
    _upstream_event_remaining_s: Any
    _vpn: Any
    _warp_rotator: Any
    _wire_snapshot_for: Any
    _worker_tasks: Any
    any_rotation_in_flight: Any
    clear_egress_park: Any
    client_station_verdict: Any
    configure_public_proxies: Any
    dual_station: Any
    duplicate_egress_groups: Any
    enabled: Any
    ensure_connected: Any
    latency_engine: Any
    model_bucket_usable: Any
    model_ip_block_remaining: Any
    model_usable: Any
    note_model_ip: Any
    quality: Any
    quota_bucket_status: Any
    rotate_exhausted_managed: Any
    save_pool_state: Any
    selector: Any
    set_https_proxies: Any
    set_socks5_proxies: Any
    slot_wait_stats: Any
    socks5_mode: Any
    station_usable: Any
    switch_ip: Any
    unique_egress_buckets: Any
    usable_station_count_excluding: Any

