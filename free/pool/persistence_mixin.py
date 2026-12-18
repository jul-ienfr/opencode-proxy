"""[025 T028] Persistance de l'état du pool.

Fichier d'état, identifiants connus de stations, sauvegarde/restauration des compteurs et ip_stats, vues par sid et
snapshot vault.
"""

from __future__ import annotations

from free.pool._mixin_base import PoolMixinBase
from free.pool._runtime import get_runtime


class PoolPersistenceMixin(PoolMixinBase):
    """Persistance de l'état du pool"""

    def _pool_state_file(self) -> str:
        rt = get_runtime()
        _ROOT = rt._ROOT
        try:
            import os as _os

            root = _ROOT
            return _os.path.join(root, "logs", "free_pool.json")
        except Exception:
            return "logs/free_pool.json"

    def _known_station_sids(self) -> set[int]:
        sids: set[int] = set()
        for st in list(getattr(self, "_stations", []) or []):
            try:
                sid = int(getattr(st, "_station", 0) or 0)
            except Exception:  # noqa: S112
                continue
            if sid > 0:
                sids.add(sid)
        return sids

    def save_pool_state(self, force: bool = False) -> None:
        """Persiste compteurs quota + ip_stats (débouncée 60s, fail-soft)."""
        rt = get_runtime()
        _state_sid_kept = rt._state_sid_kept
        logger = rt.logger
        try:
            import time as _tm

            if not force and not bool(getattr(self, "_dirty_state", False)):
                return
            # [audit 2026-10-30] The persist loop runs every 30 s; a 60 s
            # debounce made the real flush cadence 60-90 s (README says 30 s).
            if not force and (_tm.monotonic() - float(getattr(self, "_last_pool_persist_at", 0.0))) < 25.0:
                return
            self._last_pool_persist_at = _tm.monotonic()
            known = self._known_station_sids()
            data: dict[str, dict] = {}
            for sid, per in list(self._per.items()):
                try:
                    if not _state_sid_kept(sid, known):
                        continue
                    ip_stats = dict(list((per.get("ip_stats") or {}).items())[-200:])
                    bu = per.get("bad_until")
                    rem = float(bu - _tm.monotonic()) if bu else 0.0
                    data[str(int(sid))] = {
                        "request_count": int(per.get("request_count", 0) or 0),
                        "ip_stats": ip_stats,
                        "last_confirmed_ip": per.get("last_confirmed_ip"),
                        "bad_remaining": max(0.0, rem),
                        "bad_cause": per.get("bad_cause"),
                    }
                except Exception:  # noqa: S112
                    continue
            health_raw = self._station_health.export_state() if hasattr(self, "_station_health") else {}
            health = (
                {k: v for k, v in health_raw.items() if _state_sid_kept(k, known)}
                if isinstance(health_raw, dict)
                else {}
            )
            quota_raw = self._quota.export_state() if hasattr(self, "_quota") else []
            quota = [item for item in (quota_raw or [])
                     if isinstance(item, dict) and _state_sid_kept(item.get("station"), known)]
            fp = self._pool_state_file()
            payload = {
                "per": data,
                "health": health,
                "quota": quota,
            }
            from free.chain_state import save_json_state

            save_json_state(fp, payload)
            self._dirty_state = False
        except Exception as e:
            logger.debug("[free-ip] save pool state KO: %s", e)

    def load_pool_state(self) -> None:
        """Restaure compteurs au boot (fail-open, borné, jamais de 500)."""
        rt = get_runtime()
        _state_sid_kept = rt._state_sid_kept
        logger = rt.logger
        under_test = rt.under_test
        try:
            if under_test():
                return
            from free.chain_state import load_json_state

            raw = load_json_state(self._pool_state_file(), default={}) or {}
            known = self._known_station_sids()
            for sid_s, st in (raw.get("per") or {}).items():
                try:
                    if not _state_sid_kept(sid_s, known):
                        continue
                    sid = int(sid_s)
                    per = self._per_station_by_sid(sid)
                    per["request_count"] = max(0, int(st.get("request_count", 0)))
                    if isinstance(st.get("ip_stats"), dict):
                        per["ip_stats"] = dict(list(st["ip_stats"].items())[-200:])
                    if st.get("last_confirmed_ip"):
                        per["last_confirmed_ip"] = str(st["last_confirmed_ip"])
                    # [fiab 2026-11-06] Ne JAMAIS restaurer un bad-mark
                    # transitoire au boot : après un redémarrage, les tunnels
                    # WARP/SOCKS5 doivent être immédiatement retentés. Les
                    # quotas journaliers sont persistés séparément dans le
                    # ledger ; garder un `bad_remaining` de timeout laissait
                    # 2-3 stations inutilisables pendant 60 s au démarrage.
                    if st.get("bad_remaining"):
                        logger.debug(
                            "[free-ip] bad-mark transitoire ignoré au boot: sid=%s rem=%s cause=%s",
                            sid,
                            st.get("bad_remaining"),
                            st.get("bad_cause"),
                        )
                except Exception:  # noqa: S112
                    continue
            if hasattr(self, "_station_health"):
                health_raw = raw.get("health")
                if isinstance(health_raw, dict):
                    health_raw = {k: v for k, v in health_raw.items() if _state_sid_kept(k, known)}
                self._station_health.restore_state(health_raw)
            if hasattr(self, "_quota"):
                quota_raw = raw.get("quota")
                if isinstance(quota_raw, list):
                    quota_raw = [
                        item for item in quota_raw
                        if isinstance(item, dict) and _state_sid_kept(item.get("station"), known)
                    ]
                self._quota.restore_state(quota_raw)
            self._dirty_state = False
            logger.info("[free-ip] pool state restauré (%d stations)", len(raw.get("per") or {}))
        except Exception as e:
            logger.debug("[free-ip] load pool state KO: %s", e)

    def _per_station_by_sid(self, sid: int) -> dict:
        for st in self._stations:
            if int(getattr(st, "_station", -999)) == int(sid):
                return self._per_station(st)
        per = self._per.get(int(sid))
        if per is None:
            per = self._per[int(sid)] = {
                "request_count": 0,
                "session_start": None,
                "last_confirmed_ip": None,
                "ip_stats": {},
                "last_connect_attempt": None,
                "last_quota_per_ip": None,
                "bad_until": None,
                "bad_cause": None,
                "degraded_override": False,
                "rotation_started_at": None,
                "post_commit_retry_count": 0,
                "consec_429": 0,
                "consec_429_ips": [],
            }
        return per

    def _wire_snapshot_for(self, station) -> dict:
        """Snapshot vault Bun pour l'IP courante (fail-soft, jamais de 500)."""
        try:
            ip = getattr(station, "current_ip", None) or getattr(station, "pid", None)
            if not ip:
                return {}
            from free.identities import get_vault

            return get_vault().snapshot(str(ip))
        except Exception:
            return {}
