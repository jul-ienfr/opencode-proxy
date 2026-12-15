"""P1.E (US6/INV-7) — horloges de blocage unifiées + promotion prouvée.

Verrouille les invariants du lot :
- un verdict ledger court (120 s) borne aussi le blocage pool local :
  l'IP redevient au plus tôt routable que son reset ledger, jamais bloquée
  900 s au-delà ;
- un seul 200 ne purge pas l'historique modèle (confirmation en 2 temps) ;
- le cooldown modèle s'ouvre dès 2 IP distinctes (≥2 confirmé, pas 3) et
  un seul IP ne l'ouvre jamais ;
- gate de sonde absente/levée/None ⇒ aucun id nouvellement annoncé n'est
  appliqué (plus de promotion announce-only qui rend routable un id jamais
  prouvé) ; les ids déjà connus/trafiqués restent intacts.
"""

from __future__ import annotations

import threading

from test_free_probe import (
    _fake_fetch,
    _FakeGate,
    _isolated_st,
    _probe_doc,
)

import config.settings as _st
import free.pool as fp
from free.quota_ledger import QuotaLedger


class _Station:
    def __init__(self, sid: int = 1, ip: str = "10.0.0.1"):
        self._station = sid
        self.current_ip = ip
        self.pid = None
        self._quota_per_ip = 500
        self.socks5_url = f"socks5://127.0.0.1:{1080 + sid}"


def _pool(monkeypatch):
    values = {
        "bad_ip_ttl_s": 900,
        "quota_ip_block_s": 300,
        "model_global_429_window_s": 60,
        "model_global_429_min_ips": 2,
        "model_global_cooldown_s": 60,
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
    pool._model_global_ok_confirm: dict = {}
    pool._model_ip_lock = threading.Lock()
    pool._model_slots = {}
    pool._quality_preselection = {"enabled": False}
    pool.quality = None
    pool._rotation_stagger = 10
    pool._per = {}
    clock = {"now": 1_700_000_000.0}
    pool._ledger = QuotaLedger(persist=False, clock=lambda: clock["now"])
    pool._ledger_enabled = True
    pool._ledger_clock = clock
    return pool


def _free_usage_body() -> str:
    return (
        '{"type":"error","error":{"type":"FreeUsageLimitError","message":'
        '"Free usage limit reached."}}'
    )


def test_ip_liberee_par_ledger_routable_dans_horizon_pool(monkeypatch):
    pool = _pool(monkeypatch)
    st = _Station(sid=1, ip="10.0.0.1")
    # 200 ledger récent, puis le 429 réel via le pool : le ledger rend un
    # verdict court rate-limited-after-200 (120 s), le pool poserait
    # 300 s (quota_ip_block_s) sans unification des horloges.
    pool._ledger.note_result("10.0.0.1", "m", 200, now=pool._ledger_clock["now"])
    pool.note_model_ip(
        "m", st, 429, body=_free_usage_body(), error_type="FreeUsageLimitError", retry_after=120
    )
    verdict = pool._ledger.verdict("10.0.0.1", "m")
    assert verdict["verdict"] == "cooling"
    assert verdict["cooling_until"] is not None
    assert 0 < verdict["cooling_until"] - pool._ledger_clock["now"] <= 121
    rem = pool.model_ip_block_remaining("m", st)
    assert 0 < rem <= 125, f"le ledger libère à ~120 s, le pool doit suivre (rem={rem})"
    # Le verdict ledger expire → l'IP est routable malgré l'horizon pool.
    pool._ledger_clock["now"] += 121
    assert pool.model_ip_bad("m", st) is False


def test_429_global_confirme_sur_deux_ip(monkeypatch):
    pool = _pool(monkeypatch)
    pool.note_model_ip("m", _Station(sid=1, ip="10.0.0.1"), 429)
    # Un seul IP ne doit JAMAIS ouvrir le cooldown modèle.
    assert pool.model_global_remaining("m") == 0
    pool.note_model_ip("m", _Station(sid=2, ip="10.0.0.2"), 429)
    # Seuil INV-7 : 2 IP distinctes confirmées suffisent (plancher code 2,
    # config livrée à 2) — pas 3 exigées.
    assert pool.model_global_remaining("m") > 0


def test_un_seul_200_ne_purge_pas_historique_modele(monkeypatch):
    pool = _pool(monkeypatch)
    for i in range(2):
        pool.note_model_ip("m", _Station(sid=i + 1, ip=f"10.0.0.{i + 1}"), 429)
    assert pool.model_global_remaining("m") > 0
    assert pool._model_429_events.get("m"), "l'historique 429 doit exister avant confirmation"
    pool.note_model_ip("m", _Station(sid=3, ip="10.0.0.3"), 200)
    assert pool.model_global_remaining("m") > 0, "un seul 200 ne lève pas le cooldown global"
    assert pool._model_429_events.get("m"), "un seul 200 ne purge pas l'historique 429"
    pool.note_model_ip("m", _Station(sid=4, ip="10.0.0.4"), 200)
    assert pool.model_global_remaining("m") == 0
    assert not pool._model_429_events.get("m")


def test_quatre_200_une_ip_ne_confirment_pas(monkeypatch):
    """La confirmation en 2 temps exige 2 succès DISTINCTS (pas 2 sur la même IP)."""
    pool = _pool(monkeypatch)
    for i in range(2):
        pool.note_model_ip("m", _Station(sid=i + 1, ip=f"10.0.0.{i + 1}"), 429)
    assert pool.model_global_remaining("m") > 0
    for _ in range(4):
        pool.note_model_ip("m", _Station(sid=3, ip="10.0.0.3"), 200)
    assert pool.model_global_remaining("m") > 0


# ── settings hook : plus de promotion announce-only sans preuve ─────


def _assert_not_applied(monkeypatch, gate):
    _isolated_st(monkeypatch, _probe_doc(None))
    _fake_fetch(monkeypatch, ["a-free", "b-free"])
    monkeypatch.setattr(_st, "_FREE_PROBE_GATE", gate)
    return _st._ensure_free_models_sync()


def test_gate_absente_ne_promeut_pas(monkeypatch):
    assert _assert_not_applied(monkeypatch, None) == 0
    assert "a-free" not in _st.FREE_MODELS
    assert "a-free" not in _st.MODELS


def test_gate_none_ne_promeut_pas(monkeypatch):
    assert _assert_not_applied(monkeypatch, _FakeGate(accepted=None, state=None)) == 0
    assert "a-free" not in _st.FREE_MODELS


def test_gate_levee_ne_promeut_pas(monkeypatch):
    assert _assert_not_applied(monkeypatch, _FakeGate(raises=True)) == 0
    assert "a-free" not in _st.FREE_MODELS


def test_ids_deja_connus_restent_intacts_sans_gate(monkeypatch):
    _isolated_st(monkeypatch, _probe_doc(None))
    _fake_fetch(monkeypatch, ["a-free"])
    _st.FREE_MODELS.update({"known-free"})
    monkeypatch.setattr(_st, "_FREE_PROBE_GATE", None)
    _st._ensure_free_models_sync()
    assert "known-free" in _st.FREE_MODELS
    assert "a-free" not in _st.FREE_MODELS
