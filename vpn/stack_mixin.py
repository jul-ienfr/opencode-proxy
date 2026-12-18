"""[025 T028] Pile VPN (stack flip), canari WireGuard, cascade et pin de protocole.

Dé-substitution de ``vpn/manager.py`` (FR-023) : méthodes déplacées
verbatim dans ``StackLifecycleMixin`` (flip de pile, canari WG, cascade
OpenVPN, pin de protocole). ``VPNManager`` hérite du mixin ; les globales
de module sont liées à l'appel via ``vpn._runtime`` (patchs de test actifs).
"""

from __future__ import annotations

import contextlib

from vpn._mixin_base import VpnMixinBase
from vpn._runtime import get_runtime


class StackLifecycleMixin(VpnMixinBase):
    """Dé-substitution de ``vpn/manager.py`` (FR-023) : méthodes déplacées"""

    def _wg_key_present(self) -> bool:
        rt = get_runtime()
        os = rt.os
        try:
            return os.path.isfile(self._wg_key_file)
        except Exception:
            return False

    # ── [canari WG 25/08] validation egress avant flip vers WireGuard ──

    _WG_CANARY_SERVICE = "vpn-wg-test"
    # [Bug #3] TTL is now asymmetric via instance vars (_WG_CANARY_PASS_TTL_S /
    # _WG_CANARY_FAIL_TTL_S). Class-level fallback kept for tests that bypass __init__.
    _WG_CANARY_TTL_S = 600
    _WG_CANARY_BOOT_TIMEOUT_S = 90
    _WG_CANARY_PORT = 1090  # SOCKS5 du canari (compose, loopback uniquement)
    _WG_CANARY_POLL_INTERVAL_S = 4.0

    async def _canary_probe_once(self) -> bool:
        """Une sonde GET bornée via SOCKS5 du canari. Même chaîne que
        _probe_connect (httpcore[socks] requis — sinon pas de faux positif).
        Injectable dans les tests."""
        rt = get_runtime()
        asyncio = rt.asyncio
        logger = rt.logger
        import httpx

        try:
            import httpcore  # noqa: F401

            _has_socks = True
        except ImportError:
            logger.warning("[vpn-canary] httpcore[socks] missing — canary bypass (no false positive)")
            return False
        if not _has_socks:
            return False
        try:
            client = httpx.AsyncClient(
                proxy=f"socks5://127.0.0.1:{self._WG_CANARY_PORT}",
                timeout=httpx.Timeout(4.0),
            )
        except Exception:
            return False
        try:
            resp = await asyncio.wait_for(client.send(httpx.Request("GET", self._ip_check_url)), timeout=5.0)
            return getattr(resp, "status_code", 500) < 500
        except Exception:
            return False
        finally:
            with contextlib.suppress(Exception):
                await client.aclose()

    async def _wg_canary_alive(self, reason: str) -> bool:
        """True si le chemin WireGuard fait VRAIMENT passer du trafic.

        Bring-up compose du service vpn-wg-test (VPN_TYPE=wireguard épinglé,
        profil wg-test), sondes répétées jusqu'au budget, teardown
        systématique. Verdict mis en cache TTL asymétrique : PASS_TTL (600s)
        quand WG vivant (pas de marteau), FAIL_TTL (90s) quand FAIL (re-test
        rapide après échec transitoire). Jamais de flip à l'aveugle.
        """
        rt = get_runtime()
        asyncio = rt.asyncio
        logger = rt.logger
        now = self._now_fn()
        st = self._wg_canary_state
        # [Bug #3] TTL asymétrique : PASS → long cache, FAIL → re-test rapide
        _ttl = self._WG_CANARY_PASS_TTL_S if st["ok"] else self._WG_CANARY_FAIL_TTL_S
        if st["ok"] is not None and st["at"] is not None and now - st["at"] < _ttl:
            return bool(st["ok"])
        logger.warning("[vpn-canary] validation egress WireGuard (%s)…", reason)
        compose_path = self._compose_file_path()
        ok = False
        t0 = self._now_fn()
        # [PC-7 — audit routabilité] distingue l'échec d'INFRA (compose :
        # verdict INDÉTERMINÉ) de l'egress négative MESURÉE (verdict FAIL).
        _bringup_failed = False
        try:
            await asyncio.to_thread(
                self._docker_run,
                ["compose", "-f", compose_path, "rm", "-sf", self._WG_CANARY_SERVICE],
                60,
            )
            result = await asyncio.to_thread(
                self._docker_run,
                ["compose", "-f", compose_path, "up", "-d", self._WG_CANARY_SERVICE],
                240,
            )
            if result.returncode != 0:
                raise RuntimeError(result.stderr.strip() or result.stdout.strip())
            deadline = t0 + self._WG_CANARY_BOOT_TIMEOUT_S
            # Borne d'itérations : un budget en secondes ne suffit pas si une
            # horloge est pathologique (tests) — jamais de boucle infinie.
            max_iters = int(self._WG_CANARY_BOOT_TIMEOUT_S / max(self._WG_CANARY_POLL_INTERVAL_S, 0.001)) + 2
            iters = 0
            while self._now_fn() < deadline and iters < max_iters:
                iters += 1
                if await self._canary_probe_once():
                    ok = True
                    break
                await self._sleep_fn(self._WG_CANARY_POLL_INTERVAL_S)
        except Exception as e:
            _bringup_failed = True
            logger.warning("[vpn-canary] bring-up échoué: %s", e)
        finally:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(
                    self._docker_run,
                    [
                        "compose",
                        "-f",
                        compose_path,
                        "rm",
                        "-sf",
                        self._WG_CANARY_SERVICE,
                    ],
                    120,
                )
        if _bringup_failed and not ok:
            # [PC-7] échec d'infra, pas preuve d'egress négative : verdict
            # INDÉTERMINÉ — pas de cache FAIL (retry dès le prochain tick),
            # le flip n'est pas annulé (cf. _cancel_wg_flip_if_canary_dead).
            st["ok"] = None
            st["at"] = None
            logger.warning("[vpn-canary] verdict: INDÉTERMINÉ (bring-up, retry prochain tick)")
            return False
        st["ok"] = ok
        st["at"] = self._now_fn()
        logger.warning(
            "[vpn-canary] verdict: WireGuard %s (%.0fs)",
            "PASS" if ok else "SANS EGRESS",
            st["at"] - t0,
        )
        return ok

    async def _cancel_wg_flip_if_canary_dead(self) -> bool:
        """Verrou d'application : annule un flip wireguard non prouvé.

        Appelé JUSTE AVANT l'application de ``_pending_flip`` (hors lock,
        comme le reste du bloc). Retourne True quand un flip a été annulé —
        ``_pending_flip`` est alors None et la station RESTE sur son stack
        courant (la re-décision se fera au prochain tick, au rythme du TTL
        canari ; quand OV est sain c'est exactement le comportement voulu :
        ne jamais rejoindre un chemin WG mort « parce qu'il est préféré »).
        """
        rt = get_runtime()
        logger = rt.logger
        pf = self._pending_flip
        if pf is None or pf[0] != "wireguard":
            return False
        if not getattr(self, "_WG_CANARY_ENABLED", True):
            logger.warning("[vpn-canary] disabled — gate bypassed (flip %s)", pf[1])
            return False
        if await self._wg_canary_alive(pf[1]):
            return False
        if self._wg_canary_state.get("ok") is None:
            # [PC-7] canari INDÉTERMINÉ (bring-up échoué) : pas une preuve WG
            # mort — flip MAINTENU, retry court. Le cooldown 30 min
            # (remove_wait) est réservé au verdict négatif MESURÉ.
            logger.warning(
                "[vpn-canary] flip →wireguard maintenu (canari indéterminé, retry) ; maintien sur %s",
                self._stack_effective,
            )
            return False
        self._pending_flip = None
        self._flip_annule_cooldown_until = self._now_fn() + 30 * 60
        logger.error(
            "[vpn-watchdog] flip →wireguard ANNULÉ — canari WG sans egress "
            "(%s) ; maintien sur %s jusqu'à preuve du chemin WG",
            pf[1],
            self._stack_effective,
        )
        return True

    async def _apply_stack(
        self,
        mode: str,
        reason: str = "manual",
        auto: bool = False,
        stations: list | None = None,
        force: bool = False,
    ) -> bool:
        """Serialize stack flips, then delegate to ``_apply_stack_impl``."""
        rt = get_runtime()
        _stack_flip_lock = rt._stack_flip_lock
        async with _stack_flip_lock():
            return await self._apply_stack_impl(
                mode, reason=reason, auto=auto, stations=stations, force=force
            )

    async def _apply_stack_impl(
        self,
        mode: str,
        reason: str = "manual",
        auto: bool = False,
        stations: list | None = None,
        force: bool = False,
    ) -> bool:
        """Switch the effective stack (compose substitution) and record the flip.
        mode ∈ {"wireguard", "openvpn"} (auto is resolved by the caller).
        Refuses wireguard when vpn_configs/wireguard.env is missing.

        By default flips ALL ACTIVE stations (global, manual). When ``stations``
        is set (auto hétérogène per-station), only those stations are flipped
        and recreated — the fleet becomes heterogeneous (WG + OV UDP + OV TCP).

        Writes VPN_TYPE_STATION{1..N} for the target stations into the .env
        next to the compose file (read-modify-write + os.replace, atomic —
        same pattern as save_state) and PRUNES stale keys from downscaled
        stations, then `compose up -d --force-recreate` on the target
        services.

        No-op semantics [fix 19/08]: when ``mode == _stack_effective`` the
        .env is STILL re-synced (an upscaled station must join the stack the
        active set already runs — without it the compose default
        ``${VPN_TYPE_STATIONn:-openvpn}`` boots it on OpenVPN under a running
        WireGuard fleet) — only the compose recreate is skipped.
        """
        rt = get_runtime()
        _ENV_RW_LOCK = rt._ENV_RW_LOCK
        _auth_connect_done = rt._auth_connect_done
        _auth_gate = rt._auth_gate
        asyncio = rt.asyncio
        logger = rt.logger
        os = rt.os
        re = rt.re
        shared_state = rt.shared_state
        time = rt.time
        if mode not in ("wireguard", "openvpn"):
            logger.error("[vpn] _apply_stack: invalid mode %r", mode)
            return False
        if mode == "wireguard" and not self._wg_key_present():
            logger.warning("[vpn] _apply_stack: refusing wireguard — %s missing", self._wg_key_file)
            return False
        # [plan 18/08 §1] Active stations: the live registry (set by the
        # lifespan / _apply_station_count). Fallback to the legacy station
        # 1/2 pair when there is no registry (standalone manager, unit
        # tests) so past dual-station behavior is unchanged.
        _managers = list(getattr(shared_state, "vpn_managers", None) or [])
        _is_global_flip = stations is None
        if stations is not None:
            # Per-station flip (auto hétérogène): explicit station list
            _map = {m._station: m._compose_service for m in _managers if m is not None}
            services = [_map.get(s, f"vpn-gluetun-{s}" if s > 1 else "vpn-gluetun") for s in stations]
            station_keys = {f"VPN_TYPE_STATION{s}" for s in stations}
        else:
            stations, services = [], []
            for _m in _managers:
                if _m is not None and _m._station not in stations:
                    stations.append(_m._station)
                    services.append(_m._compose_service)
            if not stations:
                stations = [1, 2] if self._station <= 2 else [self._station]
                services = ["vpn-gluetun", "vpn-gluetun-2"] if self._station <= 2 else [self._compose_service]
            station_keys = {f"VPN_TYPE_STATION{s}" for s in stations}
        compose_path = self._compose_file_path()
        env_path = os.path.join(os.path.dirname(compose_path), ".env")
        _ENV_RW_LOCK.acquire()
        try:
            # Read-modify-write: NEVER touch the other .env keys (secrets
            # live there) — only the active stations' VPN_TYPE_STATION vars.
            data = ""
            try:
                with open(env_path, encoding="utf-8") as f:
                    data = f.read()
            except FileNotFoundError:
                pass
            lines = data.splitlines()
            out, seen = [], set()
            for ln in lines:
                stripped = ln.strip()
                if not stripped or stripped.startswith("#") or "=" not in stripped:
                    out.append(ln)
                    continue
                key = stripped.split("=", 1)[0].strip()
                if key in station_keys:
                    seen.add(key)
                    if stripped == f"{key}={mode}":
                        out.append(ln)  # already the target value
                    else:
                        out.append(f"{key}={mode}")
                    continue
                # Prune stale per-station vars from downscaled stations so a
                # later upscale never resurrects a leftover value.
                # Per-station flip (auto hétérogène) must NOT prune other stations.
                if _is_global_flip and key.startswith("VPN_TYPE_STATION") and re.fullmatch(r"VPN_TYPE_STATION\d+", key):
                    continue
                out.append(ln)
            for key in sorted(station_keys - seen):
                out.append(f"{key}={mode}")  # noqa: PERF401
            tmp = env_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write("\n".join(out) + "\n")
            os.replace(tmp, env_path)
        except OSError as e:
            logger.error("[vpn] _apply_stack: cannot write %s: %s", env_path, e)
            return False
        finally:
            _ENV_RW_LOCK.release()
        # [fix 19/08] No-op check AFTER the .env write: the env must be
        # re-synced even when the stack is already effective — the compose
        # default ${VPN_TYPE_STATIONn:-openvpn} would otherwise boot a newly
        # upscaled station on OpenVPN under a running WireGuard fleet.
        # [audit 2026-10-30] For a global flip, compare EVERY active
        # manager, not just the caller: station 1 could see the target
        # stack while the others still had a stale _stack_effective.
        _target_ids = set(stations or [])
        _target_managers = [
            _m for _m in _managers if _m is not None and (_is_global_flip or _m._station in _target_ids)
        ]
        if _target_managers:
            _same_stack = all(getattr(_m, "_stack_effective", None) == mode for _m in _target_managers)
        else:
            _same_stack = mode == self._stack_effective
        if _same_stack and not force:
            logger.info("[vpn] stack already %s — no-op (env synced)", mode)
            return True
        # Recreate ALL active stations in the target stack in one compose
        # call — profiled services run when explicitly targeted (same
        # mechanism a station brings itself up). 300 s: N recreations,
        # one command.
        # [audit-2026-10-24 Phase1] blast-radius connu : 1 flip global raté =
        # flotte down. Préférer flips per-station (stations=[...], auto
        # hétérogène) ; le global manuel reste 1 commande (contrat tests
        # test_vpn_stack_nstation) avec warning explicite + stagger applicatif
        # en amont (boot_stagger_s). Voir _apply_stack séquentiel rejeté :
        # N commandes = N AUTH séquentielles + N fenêtres d'échec partielles.
        # [fiab 09/09] recréation = nouvelle connexion = VRAI AUTH : un
        # seul slot global suffit (compose unique qui refait TOUS les
        # services d'un coup — pas un slot par station). Slot libéré dès
        # le compose lancé (le poll de santé ne fait que lire le statut).
        if _is_global_flip:
            logger.warning(
                "[vpn] _apply_stack: flip GLOBAL %s services %s — préférer per-station en auto", mode, services
            )
        try:
            await _auth_gate(self._docker_container)
            cmd = self._station_compose_command(compose_path, stations)
            cmd += ["up", "-d", "--force-recreate", *sorted(services)]
            # Explicit env: the TARGET stack reaches the compose child even
            # when the parent env is stale (19/08 root cause — §2.1).
            try:
                result = await asyncio.to_thread(
                    self._docker_run, cmd, 300, env=self._compose_env(stations=stations, stack=mode)
                )
            finally:
                _auth_connect_done()
            if result.returncode != 0:
                raise RuntimeError(result.stderr.strip() or result.stdout.strip())
        except Exception as e:
            logger.error("[vpn] _apply_stack: compose recreate failed: %s", e)
            return False
        previous = self._stack_effective
        self._stack_effective = mode
        # [audit 2026-10-30] A global/per-station flip applies to every
        # targeted manager: leaving the others on a stale effective stack
        # made the next flip recreate a fleet that was already correct.
        for _m in _target_managers:
            with contextlib.suppress(Exception):
                _m._stack_effective = mode
                _m._stack_since = self._now_fn()
        self._stack_since = self._now_fn()
        self._last_flip_blocked_reason = None  # [Bug #4] clear on successful flip
        # [Bug #3] Invalider le cache canari après flip OV→WG réussi — le verdict
        # PASS/OBSOLETE était avant le flip, le nouveau stack doit être re-validé.
        if mode == "wireguard" and previous == "openvpn":
            self._wg_canary_state = {"ok": None, "at": None}
        # [PR2 cascade] Reset cascade state on full stack change — the cascade
        # sequence (WG→OV UDP→OV TCP) is only meaningful per-server; a global
        # flip to WG means the cascade succeeded or was superseded.
        if mode == "wireguard":
            self._cascade_reset()
        # [PR2 P2.1] Start cascade timer at APPLICATION, not decision — otherwise
        # the 30-90s compose recreate consumes the budget before step 0.
        if mode == "openvpn" and previous == "wireguard" and self._cascade_enabled:  # noqa: SIM102
            if not self._cascade_is_active():
                self._cascade_start()
        if auto:
            self._last_auto_flip_at = self._now_fn()
            # [Bug #2] prune window after auto OV→WG flip — avoid stale AUTH_FAILED
            # re-triggering D' on the next tick (window spans flips, not reset by stack change)
            if mode == "wireguard":
                self._auth_failed_window = []
        self._flips.append(
            {
                "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "from": previous,
                "to": mode,
                "reason": reason,
            }
        )
        self._flips = self._flips[-20:]
        logger.info("[vpn] stack: %s→%s (%s)", previous, mode, reason)
        # When flipping to OV, ensure protocol is tracked (default udp)
        if mode == "openvpn" and not hasattr(self, "_ovpn_protocol_effective"):
            self._ovpn_protocol_effective = getattr(self, "_ovpn_protocol", "udp")
        return True

    def _sync_stack_env(self, station_stacks: dict[int, str]) -> bool:
        """[roadmap] Écrit ``VPN_TYPE_STATIONn`` par station (delta only).

        L'ancien ``_apply_stack(stations=None)`` réécrivait TOUTES les clés
        avec une seule stack. En flotte hétérogène, un upscale pouvait donc
        convertir silencieusement les stations OV en WG. Cette méthode est
        l'unique primitive de synchronisation du .env pour une flotte mixte.
        """
        rt = get_runtime()
        _ENV_RW_LOCK = rt._ENV_RW_LOCK
        logger = rt.logger
        os = rt.os
        wanted: dict[str, str] = {}
        for sid, stack in (station_stacks or {}).items():
            try:
                sid_i = int(sid)
            except (TypeError, ValueError):
                continue
            mode = str(stack or "").strip().lower()
            if sid_i >= 1 and mode in ("wireguard", "openvpn"):
                wanted[f"VPN_TYPE_STATION{sid_i}"] = mode
        if not wanted:
            return True
        compose_path = self._compose_file_path()
        env_path = os.path.join(os.path.dirname(compose_path), ".env")
        _ENV_RW_LOCK.acquire()
        try:
            try:
                with open(env_path, encoding="utf-8") as f:
                    lines = f.read().splitlines()
            except FileNotFoundError:
                lines = []
            out: list[str] = []
            seen: set[str] = set()
            for ln in lines:
                stripped = ln.strip()
                if not stripped or stripped.startswith("#") or "=" not in stripped:
                    out.append(ln)
                    continue
                key = stripped.split("=", 1)[0].strip()
                if key in wanted:
                    seen.add(key)
                    wanted_val = wanted[key]
                    if stripped != f"{key}={wanted_val}":
                        out.append(f"{key}={wanted_val}")
                    else:
                        out.append(ln)
                elif key.startswith("VPN_TYPE_STATION"):
                    # [roadmap] prune les clés des stations retirées : un
                    # downscale ne doit pas laisser une stack fantôme.
                    continue
                else:
                    out.append(ln)
            for key in sorted(wanted.keys() - seen):
                out.append(f"{key}={wanted[key]}")  # noqa: PERF401
            tmp = env_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write("\n".join(out) + "\n")
            os.replace(tmp, env_path)
            return True
        except OSError as e:
            logger.error("[vpn] _sync_stack_env: cannot write %s: %s", env_path, e)
            return False
        finally:
            _ENV_RW_LOCK.release()

    async def _apply_ovpn_protocol(self, protocol: str, reason: str = "protocol fallback") -> bool:
        """Flip OpenVPN protocol/port without changing VPN_TYPE.

        Cycle complet Q6: udp:1194 → tcp:443 → tcp:8443 → WG (via _auto_flip).
        Writes ``OPENVPN_PROTOCOL``+``OPENVPN_ENDPOINT_PORT`` for all active OV
        stations and recreates them. Logs proto:port à chaque transition.
        """
        rt = get_runtime()
        _ENV_RW_LOCK = rt._ENV_RW_LOCK
        _auth_connect_done = rt._auth_connect_done
        _auth_gate = rt._auth_gate
        asyncio = rt.asyncio
        logger = rt.logger
        os = rt.os
        time = rt.time

        if protocol not in ("udp", "tcp"):
            logger.error("[vpn] _apply_ovpn_protocol: invalid %r", protocol)
            return False
        if self._stack_effective != "openvpn":
            logger.warning("[vpn] _apply_ovpn_protocol: not on OV stack (%s)", self._stack_effective)
            return False
        cur_proto = getattr(self, "_ovpn_protocol_effective", "udp")
        cur_port = getattr(self, "_ovpn_endpoint_port_effective", "1194" if cur_proto == "udp" else "443")
        # Q6: cycle complet udp:1194→tcp:443→tcp:8443 (custom only, nordvpn ignore port)
        if self._config.get("custom_ovpn_file"):
            cur_key = f"{cur_proto}:{cur_port}"
            try:
                cur_idx = self._ovpn_ports.index(cur_key)
            except ValueError:
                cur_idx = 0 if cur_proto == "udp" else 1
                if cur_port == "8443":
                    cur_idx = 2
            nxt = None
            for offset in range(1, len(self._ovpn_ports) + 1):
                cand = self._ovpn_ports[(cur_idx + offset) % len(self._ovpn_ports)]
                cand_proto = cand.split(":")[0]
                if protocol != cur_proto and cand_proto != protocol:
                    continue
                nxt = cand
                break
            if nxt is None:
                nxt = self._ovpn_ports[(cur_idx + 1) % len(self._ovpn_ports)]
            target_proto, target_port_str = nxt.split(":")
            if target_proto == cur_proto and target_port_str == cur_port:
                logger.info("[vpn] ovpn endpoint already %s:%s — no-op", cur_proto, cur_port)
                return True
            protocol = target_proto
        else:
            # nordvpn: protocol toggle only (custom port not allowed)
            if protocol == cur_proto:
                logger.info("[vpn] ovpn protocol already %s — no-op", cur_proto)
                return True
            target_port_str = "1194" if protocol == "udp" else "443"
        # Per-station independent: only this station flips protocol (auto hétérogène)
        stations = [self._station]
        services = [self._compose_service]
        compose_path = self._compose_file_path()
        env_path = os.path.join(os.path.dirname(compose_path), ".env")
        _env_lock_held = False
        try:
            # [P4 race .env] même protection que _apply_stack : la réécriture
            # du .env est atomique (tmp+replace) mais le read-modify-write
            # concurrent avec un autre écrivain perdait des clés.
            _ENV_RW_LOCK.acquire()
            _env_lock_held = True
            data = ""
            try:
                with open(env_path, encoding="utf-8") as f:
                    data = f.read()
            except FileNotFoundError:
                pass
            lines = data.splitlines()
            out = []
            seen = False
            seen_port = False
            per_key = f"OPENVPN_PROTOCOL_STATION{self._station}"
            per_port_key = f"OPENVPN_ENDPOINT_PORT_STATION{self._station}"
            for ln in lines:
                stripped = ln.strip()
                if stripped.startswith(per_key + "="):
                    out.append(f"{per_key}={protocol}")
                    seen = True
                elif self._config.get("custom_ovpn_file") and stripped.startswith(per_port_key + "="):
                    out.append(f"{per_port_key}={target_port_str}")
                    seen_port = True
                elif (
                    stripped.startswith("OPENVPN_PROTOCOL=")
                    and not stripped.startswith("OPENVPN_PROTOCOL_STATION")
                ) or (
                    self._config.get("custom_ovpn_file")
                    and stripped.startswith("OPENVPN_ENDPOINT_PORT=")
                    and not stripped.startswith("OPENVPN_ENDPOINT_PORT_STATION")
                ):
                    out.append(ln)
                else:
                    out.append(ln)
            if not seen:
                out.append(f"{per_key}={protocol}")
            if self._config.get("custom_ovpn_file") and not seen_port:
                out.append(f"{per_port_key}={target_port_str}")
            # Ensure global fallback exists
            if not any(l.strip().startswith("OPENVPN_PROTOCOL=") for l in out):
                out.append(f"OPENVPN_PROTOCOL={protocol}")
            else:
                for i, l in enumerate(out):
                    if l.strip().startswith("OPENVPN_PROTOCOL=") and not l.strip().startswith(
                        "OPENVPN_PROTOCOL_STATION"
                    ):
                        out[i] = f"OPENVPN_PROTOCOL={protocol}"
                        break
            if self._config.get("custom_ovpn_file"):
                if not any(l.strip().startswith("OPENVPN_ENDPOINT_PORT=") for l in out):
                    out.append(f"OPENVPN_ENDPOINT_PORT={target_port_str}")
                else:
                    for i, l in enumerate(out):
                        if l.strip().startswith("OPENVPN_ENDPOINT_PORT=") and not l.strip().startswith(
                            "OPENVPN_ENDPOINT_PORT_STATION"
                        ):
                            out[i] = f"OPENVPN_ENDPOINT_PORT={target_port_str}"
                            break
            tmp = env_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write("\n".join(out) + "\n")
            os.replace(tmp, env_path)
        except OSError as e:
            logger.error("[vpn] _apply_ovpn_protocol: cannot write %s: %s", env_path, e)
            return False
        finally:
            if _env_lock_held:
                _env_lock_held = False
                _ENV_RW_LOCK.release()
        try:
            prev = getattr(self, "_ovpn_protocol_effective", "udp")
            prev_port = getattr(self, "_ovpn_endpoint_port_effective", "1194" if prev == "udp" else "443")
            self._ovpn_protocol_effective = protocol
            self._ovpn_protocol = protocol
            if self._config.get("custom_ovpn_file"):
                self._ovpn_endpoint_port_effective = target_port_str
                self._ovpn_endpoint_port = target_port_str
                with contextlib.suppress(ValueError):
                    self._ovpn_port_idx = self._ovpn_ports.index(f"{protocol}:{target_port_str}")
            # [fiab 09/09] flip = recréation = nouvelle connexion = VRAI AUTH :
            # gate avant le compose, slot libéré dès le compose lancé (le
            # wait_healthy qui suit ne fait que poller).
            await _auth_gate()
            cmd = self._station_compose_command(compose_path, stations)
            cmd += ["up", "-d", "--force-recreate", *sorted(services)]
            env = self._compose_env(stations=stations, stack="openvpn")
            try:
                result = await asyncio.to_thread(self._docker_run, cmd, 300, env=env)
            finally:
                _auth_connect_done()
            if result.returncode != 0:
                self._ovpn_protocol_effective = prev
                self._ovpn_protocol = prev
                if self._config.get("custom_ovpn_file"):
                    self._ovpn_endpoint_port_effective = prev_port
                    self._ovpn_endpoint_port = prev_port
                raise RuntimeError(result.stderr.strip() or result.stdout.strip())
        except Exception as e:
            logger.error("[vpn] _apply_ovpn_protocol: compose failed: %s", e)
            return False
        # Per-station independent: no propagate to siblings (auto hétérogène)
        # Persist selected (global fallback)
        with contextlib.suppress(Exception):
            from config.settings import yaml_set

            yaml_set("ip_rotation", "ovpn_protocol", protocol)
            if self._config.get("custom_ovpn_file"):
                yaml_set("ip_rotation", "ovpn_endpoint_port", target_port_str)
        if self._config.get("custom_ovpn_file"):
            self._flips.append(
                {
                    "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "from": f"openvpn-{prev}:{prev_port}",
                    "to": f"openvpn-{protocol}:{target_port_str}",
                    "reason": reason,
                }
            )
            self._flips = self._flips[-20:]
            logger.warning("[vpn] ovpn endpoint: %s:%s→%s:%s (%s)", prev, prev_port, protocol, target_port_str, reason)
        else:
            self._flips.append(
                {
                    "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "from": f"openvpn-{prev}",
                    "to": f"openvpn-{protocol}",
                    "reason": reason,
                }
            )
            self._flips = self._flips[-20:]
            logger.warning("[vpn] ovpn protocol: %s→%s (%s)", prev, protocol, reason)
        return True

    # ── [PR2 cascade] Per-server technology cascade: WG → OV UDP → OV TCP ──

    def _cascade_start(self) -> None:
        """Begin a per-server cascade: WG failed, try OV UDP then OV TCP.
        Resets the step counter and records the start time."""
        rt = get_runtime()
        logger = rt.logger
        time = rt.time
        self._cascade_step = 0
        self._cascade_started_at = time.monotonic()
        self._cascade_pending_proto = None
        logger.info("[vpn-cascade] starting per-server cascade (WG → OV UDP → OV TCP)")

    def _cascade_elapsed(self) -> float:
        """Seconds since cascade started, or 0 if not active."""
        rt = get_runtime()
        time = rt.time
        if self._cascade_started_at is None:
            return 0.0
        return time.monotonic() - self._cascade_started_at

    def _cascade_is_active(self) -> bool:
        """True while a cascade is in progress and within the time budget."""
        if self._cascade_started_at is None:
            return False
        return self._cascade_elapsed() < self._cascade_max_duration

    def _cascade_next_step(self) -> tuple[str, str | None] | None:
        """Advance to the next cascade step. Returns (stack, protocol) or None
        if the cascade is exhausted or timed out.

        Sequence: OV UDP (step 0) → OV TCP (step 1). After step 1, the
        cascade is done — the caller should escalate (next country / recovery).
        Skips a step whose proto equals the current effective protocol (anti
        ping-pong P2.4 — the initial WG→OV flip already set tcp/udp).
        """
        rt = get_runtime()
        logger = rt.logger
        if not self._cascade_enabled:
            return None
        if not self._cascade_is_active():
            logger.info("[vpn-cascade] timed out after %.0fs — cascade exhausted", self._cascade_elapsed())
            self._cascade_reset()
            return None
        # P2.4: skip proto == effective (avoid udp→tcp→udp ping-pong)
        while self._cascade_step < len(self._cascade_sequence):
            stack, proto = self._cascade_sequence[self._cascade_step]
            eff = getattr(self, "_ovpn_protocol_effective", "udp")
            if proto == eff:
                logger.info("[vpn-cascade] skip step %d proto %s == effective — advancing", self._cascade_step, proto)
                self._cascade_step += 1
                continue
            break
        if self._cascade_step >= len(self._cascade_sequence):
            logger.info(
                "[vpn-cascade] all %d steps exhausted within %.0fs",
                len(self._cascade_sequence),
                self._cascade_elapsed(),
            )
            self._cascade_reset()
            return None
        stack, proto = self._cascade_sequence[self._cascade_step]
        self._cascade_step += 1
        self._cascade_pending_proto = proto
        logger.info(
            "[vpn-cascade] step %d/%d: %s %s (%.0fs elapsed)",
            self._cascade_step,
            len(self._cascade_sequence),
            stack,
            proto,
            self._cascade_elapsed(),
        )
        return (stack, proto)

    def _cascade_reset(self) -> None:
        """Clear cascade state after completion or timeout."""
        self._cascade_step = 0
        self._cascade_started_at = None
        self._cascade_pending_proto = None

    async def set_stack(
        self,
        mode: str,
        propagate: bool = True,
        stations: list[int] | None = None,
        force: bool = False,
    ) -> dict:
        """API entry point (dashboard). mode ∈ {"auto", "wireguard", "openvpn"}.
        For a manual selection: apply it immediately (reason="manual").
        propagate=False → state-only sync (used for the other managers:
        _apply_stack already recreated ALL active containers — a second
        compose call would be a duplicate).
        ``stations`` restreint le flip à ces stations (pas de flip global).
        ``force`` recrée même si l'état mémoire prétend déjà la cible
        (réparation d'une divergence état/conteneur).
        Returns a result dict for the dashboard."""
        rt = get_runtime()
        logger = rt.logger
        if mode not in ("auto", "wireguard", "openvpn"):
            return {"ok": False, "error": f"unknown stack {mode!r}"}
        if mode == "auto":
            # Back to auto: no forced flip — the watchdog policy resumes at
            # the next tick from the current effective stack (WG stays WG).
            self._stack = "auto"
            self._stack_manual = False
            self._auth_failed_window = []
            self._last_auto_flip_at = None
            self.save_state()
            logger.info("[vpn] stack: auto (effective %s, watchdog resumes)", self._stack_effective)
            return {"ok": True, "effective": self._stack_effective}
        if propagate:
            ok = await self._apply_stack(mode, reason="manual", stations=stations, force=force)
            if ok:
                self._stack = mode  # manual selection wins over auto policy
                self._stack_manual = True
                self.save_state()
        else:
            # State-only: station-2 manager mirrors the flip already applied
            # by station 1's _apply_stack (both containers were recreated).
            self._stack = mode
            self._stack_effective = mode
            self._stack_since = self._now_fn()
            self._stack_manual = True
            self._auth_failed_window = []
            self._last_auto_flip_at = None
            self.save_state()
            ok = True
        return {"ok": ok, "effective": self._stack_effective}

    def stack_info(self) -> dict:
        """Snapshot for GET /api/vpn-stack-info (dashboard rendering)."""
        now = self._now_fn()
        return {
            "selected": self._stack,
            "effective": self._stack_effective,
            "ovpn_protocol": getattr(self, "_ovpn_protocol", "udp"),
            "ovpn_protocol_effective": getattr(self, "_ovpn_protocol_effective", "udp"),
            "ovpn_ports": getattr(self, "_ovpn_ports", ["udp:1194", "tcp:443"]),
            "ovpn_port_idx": getattr(self, "_ovpn_port_idx", 0),
            "auto_hetero_boot": getattr(self, "_auto_hetero_boot", False),
            "keys_present": self._wg_key_present(),
            "egress_failures": self._egress_failures,
            "egress_armed": self._egress_failures > 0,
            "wg_egress_ticks": self._auto_wg_egress_ticks,
            "last_conn_failure_at": self._last_conn_failure_at,
            "signal_count": self._conn_failure_signal_count,
            "auth_failed_window": len(self._auth_failed_window),
            "auth_failed_threshold": self._auto_ov_fail_threshold,
            "cooldown_min": self._auto_flip_cooldown_min,
            "stack_since": self._stack_since,
            "flips": self._flips[-5:],
            "control_last_401_at": getattr(self, "_control_last_401_at", None),
            "control_last_error": getattr(self, "_control_last_error", None),
            "socks5_eof_count": getattr(self, "_socks5_eof_count", 0),
            # [Bug #4] flip observability — mirrors get_status for dashboard
            "pending_flip": self._pending_flip,
            "flip_blocked_reason": self._last_flip_blocked_reason,
            "cooldown_remaining_s": (
                0
                if self._last_auto_flip_at is None
                else max(0, int(self._auto_flip_cooldown_min * 60 - (now - self._last_auto_flip_at)))
            ),
            "auth_failed_oldest_age_s": (
                None if not self._auth_failed_window else max(0, int(now - self._auth_failed_window[0]))
            ),
            "wg_key_file": self._wg_key_file,
            "stack_since_age_s": (None if self._stack_since is None else max(0, int(now - self._stack_since))),
            "wg_canary_ok": self._wg_canary_state["ok"],
            "wg_canary_age_s": (
                None if self._wg_canary_state["at"] is None else max(0, int(now - self._wg_canary_state["at"]))
            ),
            # [Bug #3] canary TTL config for dashboard observability
            "wg_canary_fail_ttl": self._WG_CANARY_FAIL_TTL_S,
            "wg_canary_pass_ttl": self._WG_CANARY_PASS_TTL_S,
            "wg_canary_enabled": self._WG_CANARY_ENABLED,
            # [PR2 cascade] Per-server technology cascade state
            "cascade_enabled": self._cascade_enabled,
            "cascade_active": self._cascade_is_active(),
            "cascade_step": self._cascade_step,
            "cascade_elapsed_s": round(self._cascade_elapsed(), 1),
            "cascade_remaining_s": round(max(0.0, self._cascade_max_duration - self._cascade_elapsed()), 1),
            # [cascade intra-OV 05/09] observabilité flip proto sur AUTH_FAILED
            "ov_auth_last_proto": getattr(self, "_ov_auth_last_proto", None),
            "ov_auth_cascade_cooldown_s": float(getattr(self, "_ov_auth_cascade_cooldown_s", 1800.0)),
        }
