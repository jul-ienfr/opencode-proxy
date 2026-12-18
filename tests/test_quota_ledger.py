"""Contrats du ledger de quota free ``(IP, jour UTC, bucket)``."""

from __future__ import annotations

import json
import sqlite3
import time

from free.quota_ledger import (
    QuotaLedger,
    bucket_for,
    next_utc_midnight,
    server_ip_key,
    utc_day,
)

NOW = 1_700_000_000.0  # 2023-11-14T22:13:20Z
MIDNIGHT = 1_700_006_400.0  # 2023-11-15T00:00:00Z
MODEL = "deepseek-v4.1-flash-free"
FREE_BODY = (
    '{"type":"error","error":{"type":"FreeUsageLimitError","message":'
    '"Free usage limit reached. Free models work in OpenCode ..."}}'
)


def test_server_ip_key_matches_handler():
    assert server_ip_key("187.40.18.94") == "187.40.18.94"
    assert server_ip_key(" 187.40.18.94 ") == "187.40.18.94"
    assert server_ip_key("2001:db8:abcd:1234:5678:9abc:def0:1111") == "2001:db8:abcd:1234"
    assert server_ip_key("2001:db8::1") == "2001:db8::1"
    assert server_ip_key("[2001:db8:abcd:1234::1]:443") == "2001:db8:abcd:1234"
    assert server_ip_key("1.2.3.4, 5.6.7.8") == "1.2.3.4"
    assert server_ip_key("") == "unknown"
    assert server_ip_key(None) == "unknown"


def test_utc_day_and_reset():
    assert utc_day(NOW) == "20231114"
    assert next_utc_midnight(NOW) == MIDNIGHT
    assert next_utc_midnight(MIDNIGHT) == MIDNIGHT + 86_400


def test_bucket_mode():
    assert bucket_for(MODEL) == "default"
    assert bucket_for(MODEL, "model_prefix") == "de"
    assert bucket_for("flint-40b-free", "model_prefix") == "fl"
    assert bucket_for("", "model_prefix") == "default"


def test_free_usage_429_marks_bucket_until_midnight():
    ledger = QuotaLedger(persist=False, clock=lambda: NOW)
    ledger.note_request("10.0.0.7", MODEL)
    ledger.note_result(
        "10.0.0.7",
        MODEL,
        429,
        error_type="FreeUsageLimitError",
        retry_after=MIDNIGHT - NOW,
        body=FREE_BODY,
    )
    assert ledger.is_exhausted("10.0.0.7", MODEL) is True
    assert ledger.usable("10.0.0.7", MODEL) == (False, "daily-bucket-exhausted")
    assert ledger.reset_at("10.0.0.7", MODEL) == MIDNIGHT
    assert ledger.headroom("10.0.0.7", MODEL) == 0


def test_retry_after_cap_does_not_shorten_provider_reset():
    """[contrat provider 2026-12-13] ``max_block_s`` est déprécié/ignoré.

    Un Retry-After explicite fixe l'échéance exacte (ici minuit) : l'IP
    n'est jamais re-testable avant, même si un plafond est configuré.
    """
    ledger = QuotaLedger(persist=False, clock=lambda: NOW, max_block_s=1200)
    ledger.note_result(
        "10.0.0.7",
        MODEL,
        429,
        error_type="FreeUsageLimitError",
        retry_after=MIDNIGHT - NOW,
        body=FREE_BODY,
    )
    assert ledger.reset_at("10.0.0.7", MODEL) == MIDNIGHT
    assert ledger.is_exhausted("10.0.0.7", MODEL) is True
    # Toujours épuisée juste avant l'échéance provider.
    ledger.clock = lambda: MIDNIGHT - 1
    assert ledger.is_exhausted("10.0.0.7", MODEL) is True
    # À l'échéance, l'IP redevient candidate.
    ledger.clock = lambda: MIDNIGHT
    assert ledger.is_exhausted("10.0.0.7", MODEL) is False


