"""Garde du fast path `official_cli` : jamais de CLI pour une requête agentique.

Le CLI officiel ne transporte que le dernier message utilisateur en texte brut.
Une requête qui déclare des outils doit donc suivre le chemin HTTP free complet
pour que le client reçoive de vrais `tool_calls`.
"""

import opencode as oc

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "Bash",
            "description": "Run a shell command",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
        },
    }
]


def test_muse_free_with_tools_skips_official_cli():
    body = {"model": "muse-ember-1.1-free", "tools": TOOLS}
    assert (
        oc._official_cli_fast_path_applies(
            "muse-ember-1.1-free", "muse-ember-1.1-free", body
        )
        is False
    )


def test_muse_free_without_tools_uses_official_cli():
    body = {"model": "muse-ember-1.1-free"}
    assert (
        oc._official_cli_fast_path_applies(
            "muse-ember-1.1-free", "muse-ember-1.1-free", body
        )
        is True
    )


def test_deepseek_free_with_tools_skips_official_cli():
    body = {"model": "deepseek-v4.1-flash-free", "tools": TOOLS}
    assert (
        oc._official_cli_fast_path_applies(
            "deepseek-v4.1-flash-free", "deepseek-v4.1-flash-free", body
        )
        is False
    )


def test_jev_target_never_uses_official_cli():
    body = {"model": "jev-1.13-free"}
    assert (
        oc._official_cli_fast_path_applies("jev-1.13-free", "jev-1.13-free", body)
        is False
    )


def test_model_without_free_suffix_skips_official_cli():
    body = {"model": "deepseek-v4.1-flash"}
    assert (
        oc._official_cli_fast_path_applies(
            "deepseek-v4.1-flash", "deepseek-v4.1-flash", body
        )
        is False
    )
