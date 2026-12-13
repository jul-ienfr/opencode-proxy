"""Principe XVI : aucun sous-processus runtime ne doit ouvrir de fenêtre.

Durci après l'incident « fenêtres MS-DOS visibles » : l'ancien test ne
vérifiait que la *présence* du mot-clé ``creationflags`` — un flag à 0, un
``getattr(..., 0)`` ou un ``start_new_session=False`` passaient donc verts
alors que l'enfant ouvrait une console. Le test vérifie désormais la
*valeur* inconnue ou invisible :

- création via ``core.process`` (``run_hidden``/``popen_hidden``/
  ``create_subprocess_hidden`` et alias async) : OK, le wrapper force ;
- ``creationflags`` littéral/valeur connue contenant ``0x08000000``
  (ou ``CREATE_NO_WINDOW`` / ``subprocess.CREATE_NO_WINDOW``), au direct
  ou via une variable locale/dict construit dans le même fichier : OK ;
- absent, ``0``, ``getattr(..., 0)``, ``hasattr(...) else 0`` sans autre
  garde, ``start_new_session=False`` sans flag invisible, ``shell=True`` :
  offender.

Modules exclus explicitement (justifiés) :
- ``core/process.py`` : c'est le wrapper autorisé qui appelle subprocess ;
- ``tests/`` : tests seulement.
Tous les autres modules runtime sont scannés, y compris ceux qui étaient
hors périmètre avant (``gui/``, ``scripts/app_supervisor.py``, ...).
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

RUNTIME_ROOTS = [
    ROOT / "opencode.py",
    ROOT / "docker_events.py",
    ROOT / "vpn_manager.py",
    ROOT / "scripts" / "fresh_chain.py",
    ROOT / "scripts" / "fresh_chain_supervisor.py",
    ROOT / "scripts" / "app_supervisor.py",
    ROOT / "scripts" / "station_slo_watch.py",
    ROOT / "scripts" / "opencode_client_sync.py",
    ROOT / "free",
    ROOT / "vpn",
    ROOT / "dashboard",
    ROOT / "observability",
    ROOT / "core",
    ROOT / "gui",
    ROOT / "config",
    ROOT / "ops",
    ROOT / "app",
]
EXCLUDED = {
    ROOT / "core" / "process.py",
}
CALLS = {
    "subprocess.run",
    "subprocess.Popen",
    "subprocess.call",
    "subprocess.check_output",
    "subprocess.check_call",
    "asyncio.create_subprocess_exec",
    "asyncio.create_subprocess_shell",
}
# Wrappers core.process qui forcent CREATE_NO_WINDOW / start_new_session.
HIDDEN_WRAPPERS = {
    "run_hidden",
    "popen_hidden",
    "create_subprocess_hidden",
    "run_hidden_async",
    "popen_hidden_async",
}
CREATE_DECORATOR = 0x08000000


def _runtime_files() -> list[Path]:
    files: list[Path] = []
    for root in RUNTIME_ROOTS:
        if root.is_file():
            files.append(root)
        elif root.is_dir():
            files.extend(root.rglob("*.py"))
    return [p for p in files if p not in EXCLUDED and "tests" not in p.parts]


def _call_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Attribute):
        return f"{getattr(func.value, 'id', '')}.{func.attr}"
    if isinstance(func, ast.Name):
        return func.id
    return ""


def _is_invisible_value(node: ast.AST | None, assigns: dict[str, ast.AST]) -> bool:
    """True si l'expression garantit CREATE_NO_WINDOW sous Windows."""

    if node is None:
        return False
    if isinstance(node, ast.Constant):
        return isinstance(node.value, int) and bool(node.value & CREATE_DECORATOR)
    if isinstance(node, ast.Name):
        # Variable locale : suivre son affectation dans le même fichier.
        target = assigns.get(node.id)
        return target is not None and _is_invisible_value(target, assigns)
    if isinstance(node, ast.Attribute):
        return node.attr == "CREATE_NO_WINDOW"
    if isinstance(node, ast.Call):
        # getattr(obj, "CREATE_NO_WINDOW", <fallback non-zéro>) : invisible.
        # getattr(..., 0) : visible (le fallback 0 vole la fenêtre).
        if (
            isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) >= 3
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value == "CREATE_NO_WINDOW"
        ):
            return _is_invisible_value(node.args[2], assigns)
        # int(getattr(..., <fallback invisible>)) : même règle.
        if (
            isinstance(node.func, ast.Name)
            and node.func.id == "int"
            and node.args
        ):
            return _is_invisible_value(node.args[0], assigns)
        return False
    if isinstance(node, ast.IfExp):
        # `0x08000000 if win32/nt else 0` : invisible sur Windows.
        return _is_invisible_value(node.body, assigns) or _is_invisible_value(
            node.orelse, assigns
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _is_invisible_value(node.left, assigns) or _is_invisible_value(
            node.right, assigns
        )
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
        return any(_is_invisible_value(v, assigns) for v in node.values)
    return False


def _is_visible_value(node: ast.AST | None, assigns: dict[str, ast.AST]) -> bool:
    """True si l'expression vaut 0 / est un fallback à 0 connu."""

    if node is None:
        return False
    if isinstance(node, ast.Constant):
        return node.value == 0
    if isinstance(node, ast.Name):
        target = assigns.get(node.id)
        return target is not None and _is_visible_value(target, assigns)
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name) and node.func.id == "getattr" and len(node.args) >= 3:
            return _is_visible_value(node.args[2], assigns)
        if isinstance(node.func, ast.Name) and node.func.id == "int" and node.args:
            return _is_visible_value(node.args[0], assigns)
        return False
    if isinstance(node, ast.IfExp):
        # Conditionnel : visible seulement si les deux branches valent 0.
        return _is_visible_value(node.body, assigns) and _is_visible_value(
            node.orelse, assigns
        )
    return False


