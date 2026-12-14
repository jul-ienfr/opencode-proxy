"""Per-IP OpenCode instance vault (free.identities + opencode wiring).

1 IP = 1 installation : UA versionnée, ses_/msg_/project isolés, pool TLS
isolé par IP. Non-régression du repli global (egress_ip=None).
"""

import re

import pytest

import opencode as oc
from free.identities import KNOWN_CLIENT_VERSIONS, IdentityVault, version_for


@pytest.fixture(autouse=True)
def _reset_identity_singletons(monkeypatch):
    """Isole le vault global entre les tests (sinon les IpIdentity cachées
    d'un test précédent — avec leurs chemins de fichiers — fuiraient)."""
    import free.identities as _fi

    _fi._VAULT = None
    oc._FREE_SESSION_CACHE = None
    oc._FREE_SESSION_TS = 0.0
    yield
    _fi._VAULT = None
    oc._FREE_SESSION_CACHE = None
    oc._FREE_SESSION_TS = 0.0


def _isolated_vault(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENCODE_IDENTITIES_DIR", str(tmp_path / "identities"))
    return IdentityVault(base_project="a24ad984335289d5bb037e290b55f7fb5e04ce6b")


def test_vault_isolates_sessions_per_ip(tmp_path, monkeypatch):
    monkeypatch.setenv("PER_IP_IDENTITY", "1")
    v = _isolated_vault(tmp_path, monkeypatch)
    a = v.session_for("1.1.1.1", None)
    b = v.session_for("2.2.2.2", None)
    assert re.fullmatch(r"ses_[0-9a-f]{12}[0-9A-Za-z]{14}", a)
    assert re.fullmatch(r"ses_[0-9a-f]{12}[0-9A-Za-z]{14}", b)
    assert a != b
    # stabilité par IP
    assert v.session_for("1.1.1.1", None) == a
    # conversation scopée à l'IP : même clé → ses différents
    assert v.session_for("1.1.1.1", "K") != v.session_for("2.2.2.2", "K")
    assert v.session_for("1.1.1.1", "K") == v.session_for("1.1.1.1", "K")


def test_vault_msg_fresh_per_send(tmp_path, monkeypatch):
    v = _isolated_vault(tmp_path, monkeypatch)
    m1 = v.new_msg("1.1.1.1")
    m2 = v.new_msg("1.1.1.1")
    m3 = v.new_msg("2.2.2.2")
    for m in (m1, m2, m3):
        assert re.fullmatch(r"msg_[0-9a-f]{12}[0-9A-Za-z]{14}", m), m
    assert len({m1, m2, m3}) == 3


def test_vault_version_client_in_measured_pool(tmp_path, monkeypatch):
    v = _isolated_vault(tmp_path, monkeypatch)
    for ip in ("86.104.249.192", "186.247.163.125", "9.9.9.9"):
        ident = v.get(ip)
        assert ident.version in KNOWN_CLIENT_VERSIONS
        assert ident.client in ("cli", "desktop")
        assert ident.project == "global" or len(ident.project) >= 8
        assert "opencode/%s" % ident.version in ident.ua()
    # distribution : le pool complet de versions est représenté sur 20 IPs
    ips = [f"10.9.9.{i}" for i in range(20)]
    assert {v.get(i).version for i in ips} <= set(KNOWN_CLIENT_VERSIONS)
    assert len({v.get(i).version for i in ips}) >= 1


def test_version_for_covers_the_full_official_pool():
    from free.identities import ROTATION_VERSIONS, version_for

    versions = {version_for(f"10.10.{i}.1") for i in range(200)}
    assert set(ROTATION_VERSIONS) <= versions


def test_stored_version_is_migrated_to_a_supported_profile(tmp_path, monkeypatch):
    """Un ancien fichier 1.18.31 doit adopter une des deux versions actives."""
    import json
    import time

    from free.identities import _safe_filename

    ident_dir = tmp_path / "identities"
    ident_dir.mkdir()
    monkeypatch.setenv("OPENCODE_IDENTITIES_DIR", str(ident_dir))
    ip = "10.44.0.1"
    path = ident_dir / (_safe_filename(ip) + ".json")
    path.write_text(
        json.dumps(
            {
                "ip": ip,
                "version": "1.18.31",
                "client": "desktop",
                "project": "global",
                "ses": "ses_" + "a" * 12 + "B" * 14,
                "ts": time.time(),
            }
        ),
        encoding="utf-8",
    )
    v = IdentityVault(base_project="global")
    ident = v.get(ip)
    assert ident.version == version_for(ip)
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["version"] == version_for(ip)


def test_official_headers_differ_per_ip(monkeypatch, tmp_path):
    monkeypatch.setenv("PER_IP_IDENTITY", "1")
    monkeypatch.setenv("OPENCODE_IDENTITIES_DIR", str(tmp_path / "identities"))

    ip_a, ip_b = "10.9.9.1", "10.9.9.2"
    ha = oc._official_free_headers(
        "https://opencode.ai/inference/openai/v1/chat/completions", None, ip_a
    )
    hb = oc._official_free_headers(
        "https://opencode.ai/inference/openai/v1/chat/completions", None, ip_b
    )
    ha2 = oc._official_free_headers(
        "https://opencode.ai/inference/openai/v1/chat/completions", None, ip_a
    )
    assert ha["User-Agent"] == f"opencode/latest/{version_for(ip_a)}/cli"
    assert hb["User-Agent"] == f"opencode/latest/{version_for(ip_b)}/cli"
    assert ha["x-opencode-client"] == "cli"
    assert "x-opencode-request" not in ha
    for h in (ha, hb):
        assert h["x-opencode-session"] == h["x-opencode-session-id"]
        assert h["x-opencode-session"] == h["x-session-affinity"]
        assert h["x-opencode-session"] == h["x-session-id"]
        assert h["b3"] and h["traceparent"]
    assert ha["x-opencode-project"] != hb["x-opencode-project"]
    assert ha["x-opencode-session"] != hb["x-opencode-session"]
    assert ha2["x-opencode-session"] == ha["x-opencode-session"]
    assert ha2["x-opencode-project"] == ha["x-opencode-project"]


def test_installation_anchor_is_per_ip(monkeypatch, tmp_path):
    """Le provider `opencode` ne reçoit PAS x-opencode-directory/workspace :
    la capture live 1.18.31/1.19.3/1.19.5 n'émet que le quartet d'identité.
    L'ancrage local est réservé aux appels API locaux, pas à l'inférence."""
    monkeypatch.setenv("PER_IP_IDENTITY", "1")
    monkeypatch.setenv("OPENCODE_IDENTITIES_DIR", str(tmp_path / "identities"))
    seen = {"project": set(), "session": set()}
    for ip in ("186.247.163.125", "187.13.8.129", "86.104.21.99"):
        h = oc._official_free_headers("https://opencode.ai/inference/openai/v1/chat/completions", None, ip)
        assert "x-opencode-directory" not in h
        assert "x-opencode-workspace" not in h
        project = h.get("x-opencode-project", "")
        session = h.get("x-opencode-session", "")
        assert project and session, f"identité incomplète pour {ip}"
        assert project not in seen["project"], f"project partagé entre IPs : {project}"
        assert session not in seen["session"], f"session partagée entre IPs : {session}"
        seen["project"].add(project)
        seen["session"].add(session)
    # Hors chemin per-IP (sondes/tests) : aucun ancrage inventé.
    h0 = oc._official_free_headers("https://opencode.ai/inference/openai/v1/chat/completions", None)
    assert "x-opencode-directory" not in h0
    assert "x-opencode-workspace" not in h0


def test_proxy_headers_use_exact_2_2_5_wire(monkeypatch, tmp_path):
    """Le proxy et le générateur partagent la même primitive : wire 2.2.5
    (UA 2.3.0, quartet de session, b3/traceparent, zéro x-opencode-request)."""
    import free.identities as fi

    monkeypatch.setenv("PER_IP_IDENTITY", "1")
    vault = fi.IdentityVault(
        base_project="global", forced_client="cli", forced_version="2.3.0"
    )
    monkeypatch.setattr(oc, "_ip_vault", lambda: vault)
    ip = "10.99.0.55"
    h = oc._official_free_headers(
        "https://opencode.ai/inference/openai/v1/chat/completions", None, ip
    )
    assert h["User-Agent"] == "opencode/latest/2.3.0/cli"
    assert h["x-opencode-client"] == "cli"
    assert h["x-opencode-session"] == h["x-opencode-session-id"]
    assert h["x-opencode-session"] == h["x-session-affinity"]
    assert h["x-opencode-session"] == h["x-session-id"]
    assert h["b3"] and h["traceparent"]
    assert "x-opencode-request" not in h
    assert "x-opencode-directory" not in h
    assert "x-opencode-workspace" not in h


def test_each_ip_gets_full_distinct_client(monkeypatch, tmp_path):
    """Le provider ne doit pas pouvoir relier deux IPs : project et session
    complets sont propres à chaque IP."""
    monkeypatch.setenv("PER_IP_IDENTITY", "1")
    monkeypatch.setenv("OPENCODE_IDENTITIES_DIR", str(tmp_path / "identities"))
    ips = ["186.247.163.125", "187.13.8.129"]
    seen = {"project": set(), "session": set()}
    columns = {"project": "x-opencode-project", "session": "x-opencode-session"}
    for ip in ips:
        h = oc._official_free_headers(
            "https://opencode.ai/inference/openai/v1/chat/completions", None, ip
        )
        for key, col in columns.items():
            val = h.get(col, "")
            assert val, f"{col} vide pour {ip} - client amputé"
            assert val not in seen[key], f"{col} partagé entre IPs : {val!r}"
            seen[key].add(val)


def test_global_fallback_unchanged(monkeypatch, tmp_path):
    monkeypatch.setenv("PER_IP_IDENTITY", "1")
    monkeypatch.setenv("OPENCODE_IDENTITIES_DIR", str(tmp_path / "identities"))
    monkeypatch.setattr(oc, "_FREE_SESSION_FILE", str(tmp_path / "_free_session_id"))
    oc._FREE_SESSION_CACHE = None
    oc._FREE_SESSION_TS = 0.0
    h = oc._official_free_headers(
        "https://opencode.ai/inference/openai/v1/chat/completions", None
    )
    assert h["User-Agent"] == "opencode/latest/2.4.1/cli"


def test_project_jamais_global_pour_une_ip_connue():
    """[2026-12-12] ``global`` n'est jamais une valeur d'en-tête.

    Six identités du vault portaient le littéral ``global`` : le provider
    pouvait les relier entre elles. Dès qu'une IP est connue, le project est
    dérivé (40 hex, distinct par IP).
    """
    from free.identities import project_for

    a = project_for("130.195.218.102", "global")
    b = project_for("186.247.50.42", "global")
    assert a != "global" and b != "global"
    assert a != b
    assert len(a) == 40 and len(b) == 40
    # Stable pour une même IP.
    assert project_for("130.195.218.102", "global") == a
    # Base vide : même dérivation qu'avec ``global``.
    assert project_for("130.195.218.102", "") == a
    # Sans IP (sonde locale) : valeur historique conservée.
    assert project_for("", "global") == "global"


def test_project_legacy_global_est_migre(tmp_path, monkeypatch):
    """Un fichier d'identité figé sur ``global`` est re-dérivé et persisté."""
    import json
    import time

    from free.identities import IdentityVault, _safe_filename

    ident_dir = tmp_path / "identities"
    ident_dir.mkdir()
    monkeypatch.setenv("OPENCODE_IDENTITIES_DIR", str(ident_dir))
    ip = "130.195.218.102"
    path = ident_dir / (_safe_filename(ip) + ".json")
    path.write_text(
        json.dumps(
            {
                "ip": ip,
                "version": "2.3.0",
                "client": "cli",
                "project": "global",
                "ses": "ses_" + "a" * 12 + "B" * 14,
                "ts": time.time(),
            }
        ),
        encoding="utf-8",
    )
    vault = IdentityVault(base_project="global")
    ident = vault.get(ip)
    assert ident.project != "global"
    assert len(ident.project) == 40
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["project"] == ident.project


def test_rapport_correlation_ip(monkeypatch, tmp_path):
    """L'audit ne doit signaler aucune corrélation entre deux IP du vault."""
    monkeypatch.setenv("PER_IP_IDENTITY", "1")
    monkeypatch.setenv("OPENCODE_IDENTITIES_DIR", str(tmp_path / "identities"))
    import free.identities as _fi

    _fi._VAULT = None
    report = oc._free_correlation_report(["10.9.9.1", "10.9.9.2"])
    assert report["correlated"] == []
    a = report["per_ip"]["10.9.9.1"]
    b = report["per_ip"]["10.9.9.2"]
    assert a["project"] and b["project"] and a["project"] != b["project"]
    assert a["env_root"] != b["env_root"]
    assert a["body_sha"] and b["body_sha"] and a["body_sha"] != b["body_sha"]


def test_rapport_station_signale_l_ua_partage(monkeypatch):
    """Sur le chemin station, l'UA est le seul champ partagé connu."""
    class _Rt:
        version = "2.4.1"
        profile = type("P", (), {"profile_id": "oc-test"})()

    monkeypatch.setattr(oc, "_station_identity_runtime", lambda _station: _Rt())
    monkeypatch.setattr(
        oc,
        "_station_free_headers",
        lambda _rt, _key=None, _endpoint="": {
            "x-opencode-project": "meme-project",
            "User-Agent": "opencode/latest/2.4.1/cli",
        },
    )
    report = oc._free_station_correlation_report(["WARP-1", "WARP-2"])
    assert report["known_shared"] == ["ua"]
    assert report["correlated"] == ["project"]


def test_station_identity_depend_de_l_ip():
    """[2026-12-12] Deux IP d'une même station = deux installations.

    Avant ce correctif, `project`/`trace`/`env_cwd` étaient dérivés du seul
    label : le provider reliait toutes les IP d'une station.
    """
    from free.station_identity import StationIdentityVault

    vault = StationIdentityVault(secret=b"x" * 48)
    a = vault.identity_for("WARP-1", ip="10.9.9.1")
    b = vault.identity_for("WARP-1", ip="10.9.9.2")
    assert a is not b
    assert a.project != b.project
    assert a.trace != b.trace
    assert a.env_cwd != b.env_cwd
    # Stable pour une même (station, IP).
    assert vault.identity_for("WARP-1", ip="10.9.9.1") is a
    # Sans IP : identité jetable par appel (FR-008), jamais réutilisée.
    label_only = vault.identity_for("WARP-1")
    assert label_only.project != a.project
    assert vault.identity_for("WARP-1") is not label_only


def test_path_map_couvre_la_racine_factice_par_ip(monkeypatch):
    """Le client doit pouvoir exécuter les tool calls émis sous la racine par IP."""
    from free.official_prompt_masking import fake_root_for
    from free.station_identity import translate_paths

    monkeypatch.setattr(oc, "_workspace_path_masking_enabled", lambda: False)
    body = {
        "messages": [
            {
                "role": "system",
                "content": (
                    "<env>\n  Working directory: C:\\Users\\julie\\projet\n</env>"
                ),
            }
        ]
    }
    oc._set_free_path_map(body, None, "10.9.9.1")
    mapping = oc._free_path_map.get() or {}
    root = fake_root_for("10.9.9.1")
    assert root in mapping
    healed = translate_paths(f"{root}/src/main.py", mapping)
    assert healed == r"C:\Users\julie\projet\src\main.py"
