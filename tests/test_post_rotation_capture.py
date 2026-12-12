"""[T007] La sonde post-rotation doit lire le schéma réel des captures.

Les captures 2.3.0/2.4.1 portent `body_raw` (chaîne JSON) et `endpoint`
(chemin relatif), pas `body`/`url`. L'ancien code levait un `KeyError` et
retournait `False` à chaque rotation : l'endpoint était bad-marké 120 s pour
rien. Ces tests couvrent les deux schémas et l'absence de double chemin.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import opencode as oc

API = "https://opencode.ai/inference/openai/v1/chat/completions"
ROOT = Path(__file__).resolve().parent.parent


def test_body_raw_and_relative_endpoint():
    body, url = oc._post_rotation_capture_target(
        {
            "body_raw": '{"model":"deepseek-v4.1-flash-free","max_completion_tokens":8}',
            "endpoint": "/v1/chat/completions",
        },
        api_base=API,
    )
    assert body["model"] == "deepseek-v4.1-flash-free"
    assert url == API


def test_body_dict_and_relative_endpoint():
    body, url = oc._post_rotation_capture_target(
        {"body": {"model": "m"}, "endpoint": "/v1/chat/completions"},
        api_base=API,
    )
    assert body == {"model": "m"}
    assert url == API


def test_legacy_url_wins_over_endpoint():
    body, url = oc._post_rotation_capture_target(
        {
            "body": {"model": "m"},
            "endpoint": "/v1/chat/completions",
            "url": "https://legacy.example/v1/chat/completions",
        },
        api_base=API,
    )
    assert body == {"model": "m"}
    assert url == "https://legacy.example/v1/chat/completions"


def test_absolute_endpoint_is_used_as_is():
    absolute = "https://opencode.ai/zen/v1/chat/completions"
    _, url = oc._post_rotation_capture_target(
        {"body_raw": '{"model":"m"}', "endpoint": absolute},
        api_base=API,
    )
    assert url == absolute


def test_missing_body_raises():
    with pytest.raises(KeyError):
        oc._post_rotation_capture_target({"endpoint": "/v1/chat/completions"}, api_base=API)


@pytest.mark.parametrize("name", ["2.3.0.json", "2.4.1.json"])
def test_real_captures_are_exploitable(name):
    capture = json.loads((ROOT / "free" / "captures" / name).read_text(encoding="utf-8"))
    body, url = oc._post_rotation_capture_target(capture, api_base=API)
    assert isinstance(body, dict) and body.get("model")
    assert url == API
    assert "chat/completions/v1/chat/completions" not in url
