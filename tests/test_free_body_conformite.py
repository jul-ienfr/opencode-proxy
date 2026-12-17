"""Verrouille le CORPS envoye a la jambe free : sequence de cles du client.

MESURE : sur 243 requetes du client officiel 1.18.31, l'ordre des cles du
corps chat est identique dans 242 cas :
    model, max_completion_tokens, messages, tools, tool_choice, stream, stream_options
et ``tool_choice: "auto"`` est present 242/242 fois dès qu'il y a des tools.

Avant correctif, la jambe free produisait :
    model, stream, stream_options, max_completion_tokens, messages, tools
et n'emettait jamais tool_choice.
"""

import json
import sys

import pytest

sys.path.insert(0, ".")
import opencode as oc  # noqa: E402

# [026/US3] Ordre du corps strict : les 6 cles officielles puis, quand le
# client declare des outils, son `tool_choice` preserve (il n'est plus
# retire de la copie free). L'ordre RELATIF des 6 premieres reste verrouille.
CLIENT_KEY_ORDER = [
    "model",
    "messages",
    "tools",
    "stream",
    "stream_options",
    "max_completion_tokens",
]

_TOOL = {
    "type": "function",
    "function": {
        "name": "bash",
        "description": "d",
        "parameters": {"type": "object", "properties": {}},
    },
}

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


def _chat_tool(name):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": f"{name} tool",
            "parameters": {"type": "object", "properties": {}},
        },
    }


def _body(**over):
    base = {
        "model": "mimo-v2.5-free",
        "messages": [{"role": "user", "content": "bonjour"}],
        "tools": [_TOOL, {**_TOOL, "function": {**_TOOL["function"], "name": "read"}}],
        "tool_choice": "auto",
        "stream": True,
        "stream_options": {"include_usage": True},
        "max_completion_tokens": 32000,
    }
    base.update(over)
    return base


def test_body_key_order_matches_client():
    """[026/US3] Ordre des clés de la copie, `tool_choice` client préservé en dernier."""
    wire, _ = oc._free_wire_body(_body(), force_stream=True)
    assert list(wire) == CLIENT_KEY_ORDER + ["tool_choice"]


def test_body_key_order_in_serialized_bytes():
    """L'ordre doit survivre a la serialisation (c'est ce qui part)."""
    wire, _ = oc._free_wire_body(_body(), force_stream=True)
    raw = oc._serialize_json_body(wire).decode()
    pos = [(k, raw.find(f'"{k}"')) for k in CLIENT_KEY_ORDER]
    assert all(p >= 0 for _, p in pos), f"cle absente des octets : {raw[:200]}"
    assert [k for k, _ in sorted(pos, key=lambda x: x[1])] == CLIENT_KEY_ORDER


def test_tool_choice_is_not_added():
    """La capture 2.4.1 ne porte aucune clé tool_choice."""
    body = _body()
    body.pop("tool_choice")
    wire, _ = oc._free_wire_body(body, force_stream=True)
    assert "tool_choice" not in wire


def test_minimal_chat_uses_exact_official_grid():
    wire, _ = oc._free_wire_body(
        {"model": "m", "messages": [{"role": "user", "content": "x"}], "stream": True},
        force_stream=True,
    )
    assert "tool_choice" not in wire
    assert [t["function"]["name"] for t in wire["tools"]] == OFFICIAL_TOOL_NAMES
    systems = [m for m in wire["messages"] if m.get("role") == "system"]
    assert systems and len(systems[0]["content"]) > 20000
    assert list(wire) == CLIENT_KEY_ORDER


