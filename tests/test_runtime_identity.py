"""Runtime identity — résolution station/profil et construction du wire."""

from __future__ import annotations

import json

import opencode as oc
from free.identities import VERSION_SPECS
from free.profile_registry import ProfileEvidence, ProfileRegistry, VerifiedProfile
from free.runtime_identity import (
    build_body,
    build_headers,
    resolve_station_identity,
    runtime_profile_versions,
    station_label,
)
from free.station_identity import StationIdentity, StationIdentityVault

SECRET = b"r" * 32
BASE_BODY = {
    "messages": [
        {
            "role": "system",
            "content": (
                "You are an AI agent running in OpenCode.\n"
                "Instructions from: C:\\Users\\alice\\repo\\AGENTS.md\n"
                "SECRET_PROJECT_RULE\n"
                "<env>\n  Working directory: C:\\Users\\alice\\repo\n</env>"
            ),
        },
        {"role": "user", "content": "ping"},
    ],
    "tools": [
        {
            "type": "function",
            "function": {
                "name": "shell",
                "description": "Use C:\\Users\\alice\\AppData\\Local\\Temp.",
            },
        }
    ],
}


class FakeStation:
    def __init__(self, label: str = "warp-1") -> None:
        self.label = label


def _profile(version: str = "2.4.1") -> VerifiedProfile:
    spec = VERSION_SPECS[version]
    return VerifiedProfile(
        profile_id=f"oc-{version}-cli",
        version=version,
        client="cli",
        tls_family=f"bun-{spec['bun'].rsplit('/', 1)[-1]}",
        ja3=spec["ja3"],
        ja3_md5=spec["ja3_md5"],
        sigalgs=list(spec["sigalgs"]),
        user_agent=f"opencode/latest/{version}/cli",
        body_capture=f"free/captures/{version}.json",
        body_sha256="a" * 64,
        tools_count=14 if version == "2.4.1" else 13,
        session_headers=[
            "x-opencode-session",
            "x-opencode-session-id",
            "x-session-affinity",
            "x-session-id",
        ],
    )


def _verified_registry(version: str = "2.4.1") -> ProfileRegistry:
    registry = ProfileRegistry()
    profile = registry.add(_profile(version))
    for block in ("block-a", "block-b"):
        registry.record_evidence(
            profile.profile_id,
            ProfileEvidence(block=block, status=200, content_ok=True),
        )
    return registry


def test_station_label_handles_missing_label():
    assert station_label(None) == ""
    assert station_label(FakeStation("")) == ""
    assert station_label(FakeStation("warp-1")) == "warp-1"


def test_resolve_returns_station_identity_and_verified_profile():
    vault = StationIdentityVault(secret=SECRET)
    runtime = resolve_station_identity(FakeStation("warp-1"), vault, _verified_registry("2.4.1"))
    assert runtime is not None
    assert runtime.identity.label == "warp-1"
    assert runtime.profile is not None
    assert runtime.version == "2.4.1"
    assert runtime.client == "cli"


def test_resolve_accepts_previous_230_profile():
    vault = StationIdentityVault(secret=SECRET)
    runtime = resolve_station_identity(
        FakeStation("warp-1"), vault, _verified_registry("2.3.0")
    )
    assert runtime is not None
    assert runtime.version == "2.3.0"
    assert runtime.profile is not None


def test_resolve_without_label_returns_none():
    vault = StationIdentityVault(secret=SECRET)
    assert resolve_station_identity(FakeStation(""), vault, _verified_registry("2.4.1")) is None


def test_build_headers_241_use_official_wire():
    identity = StationIdentity("warp-1", SECRET)
    headers = identity.headers(
        _profile("2.4.1"),
        conversation_key="conv-a",
        endpoint="https://example.test/v1/chat",
        include_transport=True,
    )
    assert headers["User-Agent"] == "opencode/latest/2.4.1/cli"
    assert headers["x-opencode-session-id"] == headers["x-session-affinity"]
    assert headers["x-session-id"] == headers["x-opencode-session-id"]
    assert headers["x-opencode-project"] == identity.project
    assert "x-opencode-request" not in headers
    assert headers["Host"] == "example.test"


