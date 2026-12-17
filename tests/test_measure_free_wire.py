"""Outils de mesure T022 (FR-017) : détection de contenu Chat/Responses et verdicts.

Aucun appel réseau : on vérifie le parseur SSE/JSON des deux protocoles et la
table de preuve produite par la campagne.
"""

from __future__ import annotations

import json

import opencode as oc
from scripts import measure_free_levers_campaign as campaign
from scripts import measure_free_wire as wire


def _sse(*events: dict) -> str:
    return "\n\n".join(f"data: {json.dumps(event)}" for event in events)


def test_chat_content_sse_delta():
    text = _sse(
        {"object": "chat.completion.chunk", "choices": [{"delta": {"role": "assistant"}}]},
        {"object": "chat.completion.chunk", "choices": [{"delta": {"content": "ok"}}]},
    )
    assert wire._chat_has_content(text) is True


def test_chat_content_json_message():
    text = json.dumps({"choices": [{"message": {"role": "assistant", "content": "ok"}}]})
    assert wire._chat_has_content(text) is True


def test_chat_sans_contenu_ou_erreur():
    assert wire._chat_has_content(_sse({"choices": [{"delta": {"content": ""}}]})) is False
    assert wire._chat_has_content('{"type":"error","error":{"type":"FreeUsageLimitError"}}') is False


def test_responses_content_delta():
    text = _sse(
        {"type": "response.created", "response": {"id": "resp_1", "output": []}},
        {"type": "response.output_text.delta", "delta": "ok"},
    )
    assert wire._responses_has_content(text) is True


def test_responses_content_completed_output():
    text = _sse(
        {
            "type": "response.completed",
            "response": {
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": "ok"}],
                    }
                ]
            },
        }
    )
    assert wire._responses_has_content(text) is True


def test_responses_incomplete_reasoning_seul_sans_contenu():
    """16 tokens partaient tous en reasoning : 200 mais aucun texte visible."""
    text = _sse(
        {
            "type": "response.incomplete",
            "response": {
                "status": "incomplete",
                "output": [{"type": "reasoning", "content": []}],
            },
        }
    )
    assert wire._responses_has_content(text) is False


def test_request_body_responses_porte_effort_et_budget():
    body = wire._request_body("responses", "muse-ember-1.1-free")
    assert body["input"][0]["role"] == "user"
    assert body["max_output_tokens"] == 2048
    assert body["reasoning"] == {"effort": "minimal"}
    chat = wire._request_body("chat", "deepseek-v4.1-flash-free")
    assert chat["messages"][0]["role"] == "user"
    assert chat["stream"] is True


def test_tls_variation_inerte_puis_active(monkeypatch):
    monkeypatch.setattr(oc, "_OPENCODE_TLS_IMPERSONATE", "")
    monkeypatch.delenv("OPENCODE_FREE_TLS_DIVERSITY", raising=False)
    assert wire._tls_variation("2.4.1", "2a09:bac5:32d3:1519::21a:10") == {}
    monkeypatch.setenv("OPENCODE_FREE_TLS_DIVERSITY", "1")
    variation = wire._tls_variation("2.4.1", "2a09:bac5:32d3:1519::21a:10")
    assert set(variation) >= {"tls_cert_compression", "tls_record_size_limit"}
    assert variation == wire._tls_variation("2.4.1", "2a09:bac5:32d3:1519::21a:10")


def _row(state: str, identity: int, tls: int, label: str, ip: str, version: str, chat_ok: bool, resp_ok: bool):
    return {
        "state": state,
        "identity": identity,
        "tls": tls,
        "egress": {"label": label, "ip": ip},
        "result": {
            "version": version,
            "ok": chat_ok and resp_ok,
            "protocols": [
                {"protocol": "chat", "status": 200 if chat_ok else 429, "content": chat_ok, "ok": chat_ok},
                {"protocol": "responses", "status": 200 if resp_ok else 429, "content": resp_ok, "ok": resp_ok},
            ],
        },
    }


def test_verdict_et_tableau_de_preuve():
    rows = [
        _row("baseline", 0, 0, "WARP 4 IPv6", "2a09:bac5:32d1:28b4::40e:24", "2.4.1", True, True),
        _row("identite", 1, 0, "WARP 11 IPv6", "2a09:bac5:32d1:28a0::40c:5", "2.3.0", True, True),
        _row("tls", 0, 1, "WARP 8 IPv6", "2a09:bac5:32d3:1519::21a:10", "2.4.1", True, False),
    ]
    assert [campaign._verdict(row) for row in rows] == ["VALIDÉ", "VALIDÉ", "ÉCHEC"]
    table = campaign._markdown({"states": []}, rows)
    assert "| État (identité/TLS) | Egress | IP de sortie | Version | Chat | Responses | Verdict |" in table
    assert (
        "| identite (1/0) | WARP 11 IPv6 | `2a09:bac5:32d1:28a0::40c:5` | 2.3.0 | 200 contenu | 200 contenu | "
        "VALIDÉ "
        "|"
    ) in table
    assert (
        "| tls (0/1) | WARP 8 IPv6 | `2a09:bac5:32d3:1519::21a:10` | 2.4.1 | 200 contenu | 429 vide | ÉCHEC |" in table
    )