def _collect_flag_assigns(tree: ast.AST) -> dict[str, list[ast.AST]]:
    """nom -> valeurs affectées, y compris ``kwargs["creationflags"] = v``.

    Un ``**kwargs`` n'est prouvé invisible que si le fichier construit le
    dict avec le bit (``kwargs = hidden_kwargs(...)`` puis spread, ou
    ``kwargs["creationflags"] = CREATE_NO_WINDOW``). Sans cette preuve,
    l'appel direct reste un offender (cas gui/window.py et
    scripts/app_supervisor.py avant correction).
    """

    assigns: dict[str, list[ast.AST]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assigns.setdefault(target.id, []).append(node.value)
                elif isinstance(target, ast.Subscript) and isinstance(
                    target.value, ast.Name
                ):
                    key = target.slice
                    if (
                        isinstance(key, ast.Constant)
                        and key.value == "creationflags"
                    ):
                        assigns.setdefault("creationflags", []).append(node.value)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.value is not None:
                assigns.setdefault(node.target.id, []).append(node.value)
    return assigns


def _collect_assigns(tree: ast.AST) -> dict[str, ast.AST]:
    """Vue simple nom -> dernière valeur (compat des helpers ci-dessous)."""

    assigns: dict[str, ast.AST] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name):
                assigns[target.id] = node.value
                continue
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.value is not None:
                assigns[node.target.id] = node.value
    return assigns


def _spread_is_proven(node: ast.AST | None, tree: ast.AST) -> bool:
    """True si le ``**kwargs`` spread vient d'un dict prouvé invisible."""

    if isinstance(node, ast.Call):
        # kwargs = hidden_kwargs(...) : le wrapper garantit le bit.
        return _call_name(node) == "hidden_kwargs"
    if isinstance(node, ast.Name):
        flag_values = _collect_flag_assigns(tree).get("creationflags", [])
        if any(
            _is_invisible_value(v, _collect_assigns(tree)) for v in flag_values
        ):
            return True
        # kwargs = {..., "creationflags": <bit>, ...} en dict littéral.
        return _dict_has_invisible_creationflags(
            node, _collect_assigns(tree)
        )
    if isinstance(node, ast.Dict):
        return _dict_has_invisible_creationflags(node, _collect_assigns(tree))
    return False


def _dict_has_invisible_creationflags(
    node: ast.AST | None, assigns: dict[str, ast.AST]
) -> bool:
    """Dict littéral (ou variable pointant dessus) avec creationflags invisible."""

    if isinstance(node, ast.Dict):
        for key, value in zip(node.keys, node.values):
            if (
                isinstance(key, ast.Constant)
                and key.value == "creationflags"
                and _is_invisible_value(value, assigns)
            ):
                return True
        return False
    if isinstance(node, ast.Name):
        return _dict_has_invisible_creationflags(assigns.get(node.id), assigns)
    return False


