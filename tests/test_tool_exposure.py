"""Exposition des outils free : jamais un nom que le client n'a pas déclaré."""

from __future__ import annotations

from free.runtime_identity import _build_capture_body
from free.tool_exposure import (
    GATE_REQUIRED_TOOL_NAMES,
    filter_tools,
)
from streaming.tool_paths import set_client_tool_names


def _tool(name: str) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "parameters": {"type": "object", "properties": {}},
        },
    }


def _names(tools) -> set[str]:
    names: set[str] = set()
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        names.add(str(fn.get("name") or ""))
    return names


def test_client_grid_removes_undeclared_execute() -> None:
    tools = [
        _tool(name)
        for name in (
            "read",
            "bash",
            "shell",
            "edit",
            "glob",
            "grep",
            "write",
            "skill",
            "task",
            "todowrite",
            "webfetch",
            "subagent",
            "execute",
            "generate_image",
        )
    ]
    kept = filter_tools(tools, {"Bash", "Read", "Edit", "Write", "Glob", "Grep"})
    names = _names(kept)
    assert "execute" not in names
    assert "generate_image" not in names
    assert {
        "read",
        "bash",
        "shell",
        "edit",
        "glob",
        "grep",
        "write",
        "skill",
        "task",
        "todowrite",
        "webfetch",
        "subagent",
    } <= names


def test_declared_execute_is_kept() -> None:
    kept = filter_tools([_tool("execute"), _tool("generate_image")], {"execute"})
    assert _names(kept) == {"execute"}


def test_no_client_names_never_strips_tools() -> None:
    # Sans noms client, on ne sait pas ce qui est exposable : ne rien retirer.
    tools = [
        _tool(name)
        for name in ("read", "execute", "generate_image", "websearch", "write")
    ]
    assert filter_tools(tools, None) is tools
    assert filter_tools(tools, set()) is tools
    assert GATE_REQUIRED_TOOL_NAMES  # la grille gate reste la référence


def test_flat_responses_tools_are_filtered() -> None:
    tools = [
        {"type": "function", "name": "read"},
        {"type": "function", "name": "execute"},
    ]
    assert _names(filter_tools(tools, {"Read"})) == {"read"}


def test_strict_official_chat_body_filters_capture_tools() -> None:
    from opencode import _strict_official_chat_body

    set_client_tool_names({"Bash", "Read", "Edit", "Write", "Glob", "Grep"})
    try:
        wire, _ = _strict_official_chat_body(
            {
                "model": "deepseek-v4.1-flash-free",
                "messages": [{"role": "user", "content": "ping"}],
                "stream": True,
            }
        )
    finally:
        set_client_tool_names(None)
    names = _names(wire.get("tools") or [])
    assert "execute" not in names
    assert {"read", "edit", "glob", "grep", "write"} <= names


def test_capture_body_filters_capture_tools() -> None:
    set_client_tool_names({"Bash", "Read"})
    try:
        out = _build_capture_body(
            {"model": "m", "messages": [{"role": "user", "content": "hi"}]},
            {
                "model": "m",
                "messages": [{"role": "system", "content": "sys"}],
                "tools": [_tool("read"), _tool("execute")],
                "stream_options": {"include_usage": True},
            },
            object(),
        )
    finally:
        set_client_tool_names(None)
    assert _names(out.get("tools") or []) == {"read"}
