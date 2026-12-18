"""[025 T024 / FR-019] Orchestration free extraite vers ``free/engine*.py``.

Preuves verrouillées :
- ``_try_free_model_first``, ``_open_free_stream`` (gestionnaire de contexte
  asynchrone) et ``_free_wire_body`` vivent dans ``free/engine*.py`` et sont
  ré-exportés par ``opencode`` (ancien chemin conservé) ;
- chaque alias runtime (``NAME = rt.NAME``) résout une globale réelle de la
  façade via le proxy à résolution tardive, partagé avec ``app/handlers`` ;
- ``free/engine*.py`` n'importe pas ``opencode`` ;
- la branche quota/429 (strict_free, chaîne trial-morte) est testable SANS
  boot complet : un ``RuntimeProxy`` injecté sur un namespace factice suffit.
"""

from __future__ import annotations

import ast
import inspect
import re
import subprocess
import sys
from pathlib import Path

import opencode as oc
from app.handlers import _runtime as handler_runtime
from core.runtime import RuntimeProxy
from free import _engine_runtime as engine_runtime
from free import engine as free_engine
from free import engine_stream as free_engine_stream
from free import engine_wire as free_engine_wire

ROOT = Path(__file__).resolve().parents[1]
ENGINE_FILES = {
    ROOT / "free" / "engine.py",
    ROOT / "free" / "engine_stream.py",
    ROOT / "free" / "engine_wire.py",
}


def _alias_names(path: Path) -> list[str]:
    src = path.read_text(encoding="utf-8")
    return re.findall(r"^    ([A-Za-z_][A-Za-z0-9_]*) = rt\.\1$", src, re.M)


def test_extracted_engine_lives_in_free_engine_modules():
    assert oc._try_free_model_first is free_engine._try_free_model_first
    assert oc._open_free_stream is free_engine_stream._open_free_stream
    assert oc._free_wire_body is free_engine_wire._free_wire_body
    assert oc._try_free_model_first.__module__ == "free.engine"
    assert oc._free_wire_body.__module__ == "free.engine_wire"
    # _open_free_stream est décoré @asynccontextmanager : la source déballée
    # vit dans free.engine_stream et l'appel rend bien un context manager.
    underlying = inspect.unwrap(oc._open_free_stream)
    assert underlying.__module__ == "free.engine_stream"
    assert inspect.getsourcefile(underlying).replace("\\", "/").endswith("free/engine_stream.py")
    assert hasattr(oc._open_free_stream, "__wrapped__"), "décorateur @asynccontextmanager perdu"


def test_neighbouring_context_managers_keep_a_single_decorator():
    # La ligne @asynccontextmanager de _open_free_stream ne doit pas rester
    # en façade et s'empiler sur le gestionnaire suivant (_open_via_pool).
    for name in ("_open_via_pool", "_open_free_stream_hedged", "_open_free_stream"):
        fn = getattr(oc, name)
        assert inspect.isasyncgenfunction(inspect.unwrap(fn)), name
    assert inspect.isasyncgenfunction(oc._open_via_pool.__wrapped__)
    assert inspect.isasyncgenfunction(oc._open_free_stream.__wrapped__)


def test_every_engine_alias_resolves_on_the_facade():
    names: list[str] = []
    for path in sorted(ENGINE_FILES):
        names.extend(_alias_names(path))
    assert len(names) >= 150, len(names)
    missing = sorted({name for name in names if not hasattr(oc, name)})
    assert missing == [], f"alias runtime sans globale opencode: {missing}"


def test_engine_runtime_proxy_resolves_live_globals(monkeypatch):
    runtime = engine_runtime.get_runtime()
    assert isinstance(runtime, RuntimeProxy)
    assert handler_runtime.HandlerRuntime is RuntimeProxy, "proxy non partagé avec app/handlers"
    assert runtime.IP_ROTATION is oc.IP_ROTATION
    sentinel = lambda *a, **k: None  # noqa: E731
    monkeypatch.setattr(oc, "_resolve_free_model", sentinel)
    assert runtime._resolve_free_model is sentinel
    monkeypatch.setattr(oc, "_t024_probe", 0, raising=False)
    runtime.set("_t024_probe", 2)
    assert oc._t024_probe == 2