def test_same_ip_different_model_shares_default_bucket():
    ledger = QuotaLedger(persist=False, clock=lambda: NOW)
    ledger.note_result(
        "10.0.0.8",
        "mimo-v2.6-flash-free",
        429,
        error_type="FreeUsageLimitError",
        retry_after=MIDNIGHT - NOW,
    )
    assert ledger.is_exhausted("10.0.0.8", MODEL) is True


def test_transient_429_with_explicit_retry_after_bounds_ip():
    """[contrat provider 2026-12-13] Un Retry-After explicite borne toujours
    la réutilisation de l'IP, même sur un 429 non classé quota."""
    ledger = QuotaLedger(persist=False, clock=lambda: NOW)
    ledger.note_result(
        "10.0.0.9",
        MODEL,
        429,
        error_type="Transient429",
        retry_after=30,
        body='{"error":{"message":"Endpoint is unavailable"}}',
    )
    assert ledger.reset_at("10.0.0.9", MODEL) == NOW + 30
    assert ledger.is_exhausted("10.0.0.9", MODEL) is True
    ledger.clock = lambda: NOW + 31
    assert ledger.is_exhausted("10.0.0.9", MODEL) is False
    assert ledger.usable("10.0.0.9", MODEL) == (True, None)


def test_quota_429_capped_after_recent_200_gets_short_retest():
    """[cooldown-quota-apres-200] Un 429 quota ≤300 s après un 200 prouvé,
    avec Retry-After tronqué au plafond opencode (1200 s), donne un
    re-test court (120 s) au lieu d'un parcage 20 min/minuit."""
    ledger = QuotaLedger(persist=False, clock=lambda: NOW)
    ledger.note_result("10.0.0.11", MODEL, 200)
    ledger.note_result(
        "10.0.0.11",
        MODEL,
        429,
        error_type="FreeUsageLimitError",
        retry_after=1200.0,
        body=FREE_BODY,
    )
    assert ledger.reset_at("10.0.0.11", MODEL) == NOW + 120
    ledger.clock = lambda: NOW + 121
    assert ledger.is_exhausted("10.0.0.11", MODEL) is False


def test_quota_429_without_retry_after_after_recent_200_gets_short_retest():
    ledger = QuotaLedger(persist=False, clock=lambda: NOW)
    ledger.note_result("10.0.0.12", MODEL, 200)
    ledger.note_result(
        "10.0.0.12",
        MODEL,
        429,
        error_type="FreeUsageLimitError",
        retry_after=None,
        body=FREE_BODY,
    )
    assert ledger.reset_at("10.0.0.12", MODEL) == NOW + 120


def test_success_clears_exhaustion():
    ledger = QuotaLedger(persist=False, clock=lambda: NOW)
    ledger.note_result(
        "10.0.0.10",
        MODEL,
        429,
        error_type="FreeUsageLimitError",
        retry_after=MIDNIGHT - NOW,
    )
    assert ledger.is_exhausted("10.0.0.10", MODEL) is True
    ledger.note_result("10.0.0.10", MODEL, 200)
    assert ledger.is_exhausted("10.0.0.10", MODEL) is False


def test_expiry_by_time():
    ledger = QuotaLedger(persist=False, clock=lambda: NOW)
    ledger.note_result(
        "10.0.0.11",
        MODEL,
        429,
        error_type="FreeUsageLimitError",
        retry_after=1000,
    )
    assert ledger.usable("10.0.0.11", MODEL, now=NOW + 500)[0] is False
    assert ledger.usable("10.0.0.11", MODEL, now=NOW + 1001)[0] is True


def test_model_prefix_mode_separates_buckets():
    ledger = QuotaLedger(persist=False, bucket_mode="model_prefix", clock=lambda: NOW)
    ledger.note_result(
        "10.0.0.12",
        "deepseek-v4.1-flash-free",
        429,
        error_type="FreeUsageLimitError",
        retry_after=MIDNIGHT - NOW,
    )
    assert ledger.is_exhausted("10.0.0.12", "deepseek-v4.1-flash-free") is True
    assert ledger.is_exhausted("10.0.0.12", "flint-40b-free") is False


