"""The station probe must reproduce the captured official client exactly."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from free.ip_registry.adapters.probe import StationProbe

ROOT = Path(__file__).resolve().parent.parent
CAPTURES = ROOT / "free" / "captures"
VERSIONS = ("2.4.1", "2.3.0")


def _probe() -> StationProbe:
    return StationProbe(post=lambda *args, **kwargs: None)


def _capture_headers(capture: dict) -> list[str]:
    """Noms d'en-têtes de capture, formats v1 (dict) et 2.3.0 (liste)."""
    headers = capture.get("headers")
    if isinstance(headers, dict):
        return list(headers.keys())
    return [str(h) for h in (headers or [])]


def _capture_user_agent(capture: dict) -> str:
    """User-Agent de capture : clé dédiée (2.3.0) ou en-tête (v1)."""
    ua = capture.get("user_agent")
    if ua:
        return str(ua)
    headers = capture.get("headers")
    if isinstance(headers, dict):
        for name, value in headers.items():
            if name.lower() == "user-agent":
                return str(value)
    return ""


def _capture_body_sha256(capture: dict) -> str:
    """SHA256 du corps : `body_sha256` (2.3.0) ou `_body_sha256` (v1)."""
    return str(capture.get("body_sha256") or capture.get("_body_sha256") or "")


@pytest.mark.parametrize("version", VERSIONS)
def test_probe_body_matches_the_official_capture(version):
    capture = json.loads(
        (CAPTURES / f"{version}.json").read_text(encoding="utf-8")
    )
    probe = _probe()
    wire = probe._wire_bytes("deepseek-v4.1-flash-free", version)
    assert hashlib.sha256(wire).hexdigest() == _capture_body_sha256(capture)
    assert len(wire) == capture["body_bytes"]


@pytest.mark.parametrize("version", VERSIONS)
def test_probe_headers_match_the_official_capture(version):
    capture = json.loads(
        (CAPTURES / f"{version}.json").read_text(encoding="utf-8")
    )
    headers = _probe()._headers("198.51.100.7", version)
    sent = [name.lower() for name in headers]
    # Content-Length is emitted by the HTTP stack, not set by the client.
    assert sent == [name.lower() for name in _capture_headers(capture) if name.lower() != "content-length"]
    assert headers["User-Agent"] == _capture_user_agent(capture)
    assert headers["x-opencode-client"] == "cli"
    assert headers["Authorization"] == "Bearer public"
    assert "x-opencode-request" not in headers


def test_station_identity_headers_are_capture_bounded():
    from free.station_identity import StationIdentity

    capture = json.loads((CAPTURES / "2.4.1.json").read_text(encoding="utf-8"))
    allowed = {name.lower() for name in _capture_headers(capture)}
    identity = StationIdentity("parity-test", b"x" * 48, version="2.4.1")
    headers = identity.headers(conversation_key="conv")
    assert {name.lower() for name in headers} <= allowed
    assert headers["User-Agent"] == _capture_user_agent(capture)
    assert "x-opencode-request" not in headers
