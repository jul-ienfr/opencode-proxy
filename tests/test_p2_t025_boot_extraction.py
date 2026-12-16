"""[025 T025 / FR-020] Boot extrait vers ``server/lifespan.py``.

Preuves verrouillées :
- ``oc.lifespan`` est la fonction de ``server.lifespan`` (corps déplacé
  verbatim) ; le module ``server/*`` reste stdlib-only ;
- chaque alias local du lifespan (``NAME = rt.NAME``) résout une globale
  réelle d'``opencode`` via le proxy runtime à résolution tardive ;
- les superviseurs subprocess (fresh-chain, station SLO) partagent les
  helpers ``lock_pid_alive`` / ``spawn_detached`` de ``server.supervisors``
  (plus de bloc ``Popen``/``tasklist`` dupliqué dans ``opencode.py``).
"""

from __future__ import annotations

import inspect
import json
import os
import re
import sys
from pathlib import Path

import opencode as oc
from server import lifespan as lifespan_mod
from server import supervisors as sup

ROOT = Path(__file__).resolve().parents[1]


def test_lifespan_lives_in_server_lifespan():
    assert oc.lifespan is lifespan_mod.lifespan
    underlying = inspect.unwrap(oc.lifespan)
    assert underlying.__module__ == "server.lifespan"
    assert inspect.getsourcefile(underlying).replace("\\", "/").endswith("server/lifespan.py")


def test_every_lifespan_alias_resolves_on_the_facade():
    src = inspect.getsource(lifespan_mod.lifespan)
    aliases = re.findall(r"^    ([A-Za-z_][A-Za-z0-9_]*) = rt\.\1$", src, re.M)
    assert len(aliases) >= 50, aliases
    missing = [name for name in aliases if not hasattr(oc, name)]
    assert missing == [], f"alias runtime sans globale opencode: {missing}"
    assert hasattr(oc, "_RECONCILE_DONE_THIS_PROCESS")


def test_runtime_proxy_resolves_live_globals(monkeypatch):
    proxy = oc._LifespanRuntimeProxy()
    assert proxy.BOOT_OPTS is oc.BOOT_OPTS
    assert proxy.IP_ROTATION is oc.IP_ROTATION
    sentinel = lambda: 42.0  # noqa: E731
    monkeypatch.setattr(oc, "_boot_stagger_s", sentinel)
    assert proxy._boot_stagger_s is sentinel
    monkeypatch.setattr(oc, "_t025_proxy_probe", 0, raising=False)
    proxy.set("_t025_proxy_probe", 2)
    assert oc._t025_proxy_probe == 2


def test_supervisors_are_shared_not_duplicated():
    fc_src = inspect.getsource(oc._fresh_chain_supervisor_alive)
    slo_src = inspect.getsource(oc._station_slo_alive)
    assert "server.supervisors" in fc_src
    assert "server.supervisors" in slo_src
    oc_src = (ROOT / "opencode.py").read_text(encoding="utf-8")
    assert "_sp.Popen(" not in oc_src
    assert "tasklist" not in oc_src
    assert "spawn_detached(" in (ROOT / "opencode.py").read_text(encoding="utf-8")


def test_lock_pid_alive_missing_and_current(tmp_path):
    assert sup.lock_pid_alive(tmp_path / "absent.lock") is False
    lock = tmp_path / "sup.lock"
    lock.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
    assert sup.lock_pid_alive(lock) is True


def test_spawn_detached_forces_hidden_flags(monkeypatch, tmp_path):
    calls = []

    def fake_popen(args, **kwargs):
        calls.append((args, kwargs))
        return object()

    monkeypatch.setattr(sup.subprocess, "Popen", fake_popen)
    sup.spawn_detached(["python", "script.py"], cwd=str(tmp_path))
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args == ["python", "script.py"]
    assert kwargs["cwd"] == str(tmp_path)
    assert kwargs["stdout"] is sup.subprocess.DEVNULL
    assert kwargs["stderr"] is sup.subprocess.DEVNULL
    if sys.platform == "win32":
        assert kwargs["creationflags"] & 0x08000000
