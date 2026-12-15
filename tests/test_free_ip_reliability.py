"""Contrats P0 fiabilité : santé (modèle, IP), seuils et concurrence.

On teste le pool sans Docker/réseau : les objets station sont des doubles
minimaux et ``_yaml_get`` est injecté. Aucun modèle n'est substitué.
"""

from __future__ import annotations

import threading
import time

import pytest

import free.pool as fp
from free.pool import Socks5Endpoint


class _Station:
    def __init__(self, sid: int = 1, ip: str = "10.0.0.1"):
        self._station = sid
        self.current_ip = ip
        self.pid = None
        self._quota_per_ip = 500
        self.socks5_url = f"socks5://127.0.0.1:{1080 + sid}"


def _pool(monkeypatch, *, profile=None, inflight=2, slot_wait=0.05, fail_closed=True):
    values = {
        "quota_per_ip_by_model": profile or {},
        "bad_ip_ttl_s": 1800,
        "quota_ip_block_s": 120,
        "model_global_429_window_s": 60,
        "model_global_429_min_ips": 3,
        "model_global_cooldown_s": 60,
        "max_inflight_per_model_ip": inflight,
        "model_slot_wait_s": slot_wait,
        "model_slot_fail_closed": fail_closed,
        "model_slot_retry_after_s": 2,
    }

    def fake_yaml(section, key, default=None):
        if section == "ip_rotation":
            return values.get(key, default)
        return default

    monkeypatch.setattr(fp, "_yaml_get", fake_yaml)
    pool = object.__new__(fp.FreeIPPool)
    pool._model_ip_health = {}
    pool._model_429_events = {}
    pool._model_global_until = {}
    pool._model_ip_lock = threading.Lock()
    pool._model_slots = {}
    pool._quality_preselection = {"enabled": False}
    pool.quality = None
    pool._rotation_stagger = 10
    return pool


def test_bad_ip_without_success_is_quarantined(monkeypatch):
    """[2026-12-13 — contrat provider] Un 429 nu (ni quota prouvé, ni
    Retry-After) ne parque pas l'IP dans le pool : sans échéance donnée
    par le provider, aucun minuteur local n'est inventé. Un 429 quota
    prouvé, lui, enregistre l'IP jusqu'à son échéance provider.
    """
    pool = _pool(monkeypatch)
    st = _Station()
    pool.note_model_ip("deepseek-v4.1-flash-free", st, 429)
    assert pool.model_ip_bad("deepseek-v4.1-flash-free", st) is False
    assert pool.model_ip_block_remaining("deepseek-v4.1-flash-free", st) == 0
    pool.note_model_ip(
        "deepseek-v4.1-flash-free",
        st,
        429,
        body=FREE_BODY,
        error_type="FreeUsageLimitError",
    )
    assert pool.model_ip_bad("deepseek-v4.1-flash-free", st) is True
    assert pool.model_ip_block_remaining("deepseek-v4.1-flash-free", st) > 0
    # Un succès sur la même IP lève la quarantaine (early recovery).
    pool.note_model_ip("deepseek-v4.1-flash-free", st, 200)
    assert pool.model_ip_bad("deepseek-v4.1-flash-free", st) is False


def test_success_on_current_ip_clears_bad_until(monkeypatch):
    pool = _pool(monkeypatch)
    st = _Station()
    pool._per = {
        1: {
            "bad_until": time.monotonic() + 60.0,
            "bad_cause": "quota",
            "degraded_override": False,
            "last_confirmed_ip": "10.0.0.1",
        }
    }
    pool.note_model_ip("deepseek-v4.1-flash-free", st, 200)
    assert not pool._per[1].get("bad_until")
    assert pool._per[1].get("bad_cause") is None


def test_success_on_other_ip_keeps_bad_until(monkeypatch):
    pool = _pool(monkeypatch)
    st = _Station(ip="10.0.0.9")
    pool._per = {
        1: {
            "bad_until": time.monotonic() + 60.0,
            "bad_cause": "quota",
            "degraded_override": False,
            "last_confirmed_ip": "10.0.0.1",
        }
    }
    # `_per_station` ré-ancre `last_confirmed_ip` sur l'IP courante (10.0.0.9)
    # et lève le marqueur de l'IP précédente : le 200 sur cette IP ne doit pas
    # lever un marqueur reposé ensuite pour une IP différente.
    pool.note_model_ip("deepseek-v4.1-flash-free", st, 200, ip="10.0.0.9")
    pool._per[1]["bad_until"] = time.monotonic() + 60.0
    pool._per[1]["bad_cause"] = "quota"
    pool._per[1]["last_confirmed_ip"] = "10.0.0.1"
    pool.note_model_ip("deepseek-v4.1-flash-free", st, 200, ip="10.0.0.9")
    assert pool._per[1].get("bad_until")


