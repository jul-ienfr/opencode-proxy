"""Runtime impersonation spec for the free leg.

``scripts/opencode_client_sync.py`` writes ``free/impersonation.json`` after
capturing the latest official client.  This module applies the volatile parts
(UA, auth fallback, tracing/session headers) to a header dict at request time.

The console credential, when present, still wins on Authorization: the spec is
the anonymous fallback and the format reference.
"""

from __future__ import annotations

import json
import secrets
import threading
from collections import OrderedDict
from pathlib import Path

SPEC_PATH = Path(__file__).resolve().parent / "impersonation.json"
CAPTURE_DIR = Path(__file__).resolve().parent / "captures"
SUPPORTED_VERSIONS = ("2.4.1", "2.3.0")
_SPEC_CACHE: dict[str, dict] = {}

#: Trace ID stable par session ; le span change à
#: chaque requête. LRU bornée pour ne pas fuir sur un proxy 24/7.
_TRACE_IDS: OrderedDict[str, str] = OrderedDict()
_TRACE_LOCK = threading.Lock()
_TRACE_MAX = 512


_SPEC_MTIME: dict[str, float] = {}


def _spec_path(version: str) -> Path:
    return SPEC_PATH if version == "2.4.1" else CAPTURE_DIR / f"{version}.json"


def load_spec(version: str | None = None) -> dict:
    ver = str(version or "2.4.1")
    if ver not in SUPPORTED_VERSIONS:
        return {}
    try:
        mtime = _spec_path(ver).stat().st_mtime
    except OSError:
        mtime = 0.0
    if ver in _SPEC_CACHE and _SPEC_MTIME.get(ver) == mtime:
        return _SPEC_CACHE[ver]
    try:
        if ver == "2.4.1":
            spec = json.loads(SPEC_PATH.read_text(encoding="utf-8"))
        else:
            capture = json.loads((CAPTURE_DIR / f"{ver}.json").read_text(encoding="utf-8"))
            spec = {
                "version": ver,
                "authorization_scheme": capture.get("authorization_scheme") or "Bearer",
                "authorization_value": capture.get("authorization_value") or "public",
                "user_agent": capture.get("user_agent") or "",
                "client": capture.get("client") or "",
                "headers": list(capture.get("headers") or []),
                "tls": capture.get("tls") or {},
            }
    except Exception:
        return {}
    _SPEC_CACHE[ver] = spec
    _SPEC_MTIME[ver] = mtime
    return spec


def _trace_ids(session: str = "") -> tuple[str, str]:
    trace = ""
    sid = str(session or "").strip()
    if sid:
        with _TRACE_LOCK:
            trace = _TRACE_IDS.get(sid, "")
            if trace:
                _TRACE_IDS.move_to_end(sid)
            else:
                trace = secrets.token_hex(16)
                _TRACE_IDS[sid] = trace
                while len(_TRACE_IDS) > _TRACE_MAX:
                    _TRACE_IDS.popitem(last=False)
    span = secrets.token_hex(8)
    return trace or secrets.token_hex(16), span


_HEADER_NAMES = {
    "authorization": "Authorization",
    "content-type": "Content-Type",
    "user-agent": "User-Agent",
    "connection": "Connection",
    "accept": "Accept",
    "host": "Host",
    "accept-encoding": "Accept-Encoding",
    "content-length": "Content-Length",
}


def apply_spec(headers: dict, session: str, version: str | None = None) -> dict:
    spec = load_spec(version)
    if not spec:
        return headers
    header_names = [str(name).strip().lower() for name in spec.get("headers") or []]
    if not header_names:
        return headers
    current = {str(name).strip().lower(): value for name, value in headers.items()}
    user_agent = str(spec.get("user_agent") or "").strip()
    if user_agent:
        current["user-agent"] = user_agent
    client = str(spec.get("client") or "").strip()
    if client:
        current["x-opencode-client"] = client
    project = str(current.get("x-opencode-project") or "").strip()
    current["x-opencode-project"] = project or "global"
    value = str(spec.get("authorization_value") or "").strip()
    if value:
        scheme = str(spec.get("authorization_scheme") or "Bearer").strip()
        current["authorization"] = f"{scheme} {value}"
    current.setdefault("content-type", "application/json")
    sid = str(session or "").strip()
    for name in (
        "x-opencode-session",
        "x-opencode-session-id",
        "x-session-affinity",
        "x-session-id",
    ):
        if name in header_names:
            current[name] = sid
    if "b3" in header_names or "traceparent" in header_names:
        trace, span = _trace_ids(sid)
        if "b3" in header_names:
            current.setdefault("b3", f"{trace}-{span}-1-{secrets.token_hex(8)}")
        if "traceparent" in header_names:
            current.setdefault("traceparent", f"00-{trace}-{span}-01")
    out: dict[str, str] = {}
    for name in header_names:
        header_value = current.get(name)
        if header_value is None or header_value == "":
            continue
        out[_HEADER_NAMES.get(name, name)] = str(header_value)
    return out
