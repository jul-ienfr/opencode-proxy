"""[025 T028] Initialisation et propriétés de VPNManager.

__init__ (état, configuration, files d'attente), propriétés publiques (enabled, proxy_mode, status, identités, URLs
proxy, fichier compose) et garde keep-usable.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from vpn._mixin_base import VpnMixinBase

if TYPE_CHECKING:
    import asyncio as _asyncio

    from shared_rotation import SharedRotationState
    from station_repair import RepairPolicy as _RepairPolicy
    from station_repair import RepairState as _RepairState


import contextlib

from vpn._runtime import get_runtime


class VpnCoreMixin(VpnMixinBase):
    """Initialisation et propriétés de VPNManager"""

    def __init__(self, cfg: dict, station: int = 1, shared=None):
        """Build a VPN station manager.

        ``station`` selects per-station config keys (suffix ``_N`` for
        station N: ``docker_container_N``, ``vpn_proxy_port_N``,
        ``socks5_proxy_port_N``, ``compose_service_N``, ``state_file_N``) —
        the N-station setup runs N gluetun containers in parallel and each
        station has its own ports/container/state file. Station 1 keeps the
        legacy key names, so ``VPNManager(IP_ROTATION)`` is unchanged.

        ``shared`` is the cross-station SharedRotationState (IP registry +
        global identity cursor). When absent (or None) every cross-station
        concern degrades to per-station local behavior — exact backward
        compatibility.
        """
        rt = get_runtime()
        BackoffTimer = rt.BackoffTimer
        CircuitBreaker = rt.CircuitBreaker
        ROOT = rt.ROOT
        RepairPolicy = rt.RepairPolicy
        RepairState = rt.RepairState
        VPNState = rt.VPNState
        __file__ = rt.__file__
        _build_identity_pool = rt._build_identity_pool
        _clamp_cfg_number = rt._clamp_cfg_number
        _normalize_identity_profiles = rt._normalize_identity_profiles
        _stack_from_env_file = rt._stack_from_env_file
        asyncio = rt.asyncio
        configure_docker_autostart = rt.configure_docker_autostart
        logger = rt.logger
        logging = rt.logging
        os = rt.os
        sys = rt.sys
        time = rt.time
        self._shared: SharedRotationState | None = shared
        # [plan v10 §4 Lot 6] overrides PER-STATION : `ip_rotation.per_station`
        # = {«2»: {quota_per_ip: 500, country_offset: 3}} — fusionné PAR-DESSUS
        # la base pour CETTE instance uniquement (copie, jamais la référence
        # live partagée). Hot-reload : update_config ré-applique le merge.
        _per = cfg.get("per_station") if isinstance(cfg.get("per_station"), dict) else None
        _ovr = None
        if _per:
            _ovr = _per.get(str(station)) or _per.get(station)
        if isinstance(_ovr, dict) and _ovr:
            # [audit-2026-10-24 Phase4] merge DEEP (était shallow {**cfg,**_ovr}
            # qui écrasait les imbriqués free_parallel/latency_rotation).
            try:
                import copy as _cpy

                _merged = _cpy.deepcopy(cfg)
                for _k, _v in _ovr.items():
                    if isinstance(_v, dict) and isinstance(_merged.get(_k), dict):
                        _merged[_k] = {**_merged[_k], **_v}
                    else:
                        _merged[_k] = _v
                cfg = _merged
            except Exception:
                cfg = {**cfg, **_ovr}
            logging.getLogger("vpn_manager").info(
                "[vpn] per_station overrides appliqués st%s: %s", station, sorted(_ovr)
            )
        self._config = cfg
        self._station = station
        # Slot tagué par FreeIPPool._launch_rotation (contrainte géo de la
        # rotation de fond) et levé dans son finally — déclaré ici pour que
        # mypy voie l'attribut (getattr-défensif conservé : None = pas de pin).
        self._geo_forced_pool: set | None = None
        self._mode = "docker"  # sole mode: compose-managed gluetun (free_ip_pool compat)

        self._enabled = cfg.get("enabled", False)
        self._proxy_mode = cfg.get("proxy_mode", "vpn")  # vpn | socks5 | direct
        self._quota_per_ip = cfg.get("quota_per_ip", 300)
        self._switch_delay = cfg.get("switch_delay", 5)
        # [plan 18/08 §1] N-station suffix: station 1 keeps the legacy key
        # names, stations 2+ read ``_N``-suffixed keys with derived defaults
        # (opencode-vpn-{N} / vpn-gluetun-{N} / socks5 1079+N / http 8887+N).
        # Stations 1 and 2 behave exactly as before.
        suffix = "" if station <= 1 else f"_{station}"
        self._docker_container = cfg.get(
            f"docker_container{suffix}",
            f"opencode-vpn-{station}" if station > 1 else "opencode-vpn",
        )
        self._docker_compose_file = cfg.get("docker_compose_file", "docker-compose.yml")
        # The compose SERVICE name (not container name) used in `docker
        # compose -f … up -d <service>` / `pull <service>` invocations.
        self._compose_service = cfg.get(
            f"compose_service{suffix}", f"vpn-gluetun-{station}" if station > 1 else "vpn-gluetun"
        )
        # Per-station state file (station N must not clobber another
        # station's IP history/circuit breaker, and vice versa).
        self._state_file = cfg.get(
            f"state_file{suffix}",
            os.path.join(ROOT, "logs", f"vpn_state{station}.json" if station > 1 else "vpn_state.json"),
        )
        self._proxy_port = cfg.get(f"vpn_proxy_port{suffix}", 8887 + station if station > 1 else 8888)
        self._socks5_port = cfg.get(f"socks5_proxy_port{suffix}", 1079 + station if station > 1 else 1080)
        self._auth_file = cfg.get("credentials_file", os.path.join(ROOT, "vpn_configs", "credentials.txt"))
        self._server_countries = cfg.get("server_countries", "Germany")
        self._server_provider = cfg.get("server_provider", "nordvpn")  # gluetun update -providers
        self._ip_check_url = cfg.get("ip_check_url", "https://api.ipify.org")
        # IP-check fallback chain ([plan] C): ordered endpoints probed through
        # the SAME SOCKS5 tunnel with a sticky index (the endpoint that works
        # is kept until its first failure). Legacy direct mutations of
        # _ip_check_url (tests) stay honored — _probe_urls() falls back to
        # [self._ip_check_url, defaults] when ip_check_urls is absent.
        _urls = cfg.get("ip_check_urls")
        self._ip_check_urls = [str(u).strip() for u in _urls if str(u).strip()] if isinstance(_urls, list) else []
        self._ip_check_idx = 0
        # [multi-source 2026-10-24] rotation de la PRIORITÉ des sources
        # d'IP (control / socks / http) à chaque appel : une source en
        # panne ne pénalise qu'un appel sur trois au lieu de bloquer
        # systématiquement la confirmation d'IP (stations IP-less ->
        # 503 empty-SSE -> rotations -> storm AUTH NordVPN).
        self._ip_method_idx = 0
        # gluetun control server (docker exec; the key lives in the CONTAINER
        # env as VPN_CONTROL_API_KEY — never in process args, never logged).
        # Country rotation pins the country via PUT /v1/vpn/settings; both
        # default OFF so existing configs/tests keep the legacy random-pool
        # path ([plan] A).
        # [audit 2026-10-30] The secret must not live in tracked config.yaml.
        # config.yaml may still carry it for backward compatibility, but the
        # supported source is the process env (compose env_file
        # credentials.env); the container reads its own copy for auth.
        self._control_api_key = str(cfg.get("control_api_key") or "").strip()
        # Host-side enable gate [incident 17/08]: config.yaml ships
        # control_api_key: '' — the real key lives in credentials.env,
        # expanded INSIDE the container only. `control_enabled` tells the
        # HOST the control server is deployed; the gate is a BOOL, never
        # the secret. Defaults to the key being set (backward-compatible).
        self._control_enabled = bool(cfg.get("control_enabled", bool(self._control_api_key)))
        self._country_rotation = bool(cfg.get("country_rotation", False))
        self._country_offset = max(0, int(cfg.get("country_offset", 0) or 0))
        # [plan v10 v6 §3.4] écart structurel par station (0 = legacy)
        self._country_offset_stride = max(0, int(cfg.get("country_offset_stride", 0) or 0))
        # [PC-11 — audit routabilité 2026-09-08] périmètre d'egress (F4) :
        # refuser tout pin hors server_countries sauf opt-out explicite.
        self._egress_allow_any_country = bool(cfg.get("egress_allow_any_country", False))
        self._current_country: str | None = None  # pinned country (control server)
        self._country_pinned_at: float | None = None
        # local cursor fallback (no shared state) — décalé par offset effectif
        self._country_index = (self._country_offset + self._country_offset_stride * (self._station - 1)) % 1000000
        # [PC-11] partage explicite quand N > len(pays) (O1 : observable).
        with contextlib.suppress(Exception):
            _assigned = self._assigned_country()
            _n_countries = len(self._countries_list())
            if _assigned and _n_countries and int(getattr(self, "_station", 1) or 1) > _n_countries:
                logger.info(
                    "[countries] s%s→%s (partagé : %d pays au périmètre)",
                    self._station,
                    _assigned,
                    _n_countries,
                )
        # [plan 18/08] Hostname blacklist (LIVE AUTH_FAILED, TTL 24 h) —
        # consumed ONLY by the fast-pin path (Phase 1c); free_ip_pool never
        # sees it. Wall-clock epoch timestamps so the TTL survives restarts.
        self._failed_hosts: dict[str, dict] = {}
        # [plan 18/08 §2d/3c] VPN stack: "auto" | "wireguard" | "openvpn".
        # auto starts on WireGuard when the NordLynx key is present (the
        # most reliable stack — OpenVPN AUTH_FAILED cannot exist on WG) and
        # falls back to OpenVPN when the WG tunnel loses egress; returns to
        # the preferred WG stack after the prudent thresholds (Phase 3).
        self._stack = str(cfg.get("vpn_stack", "auto")).strip().lower()
        if self._stack not in ("auto", "wireguard", "openvpn"):
            self._stack = "auto"
        # Choix manuel PAR STATION (endpoint /api/vpn/station/{sid}/stack) :
        # persisté et restauré même quand config.yaml dit auto. Distinct des
        # anciens états sans drapeau (ignorés pour ne pas ressusciter un
        # réglage obsolète).
        self._stack_manual = False
        # Key file lives NEXT TO the compose file (vpn_configs/ is gitignored
        # as a whole; the key never enters config.yaml, .env or state).
        self._wg_key_file = os.path.join(os.path.dirname(self._compose_file_path()), "vpn_configs", "wireguard.env")
        if self._stack == "wireguard":
            self._stack_effective: str | None = "wireguard"
        elif self._stack == "openvpn":
            self._stack_effective = "openvpn"
        else:  # auto
            # [drift-fix 25/08] En auto, la stack effective au boot suit le
            # .env PERSISTÉ par station — la MÊME source que
            # reconcile_orphan_containers ([plan v10 §14.1.1]). L'ancienne
            # heuristique « clé WG présente ⇒ WG » faisait que chaque
            # redémarrage du proxy réimposait WireGuard via l'env explicite
            # des chemins de recovery (_compose_env), écrasant une flotte
            # OpenVPN saine : c'est LE moteur du bug « stations 2-3/4 »
            # persistant quand le chemin WG du fournisseur est muet.
            # La clé ne décide plus que de la PERMISSION d'un retour WG
            # ultérieur — retour désormais validé par le canari egress.
            try:
                _boot_env = os.path.join(os.path.dirname(self._compose_file_path()), ".env")
                self._stack_effective = _stack_from_env_file(_boot_env, self._station)
            except Exception:
                self._stack_effective = None
            if self._stack_effective is None:
                self._stack_effective = "wireguard" if os.path.exists(self._wg_key_file) else "openvpn"
        # OpenVPN protocol fallback (udp/tcp) — gluetun OPENVPN_PROTOCOL, defaults udp.
        # WG is always UDP 51820, OV can be udp 1194 or tcp 443/8443. The protocol
        # is the remote-port dimension for the OV stack; all OV stations share it
        # (global .env OPENVPN_PROTOCOL) and the watchdog cycles udp->tcp when
        # OV UDP is dead (firewall that filters UDP but passes TCP 443).
        _proto = str(cfg.get("ovpn_protocol", cfg.get("openvpn_protocol", "udp"))).lower()
        if _proto not in ("udp", "tcp"):
            _proto = "udp"
        self._ovpn_protocol = _proto  # selected
        self._ovpn_protocol_effective = _proto if self._stack_effective == "openvpn" else "udp"
        _port_cfg = str(
            cfg.get("ovpn_endpoint_port", cfg.get("endpoint_port", "1194" if _proto == "udp" else "443"))
        ).strip()
        if not _port_cfg:
            _port_int = 1194 if _proto == "udp" else 443
        else:
            try:
                _port_int = int(_port_cfg)
                if _port_int not in (1194, 443):
                    _port_int = 1194 if _proto == "udp" else 443
            except Exception:
                _port_int = 1194 if _proto == "udp" else 443
        self._ovpn_endpoint_port = str(_port_int)
        self._ovpn_endpoint_port_effective = (
            str(_port_int) if self._stack_effective == "openvpn" else ("1194" if _proto == "udp" else "443")
        )
        # [plan 18/08 §1d/§E2] Shared dead-tunnel counter (WG AND OpenVPN):
        # the light egress probe below is the single authority for egress_dead
        # on both stacks — the old "stack not WG: counter is meaningless" reset
        # is gone, so detection without traffic works in OV too.
        self._egress_failures = 0
        # [plan 18/08 §C] a rotation that died probing a REAL public IP
        # means the tunnel itself is dead — armed once the rotation gives
        # up so the egress watchdog repairs on the next tick (~1 s wake).
        # Never set by "IP unchanged"/"recently used" (the tunnel answers
        # there — the rotation just lost the lottery).
        self._rotation_probe_dead = False
        self._auto_wg_egress_ticks = max(1, int(cfg.get("auto_wg_egress_ticks", 3)))
        # [canari WG 25/08] Preuve d'egress AVANT tout retour en WireGuard :
        # le fournisseur peut black-holer WG en silence (handshake local OK,
        # zéro trafic — DNS interne mort), et le retour automatique « OV sain
        # → WG préféré » se faisait À L'AVEUGLE après auto_ov_return_min → la
        # flotte flappait indéfiniment tant que le chemin WG était cassé.
        # Le canari (compose vpn-wg-test, SOCKS5 loopback 1090) valide le
        # chemin WG RÉEL ; verdict TTL-caché pour ne pas marteler docker.
        self._wg_canary_state: dict = {"ok": None, "at": None}
        # [Bug #3] Canary TTL asymétrique — PASS_TTL (600s) quand le verdict
        # est OK (WG vivant, pas de marteau), FAIL_TTL (90s) quand FAIL
        # (re-test rapide après échec transitoire). Zero-regression :
        # config.yaml non migré → défauts identiques à l'ancien 600s uniforme.
        self._WG_CANARY_FAIL_TTL_S = int(cfg.get("wg_canary_fail_ttl_s", 90))
        self._WG_CANARY_PASS_TTL_S = int(cfg.get("wg_canary_pass_ttl_s", 600))
        _cc = cfg.get("wg_canary_countries", "Switzerland")
        self._WG_CANARY_COUNTRIES = [c.strip() for c in str(_cc).split(",") if c.strip()]
        self._WG_CANARY_ENABLED = bool(cfg.get("wg_canary_enabled", True))
        # [plan 30/08 — constante → config] cadence des sondes de boot du
        # canari : instance attr qui surclasse la constante de classe
        # (fallback 4.0 s pour les tests qui court-circuitent __init__).
        self._WG_CANARY_POLL_INTERVAL_S = _clamp_cfg_number(cfg, "wg_canary_poll_interval_s", 4.0, 0.5, 60.0)
        # [plan 20/08] Gluetun healthcheck-restart churn: a marginal WG
        # tunnel makes gluetun's INTERNAL healthcheck restart the VPN every
        # ~12 s — invisible to the SOCKS5 probe (it samples the live
        # windows). _check_restart_churn counts the restart marker in the
        # container logs over a sliding window; above the threshold the
        # egress watchdog arms and the existing recovery chain plays
        # (fresh country/IP → restart → flip).
        self._restart_churn_threshold = max(1, int(cfg.get("restart_churn_threshold", 4)))
        self._restart_churn_window_min = max(2, int(cfg.get("restart_churn_window_min", 10)))
        # [churn→OV toggle 25/08] Repli OpenVPN quand le tunnel WG est en
        # boucle healthcheck-restart (serveur NordLynx muet). Désactivable :
        # certains comptent sur le WG exclusif et préfèrent laisser gluetun
        # cycler ses serveurs plutôt que basculer en OV.
        self._wg_churn_fallback = bool(cfg.get("wg_churn_fallback", True))
        self._wg_return_enabled = bool(cfg.get("wg_return_enabled", True))
        # Armed cadence: while failures are pending the watchdog probes every
        # _egress_failure_tick_interval seconds (light probe only — the docker
        # CLI refresh would blow past the cadence). ip_probe_budget bounds the
        # probe's SOCKS5 CONNECT (an httpx timeout does not, am.10).
        self._egress_failure_tick_interval = max(0.5, float(cfg.get("egress_failure_tick_interval", 2.0)))
        self._ip_probe_budget = max(1.0, float(cfg.get("ip_probe_budget", 8.0)))
        # [PR2 cascade] Per-server technology cascade: WG → OV UDP → OV TCP
        # (3 attempts <120s — 2 recreates ~30s each + detection, P2.2). OFF by
        # default (parity with NordVPN official client which does fail-fast).
        # ON = our innovation: applicative-layer cascade inside a single
        # gluetun container (1 tech at a time).
        self._cascade_enabled = bool(cfg.get("cascade_enabled", False))
        # Sequence of (stack, protocol) to try per-server when WG fails.
        # Each step recreates the container with the target tech/proto.
        self._cascade_sequence: list[tuple[str, str | None]] = [
            ("openvpn", "udp"),
            ("openvpn", "tcp"),
        ]
        self._cascade_step: int = 0  # 0-based index into _cascade_sequence
        self._cascade_started_at: float | None = None  # monotonic when cascade began
        # [plan 30/08 — constante → config] hard cap per-server cascade
        # (2 recreates ~30s each + detection). Clé cascade_max_duration_s,
        # défaut 120 s (= comportement historique), bornes 30–600.
        self._cascade_max_duration: float = _clamp_cfg_number(cfg, "cascade_max_duration_s", 120.0, 30.0, 600.0)
        self._cascade_pending_proto: str | None = None  # structured proto for watchdog intercept (no reason parsing)
        # [cascade intra-OV 05/09] AUTH_FAILED localisé OV → proto opposé avant WG.
        # Contexte : la cascade WG→OV ne démarre que sur flip WG→OV ; une station
        # déjà en OV ne cascadiait jamais UDP↔TCP sur AUTH_FAILED (tentative WG
        # directe, souvent ANNULÉE au canary, ou maintien OV collant).
        # Cooldown local anti ping-pong UDP→TCP→UDP (clé ov_auth_cascade_cooldown_min,
        # défaut 30 min = même ordre que le cooldown flip ANNULÉ), bornes 5–120.
        # [05/09 soir] KILL-SWITCH : ov_auth_cascade_enabled défaut FALSE.
        # Retour d'expérience : pendant un blocage COMPTE (rate-limit NordVPN),
        # chaque flip proto = 1 recreate compose = N tentatives AUTH fraîches
        # HORS budgets rotation (storm/max-h) → alimente le ban au lieu de le
        # laisser retomber. N'activer que hors panne compte avérée.
        self._ov_auth_cascade_enabled: bool = bool(cfg.get("ov_auth_cascade_enabled", False))
        self._ov_auth_cascade_cooldown_s: float = (
            _clamp_cfg_number(cfg, "ov_auth_cascade_cooldown_min", 30.0, 5.0, 120.0) * 60.0
        )
        self._ov_auth_last_proto_flip_at: float | None = None  # monotonic, in-memory (pas persisté)
        self._ov_auth_last_proto: str | None = None  # dernier proto cible proposé (observabilité)
        # [least-loaded] Pin to the LOWEST-LOAD NordVPN servers in the chosen
        # country instead of letting gluetun pick arbitrarily (which tends to
        # land on the same few overloaded servers). Fetches live server load
        # from NordVPN's recommendations API and pins the top-K by `load`.
        # Best-effort: any failure degrades to plain country-only pinning.
        _ll_env = os.getenv("VPN_LEAST_LOADED")
        if _ll_env:
            self._least_loaded_enabled = _ll_env.strip().lower() in ("1", "true", "yes", "on", "y")
        else:
            self._least_loaded_enabled = bool(cfg.get("least_loaded_enabled", True))
        self._least_loaded_topk = int(str(os.getenv("VPN_LEAST_LOADED_TOPK", cfg.get("least_loaded_topk", 5))))
        self._least_loaded_cache_s = int(
            str(os.getenv("VPN_LEAST_LOADED_CACHE_S", cfg.get("least_loaded_cache_s", 300)))
        )
        self._server_cooldown_s = int(str(os.getenv("VPN_SERVER_COOLDOWN_S", cfg.get("server_cooldown_s", 1800))))
        # [phase 1] Qui choisit les serveurs : "proxy" (nous — short-list
        # least-loaded imposée via PUT hostnames) ou "gluetun" (délégué —
        # pays seul, gluetun choisit le serveur). GUI + hot-reload.
        # Invalide → "proxy" + warning (jamais de délégation silencieuse).
        _spm = str(cfg.get("server_pick_mode", "proxy") or "proxy").strip().lower()
        if _spm not in ("proxy", "gluetun"):
            logger.warning("[vpn-config] server_pick_mode=%r invalide — repli sur 'proxy'", _spm)
            _spm = "proxy"
        self._server_pick_mode = _spm
        self._nord_loads_cache: tuple[float, dict] | None = (
            None  # (fetched_at, {(tech,country): [(hostname, load), ...]})
        )
        self._nord_loads_cache_tech: str | None = None  # tech of cached loads
        # IP d'entrée NordVPN → hostname : les logs WireGuard ne montrent que
        # l'IP de peering, jamais le hostname. Rempli par _fetch_nord_loads.
        self._nord_ip_hosts: dict[str, str] = {}
        self._nord_ip_map_at: float = 0.0
        self._nord_country_ids: dict[str, int] | None = None  # {country_name: numeric id}
        # [plan 18/08 §B] Control-pin budget: how long a rotation pin may
        # poll "running" (timeout) + how long it then waits for a REAL IP
        # through the tunnel (catch-up, a "running but unreachable" guard —
        # the 445 s stall class). Defaults keep the legacy 60 s no-catchup
        # behavior; config.yaml ships 20/25 (45 s wall, am.12). The
        # fast-recover path threads its own tighter 15/15 explicitly (am.3)
        # — these attrs only feed normal rotation pins.
        self._control_pin_timeout = max(5.0, float(cfg.get("control_pin_timeout", 60.0)))
        self._control_pin_catchup = max(0.0, float(cfg.get("control_pin_catchup", 0.0)))
        # [plan 18/08 §A/am.14] Per-round recovery bound in _finalize_ip:
        # the 445 s incident stall accumulated over 3 rounds ×
        # _wait_healthy(120) + docker legs. 45 s per round caps the worst
        # finalize path at ~150-180 s without starving a slow-but-real
        # reconnect (8-15 s). Hardcoded on purpose — rotation_max_duration
        # (global wall) is the single tunable rotation knob.
        self._rotation_recovery_timeout = 45.0
        # [plan 18/08 §D] Global wall for a whole rotation (config
        # rotation_max_duration, default 240 s): _connect_next_impl burns
        # at most this before giving up — the dead-tunnel incident ran
        # 10-13 min (unbounded 3 × pin/restart + probes). Per-attempt
        # floor of 1 s keeps a near-deadline essay from being starved
        # mid-primitive. am.8 accounting: a timeout must not race a live
        # docker thread (asyncio.to_thread is not cancellable) — the funnel
        # in _docker_run counts in-flight ops and _await_rotation_ops_drained
        # waits for their REAL end before the next attempt.
        self._rotation_max_duration = max(5.0, float(cfg.get("rotation_max_duration", 240.0)))
        self._rotation_op_count = 0
        # [review 18/08] funnel generation: bumped by the rotation teardown
        # so a stale worker thread finishing late skips its decrement instead
        # of corrupting the NEXT rotation's count (see _docker_run).
        self._rotation_op_generation = 0
        self._rotation_op_event: _asyncio.Event | None = None
        self._rotation_loop: _asyncio.AbstractEventLoop | None = None
        # Pool-signal observability (am.23): the last real connection-
        # failure report (time + count) and the skipped-tick trace — per
        # ROTATION TASK, not a global flag (a flag that resets on any normal
        # tick loses the "lost pool wake on rotation X" trace; a per-task
        # pointer re-logs for each distinct rotation).
        self._skipped_rotation_task: _asyncio.Task | None = None
        self._last_conn_failure_at: float | None = None
        self._conn_failure_signal_count = 0
        # [plan 18/08 §3c] Auto-mode reliability counters. Clock is
        # INJECTABLE (_now_fn) so tests can advance time without patching
        # time.monotonic globally (process-wide side effect); production uses
        # time.monotonic.
        self._now_fn = time.monotonic
        # [V8.4] Le SOMMEIL est injectable pour la même raison que l'horloge :
        # un test qui avance une fausse horloge payait quand même les vraies
        # pauses (`asyncio.sleep`), d'où 90-96 s par test de canary — 12 min de
        # suite pour des assertions instantanées. Production : asyncio.sleep.
        self._sleep_fn = asyncio.sleep
        # [extern-detect — audit 2026-09-08] traçabilité des recreates :
        # StartedAt observé + horodatage de nos propres ops docker mutantes.
        self._last_seen_started_at: str | None = None
        self._container_transport: str | None = None
        self._last_own_docker_op_at: float = 0.0
        self._auth_failed_window: list[float] = []  # monotonic ts, 30-min sliding
        # [P0.5] Dédup du re-scan de la MÊME ligne AUTH_FAILED sur un tunnel sain.
        self._last_auth_line_fp: int | None = None
        self._last_auth_line_at: float = 0.0
        self._last_auto_flip_at: float | None = None  # cooldown (monotonic)
        self._stack_since: float | None = None  # when the effective stack took over
        self._flip_annule_cooldown_until: float = 0.0
        self._auto_ov_fail_threshold = max(1, int(cfg.get("auto_ov_fail_threshold", 3)))
        self._auto_ov_return_min = max(1, int(cfg.get("auto_ov_return_min", 60)))
        # Cooldown 0 = instantané (utilisateur: pas d'attente, toute station doit être dispo immédiatement)
        self._auto_flip_cooldown_min = max(0, int(cfg.get("auto_flip_cooldown_min", 0)))
        self._flips: list[dict] = []  # journal [{time, from, to, reason}], cap 20
        self._pending_flip: tuple | None = None  # set inside the tick lock,
        # applied AFTER it (_apply_stack takes the lock — not reentrant).
        self._last_flip_blocked_reason: str | None = None  # [Bug #4] why flip was blocked
        # warm-avalanche: 401 control + SOCKS5 EOF observability
        self._control_last_401_at: float | None = None
        self._control_last_error: str | None = None
        self._socks5_eof_count: int = 0
        self._socks5_eof_window: list[float] = []  # 5-min sliding
        self._ovpn_ports = ["udp:1194", "tcp:443"]
        self._ovpn_port_idx = 0
        self._auto_hetero_boot = bool(cfg.get("auto_hetero_boot", False))
        # [O3-mixed — audit 2026-09-08] flotte hétérogène déterministe en
        # mode auto : WG / OV-TCP / OV-UDP répartis station par station
        # ((n-1) mod 3). Défaut true (O3) ; rollback auto_mixed_stacks=false
        # → auto historique (WG préféré global).
        self._auto_mixed_stacks = bool(cfg.get("auto_mixed_stacks", True))

        # Identity rotation (client fingerprint, advanced on IP rotation).
        # identity_diversity (default False, backward-compatible) expands the
        # explicit profiles into a large deterministic pool (targets x UA-map x
        # header variants), capped at identity_max_profiles — the "one profile
        # per IP" requirement. The base (explicit) profiles are kept separate
        # so a config hot-reload can rebuild from the seed, not from the pool.
        self._identity_rotation_enabled = cfg.get("identity_rotation", True)
        self._identity_diversity = bool(cfg.get("identity_diversity", False))
        self._identity_max_profiles = max(1, int(cfg.get("identity_max_profiles", 256)))
        self._identity_profiles_base = _normalize_identity_profiles(cfg.get("identity_profiles"))
        self._identity_profiles = _build_identity_pool(
            self._identity_profiles_base, self._identity_diversity, self._identity_max_profiles
        )
        self._identity_index = 0  # restored/clamped by load_state()
        self._rotation_task: _asyncio.Task | None = None  # single-flight rotation ([1]+[18])
        self._rotation_started_at: float | None = None
        # [audit watchdog 2026-10-30] Le setter `enabled` créait la tâche dès
        # le boot, avant le registry/pool/reconcile. On ne démarre la boucle
        # qu'après `start()` ; un toggle post-boot reste couvert par le setter.
        self._started = False
        # [plan v10 §14.1.2] downscale : abandon COOPÉRATIF d'une rotation en
        # vol avant stop_container (le shield de connect_next détache sinon
        # l'implémentation, qui recréerait le conteneur condamné).
        self._rotation_cancel_requested = False

        # Auto-update (gluetun image)
        self._update_enabled = cfg.get("update_enabled", True)
        self._update_check_interval = cfg.get("update_check_interval", 21600)
        # Honor the configured value (config.yaml ships 7 for fast AUTH_FAILED
        # detection); the floor only catches pathological values, it must not
        # defeat the shipped cadence.
        self._watchdog_interval = max(1, int(cfg.get("watchdog_interval", 60)))
        # Poll cadence for _wait_healthy / control-server "running" wait
        # (config ships 0.5 s — the legacy hard-coded sleep(2) is gone).
        self._wait_healthy_poll = max(0.1, float(cfg.get("wait_healthy_poll", 2.0)))
        # [roadmap] Le scan auth/TLS par pin était fait toutes les 0,5 s
        # (~90 docker exec par rotation). 2 s suffit pour détecter un rejet.
        self._pin_scan_interval = max(1.0, float(cfg.get("pin_scan_interval_s", 2.0)))
        self._update_apply_window = cfg.get("update_apply_window", "03:00-05:00")
        self._update_idle_minutes = cfg.get("update_apply_idle_minutes", 15)
        self._update_max_defer_hours = cfg.get("update_apply_max_defer_hours", 24)
        self._update_task: _asyncio.Task | None = None
        self._watchdog_task: _asyncio.Task | None = None
        # Docker-events wake-up for the watchdog ([plan] C): created in
        # start() — inside the running loop — so a container die/restart is
        # acted on immediately instead of at the next interval.
        self._watchdog_event: _asyncio.Event | None = None
        self._startup_connect_task: _asyncio.Task | None = None
        self._startup_connect_started_at: float | None = None
        self._update_available = False
        self._update_current_digest: str | None = None
        self._update_new_digest: str | None = None
        self._update_old_image_id: str | None = None
        self._update_known_since: float | None = None
        self._update_checked_at: str | None = None
        self._update_applied_at: str | None = None
        self._update_last_error: str | None = None
        self._last_free_request_at: float | None = None

        # Runtime state
        self._status = VPNState.DISCONNECTED
        self._health_policy: Any = None
        self._status_debouncer: Any = None
        try:
            from ops.health import HealthPolicy, StatusDebouncer

            self._health_policy = HealthPolicy.from_yaml()
            self._status_debouncer = StatusDebouncer(policy=self._health_policy, stable=str(self._status))
        except Exception:
            self._health_policy = None
            self._status_debouncer = None
        # [roadmap] dernier egress réellement OK : frontière de guérison pour
        # ne pas réinterpréter indéfiniment de vieux marqueurs de logs.
        self._last_effective_ok_at: float = 0.0
        # [roadmap] problème vu sur une voie NON effective (ex. resets OV sur
        # une station WireGuard) : informatif, ne doit pas changer le statut.
        self._secondary_path_issue = False
        self._secondary_path_issue_until: float = 0.0
        self._degraded_hold_until: float = 0.0
        # [roadmap] état désiré explicite : disconnect ne doit pas être annulé
        # par le prochain refresh/watchdog.
        self._desired_connected = True
        self._error: str | None = None
        self._current_ip: str | None = None
        self._current_server: dict | None = None
        # Hostname du serveur réellement utilisé (ex. nl1050.nordvpn.com) :
        # l'IP publique mesurée n'est PAS l'IP d'entrée de l'API NordVPN.
        # Renseigné au pin puis confirmé par les logs gluetun.
        self._current_host: str | None = None
        self._last_host_resolve_at: float = 0.0
        # [2026-11-01] Compose-pinned hostname (SERVER_HOSTNAMES_STATIONn),
        # exposed in /api/vpn-status. The hostname pins the *server*, not
        # the NAT egress: restarting the same server can yield a different
        # public IP (.90 -> .86 observed), so quota rotations are still
        # allowed to hunt a fresh egress.
        _pin_key = f"SERVER_HOSTNAMES_STATION{self._station}"
        _pin = (os.getenv(_pin_key, "") or "").strip()
        if not _pin:
            # The proxy process may not have loaded .env (Compose does): read
            # the repo .env as the authoritative local pin source.
            try:
                _env_path = os.path.join(
                    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    ".env",
                )
                with open(_env_path, encoding="utf-8") as _env_file:
                    for _line in _env_file:
                        if _line.strip().startswith(_pin_key + "="):
                            _pin = _line.split("=", 1)[1].strip().strip('"').strip("'")
                            break
            except Exception:
                _pin = ""
        self._pinned_hostname = _pin or None
        # [fix 2026-11-01] Rate-limit for dropping a dead compose pin
        # (SERVER_HOSTNAMES_STATIONn). Without it, a dead server made the
        # station restart forever: no country rotation + same pinned host =
        # no path to a fresh server.
        self._last_pin_escape_at: float | None = None
        # Callback injecté par FreeIPPool : qualité mesurée par hostname.
        self._host_quality_fn = None
        # [roadmap] dernière charge connue du serveur choisi (pour le score).
        self._server_load: float | None = None
        self._quality_low_count: int = 0
        self._connected_at: float | None = None
        self._auth_failed = False
        self._server_issue = False  # TLS negotiation failure (stale/crashed server)
        # [plan 20/08] Healthcheck-restart loop visible in the container
        # logs (set by the refresh scan; self-resolves by window slide).
        # _restart_churn_recovered_at is the wall-clock boundary of the last
        # successful recovery: markers older than it are stale (docker logs
        # span recoveries, and WG logs no per-attempt success marker to
        # bound against) — the scan window snaps to after it so a healed
        # tunnel is not re-flagged from its own pre-recovery history.
        self._restart_churn = False
        self._restart_churn_recovered_at: float | None = None
        # [v10 §14.1.10] cadence du scan churn (recovery → re-scan immédiat)
        self._churn_next_due = 0.0
        self._last_churn_log_at: float = 0.0
        self._total_switches = 0
        self._ip_history: list[dict] = []
        self._lock = asyncio.Lock()
        self._ops_lock = asyncio.Lock()
        # [roadmap] Un seul refresh docker par station à la fois : dashboard et
        # watchdog pouvaient lancer deux scans complets en parallèle.
        self._refresh_lock = asyncio.Lock()
        self._docker_ops_in_flight = 0
        self._last_egress_probe_at: float | None = None
        self._event_wake = False
        # Fail-fast rotation cooldown (CRITIC(6)): after a total rotation
        # failure, refuse new rotations for rotation_fail_cooldown
        # (default 300 s, config ships 60) — covers every rotation path
        # (ensure_connected, switch_ip, on_quota_exhausted, manual) instead
        # of the old per-caller timer in free_ip_pool only.
        self._ROTATION_FAIL_COOLDOWN = max(5.0, float(cfg.get("rotation_fail_cooldown", 300)))
        self._last_rotation_failed_at: float | None = None
        # Last rotation failure detail (G7): exposed via get_status — a dead
        # rotation must be visible in the dashboard/debug.log, not silent.
        self._last_rotation_error: str | None = None
        # [37] Dashboard cache: /api/vpn-status polls every 10 s and each
        # full refresh costs 2 docker subprocess calls + a tunnel HTTP probe.
        # Within _STATUS_CACHE_SECONDS of a completed refresh, refresh_status
        # returns the live in-memory state instead of re-probing docker.
        self._STATUS_CACHE_SECONDS = max(0.5, float(cfg.get("status_cache_seconds", 10.0)))
        self._last_status_refresh_at: float | None = None
        # Free streams currently open (updated by opencode.py via
        # note_free_stream_start/end) — auto-update must not interrupt them ([21]).
        self._active_free_streams = 0

        # Reliability
        self._circuit_breaker = CircuitBreaker(
            failure_threshold=cfg.get("circuit_breaker_threshold", 3),
            recovery_time=cfg.get("circuit_breaker_recovery", 300),
        )
        self._backoff = BackoffTimer(
            base_delay=cfg.get("switch_delay", 5),
            max_delay=cfg.get("backoff_max_delay", 60),
        )
        # Auth watchdog backoff (AUTH_FAILED/TLS auto-restart): failed restarts
        # space out base→…→max so the daemon is not hammered while a failure
        # persists. Config keys watchdog_backoff_base/max (defaults 30/300 —
        # legacy behavior); config.yaml ships 15/60 so recovery probes come
        # back every ~15 s instead of every 60 s.
        _wbase = max(1.0, float(cfg.get("watchdog_backoff_base", 30.0)))
        _wmax = max(_wbase, float(cfg.get("watchdog_backoff_max", 300.0)))
        self._watchdog_backoff = BackoffTimer(base_delay=_wbase, max_delay=_wmax)
        self._watchdog_escalated_at: float | None = None  # escalation re-arm: 30 min

        # [plan 30/08 Lot A1] Fenêtre de grâce warm-up post-(re)rotation :
        # lancée au DÉBUT de chaque connect/rotation ; tant qu'elle est
        # ouverte, les échecs de sonde ne chargent PAS le breaker (incident
        # 30/08 : 3 probes ratés pendant le montage du tunnel = station gelée
        # 300 s sur un tunnel sain). Consommée par _breaker_charge_failure,
        # clôturée immédiatement au premier probe réussi (_breaker_charge_success).
        self._breaker_warmup_grace_s = _clamp_cfg_number(cfg, "breaker_warmup_grace_s", 60.0, 10.0, 600.0)
        self._warmup_until = 0.0  # deadline monotonic ; 0.0 = fenêtre fermée

        # [plan 30/08 Lot A4] Anti-churn : compteur de rotations par station
        # sur fenêtre glissante 1 h. Au-delà de station_max_rotations_per_hour
        # (défaut 10), cooldown storm (rotation_storm_cooldown_s, défaut 600 s)
        # + alerte dashboard au lieu de poursuivre la tempête qui armait le
        # breaker (15 rotations en 18 min, incident 30/08).
        self._max_rotations_per_hour = int(_clamp_cfg_number(cfg, "station_max_rotations_per_hour", 10.0, 1.0, 720.0))
        self._rotation_storm_cooldown_s = _clamp_cfg_number(cfg, "rotation_storm_cooldown_s", 600.0, 30.0, 7200.0)
        self._rotation_history: list[float] = []  # timestamps monotonic, fenêtre 1 h
        self._storm_cooldown_until = 0.0  # deadline monotonic ; 0.0 = pas de storm

        # [plan 30/08 — constantes → config] cadences/guardrails qui étaient
        # codés en dur (comportement à défaut strictement identique).
        # _cascade_max_duration : assignée plus haut (ligne ~941) via
        # _clamp_cfg_number — ne pas réassigner ici.
        self._stack_age_guard_s = _clamp_cfg_number(cfg, "stack_age_guard_s", 600.0, 60.0, 3600.0)

        # ── [graceful-aurora] LOT A/B/C/D/E/F — config + état per-station ──
        # Toutes les clés sont hot-reloadables (voir update_config) avec les
        # mêmes bornes. Rollback global par lot via les kill-switches du plan.
        self._server_issue_grace_s = _clamp_cfg_number(cfg, "server_issue_grace_s", 25.0, 5.0, 120.0)
        self._server_issue_recheck = bool(cfg.get("server_issue_recheck", True))
        self._server_issue_pending = False
        self._server_issue_recheck_task: _asyncio.Task | None = None
        self._last_reset_age_s: float | None = None
        self._last_init_ok_at: str | None = None
        self._wait_healthy_late_retry_s = _clamp_cfg_number(cfg, "wait_healthy_late_retry_s", 30.0, 0.0, 120.0)
        self._socks_catchup_s = _clamp_cfg_number(cfg, "socks_catchup_s", 90.0, 10.0, 300.0)
        self._wait_healthy_require_socks = bool(cfg.get("wait_healthy_require_socks", False))
        self._egress_socks_pending = False
        self._socks_catchup_task: _asyncio.Task | None = None
        # LOT C — cooldown AUTH local (deque monotonic, mémoire seule)
        from collections import deque as _deque

        self._auth_fail_times: Any = _deque()
        self._ov_auth_window_s = _clamp_cfg_number(cfg, "ov_auth_window_s", 1800.0, 30.0, 3600.0)
        # Rollback plan : ov_auth_station_threshold=999 → désactivé (les
        # bornes 2–20 s'appliquent aux valeurs normales ; ≥999 = jamais).
        try:
            _thr_raw = float(cfg.get("ov_auth_station_threshold", 5.0))
        except (TypeError, ValueError):
            _thr_raw = 5.0
        if _thr_raw >= 999:
            self._ov_auth_station_threshold = 10**9
        else:
            self._ov_auth_station_threshold = int(_clamp_cfg_number(cfg, "ov_auth_station_threshold", 5.0, 2.0, 20.0))
        self._ov_auth_cool_s = _clamp_cfg_number(cfg, "ov_auth_cool_s", 300.0, 30.0, 3600.0)
        self._ov_auth_backoff_s = _clamp_cfg_number(cfg, "ov_auth_backoff_s", 90.0, 30.0, 3600.0)
        self._ov_auth_backoff_max_s = _clamp_cfg_number(cfg, "ov_auth_backoff_max_s", 600.0, 60.0, 3600.0)
        self._ov_auth_host_blacklist_min = _clamp_cfg_number(cfg, "ov_auth_host_blacklist_min", 60.0, 5.0, 1440.0)
        self._auth_cool_until = 0.0  # deadline monotonic ; 0.0 = pas de cooldown
        self._auth_backoff_delay = 0.0  # backoff piloté courant (s)
        self._auth_consec_count = 0
        self._auth_last_host: str | None = None
        self._auth_last_pin_at = 0.0
        self._auth_repin_needed = False
        # LOT D — watchdog grâce + budget restarts (0 = rollback historique).
        self._watchdog_auth_grace_s = _clamp_cfg_number(cfg, "watchdog_auth_grace_s", 240.0, 0.0, 900.0)
        _eg_ticks = _clamp_cfg_number(cfg, "watchdog_egress_grace_ticks", 6.0, 2.0, 20.0)
        self._watchdog_egress_grace_ticks = int(_eg_ticks)
        _mx_rst = _clamp_cfg_number(cfg, "watchdog_max_restarts_per_hour", 3.0, 1.0, 10.0)
        self._watchdog_max_restarts_per_hour = int(_mx_rst)
        self._auth_grace_until = 0.0
        self._watchdog_last_action: str | None = None
        # [P2] Réparation auth bornée : restart immédiat -> stop 5/15 min ->
        # pin dernier bon serveur -> recreate -> stack -> park 30 min.
        self._repair_policy: _RepairPolicy = RepairPolicy.from_config(cfg)
        self._station_repair_enabled: bool = bool(self._repair_policy.enabled)
        self._configure_auth_guard()
        # [2026-11-05] Who owns hostname rotation/repair:
        # "manager" (legacy/tests) or "supervisor" (live allocator).
        # Default manager keeps the existing unit contracts; production sets
        # supervisor in config.yaml.
        self._repair_owner = str(
            cfg.get("repair_owner", "manager") or "manager"
        ).strip().lower()
        self._repair_state: _RepairState = RepairState()
        self._auth_repair_task: _asyncio.Task | None = None
        self._auth_park_until: float = 0.0
        self._auth_next_retry_at: float = 0.0
        self._auth_global_pause_until: float = 0.0
        self._credentials_suspect: bool = False
        self._auth_probe_in_progress: bool = False
        self._repairing: bool = False
        self._parked_until: float = 0.0
        # [P2b] Récupération egress bornée : quelques secondes à 4 min, puis
        # park + alerte. Budget séparé du budget auth/restarts global.
        self._egress_dead_since: float | None = None
        self._egress_restart_times: list[float] = []
        self._egress_flip_done: bool = False
        self._egress_recreate_done: bool = False
        self._egress_parked: bool = False
        self._connect_started_at: float | None = None
        self._repair_sleep = asyncio.sleep
        self._last_good_country: str | None = None
        self._last_good_host: str | None = None
        self._last_good_ip: str | None = None
        self._last_good_at: float = 0.0
        self._watchdog_restarts_1h: list[float] = []
        # [PC-15 — audit routabilité 2026-09-08] heartbeat watchdog (F10) :
        # une ligne toutes les 5 min même sans événement — la supervision
        # externe détecte un proxy muet par l'absence de heartbeat.
        self._last_watchdog_hb_at = 0.0
        # [PC-8 — audit routabilité 2026-09-08] refresh périodique de la
        # liste de serveurs (H2) : le cache gluetun se périme (stations
        # coincées sur serveurs morts) ; le refresh incident existe déjà,
        # celui-ci est la maintenance de fond. 0 = désactivé (rollback).
        self._server_list_refresh_interval_s = _clamp_cfg_number(
            cfg, "server_list_refresh_interval_s", 21600.0, 0.0, 604800.0
        )
        # Démarre à la création du manager : premier refresh un intervalle
        # après le boot (pas de thundering herd au démarrage).
        try:
            self._last_server_list_refresh_at = self._now_fn()
        except Exception:
            self._last_server_list_refresh_at = 0.0
        # LOT F — egress_state distingué du tunnel
        self._egress_state = "unknown"
        self._degraded_reason: str | None = None
        self._socks_down_routable = bool(cfg.get("socks_down_routable", True))
        # [docker-autostart 2026-10-07] relance Desktop depuis le watchdog
        # (défaut actif sur Windows local ; cooldown anti-boucle).
        try:
            _da_cd = float(cfg.get("docker_autostart_cooldown_s", 600.0))
        except (TypeError, ValueError):
            _da_cd = 600.0
        with contextlib.suppress(Exception):
            configure_docker_autostart(
                enabled=bool(cfg.get("docker_autostart", sys.platform == "win32")),
                cooldown_s=_da_cd,
            )
        # LOT E — pin pays réversible (999 = rollback : jamais élargie).
        try:
            _pw_r_raw = float(cfg.get("pin_widen_resets", 6.0))
        except (TypeError, ValueError):
            _pw_r_raw = 6.0
        try:
            _pw_a_raw = float(cfg.get("pin_widen_auths", 8.0))
        except (TypeError, ValueError):
            _pw_a_raw = 8.0
        self._pin_widen_resets = (
            10**9 if _pw_r_raw >= 999 else int(_clamp_cfg_number(cfg, "pin_widen_resets", 6.0, 1.0, 100.0))
        )
        self._pin_widen_auths = (
            10**9 if _pw_a_raw >= 999 else int(_clamp_cfg_number(cfg, "pin_widen_auths", 8.0, 1.0, 100.0))
        )
        self._pin_widen_minutes = _clamp_cfg_number(cfg, "pin_widen_minutes", 30.0, 10.0, 120.0)
        self._pin_widen_stagger_s = _clamp_cfg_number(cfg, "pin_widen_stagger_s", 60.0, 0.0, 600.0)
        self._pin_resets_1h: list[float] = []
        self._pin_auths_1h: list[float] = []
        # Timestamp du dernier reset distinct compté (dédup des relectures
        # du même log à chaque refresh — sinon le compteur 1 h gonfle).
        self._last_pin_reset_event_at: float | None = None
        self._pin_widened_until = 0.0
        self._pin_widen_original: str | None = None
        self._pin_widen_extended = False
        # LOT H — garde réentrance restart (appels directs hors superviseur)
        self._restart_lock: _asyncio.Lock | None = None
        self._restart_in_progress = False
        try:
            self._restart_lock = asyncio.Lock()
        except Exception:
            self._restart_lock = None

        self.load_state()
        # [P5.4 perf] debounced save_state — évite copy2+dump sur la boucle event loop
        self._save_state_debounce = 1.0
        self._save_state_last = 0.0
        self._save_state_task: _asyncio.Task | None = None
        if self._shared is not None:
            # Make the shared identity cursor aware of this station's live
            # index at boot so next_identity immediately avoids a collision.
            self._shared.register_station(self._station, self._identity_index)

    # ── Public properties ──────────────────────────────────────

    @property
    def enabled(self) -> bool:
        return self._enabled

    @enabled.setter
    def enabled(self, value: bool):
        rt = get_runtime()
        asyncio = rt.asyncio
        self._enabled = bool(value)
        # Watchdog self-heal: start() is only called at boot when enabled,
        # and /api/vpn/toggle only flips this flag — spawn the watchdog loop
        # here so enabling mid-session activates it too. All call sites run
        # inside the event loop; tolerate otherwise (start() creates it).
        if self._enabled and getattr(self, "_started", False) and (
            not self._watchdog_task or self._watchdog_task.done()
        ):
            with contextlib.suppress(RuntimeError):  # construit hors boucle — start() crée la tâche
                self._watchdog_task = asyncio.create_task(self._watchdog_loop())

    @property
    def proxy_mode(self) -> str:
        return self._proxy_mode

    @proxy_mode.setter
    def proxy_mode(self, value: str):
        if value in ("vpn", "socks5", "direct"):
            self._proxy_mode = value

    @property
    def status(self) -> str:
        return self._status

    @property
    def current_ip(self) -> str | None:
        return self._current_ip

    @property
    def identity_index(self) -> int:
        return self._identity_index

    @property
    def current_identity(self) -> dict:
        """Active identity profile (dict with impersonate/user_agent/extra_headers).

        Returns profile[0] whenever rotation is disabled, proxy_mode is not
        "vpn", the VPN is not connected, or only one profile is configured.
        """
        rt = get_runtime()
        VPNState = rt.VPNState
        if (
            not self._identity_rotation_enabled
            or self._proxy_mode != "vpn"
            or not self._enabled
            or self._status != VPNState.CONNECTED
            or len(self._identity_profiles) <= 1
        ):
            return self._identity_profiles[0]
        return self._identity_profiles[self._identity_index % len(self._identity_profiles)]

    @property
    def _live_identity(self) -> dict:
        """Identity the proxy will serve once connected.

        Index-based and NOT gated on ``_status == CONNECTED`` on purpose —
        during a transition (connect/rotation) the index has already
        advanced but `current_identity` would still return profile[0],
        so history/journal entries must read THIS to carry the NEW face.
        """
        if not self._identity_rotation_enabled or self._proxy_mode != "vpn":
            return self._identity_profiles[0]
        return self._identity_profiles[self._identity_index % len(self._identity_profiles)]

    @property
    def current_server(self) -> dict | None:
        return self._current_server

    @property
    def proxy_url(self) -> str:
        """HTTP proxy URL (gluetun HTTP proxy on 8888).

        Env override resolution: ``VPN_PROXY_URL_{station}`` first
        (per-station, e.g. the compose-internal URL of station 2), then
        ``VPN_PROXY_URL`` for station 1 only (legacy [13]: inside the
        compose deployment the loopback ports are unreachable from the
        proxy container — docker-compose.yml points it at the internal
        network instead), then the localhost port.
        """
        rt = get_runtime()
        os = rt.os
        env_key = f"VPN_PROXY_URL_{self._station}" if self._station > 1 else "VPN_PROXY_URL"
        value = os.environ.get(env_key)
        if not value and self._station == 1:
            value = os.environ.get("VPN_PROXY_URL")
        return value or f"http://127.0.0.1:{self._proxy_port}"

    @property
    def socks5_url(self) -> str:
        """SOCKS5 proxy URL (gluetun SOCKS5 on 1080 — the reliable path on
        Windows Docker Desktop, where the HTTP proxy is not routed).

        Env override resolution: ``VPN_SOCKS5_URL_{station}`` first
        (per-station), then ``VPN_SOCKS5_URL`` for station 1 only (legacy
        [13]), then the localhost port.
        """
        rt = get_runtime()
        os = rt.os
        env_key = f"VPN_SOCKS5_URL_{self._station}" if self._station > 1 else "VPN_SOCKS5_URL"
        value = os.environ.get(env_key)
        if not value and self._station == 1:
            value = os.environ.get("VPN_SOCKS5_URL")
        return value or f"socks5://127.0.0.1:{self._socks5_port}"

    def _compose_file_path(self) -> str:
        """Compose file path for `docker compose` invocations.

        VPN_DOCKER_COMPOSE_FILE overrides the ROOT-relative default: inside
        the containerized deployment, compose runs against the HOST daemon,
        so its relative paths (./logs, .env, credentials.env...) resolve on
        the host — a /app path would resolve against a nonexistent host /app.
        docker-compose.yml then points at the host project dir, which is
        mounted read-only at the same absolute path ([13]).
        """
        rt = get_runtime()
        ROOT = rt.ROOT
        os = rt.os
        return os.environ.get("VPN_DOCKER_COMPOSE_FILE") or os.path.join(ROOT, self._docker_compose_file)

    # ── Lifecycle ──────────────────────────────────────────────

    def _keep_usable_verdict(self) -> tuple[bool, str]:
        """Apply the single keep-usable guard to this station's live state."""
        try:
            from free.ip_registry.domain import tunnel_must_be_kept
            from free.station_evidence import has_valid_proof
        except Exception as exc:  # pragma: no cover — import failure is fail-open
            return False, f"guard-import-error:{type(exc).__name__}"
        proven: set[str] = set()
        with contextlib.suppress(Exception):
            from free.client_reserve import reserved_ips

            proven = {str(ip) for ip in reserved_ips() if ip}
        state = {
            "vpn_status": self._status,
            "current_ip": self._current_ip,
            "egress_state": getattr(self, "_egress_state", ""),
            "proof_valid": bool(has_valid_proof(self)),
            "quota_exhausted": False,
        }
        return tunnel_must_be_kept(state, proven_ips=proven)
