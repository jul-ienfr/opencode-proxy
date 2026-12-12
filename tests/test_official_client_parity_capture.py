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


@pytest.mark.parametrize("version", VERSIONS)
def test_probe_body_matches_the_official_capture(version):
    capture = json.loads(
        (CAPTURES / f"{version}.json").read_text(encoding="utf-8")
    )
    probe = _probe()
    wire = probe._wire_bytes("deepseek-v4.1-flash-free", version)
    assert hashlib.sha256(wire).hexdigest() == capture["body_sha256"]
    assert len(wire) == capture["body_bytes"]


@pytest.mark.parametrize("version", VERSIONS)
def test_probe_headers_match_the_official_capture(version):
    capture = json.loads(
        (CAPTURES / f"{version}.json").read_text(encoding="utf-8")
    )
    headers = _probe()._headers("198.51.100.7", version)
    sent = [name.lower() for name in headers]
    # Content-Length is emitted by the HTTP stack, not set by the client.
    assert sent == [name for name in capture["headers"] if name != "content-length"]
    assert headers["User-Agent"] == capture["user_agent"]
    assert headers["x-opencode-client"] == "cli"
    assert headers["Authorization"] == "Bearer public"
    assert "x-opencode-request" not in headers


def test_station_identity_headers_are_capture_bounded():
    from free.station_identity import StationIdentity

    capture = json.loads((CAPTURES / "2.4.1.json").read_text(encoding="utf-8"))
    allowed = {name.lower() for name in capture["headers"]}
    identity = StationIdentity("parity-test", b"x" * 48, version="2.4.1")
    headers = identity.headers(conversation_key="conv")
    assert {name.lower() for name in headers} <= allowed
    assert headers["User-Agent"] == capture["user_agent"]
    assert "x-opencode-request" not in headers