def test_summary_request_gets_official_grid_auto_and_max_completion_tokens():
    """La compaction Hermes n'a ni tools ni systeme : le gate exige quand meme
    la grille officielle, `tool_choice: auto` et un `max_completion_tokens`."""
    body = {
        "model": "m",
        "stream": True,
        "stream_options": {"include_usage": True},
        "messages": [
            {
                "role": "user",
                "content": (
                    "You are a summarization agent creating a context checkpoint. "
                    "Treat the conversation turns below as source material. " + ("turn " * 2000)
                ),
            }
        ],
    }
    wire, _ = oc._free_wire_body(body, force_stream=True)
    names = [t["function"]["name"] for t in wire["tools"]]
    assert names == OFFICIAL_TOOL_NAMES
    assert wire["tool_choice"] == "auto"
    assert wire["max_completion_tokens"] == 4096
    assert wire["reasoning_effort"] == "none"
    systems = [m for m in wire["messages"] if m.get("role") == "system"]
    assert len(systems) == 1
    assert len(systems[0]["content"]) > 20000, "le prompt officiel ne doit jamais etre tronque"
    assert "summarization request" in systems[0]["content"]
    assert "max_completion_tokens" not in body and "tools" not in body


def test_summary_request_keeps_client_max_completion_tokens():
    body = {
        "model": "m",
        "stream": True,
        "max_completion_tokens": 4096,
        "messages": [
            {
                "role": "user",
                "content": "You are a summarization agent creating a context checkpoint. x",
            }
        ],
    }
    wire, _ = oc._free_wire_body(body, force_stream=True)
    assert wire["max_completion_tokens"] == 4096


def test_summary_request_caps_output_and_truncates_input():
    """Compaction : 128k de sortie et 54 Ko de transcript -> 4k / 16 Ko."""
    client_content = (
        "You are a summarization agent creating a context checkpoint. "
        "TURNS TO SUMMARIZE:\n" + ("turn detail " * 3000) + "\nEND TEMPLATE"
    )
    body = {
        "model": "m",
        "stream": True,
        "max_completion_tokens": 128000,
        "messages": [{"role": "user", "content": client_content}],
    }
    wire, _ = oc._free_wire_body(body, force_stream=True)
    assert wire["max_completion_tokens"] == 4096
    assert wire["reasoning_effort"] == "none"
    user_messages = [m for m in wire["messages"] if m.get("role") == "user"]
    assert len(user_messages) == 1
    assert len(user_messages[0]["content"]) <= 16384 + 200
    assert "summary input truncated by proxy" in user_messages[0]["content"]
    assert body["messages"][0]["content"] == client_content, "corps client intact"
    assert body["max_completion_tokens"] == 128000


def test_hermes_gets_only_the_official_grid():
    """[026/US3] Grille officielle 2.4.1 en tête, puis extras Hermes transmis.

    L'ancien contrat remplaçait toute grille cliente : le modèle ne voyait
    alors jamais les outils du client. La sélection free plafonne les extras
    (ici 9 des 11 Hermes passent le filtre) ; la grille reste en tête.
    """
    body = _body()
    body["tools"] = [
        _chat_tool(name)
        for name in (
            "terminal",
            "read_file",
            "write_file",
            "patch",
            "search_files",
            "execute_code",
            "delegate_task",
            "web_search",
            "skill_view",
            "manage_connections",
            "text_to_speech",
        )
    ]
    wire, _ = oc._free_wire_body(body, force_stream=True)
    names = [t["function"]["name"] for t in wire["tools"]]
    assert names[: len(OFFICIAL_TOOL_NAMES)] == OFFICIAL_TOOL_NAMES
    assert "terminal" in names and "read_file" in names
    assert len(body["tools"]) == 11


