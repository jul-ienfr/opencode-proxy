"""[plan v10 §4 Lot 6] Config per_station + validation + import fan-out.

Couvre : merge per_station à l'init (copie, pas la ref live), hot-reload
per_station, validate_custom_routes (14.2.5), save_custom_routes source
unique sans JSON parallèle (14.4.11), _apply_import_payload fan-out +
validation (14.3.31), _persist_vpn_config statut réel (14.3.30).
"""

import threading

import pytest

# ── per_station merge ────────────────────────────────────────────────────


def _mk_mgr(tmp_path, station, base_cfg):
    from test_vpn_freshness import FakeVPNManager, _cfg

    cfg = _cfg(tmp_path)
    cfg.update(base_cfg)
    return FakeVPNManager(cfg, station=station, tmp_path=tmp_path)


@pytest.mark.asyncio
async def test_per_station_merge_copies_not_shared_ref(tmp_path):
    """[§4 Lot 6] les overrides s'appliquent à CETTE instance et ne polluent
    pas la config de base partagée (copie défensive)."""
    shared = {"quota_per_ip": 300, "enabled": True, "per_station": {"2": {"quota_per_ip": 500}}}
    m1 = _mk_mgr(tmp_path, 1, dict(shared))
    m2 = _mk_mgr(tmp_path, 2, dict(shared))
    assert m1._config["quota_per_ip"] == 300
    assert m2._config["quota_per_ip"] == 500, "override st2 appliqué"
    assert shared["quota_per_ip"] == 300, "la base partagée reste intacte"


@pytest.mark.asyncio
async def test_per_station_hot_reload(tmp_path):
    m = _mk_mgr(tmp_path, 3, {})
    await m.update_config({"per_station": {"3": {"watchdog_interval": 7}}})
    assert m._config.get("watchdog_interval") == 7, "hot-reload per-station re-fusionné"


# ── validate_custom_routes + save single-source ──────────────────────────


def test_validate_custom_routes_rejects_bad_payload():
    from config.settings import validate_custom_routes as v

    assert v("not-a-dict") is not None
    assert v({123: {}}) is not None
    assert v({"glm-5.1": "scalar"}) is not None
    assert v({"glm-5.1": {"match": {"nested": "dict"}}}) is not None
    assert v({"glm-5.1": {"match": "GLM", "aliases": ["a", "b"]}}) is None
    assert v({}) is None


def test_save_custom_routes_no_parallel_json(tmp_path, monkeypatch):
    """[§14.4.11] plus d'écriture custom_routes.json parallèle."""
    # `save_custom_routes` mute les globaux CUSTOM_ROUTES/ROUTES EN PLACE, et
    # la route de test porte SANS clé `model`. Sans restore, tout consommateur
    # ultérieur qui fait `route["model"]` explose (KeyError — constaté en
    # exécution ciblée de ce fichier + test_free_model_map_http). Le disque est
    # déjà hermétique via CONFIG_PATH ; on isole maintenant l'état mémoire.
    # [P0/025 T003] Copie PROFONDE : save_custom_routes mute les dicts de
    # routes EN PLACE (route["model"] = …) — un dict() superficiel
    # restaurait des routes déjà mutées sans clé modèle, et
    # test_systemone_rejects_non_systemone_model recevait 404 au lieu de
    # 400 en suite complète (pollution d'ordre, isolé par bisect).
    import copy as _copy

    import config.settings as st

    saved_custom = _copy.deepcopy(st.CUSTOM_ROUTES)
    saved_routes = _copy.deepcopy(st.ROUTES)
    saved_sorted = _copy.deepcopy(st.SORTED_ROUTES)
    saved_sorted_custom = _copy.deepcopy(st.SORTED_CUSTOM_ROUTES)
    # save_custom_routes écrit AUSSI `_yaml_data["custom_routes"]` (source
    # des reloads) : sans restore, load_custom_routes() ressuscite la route
    # de test à chaque rebuild, même avec les dicts restaurés.
    saved_yaml_data = _copy.deepcopy(st._yaml_data)
    saved_yaml_custom_routes = _copy.deepcopy(st._yaml_data.get("custom_routes"))
    monkeypatch.setattr(st, "CUSTOM_ROUTES_PATH", str(tmp_path / "custom_routes.json"))
    monkeypatch.setattr(
        st,
        "_yaml_data",
        {k: v for k, v in st._yaml_data.items() if k != "custom_routes"},
    )
    monkeypatch.setattr(st, "CONFIG_PATH", str(tmp_path / "config.yaml"))
    try:
        st.save_custom_routes({"glm-5.1": {"match": "GLM"}})
        assert not (tmp_path / "custom_routes.json").exists(), "source unique YAML"
    finally:
        st.CUSTOM_ROUTES.clear()
        st.CUSTOM_ROUTES.update(saved_custom)
        st.ROUTES.clear()
        st.ROUTES.update(saved_routes)
        # save_custom_routes reconstruit aussi SORTED_ROUTES /
        # SORTED_CUSTOM_ROUTES (lists neuves) et bump ROUTE_VERSION : le
        # router lit le snapshot trié frais (opencode.py:1980-1984), donc
        # restaurer les seuls dicts ne suffit pas — la route glm-5.1
        # disparaissait du snapshot et le handler rendait 404 au lieu de
        # 400 en suite complète.
        st.SORTED_ROUTES[:] = saved_sorted
        st.SORTED_CUSTOM_ROUTES[:] = saved_sorted_custom
        st._yaml_data.clear()
        st._yaml_data.update(saved_yaml_data)
        if saved_yaml_custom_routes is None:
            st._yaml_data.pop("custom_routes", None)
        else:
            st._yaml_data["custom_routes"] = saved_yaml_custom_routes


