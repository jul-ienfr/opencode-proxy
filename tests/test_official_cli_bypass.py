"""CLI officiel reactive (demande operateur 2026-12-15).

L'ancien verdict 026/US1 (« le CLI ne sert plus aucune requete API ») est
remplace : le fast path (`_official_cli_free_attempt`) est de nouveau
present, mais borne aux requetes SANS outils — le CLI ne transporte que le
dernier message utilisateur en texte brut. Une requete agentique suit le
chemin HTTP free complet pour produire de vrais `tool_calls`.
"""

import opencode as oc
from free.official_cli import run as _cli_run  # noqa: F401


def test_official_cli_helpers_restored():
    assert hasattr(oc, "_official_cli_free_attempt")
    assert hasattr(oc, "_official_cli_fast_path_applies")


def test_official_cli_fast_path_bounded_to_no_tools():
    no_tools = {"model": "x", "messages": [{"role": "user", "content": "hi"}]}
    assert oc._official_cli_fast_path_applies(
        "deepseek-v4.1-flash-free", "deepseek-v4.1-flash-free", no_tools
    ) is True
    with_tools = {**no_tools, "tools": [{"type": "function", "function": {"name": "shell"}}]}
    assert oc._official_cli_fast_path_applies(
        "deepseek-v4.1-flash-free", "deepseek-v4.1-flash-free", with_tools
    ) is False
    assert oc._official_cli_fast_path_applies(
        "deepseek-v4.1-flash", "deepseek-v4.1-flash-free", no_tools
    ) is False
