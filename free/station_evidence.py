"""Recent client evidence, scoped to the observed NordVPN tunnel."""

import time
from dataclasses import dataclass
from ipaddress import ip_address

MAX_AGE_S = 180.0


@dataclass(frozen=True)
class TunnelIdentity:
    ip: str
    started_at: str
    epoch: int


def ip_key(value) -> str:
    try:
        return str(ip_address(value)) if isinstance(value, str) else ""
    except ValueError:
        return ""


def tunnel_identity(station) -> TunnelIdentity | None:
    started_at = getattr(station, "_last_seen_started_at", None)
    ip = ip_key(getattr(station, "current_ip", None))
    if not isinstance(started_at, str) or not started_at or not ip:
        return None
    return TunnelIdentity(ip, started_at, getattr(station, "_evidence_epoch", 0))


def has_content(response) -> bool:
    """Accept visible content or tool calls, excluding usage-only and errors."""
    if not isinstance(response, dict) or response.get("error"):
        return False

    def visible(value):
        if isinstance(value, str):
            return bool(value.strip())
        if isinstance(value, list):
            return any(visible(item) for item in value)
        if isinstance(value, dict):
            kind = value.get("type")
            if kind in ("reasoning", "thinking", "redacted_thinking"):
                return False
            if kind in ("tool_use", "function_call"):
                return visible(value.get("name"))
            return visible(value.get("text")) or visible(value.get("content"))
        return False

    choices = response.get("choices")
    for choice in choices if isinstance(choices, list) else ():
        if not isinstance(choice, dict):
            continue
        message = choice.get("message")
        if not isinstance(message, dict):
            continue
        if visible(message.get("content")):
            return True
        calls = message.get("tool_calls")
        for call in calls if isinstance(calls, list) else ():
            function = call.get("function") if isinstance(call, dict) else None
            if isinstance(function, dict) and visible(function.get("name")):
                return True
    return visible(response.get("content")) or visible(response.get("output"))


_STREAM_CONTENT_KEYS = (
    "text",
    "content",
    "name",
    "arguments",
    "partial_json",
    "delta",
    "output_text",
)


def payload_has_content(value) -> bool:
    """True when a parsed SSE payload carries visible content.

    Streaming counterpart of :func:`has_content`: Anthropic ``message_start``
    and OpenAI role-only deltas carry no content; the first text/tool delta
    does. The search is deliberately limited to content keys (never arbitrary
    strings) so a model name, an id or a stop reason cannot prove content.
    """
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list):
        return any(payload_has_content(item) for item in value)
    if not isinstance(value, dict):
        return False
    for key in _STREAM_CONTENT_KEYS:
        if key in value and payload_has_content(value[key]):
            return True
    for key, item in value.items():
        if key in _STREAM_CONTENT_KEYS:
            continue
        if isinstance(item, (dict, list)) and payload_has_content(item):
            return True
    return False


def record(station, identity: TunnelIdentity, model: str, *, now: float | None = None) -> None:
    if tunnel_identity(station) != identity:
        return
    previous = getattr(station, "_client_evidence", {})
    proofs = dict(previous) if getattr(station, "_client_evidence_identity", None) == identity else {}
    ts = time.time() if now is None else now
    proofs = {key: value for key, value in proofs.items() if 0 <= ts - value <= MAX_AGE_S}
    proofs[model] = max(ts, proofs.get(model, ts))
    station._client_evidence_identity = identity
    station._client_evidence = proofs


def get(station, model: str, *, now: float | None = None) -> dict | None:
    identity = tunnel_identity(station)
    if identity is None or getattr(station, "_client_evidence_identity", None) != identity:
        return None
    timestamp = getattr(station, "_client_evidence", {}).get(model)
    ts = time.time() if now is None else now
    if timestamp is None or not 0 <= ts - timestamp <= MAX_AGE_S:
        return None
    return {"status": 200, "source": "free-client", "model": model, "at": timestamp, "egress_ip": identity.ip}
