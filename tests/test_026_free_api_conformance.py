"""026 — proxy 4000 : jambe free conforme a l'API (CLI, notices, outils).

Verrous des invariants INV-1 a INV-8 de la spec 026 :
- le CLI officiel est reactive par demande operateur (2026-12-15), borne
  aux requetes sans outils (fast path + contournement 429) ;
- notices de depreciation limitees au modele exact demande/resolu ;
- outils client transmis sur le fil free (grille officielle + extras) ;
- en-tetes de tier et usage fideles sur le chemin direct.
"""

from __future__ import annotations

import inspect
import json

import opencode as oc

# ── INV-1 / T004 : le CLI officiel ne sert plus aucune requete API ──────


def _handler_sources() -> str:
    parts = []
    for name, fn in inspect.getmembers(oc, inspect.isfunction):
        if name.startswith("_"):
            continue
        try:
            parts.append(inspect.getsource(fn))
        except (TypeError, OSError):
            continue
    return "\n".join(parts)


def test_api_handlers_call_official_cli_only_without_tools():
    # Demande operateur 2026-12-15 : « Official CLI doit être activé ».
    # Le fast path reste borne aux requetes sans outils (le CLI ne transporte
    # que le dernier message texte) ; une requete agentique suit le chemin
    # HTTP free complet pour garder de vrais tool_calls.
    assert hasattr(oc, "_official_cli_free_attempt")
    assert hasattr(oc, "_official_cli_fast_path_applies")
    body_no_tools = {"model": "x", "messages": [{"role": "user", "content": "hi"}]}
    assert (
        oc._official_cli_fast_path_applies("deepseek-v4.1-flash-free", "deepseek-v4.1-flash-free", body_no_tools)
        is True
    )
    body_with_tools = {**body_no_tools, "tools": [{"type": "function", "function": {"name": "shell"}}]}
    assert (
        oc._official_cli_fast_path_applies("deepseek-v4.1-flash-free", "deepseek-v4.1-flash-free", body_with_tools)
        is False
    )
    assert oc._official_cli_fast_path_applies("deepseek-v4.1-flash", "deepseek-v4.1-flash-free", body_no_tools) is False
    from free.ip_registry.adapters.cli_probe import CliStationProbe  # noqa: F401
    from free.official_cli import run as cli_run  # noqa: F401 (sonde interne)


def test_config_official_cli_enabled():
    from pathlib import Path

    import yaml

    cfg = yaml.safe_load((Path(oc.__file__).resolve().parent / "config.yaml").open(encoding="utf-8"))
    assert (cfg.get("free") or {}).get("official_cli") is True


# ── INV-3 / T006 : notices filtrees par modele exact ────────────────────


def test_notice_for_filters_by_model():
    from config import live_models as lm

    lm.reset_state()
    lm.record_deprecation_notices({"old": [{"client_ip": "1.2.3.4", "account_alias": ""}]})
    assert lm.notice_for("1.2.3.4", model="old")["model"] == "old"
    assert lm.notice_for("1.2.3.4", model="new") is None
    assert lm.notice_for("1.2.3.4", model="") is None
    assert lm.notice_for("1.2.3.4")["model"] == "old"  # compat sans modele
    lm.reset_state()


def test_models_endpoint_has_no_client_notice_field(monkeypatch):
    import asyncio as _aio

    payload = _aio.run(oc.list_models())
    assert "notice" not in payload


# ── INV-4 / T008 : outils client transmis sur le fil free ───────────────


def _weather_tool():
    return {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Meteo d'une ville.",
            "parameters": {
                "type": "object",
                "properties": {"q": {"type": "string"}},
                "required": ["q"],
            },
        },
    }


def _wire_names(wire) -> list[str]:
    out = []
    for t in wire.get("tools") or []:
        fn = t.get("function") if isinstance(t, dict) else None
        out.append(str((fn or {}).get("name") or t.get("name") or ""))
    return out


def _chat_body():
    return {
        "model": "deepseek-v4.1-flash-free",
        "messages": [
            {"role": "system", "content": "CLIENT-SYSTEM-MARKER"},
            {"role": "user", "content": "quelle meteo ?"},
        ],
        "tools": [_weather_tool()],
        "tool_choice": {"type": "function", "function": {"name": "get_weather"}},
        "stream": True,
    }


def test_strict_body_transmits_client_tools():
    payload = oc._official_free_payload()
    official_names = [t["function"]["name"] for t in payload["tools"]]
    wire, _ = oc._strict_official_chat_body(_chat_body())
    names = _wire_names(wire)
    assert "get_weather" in names
    assert names[: len(official_names)] == official_names
    # Le schema client est transmis tel quel (pas un placeholder).
    weather = next(t for t in wire["tools"] if t["function"]["name"] == "get_weather")
    assert weather["function"]["parameters"]["required"] == ["q"]
    text = json.dumps(wire["messages"], ensure_ascii=False)
    assert "CLIENT-SYSTEM-MARKER" in text
    assert wire.get("tool_choice") == {"type": "function", "function": {"name": "get_weather"}}


