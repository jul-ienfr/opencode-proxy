"""QuotaLedger SQLite backend tests (registry.db)."""

from __future__ import annotations

from free.quota_ledger import QuotaLedger

NOW = 1_793_000_000.0


def test_quota_ledger_persists_buckets_in_registry_db(tmp_path):
    db = tmp_path / "registry.db"
    ledger = QuotaLedger(path=str(db), persist=True, clock=lambda: NOW)
    ledger.note_request("1.1.1.1", "m", now=NOW)
    ledger.note_result(
        "1.1.1.1",
        "m",
        429,
        error_type="FreeUsageLimitError",
        retry_after=100.0,
        now=NOW,
    )
    ledger.flush()
    assert ledger.is_exhausted("1.1.1.1", "m", now=NOW)
    assert ledger.reset_at("1.1.1.1", "m", now=NOW) == NOW + 100.0

    reopened = QuotaLedger(path=str(db), persist=True, clock=lambda: NOW)
    assert reopened.is_exhausted("1.1.1.1", "m", now=NOW)
    assert reopened.reset_at("1.1.1.1", "m", now=NOW) == NOW + 100.0

    reopened.note_result("1.1.1.1", "m", 200, now=NOW)
    reopened.flush()
    again = QuotaLedger(path=str(db), persist=True, clock=lambda: NOW)
    assert not again.is_exhausted("1.1.1.1", "m", now=NOW)


def test_last_ok_at_survives_sqlite_restart(tmp_path):
    """Le dernier 200 survit au restart (colonne additive).

    [correctif Muse Ember 2026-12-15] Un 429 quota SANS Retry-After
    explicite juste après un 200 est un refus transitoire (rafale) :
    parc court de re-test (120 s), pas jusqu'au reset journalier. Sans
    200 récent, le reset journalier reste l'échéance.
    """
    db = tmp_path / "registry.db"
    ledger = QuotaLedger(path=str(db), persist=True, clock=lambda: NOW)
    ledger.note_result("9.9.9.9", "m", 200, now=NOW)
    ledger.flush()
    assert ledger.verdict("9.9.9.9", "m", now=NOW)["last_ok_at"] == NOW

    reopened = QuotaLedger(path=str(db), persist=True, clock=lambda: NOW + 60.0)
    verdict = reopened.verdict("9.9.9.9", "m", now=NOW + 60.0)
    assert verdict["last_ok_at"] == NOW
    assert verdict["verdict"] == "hot"

    # 429 sans Retry-After 2 min après le 200 (post-restart) : refus
    # transitoire après preuve 200 → parc court de re-test (120 s).
    reopened.note_result(
        "9.9.9.9",
        "m",
        429,
        error_type="FreeUsageLimitError",
        retry_after=0.0,
        now=NOW + 120.0,
    )
    assert reopened.reset_at("9.9.9.9", "m", now=NOW + 120.0) == NOW + 240.0


def test_migration_last_ok_at_sur_copie_sans_perte(tmp_path):
    """[P1.B/T013] Migration additive testée sur copie (constitution XIII).

    Une base ancienne (``quota_buckets`` sans ``last_ok_at``) est migrée
    par ``apply_schema`` sur une copie backupée via ``VACUUM INTO`` :
    colonne ajoutée, lignes préservées, ``integrity_check`` ok, et le
    cycle 200 → restart → 429 sans Retry-After donne un parc court de
    re-test (120 s), pas un parc jusqu'à minuit UTC.
    """
    import sqlite3

    from rotation.infrastructure.db.migrate import apply_schema, connect

    src = tmp_path / "before.db"
    conn = sqlite3.connect(src)
    conn.execute(
        "CREATE TABLE quota_buckets ("
        " ip TEXT, model TEXT, day TEXT, bucket TEXT, used INTEGER,"
        " successes INTEGER, failures INTEGER, last_status INTEGER,"
        " last_error TEXT, reset_at REAL, source TEXT,"
        " first_seen_at REAL, last_seen_at REAL,"
        ' PRIMARY KEY(ip, model, day, bucket))'
    )
    conn.execute(
        "INSERT INTO quota_buckets VALUES"
        "('9.9.9.7','m','20261214','default',3,2,1,429,'FreeUsageLimitError',"
        f"{NOW + 86000},'observed',{NOW - 600},{NOW - 60})"
    )
    conn.commit()
    conn.close()

    backup = tmp_path / "backup.db"
    conn = sqlite3.connect(src)
    conn.execute("VACUUM INTO ?", (str(backup),))
    conn.close()

    conn = connect(src)
    apply_schema(conn)
    conn.close()

    conn = sqlite3.connect(src)
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    cols = [r[1] for r in conn.execute("PRAGMA table_info(quota_buckets)")]
    assert "last_ok_at" in cols
    n = conn.execute("SELECT COUNT(*) FROM quota_buckets").fetchone()[0]
    assert n == 1
    conn.close()

    ledger = QuotaLedger(path=str(src), persist=True, clock=lambda: NOW)
    ledger.note_result("9.9.9.7", "m", 200, now=NOW + 10.0)
    ledger.flush()
    reopened = QuotaLedger(path=str(src), persist=True, clock=lambda: NOW + 70.0)
    reopened.note_result(
        "9.9.9.7",
        "m",
        429,
        error_type="FreeUsageLimitError",
        retry_after=0.0,
        now=NOW + 130.0,
    )
    assert reopened.reset_at("9.9.9.7", "m", now=NOW + 130.0) == NOW + 250.0


