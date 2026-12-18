"""[025 T023] Handler ``/v1/chat/completions`` extrait d'opencode.py.

Corps (avec ses générateurs imbriqués) déplacé verbatim ; les globales de la
façade sont liées via ``app.handlers._runtime.get_runtime()`` (résolution
À L'APPEL, patchs de test ``oc.*`` conservés). Route ré-enregistrée dans la
façade.
"""

from __future__ import annotations

import contextlib

# ruff: noqa: F821, F841  # noms de la façade injectés par le proxy runtime
from fastapi import Request

from app.handlers._runtime import get_runtime


async def chat_completions(request: Request):
    rt = get_runtime()
    httpx = rt.httpx
    API_KEYS = rt.API_KEYS
    AllKeysPausedError = rt.AllKeysPausedError
    ChatSseToAnthropicState = rt.ChatSseToAnthropicState
    DEBUG = rt.DEBUG
    FreeRefusal = rt.FreeRefusal
    IP_ROTATION = rt.IP_ROTATION
    JSONResponse = rt.JSONResponse
    MAX_BODY_SIZE = rt.MAX_BODY_SIZE
    MODELS = rt.MODELS
    Request = rt.Request
    Response = rt.Response
    ResponsesSseState = rt.ResponsesSseState
    StreamingResponse = rt.StreamingResponse
    UpstreamError = rt.UpstreamError
    _ChatToolCallHealer = rt._ChatToolCallHealer
    _CompactionTunnelDone = rt._CompactionTunnelDone
    _FreeTunnelFailure = rt._FreeTunnelFailure
    _SSE_ERR_OPENAI = rt._SSE_ERR_OPENAI
    _SSE_IDLE_TIMEOUT = rt._SSE_IDLE_TIMEOUT
    _TOOL_NAME_MAP_KEY = rt._TOOL_NAME_MAP_KEY
    _alias_for_key = rt._alias_for_key
    _anthropic_error = rt._anthropic_error
    _auth_window_message = rt._auth_window_message
    _buffered_compaction_stream = rt._buffered_compaction_stream
    _cached_response_headers = rt._cached_response_headers
    _capture_client_anthropic_betas = rt._capture_client_anthropic_betas
    _capture_free_stream_error_body = rt._capture_free_stream_error_body
    _cb_record_failure = rt._cb_record_failure
    _cb_record_stream_success = rt._cb_record_stream_success
    _cb_should_allow = rt._cb_should_allow
    _cfg_settings = rt._cfg_settings
    _chat_to_responses_request = rt._chat_to_responses_request
    _check_datapolicy_guard = rt._check_datapolicy_guard
    _clamp_native_output_limit = rt._clamp_native_output_limit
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
    _finalize_stream_tokens = rt._finalize_stream_tokens
    _find_alternative_key = rt._find_alternative_key
    _forwarded_usage = rt._forwarded_usage
    _free_429_stream_decision = rt._free_429_stream_decision
    _free_admission_refused = rt._free_admission_refused
    _free_attempt_station = rt._free_attempt_station
    _free_attempts_active = rt._free_attempts_active
    _free_exception_fallback_mode = rt._free_exception_fallback_mode
    _free_fallback_bookkeep = rt._free_fallback_bookkeep
    _free_non429_cooldown_strict = rt._free_non429_cooldown_strict
    _free_path_map = rt._free_path_map
    _free_preflight_gate = rt._free_preflight_gate
    _free_proxy_mode = rt._free_proxy_mode
    _free_refusal_response = rt._free_refusal_response
    _free_stream_refuse_bytes = rt._free_stream_refuse_bytes
    _free_usage_ip = rt._free_usage_ip
    _get_auth_headers = rt._get_auth_headers
    _get_client_ip = rt._get_client_ip
    _handle_chat_gemini = rt._handle_chat_gemini
    _handle_web_fetch = rt._handle_web_fetch
    _handle_web_search = rt._handle_web_search
    _has_free_leg = rt._has_free_leg
    _has_usable_paid_key = rt._has_usable_paid_key
    _huge_context_verdict = rt._huge_context_verdict
    _install_client_tool_schemas = rt._install_client_tool_schemas
    _is_compaction_shape = rt._is_compaction_shape
    _is_credit_exhaustion = rt._is_credit_exhaustion
    _is_native_compaction = rt._is_native_compaction
    _is_retriable_datapolicy = rt._is_retriable_datapolicy
    _is_watchdog_cancelled = rt._is_watchdog_cancelled
    _json_dumps = rt._json_dumps
    _json_dumps_str = rt._json_dumps_str
    _json_loads = rt._json_loads
    _key_from_headers = rt._key_from_headers
    _key_pauser = rt._key_pauser
    _log = rt._log
    _log_and_save_error = rt._log_and_save_error
    _log_free_model_usage = rt._log_free_model_usage
    _make_stream_retry_loop = rt._make_stream_retry_loop
    _mark_requested_model = rt._mark_requested_model
    _mark_stream_start = rt._mark_stream_start
    _maybe_condense = rt._maybe_condense
    _maybe_proactive_condense = rt._maybe_proactive_condense
    _normalize_chat_reasoning_chunk = rt._normalize_chat_reasoning_chunk
    _note_empty_stream = rt._note_empty_stream
    _note_sse_abort = rt._note_sse_abort
    _official_cli_fast_path_applies = rt._official_cli_fast_path_applies
    _official_cli_free_attempt = rt._official_cli_free_attempt
    _on_free_429_stream = rt._on_free_429_stream
    _open_free_stream = rt._open_free_stream
    _open_via_pool = rt._open_via_pool
    _openai_error = rt._openai_error
    _path_map_from_body = rt._path_map_from_body
    _pause_key_for_quota_reset = rt._pause_key_for_quota_reset
    _persist_free_400_wire = rt._persist_free_400_wire
    _record_free_completion = rt._record_free_completion
    _redact = rt._redact
    _resolve_effort = rt._resolve_effort
    _resolve_free_model = rt._resolve_free_model
    _resp_json_or_empty = rt._resp_json_or_empty
    _response_cache = rt._response_cache
    _response_cache_namespace = rt._response_cache_namespace
    _responses_sse_to_chat_deltas = rt._responses_sse_to_chat_deltas
    _responses_to_chat_response = rt._responses_to_chat_response
    _restore_tier_context_from_cache_headers = rt._restore_tier_context_from_cache_headers
    _route_for = rt._route_for
    _sanitize_headers = rt._sanitize_headers
    _save_and_log_request = rt._save_and_log_request
    _save_request = rt._save_request
    _should_retry_empty_stream = rt._should_retry_empty_stream
    _sse_pump = rt._sse_pump
    _stream_cache_delta = rt._stream_cache_delta
    _stream_content_started = rt._stream_content_started
    _stream_error_detail = rt._stream_error_detail
    _stream_error_response = rt._stream_error_response
    _stream_has_yielded = rt._stream_has_yielded
    _tier_headers = rt._tier_headers
    _token_lock = rt._token_lock
    _token_usage = rt._token_usage
    _truncate = rt._truncate
    _try_free_model_first = rt._try_free_model_first
    _unwrap_responses_envelope = rt._unwrap_responses_envelope
    _update_token_usage = rt._update_token_usage
    _upstream_max_retries = rt._upstream_max_retries
    _warn_huge_context = rt._warn_huge_context
    _web_nondet_injected = rt._web_nondet_injected
    adapt_chat_completion = rt.adapt_chat_completion
    anthropic_to_openai_response = rt.anthropic_to_openai_response
    app = rt.app
    asyncio = rt.asyncio
    build_tool_alias_map = rt.build_tool_alias_map
    chat_sse_to_anthropic_events = rt.chat_sse_to_anthropic_events
    detect_shell_kind = rt.detect_shell_kind
    effective_free_max_attempts = rt.effective_free_max_attempts
    ensure_min_tokens = rt.ensure_min_tokens
    get_model_config = rt.get_model_config
    get_server_compaction = rt.get_server_compaction
    openai_to_anthropic_request = rt.openai_to_anthropic_request
    restore_chat_response_tool_names = rt.restore_chat_response_tool_names
    sanitize_chat_tool_names = rt.sanitize_chat_tool_names
    strip_synthetic_thinking = rt.strip_synthetic_thinking
    time = rt.time
    traceback = rt.traceback
    urllib = rt.urllib
    yaml_get = rt.yaml_get
    req_id = _fast_id("chatcmpl")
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
        return _openai_error(413, f"Request body too large ({len(body_bytes)} bytes, max {MAX_BODY_SIZE})")

    try:
        body = _json_loads(body_bytes)
    except Exception:
        _debug("  400: invalid JSON body")
        return _openai_error(400, "invalid json")

    original_model = body.get("model", "")
    _mark_requested_model(original_model)
    # [official-cli 2026-12-12] Fast path pour les modèles chat free. La
    # requête HTTP reconstruite est refusée en 429 sur des IP où le client
    # officiel réel répond 200 (limite d'identité, pas quota IP). Émission
    # via le client officiel opt-in, avant le chemin HTTP multi-stations.
    try:
        from free.official_cli import enabled as _oc_enabled
    except Exception:
        _oc_enabled = None  # type: ignore[assignment]
    if _oc_enabled is not None and _oc_enabled():
        _oc_original = str(original_model or "").strip()
        _oc_target = None
        try:
            _oc_target = _resolve_free_model(_oc_original)
        except Exception:
            _oc_target = None
        # Le CLI ne transporte que le dernier message texte : une requête à
        # outils doit suivre le chemin HTTP free complet pour garder tool_calls.
        if _official_cli_fast_path_applies(_oc_original, _oc_target, body):
            try:
                _oc_result = await _official_cli_free_attempt(body, _oc_target)
            except Exception:
                _oc_result = None
            if _oc_result is not None:
                _oc_resp, _oc_ip = _oc_result
                _oc_headers = {"X-Free-IP": str(_oc_ip or "")}
                _oc_headers.update(dict(_tier_headers()))
                if bool(body.get("stream")):
                    return StreamingResponse(
                        _oc_resp.aiter_bytes(),
                        media_type="text/event-stream",
                        headers=_oc_headers,
                    )
                _oc_payload = _oc_resp.json()
                if _oc_payload.get("usage") is None:
                    _oc_payload.pop("usage", None)
                return JSONResponse(_oc_payload, headers=_oc_headers)
    tool_names = _extract_tool_names(body)
    request_body = body  # Capture original request before mutation
    _install_client_tool_schemas(body)
    _debug(f"[chat] req_id={req_id} model={original_model!r} tools={tool_names} ip={client_ip}")
    # [Phase 1 compaction] Détection shape stricte sur le body ORIGINAL
    # (avant remap model / ensure_min_tokens) — miroir du handler messages.
    # Borne lue LIVE (hot-reload safe) via get_server_compaction, défaut 1000.
    try:
        _min_chars = get_server_compaction("min_chars_implicit", 1000)
        _is_compaction = bool(_is_compaction_shape(body, min_chars_implicit=_min_chars))
    except Exception:
        _is_compaction = False
    if _is_compaction:
        _msgs = body.get("messages", [])
        _n = len(_msgs) if isinstance(_msgs, list) else 0
        try:
            _native = bool(_is_native_compaction(body))
        except Exception:
            _native = False
        _log(
            f"  [compaction] req_id={req_id} model={original_model!r} msgs={_n} body={len(body_bytes)}B "
            f"native={int(_native)}"
        )
    if DEBUG:
        _debug(f"[chat] headers={_sanitize_headers(dict(request.headers))}")
        _debug(f"[chat] body=\n{_redact(_truncate(body))}")
    route = _route_for(original_model)
    if route is None:
        _debug(f"[chat] ✗ no route found for {original_model!r}")
        _dep = _deprecated_model_response(original_model, "openai")
        if _dep is not None:
            return _dep
        available = sorted(MODELS.keys())
        return JSONResponse(
            status_code=404,
            content={"error": f"Model not found: {original_model!r}", "available_models": available,},
        )
    model_id = route["model"]
    body = _clamp_native_output_limit(body, model_id)
    cfg = get_model_config(model_id)
    endpoint = cfg["endpoint"]
    protocol = cfg["protocol"]
    _debug(f"[chat] route: {original_model!r} → {model_id} | {protocol} | endpoint={endpoint}")

    # [V8.5] Mauvais protocole (voir handler messages) : un modèle SystemOne
    # n'accepte pas un corps de chat. Le dire vaut mieux que laisser l'amont
    # répondre « Invalid request » et faire croire à une panne.
    if "systemone" in (endpoint or ""):
        _log(f"  [chat] ✗ {original_model!r} est un modèle SystemOne, pas un chat")
        return _openai_error(
            400,
            f"Model {original_model!r} uses the SystemOne protocol "
            f"(questions/state), not chat. POST it to /v1/systemone instead.",
        )

    # [Compaction garde opt-in] voir handler messages (warn log / deny 413).
    _huge_level, _huge_msg = _huge_context_verdict(body, body_bytes)
    if _huge_level == "deny":
        return _openai_error(413, _huge_msg)
    if _huge_level == "warn":
        _log(f"  [compaction] {_huge_msg} model={original_model!r}")

    body = dict(body)
    body["model"] = model_id

    # [audit 2026-10-30] Official proactive compaction trigger.
    try:
        _pc = await _maybe_proactive_condense(
            body,
            body_bytes,
            model_id=model_id,
            endpoint=endpoint,
            protocol=protocol,
            history_api="chat",
            history_messages=body.get("messages"),
            request=request,
            req_id=req_id,
            forced_pool=getattr(request.state, "_geo_forced_pool", None),
        )
        if _pc:
            body["messages"] = _pc
    except Exception as _pc_err:
        _debug(f"  [compaction] proactive chat skipped: {type(_pc_err).__name__}: {_pc_err}")

    is_stream = body.get("stream", False)

    # [audit 2026-10-30] Native Google Gemini upstream.
    if protocol == "gemini":
        return await _handle_chat_gemini(
            body,
            model_id=model_id,
            endpoint=endpoint,
            original_model=original_model,
            request=request,
            req_id=req_id,
            is_stream=bool(is_stream),
            client_ip=client_ip,
            thinking_type="none",
            effort=str(body.get("reasoning_effort") or "none"),
            tool_names=tool_names,
            request_body=request_body,
        )

    # [2026-10-25] Refus de quota AVANT d'ouvrir le flux : un vrai 429 lisible
    # au lieu d'un 200 + data:{"error":…}. No-op dès qu'une station peut servir
    # (voir _free_preflight_retry_after : warmup, rotation, repli payant).
    # [2026-11-07] Les cooldowns courts sont attendus en interne : le client
    # desktop ne doit plus voir « Request quota exhausted » pour 20-50 s.
    if is_stream and not _is_compaction:
        _pf_resp = await _free_preflight_gate(model_id, route="chat")
        if _pf_resp is not None:
            return _pf_resp

    thinking_raw = body.get("thinking") if isinstance(body.get("thinking"), dict) else {}
    thinking_type = thinking_raw.get("type", "none") if isinstance(thinking_raw, dict) and thinking_raw else "none"
    effort = (
        (body.get("output_config", {}).get("effort") if isinstance(body.get("output_config"), dict) else None)
        or body.get("effort")
        # [correctif Muse 2026-12-11] Le client Chat direct nomme le champ
        # ``reasoning_effort`` : sans lui ici, la base journalisait
        # ``effort=none`` alors que le client demandait ``max``/``minimal``.
        or body.get("reasoning_effort")
        or (thinking_raw.get("effort") if isinstance(thinking_raw, dict) else None)
        or "none"
    )

    # Tool filtering removed — all tools are forwarded as-is

    # Normalize effort/thinking -> reasoning_effort for OpenAI direct clients (mimo/spark)
    # [Lot L2] SOURCE UNIQUE (``config.effort_policy``). Ce bloc portait le 4ᵉ
    # mapping divergent de la notion d'effort : une table **par famille de
    # modèle** codée en dur (``glm-5*``, ``deepseek-v4*``, sinon) et **sans
    # plafond config** — un ``effort: high`` ne donnait donc pas le même
    # résultat ici (P3) qu'en P2/P4/P6 (A1). ``resolve_effort`` lit les mêmes
    # formes clientes et applique ``thinking.effort_caps``.
    if "reasoning_effort" not in body:
        _decision = _resolve_effort(body, model_id)
        if _decision.wants and _decision.level:
            body["reasoning_effort"] = _decision.level
            _debug(
                f"[chat] effort: {model_id} → reasoning_effort={_decision.level} "
                f"(source={_decision.source}, explicit={_decision.explicit})"
            )
            # Journalisation historique : ``effort`` reste le niveau résolu.
            effort = _decision.level

    # [Lot L2 — A4] Parité du plancher de max_tokens.
    # ``ensure_min_tokens`` est appelé sur P1 (8768), P2 (10102) et P6 (13190)
    # mais était ABSENT de ce handler : un client Chat direct pouvait donc
    # demander ``max_tokens=16`` sur un modèle à raisonnement étendu, ce qui
    # tronque la réponse avant la fin du raisonnement. Même garde ici.
    # No-op quand max_tokens/max_output_tokens sont absents (comme ailleurs).
    body = ensure_min_tokens(body)

    # Handle web_search / web_fetch (v3.3)
    await _handle_web_search(body, model_id, protocol)
    await _handle_web_fetch(body, model_id, protocol)
    # ── Orphan guard (handler-level) ──
    # Garde chaînage : vers /responses avec previous_response_id, pas de filtre.
    _chain_guard = body if "/responses" in (endpoint or "") else None
    if isinstance(body, dict):
        if "messages" in body:
            body["messages"] = _drop_orphan_tool_messages(body["messages"], _chain_guard)
        elif "input" in body:
            body["input"] = _drop_orphan_responses_input(body["input"], _chain_guard)

    _log(
        f"→ {original_model!r} → {model_id} | {protocol} | chat/completions | stream={is_stream} | "
        f"thinking={thinking_type} | effort={effort} | "
        f"ip={client_ip}"
    )

    _geo_gate = await _enforce_geo_gate(route, request, is_stream=bool(is_stream), protocol="openai")
    if _geo_gate is not None:
        return _geo_gate

    # Circuit breaker check
    if not _cb_should_allow(endpoint):
        _log(f"  CIRCUIT BREAKER OPEN — fast-failing request to {endpoint}")
        return _openai_error(503, "Service temporarily unavailable (circuit breaker open)")

    # ── OpenAI passthrough ─────────────────────────────────────
    if protocol == "openai":
        # [TROU 2 — A8] Sanitize-aller des noms d'outils : un client Chat
        # (Anthropic autorise 200 caractères) peut envoyer un nom > 64, que
        # l'amont Chat refuse en 400 (`name must be at most 64 characters`) ou
        # tronque. P3 était un passthrough intégral : le nom partait tel quel et
        # rien ne le restaurait au retour. Le corps réellement envoyé (jambe paid
        # ET jambe free) reçoit ici des noms ≤64 ; la map {short: original} est
        # déposée dans le corps (clé privée, strippée par `_serialize_json_body`)
        # puis poppée localement pour le restore-retour (non-stream et stream).
        # Portée volontairement limitée à cette branche : P4 (amont Anthropic)
        # accepte 200 caractères et n'a pas de rename à faire.
        body = sanitize_chat_tool_names(body)
        try:
            headers = _get_auth_headers("openai")
        except AllKeysPausedError as e:
            # [Étape 2A — A1/A3] Si aucune clé payante utilisable (état
            # no-valid-keys : API_KEYS vide OU .env vide OU tout pausé),
            # le free-first est la voie principale — jamais de jambe paid
            # condamnée au 401/403. Succès free → réponse directe (200) ;
            # FreeQuotaExhausted (quota/strict_free, A2) → refus corrélé
            # 429+Retry-After, jamais le placeholder 503 trompeur.
            # Si des clés valides existent mais sont momentanément pausées,
            # comportement legacy conservé : free-first puis 503 générique.
            # [2026-10-29] En streaming, ne JAMAIS rendre le 503 « prochain
            # essai » : `openai_stream` ci-dessous tente la jambe free avant
            # l'auth et n'a pas besoin de clé. Sans ça, `/v1/chat/completions`
            # stream avec une clé morte répondait 503 alors que le même appel
            # non-stream passait en gratuit (mesuré sur deepseek-free).
            _free_stream_ok = bool(is_stream and _has_free_leg(model_id))
            if _free_stream_ok:
                _debug(
                    f"  [chat] req_id={req_id} leg=free-only stream, no usable paid key → free-direct via openai_stream"
                )
                headers = {}
            elif _has_free_leg(model_id):
                # Non-streaming: try free model
                try:
                    free_result = await _try_free_model_first(
                        body,
                        {},
                        "openai",
                        model_id,
                        forced_pool=getattr(request.state, "_geo_forced_pool", None),
                        req_id=req_id,
                    )
                    if free_result is not None:
                        resp, _, _actual_model, _actual_ip = free_result
                        data = (
                            resp.json()
                            if resp.headers.get("content-type", "").startswith("application/json")
                            else {}
                        )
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
                            content=_json_dumps_str(data, ensure_ascii=False),
                            media_type="application/json",
                        )
                except FreeRefusal as fq_err:
                    return _free_refusal_response(fq_err, "openai")
                except Exception as fail_err:
                    _debug(f"  [free] free model attempt failed: {fail_err}")
            if not _free_stream_ok:
                retry_after = int(e.retry_after) + 1
                return Response(
                    content=_json_dumps_str(
                        {
                            "error": {
                                "message": f"All API keys exhausted. Retry after {retry_after}s.",
                                "type": "api_error",
                                "code": "503",
                            }
                        }
                    ),
                    status_code=503,
                    media_type="application/json",
                    headers={"Retry-After": str(retry_after)},
                )

        if not is_stream:
            # Response cache (mirrors the anthropic non-stream handler) [8]
            # [Phase 1 compaction] shape-compaction jamais cachée (idem messages).
            cache_key = (
                None
                if _is_compaction or _web_nondet_injected.get()
                else _response_cache.make_key(
                    body,
                    body_bytes=body_bytes,
                    namespace=_response_cache_namespace(request, model_id, endpoint, "response"),
                )
            )
            cached = cache_key and _response_cache.get(cache_key)
            if cached:
                cached_body, cached_headers = cached
                _restore_tier_context_from_cache_headers(cached_headers)
                _debug(f"  [chat] response cache HIT ({len(cached_body)} bytes)")
                return Response(
                    content=cached_body,
                    headers={**cached_headers, "X-Cache": "HIT"},
                    media_type="application/json",
                )
            # Try free model first if available
            _geo_tunnel = getattr(request.state, "_geo_force_tunnel", False)
            _condensed_ok = False  # [Compaction] retry condensé réussi → skip put cache (jamais de cache des résumés)
            try:
                free_result = await _try_free_model_first(
                    body,
                    headers,
                    "openai",
                    model_id,
                    forced_pool=getattr(request.state, "_geo_forced_pool", None),
                    req_id=req_id,
                )
                if free_result is not None:
                    resp, _, _actual_model, _actual_ip = free_result
                    model_id = _actual_model
                else:
                    # [Étape 2A — A1] no-valid-keys : le free a échoué sans
                    # lever (non-strict ou échec non-429 hors strict). Ne
                    # jamais appeler la jambe paid — sans clé utilisable c'est
                    # un 401/403 condamné qui produirait le trompeur
                    # « model/region may be restricted ». Erreur locale
                    # explicite à la place.
                    if not _has_usable_paid_key():
                        _debug(
                            f"  [chat] req_id={req_id} leg=paid-skipped no usable paid key (free failed) → erreur "
                            f"locale"
                        )
                        return _openai_error(
                            503,
                            "Free model request failed and no usable paid API key "
                            "is configured — cannot fall back to paid. "
                            "Configure a paid key or retry later.",
                        )
                    # Convert to Responses API format if endpoint requires it (muse-spark)
                    paid_body = _chat_to_responses_request(body) if "/responses" in endpoint else body
                    # V5.1 best-practice : stream flag explicite (évite response.created en non-stream)
                    if "/responses" in endpoint:
                        paid_body["stream"] = bool(is_stream)
                    if _geo_tunnel:
                        # Axe A: geo-restricted paid → must route through tunnel station
                        async with _open_via_pool(
                            endpoint,
                            paid_body,
                            headers,
                            is_stream=False,
                            forced_pool=getattr(request.state, "_geo_forced_pool", None),
                        ) as resp:
                            headers = dict(resp.headers)
                    else:
                        resp, headers = await _do_request_with_retry(endpoint, paid_body, headers, "openai")
            except FreeRefusal as e:
                return _free_refusal_response(e, "openai")
            except UpstreamError as e:
                return JSONResponse(status_code=e.status_code, content={"error": str(e)})
            account_alias = _alias_for_key(_key_from_headers(headers, "openai"))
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
                # Pause key on credit/balance errors (400) and retry with alt key
                if resp.status_code == 400 and _is_credit_exhaustion(resp.text):
                    failed_key = _key_from_headers(headers, "openai")
                    _key_pauser.pause_key(
                        failed_key,
                        _key_pauser._max_pause,
                        f"400 credit error: {_redact(resp.text, 80)}",
                    )
                    alt = _find_alternative_key(failed_key)
                    if alt:
                        _log("  400 credit error on key, retrying with alternative key")
                        headers = _get_auth_headers("openai", entry=alt)
                        try:
                            resp, headers = await _do_request_with_retry(endpoint, body, headers, "openai")
                            if resp.status_code == 200:
                                account_alias = _alias_for_key(_key_from_headers(headers, "openai"))
                            else:
                                return _openai_error(503, "All API keys exhausted. Check your billing.")
                        except UpstreamError as e:
                            return JSONResponse(status_code=e.status_code, content={"error": str(e)})
                # [Compaction voie unifiée] condense-and-retry réactif (chat) :
                # 400-overflow constaté, non-stream uniquement, APRÈS le
                # credit-retry et AVANT le relais d'erreur. Fail-open total :
                # enabled=false → passthrough ; condensé None → fall through ;
                # retry re-overflow/échec → relais intact ; 1 tentative max.
                if resp.status_code == 400 and not is_stream and not _is_compaction:
                    try:
                        _ch_cfg = get_server_compaction()
                    except Exception:
                        _ch_cfg = {}
                    try:
                        _ch_on = bool(_ch_cfg.get("enabled", False)) if isinstance(_ch_cfg, dict) else False
                    except Exception:
                        _ch_on = False
                    if _ch_on and not _is_compaction:
                        try:
                            _ch_hist = body.get("messages") if isinstance(body, dict) else None
                            _ch_condensed = None
                            if isinstance(_ch_hist, list) and _ch_hist:
                                try:
                                    _ch_ovr = get_server_compaction("summarizer_model_override", None)
                                except Exception:
                                    _ch_ovr = None
                                (_ch_model, _ch_ep, _ch_proto, _ch_api, _ch_free, _ch_seed) = (
                                    _compaction_summarizer_plan_full(
                                        model_id, _ch_ovr, endpoint=endpoint, protocol="openai", api=None
                                    )
                                )
                                try:
                                    _ch_api = _ch_api or ("responses" if "/responses" in str(_ch_ep or "") else "chat")
                                except Exception:
                                    _ch_api = "chat"
                                try:
                                    _ch_mk = get_server_compaction("summary_max_tokens", 2048)
                                except Exception:
                                    _ch_mk = 2048
                                try:
                                    _ch_mk = min(max(int(_ch_mk), 1), 32000)
                                except Exception:
                                    _ch_mk = 2048
                                try:
                                    _ch_keep = get_server_compaction("keep_recent_pairs", 4)
                                except Exception:
                                    _ch_keep = 4
                                try:
                                    _ch_keep = int(_ch_keep) if isinstance(_ch_keep, int) else 4
                                except Exception:
                                    _ch_keep = 4
                                try:
                                    _ch_to = get_server_compaction("timeout_s", 60)
                                except Exception:
                                    _ch_to = 60
                                try:
                                    _ch_to = int(_ch_to) if isinstance(_ch_to, int) else 60
                                except Exception:
                                    _ch_to = 60
                                try:
                                    _ch_markers = get_server_compaction("overflow_markers", None)
                                except Exception:
                                    _ch_markers = None
                                try:
                                    _ch_condensed = await _maybe_condense(
                                        _ch_hist,
                                        status_code=resp.status_code,
                                        body_text=resp.text,
                                        model_id=_ch_model,
                                        endpoint=_ch_ep,
                                        protocol=_ch_proto,
                                        auth_headers_fn=lambda proto, _f=_ch_free, _e=_ch_ep: (
                                            _compaction_summarizer_headers(_f, proto, _e)
                                        ),
                                        do_request_fn=lambda ep, b, h, pr, _f=_ch_free, _s=_ch_seed: (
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
                                        summary_max_tokens=_ch_mk,
                                        keep_recent_pairs=_ch_keep,
                                        keep_tokens=get_server_compaction("keep_tokens", None),
                                        estimate_tokens_fn=_estimate_input_tokens,
                                        timeout_s=_ch_to,
                                        markers=_ch_markers,
                                        api=_ch_api,
                            history_api="chat",
                            full_history=not _ch_free,
                            max_attempts=get_server_compaction("max_attempts", 1),
                            keep_tail=get_server_compaction("keep_tail", True),
                                    )
                                except Exception:
                                    _ch_condensed = None
                        except Exception:
                            _ch_condensed = None
                        if _ch_condensed:
                            try:
                                _ch_retry_src = dict(body) if isinstance(body, dict) else {}
                                _ch_retry: dict | None
                                if isinstance(_ch_retry_src.get("messages"), list):
                                    _ch_retry = _ch_retry_src
                                    _ch_retry["messages"] = list(_ch_condensed)
                                else:
                                    _ch_retry = None
                                if isinstance(_ch_retry, dict):
                                    _ch_retry["model"] = model_id
                                    _ch_retry["stream"] = False
                                    with contextlib.suppress(Exception):
                                        _ch_map = body.get(_TOOL_NAME_MAP_KEY)
                                        if _ch_map is not None:
                                            _ch_retry[_TOOL_NAME_MAP_KEY] = _ch_map
                                    try:
                                        _ch_tunnel = bool(getattr(request.state, "_geo_force_tunnel", False))
                                    except Exception:
                                        _ch_tunnel = False
                                    if _ch_tunnel:
                                        async with _open_via_pool(
                                            endpoint,
                                            _ch_retry,
                                            headers,
                                            is_stream=False,
                                            forced_pool=getattr(request.state, "_geo_forced_pool", None),
                                        ) as _ch_r2:
                                            _ch_h2 = (
                                                dict(_ch_r2.headers) if getattr(_ch_r2, "headers", None) else headers
                                            )
                                            raise _CompactionTunnelDone(_ch_r2, _ch_h2)
                                    else:
                                        _ch_r2, _ch_h2 = await _do_request_with_retry(
                                            endpoint, _ch_retry, headers, "openai"
                                        )
                            except _CompactionTunnelDone as _ch_td:
                                _ch_r2, _ch_h2 = _ch_td.resp, _ch_td.headers
                            except Exception:
                                _ch_condensed = None
                            else:
                                if _ch_r2.status_code == 200:
                                    if not isinstance(_ch_retry, dict):
                                        raise RuntimeError("retry body missing after 200")
                                    body = _ch_retry
                                    paid_body = (
                                        _chat_to_responses_request(_ch_retry) if "/responses" in endpoint else _ch_retry
                                    )
                                    if "/responses" in endpoint:
                                        paid_body["stream"] = False
                                    headers = _ch_h2
                                    resp = _ch_r2
                                    account_alias = _alias_for_key(_key_from_headers(headers, "openai"))
                                    _condensed_ok = True
                                    _log(
                                        f"  [compaction] req_id={req_id} 400-overflow → condense-and-retry once "
                                        f"(model={_ch_model!r})"
                                    )
                                # Re-overflow ou non-200 : fall through vers le relais intact (pas de 2e tentative).
                # Convert 429/401/403 → 503 to avoid Claude Code auth window
                if resp.status_code in (429, 401, 403):
                    # [Phase 1 compaction] shape-compaction : relayer intact
                    # (statut + Retry-After réel) au lieu de 503 — miroir messages.
                    if _is_compaction:
                        _pass = resp.headers.get("retry-after") or resp.headers.get("Retry-After")
                        _pass_headers = {"Retry-After": _pass} if _pass else None
                        return Response(
                            content=resp.content,
                            status_code=resp.status_code,
                            media_type="application/json",
                            headers=_pass_headers,
                        )
                    # [C0] corrélation paid par req_id (logging-only) : statut + body upstream
                    _debug(
                        f"  [paid] req_id={req_id} leg=paid paid_status={resp.status_code} "
                        f"host={urllib.parse.urlparse(endpoint).hostname} "
                        f"body={_redact(resp.text, 500)}"
                    )
                    # [Étape 2B — B1] 403 DataPolicyError → message explicite
                    # (URL opt-in + alias) ; vrai 403 → texte région conservé.
                    _alias = locals().get("account_alias", "") or _alias_for_key(_key_from_headers(headers, "openai"))
                    # [Étape 2C — C1] corrélé free→paid par req_id : préfixe free_status si fallback.
                    return _openai_error(
                        503,
                        _correlated_403_message(
                            (_check_datapolicy_guard(resp, _alias) if resp.status_code == 403 else None)
                            or _auth_window_message(resp.status_code),
                            req_id,
                        ),
                    )
                if resp.status_code == 499:
                    return _openai_error(502, "Upstream disconnected (499). Retrying may help.")
                return Response(content=resp.content, status_code=resp.status_code, media_type="application/json",)
            try:
                data = resp.json()
            except Exception:
                _debug(f"  ✗ non-JSON response from {endpoint}")
                _log(f"  UPSTREAM DECODE ERROR: non-JSON response from {endpoint}")
                return _openai_error(502, "Upstream returned non-JSON response")
            # V5.1 : déplie enveloppe response.created même si endpoint pas /responses (best-practice, inconditionnel)
            data = _unwrap_responses_envelope(data)
            # [TROU 2 — A8] Restore-retour non-stream : les tool_calls amont
            # portent le nom raccourci ≤64 de l'aller ; le client Chat doit
            # retrouver le nom (jusqu'à 200 car.) qu'il a envoyé — y compris
            # dans le log/`used_tools` dérivé plus bas et dans le corps rendu.
            _name_map = body.pop(_TOOL_NAME_MAP_KEY, None)
            data = restore_chat_response_tool_names(data, _name_map)
            # [2026-11-12] La jambe free injecte la grille officielle (``bash``…)
            # et le modèle la suit : on rend au client SES noms d'outils
            # (``shell``/``read``/…) et les clés d'arguments de son schéma.
            _adapt_changed = adapt_chat_completion(
                data,
                build_tool_alias_map(body.get("tools")),
                shell_kind=detect_shell_kind(body),
            )
            # Le corps rendu était `resp.content` (bytes amont VERBATIM) : sans
            # re-sérialisation, le restore n'affectait que le dict parsé et le
            # client recevait quand même le nom raccourci. On re-sérialise donc
            # le SEUL cas où un rename a eu lieu (aucun changement d'octets pour
            # le passthrough ordinaire).
            _restored_body_bytes = (_json_dumps(data) if (_name_map or _adapt_changed) else None)
            if data.get("status") in ("queued", "in_progress"):
                _debug(f"  [unwrap] status={data.get('status')} (non-stream) → 503 retryable")
                _log(f"  Responses status {data.get('status')} (non-stream) → 503 retryable")
                return _openai_error(503, f"Upstream {data.get('status')}, retry")
            if "output" in data and "choices" not in data:
                # Convertit Responses → Chat Completions pour le client
                try:
                    # [plan Lot 3 / F821 pre-existant] le map outil vit sur la
                    # requête convertie envoyée upstream (paid_body), pas sur
                    # un oai_body inexistant dans ce handler (NameError au
                    # runtime si cette branche était atteinte).
                    chat_resp = _responses_to_chat_response(
                        data, original_model, paid_body.pop(_TOOL_NAME_MAP_KEY, None)
                    )
                    body_bytes = _json_dumps(chat_resp)
                    usage = chat_resp.get("usage", {})
                    req_in = usage.get("prompt_tokens", 0)
                    req_out = usage.get("completion_tokens", 0)
                    cache = _extract_cache_tokens(usage)
                    _debug(f"  usage: in={req_in} out={req_out} cache={cache} (converted)")
                    _update_token_usage(model_id, req_in, req_out, cache, _extract_cache_creation_tokens(usage))
                    used = _extract_usage_tool_names(chat_resp)
                    await _save_and_log_request(
                        req_id,
                        model_id,
                        original_model,
                        start_time,
                        req_in,
                        req_out,
                        cache,
                        protocol,
                        is_stream,
                        thinking_type,
                        effort,
                        client_ip,
                        account_alias,
                        tool_names,
                        tools_used=used if used else None,
                        request_body=request_body,
                        response_body=chat_resp,
                    )
                    if cache_key and not _is_compaction and not _condensed_ok:
                        _response_cache.put(cache_key, body_bytes, _cached_response_headers())
                    return Response(content=body_bytes, headers={"X-Cache": "MISS"}, media_type="application/json")
                except Exception as e:
                    _debug(f"  [convert] Responses→Chat failed {e}, fallback brut")
            usage = data.get("usage", {})
            req_in = usage.get("prompt_tokens", 0)
            req_out = usage.get("completion_tokens", 0)
            cache = _extract_cache_tokens(usage)
            _debug(f"  usage: in={req_in} out={req_out} cache={cache}")
            _update_token_usage(model_id, req_in, req_out, cache, _extract_cache_creation_tokens(usage))
            used = _extract_usage_tool_names(data)
            await _save_and_log_request(
                req_id,
                model_id,
                original_model,
                start_time,
                req_in,
                req_out,
                cache,
                protocol,
                is_stream,
                thinking_type,
                effort,
                client_ip,
                account_alias,
                tool_names,
                tools_used=used if used else None,
                request_body=request_body,
                response_body=data,
            )
            # [TROU 2 — A8] Si un rename a eu lieu à l'aller, on rend le corps
            # restauré (sinon le passthrough reste bytes-amont VERBATIM).
            if _restored_body_bytes is not None:
                # [Phase 1 compaction] jamais de put sur shape-compaction.
                if cache_key and not _is_compaction and not _condensed_ok:
                    _response_cache.put(cache_key, _restored_body_bytes, _cached_response_headers())
                return Response(
                    content=_restored_body_bytes, headers={"X-Cache": "MISS"}, media_type="application/json"
                )
            # [v10 §14.3.26] garde manquante sur cette branche : cache_key None
            # polluait le store LRU d'une entrée clé None.
            # [Phase 1 compaction] jamais de put sur shape-compaction.
            if cache_key and not _is_compaction and not _condensed_ok:
                _response_cache.put(cache_key, resp.content, _cached_response_headers())
            return Response(content=resp.content, headers={"X-Cache": "MISS"}, media_type="application/json")

        # ── OpenAI streaming passthrough ──
        oai_body = dict(body)
        # stream_options is a Chat Completions API field; Responses API reports
        # usage via the response.completed SSE event instead.
        if "/responses" not in endpoint:
            oai_body["stream_options"] = {"include_usage": True}

        async def openai_stream(hdrs):
            nonlocal endpoint, oai_body, model_id
            # _track_model is the model used for logging/token tracking.
            # We use a local variable instead of reassigning model_id to avoid
            # UnboundLocalError in Python 3.12+ (nonlocal + assignment conflict).
            _track_model = model_id
            _mark_requested_model(model_id)
            # Try free model for streaming: swap endpoint/model before starting stream
            free_model = _resolve_free_model(model_id)
            if free_model:
                _debug(f"  [chat-stream] attempting free model {free_model!r} first")
                paid_endpoint = endpoint
                paid_oai_body = dict(oai_body)
                oai_body = dict(oai_body)
                oai_body["model"] = free_model
                endpoint = _cfg_settings._free_endpoint_for(free_model)
                # Convert body to Responses API format if endpoint requires it
                if "/responses" in endpoint:
                    oai_body = _chat_to_responses_request(oai_body)
                    oai_body["stream"] = True
                _using_free = True
                _track_model = free_model
            else:
                _using_free = False
            # [tool-names ≤64] restore-retour stream : la map aller {short:
            # original} est poppée ici vers un local — le wire ne la voit jamais
            # (strip _serialize_json_body) et chaque état SSE neuf la rejoue via
            # son slot (retry → état neuf). [Lot L4 — A8] Plus de restriction à
            # la jambe free : un aller payant converti vers /responses produit lui
            # aussi une map (nom Chat >64), qui doit être restaurée comme l'autre.
            _out_tool_map = oai_body.pop(_TOOL_NAME_MAP_KEY, None) if isinstance(oai_body, dict) else None
            # [B1 perf] estimation tiktoken DIFFÉRÉE (même motif que
            # anthropic_stream) : tâche concurrente avec la connexion upstream,
            # résolue paresseusement à la finalisation / rollback.
            est_input = None

            async def _ensure_est_input():
                nonlocal est_input
                if est_input is None:
                    est_input = await asyncio.to_thread(_estimate_input_tokens, body)
                    _update_token_usage(_track_model, est_input, 0, 0)
                    if _cfg_settings.DEBUG:
                        _debug(f"  [chat-stream] est_input={est_input}")
                return est_input

            _est_task = asyncio.create_task(_ensure_est_input())
            stream_out = 0
            _free_done_station = None
            _free_done_ip = ""
            _has_yielded = False
            _oai_has_yielded = False
            actual_usage = None
            emitted_finish = False
            _last_stop_reason = None
            _real_truncation = False
            _handle_429 = _make_stream_retry_loop("openai")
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
            for _attempt in range(_free_bound):
                used_tools: list[str] = []
                seen_tool_indices: set[int] = set()  # dedup tool calls by index
                # [2026-10-30] Le flag suit la réponse courante : une enveloppe
                # `role` d'une tentative précédente ne doit pas faire croire
                # qu'un contenu est déjà parti (cf. _stream_content_started).
                _oai_has_yielded = False
                try:
                    async with _open_free_stream(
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
                    ) as resp:
                        if _using_free:
                            with contextlib.suppress(Exception):
                                _free_done_station = _free_attempt_station() or (
                                    resp._ttfb_ctx[0] if getattr(resp, "_ttfb_ctx", None) else None
                                )
                                _free_done_ip = str(
                                    (_current_free_attempt.get() or {}).get("ip")
                                    or getattr(resp, "_free_ip", "")
                                    or ""
                                )
                        else:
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
                                    client_protocol="openai",
                                )
                                return
                            if _using_free:
                                # [capture-400-stream] persister le body upstream
                                # (tentative retentée uniquement — voir helper).
                                if _attempt + 1 < effective_free_max_attempts(_free_forced_pool):
                                    await _capture_free_stream_error_body(
                                        resp, req_id, free_model, "chat-stream", _attempt
                                    )
                                # [LOT0-400] wire complet du 400 (dump disque + structure log).
                                if resp.status_code == 400:
                                    _persist_free_400_wire(req_id, free_model, "chat-stream", oai_body, 400)
                                # Free endpoint non-200 (429 quota, 5xx...) → cooldown
                                # the free model, fall back to paid. Never pauses PAID
                                # keys: a status from the free endpoint says nothing
                                # about the paid account (CRITIC(2)/CRITIC(3)).
                                if resp.status_code == 429:
                                    _decision, _refuse = await _free_429_stream_decision(
                                        free_model, resp, _attempt, _free_forced_pool, model_id
                                    )
                                    if _decision == "retry_free":
                                        if _stream_content_started(stream_out, seen_tool_indices):
                                            _cb_record_failure(endpoint)
                                            _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                                            yield (
                                                b"data: "
                                                + _json_dumps_str(
                                                    {"error": {"message": "stream interrupted"}},
                                                    ensure_ascii=False,
                                                ).encode()
                                                + b"\n\ndata: [DONE]\n\n"
                                            )
                                            return
                                        continue
                                # V4 100% : DataPolicyError → retry station fraîche sans pause_key
                                if _is_retriable_datapolicy(resp) and _attempt + 1 < effective_free_max_attempts(
                                    _free_forced_pool
                                ):
                                    if _stream_content_started(stream_out, seen_tool_indices):
                                        _cb_record_failure(endpoint)
                                        _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                                        yield (
                                            b"data: "
                                            + _json_dumps_str(
                                                {"error": {"message": "stream interrupted"}}, ensure_ascii=False
                                            ).encode()
                                            + b"\n\ndata: [DONE]\n\n"
                                        )
                                        return
                                    _log(
                                        f"  FREE {free_model!r} DataPolicyError ({resp.status_code}) → retry station "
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
                                else:
                                    # C1a : 400/5xx free → retry station fraîche tant que
                                    # le budget free n'est pas épuisé (miroir non-stream).
                                    if _attempt + 1 < effective_free_max_attempts(_free_forced_pool):
                                        if _stream_content_started(stream_out, seen_tool_indices):
                                            _cb_record_failure(endpoint)
                                            _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                                            yield (
                                                b"data: "
                                                + _json_dumps_str(
                                                    {"error": {"message": "stream interrupted"}}, ensure_ascii=False
                                                ).encode()
                                                + b"\n\ndata: [DONE]\n\n"
                                            )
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
                                        "chat-stream",
                                        client_protocol="openai",
                                    )
                                    if _refuse:
                                        yield _refuse_bytes
                                        return
                                if not _has_usable_paid_key():
                                    _debug(
                                        f"  [chat-stream] req_id={req_id} leg=free→refuse "
                                        f"free_status={resp.status_code} free_model={free_model!r} (no usable paid "
                                        f"key, "
                                        f"strict_free={bool(IP_ROTATION.get('strict_free', False))})"
                                    )
                                    if IP_ROTATION.get("strict_free", False):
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
                                            client_protocol="openai",
                                        )
                                        return
                                    yield (
                                        b"data: "
                                        + _json_dumps_str(
                                            {
                                                "error": {
                                                    "message": "Free model request failed and no usable paid API key "
                                                    "is configured — cannot fall back to paid. Configure a paid "
                                                    "key or retry "
                                                    "later."
                                                }
                                            },
                                            ensure_ascii=False,
                                        ).encode()
                                        + b"\n\ndata: [DONE]\n\n"
                                    )
                                    return
                                oai_body = paid_oai_body
                                endpoint = paid_endpoint
                                _using_free = False
                                _track_model = model_id
                                _free_fallback_bookkeep(
                                    req_id,
                                    free_model,
                                    resp.status_code,
                                    _track_model,
                                    "chat-stream",
                                    with_host=True,
                                    paid_endpoint=paid_endpoint,
                                    refused=_refuse,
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
                                        client_protocol="openai",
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
                                if _stream_content_started(stream_out, seen_tool_indices):
                                    _cb_record_failure(endpoint)
                                    _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                                    yield (
                                        b"data: "
                                        + _json_dumps_str(
                                            {"error": {"message": "stream interrupted"}},
                                            ensure_ascii=False,
                                        ).encode()
                                        + b"\n\ndata: [DONE]\n\n"
                                    )
                                    return
                                continue
                            if resp.status_code == 499:
                                wait = 1.0 * (2**_attempt)
                                _debug(
                                    f"  [chat-stream] upstream 499, retrying in {wait:.1f}s (attempt {_attempt + 1})"
                                )
                                await asyncio.sleep(wait)
                                if _stream_content_started(stream_out, seen_tool_indices):
                                    _cb_record_failure(endpoint)
                                    _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                                    yield (
                                        b"data: "
                                        + _json_dumps_str(
                                            {"error": {"message": "stream interrupted"}},
                                            ensure_ascii=False,
                                        ).encode()
                                        + b"\n\ndata: [DONE]\n\n"
                                    )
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
                                    if _stream_content_started(stream_out, seen_tool_indices):
                                        _cb_record_failure(endpoint)
                                        _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                                        yield (
                                            b"data: "
                                            + _json_dumps_str(
                                                {"error": {"message": "stream interrupted"}},
                                                ensure_ascii=False,
                                            ).encode()
                                            + b"\n\ndata: [DONE]\n\n"
                                        )
                                        return
                                    continue
                            ak_h = _alias_for_key(_key_from_headers(hdrs, "openai"))
                            # [Étape 2B — B1] garde pré-forward : 403 DataPolicyError →
                            # message explicite (URL opt-in + alias) ; None sinon.
                            _dp_guard = _check_datapolicy_guard(resp, ak_h)
                            # Log 401 body specifically for key diagnosis
                            if resp.status_code == 401:
                                _debug(f"  [auth] 401 response body: {_redact(err, 500)}")
                            # [C0] corrélation paid-stream par req_id (logging-only)
                            if resp.status_code in (401, 403, 429):
                                _debug(
                                    f"  [paid-stream] req_id={req_id} leg=paid paid_status={resp.status_code} "
                                    f"host={urllib.parse.urlparse(endpoint).hostname} "
                                    f"body={_redact(err, 500)!r}"
                                )
                            # Convert 429/401/403 → 503 to avoid Claude Code auth window
                            # [Phase 1 compaction] shape-compaction : relayer statut
                            # + body upstream intacts (overflow reconnaissable).
                            err_type = "api_error"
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
                                err_msg, err_type = _stream_error_detail(
                                    resp.status_code, err, is_compaction=_is_compaction
                                )
                            yield (
                                b"data: "
                                + _json_dumps_str(
                                    {"error": {"message": err_msg, "type": err_type}},
                                    ensure_ascii=False,
                                ).encode()
                                + b"\n\ndata: [DONE]\n\n"
                            )
                            return

                        # [P4] état SSE Responses-API PAR stream
                        # [tool-names ≤64] rejoue la map aller free sur chaque
                        # état neuf (jambe free uniquement ; paid → None).
                        _resp_state = ResponsesSseState()
                        _resp_state.tool_name_map = _out_tool_map
                        _chunk_already_yielded = False
                        _incomplete_empty = False
                        # [FIX EOF nu] cf. P1oai : un EOF réseau n'est pas un 429.
                        _empty_eof = False
                        # [FIX finish_reason] Raison terminale réelle fournie par le
                        # convertisseur Responses (``tool_calls`` / ``stop``) : évite de
                        # rapporter un faux « stop » sur un tour d'outil.
                        _synth_finish = "stop"
                        # [preview P0-obs] accumulateur texte du tour (diagnostic
                        # tours vides) : réinitialisé par tentative, stocké en DB
                        # UNIQUEMENT si le tour est marqué suspect (500 chars).
                        _preview_parts: list = []
                        _preview_len = 0

                        # ── [PARITE client officiel] Métadonnées + usage ──────
                        # Deux écarts mesurés sur le proxy vivant face au parseur
                        # du client officiel (bundle 1.18.31, extrait du binaire) :
                        #
                        # 1. Métadonnées. Le parseur fait, sur le PREMIER chunk :
                        #      if(J) J=!1, W.enqueue({type:"response-metadata",...LG(c)})
                        #    avec ``LG({id,model,created})`` → sans ``id``/``model``/
                        #    ``created`` le client n'émet AUCUNE métadonnée de réponse.
                        #    Le convertisseur Responses→Chat ne les produit pas
                        #    (mapping.py : ``{"choices":[{"delta":...,"finish_reason":None}]}``).
                        #
                        # 2. Usage. Le client envoie
                        #    ``stream_options={"include_usage":true}`` (capture octet-
                        #    exact) et son parseur lit ``c.usage`` sur n'importe
                        #    quelle frame (``if(c.usage!=null)$=c.usage``) pour
                        #    alimenter ``createUsage(prompt_tokens,
                        #    completion_tokens, prompt_tokens_details.cached_tokens)``.
                        #    Le chemin chat n'émettait AUCUNE frame usage : comptage
                        #    de tokens et de cache perdus côté client.
                        _usage_emitted = False
                        _out_id_meta = _fast_id("chatcmpl")
                        _out_created_meta = int(time.time())
                        # [PARITE] L'amont peut fournir ``finish_reason`` PUIS
                        # fermer sans ``[DONE]`` : le client officiel attend un
                        # ``[DONE]`` pour clore son flux (``GG()`` =
                        # ``T.trim()==="[DONE]"``). Sans lui, la boucle de
                        # consommation reste en attente jusqu'au timeout.
                        _done_emitted = False
                        # [2026-10-26] Répare les tool_calls amont sans nom/id
                        # AVANT tout yield (cf. _ChatToolCallHealer). Le client
                        # harness refuse ensuite de rejouer le tour.
                        _tool_path_map = _free_path_map.get() or _path_map_from_body(body)
                        _tool_healer = _ChatToolCallHealer(
                            body.get("tools"), path_map=_tool_path_map
                        )

                        def _sync_healer(
                            _healer=_tool_healer,
                            _used_tools=used_tools,
                            _seen_indices=seen_tool_indices,
                        ) -> None:
                            """Reporte les appels réellement émis dans le tracking."""
                            nonlocal _synth_finish
                            for _name in _healer.used_names:
                                if _name not in _used_tools:
                                    _used_tools.append(_name)
                            _seen_indices.update(_healer.emitted_indices)
                            if _healer.emitted_indices and _synth_finish in (None, "", "stop"):
                                _synth_finish = "tool_calls"

                        def _enrich_chunk(_c, _id_meta=_out_id_meta, _created_meta=_out_created_meta,):
                            """Ajoute id/object/created/model absents d'un delta.

                            [2026-10-25] Normalise AUSSI le raisonnement. Les
                            amonts free ne parlent pas le même dialecte :
                              * deepseek / glm / big-pickle -> ``reasoning_content``
                              * mimo / nemotron             -> ``reasoning``
                                + ``reasoning_details[]`` (style OpenRouter)
                            Le client officiel 1.19.3 ne lit QUE
                            ``delta.reasoning_content`` : sans cet alias, le
                            raisonnement de mimo/nemotron est invisible. On
                            AJOUTE l'alias sans retirer les champs d'origine
                            (les clients OpenRouter les utilisent).
                            """
                            if isinstance(_c, dict) and _c.get("choices"):
                                _c.setdefault("id", _id_meta)
                                _c.setdefault("object", "chat.completion.chunk")
                                _c.setdefault("created", _created_meta)
                                _c.setdefault("model", original_model)
                                _normalize_chat_reasoning_chunk(_c)
                            return _c

                        def _usage_frame(_usage, _id_meta=_out_id_meta, _created_meta=_out_created_meta,) -> bytes:
                            """Frame usage terminale (format OpenAI include_usage).

                            Émise UNIQUEMENT si l'amont a fourni un usage réel :
                            inventer des compteurs serait pire que l'absence.
                            """
                            nonlocal _usage_emitted
                            if _usage_emitted or not isinstance(_usage, dict):
                                return b""
                            _usage_emitted = True
                            _u = dict(_usage)
                            if "total_tokens" not in _u:
                                _u["total_tokens"] = (_u.get("prompt_tokens") or 0) + (_u.get("completion_tokens") or 0)
                            _frame = {
                                "id": _id_meta,
                                "object": "chat.completion.chunk",
                                "created": _created_meta,
                                "model": original_model,
                                "choices": [],
                                "usage": _u,
                            }
                            return b"data: " + _json_dumps_str(_frame, ensure_ascii=False).encode() + b"\n\n"

                        async for line in resp.aiter_lines():
                            if not line.startswith("data:"):
                                continue
                            data_str = line[5:].strip()
                            if data_str == "[DONE]":
                                _flushed = _tool_healer.finish()
                                for _c in _flushed:
                                    _oai_has_yielded = True
                                    yield f"data: {_json_dumps_str(_enrich_chunk(_c), ensure_ascii=False)}\n\n".encode()
                                _sync_healer()
                                if _flushed and _tool_healer.emitted_indices and not emitted_finish:
                                    _synth = {
                                        "id": _fast_id("chatcmpl"),
                                        "object": "chat.completion.chunk",
                                        "created": int(time.time()),
                                        "model": original_model,
                                        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                                    }
                                    yield f"data: {_json_dumps_str(_synth, ensure_ascii=False)}\n\n".encode()
                                    emitted_finish = True
                                if (
                                    not _flushed
                                    and _tool_healer.dropped_calls
                                    and not _tool_healer.saw_content
                                    and not _tool_healer.emitted_indices
                                ):
                                    # Rien d'exploitable n'est parti : laisser la
                                    # reprise « stream vide » rejouer le tour au lieu
                                    # de clore sur un [DONE] vide.
                                    break
                                yield _usage_frame(actual_usage)
                                yield line.encode() + b"\n\n"
                                _done_emitted = True
                                continue
                            try:
                                chunk = _json_loads(data_str)
                            except Exception:
                                yield line.encode() + b"\n\n"
                                continue
                            if chunk is None:
                                yield line.encode() + b"\n\n"
                                continue
                            chunk_usage = chunk.get("usage")
                            if isinstance(chunk_usage, dict):
                                actual_usage = chunk_usage
                            # Responses API stream (muse) : convertir avant de tester choices
                            if chunk.get("type", "").startswith("response."):
                                converted = _responses_sse_to_chat_deltas(data_str, parsed=chunk, state=_resp_state)
                                if converted is None:
                                    # Lifecycle/skip events (response.created,
                                    # response.in_progress, etc.) — never yield raw
                                    _debug(f"  [oai-stream] skip unconverted response event {chunk.get('type', '')}")
                                    continue
                                chunk = converted
                                # usage-only (completed/incomplete) → finaliser
                                if not chunk.get("choices") and isinstance(chunk, dict) and "usage" in chunk:
                                    _debug("  [oai-stream] response stream-end signal, breaking to finalize")
                                    actual_usage = chunk.get("usage") or actual_usage
                                    if chunk.get("_incomplete") and not _oai_has_yielded and stream_out == 0:
                                        _incomplete_empty = True
                                    break
                                # [PARITE] métadonnées id/object/created/model :
                                # le parseur officiel émet ses ``response-metadata``
                                # depuis le PREMIER chunk reçu.
                                chunk = _enrich_chunk(restore_chat_response_tool_names(chunk, _out_tool_map))
                                _emitted = _tool_healer.feed(chunk)
                                if _forwarded_usage(_emitted):
                                    _usage_emitted = True
                                for _c in _emitted:
                                    _oai_has_yielded = True
                                    yield f"data: {_json_dumps_str(_c, ensure_ascii=False)}\n\n".encode()
                                _sync_healer()
                                _chunk_already_yielded = True
                                # reasoning_content / content compté plus bas via choices
                                choices = chunk.get("choices", [])
                                # ne pas re-tomber dans le test choices vide ci-dessous
                                if not choices:
                                    continue
                            choices = chunk.get("choices", [])
                            if not choices or not isinstance(choices, list):
                                # 可能是 Responses API format — try converting (fallback legacy)
                                converted = _responses_sse_to_chat_deltas(data_str, parsed=chunk, state=_resp_state)
                                if converted is not None:
                                    chunk = converted
                                    choices = chunk.get("choices", [])
                                    _synth_finish = chunk.get("_finish_reason") or _synth_finish
                                    if not choices and isinstance(chunk, dict) and "usage" in chunk:
                                        # response.completed or response.incomplete —
                                        # stream-end signal; don't yield raw Responses
                                        # API event, just break to finalize.
                                        _debug("  [oai-stream] response stream-end signal, breaking to finalize")
                                        actual_usage = chunk.get("usage") or actual_usage
                                        if chunk.get("_incomplete") and not _oai_has_yielded and stream_out == 0:
                                            _incomplete_empty = True
                                        break
                                    # Yield converted chunk as chat/completions SSE
                                    # [TROU 2 — A8] nom d'outil restauré avant yield.
                                    # [PARITE] + métadonnées id/object/created/model.
                                    chunk = _enrich_chunk(restore_chat_response_tool_names(chunk, _out_tool_map))
                                    _emitted = _tool_healer.feed(chunk)
                                    if _forwarded_usage(_emitted):
                                        _usage_emitted = True
                                    for _c in _emitted:
                                        _oai_has_yielded = True
                                        yield f"data: {_json_dumps_str(_c, ensure_ascii=False)}\n\n".encode()
                                    _sync_healer()
                                    continue
                            if choices and isinstance(choices, list) and len(choices) > 0:
                                delta = choices[0].get("delta", {}) if isinstance(choices[0], dict) else {}
                                if isinstance(delta, dict):
                                    c = delta.get("content")
                                    if isinstance(c, str):
                                        stream_out += _estimate_tokens(c)
                                        if _preview_len < 500 and c:
                                            _preview_parts.append(c[: 500 - _preview_len])
                                            _preview_len += len(c)
                                    rc = delta.get("reasoning_content") or delta.get("reasoning")
                                    if isinstance(rc, str):
                                        stream_out += _estimate_tokens(rc)
                                        if _preview_len < 500 and rc:
                                            _preview_parts.append(rc[: 500 - _preview_len])
                                            _preview_len += len(rc)
                                    # [TROU 2 — A8] Restore-retour stream : le nom
                                    # raccourci ≤64 émis par l'amont Chat redevient
                                    # celui du client AVANT d'être relâché dans le
                                    # flux SSE (mutation in-place sur `chunk`, dont
                                    # le yield ré-émet la version restaurée).
                                    chunk = restore_chat_response_tool_names(chunk, _out_tool_map)
                                    # [2026-10-26] Le suivi des tool_calls (id/nom
                                    # valides, synthèse finish) est fait par
                                    # _tool_healer.feed() ci-dessous : ne plus
                                    # compter un `"name": ""` comme un appel.
                                # Track finish_reason for truncated-stream detection
                                _fr = choices[0].get("finish_reason") if isinstance(choices[0], dict) else None
                                if _fr is not None:
                                    emitted_finish = True
                                    _last_stop_reason = str(_fr)
                            if not _chunk_already_yielded:
                                _emitted = _tool_healer.feed(chunk)
                                if _forwarded_usage(_emitted):
                                    _usage_emitted = True
                                for _c in _emitted:
                                    _oai_has_yielded = True
                                    # [TROU 2 — A8] On ré-émet le chunk PARSÉ (et non la
                                    # ligne amont brute) : le restore-retour a réécrit
                                    # le nom d'outil dans `chunk`, et relâcher la ligne
                                    # d'origine renvoyait au client le nom raccourci.
                                    # Sérialisation identique aux autres yields (orjson,
                                    # même `ensure_ascii=False`) ; `data_str` == le JSON
                                    # du chunk, donc aucune perte de champ.
                                    # [PARITE] + métadonnées id/object/created/model.
                                    yield f"data: {_json_dumps_str(_enrich_chunk(_c), ensure_ascii=False)}\n\n".encode()
                                _sync_healer()
                            _chunk_already_yielded = False

                        # [2026-10-26] EOF sans chunk `finish` : les tool_calls
                        # retenus (nom inféré des arguments) doivent partir AVANT
                        # la synthèse terminale, sinon ils seraient perdus.
                        for _c in _tool_healer.finish():
                            _oai_has_yielded = True
                            yield f"data: {_json_dumps_str(_enrich_chunk(_c), ensure_ascii=False)}\n\n".encode()
                        _sync_healer()

                        # [FIX EOF nu] Fin de flux amont sans AUCUN contenu, sans usage et
                        # sans finish_reason : l'amont a fermé après ses seuls événements
                        # d'enveloppe (response.created / response.in_progress /
                        # response.output_item.added) sans jamais émettre
                        # response.completed|response.incomplete ni le moindre delta.
                        #
                        # Sans ce test, `_incomplete_empty` reste False (il n'est posé que
                        # sur un `response.incomplete` EXPLICITE, cf. 12303/12329), on saute
                        # donc le bloc de reprise ci-dessous (station fraîche → clé payante)
                        # et on rend au client « stream truncated without content »
                        # (cf. 12501) alors que RIEN n'a été émis : un retry était sûr.
                        #
                        # [P4 client-parité] Même traitement pour une complétion NOMINALE
                        # (usage présent) avec ZÉRO delta visible : tour reasoning-only
                        # chiffré/skippé typique — le client n'a reçu que du vide
                        # (aucun texte, aucun tool call) et fige la tâche agentique.
                        # `_should_retry_empty_stream` couvre les deux cas ; la
                        # maquinaria `_incomplete_empty` derrière est inchangée
                        # (retry borné → erreur typée, jamais de faux `stop`).
                        if _should_retry_empty_stream(
                            _oai_has_yielded,
                            stream_out,
                            content_yielded=bool(stream_out > 0 or seen_tool_indices),
                        ):
                            if actual_usage is None:
                                _debug(
                                    "  [oai-stream] upstream EOF without terminal event "
                                    "(no content, no usage) → treating as empty stream for retry"
                                )
                                _log(
                                    "  stream truncated without content (upstream EOF, no terminal event)"
                                    " → retry station fraîche / failover payant"
                                )
                            else:
                                _debug(
                                    "  [oai-stream] upstream completed with usage but zero "
                                    "visible deltas (reasoning-only/skipped?) → retry as empty"
                                )
                                _log(
                                    "  upstream completed but nothing yielded "
                                    "(completed-with-usage, 0 deltas) → retry station fraîche / failover payant"
                                )
                            _incomplete_empty = True
                            _empty_eof = True

                        if _incomplete_empty and _using_free:
                            _refuse = _on_free_429_stream(
                                free_model, "", forced_pool=_free_forced_pool, record_global=not _empty_eof
                            )
                            if not _refuse and _attempt + 1 < effective_free_max_attempts(_free_forced_pool):
                                _log_free_model_usage(
                                    model_id, free_model, "free (no auth)", "free (no auth)", 200, ip=_free_usage_ip()
                                )
                                _log(
                                    f"  FREE {free_model!r} EMPTY RESPONSE (response.incomplete ou EOF nu) → retry "
                                    f"station fraîche (essai "
                                    f"{_attempt + 2}/{effective_free_max_attempts(_free_forced_pool)})"
                                )
                                continue
                            if not _has_usable_paid_key():
                                _debug(
                                    f"  [chat-stream] req_id={req_id} leg=free→refuse free_status=empty_incomplete "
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
                                                "message": "upstream_free_empty_response: free model produced no "
                                                "output on all stations. Retry "
                                                "later.",
                                            },
                                        },
                                        request_body=request_body,
                                        free_status=429,
                                        error_label="upstream_free_empty_response",
                                        client_protocol="openai",
                                    )
                                    return
                                yield (
                                    b"data: "
                                    + _json_dumps_str(
                                        {
                                            "error": {
                                                "message": "Free model request failed and no usable paid API key is "
                                                "configured — cannot fall back to paid. Configure a paid key or "
                                                "retry "
                                                "later."
                                            }
                                        },
                                        ensure_ascii=False,
                                    ).encode()
                                    + b"\n\ndata: [DONE]\n\n"
                                )
                                return
                            oai_body = paid_oai_body
                            endpoint = paid_endpoint
                            _using_free = False
                            _track_model = model_id
                            _free_fallback_bookkeep(
                                req_id,
                                free_model,
                                200,
                                _track_model,
                                "chat-stream",
                                with_host=True,
                                paid_endpoint=paid_endpoint,
                                refused=_refuse,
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
                                            "message": "upstream_free_empty_response: free model produced no output on "
                                            "all stations. Retry "
                                            "later.",
                                        },
                                    },
                                    request_body=request_body,
                                    free_status=429,
                                    error_label="upstream_free_empty_response",
                                    client_protocol="openai",
                                )
                                return
                            continue

                        elif _incomplete_empty and _attempt + 1 < _free_bound:
                            # [FIX EOF nu / jambe payante] La reprise sur flux vide
                            # était gardée par ``_using_free`` : sur le payant, un EOF
                            # amont (ou un ``response.incomplete`` sans sortie) rendait
                            # « stream truncated without content » SANS seconde chance,
                            # alors que RIEN n'avait été émis — un retry est donc sûr.
                            _debug(
                                f"  [oai-stream] empty upstream response (paid leg) "
                                f"→ retry {_attempt + 2}/{_free_bound}"
                            )
                            _log(
                                f"  EMPTY RESPONSE upstream (paid leg, nothing emitted) "
                                f"→ retry {_attempt + 2}/{_free_bound}"
                            )
                            continue

                        # Fix: synthesize finish_reason if truncated (EOF without finish_reason)
                        if not emitted_finish:
                            if _oai_has_yielded or stream_out > 0:
                                # [FIX finish_reason] Deux cas très différents étaient
                                # confondus sous « truncated » :
                                #  • ``actual_usage is not None`` → l'amont Responses a
                                #    bien envoyé ``response.completed`` : le flux est
                                #    COMPLET, seule la raison terminale manquait au
                                #    convertisseur. On conclut avec la raison réelle
                                #    (``tool_calls`` sur un tour d'outil) et on ne crie
                                #    plus « truncated » (534 occurrences mesurées).
                                #  • sinon → aucune raison terminale reçue : le flux a
                                #    réellement été coupé.
                                if actual_usage is not None:
                                    _debug(
                                        "  [oai-stream] terminal Responses sans finish_reason → "
                                        f"synthèse {_synth_finish!r} (flux complet, pas une troncature)"
                                    )
                                else:
                                    if seen_tool_indices:
                                        # [2026-10-26] Outil(s) complet(s) reçus mais
                                        # l'amont a omis le terminal : le tour d'outil
                                        # est VALIDE (nom, id, arguments complets).
                                        # Synthétiser `tool_calls` évite de transformer
                                        # un tour exploitable en erreur « truncated »
                                        # (le client laissait alors un résultat pendant).
                                        _debug(
                                            "  [oai-stream] tool_calls complets sans finish/usage "
                                            "→ synthèse tool_calls (pas une troncature)"
                                        )
                                        _synth = {
                                            "id": _fast_id("chatcmpl"),
                                            "object": "chat.completion.chunk",
                                            "created": int(time.time()),
                                            "model": original_model,
                                            "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                                        }
                                        yield f"data: {_json_dumps_str(_synth, ensure_ascii=False)}\n\n".encode()
                                        yield _usage_frame(actual_usage)
                                        yield b"data: [DONE]\n\n"
                                        emitted_finish = True
                                        _done_emitted = True
                                        continue
                                    # Parité Anthropic : contenu sans terminal ni usage =
                                    # troncature réelle, pas un succès. On émet une erreur
                                    # explicite au lieu d'un faux `stop` + [DONE].
                                    _debug(
                                        "  [oai-stream] truncated without finish_reason/usage → error (no false stop)"
                                    )
                                    _log("  stream truncated without finish_reason/usage → error (no false stop)")
                                    _real_truncation = True
                                    yield (
                                        b"data: "
                                        + _json_dumps_str(
                                            {
                                                "error": {
                                                    "message": "upstream stream truncated without terminal",
                                                    "type": "api_error",
                                                }
                                            },
                                            ensure_ascii=False,
                                        ).encode()
                                        + b"\n\ndata: [DONE]\n\n"
                                    )
                                    emitted_finish = True
                                    _done_emitted = True
                                    continue
                                _synth = {
                                    "id": _fast_id("chatcmpl"),
                                    "object": "chat.completion.chunk",
                                    "created": int(time.time()),
                                    "model": original_model,
                                    "choices": [{"index": 0, "delta": {}, "finish_reason": _synth_finish}],
                                }
                                yield f"data: {_json_dumps_str(_synth, ensure_ascii=False)}\n\n".encode()
                                yield _usage_frame(actual_usage)
                                yield b"data: [DONE]\n\n"
                                emitted_finish = True
                                _done_emitted = True
                            elif _incomplete_empty:
                                # [FIX faux-vert] L'amont a explicitement produit ZÉRO
                                # sortie (``response.incomplete`` ou EOF nu) : fabriquer
                                # un ``finish_reason: "stop"`` ferait passer un tour VIDE
                                # pour un succès. On émet une erreur explicite — c'est le
                                # motif exact du faux-vert mesuré (532 synthèses).
                                _debug("  [oai-stream] empty upstream response → error (no false stop)")
                                _log("  upstream produced no output → error (no synthesized stop)")
                                _note_empty_stream(model_id, "paid")
                                yield (
                                    b"data: "
                                    + _json_dumps_str(
                                        {"error": {"message": "upstream produced no output", "type": "api_error",}},
                                        ensure_ascii=False,
                                    ).encode()
                                    + b"\n\ndata: [DONE]\n\n"
                                )
                                emitted_finish = True
                                _done_emitted = True
                            elif actual_usage is not None:
                                # Responses API completed but no finish yet — also synthesize
                                _debug("  [oai-stream] synthesizing finish for Responses/empty stream")
                                _synth = {
                                    "id": _fast_id("chatcmpl"),
                                    "object": "chat.completion.chunk",
                                    "created": int(time.time()),
                                    "model": original_model,
                                    "choices": [{"index": 0, "delta": {}, "finish_reason": _synth_finish}],
                                }
                                yield f"data: {_json_dumps_str(_synth, ensure_ascii=False)}\n\n".encode()
                                yield _usage_frame(actual_usage)
                                yield b"data: [DONE]\n\n"
                                emitted_finish = True
                                _done_emitted = True
                            else:
                                # Nothing yielded — emit error to avoid silent failure
                                _debug("  [oai-stream] no content yielded, emitting error termination")
                                _err = {"error": {"message": "stream truncated without content", "type": "api_error",}}
                                yield (
                                    b"data: "
                                    + _json_dumps_str(_err, ensure_ascii=False).encode()
                                    + b"\n\ndata: [DONE]\n\n"
                                )
                                emitted_finish = True
                                _done_emitted = True
                        # [PARITE client officiel] Terminaison garantie.
                        # Le client officiel attend ``data: [DONE]`` pour clore
                        # son flux (``T.trim()==="[DONE]"``) et lit ``usage`` sur
                        # n'importe quelle frame. Deux cas laissaient le flux
                        # SANS terminal :
                        #  • l'amont a fourni son ``finish_reason`` puis a fermé
                        #    sans ``[DONE]`` (mesure : EOF après la 3e frame) ;
                        #  • l'amont s'est tu sans finish_reason ni ``[DONE]``.
                        # On n'émet rien de plus qu'avant sur le contenu : on
                        # ajoute uniquement la clôture manquante, et la frame
                        # usage si l'amont en a fourni un (jamais inventée).
                        if not _done_emitted and emitted_finish:
                            yield _usage_frame(actual_usage)
                            yield b"data: [DONE]\n\n"
                            _done_emitted = True
                        _stream_truncated = _real_truncation or (
                            not emitted_finish
                            and not _done_emitted
                            and (_oai_has_yielded or stream_out > 0)
                        )
                        # Stream ended — finalize tracking
                        # [B1] résout l'estimation différée avant réconciliation
                        est_input = await _ensure_est_input()
                        final_in, final_out, final_cache, _final_cache_write, log_tag = _finalize_stream_tokens(
                            _track_model,
                            est_input,
                            None,
                            stream_out,
                            0,
                            actual_usage,
                            _token_usage,
                            _token_lock,
                        )
                        ak_h = _alias_for_key(_key_from_headers(hdrs, "openai"))
                        if _using_free:
                            _log_free_model_usage(
                                model_id,
                                free_model,
                                "free (no auth)",
                                "free (no auth)",
                                200,
                                final_in or 0,
                                final_out or 0,
                                _elapsed_ms(start_time),
                                ip=_free_usage_ip(),
                            )
                            if _free_done_station is not None:
                                _record_free_completion(
                                    _free_done_station,
                                    _free_done_ip,
                                    _elapsed_ms(start_time),
                                    final_out or 0,
                                    success=not _stream_truncated,
                                    stop_reason=("error" if _stream_truncated else None),
                                )
                        await _save_and_log_request(
                            req_id,
                            _track_model,
                            original_model,
                            start_time,
                            final_in,
                            final_out,
                            final_cache,
                            protocol,
                            True,
                            thinking_type,
                            effort,
                            client_ip,
                            ak_h,
                            tool_names,
                            log_tag,
                            tools_used=used_tools if used_tools else None,
                            request_body=request_body,
                            response_preview="".join(_preview_parts) if _preview_parts else None,
                            success=not _stream_truncated,
                            error=("stream_truncated" if _stream_truncated else None),
                            ttfb_ms=getattr(resp, "_ttfb_ms", None),
                            stop_reason=_last_stop_reason,
                            aborted=_stream_truncated,
                            free_model_ip=_free_done_ip or None,
                            station_override=getattr(_free_done_station, "_station", None),
                        )
                        _cb_record_stream_success(endpoint, final_in, final_out, used_tools)
                except asyncio.CancelledError:
                    # [plan 18/08 §am.22/piège 19] — same watchdog-cancel
                    # handling as the anthropic stream handler (see there).
                    st = _free_attempt_station()
                    if st is not None and _attempt == 0 and _is_watchdog_cancelled(st):
                        _debug(
                            f"  ⟳ stream watchdog-cancelled (dead tunnel, station {getattr(st, '_station', '?')}) — "
                            f"failover "
                            f"retry"
                        )
                        _log("  FREE STREAM on confirmed-dead tunnel cancelled → switching station")
                        if _stream_content_started(stream_out, seen_tool_indices):
                            _cb_record_failure(endpoint)
                            _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                            yield (
                                b"data: "
                                + _json_dumps_str(
                                    {"error": {"message": "stream interrupted"}}, ensure_ascii=False
                                ).encode()
                                + b"\n\ndata: [DONE]\n\n"
                            )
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
                    if _stream_content_started(stream_out, seen_tool_indices):
                        _cb_record_failure(endpoint)
                        _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                        yield (
                            b"data: "
                            + _json_dumps_str({"error": {"message": "stream interrupted"}}, ensure_ascii=False).encode()
                            + b"\n\ndata: [DONE]\n\n"
                        )
                        return
                    continue
                except Exception as e:
                    _cb_record_failure(endpoint)  # Record failure for circuit breaker
                    _log(f"  ERROR stream (attempt {_attempt + 1}): {type(e).__name__}: {e}")
                    _debug(f"  ✗ stream exception: {type(e).__name__}: {e}\n{traceback.format_exc()}")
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
                            if _stream_content_started(stream_out, seen_tool_indices):
                                _cb_record_failure(endpoint)
                                _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                                yield (
                                    b"data: "
                                    + _json_dumps_str(
                                        {"error": {"message": "stream interrupted"}},
                                        ensure_ascii=False,
                                    ).encode()
                                    + b"\n\ndata: [DONE]\n\n"
                                )
                                return
                            continue
                        # Auth/quota errors → try alternative key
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
                        if _stream_content_started(stream_out, seen_tool_indices):
                            _cb_record_failure(endpoint)
                            _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                            yield (
                                b"data: "
                                + _json_dumps_str(
                                    {"error": {"message": "stream interrupted"}}, ensure_ascii=False
                                ).encode()
                                + b"\n\ndata: [DONE]\n\n"
                            )
                            return
                        continue
                    try:
                        # [B1] résout l'estimation différée avant le rollback
                        est_input = await _ensure_est_input()
                        with _token_lock:
                            _token_usage[_track_model]["input"] -= est_input
                    except Exception as _rb_exc:
                        _debug(f"  ✗ token rollback failed: {type(_rb_exc).__name__}: {_rb_exc}")
                    ak_h = _alias_for_key(_key_from_headers(hdrs, "openai"))
                    await _log_and_save_error(
                        req_id,
                        _track_model,
                        original_model,
                        start_time,
                        0,
                        str(e),
                        protocol,
                        True,
                        thinking_type,
                        effort,
                        client_ip,
                        ak_h,
                        tool_names,
                        request_body=request_body,
                    )
                    # [FIX trou] Ce chemin (exception alors que `_attempt > 0`) terminait par
                    # un `return` MUET : le client recevait un 200 SSE qui s'arrêtait sans
                    # AUCUN événement terminal — ni erreur, ni `[DONE]`, ni `finish_reason`.
                    # C'est la pire issue : le harness voit un flux vide et conclut que la
                    # tâche s'est arrêtée, sans rien pour diagnostiquer. Les trois autres
                    # chemins (P1, P1oai, P4) émettent bien un terminal ici — le chat était
                    # le seul à ne rien faire.
                    _log(
                        f"  stream failed after retries (attempt={_attempt + 1}) "
                        "→ explicit error to client (no silent cut)"
                    )
                    yield (
                        b"data: "
                        + _json_dumps_str(
                            {"error": {"message": "stream interrupted", "type": "api_error"}},
                            ensure_ascii=False,
                        ).encode()
                        + b"\n\ndata: [DONE]\n\n"
                    )
                    return
                else:
                    break
            else:
                return

        # [Compaction tiny-retry] stream de compactage sans outils (chat) :
        # fetch bufferisé + 1 refetch station fraîche sur tiny, puis SSE Chat
        # synthétisé (échec → None → live streaming inchangé).
        try:
            _paid_for_buf = _chat_to_responses_request(dict(body)) if "/responses" in endpoint else body
        except Exception:
            _paid_for_buf = body
        _buf_oai = await _buffered_compaction_stream(
            porte="chat",
            request=request,
            req_id=req_id,
            original_model=original_model,
            model_id=model_id,
            endpoint=endpoint,
            protocol="openai",
            headers=headers,
            send_body=body,
            paid_body=_paid_for_buf,
            client_ip=client_ip,
            start_time=start_time,
            is_stream=is_stream,
            thinking_type=thinking_type,
            effort=effort,
            tool_names=tool_names,
            request_body=request_body,
            is_compaction=_is_compaction,
        )
        if _buf_oai is not None:
            return _buf_oai
        _mark_stream_start(model_id)
        return StreamingResponse(
            _sse_pump(
                openai_stream(headers),
                on_error=_note_sse_abort,
                error_event=_SSE_ERR_OPENAI,
                idle_timeout=_SSE_IDLE_TIMEOUT,
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
        )

    # ── Anthropic protocol (double conversion) ──────────────────
    anthro_body = openai_to_anthropic_request(body)

    # [TROU 4 / parité P1] ``openai_to_anthropic_request`` réinjecte le
    # ``reasoning_content`` de l'historique en bloc ``thinking`` signé LOCALEMENT
    # (mapping.py L2126-2142). Un upstream Anthropic valide la signature
    # cryptographiquement : ces blocs ne doivent jamais partir. P1 le fait
    # (cf. ``strip_synthetic_thinking`` en tête de branche anthropic) ; P4
    # l'oubliait et émettait la signature locale forgée vers l'amont. On nettoie
    # donc le corps RÉELLEMENT envoyé (non-stream et stream : ``anthro_body`` est
    # le point de passage unique des deux jambes).
    try:
        _stripped_thinking = strip_synthetic_thinking(anthro_body)
        if _stripped_thinking:
            _log(
                f"  [thinking] {_stripped_thinking} bloc(s) thinking à signature locale strippé(s) de l'historique "
                f"(upstream "
                f"anthropic)"
            )
    except Exception as e:
        _debug(f"  [thinking] strip_synthetic_thinking failed: {type(e).__name__}: {e}")

    # Apply thinking/effort overrides from route
    thinking_override = route.get("thinking")
    if thinking_override and thinking_override != "auto":
        if not isinstance(anthro_body.get("thinking"), dict):
            anthro_body["thinking"] = {}
        anthro_body["thinking"]["type"] = thinking_override
    effort_override = route.get("effort")
    if effort_override and effort_override != "auto":
        if not isinstance(anthro_body.get("output_config"), dict):
            anthro_body["output_config"] = {}
        anthro_body["output_config"]["effort"] = effort_override

    thinking = anthro_body.get("thinking", {})
    thinking_type = thinking.get("type", "none") if isinstance(thinking, dict) else "none"
    effort = (
        (
            anthro_body.get("output_config", {}).get("effort")
            if isinstance(anthro_body.get("output_config"), dict)
            else None
        )
        or anthro_body.get("effort")
        or (thinking.get("effort") if isinstance(thinking, dict) else None)
        or "none"
    )
    try:
        a_headers = _get_auth_headers("anthropic")
    except AllKeysPausedError as e:
        # If a free model exists, try it before giving up
        if _has_free_leg(model_id):
            if is_stream:
                # Streaming with no API key: free model will be tried by _anthro_to_oai_stream on next normal attempt
                return _anthropic_error(503, "All API keys paused — free model will be tried on next attempt")
            else:
                # Non-streaming: try free model
                try:
                    free_result = await _try_free_model_first(
                        anthro_body,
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
                        oai_response = anthropic_to_openai_response(data, original_model)
                        return Response(
                            content=_json_dumps_str(oai_response, ensure_ascii=False),
                            media_type="application/json",
                        )
                except FreeRefusal as fq_err:
                    return _free_refusal_response(fq_err, "anthropic")
                except Exception as fail_err:
                    _debug(f"  [free] free model attempt failed: {fail_err}")
        retry_after = int(e.retry_after) + 1
        return Response(
            content=_json_dumps_str(
                {"error": {"message": f"All API keys exhausted. Retry after {retry_after}s.", "type": "api_error",}}
            ),
            status_code=503,
            media_type="application/json",
            headers={"Retry-After": str(retry_after)},
        )

    if not is_stream:
        # Try free model first if available
        try:
            free_result = await _try_free_model_first(
                anthro_body,
                a_headers,
                "anthropic",
                model_id,
                forced_pool=getattr(request.state, "_geo_forced_pool", None),
                req_id=req_id,
            )
            if free_result is not None:
                resp, _, _actual_model, _actual_ip = free_result
                model_id = _actual_model
            else:
                resp, a_headers = await _do_request_with_retry(endpoint, anthro_body, a_headers, "anthropic")
        except FreeRefusal as e:
            return _free_refusal_response(e, "anthropic")
        except UpstreamError as e:
            return JSONResponse(status_code=e.status_code, content={"error": str(e)})
        # [A27] Ce que le correctif a reellement ferme, dit sans se flatter :
        # (1) le resultat de la jambe free est depouille en `resp, _, _actual_model,
        #     _actual_ip` (L12755) : le creneau d'en-tetes part dans `_`, il ne peut
        #     donc plus ecraser les en-tetes payants valides ;
        # (2) la lecture ci-dessous est protegee par le ternaire `if a_headers else
        #     "?"`, qui est la protection reellement atteignable.
        # Une garde `if a_headers is None` a existe ici. Elle a ete RETIREE parce
        # qu'elle etait inatteignable : `_get_auth_headers` (L318) ne rend que des
        # `dict` et aucune affectation n'ecrit `None`. La laisser aurait fait croire
        # a une defense qui ne peut pas se declencher. Si un jour un `None` revient
        # dans ce creneau, c'est le ternaire qui protegera, et il faudra le tester.
        account_alias = _alias_for_key(a_headers.get("x-api-key", "")) if a_headers else "?"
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
                # [Étape 2 — O2] jambe paid après (ou sans) free.
                paid_status=resp.status_code,
            )
            # Convert 429/401/403 → 503 to avoid Claude Code auth window
            if resp.status_code in (429, 401, 403):
                # [Phase 1 compaction] shape-compaction : relayer intact
                # (statut + body upstream) au lieu de 503 — miroir messages/chat.
                if _is_compaction:
                    _pass = resp.headers.get("retry-after") or resp.headers.get("Retry-After")
                    _pass_headers = {"Retry-After": _pass} if _pass else None
                    return Response(
                        content=resp.content,
                        status_code=resp.status_code,
                        media_type="application/json",
                        headers=_pass_headers,
                    )
                # [Étape 2C — C1] corrélé free→paid par req_id : préfixe free_status si fallback.
                return _openai_error(
                    503,
                    _correlated_403_message(
                        (
                            (_check_datapolicy_guard(resp, account_alias) if resp.status_code == 403 else None)
                            or _auth_window_message(resp.status_code)
                        ),
                        req_id,
                    ),
                )  # [Étape 2B — B1] DataPolicyError → URL opt-in
            if resp.status_code == 499:
                return _openai_error(502, "Upstream disconnected (499). Retrying may help.")
            try:
                err_data = resp.json()
                err_msg = err_data.get("error", {}).get("message", resp.text[:200])
            except Exception:
                err_msg = resp.text[:200]
            oai_err = _json_dumps_str({"error": {"message": err_msg, "type": "api_error"}}, ensure_ascii=False)
            return Response(content=oai_err, status_code=resp.status_code, media_type="application/json")

        try:
            data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
        except Exception:
            _debug(f"  ✗ non-JSON response from {endpoint}")
            _log(f"  UPSTREAM DECODE ERROR: non-JSON response from {endpoint}")
            return _openai_error(502, "Upstream returned non-JSON response")
        usage = data.get("usage", {})
        req_in = usage.get("input_tokens", 0) or usage.get("prompt_tokens", 0)
        req_out = usage.get("output_tokens", 0) or usage.get("completion_tokens", 0)
        req_cache = usage.get("cache_read_input_tokens", 0)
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
            tools_used=used if used else None,
            request_body=request_body,
            response_body=data,
        )

        oai_response = anthropic_to_openai_response(data, original_model)
        return Response(content=_json_dumps_str(oai_response, ensure_ascii=False), media_type="application/json")

    # ── Streaming with Anthropic backend (true streaming) ──
    async def _anthro_to_oai_stream(hdrs):
        # [A24] ``anthro_body`` est ASSIGNÉ dans cette fonction (jambe free
        # ~L12578, retour payant ~L12732) et LU avant toute assignation
        # (~L12576). Sans cette déclaration, Python en fait une variable
        # LOCALE : la première lecture levait ``UnboundLocalError``, avalée par
        # le ``except Exception`` du handler → le client recevait un
        # ``text/event-stream`` de 0 octet, sans erreur ni log exploitable.
        nonlocal endpoint, model_id, anthro_body
        _mark_requested_model(model_id)
        # [A26/P4] Déclaré AVANT la bascule free : sinon Python en ferait une
        # variable locale non initialisée quand le modèle n'a pas d'équivalent
        # free — exactement la classe du bug A24 documenté juste au-dessus.
        _free_chat_stream = False
        # Try free model for streaming: swap endpoint/model before starting stream
        free_model = _resolve_free_model(model_id)
        if free_model:
            _debug(f"  [anthro-to-oai-stream] attempting free model {free_model!r} first")
            paid_endpoint = endpoint
            paid_anthro_body = dict(anthro_body)
            paid_anthro_body["model"] = model_id
            _free_ep = _cfg_settings._free_endpoint_for(free_model)
            if "/responses" not in _free_ep:
                # [A26/P4] L'endpoint free parle CHAT alors que cet handler a
                # converti le corps client en Anthropic : envoyer `anthro_body`
                # verbatim perdait le system prompt et le `input_schema`, et le
                # flux Chat revenait ensuite à un parseur qui attend de
                # l'Anthropic — le client recevait 0 octet. On renvoie donc le
                # corps CLIENT (qui est déjà de forme Chat, cf. L12533).
                anthro_body = dict(body)
                anthro_body["model"] = free_model
                anthro_body["stream_options"] = {"include_usage": True}
                _free_chat_stream = True
            else:
                anthro_body = dict(anthro_body)
                anthro_body["model"] = free_model
            endpoint = _free_ep
            _using_free = True
            _track_model = free_model
        else:
            _using_free = False
            _track_model = model_id
        _id = _fast_id("chatcmpl")
        _created = int(time.time())
        started = False
        content_types = {}
        text_data: dict[int, str] = {}
        thinking_data: dict[int, str] = {}
        tool_data: dict[int, dict] = {}
        open_blocks: set[int] = set()
        stream_out = 0
        _free_done_station = None
        _free_done_ip = ""
        _last_stop_reason = None
        total_input = 0
        cache_read = 0
        cache_write = 0
        emitted_finish = False
        _handle_429 = _make_stream_retry_loop("anthropic")

        def _chunk(delta_override, finish):
            c = {
                "id": _id,
                "object": "chat.completion.chunk",
                "created": _created,
                "model": original_model,
                "choices": [{"index": 0, "delta": delta_override, "finish_reason": finish}],
            }
            return b"data: " + _json_dumps_str(c, ensure_ascii=False).encode() + b"\n\n"

        _geo_tunnel = getattr(request.state, "_geo_force_tunnel", False)
        _free_forced_pool = getattr(request.state, "_geo_forced_pool", None)
        # [G2] budget centralisé ; le plancher len(API_KEYS) ci-dessous protège
        # la jambe free (lot I3) quel que soit le réglage.
        _free_bound = _upstream_max_retries()
        _free_bound = max(_free_bound, len(API_KEYS))
        if _using_free and _free_attempts_active(_free_forced_pool):
            # [plan 19/08 §1] free multi-attempt: extra free strikes on
            # fresh stations; paid retry budget preserved
            # (max_free_attempts=1 ⇒ exact legacy behaviour).
            _free_bound += max(0, effective_free_max_attempts(_free_forced_pool) - 1)
        for _attempt in range(_free_bound):
            _line_buf = ""  # fresh per attempt — avoids stale truncated data: re-parse
            # [A26/P4] Etat de conversion Chat -> Anthropic, frais par tentative
            # (un etat partage entre tentatives rouvrirait des blocs deja clos).
            _conv_state = None
            _conv_buf = ""
            try:
                # Axe A: geo-restricted paid streaming → route through tunnel station
                _stream_ctx = (
                    _open_via_pool(endpoint, anthro_body, hdrs, is_stream=True, forced_pool=_free_forced_pool)
                    if _geo_tunnel
                    else _open_free_stream(
                        endpoint,
                        anthro_body,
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
                async with _stream_ctx as resp:
                    if _using_free:
                        with contextlib.suppress(Exception):
                            _free_done_station = _free_attempt_station() or (
                                resp._ttfb_ctx[0] if getattr(resp, "_ttfb_ctx", None) else None
                            )
                            _free_done_ip = str(
                                (_current_free_attempt.get() or {}).get("ip")
                                or getattr(resp, "_free_ip", "")
                                or ""
                            )
                    else:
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
                                client_protocol="openai",
                            )
                            return
                        if _using_free:
                            # [capture-400-stream] persister le body upstream
                            # (tentative retentée uniquement — voir helper).
                            if _attempt + 1 < effective_free_max_attempts(_free_forced_pool):
                                await _capture_free_stream_error_body(
                                    resp, req_id, free_model, "anthropic-stream", _attempt
                                )
                            # [LOT0-400] wire complet du 400 (dump disque + structure log).
                            if resp.status_code == 400:
                                _persist_free_400_wire(req_id, free_model, "anthropic-stream", anthro_body, 400)
                            # Free endpoint non-200 (429 quota, 5xx...) → cooldown
                            # the free model, fall back to paid. Never pauses PAID
                            # keys: a status from the free endpoint says nothing
                            # about the paid account (CRITIC(2)/CRITIC(3)).
                            if resp.status_code == 429:
                                _decision, _refuse = await _free_429_stream_decision(
                                    free_model, resp, _attempt, _free_forced_pool, model_id
                                )
                                if _decision == "retry_free":
                                    if _stream_has_yielded(started, open_blocks, stream_out, _line_buf):
                                        _cb_record_failure(endpoint)
                                        _log(f" stream_retry_suppressed_after_started attempt={_attempt + 1}")
                                        yield _chunk({}, "stop")
                                        yield b"data: [DONE]\n\n"
                                        return
                                    continue
                            # V4 100% : DataPolicyError → retry station fraîche sans pause_key
                            if _is_retriable_datapolicy(resp) and _attempt + 1 < effective_free_max_attempts(
                                _free_forced_pool
                            ):
                                if _stream_has_yielded(started, open_blocks, stream_out, _line_buf):
                                    _cb_record_failure(endpoint)
                                    _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                                    yield _chunk({}, "stop")
                                    yield b"data: [DONE]\n\n"
                                    return
                                _log(
                                    f"  FREE {free_model!r} DataPolicyError ({resp.status_code}) → retry station "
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
                            else:
                                # C1a : 400/5xx free → retry station fraîche tant que
                                # le budget free n'est pas épuisé (miroir non-stream).
                                if _attempt + 1 < effective_free_max_attempts(_free_forced_pool):
                                    if _stream_has_yielded(started, open_blocks, stream_out, _line_buf):
                                        _cb_record_failure(endpoint)
                                        _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                                        yield _chunk({}, "stop")
                                        yield b"data: [DONE]\n\n"
                                        return
                                    _log(
                                        f"  FREE {free_model!r} non-429 ({resp.status_code}) → retry station fraîche "
                                        f"(essai "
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
                                    "anthro-to-oai-stream",
                                    client_protocol="openai",
                                )
                                if _refuse:
                                    yield _refuse_bytes
                                    return
                            anthro_body = paid_anthro_body
                            endpoint = paid_endpoint
                            _using_free = False
                            _track_model = model_id
                            # [A26/P4] Le repli payant reprend un corps Anthropic :
                            # ne plus convertir le flux entrant.
                            _free_chat_stream = False
                            _free_fallback_bookkeep(
                                req_id,
                                free_model,
                                resp.status_code,
                                _track_model,
                                "anthro-to-oai-stream",
                                refused=_refuse,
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
                                    client_protocol="openai",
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
                            if _stream_has_yielded(started, open_blocks, stream_out, _line_buf):
                                _cb_record_failure(endpoint)
                                _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                                yield _chunk({}, "stop")
                                yield b"data: [DONE]\n\n"
                                return
                            continue
                        if resp.status_code == 499:
                            wait = 1.0 * (2**_attempt)
                            _debug(
                                f"  [anthro-to-oai-stream] upstream 499, retrying in {wait:.1f}s (attempt "
                                f"{_attempt + 1})"
                            )
                            await asyncio.sleep(wait)
                            if _stream_has_yielded(started, open_blocks, stream_out, _line_buf):
                                _cb_record_failure(endpoint)
                                _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                                yield _chunk({}, "stop")
                                yield b"data: [DONE]\n\n"
                                return
                            continue
                        err = await resp.aread()
                        # Pause key on credit/balance errors (400)
                        if resp.status_code == 400 and _is_credit_exhaustion(err.decode(errors="ignore")):
                            failed_key = hdrs.get("x-api-key", "")
                            _key_pauser.pause_key(failed_key, _key_pauser._max_pause, "400 credit error")
                            alt = _find_alternative_key(failed_key)
                            if alt:
                                _log("  400 credit error on key, retrying with alternative key")
                                hdrs = {
                                    "x-api-key": alt.get("api_key", ""),
                                    "Content-Type": "application/json",
                                    "anthropic-version": "2023-06-01",
                                }
                                if _stream_has_yielded(started, open_blocks, stream_out, _line_buf):
                                    _cb_record_failure(endpoint)
                                    _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                                    yield _chunk({}, "stop")
                                    yield b"data: [DONE]\n\n"
                                    return
                                continue
                        ak = _alias_for_key(hdrs.get("x-api-key", ""))
                        # Log 401 body specifically for key diagnosis
                        if resp.status_code == 401:
                            _debug(f"  [auth] 401 response body: {_redact(err, 500)}")
                        await _log_and_save_error(
                            req_id,
                            model_id,
                            original_model,
                            start_time,
                            resp.status_code,
                            str(resp.status_code),
                            protocol,
                            True,
                            thinking_type,
                            effort,
                            client_ip,
                            ak,
                            tool_names,
                            request_body=request_body,
                        )
                        # Convert 429/401/403 → 503 to avoid Claude Code auth window
                        # [Phase 1 compaction] shape-compaction : relayer statut
                        # + body upstream intacts (overflow reconnaissable).
                        err_type = "api_error"
                        if _is_compaction:
                            err_msg = f"HTTP {resp.status_code}: {err.decode('utf-8', errors='replace')[:500]}"
                        elif resp.status_code == 429:
                            err_msg = "All API keys exhausted (rate limited). Try again later."
                        elif resp.status_code in (401, 403):
                            # [Étape 2C — C1] corrélé free→paid par req_id : préfixe free_status si fallback.
                            err_msg = _correlated_403_message(
                                (
                                    (_check_datapolicy_guard(resp, ak) if resp.status_code == 403 else None)
                                    or _auth_window_message(resp.status_code)
                                ),
                                req_id,
                            )  # [Étape 2B — B1] DataPolicyError → URL opt-in
                        else:
                            err_msg, err_type = _stream_error_detail(
                                resp.status_code, err, is_compaction=_is_compaction
                            )
                        yield (
                            b"data: "
                            + _json_dumps_str(
                                {"error": {"message": err_msg, "type": err_type}},
                                ensure_ascii=False,
                            ).encode()
                            + b"\n\ndata: [DONE]\n\n"
                        )
                        return

                    async for raw in resp.aiter_bytes():
                        if _free_chat_stream:
                            # [A26/P4] L'amont free rend du CHAT : convertir en
                            # Anthropic AVANT le parseur ci-dessous, qui n'exploite
                            # que des evenements Anthropic (cf. `data:` a L13040).
                            # Sans cette etape, aucune ligne exploitable : le client
                            # recevait un text/event-stream de 0 octet.
                            if _conv_state is None:
                                _conv_state = ChatSseToAnthropicState(
                                    model=original_model,
                                    tool_name_map={},
                                    tool_aliases=build_tool_alias_map(body.get("tools")),
                                    shell_kind=detect_shell_kind(body),
                                )
                            _conv_buf += raw.decode("utf-8", errors="replace")
                            while "\n" in _conv_buf:
                                _conv_line, _conv_buf = _conv_buf.split("\n", 1)
                                # `chat_sse_to_anthropic_events` rend des STR (SSE
                                # deja formate), pas des octets.
                                for _ev_str in chat_sse_to_anthropic_events(_conv_line, state=_conv_state):
                                    _line_buf += _ev_str
                        else:
                            _line_buf += raw.decode("utf-8", errors="replace")
                        if len(_line_buf) > 1_000_000:
                            # Truncate on newline boundary to avoid splitting JSON
                            _keep = 1000
                            _tail = _line_buf[-_keep:]
                            _nl = _tail.find("\n")
                            if _nl != -1:
                                _line_buf = _tail[_nl + 1 :]
                            else:
                                _debug(f"  [_anthro_to_oai] line_buf truncated mid-JSON (no newline in last {_keep})")
                                _line_buf = _tail
                        while "\n" in _line_buf:
                            line, _line_buf = _line_buf.split("\n", 1)
                            line = line.strip()
                            if not line.startswith("data:"):
                                continue
                            data_str = line[5:].strip()
                            try:
                                ev = _json_loads(data_str)
                            except Exception:  # noqa: S112
                                continue
                            etype = ev.get("type", "")

                            if etype == "message_start":
                                msg = ev.get("message", {})
                                usage = msg.get("usage", {})
                                total_input = usage.get("input_tokens", 0)
                                cache_read = usage.get("cache_read_input_tokens", 0)
                                # F3 : l'écriture cache voyage avec le start.
                                cache_write = _extract_cache_creation_tokens(usage)
                                started = True
                                yield _chunk({"role": "assistant", "content": ""}, None)

                            elif etype == "content_block_start":
                                idx = ev.get("index")
                                block = ev.get("content_block", {})
                                btype = block.get("type")
                                content_types[idx] = btype
                                open_blocks.add(idx)
                                if btype == "tool_use":
                                    tool_data[idx] = {
                                        "id": block.get("id", _fast_id("toolu")),
                                        "name": block.get("name", ""),
                                        "args": "",
                                    }
                                    yield _chunk(
                                        {
                                            "tool_calls": [
                                                {
                                                    "index": idx,
                                                    "id": tool_data[idx]["id"],
                                                    "type": "function",
                                                    "function": {"name": tool_data[idx]["name"], "arguments": "",},
                                                }
                                            ]
                                        },
                                        None,
                                    )

                            elif etype == "content_block_delta":
                                idx = ev.get("index")
                                delta = ev.get("delta", {})
                                dtype = delta.get("type")
                                if dtype == "text_delta":
                                    txt = delta.get("text", "")
                                    text_data[idx] = text_data.get(idx, "") + txt
                                    stream_out += _estimate_tokens(txt)
                                    yield _chunk({"content": txt}, None)
                                elif dtype == "thinking_delta":
                                    th = delta.get("thinking", "")
                                    thinking_data[idx] = thinking_data.get(idx, "") + th
                                    stream_out += _estimate_tokens(th)
                                    yield _chunk({"reasoning_content": th}, None)
                                elif dtype == "input_json_delta":
                                    pj = delta.get("partial_json", "")
                                    if idx in tool_data:
                                        tool_data[idx]["args"] += pj
                                        stream_out += _estimate_tokens(pj)
                                        yield _chunk(
                                            {
                                                "tool_calls": [
                                                    {
                                                        "index": idx,
                                                        "id": tool_data[idx]["id"],
                                                        "type": "function",
                                                        "function": {"name": tool_data[idx]["name"], "arguments": pj,},
                                                    }
                                                ]
                                            },
                                            None,
                                        )

                            elif etype == "content_block_stop":
                                idx = ev.get("index")
                                open_blocks.discard(idx)

                            elif etype == "message_delta":
                                d = ev.get("delta", {})
                                u = ev.get("usage", {})
                                if u.get("output_tokens"):
                                    stream_out = u["output_tokens"]
                                # [F2] idem site A : le cache réel arrive au delta
                                # final, pas au `message_start`. Écrasement, pas
                                # addition — et comme `cache_read` n'est crédité
                                # qu'au `message_stop` ci-dessous, l'écrasement
                                # suffit ici (aucun cumul à corriger).
                                _md_cache = _stream_cache_delta(u, cache_read)
                                if _md_cache is not None:
                                    cache_read = _md_cache[0]
                                sr = d.get("stop_reason", "")
                                if sr:
                                    _last_stop_reason = str(sr)
                                if sr == "end_turn":
                                    finish = "stop"
                                elif sr == "max_tokens":
                                    finish = "length"
                                elif sr == "tool_use":
                                    finish = "tool_calls"
                                else:
                                    finish = "stop"
                                yield _chunk({}, finish)
                                emitted_finish = True

                            elif etype == "message_stop":
                                _update_token_usage(_track_model, total_input, stream_out, cache_read, cache_write)
                                ak = _alias_for_key(hdrs.get("x-api-key", ""))
                                if _using_free:
                                    _log_free_model_usage(
                                        model_id,
                                        free_model,
                                        "free (no auth)",
                                        "free (no auth)",
                                        200,
                                        total_input or 0,
                                        stream_out or 0,
                                        _elapsed_ms(start_time),
                                        ip=_free_usage_ip(),
                                    )
                                    if _free_done_station is not None:
                                        _record_free_completion(
                                            _free_done_station,
                                            _free_done_ip,
                                            _elapsed_ms(start_time),
                                            stream_out or 0,
                                            success=True,
                                            stop_reason=None,
                                        )
                                used_tools = [v["name"] for v in tool_data.values() if v.get("name")]
                                await _save_and_log_request(
                                    req_id,
                                    _track_model,
                                    original_model,
                                    start_time,
                                    total_input,
                                    stream_out,
                                    cache_read,
                                    protocol,
                                    True,
                                    thinking_type,
                                    effort,
                                    client_ip,
                                    ak,
                                    tool_names,
                                    tools_used=used_tools if used_tools else None,
                                    request_body=request_body,
                                    ttfb_ms=getattr(resp, "_ttfb_ms", None),
                                    stop_reason=_last_stop_reason,
                                    aborted=False,
                                )
                                # Send final usage chunk for OpenAI streaming client
                                total = total_input + stream_out
                                usage_chunk = {
                                    "id": _id,
                                    "object": "chat.completion.chunk",
                                    "created": _created,
                                    "model": original_model,
                                    "choices": [],
                                    "usage": {
                                        "prompt_tokens": total_input,
                                        "completion_tokens": stream_out,
                                        "total_tokens": total,
                                    },
                                }
                                if cache_read:
                                    usage_chunk["usage"]["prompt_tokens_details"] = {"cached_tokens": cache_read}
                                yield (b"data: " + _json_dumps_str(usage_chunk, ensure_ascii=False).encode() + b"\n\n")
                                yield b"data: [DONE]\n\n"
                                _cb_record_stream_success(endpoint, total_input, stream_out, used_tools)
                                return
            except asyncio.CancelledError:
                # [plan 18/08 §am.22/piège 19] — same watchdog-cancel
                # handling as the anthropic stream handler (see there).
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
                        yield _chunk({}, "stop")
                        yield b"data: [DONE]\n\n"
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
                    f"  FREE STREAM via station {getattr(ftf.station, '_station', '?')} tunnel FAILED ({ftf.cause}) → "
                    f"retry station "
                    f"fraîche"
                )
                if _stream_has_yielded(started, open_blocks, stream_out, _line_buf):
                    _cb_record_failure(endpoint)
                    _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                    yield _chunk({}, "stop")
                    yield b"data: [DONE]\n\n"
                    return
                continue
            except Exception as e:
                _cb_record_failure(endpoint)  # Record failure for circuit breaker
                _log(f"  ERROR stream (attempt {_attempt + 1}): {type(e).__name__}: {e}")
                _debug(f"  ✗ stream exception: {type(e).__name__}: {e}\n{traceback.format_exc()}")
                if _attempt == 0:
                    # Network errors (server disconnect, timeout) → retry with same key first
                    _is_network_error = (
                        isinstance(e, (httpx.RemoteProtocolError, httpx.ReadError, ConnectionError, OSError),)
                        or "disconnected" in str(e).lower()
                    )
                    if _is_network_error:
                        _debug("  ⟳ stream retry (network error, same key)")
                        _log("  Retrying stream (network error, same key)")
                        await asyncio.sleep(1.0)
                        if _stream_has_yielded(started, open_blocks, stream_out, _line_buf):
                            _cb_record_failure(endpoint)
                            _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                            yield _chunk({}, "stop")
                            yield b"data: [DONE]\n\n"
                            return
                        continue
                    # Auth/quota errors → try alternative key
                    failed_key = _key_from_headers(hdrs, "anthropic")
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
                        hdrs = _get_auth_headers("anthropic", entry=alt)
                    if _stream_has_yielded(started, open_blocks, stream_out, _line_buf):
                        _cb_record_failure(endpoint)
                        _log(f"  stream_retry_suppressed_after_started attempt={_attempt + 1}")
                        yield _chunk({}, "stop")
                        yield b"data: [DONE]\n\n"
                        return
                    continue
                ak = _alias_for_key(hdrs.get("x-api-key", ""))
                await _save_request(
                    req_id,
                    model_id,
                    original_model,
                    _elapsed_ms(start_time),
                    total_input or 0,
                    stream_out,
                    0,
                    success=False,
                    error=str(e),
                    protocol=protocol,
                    is_stream=True,
                    thinking=thinking_type,
                    effort=effort,
                    client_ip=client_ip,
                    account_alias=ak,
                    tools=tool_names,
                    request_body=request_body,
                )
                if total_input:
                    with contextlib.suppress(Exception):  # noqa: SIM117
                        with _token_lock:
                            _token_usage[model_id]["input"] += total_input
                if started:
                    yield _chunk({}, "stop")
                    yield b"data: [DONE]\n\n"
                    emitted_finish = True
                return
            else:
                break
        else:
            return
        # Fix: guarantee finish_reason on truncated stream (EOF without message_stop)
        # [FIX trou] Sentinelle alignée sur les autres chemins : `started` y est fiable,
        # mais `_stream_has_yielded(...)` reste la seule sentinelle qui ne peut pas
        # laisser sortir un flux sans terminal. Le `else` plus bas couvre le cas opposé.
        if _stream_has_yielded(started, open_blocks, stream_out, _line_buf) and not emitted_finish:
            # Check remaining buffer for a final event before synthesis
            if _line_buf.strip():
                _rem = _line_buf.strip()
                if _rem.startswith("data:"):
                    _rem = _rem[5:].strip()
                try:
                    _ev = _json_loads(_rem)
                    if isinstance(_ev, dict) and _ev.get("type") == "message_stop":
                        emitted_finish = True
                    elif (
                        isinstance(_ev, dict)
                        and _ev.get("type") == "message_delta"
                        and _ev.get("delta", {}).get("stop_reason")
                    ):
                        emitted_finish = True
                        yield _chunk({}, "stop")
                        yield b"data: [DONE]\n\n"
                        return
                except Exception as _tail_exc:
                    # [FIX swallow] Un reste de buffer illisible était avalé (`pass`) :
                    # le flux se terminait ensuite sur un faux `finish_reason: "stop"`.
                    _debug(f"  ✗ [_anthro_to_oai] tail unparsable: {type(_tail_exc).__name__}: {_tail_exc}")
            if not emitted_finish:
                # [FIX faux vert] Ni ``message_stop`` ni ``message_delta`` porteur d'un
                # ``stop_reason`` n'ont été vus : le flux Anthropic amont a été COUPÉ (son
                # protocole se termine TOUJOURS par ``message_stop``). Fabriquer un
                # ``finish_reason: "stop"`` présentait cette coupure comme un tour réussi —
                # le harness enchaîne alors sur une réponse tronquée au lieu de signaler
                # l'incident. On émet une erreur explicite, comme sur les autres chemins.
                _debug("  [_anthro_to_oai] upstream ended without terminal → error chunk (no false stop)")
                _log("  stream ended without terminal event → error chunk (no synthesized stop)")
                yield (
                    b"data: "
                    + _json_dumps_str(
                        {"error": {"message": "upstream stream aborted", "type": "api_error"}},
                        ensure_ascii=False,
                    ).encode()
                    + b"\n\ndata: [DONE]\n\n"
                )
                emitted_finish = True

    _mark_stream_start(model_id)
    return StreamingResponse(
        _sse_pump(
            _anthro_to_oai_stream(a_headers),
            on_error=_note_sse_abort,
            error_event=_SSE_ERR_OPENAI,
            idle_timeout=_SSE_IDLE_TIMEOUT,
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )
