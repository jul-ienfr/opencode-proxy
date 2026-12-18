"""026/T010 : jamais le texte substitut « tried to call » sur aucun convertisseur.

INV-5 : un appel hors liste cliente est retiré et journalisé, sans note
texte. Le tour prend alors ``finish_reason=stop`` / ``stop_reason=end_turn``
sans contenu fabriqué (même convention que le collecteur chat, test_026).
"""

from __future__ import annotations

from app.protocol.tool_aliases import adapt_chat_completion, build_tool_alias_map

_TODOS_ARGS = '{"todos":[{"content":"Fix the build","status":"pending"}]}'


def _opencode_tools_no_todo():
    return [
        {
            "type": "function",
            "function": {
                "name": "read",
                "description": "read a file",
                "parameters": {"type": "object", "properties": {"file_path": {"type": "string"}}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "shell",
                "description": "run a command",
                "parameters": {"type": "object", "properties": {"command": {"type": "string"}}},
            },
        },
    ]


def _forbidden(resp) -> bool:
    # Le rendu todo (famille todo) reste autorisé : c'est l'info utile que
    # l'outil aurait affichée. Seule la note « tried to call … skipped » est
    # interdite (INV-5).
    text = str(resp)
    return "tried to call" in text or "was skipped" in text


def test_adapt_chat_completion_never_emits_substitute_text():
    payload = {
        "choices": [
            {
                "message": {
                    "content": None,
                    "tool_calls": [
                        {"id": "call_1", "function": {"name": "todowrite", "arguments": _TODOS_ARGS}}
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ]
    }
    changed = adapt_chat_completion(payload, build_tool_alias_map(_opencode_tools_no_todo()))
    assert changed is True
    msg = payload["choices"][0]["message"]
    assert "tool_calls" not in msg
    assert not _forbidden(msg.get("content") or "")
    assert payload["choices"][0]["finish_reason"] == "stop"


def test_adapt_responses_never_emits_substitute_text():
    # Nom hors vocabulaire connu : jamais retiré (absence non prouvable),
    # mais surtout aucun texte fabriqué n'est ajouté à côté.
    payload = {
        "output": [
            {
                "type": "function_call",
                "call_id": "call_1",
                "name": "get_weather",
                "arguments": '{"q":"Paris"}',
            }
        ]
    }
    adapt_chat_completion(payload, build_tool_alias_map(_opencode_tools_no_todo()))
    assert not _forbidden(payload)
    assert payload["output"][0]["name"] == "get_weather"


def test_openai_to_anthropic_never_emits_substitute_text():
    from app.protocol.mapping_anthropic import openai_to_anthropic

    resp = {
        "choices": [
            {
                "message": {
                    "content": None,
                    "tool_calls": [
                        {"id": "call_1", "function": {"name": "todowrite", "arguments": _TODOS_ARGS}}
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ]
    }
    out = openai_to_anthropic(resp, "m", tool_aliases=build_tool_alias_map(_opencode_tools_no_todo()))
    assert out["stop_reason"] == "end_turn"
    assert not _forbidden(out["content"])
    assert all(b.get("type") != "tool_use" for b in out["content"])


def test_chat_sse_to_anthropic_never_emits_substitute_text():
    from app.protocol.chat_sse_to_anthropic import ChatSseToAnthropicState

    conv = ChatSseToAnthropicState("m", tool_aliases=build_tool_alias_map(_opencode_tools_no_todo()))
    lines = [
        "data: "
        '{"id":"x","object":"chat.completion.chunk","created":1,"model":"m","choices":[{"index":0,"delta":'
        '{"tool_calls":[{"index":0,"id":"c1","type":"function","function":{"name":"todowrite","arguments":"'
        + _TODOS_ARGS.replace('"', '\\"')
        + '"}}]},"finish_reason":null}]}',
        'data: '
        '{"id":"x","object":"chat.completion.chunk","created":1,"model":"m","choices":[{"index":0,"delta":{},'
        '"finish_reason":"tool_calls"}],"usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}}',
        "data: [DONE]",
    ]
    import json as _json

    events = []
    for line in lines:
        if line.startswith("data: ") and not line.endswith("[DONE]"):
            events.extend(conv.feed_chunk(_json.loads(line[6:])))
    events.extend(conv.finalize_events())
    blob = "\n".join(events)
    assert "tried to call" not in blob
    assert conv.dropped_tool_names


def test_opencode_dropped_paths_have_no_substitute_text():
    import inspect

    import opencode as oc

    for fn_name in (
        "_collect_chat_completion",
    ):
        src = inspect.getsource(getattr(oc, fn_name))
        assert "dropped_tool_call_text" not in src, fn_name
    # Le helper ne peut plus produire la note interdite, quel que soit l'appelant.
    from app.protocol.tool_aliases import dropped_tool_call_text

    assert "tried to call" not in dropped_tool_call_text("shell", {"command": "ls"})
    assert "was skipped" not in dropped_tool_call_text("read", {})


def test_dropped_tool_call_is_logged(caplog):
    import logging

    payload = {
        "choices": [
            {
                "message": {
                    "content": None,
                    "tool_calls": [
                        {"id": "call_1", "function": {"name": "todowrite", "arguments": _TODOS_ARGS}}
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ]
    }
    with caplog.at_level(logging.WARNING, logger="app.protocol.tool_aliases"):
        adapt_chat_completion(payload, build_tool_alias_map(_opencode_tools_no_todo()))
    assert any("todowrite" in r.message for r in caplog.records)
