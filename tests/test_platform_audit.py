"""Constitution XV/XVI — multiplateforme et aucune fenêtre intempestive.

Le service ne doit jamais ouvrir de console Windows, bloquer sur un TTY ou
coder en dur un chemin d'un seul OS. Ces tests rendent la règle exécutable :
l'audit doit être propre aujourd'hui et détecter une régression demain.
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_SPEC = importlib.util.spec_from_file_location(
    "platform_audit",
    ROOT / "scripts" / "platform_audit.py",
)
assert _SPEC and _SPEC.loader
audit = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = audit
_SPEC.loader.exec_module(audit)


def _write(tmp_path: pathlib.Path, relative: str, content: str) -> pathlib.Path:
    path = tmp_path / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def test_no_platform_violation_in_the_repository():
    result = audit.audit()
    assert result.findings == [], [f"{f.path}:{f.line} [{f.code}] {f.message}" for f in result.findings]
    assert result.files > 100


def test_process_without_silent_policy_is_reported(tmp_path):
    _write(
        tmp_path,
        "free/bad.py",
        "import subprocess\nsubprocess.run(['docker', 'ps'])\n",
    )
    codes = {finding.code for finding in audit.audit(tmp_path).findings}
    assert "process-visible" in codes


def test_shell_true_is_reported(tmp_path):
    _write(
        tmp_path,
        "free/bad.py",
        "import subprocess\nsubprocess.run('docker ps', shell=True, creationflags=0)\n",
    )
    codes = {finding.code for finding in audit.audit(tmp_path).findings}
    assert "shell-true" in codes


def test_os_system_is_reported(tmp_path):
    _write(tmp_path, "free/bad.py", "import os\nos.system('docker ps')\n")
    codes = {finding.code for finding in audit.audit(tmp_path).findings}
    assert "os-shell" in codes


def test_hardcoded_windows_path_is_reported(tmp_path):
    _write(tmp_path, "vpn/bad.py", 'PATH = r"C:\\Program Files\\Docker"\n')
    codes = {finding.code for finding in audit.audit(tmp_path).findings}
    assert "platform-hardcode" in codes


def test_justified_exception_is_visible_and_allowed(tmp_path):
    _write(
        tmp_path,
        "vpn/bad.py",
        'PATH = r"C:\\Program Files\\Docker"  # platform-audit: allow test\n',
    )
    assert audit.audit(tmp_path).findings == []


def test_docstrings_are_not_flagged(tmp_path):
    _write(
        tmp_path,
        "free/bad.py",
        'r"""Exemple : C:\\Program Files\\Docker."""\n',
    )
    assert audit.audit(tmp_path).findings == []


def test_hidden_kwargs_enforce_no_window_on_windows(monkeypatch):
    # Sur Linux, CREATE_NO_WINDOW vaut 0 : le bit ne peut pas être forcé.
    # Le test simule Windows via IS_WINDOWS mais la constante reste POSIX.
    if sys.platform != "win32":
        import pytest

        pytest.skip("CREATE_NO_WINDOW bit: Windows only")
    from core import process

    monkeypatch.setattr(process, "IS_WINDOWS", True)
    kwargs = process.hidden_kwargs()
    assert kwargs["creationflags"] == 0x08000000
    assert kwargs["stdin"] is process.subprocess.DEVNULL


def test_hidden_kwargs_detach_on_posix(monkeypatch):
    from core import process

    monkeypatch.setattr(process, "IS_WINDOWS", False)
    kwargs = process.hidden_kwargs(detach=True)
    assert "creationflags" not in kwargs
    assert kwargs["start_new_session"] is True


def test_run_hidden_passes_an_argument_list(monkeypatch):
    from core import process

    calls = []

    def _fake_run(args, **kwargs):
        calls.append((args, kwargs))
        return "ok"

    monkeypatch.setattr(process.subprocess, "run", _fake_run)
    assert process.run_hidden(["docker", "ps"], timeout=1) == "ok"
    assert calls[0][0] == ["docker", "ps"]
    assert calls[0][1]["stdin"] is process.subprocess.DEVNULL
    assert "shell" not in calls[0][1]


def test_python_executable_is_not_hardcoded(tmp_path, monkeypatch):
    from core import process

    # POSIX / pas de pythonw sibling : sys.executable tel quel.
    monkeypatch.setattr(process, "IS_WINDOWS", False)
    assert process.python_executable() == sys.executable

    # Windows : le sibling pythonw.exe (sans console) gagne sur python.exe.
    fake_python = tmp_path / "python.exe"
    fake_pythonw = tmp_path / "pythonw.exe"
    fake_python.touch()
    fake_pythonw.touch()
    monkeypatch.setattr(process, "IS_WINDOWS", True)
    monkeypatch.setattr(sys, "executable", str(fake_python))
    assert process.python_executable() == str(fake_pythonw)


def test_run_hidden_forces_no_window_and_rejects_shell(monkeypatch):
    import pytest

    if sys.platform != "win32":
        pytest.skip("CREATE_NO_WINDOW bit: Windows only")

    from core import process

    calls = []

    def _fake_run(args, **kwargs):
        calls.append((args, kwargs))
        return "ok"

    monkeypatch.setattr(process, "IS_WINDOWS", True)
    monkeypatch.setattr(process.subprocess, "run", _fake_run)

    # Un appelant passant creationflags=0 ne rouvre pas de fenêtre.
    assert process.run_hidden(["docker", "ps"], creationflags=0) == "ok"
    assert calls[-1][1]["creationflags"] & 0x08000000

    with pytest.raises(ValueError):
        process.run_hidden(["docker", "ps"], shell=True)


def test_hidden_kwargs_and_async_helpers_exist():
    from core import process

    assert "create_subprocess_hidden" in process.__all__
    assert "assert_hidden_kwargs" in process.__all__
    assert callable(process.create_subprocess_hidden)


def test_assert_hidden_kwargs_rejects_visible_kwargs(monkeypatch):
    import pytest

    if sys.platform != "win32":
        pytest.skip("CREATE_NO_WINDOW bit: Windows only")

    from core import process

    monkeypatch.setattr(process, "IS_WINDOWS", True)
    with pytest.raises(ValueError):
        process.assert_hidden_kwargs({"creationflags": 0})
    with pytest.raises(ValueError):
        process.assert_hidden_kwargs({})
    with pytest.raises(ValueError):
        process.assert_hidden_kwargs({"creationflags": 0x08000000, "shell": True})
    process.assert_hidden_kwargs({"creationflags": 0x08000000})

    monkeypatch.setattr(process, "IS_WINDOWS", False)
    with pytest.raises(ValueError):
        process.assert_hidden_kwargs({"start_new_session": False})
    process.assert_hidden_kwargs({"start_new_session": True})


def test_hidden_kwargs_rejects_posix_start_new_session_false(monkeypatch):
    import pytest

    from core import process

    monkeypatch.setattr(process, "IS_WINDOWS", False)
    with pytest.raises(ValueError):
        process.hidden_kwargs(start_new_session=False)


def test_hidden_kwargs_input_drops_stdin_default(monkeypatch):
    if sys.platform != "win32":
        import pytest

        pytest.skip("CREATE_NO_WINDOW bit: Windows only")
    from core import process

    monkeypatch.setattr(process, "IS_WINDOWS", True)
    kwargs = process.hidden_kwargs(input=b"clip-text")
    assert "stdin" not in kwargs
    assert kwargs["creationflags"] & 0x08000000


async def test_run_hidden_async_forces_no_window(monkeypatch):
    if sys.platform != "win32":
        import pytest

        pytest.skip("CREATE_NO_WINDOW bit: Windows only")
    import asyncio

    from core import process

    calls = []
    real_create = asyncio.create_subprocess_exec

    class _FakeProc:
        returncode = 0

        async def communicate(self, input_data=None):
            return (b"out", b"")

    async def _fake_exec(*args, **kwargs):
        calls.append((args, kwargs))
        return _FakeProc()

    monkeypatch.setattr(process, "IS_WINDOWS", True)
    monkeypatch.setattr(process.asyncio, "create_subprocess_exec", _fake_exec)
    try:
        result = await process.run_hidden_async("docker", "ps", creationflags=0)
    finally:
        monkeypatch.setattr(process.asyncio, "create_subprocess_exec", real_create)
    assert result.returncode == 0
    assert result.stdout == "out"
    assert calls[0][1]["creationflags"] & 0x08000000


def test_launcher_batch_files_have_no_visible_python_run() -> None:
    """Gardes .bat : aucun lancement nu `python ...` / pause visible."""
    forbidden = [
        "python opencode.py",
        "python scripts\\",
        "python scripts/",
    ]
    for relative in (
        "lancer-proxy.bat",
        "lancer-gui.bat",
        "Start.bat",
        "scripts/quota_watch.bat",
        "scripts/quota_reset_capture.bat",
    ):
        text = (ROOT / relative).read_text(encoding="utf-8", errors="replace")
        # Lignes actives seulement : les commentaires REM décrivant l'ancien
        # repli visible ne lancent rien.
        active = "\n".join(
            line
            for line in text.splitlines()
            if not line.lstrip().lower().startswith("rem ")
        ).lower()
        for needle in forbidden:
            assert needle not in active, f"{relative}: motif visible {needle!r}"
        assert "pause" not in active, f"{relative}: pause visible interdite"