def test_earliest_reset_filters_bucket():
    ledger = QuotaLedger(persist=False, clock=lambda: NOW)
    ledger.note_result(
        "10.0.0.13",
        MODEL,
        429,
        error_type="FreeUsageLimitError",
        retry_after=MIDNIGHT - NOW,
    )
    assert ledger.earliest_reset() == MIDNIGHT
    assert ledger.earliest_reset(bucket="default") == MIDNIGHT
    assert ledger.earliest_reset(bucket="fl") is None


def test_persistence_round_trip(tmp_path):
    path = tmp_path / "quota_ledger.json"
    ledger = QuotaLedger(path=str(path), persist=True, clock=lambda: NOW)
    ledger.note_request("10.0.0.14", MODEL)
    ledger.note_result(
        "10.0.0.14",
        MODEL,
        429,
        error_type="FreeUsageLimitError",
        retry_after=MIDNIGHT - NOW,
    )
    ledger.flush()

    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["version"] == 1
    assert any(item["ip"] == "10.0.0.14" for item in raw["items"])

    restored = QuotaLedger(path=str(path), persist=True, clock=lambda: NOW)
    assert restored.is_exhausted("10.0.0.14", MODEL) is True
    assert restored.reset_at("10.0.0.14", MODEL) == MIDNIGHT
    assert restored.headroom("10.0.0.14", MODEL) == 0


