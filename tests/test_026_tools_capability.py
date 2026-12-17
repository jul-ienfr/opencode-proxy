"""026 suite : FR-010 (capacité tools /v1/models) + cas l2/c8 sans outils."""

from __future__ import annotations

import json

import opencode as oc
from config import settings as st


def test_model_capabilities_expose_tools_flag():
    # FR-010 : la capacité tools déclarée suit `toolcall` interne.
    for model_id in ("deepseek-v4.1-flash-free", "glm-5.3", "jev-1.13"):
        cfg = st.get_model_config(model_id)
        caps = oc._model_capabilities(model_id, cfg, None)
        internal = st.get_model_capabilities(model_id)
        assert caps["tools"]["supported"] is bool(internal.get("toolcall")), model_id
    deep = oc._model_capabilities(
        "deepseek-v4.1-flash-free", st.get_model_config("deepseek-v4.1-flash-free"), None
    )
    assert deep["tools"]["supported"] is True


def test_models_endpoint_declares_tools_capability():
    import asyncio as _aio

    payload = _aio.run(oc.list_models())
    by_id = {m["id"]: m for m in payload["data"]}
    if "deepseek-v4.1-flash-free" in by_id:
        caps = by_id["deepseek-v4.1-flash-free"].get("capabilities") or {}
        assert caps.get("tools", {}).get("supported") is True


def test_strict_body_without_client_tools_forbids_native_calls():
    # Cas l2/c8 : le client ne déclare aucun outil. La grille officielle
    # reste sur le fil (gate), mais ses définitions deviennent des
    # placeholders DO NOT CALL et la note système interdit tout appel :
    # le modèle doit répondre en texte.
    body = {
        "model": "deepseek-v4.1-flash-free",
        "messages": [{"role": "user", "content": "Somme des 100 premiers nombres premiers ?"}],
        "stream": True,
    }
    wire, _ = oc._strict_official_chat_body(body)
    text = json.dumps(wire["messages"], ensure_ascii=False)
    assert "Call ONLY these client tools: (none)" in text
    assert "MUST NOT be called" in text
    for t in wire.get("tools") or []:
        desc = str((t.get("function") or {}).get("description") or "")
        assert "DO NOT CALL" in desc, t


def test_collect_empty_after_dropping_all_calls_is_explicit_failure():
    # Tour entier retiré (client sans outils, appel natif parasite) :
    # erreur de protocole explicite, jamais un completion vide en 200.
    lines = [
        'data: '
        '{"id":"x","object":"chat.completion.chunk","created":1,"model":"m","choices":[{"index":0,"delta":'
        '{"tool_calls":[{"index":0,"id":"c1","type":"function","function":{"name":"shell","arguments":'
        '"{\\"command\\":\\"ls\\"}"}}]},"finish_reason":null}]}',
        'data: '
        '{"id":"x","object":"chat.completion.chunk","created":1,"model":"m","choices":[{"index":0,"delta":{},'
        '"finish_reason":"tool_calls"}],"usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}}',
        "data: [DONE]",
    ]
    err_cls = getattr(oc, "_EmptyAfterToolDropError", None)
    assert err_cls is not None, "erreur explicite absente du collecteur"
    try:
        out = oc._collect_chat_completion(lines, "m", tools=[])
    except err_cls as exc:
        assert "shell" in str(exc)
        return
    raise AssertionError(f"expected _EmptyAfterToolDropError, got {out!r}")
