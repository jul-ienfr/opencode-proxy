"""Verrouille la copie exacte du client officiel (gate gratuit durci).

Contexte mesuré le 2026-11-01 sur les clients 1.18.31 / 1.19.0 / 1.19.3 /
1.19.5 : le gate gratuit exige la signature COMPLÈTE du client (11 tools,
`websearch` inclus, + prompt système). Un corps réduit est refusé 403
(``FreeTierError``) ou 429.

Ces tests empêchent une future « optimisation » de re-minimiser le payload
et de re-casser silencieusement toute la jambe free.
"""

import json

import opencode as oc


def _masked_official_system():
    """Prompt officiel tel qu'il part réellement : masqué (sans IP d'egress).

    [2026-12-12] Le gabarit est une capture de machine (chemin hôte + date
    figée) : le proxy le masque par IP avant l'envoi. On compare donc à la
    version masquée, pas à la capture brute.
    """
    from free.official_prompt_masking import sanitize_system_prompt

    system = oc._official_free_payload()["system"]
    return {**system, "content": sanitize_system_prompt(system["content"], "")}

# official OpenCode 2.4.1 capture (free/captures/2.4.1.json)
OFFICIAL_TOOL_NAMES = [
    "edit",
    "generate_image",
    "generate_video",
    "glob",
    "grep",
    "question",
    "read",
    "shell",
    "skill",
    "subagent",
    "webfetch",
    "websearch",
    "write",
    "execute",
]

SYSTEM_MARKER = "You are an AI agent running in OpenCode"


def test_le_fichier_de_capture_est_complet():
    """Le payload figé porte bien les 10 tools et le prompt système."""
    payload = oc._official_free_payload()
    names = [t["function"]["name"] for t in payload["tools"]]
    assert names == OFFICIAL_TOOL_NAMES
    assert payload["names"] == set(OFFICIAL_TOOL_NAMES)
    assert payload["system"]["role"] == "system"
    assert SYSTEM_MARKER in payload["system"]["content"]
    assert len(payload["system"]["content"]) > 20000


def test_un_corps_minimal_recoit_la_copie_integrale():
    """Un client générique (4 mots) doit partir avec la signature officielle."""
    body = {"model": "m", "messages": [{"role": "user", "content": "Dis OK"}]}
    wire, forced = oc._free_wire_body(body, force_stream=True)

    assert forced is True
    assert wire["stream"] is True
    # Client sans AUCUN outil : grille officielle 2.2.5 pour le gate.
    # 2.2.5 no longer sends tool_choice; the gate accepts the official grid.
    # `tool_choice`
    # reste `auto` (le gate refuse `none`) ; la note « no client tools »
    # interdit au modèle d'appeler les placeholders.
    assert "tool_choice" not in wire
    assert "No client tools" not in wire["messages"][0]["content"]
    assert [t["function"]["name"] for t in wire["tools"]] == OFFICIAL_TOOL_NAMES
    assert wire["messages"][0]["role"] == "system"
    assert SYSTEM_MARKER in wire["messages"][0]["content"]
    # Les messages du client sont conservés après le prompt officiel.
    assert wire["messages"][-1] == {"role": "user", "content": "Dis OK"}
    # L'entrée n'est jamais mutée (retries/hedges réutilisent le dict).
    assert "tools" not in body and "stream" not in body


def test_un_corps_deja_conforme_traverse_sans_etre_modifie():
    """[026/US3] Le vrai client traverse ; `tool_choice` client est conserve."""
    payload = oc._official_free_payload()
    body = {
        "model": "m",
        "max_tokens": 32,
        "messages": [dict(payload["system"]), {"role": "user", "content": "hi"}],
        "tools": payload["tools"],
        "tool_choice": "auto",
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    wire, forced = oc._free_wire_body(body, force_stream=True)

    assert forced is False
    # [026/US3] `tool_choice: "auto"` du client est préservé (seul `none` est retiré).
    assert list(wire) == [
        "model",
        "messages",
        "tools",
        "stream",
        "stream_options",
        "max_completion_tokens",
        "tool_choice",
    ]
    # [026/US3] Même déjà conforme, le system officiel reçoit la note d'outils
    # client et le system client (copie de la capture) suit en second, borné.
    assert wire["messages"][0]["content"].startswith(_masked_official_system()["content"][:2000])
    assert "Call ONLY these client tools:" in wire["messages"][0]["content"]
    assert wire["messages"][-1] == {"role": "user", "content": "hi"}
    assert wire.get("tool_choice") == "auto"
    assert "max_tokens" not in wire


def test_les_outils_du_client_sont_remplaces_par_la_grille_officielle():
    """[026/US3] Grille officielle en tête, puis l'extra client `get_weather` transmis."""
    mine = {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Météo d'une ville.",
            "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
        },
    }
    body = {
        "model": "m",
        "messages": [{"role": "user", "content": "météo ?"}],
        "tools": [mine],
    }
    wire, _ = oc._free_wire_body(body, force_stream=True)
    names = [t["function"]["name"] for t in wire["tools"]]
    assert names[: len(OFFICIAL_TOOL_NAMES)] == OFFICIAL_TOOL_NAMES
    assert names[-1] == "get_weather"
    assert "tool_choice" not in wire


