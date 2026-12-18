"""[025 T027 / FR-022] Rupture du cycle opencode ⇄ dashboard/free/gui.

Preuves verrouillées :
- aucun module de production hors façade ``opencode.py`` n'importe
  ``opencode`` (les scripts CLI/tests restent hors périmètre) ;
- les bridges neutres ``free.fp`` et ``observability.boot`` ne créent pas de
  cycle et résolvent les fournisseurs de la façade À L'APPEL (les seams de
  test ``oc._get_free_fp_kwargs`` / ``oc._do_free_request_curl_cffi`` restent
  actifs) ;
- les routes admin n'ont plus de définition dans ``dashboard/api.py``.
"""

from __future__ import annotations

import ast
from pathlib import Path

import opencode as oc
from free import fp as free_fp
from observability import boot as obs_boot

ROOT = Path(__file__).resolve().parents[1]
EXCLUDED_DIRS = {
    ".artifacts",
    ".audit-logs-wt",
    ".audit-wt",
    ".git",
    ".kilo",
    ".trou-wt",
    ".venv",
    "__pycache__",
    "_research",
    "dashboard-ui",
    "gluetun",
    "logs",
    "node_modules",
    "scripts",
    "specs",
    "static",
    "tests",
}


def _prod_python_files() -> list[Path]:
    files: list[Path] = []
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT)
        if any(part in EXCLUDED_DIRS or part.startswith(".trou") for part in rel.parts):
            continue
        if rel.as_posix() == "opencode.py":
            continue
        files.append(path)
    return files


def _opencode_imports(path: Path) -> list[int]:
    tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(alias.name == "opencode" or alias.name.startswith("opencode.") for alias in node.names):
                lines.append(node.lineno)
        elif isinstance(node, ast.ImportFrom):  # noqa: SIM102
            if node.module and (node.module == "opencode" or node.module.startswith("opencode.")):
                lines.append(node.lineno)
    return lines


def test_no_production_module_imports_opencode_outside_facade():
    offenders: list[str] = []
    for path in _prod_python_files():
        hits = _opencode_imports(path)
        if hits:
            offenders.append(f"{path.relative_to(ROOT).as_posix()}:{hits}")
    assert offenders == [], f"imports prod d'opencode hors façade: {offenders}"


def test_dashboard_api_has_no_admin_route_definitions():
    src = (ROOT / "dashboard" / "api.py").read_text(encoding="utf-8")
    assert "@app.get(" not in src and "@app.post(" not in src and "@app.put(" not in src and "@app.delete(" not in src


def test_free_bridges_resolve_opencode_providers_at_call(monkeypatch):
    seen = {}

    def _fake_fp(version="", header_names=(), egress_ip=""):
        seen["version"] = version
        return "chrome131", {"ja3": "test"}

    def _fake_requester(*args, **kwargs):
        return ("sentinel", args, kwargs)

    monkeypatch.setattr(oc, "_get_free_fp_kwargs", _fake_fp)
    monkeypatch.setattr(oc, "_do_free_request_curl_cffi", _fake_requester)

    assert free_fp.get_free_fp_kwargs("2.4.1") == ("chrome131", {"ja3": "test"})
    assert seen["version"] == "2.4.1"
    assert free_fp.get_free_requester() is _fake_requester
    assert free_fp.serialize_json_body is oc._serialize_json_body
    assert free_fp.official_project_id is oc._official_project_id


def test_boot_clock_shared_without_cycle():
    assert oc.log_boot_phase is obs_boot.log_boot_phase
    assert oc.BOOT_T0 == obs_boot.BOOT_T0
