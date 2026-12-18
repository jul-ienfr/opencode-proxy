"""[025 T028] Persistance de l'état VPN.

Chemin de l'état, sauvegarde synchrone/asynchrone/débouncée et restauration load_state.
"""

from __future__ import annotations

import contextlib

from vpn._mixin_base import VpnMixinBase
from vpn._runtime import get_runtime


class VpnStateMixin(VpnMixinBase):
    """Persistance de l'état VPN"""

    # ── State persistence ──────────────────────────────────────

    def _get_state_path(self) -> str:
        """Return path to the VPN state file (per-station: station 2 keeps
        its own history/circuit breaker in logs/vpn_state2.json)."""
        return self._state_file

    def _save_state_sync(self):
        """[P5.4] Coeur synchrone de save_state — I/O fichier pur (copy2+dump).

        L'écriture reste atomique tmp+replace ; seul ce coût est déporté
        via `to_thread` par le wrapper debouncé `save_state`."""
        rt = get_runtime()
        json = rt.json
        logger = rt.logger
        os = rt.os
        shutil = rt.shutil
        time = rt.time
        try:
            state = {
                "ip_history": self._ip_history,
                "total_switches": self._total_switches,
                "circuit_breaker": self._circuit_breaker.get_status(),
                "current_ip": self._current_ip,
                "identity_index": self._identity_index,
                "current_country": self._current_country,
                # [plan 18/08] hostname blacklist (wall-clock TTL)
                "failed_hosts": self._failed_hosts,
                # [plan 18/08 §3b] stack selection + flip journal (cap 20)
                "stack": self._stack,
                "stack_manual": bool(getattr(self, "_stack_manual", False)),
                # [audit 2026-09-09] stack_effective persistée : au boot, la
                # mémoire (vpn_state{n}.json) doit primer sur le .env quand le
                # conteneur RÉEL la confirme. Le .env est un cache d'intention
                # (écrit par _apply_stack/_apply_ovpn_protocol) mais les flips
                # per-station auto-hétéro / cascades proto ne le re-sync pas
                # toujours — d'où des rm -f de tunnels SAINS au reboot
                # (s1/s3/s5 recréés inutilement, cf. debug.log 09:17/09:49).
                "stack_effective": getattr(self, "_stack_effective", None),
                "ovpn_protocol": getattr(self, "_ovpn_protocol", "udp"),
                "ovpn_protocol_effective": getattr(self, "_ovpn_protocol_effective", "udp"),
                "ovpn_endpoint_port": getattr(self, "_ovpn_endpoint_port", "1194"),
                "ovpn_endpoint_port_effective": getattr(self, "_ovpn_endpoint_port_effective", "1194"),
                "auto_hetero_boot": getattr(self, "_auto_hetero_boot", False),
                "flips": self._flips,
                # [P2] dernier bon serveur + état de réparation (park/retry).
                "last_good": {
                    "country": getattr(self, "_last_good_country", None),
                    "host": getattr(self, "_last_good_host", None),
                    "ip": getattr(self, "_last_good_ip", None),
                    "at": getattr(self, "_last_good_at", 0.0),
                },
                "repair_state": {
                    "attempt": int(getattr(self._repair_state, "attempt", 0)),
                    "parked_remaining_s": max(
                        0.0,
                        float(getattr(self._repair_state, "parked_until", 0.0))
                        - self._now_fn(),
                    ),
                    "next_retry_in_s": max(
                        0.0,
                        float(getattr(self._repair_state, "next_retry_at", 0.0))
                        - self._now_fn(),
                    ),
                    "last_error": getattr(self._repair_state, "last_error", None),
                    "repair_successes": int(getattr(self._repair_state, "repair_successes", 0)),
                    "repair_failures": int(getattr(self._repair_state, "repair_failures", 0)),
                    "action_required": bool(getattr(self._repair_state, "action_required", False)),
                },
                "saved_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            state_path = self._get_state_path()
            os.makedirs(os.path.dirname(state_path), exist_ok=True)
            # [plan 18/08 §4.1] last-good copy BEFORE the overwrite.
            if os.path.exists(state_path):
                shutil.copy2(state_path, state_path + ".bak")
            tmp_path = state_path + ".tmp"
            with open(tmp_path, "w") as f:
                json.dump(state, f, indent=2)
            os.replace(tmp_path, state_path)
            logger.debug("[vpn] state saved to %s", state_path)
        except Exception as e:
            logger.debug("[vpn] failed to save state: %s", e, exc_info=True)

    async def _save_state_async(self):
        """[P5.4] Offload file I/O hors boucle via to_thread."""
        rt = get_runtime()
        asyncio = rt.asyncio
        time = rt.time
        with contextlib.suppress(Exception):
            await asyncio.to_thread(self._save_state_sync)
            self._save_state_last = time.monotonic()

    async def _save_state_debounced(self, delay: float):
        rt = get_runtime()
        asyncio = rt.asyncio
        await asyncio.sleep(delay)
        await self._save_state_async()

    def save_state(self):
        """Persist IP history, stats, and circuit breaker state to disk.

        Atomic write ([20]): temp file + os.replace, so a crash mid-write
        can never leave a truncated state file. [plan 18/08 §4.1] the
        current on-disk state is copied to ``*.bak`` (last-good) BEFORE the
        overwrite, so a corrupted/empty write still leaves a recoverable
        previous snapshot. Failures are logged with traceback but never
        raised: saving must stay non-fatal for the runtime.

        [P5.4 perf] débouncé (1s) + offloadé `to_thread` — le coût boucle
        copy2+dump est déporté ; l'écriture reste atomique tmp+replace.
        Appels sans boucle (tests) → fallback sync immédiat.
        """
        rt = get_runtime()
        asyncio = rt.asyncio
        time = rt.time
        under_test = rt.under_test
        # [tests] en pytest, le save doit être synchrone pour que les assertions sur le fichier passent
        if under_test():
            self._save_state_sync()
            self._save_state_last = time.monotonic()
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # Hors boucle (tests, boot synchrone) — fallback sync direct
            self._save_state_sync()
            self._save_state_last = time.monotonic()
            return
        now = time.monotonic()
        # Coalesce si une sauvegarde est déjà en attente dans la fenêtre
        if self._save_state_task is not None and not self._save_state_task.done():
            return
        remaining = self._save_state_debounce - (now - self._save_state_last)
        if remaining > 0:
            self._save_state_task = loop.create_task(self._save_state_debounced(remaining))
        else:
            self._save_state_task = loop.create_task(self._save_state_async())

    def load_state(self):
        """Load persisted state from disk."""
        rt = get_runtime()
        _normalize_country = rt._normalize_country
        json = rt.json
        logger = rt.logger
        os = rt.os
        time = rt.time
        try:
            state_path = self._get_state_path()
            if not os.path.exists(state_path):
                return
            try:
                with open(state_path) as f:
                    state = json.load(f)
            except (json.JSONDecodeError, OSError) as _corrupt:
                # [plan v10 §14.3.7] le .bak last-good (écrit AVANT chaque
                # overwrite §4.1) n'était JAMAIS tenté au chargement : une
                # corruption du fichier principal persistait jusqu'au
                # prochain save réussi. Fallback last-good maintenant.
                bak = state_path + ".bak"
                logger.warning("[vpn] state corrupt (%s) — retry last-good %s", _corrupt, bak)
                with open(bak) as f:
                    state = json.load(f)
            self._ip_history = state.get("ip_history", [])
            self._total_switches = state.get("total_switches", 0)
            # Restore identity index with clamp (config may have shrunk)
            self._identity_index = state.get("identity_index", 0) % len(self._identity_profiles)
            # Restore circuit breaker state ([20]): an open breaker survives a
            # restart. get_status() saves failures/state but no opened_at, so
            # a restored open breaker goes half-open immediately — intended
            # (a reboot is a natural recovery attempt).
            cb = state.get("circuit_breaker")
            if isinstance(cb, dict):
                self._circuit_breaker._servers = {
                    k: {
                        "failures": v.get("failures", 0),
                        "opened_at": v.get("opened_at", 0),
                        "state": v.get("state", "closed"),
                    }
                    for k, v in cb.items()
                    if isinstance(v, dict)
                }
            # Restore the last known IP so a fresh start doesn't show "unknown"
            self._current_ip = state.get("current_ip") or self._current_ip
            # Fail-open: a persisted country is only a hint — the next pin
            # advances the cursor anyway, and an empty/unknown value falls
            # back to None (no country labeled until the next pin).
            # Normalized [incident 17/08]: a stale "Czechia"/"United_Kingdom"
            # persisted before the name fix must not label the dashboard or
            # skew the nxt == _current_country comparison.
            restored_country = state.get("current_country")
            # [2026-11-03 any-country] With country rotation ON, the persisted
            # country is only the LAST pin, not the live egress. Restoring it
            # blindly is what kept the dashboard on Angola/Afghanistan/Guyana
            # after server_countries had already changed. The next rotation
            # re-pins and re-derives the label; until then None is honest.
            if (
                isinstance(restored_country, str)
                and restored_country
                and not self._country_rotation
            ):
                self._current_country = _normalize_country(restored_country)
            else:
                self._current_country = None
            # [plan 18/08] Restore the hostname blacklist; prune entries whose
            # 24 h window has passed (wall-clock epoch, monotonic-independent).
            now = time.time()
            self._failed_hosts = {
                k: v
                for k, v in state.get("failed_hosts", {}).items()
                if isinstance(v, dict) and v.get("bad_until", 0) > now
            }
            # [plan 18/08 §3b] Restore the stack selection (auto default) and
            # the flip journal. Restoring the selection across restarts is
            # what makes the GUI choice persistent without touching .env;
            # effective stays as computed at init (WG if keys present else
            # OV) — the watchdog reconciles auto at the next tick.
            restored_stack = state.get("stack")
            _restored_manual = bool(state.get("stack_manual", False))
            if restored_stack in ("auto", "wireguard", "openvpn"):
                # Choix manuel per-station explicite (stack_manual=True) :
                # on le restaure même sous config auto. Les anciens états
                # sans drapeau restent ignorés (un flip one-off ne doit pas
                # verrouiller la station pour toujours).
                if self._stack == "auto" and restored_stack != "auto":
                    if _restored_manual and (restored_stack != "wireguard" or self._wg_key_present()):
                        self._stack = restored_stack
                        self._stack_manual = True
                        self._stack_effective = restored_stack
                        logger.info(
                            "[vpn] state stack %s restored (manual, effective %s)",
                            restored_stack,
                            self._stack_effective,
                        )
                    else:
                        logger.info(
                            "[vpn] state stack %s ignored — config is auto (legacy or key missing, effective %s)",
                            restored_stack,
                            self._stack_effective,
                        )
                else:
                    self._stack = restored_stack
                    self._stack_manual = _restored_manual if restored_stack != "auto" else False
            # [audit 2026-09-09] stack_effective restaurée (flotte mixte auto) :
            # _stack reste "auto" (le mode choisi) mais l'EFFECTIVE — posée par
            # apply_mixed_slot() au boot précédent ou par un flip auto — est
            # rejouée telle quelle, SANS toucher au .env. Le reconcile boot
            # (reconcile_orphan_containers) la CONFIRME contre le conteneur
            # réel (voir règle keep) : mémoire + réalité concordantes ⇒ le
            # .env stale ne peut plus faire rm -f un tunnel sain.
            _restored_eff = state.get("stack_effective")
            if (
                self._stack == "auto"
                and _restored_eff in ("wireguard", "openvpn")
                and getattr(self, "_stack_effective", None) != _restored_eff
            ):
                logger.info(
                    "[vpn] state stack_effective %s restored (init said %s)",
                    _restored_eff,
                    getattr(self, "_stack_effective", None),
                )
                self._stack_effective = _restored_eff
            # OV protocol/port persistence (udp/tcp + 1194/443/8443)
            _rp = state.get("ovpn_protocol")
            if _rp in ("udp", "tcp"):
                self._ovpn_protocol = _rp
            _rpe = state.get("ovpn_protocol_effective")
            if _rpe in ("udp", "tcp"):
                self._ovpn_protocol_effective = _rpe
            _rpep = state.get("ovpn_endpoint_port")
            if _rpep in ("1194", "443", "8443", 1194, 443, 8443):
                self._ovpn_endpoint_port = str(_rpep)
            _rpepe = state.get("ovpn_endpoint_port_effective")
            if _rpepe in ("1194", "443", "8443", 1194, 443, 8443):
                self._ovpn_endpoint_port_effective = str(_rpepe)
            # hetero-boot flag
            _rhetero = state.get("auto_hetero_boot")
            if isinstance(_rhetero, bool):
                self._auto_hetero_boot = _rhetero
            restored_flips = state.get("flips")
            if isinstance(restored_flips, list):
                self._flips = [f for f in restored_flips if isinstance(f, dict)][-20:]
            # [P2] dernier bon serveur + reprise du park/retry (durées
            # relatives : les timestamps monotonic ne survivent pas au boot).
            _lg = state.get("last_good")
            if isinstance(_lg, dict):
                self._last_good_country = _lg.get("country") or self._last_good_country
                self._last_good_host = _lg.get("host") or self._last_good_host
                self._last_good_ip = _lg.get("ip") or self._last_good_ip
                try:
                    self._last_good_at = float(_lg.get("at", 0.0) or 0.0)
                except (TypeError, ValueError):
                    self._last_good_at = 0.0
                self._repair_state.mark_last_good(
                    country=self._last_good_country,
                    host=self._last_good_host,
                    ip=self._last_good_ip,
                    now=self._now_fn(),
                )
            _rs = state.get("repair_state")
            if isinstance(_rs, dict):
                try:
                    self._repair_state.attempt = max(0, int(_rs.get("attempt", 0) or 0))
                    _park_rem = max(0.0, float(_rs.get("parked_remaining_s", 0.0) or 0.0))
                    _retry_rem = max(0.0, float(_rs.get("next_retry_in_s", 0.0) or 0.0))
                    if _park_rem > 0:
                        self._repair_state.parked_until = self._now_fn() + min(
                            _park_rem, float(self._repair_policy.park_s)
                        )
                        self._auth_park_until = self._repair_state.parked_until
                    if _retry_rem > 0:
                        self._repair_state.next_retry_at = self._now_fn() + min(_retry_rem, 3600.0)
                    self._repair_state.last_error = _rs.get("last_error")
                    self._repair_state.repair_successes = max(
                        0, int(_rs.get("repair_successes", 0) or 0)
                    )
                    self._repair_state.repair_failures = max(
                        0, int(_rs.get("repair_failures", 0) or 0)
                    )
                    self._repair_state.action_required = bool(_rs.get("action_required", False))
                except (TypeError, ValueError):
                    pass
            logger.info(
                "[vpn] state loaded: %d IPs in history, %d total switches",
                len(self._ip_history),
                self._total_switches,
            )
        except Exception as e:
            logger.debug("[vpn] failed to load state: %s", e)
