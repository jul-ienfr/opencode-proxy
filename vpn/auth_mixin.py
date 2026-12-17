"""[025 T028] Réparation et cooldown AUTH.

Suivi des redémarrages/parks, garde AUTH partagée, réparation auth bornée (_auth_repair_loop, _auth_probe_after_repair),
détection AUTH_FAILED, cooldown et gate auth.
"""

from __future__ import annotations

import asyncio

from vpn._runtime import get_runtime


class VpnAuthMixin:
    """Réparation et cooldown AUTH"""

    # ── [P2] Réparation auth bornée ─────────────────────────────────
    def _note_egress_restart(self, now: float | None = None) -> None:
        ts = self._now_fn() if now is None else float(now)
        self._egress_restart_times.append(ts)
        self._egress_restart_times = [t for t in self._egress_restart_times if ts - t < 3600.0]

    def _egress_restart_budget_ok(self) -> bool:
        try:
            mx = max(1, int(getattr(self._repair_policy, "egress_restart_budget_per_hour", 6)))
        except Exception:
            mx = 6
        now = self._now_fn()
        self._egress_restart_times = [t for t in self._egress_restart_times if now - t < 3600.0]
        return len(self._egress_restart_times) < mx

    def _park_egress(self, cause: str, now: float | None = None) -> None:
        rt = get_runtime()
        VPNState = rt.VPNState
        logger = rt.logger
        ts = self._now_fn() if now is None else float(now)
        _park_s = max(60.0, float(getattr(self._repair_policy, "park_s", 1800.0)))
        self._repair_state.park(self._repair_policy, ts, cause=cause)
        self._parked_until = ts + _park_s
        self._auth_park_until = 0.0
        self._egress_parked = True
        self._egress_dead_since = None
        self._watchdog_last_action = f"egress-parked:{cause}"
        self._error = f"egress parked: {cause}"
        try:
            self._set_status(VPNState.ERROR)
        except Exception:
            pass
        self._mark_pool_parked(cause, _park_s)
        logger.error("[vpn] s%s egress PARKED %.0fs — cause=%s", self._station, _park_s, cause)

    def _note_pool_health(self, ok: bool, cause: str | None = None) -> None:
        rt = get_runtime()
        shared_state = rt.shared_state
        try:
            _pool = getattr(shared_state, "free_ip_pool", None)
            if _pool is not None and hasattr(_pool, "note_station_probe"):
                _pool.note_station_probe(self, bool(ok), cause=cause)
        except Exception:
            pass

    def _mark_pool_repairing(self, cause: str) -> None:
        rt = get_runtime()
        shared_state = rt.shared_state
        try:
            _pool = getattr(shared_state, "free_ip_pool", None)
            if _pool is not None and hasattr(_pool, "mark_station_repairing"):
                _pool.mark_station_repairing(self, cause=cause)
        except Exception:
            pass

    def _mark_pool_parked(self, cause: str, seconds: float) -> None:
        rt = get_runtime()
        shared_state = rt.shared_state
        try:
            _pool = getattr(shared_state, "free_ip_pool", None)
            if _pool is not None and hasattr(_pool, "mark_station_parked"):
                _pool.mark_station_parked(self, cause=cause, seconds=seconds)
        except Exception:
            pass

    def _mark_pool_repaired(self) -> None:
        rt = get_runtime()
        shared_state = rt.shared_state
        try:
            _pool = getattr(shared_state, "free_ip_pool", None)
            if _pool is not None and hasattr(_pool, "mark_station_repaired"):
                _pool.mark_station_repaired(self)
        except Exception:
            pass

    def _record_last_good(self, now: float | None = None) -> None:
        """Mémorise le dernier egress réellement sain (pays/host/IP)."""
        ts = self._now_fn() if now is None else float(now)
        country = getattr(self, "_current_country", None)
        host = getattr(self, "_current_host", None)
        ip = getattr(self, "_current_ip", None)
        if country or host or ip:
            self._last_good_country = str(country) if country else self._last_good_country
            self._last_good_host = str(host) if host else self._last_good_host
            self._last_good_ip = str(ip) if ip else self._last_good_ip
            self._last_good_at = ts
        try:
            self._repair_state.mark_last_good(country=country, host=host, ip=ip, now=ts)
        except Exception:
            pass
        try:
            self.save_state()
        except Exception:
            pass

    def _auth_transport(self) -> str:
        """Transport key used to scope the AUTH guard.

        OpenVPN UDP/TCP and WireGuard are rate-limited independently by
        NordVPN; a pause on one must never freeze the others.
        """

        try:
            stack = str(getattr(self, "_stack_effective", "openvpn") or "openvpn")
            if stack == "wireguard":
                return "wireguard"
            proto = str(getattr(self, "_ovpn_protocol_effective", "udp") or "udp").lower()
            return f"openvpn-{proto if proto in ('udp', 'tcp') else 'udp'}"
        except Exception:
            return "openvpn-udp"

    def _configure_auth_guard(self) -> None:
        """Apply the configured AUTH pause to the shared guard.

        The guard is created at import time with 300/900 s defaults and used
        to ignore ``auth_global_pause_s``. A 15-minute pause froze every
        transport and kept the fleet at 0/6. The configured pause is capped at
        60 s here: a longer pause can only lose uptime, since the per-IP 429
        ledger already protects the quota.
        """
        rt = get_runtime()
        _STATION_AUTH_GUARD = rt._STATION_AUTH_GUARD

        try:
            policy = self._repair_policy
            pause = min(60.0, max(5.0, float(policy.auth_global_pause_s)))
            _STATION_AUTH_GUARD.window_s = max(
                5.0, float(policy.auth_global_window_s)
            )
            _STATION_AUTH_GUARD.min_stations = max(
                2, int(policy.auth_global_min_stations)
            )
            _STATION_AUTH_GUARD.pause_s = pause
            _STATION_AUTH_GUARD.max_pause_s = max(pause, min(60.0, pause * 2.0))
        except Exception:
            pass

    def _auth_global_pause_remaining(self) -> float:
        rt = get_runtime()
        _STATION_AUTH_GUARD = rt._STATION_AUTH_GUARD
        try:
            return float(_STATION_AUTH_GUARD.remaining(self._now_fn()))
        except Exception:
            return 0.0

    def _all_peers_auth_failed(self) -> bool:
        """True si toutes les stations actives sont en AUTH_FAILED (credentials)."""
        try:
            import shared_state as _ss

            peers = [
                m
                for m in (getattr(_ss, "vpn_managers", None) or [])
                if m is not None and not getattr(m, "_disabled", False)
            ]
            if len(peers) < 2:
                return False
            active = [m for m in peers if getattr(m, "_enabled", True)]
            if len(active) < 2:
                return False
            return all(bool(getattr(m, "_auth_failed", False)) for m in active)
        except Exception:
            return False

    def _park_auth(self, cause: str, now: float | None = None) -> None:
        rt = get_runtime()
        VPNState = rt.VPNState
        logger = rt.logger
        ts = self._now_fn() if now is None else float(now)
        self._repair_state.park(self._repair_policy, ts, cause=cause)
        self._auth_park_until = ts + max(30.0, float(self._repair_policy.park_s))
        self._parked_until = self._auth_park_until
        self._auth_next_retry_at = self._auth_park_until
        self._auth_failed = True
        self._repairing = False
        self._egress_parked = False
        self._watchdog_last_action = f"parked:{cause}"
        self._error = f"station parked: {cause}"
        self._mark_pool_parked(cause, float(self._repair_policy.park_s))
        try:
            self._set_status(VPNState.ERROR)
        except Exception:
            pass
        logger.error(
            "[vpn] s%s PARKED %.0fs — cause=%s (action requise)",
            self._station,
            self._repair_policy.park_s,
            cause,
        )

    async def _stop_service(self) -> None:
        """Arrêt RÉEL du service (pas un sleep proxy) — le conteneur ne doit
        plus renvoyer d'AUTH pendant la fenêtre de silence."""
        rt = get_runtime()
        VPNState = rt.VPNState
        asyncio = rt.asyncio
        self._docker_op_begin()
        try:
            compose_file = self._compose_file_path()
            result = await asyncio.to_thread(
                self._docker_run,
                ["compose", "-f", compose_file, "stop", self._compose_service],
                120,
                env=self._compose_env(),
            )
            if result.returncode != 0:
                raise RuntimeError(
                    f"compose stop failed: {result.stderr.strip() or result.stdout.strip()}"
                )
            try:
                self._set_status(VPNState.DISCONNECTED)
            except Exception:
                pass
        finally:
            self._docker_op_end()

    async def _pin_last_good(self) -> bool:
        """Re-pin le dernier pays sain si disponible."""
        rt = get_runtime()
        logger = rt.logger
        country = self._last_good_country or getattr(self, "_current_country", None)
        if not country:
            return False
        try:
            ok = await self._control_pin_country(str(country), timeout=30.0, catchup=5.0)
        except Exception:
            ok = False
        if ok:
            logger.info("[vpn] s%s auth repair: re-pin last good country=%s", self._station, country)
        return bool(ok)

    def _launch_auth_repair(self, cause: str = "auth_throttle") -> None:
        """Démarre le worker de réparation auth (single-flight)."""
        rt = get_runtime()
        asyncio = rt.asyncio
        if not self._station_repair_enabled:
            return
        task = self._auth_repair_task
        if task is not None and not task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._credentials_suspect = cause == "credentials"
        self._mark_pool_repairing(cause)
        self._auth_repair_task = loop.create_task(self._auth_repair_loop(cause))

    async def _auth_repair_loop(self, cause: str) -> None:
        """Applique la séquence auth du plan, sans dépasser les budgets."""
        rt = get_runtime()
        PARK = rt.PARK
        PIN_LAST_GOOD = rt.PIN_LAST_GOOD
        RECREATE = rt.RECREATE
        RESTART = rt.RESTART
        STACK = rt.STACK
        STOP = rt.STOP
        _STATION_AUTH_GUARD = rt._STATION_AUTH_GUARD
        _auth_connect_done = rt._auth_connect_done
        _auth_gate = rt._auth_gate
        logger = rt.logger
        try:
            while not getattr(self, "_closing", False):
                now = self._now_fn()
                if self._credentials_suspect:
                    self._park_auth("credentials", now)
                    return
                if self._all_peers_auth_failed():
                    self._credentials_suspect = True
                    self._park_auth("credentials", now)
                    return
                if self._auth_park_until > now:
                    await self._repair_sleep(min(30.0, self._auth_park_until - now))
                    continue
                if not self._auth_failed:
                    # Le tunnel a guéri pendant l'attente.
                    self._repair_state.note_success(now)
                    return
                if not self._repair_state.due(now):
                    wait = min(30.0, max(0.1, self._repair_state.next_retry_at - now))
                    await self._repair_sleep(wait)
                    continue
                _transport = self._auth_transport()
                if not _STATION_AUTH_GUARD.allow_probe(
                    self._station, now, transport=_transport
                ):
                    wait = min(
                        30.0,
                        max(
                            0.1,
                            _STATION_AUTH_GUARD.remaining(now, transport=_transport),
                        ),
                    )
                    await self._repair_sleep(wait)
                    continue
                action = self._repair_state.plan(self._repair_policy, now)
                if action.action == PARK:
                    self._park_auth(cause or "auth_throttle", now)
                    return
                logger.info(
                    "[vpn] s%s auth repair attempt=%d action=%s delay=%.0fs cause=%s",
                    self._station,
                    action.attempt,
                    action.action,
                    action.delay_s,
                    cause,
                )
                healed = False
                self._repairing = True
                try:
                    async with self._lock:
                        if action.action == RESTART:
                            await _auth_gate(self._docker_container)
                            try:
                                await self._docker_restart()
                            finally:
                                _auth_connect_done()
                            await self._wait_healthy(timeout=60)
                        elif action.action == STOP:
                            await self._stop_service()
                            await self._repair_sleep(max(0.0, action.delay_s))
                            await _auth_gate(self._docker_container)
                            try:
                                await self._ensure_container()
                            finally:
                                _auth_connect_done()
                            await self._wait_healthy(timeout=120)
                        elif action.action == PIN_LAST_GOOD:
                            await self._pin_last_good()
                            await _auth_gate(self._docker_container)
                            try:
                                await self._ensure_container()
                            finally:
                                _auth_connect_done()
                            await self._wait_healthy(timeout=120)
                        elif action.action == RECREATE:
                            await _auth_gate(self._docker_container)
                            try:
                                await self._ensure_container(force_recreate=True)
                            finally:
                                _auth_connect_done()
                            await self._wait_healthy(timeout=120)
                        elif action.action == STACK:
                            target = (
                                "openvpn" if getattr(self, "_stack_effective", None) == "wireguard" else "wireguard"
                            )
                            await self._apply_stack(target, reason="auth repair", auto=True, stations=[self._station])
                        healed = await self._auth_probe_after_repair()
                except Exception as exc:
                    self._repair_state.note_failure(f"{type(exc).__name__}: {exc}", self._now_fn())
                finally:
                    self._repairing = False
                    self._repair_state.note_attempt(action, self._now_fn())
                if healed:
                    self._auth_repair_succeeded()
                    return
                self._repair_state.note_failure(
                    self._repair_state.last_error or "auth-still-failing",
                    self._now_fn(),
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("[vpn] s%s auth repair crashed: %s", self._station, exc)
        finally:
            self._auth_repair_task = None

    async def _auth_probe_after_repair(self) -> bool:
        """Vérifie auth + egress réel avant de considérer la station réparée."""
        try:
            started_at = await self._wait_healthy(timeout=60)
        except Exception:
            return False
        if not started_at:
            return False
        try:
            if await self._check_auth_failed(started_at):
                return False
            if not await self._probe_tunnel_light():
                return False
        except Exception:
            return False
        return True

    def _auth_repair_succeeded(self) -> None:
        rt = get_runtime()
        VPNState = rt.VPNState
        _STATION_AUTH_GUARD = rt._STATION_AUTH_GUARD
        logger = rt.logger
        now = self._now_fn()
        self._auth_failed = False
        self._server_issue = False
        self._credentials_suspect = False
        self._egress_parked = False
        self._auth_park_until = 0.0
        self._parked_until = 0.0
        self._auth_next_retry_at = 0.0
        self._auth_cool_until = 0.0
        self._auth_grace_until = 0.0
        self._repair_state.note_success(now)
        self._record_last_good(now)
        try:
            self._auth_fail_times.clear()
            self._auth_failed_window.clear()
        except Exception:
            pass
        try:
            _STATION_AUTH_GUARD.clear()
        except Exception:
            pass
        try:
            self._note_effective_ok()
            self._set_status(VPNState.CONNECTED)
        except Exception:
            pass
        self._mark_pool_repaired()
        self._note_pool_health(True, cause="auth-repaired")
        self._watchdog_last_action = "auth-repaired"
        logger.warning("[vpn] s%s auth repair SUCCESS — restored", self._station)
        try:
            self.save_state()
        except Exception:
            pass

    async def _check_auth_failed(self, started_at: str = "", text: str | None = None) -> bool:
        """Scan container logs for AUTH_FAILED (OpenVPN auth rejection).

        RECOVERY-AWARE ([incident 17/08]: gluetun's OpenVPN retry loop logs
        an AUTH_FAILED push then lands on a working server and prints
        "Initialization Sequence Completed" — the failure is recovered, not
        live. An AUTH_FAILED before the LAST successful sequence is stale
        and must not flip the state to ERROR; only an AUTH_FAILED AFTER the
        last success (or with no success at all) is a live rejection. This
        also covers the old StartedAt-bounding case: a pre-restart failure
        in the window is likewise followed by a success after the restart.
        Falls back to a 10-minute window when the start time is unknown.
        [v10 §14.1.10] ``text`` pré-fetché par refresh_status → un SEUL docker
        logs par tick pour auth+server_issue (budget subprocess ÷2).
        """
        rt = get_runtime()
        VPNState = rt.VPNState
        _STATION_AUTH_GUARD = rt._STATION_AUTH_GUARD
        _extract_current_hostname = rt._extract_current_hostname
        asyncio = rt.asyncio
        logger = rt.logger
        if text is None:
            since = started_at if started_at else "10m"
            result = await asyncio.to_thread(
                self._docker_run, ["logs", "--since", since, "--tail", "2000", self._docker_container], 30
            )
            if result.returncode != 0:
                return False
            text = result.stdout
        if "AUTH_FAILED" not in text and "auth failed" not in text.lower():
            return False  # never auth-failed
        # Recovered tunnel: the last logged openvpn success supersedes the
        # last AUTH_FAILED. rfind on the chunk is cheap (str scan).
        if text.rfind("Initialization Sequence Completed") < text.rfind("AUTH_FAILED"):
            # [P0.5] Le scan relit la MÊME queue de logs toutes les ~20 s : sur
            # un tunnel CONNECTED, la même ligne AUTH_FAILED ne doit pas être
            # recomptée (elle gonflait le blacklist et les logs sans tentative
            # réelle). Une nouvelle ligne (ou un tunnel down) passe normalement.
            _last_line = ""
            for _ln in reversed(text.splitlines()):
                if "AUTH_FAILED" in _ln or "auth failed" in _ln.lower():
                    _last_line = _ln.strip()
                    break
            _fp = hash(_last_line or text[-500:])
            _now = self._now_fn()
            # `_status` peut être CONNECTING/DEGRADED alors que l'egress est
            # déjà sain (s3/s6 observés) : l'egress full suffit à qualifier la
            # ligne de stale.
            _egress_ok = str(getattr(self, "_egress_state", "") or "") == "tunnel_up_full"
            if (
                (self._status == VPNState.CONNECTED or _egress_ok)
                and _fp == self._last_auth_line_fp
                and (_now - self._last_auth_line_at) < 600.0
            ):
                return False
            self._last_auth_line_fp = _fp
            self._last_auth_line_at = _now
            # [P0.5] Hôte déjà blacklisté : le scan suivant relit la même
            # queue de logs. Ne pas ré-incrémenter le TTL ni réécrire le
            # warning à chaque tick (41 lignes/2 min observées).
            _host_now = _extract_current_hostname(text) or ""
            if _host_now and self._host_blacklisted(_host_now):
                # Hôte déjà blacklisté : la ligne est stale, ne PAS signaler
                # « auth live » (sinon le watchdog relance → boucle).
                return False
            # [plan 18/08] LIVE rejection (after the last success) — blacklist
            # the current hostname for fast-pin (Phase 1c). Recorded only
            # here, where live-ness is already established: an AUTH_FAILED
            # superseded by a success must never poison the blacklist.
            self._record_auth_failure(text)
            self._note_pool_health(False, cause="auth")
            # [P2] Garde auth globale : 2+ stations dans la fenêtre → une
            # seule probe autorisée, pause 5 min puis 15 min.
            try:
                if _STATION_AUTH_GUARD.note_failure(
                    self._station, self._now_fn(), transport=self._auth_transport()
                ):
                    _pause = _STATION_AUTH_GUARD.remaining(
                        self._now_fn(), transport=self._auth_transport()
                    )
                    self._auth_global_pause_until = self._now_fn() + _pause
                    logger.warning(
                        "[vpn] auth storm détectée — pause %.0fs sur %s, une seule probe autorisée (s%s)",
                        _pause,
                        self._auth_transport(),
                        self._station,
                    )
            except Exception:
                pass
            # [plan 18/08 §3c] auto-mode counter: sliding 30-min window of
            # LIVE rejections (threshold in config: auto_ov_fail_threshold).
            # Monotonic timestamps; pruned lazily by _auto_flip_decision.
            self._auth_failed_window.append(self._now_fn())
            # [graceful-aurora LOT C] compteur glissant local + cooldown +
            # changement de serveur (best-effort, jamais de raise ici : un
            # scan de logs ne doit jamais casser son appelant).
            try:
                self._note_live_auth(text)
            except Exception:
                pass
            return True
        return False

    # ── [graceful-aurora LOT C] Cooldown AUTH local ───────────────

    def _prune_auth_times(self) -> list:
        """Fenêtre glissante des AUTH live (mémoire seule, jamais disque)."""
        try:
            win = float(getattr(self, "_ov_auth_window_s", 1800.0))
        except Exception:
            win = 1800.0
        try:
            now = self._now_fn()
            store = getattr(self, "_auth_fail_times", None)
            if store is None:
                return []
            kept = [t for t in store if now - t <= win]
            try:
                store.clear()
                store.extend(kept)
            except Exception:
                pass
            return kept
        except Exception:
            return []

    def _auth_cooling(self) -> bool:
        """True pendant le cooldown AUTH local (LOT C)."""
        try:
            return self._now_fn() < float(getattr(self, "_auth_cool_until", 0.0))
        except Exception:
            return False

    def _auth_cool_remaining_s(self) -> int:
        try:
            rem = float(getattr(self, "_auth_cool_until", 0.0)) - self._now_fn()
            return max(0, int(rem))
        except Exception:
            return 0

    def _note_live_auth(self, text: str) -> None:
        """Alimente le cooldown local + le changement de serveur immédiat.

        - ≥ ``ov_auth_station_threshold`` AUTH / ``ov_auth_window_s`` →
          ``_auth_cool_until = now + ov_auth_cool_s`` (le pilotage proxy se
          tait, la renégo openvpn spontanée continue).
        - 3ᵉ AUTH consécutive sur le MÊME hostname → blacklist TTL
          ``ov_auth_host_blacklist_min`` + flag ``_auth_repin_needed`` (le
          watchdog re-pinne un autre host du même pays via le chemin
          control-server existant — jamais de flip UDP↔TCP/WG ici).
        - Rafale (≥ 3 AUTH / 5 min) → backoff piloté ``ov_auth_backoff_s``
          (×2 plafonné ``ov_auth_backoff_max_s``), TOUJOURS cumulé avec le
          throttle global (jamais de contournement de ``_auth_gate``)."""
        rt = get_runtime()
        _extract_current_hostname = rt._extract_current_hostname
        logger = rt.logger
        time = rt.time
        now = self._now_fn()
        store = getattr(self, "_auth_fail_times", None)
        if store is not None:
            try:
                store.append(now)
            except Exception:
                pass
        recent = self._prune_auth_times()
        try:
            thr = int(getattr(self, "_ov_auth_station_threshold", 5))
        except Exception:
            thr = 5
        if len(recent) >= thr and not self._auth_cooling():
            try:
                cool = float(getattr(self, "_ov_auth_cool_s", 300.0))
            except Exception:
                cool = 300.0
            self._auth_cool_until = now + cool
            logger.warning(
                "[vpn] AUTH burst local (%d/%ds, seuil %d) — auth_cooling %.0fs "
                "(pilotage gelé, renégo spontanée libre)",
                len(recent),
                int(getattr(self, "_ov_auth_window_s", 1800.0)),
                thr,
                cool,
            )
        # Backoff piloté sur rafale (≥ 3 / 5 min).
        try:
            burst = sum(1 for t in recent if now - t <= 300.0)
        except Exception:
            burst = 0
        if burst >= 3:
            try:
                base = float(getattr(self, "_ov_auth_backoff_s", 90.0))
                cap = float(getattr(self, "_ov_auth_backoff_max_s", 600.0))
                prev = float(getattr(self, "_auth_backoff_delay", 0.0) or 0.0)
                self._auth_backoff_delay = min(cap, max(base, prev * 2.0 if prev else base))
            except Exception:
                pass
        # 3ᵉ AUTH consécutive sur le même host → changement de serveur.
        try:
            host = _extract_current_hostname(text)
        except Exception:
            host = None
        if host:
            try:
                if host == getattr(self, "_auth_last_host", None):
                    self._auth_consec_count = int(getattr(self, "_auth_consec_count", 1)) + 1
                else:
                    self._auth_last_host = host
                    self._auth_consec_count = 1
                if int(getattr(self, "_auth_consec_count", 0)) >= 3:
                    ttl_min = float(getattr(self, "_ov_auth_host_blacklist_min", 60.0))
                    entry = getattr(self, "_failed_hosts", {}).get(host)
                    if entry is None:
                        entry = {"failures": 0, "first_failed_at": time.time(), "bad_until": 0.0}
                        self._failed_hosts[host] = entry
                    entry["bad_until"] = time.time() + max(60.0, ttl_min * 60.0)
                    self._auth_repin_needed = True
                    logger.warning(
                        "[vpn] 3× AUTH consécutives sur %s — host blacklisté (%.0f min), re-pin autre host demandé",
                        host,
                        ttl_min,
                    )
            except Exception:
                pass

    def _check_auth_cooldown_gate(self) -> None:
        """Lève AuthCoolingDownError si la station est en auth_cooling."""
        rt = get_runtime()
        AuthCoolingDownError = rt.AuthCoolingDownError
        if self._auth_cooling():
            raise AuthCoolingDownError(
                f"auth-cooling station (encore {self._auth_cool_remaining_s()}s) — "
                "renégo spontanée libre, pilotage gelé"
            )
