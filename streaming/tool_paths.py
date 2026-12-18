"""Healing pur des arguments de tool_calls (alias de chemin).

Le prompt free est templaté pour cacher le vrai workspace, mais certains
modèles écrivent ``filePath``/``file_path`` au lieu du ``path`` exigé par les
schémas OpenCode. Le client rejette alors l'appel avec « path: Missing key ».
Ces fonctions sont pures et partagées entre le handler et le middleware SSE.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import re

PATH_TOOL_NAMES = frozenset(
    {"edit", "read", "write", "patch", "multiedit", "create", "delete", "move", "copy"}
)
PATH_ARG_ALIASES = ("filePath", "file_path", "filepath", "filename", "file")

#: Noms officiels du gate free -> outil réellement déclaré par le client.
#: Un alias n'est appliqué que si sa cible est déclarée par le client ; sans
#: cible exécutable, le nom brut est conservé (jamais de nom inventé).
TOOL_NAME_ALIASES = {
    "bash": "shell",
    "task": "subagent",
    "todowrite": "todo_write",
    "todo_write": "todowrite",
}

#: Outils client réellement exécutables, posés par `_free_wire_body`.
CLIENT_TOOL_NAMES: contextvars.ContextVar[frozenset[str] | None] = contextvars.ContextVar(
    "CLIENT_TOOL_NAMES", default=None
)

#: Propriété de chemin attendue par le schéma de chaque outil client.
CLIENT_TOOL_PATH_KEYS: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar(
    "CLIENT_TOOL_PATH_KEYS", default=None
)

_CANDIDATE_PATH_KEYS = ("file_path", "filePath", "path", "filename", "file")


def set_client_tool_schemas(tools) -> None:
    """Mémorise noms et propriété de chemin réelle de chaque outil client."""
    names: list[str] = []
    keys: dict[str, str] = {}
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        if not isinstance(fn, dict):
            continue
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        names.append(name)
        params = fn.get("parameters") if isinstance(fn.get("parameters"), dict) else {}
        if not params and isinstance(fn.get("input_schema"), dict):
            # Client Anthropic (`/v1/messages`) : le schéma vit dans
            # ``input_schema``, pas ``parameters``. Sans cette lecture, le
            # middleware ne connaissait aucune clé de chemin et laissait
            # ``path`` au lieu de ``file_path`` pour Claude Code.
            params = fn["input_schema"]
        props = params.get("properties") if isinstance(params.get("properties"), dict) else {}
        for candidate in _CANDIDATE_PATH_KEYS:
            if candidate in props:
                keys[name] = candidate
                break
    CLIENT_TOOL_NAMES.set(frozenset(names) or None)
    CLIENT_TOOL_PATH_KEYS.set(keys or None)


def set_client_tool_names(names) -> None:
    cleaned = frozenset(
        str(name).strip() for name in (names or ()) if str(name).strip()
    )
    CLIENT_TOOL_NAMES.set(cleaned or None)


def expected_path_key(name: str) -> str:
    keys = CLIENT_TOOL_PATH_KEYS.get() or {}
    key = keys.get(str(name or ""))
    if key:
        return key
    # Repli pour les tests/appels hors requête : l'ancien comportement OpenCode.
    if str(name or "") in PATH_TOOL_NAMES:
        return "path"
    return ""


def heal_tool_name(name: str) -> str:
    """Remplace un placeholder officiel par l'outil client équivalent.

    Le gate free exige ``bash``/``task``/``todowrite`` dans la grille, mais le
    client OpenCode 2.2.5 expose ``shell``/``subagent``. Sans ce renommage, le
    modèle appelle ``bash`` et le client répond « invalid tool call ».
    """
    raw = str(name or "")
    if not raw:
        return raw
    available = CLIENT_TOOL_NAMES.get()
    if not available:
        return raw
    if raw in available:
        return raw
    # [2026-11-12] Casse du client : Claude Code déclare ``Bash``/``Read``/
    # ``Glob`` ; l'amont officiel émet ``bash``/``read``/``glob``. On rend le
    # nom exact du client au lieu de laisser le placeholder minuscule.
    by_lower = {name.lower(): name for name in available}
    target = by_lower.get(raw.lower())
    if target:
        return target
    target = TOOL_NAME_ALIASES.get(raw)
    if target and target in available:
        return target
    return raw


def heal_tool_arguments(
    name: str,
    arguments: str,
    path_map: dict[str, str] | None = None,
) -> str:
    """Remappe les racines factices et renomme vers la clé de chemin attendue."""
    text = str(arguments or "")
    if path_map:
        with contextlib.suppress(Exception):
            from free.station_identity import translate_paths

            text = translate_paths(text, path_map, json_escape=True)
    expected = expected_path_key(name)
    if not expected:
        return text
    if re.search(rf'[{{,]\s*"{re.escape(expected)}"\s*:', text):
        return text
    for alias in (*PATH_ARG_ALIASES, "path", "file_path", "filePath"):
        if alias == expected:
            continue
        healed = re.sub(
            rf'([{{,]\s*)"{re.escape(alias)}"\s*:',
            rf'\1"{expected}":',
            text,
            count=1,
        )
        if healed != text:
            return healed
    return text


def heal_openai_payload(payload) -> bool:
    """Heal ``choices[].delta/message.tool_calls[].function.arguments``."""
    changed = False
    if not isinstance(payload, dict):
        return False
    choices = payload.get("choices")
    if not isinstance(choices, list):
        return False
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        for bucket in ("delta", "message"):
            holder = choice.get(bucket)
            if not isinstance(holder, dict):
                continue
            calls = holder.get("tool_calls")
            if not isinstance(calls, list):
                continue
            for call in calls:
                if not isinstance(call, dict):
                    continue
                fn = call.get("function")
                if not isinstance(fn, dict):
                    continue
                old_name = str(fn.get("name") or "")
                new_name = heal_tool_name(old_name)
                if new_name != old_name:
                    fn["name"] = new_name
                    changed = True
                args = fn.get("arguments")
                if not isinstance(args, str):
                    continue
                new_args = heal_tool_arguments(str(fn.get("name") or ""), args)
                if new_args != args:
                    fn["arguments"] = new_args
                    changed = True
    return changed


def heal_anthropic_payload(payload, tool_names: dict | None = None) -> bool:
    """Heal ``tool_use.input`` et ``input_json_delta.partial_json``."""
    if not isinstance(payload, dict):
        return False
    changed = False
    ptype = str(payload.get("type") or "")
    if ptype == "content_block_start":
        block = payload.get("content_block")
        if isinstance(block, dict) and block.get("type") == "tool_use":
            old_name = str(block.get("name") or "")
            new_name = heal_tool_name(old_name)
            if new_name != old_name:
                block["name"] = new_name
                changed = True
            index = payload.get("index")
            if tool_names is not None and isinstance(index, int):
                tool_names[index] = new_name or old_name
            value = block.get("input")
            expected = expected_path_key(new_name or old_name) or "path"
            if isinstance(value, dict) and expected not in value:
                for alias in (*PATH_ARG_ALIASES, "path", "file_path", "filePath"):
                    if alias == expected:
                        continue
                    if alias in value:
                        value[expected] = value.pop(alias)
                        changed = True
                        break
    elif ptype == "content_block_delta":
        delta = payload.get("delta")
        if isinstance(delta, dict) and delta.get("type") == "input_json_delta":
            partial = delta.get("partial_json")
            if isinstance(partial, str):
                index = payload.get("index")
                name = ""
                if tool_names is not None and isinstance(index, int):
                    name = str(tool_names.get(index) or "")
                new_partial = heal_tool_arguments(name, partial)
                if new_partial != partial:
                    delta["partial_json"] = new_partial
                    changed = True
    return changed


def heal_sse_data_line(line: bytes, tool_names: dict | None = None) -> bytes:
    """Réécrit une ligne SSE ``data: {...}`` si un alias de chemin est présent."""
    if not line.startswith(b"data:"):
        return line
    raw = line[5:].strip()
    if not raw or raw == b"[DONE]":
        return line
    try:
        payload = json.loads(raw)
    except Exception:
        return line
    changed = heal_openai_payload(payload) or heal_anthropic_payload(payload, tool_names)
    if not changed:
        return line
    return b"data: " + json.dumps(payload, ensure_ascii=False).encode()


__all__ = [
    "CLIENT_TOOL_NAMES",
    "CLIENT_TOOL_PATH_KEYS",
    "PATH_ARG_ALIASES",
    "PATH_TOOL_NAMES",
    "TOOL_NAME_ALIASES",
    "expected_path_key",
    "heal_anthropic_payload",
    "heal_openai_payload",
    "heal_sse_data_line",
    "heal_tool_arguments",
    "heal_tool_name",
    "set_client_tool_names",
    "set_client_tool_schemas",
]

