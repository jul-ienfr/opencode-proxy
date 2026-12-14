"""Windows « aucune fenêtre console » : lanceurs + helpers core.process.

Complète ``test_no_visible_spawn.py`` (AST runtime) et
``test_platform_audit.py`` (audit) avec :

- l'exécution réelle des helpers ``core.process`` (OR du bit, rejet
  ``shell=True``, ``python_executable()`` -> sibling windowless) ;
- les helpers async (``create_subprocess_hidden`` / ``run_hidden_async``) ;
- une vérification statique des lanceurs Windows racine et ``scripts/`` :
  aucun ``pause`` bloquant en chemin nominal, délégation cachée
  (``wscript``/``pythonw``/``-WindowStyle Hidden``), jamais de repli
  ``python.exe`` visible quand ``pythonw`` est absent.
"""

from __future__ import annotations

import asyncio
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import process  # noqa: E402,F401

# ── core.process : python_executable() ────────────────────────────────────


def test_python_executable_prefers_windowless_sibling(monkeypatch, tmp_path):
    console = tmp_path / "python.exe"
    windowless = tmp_path / "pythonw.exe"
    console.touch()
    windowless.touch()
    monkeypatch.setattr(process, "IS_WINDOWS", True)
    monkeypatch.setattr(process.sys, "executable", str(console))
    assert process.python_executable() == str(windowless)


def test_python_executable_stays_windowless_when_already_windowless(monkeypatch, tmp_path):
    windowless = tmp_path / "pythonw.exe"
    windowless.touch()
    monkeypatch.setattr(process, "IS_WINDOWS", True)
    monkeypatch.setattr(process.sys, "executable", str(windowless))
    assert process.python_executable() == str(windowless)


def test_python_executable_refuses_console_fallback_when_sibling_absent(
    monkeypatch, tmp_path
):
    console = tmp_path / "python.exe"
    console.touch()
    monkeypatch.setattr(process, "IS_WINDOWS", True)
    monkeypatch.setattr(process.sys, "executable", str(console))
    with pytest.raises(FileNotFoundError, match="pythonw"):
        process.python_executable()


def test_python_executable_posix_passthrough(monkeypatch):
    monkeypatch.setattr(process, "IS_WINDOWS", False)
    assert process.python_executable() == sys.executable


# ── core.process : hidden_kwargs / run_hidden forcent le bit ─────────────


@pytest.mark.skipif(sys.platform != "win32", reason="CREATE_NO_WINDOW bit: Windows only")
def test_hidden_kwargs_or_forces_bit(monkeypatch):
    monkeypatch.setattr(process, "IS_WINDOWS", True)
    kwargs = process.hidden_kwargs(creationflags=0)
    assert kwargs["creationflags"] & 0x08000000
    # Bits existants conservés (OR, pas remplacement).
    kwargs = process.hidden_kwargs(creationflags=0x00000200)
    assert kwargs["creationflags"] & 0x08000000
    assert kwargs["creationflags"] & 0x00000200


@pytest.mark.skipif(sys.platform != "win32", reason="CREATE_NO_WINDOW bit: Windows only")
def test_run_hidden_forces_bit_and_rejects_shell(monkeypatch):
    calls = []

    def _fake_run(args, **kwargs):
        calls.append((args, kwargs))
        return "ok"

    monkeypatch.setattr(process.subprocess, "run", _fake_run)
    monkeypatch.setattr(process, "IS_WINDOWS", True)

    assert process.run_hidden(["docker", "ps"], creationflags=0) == "ok"
    assert calls[-1][1]["creationflags"] & 0x08000000

    with pytest.raises(ValueError):
        process.run_hidden(["docker", "ps"], shell=True)
    with pytest.raises(ValueError):
        process.popen_hidden(["docker", "ps"], shell=True)
    with pytest.raises(ValueError):
        process.hidden_kwargs(shell=True)


def test_run_hidden_detach_posix_forces_session(monkeypatch):
    calls = []

    def _fake_run(args, **kwargs):
        calls.append((args, kwargs))
        return "ok"

    monkeypatch.setattr(process.subprocess, "run", _fake_run)
    monkeypatch.setattr(process, "IS_WINDOWS", False)
    assert process.run_hidden(["docker", "ps"], detach=True, start_new_session=False) == "ok"
    assert calls[-1][1]["start_new_session"] is True