def test_logical_socks5_bucket_is_ignored_on_load(tmp_path):
    path = tmp_path / "quota_ledger.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "items": [
                    {
                        "ip": "socks5:warp-ipv6-4",
                        "day": "20231114",
                        "bucket": "default",
                        "requests": 0,
                        "failures": 223,
                        "last_status": 429,
                        "last_error": "FreeUsageLimitError",
                        "reset_at": MIDNIGHT,
                        "exhausted": True,
                        "source": "observed",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    ledger = QuotaLedger(path=str(path), persist=True, clock=lambda: NOW)
    assert ledger.snapshot() == []
    assert ledger.earliest_reset() is None


def test_parked_ips_only_returns_near_reset():
    ledger = QuotaLedger(persist=False, clock=lambda: NOW)
    ledger.note_result(
        "10.0.0.20",
        MODEL,
        429,
        error_type="FreeUsageLimitError",
        retry_after=600.0,
    )
    assert ledger.parked_ips(now=NOW, window_s=1800) == {"10.0.0.20"}
    assert ledger.parked_ips(now=NOW, window_s=60) == set()
    assert ledger.parked_ips(now=NOW + 601, window_s=1800) == set()


def test_snapshot_shape():
    ledger = QuotaLedger(persist=False, clock=lambda: NOW)
    ledger.note_result(
        "10.0.0.15",
        MODEL,
        429,
        error_type="FreeUsageLimitError",
        retry_after=MIDNIGHT - NOW,
    )
    rows = ledger.snapshot()
    assert len(rows) == 1
    row = rows[0]
    assert row["ip"] == "10.0.0.15"
    assert row["day"] == "20231114"
    assert row["bucket"] == "default"
    assert row["exhausted"] is True
    assert row["reset_at_iso"] == "2023-11-15T00:00:00Z"
    assert row["retry_in_s"] == MIDNIGHT - NOW


def test_200_persists_immediately():
    """Un 200 doit être sauvé tout de suite : un restart ne doit pas le perdre."""

    ledger = QuotaLedger(persist=False, clock=lambda: NOW)
    calls: list[bool] = []
    ledger._maybe_save = lambda force=False: calls.append(bool(force))
    ledger.note_request("10.0.0.30", MODEL)
    ledger.note_result(
        "10.0.0.30",
        MODEL,
        429,
        error_type="FreeUsageLimitError",
        retry_after=600.0,
    )
    ledger.note_result("10.0.0.30", MODEL, 200)
    assert calls[-1] is True
    assert ledger.is_exhausted("10.0.0.30", MODEL) is False


def test_recent_200_then_no_retry_after_429_is_a_short_rate_limit():
    """Un 200 suivi d'un 429 sans Retry-After ne doit pas parquer 24 h."""
    ledger = QuotaLedger(persist=False, clock=lambda: NOW)
    ledger.note_result("10.0.0.40", MODEL, 200)
    ledger.clock = lambda: NOW + 5
    ledger.note_result(
        "10.0.0.40",
        MODEL,
        429,
        error_type="FreeUsageLimitError",
        body=FREE_BODY,
    )
    assert ledger.is_exhausted("10.0.0.40", MODEL) is True
    assert ledger.reset_at("10.0.0.40", MODEL) == NOW + 5 + 120
    ledger.clock = lambda: NOW + 126
    assert ledger.is_exhausted("10.0.0.40", MODEL) is False
    assert ledger.usable("10.0.0.40", MODEL) == (True, None)


def test_old_200_then_no_retry_after_429_still_parks_to_midnight():
    """Passé la fenêtre de 5 min, un 429 sans RA reste un bucket quotidien."""
    ledger = QuotaLedger(persist=False, clock=lambda: NOW)
    ledger.note_result("10.0.0.41", MODEL, 200)
    ledger.clock = lambda: NOW + 400
    ledger.note_result(
        "10.0.0.41",
        MODEL,
        429,
        error_type="FreeUsageLimitError",
        body=FREE_BODY,
    )
    assert ledger.reset_at("10.0.0.41", MODEL) == next_utc_midnight(NOW + 400)


def test_sqlite_reload_evicts_oldest_beyond_cap_and_keeps_newest(tmp_path):
    """Au rechargement, le plafond garde les buckets les plus récemment vus."""
    db = tmp_path / "registry.db"
    first = QuotaLedger(path=str(db), max_entries=10_000, clock=lambda: NOW)
    for i in range(30):
        first.note_request(f"10.0.1.{i}", MODEL, now=NOW + i)
    first.flush()
    reloaded = QuotaLedger(path=str(db), max_entries=10, clock=lambda: NOW + 60)
    kept = {key[0] for key in reloaded._items}
    assert len(kept) == 10
    assert kept == {f"10.0.1.{i}" for i in range(20, 30)}


def test_sqlite_reload_cap_is_linear_for_large_ledger(tmp_path):
    """Régression gel du proxy : 20 000 lignes pour un plafond de 8 192.

    L'ancienne éviction ``while len > cap: min(dict)`` refaisait un scan
    complet à chaque retrait (~150 M d'itérations sous le GIL, ~19 s de boot
    et gel du processus lors d'un restart in-process). La sélection en une
    passe doit rester quasi instantanée tout en gardant les plus récents.
    """
    db = tmp_path / "registry.db"
    QuotaLedger(path=str(db), persist=True, clock=lambda: NOW)
    day = utc_day(NOW)
    rows = []
    for i in range(20_000):
        ip = f"10.{i // 256}.{i % 256}.1"
        rows.append(
            (ip, "default", day, "default", 1, 0, 0, 0, "", None, None,
             "observed", NOW, NOW + i)
        )
    con = sqlite3.connect(str(db))
    try:
        con.executemany(
            "INSERT INTO quota_buckets(ip, model, day, bucket, used, successes, "
            "failures, last_status, last_error, reset_at, last_ok_at, source, "
            "first_seen_at, last_seen_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
        con.commit()
    finally:
        con.close()
    started = time.monotonic()
    ledger = QuotaLedger(path=str(db), max_entries=8192, clock=lambda: NOW + 100)
    elapsed = time.monotonic() - started
    assert len(ledger._items) == 8192
    assert elapsed < 3.0, f"chargement + éviction trop lent: {elapsed:.2f}s"
    assert ("10.0.0.1", day, "default") not in ledger._items
    newest_ip = f"10.{19_999 // 256}.{19_999 % 256}.1"
    assert (newest_ip, day, "default") in ledger._items
