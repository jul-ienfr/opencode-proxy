"""[025 T023] Première tranche handlers → ``app/handlers/``.

Preuves verrouillées :
- ``systemone``, ``_systemone_free_via_pool`` et ``responses_compact`` vivent
  dans ``app/handlers/`` et sont ré-exportés par ``opencode`` (routes
  toujours enregistrées) ;
- chaque alias runtime (``NAME = rt.NAME``) résout une globale réelle de la
  façade via le proxy à résolution tardive ;
- ``app/handlers`` n'importe pas ``opencode`` (cycle toujours cassé).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import opencode as oc
from app.handlers import _runtime as handler_runtime

ROOT = Path(__file__).resolve().parents[1]
HANDLERS = {
    ROOT / "app" / "handlers" / "systemone.py",
    ROOT / "app" / "handlers" / "responses_compact.py",
    ROOT / "app" / "handlers" / "responses.py",
    ROOT / "app" / "handlers" / "chat_completions.py",
    ROOT / "app" / "handlers" / "messages.py",
}


def _alias_names(path: Path) -> list[str]:
    src = path.read_text(encoding="utf-8")
    return re.findall(r"^    ([A-Za-z_][A-Za-z0-9_]*) = rt\.\1$", src, re.M)


def test_extracted_handlers_live_in_app_handlers():
    assert oc.systemone.__module__ == "app.handlers.systemone"
    assert oc._systemone_free_via_pool.__module__ == "app.handlers.systemone"
    assert oc.responses_compact.__module__ == "app.handlers.responses_compact"
    assert oc.responses.__module__ == "app.handlers.responses"
    assert oc.chat_completions.__module__ == "app.handlers.chat_completions"
    assert oc.messages.__module__ == "app.handlers.messages"


def test_extracted_routes_are_registered():
    paths = {getattr(route, "path", "") for route in oc.app.routes}
    assert "/v1/systemone" in paths
    assert "/v1/responses/compact" in paths
    assert "/v1/responses" in paths
    assert "/v1/chat/completions" in paths
    assert "/v1/messages" in paths
    assert "/anthropic/v1/messages" in paths


def test_every_handler_alias_resolves_on_the_facade():
    names: list[str] = []
    for path in sorted(HANDLERS):
        names.extend(_alias_names(path))
    assert len(names) >= 90, names
    assert "httpx" in names, "l'alias httpx du chemin free SystemOne manque"
    missing = sorted({name for name in names if not hasattr(oc, name)})
    assert missing == [], f"alias runtime sans globale opencode: {missing}"


def test_handler_runtime_proxy_resolves_live_globals(monkeypatch):
    runtime = handler_runtime.get_runtime()
    assert runtime._debug is oc._debug
    sentinel = lambda *a, **k: None  # noqa: E731
    monkeypatch.setattr(oc, "_do_request_with_retry", sentinel)
    assert runtime._do_request_with_retry is sentinel


def test_app_handlers_does_not_import_opencode():
    offenders: list[str] = []
    for path in (ROOT / "app" / "handlers").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                if any(alias.name == "opencode" or alias.name.startswith("opencode.") for alias in node.names):
                    offenders.append(f"{path.name}:{node.lineno}")
            elif isinstance(node, ast.ImportFrom) and node.module:  # noqa: SIM102
                if node.module == "opencode" or node.module.startswith("opencode."):
                    offenders.append(f"{path.name}:{node.lineno}")
    assert offenders == [], offenders
