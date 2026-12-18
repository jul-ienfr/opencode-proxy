"""Résolution runtime d'une identité de station et de son profil vérifié.

Ce module ne fait aucune I/O réseau. Il relie un `Socks5Endpoint` (label),
`StationIdentityVault` et `ProfileRegistry`, et construit les en-têtes/corps
templatés. `opencode.py` l'active derrière `free.station_identity`.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path

from free.identities import version_for
from free.profile_registry import ProfileRegistry, VerifiedProfile
from free.station_identity import (
    StationIdentity,
    StationIdentityVault,
    template_official_body,
)
from free.tool_exposure import filter_tools

#: Les deux dernières versions officielles prises en charge.
RUNTIME_FLOOR = (2, 3, 0)
ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True, slots=True)
class StationRuntimeIdentity:
    identity: StationIdentity
    profile: VerifiedProfile | None

    @property
    def version(self) -> str:
        return str(self.profile.version if self.profile is not None else self.identity.version)

    @property
    def client(self) -> str:
        return str(self.profile.client if self.profile is not None else self.identity.client)

    @property
    def profile_id(self) -> str:
        return str(self.profile.profile_id if self.profile is not None else "")


def version_key(version: str) -> tuple[int, ...]:
    parts = re.findall(r"\d+", str(version or ""))
    return tuple(int(part) for part in parts[:3]) or (0,)


def identity_diversity_enabled() -> bool:
    """Diversité d'identité par egress (versions/UA/corps) — inerte par défaut.

    [2026-12-12] Mélanger 2.3.0 et 2.4.1 envoie à une station un wire que le
    gate peut refuser (``format_429``) : la diversité n'apporte aucun quota et
    ajoute un risque de format. Le levier reste donc disponible mais éteint,
    le temps de mesurer chaque version sur une IP neuve (cf. plan §5.4).
    """
    raw = os.getenv("OPENCODE_FREE_IDENTITY_DIVERSITY", "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def runtime_profile_versions(registry: ProfileRegistry) -> tuple[str, ...]:
    versions = {
        profile.version
        for profile in registry.verified()
        if version_key(profile.version) >= RUNTIME_FLOOR
    }
    ordered = tuple(sorted(versions, key=version_key, reverse=True))
    # [2026-11-30] Par défaut : une seule version, la plus récente vérifiée.
    # Mélanger 2.3.0 et 2.4.1 faisait envoyer à une station un wire que le gate
    # pouvait refuser (format_429) alors que le client officiel est 2.4.1. La
    # diversité de versions n'apporte aucun quota ; elle ajoute un risque de
    # format.
    # [2026-12-12] Sous `OPENCODE_FREE_IDENTITY_DIVERSITY`, on rend la pool
    # entière : chaque station reçoit une version par HMAC de son label, donc
    # un UA et un corps distincts — la seule diversité adossée à des captures
    # mesurées (pas de client inventé).
    if identity_diversity_enabled():
        return ordered
    return ordered[:1]


def station_label(station) -> str:
    if station is None:
        return ""
    try:
        return str(getattr(station, "label", "") or "").strip()
    except Exception:
        return ""


def resolve_station_identity(
    station,
    vault: StationIdentityVault,
    registry: ProfileRegistry,
    *,
    version: str | None = None,
    client: str = "cli",
    ip: str = "",
) -> StationRuntimeIdentity | None:
    label = station_label(station)
    if not label:
        return None
    identity = vault.identity_for(
        label,
        version=version or version_for(label),
        client=client,
        ip=ip,
    )
    allowed = runtime_profile_versions(registry)
    profile = registry.select_for_station(
        label,
        vault.secret,
        allowed_versions=allowed,
    )
    if profile is None:
        candidate = registry.canonical()
        if candidate is not None and candidate.version in allowed:
            profile = candidate
    return StationRuntimeIdentity(identity=identity, profile=profile)


def build_headers(
    runtime: StationRuntimeIdentity,
    *,
    conversation_key: str | None = None,
    endpoint: str = "",
) -> dict[str, str]:
    session = runtime.identity.session_for(conversation_key)
    headers = runtime.identity.headers(
        runtime.profile,
        conversation_key=conversation_key,
        endpoint=endpoint,
        include_transport=True,
    )
    headers["x-opencode-client"] = "cli"
    headers["x-opencode-project"] = runtime.identity.project
    with contextlib.suppress(Exception):
        from free.impersonation import apply_spec

        # [T322] Utiliser la version du PROFIL (corps/UA/TLS cohérents), pas
        # celle de l'identité : une station 2.3.0 avec profil 2.4.1 envoyait
        # un UA 2.4.1 sur un corps 2.3.0 (ou l'inverse), ce qui suffit à
        # déclencher un `FreeUsageLimitError` de format.
        headers = apply_spec(headers, session, runtime.version)
    with contextlib.suppress(Exception):
        from free.console_auth import apply_console_auth

        headers = apply_console_auth(headers)
    return headers


def _active_capture_body(version: str | None = None) -> dict | None:
    ver = str(version or "2.4.1")
    try:
        if ver == "2.3.0":
            capture = json.loads(
                (ROOT / "free" / "captures" / "2.3.0.json").read_text(encoding="utf-8")
            )
            body = json.loads(capture.get("body_raw") or "{}")
        else:
            data = json.loads(
                (ROOT / "free" / "official_payload.json").read_text(encoding="utf-8")
            )
            body = data.get("body") if isinstance(data, dict) else None
    except Exception:
        return None
    return body if isinstance(body, dict) else None


def _capture_body(profile: VerifiedProfile) -> dict | None:
    raw = str(profile.body_capture or "").strip()
    if not raw:
        return None
    path = Path(raw)
    if not path.is_absolute():
        path = ROOT / path
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    body = data.get("body") if isinstance(data, dict) else None
    return body if isinstance(body, dict) else None


def _client_messages(client_body: dict) -> list:
    messages = client_body.get("messages") if isinstance(client_body, dict) else None
    if not isinstance(messages, list):
        return []
    return [
        deepcopy(message)
        for message in messages
        if not (isinstance(message, dict) and message.get("role") == "system")
    ]


def _client_input(client_body: dict) -> list:
    """Items Responses du client, hors instruction système capture.

    Même discipline que ``_client_messages`` : l'instruction officielle de la
    capture est réinjectée par ``_build_capture_body`` ; on ne garde que le
    reste (developer/user/assistant + appels/sorties d'outils).
    """

    items = client_body.get("input") if isinstance(client_body, dict) else None
    if not isinstance(items, list):
        return []
    return [
        deepcopy(item)
        for item in items
        if not (isinstance(item, dict) and item.get("role") == "developer")
    ]


def _copy_effort_fields(out: dict, client_body: dict, *, responses_shape: bool) -> None:
    """Recopie l'effort déjà résolu par le proxy dans la copie station.

    [correctif Muse 2026-12-11] La capture officielle est un gabarit SANS
    effort : reconstruire le corps sans recopier le champ faisait tourner
    Ember/Spark sans raisonnement (mesuré : ``reasoning_effort: max`` côté
    client → capture → aucun effort). Le niveau a déjà été résolu et plafonné
    pour le modèle free par l'appelant ; on le recopie verbatim, dans la forme
    attendue par l'endpoint :
      * Responses → bloc ``reasoning`` (``reasoning_effort`` y est un nom Chat) ;
      * Chat → ``reasoning_effort``.
    """
    if not isinstance(out, dict) or not isinstance(client_body, dict):
        return
    if responses_shape:
        reasoning = client_body.get("reasoning")
        if isinstance(reasoning, dict) and reasoning:
            out["reasoning"] = deepcopy(reasoning)
        return
    effort = client_body.get("reasoning_effort")
    if isinstance(effort, str) and effort.strip():
        out["reasoning_effort"] = effort


def _filter_capture_tools(out: dict) -> dict:
    """Retire les outils officiels que le client n'a pas déclarés.

    La grille minimale du gate reste toujours exposée ; seuls les noms
    supplémentaires de la capture (``execute``…) disparaissent quand le client
    ne les a pas annoncés.
    """
    if not isinstance(out, dict) or not isinstance(out.get("tools"), list):
        return out
    try:
        from streaming.tool_paths import CLIENT_TOOL_NAMES

        client_names = CLIENT_TOOL_NAMES.get()
    except Exception:
        client_names = None
    try:
        tools = filter_tools(out["tools"], client_names)
    except Exception:
        return out
    return {**out, "tools": tools}


def _build_capture_body(
    client_body: dict,
    capture: dict,
    identity: StationIdentity,
    *,
    mask_paths: bool = True,
) -> dict:
    out = deepcopy(capture)
    model = str((client_body or {}).get("model") or out.get("model") or "")
    if model:
        out["model"] = model
    # [Responses 2026-12-09] La capture officielle est en forme Chat
    # (`messages`) alors que les modèles muse-ember/muse-spark vivent sur
    # l'endpoint `/responses`. Reconstruire un corps Chat et l'envoyer là-bas
    # faisait refuser chaque appel en 400 (« Responses requests use input
    # rather than Chat Completions messages ») — 249 échecs mesurés le
    # 2026-12-09, 0 succès. Quand le client parle déjà Responses (forme
    # `input`), on garde cette forme : `input` du client précédé de
    # l'instruction officielle de la capture, tools de la capture, et aucun
    # reliquat Chat (`messages`/`stream_options`).
    if isinstance((client_body or {}).get("input"), list):
        instruction = None
        for item in capture.get("input") or []:
            if isinstance(item, dict) and item.get("role") == "developer":
                instruction = deepcopy(item)
                break
        if instruction is None:
            for message in capture.get("messages") or []:
                if isinstance(message, dict) and message.get("role") == "system":
                    content = message.get("content")
                    text = content if isinstance(content, str) else ""
                    instruction = {
                        "role": "developer",
                        "content": [{"type": "input_text", "text": text}],
                    }
                    break
        items = ([instruction] if instruction is not None else []) + _client_input(client_body)
        out.pop("messages", None)
        out.pop("stream_options", None)
        out["input"] = items
        if isinstance(capture.get("tools"), list):
            # [Responses 2026-12-09 ter] Les outils de la capture Chat sont
            # imbriqués (`function.name`) ; l'endpoint /responses exige des
            # outils plats (`name` au premier niveau) — sinon 400
            # « Missing required parameter: tools[0].name » mesuré en direct.
            flat_tools = []
            for tool in capture["tools"]:
                if isinstance(tool, dict) and isinstance(tool.get("function"), dict):
                    fn = tool["function"]
                    flat = {"type": tool.get("type") or "function"}
                    for key in ("name", "description", "parameters", "strict"):
                        if key in fn:
                            flat[key] = deepcopy(fn[key])
                    flat_tools.append(flat)
                else:
                    flat_tools.append(deepcopy(tool))
            out["tools"] = flat_tools
        if "tool_choice" in capture:
            out["tool_choice"] = capture["tool_choice"]
        out["stream"] = True
        # [Responses 2026-12-09 bis] Plafond Responses uniquement : la capture
        # Chat porte `max_completion_tokens: 32000`, inconnu de l'endpoint
        # /responses (« unknown parameter `max_completion_tokens` », mesuré en
        # direct). On ne garde que `max_output_tokens` : celui de la capture
        # si elle en porte un, sinon celui du client.
        for key in ("max_tokens", "max_completion_tokens"):
            out.pop(key, None)
        if isinstance(capture.get("max_output_tokens"), int) and not isinstance(
            capture.get("max_output_tokens"), bool
        ):
            out["max_output_tokens"] = capture["max_output_tokens"]
        elif isinstance((client_body or {}).get("max_output_tokens"), int) and not isinstance(
            (client_body or {}).get("max_output_tokens"), bool
        ):
            out["max_output_tokens"] = client_body["max_output_tokens"]
        _copy_effort_fields(out, client_body, responses_shape=True)
        return _filter_capture_tools(out)
    system = None
    for message in capture.get("messages") or []:
        if isinstance(message, dict) and message.get("role") == "system":
            system = deepcopy(message)
            break
    messages = ([system] if system is not None else []) + _client_messages(client_body)
    out["messages"] = messages
    if isinstance(capture.get("tools"), list):
        out["tools"] = deepcopy(capture["tools"])
    if "tool_choice" in capture:
        out["tool_choice"] = capture["tool_choice"]
    out["stream"] = True
    out["stream_options"] = deepcopy(capture.get("stream_options") or {"include_usage": True})
    for key in ("max_tokens", "max_completion_tokens"):
        if isinstance(capture.get(key), int) and not isinstance(capture.get(key), bool):
            out[key] = capture[key]
    _copy_effort_fields(out, client_body, responses_shape=False)
    return _filter_capture_tools(out)


def build_body(
    body: dict,
    runtime: StationRuntimeIdentity,
    *,
    client_body: dict | None = None,
    mask_paths: bool = True,
) -> dict:
    if not isinstance(body, dict):
        return body
    profile = runtime.profile
    source = client_body if isinstance(client_body, dict) else body
    capture = _active_capture_body(runtime.version)
    if capture is not None:
        return _build_capture_body(
            source, capture, runtime.identity, mask_paths=mask_paths
        )
    if profile is None:
        return _filter_capture_tools(
            template_official_body(body, runtime.identity, mask_paths=mask_paths)
        )
    capture = _capture_body(profile)
    if capture is None:
        return _filter_capture_tools(
            template_official_body(body, runtime.identity, mask_paths=mask_paths)
        )
    return _build_capture_body(
        source, capture, runtime.identity, mask_paths=mask_paths
    )


__all__ = [
    "RUNTIME_FLOOR",
    "StationRuntimeIdentity",
    "build_body",
    "build_headers",
    "resolve_station_identity",
    "runtime_profile_versions",
    "station_label",
    "version_key",
]
