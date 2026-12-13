"""[plan v10 §4 Lot 1] StationSupervisor — un objet par station, cycle de vie
isolé. Wrapper par COMPOSITION (pas de fork du VPNManager de 4770 lignes) :
chaque méthode délègue au manager existant et porte l'état d'isolation
(breaker local léger, warm-up post-rotation v6, tracker de latence).

Contrat v5/v9 :
- ``shared_state.vpn_managers`` reste la liste des managers NUS — zéro impact
  sur les consumers existants ; les superviseurs vivent dans
  ``shared_state.station_supervisors`` (aligné 1:1 par numéro de station).
- Escape hatch : ``supervisor.enabled: false`` dans config.yaml → aucun
  superviseur créé, chemin legacy intact (rollback du refactor jusqu'au
  jalon Train 1 vert).
- Lot 2 branchera watchdog/restart ici ; Lot 3 branchera soft_rotate via
  IpLatencyTracker.should_soft_rotate (aujourd'hui gelé à False).

Typé pour ``mypy --strict`` (charte §3.7 nouveaux modules).

[Phase 8 refonte] Domicile CANONIQUE (déplacement pur depuis
``station_supervisor.py`` — contenu identique à l'octet près, seul cet
en-tête change ; zéro ``global`` : état en instances/constantes, shim sans
divergence). ``station_supervisor.py`` reste un shim de re-export jusqu'à
la Phase 9 ; le nouveau code importe ``ops.supervisor``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from ip_latency import IpLatencySnapshot, IpLatencyTracker

logger = logging.getLogger(__name__)

# Warm-up post-rotation (v6 §3.6.5) : la 1ʳᵉ requête sur une IP neuve paie le
# handshake TLS/SOCKS et ne doit pas compter comme "slow".
# [plan 30/08 — constante → config] clé ``supervisor.warmup_excluded_requests``
# (défaut 1 = comportement historique, bornes 0–1000 appliquées à la lecture).
# La valeur se relit à chaque usage via config mirror → hot-reload OK.
WARMUP_EXCLUDED_REQUESTS: int = 1


def warmup_excluded_requests() -> int:
    """[plan 30/08] Valeur effective du warm-up (clé supervisor.*, clampée)."""
    default = WARMUP_EXCLUDED_REQUESTS
    try:
        from config.settings import _yaml_data

        raw = (_yaml_data.get("supervisor") or {}).get("warmup_excluded_requests", default)
        val = int(raw)
    except Exception:
        return default
    if val < 0 or val > 1000:
        clamped = max(0, min(1000, val))
        logger.warning(
            "[supervisor-config] warmup_excluded_requests=%r hors bornes [0, 1000] — clamp à %s",
            raw,
            clamped,
        )
        return clamped
    return val


@dataclass
class StationSupervisor:
    """État isolé par station + délégation au VPNManager existant."""

    station: int
    manager: Any  # vpn_manager.VPNManager (non importé pour éviter le cycle)
    ip_latency: dict[str, IpLatencyTracker] = field(default_factory=dict)
    # Breaker local léger (Lot 3 remplacera par CircuitBreaker per-station §3.4)
    consecutive_failures: int = 0
    breaker_open_until: float = 0.0
    # [audit watchdog 2026-10-30] Bail d'une seule sonde half-open : sans ce
    # verrou, `breaker_open()` rouvrait le breaker à tous les appelants.
    half_open_until: float = 0.0
    half_open_pending: bool = False
    breaker_threshold: int = 3
    breaker_cooldown_sec: float = 60.0
    last_probe_mono: float = 0.0
    restart_in_progress: bool = False
    # [graceful-aurora LOT H] lock restart PAR STATION (instance, jamais
    # global) : deux restart() concurrents sur la MÊME station → 1 seul
    # manager.restart() effectif ; deux stations restent parallèles.
    # default_factory → compat build_supervisors/sync_supervisors inchangée.
    restart_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    #: [2026-10-25] Borne mémoire sur la vitrine locale des trackers.
    #: Chaque IP vue crée une entrée ; sans plafond, un proxy qui tourne des
    #: jours avec des rotations régulières accumule indéfiniment (constaté :
    #: 40 IP → 40 entrées, la borne du §4 Lot 1 avait sauté à la refonte
    #: moteur du 24/10 qui a fait de `ip_latency` une simple vitrine).
    MAX_IP_TRACKERS: int = 30

    def _remember_tracker(self, ip: str, tr: IpLatencyTracker) -> None:
        """Mémorise le tracker en gardant les N IP les plus récentes."""
        self.ip_latency[ip] = tr
        surplus = len(self.ip_latency) - self.MAX_IP_TRACKERS
        if surplus > 0:
            # dict ordonné par insertion : les plus anciennes partent d'abord.
            for old in list(self.ip_latency.keys())[:surplus]:
                if old == ip:
                    continue
                self.ip_latency.pop(old, None)

    # ── cycle de vie (délégation pure) ────────────────────────────────

    async def start(self) -> None:
        await self.manager.start()

    async def stop(self) -> None:
        await self.manager.stop()

    async def restart(self, reason: str = "") -> None:
        """restart sérialisé : un second appel pendant un restart est no-op
        (garde anti-thundering, exploité par le watchdog Lot 2).
        [graceful-aurora LOT H] + lock d'instance en double-checked : le
        check-then-set historique laissait passer 2 restart() concurrents."""
        if self.restart_in_progress:
            logger.info(
                "[supervisor st%s] restart déjà en cours — no-op (%s)",
                self.station,
                reason,
            )
            return
        async with self.restart_lock:
            if self.restart_in_progress:
                logger.info(
                    "[supervisor st%s] restart déjà en cours — no-op (%s)",
                    self.station,
                    reason,
                )
                return
            self.restart_in_progress = True
            try:
                await self.manager.restart()
                logger.info("[supervisor st%s] restart ok (%s)", self.station, reason)
            finally:
                self.restart_in_progress = False

    def record_success(self) -> None:
        self.consecutive_failures = 0
        self.breaker_open_until = 0.0
        self.half_open_until = 0.0
        self.half_open_pending = False

    def record_failure(self) -> bool:
        """Incrémente le breaker local. Retourne True si le breaker VIENT
        de s'ouvrir (pour déclencher une rotation au Lot 3)."""
        self.consecutive_failures += 1
        self.half_open_until = 0.0
        self.half_open_pending = False
        if self.consecutive_failures >= self.breaker_threshold and self.breaker_open_until == 0.0:
            self.breaker_open_until = time.monotonic() + self.breaker_cooldown_sec
            logger.warning(
                "[supervisor st%s] breaker OPEN %ss après %s échecs",
                self.station,
                self.breaker_cooldown_sec,
                self.consecutive_failures,
            )
            return True
        return False

    def breaker_open_readonly(self) -> bool:
        """Lecture pure pour le diagnostic (ne consomme pas le bail half-open)."""
        now = time.monotonic()
        return bool(
            self.breaker_open_until > now
            or (self.half_open_pending and self.half_open_until > now)
        )

    def breaker_open(self) -> bool:
        now = time.monotonic()
        # [audit watchdog 2026-10-30] Une seule sonde half-open : le premier
        # appelant après le cooldown prend un bail court ; les suivants sont
        # refusés jusqu'à son verdict (record_success/record_failure). Si le
        # verdict n'arrive pas, un nouveau bail est accordé après expiration.
        if self.half_open_pending:
            if now < self.half_open_until:
                return True
            self.half_open_until = now + 5.0
            return False
        if self.breaker_open_until == 0.0:
            return False
        if now >= self.breaker_open_until:
            self.breaker_open_until = 0.0
            self.consecutive_failures = self.breaker_threshold - 1
            self.half_open_pending = True
            self.half_open_until = now + 5.0
            return False
        return True

    # ── latence / rotation (Lot 3 : délègue au moteur partagé) ────────

    def _engine(self) -> Any:
        from latency_rotation import get_engine

        return get_engine()

    def tracker_for(self, ip: str) -> IpLatencyTracker:
        """Tracker (station, ip) — objet PARTAGÉ avec le moteur (une seule
        source de vérité). [audit-2026-10-24 Phase1] plus de split-brain :
        le fallback local n'est utilisé qu'en dernier recours ET est
        réconcilié (log warning) au lieu de diverger silencieusement."""
        try:
            from latency_rotation import get_engine as _ge

            tr = _ge().tracker_for(self.station, ip)
            # Réconcilie la vitrine locale sur l'instance moteur (bornée).
            try:
                self._remember_tracker(ip, tr)
            except Exception:
                pass
            return tr
        except Exception as _e:
            logger.warning("[supervisor st%s] engine HS, fallback local (%s)", self.station, _e)
            cached = self.ip_latency.get(ip)
            if cached is not None:
                return cached
            tr = IpLatencyTracker(station=self.station, ip=ip)
            self._remember_tracker(ip, tr)
            return tr

    def on_ip_finalized(self, new_ip: str) -> None:
        """finalize_ip hook (v6 §3.6.5) : reset consecutive_slow — la requête
        de warm-up sur l'IP neuve ne doit pas déclencher de soft_rotate.
        Lot 3 : les trackers vivent dans le moteur → délégation."""
        self.consecutive_failures = 0
        # [audit watchdog 2026-10-30] Une IP fraîche ne doit pas rester
        # exclue par un cooldown ouvert avant la rotation.
        self.breaker_open_until = 0.0
        self.half_open_until = 0.0
        self.half_open_pending = False
        for tr in self.ip_latency.values():
            tr.reset_consecutive_slow()
        try:
            self._engine().on_rotation_done(self.station, new_ip)
        except Exception:
            pass
        self.tracker_for(new_ip)  # pré-crée le slot de la nouvelle IP

    def should_soft_rotate(self, model: str, thresholds: dict[str, float]) -> bool:
        """Lot 3 : délègue au tracker partagé (seuils per-model du moteur)."""
        engine = self._engine()
        threshold_for, p95_threshold = engine.threshold_for(model)
        active_ip = str(getattr(self.manager, "current_ip", "") or "")
        tr = self.tracker_for(active_ip)
        result: bool = bool(tr.should_soft_rotate(threshold_for, p95_threshold))
        return result

    def record_request(
        self,
        ip: str,
        duration_ms: float,
        model: str,
        status_code: int | None = None,
    ) -> dict[str, Any]:
        """Mesure §3.6.1 — délègue au moteur (cooldowns/décisions inclus)."""
        decision: dict[str, Any] = self._engine().record_request(self.station, ip, duration_ms, model, status_code)
        return decision

    async def react_to_decision(self, decision: dict[str, Any], station_obj: Any = None) -> dict[str, Any]:
        """Exécute la décision du moteur : soft → rotation pool existante
        (_launch_rotation), hard → restart superviseur + rotation. Garde-fous
        (anti-flap/paused/global_degraded) appliqués AVANT toute action."""
        import shared_state

        action = decision.get("action")
        if action not in ("soft", "hard"):
            return {"executed": False, "why": decision.get("reason", "none")}
        total = len(getattr(shared_state, "vpn_managers", None) or []) or 1
        ok, why = self._engine().can_soft_rotate(self.station, total)
        if not ok:
            logger.info("[supervisor st%s] rotation ignorée (%s)", self.station, why)
            return {"executed": False, "why": why}
        # [audit 2026-10-30] Do NOT note the rotation here: switch_ip()
        # notes it once when the new IP actually lands. The old pre-note
        # double-counted every supervisor rotation against the hourly cap.
        pool = getattr(shared_state, "free_ip_pool", None)
        if station_obj is None and pool is not None:
            for m in getattr(shared_state, "vpn_managers", None) or []:
                if m._station == self.station:
                    station_obj = m
                    break
        # [keep-usable 2026-12-13] A latency/quality decision is automatic:
        # never restart or rotate a tunnel that is currently usable.
        if station_obj is not None:
            try:
                from free.ip_registry.domain import tunnel_must_be_kept
                from free.station_evidence import has_valid_proof

                _keep, _keep_reason = tunnel_must_be_kept(
                    {
                        "vpn_status": getattr(station_obj, "status", ""),
                        "current_ip": getattr(station_obj, "current_ip", ""),
                        "egress_state": getattr(station_obj, "_egress_state", ""),
                        "proof_valid": bool(has_valid_proof(station_obj)),
                    }
                )
            except Exception as exc:
                _keep, _keep_reason = False, f"guard-error:{type(exc).__name__}"
            if _keep:
                logger.info(
                    "[keep-usable] rotation s%s ignorée: usable (ip=%s)",
                    self.station,
                    getattr(station_obj, "current_ip", "?"),
                )
                return {"executed": False, "why": "keep-usable"}
        if action == "hard":
            await self.restart(f"latency_hard {decision.get('reason', '')}")
        launcher = getattr(pool, "_launch_rotation", None) if pool is not None else None
        if callable(launcher) and station_obj is not None:
            try:
                launcher(station_obj)
                return {"executed": True, "action": action}
            except Exception as exc:
                logger.warning("[supervisor st%s] launch rotation failed: %s", self.station, exc)
                return {"executed": False, "why": f"launch_failed: {exc}"}
        return {"executed": False, "why": "no_pool_launcher"}

    # ── observabilité ─────────────────────────────────────────────────

    def status(self) -> dict[str, Any]:
        mgr_status: Any
        try:
            get_status = getattr(self.manager, "get_status", None)
            mgr_status = get_status() if callable(get_status) else {}
        except Exception as exc:  # fail-soft : le dashboard ne doit jamais 500
            mgr_status = {"error": str(exc)}
        # [audit-2026-10-24 Phase1] lit le moteur (source décisions), pas la
        # copie locale (dashboard/EWMA divergeaient en mode dégradé).
        latency: dict[str, Any] = {}
        try:
            eng = self._engine()
            for s, ip in list(getattr(eng, "_trackers", {}).keys())[:10]:
                if int(s) != int(self.station):
                    continue
                try:
                    latency[str(ip)] = eng.tracker_for(int(s), str(ip)).snapshot().__dict__
                except Exception:
                    continue
            if not latency:
                latency = {
                    ip: snap.__dict__ for ip, tr in list(self.ip_latency.items())[:10] for snap in [tr.snapshot()]
                }
        except Exception:
            latency = {ip: snap.__dict__ for ip, tr in list(self.ip_latency.items())[:10] for snap in [tr.snapshot()]}
        _now = time.monotonic()
        return {
            "station": self.station,
            "manager": mgr_status,
            "consecutive_failures": self.consecutive_failures,
            # Lecture pure : `breaker_open()` consomme un bail half-open, le
            # dashboard ne doit pas devenir une sonde.
            "breaker_open": self.breaker_open_readonly(),
            "half_open_pending": bool(self.half_open_pending),
            "breaker_open_remaining_s": round(max(0.0, self.breaker_open_until - _now), 1),
            "restart_in_progress": self.restart_in_progress,
            "latency": latency,
        }

    def latency_snapshot(self, ip: str) -> IpLatencySnapshot:
        return self.tracker_for(ip).snapshot()


