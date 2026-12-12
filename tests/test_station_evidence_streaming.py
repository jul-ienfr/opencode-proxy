"""[preuve streaming] Un flux 200 ne prouve la station qu'au premier contenu.

Le chemin non-stream enregistre déjà une preuve quand `response.json()` a du
contenu. Le chemin stream ne le faisait jamais : `_mark_stream_start` appelle
`_mark_actual_free` sans réponse. Résultat : `client_usable` restait faux pour
tout le trafic SSE et `_provider_has_free_bucket("nordvpn")` écartait NordVPN.

Ces tests verrouillent les deux côtés :
- `payload_has_content` distingue métadonnées et contenu réel ;
- `_CurlCffiStreamResponse.aiter_lines` enregistre la preuve une seule fois,
  sur la première trame porteuse, et jamais sur `message_start`/`[DONE]`.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import opencode as oc
from free import station_evidence


class _FakeUpstream:
    status_code = 200
    headers = {"content-type": "text/event-stream"}

    def __init__(self, chunks):
        self._chunks = list(chunks)

    async def aiter_content(self):
        for chunk in self._chunks:
            yield chunk

    async def aclose(self):
        return None


def _station():
    return SimpleNamespace(current_ip="1.2.3.4", _last_seen_started_at="boot-1")


def _stream(chunks, station, model="deepseek-v4.1-flash-free"):
    wrapper = oc._CurlCffiStreamResponse(_FakeUpstream(chunks))
    wrapper._evidence_ctx = (
        station,
        station_evidence.tunnel_identity(station),
        model,
    )
    return wrapper


async def _consume(wrapper):
    return [line async for line in wrapper.aiter_lines()]


@pytest.mark.asyncio
async def test_message_start_alone_does_not_prove_content():
    station = _station()
    wrapper = _stream(
        [
            b'data: {"type":"message_start","message":{"content":[],"model":"m"}}\n\n',
        ],
        station,
    )
    await _consume(wrapper)
    assert station_evidence.get(station, "deepseek-v4.1-flash-free") is None


@pytest.mark.asyncio
async def test_text_delta_records_evidence_once():
    station = _station()
    wrapper = _stream(
        [
            b'data: {"type":"message_start","message":{"content":[],"model":"m"}}\n\n',
            b'event: content_block_delta\n'
            b'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"hi"}}\n\n',
            b'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"!"}}\n\n',
        ],
        station,
    )
    await _consume(wrapper)
    proof = station_evidence.get(station, "deepseek-v4.1-flash-free")
    assert proof is not None
    assert proof["status"] == 200
    assert proof["source"] == "free-client"
    assert proof["egress_ip"] == "1.2.3.4"


@pytest.mark.asyncio
async def test_tool_use_start_records_evidence():
    station = _station()
    wrapper = _stream(
        [
            b'data: {"type":"content_block_start","content_block":'
            b'{"type":"tool_use","name":"read"}}\n\n',
        ],
        station,
    )
    await _consume(wrapper)
    assert station_evidence.get(station, "deepseek-v4.1-flash-free") is not None


@pytest.mark.asyncio
async def test_openai_role_only_delta_is_not_content():
    station = _station()
    wrapper = _stream(
        [
            b'data: {"choices":[{"delta":{"role":"assistant","content":""}}]}\n\n',
        ],
        station,
    )
    await _consume(wrapper)
    assert station_evidence.get(station, "deepseek-v4.1-flash-free") is None


@pytest.mark.asyncio
async def test_openai_content_delta_records_evidence():
    station = _station()
    wrapper = _stream(
        [
            b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n',
        ],
        station,
    )
    await _consume(wrapper)
    assert station_evidence.get(station, "deepseek-v4.1-flash-free") is not None


@pytest.mark.asyncio
async def test_done_and_empty_frames_do_not_prove_content():
    station = _station()
    wrapper = _stream([b"data: [DONE]\n\n", b"\n"], station)
    await _consume(wrapper)
    assert station_evidence.get(station, "deepseek-v4.1-flash-free") is None


@pytest.mark.asyncio
async def test_evidence_is_bound_to_the_tunnel_identity():
    station = _station()
    wrapper = _stream([b'data: {"delta":{"text":"hi"}}\n\n'], station)
    # Rotation entre la capture du contexte et la première trame : la preuve
    # ne doit pas être attribuée à la nouvelle IP.
    station.current_ip = "5.6.7.8"
    await _consume(wrapper)
    assert station_evidence.get(station, "deepseek-v4.1-flash-free") is None


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"type": "message_start", "message": {"content": [], "model": "m"}}, False),
        ({"type": "message_delta", "delta": {"stop_reason": "end_turn"}}, False),
        ({"choices": [{"delta": {"role": "assistant", "content": ""}}]}, False),
        ({"choices": [{"delta": {"content": "hi"}}]}, True),
        ({"delta": {"type": "text_delta", "text": "hi"}}, True),
        ({"type": "content_block_start", "content_block": {"type": "tool_use", "name": "read"}}, True),
        ({"type": "content_block_start", "content_block": {"type": "text", "text": ""}}, False),
        ({"output_text": "hi"}, True),
        ({"delta": "[DONE]"}, True),  # contenu textuel, même si le flux le filtre en amont
        ({"id": "resp_1", "model": "deepseek-v4.1-flash-free"}, False),
    ],
)
def test_payload_has_content_matrix(payload, expected):
    assert station_evidence.payload_has_content(payload) is expected