def _call_is_invisible(
    node: ast.Call,
    assigns: dict[str, ast.AST],
    tree: ast.AST | None = None,
) -> bool:
    """Un appel subprocess/asyncio est invisible s'il est sûr par valeur."""

    keywords = {kw.arg: kw.value for kw in node.keywords if kw.arg}
    has_star_kwargs = any(kw.arg is None for kw in node.keywords)

    # shell=True : toujours visible/interdit, même avec un flag.
    shell = keywords.get("shell")
    if shell is not None and isinstance(shell, ast.Constant) and shell.value is True:
        return False

    # creationflags explicite en kwarg.
    flags = keywords.get("creationflags")
    if flags is not None:
        if _is_invisible_value(flags, assigns):
            return True
        if _is_visible_value(flags, assigns):
            return False
        # Valeur dynamique inconnue : on ne peut pas prouver l'invisibilité.
        return False

    # **kwargs : prouvé seulement si le dict du fichier porte le bit
    # (kwargs["creationflags"] = CREATE_NO_WINDOW, dict littéral, ou
    # kwargs = hidden_kwargs(...)). Un spread non prouvé reste offender.
    if has_star_kwargs:
        for kw in node.keywords:
            if kw.arg is None:
                if _dict_has_invisible_creationflags(kw.value, assigns):
                    return True
                if tree is not None and _spread_is_proven(kw.value, tree):
                    return True

    # start_new_session=True seul : sûr POSIX, insuffisant Windows -> on
    # exige le flag Windows. False explicite : offender.
    sns = keywords.get("start_new_session")
    if sns is not None:
        if isinstance(sns, ast.Constant) and sns.value is True:
            # POSIX-safe mais Windows-visible sans flag : pas suffisant ici,
            # sauf si un **kwargs invisible a été vu ci-dessus.
            return False
        if isinstance(sns, ast.Constant) and sns.value is False:
            return False
    return False


def test_no_visible_subprocess_in_runtime() -> None:
    offenders: list[str] = []
    for path in _runtime_files():
        tree = ast.parse(path.read_text(encoding="utf-8-sig", errors="replace"))
        assigns = _collect_assigns(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = _call_name(node)
            if name in HIDDEN_WRAPPERS:
                continue
            if name not in CALLS:
                continue
            if not _call_is_invisible(node, assigns, tree):
                offenders.append(f"{path.relative_to(ROOT)}:{node.lineno} ({name})")
    assert not offenders, (
        "Sous-processus sans CREATE_NO_WINDOW (valeur vérifiée) : "
        + ", ".join(offenders)
    )


# ── détection des régressions historiques ──────────────────────────────


def _offenders_for_snippet(source: str) -> list[str]:
    tree = ast.parse(source)
    assigns = _collect_assigns(tree)
    bad: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _call_name(node) in CALLS:
            if not _call_is_invisible(node, assigns, tree):
                bad.append(f"{node.lineno}:{_call_name(node)}")
    return bad


def test_creationflags_zero_is_an_offender() -> None:
    assert _offenders_for_snippet(
        "import subprocess\nsubprocess.run(['docker', 'ps'], creationflags=0)\n"
    )


def test_getattr_fallback_zero_is_an_offender() -> None:
    assert _offenders_for_snippet(
        "import subprocess\n"
        "f = getattr(subprocess, 'CREATE_NO_WINDOW', 0)\n"
        "subprocess.run(['docker', 'ps'], creationflags=f)\n"
    )


def test_invisible_literal_flag_is_ok() -> None:
    assert not _offenders_for_snippet(
        "import subprocess\n"
        "subprocess.run(['docker', 'ps'], creationflags=0x08000000)\n"
    )


def test_conditional_flag_is_ok() -> None:
    assert not _offenders_for_snippet(
        "import os, subprocess\n"
        "f = 0x08000000 if os.name == 'nt' else 0\n"
        "subprocess.run(['docker', 'ps'], creationflags=f)\n"
    )


def test_wrapper_call_is_ok() -> None:
    assert not _offenders_for_snippet(
        "from core.process import run_hidden\nrun_hidden(['docker', 'ps'])\n"
    )


def test_missing_flag_is_an_offender() -> None:
    assert _offenders_for_snippet("import subprocess\nsubprocess.run(['docker', 'ps'])\n")


def test_shell_true_is_an_offender() -> None:
    assert _offenders_for_snippet(
        "import subprocess\n"
        "subprocess.run('docker ps', shell=True, creationflags=0x08000000)\n"
    )


def test_unproven_kwargs_spread_is_an_offender() -> None:
    assert _offenders_for_snippet(
        "import subprocess\nkwargs = {}\nsubprocess.Popen(['x'], **kwargs)\n"
    )


def test_kwargs_dict_with_bit_is_ok() -> None:
    assert not _offenders_for_snippet(
        "import subprocess\n"
        "kwargs = {'creationflags': 0x08000000}\n"
        "subprocess.Popen(['x'], **kwargs)\n"
    )


def test_kwargs_subscript_bit_is_ok() -> None:
    assert not _offenders_for_snippet(
        "import subprocess\n"
        "kwargs = {}\nkwargs['creationflags'] = subprocess.CREATE_NO_WINDOW\n"
        "subprocess.Popen(['x'], **kwargs)\n"
    )


def test_start_new_session_false_is_an_offender() -> None:
    assert _offenders_for_snippet(
        "import subprocess\nsubprocess.Popen(['x'], start_new_session=False)\n"
    )
