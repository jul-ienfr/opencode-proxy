"""Client proof, scoped to the observed NordVPN tunnel.

A proof is made once, right after a tunnel comes up, and stays valid while
the tunnel identity (egress IP + container start + evidence epoch) does not
change. There is no wall-clock expiry: re-proving an unchanged tunnel on a
timer only burns free quota without telling anything new. Any identity change
invalidates the proof, so a stale IP or a restarted container can never be
served as proven.

Optional persistence: ``enable_persistence()`` stores proofs per station for
the *container* identity (egress IP + container StartedAt). A proxy restart
does not change that identity, so a proven tunnel comes back proven instead
of showing "no usable station" until the next probe. The evidence epoch is
in-process only; it is deliberately not compared across processes because it
restarts at zero.
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass
from ipaddress import ip_address

_STORE_LOCK = threading.RLock()
_STORE_PATH: str | None = None
_STORE_CACHE: dict[str, dict] | None = None
_STORE_LAST_SAVE = 0.0
_STORE_SAVE_INTERVAL_S = 2.0
_STORE_MAX_AGE_S = 7 * 24 * 3600


def _default_store_path() -> str:
    override = str(os.environ.get("OPENCODE_STATION_EVIDENCE_PATH") or "").strip()
    if override:
        return override
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, "logs", "station_evidence.json")


def enable_persistence(path: str | None = None) -> None:
    """Enable proof persistence for this process (app startup or tests).

    Explicit opt-in so library users and unit tests never write the real
    file unless they ask for it. ``path=""`` disables persistence.
    """
    global _STORE_PATH, _STORE_CACHE
    with _STORE_LOCK:
        if isinstance(path, str) and not path.strip():
            _STORE_PATH = None
        else:
            _STORE_PATH = str(path or _default_store_path())
        _STORE_CACHE = None


def persistence_enabled() -> bool:
    return _STORE_PATH is not None


def _station_key(station) -> str:
    try:
        sid = int(getattr(station, "_station", 0) or 0)
    except (TypeError, ValueError):
        return ""
    return str(sid) if sid else ""


def _identity_payload(identity: TunnelIdentity) -> dict:
    return {
        "ip": identity.ip,
        "started_at": identity.started_at,
        "epoch": int(identity.epoch),
    }


def _identity_from_payload(payload) -> TunnelIdentity | None:
    if not isinstance(payload, dict):
        return None
    ip = ip_key(payload.get("ip"))
    started_at = payload.get("started_at")
    if not ip or not isinstance(started_at, str) or not started_at:
        return None
    try:
        epoch = int(payload.get("epoch") or 0)
    except (TypeError, ValueError):
        epoch = 0
    return TunnelIdentity(ip, started_at, epoch)


def _same_container(current: TunnelIdentity, stored: TunnelIdentity) -> bool:
    """Container identity across a process restart: IP + container start.

    The evidence epoch is in-process (it resets at zero on restart), so it is
    only meaningful to compare inside one process. A different IP or a new
    container StartedAt still invalidates the persisted proof.
    """
    return current.ip == stored.ip and current.started_at == stored.started_at


def _load_locked() -> dict[str, dict]:
    global _STORE_CACHE
    if _STORE_CACHE is not None:
        return _STORE_CACHE
    data: dict[str, dict] = {}
    path = _STORE_PATH
    if path:
        try:
            with open(path, encoding="utf-8") as handle:
                raw = json.load(handle)
        except (OSError, ValueError):
            raw = None
        stations = raw.get("stations") if isinstance(raw, dict) else None
        if isinstance(stations, dict):
            now = time.time()
            for key, entry in stations.items():
                if not isinstance(entry, dict):
                    continue
                identity = _identity_from_payload(entry)
                proofs = entry.get("proofs")
                try:
                    saved_at = float(entry.get("saved_at") or 0.0)
                except (TypeError, ValueError):
                    saved_at = 0.0
                if identity is None or not isinstance(proofs, dict):
                    continue
                if saved_at and now - saved_at > _STORE_MAX_AGE_S:
                    continue
                clean: dict[str, float] = {}
                for model_name, timestamp in proofs.items():
                    try:
                        clean[str(model_name)] = float(timestamp)
                    except (TypeError, ValueError):
                        continue
                if clean:
                    data[str(key)] = {
                        **_identity_payload(identity),
                        "proofs": clean,
                        "saved_at": saved_at,
                    }
    _STORE_CACHE = data
    return data


def _save_locked(force: bool = False) -> None:
    global _STORE_LAST_SAVE
    path = _STORE_PATH
    if not path or _STORE_CACHE is None:
        return
    now = time.monotonic()
    if not force and now - _STORE_LAST_SAVE < _STORE_SAVE_INTERVAL_S:
        return
    _STORE_LAST_SAVE = now
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(
                {"version": 1, "stations": _STORE_CACHE},
                handle,
                ensure_ascii=False,
            )
        os.replace(tmp, path)
    except OSError:
        pass


def _hydrate(station) -> None:
    """Adopt persisted proofs when the container identity is unchanged."""
    if _STORE_PATH is None or station is None:
        return
    identity = tunnel_identity(station)
    if identity is None:
        return
    existing = getattr(station, "_client_evidence", None)
    if getattr(station, "_client_evidence_identity", None) == identity and existing:
        return
    key = _station_key(station)
    if not key:
        return
    with _STORE_LOCK:
        entry = _load_locked().get(key)
        if not entry:
            return
        stored = _identity_from_payload(entry)
        if stored is None or not _same_container(identity, stored):
            return
        proofs = dict(entry.get("proofs") or {})
        if not proofs:
            return
        merged: dict[str, float] = {}
        if getattr(station, "_client_evidence_identity", None) == identity and isinstance(existing, dict):
            merged.update(
                {
                    str(model_name): float(timestamp)
                    for model_name, timestamp in existing.items()
                }
            )
        for model_name, timestamp in proofs.items():
            merged[str(model_name)] = max(
                float(timestamp), merged.get(str(model_name), 0.0)
            )
        station._client_evidence_identity = identity
        station._client_evidence = merged


def _persist(station, identity: TunnelIdentity, proofs: dict) -> None:
    if _STORE_PATH is None:
        return
    key = _station_key(station)
    if not key:
        return
    with _STORE_LOCK:
        data = _load_locked()
        data[key] = {
            **_identity_payload(identity),
            "proofs": {
                str(model_name): float(timestamp)
                for model_name, timestamp in proofs.items()
            },
            "saved_at": time.time(),
        }
        # A proof is rare (one per tunnel/model): persist immediately so a
        # restart right after it keeps the badge honest.
        _save_locked(force=True)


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
    ts = time.time() if now is None else now
    with _STORE_LOCK:
        previous = getattr(station, "_client_evidence", {})
        proofs = dict(previous) if getattr(station, "_client_evidence_identity", None) == identity else {}
        # No age pruning: the proof lives as long as this tunnel identity. An
        # identity change (IP, container start or epoch) resets the map here and
        # is rejected again in `get`, so the badge cannot outlive its tunnel.
        proofs[str(model)] = max(ts, proofs.get(str(model), ts))
        station._client_evidence_identity = identity
        station._client_evidence = proofs
        _persist(station, identity, proofs)


def get(station, model: str, *, now: float | None = None) -> dict | None:
    _hydrate(station)
    identity = tunnel_identity(station)
    if identity is None or getattr(station, "_client_evidence_identity", None) != identity:
        return None
    timestamp = getattr(station, "_client_evidence", {}).get(model)
    if timestamp is None:
        return None
    return {"status": 200, "source": "free-client", "model": model, "at": timestamp, "egress_ip": identity.ip}


def has_valid_proof(station) -> bool:
    """True when at least one real client 200 belongs to the current tunnel.

    Used by the keep-usable guard at boot/rotation time: a proof recorded for
    an earlier IP or container start no longer counts.
    """

    _hydrate(station)
    identity = tunnel_identity(station)
    if identity is None or getattr(station, "_client_evidence_identity", None) != identity:
        return False
    return bool(getattr(station, "_client_evidence", {}) or {})