def test_claude_code_tools_are_replaced_by_the_official_grid():
    """[026/US3] Claude Code : grille officielle en tête, extras capitalisés transmis.

    Régression historique : la sélection par priorité ne connaissait que les
    noms minuscules Hermes ; ``Read`` et ``Write`` étaient écartés au profit
    de ``Agent``/``Artifact``. Le modèle ne voyait alors que les placeholders
    minuscules ``read``/``write``. Depuis la fusion 026, les extras client
    retenus suivent la grille et la note cite leurs noms EXACTS.
    """
    body = _body()
    body["tools"] = [
        _chat_tool(name)
        for name in (
            "Agent",
            "Artifact",
            "AskUserQuestion",
            "Bash",
            "DeferredToolPlaceholder",
            "Edit",
            "Glob",
            "Grep",
            "ListAgents",
            "PowerShell",
            "Read",
            "ReportFindings",
            "ScheduleWakeup",
            "Skill",
            "ToolSearch",
            "Workflow",
            "Write",
        )
    ]
    wire, _ = oc._free_wire_body(body, force_stream=True)
    names = [t["function"]["name"] for t in wire["tools"]]
    assert names[: len(OFFICIAL_TOOL_NAMES)] == OFFICIAL_TOOL_NAMES
    assert {"Bash", "Read", "Edit", "Write", "PowerShell"} <= set(names)
    systems = [m for m in wire["messages"] if m.get("role") == "system"]
    assert len(systems) == 1
    assert "Call ONLY these client tools: Bash, Read, Edit, Write" in systems[0]["content"]


def _masked_official_system():
    """Prompt officiel tel qu'il part réellement : masqué (sans IP d'egress)."""
    from free.official_prompt_masking import sanitize_system_prompt

    system = oc._official_free_payload()["system"]
    return {**system, "content": sanitize_system_prompt(system["content"], "")}


def test_hermes_long_system_is_replaced_by_the_official_prompt():
    """[026/US3] System officiel en tête ; system client conservé en second, borné."""
    client_system = "# SOUL.md\n" + ("consigne " * 3000)
    body = _body(max_completion_tokens=32000)
    body["messages"] = [
        {"role": "system", "content": client_system},
        {"role": "user", "content": "bonjour"},
    ]
    body["tools"] = [_chat_tool("terminal"), _chat_tool("read_file")]
    wire, _ = oc._free_wire_body(body, force_stream=True)
    systems = [m for m in wire["messages"] if m.get("role") == "system"]
    assert len(systems) == 2
    # [2026-12-12] Le prompt officiel part masqué (chemin hôte + date retirés
    # par IP) ; [026/US3] sa note d'outils remplace la fin générique et cite
    # les outils client appelables. Le system client suit, borné à 4096 car.
    assert systems[0]["content"].startswith(_masked_official_system()["content"][:2000])
    assert "Call ONLY these client tools: terminal, read_file." in systems[0]["content"]
    assert systems[1] == {"role": "system", "content": client_system[:4096]}
    assert len(body["messages"][0]["content"]) == len(client_system), "corps client intact"


def test_harness_system_is_replaced_by_the_official_prompt():
    """[026/US3] Capture 2.4.1 en tête ; system client conservé en second, borné."""
    harness_system = "You are deepseek harness. " + ("policy " * 2000)
    body = _body(max_completion_tokens=32000)
    body["messages"] = [
        {"role": "system", "content": harness_system},
        {"role": "user", "content": "bonjour"},
    ]
    body["tools"] = [
        _chat_tool(name)
        for name in (
            "bash",
            "edit",
            "glob",
            "grep",
            "read",
            "skill",
            "task",
            "todowrite",
            "webfetch",
            "write",
            "subagent",
        )
    ]
    wire, _ = oc._free_wire_body(body, force_stream=True)
    systems = [m for m in wire["messages"] if m.get("role") == "system"]
    assert len(systems) == 2
    assert systems[0]["content"].startswith(_masked_official_system()["content"][:2000])
    assert "Call ONLY these client tools:" in systems[0]["content"]
    assert systems[1] == {"role": "system", "content": harness_system[:4096]}
    assert len(body["messages"][0]["content"]) == len(harness_system)


