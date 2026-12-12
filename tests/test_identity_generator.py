"""Générateur d'impersonation : deux dernières versions officielles."""

from __future__ import annotations

import opencode as oc
from free.identity_generator import generate_many, generate_profile


def _profile(version: str, client: str = "cli", generation: int = 1):
    return generate_profile(version=version, client=client, generation=generation)


def test_generated_headers_match_each_version_capture():
    for version in ("2.4.1", "2.3.0"):
        p = _profile(version)
        h = p["headers"]
        assert h["Authorization"] == "Bearer public"
        assert h["Content-Type"] == "application/json"
        assert h["User-Agent"] == f"opencode/latest/{version}/cli"
        assert h["x-opencode-client"] == "cli"
        assert h["x-opencode-project"] == p["project"]
        assert "x-opencode-request" not in h
        assert h["x-opencode-session"] == p["session"]
        assert h["x-opencode-session-id"] == p["session"]
        assert h["x-session-affinity"] == p["session"]
        assert h["x-session-id"] == p["session"]
        assert "x-opencode-directory" not in h
        assert "x-opencode-workspace" not in h


def test_tls_profiles_match_captured_client_hellos():
    expected = (
        "771,4865-4866-4867-49195-49199-49196-49200-52393-52392-49161-49171"
        "-49162-49172-156-157-47-53,0-23-65281-10-11-35-16-5-13-18-51-45-43,"
        "4588-29-23-24,0"
    )
    for version in ("2.4.1", "2.3.0"):
        p = _profile(version)
        assert p["tls"]["ja3"] == expected
        assert p["tls"]["ja3_md5"] == "1523504b38f0fae0d881d4b6554aac1b"
        assert p["tls"]["grease"] is False


def test_generated_body_profiles_match_the_two_captures():
    p241 = _profile("2.4.1")
    assert p241["body"]["tools_count"] == 14
    assert p241["body"]["tools"][:3] == ["edit", "generate_image", "generate_video"]
    assert p241["body"]["system_chars"] == 30829

    p230 = _profile("2.3.0")
    assert p230["body"]["tools_count"] == 13
    assert "experimental_image_generate" in p230["body"]["tools"]
    assert p230["body"]["system_chars"] > 20000


def test_generator_alternates_the_last_two_versions():
    profiles = generate_many(count=6, clients=["cli"], start_generation=1)
    assert [p["version"] for p in profiles] == ["2.4.1", "2.3.0"] * 3
    assert len({p["project"] for p in profiles}) == 6
    assert len({p["session"] for p in profiles}) == 6
    assert len({p["headers"]["x-opencode-session"] for p in profiles}) == 6
    assert all(p["verified"] is True for p in profiles)


def test_generated_profiles_do_not_touch_the_vault(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENCODE_IDENTITIES_DIR", str(tmp_path / "ids"))
    before = list((tmp_path / "ids").glob("*.json")) if (tmp_path / "ids").exists() else []
    generate_many(count=3)
    after = list((tmp_path / "ids").glob("*.json")) if (tmp_path / "ids").exists() else []
    assert after == before == [], "le générateur ne doit pas persister d'identité"


def test_unknown_versions_are_rejected():
    import pytest

    with pytest.raises(ValueError):
        _profile("2.2.5")


def test_title_request_passes_through_unchanged():
    title_body = {
        "model": "deepseek-v4.1-flash-free",
        "max_tokens": 32000,
        "temperature": 0.5,
        "reasoning_effort": "low",
        "messages": [
            {"role": "system", "content": "You are a title generator. You output ONLY a thread title."},
            {"role": "user", "content": "Generate a title for this conversation:\n\nhello"},
        ],
    }
    wire, forced = oc._free_wire_body(title_body, force_stream=True)
    assert wire is title_body
    assert forced is False