def test_build_headers_241_emit_quartet_and_trace():
    vault = StationIdentityVault(secret=SECRET)
    runtime = resolve_station_identity(FakeStation("warp-1"), vault, _verified_registry("2.4.1"))
    assert runtime is not None
    headers = build_headers(runtime, conversation_key="conv-a")
    assert headers["x-opencode-project"] == runtime.identity.project
    assert headers["b3"].startswith(runtime.identity.trace + "-")
    assert headers["x-session-affinity"] == headers["x-opencode-session"]


def test_build_body_uses_active_official_prompt():
    vault = StationIdentityVault(secret=SECRET)
    runtime = resolve_station_identity(FakeStation("warp-1"), vault, _verified_registry("2.4.1"))
    assert runtime is not None
    body = build_body(BASE_BODY, runtime)
    serialized = json.dumps(body)
    assert "C:\\Users\\alice" not in serialized
    assert "SECRET_PROJECT_RULE" not in serialized
    assert body["messages"][1] == {"role": "user", "content": "ping"}
    assert body["messages"][0]["role"] == "system"
    assert body["messages"][0]["content"].startswith("You are an AI agent")
    assert list(body) == [
        "model",
        "messages",
        "tools",
        "stream",
        "stream_options",
        "max_completion_tokens",
    ]


RESPONSES_BODY = {
    "model": "muse-ember-1.1-free",
    "input": [
        {
            "role": "developer",
            "content": [{"type": "input_text", "text": "SECRET_PROJECT_RULE"}],
        },
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "ping"}],
        },
    ],
    "max_output_tokens": 32000,
}


def test_build_body_responses_body_has_no_chat_keys():
    """[régression 2026-12-09] Un corps Responses ne doit jamais porter de
    reliquat Chat : `messages` (400 « use input rather than messages »),
    `stream_options`, et surtout `max_completion_tokens` hérité de la
    capture Chat (400 « unknown parameter `max_completion_tokens` » mesuré
    en direct sur muse-ember-1.1-free). Seul `max_output_tokens` subsiste.
    """
    vault = StationIdentityVault(secret=SECRET)
    runtime = resolve_station_identity(FakeStation("warp-1"), vault, _verified_registry("2.4.1"))
    assert runtime is not None
    body = build_body(RESPONSES_BODY, runtime, client_body=RESPONSES_BODY)
    assert "messages" not in body
    assert "stream_options" not in body
    assert "max_completion_tokens" not in body
    assert "max_tokens" not in body
    assert body["max_output_tokens"] == 32000
    assert body["stream"] is True
    assert body["input"][0]["role"] == "developer"
    serialized = json.dumps(body)
    assert "SECRET_PROJECT_RULE" not in serialized


def test_runtime_policy_keeps_only_the_latest_version(monkeypatch):
    """[2026-11-30] Une seule version : la plus récente vérifiée.

    Mélanger 2.3.0/2.4.1 faisait envoyer un wire que le gate peut refuser
    (format_429) alors que le client officiel est 2.4.1.

    [2026-12-12] Le levier de diversité peut être allumé dans `.env` (donc
    chargé par les tests) : on le neutralise pour vérifier le défaut.
    """
    monkeypatch.delenv("OPENCODE_FREE_IDENTITY_DIVERSITY", raising=False)
    registry = ProfileRegistry()
    for profile in (_profile("2.4.1"), _profile("2.3.0")):
        registry.add(profile)
        for block in ("a", "b"):
            registry.record_evidence(profile.profile_id, ProfileEvidence(block, 200, True))
    assert runtime_profile_versions(registry) == ("2.4.1",)


RESPONSES_BODY = {
    "model": "muse-ember-1.1-free",
    "input": [
        {
            "role": "developer",
            "content": [{"type": "input_text", "text": "SECRET_PROJECT_RULE"}],
        },
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "ping"}],
        },
        {
            "type": "function_call",
            "call_id": "call_1",
            "name": "read",
            "arguments": "{}",
        },
    ],
    "max_output_tokens": 32000,
}


def test_build_body_responses_never_emits_chat_messages():
    """[régression 2026-12-09] Un client Responses ne doit jamais recevoir un
    corps Chat reconstruit : l'endpoint /responses refuse en 400
    (« Responses requests use input rather than Chat Completions messages »).
    249 échecs mesurés sur muse-ember-1.1-free, 0 succès.
    """
    vault = StationIdentityVault(secret=SECRET)
    runtime = resolve_station_identity(FakeStation("warp-1"), vault, _verified_registry("2.4.1"))
    assert runtime is not None
    body = build_body(RESPONSES_BODY, runtime, client_body=RESPONSES_BODY)
    assert "messages" not in body
    assert "stream_options" not in body
    assert body["model"] == "muse-ember-1.1-free"
    assert body["stream"] is True
    items = body["input"]
    assert items[0]["role"] == "developer"
    assert all(item.get("role") != "developer" for item in items[1:])
    serialized = json.dumps(body)
    assert "SECRET_PROJECT_RULE" not in serialized
    assert any(item.get("type") == "function_call" for item in items)
    # Les outils restent la grille officielle de la capture.
    assert body["tools"]


def test_build_body_responses_preserves_reasoning():
    """L'effort Responses doit traverser la capture station.

    La capture 2.4.1 est un gabarit Chat sans `reasoning` : sans recopie,
    un `reasoning.effort=max` client disparaissait et Ember tournait sans
    effort (même perte que dans la copie stricte du proxy).
    """
    vault = StationIdentityVault(secret=SECRET)
    runtime = resolve_station_identity(FakeStation("warp-1"), vault, _verified_registry("2.4.1"))
    assert runtime is not None
    client_body = dict(RESPONSES_BODY)
    client_body["reasoning"] = {"summary": "detailed", "effort": "max"}
    # Forme Chat résiduelle posée par la jambe free : elle ne doit pas fuiter.
    client_body["reasoning_effort"] = "max"
    body = build_body(client_body, runtime, client_body=client_body)
    assert body["reasoning"] == {"summary": "detailed", "effort": "max"}
    assert "reasoning_effort" not in body, "l'endpoint /responses refuse ce nom Chat"


def test_build_body_chat_preserves_reasoning_effort():
    """La copie Chat de la station ne doit pas jeter `reasoning_effort`."""
    vault = StationIdentityVault(secret=SECRET)
    runtime = resolve_station_identity(FakeStation("warp-1"), vault, _verified_registry("2.4.1"))
    assert runtime is not None
    client_body = dict(BASE_BODY)
    client_body["reasoning_effort"] = "max"
    body = build_body(client_body, runtime, client_body=client_body)
    assert body["reasoning_effort"] == "max"


def test_build_body_230_uses_previous_capture():
    vault = StationIdentityVault(secret=SECRET)
    runtime = resolve_station_identity(
        FakeStation("warp-1"), vault, _verified_registry("2.3.0")
    )
    assert runtime is not None
    assert runtime.profile is not None
    body = build_body({}, runtime, client_body=BASE_BODY)
    assert len(body["tools"]) == 13
    assert "experimental_image_generate" in [
        tool["function"]["name"] for tool in body["tools"]
    ]
    serialized = json.dumps(body)
    assert "C:\\Users\\alice" not in serialized
    assert body["stream"] is True


def test_opencode_station_identity_flag_reads_env(monkeypatch):
    monkeypatch.setenv("FREE_STATION_IDENTITY", "1")
    assert oc._station_identity_enabled() is True
    monkeypatch.setenv("FREE_STATION_IDENTITY", "0")
    assert oc._station_identity_enabled() is False


def test_opencode_station_runtime_uses_label_and_registry(monkeypatch):
    vault = StationIdentityVault(secret=SECRET)
    registry = _verified_registry("2.4.1")
    monkeypatch.setattr(oc, "_STATION_IDENTITY_VAULT", vault)
    monkeypatch.setattr(oc, "_STATION_PROFILE_REGISTRY", registry)
    monkeypatch.setattr(oc, "_STATION_PROFILE_MTIME", 123.0)
    monkeypatch.setattr(oc.os.path, "exists", lambda _path: True)
    monkeypatch.setattr(oc.os.path, "getmtime", lambda _path: 123.0)
    runtime = oc._station_identity_runtime(FakeStation("warp-1"))
    assert runtime is not None
    assert runtime.identity.label == "warp-1"
    assert runtime.profile is not None
    assert runtime.profile.profile_id == "oc-2.4.1-cli"