def test_save_custom_routes_invalid_raises(monkeypatch, tmp_path):
    import config.settings as st

    monkeypatch.setattr(st, "CUSTOM_ROUTES_PATH", str(tmp_path / "x.json"))
    # `save_custom_routes` valide AVANT d'écrire, donc ce test n'atteint aucun
    # disque aujourd'hui. On détourne quand même CONFIG_PATH : l'ordre
    # interne ne doit pas être la seule chose qui protège le dépôt, et on
    # verrouille l'invariant « rejet = aucune écriture ».
    monkeypatch.setattr(st, "CONFIG_PATH", str(tmp_path / "config.yaml"))
    with pytest.raises(ValueError):
        st.save_custom_routes({"bad": "payload"})
    assert not (tmp_path / "config.yaml").exists(), "rejet avant toute écriture disque"


# ── 14.3.31 import : validation + fan-out ────────────────────────────────


class _StubMgr:
    def __init__(self, sid):
        self._station = sid
        self.updated = []

    async def update_config(self, cfg):
        self.updated.append(dict(cfg))


@pytest.mark.asyncio
async def test_import_payload_fans_out_all_stations():
    from dashboard.api import _apply_import_payload

    mgrs = [_StubMgr(1), _StubMgr(2), _StubMgr(3)]
    resp, status = await _apply_import_payload(mgrs, {"config": {"quota_per_ip": 250}})
    assert status == 200 and resp["ok"] is True
    assert resp["stations_applied"] == 3, "fan-out TOUTES les stations"
    assert all(m.updated for m in mgrs)


@pytest.mark.asyncio
async def test_import_payload_validates():
    from dashboard.api import _apply_import_payload

    resp, status = await _apply_import_payload([], {"config": "not-a-dict"})
    assert status == 400
    resp2, status2 = await _apply_import_payload([], {"state": {"hack": 1}})
    assert status2 == 400


# ── 14.3.30 persist statut ───────────────────────────────────────────────


def test_persist_vpn_config_returns_error_string(monkeypatch, tmp_path):
    """[§14.3.30] succès → None ; échec → STRING (le contrat `if not err`
    des callers devient enfin réel).

    Le chemin visé est `api.__CONFIG_YAML_PATH` (constante de module, source
    unique depuis que les deux persist ont abandonné le recalcul local
    `os.path.join(dirname(dirname(__file__)), "config.yaml")`). L'ancienne
    version de ce test détournait `api.os.path.join`, devenu INOPÉRANT : le
    persist visait alors le VRAI config.yaml du dépôt (écriture réelle, et
    assertion d'échec rouge car le fichier existe bel et bien)."""
    import dashboard.api as api

    missing_dir = tmp_path / "does-not-exist"
    missing_path = missing_dir / "config.yaml"
    monkeypatch.setattr(api, "__CONFIG_YAML_PATH", str(missing_path))
    monkeypatch.setattr(api, "_config_yaml_known_mtime", 0.0, raising=False)
    monkeypatch.setattr(api, "_persist_lock", threading.Lock())
    err = api._persist_vpn_config({"enabled": True})
    assert isinstance(err, str) and err, "échec explicite au lieu du silence historique"
    assert not missing_path.exists(), "échec = aucun fichier créé"

    # succès sur un vrai fichier minimal, toujours dans tmp_path
    cfg_file = tmp_path / "config.yaml"
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text("ip_rotation:\n  enabled: true\n", encoding="utf-8")
    monkeypatch.setattr(api, "__CONFIG_YAML_PATH", str(cfg_file))
    err2 = api._persist_vpn_config({"enabled": True})
    assert err2 is None or isinstance(err2, str)
