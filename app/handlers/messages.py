"""[025 T023] Handler ``/v1/messages`` (+ alias ``/anthropic/v1/messages``)
extrait d'opencode.py.

Corps (avec ses générateurs imbriqués) déplacé verbatim ; les globales de la
façade sont liées via ``app.handlers._runtime.get_runtime()`` (résolution
À L'APPEL, patchs de test ``oc.*`` conservés). Routes ré-enregistrées dans la
façade.
"""

from __future__ import annotations

# ruff: noqa: F821, F841  # noms de la façade injectés par le proxy runtime
from fastapi import Request

from app.handlers._runtime import get_runtime


async def messages(request: Request):
    rt = get_runtime()
    httpx = rt.httpx
    API_BASE_FREE = rt.API_BASE_FREE
    API_KEYS = rt.API_KEYS
    AllKeysPausedError = rt.AllKeysPausedError
    ChatSseToAnthropicState = rt.ChatSseToAnthropicState
    DEBUG = rt.DEBUG
    EmptyUpstreamStream = rt.EmptyUpstreamStream
    FreeRefusal = rt.FreeRefusal
    IP_ROTATION = rt.IP_ROTATION
    JSONResponse = rt.JSONResponse
    MAX_BODY_SIZE = rt.MAX_BODY_SIZE
    Request = rt.Request
    Response = rt.Response
    ResponsesSseState = rt.ResponsesSseState
    StreamingResponse = rt.StreamingResponse
    UpstreamError = rt.UpstreamError
    _CompactionTunnelDone = rt._CompactionTunnelDone
    _FreeTunnelFailure = rt._FreeTunnelFailure
    _HAS_SYNTHETIC_REASONING_KEY = rt._HAS_SYNTHETIC_REASONING_KEY
    _SSE_ERR_ANTHROPIC = rt._SSE_ERR_ANTHROPIC
    _SSE_IDLE_TIMEOUT = rt._SSE_IDLE_TIMEOUT
    _SSE_KEEPALIVE_INTERVAL = rt._SSE_KEEPALIVE_INTERVAL
    _TOOL_NAME_MAP_KEY = rt._TOOL_NAME_MAP_KEY
    _alias_for_key = rt._alias_for_key
    _anthropic_error = rt._anthropic_error
    _anthropic_to_responses_request = rt._anthropic_to_responses_request
    _auth_window_message = rt._auth_window_message
    _buffered_compaction_stream = rt._buffered_compaction_stream
    _cached_response_headers = rt._cached_response_headers
    _can_fail_with_http_status = rt._can_fail_with_http_status
    _capture_client_anthropic_betas = rt._capture_client_anthropic_betas
    _capture_free_stream_error_body = rt._capture_free_stream_error_body
    _cb_record_failure = rt._cb_record_failure
    _cb_record_stream_success = rt._cb_record_stream_success
    _cb_should_allow = rt._cb_should_allow
    _cfg_settings = rt._cfg_settings
    _chat_to_responses_request = rt._chat_to_responses_request
    _check_datapolicy_guard = rt._check_datapolicy_guard
    _clamp_native_output_limit = rt._clamp_native_output_limit
    _classify_free_failure = rt._classify_free_failure
    _classify_upstream_error = rt._classify_upstream_error
    _compaction_summarizer_headers = rt._compaction_summarizer_headers
    _compaction_summarizer_plan_full = rt._compaction_summarizer_plan_full
    _compaction_summarizer_request = rt._compaction_summarizer_request
    _correlated_403_message = rt._correlated_403_message
    _current_client_ip = rt._current_client_ip
    _current_free_attempt = rt._current_free_attempt
    _current_user_agent = rt._current_user_agent
    _debug = rt._debug
    _deprecated_model_response = rt._deprecated_model_response
    _do_request_with_retry = rt._do_request_with_retry
    _drop_orphan_responses_input = rt._drop_orphan_responses_input
    _drop_orphan_tool_messages = rt._drop_orphan_tool_messages
    _elapsed_ms = rt._elapsed_ms
    _enforce_geo_gate = rt._enforce_geo_gate
    _estimate_input_tokens = rt._estimate_input_tokens
    _estimate_tokens = rt._estimate_tokens
    _extract_cache_creation_tokens = rt._extract_cache_creation_tokens
    _extract_cache_tokens = rt._extract_cache_tokens
    _extract_tool_names = rt._extract_tool_names
    _extract_usage_tool_names = rt._extract_usage_tool_names
    _fast_id = rt._fast_id
    _finalize_and_close_stream = rt._finalize_and_close_stream
    _find_alternative_key = rt._find_alternative_key
    _free_429_stream_decision = rt._free_429_stream_decision
    _free_admission_refused = rt._free_admission_refused
    _free_attempt_station = rt._free_attempt_station
    _free_attempts_active = rt._free_attempts_active
    _free_exception_fallback_mode = rt._free_exception_fallback_mode
    _free_fallback_bookkeep = rt._free_fallback_bookkeep
    _free_gate_diagnose = rt._free_gate_diagnose
    _free_non429_cooldown_strict = rt._free_non429_cooldown_strict
    _free_path_map = rt._free_path_map
    _free_preflight_gate = rt._free_preflight_gate
    _free_proxy_mode = rt._free_proxy_mode
    _free_refusal_response = rt._free_refusal_response
    _free_stream_refuse_bytes = rt._free_stream_refuse_bytes
    _free_usage_ip = rt._free_usage_ip
    _geo_headers = rt._geo_headers
    _get_auth_headers = rt._get_auth_headers
    _get_client_ip = rt._get_client_ip
    _handle_messages_gemini = rt._handle_messages_gemini
    _handle_web_fetch = rt._handle_web_fetch
    _handle_web_search = rt._handle_web_search
    _has_free_leg = rt._has_free_leg
    _has_usable_paid_key = rt._has_usable_paid_key
    _huge_context_verdict = rt._huge_context_verdict
    _install_client_tool_schemas = rt._install_client_tool_schemas
    _is_compaction_shape = rt._is_compaction_shape
    _is_credit_exhaustion = rt._is_credit_exhaustion
    _is_native_compaction = rt._is_native_compaction
    _is_watchdog_cancelled = rt._is_watchdog_cancelled
    _json_dumps_str = rt._json_dumps_str
    _json_loads = rt._json_loads
    _key_from_headers = rt._key_from_headers
    _key_pauser = rt._key_pauser
    _local_signature = rt._local_signature
    _log = rt._log
    _log_and_save_error = rt._log_and_save_error
    _log_free_model_usage = rt._log_free_model_usage
    _make_stream_retry_loop = rt._make_stream_retry_loop
    _mark_requested_model = rt._mark_requested_model
    _mark_stream_start = rt._mark_stream_start
    _maybe_condense = rt._maybe_condense
    _maybe_proactive_condense = rt._maybe_proactive_condense
    _note_empty_stream = rt._note_empty_stream
    _note_free_failure = rt._note_free_failure
    _note_gate_factors = rt._note_gate_factors
    _note_sse_abort = rt._note_sse_abort
    _note_station_fault = rt._note_station_fault
    _on_free_429_stream = rt._on_free_429_stream
    _open_free_stream = rt._open_free_stream
    _open_via_pool = rt._open_via_pool
    _orjson = rt._orjson
    _path_map_from_body = rt._path_map_from_body
    _pause_key_for_quota_reset = rt._pause_key_for_quota_reset
    _persist_free_400_wire = rt._persist_free_400_wire
    _record_free_completion = rt._record_free_completion
    _redact = rt._redact
    _repair_tool_arguments_prefix = rt._repair_tool_arguments_prefix
    _resolve_free_model = rt._resolve_free_model
    _resp_json_or_empty = rt._resp_json_or_empty
    _response_cache = rt._response_cache
    _response_cache_namespace = rt._response_cache_namespace
    _responses_sse_to_chat_deltas = rt._responses_sse_to_chat_deltas
    _responses_to_anthropic_response = rt._responses_to_anthropic_response
    _restore_tier_context_from_cache_headers = rt._restore_tier_context_from_cache_headers
    _route_for = rt._route_for
    _safe_client_status = rt._safe_client_status
    _sanitize_headers = rt._sanitize_headers
    _save_and_log_request = rt._save_and_log_request
    _save_request = rt._save_request
    _set_free_cooldown = rt._set_free_cooldown
    _sse = rt._sse
    _sse_pump = rt._sse_pump
    _station_attributable_fault = rt._station_attributable_fault
    _station_cooldown_seconds = rt._station_cooldown_seconds
    _stream_cache_delta = rt._stream_cache_delta
    _stream_error_response = rt._stream_error_response
    _stream_has_yielded = rt._stream_has_yielded
    _terminate_after_started = rt._terminate_after_started
    _token_lock = rt._token_lock
    _token_usage = rt._token_usage
    _truncate = rt._truncate
    _try_free_model_first = rt._try_free_model_first
    _update_token_usage = rt._update_token_usage
    _upstream_max_retries = rt._upstream_max_retries
    _warn_huge_context = rt._warn_huge_context
    _web_nondet_injected = rt._web_nondet_injected
    adapt_chat_completion = rt.adapt_chat_completion
    anthropic_to_openai = rt.anthropic_to_openai
    app = rt.app
    asyncio = rt.asyncio
    build_tool_alias_map = rt.build_tool_alias_map
    chat_sse_to_anthropic_events = rt.chat_sse_to_anthropic_events
    detect_shell_kind = rt.detect_shell_kind
    effective_free_max_attempts = rt.effective_free_max_attempts
    ensure_min_tokens = rt.ensure_min_tokens
    get_model_config = rt.get_model_config
    get_server_compaction = rt.get_server_compaction
    needs_argument_rewrite = rt.needs_argument_rewrite
    needs_shell_fallback = rt.needs_shell_fallback
    openai_to_anthropic = rt.openai_to_anthropic
    restore_tool_name = rt.restore_tool_name
    strip_synthetic_thinking = rt.strip_synthetic_thinking
    time = rt.time
    tool_call_supported = rt.tool_call_supported
    tool_call_target = rt.tool_call_target
    traceback = rt.traceback
    urllib = rt.urllib
    yaml_get = rt.yaml_get
    req_id = _fast_id("msg")
    start_time = time.monotonic()
    client_ip = _get_client_ip(request)
    _current_user_agent.set(request.headers.get("user-agent"))
    _capture_client_anthropic_betas(request.headers)
    _warn_huge_context(request)
    _current_client_ip.set(client_ip)  # [PC-16] traçabilité free-usage

    body_bytes = await request.body()
    _debug(f"  [body] read {len(body_bytes)} bytes in {(time.monotonic() - start_time) * 1000:.0f}ms")
    if len(body_bytes) > MAX_BODY_SIZE:
        _debug(f"  413: body too large ({len(body_bytes)} bytes)")
        return _anthropic_error(
            413,
            f"Request body too large ({len(body_bytes)} bytes, max {MAX_BODY_SIZE})",
            error_type="invalid_request_error",
        )

    try:
        body = _json_loads(body_bytes)
    except Exception:
        _debug("  400: invalid JSON body")
        return _anthropic_error(400, "invalid json", error_type="invalid_request_error")

    original_model = body.get("model", "")
    _mark_requested_model(original_model)
    tool_names = _extract_tool_names(body)
    request_body = body  # Capture original request before mutation
    # [2026-11-12] Outils du CLIENT indexés AVANT toute conversion free : les
    # branches non-stream plus bas réutilisent ``body`` après qu'il soit devenu
    # le corps Chat/Responses (noms officiels). Indexer ce corps-là rendait le
    # remap inopérant (``webfetch`` renvoyé brut à Claude Code).
    _client_tool_aliases = build_tool_alias_map(body.get("tools"))
    _client_shell_kind = detect_shell_kind(body)
    _install_client_tool_schemas(body)
    _debug(f"[messages] req_id={req_id} model={original_model!r} tools={tool_names} ip={client_ip}")

    # [Phase 1 compaction] Détection shape stricte sur le body ORIGINAL
    # (avant remap model / ensure_min_tokens / overrides) — sert à l'exclusion
    # du response cache, au bypass 503 et au log [compaction].
    # Borne lue LIVE (hot-reload safe) via get_server_compaction, défaut 1000.
    try:
        _min_chars = get_server_compaction("min_chars_implicit", 1000)
        _is_compaction = bool(_is_compaction_shape(body, min_chars_implicit=_min_chars))
    except Exception:
        _is_compaction = False
    _msg_count = len(body.get("messages", [])) if isinstance(body.get("messages"), list) else 0
    if _is_compaction:
        try:
            _native = bool(_is_native_compaction(body))
        except Exception:
            _native = False
        _log(
            f"  [compaction] req_id={req_id} model={original_model!r} msgs={_msg_count} body={len(body_bytes)}B "
            f"native={int(_native)}"
        )
    if DEBUG:
        _debug(f"[messages] headers={_sanitize_headers(dict(request.headers))}")
        _debug(f"[messages] body=\n{_redact(_truncate(body))}")
    route = _route_for(original_model)
    if route is None:
        _debug(f"[messages] ✗ no route found for {original_model!r}")
        _dep = _deprecated_model_response(original_model, "anthropic")
        if _dep is not None:
            return _dep
        # Parité officielle : enveloppe Anthropic sur route Anthropic
        # (le SDK lève NotFoundError typée au lieu d'un 404 brut).
        return _anthropic_error(404, f"Model not found: {original_model!r}", error_type="not_found_error")
    model_id = route["model"]
    body = _clamp_native_output_limit(body, model_id)
    cfg = get_model_config(model_id)
    endpoint = cfg["endpoint"]
    protocol = cfg["protocol"]
    _debug(f"[messages] route: {original_model!r} → {model_id} | {protocol} | endpoint={endpoint}")

    # [2026-10-25] Vrai 429 avant ouverture du flux (cf. _free_preflight_retry_after).
    # [2026-11-07] Les cooldowns courts sont attendus en interne : le client
    # desktop ne doit plus voir « Request quota exhausted » pour 20-50 s.
    if bool(body.get("stream")) and not _is_compaction:
        _pf_resp = await _free_preflight_gate(model_id, route="messages")
        if _pf_resp is not None:
            return _pf_resp

    # [V8.5] Mauvais protocole : `jev-*` et consorts ne sont pas des modèles de
    # chat, ils vivent sur `/inference/v1/systemone` (questions + state). Les
    # router vers chat/completions produisait `api_usage_error / Invalid request`
    # — indéchiffrable, et pris à tort pour une panne d'amont pendant des heures.
    # Ici on le dit, avec l'endpoint à utiliser.
    if "systemone" in (endpoint or ""):
        _log(f"  [messages] ✗ {original_model!r} est un modèle SystemOne, pas un chat")
        return _anthropic_error(
            400,
            f"Model {original_model!r} uses the SystemOne protocol "
            f"(questions/state), not chat. POST it to /v1/systemone instead.",
            error_type="invalid_request_error",
        )

    # [Compaction garde opt-in] contexte énorme : warn (log) ou deny (413
    # actionnable) AVANT l'amont. Inactif par défaut (seuils à 0).
    _huge_level, _huge_msg = _huge_context_verdict(body, body_bytes)
    if _huge_level == "deny":
        return _anthropic_error(413, _huge_msg)
    if _huge_level == "warn":
        _log(f"  [compaction] {_huge_msg} model={original_model!r}")

    body = dict(body)
    body["model"] = model_id

    # [audit 2026-10-30] Official proactive compaction trigger
    # (context_limit - buffer), stateless fallback for non-OpenCode clients.
    try:
        _pc = await _maybe_proactive_condense(
            body,
            body_bytes,
            model_id=model_id,
            endpoint=endpoint,
            protocol=protocol,
            history_api="anthropic",
            history_messages=body.get("messages"),
            request=request,
            req_id=req_id,
            forced_pool=getattr(request.state, "_geo_forced_pool", None),
        )
        if _pc:
            body["messages"] = _pc
    except Exception as _pc_err:
        _debug(f"  [compaction] proactive messages skipped: {type(_pc_err).__name__}: {_pc_err}")

    body = ensure_min_tokens(body)

    # Apply custom route overrides for thinking/effort
    thinking_override = route.get("thinking")
    if thinking_override and thinking_override != "auto":
        if not isinstance(body.get("thinking"), dict):
            body["thinking"] = {}
        body["thinking"]["type"] = thinking_override
    effort_override = route.get("effort")
    if effort_override and effort_override != "auto":
        # [Hotfix A16] ``effort`` top-level n'est pas le champ Anthropic : la
        # spec place l'effort sous ``output_config.effort``. En P1 (passthrough)
        # le champ top-level etait perdu ; en P2 c'est desormais
        # ``anthropic_to_openai`` qui lit ``output_config.effort`` (Hotfix A13).
        if not isinstance(body.get("output_config"), dict):
            body["output_config"] = {}
        body["output_config"]["effort"] = effort_override

    # Tool filtering removed — all tools are forwarded as-is

    # Handle web_search / web_fetch (v3.3)
    await _handle_web_search(body, model_id, protocol)
    await _handle_web_fetch(body, model_id, protocol)

    # Extract thinking for logging
    thinking = body.get("thinking", {})
    thinking_type = thinking.get("type", "none") if isinstance(thinking, dict) else "none"
    effort = (
        (body.get("output_config", {}).get("effort") if isinstance(body.get("output_config"), dict) else None)
        or body.get("effort")
        or (thinking.get("effort") if isinstance(thinking, dict) else None)
        or "none"
    )

    _log(
        f"→ {original_model!r} → {model_id} | {protocol} | stream={body.get('stream', False)} | "
        f"thinking={thinking_type} | effort={effort} | "
        f"ip={client_ip}"
    )

    _geo_gate = await _enforce_geo_gate(route, request, is_stream=bool(body.get("stream", False)), protocol=protocol)
    if _geo_gate is not None:
        return _geo_gate

    # Circuit breaker check
    if not _cb_should_allow(endpoint):
        _log(f"  CIRCUIT BREAKER OPEN — fast-failing request to {endpoint}")
        _cb_resp = _anthropic_error(503, "Service temporarily unavailable (circuit breaker open)")
        # Parité officielle : Retry-After réel = recovery_timeout config,
        # jamais `60` fixe qui fait attendre 4x trop si l'opérateur règle 15s.
        try:
            _cb_ra = int(float(yaml_get("circuit_breaker", "recovery_timeout", 60) or 60))
            _cb_ra = min(max(_cb_ra, 1), 600)
        except Exception:
            _cb_ra = 60
        try:
            _cb_resp.headers["Retry-After"] = str(_cb_ra)
        except Exception:
            pass
        return _cb_resp

    # ── Gemini native upstream ──────────────────────────────────
    if protocol == "gemini":
        return await _handle_messages_gemini(
            body,
            model_id=model_id,
            endpoint=endpoint,
            original_model=original_model,
            request=request,
            req_id=req_id,
            is_stream=bool(body.get("stream", False)),
            client_ip=client_ip,
            thinking_type="none",
            effort=str(body.get("reasoning_effort") or "none"),
            tool_names=tool_names,
            request_body=request_body,
        )

    # ── Anthropic pass-through ──────────────────────────────────
    if protocol == "anthropic":
        # [PLAN-raisonnement Phase D + correctif parité multi-tours] Strip
        # sélectif RÉSERVÉ à Anthropic direct : les blocs thinking signés
        # LOCALEMENT par le proxy (synthétisés depuis reasoning_content) ne lui
        # sont jamais envoyés — il valide cryptographiquement les signatures et
        # on ne lui ment pas. Vers les upstreams openai-compatibles, le texte
        # voyage tel quel en reasoning_content (parité avec l'usage direct —
        # les signatures n'y voyagent de toute façon jamais).
        try:
            _stripped_thinking = strip_synthetic_thinking(body)
            if _stripped_thinking:
                _log(
                    f"  [thinking] {_stripped_thinking} bloc(s) thinking à signature locale strippé(s) de l'historique "
                    f"(upstream "
                    f"anthropic)"
                )
        except Exception as e:
            _debug(f"  [thinking] strip_synthetic_thinking failed: {type(e).__name__}: {e}")

        is_stream = body.get("stream", False)

        # ── Free model: try BEFORE auth (free models don't need API keys) ──
        if not is_stream and _has_free_leg(model_id):
            try:
                free_result = await _try_free_model_first(
                    body,
                    {},
                    "anthropic",
                    model_id,
                    forced_pool=getattr(request.state, "_geo_forced_pool", None),
                    req_id=req_id,
                )
                if free_result is not None:
                    resp, _, _actual_model, _actual_ip = free_result
                    data = _resp_json_or_empty(resp)
                    usage = data.get("usage", {})
                    req_in = usage.get("input_tokens", 0) or usage.get("prompt_tokens", 0)
                    req_out = usage.get("output_tokens", 0) or usage.get("completion_tokens", 0)
                    req_cache = usage.get("cache_read_input_tokens", 0)
                    _update_token_usage(
                        _actual_model, req_in, req_out, req_cache, _extract_cache_creation_tokens(usage)
                    )
                    used = [b["name"] for b in data.get("content", []) if b.get("type") == "tool_use"]
                    await _save_and_log_request(
                        req_id,
                        _actual_model,
                        original_model,
                        start_time,
                        req_in,
                        req_out,
                        req_cache,
                        protocol,
                        False,
                        thinking_type,
                        effort,
                        client_ip,
                        "free (no auth)",
                        tool_names,
                        tools_used=used,
                        request_body=request_body,
                        response_body=data,
                        free_model_ip=_actual_ip,
                    )
                    return Response(content=resp.content, media_type="application/json")
            except FreeRefusal as e:
                return _free_refusal_response(e, "anthropic")
            except Exception as e:
                _debug(f"  [free] free model attempt failed: {e}")

        try:
            a_headers = _get_auth_headers("anthropic")
        except AllKeysPausedError as e:
            # If a free model exists, try streaming with empty headers before giving up
            if is_stream and _has_free_leg(model_id):

                async def anthropic_stream_free_fallback():
                    # Re-use the existing generator — it already handles free model swap
                    async for chunk in anthropic_stream({}):
                        yield chunk

                _mark_stream_start(model_id)
                return StreamingResponse(
                    _sse_pump(
                        anthropic_stream_free_fallback(),
                        on_error=_note_sse_abort,
                        error_event=_SSE_ERR_ANTHROPIC,
                        idle_timeout=_SSE_IDLE_TIMEOUT,
                    ),
                    media_type="text/event-stream",
                    headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
                )
            retry_after = int(e.retry_after) + 1
            return Response(
                content=_json_dumps_str(
                    {
                        "type": "error",
                        "error": {
                            "type": "api_error",
                            "message": f"All API keys exhausted. Retry after {retry_after}s.",
                        },
                    }
                ),
                status_code=503,
                media_type="application/json",
                headers={"Retry-After": str(retry_after)},
            )

        if not is_stream:
            # Check cache
            # [Phase 1 compaction] shape-compaction jamais cachée : un résumé
            # servi rejoué (X-Cache: HIT) boucle côté client.
            cache_key = (
                None
                if _is_compaction or _web_nondet_injected.get()
                else _response_cache.make_key(
                    body,
                    body_bytes=body_bytes,
                    namespace=_response_cache_namespace(request, model_id, endpoint, "response"),
                )
            )
            cached = _response_cache.get(cache_key) if cache_key else None
            if cached and cache_key:
                cached_body, cached_headers = cached
                _restore_tier_context_from_cache_headers(cached_headers)
                _debug(f"  cache HIT key={cache_key[:16]}… size={len(cached_body)} bytes")
                _log(f"  ← {model_id} | cache HIT")
                # Parité officielle : un HIT reste compté (l'officiel ne cache
                # jamais : 2 appels identiques = 2 usages). On rejoue le body
                # (gain latence) mais on recompte l'usage gelé pour ne pas
                # fausser dashboard/compaction. Jamais de coût nul silencieux.
                try:
                    _hit_data = _orjson.loads(cached_body) if isinstance(cached_body, (bytes, bytearray)) else {}
                    _hit_usage = _hit_data.get("usage", {}) if isinstance(_hit_data, dict) else {}
                    _hit_in = _hit_usage.get("input_tokens", 0) or _hit_usage.get("prompt_tokens", 0) or 0
                    _hit_out = _hit_usage.get("output_tokens", 0) or _hit_usage.get("completion_tokens", 0) or 0
                    # Parité stream : lire les 2 formes de cache (Anthropic +
                    # OpenAI-converti), sinon HIT sous-compte le cache_read.
                    try:
                        # `_extract_cache_tokens` est DÉJÀ importé au niveau
                        # module (l. 14027) et appelé plus loin dans CETTE
                        # fonction : un import local sous ce nom nu créerait une
                        # variable locale non liée dans les autres branches
                        # (`UnboundLocalError` mesuré en suite). L'alias préserve
                        # le global ; l'ignore typage couvre le repli `None`.
                        from app.protocol.mapping import (  # type: ignore[attr-defined]  # noqa: I001
                            _extract_cache_tokens as _hit_cache_fn,  # type: ignore[attr-defined]  # noqa: I001
                        )
                    except Exception:
                        _hit_cache_fn = None  # type: ignore[assignment]
                    if _hit_cache_fn is not None:
                        try:
                            _hit_cache = _hit_cache_fn(_hit_usage) or 0
                        except Exception:
                            _hit_cache = _hit_usage.get("cache_read_input_tokens", 0) or 0
                    else:
                        _hit_cache = _hit_usage.get("cache_read_input_tokens", 0) or 0
                    if _hit_in or _hit_out:
                        _update_token_usage(
                            model_id, _hit_in, _hit_out, _hit_cache, _extract_cache_creation_tokens(_hit_usage)
                        )
                except Exception:
                    pass
                return Response(
                    content=cached_body,
                    headers={**cached_headers, "X-Cache": "HIT"},
                    media_type="application/json",
                )
            _debug(f"  cache MISS key={cache_key[:16] if cache_key else 'none'}…")

            # Try free model first if available
            _geo_tunnel = getattr(request.state, "_geo_force_tunnel", False)
            try:
                free_result = await _try_free_model_first(
                    body,
                    a_headers,
                    "anthropic",
                    model_id,
                    forced_pool=getattr(request.state, "_geo_forced_pool", None),
                    req_id=req_id,
                )
                if free_result is not None:
                    resp, _, _actual_model, _actual_ip = free_result
                    model_id = _actual_model  # Log as free model
                elif _geo_tunnel:
                    # Axe A: geo-restricted paid → must route through tunnel station
                    async with _open_via_pool(
                        endpoint,
                        body,
                        a_headers,
                        is_stream=False,
                        forced_pool=getattr(request.state, "_geo_forced_pool", None),
                    ) as resp:
                        a_headers = dict(resp.headers)
                else:
                    resp, a_headers = await _do_request_with_retry(endpoint, body, a_headers, "anthropic")
            except FreeRefusal as e:
                return _free_refusal_response(e, "anthropic")
            except UpstreamError as e:
                _debug(f"  ✗ upstream error: {e}")
                # Parité officielle : enveloppe Anthropic, pas {"error": ...},
                # sinon le SDK ne reconnaît pas le type et ne retrye pas.
                # [G1] le type est déduit du corps (overflow → invalid_request_error,
                # pour que le client compacte) et non du fourre-tout api_error.
                _e_st, _e_type = _classify_upstream_error(e.status_code, str(e))
                return _anthropic_error(_e_st, str(e), error_type=_e_type)
            account_alias = _alias_for_key(a_headers.get("x-api-key", ""))
            if resp.status_code != 200:
                # Parité officielle : 429/529 préservés, 401/403 → 503 anti-fenêtre auth.
                # Convert 499 → 502 (upstream disconnected, non-standard code)
                status = _safe_client_status(resp.status_code)
                if resp.status_code == 429:
                    msg = "All API keys exhausted (rate limited). Try again later."
                elif resp.status_code == 401:
                    msg = "All API keys exhausted (unauthorized). Check your API keys."
                elif resp.status_code == 403:
                    # [Étape 2B — B1] DataPolicyError → message explicite avec
                    # URL d'opt-in + alias (jamais le texte région générique) ;
                    # vrai 403 région → texte région conservé.
                    # [Étape 2C — C1] corrélé free→paid par req_id (logging-only,
                    # jamais le statut HTTP) : préfixe free_status si fallback.
                    msg = _correlated_403_message(
                        _check_datapolicy_guard(resp, account_alias) or _auth_window_message(403), req_id
                    )
                elif resp.status_code == 499:
                    msg = "Upstream disconnected (499). Retrying may help."
                else:
                    msg = resp.text[:500]
                _debug(f"  ✗ upstream {resp.status_code} → client {status}: {_redact(msg, 300)}")
                await _log_and_save_error(
                    req_id,
                    model_id,
                    original_model,
                    start_time,
                    resp.status_code,
                    resp.text,
                    protocol,
                    is_stream,
                    thinking_type,
                    effort,
                    client_ip,
                    account_alias,
                    tool_names,
                    request_body=request_body,
                    response_body={"error": resp.text[:2000]},
                    # [Étape 2 — O2] jambe paid après (ou sans) free : statut upstream
                    # explicite, free_status lu depuis le ctx C1 (peek sans pop).
                    paid_status=resp.status_code,
                )
                # Pause key on credit/balance errors (400) and retry with alt key
                if resp.status_code == 400 and _is_credit_exhaustion(resp.text):
                    failed_key = a_headers.get("x-api-key", "")
                    _key_pauser.pause_key(
                        failed_key,
                        _key_pauser._max_pause,
                        f"400 credit error: {_redact(resp.text, 80)}",
                    )
                    alt = _find_alternative_key(failed_key)
                    if alt:
                        _log("  400 credit error on key, retrying with alternative key")
                        headers = {
                            "x-api-key": alt.get("api_key", ""),
                            "Content-Type": "application/json",
                            "anthropic-version": "2023-06-01",
                        }
                        try:
                            resp, headers = await _do_request_with_retry(endpoint, body, headers, "anthropic")
                            if resp.status_code == 200:
                                account_alias = _alias_for_key(headers.get("x-api-key", ""))
                            else:
                                return _anthropic_error(503, "All API keys exhausted. Check your billing.")
                        except UpstreamError as e:
                            # [G1] type déduit du corps (overflow → invalid_request_error).
                            _e_st, _e_type = _classify_upstream_error(e.status_code, str(e))
                            return _anthropic_error(_e_st, str(e), error_type=_e_type)
                # [Phase 2 compaction] condense-and-retry réactif : APRÈS le
                # credit-retry (qui reste FIRST) et AVANT le relais d'erreur
                # intacte. Fail-open total : tout échec → relais intact.
                # Non-stream uniquement, 1 retry max, jamais systemone/streaming.
                if resp.status_code == 400 and not is_stream and not _is_compaction:
                    try:
                        _cmp_cfg = get_server_compaction()
                        _cmp_on = bool(_cmp_cfg.get("enabled", False)) if isinstance(_cmp_cfg, dict) else False
                    except Exception:
                        _cmp_cfg, _cmp_on = {}, False
                    if _cmp_on:
                        try:
                            _cmp_hist = body.get("messages") if isinstance(body, dict) else None
                            _cmp_condensed = None
                            if isinstance(_cmp_hist, list) and _cmp_hist:
                                try:
                                    _ov = get_server_compaction("summarizer_model_override", None)
                                except Exception:
                                    _ov = None
                                _s_model, _s_ep, _s_proto, _s_api, _s_free, _s_seed = _compaction_summarizer_plan_full(
                                    model_id, _ov, endpoint=endpoint, protocol=protocol, api=None
                                )
                                try:
                                    _s_api = _s_api or (
                                        "responses"
                                        if "/responses" in str(_s_ep or "")
                                        else (_s_proto if _s_proto in ("anthropic", "openai") else "chat")
                                    )
                                except Exception:
                                    _s_api = "chat"
                                try:
                                    _mk = int(_cmp_cfg.get("summary_max_tokens", 2048))
                                except Exception:
                                    _mk = 2048
                                _mk = min(max(_mk, 1), 32000)
                                try:
                                    _kr = int(_cmp_cfg.get("keep_recent_pairs", 4))
                                except Exception:
                                    _kr = 4
                                try:
                                    _to = int(_cmp_cfg.get("timeout_s", 60))
                                except Exception:
                                    _to = 60
                                try:
                                    _mrk = get_server_compaction("overflow_markers", None)
                                except Exception:
                                    _mrk = None
                                try:
                                    _cmp_condensed = await _maybe_condense(
                                        _cmp_hist,
                                        status_code=resp.status_code,
                                        body_text=resp.text,
                                        model_id=_s_model,
                                        endpoint=_s_ep,
                                        protocol=_s_proto,
                                        auth_headers_fn=lambda proto, _f=_s_free, _e=_s_ep: (
                                            _compaction_summarizer_headers(_f, proto, _e)
                                        ),
                                        do_request_fn=lambda ep, b, h, pr, _f=_s_free, _s=_s_seed: (
                                            _compaction_summarizer_request(
                                                _f,
                                                ep,
                                                b,
                                                h,
                                                pr,
                                                seed=_s,
                                                forced_pool=getattr(request.state, "_geo_forced_pool", None),
                                                req_id=req_id,
                                            )
                                        ),
                                        enabled=True,
                                        summary_max_tokens=_mk,
                                        keep_recent_pairs=_kr,
                                        keep_tokens=get_server_compaction("keep_tokens", None),
                                        estimate_tokens_fn=_estimate_input_tokens,
                                        timeout_s=_to,
                                        markers=_mrk,
                                        api=_s_api,
                                        history_api=(
                                            "anthropic"
                                            if str(_s_api or "").lower() == "anthropic"
                                            else "chat"
                                        ),
                                        full_history=not _s_free,
                                        max_attempts=get_server_compaction("max_attempts", 1),
                                        keep_tail=get_server_compaction("keep_tail", True),
                                        system=body.get("system") if isinstance(body, dict) else None,
                                        tools=body.get("tools") if isinstance(body, dict) else None,
                                    )
                                except Exception:
                                    _cmp_condensed = None
                            if _cmp_condensed:
                                try:
                                    _paid_body = dict(body)
                                    _paid_body["messages"] = _cmp_condensed
                                    _paid_body["model"] = model_id
                                    # [Compaction voie unifiée] Même tunnel geo que la conversation :
                                    # paid geo-restricted → retry via pool, sinon direct.
                                    try:
                                        _cmp_tunnel = bool(getattr(request.state, "_geo_force_tunnel", False))
                                    except Exception:
                                        _cmp_tunnel = False
                                    if _cmp_tunnel:
                                        async with _open_via_pool(
                                            endpoint,
                                            _paid_body,
                                            a_headers,
                                            is_stream=False,
                                            forced_pool=getattr(request.state, "_geo_forced_pool", None),
                                        ) as _r2:
                                            _h2 = dict(_r2.headers) if getattr(_r2, "headers", None) else a_headers
                                            # _open_via_pool rend un contexte : on sort avec _r2 utilisable
                                            # (même contrat que la jambe paid normale).
                                            _r2, _h2 = _r2, _h2
                                            raise _CompactionTunnelDone(_r2, _h2)
                                    else:
                                        _r2, _h2 = await _do_request_with_retry(
                                            endpoint, _paid_body, a_headers, "anthropic"
                                        )
                                except _CompactionTunnelDone as _td:
                                    _r2, _h2 = _td.resp, _td.headers
                                except UpstreamError:
                                    _cmp_condensed = None
                                except Exception:
                                    _cmp_condensed = None
                                else:
                                    if _r2.status_code == 200:
                                        try:
                                            data = _resp_json_or_empty(_r2)
                                        except Exception:
                                            _cmp_condensed = None
                                        else:
                                            usage = data.get("usage", {}) if isinstance(data, dict) else {}
                                            req_in = usage.get("input_tokens", 0) or usage.get("prompt_tokens", 0)
                                            req_out = usage.get("output_tokens", 0) or usage.get("completion_tokens", 0)
                                            req_cache = usage.get("cache_read_input_tokens", 0)
                                            try:
                                                _update_token_usage(
                                                    model_id,
                                                    req_in,
                                                    req_out,
                                                    req_cache,
                                                    _extract_cache_creation_tokens(usage),
                                                )
                                            except Exception:
                                                pass
                                            used = (
                                                [
                                                    b["name"]
                                                    for b in data.get("content", [])
                                                    if isinstance(b, dict) and b.get("type") == "tool_use"
                                                ]
                                                if isinstance(data, dict)
                                                else []
                                            )
                                            try:
                                                await _save_and_log_request(
                                                    req_id,
                                                    model_id,
                                                    original_model,
                                                    start_time,
                                                    req_in,
                                                    req_out,
                                                    req_cache,
                                                    protocol,
                                                    is_stream,
                                                    thinking_type,
                                                    effort,
                                                    client_ip,
                                                    account_alias,
                                                    tool_names,
                                                    tools_used=used,
                                                    request_body=request_body,
                                                    response_body=data,
                                                )
                                            except Exception:
                                                pass
                                            # Jamais de put cache sur réponse condensée.
                                            return Response(
                                                content=_r2.content,
                                                headers={"X-Cache": "MISS"},
                                                media_type="application/json",
                                            )
                                    # Re-overflow ou non-200 du retry : relais intact (fail-open, 1 tentative).
                                    if _r2.status_code != 200:
                                        try:
                                            _log(
                                                f"  [compaction] condense-retry non-200={_r2.status_code} → relais "
                                                f"intact"
                                            )
                                        except Exception:
                                            pass
                                        return Response(
                                            content=_r2.content,
                                            status_code=_r2.status_code,
                                            media_type="application/json",
                                        )
                        except Exception:
                            pass
                if resp.status_code in (429, 401, 403, 529):
                    # Parité officielle : 429 → 429 rate_limit_error + Retry-After réel,
                    # 529 → 529 overloaded_error, pour que le SDK backoffe au lieu de
                    # rendre la main. 401/403 → 503 (fenêtre auth proxy, pas client).
                    # Shape-compaction : relais intact dans tous les cas.
                    _ra_p = None
                    try:
                        _ra_p = resp.headers.get("retry-after") or resp.headers.get("Retry-After")
                    except Exception:
                        _ra_p = None
                    if _is_compaction:
                        _pass_headers = {"Retry-After": _ra_p} if _ra_p else None
                        return Response(
                            content=resp.content,
                            status_code=resp.status_code,
                            media_type="application/json",
                            headers=_pass_headers,
                        )
                    if resp.status_code == 429:
                        _r429 = _anthropic_error(429, msg, error_type="rate_limit_error")
                        if _ra_p:
                            _r429.headers["Retry-After"] = str(_ra_p)
                        return _r429
                    if resp.status_code == 529:
                        _r529 = _anthropic_error(
                            529, msg or "Overloaded. Try again later.", error_type="overloaded_error"
                        )
                        if _ra_p:
                            _r529.headers["Retry-After"] = str(_ra_p)
                        return _r529
                    return _anthropic_error(503, msg)
                if resp.status_code == 499:
                    return _anthropic_error(502, msg)
                return Response(content=resp.content, status_code=resp.status_code, media_type="application/json",)
            try:
                data = _resp_json_or_empty(resp)
            except Exception:
                _debug(f"  ✗ non-JSON response from {endpoint}")
                _log(f"  UPSTREAM DECODE ERROR: non-JSON response from {endpoint}")
                return _anthropic_error(502, "Upstream returned non-JSON response")
            usage = data.get("usage", {})
            req_in = usage.get("input_tokens", 0) or usage.get("prompt_tokens", 0)
            req_out = usage.get("output_tokens", 0) or usage.get("completion_tokens", 0)
            req_cache = usage.get("cache_read_input_tokens", 0)
            _debug(f"  usage: in={req_in} out={req_out} cache={req_cache}")
            if _cfg_settings.DEBUG:
                _debug(f"  response=\n{_redact(_truncate(data))}")
            _update_token_usage(model_id, req_in, req_out, req_cache, _extract_cache_creation_tokens(usage))
            used = [b["name"] for b in data.get("content", []) if b.get("type") == "tool_use"]
            await _save_and_log_request(
                req_id,
                model_id,
                original_model,
                start_time,
                req_in,
                req_out,
                req_cache,
                protocol,
                is_stream,
                thinking_type,
                effort,
                client_ip,
                account_alias,
                tool_names,
                tools_used=used,
                request_body=request_body,
                response_body=data,
            )
            # [Phase 1 compaction] jamais de put sur shape-compaction.
            if cache_key and not _is_compaction:
                _response_cache.put(cache_key, resp.content, _cached_response_headers())
            # success headers (minimized X-Geo-*)
            _succ_geo = {}
            try:
                _pinned = bool(getattr(request.state, "_geo_pinned", False))
                _cur = getattr(request.state, "_geo_current", None)
                _geo_has = isinstance(route, dict) and isinstance(route.get("geo"), dict)
                _geo_enabled = bool(getattr(_cfg_settings, "GEO_ENABLED", False))
                if _geo_has and _geo_enabled:
                    _succ_geo = _geo_headers(route, pinned=_pinned, current_country=_cur)
            except Exception:
                pass
            return Response(
                content=resp.content,
                headers={"X-Cache": "MISS", **_succ_geo},
                media_type="application/json",
            )

        async def anthropic_stream(headers):
            nonlocal endpoint, body, model_id
            # _track_model is the model used for logging/token tracking.
            # We use a local variable instead of reassigning model_id to avoid
            # UnboundLocalError in Python 3.12+ (nonlocal + assignment conflict).
            _track_model = model_id
            _mark_requested_model(model_id)
            # Try free model for streaming: swap endpoint/model before starting stream
            free_model = _resolve_free_model(model_id)
            # [Parité protocole — défaut mesuré, lot L1/P1] État de la conversion
            # Chat→Anthropic de la jambe free (voir la bascule ci-dessous et la
            # boucle de relais) : False = relais verbatim historique.
            _free_chat_stream = False
            _free_tool_map: dict = {}
            # [2026-11-12] Index des outils CLIENT, capturé avant toute
            # conversion free : plus bas ``body`` devient le corps Chat/Responses
            # (noms officiels ``bash``/``read``/``webfetch``). Construire la map
            # depuis ce corps rendait le remap inopérant, d'où les ``webfetch``
            # bruts renvoyés à Claude Code, qui ne déclare pas cet outil.
            _client_tool_aliases = build_tool_alias_map(body.get("tools"))
            _client_shell_kind = detect_shell_kind(body)
            if free_model:
                _debug(f"  [stream] attempting free model {free_model!r} first")
                paid_endpoint = endpoint
                paid_body = dict(body)
                paid_body["model"] = model_id
                body = dict(body)
                body["model"] = free_model
                endpoint = _cfg_settings._free_endpoint_for(free_model)
                if API_BASE_FREE != _cfg_settings.API_BASE_FREE:
                    if "/responses" in endpoint:
                        endpoint = (
                            API_BASE_FREE.replace("/chat/completions", "/responses").replace(
                                "/v1/chat/completions", "/v1/responses"
                            )
                            if "/chat/completions" in API_BASE_FREE
                            else endpoint
                        )
                    else:
                        endpoint = API_BASE_FREE
                # [Parité protocole — défaut mesuré, lot L1/P1] Le modèle payant
                # déclare `protocol: anthropic` alors que son équivalent free
                # s'adresse à un endpoint /chat/completions : sans conversion, le
                # corps Anthropic partait VERBATIM vers un endpoint Chat — qui ne
                # lit pas le `system` top-level (system prompt PERDU) ni
                # `tools[].input_schema` — et les chunks `chat.completion.chunk`
                # étaient relayés bruts à un client Anthropic. Symétrique du
                # correctif non-stream de `_try_free_model_first`.
                if "/responses" not in endpoint:
                    _conv_stream_body = anthropic_to_openai({**body, "model": free_model}, free_model)
                    # Map des noms d'outils (>64 car., A8) : conservée pour le
                    # restore-retour, jamais sérialisée vers l'amont.
                    _free_tool_map = _conv_stream_body.pop(_TOOL_NAME_MAP_KEY, None) or {}
                    _conv_stream_body.pop(_HAS_SYNTHETIC_REASONING_KEY, None)
                    # L'usage en streaming Chat n'arrive que sur demande explicite
                    # (même champ que les chemins P2/P3, opencode.py:10165).
                    _conv_stream_body["stream_options"] = {"include_usage": True}
                    body = _conv_stream_body
                    _free_chat_stream = True
                _using_free = True
                _track_model = free_model
            else:
                _using_free = False
            # Defer token estimation — [v10 PLAN-commun 1.3] TTFB : l'estimation
            # tiktoken tourne en TÂCHE concurrente avec la connexion upstream ;
            # le premier yield n'attend plus le comptage. Résolue paresseusement
            # au premier besoin réel (usage upstream / finalisation).
            est_input = None

            async def _ensure_est_input():
                nonlocal est_input
                if est_input is None:
                    est_input = await asyncio.to_thread(_estimate_input_tokens, body)
                    _debug(f"  [stream] est_input={est_input}")
                    _update_token_usage(_track_model, est_input, 0, 0)
                return est_input

            _est_task = asyncio.create_task(_ensure_est_input())

            stream_in = None
            stream_out = stream_cache = 0
            started = False
            open_blocks = []
            # [P0.1] Station/IP du dernier flux ouvert : capturés à l'ouverture
            # (avant une éventuelle rotation) pour mesurer le débit réel.
            _free_done_station = None
            _free_done_ip = ""
            # [PLAN-raisonnement Patch A] thinking synthétique : accumulation
            # du contenu thinking passthrough pour pouvoir forger
            # signature_delta côté synthétique (timeout/CancelledError/EOF).
            # Passthrough nominal : sig upstream authentique déjà forwardée.
            # Mais si passthrough tronqué brutalement, le client a encore un
            # content_block_start thinking ouvert sans signature_delta — il
            # l'abandonne au tour suivant. On capture donc ici l'index +
            # accumulateur pour pouvoir injecter signature_delta via
            # _terminate_after_started(thinking_idx, thinking_sig).
            thinking_block_idx = None
            thinking_acc = ""
            _yielded = False
            stop_reason = "end_turn"
            emitted_finish = False
            # [FIX corps vide] Sur le chemin P1, les octets amont partent au client AVANT
            # que `started` soit positionné (relais brut 9617 / conversion Chat→Anthropic
            # 9644, alors que `started = True` n'arrive qu'à 9676 sur le `message_start`
            # parsé). `started` ne peut donc PAS servir de test « rien n'a été émis » :
            # ce drapeau est posé après chaque yield réel et reste la seule preuve fiable.
            _bytes_flushed = False
            _handle_429 = _make_stream_retry_loop("anthropic")
            _geo_tunnel = getattr(request.state, "_geo_force_tunnel", False)
            _free_forced_pool = getattr(request.state, "_geo_forced_pool", None)
            # [G2] budget centralisé ; le plancher len(API_KEYS) ci-dessous
            # protège la jambe free (lot I3) quel que soit le réglage.
            _free_bound = _upstream_max_retries()
            _free_bound = max(_free_bound, len(API_KEYS))
            if _using_free and _free_attempts_active(_free_forced_pool):
                # [plan 19/08 §1] free multi-attempt: extra free strikes on
                # fresh stations; paid retry budget preserved
                # (max_free_attempts=1 ⇒ exact legacy behaviour).
                _free_bound += max(0, effective_free_max_attempts(_free_forced_pool) - 1)
            # [E1 perf] hoisté hors de la boucle par chunk (dict lookups/chunk sinon)
            _line_buf_max = yaml_get("streaming", "line_buffer_max", 1_000_000)
            for _attempt in range(_free_bound):
                used_tools = []  # Reset on each retry attempt
                _line_buf = ""  # fresh per attempt — avoids stale truncated data: re-parse
                if _cfg_settings.DEBUG:
                    _debug(f"  [stream] attempt {_attempt + 1}/{_free_bound}")
                try:
                    # Axe A: geo-restricted paid streaming → route through tunnel station
                    _stream_ctx = (
                        _open_via_pool(endpoint, body, headers, is_stream=True, forced_pool=_free_forced_pool)
                        if _geo_tunnel
                        else _open_free_stream(
                            endpoint,
                            body,
                            headers,
                            _using_free,
                            count_request=(_attempt == 0),
                            fresh_station=(_attempt > 0 and _using_free),
                            direct_fallback=(
                                _free_proxy_mode() == "direct"
                                and (
                                    _free_exception_fallback_mode() != "station-first"
                                    or _attempt + 1 >= effective_free_max_attempts(_free_forced_pool)
                                )
                            ),
                            forced_pool=_free_forced_pool,
                        )
                    )
                    async with _stream_ctx as resp:
                        _debug(f"  [stream] connected status={resp.status_code}")
                        if _using_free:
                            try:
                                _free_done_station = _free_attempt_station() or (
                                    resp._ttfb_ctx[0] if getattr(resp, "_ttfb_ctx", None) else None
                                )
                                _free_done_ip = str(
                                    (_current_free_attempt.get() or {}).get("ip")
                                    or getattr(resp, "_free_ip", "")
                                    or ""
                                )
                            except Exception:
                                pass
                        else:
                            # La dernière tentative est payante : ne pas attribuer
                            # son débit à la dernière station free vue.
                            _free_done_station = None
                            _free_done_ip = ""
                        if resp.status_code != 200:
                            if _using_free and _free_admission_refused(resp):
                                _log("  FREE admission saturated — refus immédiat " "(no retry, no paid)")
                                yield await _free_stream_refuse_bytes(
                                    resp,
                                    req_id,
                                    free_model,
                                    original_model,
                                    start_time,
                                    protocol,
                                    thinking_type,
                                    effort,
                                    client_ip,
                                    tool_names,
                                    request_body,
                                    client_protocol="anthropic",
                                )
                                return
                            if _using_free:
                                # Free endpoint non-200 (429 quota, 5xx...) → cooldown
                                # the free model, fall back to paid. Never pauses PAID
                                # keys: a status from the free endpoint says nothing
                                # about the paid account (CRITIC(2)/CRITIC(3)).
                                #
                                # [V6.3.1] Classer AVANT d'agir : un 403 « forme de
                                # requête » ne se répare pas en tournant la station,
                                # alors qu'un 429 oui. Sans cette mesure, les deux
                                # déclenchaient la même rotation.
                                try:
                                    _ff_body = ""
                                    try:
                                        _ff_body = (resp.text or "")[:2000]
                                    except Exception:
                                        _ff_body = ""
                                    _ff_kind = _classify_free_failure(resp.status_code, _ff_body)
                                    _note_free_failure(_ff_kind)
                                    _debug(f"  [free-failure] kind={_ff_kind} status={resp.status_code}")
                                    if _ff_kind == "gate":
                                        # [V6.1.2] Un 403 dit qu'un facteur a
                                        # refusé, jamais lequel. On interroge la
                                        # théorie (testée facteur par facteur)
                                        # sur les en-têtes et le corps RÉELLEMENT
                                        # partis : c'est la seule mesure qui
                                        # distingue « l'IP est mauvaise » de
                                        # « le corps n'a pas la forme ».
                                        try:
                                            _gate_verdict = _free_gate_diagnose(headers, body, egress="rejected")
                                            _note_gate_factors(_gate_verdict.failed_factors)
                                            _debug(f"  [gate] facteurs={_gate_verdict.as_log()}")
                                            # [V6.3.2] Mettre la station de côté
                                            # SEULEMENT si la sortie est en cause.
                                            # Un refus de forme (body/identity)
                                            # échouerait sur les cinq stations :
                                            # on ne consomme pas de rotation pour ça.
                                            _station_fault = _station_attributable_fault(_gate_verdict.failed_factors)
                                            if _station_fault:
                                                _fault_station = _free_attempt_station()
                                                if _fault_station is None:
                                                    # Hors contexte de tentative : on compte
                                                    # la panne, on n'écarte aucune station.
                                                    _note_station_fault("?", _station_fault)
                                                else:
                                                    _note_station_fault(
                                                        getattr(
                                                            _fault_station,
                                                            "station",
                                                            getattr(_fault_station, "index", _fault_station),
                                                        ),
                                                        _station_fault,
                                                    )
                                                    _bench = _station_cooldown_seconds(_station_fault)
                                                    try:
                                                        _set_free_cooldown(free_model, _bench, _fault_station)
                                                    except Exception:
                                                        pass
                                                    _log(
                                                        f"  FREE {free_model!r} station écartée {_bench:.0f}s "
                                                        f"({_station_fault}) — les autres continuent"
                                                    )
                                        except Exception:
                                            pass
                                except Exception:
                                    pass
                                if resp.status_code == 429:
                                    _decision, _refuse = await _free_429_stream_decision(
                                        free_model,
                                        resp,
                                        _attempt,
                                        _free_forced_pool,
                                        model_id,
                                    )
                                    if _decision == "retry_free":
                                        if _stream_has_yielded(started, open_blocks, stream_out, _line_buf):
                                            _cb_record_failure(endpoint)
                                            _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                                            async for ev in _terminate_after_started(
                                                open_blocks,
                                                stream_out,
                                                thinking_idx=thinking_block_idx,
                                                thinking_sig=_local_signature(thinking_acc)
                                                if thinking_block_idx is not None and thinking_acc
                                                else "",
                                            ):
                                                yield ev
                                            return
                                        continue
                                else:
                                    # C1a : 400/5xx free → retry station fraîche tant que
                                    # le budget free n'est pas épuisé (miroir non-stream).
                                    if _attempt + 1 < effective_free_max_attempts(_free_forced_pool):
                                        if _stream_has_yielded(started, open_blocks, stream_out, _line_buf):
                                            _cb_record_failure(endpoint)
                                            _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                                            async for ev in _terminate_after_started(
                                                open_blocks,
                                                stream_out,
                                                thinking_idx=thinking_block_idx,
                                                thinking_sig=_local_signature(thinking_acc)
                                                if thinking_block_idx is not None and thinking_acc
                                                else "",
                                            ):
                                                yield ev
                                            return
                                        _log(
                                            f"  FREE {free_model!r} non-429 ({resp.status_code}) → retry station "
                                            f"fraîche (essai "
                                            f"{_attempt + 2}/{effective_free_max_attempts(_free_forced_pool)})"
                                        )
                                        _log_free_model_usage(
                                            model_id,
                                            free_model,
                                            "free (no auth)",
                                            "free (no auth)",
                                            resp.status_code,
                                            ip=_free_usage_ip(),
                                        )
                                        continue
                                    _refuse, _refuse_bytes = await _free_non429_cooldown_strict(
                                        resp,
                                        free_model,
                                        req_id,
                                        original_model,
                                        start_time,
                                        protocol,
                                        thinking_type,
                                        effort,
                                        client_ip,
                                        tool_names,
                                        request_body,
                                        "stream",
                                        client_protocol="anthropic",
                                    )
                                    if _refuse:
                                        yield _refuse_bytes
                                        return
                                body = paid_body
                                endpoint = paid_endpoint
                                _using_free = False
                                _track_model = model_id
                                _free_fallback_bookkeep(
                                    req_id, free_model, resp.status_code, _track_model, "stream", refused=_refuse
                                )
                                if _refuse:
                                    yield await _free_stream_refuse_bytes(
                                        resp,
                                        req_id,
                                        free_model,
                                        original_model,
                                        start_time,
                                        protocol,
                                        thinking_type,
                                        effort,
                                        client_ip,
                                        tool_names,
                                        request_body,
                                        client_protocol="anthropic",
                                    )
                                    return
                                continue
                            headers, should_retry = await _handle_429(
                                headers,
                                resp.status_code,
                                _attempt,
                                resp.headers,
                                (await resp.aread()) if resp.status_code == 403 else None,
                                model_id,
                            )
                            if should_retry:
                                _debug("  [stream] 429 retry, key swapped")
                                if _stream_has_yielded(started, open_blocks, stream_out, _line_buf):
                                    _cb_record_failure(endpoint)
                                    _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                                    async for ev in _terminate_after_started(
                                        open_blocks,
                                        stream_out,
                                        thinking_idx=thinking_block_idx,
                                        thinking_sig=_local_signature(thinking_acc)
                                        if thinking_block_idx is not None and thinking_acc
                                        else "",
                                    ):
                                        yield ev
                                    return
                                continue
                            if resp.status_code == 499:
                                wait = 1.0 * (2**_attempt)
                                _debug(f"  [stream] upstream 499, retrying in {wait:.1f}s (attempt {_attempt + 1})")
                                await asyncio.sleep(wait)
                                if _stream_has_yielded(started, open_blocks, stream_out, _line_buf):
                                    _cb_record_failure(endpoint)
                                    _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                                    async for ev in _terminate_after_started(
                                        open_blocks,
                                        stream_out,
                                        thinking_idx=thinking_block_idx,
                                        thinking_sig=_local_signature(thinking_acc)
                                        if thinking_block_idx is not None and thinking_acc
                                        else "",
                                    ):
                                        yield ev
                                    return
                                continue
                            err = await resp.aread()
                            # Pause key on credit/balance errors (400)
                            if resp.status_code == 400 and _is_credit_exhaustion(err.decode(errors="ignore")):
                                failed_key = headers.get("x-api-key", "")
                                _key_pauser.pause_key(failed_key, _key_pauser._max_pause, "400 credit error")
                                alt = _find_alternative_key(failed_key)
                                if alt:
                                    _log("  400 credit error on key, retrying with alternative key")
                                    headers = {
                                        "x-api-key": alt.get("api_key", ""),
                                        "Content-Type": "application/json",
                                        "anthropic-version": "2023-06-01",
                                    }
                                    if _stream_has_yielded(started, open_blocks, stream_out, _line_buf):
                                        _cb_record_failure(endpoint)
                                        _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                                        async for ev in _terminate_after_started(
                                            open_blocks,
                                            stream_out,
                                            thinking_idx=thinking_block_idx,
                                            thinking_sig=_local_signature(thinking_acc)
                                            if thinking_block_idx is not None and thinking_acc
                                            else "",
                                        ):
                                            yield ev
                                        return
                                    continue
                            ak = _alias_for_key(headers.get("x-api-key", ""))
                            # [Étape 2B — B1] 403 DataPolicyError → message
                            # explicite (URL opt-in + alias) ; vrai 403 → région.
                            _dp_guard = _check_datapolicy_guard(resp, ak)
                            _debug(f"  [stream] error {resp.status_code}: {_redact(err, 300)}")
                            # Log 401 body specifically for key diagnosis
                            if resp.status_code == 401:
                                _debug(f"  [auth] 401 response body: {_redact(err, 500)}")
                            # Convert 429/401/403 → 503 to avoid Claude Code auth window
                            # (statut normalisé inutile ici : HTTP déjà 200 en streaming,
                            # seul err_msg atteint le client)
                            # [Phase 1 compaction] shape-compaction : relayer statut
                            # + body upstream intacts (overflow reconnaissable).
                            if _is_compaction:
                                err_msg = f"HTTP {resp.status_code}: {err.decode('utf-8', errors='replace')[:500]}"
                            elif resp.status_code == 429:
                                err_msg = "All API keys exhausted (rate limited). Try again later."
                            elif resp.status_code in (401, 403):
                                # [Étape 2C — C1] corrélé free→paid par req_id : préfixe free_status si fallback.
                                err_msg = _correlated_403_message(
                                    (_dp_guard if resp.status_code == 403 else None)
                                    or _auth_window_message(resp.status_code),
                                    req_id,
                                )
                            else:
                                err_msg = f"HTTP {resp.status_code}: {err.decode('utf-8', errors='replace')[:200]}"
                            # Parité officielle : typer l'event stream comme le non-stream
                            # (rate_limit/overloaded au lieu de api_error générique),
                            # sinon le SDK ne backoffe jamais sur les flux longs.
                            try:
                                _et = (
                                    "rate_limit_error"
                                    if resp.status_code == 429
                                    else "overloaded_error"
                                    if resp.status_code == 529
                                    else "api_error"
                                )
                            except Exception:
                                _et = "api_error"
                            error_payload = {"type": "error", "error": {"type": _et, "message": err_msg},}
                            # DB/console gardent le vrai statut upstream (resp.status_code)
                            yield await _stream_error_response(
                                req_id,
                                _track_model,
                                original_model,
                                start_time,
                                resp.status_code,
                                err,
                                protocol,
                                thinking_type,
                                effort,
                                client_ip,
                                ak,
                                tool_names,
                                error_payload,
                                request_body=request_body,
                                # [Étape 2 — O2] jambe paid après (ou sans) free :
                                # statut upstream explicite, free_status lu depuis
                                # le ctx C1 (peek sans pop).
                                paid_status=resp.status_code,
                                client_protocol="anthropic",
                            )
                            return
                        _conv_state = None
                        _conv_buf = ""
                        # Parité officielle : keepalive ping + borne idle sur le chemin
                        # natif (avant : aucun ping ni idle_timeout ici, flux long sans
                        # keepalive applicatif). La pompe n'injecte que des events
                        # valides Anthropic (`ping`/`error`) relayés tels quels.
                        _pump = _sse_pump(
                            resp.aiter_bytes(),
                            ping_interval=_SSE_KEEPALIVE_INTERVAL,
                            coalesce_max=0,
                            on_error=_note_sse_abort,
                            error_event=_SSE_ERR_ANTHROPIC,
                            idle_timeout=_SSE_IDLE_TIMEOUT or None,
                        )
                        async for chunk in _pump:
                            if chunk.startswith(b"event: ping"):
                                yield chunk
                                continue
                            if chunk.startswith(b"event: error"):
                                yield chunk
                                _bytes_flushed = True
                                _out_text = chunk.decode("utf-8", errors="replace")
                                break
                            if not _free_chat_stream:
                                yield chunk
                                _bytes_flushed = True
                                _out_text = chunk.decode("utf-8", errors="replace")
                            else:
                                # [Parité protocole — défaut mesuré, lot L1/P1] Le
                                # flux amont est du Chat : on le convertit en
                                # événements Anthropic avant de le rendre, pour que
                                # le client reçoive le contrat SSE de son protocole
                                # (et non des `chat.completion.chunk`). Effet
                                # secondaire voulu : le suivi de tokens ci-dessous,
                                # qui ne lit que des types Anthropic, redevient
                                # opérant sur cette jambe.
                                if _conv_state is None:
                                    # [B1] l'estimation a tourné en parallèle de la
                                    # connexion amont — résolue ici sans coût TTFB
                                    # (même schéma que le chemin P2).
                                    _conv_state = ChatSseToAnthropicState(
                                        model=original_model,
                                        tool_name_map=_free_tool_map,
                                        input_tokens_estimate=await _ensure_est_input() or 0,
                                        tool_aliases=_client_tool_aliases,
                                        shell_kind=_client_shell_kind,
                                    )
                                _conv_buf += chunk.decode("utf-8", errors="replace")
                                _conv_out: list[str] = []
                                while "\n" in _conv_buf:
                                    _conv_line, _conv_buf = _conv_buf.split("\n", 1)
                                    _conv_out.extend(chat_sse_to_anthropic_events(_conv_line, state=_conv_state))
                                _out_text = "".join(_conv_out)
                                if _out_text:
                                    yield _out_text.encode("utf-8")
                                    _bytes_flushed = True
                            _line_buf += _out_text
                            if len(_line_buf) > _line_buf_max:
                                # Truncate on newline boundary to avoid splitting JSON (fix truncation mid-JSON)
                                _keep = 1000
                                _tail = _line_buf[-_keep:]
                                _nl = _tail.find("\n")
                                if _nl != -1:
                                    _line_buf = _tail[_nl + 1 :]
                                else:
                                    _debug(f"  [stream] line_buf truncated mid-JSON (no newline in last {_keep})")
                                    _line_buf = _tail
                            while "\n" in _line_buf:
                                line, _line_buf = _line_buf.split("\n", 1)
                                line = line.strip()
                                if not line.startswith("data:"):
                                    continue
                                data_str = line[5:].strip()
                                if data_str == "[DONE]":
                                    _debug("  [stream] [DONE] received")
                                    continue
                                try:
                                    event = _json_loads(data_str)
                                except Exception:
                                    continue
                                etype = event.get("type", "")
                                if etype == "message_start":
                                    usage = event.get("message", {}).get("usage", {})
                                    stream_in = usage.get("input_tokens")
                                    _debug(
                                        f"  [stream] message_start: input_tokens={stream_in} "
                                        f"cache_read={usage.get('cache_read_input_tokens', 0)}"
                                    )
                                    started = True
                                    stream_cache = usage.get("cache_read_input_tokens", 0)
                                    # Consolidated: single lock acquisition for input + cache update
                                    if stream_in is not None or stream_cache:
                                        try:
                                            # [E4 perf] l'await reste HORS du
                                            # threading.Lock — un await sous
                                            # verrou bloquant peut geler le loop.
                                            est_input = await _est_task
                                            with _token_lock:
                                                if stream_in is not None:
                                                    _token_usage[_track_model]["input"] += stream_in - est_input
                                                if stream_cache:
                                                    _token_usage[_track_model]["cache"] += stream_cache
                                        except Exception as e:
                                            _debug(f"  ✗ token rollback failed: {type(e).__name__}: {e}")
                                elif etype == "content_block_start":
                                    block = event.get("content_block", {})
                                    _debug(
                                        f"  [stream] content_block_start: type={block.get('type')} "
                                        f"name={block.get('name', '')} "
                                        f"index={event.get('index')}"
                                    )
                                    if block.get("type") == "tool_use" and block.get("name"):
                                        used_tools.append(block["name"])
                                    open_blocks.append(event.get("index"))
                                    if block.get("type") == "thinking":
                                        thinking_block_idx = event.get("index")
                                        thinking_acc = ""
                                elif etype == "content_block_delta":
                                    # Accumulate thinking deltas for synthetic termination signature
                                    _delta = event.get("delta", {})
                                    if _delta.get("type") == "thinking_delta" and thinking_block_idx is not None:
                                        thinking_acc += _delta.get("thinking", "") or ""
                                elif etype == "content_block_stop":
                                    idx = event.get("index")
                                    _debug(f"  [stream] content_block_stop: index={idx}")
                                    if idx in open_blocks:
                                        open_blocks.remove(idx)
                                    if idx == thinking_block_idx:
                                        thinking_block_idx = None
                                        thinking_acc = ""
                                elif etype == "message_delta":
                                    usage = event.get("usage", {})
                                    stream_out = usage.get("output_tokens", 0)
                                    stop_reason = event.get("delta", {}).get("stop_reason", stop_reason)
                                    # [F2] Le vrai chiffre de cache arrive SOUVENT
                                    # ici et pas au `message_start` : l'API
                                    # Anthropic rend 0 au start et le chiffre réel
                                    # au delta final. Même chose sur la jambe free
                                    # convertie — notre convertisseur porte le cache
                                    # dans le `message_delta` qu'il émet. Sans cette
                                    # lecture, la DB affichait 0 là où le client
                                    # affichait le bon nombre.
                                    # ÉCRASEMENT, jamais addition : plusieurs
                                    # gateways répètent un `usage` cumulatif au
                                    # delta, l'addition le compterait deux fois.
                                    _md_cache = _stream_cache_delta(usage, stream_cache)
                                    if _md_cache is not None:
                                        _md_new, _md_delta = _md_cache
                                        # Le total cumulé suit l'écrasement par la
                                        # DIFFÉRENCE : ce qui a déjà été porté au
                                        # crédit au `message_start` est déduit, donc
                                        # un `usage` cumulatif n'est compté qu'une fois.
                                        try:
                                            with _token_lock:
                                                _token_usage[_track_model]["cache"] += _md_delta
                                        except Exception as e:
                                            _debug(f"  ✗ token cache rollback failed: {type(e).__name__}: {e}")
                                        _debug(f"  [stream] message_delta: cache {stream_cache} -> {_md_new}")
                                        stream_cache = _md_new
                                    _debug(
                                        f"  [stream] message_delta: stop_reason={stop_reason} "
                                        f"output_tokens={stream_out}"
                                    )
                                elif etype == "message_stop":
                                    emitted_finish = True
                                    _debug("  [stream] message_stop received → emitted_finish=True")
                        # [Parité protocole — défaut mesuré, lot L1/P1] Vidage de
                        # fin de flux pour la jambe free convertie : une dernière
                        # ligne restée sans newline, puis la clôture Anthropic si
                        # l'amont Chat s'est tu sans `[DONE]` — sans quoi le client
                        # resterait sans `message_stop`.
                        if _conv_state is not None:
                            _conv_tail: list[str] = []
                            if _conv_buf.strip():
                                _conv_tail.extend(chat_sse_to_anthropic_events(_conv_buf, state=_conv_state))
                            _conv_tail.extend(chat_sse_to_anthropic_events("data: [DONE]", state=_conv_state))
                            if _conv_tail:
                                _conv_tail_text = "".join(_conv_tail)
                                # Le suivi de tokens ne lit que `_line_buf` : il doit
                                # voir la clôture convertie (usage final compris).
                                _line_buf += _conv_tail_text
                                yield _conv_tail_text.encode("utf-8")
                            if _conv_state.finished:
                                # La clôture a bien été émise : le garde de
                                # troncature ci-dessous ne doit pas en synthétiser
                                # une seconde.
                                emitted_finish = True
                        # After stream ends, handle truncated stream (EOF without message_stop)
                        # Check remaining buffer for a final event before synthesis
                        if _line_buf.strip() and not emitted_finish:
                            _rem = _line_buf.strip()
                            if _rem.startswith("data:"):
                                _rem = _rem[5:].strip()
                            try:
                                _ev = _json_loads(_rem)
                                if isinstance(_ev, dict) and _ev.get("type") in ("message_stop", "message_delta",):
                                    # If we have a buffered final event, consider it emitted
                                    if _ev.get("type") == "message_stop" or _ev.get("delta", {}).get("stop_reason"):
                                        emitted_finish = True
                            except Exception:
                                pass
                        # After stream ends, apply final output token count
                        if stream_out:
                            try:
                                with _token_lock:
                                    _token_usage[_track_model]["output"] += stream_out
                            except Exception:
                                pass
                        _cb_record_stream_success(endpoint, est_input, stream_out, used_tools)
                except asyncio.CancelledError:
                    # [plan 18/08 §am.22/piège 19] a free stream cancelled by the
                    # watchdog (egress_dead CONFIRMED on its station) IS a network
                    # failure of that tunnel — redirect into the failover: the
                    # (_attempt>0) re-entry runs fresh_station=True →
                    # on_disconnect_retry → the bad-marked dead station is
                    # excluded, the retry lands on another station (or direct).
                    # Genuine client disconnects arrive the same way (uvicorn
                    # cancels the request task), but their tasks were never
                    # registered → re-raised unchanged. Attempts exhausted →
                    # honest error (client-side retry) instead of a dead re-strike.
                    st = _free_attempt_station()
                    if st is not None and _attempt == 0 and _is_watchdog_cancelled(st):
                        _debug(
                            f"  ⟳ stream watchdog-cancelled (dead tunnel, station {getattr(st, '_station', '?')}) — "
                            f"failover "
                            f"retry"
                        )
                        _log("  FREE STREAM on confirmed-dead tunnel cancelled → switching station")
                        if _stream_has_yielded(started, open_blocks, stream_out, _line_buf):
                            _cb_record_failure(endpoint)
                            _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                            async for ev in _terminate_after_started(
                                open_blocks,
                                stream_out,
                                thinking_idx=thinking_block_idx,
                                thinking_sig=_local_signature(thinking_acc)
                                if thinking_block_idx is not None and thinking_acc
                                else "",
                            ):
                                yield ev
                            return
                        continue
                    raise
                except _FreeTunnelFailure as ftf:
                    # [plan 19/08 §2] station-first: dead tunnel → retry free
                    # on a FRESH station (fresh IP = fresh quota) before any
                    # direct residential fallback. _using_free stays True →
                    # next attempt re-enters free with fresh_station=True
                    # (bad-mark → exclusion of the dead station).
                    _cb_record_failure(endpoint)  # Record failure for circuit breaker
                    _log(
                        f"  FREE STREAM via station {getattr(ftf.station, '_station', '?')} tunnel FAILED "
                        f"({ftf.cause}) → retry station "
                        f"fraîche"
                    )
                    if _stream_has_yielded(started, open_blocks, stream_out, _line_buf):
                        _cb_record_failure(endpoint)
                        _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                        async for ev in _terminate_after_started(
                            open_blocks,
                            stream_out,
                            thinking_idx=thinking_block_idx,
                            thinking_sig=_local_signature(thinking_acc)
                            if thinking_block_idx is not None and thinking_acc
                            else "",
                        ):
                            yield ev
                        return
                    continue
                except Exception as e:
                    _cb_record_failure(endpoint)  # Record failure for circuit breaker
                    ak = _alias_for_key(headers.get("x-api-key", "")) if headers else ""
                    _debug(f"  [stream] exception on attempt {_attempt + 1}: {type(e).__name__}: {e}")
                    _log(f"  ERROR stream (attempt {_attempt + 1}): {type(e).__name__}: {e}")
                    if _attempt == 0:
                        # Network errors (server disconnect, timeout) → retry with same key first
                        _is_network_error = (
                            isinstance(e, (httpx.RemoteProtocolError, httpx.ReadError, ConnectionError, OSError,),)
                            or "disconnected" in str(e).lower()
                        )
                        if _is_network_error:
                            _debug("  ⟳ stream retry (network error, same key)")
                            _log("  Retrying stream (network error, same key)")
                            await asyncio.sleep(1.0)
                            if _stream_has_yielded(started, open_blocks, stream_out, _line_buf):
                                _cb_record_failure(endpoint)
                                _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                                async for ev in _terminate_after_started(
                                    open_blocks,
                                    stream_out,
                                    thinking_idx=thinking_block_idx,
                                    thinking_sig=_local_signature(thinking_acc)
                                    if thinking_block_idx is not None and thinking_acc
                                    else "",
                                ):
                                    yield ev
                                return
                            continue
                        # Auth/quota errors → try alternative key
                        failed_key = _key_from_headers(headers, "anthropic")
                        if not _key_pauser.is_paused(failed_key):
                            try:
                                await _pause_key_for_quota_reset(failed_key)
                            except Exception:
                                _default_pause = float(yaml_get("key_pause", "default_pause", 60))
                                _key_pauser.pause_key(failed_key, _default_pause, "stream exception")
                        alt = _find_alternative_key(failed_key)
                        if alt:
                            _debug(f"  ⟳ stream retry with alt key: alias={alt.get('alias', '?')}")
                            _log(f"  Retrying stream with alternative key: {alt.get('alias', '?')}")
                            headers = _get_auth_headers("anthropic", entry=alt)
                        if _stream_has_yielded(started, open_blocks, stream_out, _line_buf):
                            _cb_record_failure(endpoint)
                            _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                            async for ev in _terminate_after_started(
                                open_blocks,
                                stream_out,
                                thinking_idx=thinking_block_idx,
                                thinking_sig=_local_signature(thinking_acc)
                                if thinking_block_idx is not None and thinking_acc
                                else "",
                            ):
                                yield ev
                            return
                        continue
                    # Consolidated: single lock acquisition for error-path token adjustments
                    if stream_in is None or stream_out:
                        try:
                            with _token_lock:
                                if stream_in is None:
                                    est_input = await _est_task
                                    _token_usage[_track_model]["input"] -= est_input
                                if stream_out:
                                    _token_usage[_track_model]["output"] += stream_out
                        except Exception as e:
                            _debug(f"  ✗ token rollback failed: {type(e).__name__}: {e}")
                    est_input = await _est_task
                    if _using_free and _free_done_station is not None:
                        _record_free_completion(
                            _free_done_station,
                            _free_done_ip,
                            _elapsed_ms(start_time),
                            stream_out or 0,
                            success=False,
                            stop_reason="error",
                        )
                    await _save_request(
                        req_id,
                        _track_model,
                        original_model,
                        _elapsed_ms(start_time),
                        stream_in if stream_in is not None else est_input,
                        stream_out,
                        stream_cache,
                        success=False,
                        error=str(e),
                        protocol=protocol,
                        is_stream=True,
                        thinking=thinking_type,
                        effort=effort,
                        client_ip=client_ip,
                        account_alias=ak,
                        tools=tool_names,
                        tools_used=used_tools if used_tools else None,
                        request_body=request_body,
                    )
                    if started or _bytes_flushed:
                        # [FIX trou] `started` n'est posé qu'au parse de `message_start`,
                        # alors que les octets amont sont relayés VERBATIM avant ce parse :
                        # `_bytes_flushed=True` avec `started=False` est un état réel. La
                        # garde `if started:` seule laissait alors ce cas SANS terminal.
                        # [Patch A] synthetic thinking termination: signature_delta before stop
                        for idx in list(open_blocks):
                            if thinking_block_idx is not None and idx == thinking_block_idx and thinking_acc:
                                yield _sse(
                                    "content_block_delta",
                                    {
                                        "type": "content_block_delta",
                                        "index": idx,
                                        "delta": {
                                            "type": "signature_delta",
                                            "signature": _local_signature(thinking_acc),
                                        },
                                    },
                                )
                            yield _sse("content_block_stop", {"type": "content_block_stop", "index": idx})
                        yield _sse(
                            "message_delta",
                            {
                                "type": "message_delta",
                                "delta": {"stop_reason": "error"},
                                "usage": {"output_tokens": stream_out},
                            },
                        )
                        yield _sse("message_stop", {"type": "message_stop"})
                    else:
                        # [FIX trou] Rien n'est parti (ni `message_start` parsé, ni octet
                        # relayé) : sans ce cas, le flux se terminait VIDE et sans le
                        # moindre terminal. On émet une erreur explicite.
                        #
                        # [V5.1] Rien n'étant parti, les en-têtes ne sont pas envoyés :
                        # le statut est encore libre, donc on LÈVE (502) au lieu
                        # d'écrire l'erreur dans un 200. C'est ce chemin que le test
                        # comportemental a révélé : les deux gardes « flux vide »
                        # ne couvraient pas cette branche, et le client recevait
                        # `200` + `event: error`.
                        _log("  stream failed before any output → 502 (no empty 200)")
                        _note_empty_stream(free_model if _using_free else model_id, "free" if _using_free else "paid",)
                        if _can_fail_with_http_status(False):
                            raise EmptyUpstreamStream(
                                f"flux amont vide avant tout octet (modèle={free_model if _using_free else model_id})"
                            ) from None
                        yield _sse(
                            "error",
                            {
                                "type": "error",
                                "error": {"type": "api_error", "message": "upstream produced no output",},
                            },
                        )
                    return
                else:
                    # Only reached if no exception and no break (successful stream)
                    # [FIX EOF nu] L'amont a fermé proprement (donc AUCUN `except` n'a été
                    # pris) mais RIEN n'est parti au client et aucun événement terminal n'a
                    # été émis : c'est un flux vide, pas une fin de tour. Un retry est sûr —
                    # `_bytes_flushed` False garantit qu'aucun octet n'a été émis, donc pas
                    # de risque de concaténer deux réponses. `continue` reprend la boucle :
                    # station fraîche sur la jambe free (fresh_station=(_attempt > 0 and
                    # _using_free), cf. 9385) ou clé suivante côté payant.
                    if not _bytes_flushed and not emitted_finish and _attempt + 1 < _free_bound:
                        _debug(
                            f"  [stream] upstream EOF without terminal event, no byte sent "
                            f"(attempt {_attempt + 1}/{_free_bound}) → retry"
                        )
                        _log(
                            "  stream truncated without content (upstream EOF, no terminal event)"
                            " → retry station fraîche / clé suivante"
                        )
                        continue
                    break
            else:
                # Exhausted retries without success → error already yielded
                return
            # Fix: guarantee finish_reason on truncated stream (EOF without message_stop)
            # [FIX trou] `started` n'est posé qu'au parse de `message_start`, or les octets
            # amont sont relayés VERBATIM avant ce parse : `_bytes_flushed=True` avec
            # `started=False` est un état réel (message_start coupé entre deux chunks,
            # ligne > line_buffer_max…). La garde `started` seule laissait cet état sortir
            # SANS `content_block_stop`/`message_delta`/`message_stop` : le client Anthropic
            # voyait une 200 se fermer sans terminal.
            _stream_truncated = bool((started or _bytes_flushed) and not emitted_finish)
            if _stream_truncated:
                # [FIX libellé] Cette ligne annonçait « synthesizing stop » alors que le
                # code émet ``_terminate_after_started`` → ``stop_reason: "error"``. Un
                # libellé faux fait croire à un faux vert là où le proxy est honnête, et
                # fausse les audits : on dit ce qui est réellement émis.
                _debug("  [stream] truncated without terminal → stop_reason=error")
                _log("  stream truncated without terminal event → stop_reason=error (mid-stream failure)")
                async for ev in _terminate_after_started(
                    open_blocks,
                    stream_out,
                    thinking_idx=thinking_block_idx,
                    thinking_sig=_local_signature(thinking_acc)
                    if thinking_block_idx is not None and thinking_acc
                    else "",
                ):
                    yield ev
                emitted_finish = True
            # [FIX corps vide] Aucun octet n'a jamais été envoyé au client et aucun
            # événement terminal n'a été émis : le client Anthropic recevait sinon un
            # `200 text/event-stream` TOTALEMENT vide — pas d'erreur, pas de log, soit
            # le « ça s'arrête d'un coup » sans le moindre diagnostic. Test fondé sur
            # `_bytes_flushed` (et non `started`) car sur ce chemin les octets amont
            # partent avant `started = True` (cf. init en 9357).
            if not _bytes_flushed and not emitted_finish:
                _debug("  [stream] upstream produced no output at all → 502 instead of a lying 200")
                _log("  stream truncated before first event (upstream EOF, no content) → 502")
                # [V5.1 — mesurable] Rendre l'incident comptable : sans ça, on ne
                # sait pas s'il frappe une jambe, un modèle ou une station, donc
                # on ne peut pas le prioriser.
                _note_empty_stream(
                    free_model if _using_free else model_id,
                    "free" if _using_free else "paid",
                )
                # [V5.1 — correctif] Rien n'a été envoyé : les en-têtes ne sont pas
                # partis, le statut est encore libre. Lever produit un 502 honnête
                # au lieu d'un 200 avec un événement d'erreur que les clients lisent
                # comme un succès. Si un octet était parti, la garde ci-dessus
                # serait fausse et l'on garderait l'événement `error` : on ne coupe
                # jamais un flux déjà commencé.
                if _can_fail_with_http_status(_bytes_flushed):
                    raise EmptyUpstreamStream(
                        f"flux amont vide (modèle={free_model if _using_free else model_id}, "
                        f"jambe={'free' if _using_free else 'paid'})"
                    )
                yield _sse(
                    "error",
                    {
                        "type": "error",
                        "error": {"type": "api_error", "message": "upstream produced no output"},
                    },
                )
                emitted_finish = True
            est_input = await _est_task
            logged_in = stream_in if stream_in is not None else est_input
            _debug(f"  [stream] done: in={logged_in} out={stream_out} cache={stream_cache} tools={used_tools}")
            if _using_free:
                _log_free_model_usage(
                    model_id,
                    free_model,
                    "free (no auth)",
                    "free (no auth)",
                    200,
                    logged_in or 0,
                    stream_out or 0,
                    _elapsed_ms(start_time),
                    ip=_free_usage_ip(),
                )
            if _using_free and _free_done_station is not None:
                _record_free_completion(
                    _free_done_station,
                    _free_done_ip,
                    _elapsed_ms(start_time),
                    stream_out or 0,
                    success=not _stream_truncated,
                    stop_reason=("error" if _stream_truncated else stop_reason),
                )
            if stream_in is not None or stream_out:
                ak = _alias_for_key(headers.get("x-api-key", ""))
                await _save_and_log_request(
                    req_id,
                    _track_model,
                    original_model,
                    start_time,
                    logged_in,
                    stream_out,
                    stream_cache,
                    protocol,
                    True,
                    thinking_type,
                    effort,
                    client_ip,
                    ak,
                    tool_names,
                    tools_used=used_tools if used_tools else None,
                    request_body=request_body,
                    success=not _stream_truncated,
                    error=("stream_truncated" if _stream_truncated else None),
                    ttfb_ms=getattr(resp, "_ttfb_ms", None),
                    stop_reason=stop_reason,
                    aborted=_stream_truncated,
                    free_model_ip=_free_done_ip or None,
                    station_override=getattr(_free_done_station, "_station", None),
                    server_host=(
                        getattr(_free_done_station, "_current_host", None)
                        or getattr(_free_done_station, "current_host", None)
                    ),
                )

        # For streaming: if free model exists, pass empty headers (free models don't need auth)
        _stream_headers = a_headers if a_headers.get("x-api-key") else {}
        # [Compaction tiny-retry] stream de compactage sans outils : fetch
        # bufferisé + 1 refetch station fraîche sur tiny, puis SSE synthétisé
        # (échec quelconque → None → live streaming inchangé).
        _buf = await _buffered_compaction_stream(
            porte="messages",
            request=request,
            req_id=req_id,
            original_model=original_model,
            model_id=model_id,
            endpoint=endpoint,
            protocol=protocol,
            headers=a_headers,
            send_body=body,
            paid_body=body,
            client_ip=client_ip,
            start_time=start_time,
            is_stream=is_stream,
            thinking_type=thinking_type,
            effort=effort,
            tool_names=tool_names,
            request_body=request_body,
            is_compaction=_is_compaction,
        )
        if _buf is not None:
            return _buf
        _mark_stream_start(model_id)
        return StreamingResponse(
            _sse_pump(
                anthropic_stream(_stream_headers),
                on_error=_note_sse_abort,
                error_event=_SSE_ERR_ANTHROPIC,
                idle_timeout=_SSE_IDLE_TIMEOUT,
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
        )

    # ── OpenAI-protocol ─────────────────────────────────────────
    try:
        # [C1 perf] raw bytes disponibles → clé de cache sans re-dumps
        if _web_nondet_injected.get():
            # [P4 correctesse] résultats DDG/fetch injectés après capture des
            # bytes bruts → clé sur le contenu courant (sinon deux clients aux
            # bytes identiques partageraient la conversion du premier).
            oai_body = anthropic_to_openai(body, model_id)
        else:
            oai_body = anthropic_to_openai(body, model_id, raw=body_bytes)
        # Convert to Responses API format if endpoint requires it (muse-spark)
        if "/responses" in endpoint:
            oai_body = _chat_to_responses_request(oai_body)
        # Internal marker for retry-once without synthetic reasoning items
        # on 400/422 from /responses — kept on oai_body for the retry at
        # 8543, with a marker-free copy sent to the free-model attempt.
        _has_synthetic = bool(oai_body.get("_has_synthetic_reasoning_items"))
        _oai_body_for_free = (
            {k: v for k, v in oai_body.items() if k != "_has_synthetic_reasoning_items"} if _has_synthetic else oai_body
        )
        if _cfg_settings.DEBUG:
            _debug(f"[messages] converted to openai: {_redact(_truncate(oai_body, 2000))}")
        # ── Orphan guard (handler-level, plan api-error-400) ──
        # Garde chaînage : vers /responses avec previous_response_id, pas de filtre.
        _chain_guard = body if "/responses" in (endpoint or "") else None
        if isinstance(oai_body, dict):
            if "messages" in oai_body:
                oai_body["messages"] = _drop_orphan_tool_messages(oai_body["messages"], _chain_guard)
            elif "input" in oai_body:
                oai_body["input"] = _drop_orphan_responses_input(oai_body["input"], _chain_guard)
    except Exception as e:
        _debug(f"[messages] ✗ conversion failed: {e}")
        _log(f"  CONVERSION ERROR: anthropic_to_openai failed: {type(e).__name__}: {e}")
        return _anthropic_error(400, f"Request conversion failed: {e}", error_type="invalid_request_error")
    try:
        headers = _get_auth_headers("openai")
    except AllKeysPausedError as e:
        # [2026-10-29] Streaming : NE PAS passer par le repli free non-stream.
        # `_try_free_model_first` interroge l'amont sans `stream` et parse du
        # JSON ; or le client a demandé un flux, donc l'amont répond du SSE →
        # données vides, 0 token, et un 200 JSON mensonger (mesuré sur
        # `deepseek-v4.1-flash-free` dès que la clé unique est mise en pause).
        # On laisse le chemin streaming ci-dessous tenter le free en premier :
        # il n'a pas besoin d'en-têtes d'authentification.
        _req_stream = bool(oai_body.get("stream"))
        if _req_stream and _has_free_leg(model_id):
            headers = {}
        else:
            # If a free model exists, try it before giving up (non-stream only)
            if _has_free_leg(model_id):
                try:
                    free_result = await _try_free_model_first(
                        _oai_body_for_free,
                        {},
                        "openai",
                        model_id,
                        forced_pool=getattr(request.state, "_geo_forced_pool", None),
                        req_id=req_id,
                    )
                    if free_result is not None:
                        resp, _, _actual_model, _actual_ip = free_result
                        data = _resp_json_or_empty(resp)
                        usage = data.get("usage", {})
                        req_in = usage.get("prompt_tokens", 0)
                        req_out = usage.get("completion_tokens", 0)
                        cache = _extract_cache_tokens(usage)
                        _update_token_usage(
                            _actual_model, req_in, req_out, cache, _extract_cache_creation_tokens(usage)
                        )
                        used = _extract_usage_tool_names(data)
                        await _save_and_log_request(
                            req_id,
                            _actual_model,
                            original_model,
                            start_time,
                            req_in,
                            req_out,
                            cache,
                            protocol,
                            False,
                            thinking_type,
                            effort,
                            client_ip,
                            "free (no auth)",
                            tool_names,
                            tools_used=used,
                            request_body=request_body,
                            response_body=data,
                            free_model_ip=_actual_ip,
                        )
                        return Response(
                            content=_json_dumps_str(
                                openai_to_anthropic(
                                    data,
                                    original_model,
                                    # [Lot L4 — A8] Restore des noms d'outils raccourcis
                                    # à l'aller. ``get`` (et non ``pop``) : en cas
                                    # d'échec du repli free, le chemin payant qui suit
                                    # a encore besoin de la map.
                                    _oai_body_for_free.get(_TOOL_NAME_MAP_KEY)
                                    if isinstance(_oai_body_for_free, dict)
                                    else None,
                                    tool_aliases=_client_tool_aliases,
                                ),
                                ensure_ascii=False,
                            ),
                            media_type="application/json",
                        )
                except FreeRefusal as fq_err:
                    return _free_refusal_response(fq_err, "openai")
                except Exception as fail_err:
                    _debug(f"  [free] free model attempt failed: {fail_err}")
            retry_after = int(e.retry_after) + 1
            return Response(
                content=_json_dumps_str(
                    {
                        "type": "error",
                        "error": {
                            "type": "api_error",
                            "message": f"All API keys exhausted. Retry after {retry_after}s.",
                        },
                    }
                ),
                status_code=503,
                media_type="application/json",
                headers={"Retry-After": str(retry_after)},
            )
    is_stream = oai_body["stream"]

    if not is_stream:
        # Cache check for OpenAI-protocol via /v1/messages (mirrors anthropic branch)
        # [Phase 1 compaction] shape-compaction jamais cachée (idem branche anthropic).
        cache_key = (
                None
                if _is_compaction or _web_nondet_injected.get()
                else _response_cache.make_key(
                    body,
                    body_bytes=body_bytes,
                    namespace=_response_cache_namespace(request, model_id, endpoint, "response"),
                )
            )
        cached = _response_cache.get(cache_key) if cache_key else None
        if cached and cache_key:
            cached_body, cached_headers = cached
            _restore_tier_context_from_cache_headers(cached_headers)
            _debug(f"  cache HIT key={cache_key[:16]}… size={len(cached_body)} bytes (openai via messages)")
            _log(f"  ← {model_id} | cache HIT")
            return Response(
                content=cached_body,
                headers={**cached_headers, "X-Cache": "HIT"},
                media_type="application/json",
            )
        _debug(f"  cache MISS key={cache_key[:16] if cache_key else 'none'}… (openai via messages)")
        # Try free model first if available
        _geo_tunnel = getattr(request.state, "_geo_force_tunnel", False)
        try:
            free_result = await _try_free_model_first(
                _oai_body_for_free,
                headers,
                "openai",
                model_id,
                forced_pool=getattr(request.state, "_geo_forced_pool", None),
                req_id=req_id,
            )
            if free_result is not None:
                resp, _, _actual_model, _actual_ip = free_result
                model_id = _actual_model
            elif _geo_tunnel:
                # Axe A: geo-restricted paid → must route through tunnel station
                async with _open_via_pool(
                    endpoint,
                    oai_body,
                    headers,
                    is_stream=False,
                    forced_pool=getattr(request.state, "_geo_forced_pool", None),
                ) as resp:
                    headers = dict(resp.headers)
            else:
                resp, headers = await _do_request_with_retry(endpoint, oai_body, headers, "openai")
        except FreeRefusal as e:
            return _free_refusal_response(e, "openai")
        except UpstreamError as e:
            _debug(f"  ✗ upstream error: {e}")
            return JSONResponse(status_code=e.status_code, content={"error": str(e)})
        account_alias = _alias_for_key(_key_from_headers(headers, "openai"))
        _debug(f"  response status={resp.status_code} size={len(resp.content)} bytes")
        # [Correctif parité multi-tours] Retry-once défensif : si l'upstream
        # /responses rejette les items reasoning synthétiques (400/422),
        # retenter UNE fois sans eux plutôt que de casser le tour entier
        # (texte + tool calls) pour tous les clients routés sur ce endpoint.
        # [Lot L13 — B1] Étendu au chemin /chat/completions : `reasoning_content`
        # n'est dans AUCUNE spec OpenAI (convention vendeur DeepSeek/GLM/Kimi),
        # donc un upstream strict peut le rejeter en 400/422. On rejoue une fois
        # sans le champ — le raisonnement est un enrichissement, jamais un
        # bloquant (cf. docs/reasoning-content-contract.md §4).
        if (
            resp.status_code in (400, 422)
            and isinstance(oai_body, dict)
            and oai_body.pop("_has_synthetic_reasoning_items", False)
        ):
            if oai_body.get("input") is not None:
                # Chemin /responses : retirer les items `reasoning` SYNTHÉTIQUES
                # seuls (ni `id` ni `encrypted_content`) — les items authentiques
                # (rejeu client avec id/encrypted_content, parité SDK) sont
                # préservés : les amputer casserait le tour suivant.
                _pre = len(oai_body["input"])
                _kept_auth = 0
                _new_inp = []
                for i in oai_body["input"]:
                    if (
                        isinstance(i, dict)
                        and i.get("type") == "reasoning"
                        and not i.get("id")
                        and not i.get("encrypted_content")
                    ):
                        continue
                    if isinstance(i, dict) and i.get("type") == "reasoning":
                        _kept_auth += 1
                    _new_inp.append(i)
                oai_body["input"] = _new_inp
                _log(
                    f"  [thinking] upstream {resp.status_code} avec items reasoning → retry sans synthétiques "
                    f"({_pre}→{len(oai_body['input'])} items, {_kept_auth} authentique(s) "
                    f"gardé(s))"
                )
            elif isinstance(oai_body.get("messages"), list):
                # Chemin /chat/completions : retirer `reasoning_content`.
                _stripped = 0
                for _m in oai_body["messages"]:
                    if isinstance(_m, dict) and "reasoning_content" in _m:
                        _m.pop("reasoning_content", None)
                        _stripped += 1
                _log(
                    f"  [thinking] upstream {resp.status_code} avec reasoning_content → retry sans ({_stripped} "
                    f"message(s))"
                )
            try:
                resp, headers = await _do_request_with_retry(endpoint, oai_body, headers, "openai")
            except UpstreamError as e:
                return JSONResponse(status_code=e.status_code, content={"error": str(e)})
            _debug(f"  [retry-no-reasoning] response status={resp.status_code}")
        _condensed_ok = (
            False  # [Phase 2 compaction] retry condensé réussi → skip put cache (jamais de cache des résumés)
        )
        if resp.status_code != 200:
            await _log_and_save_error(
                req_id,
                model_id,
                original_model,
                start_time,
                resp.status_code,
                resp.text,
                protocol,
                is_stream,
                thinking_type,
                effort,
                client_ip,
                account_alias,
                tool_names,
                request_body=request_body,
                response_body={"error": resp.text[:2000]},
                # [Étape 2 — O2] jambe paid après (ou sans) free : statut upstream
                # explicite, free_status lu depuis le ctx C1 (peek sans pop).
                paid_status=resp.status_code,
            )
            # Pause key on credit/balance errors (400)
            if resp.status_code == 400 and _is_credit_exhaustion(resp.text):
                failed_key = _key_from_headers(headers, "openai")
                _key_pauser.pause_key(failed_key, _key_pauser._max_pause, f"400 credit error: {resp.text[:80]}")
                alt = _find_alternative_key(failed_key)
                if alt:
                    _log("  400 credit error on key, retrying with alternative key")
                    headers = _get_auth_headers("openai", entry=alt)
                    # Retry once with alt key
                    try:
                        resp, headers = await _do_request_with_retry(endpoint, oai_body, headers, "openai")
                        if resp.status_code == 200:
                            account_alias = _alias_for_key(_key_from_headers(headers, "openai"))
                        else:
                            return _anthropic_error(503, "All API keys exhausted. Check your billing.")
                    except UpstreamError as e:
                        # [G1] type déduit du corps (overflow → invalid_request_error).
                        _e_st, _e_type = _classify_upstream_error(e.status_code, str(e))
                        return _anthropic_error(_e_st, str(e), error_type=_e_type)
            # [Phase 2 compaction — condense-and-retry, openai-via-messages, non-stream uniquement]
            # Déclencheur réactif : 400-overflow upstream constaté (resp.status_code/body).
            # APRÈS le credit-retry (qui reste FIRST : alt key, early-return 503 si échec)
            # et AVANT le relais d'erreur intacte. Fail-open strict : enabled=false
            # → passthrough inchangé ; condensé None → fall through intact relay ;
            # retry condensé re-overflow/échec → intact-error relay ; jamais de
            # 2ᵉ tentative, jamais de raise, jamais systemone/streaming/cache-put.
            if resp.status_code != 200:
                try:
                    _sc_cfg = get_server_compaction()
                except Exception:
                    _sc_cfg = {}
                try:
                    _sc_on = bool(_sc_cfg.get("enabled", False)) if isinstance(_sc_cfg, dict) else False
                except Exception:
                    _sc_on = False
                if _sc_on and not is_stream and not _is_compaction:
                    try:
                        _sc_hist = oai_body.get("messages") if isinstance(oai_body, dict) else None
                        if "/responses" in (endpoint or "") and isinstance(oai_body, dict):
                            _sc_hist = oai_body.get("input", _sc_hist)
                        _sc_ovr = (
                            str(_sc_cfg.get("summarizer_model_override") or "").strip()
                            if isinstance(_sc_cfg, dict)
                            else ""
                        )
                        _sc_model, _sc_ep, _sc_proto, _sc_api, _sc_free, _sc_seed = _compaction_summarizer_plan_full(
                            model_id, _sc_ovr, endpoint=endpoint, protocol="openai", api=None
                        )
                        try:
                            _sc_api = _sc_api or ("responses" if "/responses" in str(_sc_ep or "") else "chat")
                        except Exception:
                            _sc_api = "chat"
                        _sc_markers = None
                        try:
                            _sc_markers = get_server_compaction("overflow_markers", None)
                        except Exception:
                            _sc_markers = None
                        _sc_max = 2048
                        try:
                            _v = get_server_compaction("summary_max_tokens", 2048)
                            if isinstance(_v, int) and _v > 0:
                                _sc_max = min(_v, 32000)
                        except Exception:
                            pass
                        _sc_keep = 4
                        try:
                            _v = get_server_compaction("keep_recent_pairs", 4)
                            if isinstance(_v, int) and _v > 0:
                                _sc_keep = _v
                        except Exception:
                            pass
                        _sc_to = 60
                        try:
                            _v = get_server_compaction("timeout_s", 60)
                            if isinstance(_v, int) and _v > 0:
                                _sc_to = _v
                        except Exception:
                            pass
                        _condensed = await _maybe_condense(
                            _sc_hist,
                            status_code=resp.status_code,
                            body_text=resp.text,
                            model_id=_sc_model,
                            endpoint=_sc_ep,
                            protocol=_sc_proto,
                            auth_headers_fn=lambda proto, _f=_sc_free, _e=_sc_ep: _compaction_summarizer_headers(
                                _f, proto, _e
                            ),
                            do_request_fn=lambda ep, b, h, pr, _f=_sc_free, _s=_sc_seed: _compaction_summarizer_request(
                                _f,
                                ep,
                                b,
                                h,
                                pr,
                                seed=_s,
                                forced_pool=getattr(request.state, "_geo_forced_pool", None),
                                req_id=req_id,
                            ),
                            enabled=True,
                            summary_max_tokens=_sc_max,
                            keep_recent_pairs=_sc_keep,
                            keep_tokens=get_server_compaction("keep_tokens", None),
                            estimate_tokens_fn=_estimate_input_tokens,
                            timeout_s=_sc_to,
                            markers=_sc_markers,
                            api=_sc_api,
                            history_api="chat",
                            full_history=not _sc_free,
                                        max_attempts=get_server_compaction("max_attempts", 1),
                                        keep_tail=get_server_compaction("keep_tail", True),
                            tools=oai_body.get("tools") if isinstance(oai_body, dict) else None,
                        )
                    except Exception:
                        _condensed = None
                    if _condensed:
                        try:
                            _retry_body: dict | None = dict(oai_body) if isinstance(oai_body, dict) else {}
                            assert isinstance(_retry_body, dict)
                            if "/responses" in (endpoint or "") and isinstance(_retry_body.get("input"), list):
                                _retry_body["input"] = list(_condensed)
                            elif isinstance(_retry_body.get("messages"), list):
                                _retry_body["messages"] = list(_condensed)
                            else:
                                _retry_body = None
                            # Préserver stream/temperature/top_p de la requête originale.
                            if isinstance(_retry_body, dict):
                                for _k in ("stream", "temperature", "top_p"):
                                    try:
                                        if _k in oai_body and _k not in _retry_body:
                                            _retry_body[_k] = oai_body[_k]
                                    except Exception:
                                        pass
                                _retry_body["stream"] = False
                                # Garder la map de restore des noms d'outils pour
                                # openai_to_anthropic plus bas (succès condensé).
                                try:
                                    _sc_map = oai_body.get(_TOOL_NAME_MAP_KEY)
                                    if _sc_map is not None:
                                        _retry_body[_TOOL_NAME_MAP_KEY] = _sc_map
                                except Exception:
                                    pass
                        except Exception:
                            _retry_body = None
                        if isinstance(_retry_body, dict):
                            _log(
                                f"  [compaction] req_id={req_id} 400-overflow → condense-and-retry once "
                                f"(model={_sc_model!r})"
                            )
                            try:
                                try:
                                    _sc_tunnel = bool(getattr(request.state, "_geo_force_tunnel", False))
                                except Exception:
                                    _sc_tunnel = False
                                if _sc_tunnel:
                                    async with _open_via_pool(
                                        endpoint,
                                        _retry_body,
                                        headers,
                                        is_stream=False,
                                        forced_pool=getattr(request.state, "_geo_forced_pool", None),
                                    ) as _rpool:
                                        resp = _rpool
                                        try:
                                            headers = (
                                                dict(_rpool.headers) if getattr(_rpool, "headers", None) else headers
                                            )
                                        except Exception:
                                            pass
                                        raise _CompactionTunnelDone(resp, headers)
                                else:
                                    resp, headers = await _do_request_with_retry(
                                        endpoint, _retry_body, headers, "openai"
                                    )
                            except _CompactionTunnelDone as _td2:
                                resp, headers = _td2.resp, _td2.headers
                            except UpstreamError as e:
                                # [G1] type déduit du corps (overflow → invalid_request_error).
                                _e_st, _e_type = _classify_upstream_error(e.status_code, str(e))
                                return _anthropic_error(_e_st, str(e), error_type=_e_type)
                            except Exception:
                                _retry_body = None
                            if isinstance(_retry_body, dict) and resp.status_code == 200:
                                oai_body = _retry_body
                                account_alias = _alias_for_key(_key_from_headers(headers, "openai"))
                                _condensed_ok = True
                            # Re-overflow ou échec → fall through vers le relais intact (pas de 2ᵉ tentative).
            # Convert 429/401/403 → 503 to avoid Claude Code auth window
            if resp.status_code in (429, 401, 403):
                # [Phase 1 compaction] shape-compaction : relayer intact
                # (statut + body upstream) au lieu de 503 — miroir branche anthropic.
                if _is_compaction:
                    try:
                        err_data = _json_loads(resp.content)
                        err_msg = err_data.get("error", {})
                        if isinstance(err_msg, dict):
                            err_msg = err_msg.get("message", resp.text[:200])
                    except Exception:
                        err_msg = resp.text[:200]
                    anthro_err = _json_dumps_str(
                        {
                            "type": "error",
                            "error": {
                                "type": "api_error",
                                "message": f"HTTP {resp.status_code}: {err_msg}",
                            },
                        },
                        ensure_ascii=False,
                    )
                    _pass = resp.headers.get("retry-after") or resp.headers.get("Retry-After")
                    _pass_headers = {"Retry-After": _pass} if _pass else None
                    return Response(
                        content=anthro_err,
                        status_code=resp.status_code,
                        media_type="application/json",
                        headers=_pass_headers,
                    )
                # [Étape 2B — B1] 403 DataPolicyError → message explicite
                # (URL opt-in + alias) ; vrai 403 → texte région conservé.
                # [Étape 2C — C1] corrélé free→paid par req_id : préfixe free_status si fallback.
                return _anthropic_error(
                    503,
                    _correlated_403_message(
                        (_check_datapolicy_guard(resp, account_alias) if resp.status_code == 403 else None)
                        or _auth_window_message(resp.status_code),
                        req_id,
                    ),
                )
            if resp.status_code == 499:
                return _anthropic_error(502, "Upstream disconnected (499). Retrying may help.")
            try:
                err_data = _json_loads(resp.content)
                err_msg = err_data.get("error", {})
                if isinstance(err_msg, dict):
                    err_msg = err_msg.get("message", resp.text[:200])
            except Exception:
                err_msg = resp.text[:200]
            # [G1] le type est lu dans le CORPS amont (et non figé en
            # `api_error`, fourre-tout que le client ne sait pas interpréter) :
            # un `context_length_exceeded` remonte en `invalid_request_error` et
            # déclenche la compaction du client ; une surcharge en
            # `overloaded_error`. Le statut, lui, reste celui de l'amont.
            _e_st, _e_type = _classify_upstream_error(resp.status_code, resp.text[:4000])
            anthro_err = _json_dumps_str(
                {"type": "error", "error": {"type": _e_type, "message": f"HTTP {resp.status_code}: {err_msg}",},},
                ensure_ascii=False,
            )
            return Response(content=anthro_err, status_code=_e_st, media_type="application/json")
        try:
            data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
        except Exception:
            _debug(f"  ✗ non-JSON response from {endpoint}")
            _log(f"  UPSTREAM DECODE ERROR: non-JSON response from {endpoint}")
            return _anthropic_error(502, "Upstream returned non-JSON response")
        # Detect Responses API format (has "output" key) vs Chat Completions (has "choices" key)
        is_responses_format = "output" in data and "choices" not in data
        # [2026-11-12] Remap des noms officiels de la grille free (``bash``,
        # ``read``…) vers les outils réellement déclarés par le client, y
        # compris le repli shell pour Codex. Fait AVANT le log ``used_tools``
        # et la sérialisation, pour que les deux voient les noms client.
        adapt_chat_completion(data, _client_tool_aliases, shell_kind=_client_shell_kind,)
        usage = data.get("usage", {})
        if is_responses_format:
            req_in = usage.get("input_tokens", 0)
            req_out = usage.get("output_tokens", 0)
            _inp_det = usage.get("input_tokens_details") if isinstance(usage.get("input_tokens_details"), dict) else {}
            cache = _inp_det.get("cached_tokens", 0)
        else:
            req_in = usage.get("prompt_tokens", 0)
            req_out = usage.get("completion_tokens", 0)
            cache = _extract_cache_tokens(usage)
        _debug(
            f"  usage: in={req_in} out={req_out} cache={cache} format={'responses' if is_responses_format else 'chat'}"
        )
        _update_token_usage(model_id, req_in, req_out, cache, _extract_cache_creation_tokens(usage))
        if is_responses_format:
            _output_items = [
                (item.get("type"), list(item.keys())[:6])
                for item in data.get("output", [])
                if isinstance(item, dict)
            ]
            _debug(f"  [non-stream] Responses API output items: {_output_items}")
            used = [
                b["name"] for b in data.get("output", []) if isinstance(b, dict) and b.get("type") == "function_call"
            ]
            # Check for reasoning in Responses API format
            has_reasoning = any(
                isinstance(item, dict) and item.get("type") == "reasoning" for item in data.get("output", [])
            )
            if not has_reasoning and thinking_type != "none":
                _debug(
                    f"  [non-stream] WARNING: thinking requested (type={thinking_type}, effort={effort}) but upstream "
                    f"returned no reasoning in Responses API response"
                )
            anthro_resp = _responses_to_anthropic_response(data, original_model, oai_body.pop(_TOOL_NAME_MAP_KEY, None))
        else:
            used = _extract_usage_tool_names(data)
            msg_data = ((data.get("choices") or [{}])[0] or {}).get("message") or {}
            if not (msg_data.get("reasoning_content") or msg_data.get("reasoning")) and thinking_type != "none":
                _debug(
                    f"  [non-stream] WARNING: thinking requested (type={thinking_type}, effort={effort}) but upstream "
                    f"returned no reasoning_content"
                )
            _debug(
                f"  [non-stream] blocks: text={bool(msg_data.get('content'))} "
                f"thinking={bool(msg_data.get('reasoning_content') or msg_data.get('reasoning'))} tools={used}"
            )
            # [Lot L4 — A8] Restore des noms d'outils raccourcis à l'aller sur la
            # limite Chat (64) : le client Anthropic doit retrouver le nom qu'il
            # a envoyé (il a droit à 200), pas le nom raccourci.
            anthro_resp = openai_to_anthropic(
                data,
                original_model,
                oai_body.pop(_TOOL_NAME_MAP_KEY, None),
                tool_aliases=_client_tool_aliases,
            )
        await _save_and_log_request(
            req_id,
            model_id,
            original_model,
            start_time,
            req_in,
            req_out,
            cache,
            protocol,
            is_stream=False,
            thinking_type=thinking_type,
            effort=effort,
            client_ip=client_ip,
            account_alias=account_alias,
            tools=tool_names,
            tools_used=used if used else None,
            request_body=request_body,
            response_body=data,
        )
        anthro_bytes = _json_dumps_str(anthro_resp, ensure_ascii=False).encode()
        # [Phase 1 compaction] jamais de put sur shape-compaction.
        # [Phase 2] jamais de put après retry condensé (pas de cache des résumés).
        if cache_key and not _is_compaction and not _condensed_ok:
            _response_cache.put(cache_key, anthro_bytes, _cached_response_headers())
        return Response(content=anthro_bytes, headers={"X-Cache": "MISS"}, media_type="application/json")

    # Streaming
    msg_id = _fast_id("msg")
    # stream_options is a Chat Completions API field; Responses API reports
    # usage via the response.completed SSE event instead.
    if "/responses" not in endpoint:
        oai_body["stream_options"] = {"include_usage": True}

    async def stream_gen(hdrs):
        nonlocal endpoint, oai_body, model_id
        # Use local variable to avoid sharing model_id across concurrent requests
        _req_model_id = model_id
        _mark_requested_model(_req_model_id)
        # [2026-11-13] La ContextVar n'est pas visible depuis ce générateur
        # (contexte copié) : on recalcule la map depuis le corps client.
        _stream_path_map = _free_path_map.get() or _path_map_from_body(body)
        # Try free model for streaming
        _paid_model_id = _req_model_id  # Save original for fallback
        free_model = _resolve_free_model(_req_model_id)
        if free_model:
            _debug(f"  [stream-oai] attempting free model {free_model!r} first")
            paid_endpoint = endpoint
            paid_oai_body = dict(oai_body)
            oai_body = dict(oai_body)
            oai_body["model"] = free_model
            endpoint = _cfg_settings._free_endpoint_for(free_model)
            # Convert body to Responses API format if endpoint requires it
            if "/responses" in endpoint:
                if protocol == "anthropic":
                    oai_body = _anthropic_to_responses_request({**body, "model": free_model})
                else:
                    # [fix 20/08] Use oai_body (OpenAI chat format), not body (Anthropic format)
                    oai_body = _chat_to_responses_request({**oai_body, "model": free_model})
                oai_body = ensure_min_tokens(oai_body)
                oai_body["stream"] = True
            _req_model_id = free_model
            _using_free = True
        else:
            _using_free = False
        # [tool-names ≤64] restore-retour stream : la map aller {short: original}
        # est poppée ici vers un local — le wire ne la voit jamais (strip
        # _serialize_json_body) et chaque état SSE neuf la rejoue via son slot
        # (retry → état neuf). [Lot L4 — A8] Plus de restriction à la jambe free :
        # la sanitize s'applique désormais aussi à l'aller payant Chat, dont la
        # map doit donc être restaurée de la même façon (sinon le client recevrait
        # des noms raccourcis qu'il ne reconnaît pas).
        _out_tool_map = oai_body.pop(_TOOL_NAME_MAP_KEY, None) if isinstance(oai_body, dict) else None
        # [2026-11-12] Ce chemin (client Anthropic, amont OpenAI/Responses)
        # émettait le nom officiel brut (``read``) : Claude Code répondait
        # « No such tool available: read. Call Read instead ». On remappe vers
        # les outils réellement déclarés par le client.
        _stream_aliases = _client_tool_aliases
        # [B1 perf / v10 PLAN-commun 1.3] estimation tiktoken DIFFÉRÉE : elle
        # tourne en tâche concurrente avec la connexion upstream — le premier
        # yield n'attend plus le comptage (−20 à −150 ms de TTFB sur gros
        # contexte). Résolue paresseusement au premier besoin réel
        # (message_start / usage upstream / finalisation).
        stream_in_est = None

        async def _ensure_stream_in_est():
            nonlocal stream_in_est
            if stream_in_est is None:
                stream_in_est = await asyncio.to_thread(_estimate_input_tokens, body)
                if _cfg_settings.DEBUG:
                    _debug(f"  [stream-oai] est_input={stream_in_est}")
                _update_token_usage(_req_model_id, stream_in_est, 0, 0)
            return stream_in_est

        _est_task = asyncio.create_task(_ensure_stream_in_est())
        started = False
        open_blocks = []
        text_block_idx = None
        reasoning_block_idx = None
        reasoning_acc = ""
        next_block_idx = 0
        stream_out_tokens = 0
        actual_usage = None
        emitted_finish = False

        def _thinking_flush():
            """[PLAN-raisonnement Phase C] (idx, signature locale) du bloc
            thinking ouvert, ou (None, ""). La signature couvre le texte
            ACCUMULÉ complet — elle n'est calculée qu'au moment du flush."""
            if reasoning_block_idx is not None and reasoning_acc:
                return reasoning_block_idx, _local_signature(reasoning_acc)
            return None, ""

        _handle_429 = _make_stream_retry_loop("openai")
        _debug("  [stream-oai] _handle_429 ready, about to yaml_get")

        # [G2] budget centralisé ; le plancher len(API_KEYS) ci-dessous protège
        # la jambe free (lot I3) quel que soit le réglage.
        _free_bound = _upstream_max_retries()
        _free_bound = max(_free_bound, len(API_KEYS))
        _debug(f"  [stream-oai] _free_bound={_free_bound}")
        _geo_tunnel = getattr(request.state, "_geo_force_tunnel", False)
        _free_forced_pool = getattr(request.state, "_geo_forced_pool", None)
        _debug(f"  [stream-oai] _geo_tunnel={_geo_tunnel} _using_free={_using_free}")
        if _using_free and _free_attempts_active(_free_forced_pool):
            # [plan 19/08 §1] free multi-attempt: extra free strikes on
            # fresh stations; paid retry budget preserved
            # (max_free_attempts=1 ⇒ exact legacy behaviour).
            _free_bound += max(0, effective_free_max_attempts(_free_forced_pool) - 1)
        _debug(f"  [stream-oai] final _free_bound={_free_bound}, starting for loop")
        for _attempt in range(_free_bound):
            used_tools = []  # Reset on each retry attempt
            tool_block_idx = {}  # Reset tracking dict on each retry
            skipped_tool_idx = set()  # [2026-10-26] tool_calls amont sans nom
            args_started = set()  # [2026-10-26] premier fragment d'arguments
            # [2026-11-12] Famille absente du client : args retenus jusqu'à la
            # clôture pour être convertis en commande shell.
            _deferred_names: dict[int, str] = {}
            _deferred_args: dict[int, str] = {}
            # [2026-11-14] Appels retirés (outil absent du client) : si le tour
            # ne porte rien d'autre, un texte de repli évite un message vide.
            _dropped_tools: list[tuple[str, str]] = []
            got_response_completed = False  # Responses API: set on response.completed
            _responses_stream_done = False  # True after response.completed/incomplete → break inner loop
            try:
                # Axe A: geo-restricted paid streaming → route through tunnel station
                if _cfg_settings.DEBUG:
                    _debug(
                        f"  [stream-oai] attempt {_attempt}/{_free_bound} _geo_tunnel={_geo_tunnel} "
                        f"_using_free={_using_free} endpoint={endpoint}"
                    )
                _stream_ctx = (
                    _open_via_pool(endpoint, oai_body, hdrs, is_stream=True, forced_pool=_free_forced_pool)
                    if _geo_tunnel
                    else _open_free_stream(
                        endpoint,
                        oai_body,
                        hdrs,
                        _using_free,
                        count_request=(_attempt == 0),
                        fresh_station=(_attempt > 0 and _using_free),
                        direct_fallback=(
                            _free_proxy_mode() == "direct"
                            and (
                                _free_exception_fallback_mode() != "station-first"
                                or _attempt + 1 >= effective_free_max_attempts(_free_forced_pool)
                            )
                        ),
                        forced_pool=_free_forced_pool,
                    )
                )
                _debug("  [stream-oai] entering stream context")
                async with _stream_ctx as resp:
                    _debug(f"  [stream-oai] stream context entered, status={resp.status_code}")
                    if resp.status_code != 200:
                        if _using_free and _free_admission_refused(resp):
                            _log(
                                "  FREE admission saturated — refus immédiat "
                                "(no retry, no paid)"
                            )
                            yield await _free_stream_refuse_bytes(
                                resp,
                                req_id,
                                free_model,
                                original_model,
                                start_time,
                                protocol,
                                thinking_type,
                                effort,
                                client_ip,
                                tool_names,
                                request_body,
                                client_protocol="anthropic",
                            )
                            return
                        if _using_free:
                            # [capture-400-stream] persister le body upstream
                            # (tentative retentée uniquement — voir helper).
                            if _attempt + 1 < effective_free_max_attempts(_free_forced_pool):
                                await _capture_free_stream_error_body(resp, req_id, free_model, "stream-oai", _attempt)
                            # [LOT0-400] wire complet du 400 (dump disque + structure log).
                            if resp.status_code == 400:
                                _persist_free_400_wire(req_id, free_model, "stream-oai", oai_body, 400)
                            # Free endpoint non-200 (429 quota, 5xx...) → cooldown
                            # the free model, fall back to paid. Never pauses PAID
                            # keys: a status from the free endpoint says nothing
                            # about the paid account (CRITIC(2)/CRITIC(3)).
                            if resp.status_code == 429:
                                _decision, _refuse = await _free_429_stream_decision(
                                    free_model,
                                    resp,
                                    _attempt,
                                    _free_forced_pool,
                                    _paid_model_id,
                                )
                                if _decision == "retry_free":
                                    if _stream_has_yielded(started, open_blocks, stream_out_tokens, ""):
                                        _cb_record_failure(endpoint)
                                        _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                                        _ti, _ts = _thinking_flush()
                                        async for ev in _terminate_after_started(
                                            open_blocks,
                                            stream_out_tokens,
                                            thinking_idx=_ti,
                                            thinking_sig=_ts,
                                        ):
                                            yield ev
                                        return
                                    continue
                            else:
                                # C1a : 400/5xx free → retry station fraîche tant que le
                                # budget free n'est pas épuisé (miroir non-stream
                                # _try_free_model_first). Garde post-byte : si des
                                # octets ont déjà été émis, on termine proprement.
                                if _attempt + 1 < effective_free_max_attempts(_free_forced_pool):
                                    if _stream_has_yielded(started, open_blocks, stream_out_tokens, ""):
                                        _cb_record_failure(endpoint)
                                        _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                                        _ti2, _ts2 = _thinking_flush()
                                        async for ev in _terminate_after_started(
                                            open_blocks,
                                            stream_out_tokens,
                                            thinking_idx=_ti2,
                                            thinking_sig=_ts2,
                                        ):
                                            yield ev
                                        return
                                    _log(
                                        f"  FREE {free_model!r} non-429 ({resp.status_code}) → retry station fraîche "
                                        f"(essai {_attempt + 2}/{effective_free_max_attempts(_free_forced_pool)})"
                                    )
                                    _log_free_model_usage(
                                        _paid_model_id,
                                        free_model,
                                        "free (no auth)",
                                        "free (no auth)",
                                        resp.status_code,
                                        ip=_free_usage_ip(),
                                    )
                                    continue
                                _refuse, _refuse_bytes = await _free_non429_cooldown_strict(
                                    resp,
                                    free_model,
                                    req_id,
                                    original_model,
                                    start_time,
                                    protocol,
                                    thinking_type,
                                    effort,
                                    client_ip,
                                    tool_names,
                                    request_body,
                                    "stream-oai",
                                    client_protocol="anthropic",
                                )
                                if _refuse:
                                    yield _refuse_bytes
                                    return
                            _free_fallback_bookkeep(
                                req_id,
                                free_model,
                                resp.status_code,
                                _paid_model_id,
                                "stream-oai",
                                with_host=True,
                                paid_endpoint=paid_endpoint,
                                refused=_refuse,
                            )
                            oai_body = paid_oai_body
                            endpoint = paid_endpoint
                            model_id = _paid_model_id
                            _req_model_id = _paid_model_id
                            _using_free = False
                            if _refuse:
                                yield await _free_stream_refuse_bytes(
                                    resp,
                                    req_id,
                                    free_model,
                                    original_model,
                                    start_time,
                                    protocol,
                                    thinking_type,
                                    effort,
                                    client_ip,
                                    tool_names,
                                    request_body,
                                    client_protocol="anthropic",
                                )
                                return
                            continue
                        hdrs, should_retry = await _handle_429(
                            hdrs,
                            resp.status_code,
                            _attempt,
                            resp.headers,
                            (await resp.aread()) if resp.status_code == 403 else None,
                            model_id,
                        )
                        if should_retry:
                            if _stream_has_yielded(started, open_blocks, stream_out_tokens, ""):
                                _cb_record_failure(endpoint)
                                _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                                _ti, _ts = _thinking_flush()
                                async for ev in _terminate_after_started(
                                    open_blocks,
                                    stream_out_tokens,
                                    thinking_idx=_ti,
                                    thinking_sig=_ts,
                                ):
                                    yield ev
                                return
                            continue
                        if resp.status_code == 499:
                            wait = 1.0 * (2**_attempt)
                            _debug(f"  [stream-oai] upstream 499, retrying in {wait:.1f}s (attempt {_attempt + 1})")
                            await asyncio.sleep(wait)
                            if _stream_has_yielded(started, open_blocks, stream_out_tokens, ""):
                                _cb_record_failure(endpoint)
                                _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                                _ti, _ts = _thinking_flush()
                                async for ev in _terminate_after_started(
                                    open_blocks,
                                    stream_out_tokens,
                                    thinking_idx=_ti,
                                    thinking_sig=_ts,
                                ):
                                    yield ev
                                return
                            continue
                        err = await resp.aread()
                        # Pause key on credit/balance errors (400)
                        if resp.status_code == 400 and _is_credit_exhaustion(err.decode(errors="ignore")):
                            failed_key = _key_from_headers(hdrs, "openai")
                            _key_pauser.pause_key(failed_key, _key_pauser._max_pause, "400 credit error")
                            alt = _find_alternative_key(failed_key)
                            if alt:
                                _log("  400 credit error on key, retrying with alternative key")
                                hdrs = _get_auth_headers("openai", entry=alt)
                                if _stream_has_yielded(started, open_blocks, stream_out_tokens, ""):
                                    _cb_record_failure(endpoint)
                                    _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                                    _ti, _ts = _thinking_flush()
                                    async for ev in _terminate_after_started(
                                        open_blocks,
                                        stream_out_tokens,
                                        thinking_idx=_ti,
                                        thinking_sig=_ts,
                                    ):
                                        yield ev
                                    return
                                continue
                        ak_h = _alias_for_key(_key_from_headers(hdrs, "openai"))
                        if resp.status_code in (401, 403, 429) and not _using_free:
                            _debug(
                                f"  [paid-stream] req_id={req_id} leg=paid paid_status={resp.status_code} "
                                f"host={urllib.parse.urlparse(endpoint).hostname} body={_redact(err, 500)!r}"
                            )

                    # [P4] état SSE Responses-API PAR stream (retry → état neuf)
                    # [tool-names ≤64] rejoue la map aller free sur chaque état
                    # neuf (jambe free uniquement ; paid → None).
                    _resp_state = ResponsesSseState()
                    _resp_state.tool_name_map = _out_tool_map
                    _incomplete_empty = False
                    # [FIX EOF nu] distingue « fermeture de flux » (EOF réseau, PAS un
                    # signal de quota) d'un vrai 429 / response.incomplete : sert à ne
                    # pas alimenter le coupe-circuit 429 global sur un flux vide.
                    _empty_eof = False
                    # Parité officielle + anti-gel VPN : borne d'inactivité mid-stream.
                    # Sans elle, un tunnel mort après `output_item.done` (cas réel :
                    # plus aucun octet, jamais de `response.completed`) pend jusqu'au
                    # timeout TCP 600s et le client coupe à la main. Free = 120s
                    # (détection vite, tunnels moins stables), payant = idle SSE.
                    try:
                        _oai_idle = 120.0 if _using_free else (float(_SSE_IDLE_TIMEOUT or 0) or 0)
                    except Exception:
                        _oai_idle = 120.0
                    if not (_oai_idle > 0):
                        _oai_idle = 300.0
                    _oai_aiter = resp.aiter_lines()
                    _last_resp_type = ""
                    while True:
                        try:
                            if _oai_idle > 0:
                                line = await asyncio.wait_for(anext(_oai_aiter), timeout=_oai_idle)
                            else:
                                line = await anext(_oai_aiter)
                        except StopAsyncIteration:
                            break
                        except TimeoutError:
                            _log(
                                f"  [stream-oai] idle {_oai_idle:.0f}s sans octet amont (tunnel mort ?) → terminaison "
                                f"explicite"
                            )
                            _debug(
                                f"  [stream-oai] idle-timeout mid-stream après {stream_out_tokens} out_tokens "
                                f"last={_last_resp_type!r}"
                            )
                            if _stream_has_yielded(started, open_blocks, stream_out_tokens, ""):
                                _cb_record_failure(endpoint)
                                # Le tour est COMPLET mais l'enveloppe finale manque
                                # (frontière d'item vue : output_item/content_part.done)
                                # → terminal de SUCCÈS au format OpenAI (même contrat
                                # que l'officiel), pas d'erreur sur un tour fini.
                                if _last_resp_type in ("response.output_item.done", "response.content_part.done"):
                                    _idle_finish = "tool_calls" if used_tools else "stop"
                                    _log(
                                        f"  [stream-oai] tour complet sans enveloppe → finish {_idle_finish!r} "
                                        f"synthétisé"
                                    )
                                    _synth = {
                                        "id": _fast_id("chatcmpl"),
                                        "object": "chat.completion.chunk",
                                        "created": int(time.time()),
                                        "model": original_model,
                                        "choices": [{"index": 0, "delta": {}, "finish_reason": _idle_finish}],
                                    }
                                    yield f"data: {_json_dumps_str(_synth, ensure_ascii=False)}\n\n".encode()
                                    yield b"data: [DONE]\n\n"
                                    emitted_finish = True
                                    return
                                yield (
                                    b"data: "
                                    + _json_dumps_str(
                                        {
                                            "error": {
                                                "message": "upstream stream stalled without terminal",
                                                "type": "api_error",
                                            }
                                        },
                                        ensure_ascii=False,
                                    ).encode()
                                    + b"\n\ndata: [DONE]\n\n"
                                )
                                emitted_finish = True
                                return
                            # Rien émis : retry station fraîche si budget restant.
                            _empty_eof = True
                            break
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()

                        if data == "[DONE]":
                            _ti, _ts = _thinking_flush()
                            # [B1] résout l'estimation différée avant réconciliation
                            stream_in_est = await _ensure_stream_in_est()
                            _deferred_out = {
                                tool_block_idx[_api]: (_raw, _deferred_args.get(_api, ""))
                                for _api, _raw in _deferred_names.items()
                                if _api in tool_block_idx
                            }
                            async for ev in _finalize_and_close_stream(
                                started,
                                open_blocks,
                                text_block_idx,
                                reasoning_block_idx,
                                tool_block_idx,
                                stream_out_tokens,
                                actual_usage,
                                model_id,
                                stream_in_est,
                                msg_id,
                                original_model,
                                _token_usage,
                                _token_lock,
                                _using_free,
                                _paid_model_id,
                                free_model,
                                start_time,
                                req_id,
                                _req_model_id,
                                protocol,
                                thinking_type,
                                effort,
                                client_ip,
                                hdrs,
                                tool_names,
                                used_tools,
                                request_body,
                                reasoning_signature=_ts,
                                deferred_args=_deferred_out,
                                dropped_tools=_dropped_tools,
                                tool_aliases=_stream_aliases,
                                shell_kind=_client_shell_kind,
                                path_map=_stream_path_map,
                            ):
                                yield ev
                            emitted_finish = True
                            break

                        try:
                            chunk = _json_loads(data)
                        except Exception:
                            continue
                        if chunk is None:
                            continue
                        # Mémorise le dernier event Responses pour le gardien idle :
                        # à la frontière d'item, un tour sans enveloppe finale est
                        # quand même un tour complet.
                        try:
                            _ct = chunk.get("type")
                            if isinstance(_ct, str) and _ct:
                                _last_resp_type = _ct
                        except Exception:
                            pass

                        chunk_usage = chunk.get("usage")
                        if chunk_usage and isinstance(chunk_usage, dict):
                            actual_usage = chunk_usage

                        choices = chunk.get("choices", [])
                        if not choices or not isinstance(choices, list):
                            # 可能是 Responses API format — try converting
                            if _cfg_settings.DEBUG:
                                _debug(f"  [stream-oai] no choices, trying responses_sse convert: {data[:200]!r}")
                            converted = _responses_sse_to_chat_deltas(data, parsed=chunk, state=_resp_state)
                            if converted is None:
                                continue
                            chunk = converted
                            choices = chunk.get("choices", [])
                            if not choices:
                                # response.completed or response.incomplete —
                                # Responses API never sends [DONE]; it sends
                                # response.completed (with usage) or
                                # response.incomplete (model didn't produce output).
                                # Both signal end-of-stream.
                                if isinstance(chunk, dict) and "usage" in chunk:
                                    if (
                                        chunk.get("_incomplete")
                                        and _using_free
                                        and not started
                                        and stream_out_tokens == 0
                                    ):
                                        _incomplete_empty = True
                                        _debug(
                                            "  [stream-oai] response.incomplete with no output — treating as free "
                                            "failure"
                                        )
                                        break
                                    got_response_completed = True
                                    _responses_stream_done = True
                                    actual_usage = chunk.get("usage") or actual_usage
                                    _debug("  [stream-oai] response stream-end signal received — breaking inner loop")
                                    break
                                continue

                        first_choice = choices[0] if choices else {}
                        delta = first_choice.get("delta", {}) if isinstance(first_choice, dict) else {}
                        if not delta or not isinstance(delta, dict):
                            delta = {}

                        if not started:
                            started = True
                            # [B1] l'estimation a tourné en parallèle de la
                            # connexion upstream — résolue ici sans coût TTFB.
                            stream_in_est = await _ensure_stream_in_est()
                            yield _sse(
                                "message_start",
                                {
                                    "type": "message_start",
                                    "message": {
                                        "id": msg_id,
                                        "type": "message",
                                        "role": "assistant",
                                        "content": [],
                                        "model": original_model,
                                        "stop_reason": None,
                                        "stop_sequence": None,
                                        "usage": {
                                            "input_tokens": stream_in_est,
                                            "output_tokens": 0,
                                            "cache_read_input_tokens": 0,
                                        },
                                    },
                                },
                            )

                        # Text
                        text = ""
                        c = delta.get("content")
                        if isinstance(c, str):
                            text = c
                        elif isinstance(c, list):
                            text = "".join(
                                p.get("text", "") for p in c if isinstance(p, dict) and p.get("type") == "text"
                            )

                        if text:
                            if text_block_idx is None:
                                text_block_idx = next_block_idx
                                next_block_idx += 1
                                yield _sse(
                                    "content_block_start",
                                    {
                                        "type": "content_block_start",
                                        "index": text_block_idx,
                                        "content_block": {"type": "text", "text": ""},
                                    },
                                )
                                open_blocks.append(text_block_idx)
                            stream_out_tokens += _estimate_tokens(text)
                            yield _sse(
                                "content_block_delta",
                                {
                                    "type": "content_block_delta",
                                    "index": text_block_idx,
                                    "delta": {"type": "text_delta", "text": text},
                                },
                            )

                        # Reasoning content
                        reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                        if isinstance(reasoning, str) and reasoning:
                            if reasoning_block_idx is None:
                                reasoning_block_idx = next_block_idx
                                next_block_idx += 1
                                _debug(f"  [stream-oai] reasoning_content block_start idx={reasoning_block_idx}")
                                yield _sse(
                                    "content_block_start",
                                    {
                                        "type": "content_block_start",
                                        "index": reasoning_block_idx,
                                        "content_block": {"type": "thinking", "thinking": ""},
                                    },
                                )
                                open_blocks.append(reasoning_block_idx)
                            stream_out_tokens += _estimate_tokens(reasoning)
                            reasoning_acc += reasoning
                            yield _sse(
                                "content_block_delta",
                                {
                                    "type": "content_block_delta",
                                    "index": reasoning_block_idx,
                                    "delta": {"type": "thinking_delta", "thinking": reasoning},
                                },
                            )

                        # Tool calls
                        for tc in delta.get("tool_calls") or []:
                            api_idx = tc.get("index", 0)
                            # [2026-10-26] Appel déjà écarté (nom vide au
                            # premier delta) : ignorer aussi ses arguments.
                            if api_idx in skipped_tool_idx:
                                continue
                            if api_idx not in tool_block_idx:
                                block_idx = next_block_idx
                                next_block_idx += 1
                                tool_block_idx[api_idx] = block_idx
                                # [FIX id vide] ``dict.get(k, default)`` ne rend
                                # PAS le défaut quand la clé existe avec une
                                # valeur None/"" (fréquent : certains amonts
                                # émettent "id": null sur le 1er delta). Un id
                                # vide partait alors tel quel dans
                                # content_block_start : le client ne pouvait
                                # plus apparier son tool_result → déséquilibre
                                # structurel permanent (structural_backoff).
                                # Test de véracité obligatoire, jamais .get().
                                tc_id = tc.get("id") or _fast_id("toolu")
                                if not isinstance(tc_id, str) or not tc_id.strip():
                                    tc_id = _fast_id("toolu")
                                # [Lot L4 — A8] Restore : le nom raccourci pour
                                # l'amont Chat (≤64) redevient celui que le client
                                # a envoyé. ``used_tools`` enregistre donc le nom
                                # d'origine, comme en non-stream.
                                _raw_name = restore_tool_name(
                                    tc.get("function", {}).get("name", ""), _out_tool_map
                                )
                                # [2026-11-12] Famille absente du runtime client
                                # (``webfetch`` chez Claude Code) : le bloc part
                                # sous l'outil shell, args convertis à la clôture.
                                _fallback = (
                                    needs_shell_fallback(_raw_name, _stream_aliases)
                                    or needs_argument_rewrite(
                                        _raw_name, _stream_aliases
                                    )
                                    # Une racine factice doit être remappée sur
                                    # le JSON complet, jamais fragment par
                                    # fragment (``/work`` + ``space/...``).
                                    or bool(_stream_path_map)
                                )
                                tc_name = tool_call_target(_raw_name, _stream_aliases)
                                if not tc_name:
                                    # [2026-10-26] Un tool_use au nom vide casse
                                    # l'appariement du tool_result côté client
                                    # (mesure dsh : « requires toolCallId matching
                                    # its tool source »). On écarte l'appel plutôt
                                    # que d'émettre un bloc invalide.
                                    skipped_tool_idx.add(api_idx)
                                    _debug(
                                        f"  [stream-oai] SKIP tool_call sans nom idx={api_idx} "
                                        f"id={tc_id!r} args={str(tc.get('function', {}).get('arguments', ''))[:120]!r}"
                                    )
                                    continue
                                if not tool_call_supported(_raw_name, _stream_aliases):
                                    # [2026-11-14] Aucun outil client ne
                                    # correspond (``todowrite`` sans todo) : le
                                    # client répondrait « No such tool
                                    # available ». On retire l'appel et on
                                    # retient son nom pour le texte de repli.
                                    skipped_tool_idx.add(api_idx)
                                    _dropped_tools.append(
                                        (tc_name or _raw_name, str(tc.get("function", {}).get("arguments", "") or ""),)
                                    )
                                    _debug(
                                        f"  [stream-oai] SKIP tool_call absent du client idx={api_idx} "
                                        f"name={_raw_name!r} id={tc_id}"
                                    )
                                    continue
                                used_tools.append(tc_name)
                                _debug(
                                    f"  [stream-oai] tool_call block_start idx={block_idx} name={tc_name!r} id={tc_id}"
                                )
                                yield _sse(
                                    "content_block_start",
                                    {
                                        "type": "content_block_start",
                                        "index": block_idx,
                                        "content_block": {
                                            "type": "tool_use",
                                            "id": tc_id,
                                            "name": tc_name,
                                            "input": {},
                                        },
                                    },
                                )
                                open_blocks.append(block_idx)
                                if _fallback:
                                    _deferred_names[api_idx] = _raw_name
                                    _deferred_args[api_idx] = ""
                            if args := tc.get("function", {}).get("arguments", ""):
                                if api_idx not in args_started:
                                    args_started.add(api_idx)
                                    # [2026-10-26] Même réparation que côté Chat :
                                    # l'amont peut omettre l'ouverture ``{"``.
                                    if not args.lstrip().startswith(("{", "[")):
                                        args = _repair_tool_arguments_prefix(args)
                                stream_out_tokens += _estimate_tokens(args)
                                if api_idx in _deferred_names:
                                    _deferred_args[api_idx] = (
                                        _deferred_args.get(api_idx, "") + args
                                    )
                                else:
                                    yield _sse(
                                        "content_block_delta",
                                        {
                                            "type": "content_block_delta",
                                            "index": tool_block_idx[api_idx],
                                            "delta": {"type": "input_json_delta", "partial_json": args},
                                        },
                                    )

                    # [FIX EOF nu] Fin de flux amont sans AUCUN contenu, sans usage et sans
                    # événement terminal : l'amont a fermé après ses seuls événements
                    # d'enveloppe (response.created / response.in_progress /
                    # response.output_item.added) sans jamais émettre
                    # response.completed|response.incomplete ni le moindre delta.
                    #
                    # Sans ce test, `_incomplete_empty` reste False (il n'est posé qu'à
                    # 10748, sur un `response.incomplete` EXPLICITE), on saute donc le bloc
                    # de reprise ci-dessous (station fraîche → clé payante) et le client
                    # Anthropic reçoit un flux vide. Or `started` est False : RIEN n'est
                    # parti (vérifié : le seul yield antérieur, ~10710, pose
                    # `emitted_finish = True`), donc un retry est sûr.
                    if (
                        not started
                        and stream_out_tokens == 0
                        and actual_usage is None
                        and not got_response_completed
                        and not emitted_finish
                    ):
                        _debug(
                            "  [stream-oai] upstream EOF without terminal event "
                            "(no content, no usage) → treating as empty stream for retry"
                        )
                        _log(
                            "  stream truncated without content (upstream EOF, no terminal event)"
                            " → retry station fraîche / failover payant"
                        )
                        _incomplete_empty = True
                        _empty_eof = True

                    if _incomplete_empty and not _using_free and _attempt + 1 < _free_bound:
                        # [FIX EOF nu / jambe payante] La reprise sur flux vide était
                        # gardée par ``_using_free`` : sur le payant, un EOF amont
                        # (enveloppe Responses puis fermeture, sans contenu ni usage)
                        # terminait la requête SANS seconde chance alors que RIEN
                        # n'avait été émis au client — le retry est donc sûr.
                        _debug(
                            f"  [stream-oai] empty upstream response (paid leg) → retry {_attempt + 2}/{_free_bound}"
                        )
                        _log(
                            f"  EMPTY RESPONSE upstream (paid leg, nothing emitted) "
                            f"→ retry {_attempt + 2}/{_free_bound}"
                        )
                        continue

                    if _incomplete_empty and _using_free:
                        _refuse = _on_free_429_stream(
                            free_model, "", forced_pool=_free_forced_pool, record_global=not _empty_eof
                        )
                        if not _refuse and _attempt + 1 < effective_free_max_attempts(_free_forced_pool):
                            _log_free_model_usage(
                                _paid_model_id, free_model, "free (no auth)", "free (no auth)", 200, ip=_free_usage_ip()
                            )
                            _log(
                                f"  FREE {free_model!r} EMPTY RESPONSE (response.incomplete) → retry station fraîche "
                                f"(essai {_attempt + 2}/{effective_free_max_attempts(_free_forced_pool)})"
                            )
                            continue
                        if not _has_usable_paid_key():
                            _debug(
                                f"  [stream-oai] req_id={req_id} leg=free→refuse free_status=empty_incomplete "
                                f"free_model={free_model!r} (no usable paid key, "
                                f"strict_free={bool(IP_ROTATION.get('strict_free', False))})"
                            )
                            if _refuse:
                                yield await _stream_error_response(
                                    req_id,
                                    free_model,
                                    original_model,
                                    start_time,
                                    429,
                                    b"",
                                    protocol,
                                    thinking_type,
                                    effort,
                                    client_ip,
                                    "free (no auth)",
                                    tool_names,
                                    {
                                        "type": "error",
                                        "error": {
                                            "type": "rate_limit_error",
                                            "message": "upstream_free_empty_response: free model produced no output "
                                            "on all stations. Retry later.",
                                        },
                                    },
                                    request_body=request_body,
                                    free_status=429,
                                    error_label="upstream_free_empty_response",
                                    client_protocol="anthropic",
                                )
                                return
                            yield _sse(
                                "error",
                                {
                                    "type": "error",
                                    "error": {
                                        "type": "api_error",
                                        "message": "Free model request failed and no usable paid API key is "
                                        "configured — cannot fall back to paid. Configure a paid key or retry later.",
                                    },
                                },
                            )
                            return
                        _free_fallback_bookkeep(
                            req_id,
                            free_model,
                            200,
                            _paid_model_id,
                            "stream-oai",
                            with_host=True,
                            paid_endpoint=paid_endpoint,
                            refused=_refuse,
                        )
                        oai_body = paid_oai_body
                        endpoint = paid_endpoint
                        model_id = _paid_model_id
                        _using_free = False
                        if _refuse:
                            yield await _stream_error_response(
                                req_id,
                                free_model,
                                original_model,
                                start_time,
                                429,
                                b"",
                                protocol,
                                thinking_type,
                                effort,
                                client_ip,
                                "free (no auth)",
                                tool_names,
                                {
                                    "type": "error",
                                    "error": {
                                        "type": "rate_limit_error",
                                        "message": "upstream_free_empty_response: free model produced no output on "
                                        "all stations. Retry later.",
                                    },
                                },
                                request_body=request_body,
                                free_status=429,
                                error_label="upstream_free_empty_response",
                                client_protocol="anthropic",
                            )
                            return
                        continue
                    # Responses API: if response.completed/incomplete was
                    # received, the upstream may not close the connection.
                    # Break the outer retry loop to finalize the stream.
                    if _responses_stream_done:
                        break
            except asyncio.CancelledError:
                # [plan 18/08 §am.22/piège 19] — same watchdog-cancel
                # handling as the anthropic stream handler (see there).
                st = _free_attempt_station()
                if st is not None and _attempt == 0 and _is_watchdog_cancelled(st):
                    _debug(
                        f"  ⟳ stream watchdog-cancelled (dead tunnel, station {getattr(st, '_station', '?')}) — "
                        f"failover retry"
                    )
                    _log("  FREE STREAM on confirmed-dead tunnel cancelled → switching station")
                    if _stream_has_yielded(started, open_blocks, stream_out_tokens, ""):
                        _cb_record_failure(endpoint)
                        _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                        _ti, _ts = _thinking_flush()
                        async for ev in _terminate_after_started(
                            open_blocks, stream_out_tokens, thinking_idx=_ti, thinking_sig=_ts
                        ):
                            yield ev
                        return
                    continue
                raise
            except _FreeTunnelFailure as ftf:
                # [plan 19/08 §2] station-first: dead tunnel → retry free
                # on a FRESH station (fresh IP = fresh quota) before any
                # direct residential fallback. _using_free stays True →
                # next attempt re-enters free with fresh_station=True
                # (bad-mark → exclusion of the dead station).
                _log(
                    f"  FREE STREAM via station {getattr(ftf.station, '_station', '?')} tunnel FAILED ({ftf.cause}) → "
                    f"retry station fraîche"
                )
                if _stream_has_yielded(started, open_blocks, stream_out_tokens, ""):
                    _cb_record_failure(endpoint)
                    _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                    _ti, _ts = _thinking_flush()
                    async for ev in _terminate_after_started(
                        open_blocks, stream_out_tokens, thinking_idx=_ti, thinking_sig=_ts
                    ):
                        yield ev
                    return
                continue
            except EmptyUpstreamStream:
                # [V5.1] Ne JAMAIS avaler cette levée : c'est elle qui permet de
                # rendre un 502 au lieu d'un 200 mensonger. Ce `except Exception`
                # la convertissait en trame `upstream stream aborted` — nouveau
                # message, même défaut : le client recevait toujours 200.
                raise
            except Exception as e:
                _log(f"  ERROR stream (attempt {_attempt + 1}): {type(e).__name__}: {e}")
                _debug(f"  ✗ stream exception: {type(e).__name__}: {e}\n{traceback.format_exc()}")
                if _attempt == 0:
                    # Try alternative key on retry (handles rate-limit disguised as disconnect)
                    failed_key = _key_from_headers(hdrs, "openai")
                    if not _key_pauser.is_paused(failed_key):
                        try:
                            await _pause_key_for_quota_reset(failed_key)
                        except Exception:
                            _default_pause = float(yaml_get("key_pause", "default_pause", 60))
                            _key_pauser.pause_key(failed_key, _default_pause, "stream exception")
                    alt = _find_alternative_key(failed_key)
                    if alt:
                        _debug(f"  ⟳ stream retry with alt key: alias={alt.get('alias', '?')}")
                        _log(f"  Retrying stream with alternative key: {alt.get('alias', '?')}")
                        hdrs = _get_auth_headers("openai", entry=alt)
                    if _stream_has_yielded(started, open_blocks, stream_out_tokens, ""):
                        _cb_record_failure(endpoint)
                        _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                        _ti, _ts = _thinking_flush()
                        async for ev in _terminate_after_started(
                            open_blocks, stream_out_tokens, thinking_idx=_ti, thinking_sig=_ts
                        ):
                            yield ev
                        return
                    continue
                try:
                    # [B1] résout l'estimation différée avant le rollback
                    stream_in_est = await _ensure_stream_in_est()
                    with _token_lock:
                        _token_usage[_req_model_id]["input"] -= stream_in_est
                except Exception:
                    pass
                ak_h = _alias_for_key(_key_from_headers(hdrs, "openai"))
                await _save_request(
                    req_id,
                    _req_model_id,
                    original_model,
                    _elapsed_ms(start_time),
                    stream_in_est,
                    stream_out_tokens,
                    0,
                    success=False,
                    error=str(e),
                    protocol=protocol,
                    is_stream=True,
                    thinking=thinking_type,
                    effort=effort,
                    client_ip=client_ip,
                    account_alias=ak_h,
                    tools=tool_names,
                    tools_used=used_tools if used_tools else None,
                    request_body=request_body,
                )
                # [FIX trou] Même patron qu'à P1 : la garde `started` seule laisse sortir
                # SANS terminal l'état « des octets sont partis mais `message_start` n'a pas
                # été parsé ». `_stream_has_yielded(...)` est la sentinelle déjà utilisée par
                # toutes les protections de reprise de ce générateur.
                if _stream_has_yielded(started, open_blocks, stream_out_tokens, ""):
                    _ti, _ts = _thinking_flush()
                    for idx in open_blocks:
                        if _ti is not None and idx == _ti and _ts:
                            yield _sse(
                                "content_block_delta",
                                {
                                    "type": "content_block_delta",
                                    "index": idx,
                                    "delta": {"type": "signature_delta", "signature": _ts},
                                },
                            )
                        yield _sse("content_block_stop", {"type": "content_block_stop", "index": idx})
                    yield _sse(
                        "message_delta",
                        {
                            "type": "message_delta",
                            "delta": {"stop_reason": "error"},
                            "usage": {"output_tokens": stream_out_tokens},
                        },
                    )
                    yield _sse("message_stop", {"type": "message_stop"})
                else:
                    # [FIX trou] Rien n'est parti : sans ce cas, la 200 SSE se fermait VIDE,
                    # sans le moindre terminal ni erreur.
                    #
                    # [V5.1] Rien n'étant parti, le statut est encore libre : on LÈVE
                    # (502) au lieu d'écrire l'erreur dans un 200. C'est le jumeau du
                    # bloc corrigé dans le générateur natif Anthropic — le test
                    # comportemental a montré que c'est CELUI-CI que sert un modèle à
                    # protocole `openai` appelé sur `/v1/messages` (cas de `big-pickle`).
                    _log("  stream failed before any output → 502 (no empty 200)")
                    _note_empty_stream(
                        free_model if _using_free else model_id,
                        "free" if _using_free else "paid",
                    )
                    if _can_fail_with_http_status(False):
                        raise EmptyUpstreamStream(
                            f"flux amont vide avant tout octet (modèle={free_model if _using_free else model_id})"
                        ) from None
                    yield _sse(
                        "error",
                        {
                            "type": "error",
                            "error": {"type": "api_error", "message": "upstream produced no output"},
                        },
                    )
                return
            else:
                break
        else:
            # Loop exhausted without [DONE] and without break.
            # If got_response_completed is True, finalize below (after the loop).
            pass

        # Responses API: response.completed / response.incomplete was received
        # but the upstream didn't close the connection (so the for loop
        # continued until the timeout). Finalize the stream properly.
        if got_response_completed and not emitted_finish:
            _debug("  [stream-oai] post-loop: finalizing Responses API stream")
            _ti, _ts = _thinking_flush()
            # [B1] résout l'estimation différée avant réconciliation
            stream_in_est = await _ensure_stream_in_est()
            _deferred_post = {
                tool_block_idx[_api]: (_raw, _deferred_args.get(_api, ""))
                for _api, _raw in _deferred_names.items()
                if _api in tool_block_idx
            }
            async for ev in _finalize_and_close_stream(
                started,
                open_blocks,
                text_block_idx,
                reasoning_block_idx,
                tool_block_idx,
                stream_out_tokens,
                actual_usage,
                model_id,
                stream_in_est,
                msg_id,
                original_model,
                _token_usage,
                _token_lock,
                _using_free,
                _paid_model_id,
                free_model,
                start_time,
                req_id,
                _req_model_id,
                protocol,
                thinking_type,
                effort,
                client_ip,
                hdrs,
                tool_names,
                used_tools,
                request_body,
                reasoning_signature=_ts,
                deferred_args=_deferred_post,
                dropped_tools=_dropped_tools,
                tool_aliases=_stream_aliases,
                shell_kind=_client_shell_kind,
                path_map=_stream_path_map,
            ):
                yield ev
            emitted_finish = True
        # Fix: guarantee finish_reason on truncated stream (EOF without [DONE] / response.completed)
        # [FIX trou] Sentinelle élargie : ce générateur ne tient pas de `_bytes_flushed`, et
        # `_finalize_and_close_stream` émet `message_start` en interne SANS poser le `started`
        # de cette fonction. La garde `started` seule pouvait donc sortir sans terminal.
        if _stream_has_yielded(started, open_blocks, stream_out_tokens, "") and not emitted_finish:
            # [FIX libellé] idem P1 : le code émet ``stop_reason: "error"``, pas un « stop ».
            _debug("  [stream-oai] truncated without terminal → stop_reason=error")
            _log("  stream truncated without terminal event → stop_reason=error (mid-stream failure)")
            _ti, _ts = _thinking_flush()
            async for ev in _terminate_after_started(
                open_blocks, stream_out_tokens, thinking_idx=_ti, thinking_sig=_ts
            ):
                yield ev
            emitted_finish = True
        elif got_response_completed and not emitted_finish:
            # [FIX faux rouge] L'amont a TERMINÉ normalement (``response.completed``) : le
            # terminal manquait, mais signaler ``stop_reason: "error"`` présentait un tour
            # RÉUSSI comme un échec — un harness abandonne alors une tâche pourtant finie.
            # On émet un terminal PROPRE, avec la raison réelle (tour d'outil vs fin de tour).
            _debug(
                "  [stream-oai] Responses completed without prior finalize → proper terminal "
                f"({'tool_use' if used_tools else 'end_turn'})"
            )
            _log("  stream terminal synthesized after response.completed (no error)")
            _ti, _ts = _thinking_flush()
            async for ev in _terminate_after_started(
                open_blocks,
                stream_out_tokens,
                thinking_idx=_ti,
                thinking_sig=_ts,
                stop_reason=("tool_use" if used_tools else "end_turn"),
            ):
                yield ev
            emitted_finish = True
        # [FIX corps vide] Flux amont terminé sans qu'AUCUN octet n'ait été envoyé au client
        # ET sans événement terminal : les deux branches ci-dessus ne couvrent que
        # `started` et `got_response_completed`. Sans ce test, le client Anthropic recevait
        # un `200 text/event-stream` TOTALEMENT vide — aucune erreur, aucun log — soit
        # exactement le « ça s'arrête d'un coup » sans diagnostic.
        # Sûreté : la sentinelle est `_stream_has_yielded(...)` et NON `started` — voir la
        # note ci-dessus : un contenu déjà parti avec `started=False` déclencherait sinon un
        # FAUX ROUGE (`event: error` après du contenu), en plus du trou symétrique.
        if not _stream_has_yielded(started, open_blocks, stream_out_tokens, "") and not emitted_finish:
            _debug("  [stream-oai] upstream produced no output at all → error event (voir note V5.1)")
            _log("  stream truncated before first event (upstream EOF, no content) → error event")
            # [V5.1 — pourquoi ce chemin n'est PAS passé au 502] Le correctif
            # consiste à lever quand rien n'a été envoyé (en-têtes pas partis,
            # statut encore libre). Ce générateur ne tient pas de `_bytes_flushed`
            # (cf. note en 14829) : sa sentinelle est `_stream_has_yielded`, qui
            # peut être fausse alors que des octets sont déjà partis verbatim.
            # Lever dans ce cas couperait un flux qui livrait du contenu — pire
            # que le défaut d'origine. On garde donc l'événement `error` ici, et
            # le reste du travail est d'ajouter la sentinelle manquante.
            _note_empty_stream(
                free_model if _using_free else model_id,
                "free" if _using_free else "paid",
            )
            yield _sse(
                "error",
                {
                    "type": "error",
                    "error": {"type": "api_error", "message": "upstream produced no output"},
                },
            )
            emitted_finish = True
        return

    # [Compaction tiny-retry] stream de compactage sans outils (openai-via) :
    # fetch bufferisé + 1 refetch station fraîche sur tiny, puis SSE
    # Anthropic synthétisé (échec → None → live streaming inchangé).
    _buf_oa = await _buffered_compaction_stream(
        porte="messages",
        request=request,
        req_id=req_id,
        original_model=original_model,
        model_id=model_id,
        endpoint=endpoint,
        protocol="openai",
        headers=headers,
        send_body=oai_body,
        paid_body=oai_body,
        client_ip=client_ip,
        start_time=start_time,
        is_stream=is_stream,
        thinking_type=thinking_type,
        effort=effort,
        tool_names=tool_names,
        request_body=request_body,
        is_compaction=_is_compaction,
    )
    if _buf_oa is not None:
        return _buf_oa
    _mark_stream_start(model_id)
    return StreamingResponse(
        _sse_pump(
            stream_gen(headers),
            on_error=_note_sse_abort,
            error_event=_SSE_ERR_ANTHROPIC,
            idle_timeout=_SSE_IDLE_TIMEOUT,
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )
