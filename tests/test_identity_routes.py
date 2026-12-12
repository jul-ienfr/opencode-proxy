"""Routes de non-corrélation (extraction dashboard)."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from dashboard.routers.identity_routes import register_identity_routes


def _client(*, ip_report=None, station_report=None, token_error=None):
    app = FastAPI()
    register_identity_routes(
        app,
        token_checker=lambda _request: token_error,
        ip_report_getter=ip_report or (lambda ips: {"ip": list(ips)}),
        station_report_getter=station_report or (lambda labels: {"labels": list(labels)}),
    )
    return TestClient(app)


def test_correlation_ip_exige_deux_ip():
    payload = _client().get("/api/free/correlation?ips=1.2.3.4").json()
    assert "error" in payload
    assert "deux IP" in payload["error"]


def test_correlation_ip_passe_au_getter():
    seen = {}

    def getter(ips):
        seen["ips"] = list(ips)
        return {"correlated": [], "ips": list(ips)}

    client = _client(ip_report=getter)
    payload = client.get("/api/free/correlation?ips=1.2.3.4,5.6.7.8").json()
    assert payload["correlated"] == []
    assert seen["ips"] == ["1.2.3.4", "5.6.7.8"]


def test_correlation_stations_exige_deux_labels():
    payload = _client().get("/api/free/correlation/stations?labels=WARP-1").json()
    assert "error" in payload
    assert "deux labels" in payload["error"]


def test_correlation_stations_passe_au_getter():
    seen = {}

    def getter(labels):
        seen["labels"] = list(labels)
        return {"known_shared": ["ua"], "correlated": []}

    client = _client(station_report=getter)
    payload = client.get("/api/free/correlation/stations?labels=WARP-1,WARP-2").json()
    assert payload["known_shared"] == ["ua"]
    assert seen["labels"] == ["WARP-1", "WARP-2"]


def test_correlation_refuse_sans_token():
    client = _client(token_error={"error": "forbidden"})
    payload = client.get("/api/free/correlation?ips=1.2.3.4,5.6.7.8").json()
    assert payload == {"error": "forbidden"}
