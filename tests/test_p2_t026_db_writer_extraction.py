"""[025 T026 / FR-021] Extraction DB writer → app/db/writer.py.

Preuves verrouillées :
- les fonctions du writer vivent dans ``app.db.writer`` et ``opencode.py`` en
  garde les alias de façade (identité stricte, seams de test intacts) ;
- importer ``opencode`` dans un interpréteur neuf n'ouvre AUCUNE connexion
  sqlite partagée (``_conn`` reste ``None`` à l'import) ;
- la première utilisation (``_db_conn``) ouvre la connexion et crée les
  schémas ``requests``, ``free_model_usage`` et ``token_counters_daily``.
"""

from __future__ import annotations

import inspect
import subprocess
import sys

import opencode as oc
from app.db import writer as writer_mod


def test_writer_symbols_live_in_app_db_writer():
    for name in (
        "_db_writer_loop",
        "_save_request",
        "_restore_token_counters",
        "_token_counters_backfill_bg",
        "_restore_token_counters_async",
        "_bump_token_counters_sync",
        "_token_usage",
        "_token_lock",
        "_attribute_server_host",
    ):
        assert hasattr(writer_mod, name), f"app.db.writer.{name} manquant"
        assert getattr(oc, name) is getattr(writer_mod, name), f"alias façade divergent pour {name}"
    assert inspect.getsourcefile(oc._save_request).replace("\\", "/").endswith("app/db/writer.py")


def _probe(code: str) -> str:
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )
    assert proc.returncode == 0, f"probe échoué:\n{proc.stdout}\n{proc.stderr}"
    return (proc.stdout or "") + (proc.stderr or "")


def test_import_does_not_open_sqlite_connection():
    out = _probe(
        "import opencode as oc;"
        "print('CONN:', oc._conn);"
        "print('HAS_CONN_FN:', callable(oc._db_conn))"
    )
    assert "CONN: None" in out
    assert "HAS_CONN_FN: True" in out


def test_db_conn_lazy_creates_schema_once(tmp_path, monkeypatch):
    db_path = tmp_path / "requests.db"
    monkeypatch.setattr(oc, "_db_path", str(db_path))
    monkeypatch.setattr(oc, "_conn", None)
    try:
        conn = oc._db_conn()
        assert oc._conn is conn
        assert conn is oc._db_conn(), "la connexion doit être mémorisée"
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"requests", "free_model_usage", "token_counters_daily"} <= tables
        assert db_path.exists()
    finally:
        if oc._conn is not None:
            oc._conn.close()
        monkeypatch.setattr(oc, "_conn", None)