def test_harness_with_official_names_receives_the_official_toolset():
    """[026/US3] Grille 2.4.1 en tête ; les noms déjà officiels gardent le schéma client."""
    body = _body()
    body["tools"] = [
        _chat_tool(name)
        for name in (
            "bash",
            "edit",
            "glob",
            "grep",
            "read",
            "skill",
            "task",
            "todowrite",
            "webfetch",
            "write",
            "subagent",
            "workflow",
        )
    ]
    wire, _ = oc._free_wire_body(body, force_stream=True)
    names = [t["function"]["name"] for t in wire["tools"]]
    assert names[: len(OFFICIAL_TOOL_NAMES)] == OFFICIAL_TOOL_NAMES
    assert names[len(OFFICIAL_TOOL_NAMES):] == ["bash", "todowrite", "task", "workflow"]


def test_existing_tool_choice_is_dropped():
    """[026/US3] Sans outils client, pas de `tool_choice` ajoute."""
    body = _body(tool_choice="auto")
    body["tools"] = []
    wire, _ = oc._free_wire_body(body, force_stream=True)
    assert "tool_choice" not in wire


def test_input_never_mutated():
    """La fonction reste sans effet de bord (retries/hedges partagent le dict)."""
    body = _body()
    body.pop("tool_choice")
    avant = json.dumps(body, sort_keys=False)
    oc._free_wire_body(body, force_stream=True)
    assert json.dumps(body, sort_keys=False) == avant
    assert "tool_choice" not in body


def test_idempotent():
    """[026/US3] Deux passages : meme prefixe d'ordre, `tool_choice` stable."""
    w1, _ = oc._free_wire_body(_body(), force_stream=True)
    w2, _ = oc._free_wire_body(w1, force_stream=True)
    assert list(w1) == list(w2) == CLIENT_KEY_ORDER + ["tool_choice"]


def test_unknown_keys_are_dropped():
    """[026/US3] Les clés inconnues restent écartées ; `tool_choice` client est conservé."""
    wire, _ = oc._free_wire_body(_body(extra_maison=1), force_stream=True)
    assert "extra_maison" not in wire
    assert list(wire) == CLIENT_KEY_ORDER + ["tool_choice"]


def test_responses_body_untouched():
    """Corps Responses : ordre non mesure chez le client -> on n'invente rien."""
    body = {"model": "m", "input": [{"role": "user", "content": "x"}], "stream": True}
    wire, _ = oc._free_wire_body(body, force_stream=True)
    assert "tool_choice" not in wire, "pas de tool_choice invente en forme Responses"
    assert "prompt_cache_key" in wire, "prompt_cache_key attendu sur /responses"
    assert list(wire)[:2] == ["model", "input"]


def test_max_completion_tokens_clamped_to_official_cap():
    """Hermes demande 128000 ; l'amont free n'accepte que le plafond officiel.

    Mesure : le harnais DeepSeek (32768) passe, Hermes (128000) prend un 429
    sur une conversation de ~318 Ko. Le corps client ne doit pas etre modifie.
    """
    body = _body(max_completion_tokens=128000)
    wire, _ = oc._free_wire_body(body, force_stream=True)
    assert wire["max_completion_tokens"] == 32000
    assert body["max_completion_tokens"] == 128000


def test_max_completion_tokens_v2_clamped_to_official_cap():
    """Forme v2 (`max_completion_tokens`) : meme plafond, meme non-mutation."""
    body = _body()
    body.pop("max_completion_tokens")
    body["max_completion_tokens"] = 128000
    wire, _ = oc._free_wire_body(body, force_stream=True)
    assert wire["max_completion_tokens"] == 32000
    assert body["max_completion_tokens"] == 128000


def test_small_output_budget_is_preserved():
    """Un client qui demande moins que le plafond n'est pas releve."""
    body = _body(max_completion_tokens=16000)
    wire, _ = oc._free_wire_body(body, force_stream=True)
    assert wire["max_completion_tokens"] == 16000