def test_free_engine_does_not_import_opencode():
    offenders: list[str] = []
    for path in sorted(ENGINE_FILES | {ROOT / "free" / "_engine_runtime.py"}):
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                if any(alias.name == "opencode" or alias.name.startswith("opencode.") for alias in node.names):
                    offenders.append(f"{path.name}:{node.lineno}")
            elif isinstance(node, ast.ImportFrom) and node.module:  # noqa: SIM102
                if node.module == "opencode" or node.module.startswith("opencode."):
                    offenders.append(f"{path.name}:{node.lineno}")
    assert offenders == [], offenders


_QUOTA_SCRIPT = r"""
import asyncio
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import free.engine as engine
from core.runtime import RuntimeProxy
from free import _engine_runtime as ert

assert "opencode" not in sys.modules, "opencode importé par free.engine"

src = Path(engine.__file__).read_text(encoding="utf-8")
aliases = sorted(set(re.findall(r"^    ([A-Za-z_][A-Za-z0-9_]*) = rt\.\1$", src, re.M)))
assert len(aliases) >= 70, len(aliases)


class FreeQuotaExhausted(Exception):
    def __init__(self, retry_after=None, status=429, body=""):
        super().__init__(body or "free quota")
        self.retry_after = retry_after
        self.status = status
        self.body = body


class _Flag:
    def __init__(self, default=False):
        self.value = default
        self.set_calls = 0

    def set(self, value):
        self.set_calls += 1
        self.value = value


attempted = _Flag()
attempt = _Flag()

ns = {name: MagicMock(name=name) for name in aliases}
ns.update(
    asyncio=asyncio,
    time=__import__("time"),
    FreeQuotaExhausted=FreeQuotaExhausted,
    IP_ROTATION={"strict_free": True},
    _mark_requested_model=lambda model_id: None,
    _summary_paid_bypass_enabled=lambda body: False,
    get_server_compaction=lambda key, default=None: False,
    _resolve_free_model=lambda model_id: "glm-free",
    _current_free_attempted=attempted,
    _current_free_attempt=attempt,
    _free_candidate_chain=lambda model_id, free_model: ["glm-free"],
    _free_ip_pool=SimpleNamespace(enabled=True, _stations=[object()]),
    _free_proxy_mode=lambda: "vpn",
    _free_stations_exhausted=lambda model: True,
    _log=lambda *a, **k: None,
    _debug=lambda *a, **k: None,
)


async def _no_fresh_chain(chain):
    return False


ns["_wait_for_fresh_free"] = _no_fresh_chain
ns["_free_min_retry_after"] = lambda chain: 120
ns["_fallback_ctx_push"] = lambda req_id, model, status: None
ns["_free_bucket_retry_after"] = lambda free_model, retry_after: retry_after

ert.bind_runtime(RuntimeProxy(ns))

try:
    asyncio.run(engine._try_free_model_first({"messages": []}, {}, "openai", "glm-4.6-free"))
except FreeQuotaExhausted as exc:
    assert exc.status == 429, exc.status
    assert exc.retry_after == 120, exc.retry_after
    assert "trial-dead" in str(exc.body), exc.body
else:
    raise SystemExit("FreeQuotaExhausted(429) attendu, rien levé")

assert attempted.value is True, "_current_free_attempted non marqué"
assert attempt.set_calls == 0, "aucune tentative station ne doit être comptée avant refus"
print("T024_QUOTA_429_OK")
"""


def test_quota_429_branch_runs_without_full_boot():
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", _QUOTA_SCRIPT],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    assert "T024_QUOTA_429_OK" in proc.stdout