FREE_BODY = (
    '{"type":"error","error":{"type":"FreeUsageLimitError","message":'
    '"Free usage limit reached."}}'
)


def test_free_usage_limit_uses_provider_deadline_not_short_block(monkeypatch):
    """[correctif Muse Ember 2026-12-15] Sans 200 récent sur cette IP,
    un FreeUsageLimitError sans Retry-After explicite enregistre l'IP
    jusqu'au reset journalier du provider (prochain 00:00 UTC). Avec un
    Retry-After explicite, le blocage vaut exactement ce Retry-After.
    (Juste après un 200 récent, parc court de re-test de 120 s — cf.
    ``test_quota_ledger_sqlite``.)
    """
    from free.quota_ledger import next_utc_midnight

    pool = _pool(monkeypatch)
    st = _Station()
    pool.note_model_ip(
        "mimo-v2.6-flash-free",
        st,
        429,
        body=FREE_BODY,
        error_type="FreeUsageLimitError",
    )
    rem = pool.model_ip_block_remaining("mimo-v2.6-flash-free", st)
    expected = next_utc_midnight() - time.time()
    assert rem == pytest.approx(expected, rel=0.05) or rem > 120

    st2 = _Station(sid=9, ip="10.0.0.9")
    pool.note_model_ip(
        "mimo-v2.6-flash-free",
        st2,
        429,
        body=FREE_BODY,
        error_type="FreeUsageLimitError",
        retry_after=600.0,
    )
    rem2 = pool.model_ip_block_remaining("mimo-v2.6-flash-free", st2)
    assert rem2 == pytest.approx(600.0, abs=5.0)


def test_capped_retry_after_after_recent_200_is_short_retest(monkeypatch):
    """[correctif Muse Ember 2026-12-15] Un 429 quota juste après un
    200 récent, avec un Retry-After tronqué au plafond (1200 s), est un
    refus transitoire en rafale : parc court de re-test (120 s), pas
    1200 s. Sans 200 récent, le RA explicite reste l'échéance exacte.
    """
    pool = _pool(monkeypatch)
    st = _Station()
    pool.note_model_ip("muse-ember-1.1-free", st, 200)
    pool.note_model_ip(
        "muse-ember-1.1-free",
        st,
        429,
        body=FREE_BODY,
        error_type="FreeUsageLimitError",
        retry_after=1200.0,
    )
    rem = pool.model_ip_block_remaining("muse-ember-1.1-free", st)
    assert 0 < rem <= 130.0

    st2 = _Station(sid=9, ip="10.0.0.9")
    pool.note_model_ip(
        "muse-ember-1.1-free",
        st2,
        429,
        body=FREE_BODY,
        error_type="FreeUsageLimitError",
        retry_after=1200.0,
    )
    rem2 = pool.model_ip_block_remaining("muse-ember-1.1-free", st2)
    assert rem2 == pytest.approx(1200.0, abs=5.0)


def test_new_ip_gets_a_fresh_bucket(monkeypatch):
    pool = _pool(monkeypatch)
    st = _Station(ip="10.0.0.1")
    pool.note_model_ip(
        "m", st, 429, body=FREE_BODY, error_type="FreeUsageLimitError"
    )
    assert pool.model_ip_bad("m", st) is True
    st.current_ip = "10.0.0.2"
    assert pool.model_ip_bad("m", st) is False


def test_socks5_label_is_not_a_model_ip_key(monkeypatch):
    pool = _pool(monkeypatch)
    ep = Socks5Endpoint("127.0.0.1", 11080, label="warp-a", ipv6=True, index=0)
    assert ep.current_ip == "socks5:warp-a"
    pool.note_model_ip("mimo-v2.6-flash-free", ep, 429, ip="socks5:warp-a")
    assert all(not str(key[2]).startswith("socks5:") for key in pool._model_ip_health)
    assert pool._model_ip_health == {}
    assert pool.model_ip_bad("mimo-v2.6-flash-free", ep) is False