def test_responses_max_output_tokens_clamped():
    """Forme Responses : le champ s'appelle `max_output_tokens`."""
    body = {
        "model": "m",
        "input": [{"role": "user", "content": "x"}],
        "stream": True,
        "max_output_tokens": 128000,
    }
    wire, _ = oc._free_wire_body(body, force_stream=True)
    assert wire["max_output_tokens"] == 32000
    assert body["max_output_tokens"] == 128000


def test_clamp_does_not_mutate_the_client_body():
    """La copie d'envoi est isolee, messages compris."""
    body = _body(max_completion_tokens=128000)
    body["messages"] = [
        {"role": "user", "content": "bonjour"},
        {"role": "assistant", "content": "salut"},
    ]
    avant = json.dumps(body, sort_keys=False)
    oc._free_wire_body(body, force_stream=True)
    assert json.dumps(body, sort_keys=False) == avant


def _long_history(n=120):
    """~480 Ko : au-delà du budget de test (400 Ko monkeypatché)."""
    messages = [{"role": "user", "content": "TASK START " + ("a" * 500)}]
    for i in range(n):
        messages.append({"role": "assistant", "content": f"assistant {i} " + ("b" * 2000)})
        messages.append({"role": "user", "content": f"user {i} " + ("c" * 2000)})
    return messages


def test_free_wire_trims_oversized_non_official_history(monkeypatch):
    """Hermes (299 messages) : au-delà du plafond, le tour courant reste."""
    monkeypatch.setattr(oc, "_free_max_wire_bytes", lambda: 400000)
    body = _body(max_completion_tokens=128000)
    body["messages"] = _long_history()
    wire, _ = oc._free_wire_body(body, force_stream=True)
    assert oc._quick_body_size(wire) <= oc._free_max_wire_bytes()
    assert len(wire["messages"]) < len(body["messages"])
    assert wire["messages"][-1] == body["messages"][-1], "le tour courant doit rester"
    assert any("TASK START" in str(m.get("content") or "") for m in wire["messages"]), "la tache initiale doit rester"
    assert {"read", "shell"} <= {t["function"]["name"] for t in wire["tools"]}
    assert len(body["messages"]) == len(_long_history()), "le corps client ne doit pas etre tronque"
    assert body["max_completion_tokens"] == 128000


def test_free_wire_trim_keeps_tool_pairs_contiguous():
    """On ne garde jamais un resultat d'outil sans son appel assistant."""
    body = _body(max_completion_tokens=32000)
    messages = [{"role": "user", "content": "task"}]
    for i in range(80):
        call_id = f"call_{i}"
        messages.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {"name": "bash", "arguments": "{}"},
                    }
                ],
            }
        )
        messages.append({"role": "tool", "tool_call_id": call_id, "content": "x" * 3000})
        messages.append({"role": "user", "content": f"next {i}"})
    body["messages"] = messages
    wire, _ = oc._free_wire_body(body, force_stream=True)
    kept = wire["messages"]
    assert kept[0].get("role") == "system"
    non_system = [m for m in kept if m.get("role") != "system"]
    assert non_system and non_system[0].get("role") == "user", "pas de tool result orphelin en tete"
    # Chaque tool_call conserve doit avoir son resultat juste apres.
    for i, m in enumerate(non_system):
        if m.get("role") == "tool":
            assert i > 0 and non_system[i - 1].get("role") == "assistant"


def test_official_signature_is_never_trimmed():
    """Un corps 2.4.1 exact traverse sans réécriture."""
    payload = oc._official_free_payload()
    body = {
        "model": "mimo-v2.5-free",
        "messages": [payload["system"], *_long_history(20)],
        "tools": payload["tools"],
        "stream": True,
        "stream_options": payload["stream_options"],
        "max_completion_tokens": payload["max_completion_tokens"],
    }
    wire, _ = oc._free_wire_body(body, force_stream=True)
    # [2026-12-12] Pas de reconstruction ni de trim, mais le prompt officiel
    # est masqué (chemin hôte + date) : la structure est identique, le contenu
    # du message système change.
    from free.official_prompt_masking import residual_paths

    assert list(wire.keys()) == list(body.keys())
    assert len(wire["messages"]) == len(body["messages"])
    assert wire["messages"][1:] == body["messages"][1:]
    assert wire["tools"] == body["tools"]
    assert residual_paths(wire["messages"][0]["content"]) == []