def test_strict_body_without_client_tools_keeps_official_grid():
    body = {
        "model": "deepseek-v4.1-flash-free",
        "messages": [{"role": "user", "content": "Dis OK"}],
        "stream": True,
    }
    wire, _ = oc._strict_official_chat_body(body)
    payload = oc._official_free_payload()
    assert _wire_names(wire) == [t["function"]["name"] for t in payload["tools"]]
    assert "tool_choice" not in wire


def test_client_tool_named_like_official_keeps_client_schema():
    tool = {
        "type": "function",
        "function": {
            "name": "read",
            "description": "CLIENT READ SCHEMA",
            "parameters": {"type": "object", "properties": {"file_path": {"type": "string"}}},
        },
    }
    body = {
        "model": "deepseek-v4.1-flash-free",
        "messages": [{"role": "user", "content": "lis x"}],
        "tools": [tool],
        "tool_choice": "auto",
        "stream": True,
    }
    wire, _ = oc._strict_official_chat_body(body)
    read_def = next(t for t in wire["tools"] if t["function"]["name"] == "read")
    assert read_def["function"].get("description") == "CLIENT READ SCHEMA"


def test_client_named_shell_not_called_when_client_has_shell_tool():
    # INF-5 : si le client declare `shell`, un appel amont `shell` durable
    # doit etre supporte (pas de texte substitut).
    from app.protocol.tool_aliases import build_tool_alias_map, tool_call_supported

    body = {
        "model": "deepseek-v4.1-flash-free",
        "messages": [{"role": "user", "content": "ls"}],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "shell",
                    "description": "run",
                    "parameters": {"type": "object", "properties": {"command": {"type": "string"}}},
                },
            }
        ],
        "stream": True,
    }
    wire, _ = oc._strict_official_chat_body(body)
    assert "shell" in _wire_names(wire)
    aliases = build_tool_alias_map(body["tools"])
    assert tool_call_supported("shell", aliases) is True


# ── INF-5 / T008 suite : jamais le texte substitut sur la jambe free ────


def test_collect_never_uses_dropped_text_substitute():
    lines = [
        'data: '
        '{"id":"x","object":"chat.completion.chunk","created":1,"model":"m","choices":[{"index":0,"delta":'
        '{"tool_calls":[{"index":0,"id":"c1","type":"function","function":{"name":"shell","arguments":'
        '"{\\"command\\":\\"ls\\"}"}}]},"finish_reason":null}]}',
        'data: '
        '{"id":"x","object":"chat.completion.chunk","created":1,"model":"m","choices":[{"index":0,"delta":{"content":'
        '"Voici '
        'la '
        'reponse."},"finish_reason":"tool_calls"}],"usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}}',
        "data: [DONE]",
    ]
    out = oc._collect_chat_completion(lines, "m", tools=[_weather_tool()])
    assert out is not None
    content = (out["choices"][0]["message"].get("content") or "")
    assert "tried to call" not in content
    assert "was skipped" not in content
    assert out["choices"][0]["finish_reason"] == "stop"


# ── INV-7 / INV-8 (T011) : en-tetes de tier et usage sur le chemin direct ─


def test_tier_headers_present_when_context_set():
    tok1 = oc._current_actual_tier.set("free")
    tok2 = oc._current_actual_model.set("deepseek-v4.1-flash-free")
    tok3 = oc._current_requested_model.set("deepseek-v4.1-flash-free")
    try:
        headers = dict(oc._tier_headers())
    finally:
        oc._current_actual_tier.reset(tok1)
        oc._current_actual_model.reset(tok2)
        oc._current_requested_model.reset(tok3)
    assert headers.get("x-opencode-proxy-tier") == "free"
    assert headers.get("x-opencode-proxy-model") == "deepseek-v4.1-flash-free"
    assert headers.get("x-opencode-proxy-requested-model") == "deepseek-v4.1-flash-free"


def test_collect_propagates_upstream_usage():
    lines = [
        'data: '
        '{"id":"x","object":"chat.completion.chunk","created":1,"model":"m","choices":[{"index":0,"delta":{"content":'
        '"OK"},"finish_reason":"stop"}],"usage":{"prompt_tokens":11,"completion_tokens":7,"total_tokens":18}}',
        "data: [DONE]",
    ]
    out = oc._collect_chat_completion(lines, "m")
    assert out["usage"] == {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}
