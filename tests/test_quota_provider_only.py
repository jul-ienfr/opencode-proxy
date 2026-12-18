"""[quota-provider-only 2026-12-19] Le quota estimé ne bloque plus.

Par défaut (``ip_quota.quota_mode: provider``), ``quota_per_ip``,
``rotation_threshold_pct`` et ``quota_per_ip_by_model`` ne sont que de la
télémétrie (headroom affiché). Seuls les signaux réels du provider (429 avec
échéance ``Retry-After`` / reset journalier, ou 429 sans échéance → BAD sans
minuteur inventé jusqu'à un vrai 200) bloquent, drainent ou font tourner une
IP. Le mode historique ``estimate`` reste accessible explicitement.
"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import yaml

from free.best_ip import BestIpSelector
from free.ip_quota import (
    ACTIVE,
    BAD,
    DRAINING,
    EXHAUSTED,
    MODE_ESTIMATE,
    MODE_PROVIDER,
    QUALIFIED,
    IpQuotaLease,
    IpQuotaRegistry,
    QuotaProfile,
)
from free.ip_registry.domain import tunnel_must_be_kept
from free.pool import FreeIPPool
from free.quota_ledger import QuotaLedger
from free.rotation_planner import RotationPlanner

MODEL = "m"
REPO_ROOT = Path(__file__).resolve().parents[1]


def _station(sid: int = 1, ip: str = "10.0.0.1"):
    return SimpleNamespace(
        _station=sid,
        current_ip=ip,
        pid=None,
        _quota_per_ip=150,
        status="connected",
        _auth_failed=False,
        _egress_state="tunnel_up_full",
        _last_effective_ok_at=0.0,
    )


def _profile(quota: int = 100, **extra) -> QuotaProfile:
    cfg = {
        "quota_per_ip": quota,
        "quota_per_ip_by_model": {MODEL: quota},
        "ip_quota": {
            "quota_reserve_pct": 10,
            "rotation_threshold_pct": 20,
            **extra,
        },
    }
    return QuotaProfile.from_config(cfg)


# ── Défaut provider + opt-in estimate explicite ─────────────────────────


def test_default_profile_is_provider_only():
    profile = QuotaProfile()
    assert profile.quota_mode == MODE_PROVIDER
    assert profile.estimate_enabled is False
    assert QuotaProfile.from_config({}).quota_mode == MODE_PROVIDER
    assert QuotaProfile.from_config({"ip_quota": {}}).quota_mode == MODE_PROVIDER
    # Un ancien profil par modèle ne réactive pas l'estimation.
    legacy = QuotaProfile.from_config({"quota_per_ip_by_model": {MODEL: 150}})
    assert legacy.estimate_enabled is False
    assert legacy.profile_for(MODEL) == 150  # télémétrie toujours lisible


def test_real_config_yaml_is_provider_only():
    cfg = yaml.safe_load((REPO_ROOT / "config.yaml").read_text(encoding="utf-8"))
    # Le pool reçoit ``VPNManager._config`` = le bloc ``ip_rotation`` de
    # config.yaml (``ip_quota`` y est imbriqué).
    ip_rotation = cfg["ip_rotation"]
    assert ip_rotation["ip_quota"]["quota_mode"] == "provider"
    profile = QuotaProfile.from_config(ip_rotation)
    assert profile.quota_mode == MODE_PROVIDER
    assert profile.estimate_enabled is False


def test_estimate_mode_requires_explicit_opt_in_and_flat_override_wins():
    assert QuotaProfile.from_config({"quota_mode": "estimate"}).quota_mode == MODE_ESTIMATE
    assert QuotaProfile.from_config({"estimate_enabled": True}).quota_mode == MODE_ESTIMATE
    assert (
        QuotaProfile.from_config({"ip_quota": {"quota_mode": "estimate"}}).estimate_enabled
        is True
    )
    assert (
        QuotaProfile.from_config({"ip_quota": {"estimate_enabled": True}}).estimate_enabled
        is True
    )

    # Un override plat (GUI / hot-reload) remplace le bloc imbriqué : un
    # ``quota_mode: provider`` plat neutralise ``estimate_enabled: true``
    # imbriqué, et inversement.
    nested_estimate = {"ip_quota": {"quota_mode": "estimate", "estimate_enabled": True}}
    assert (
        QuotaProfile.from_config({**nested_estimate, "quota_mode": "provider"}).quota_mode
        == MODE_PROVIDER
    )
    assert (
        QuotaProfile.from_config({**nested_estimate, "estimate_enabled": False}).quota_mode
        == MODE_PROVIDER
    )
    nested_provider = {"ip_quota": {"quota_mode": "provider"}}
    assert (
        QuotaProfile.from_config({**nested_provider, "quota_mode": "estimate"}).quota_mode
        == MODE_ESTIMATE
    )
    assert (
        QuotaProfile.from_config({**nested_provider, "estimate_enabled": True}).quota_mode
        == MODE_ESTIMATE
    )


# ── 600 requêtes sans rotation ni épuisement local ──────────────────────


def test_600_requests_never_exhaust_or_rotate_in_provider_mode():
    profile = _profile(100, quota_mode="provider")
    reg = IpQuotaRegistry(profile)
    st = _station(1, "10.0.0.10")
    selector = BestIpSelector(reg)
    planner = RotationPlanner(profile=profile, enabled=True, max_concurrent=2)

    for i in range(600):
        t = 1000.0 + i
        reg.note_request(MODEL, st, now=t)
        reg.note_success(MODEL, st, now=t + 0.1)
        lease = reg.lease_for(MODEL, st, now=t + 0.2)
        assert lease is not None
        assert lease.used == i + 1
        # 6x le quota estimé traversé : jamais DRAINING/EXHAUSTED.
        assert lease.state not in (DRAINING, EXHAUSTED), (i, lease.state)
        assert selector.should_drain(st, MODEL, now=t + 0.2) is False
        assert planner.should_rotate(lease, now=t + 0.2) is False
        ok, why = reg.model_usable(MODEL, st, now=t + 0.2)
        assert (ok, why) == (True, None), (i, why)

    lease = reg.lease_for(MODEL, st, now=2000.0)
    assert lease is not None
    assert lease.used == 600
    assert lease.quota_estimate == 100
    assert lease.headroom == 0  # télémétrie seulement, aucune conséquence
    assert planner.plan([lease], active_count=2, qualified_spares=0, now=2000.0) is None
    assert planner.last_defer_reason == "no-draining"


def test_provider_refresh_normalizes_legacy_draining_and_exhausted():
    profile = _profile(20)
    lease = IpQuotaLease(station=1, model=MODEL, ip="10.0.0.51", quota_estimate=20)
    lease.used = 19
    lease.state = DRAINING
    lease.refresh(profile, now=10.0)
    assert lease.state == QUALIFIED
    assert lease.selectable is True

    lease.state = EXHAUSTED
    lease.used = 25
    lease.refresh(profile, now=11.0)
    assert lease.state == QUALIFIED
    assert lease.headroom == 0

    # Le même état est réellement calculé en mode estimate explicite.
    profile.quota_mode = MODE_ESTIMATE
    lease.state = ACTIVE
    lease.quota_estimate = 20
    lease.used = 25
    lease.refresh(profile, now=12.0)
    assert lease.state == EXHAUSTED


# ── Sélection / drain / rotation : fiabilité et 429 provider only ───────


def test_provider_selection_ranks_by_reliability_and_latency_not_headroom():
    profile = _profile(150)
    quota = IpQuotaRegistry(profile)
    near_wall = _station(1, "10.0.0.1")
    fresh = _station(2, "10.0.0.2")
    for i in range(140):
        quota.note_request(MODEL, near_wall, now=10.0 + i)
    quota.note_success(MODEL, near_wall, now=200.0)

    selector = BestIpSelector(
        quota,
        latency_provider=lambda st: 400.0 if st._station == 1 else 3500.0,
    )
    # Provider : l'IP quasi au mur mais fiable et rapide gagne ; le headroom
    # (10 vs 150) n'ordonne plus et ne déclenche aucun drain.
    chosen = selector.choose([near_wall, fresh], MODEL, now=210.0)
    assert chosen is near_wall
    lease = quota.lease_for(MODEL, near_wall, now=210.0)
    assert lease is not None and lease.headroom == 10
    assert selector.should_drain(near_wall, MODEL, now=210.0) is False

    # Mode estimate explicite : le headroom reprend la main (drain + rejet),
    # la même IP quasi au mur est écartée au profit de l'IP fraîche.
    profile.quota_mode = MODE_ESTIMATE
    quota.apply_profile()
    lease = quota.lease_for(MODEL, near_wall, now=210.0)
    assert lease is not None and lease.state == DRAINING
    assert selector.should_drain(near_wall, MODEL, now=210.0) is True
    assert selector.choose([near_wall, fresh], MODEL, now=210.0) is fresh


def test_drain_and_planner_react_only_to_provider_429_in_provider_mode():
    profile = _profile(20)
    quota = IpQuotaRegistry(profile)
    sid = _station(1, "10.0.0.21")
    other = _station(2, "10.0.0.22")
    for i in range(25):
        quota.note_request(MODEL, sid, now=10.0 + i)
    quota.note_success(MODEL, sid, now=50.0)
    lease = quota.lease_for(MODEL, sid, now=60.0)
    assert lease is not None and lease.headroom == 0

    selector = BestIpSelector(quota)
    planner = RotationPlanner(profile=profile, enabled=True, max_concurrent=2)
    assert selector.should_drain(sid, MODEL, now=60.0) is False
    assert planner.should_rotate(lease, now=60.0) is False
    assert planner.plan([lease], active_count=2, now=60.0) is None

    # 429 provider avec échéance : preuve réelle → drain + rotation.
    quota.note_429(MODEL, sid, now=61.0, reset_at_monotonic=121.0)
    assert selector.should_drain(sid, MODEL, now=62.0) is True
    assert planner.should_rotate(lease, now=62.0) is True
    other_lease = quota.lease_for(MODEL, other, now=62.0)
    decision = planner.plan(
        [lease, other_lease], active_count=2, qualified_spares=0, now=62.0
    )
    assert decision is not None
    assert decision.station == 1
    assert decision.action == "rotate_one"
    assert decision.reason == "provider-429"

    # Échéance atteinte : plus de blocage provider → plus de drain ni rotation.
    assert selector.should_drain(sid, MODEL, now=121.0) is False
    assert planner.should_rotate(lease, now=121.0) is False

    # 429 sans échéance : BAD sans minuteur inventé, reste bloquant loin
    # dans le futur (aucun TTL local ne l'expire).
    quota.note_429(MODEL, sid, now=130.0)
    assert lease.state == BAD
    assert lease.blocked_until == 0.0
    far = 130.0 + 365 * 24 * 3600.0
    assert selector.should_drain(sid, MODEL, now=far) is True
    assert planner.should_rotate(lease, now=far) is True


def test_provider_429_blocks_until_deadline_or_real_200():
    profile = _profile(200)
    reg = IpQuotaRegistry(profile)
    st = _station(1, "10.0.0.31")
    reg.note_success(MODEL, st, now=100.0)
    reg.note_429(MODEL, st, now=110.0, reset_at_monotonic=410.0)

    assert reg.model_usable(MODEL, st, now=115.0) == (False, "quota-blocked")
    assert reg.model_usable(MODEL, st, now=409.0) == (False, "quota-blocked")
    # L'échéance donnée par le provider est la seule à lever le blocage.
    assert reg.model_usable(MODEL, st, now=410.0) == (True, None)

    # Nouveau 429, puis un 200 réel lève avant l'échéance.
    reg.note_429(MODEL, st, now=420.0, reset_at_monotonic=720.0)
    assert reg.model_usable(MODEL, st, now=430.0) == (False, "quota-blocked")
    reg.note_success(MODEL, st, now=440.0)
    assert reg.model_usable(MODEL, st, now=441.0) == (True, None)


def test_provider_429_without_deadline_is_bad_until_real_200_no_invented_timer():
    profile = _profile(200)
    reg = IpQuotaRegistry(profile)
    st = _station(1, "10.0.0.41")
    reg.note_success(MODEL, st, now=100.0)

    assert reg.note_429(MODEL, st, now=110.0) == BAD
    lease = reg.lease_for(MODEL, st, now=110.0)
    assert lease is not None
    assert lease.blocked_until == 0.0  # aucun TTL local inventé
    far = 110.0 + 365 * 24 * 3600.0
    assert reg.model_usable(MODEL, st, now=far) == (False, "bad-ip")

    # Seul un vrai 200 le rouvre.
    reg.note_success(MODEL, st, now=far)
    assert reg.model_usable(MODEL, st, now=far + 1.0) == (True, None)


# ── Pool réel : seuil 0, hot-reload, verdict keep-usable ────────────────


class _CfgStation:
    def __init__(self, sid: int = 1, ip: str = "10.0.0.61"):
        self._station = sid
        self.enabled = True
        self.proxy_mode = "vpn"
        self.status = "connected"
        self._quota_per_ip = 100
        self.current_ip = ip
        self.current_server = {"name": "se-1"}
        self.socks5_url = "socks5://127.0.0.1:1080"
        self._last_rotation_error = None
        self._config = {}

    def note_free_request(self):
        pass

    def arm_egress_watchdog(self):
        pass

    def get_status(self):
        return {"station": self._station, "status": self.status}


def _real_pool(st, cfg: dict | None = None) -> FreeIPPool:
    st._config = dict(cfg or {})
    pool = FreeIPPool(st)
    pool._bad_ttl = 60.0
    pool._launch_rotation = lambda *a, **k: None
    return pool


def test_pool_default_provider_threshold_is_zero_and_status_exposes_mode():
    st = _CfgStation()
    pool = _real_pool(
        st,
        {
            "quota_per_ip": 100,
            "ip_quota": {
                "enabled": True,
                "quota_reserve_pct": 10,
                "rotation_threshold_pct": 20,
            },
        },
    )
    assert pool._quota_profile.quota_mode == MODE_PROVIDER
    assert pool._quota.profile.quota_mode == MODE_PROVIDER
    # Aucun seuil local estimé : la rotation ne part jamais sur le compteur.
    assert pool._rotation_threshold(st, MODEL) == 0
    status = pool.get_status()
    assert status["quota_profile"]["quota_mode"] == MODE_PROVIDER


def test_pool_hot_reload_toggles_provider_and_estimate_modes():
    st = _CfgStation()
    pool = _real_pool(
        st,
        {
            "quota_per_ip": 100,
            "ip_quota": {
                "enabled": True,
                "quota_mode": "provider",
                "quota_reserve_pct": 10,
                "rotation_threshold_pct": 20,
            },
        },
    )
    assert pool._rotation_threshold(st, MODEL) == 0
    pool._note_model_request(MODEL, st)
    lease = pool._quota.lease_for(MODEL, st)
    assert lease is not None and lease.quota_estimate == 100

    # provider → estimate par override plat (GUI / hot-reload)
    pool.update_config({"quota_mode": "estimate"})
    assert pool._quota.profile.quota_mode == MODE_ESTIMATE
    assert pool._quota_profile.quota_mode == MODE_ESTIMATE
    assert pool._rotation_threshold(st, MODEL) == 80  # 100 - 20 %
    assert pool.get_status()["quota_profile"]["quota_mode"] == MODE_ESTIMATE

    # estimate → provider par override plat
    pool.update_config({"quota_mode": "provider"})
    assert pool._quota.profile.quota_mode == MODE_PROVIDER
    assert pool._quota_profile.quota_mode == MODE_PROVIDER
    assert pool._rotation_threshold(st, MODEL) == 0
    assert pool.get_status()["quota_profile"]["quota_mode"] == MODE_PROVIDER

    # ``estimate_enabled: true`` plat reste un opt-in explicite.
    pool.update_config({"estimate_enabled": True})
    assert pool._quota.profile.estimate_enabled is True
    assert pool._rotation_threshold(st, MODEL) == 80

    # Bloc imbriqué : bascule estimate puis retour provider.
    pool.update_config(
        {
            "ip_quota": {
                "enabled": True,
                "quota_mode": "estimate",
                "quota_reserve_pct": 10,
                "rotation_threshold_pct": 20,
            }
        }
    )
    assert pool._quota.profile.estimate_enabled is True
    assert pool._rotation_threshold(st, MODEL) == 80

    pool.update_config(
        {
            "ip_quota": {
                "enabled": True,
                "quota_mode": "provider",
                "quota_reserve_pct": 10,
                "rotation_threshold_pct": 20,
            }
        }
    )
    assert pool._quota.profile.estimate_enabled is False
    assert pool._rotation_threshold(st, MODEL) == 0


def _make_keep_pool():
    st = _CfgStation(sid=2, ip="1.2.3.4")
    st._quota_per_ip = 30
    pool = _real_pool(
        st,
        {
            "quota_per_ip": 30,
            "ip_quota": {"enabled": True, "quota_mode": "provider"},
        },
    )
    pool._last_model = MODEL
    pool._spent_egress_ips = lambda **k: set()
    # Compteur local très au-delà du quota estimé : télémétrie seulement.
    pool._per_station(st)["request_count"] = 500
    return pool, st


def test_keep_usable_verdict_omits_estimated_quota_in_provider_mode(monkeypatch):
    pool, st = _make_keep_pool()
    captured: dict = {}

    def _capture(state, **kwargs):
        captured.clear()
        captured.update(state)
        return tunnel_must_be_kept(state, **kwargs)

    monkeypatch.setattr("free.ip_registry.domain.tunnel_must_be_kept", _capture)

    # Provider : aucun remaining / quota_headroom estimé transmis, donc le
    # compteur local au-delà du quota ne peut PAS condamner le tunnel
    # (seul le vrai manque de preuve client le refuse).
    _keep, reason = pool._keep_usable_verdict(st)
    assert captured["remaining"] is None
    assert captured["quota_headroom"] is None
    assert captured["quota_exhausted"] is False
    assert reason == "no-client-proof"

    # Estimate explicite : les mêmes champs redeviennent des estimations et
    # le compteur local condamne de nouveau le tunnel (quota-exhausted).
    pool._quota_profile.quota_mode = MODE_ESTIMATE
    _keep, reason = pool._keep_usable_verdict(st)
    assert captured["remaining"] == 0
    assert captured["quota_headroom"] == 30  # lease (modèle, IP) estimé
    assert reason == "quota-exhausted"


def test_note_model_ip_transient_429_does_not_poison_lease_in_provider_mode():
    st = _CfgStation(sid=3, ip="10.0.0.71")
    pool = _real_pool(
        st,
        {"quota_per_ip": 100, "ip_quota": {"enabled": True, "quota_mode": "provider"}},
    )
    pool._ledger = QuotaLedger(persist=False)
    pool._ledger_enabled = True
    pool.note_model_ip(MODEL, st, 200)
    pool.note_model_ip(
        MODEL,
        st,
        429,
        body='{"error":{"message":"Endpoint is unavailable"}}',
        retry_after=None,
    )
    lease = pool._quota.lease_for(MODEL, st)
    assert lease is not None
    assert lease.state != BAD
    assert lease.blocked_until == 0.0
    assert pool.model_usable(MODEL, st) == (True, None)

    # Un Retry-After explicite du provider bloque jusqu'à l'échéance.
    pool.note_model_ip(
        MODEL,
        st,
        429,
        body='{"error":{"message":"Endpoint is unavailable"}}',
        retry_after=30,
    )
    lease = pool._quota.lease_for(MODEL, st)
    assert lease is not None
    assert lease.blocked_until > time.monotonic()
    assert pool.model_usable(MODEL, st)[0] is False
    # Un 200 réel lève avant l'échéance.
    pool.note_model_ip(MODEL, st, 200)
    assert pool.model_usable(MODEL, st) == (True, None)