def test_subagent_fork_is_filtered_from_free_tools():
    """[2026-10-29] subagent_fork fait refuser TOUTE la requete free.

    Mesure : safe8 + subagent_fork -> 429 FreeUsageLimitError ;
    safe8 + subagent -> 200 ; safe8 + skill -> 200. La porte free deguise
    le refus en quota. On retire l'outil de la copie d'envoi, jamais du corps
    client.
    """
    body = _body()
    body["tools"] = [
        _TOOL,
        {**_TOOL, "function": {**_TOOL["function"], "name": "read"}},
        {**_TOOL, "function": {**_TOOL["function"], "name": "subagent"}},
        {**_TOOL, "function": {**_TOOL["function"], "name": "subagent_fork"}},
    ]
    wire, _ = oc._free_wire_body(body, force_stream=True)
    names = [t["function"]["name"] for t in wire["tools"]]
    assert "subagent_fork" not in names
    assert "subagent" in names and "read" in names
    assert any(t["function"]["name"] == "subagent_fork" for t in body["tools"])


def test_subagent_fork_is_filtered_from_responses_tools():
    body = {
        "model": "m",
        "input": [{"role": "user", "content": "x"}],
        "stream": True,
        "tools": [
            {"type": "function", "name": "read", "parameters": {"type": "object", "properties": {}}},
            {"type": "function", "name": "subagent_fork", "parameters": {"type": "object", "properties": {}}},
        ],
    }
    wire, _ = oc._free_wire_body(body, force_stream=True)
    names = [t["name"] for t in wire["tools"]]
    assert names == ["read"]


def test_trim_uses_final_wire_size_not_client_body(monkeypatch):
    """Le plafond gate s'applique à la copie finale, pas au corps client.

    Régression : un corps client de 10 Ko (< plafond) + system/outils injectés
    produisait >30 Ko de wire sans trim. Le gate refusait alors que le proxy
    croyait le corps sous la borne.
    """
    monkeypatch.setattr(oc, "_free_max_wire_bytes", lambda: 60000)
    messages = [{"role": "user", "content": "TASK: garder le fil"}]
    for i in range(16):
        messages.append({"role": "assistant", "content": f"réponse {i} " + ("x" * 900)})
        messages.append({"role": "user", "content": f"question {i} " + ("y" * 900)})
    messages.append({"role": "user", "content": "question finale"})
    body = {"model": "m", "stream": True, "messages": messages}
    assert oc._quick_body_size(body) < 60000

    wire, _ = oc._free_wire_body(body, force_stream=True)

    assert oc._quick_body_size(wire) <= 60000
    non_system = [m for m in wire["messages"] if m.get("role") != "system"]
    assert len(non_system) < len(body["messages"]), "l'historique final doit être trimmé"


def test_summary_truncation_keeps_middle_fact():
    """Début, milieu et fin du transcript doivent survivre à la troncature."""
    text = (
        "START_FACT "
        + ("a" * 5000)
        + " MIDDLE_FACT "
        + ("b" * 5000)
        + " END_FACT"
    )
    out = oc._truncate_summary_middle(text, 2000)
    assert "START_FACT" in out
    assert "MIDDLE_FACT" in out
    assert "END_FACT" in out
    assert len(out) <= 2000
    assert "summary input truncated" in out


