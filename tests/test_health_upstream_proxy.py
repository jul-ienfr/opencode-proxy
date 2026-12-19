"""Non-regression : la sonde /health ne doit pas confondre proxy vide et proxy invalide.

Le defaut observe : ``upstream.proxy`` vaut ``""`` par defaut, et
``httpx.get(..., proxy="")`` leve ``ValueError: Unknown scheme for proxy URL``.
La sonde avalait l'exception et repondait ``False``, donc ``/health`` restait
``degraded`` avec ``upstream: unreachable`` en permanence alors que
opencode.ai etait joignable.
"""

from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import opencode as oc  # noqa: E402


class _Response:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


def _capture(monkeypatch, status_code: int = 200) -> dict:
    captured: dict = {}

    def fake_get(url, **kwargs):
        captured["url"] = url
        captured.update(kwargs)
        return _Response(status_code)

    monkeypatch.setattr(oc.httpx, "get", fake_get)
    return captured


def test_empty_proxy_means_direct_connection(monkeypatch):
    captured = _capture(monkeypatch)
    monkeypatch.setattr(oc, "PROXY", "")

    assert oc._probe_upstream_health_sync() is True
    assert captured["proxy"] is None


def test_configured_proxy_is_passed_through(monkeypatch):
    captured = _capture(monkeypatch)
    monkeypatch.setattr(oc, "PROXY", "http://127.0.0.1:8888")

    assert oc._probe_upstream_health_sync() is True
    assert captured["proxy"] == "http://127.0.0.1:8888"


def test_server_error_still_marks_upstream_down(monkeypatch):
    _capture(monkeypatch, status_code=503)
    monkeypatch.setattr(oc, "PROXY", "")

    assert oc._probe_upstream_health_sync() is False
