"""Warm-pool gate: consume a proven spare before any blind qualification.

[019 T105/T310] Regroupe le seuil, la cadence de qualification et la sélection
d'un spare chaud. Importé par ``scripts.fresh_chain_supervisor`` (ré-export)
et par les tests ; ``free.pool.consume_warm_pool_entry`` porte la primitive de
cache.
"""

from __future__ import annotations

import contextlib
import sqlite3
import time
from pathlib import Path

from config.settings import yaml_get as _settings_yaml_get

ROOT = Path(__file__).resolve().parent.parent


def _yaml_get(*args, **kwargs):
    """Résout ``yaml_get`` via le superviseur s'il est chargé.

    Le superviseur ré-exporte ces helpers ; les tests remplacent
    ``supervisor.yaml_get``. On lit donc l'attribut du module hôte à l'appel
    pour que le patch soit visible, avec repli sur ``config.settings``.
    """
    import sys as _sys

    host = _sys.modules.get("scripts.fresh_chain_supervisor")
    fn = getattr(host, "yaml_get", None) if host is not None else None
    if fn is None:
        fn = _settings_yaml_get
    return fn(*args, **kwargs)


WARM_POOL_MIN_DEFAULT = 6
#: Age maximal (s) d'une preuve encore servable sans re-probe.
WARM_POOL_MAX_AGE_S = 3600.0

def _warm_pool_min() -> int:
    """Seuil warm pool (``ip_rotation.warm_pool_min``), fail-soft sur 6."""
    try:
        return int(
            _yaml_get("ip_rotation", "warm_pool_min", WARM_POOL_MIN_DEFAULT)
            or WARM_POOL_MIN_DEFAULT
        )
    except Exception:
        return WARM_POOL_MIN_DEFAULT

def _qualification_due(last_at, now=None) -> bool:
    """Vrai quand le daemon de qualification doit relancer un cycle.

    Piloté par ``egress_catalog.qualification.daemon_enabled`` et
    ``daemon_interval_s`` ; une config illisible retombe sur « pas dû ».
    """
    ts = time.time() if now is None else float(now)
    try:
        enabled = bool(_yaml_get("egress_catalog", "qualification.daemon_enabled", True))
        interval = float(_yaml_get("egress_catalog", "qualification.daemon_interval_s", 600) or 600)
    except Exception:
        return False
    if not enabled:
        return False
    return (ts - float(last_at or 0.0)) >= interval

def _consume_warm_pool_before_qualification(db_path=None, *, now=None) -> dict:
    """[019 T105/T310] Sert un spare chaud avant toute qualification aveugle.

    Fail-open : toute erreur renvoie ``{"action": "empty"}`` pour que le
    chemin de qualification existant reste inchangé.
    """
    try:
        from free.pool import consume_warm_pool_entry

        return consume_warm_pool_entry(db_path, now=now)
    except Exception:
        return {"action": "empty"}

def _warm_pool_pick(
    station,
    stations,
    now,
    *,
    transport: str | None = None,
    db=None,
    max_age_s: float = WARM_POOL_MAX_AGE_S,
):
    """[019 T310] Choisit et consomme le meilleur spare chaud pour une station.

    Exclut les IP déjà utilisées par la flotte, ignore les entrées expirées et
    les transports non conformes, préfère une preuve fraîche à une preuve
    périmée (puis le meilleur ``score_ip``). Renvoie
    ``(ip, hostname, transport, model)`` ou ``None``. Fail-soft.
    """
    try:
        path = str(db or (ROOT / "logs" / "registry.db"))
        used = {
            str((s or {}).get("current_ip") or "").strip()
            for s in (stations or {}).values()
        }
        conn = sqlite3.connect(path)
        try:
            rows = conn.execute(
                "SELECT ip, hostname, transport, model, verified_at, score_ip "
                "FROM warm_pool WHERE expires_at > ?",
                (float(now),),
            ).fetchall()
        finally:
            conn.close()
        best_key = None
        best = None
        for ip, hostname, tr, model, verified_at, score_ip in rows:
            ip_s = str(ip or "").strip()
            if not ip_s or ip_s in used:
                continue
            if transport and str(tr or "") != str(transport):
                continue
            try:
                age = max(0.0, float(now) - float(verified_at or now))
            except Exception:
                age = 0.0
            fresh = 0 if age <= float(max_age_s) else 1
            key = (fresh, -float(score_ip or 0.0), age)
            if best_key is None or key < best_key:
                best_key = key
                best = (ip_s, str(hostname or ""), str(tr or ""), str(model or ""))
        if best is None:
            return None
        with contextlib.suppress(Exception):
            _del = sqlite3.connect(path)
            try:
                _del.execute("DELETE FROM warm_pool WHERE ip = ?", (best[0],))
                _del.commit()
            finally:
                _del.close()
        return best
    except Exception:
        return None