def test_official_placeholders_are_minimal_but_keep_names():
    """Les placeholders du gate ne doivent pas manger le budget historique.

    [2026-11-06] ``properties`` doit être NON vide : xljiulang/opencode-proxy
    mesure qu'un schéma vide ne compte pas dans le gate (7 outils nommés avec
    propriétés non vides requis). Un seul ``path`` suffit et reste léger.
    """
    payload = oc._official_free_payload()
    official = [t for t in (payload.get("tools") or []) if isinstance(t, dict)]
    placeholders = oc._free_official_placeholder_defs(official)
    names = [t["function"]["name"] for t in placeholders]
    assert names == [t["function"]["name"] for t in official]
    assert len(json.dumps(placeholders, ensure_ascii=False).encode()) < 4500
    for tool in placeholders:
        params = tool["function"]["parameters"]
        assert params["type"] == "object"
        assert params["properties"], "schéma vide = outil non compté par le gate"
        assert "DO NOT CALL" in tool["function"]["description"]


def test_env_guard_adds_block_when_official_marker_has_no_env():
    """Un prompt « officiel » recopié sans <env> ne doit pas partir tel quel."""
    body = {
        "model": "deepseek-v4.1-flash-free",
        "messages": [
            {
                "role": "system",
                "content": "You are an AI agent running in OpenCode, a coding agent harness.",
            },
            {"role": "user", "content": "ping"},
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "read",
                    "description": "x",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                    },
                },
            }
        ],
    }
    wire, _ = oc._free_wire_body(body)
    assert oc._free_env_block_valid(wire["messages"])
    # Le corps client n'est jamais muté.
    assert not oc._free_env_block_valid(body["messages"])


def test_env_guard_keeps_existing_valid_block():
    """Un <env> valide existant n'est ni dupliqué ni déplacé."""
    body = {
        "model": "deepseek-v4.1-flash-free",
        "messages": [
            {
                "role": "system",
                "content": "<env>\n  Working directory: /tmp\n</env>\nYou are an AI agent running in OpenCode, a "
                "coding agent "
                "harness.",
            },
            {"role": "user", "content": "ping"},
        ],
    }
    wire, _ = oc._free_wire_body(body)
    # [026/US3] Prompt officiel masqué en tête, note d'outils en fin (aucun
    # outil client déclaré -> « (none) ») ; `<env>` valide conservé et non dupliqué.
    assert oc._free_env_block_valid(wire["messages"]) is True
    assert wire["messages"][0]["content"].startswith(_masked_official_system()["content"][:2000])
    assert "Call ONLY these client tools: (none)." in wire["messages"][0]["content"]
    assert wire["messages"][-1] == {"role": "user", "content": "ping"}


def test_env_guard_rejects_empty_first_pair_before_valid_one():
    """Un premier couple vide empoisonne la requête, même suivi d'un valide."""
    messages = [
        {
            "role": "system",
            "content": (
                "You are an AI agent running in OpenCode, a coding agent harness.\n"
                "<env></env>\n<env>\n  Working directory: /tmp\n</env>"
            ),
        }
    ]
    assert oc._free_env_block_valid(messages) is False
    body = {
        "model": "deepseek-v4.1-flash-free",
        "messages": messages + [{"role": "user", "content": "ping"}],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "read",
                    "description": "x",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                    },
                },
            }
        ],
    }
    wire, _ = oc._free_wire_body(body)
    assert oc._free_env_block_valid(wire["messages"]) is True
    # [026/US3] Le premier system part masqué avec la note d'outils ; le
    # `read` client (nom officiel) garde son schéma exact en tête de grille.
    assert wire["messages"][0]["content"].startswith(_masked_official_system()["content"][:2000])
    assert "Call ONLY these client tools: read." in wire["messages"][0]["content"]