def _supervisor_thresholds() -> tuple[int, float]:
    _thr, _cool = 3, 60.0
    try:
        from config.settings import IP_ROTATION as _IR

        _thr = max(1, int((_IR or {}).get("circuit_breaker_threshold", 3)))
        _cool = float((_IR or {}).get("station_bad_ttl_s", 60.0))
    except Exception:
        pass
    return _thr, _cool


def build_supervisors(managers: list[Any]) -> list[StationSupervisor]:
    """Construit les superviseurs alignés 1:1 avec la registry de managers."""
    _thr, _cool = _supervisor_thresholds()
    supervisors = [
        StationSupervisor(station=m._station, manager=m, breaker_threshold=_thr, breaker_cooldown_sec=_cool)
        for m in sorted(managers, key=lambda m: m._station)
    ]
    return supervisors


def sync_supervisors(current: list[StationSupervisor], managers: list[Any]) -> list[StationSupervisor]:
    """Aligne la liste des superviseurs sur la registry de managers :
    crée les manquants (upscale), retire les partis (downscale), conserve
    l'état isolé des stations qui persistent. L'état est lié au SID (la
    station et son volume persistent), pas à l'identité d'objet du manager
    (reconstruit possible au boot-reconcile) — re-liaison systématique."""
    by_sid = {s.station: s for s in current}
    _thr, _cool = _supervisor_thresholds()
    out: list[StationSupervisor] = []
    for m in sorted(managers, key=lambda m: m._station):
        sup = by_sid.get(m._station)
        if sup is None:
            sup = StationSupervisor(
                station=m._station,
                manager=m,
                breaker_threshold=_thr,
                breaker_cooldown_sec=_cool,
            )
        else:
            sup.manager = m
        out.append(sup)
    return out
