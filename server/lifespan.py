"""[025 T025 / FR-020] Lifespan FastAPI extrait d'opencode.py.

Le corps est déplacé verbatim : l'état et les helpers de la façade sont
injectés via un proxy runtime résolu À L'APPEL (``bind_runtime``), donc les
monkeypatches de test sur les globales d'opencode (``oc._debug``,
``oc._db_conn``, …) restent actifs. Les superviseurs subprocess partagent
leurs helpers dans ``server.supervisors``.

Aucun import projet ici (server/* reste pur) : stdlib uniquement.
"""

from __future__ import annotations

import asyncio
import os
import random
import time
from contextlib import asynccontextmanager

_runtime = None


def bind_runtime(runtime) -> None:
    """Lie le proxy runtime de la façade (attributs résolus à l'appel)."""
    global _runtime
    _runtime = runtime


@asynccontextmanager
async def lifespan(app):
    rt = _runtime
    if rt is None:
        raise RuntimeError("server.lifespan: bind_runtime() n'a pas été appelé")
    # [025 T025] Alias locaux : le corps du lifespan reste verbatim ; chaque
    # attribut est relu sur le proxy opencode (résolution tardive).
    API_KEYS = rt.API_KEYS
    BASE_DIR = rt.BASE_DIR
    BOOT_OPTS = rt.BOOT_OPTS
    IP_ROTATION = rt.IP_ROTATION
    MAX_BODY_STORAGE = rt.MAX_BODY_STORAGE
    _DB_COMMIT_INTERVAL = rt._DB_COMMIT_INTERVAL
    _app_db = rt._app_db
    _apply_station_count = rt._apply_station_count
    _boot_stagger_s = rt._boot_stagger_s
    _catalog_nordvpn_probe = rt._catalog_nordvpn_probe
    _catalog_station_rows = rt._catalog_station_rows
    _catalog_warp_probe = rt._catalog_warp_probe
    _cfg_settings = rt._cfg_settings
    _client = rt._client
    _close_curl_pool = rt._close_curl_pool
    _db_cleanup_old_bodies = rt._db_cleanup_old_bodies
    _db_commit_lock = rt._db_commit_lock
    _db_conn = rt._db_conn
    _db_flush = rt._db_flush
    _db_migrate_bg = rt._db_migrate_bg
    _db_path = rt._db_path
    _db_writer = rt._db_writer
    _db_writer_loop = rt._db_writer_loop
    _debug = rt._debug
    _ensure_fresh_chain_supervisor = rt._ensure_fresh_chain_supervisor
    _ensure_station_slo_sampler = rt._ensure_station_slo_sampler
    _evict_idle_curl_pools = rt._evict_idle_curl_pools
    _flush_curl_pools_for_proxy = rt._flush_curl_pools_for_proxy
    _free_canary_loop = rt._free_canary_loop
    _free_connection_probe_loop = rt._free_connection_probe_loop
    _free_idle_probe_loop = rt._free_idle_probe_loop
    _free_ledger_reconcile_loop = rt._free_ledger_reconcile_loop
    _free_post_rotation_probe = rt._free_post_rotation_probe
    _free_prewarm_loop = rt._free_prewarm_loop
    _free_prewarm_once = rt._free_prewarm_once
    _fresh_chain_supervisor_watchdog = rt._fresh_chain_supervisor_watchdog
    _key_pauser = rt._key_pauser
    _live_models_loop = rt._live_models_loop
    _live_models_refresh_once = rt._live_models_refresh_once
    _log = rt._log
    _revalidate_public_proxies = rt._revalidate_public_proxies
    _station_egress_probe_loop = rt._station_egress_probe_loop
    _station_quality_probe_loop = rt._station_quality_probe_loop
    _station_slo_watchdog = rt._station_slo_watchdog
    _sweep_free_cooldowns = rt._sweep_free_cooldowns
    _sync_station_supervisors = rt._sync_station_supervisors
    _token_counters_backfill_bg = rt._token_counters_backfill_bg
    _trial_dead_managed_labels = rt._trial_dead_managed_labels
    _wal_checkpoint = rt._wal_checkpoint
    _warp_rotation_watchdog = rt._warp_rotation_watchdog
    effective_free_max_attempts = rt.effective_free_max_attempts
    log_boot_phase = rt.log_boot_phase
    on_workspace_recovered = rt.on_workspace_recovered
    start_quota_fetcher = rt.start_quota_fetcher
    yaml_get = rt.yaml_get
    _debug("  [lifespan] app starting")
    log_boot_phase("lifespan entered")
    # Phase 0 : drapeau readiness (Phase 1 → Event + degraded dict réel).
    app.state._boot_ready = False
    app.state._boot_degraded = {"boot": "lifespan running"}
    # Restore persisted key pause state from disk
    _key_pauser.load(API_KEYS)

    # Start background quota fetcher (no-op if env vars not set)
    await start_quota_fetcher(app)

    # Toggle "Use Balance" — fond (Phase 1) : les 6 s séquentielles ne
    # bloquent plus le yield ; le Gate des quotas reste fail-soft.
    async def _balance_bg():
        try:
            from dashboard import toggle_use_balance_all

            try:
                balance_results = await asyncio.wait_for(toggle_use_balance_all(), timeout=6.0)
            except TimeoutError:
                _debug("  [lifespan] use-balance toggle timeout (6s) — non-bloquant")
                balance_results = {}
            if balance_results:
                ok = sum(1 for v in balance_results.values() if v)
                _debug(f"  [lifespan] use-balance toggle: {ok}/{len(balance_results)} workspaces enabled")
        except Exception as e:
            _debug(f"  [lifespan] use-balance toggle failed: {e}")

    app.state._balance_task = asyncio.create_task(_balance_bg())

    # Register recovery callback: unpause API keys when workspace returns to ok
    from dashboard.quota import set_on_workspace_recovered_callback

    set_on_workspace_recovered_callback(on_workspace_recovered)
    _debug("  [lifespan] workspace recovery callback registered")

    # ── Docker Desktop auto-launch (Windows) ───────────────────────────
    # Phase 1 : sonde + lancement en fond — le yield n'attend plus les 65 s
    # du cold-start Docker. Gate via shared_state.docker_ready (None = en
    # cours, True/False = résolu), consommé par _boot_fanout.
    async def _docker_ensure_bg():
        import shared_state as _ss

        # [Phase 6] --no-docker : gate résolu immédiatement (False = pas de
        # docker), le fan-out stations démarre sans attendre les 65 s.
        if BOOT_OPTS.get("no_docker"):
            _ss.docker_ready = False
            _debug("  [lifespan] --no-docker : sonde docker désactivée (gate=False)")
            return
        _ss.docker_ready = None
        try:
            # [Phase 6] chemin historique (shim) : import par appel.
            from vpn_manager import ensure_docker_running

            ok = await asyncio.wait_for(ensure_docker_running(timeout=60), timeout=65)
            _ss.docker_ready = bool(ok)
            _debug(f"  [lifespan] docker daemon ready={ok} (bg)")
        except Exception as e:
            _ss.docker_ready = False
            _debug(f"  [lifespan] docker ensure failed (fail-soft, bg): {e}")

    app.state._docker_task = asyncio.create_task(_docker_ensure_bg())

    # warm-avalanche: sync déterministe control_api_key → credentials.env avant tout compose up (Q3 C fail-closed)
    try:
        from scripts.make_credentials_env import _sync_control_api_key as _boot_sync_ck

        _boot_sync_ck()
        # fail-closed: si control_enabled mais clé divergente après sync, WARN (boot refuse si fichier manquant)
        try:
            import yaml as _yboot  # type: ignore[import-untyped]

            _ck_yaml = str(
                (
                    _yboot.safe_load(
                        open(os.path.join(BASE_DIR, "config.yaml"), encoding="utf-8")
                    )
                    or {}
                )
                .get("ip_rotation", {})
                .get("control_api_key")
                or ""
            ).strip()
            _ck_env = ""
            _creds_path = os.path.join(BASE_DIR, "credentials.env")
            if os.path.exists(_creds_path):
                for _ln in open(_creds_path, encoding="utf-8"):
                    if _ln.strip().startswith("VPN_CONTROL_API_KEY="):
                        _ck_env = _ln.strip().split("=", 1)[1].strip()
                        break
            if IP_ROTATION.get("control_enabled", True) and _ck_yaml and _ck_yaml != _ck_env:
                _debug(
                    f"  [lifespan] WARN control 401 risque: config.yaml key != credentials.env ({_ck_yaml[:4]}... vs "
                    f"{_ck_env[:4]}...) — resync "
                    f"forcé"
                )
                _boot_sync_ck()
                # R3-Q2 fail-closed: si toujours divergent après resync, refuse VPN (pas de conteneur stale)
                try:
                    _ck_env2 = ""
                    if os.path.exists(_creds_path):
                        for _ln2 in open(_creds_path, encoding="utf-8"):
                            if _ln2.strip().startswith("VPN_CONTROL_API_KEY="):
                                _ck_env2 = _ln2.strip().split("=", 1)[1].strip()
                                break
                    if _ck_yaml != _ck_env2:
                        _debug(
                            "  [lifespan] ERROR fail-closed: clé toujours divergente après resync — VPN non démarré "
                            "(corriger "
                            "config.yaml/credentials.env)"
                        )
                        IP_ROTATION["_fail_closed"] = True
                except Exception:
                    pass
        except Exception as _e_boot:
            _debug(f"  [lifespan] boot control sync check failed: {_e_boot}")
    except Exception as _e_boot2:
        _debug(f"  [lifespan] boot control sync failed: {_e_boot2}")

    # ── VPN / IP rotation for free models ──
    import shared_state

    # [Phase 6] chemins HISTORIQUES (shims) volontaires : le lifespan
    # ré-exécute à chaque redémarrage in-process et les tests patchent ces
    # namespaces (ex. vpn_manager.VPNManager stubbé) — voir règle § _apply_station_count.
    from free_ip_pool import FreeIPPool
    from shared_rotation import SharedRotationState
    from vpn_manager import VPNManager

    # Cross-station shared state: recent-IP registry + one absolute identity
    # cursor. Both stations read/write it so neither re-enters an IP the
    # other used recently and their live identities never collide.
    shared_state.shared_rotation = SharedRotationState(IP_ROTATION)
    # [plan 18/08 §4] N stations (GUI dropdown 1-10, hot-reload): boot with
    # resolved_station_count() managers — each owns ONE compose service
    # (vpn-gluetun-N, ports 1079+N/8887+N). Stations 2+ only exist when the
    # resolved count >= N; _apply_station_count() grows/shrinks this set at
    # runtime (start/stop_container) without a proxy restart.
    n = _cfg_settings.resolved_station_count(IP_ROTATION)
    # [P0.5] Stations explicitement désactivées (ex. s4 : AUTH_FAILED en
    # boucle sur des hôtes frais alors que les 5 autres sont saines). Le
    # manager existe (IDs contigus, hot-reload stable) mais n'est ni démarré
    # ni sélectionné par le pool : plus de watchdog ni de log scan.
    _disabled_stations = {
        int(x) for x in (IP_ROTATION.get("disabled_stations") or []) if str(x).strip().isdigit()
    }
    _managers = [VPNManager(IP_ROTATION, station=k, shared=shared_state.shared_rotation) for k in range(1, n + 1)]
    for m in _managers:
        m.enabled = False if IP_ROTATION.get("_fail_closed") else IP_ROTATION.get("enabled", False)
        if m._station in _disabled_stations:
            m.enabled = False
            m._disabled = True
    # [Phase 6] --no-vpn : flotte désactivée (proxy direct only). Les managers
    # existent toujours (contrat shared_state.vpn_managers) mais ne démarrent
    # aucun conteneur — _boot_fanout ne garde que les managers `enabled`.
    if BOOT_OPTS.get("no_vpn"):
        for m in _managers:
            m.enabled = False
        _debug("  [lifespan] --no-vpn : flotte VPN non bootée (proxy direct only)")
    if IP_ROTATION.get("_fail_closed"):
        _debug("  [lifespan] fail-closed: VPN désactivé (clé divergente)")
    # [O3-mixed — audit 2026-09-08] flotte hétérogène déterministe : en
    # mode auto (défaut, rollback auto_mixed_stacks=false), chaque station
    # rejoint son slot AVANT start() — (n-1) mod 3 : WG / OV-TCP / OV-UDP.
    # Le compose up du boot applique donc la bonne stack sans churn
    # supplémentaire ; les flips suivants respectent les slots.
    # L'ancien hetero-boot 2-stations ne vaut qu'en auto NON mixte.
    _mixed_now = False
    try:
        _mixed_now = (
            not IP_ROTATION.get("_fail_closed")
            and len(_managers) >= 1
            and str(IP_ROTATION.get("vpn_stack", "auto") or "auto").strip().lower() == "auto"
            and bool(IP_ROTATION.get("auto_mixed_stacks", True))
        )
    except Exception:
        _mixed_now = False
    if _mixed_now:
        try:
            for _m in _managers:
                try:
                    _m.apply_mixed_slot()
                except Exception as _e_slot:
                    _debug(f"  [lifespan] mixed slot failed s{getattr(_m, '_station', '?')}: {_e_slot}")
            _debug("  [lifespan] mixed fleet: WG / OV-TCP / OV-UDP par slot (n-1)%3")
        except Exception as _e_mixed:
            _debug(f"  [lifespan] mixed fleet failed: {_e_mixed}")
    # warm-avalanche Q7: hetero-boot opt-in (false par défaut) — S1 WG / S2 OV UDP en // au boot
    try:
        if (
            not _mixed_now
            and not IP_ROTATION.get("_fail_closed")
            and IP_ROTATION.get("auto_hetero_boot", False)
            and len(_managers) >= 2
            and IP_ROTATION.get("vpn_stack", "auto") == "auto"
        ):
            _wg_present = os.path.exists(
                os.path.join(BASE_DIR, "vpn_configs", "wireguard.env")
            )
            if _wg_present:
                _managers[0]._stack = "auto"
                _managers[0]._stack_effective = "wireguard"
                _managers[0]._auto_hetero_boot = True
                _managers[1]._stack = "auto"
                _managers[1]._stack_effective = "openvpn"
                _managers[1]._ovpn_protocol = "udp"
                _managers[1]._ovpn_protocol_effective = "udp"
                _managers[1]._ovpn_endpoint_port = "1194"
                _managers[1]._ovpn_endpoint_port_effective = "1194"
                _managers[1]._auto_hetero_boot = True
                _debug("  [lifespan] hetero-boot: S1 WG / S2 OV udp:1194")
    except Exception as _e_hetero:
        _debug(f"  [lifespan] hetero-boot failed: {_e_hetero}")
    # Registry — SOURCE OF TRUTH for hot reload (1-indexed, [0] = station 1).
    # vpn_manager / vpn_manager_2 stay retro-compat aliases for the legacy
    # single/dual reads; all runtime readers use shared_state.vpn_managers.
    shared_state.vpn_managers = _managers
    # [roadmap] Une seule source pour .env : chaque station reçoit sa stack
    # effective, jamais la stack globale de la station 1.
    try:
        if _managers:
            _managers[0]._sync_stack_env({m._station: m._stack_effective for m in _managers})
    except Exception as _e_env_sync:
        _debug(f"  [lifespan] stack env sync failed (fail-soft): {_e_env_sync}")
    _sync_station_supervisors(shared_state)
    # [plan v10 §3.6 Lot 3] moteur latence-adaptive : singleton partagé,
    # config canonique `ip_rotation.latency_rotation` (hot-reload via pool).
    try:
        from latency_rotation import get_engine as _get_leng

        shared_state.latency_engine = _get_leng()
        shared_state.latency_engine.update_config(dict(IP_ROTATION.get("latency_rotation") or {}))
    except Exception as _e_leng:
        _debug(f"  [lifespan] latency engine init failed (fail-soft): {_e_leng}")
    shared_state.vpn_manager = _managers[0]
    shared_state.vpn_manager_2 = _managers[1] if n >= 2 else None
    shared_state.free_ip_pool = FreeIPPool(_managers[0], _managers[1] if n >= 2 else None)
    shared_state.free_ip_pool.set_stations(_managers)
    # [audit-2026-10-24 Phase0] branche le swap-and-close curl post-rotation
    # (FreeIPPool._post_rotation_flush_cb, fail-soft — sans import cycle).
    try:
        shared_state.free_ip_pool._post_rotation_flush_cb = _flush_curl_pools_for_proxy  # type: ignore[attr-defined]
    except Exception:
        pass
    try:
        if bool(yaml_get("latency_rotation", "prewarm_after_rotate", True)):
            shared_state.free_ip_pool._post_rotation_prewarm_cb = _free_prewarm_once  # type: ignore[attr-defined]
    except Exception:
        pass
    try:
        shared_state.free_ip_pool._post_rotation_probe_cb = _free_post_rotation_probe  # type: ignore[attr-defined]
        shared_state.free_ip_pool._trial_dead_labels_cb = _trial_dead_managed_labels  # type: ignore[attr-defined]
    except Exception:
        pass
    # [plan] E: boot-time fan-out of the ip_rotation timings (connect retry,
    # bad TTL, rotation stagger) — the pool's built-in defaults are the
    # conservative legacy values.
    # [013] A full restart loses the in-memory worker handles; remove the
    # leftover public-egress containers before starting a new worker.
    try:
        _public_cfg = (IP_ROTATION.get("public_proxies") or {}) if isinstance(IP_ROTATION, dict) else {}
        if str(_public_cfg.get("isolation") or "").lower() in ("container", "docker"):
            from free.public_egress_container import cleanup_orphan_workers

            _removed_workers = await asyncio.to_thread(cleanup_orphan_workers)
            if _removed_workers:
                _debug(f"  [public-proxies] {_removed_workers} worker(s) orphelin(s) supprimé(s)")
    except Exception as _e_cleanup:
        _debug(f"  [public-proxies] nettoyage workers orphelins (fail-soft): {_e_cleanup}")
    # [013] Les probes publiques tournent en processus (indépendamment de
    # l'isolation du pool). Un arrêt brutal en laissait un par cycle ; on les
    # tue au démarrage, quel que soit le mode d'isolation.
    try:
        from free.public_egress_worker import cleanup_orphan_worker_processes

        _killed_probes = await asyncio.to_thread(cleanup_orphan_worker_processes)
        if _killed_probes:
            _debug(
                f"  [public-proxies] {_killed_probes} worker(s) de probe orphelin(s) arrêté(s)"
            )
    except Exception as _e_probe_cleanup:
        _debug(f"  [public-proxies] nettoyage probes orphelines (fail-soft): {_e_probe_cleanup}")
    shared_state.free_ip_pool.update_config(IP_ROTATION)
    try:
        shared_state.free_ip_pool.load_pool_state()
    except Exception:
        pass
    # [2026-11-03] Auto-start + watchdog the fresh-IP repair engine. Without
    # it, a quota-exhausted fleet has no hostname-change recovery path.
    # [001-free-station-availability] Close leases/assignments left open by a
    # crash before any selection can read them.
    try:
        from free.ip_registry.registry_db import reconcile as _reconcile_registry

        _reconciled = _reconcile_registry()
        if any(_reconciled.values()):
            _debug(f"  [lifespan] ip_registry reconcile: {_reconciled}")
    except Exception as e:
        _debug(f"  [lifespan] ip_registry reconcile failed (fail-soft): {e}")
    _ensure_fresh_chain_supervisor()
    app.state._fresh_supervisor_task = asyncio.create_task(
        _fresh_chain_supervisor_watchdog()
    )
    _ensure_station_slo_sampler()
    app.state._station_slo_task = asyncio.create_task(_station_slo_watchdog())
    _vpn_manager = _managers[0]
    _free_ip_pool = shared_state.free_ip_pool
    rt.set("_vpn_manager", _vpn_manager)
    rt.set("_free_ip_pool", _free_ip_pool)
    # [public-proxies] branche le validateur free réel sur le scheduler du pool.
    try:
        _free_ip_pool.set_public_validator(_revalidate_public_proxies)
    except Exception as _e_pubval:
        _debug(f"  [lifespan] public-proxy validator init failed (fail-soft): {_e_pubval}")
    app.state._warp_rotation_task = asyncio.create_task(_warp_rotation_watchdog())

    # [plan 18/08 §2.2] Boot reconcile: a crash (or a stack flip that died
    # mid-way) leaves docker containers that do not match the registry —
    # retired stations from a downscale that never got their `docker rm -f`,
    # or containers booted on the stale stack (the 19/08 case). Remove them
    # NOW so start() recreates the fleet exactly as configured; fail-soft
    # (a broken docker daemon must not block boot — start() handles it).
    # [plan 18/08 §2.2] Boot reconcile — Phase 1 : fond. L'ordre historique
    # reconcile → start est préservé DANS _boot_fanout (gate sur
    # shared_state.reconcile_task), pas dans le lifespan.
    async def _reconcile_bg():
        try:
            # [Phase 6] chemin historique (shim) : import par appel.
            from vpn_manager import reconcile_orphan_containers

            if rt._RECONCILE_DONE_THIS_PROCESS:
                _debug("  [lifespan] boot reconcile skipped (in-process restart — containers are ours)")
                return []
            removed = await reconcile_orphan_containers(_managers)
            rt.set("_RECONCILE_DONE_THIS_PROCESS", True)
            if removed:
                _debug(f"  [lifespan] boot reconcile removed: {removed}")
            return removed
        except Exception as e:
            _debug(f"  [lifespan] boot reconcile failed (fail-soft, bg): {e}")
            return []

    shared_state.reconcile_task = asyncio.create_task(_reconcile_bg())
    # Start every enabled station in PARALLEL (multi-station would otherwise
    # serialize the cold-start: station N waits for station 1's full
    # compose-up). Each start() is fail-soft internally (docker down/logs a
    # warning) so gather() never raises.
    # [fiabilisation 05/09 Lot 1] stagger à 2 stations max en // + 5s entre
    # vagues : 6 `compose up` simultanés = rafale AUTH côté NordVPN
    # (rate-limit, cf. throttle global vpn_manager) + thundering herd docker.
    # [v6 P0-2] fail-soft gather + boot_error (connected < n) — 100% certitude
    _boot_sem = asyncio.Semaphore(2)

    async def _start_one(_m):
        async with _boot_sem:
            # [fix 2026-11-01] start() ne doit jamais pouvoir immobiliser le
            # fan-out (et donc /readyz) indéfiniment. Après 90 s on rend la
            # main SANS annuler la tâche : elle peut finir en fond et créer
            # son watchdog ; l'annuler laisserait la station sans supervision.
            _boot_start = asyncio.create_task(_m.start())
            try:
                await asyncio.wait_for(asyncio.shield(_boot_start), timeout=90.0)
            except TimeoutError:
                _m._boot_start_task = _boot_start

                def _boot_start_done(_task, _mgr=_m):
                    try:
                        _exc = _task.exception()
                    except Exception:
                        _exc = None
                    if _exc is not None:
                        _debug(
                            f"  [lifespan] WARN boot station start failed late "
                            f"(s{getattr(_mgr, '_station', '?')}): {_exc!r}"
                        )

                _boot_start.add_done_callback(_boot_start_done)
                _debug(
                    f"  [lifespan] WARN boot station start timeout 90s "
                    f"(s{getattr(_m, '_station', '?')}) — poursuite en fond"
                )
            except Exception as _e:
                _debug(f"  [lifespan] WARN boot station start raised: {_e!r}")
            await asyncio.sleep(_boot_stagger_s())

    # Phase 1 : fan-out stations en fond — le lifespan rend la main
    # immédiatement après les create_task ; /healthz répond pendant que les
    # stations démarrent. L'ordre historique reconcile → start est préservé
    # ici (attente reconcile_task), ainsi que le gate docker_ready.
    async def _boot_fanout():
        try:
            _reconcile_handle = getattr(shared_state, "reconcile_task", None)
            if _reconcile_handle is not None:
                try:
                    await _reconcile_handle
                except Exception as _e_rec:
                    _debug(f"  [lifespan] reconcile gate failed (fail-soft, bg): {_e_rec}")
            # Gate docker : rend la main dès que docker_ready est résolu
            # (None = ensure encore en cours → on attend en fond, pas au yield).
            for _ in range(600):
                if getattr(shared_state, "docker_ready", None) is not None:
                    break
                await asyncio.sleep(1.0)
            # [audit 2026-10-30] A station disabled in config must not keep a
            # container from a previous run alive (its tunnel still burns
            # NordVPN sessions). _boot_fanout only starts enabled managers,
            # so retire the leftovers here.
            for _m in _managers:
                if not _m.enabled and getattr(_m, "_disabled", False):
                    try:
                        await _m.stop_container()
                        _debug(f"  [lifespan] disabled station {getattr(_m, '_station', '?')} container removed")
                    except Exception as _e_stop:
                        _debug(f"  [lifespan] disabled station stop failed (fail-soft): {_e_stop}")
            _gather_results = await asyncio.gather(
                *(_start_one(m) for m in _managers if m.enabled), return_exceptions=True
            )
            for _r in _gather_results:
                if isinstance(_r, Exception):
                    _debug(f"  [lifespan] WARN boot station start raised: {_r!r}")
            # boot garde: 1/4 vs 4/4 visible même si 0 tunnel
            try:
                _n_expected = (
                    # [audit 2026-10-30] Disabled stations are not expected:
                    # 4 stations with 1 disabled reported a permanent
                    # "boot 3/4" error while everything was healthy.
                    sum(1 for _m in _managers if _m.enabled)
                    if IP_ROTATION.get("enabled")
                    else len(_managers)
                )
                # [graceful-aurora] up = connected + degraded.
                _connected = sum(
                    1
                    for _m in _managers
                    if str(getattr(_m, "_status", None) or getattr(_m, "status", None) or "")
                    in ("connected", "degraded")
                )
                if _connected < _n_expected and IP_ROTATION.get("enabled"):
                    _msg = (
                        f"boot {_connected}/{_n_expected}: expected {_n_expected}, connected {_connected} — "
                        f"reconcile/pool"
                    )
                    _debug(f"  CRITICAL: {_msg}")
                    shared_state.boot_error = _msg
                else:
                    shared_state.boot_error = None
            except Exception as _e:
                _debug(f"  [lifespan] boot_error compute failed: {_e}")
                shared_state.boot_error = None
        except Exception as _e_fanout:
            _debug(f"  [lifespan] _boot_fanout failed (fail-soft): {_e_fanout}")

    shared_state.boot_fanout_task = asyncio.create_task(_boot_fanout())

    # [plan] C: docker event watcher — Phase 1 : start en fond. Fail-open :
    # if docker is missing or the stream dies, the watchdogs keep their
    # interval pacing and the dashboard its 10 s poll — never breaks a request.
    shared_state.docker_event_watcher = None

    async def _watcher_start_bg():
        if not (IP_ROTATION.get("docker_events", True) and _managers):
            return
        from docker_events import DockerEventWatcher

        try:
            _watcher = DockerEventWatcher({m._docker_container: m for m in _managers})
            # [audit watchdog 2026-10-30] Publier AVANT le start : sinon un
            # shutdown entre `start()` et l'affectation laissait le watcher
            # (et son sous-processus docker events) orphelin.
            shared_state.docker_event_watcher = _watcher
            _watcher_started = _watcher.start()
            await _watcher_started
            _debug(f"  [lifespan] docker event watcher started ({len(_watcher._managers)} containers, bg)")
        except Exception as e:
            _debug(f"  [lifespan] docker event watcher failed to start (bg): {e}")
            shared_state.docker_event_watcher = None

    app.state._watcher_task = asyncio.create_task(_watcher_start_bg())
    # [plan v2 auto-sync] boot derive — mirrors _apply_station_count strict order
    # shared_state → pool.set_stations already done; watcher started; now derive
    try:
        _auto_boot = bool(IP_ROTATION.get("auto_max_free_attempts", True))
        if _auto_boot:
            _eff_boot = effective_free_max_attempts()
            IP_ROTATION["max_free_attempts"] = _eff_boot
        else:
            # Mode manuel : ne jamais écraser la valeur persistée par le
            # budget effectif (strict_free peut élargir à N sans changer le
            # choix opérateur). Sinon le select GUI perd sa sélection.
            IP_ROTATION["max_free_attempts"] = max(
                1, min(3, int(IP_ROTATION.get("max_free_attempts", 2) or 2))
            )
        _debug(
            f"  [lifespan] effective_max boot derived={effective_free_max_attempts()} "
            f"(auto={_auto_boot}, manual={IP_ROTATION.get('max_free_attempts')})"
        )
    except Exception as _e:
        _debug(f"  [lifespan] effective_max boot derive failed: {_e}")
    _debug(
        f"  [lifespan] VPN manager initialized (enabled={_managers[0].enabled}, "
        f"mode={_managers[0]._mode}, station_count={n})"
    )

    # Periodic WAL checkpoint
    async def _periodic_checkpoint():
        while True:
            try:
                await asyncio.sleep(yaml_get("background", "wal_checkpoint_interval", 3600))
                await asyncio.to_thread(_wal_checkpoint)
            except Exception as e:
                _debug(f"  [db] _periodic_checkpoint error: {type(e).__name__}: {e}")
                await asyncio.sleep(60)  # retry after 60s on error

    # Periodic DB flush (every 5s) to commit any batched inserts
    async def _periodic_db_flush():
        while True:
            try:
                await asyncio.sleep(_DB_COMMIT_INTERVAL)
                await asyncio.to_thread(_db_flush)
            except Exception as e:
                _debug(f"  [db] _periodic_db_flush error: {type(e).__name__}: {e}")
                await asyncio.sleep(1)  # brief pause before retry

    checkpoint_task = asyncio.create_task(_periodic_checkpoint())
    db_flush_task = asyncio.create_task(_periodic_db_flush())

    # Periodic key pause cleanup to remove expired entries
    async def _periodic_key_pause_cleanup():
        while True:
            await asyncio.sleep(yaml_get("background", "key_pause_cleanup_interval", 30))
            _key_pauser.cleanup_expired()

    key_pause_cleanup_task = asyncio.create_task(_periodic_key_pause_cleanup())

    # [plan 18/08 §4.2] Periodic free-cooldown sweep: each IP rotation
    # leaves a dead (model, IP) key behind; the map must not grow forever.
    async def _periodic_cooldown_sweep():
        while True:
            await asyncio.sleep(yaml_get("background", "cooldown_sweep_interval", 30))
            try:
                _sweep_free_cooldowns()
                # [P2.2 perf/fuite] même tick : éviction des pools curl
                # orphelins (identités abandonnées, handles TLS ouverts).
                freed = await _evict_idle_curl_pools()
                if freed:
                    _debug(f"  [curl-pool] {freed} orphan pool(s) evicted (TTL)")
            except Exception as e:
                _debug(f"  [cooldown] sweep error: {type(e).__name__}: {e}")

    cooldown_sweep_task = asyncio.create_task(_periodic_cooldown_sweep())

    # [hot-reload] Watcher config.yaml : polling mtime (5 s) puis rechargement
    # + fan-out complet (managers VPN, pool d'IPs, moteur latence-adaptive,
    # FREE_MODEL_MAP / ALIASES en place). Même sémantique que
    # POST /api/vpn-config, déclenchée par une édition DIRECTE du fichier —
    # sans ça le hot-reload n'existait que via l'API dashboard et une édition
    # manuelle de config.yaml restait morte jusqu'au prochain restart.
    _config_watch_state: dict = {"mtime": None}

    async def _periodic_config_watch():
        import yaml as _yaml  # type: ignore[import-untyped]

        from config import settings as _cfg

        while True:
            try:
                await asyncio.sleep(5.0)
                _path = _cfg.CONFIG_PATH
                try:
                    _mtime = os.path.getmtime(_path)
                except OSError:
                    continue
                if _config_watch_state["mtime"] is not None and _mtime == _config_watch_state["mtime"]:
                    continue
                # debounce : réécritures en plusieurs passes (éditeurs,
                # _persist_vpn_config pendant le boot) — un 2e tour stable
                # avant de parser.
                await asyncio.sleep(1.0)
                try:
                    if os.path.getmtime(_path) != _mtime:
                        continue
                except OSError:
                    continue
                _config_watch_state["mtime"] = _mtime
                with open(_path, encoding="utf-8") as _f:
                    _new = _yaml.safe_load(_f) or {}
                if not isinstance(_new, dict):
                    continue

                # Sections protégées (mêmes listes que le merge boot de
                # settings.py, locales à reload_custom_routes — dupliquées ici
                # car non exportées) : jamais d'effacement si absentes du disque.
                _PROTECTED_SECTIONS = ("dashboard_trust", "client_auth", "supervisor")
                _PROTECTED_NESTED = {"ip_rotation": ("latency_rotation",)}
                for _sec in _PROTECTED_SECTIONS:
                    if _sec not in _new and isinstance(_cfg._yaml_data.get(_sec), dict):
                        _new[_sec] = _cfg._yaml_data[_sec]
                for _parent, _subs in _PROTECTED_NESTED.items():
                    _old_sub = _cfg._yaml_data.get(_parent)
                    _new_sub = _new.get(_parent)
                    if isinstance(_old_sub, dict) and isinstance(_new_sub, dict):
                        for _sub in _subs:
                            if _sub not in _new_sub and _sub in _old_sub:
                                _new_sub[_sub] = _old_sub[_sub]

                _ip_rot_new = _new.get("ip_rotation") or {}
                _ip_rot_changed = _ip_rot_new != (_cfg._yaml_data.get("ip_rotation") or {})
                _health_new = ((_new.get("stations") or {}).get("health") or {})
                _health_old = ((_cfg._yaml_data.get("stations") or {}).get("health") or {})
                _health_changed = _health_new != _health_old

                # Source de vérité + dicts importés par référence (opencode,
                # dashboard, free_discovery lisent ces objets partagés).
                _cfg._yaml_data.clear()
                _cfg._yaml_data.update(_new)
                for _name in ("IP_ROTATION", "FREE_MODEL_MAP", "ALIASES"):
                    _ref = getattr(_cfg, _name, None)
                    _fresh = _new.get(
                        {"IP_ROTATION": "ip_rotation", "FREE_MODEL_MAP": "free_model_map", "ALIASES": "routing"}.get(
                            _name
                        ),
                        {},
                    )
                    if _name == "ALIASES" and isinstance(_fresh, dict):
                        _fresh = _fresh.get("aliases", {})
                    if isinstance(_ref, dict) and isinstance(_fresh, dict):
                        _ref.clear()
                        _ref.update(_fresh)

                # Fan-out ip_rotation → managers + pool (le pool forward
                # latency_rotation au moteur) — identique à POST /vpn-config.
                if _ip_rot_changed or _health_changed:
                    _managers = getattr(shared_state, "vpn_managers", None) or []
                    for _mgr in _managers:
                        if _ip_rot_changed:
                            try:
                                await _mgr.update_config(_ip_rot_new)
                            except Exception as _e_mgr:
                                _debug(f"  [config-watch] station {_mgr._station}: {_e_mgr}")
                        if _health_changed:
                            try:
                                _mgr.update_health_policy(_health_new)
                            except Exception as _e_h:
                                _debug(f"  [config-watch] health station {_mgr._station}: {_e_h}")
                    if _ip_rot_changed:
                        _pool = getattr(shared_state, "free_ip_pool", None)
                        if _pool is not None:
                            try:
                                _pool.update_config(_ip_rot_new)
                            except Exception as _e_pool:
                                _debug(f"  [config-watch] pool: {_e_pool}")
                        # [audit watchdog 2026-10-30] Une édition directe de
                        # `station_count` dans config.yaml doit créer/arrêter
                        # les stations, pas seulement mettre à jour le miroir.
                        try:
                            _target_n = _cfg.resolved_station_count(_ip_rot_new)
                            _cur_n = len(getattr(shared_state, "vpn_managers", None) or [])
                            if _target_n != _cur_n:
                                _debug(f"  [config-watch] station_count {_cur_n} → {_target_n} (hot-reload)")
                                await _apply_station_count(_target_n)
                        except Exception as _e_sc:
                            _debug(f"  [config-watch] station_count: {type(_e_sc).__name__}: {_e_sc}")
                    _debug(
                        "  [config-watch] config.yaml rechargé "
                        f"(ip_rotation={_ip_rot_changed}, health={_health_changed})"
                    )
            except Exception as e:
                _debug(f"  [config-watch] error: {type(e).__name__}: {e}")

    config_watch_task = asyncio.create_task(_periodic_config_watch())

    # Periodic DB body cleanup — [P0.4] 04:00 local, jamais au démarrage.
    # L'ancien « once at startup » rejouait un UPDATE de ~2 Go à chaque
    # redémarrage : WAL 2,4 Go, RSS 3,6 Go, disque sous pression.
    async def _periodic_db_cleanup():
        import datetime as _dt

        while True:
            try:
                now = _dt.datetime.now()
                target = now.replace(hour=4, minute=0, second=0, microsecond=0)
                if target <= now:
                    target += _dt.timedelta(days=1)
                # Dormir par tranches d'1 h : annulation propre au shutdown.
                while True:
                    remaining = (target - _dt.datetime.now()).total_seconds()
                    if remaining <= 0:
                        break
                    await asyncio.sleep(min(3600.0, remaining))
                retention = int(yaml_get("database", "body_retention_days", 7) or 7)
                cap = yaml_get("database", "max_body_chars", MAX_BODY_STORAGE)
                await asyncio.to_thread(_db_cleanup_old_bodies, retention, 30, cap)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                _debug(f"  [db] periodic cleanup error: {type(e).__name__}: {e}")
                await asyncio.sleep(3600)

    db_cleanup_task = asyncio.create_task(_periodic_db_cleanup())

    async def _db_maintenance_loop():
        """[plan v10 §9.2.8] Dimanche 03h00 local : wal_checkpoint(TRUNCATE)
        + VACUUM (DB cible < 1 Go). Tolérant au busy, jamais fatal.
        Sleep par tranches d'1 h -> annuable proprement à l'arrêt."""

        def _next_run():
            import datetime as _dtm

            now = _dtm.datetime.now()
            days_ahead = (6 - now.weekday()) % 7  # 6 = dimanche
            target = (now + _dtm.timedelta(days=days_ahead)).replace(hour=3, minute=0, second=0, microsecond=0)
            if target <= now:
                target += _dtm.timedelta(weeks=1)
            return target

        while True:
            target = _next_run()
            import datetime as _dtm2

            while True:
                wait = (target - _dtm2.datetime.now()).total_seconds()
                if wait <= 0:
                    break
                await asyncio.sleep(min(3600.0, wait))
            try:
                t0 = time.monotonic()

                def _maint():
                    # [P5 tranche 1] logique déléguée à app/db.weekly_maintain
                    # [plan 30/08 Lot B1] purge auto des lignes > N jours
                    # (database.weekly_purge_days, défaut 90 — 0 = off).
                    # [P2-11] archivage mensuel AVANT purge
                    # (database.archive_after_days, défaut 60 — 0 = off) :
                    # les lignes 60-90 j partent en logs/archive/ au lieu
                    # d'être supprimées.
                    _pd = yaml_get("database", "weekly_purge_days", 90)
                    _ad = yaml_get("database", "archive_after_days", 60)
                    return _app_db.weekly_maintain(
                        _db_conn(), _db_commit_lock, purge_days=_pd, archive_days=_ad, db_path=_db_path
                    )

                size_mo = await asyncio.to_thread(_maint)
                _debug(
                    f"  [db] maintenance hebdo OK en {time.monotonic() - t0:.1f}s "
                    f"(checkpoint+VACUUM, {_db_path} = {size_mo} Mo)"
                )
                # [P0-4] Alerte taille : la base live doit rester < 1 Go
                # (fenêtre récente seule, l'historique part en archive/).
                # Au-delà → `python scripts/archive_db.py --apply` puis
                # `python scripts/purge_logs.py --apply`.
                try:
                    if size_mo and float(size_mo) > 1024:
                        _log(
                            f"  WARN [db] {_db_path} = {float(size_mo):.0f} Mo > 1 Go — "
                            "lancer scripts/archive_db.py --apply"
                        )
                except Exception:
                    pass
            except Exception as e:
                _debug(f"  [db] maintenance hebdo échouée (fail-soft): {type(e).__name__}: {e}")
            await asyncio.sleep(3600)  # re-programme l'année suivante au prochain calcul

    db_maintenance_task = asyncio.create_task(_db_maintenance_loop())

    _debug(
        "  [lifespan] background tasks created (WAL checkpoint, DB flush, key pause cleanup, DB body cleanup, quota "
        "fetcher)"
    )

    # [free-discovery] periodic refresh (±10% jitter, backoff after 3 failures)
    app.state._free_discovery_lock = asyncio.Lock()
    app.state._free_discovery_task = None
    app.state._free_refresh_last_minute: dict[str, float] = {}

    async def _free_discovery_loop():
        # [Phase 3b-1] Le boot n'est plus fait « synchroniquement à l'import » :
        # il est lancé juste au-dessus en tâche de fond
        # (_free_discovery_boot_task). Cette boucle ne planifie que les
        # refreshs suivants.
        while True:
            try:
                interval = int(
                    yaml_get(
                        "free_discovery",
                        "interval",
                        yaml_get(
                            "background",
                            "free_models_refresh_interval",
                            _cfg_settings.FREE_DISCOVERY_INTERVAL,
                        ),
                    )
                    or _cfg_settings.FREE_DISCOVERY_INTERVAL
                )
                if interval < 60:
                    interval = 60
                # jitter ±10%
                jitter = 0.9 + random.random() * 0.2
                failures = int(_cfg_settings._FREE_DISCOVERY_STATE.get("consecutive_failures", 0) or 0)
                if failures >= 3:
                    sleep_s = min(7200, interval * 2) * jitter
                    _debug(f"  [free-discovery] backoff active failures={failures} sleep={sleep_s:.0f}s")
                else:
                    sleep_s = interval * jitter
                # expose next_refresh for observability
                try:
                    import datetime as _dt

                    _cfg_settings._FREE_DISCOVERY_STATE["next_refresh"] = (
                        _dt.datetime.now(_dt.UTC) + _dt.timedelta(seconds=sleep_s)
                    ).isoformat()
                except Exception:
                    pass
                await asyncio.sleep(sleep_s)
                if not _cfg_settings.FREE_DISCOVERY_ENABLED:
                    continue
                # singleflight: one fetch at a time
                async with app.state._free_discovery_lock:
                    added = await asyncio.to_thread(_cfg_settings._ensure_free_models_sync)
                    if added:
                        _debug(f"  [free-discovery] loop added {added} new MODELS")
                    # publish event for SSE/dashboard if available
                    try:
                        from dashboard.events import get_event_manager

                        get_event_manager().publish(
                            "free_models_updated",
                            {
                                "detected": _cfg_settings._FREE_DISCOVERY_STATE.get("detected", []),
                                "source": _cfg_settings._FREE_DISCOVERY_STATE.get("source", "none"),
                            },
                        )
                    except Exception:
                        pass
            except asyncio.CancelledError:
                break
            except Exception as e:
                _debug(f"  [free-discovery] loop error: {type(e).__name__}: {e}")
                await asyncio.sleep(60)

    # [free-probe cache] Restaure les promotions de la sonde live APRÈS
    # l'import (jamais pendant) pour ne pas polluer les tests/imports.
    try:
        _cfg_settings.load_probed_free_models()
    except Exception as e:
        _debug(f"  [lifespan] probed free cache load failed: {e}")
    if _cfg_settings.FREE_DISCOVERY_ENABLED:
        # [Phase 3b-1] 1er fetch free-discovery : plus au niveau module de
        # config.settings (il lançait un fetch HTTP + `import httpx` pendant la
        # fenêtre import → listen) mais ici, en tâche de fond post-yield.
        app.state._free_discovery_boot_task = asyncio.create_task(
            asyncio.to_thread(_cfg_settings.ensure_free_models_on_boot)
        )
        app.state._free_discovery_task = asyncio.create_task(_free_discovery_loop())
        _debug("  [lifespan] free-discovery loop started")

    # [live-models] Relevé du catalogue réel : ajoute les nouveaux modèles,
    # retire les dépréciés/absents et met à jour les niveaux d'effort. Le boot
    # est fire-and-forget ; la boucle ne planifie que les cycles suivants.
    if _cfg_settings.LIVE_MODELS_ENABLED:
        app.state._live_models_lock = asyncio.Lock()
        app.state._live_models_boot_task = asyncio.create_task(_live_models_refresh_once())
        app.state._live_models_task = asyncio.create_task(_live_models_loop())
        _debug("  [lifespan] live-models loop started")

    # [V8.2] Canary : vérifie périodiquement que la jambe répond vraiment.
    # Désactivable par `canary.enabled: false` (aucune sonde, aucun quota).
    if yaml_get("canary", "enabled", True):
        app.state._canary_loop_task = asyncio.create_task(_free_canary_loop())
        _debug("  [lifespan] canary loop started")

    # [max-points 2026-11-24] Prouve les buckets des endpoints managés
    # silencieux : sans preuve ledger du jour, un endpoint est exclu de la
    # sélection et ne peut jamais se prouver lui-même. La boucle sonde les
    # `unproven` (une fois par endpoint et par jour UTC) pour maximiser les
    # points utilisables, sans désactiver ni supprimer aucun endpoint.
    if yaml_get("ip_rotation", "ip_quota.idle_probe_enabled", True):
        app.state._free_idle_probe_task = asyncio.create_task(_free_idle_probe_loop())
        _debug("  [lifespan] free idle-probe loop started")

    # [connexion 2026-12-13] Une preuve client par tunnel, au moment où il se
    # connecte : le badge « utilisable » ne dépend plus d'un trafic continu ni
    # d'une expiration à 3 min. Aucun re-sondage tant que l'identité du tunnel
    # (IP + démarrage + epoch) ne change pas.
    if yaml_get("ip_rotation", "ip_quota.connection_probe_enabled", True):
        app.state._free_connection_probe_task = asyncio.create_task(
            _free_connection_probe_loop()
        )
        _debug("  [lifespan] free connection-probe loop started")

    # [2026-10-25] Préchauffage TLS : le pool évince une session après 10 min
    # d'inactivité (TTL 600 s) ; la requête suivante repayait ~600 ms de
    # handshake TCP+TLS à travers le tunnel. Un GET minuscule (robots.txt,
    # AUCUN quota d'inférence) garde la connexion chaude.
    if yaml_get("free_prewarm", "enabled", True):
        app.state._free_prewarm_task = asyncio.create_task(_free_prewarm_loop())
        _debug("  [lifespan] free prewarm loop started")

    # [roadmap] Persistance périodique des compteurs quota : sans ce flush,
    # un crash entre deux rotations perdait jusqu'à des dizaines de requêtes
    # (constaté : fichier 1–3 vs live 47–49).
    async def _pool_persist_loop() -> None:
        while True:
            try:
                await asyncio.sleep(30.0)
                _p = getattr(shared_state, "free_ip_pool", None)
                if _p is not None:
                    await asyncio.to_thread(_p.save_pool_state, False)
            except asyncio.CancelledError:
                raise
            except Exception as _e:
                _debug(f"  [free-ip] pool persist loop error: {_e}")
                await asyncio.sleep(10.0)

    app.state._pool_persist_task = asyncio.create_task(_pool_persist_loop())
    # [013-egress-catalog] Catalogue provider-agnostique : découverte publique,
    # WARP et NordVPN, puis alimentation du pool par les seules options `usable`.
    # Le scheduler est fail-soft et ne vit jamais dans le chemin de requête.
    try:
        import shared_state as _ss_pool
        from free.egress_runtime import build_runtime

        _catalog_runtime = build_runtime(
            _cfg_settings.load_yaml_config() or {},
            nordvpn_stations=_catalog_station_rows,
            warp_probe=_catalog_warp_probe,
            nordvpn_probe=_catalog_nordvpn_probe,
            pool_getter=lambda: getattr(_ss_pool, "free_ip_pool", None),
        )
        if _catalog_runtime is not None:
            import shared_state as _ss_catalog

            _ss_catalog.egress_catalog_runtime = _catalog_runtime
            app.state.egress_catalog = _catalog_runtime
            await _catalog_runtime.start()
            _debug("  [egress-catalog] scheduler started")
    except Exception as _e_catalog:
        _debug(f"  [egress-catalog] démarrage impossible: {type(_e_catalog).__name__}: {_e_catalog}")
    # [qualifiers 2026-11-11] Qualifieurs dédiés (stations 7-10) pilotés par
    # le dashboard. Le manager démarre même désactivé : le POST GUI peut
    # l'activer sans redémarrer le proxy. Fail-soft : une erreur Docker ne
    # doit jamais empêcher le boot.
    try:
        import shared_state as _ss_qualifiers
        from free.qualification.qualifiers import (
            QualifierManager,
            qualifier_config_from_settings,
        )

        _qualifier_cfg = qualifier_config_from_settings()
        _qualifier_manager = QualifierManager(
            BASE_DIR,
            config=_qualifier_cfg,
            config_getter=lambda: _cfg_settings.load_yaml_config() or {},
        )
        _ss_qualifiers.qualifier_manager = _qualifier_manager
        app.state.qualifier_manager = _qualifier_manager
        await _qualifier_manager.start()
        _debug(
            "  [qualifiers] manager ready "
            f"({_qualifier_cfg.active_count} active slot(s), "
            f"enabled={_qualifier_cfg.enabled})"
        )
    except Exception as _e_qual:
        _debug(
            f"  [qualifiers] démarrage impossible: "
            f"{type(_e_qual).__name__}: {_e_qual}"
        )
    try:
        app.state._station_probe_task = asyncio.create_task(_station_quality_probe_loop())
        _debug("  [lifespan] station quality probe loop started (hot-toggle)")
    except Exception:
        pass
    try:
        app.state._station_egress_probe_task = asyncio.create_task(_station_egress_probe_loop())
        _debug("  [lifespan] station egress probe loop started")
    except Exception:
        pass
    try:
        app.state._free_ledger_reconcile_task = asyncio.create_task(
            _free_ledger_reconcile_loop()
        )
        _debug("  [lifespan] free ledger reconcile loop started")
    except Exception:
        pass

    # Ultra-fast DB writer (single writer, batch 32)
    # [fix hot-restart] ``asyncio.Queue`` se lie à la boucle courante au
    # premier get/put. Un hot-restart (ServerManager.restart) réutilise les
    # globales du module avec une NOUVELLE boucle : l'ancienne queue restait
    # liée à la boucle morte → « Queue is bound to a different event loop »
    # en boucle (6 878 occurrences le 22/10) et écritures DB perdues. On
    # recrée la queue à chaque lifespan, avant de relancer le writer.
    _db_queue = asyncio.Queue(maxsize=10000)
    rt.set("_db_queue", _db_queue)
    _db_writer.reset_queue_bytes()
    # [025 T026] La connexion sqlite n'est plus ouverte à l'import : on
    # matérialise le schéma ici, avant la tâche de migration en fond.
    _db_conn()
    _db_writer_task = asyncio.create_task(_db_writer_loop())
    rt.set("_db_writer_task", _db_writer_task)
    _debug("  [lifespan] DB writer loop started (queue batch 32, 50ms)")

    # Phase 2 chantier boot : migrations ALTER + index + canary COUNT(*) en
    # fond post-ready — jamais sur le chemin import → listen (DB ~6 Go).
    app.state._db_migrate_task = asyncio.create_task(_db_migrate_bg())
    _debug("  [lifespan] DB migrate+canary task started (bg)")

    # [Phase 8 plan boot] Agrégat quotidien des tokens : backfill UNE fois si
    # la table token_counters_daily n'est pas encore remplie (c'est le seul
    # gros GROUP BY, et il ne tourne qu'ici, en fond, jamais au boot).
    app.state._token_backfill_task = asyncio.create_task(_token_counters_backfill_bg())
    _debug("  [lifespan] token counters backfill task started (bg)")

    log_boot_phase("lifespan pre-yield done — about to listen")
    app.state._boot_ready = True
    app.state._boot_degraded = {}
    yield
    app.state._boot_ready = False

    _debug("  [lifespan] app shutting down")
    # [013-egress-catalog] Arrêt propre : single-flight annulé, store fermé.
    try:
        import shared_state as _ss_cat_shutdown

        _cat_shutdown = getattr(_ss_cat_shutdown, "egress_catalog_runtime", None)
        if _cat_shutdown is not None:
            await _cat_shutdown.close()
            _ss_cat_shutdown.egress_catalog_runtime = None
    except Exception as _e_cat_shutdown:
        _debug(f"  [egress-catalog] arrêt: {type(_e_cat_shutdown).__name__}: {_e_cat_shutdown}")
    # [qualifiers 2026-11-11] Arrêt des slots et des conteneurs 7-10 : libère
    # les sessions NordVPN avant le shutdown du pool.
    try:
        import shared_state as _ss_qual_stop

        _qm_stop = getattr(_ss_qual_stop, "qualifier_manager", None)
        if _qm_stop is not None:
            await _qm_stop.stop()
            _ss_qual_stop.qualifier_manager = None
    except Exception as _e_qual_stop:
        _debug(
            f"  [qualifiers] arrêt: {type(_e_qual_stop).__name__}: "
            f"{_e_qual_stop}"
        )
    # [roadmap] flush final du quota avant de tuer les tâches.
    try:
        _p_shutdown = getattr(shared_state, "free_ip_pool", None)
        if _p_shutdown is not None:
            await asyncio.to_thread(_p_shutdown.save_pool_state, True)
            # [audit watchdog 2026-10-30] Arrêt des workers de rotation avant
            # les managers : plus de rotation qui recrée un conteneur pendant
            # le shutdown.
            _close = getattr(_p_shutdown, "close", None)
            if callable(_close):
                await _close()
    except Exception:
        pass
    # Drain DB queue via writer before flush
    if _db_writer_task:
        _db_writer_task.cancel()
        try:
            await _db_writer_task
        except asyncio.CancelledError:
            pass
        _debug("  [lifespan] DB writer drained")
    # Flush any remaining (fallback path)
    await asyncio.to_thread(_db_flush)
    _debug("  [lifespan] final DB flush done")

    # Cancel background tasks (Phase 1 : warmup + loops — borné, pas de
    # "task destroyed pending").
    for _bg_attr in (
        "_balance_task",
        "_docker_task",
        "_watcher_task",
        "_db_migrate_task",
        "_pool_persist_task",
        "_station_probe_task",
    ):
        _bg = getattr(app.state, _bg_attr, None)
        if _bg is not None:
            _bg.cancel()
            try:
                # [audit watchdog 2026-10-30] Pas de shield au shutdown : au
                # timeout, la tâche doit vraiment être annulée, pas continuer
                # à démarrer/reconciler des stations après le lifespan.
                await asyncio.wait_for(_bg, timeout=5.0)
            except (asyncio.CancelledError, TimeoutError):
                pass
            except Exception:
                pass
    for _ss_attr in ("reconcile_task", "boot_fanout_task"):
        _bg = getattr(shared_state, _ss_attr, None)
        if _bg is not None:
            _bg.cancel()
            try:
                await asyncio.wait_for(_bg, timeout=5.0)
            except (asyncio.CancelledError, TimeoutError):
                pass
            except Exception:
                pass
    checkpoint_task.cancel()
    db_flush_task.cancel()
    key_pause_cleanup_task.cancel()
    cooldown_sweep_task.cancel()
    config_watch_task.cancel()
    db_cleanup_task.cancel()
    try:
        await checkpoint_task
    except asyncio.CancelledError:
        pass
    try:
        await db_flush_task
    except asyncio.CancelledError:
        pass
    try:
        await key_pause_cleanup_task
    except asyncio.CancelledError:
        pass
    try:
        await cooldown_sweep_task
    except asyncio.CancelledError:
        pass
    # [plan v10 §14.3.17] cancel() sans await = "task destroyed pending" +
    # commit en vol perdu à l'arrêt.
    try:
        await db_cleanup_task
    except asyncio.CancelledError:
        pass
    # [v10 §9.2.8] la tâche de maintenance hebdo aussi (checkpoint+VACUUM)
    try:
        await db_maintenance_task
    except asyncio.CancelledError:
        pass
    _debug("  [lifespan] background tasks cancelled")

    # Stop the docker event watcher (kills the docker events subprocess)
    watcher = getattr(shared_state, "docker_event_watcher", None)
    if watcher is not None:
        try:
            await watcher.stop()
        except Exception as e:
            _debug(f"  [lifespan] docker event watcher stop failed: {e}")
        shared_state.docker_event_watcher = None

    task = getattr(app.state, "_quota_task", None)
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        _debug("  [lifespan] quota fetcher task cancelled")
    lm_task = getattr(app.state, "_live_models_task", None)
    if lm_task:
        lm_task.cancel()
        try:
            await lm_task
        except asyncio.CancelledError:
            pass
        _debug("  [lifespan] live-models task cancelled")
    lm_boot = getattr(app.state, "_live_models_boot_task", None)
    if lm_boot:
        lm_boot.cancel()
        try:
            await lm_boot
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
    fd_task = getattr(app.state, "_free_discovery_task", None)
    if fd_task:
        fd_task.cancel()
        try:
            await fd_task
        except asyncio.CancelledError:
            pass
        _debug("  [lifespan] free-discovery task cancelled")
    _local_client = _client
    if _local_client is not None:
        try:
            await _local_client.aclose()
        except Exception:
            pass
    _debug("  [lifespan] HTTP client closed")
    try:
        await _close_curl_pool()
        _debug("  [lifespan] curl pool closed")
    except Exception as e:
        _debug(f"  [lifespan] curl pool close failed: {e}")
    # Save VPN state (containers stay up — compose-managed). Registry
    # loop: stop() is state-only (never downscales) — reversed order so
    # station 1's state is saved last like before.
    for _m in reversed(getattr(shared_state, "vpn_managers", None) or []):
        if _m is not None:
            await _m.stop()
    _debug(f"  [lifespan] VPN state saved ({len(shared_state.vpn_managers)} stations)")
    # Close quota fetcher shared client
    from dashboard.quota import _http_client as _quota_client

    if _quota_client and not _quota_client.is_closed:
        await _quota_client.aclose()
        _debug("  [lifespan] quota fetcher HTTP client closed")