def test_retry_after_after_recent_200_keeps_provider_deadline(tmp_path):
    """[2026-12-13 — contrat provider] Un Retry-After explicite enregistré
    après un 200 récent vaut ``now + RA`` — pas de raccourci 120 s.
    Seul un NOUVEAU 200 postérieur au 429 libère l'IP.

    [correctif Muse Ember 2026-12-15] Le plafond opencode
    (``free.cooldown_cap_s`` = 1200 s) tronque le Retry-After amont
    (plusieurs heures, distance à minuit UTC) AVANT qu'il n'arrive ici :
    un RA reçu vaut donc souvent exactement le plafond. Après un 200
    récent (≤300 s, même éclat de trafic que le 429), ce RA tronqué ne
    distingue plus un vrai reset journalier d'un refus transitoire en
    rafale : parc court de re-test (120 s), comme le cas sans RA.
    Sans 200 récent, le RA explicite reste l'échéance provider exacte.
    """
    db = tmp_path / "registry.db"
    ledger = QuotaLedger(path=str(db), persist=True, clock=lambda: NOW)
    ledger.note_result("9.9.9.8", "m", 200, now=NOW)
    ledger.note_result(
        "9.9.9.8",
        "m",
        429,
        error_type="FreeUsageLimitError",
        retry_after=1200.0,
        now=NOW + 60.0,
    )
    # RA == plafond (1200) juste après un 200 récent : refus transitoire
    # en rafale — parc court de re-test 120 s, pas 1200 s.
    assert ledger.reset_at("9.9.9.8", "m", now=NOW + 60.0) == NOW + 60.0 + 120.0
    verdict = ledger.verdict("9.9.9.8", "m", now=NOW + 60.0)
    assert verdict["verdict"] == "cooling"
    assert verdict["cooling_until"] == NOW + 60.0 + 120.0
    assert verdict["last_ok_at"] == NOW
    # Toujours bloquée avant l'échéance, libérable à l'échéance. Un nouveau
    # 200 postérieur au 429 libère immédiatement (branche 200).
    assert ledger.is_exhausted("9.9.9.8", "m", now=NOW + 179.0)
    assert not ledger.is_exhausted("9.9.9.8", "m", now=NOW + 180.0)

    # Sans 200 récent, le RA explicite reste l'échéance provider exacte.
    ledger.note_result(
        "9.9.9.8",
        "m",
        429,
        error_type="FreeUsageLimitError",
        retry_after=1200.0,
        now=NOW + 2000.0,
    )
    assert ledger.reset_at("9.9.9.8", "m", now=NOW + 2000.0) == NOW + 2000.0 + 1200.0


def test_sqlite_purges_legacy_socks5_station_keys(tmp_path):
    db = tmp_path / "registry.db"
    ledger = QuotaLedger(path=str(db), persist=True, clock=lambda: NOW)
    ledger.note_result(
        "socks5:warp-ipv6-4",
        "m",
        429,
        error_type="FreeUsageLimitError",
        retry_after=1200.0,
        now=NOW,
    )
    ledger.flush()
    assert ledger.is_exhausted("socks5:warp-ipv6-4", "m", now=NOW)

    reopened = QuotaLedger(path=str(db), persist=True, clock=lambda: NOW)
    assert not reopened.is_exhausted("socks5:warp-ipv6-4", "m", now=NOW)
    assert [row for row in reopened.snapshot() if row["ip"].startswith("socks5:")] == []

    # La purge est durable : une nouvelle ouverture ne les revoit pas.
    again = QuotaLedger(path=str(db), persist=True, clock=lambda: NOW)
    assert again.snapshot() == []


def test_quota_ledger_json_backend_is_unchanged(tmp_path):
    path = tmp_path / "ledger.json"
    ledger = QuotaLedger(path=str(path), persist=True, clock=lambda: NOW)
    ledger.note_result(
        "2.2.2.2",
        "m",
        429,
        error_type="FreeUsageLimitError",
        retry_after=50.0,
        now=NOW,
    )
    ledger.flush()
    assert path.exists()
    restored = QuotaLedger(path=str(path), persist=True, clock=lambda: NOW)
    assert restored.is_exhausted("2.2.2.2", "m", now=NOW)
