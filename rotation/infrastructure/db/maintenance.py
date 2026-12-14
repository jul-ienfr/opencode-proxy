"""Runtime maintenance for the target registry.

Called once by the supervisor at boot (and usable from the CLI): apply the
versioned schema, prune old rows, checkpoint WAL, verify integrity and write a
timestamped backup. A failed maintenance must never prevent the repair loop
from starting; callers log the error and continue.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from .claims import migrate_claims
from .legacy_ip import migrate_ip_registry
from .migrate import apply_schema, connect
from .retention import backup, checkpoint, integrity_ok, prune

# [T304/T319 — P0/025 T003] Plafonds DB lus en live dans config.yaml
# (`database.registry_max_bytes` 50 Mo, `database.legacy_backup_max_bytes`
# 1,3 Go). Le câblage cap + purge legacy était testé mais jamais implémenté.
_DEFAULT_REGISTRY_MAX_BYTES = 52_428_800
_DEFAULT_LEGACY_BACKUP_MAX_BYTES = 1_300_000_000


def _db_caps() -> tuple[int, int]:
    """(plafond registre, plafond dumps legacy) depuis config.yaml, live.

    Défauts 52_428_800 / 1_300_000_000 si les clés sont absentes/illlisibles.
    Jamais d'exception : un cap illisible ne doit pas empêcher le boot.
    """
    try:
        from config import yaml_get

        registry = int(yaml_get("database", "registry_max_bytes", default=_DEFAULT_REGISTRY_MAX_BYTES))
        legacy = int(
            yaml_get("database", "legacy_backup_max_bytes", default=_DEFAULT_LEGACY_BACKUP_MAX_BYTES)
        )
        return (
            registry if registry > 0 else _DEFAULT_REGISTRY_MAX_BYTES,
            legacy if legacy > 0 else _DEFAULT_LEGACY_BACKUP_MAX_BYTES,
        )
    except Exception:
        return (_DEFAULT_REGISTRY_MAX_BYTES, _DEFAULT_LEGACY_BACKUP_MAX_BYTES)


def run_once(
    db_path: str | Path,
    *,
    backup_dir: str | Path | None = None,
    claims_source: str | Path | None = None,
    ip_source: str | Path | None = None,
    now: float | None = None,
    days: dict[str, float] | None = None,
) -> dict[str, Any]:
    path = Path(db_path)
    ts = time.time() if now is None else float(now)
    conn = connect(path)
    try:
        version = apply_schema(conn, now=ts)
        copied = migrate_claims(path, claims_source) if claims_source else {}
        legacy_ips = migrate_ip_registry(path, ip_source) if ip_source else {}
        deleted = prune(conn, now=ts, days=days)
        checkpoint(conn)
        ok = integrity_ok(conn)
        # [T304/T319] Plafonds de taille : cap registre (fair-soft — un cap
        # cassé ne doit pas empêcher le repair loop de démarrer) + purge des
        # anciens dumps legacy `requests.db.bak*` du même dossier.
        registry_cap, legacy_cap = _db_caps()
        cap_ok = True
        try:
            from observability.db import enforce_size_cap

            cap_ok = bool(enforce_size_cap(conn, path, max_bytes=registry_cap))
        except Exception:
            cap_ok = False
        legacy_deleted = 0
        try:
            from observability.db import cleanup_legacy_backups

            legacy_deleted = int(
                cleanup_legacy_backups(str(path.parent), max_bytes=legacy_cap, keep=1)
            )
        except Exception:
            legacy_deleted = 0
        target = None
        if backup_dir is not None:
            stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(ts))
            target = backup(
                conn,
                Path(backup_dir) / f"registry-{stamp}.db",
            )
        return {
            "db": str(path),
            "version": version,
            "claims": copied,
            "legacy_ips": legacy_ips,
            "deleted": deleted,
            "cap_ok": cap_ok,
            "cap_bytes": registry_cap,
            "legacy_backups_deleted": legacy_deleted,
            "integrity_ok": ok,
            "backup": str(target) if target else None,
        }
    finally:
        conn.close()