def test_le_read_du_client_est_remplace_par_le_schema_officiel():
    """[026/US3] Nom déjà officiel : le schéma client exact est conservé à la place grille."""
    mine = {
        "type": "function",
        "function": {"name": "read", "description": "x", "parameters": {"type": "object"}},
    }
    body = {"model": "m", "messages": [], "tools": [mine]}
    wire, _ = oc._free_wire_body(body, force_stream=True)
    names = [t["function"]["name"] for t in wire["tools"]]
    assert names == OFFICIAL_TOOL_NAMES
    read_index = OFFICIAL_TOOL_NAMES.index("read")
    assert wire["tools"][read_index] == mine


V2_SYSTEM = (
    "You are an AI agent running in OpenCode, a coding agent harness. Help the user.\n\n"
    "<env>\n  Working directory: /workspace\n</env>"
)
V2_TOOLS = OFFICIAL_TOOL_NAMES


def _tool(name):
    return {
        "type": "function",
        "function": {"name": name, "description": "d", "parameters": {"type": "object"}},
    }


def test_corps_officiel_v2_recoit_la_copie_241():
    """Même un client 2.x est normalisé sur la capture 2.4.1 active."""
    body = {
        "model": "m",
        "messages": [
            {"role": "system", "content": V2_SYSTEM},
            {"role": "user", "content": "salut"},
        ],
        "tools": [_tool(n) for n in V2_TOOLS],
        "stream": True,
        "stream_options": {"include_usage": True},
        "max_completion_tokens": 32,
    }
    wire, forced = oc._free_wire_body(body, force_stream=True)
    assert forced is False
    # [026/US3] Le system V2 du client est conservé en second (borné) sous le system officiel ;
    # son `<env>` est enrichi par le harnais avant envoi (jamais remplacé purement et simplement).
    assert wire["messages"][0]["content"].startswith(_masked_official_system()["content"][:2000])
    assert wire["messages"][1]["role"] == "system"
    assert "Help the user." in wire["messages"][1]["content"]
    assert "</env>" in wire["messages"][1]["content"]
    assert wire["messages"][-1] == {"role": "user", "content": "salut"}
    assert [t["function"]["name"] for t in wire["tools"]] == V2_TOOLS


def test_systeme_v2_sans_read_recoit_les_outils_officiels():
    # [026/US3] L'outil client `edit` garde son schema ; le system officiel
    # reste en tete (le client v2 system est conserve dessous, borne).
    mine = _tool("edit")
    body = {
        "model": "m",
        "messages": [{"role": "system", "content": V2_SYSTEM}, {"role": "user", "content": "salut"}],
        "tools": [mine],
        "stream": True,
    }
    wire, _ = oc._free_wire_body(body, force_stream=True)
    names = [t["function"]["name"] for t in wire["tools"]]
    assert names == OFFICIAL_TOOL_NAMES
    # [026/US3] `edit` est déjà officiel : son schéma client exact occupe la place grille.
    assert wire["tools"][OFFICIAL_TOOL_NAMES.index("edit")] == _tool("edit")
    assert wire["messages"][0]["content"].startswith(_masked_official_system()["content"][:2000])


def test_systeme_custom_est_remplace_par_le_prompt_officiel():
    """[026/US3] Prompt officiel en tête ; system client conservé en second."""
    body = {
        "model": "m",
        "messages": [{"role": "system", "content": "Tu es bref."}, {"role": "user", "content": "salut"}],
        "tools": [_tool("read")],
        "stream": True,
    }
    wire, _ = oc._free_wire_body(body, force_stream=True)
    assert wire["messages"][0]["content"].startswith(_masked_official_system()["content"][:2000])
    assert SYSTEM_MARKER in wire["messages"][0]["content"]
    assert wire["messages"][1] == {"role": "system", "content": "Tu es bref."}
    assert wire["messages"][-1] == {"role": "user", "content": "salut"}
    read_index = OFFICIAL_TOOL_NAMES.index("read")
    assert wire["tools"][read_index] == _tool("read")


def test_l_ordre_des_cles_reste_celui_du_client():
    """Ordre officiel 2.2.5 : model, messages, tools, stream, stream_options,
    max_completion_tokens."""
    body = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
    wire, _ = oc._free_wire_body(body, force_stream=True)
    allowed = (
        "model",
        "messages",
        "tools",
        "stream",
        "stream_options",
        "max_completion_tokens",
    )
    cles = [k for k in wire if k in allowed]
    assert cles == list(allowed)


