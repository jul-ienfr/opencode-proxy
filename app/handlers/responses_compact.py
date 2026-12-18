"""[025 T023] Handler /v1/responses/compact extrait d'opencode.py.

Corps déplacé verbatim ; globales de la façade liées via
``app.handlers._runtime.get_runtime()`` (résolution À L'APPEL).
"""

from __future__ import annotations

# ruff: noqa: F821, F841  # noms de la façade injectés par le proxy runtime
from fastapi import Request

from app.handlers._runtime import get_runtime


async def responses_compact(request: Request):
    rt = get_runtime()
    AllKeysPausedError = rt.AllKeysPausedError
    JSONResponse = rt.JSONResponse
    MAX_BODY_SIZE = rt.MAX_BODY_SIZE
    Request = rt.Request
    Response = rt.Response
    UpstreamError = rt.UpstreamError
    _debug = rt._debug
    _do_request_with_retry = rt._do_request_with_retry
    _fast_id = rt._fast_id
    _get_auth_headers = rt._get_auth_headers
    _get_client_ip = rt._get_client_ip
    _json_loads = rt._json_loads
    _log = rt._log
    _openai_error = rt._openai_error
    _resp_json_or_empty = rt._resp_json_or_empty
    _route_for = rt._route_for
    app = rt.app
    get_model_config = rt.get_model_config
    get_server_compaction = rt.get_server_compaction
    time = rt.time
    """Stateless passthrough to a Responses-native provider's /compact endpoint.

    [audit 2026-10-30] Official clients call this endpoint for provider-native
    compaction. The proxy cannot fabricate the opaque item, but it can relay
    the request to the model's real ``/responses/compact`` URL and return the
    provider response unchanged (including its 4xx/5xx).
    """
    req_id = _fast_id("cmp")
    start_time = time.monotonic()
    client_ip = _get_client_ip(request)
    body_bytes = await request.body()
    if len(body_bytes) > MAX_BODY_SIZE:
        return _openai_error(413, f"Request body too large ({len(body_bytes)} bytes, max {MAX_BODY_SIZE})")
    try:
        body = _json_loads(body_bytes)
    except Exception:
        return _openai_error(400, "invalid json")
    if not isinstance(body, dict):
        return _openai_error(400, "invalid body")
    original_model = str(body.get("model") or "")
    if not bool(get_server_compaction("native_passthrough", True)):
        return _openai_error(
            400, "Native Responses compaction is disabled (server_compaction.native_passthrough=false)"
        )
    route = _route_for(original_model)
    if route is None:
        return _openai_error(404, f"Model not found: {original_model!r}")
    model_id = route["model"]
    cfg = get_model_config(model_id)
    endpoint = str(cfg.get("endpoint") or "")
    protocol = str(cfg.get("protocol") or "")
    if protocol != "openai" or "/responses" not in endpoint:
        return _openai_error(
            400,
            f"Model {original_model!r} does not support native Responses compaction",
        )
    compact_endpoint = endpoint.rstrip("/")
    if compact_endpoint.endswith("/responses"):
        compact_endpoint += "/compact"
    else:
        compact_endpoint += "/responses/compact"
    body = dict(body)
    body["model"] = model_id
    body.pop("stream", None)
    try:
        headers = _get_auth_headers("openai")
    except AllKeysPausedError:
        return _openai_error(503, "All API keys exhausted. Check your billing.")
    except Exception as exc:
        return _openai_error(503, f"No usable API key: {type(exc).__name__}")
    _log(f"  [compaction] native passthrough ? {compact_endpoint} model={model_id!r} req_id={req_id}")
    try:
        resp, _ = await _do_request_with_retry(compact_endpoint, body, headers, "openai")
    except UpstreamError as exc:
        return _openai_error(getattr(exc, "status_code", 502) or 502, str(exc))
    except Exception as exc:
        return _openai_error(502, f"Native compaction failed: {type(exc).__name__}: {exc}")
    if resp.status_code != 200:
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            media_type=resp.headers.get("content-type", "application/json"),
        )
    data = _resp_json_or_empty(resp)
    _debug(
        f"  [compaction] native done model={model_id!r} "
        f"duration_ms={(time.monotonic() - start_time) * 1000:.0f} ip={client_ip}"
    )
    return JSONResponse(status_code=200, content=data)
