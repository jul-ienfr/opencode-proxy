"""[025 T028] Slots mixtes et décision d'auto-flip.

Historique serveurs récents, mode mixte (wireguard/openvpn), décision d'auto-flip et flip d'urgence.
"""

from __future__ import annotations

import contextlib

from vpn._mixin_base import VpnMixinBase
from vpn._runtime import get_runtime


class VpnAutoFlipMixin(VpnMixinBase):
    """Slots mixtes et décision d'auto-flip"""

    def _server_recent(self, host: str) -> bool:
        rt = get_runtime()
        VPNManager = rt.VPNManager
        time = rt.time
        ts = VPNManager._recent_servers.get(host)
        if ts is None:
            return False
        if (time.monotonic() - ts) < self._server_cooldown_s:
            return True
        del VPNManager._recent_servers[host]  # expired -> prune (avoid growth)
        return False

    def _record_used_server(self, host: str) -> None:
        rt = get_runtime()
        VPNManager = rt.VPNManager
        logger = rt.logger
        time = rt.time
        VPNManager._recent_servers[host] = time.monotonic()
        logger.debug(
            "[recently-used] s%s server %s marked used (cooldown %ds)",
            self._station,
            host,
            self._server_cooldown_s,
        )

    # ------------------------------------------------------------------
    # [plan 18/08 §3b/3c] Stack selector (auto / wireguard / openvpn)
    # ------------------------------------------------------------------

    # ── [O3-mixed — audit 2026-09-08] flotte hétérogène déterministe ──

    _MIXED_SLOTS = ("wireguard", "openvpn-tcp", "openvpn-udp")

    def _mixed_active(self) -> bool:
        """Flotte mixte : mode auto + auto_mixed_stacks (défaut true, O3)."""
        try:
            return str(getattr(self, "_stack", "auto") or "auto").strip().lower() == "auto" and bool(
                getattr(self, "_auto_mixed_stacks", True)
            )
        except Exception:
            return False

    def _mixed_slot(self) -> str:
        """Slot déterministe de la station : (n-1) mod 3.

        s1/s4/… → wireguard, s2/s5/… → openvpn-tcp, s3/s6/… → openvpn-udp.
        """
        try:
            return self._MIXED_SLOTS[(int(getattr(self, "_station", 1)) - 1) % 3]
        except Exception:
            return "openvpn-udp"

    def apply_mixed_slot(self) -> str:
        """Applique le slot à l'état SANS docker (boot uniquement).

        Positionne ``_stack_effective`` (+ proto/ports OV) d'après le slot ;
        ``_stack`` reste "auto" (le mode choisi). Le compose up du boot
        applique donc la bonne stack sans churn supplémentaire. Les flips
        ultérieurs respectent le slot (retours WG réservés aux slots WG —
        voir _auto_flip_decision).
        """
        rt = get_runtime()
        logger = rt.logger
        slot = self._mixed_slot()
        if not self._mixed_active():
            return slot
        if slot == "wireguard":
            self._stack_effective = "wireguard"
        else:
            self._stack_effective = "openvpn"
            _proto = "tcp" if slot == "openvpn-tcp" else "udp"
            self._ovpn_protocol = _proto
            self._ovpn_protocol_effective = _proto
            self._ovpn_endpoint_port_effective = "443" if _proto == "tcp" else "1194"
            with contextlib.suppress(Exception):
                self._ovpn_endpoint_port = self._ovpn_endpoint_port_effective
        logger.info("[stacks] s%s→%s (flotte mixte auto)", self._station, slot)
        return slot

    def _auto_flip_decision(self) -> tuple | None:
        """Auto-mode policy, called every watchdog tick INSIDE the lock with
        fresh counters. Returns (mode, reason) when a flip is due, else None.
        Only meaningful when self._stack == "auto"; a manual selection never
        flips on its own (the user's choice wins — _apply_stack is only
        reached through set_stack() in that case).

        - effective wireguard + egress dead ≥ auto_wg_egress_ticks → openvpn
          (dead tunnel; the flip itself is the recovery).
        - effective openvpn + ≥ auto_ov_fail_threshold live AUTH_FAILED in the
          sliding 30-min window → wireguard (preferred stack).
        - effective openvpn + window empty for auto_ov_return_min (healthy
          OV for an hour) → back to wireguard (sticky: WG is preferred).
        - cooldown auto_flip_cooldown_min between auto flips (anti-flapping);
          never flip to wireguard when the key file is missing (guard).
        """
        rt = get_runtime()
        _auth_cooldown_remaining = rt._auth_cooldown_remaining
        logger = rt.logger
        if self._stack != "auto":
            return None
        now = self._now_fn()
        if now < self._flip_annule_cooldown_until:
            return None
        # Lazy prune of the sliding window.
        cutoff = now - 30 * 60
        self._auth_failed_window = [t for t in self._auth_failed_window if t >= cutoff]
        if self._last_auto_flip_at is not None and now - self._last_auto_flip_at < self._auto_flip_cooldown_min * 60:
            return None  # cooldown — anti-flapping
        if self._stack_effective == "wireguard":
            if self._egress_failures >= self._auto_wg_egress_ticks:
                return ("openvpn", f"egress dead {self._egress_failures} ticks")
            # [churn→OV 25/08] la boucle healthcheck gluetun PREUVE que le
            # tunnel ne passe pas : le compteur egress peut ne jamais
            # atteindre le seuil (la sonde tombe parfois dans une fenêtre
            # vivante du cycle de restart) et la station restait coincée en
            # WG pour toujours. Un churn confirmé + un heal raté = sortie
            # déterministe vers OpenVPN (le canari protège le retour).
            if self._wg_churn_fallback and getattr(self, "_restart_churn", False):
                return (
                    "openvpn",
                    f"healthcheck restart loop x{self._restart_churn_threshold} (churn→OV)",
                )
            return None
        # Effective OpenVPN below.
        if self._stack_effective != "openvpn":
            return None
        # [PR2 cascade] When cascade is active and OV fails, try next step
        # (OV UDP→TCP) instead of immediately flipping back to WG.
        # P2.3: proto is carried via _cascade_pending_proto (structured), not
        # parsed from the reason string — fixes AUTH_FAILED → proto fragility.
        if self._cascade_enabled and self._cascade_is_active():
            if self._egress_failures >= self._auto_wg_egress_ticks:
                next_step = self._cascade_next_step()
                if next_step is not None:
                    stack, proto = next_step
                    return (stack, f"cascade step {self._cascade_step}: {proto}")
            # AUTH_FAILED during cascade — try next step before giving up
            if len(self._auth_failed_window) >= self._auto_ov_fail_threshold:
                next_step = self._cascade_next_step()
                if next_step is not None:
                    stack, proto = next_step
                    return (stack, f"cascade step {self._cascade_step}: AUTH_FAILED → {proto}")
            # Cascade timed out or exhausted — state already reset by _cascade_next_step,
            # fall through to normal OV→WG / UDP→TCP logic.
        # OV UDP dead -> TCP is cheaper than jumping back to WG (firewall blocks UDP)
        # FIX auto always functional: TCP dead -> try UDP before WG (canary may block WG)
        if self._egress_failures >= self._auto_wg_egress_ticks:
            if getattr(self, "_ovpn_protocol_effective", "udp") == "udp":
                return ("openvpn", f"egress dead {self._egress_failures} ticks UDP -> TCP")
            else:
                return ("openvpn", f"egress dead {self._egress_failures} ticks TCP -> UDP")
        # [cascade intra-OV 05/09, kill-switch 05/09 soir] AUTH_FAILED localisé
        # OV → proto opposé AVANT WG — UNIQUEMENT si ov_auth_cascade_enabled.
        # Pendant un blocage compte, chaque flip = recreate = AUTH fraîches hors
        # budgets → on laisse retomber le ban au lieu d'y contribuer.
        if len(self._auth_failed_window) >= self._auto_ov_fail_threshold:  # noqa: SIM102
            if self._cascade_enabled and getattr(self, "_ov_auth_cascade_enabled", False):
                try:
                    _global_rem = _auth_cooldown_remaining()
                except Exception:
                    _global_rem = 0.0
                if _global_rem > 0:
                    logger.debug(
                        "[vpn-cascade] ov-auth skip: global AUTH cooldown %.0fs remaining "
                        "(panne généralisée, pas de flip proto)",
                        _global_rem,
                    )
                else:
                    cur = getattr(self, "_ovpn_protocol_effective", "udp")
                    target = "tcp" if cur == "udp" else "udp"
                    try:
                        _cd = float(getattr(self, "_ov_auth_cascade_cooldown_s", 1800.0))
                    except Exception:
                        _cd = 1800.0
                    _last = getattr(self, "_ov_auth_last_proto_flip_at", None)
                    if _last is None or (now - _last) >= _cd:
                        self._ov_auth_last_proto_flip_at = now
                        self._ov_auth_last_proto = target
                        self._cascade_pending_proto = target
                        logger.warning(
                            "[vpn-cascade] ov-auth %s → %s (%d AUTH_FAILED/30min) — proto opposé avant WG",
                            cur,
                            target,
                            len(self._auth_failed_window),
                        )
                        return (
                            "openvpn",
                            f"ov-auth cascade {cur} -> {target} ({len(self._auth_failed_window)} AUTH_FAILED/30min)",
                        )
                    else:
                        logger.debug(
                            "[vpn-cascade] ov-auth skip: cooldown local %.0fs restant (anti ping-pong %s)",
                            _cd - (now - _last),
                            cur,
                        )
            # Cascade non applicable (désactivée / cooldown) → fall through
            # vers la logique normale OV→WG ci-dessous.
        if not self._wg_key_present():
            # [Bug #4] log + blocked_reason pour observabilité dashboard
            reason = f"wireguard.env missing ({self._wg_key_file})"
            logger.warning("[vpn] auto-flip blocked: %s", reason)
            self._last_flip_blocked_reason = reason
            return None  # cannot flip to wireguard without the key
        # [stabilité 25/08] OV COLLANT : par défaut aucun retour automatique
        # OV -> WireGuard. Une station tombée sur OV (churn WG ou AUTH_FAILED)
        # y RESTE tant qu'elle fonctionne — pas d'oscillation WG<->OV. Le seul
        # retour vers WG se fait via rotation MANUELLE (_pending_flip, /v1/rotate)
        # qui n'est pas concerné par ce garde-fou. Active wg_return_enabled pour
        # ré-autoriser le retour auto (déconseillé : ravive l'oscillation).
        if not self._wg_return_enabled:
            return None
        # [O3-mixed] en flotte mixte, seuls les slots wireguard retournent
        # vers WG (canary à l'appui) — les slots OV restent stables, jamais
        # de flap global vers une stack unique.
        if self._mixed_active() and self._mixed_slot() != "wireguard":
            return None
        # Path B : seuil franchi — flip immédiat (inchangé)
        if len(self._auth_failed_window) >= self._auto_ov_fail_threshold:
            return ("wireguard", f"{len(self._auth_failed_window)} AUTH_FAILED/30min")
        # Path C' : OV sain ≥ return_min ET fenêtre strictement vide — retour WG
        # (strict vide + D' slow-burn 10min comme échappatoire blip isolé ; len*2<threshold
        # a été volontairement abandonné pour moins de flapping — D' couvre 1-2 blips en 10min)
        if (
            self._stack_since is not None
            and now - self._stack_since >= self._auto_ov_return_min * 60
            and not self._auth_failed_window
        ):
            return ("wireguard", f"OV healthy {self._auto_ov_return_min} min — return to WG")
        # Path C'' : OV bloqué ≥ (return_min+30) min — escape hatch
        if self._stack_since is not None and now - self._stack_since >= (self._auto_ov_return_min + 30) * 60:
            return ("wireguard", f"OV stuck {int((now - self._stack_since) / 60)}min — escape to WG")
        # Path D' : slow-burn 1-2 AUTH_FAILED persistés ≥10 min sur OV
        # (pas un bool, pas 5 min de flapping — old=oldest monotonic, déjà pruné 30 min)
        if self._auth_failed_window and self._stack_since is not None:
            oldest = self._auth_failed_window[0]
            if now - oldest >= self._stack_age_guard_s and now - self._stack_since >= self._stack_age_guard_s:
                return (
                    "wireguard",
                    f"{len(self._auth_failed_window)} AUTH_FAILED/30min persisted 10min — slow-burn escape",
                )
        return None

    # ── [Bug #1] Flip classification — auth/churn driven flips must not be
    # cancelled by a temporary heal (the root cause persists). ──

    @staticmethod
    def _flip_is_auth_driven(pf: tuple | None) -> bool:
        """True when the pending flip was triggered by AUTH_FAILED window breach."""
        return bool(pf and pf[0] == "wireguard" and "AUTH_FAILED" in pf[1])

    @staticmethod
    def _flip_is_churn_driven(pf: tuple | None) -> bool:
        """True when the pending flip was triggered by healthcheck restart loop."""
        return bool(pf and "restart loop" in pf[1])

    def _emergency_flip_decision(self) -> tuple | None:
        """Emergency flip for manual stacks after persistent failure.

        Auto policy respects the user's choice (``_stack != 'auto'`` → never
        flip). In production all stations in the logs failed on WG with
        ``i/o timeout`` on every handshake, so a manual ``wireguard`` stack
        looped forever on the same recovery (re-pin → restart → compose).
        This decision allows a *manual* stack to heal itself after one
        failed recovery cycle: same thresholds as auto, but gated on
        ``watchdog_backoff ≥ 1`` (at least one heal attempt actually failed)
        and the same cooldown. Returns (mode, reason) or None.
        """

        if self._stack == "auto":
            return None
        now = self._now_fn()
        cutoff = now - 30 * 60
        self._auth_failed_window = [t for t in self._auth_failed_window if t >= cutoff]
        if self._last_auto_flip_at is not None and now - self._last_auto_flip_at < self._auto_flip_cooldown_min * 60:
            return None  # cooldown — anti-flapping (shared with auto)
        # Manual = stay in type, try all ports/protocols of that type only
        # WireGuard manual: never flip to OV, just keep healing WG (re-pin country,
        # blacklist, server refresh). The tunnel stays wireguard tout port (51820
        # + country rotation). Return None -> watchdog heals same stack.
        if self._stack_effective == "wireguard":
            # Port dimension for WG is server/country rotation (51820 fixe), so
            # no protocol flip — let the normal recovery (fast-pin, restart,
            # escalate refresh) do the work. No emergency stack flip in manual.
            return None
        if self._stack_effective == "openvpn":
            # OV manual: try all OV ports/protocols (udp 1194 -> tcp 443 -> tcp 8443
            # via OPENVPN_ENDPOINT_PORT if needed) but never flip to WG.
            if self._egress_failures >= self._auto_wg_egress_ticks:  # noqa: SIM102
                if self._watchdog_backoff.consecutive_failures >= 1 or self._restart_churn:
                    if getattr(self, "_ovpn_protocol_effective", "udp") == "udp":
                        return ("openvpn", "emergency OV UDP dead -> TCP, recovery failed")
                    else:
                        # TCP also dead -> stay in OV, escalate will refresh servers
                        # and watchdog will retry same TCP with new country.
                        return None
            if self._restart_churn and self._watchdog_backoff.consecutive_failures >= 1:
                if getattr(self, "_ovpn_protocol_effective", "udp") == "udp":
                    return ("openvpn", "emergency OV healthcheck loop UDP -> TCP, recovery failed")
                else:
                    return None
            # AUTH_FAILED in manual OV: stay in OV, just blacklist host (no WG flip)
            return None
        return None