@pytest.mark.skipif(sys.platform != "win32", reason="CREATE_NO_WINDOW bit: Windows only")
def test_async_helpers_force_flag(monkeypatch):
    seen = {}

    async def _fake_exec(*args, **kwargs):
        seen.update(kwargs)
        raise RuntimeError("stop-after-capture")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    monkeypatch.setattr(process, "IS_WINDOWS", True)
    with pytest.raises(RuntimeError):
        asyncio.run(process.create_subprocess_hidden("docker", "ps", creationflags=0))
    assert seen["creationflags"] & 0x08000000
    assert callable(process.run_hidden_async)
    assert callable(process.popen_hidden_async)


@pytest.mark.skipif(sys.platform != "win32", reason="CREATE_NO_WINDOW bit: Windows only")
def test_run_hidden_async_forces_flag(monkeypatch):
    seen = {}

    class _FakeProc:
        returncode = 0

        async def communicate(self, _input=None):
            return (b"out", b"")

    async def _fake_exec(*args, **kwargs):
        seen.update(kwargs)
        return _FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    monkeypatch.setattr(process, "IS_WINDOWS", True)
    result = asyncio.run(process.run_hidden_async("docker", "ps", creationflags=0))
    assert seen["creationflags"] & 0x08000000
    assert result.returncode == 0


# ── Lanceurs Windows : aucun pause visible, délégation cachée ────────────

SILENT_BAT = (
    "lancer-proxy.bat",
    "lancer-gui.bat",
    "Start.bat",
    "scripts/quota_watch.bat",
    "scripts/quota_reset_capture.bat",
)


def _read(relative: str) -> str:
    path = ROOT / relative
    assert path.is_file(), f"lanceur manquant : {relative}"
    return path.read_text(encoding="utf-8-sig", errors="replace")


def test_root_launchers_delegate_to_silent_vbs_without_pause():
    for relative in ("lancer-proxy.bat", "lancer-gui.bat", "Start.bat"):
        text = _read(relative)
        lowered = text.lower()
        assert "pause" not in lowered, f"{relative}: pause visible interdit"
        assert "lancer-silent.vbs" in lowered, f"{relative}: délégation wscript attendue"
        assert "wscript" in lowered, f"{relative}: wscript attendu"
        assert "python opencode.py" not in lowered, f"{relative}: python console interdit"
        assert "boot-error.log" in lowered, f"{relative}: erreurs journalisées attendues"


def test_silent_vbs_never_falls_back_to_console_python():
    text = _read("lancer-silent.vbs")
    lowered = text.lower()
    assert "pythonw.exe" in lowered
    assert "boot-error.log" in lowered
    assert "wscript.quit 1" in lowered
    # Jamais de lancement visible de l'interpréteur console.
    assert 'sh.run "python ' not in lowered
    assert 'python.exe"' not in lowered.replace("pythonw.exe", "")


def test_quota_launchers_use_pythonw_only():
    for relative in ("scripts/quota_watch.bat", "scripts/quota_reset_capture.bat"):
        text = _read(relative).lower()
        assert "pythonw" in text, f"{relative}: pythonw attendu"
        assert "\npython " not in "\n" + text, f"{relative}: python console interdit"
        assert "pause" not in text


def test_setup_launchers_finish_silent_without_nominal_pause():
    for relative in ("setup.bat", "setup.ps1"):
        text = _read(relative).lower()
        assert "lancer-silent.vbs" in text, f"{relative}: fin par lanceur silencieux"
        assert "python opencode.py" not in text, f"{relative}: python console interdit"
    # setup.bat : les seules pauses restantes sont sur les chemins d'erreur
    # interactifs (install), jamais après le lancement nominal.
    bat = _read("setup.bat")
    tail = bat[bat.lower().rfind("lancer-silent.vbs") :]
    assert "pause" not in tail.lower()


def test_supervisor_ps1_fails_clean_without_pythonw():
    text = _read("scripts/run_app_supervisor.ps1")
    lowered = text.lower()
    assert "pythonw.exe" in lowered
    assert "app-supervisor.log" in lowered
    assert "& $pythonw" in text


def test_direct_socks5_ps1_hidden_windowstyle_and_pythonw():
    text = _read("scripts/start_direct_socks5.ps1")
    assert "-WindowStyle Hidden" in text
    assert "pythonw" in text.lower()


def test_startup_shortcut_ps1_refuses_console_fallback():
    text = _read("scripts/install_startup_shortcut.ps1").lower()
    assert "pythonw.exe" in text
    assert "throw" in text
    assert "$pythonw = $python" not in text


def test_app_service_ps1_hidden_task_with_pythonw():
    text = _read("scripts/install_app_service.ps1")
    lowered = text.lower()
    assert "pythonw.exe" in lowered
    assert "-hidden" in lowered
    assert "powershell.exe" not in lowered
