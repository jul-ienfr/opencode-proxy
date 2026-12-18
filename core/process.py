"""Portable, silent process launching.

Every non-interactive process started by the service (dashboard, supervisor,
scheduler, worker, probe, rotation, migration) must go through this module:

- Windows: ``CREATE_NO_WINDOW`` so no ``cmd.exe``/console window flashes or
  steals focus;
- POSIX: ``start_new_session=True`` for detached children, ``stdin=DEVNULL``
  so a child can never block on an interactive prompt;
- arguments are always a sequence (no ``shell=True``).

Interactive operator CLIs are allowed to use plain ``subprocess`` directly;
they are listed in ``scripts/platform_audit.py``.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

IS_WINDOWS = sys.platform == "win32"

# ``subprocess.CREATE_NO_WINDOW`` exists on Windows only; keep the numeric
# fallback so type-checkers and non-Windows imports stay happy.
CREATE_NO_WINDOW = (
    int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)) if IS_WINDOWS else 0
)


def _force_hidden(options: dict[str, Any], *, detach: bool = False) -> dict[str, Any]:
    """Force the silent-launch policy onto ``options`` in place.

    Callers must never be able to opt back into a visible console by passing
    ``creationflags=0``, ``shell=True`` or (on POSIX with ``detach``)
    ``start_new_session=False`` through ``**kwargs``. ``shell=True`` is
    rejected outright: every caller in this module takes an argv sequence.
    """

    if options.get("shell"):
        raise ValueError("hidden subprocess helpers do not accept shell=True")
    options.pop("shell", None)
    if IS_WINDOWS:
        try:
            flags = int(options.get("creationflags") or 0)
        except (TypeError, ValueError):
            flags = 0
        options["creationflags"] = flags | CREATE_NO_WINDOW
        # creationflags already detaches the child from our console on
        # Windows; a stray start_new_session=False is meaningless there,
        # so drop it instead of letting the two policies fight.
        options.pop("start_new_session", None)
    elif detach:
        options["start_new_session"] = True
    return options


def assert_hidden_kwargs(kwargs: Mapping[str, Any], *, detach: bool = False) -> None:
    """Validate that raw subprocess kwargs cannot open a visible window.

    Raises ``ValueError`` on ``shell=True``, on Windows when
    ``creationflags`` is absent or lacks the ``CREATE_NO_WINDOW`` bit, and
    on POSIX ``detach=True`` when ``start_new_session`` is not truthy.
    """

    if kwargs.get("shell"):
        raise ValueError("shell=True is forbidden for hidden subprocesses")
    if IS_WINDOWS:
        try:
            flags = int(kwargs.get("creationflags") or 0)
        except (TypeError, ValueError):
            flags = 0
        if not flags & CREATE_NO_WINDOW:
            raise ValueError(
                "Windows subprocess requires creationflags with "
                "CREATE_NO_WINDOW (0x08000000)"
            )
    else:
        # Explicite False = l'appelant casse la politique POSIX : on lève
        # plutôt que de forcer en silence (le bug doit se voir au call site).
        if kwargs.get("start_new_session") is False:
            raise ValueError(
                "start_new_session=False explicitly disables the POSIX "
                "detachment policy; pass detach=True instead"
            )
        if detach and not kwargs.get("start_new_session"):
            raise ValueError("detached POSIX subprocess requires start_new_session=True")


def hidden_kwargs(
    *,
    detach: bool = False,
    stdin: Any = subprocess.DEVNULL,
    **extra: Any,
) -> dict[str, Any]:
    """Return the platform kwargs that keep a child process invisible.

    ``detach`` requests a new session on POSIX; on Windows the process is
    already detached from the parent console by ``CREATE_NO_WINDOW``.

    Extra kwargs (e.g. a caller's ``creationflags``) are forced through the
    same policy: ``shell=True`` and, on POSIX, an explicit
    ``start_new_session=False`` raise ``ValueError``; on Windows the
    ``CREATE_NO_WINDOW`` bit is OR-ed in (other bits kept); ``creationflags``
    is dropped on POSIX. An ``input=`` kwarg drops the ``stdin`` default
    (the two are mutually exclusive).
    """

    if extra.get("shell"):
        raise ValueError("hidden subprocess helpers do not accept shell=True")
    # Rejet explicite AVANT tout forcing : un start_new_session=False passé
    # par l'appelant sur POSIX est une erreur du call site, pas à masquer...
    # sauf quand detach=True demande la session détachée : le forcing gagne
    # alors (comportement documenté des constantes de detach).
    if (
        not IS_WINDOWS
        and extra.get("start_new_session") is False
        and not detach
    ):
        raise ValueError(
            "start_new_session=False explicitly disables the POSIX "
            "detachment policy; pass detach=True instead"
        )
    kwargs: dict[str, Any] = {}
    if "stdin" in extra:
        kwargs["stdin"] = extra.pop("stdin")
    elif "input" not in extra:
        kwargs["stdin"] = stdin
    kwargs.update(extra)
    _force_hidden(kwargs, detach=detach)
    if not IS_WINDOWS:
        kwargs.pop("creationflags", None)
    assert_hidden_kwargs(kwargs, detach=detach)
    return kwargs


def run_hidden(
    args: Sequence[str],
    *,
    timeout: float | None = None,
    capture_output: bool = True,
    text: bool = True,
    check: bool = False,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    detach: bool = False,
    **kwargs: Any,
) -> subprocess.CompletedProcess[str]:
    """Run a non-interactive command without opening a window or a TTY."""

    options = hidden_kwargs(detach=detach)
    options.update(
        {
            "timeout": timeout,
            "capture_output": capture_output,
            "text": text,
            "check": check,
        }
    )
    if cwd is not None:
        options["cwd"] = cwd
    if env is not None:
        options["env"] = dict(env)
    options.update(kwargs)
    # ``input=`` et ``stdin=DEVNULL`` sont exclusifs pour subprocess :
    # l'appelant qui fournit input ne doit pas hériter du stdin par défaut.
    if "input" in options:
        options.pop("stdin", None)
    _force_hidden(options, detach=detach)
    return subprocess.run(list(args), **options)  # noqa: S603


def popen_hidden(
    args: Sequence[str],
    *,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    detach: bool = False,
    **kwargs: Any,
) -> subprocess.Popen[str]:
    """Start a background process with the same visibility policy."""

    options = hidden_kwargs(detach=detach)
    if cwd is not None:
        options["cwd"] = cwd
    if env is not None:
        options["env"] = dict(env)
    options.update(kwargs)
    if "input" in options:
        options.pop("stdin", None)
    _force_hidden(options, detach=detach)
    return subprocess.Popen(list(args), **options)  # noqa: S603


async def create_subprocess_hidden(
    *args: str,
    detach: bool = False,
    **kwargs: Any,
) -> asyncio.subprocess.Process:
    """``asyncio.create_subprocess_exec`` with the same silent policy.

    ``stdin`` defaults to DEVNULL so the child can never block on a prompt;
    callers that stream output pass their own pipes explicitly.
    """

    if "input" not in kwargs:
        kwargs.setdefault("stdin", asyncio.subprocess.DEVNULL)
    kwargs = hidden_kwargs(detach=detach, **kwargs)
    return await asyncio.create_subprocess_exec(*args, **kwargs)


async def run_hidden_async(
    *args: str,
    timeout: float | None = None,
    capture_output: bool = True,
    text: bool = True,
    check: bool = False,
    detach: bool = False,
    input: Any = None,  # noqa: A002 - mirrors create_subprocess_* kwarg name
    **kwargs: Any,
) -> subprocess.CompletedProcess[str]:
    """Run a command to completion, invisibly, from async code.

    ``timeout`` is accepted for signature parity with :func:`run_hidden`
    but ignored by the exec itself (bound the caller side with
    ``asyncio.wait_for``). ``input=`` is forwarded to ``communicate()``.
    """

    if capture_output:
        kwargs.setdefault("stdout", asyncio.subprocess.PIPE)
        kwargs.setdefault("stderr", asyncio.subprocess.PIPE)
    kwargs = hidden_kwargs(detach=detach, **kwargs)
    proc = await asyncio.create_subprocess_exec(*args, **kwargs)
    stdout, stderr = await proc.communicate(input)
    out: Any = stdout
    err: Any = stderr
    if text:
        out = out.decode("utf-8", "replace") if isinstance(out, (bytes, bytearray)) else out
        err = err.decode("utf-8", "replace") if isinstance(err, (bytes, bytearray)) else err
    rc = proc.returncode if proc.returncode is not None else 0
    result = subprocess.CompletedProcess(list(args), rc, out, err)
    if check:
        result.check_returncode()
    return result


# Short alias kept for call sites that read better in async form.
popen_hidden_async = create_subprocess_hidden


def python_executable() -> str:
    """Interpreter for background children, never a visible console exe.

    On Windows ``sys.executable`` is ``python.exe`` (console subsystem)
    whenever the service itself was started from a terminal: children
    spawned from it then inherit or allocate a visible console. Prefer the
    sibling ``pythonw.exe`` (windowless) when it exists next to it.
    """

    exe = sys.executable or ""
    if IS_WINDOWS and exe:
        # Seul l'adaptateur console/windowless vit ici (platform_audit).
        sibling = Path(exe).with_name("pythonw.exe")  # platform-audit: allow sibling windowless de sys.executable
        if sibling.is_file():
            return str(sibling)
        # Jamais de repli sur l'interpréteur console : il ouvrirait une
        # fenêtre MS-DOS visible. Mieux vaut échouer bruyamment (le call
        # site log ou remonte) que lancer python.exe en silence.
        if Path(exe).name.lower() == "python.exe":
            raise FileNotFoundError(
                "pythonw.exe absent à côté de python.exe "
                f"({Path(exe).parent}) : refuse le repli console visible"
            )
    return exe


def which(name: str) -> str | None:
    """Resolve an executable portably (``None`` when absent)."""

    return shutil.which(name)


__all__ = [
    "CREATE_NO_WINDOW",
    "IS_WINDOWS",
    "assert_hidden_kwargs",
    "create_subprocess_hidden",
    "hidden_kwargs",
    "popen_hidden",
    "popen_hidden_async",
    "python_executable",
    "run_hidden",
    "run_hidden_async",
    "which",
]
