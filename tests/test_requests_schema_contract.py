"""Schema/INSERT contract: one column list, no silent 35/36 drift."""

from __future__ import annotations

import re
import sqlite3

from app.db import _INSERT_REQUESTS_SQL, init_requests_schema


def test_insert_columns_match_the_real_requests_schema():
    conn = sqlite3.connect(":memory:")
    try:
        init_requests_schema(conn, busy_timeout=5000, cache_size=1000, mmap_size=1024)
        schema_columns = {row[1] for row in conn.execute("PRAGMA table_info(requests)")}
    finally:
        conn.close()

    match = re.search(
        r"INSERT\s+OR\s+REPLACE\s+INTO\s+requests\s*\((.*?)\)\s*VALUES",
        _INSERT_REQUESTS_SQL,
        flags=re.IGNORECASE | re.DOTALL,
    )
    assert match, _INSERT_REQUESTS_SQL
    # Les identifiants peuvent être quotés dans le SQL (`"429_class"` n'est
    # pas un token nu valide) : on compare les noms NORMALISÉS au schéma.
    insert_columns = [part.strip().strip('"`[]') for part in match.group(1).split(",") if part.strip()]
    assert insert_columns
    assert len(insert_columns) == len(set(insert_columns)), "colonne dupliquée dans l'INSERT"
    assert set(insert_columns) <= schema_columns
    # Colonnes historiques présentes mais non écrites par l'INSERT principal.
    assert schema_columns - set(insert_columns) <= {"hedged", "winner_station"}
    assert _INSERT_REQUESTS_SQL.count("?") == len(insert_columns)


def test_429_class_and_reset_at_are_persisted():
    """[429-client 2026-12-16] `429_class`/`reset_at` migrées mais JAMAIS
    écrites (`opencode.py:1109-1146` ne remplissait que 32 colonnes) : un
    refus restait intraçable hors de debug.log. Insertion bout-en-bout."""
    import threading

    from observability import db as odb

    conn = sqlite3.connect(":memory:")
    try:
        init_requests_schema(conn, busy_timeout=5000, cache_size=1000, mmap_size=1024)
        lock = threading.Lock()
        state = odb.BatchState(commit_interval=3600.0, commit_batch=1000)
        row = tuple([None] * _INSERT_REQUESTS_SQL.count("?"))
        row = (
            ("req429", "2026-12-16T10:10:01Z", "m", "m", 100, 0, 0, 0, 0, "HTTP 429")
            + row[10:-2]
            + ("quota", "2026-12-17T00:00:00Z")
        )
        assert len(row) == _INSERT_REQUESTS_SQL.count("?")
        odb.insert_sync(conn, lock, state, row, debug_fn=lambda _m: None)
        odb.flush(conn, lock, state, debug_fn=lambda _m: None)
        got = conn.execute(
            'SELECT "429_class", reset_at FROM requests WHERE id = ?', ("req429",)
        ).fetchone()
        assert got == ("quota", "2026-12-17T00:00:00Z"), got
    finally:
        conn.close()


def test_server_host_is_indexed_for_quality_rebuild():
    conn = sqlite3.connect(":memory:")
    try:
        init_requests_schema(conn, busy_timeout=5000, cache_size=1000, mmap_size=1024)
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(requests)")}
    finally:
        conn.close()
    assert "idx_requests_server_host_time" in indexes