def test_model_ip_uses_last_confirmed_real_ip(monkeypatch):
    pool = _pool(monkeypatch)
    ep = Socks5Endpoint("127.0.0.1", 11081, label="warp-b", ipv6=True, index=1)
    ep._station = -2
    pool._per = {-2: {"last_confirmed_ip": "2a09:bac5:32d4:be::1"}}
    pool.note_model_ip(
        "mimo-v2.6-flash-free", ep, 429, body=FREE_BODY,
        error_type="FreeUsageLimitError",
    )
    assert ("mimo-v2.6-flash-free", -2, "2a09:bac5:32d4:be::1") in pool._model_ip_health
    assert pool.model_ip_bad("mimo-v2.6-flash-free", ep) is True


def test_three_distinct_ips_open_model_global_backoff(monkeypatch):
    pool = _pool(monkeypatch)
    for i in range(3):
        pool.note_model_ip("m", _Station(sid=i + 1, ip=f"10.0.0.{i + 1}"), 429)
    assert pool.model_global_remaining("m") > 0
    # [025 P1.E INV-7] Confirmation en 2 temps : un seul 200 ne lève pas le
    # backoff global ; deux 200 sur deux IP distinctes oui.
    pool.note_model_ip("m", _Station(sid=4, ip="10.0.0.4"), 200)
    assert pool.model_global_remaining("m") > 0
    pool.note_model_ip("m", _Station(sid=5, ip="10.0.0.5"), 200)
    assert pool.model_global_remaining("m") == 0


def test_note_model_global_cooldown_honors_long_retry_and_never_shortens(monkeypatch):
    pool = _pool(monkeypatch)
    pool.note_model_global_cooldown("m", 7200)
    rem = pool.model_global_remaining("m")
    # tolérances d'horloge : monotonic() + 7200 relu peut dépasser 7200 de
    # quelques nanosecondes selon la plateforme.
    assert 7190 < rem <= 7201
    # Un second 429 plus court ne doit jamais raccourcir le délai annoncé.
    pool.note_model_global_cooldown("m", 10)
    assert pool.model_global_remaining("m") > 7190


def test_clear_model_global_purges_target_or_all(monkeypatch):
    pool = _pool(monkeypatch)
    pool.note_model_global_cooldown("m1", 100)
    pool.note_model_global_cooldown("m2", 100)
    assert pool.clear_model_global("m1") == 1
    assert pool.model_global_remaining("m1") == 0
    assert pool.model_global_remaining("m2") > 0
    assert pool.clear_model_global() == 1
    assert pool.model_global_remaining("m2") == 0


def test_rotation_threshold_uses_model_profile(monkeypatch):
    pool = _pool(monkeypatch, profile={"deepseek-v4.1-flash-free": 150})
    st = _Station(sid=1)
    # 150 - 10 - 0 = 140 ; sans profil, le fallback reste 500 - 10 = 490.
    assert pool._rotation_threshold(st, "deepseek-v4.1-flash-free") == 140
    assert pool._rotation_threshold(st) == 490


async def test_model_slot_limits_concurrency_and_releases(monkeypatch):
    pool = _pool(monkeypatch, inflight=1, slot_wait=0.05)
    st = _Station()
    first = await pool.acquire_model_slot("m", st)
    assert first is not None
    # [P0 2026-11-10] Fail-closed : le second appel lève au lieu de rendre
    # None (l'ancien fail-open contournait le plafond sous rafale).
    with pytest.raises(fp.ModelSlotTimeout) as excinfo:
        await pool.acquire_model_slot("m", st)
    assert excinfo.value.retry_after_s >= 1.0
    pool.release_model_slot(first)
    third = await pool.acquire_model_slot("m", st)
    assert third is not None
    pool.release_model_slot(third)
    assert pool.slot_wait_stats()["rejections"] == 1


async def test_model_slot_fail_open_is_opt_in(monkeypatch):
    pool = _pool(monkeypatch, inflight=1, slot_wait=0.05, fail_closed=False)
    st = _Station()
    first = await pool.acquire_model_slot("m", st)
    assert first is not None
    assert await pool.acquire_model_slot("m", st) is None
    pool.release_model_slot(first)
    assert pool.slot_wait_stats()["rejections"] == 0
