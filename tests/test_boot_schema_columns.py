"""[T026] Le boot doit créer toutes les colonnes de `requests`, pas 4.

Le writer démarre avant la migration de fond : un insert dans la fenêtre
levait `table requests has no column named …`, avalé par item — requêtes
perdues pour l'observabilité sur base neuve/restaurée.
"""

from __future__ import annotations

import sqlite3

from observability.db import (
    _INSERT_REQUESTS_SQL,
    _REQUEST_COLUMN_MIGRATIONS,
    init_requests_schema_fast,
)


def _boot_db(tmp_path):
    conn = sqlite3.connect(tmp_path / "requests.db")
    init_requests_schema_fast(conn, busy_timeout=5_000, cache_size=64_000, mmap_size=0)
    return conn


def test_boot_creates_every_migration_column(tmp_path):
    conn = _boot_db(tmp_path)
    try:
        columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(requests)")}
        missing = [name for name, _ in _REQUEST_COLUMN_MIGRATIONS if name not in columns]
        assert missing == []
        assert "station" in columns
    finally:
        conn.close()


def test_insert_is_accepted_immediately_after_boot(tmp_path):
    conn = _boot_db(tmp_path)
    try:
        placeholders = _INSERT_REQUESTS_SQL.count("?")
        values = ["x"] * placeholders
        values[0] = "req-1"  # id
        conn.execute(_INSERT_REQUESTS_SQL, values)
        conn.commit()
        assert conn.execute("SELECT station FROM requests WHERE id='req-1'").fetchone() is not None
    finally:
        conn.close()


def test_boot_migration_is_idempotent(tmp_path):
    conn = _boot_db(tmp_path)
    try:
        # Deuxième boot sur une base déjà complète : aucun doublon, aucune erreur.
        init_requests_schema_fast(conn, busy_timeout=5_000, cache_size=64_000, mmap_size=0)
        columns = [str(row[1]) for row in conn.execute("PRAGMA table_info(requests)")]
        assert len(columns) == len(set(columns))
    finally:
        conn.close()
