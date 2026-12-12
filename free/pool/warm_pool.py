"""Consommation du warm pool (019 T105/T310).

Le warm pool est un cache d'egress ayant déjà produit un 200 réel. Ce module
isole la primitive de sélection/consommation, appelée avant toute
qualification aveugle, pour la garder testable hors du `FreeIPPool`.
"""

from __future__ import annotations

import os
import time

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def consume_warm_pool_entry(
    db_path=None,
    *,
    now: float | None = None,
    max_age_s: float = 3600.0,
    exclude_ips=None,
) -> dict:
    """[019 T105/T310] Consomme une entrée du warm pool avant qualification.

    Une entrée encore fraîche (``now - verified_at <= max_age_s``) est
    **servie** et supprimée ; une entrée périmée est **re-sondée** (et
    supprimée, pour ne pas être re-pickée). Une entrée *expirée*
    (``expires_at <= now``) n'est pas un candidat vivant et reste en place.
    Fail-open : base/table absente ou verrouillée → ``{"action": "empty"}``,
    jamais d'exception.
    """
    ts = time.time() if now is None else float(now)
    empty = {"action": "empty", "ip": "", "hostname": "", "transport": "", "model": "", "age_s": 0}
    try:
        import sqlite3 as _sqlite3

        path = str(db_path or os.path.join(_ROOT, "logs", "registry.db"))
        if not path or not os.path.exists(path):
            return empty
        excluded = {str(x) for x in (exclude_ips or ())}
        conn = _sqlite3.connect(path)
        try:
            rows = conn.execute(
                "SELECT ip, hostname, transport, model, verified_at FROM warm_pool "
                "WHERE expires_at > ? ORDER BY verified_at DESC",
                (ts,),
            ).fetchall()
        finally:
            conn.close()
        for ip, hostname, transport, model, verified_at in rows:
            ip_s = str(ip or "").strip()
            if not ip_s or ip_s in excluded:
                continue
            try:
                age = max(0.0, ts - float(verified_at or ts))
            except Exception:
                age = 0.0
            action = "serve" if age <= float(max_age_s) else "reprobe"
            try:
                _del = _sqlite3.connect(path)
                try:
                    _del.execute("DELETE FROM warm_pool WHERE ip = ?", (ip_s,))
                    _del.commit()
                finally:
                    _del.close()
            except Exception:
                pass
            return {
                "action": action,
                "ip": ip_s,
                "hostname": str(hostname or ""),
                "transport": str(transport or ""),
                "model": str(model or ""),
                "age_s": int(age),
            }
        return empty
    except Exception:
        return empty


__all__ = ["consume_warm_pool_entry"]