def test_le_payload_est_serialisable_et_stable():
    """Deux appels donnent exactement les mêmes octets (pas de dérive)."""
    body = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
    a, _ = oc._free_wire_body(body, force_stream=True)
    b, _ = oc._free_wire_body(body, force_stream=True)
    assert oc._serialize_json_body(a) == oc._serialize_json_body(b)
    # Le payload figé n'est pas modifié par les passages successifs.
    assert json.loads(json.dumps(oc._official_free_payload()["tools"])) == oc._official_free_payload()["tools"]


def test_le_collecteur_non_stream_recompose_les_tool_calls():
    """La jambe free force stream:true ; un client non-stream doit quand même
    recevoir ses appels d'outils (avant le 2026-10-25 ils étaient jetés)."""
    lines = [
        'data: {"choices":[{"delta":{"role":"assistant"}}]}',
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1",'
        '"type":"function","function":{"name":"get_weather","arguments":"{\\"city\\":"}}]}}]}',
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
        '"function":{"arguments":"\\"Paris\\"}"}}]},"finish_reason":"tool_calls"}]}',
        "data: [DONE]",
    ]
    out = oc._collect_chat_completion(lines, "m")
    assert out is not None
    choice = out["choices"][0]
    msg = choice["message"]
    assert msg["content"] is None
    assert choice["finish_reason"] == "tool_calls"
    call = msg["tool_calls"][0]
    assert call["id"] == "call_1"
    assert call["type"] == "function"
    assert call["function"]["name"] == "get_weather"
    assert json.loads(call["function"]["arguments"]) == {"city": "Paris"}


def test_le_collecteur_non_stream_ne_casse_pas_une_reponse_texte():
    lines = [
        'data: {"choices":[{"delta":{"content":"Bon"}}]}',
        'data: {"choices":[{"delta":{"content":"jour"},"finish_reason":"stop"}]}',
        "data: [DONE]",
    ]
    out = oc._collect_chat_completion(lines, "m")
    msg = out["choices"][0]["message"]
    assert msg["content"] == "Bonjour"
    assert "tool_calls" not in msg
    assert out["choices"][0]["finish_reason"] == "stop"


def test_le_collecteur_non_stream_conserve_le_raisonnement():
    """Mesuré : mimo et deepseek envoient delta.reasoning_content.

    Sans ce champ, un client non-stream ne reçoit que la réponse finale — et
    l'amont exige que le raisonnement lui soit renvoyé au tour suivant.
    """
    lines = [
        'data: {"choices":[{"delta":{"role":"assistant","reasoning_content":"17*23 = "}}]}',
        'data: {"choices":[{"delta":{"reasoning_content":"391.","content":"391"}}]}',
        'data: {"choices":[{"delta":{"content":" !"},"finish_reason":"stop"}]}',
        "data: [DONE]",
    ]
    out = oc._collect_chat_completion(lines, "m")
    msg = out["choices"][0]["message"]
    assert msg["content"] == "391 !"
    assert msg["reasoning_content"] == "17*23 = 391."


def test_le_collecteur_accepte_le_dialecte_reasoning():
    """mimo/nemotron émettent `reasoning` + `reasoning_details`, pas
    `reasoning_content`. Mesuré en direct sur l'amont le 2026-10-25."""
    lines = [
        'data: {"choices":[{"delta":{"reasoning":"je "}}]}',
        'data: {"choices":[{"delta":{"reasoning":"calcule"}}]}',
        'data: {"choices":[{"delta":{"reasoning_details":[{"type":"reasoning.text","text":" 17*23"}]}}]}',
        'data: {"choices":[{"delta":{"content":"391"},"finish_reason":"stop"}]}',
        "data: [DONE]",
    ]
    out = oc._collect_chat_completion(lines, "m")
    msg = out["choices"][0]["message"]
    assert msg["reasoning_content"] == "je calcule 17*23"
    assert msg["content"] == "391"
    # Parité OpenRouter : le détail est restitué aussi en non-stream.
    assert msg["reasoning_details"] == [{"type": "reasoning.text", "text": "je calcule 17*23"}]


def test_le_normaliseur_de_chunk_ajoute_l_alias_sans_ecraser():
    chunk = {"choices": [{"delta": {"reasoning": "abc", "reasoning_details": [{"text": "abc"}]}}]}
    assert oc._normalize_chat_reasoning_chunk(chunk) is True
    d = chunk["choices"][0]["delta"]
    assert d["reasoning_content"] == "abc"
    # Les champs d'origine restent intacts (clients OpenRouter).
    assert d["reasoning"] == "abc"
    assert d["reasoning_details"] == [{"text": "abc"}]

    # Déjà présent : jamais écrasé.
    chunk2 = {"choices": [{"delta": {"reasoning_content": "officiel", "reasoning": "autre"}}]}
    assert oc._normalize_chat_reasoning_chunk(chunk2) is False
    assert chunk2["choices"][0]["delta"]["reasoning_content"] == "officiel"


def test_le_normaliseur_ignore_les_chunks_sans_raisonnement():
    assert oc._normalize_chat_reasoning_chunk({"choices": [{"delta": {"content": "x"}}]}) is False
    assert oc._normalize_chat_reasoning_chunk({}) is False