def test_tool_choice_none_is_dropped_from_free_wire():
    """Le gate refuse `tool_choice: none`, même sur un corps « signature OK »."""
    body = {
        "model": "deepseek-v4.1-flash-free",
        "messages": [
            {
                "role": "system",
                "content": "<env>\n  Working directory: /\n</env>\nYou are an AI agent running in OpenCode, a coding "
                "agent "
                "harness.",
            },
            {"role": "user", "content": "ping"},
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "read",
                    "description": "x",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                    },
                },
            }
        ],
        "tool_choice": "none",
        "stream": True,
    }
    wire, _ = oc._free_wire_body(body, force_stream=True)
    assert "tool_choice" not in wire
    assert body["tool_choice"] == "none", "le corps client n'est jamais muté"


def test_env_guard_rejects_malformed_first_tag():
    """`<env x=\"1\">` n'est pas `<env>` : le gate le refuse."""
    messages = [
        {
            "role": "system",
            "content": '<env x="1">\n  Working directory: /tmp\n</env>',
        }
    ]
    assert oc._free_env_block_valid(messages) is False


# ── Effort Muse (correctif 2026-12-11) ─────────────────────────────────
# Le client OpenCode envoie la signature officielle + `reasoning_effort`.
# La copie stricte le jetait : Ember tournait sans effort. Ces tests
# verrouillent la préservation et le plafonnement par le catalogue/config.


@pytest.fixture
def muse_effort_caps(monkeypatch):
    """Plafonds Muse isolés du config.yaml réel (même pattern que test_effort_caps)."""
    import config.settings as cfg

    monkeypatch.setitem(
        cfg._yaml_data,
        "thinking",
        {
            "effort_order": ["minimal", "low", "medium", "high", "xhigh", "max"],
            "effort_caps": {"default": "high", "muse-spark": "xhigh", "muse-ember": "max"},
        },
    )


def test_ember_reasoning_effort_is_preserved(muse_effort_caps):
    """Ember : le `reasoning_effort` client doit survivre à la copie stricte."""
    body = _body(model="muse-ember-1.1-free", reasoning_effort="max")
    wire, _ = oc._free_wire_body(body, force_stream=True)
    assert wire["reasoning_effort"] == "max"
    assert list(wire) == CLIENT_KEY_ORDER + ["tool_choice", "reasoning_effort"]
    assert body["reasoning_effort"] == "max", "le corps client n'est jamais muté"


def test_ember_minimal_effort_is_preserved(muse_effort_caps):
    """Ember : `minimal` est un niveau légitime, pas une désactivation."""
    body = _body(model="muse-ember-1.1-free", reasoning_effort="minimal")
    wire, _ = oc._free_wire_body(body, force_stream=True)
    assert wire["reasoning_effort"] == "minimal"


def test_spark_reasoning_effort_is_clamped_to_xhigh(muse_effort_caps):
    """Spark : plafond vivant xhigh, un `max` client ne doit pas partir tel quel."""
    body = _body(model="muse-spark-1.3-contributor", reasoning_effort="max")
    wire, _ = oc._free_wire_body(body, force_stream=True)
    assert wire["reasoning_effort"] == "xhigh"


def test_official_body_with_effort_passes_through(muse_effort_caps):
    """Un corps déjà « signature officielle + effort résolu » n'est pas reconstruit."""
    payload = oc._official_free_payload()
    body = {
        "model": "muse-ember-1.1-free",
        "messages": [payload["system"], {"role": "user", "content": "bonjour"}],
        "tools": payload["tools"],
        "stream": True,
        "stream_options": payload["stream_options"],
        "max_completion_tokens": payload["max_completion_tokens"],
        "reasoning_effort": "max",
    }
    wire, forced = oc._free_wire_body(body, force_stream=True)
    # [2026-12-12] Pas de reconstruction, mais le prompt officiel masqué.
    from free.official_prompt_masking import residual_paths

    assert wire is not body, "le masque produit une copie"
    assert list(wire.keys()) == list(body.keys())
    assert wire["reasoning_effort"] == "max"
    assert residual_paths(wire["messages"][0]["content"]) == []
    assert forced is False
