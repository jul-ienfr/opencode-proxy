"""[025 T023] Handler ``/v1/responses`` extrait d'opencode.py.

Corps (avec ses générateurs imbriqués) déplacé verbatim ; les globales de la
façade sont liées via ``app.handlers._runtime.get_runtime()`` (résolution
À L'APPEL, patchs de test ``oc.*`` conservés). La route est ré-enregistrée
dans ``opencode.py``.
"""

from __future__ import annotations

import contextlib

# ruff: noqa: F821, F841  # noms de la façade injectés par le proxy runtime
from fastapi import Request

from app.handlers._runtime import get_runtime


async def responses(request: Request):
    rt = get_runtime()
    AllKeysPausedError = rt.AllKeysPausedError
    FreeRefusal = rt.FreeRefusal
    JSONResponse = rt.JSONResponse
    MAX_BODY_SIZE = rt.MAX_BODY_SIZE
    MODELS = rt.MODELS
    Request = rt.Request
    Response = rt.Response
    ResponsesSseState = rt.ResponsesSseState
    StreamingResponse = rt.StreamingResponse
    UpstreamError = rt.UpstreamError
    _CompactionTunnelDone = rt._CompactionTunnelDone
    _TOOL_NAME_MAP_KEY = rt._TOOL_NAME_MAP_KEY
    _alias_for_key = rt._alias_for_key
    _anthropic_error = rt._anthropic_error
    _auth_window_message = rt._auth_window_message
    _cached_response_headers = rt._cached_response_headers
    _capture_client_anthropic_betas = rt._capture_client_anthropic_betas
    _cb_should_allow = rt._cb_should_allow
    _chat_to_responses_request = rt._chat_to_responses_request
    _check_datapolicy_guard = rt._check_datapolicy_guard
    _clamp_native_output_limit = rt._clamp_native_output_limit
    _compaction_summarizer_headers = rt._compaction_summarizer_headers
    _compaction_summarizer_plan_full = rt._compaction_summarizer_plan_full
    _compaction_summarizer_request = rt._compaction_summarizer_request
    _correlated_403_message = rt._correlated_403_message
    _current_client_ip = rt._current_client_ip
    _current_user_agent = rt._current_user_agent
    _debug = rt._debug
    _deprecated_model_response = rt._deprecated_model_response
    _do_request_with_retry = rt._do_request_with_retry
    _drop_orphan_responses_input = rt._drop_orphan_responses_input
    _drop_orphan_tool_messages = rt._drop_orphan_tool_messages
    _enforce_geo_gate = rt._enforce_geo_gate
    _ensure_encrypted_content_include = rt._ensure_encrypted_content_include
    _estimate_input_tokens = rt._estimate_input_tokens
    _extract_cache_creation_tokens = rt._extract_cache_creation_tokens
    _extract_cache_tokens = rt._extract_cache_tokens
    _extract_tool_names = rt._extract_tool_names
    _extract_usage_tool_names = rt._extract_usage_tool_names
    _fast_id = rt._fast_id
    _find_alternative_key = rt._find_alternative_key
    _free_preflight_gate = rt._free_preflight_gate
    _free_refusal_response = rt._free_refusal_response
    _get_auth_headers = rt._get_auth_headers
    _get_client_ip = rt._get_client_ip
    _handle_responses_gemini = rt._handle_responses_gemini
    _handle_web_fetch = rt._handle_web_fetch
    _handle_web_search = rt._handle_web_search
    _has_free_leg = rt._has_free_leg
    _huge_context_verdict = rt._huge_context_verdict
    _install_client_tool_schemas = rt._install_client_tool_schemas
    _is_compaction_shape = rt._is_compaction_shape
    _is_credit_exhaustion = rt._is_credit_exhaustion
    _is_native_compaction = rt._is_native_compaction
    _json_dumps_str = rt._json_dumps_str
    _json_loads = rt._json_loads
    _key_from_headers = rt._key_from_headers
    _key_pauser = rt._key_pauser
    _log = rt._log
    _log_and_save_error = rt._log_and_save_error
    _mark_requested_model = rt._mark_requested_model
    _maybe_condense = rt._maybe_condense
    _maybe_proactive_condense = rt._maybe_proactive_condense
    _open_via_pool = rt._open_via_pool
    _openai_error = rt._openai_error
    _redact = rt._redact
    _relay_responses_optional_fields = rt._relay_responses_optional_fields
    _relay_responses_storage_fields = rt._relay_responses_storage_fields
    _resp_json_hors_boucle = rt._resp_json_hors_boucle
    _resp_json_or_empty = rt._resp_json_or_empty
    _response_cache = rt._response_cache
    _response_cache_namespace = rt._response_cache_namespace
    _responses_chain_refusal = rt._responses_chain_refusal
    _responses_nonstream_payload = rt._responses_nonstream_payload
    _responses_output_has_visible_content = rt._responses_output_has_visible_content
    _responses_sse_to_chat_deltas = rt._responses_sse_to_chat_deltas
    _restore_tier_context_from_cache_headers = rt._restore_tier_context_from_cache_headers
    _route_for = rt._route_for
    _save_and_log_request = rt._save_and_log_request
    _try_free_model_first = rt._try_free_model_first
    _unwrap_responses_envelope = rt._unwrap_responses_envelope
    _update_token_usage = rt._update_token_usage
    _warn_huge_context = rt._warn_huge_context
    _web_nondet_injected = rt._web_nondet_injected
    adapt_chat_completion = rt.adapt_chat_completion
    adapt_tool_call = rt.adapt_tool_call
    anthropic_to_openai = rt.anthropic_to_openai
    anthropic_to_openai_responses = rt.anthropic_to_openai_responses
    app = rt.app
    build_tool_alias_map = rt.build_tool_alias_map
    detect_shell_kind = rt.detect_shell_kind
    dropped_tool_call_text = rt.dropped_tool_call_text
    ensure_min_tokens = rt.ensure_min_tokens
    get_model_config = rt.get_model_config
    get_server_compaction = rt.get_server_compaction
    json = rt.json
    openai_chat_to_responses = rt.openai_chat_to_responses
    openai_responses_to_anthropic = rt.openai_responses_to_anthropic
    responses_stream_events = rt.responses_stream_events
    responses_stream_sse = rt.responses_stream_sse
    restore_tool_name = rt.restore_tool_name
    strip_synthetic_thinking = rt.strip_synthetic_thinking
    time = rt.time
    tool_call_supported = rt.tool_call_supported
    req_id = _fast_id("resp")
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

    body = ensure_min_tokens(body)

    original_model = body.get("model", "")
    _mark_requested_model(original_model)
    tool_names = _extract_tool_names(body)
    request_body = body  # Capture original request before mutation
    _install_client_tool_schemas(body)
    # [Phase 1 compaction] Détection shape stricte sur le body ORIGINAL
    # (avant remap model / conversions) — miroir des handlers messages/chat.
    # Borne lue LIVE (hot-reload safe) via get_server_compaction, défaut 1000.
    try:
        _min_chars = get_server_compaction("min_chars_implicit", 1000)
        _is_compaction = bool(_is_compaction_shape(body, min_chars_implicit=_min_chars))
    except Exception:
        _is_compaction = False
    if _is_compaction:
        try:
            _native = bool(_is_native_compaction(body))
        except Exception:
            _native = False
        _log(
            f"  [compaction] req_id={req_id} model={original_model!r} body={len(body_bytes)}B (responses) "
            f"native={int(_native)}"
        )
    route = _route_for(original_model)
    if route is None:
        _dep = _deprecated_model_response(original_model, "openai")
        if _dep is not None:
            return _dep
        available = sorted(MODELS.keys())
        return JSONResponse(
            status_code=404,
            content={
                "error": f"Model not found: {original_model!r}",
                "available_models": available,
            },
        )
    model_id = route["model"]
    body = _clamp_native_output_limit(body, model_id)
    cfg = get_model_config(model_id)
    endpoint = cfg["endpoint"]
    protocol = cfg["protocol"]
    is_stream = body.get("stream", False)

    # [audit 2026-10-30] Un chaînage serveur (previous_response_id/
    # conversation/item_reference) ne peut pas être résolu par un proxy
    # stateless. Refus explicite AVANT toute conversion : sinon le modèle
    # répond sans contexte. Les cibles Responses natives relaient.
    _chain_refusal = _responses_chain_refusal(body, endpoint)
    if _chain_refusal:
        return _openai_error(400, _chain_refusal)

    # [audit 2026-10-30] Official proactive compaction trigger.
    try:
        _pc = await _maybe_proactive_condense(
            body,
            body_bytes,
            model_id=model_id,
            endpoint=endpoint,
            protocol=protocol,
            history_api="responses",
            history_messages=body.get("input"),
            request=request,
            req_id=req_id,
            forced_pool=getattr(request.state, "_geo_forced_pool", None),
        )
        if _pc:
            body["input"] = _pc
    except Exception as _pc_err:
        _debug(f"  [compaction] proactive responses skipped: {type(_pc_err).__name__}: {_pc_err}")

    # [audit 2026-10-30] Native Google Gemini upstream.
    if protocol == "gemini":
        return await _handle_responses_gemini(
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

    _log(f"→ {original_model!r} → {model_id} | {protocol} | responses | stream={is_stream} | ip={client_ip}")

    # [2026-10-25] Vrai 429 avant ouverture du flux (cf. _free_preflight_retry_after).
    # [2026-11-07] Les cooldowns courts sont attendus en interne : le client
    # desktop ne doit plus voir « Request quota exhausted » pour 20-50 s.
    if is_stream and not _is_compaction:
        _pf_resp = await _free_preflight_gate(model_id, route="responses")
        if _pf_resp is not None:
            return _pf_resp

    # [Compaction garde opt-in] voir handler messages (warn log / deny 413).
    _huge_level, _huge_msg = _huge_context_verdict(body, body_bytes)
    if _huge_level == "deny":
        return _openai_error(413, _huge_msg)
    if _huge_level == "warn":
        _log(f"  [compaction] {_huge_msg} model={original_model!r}")

    _geo_gate = await _enforce_geo_gate(route, request, is_stream=bool(is_stream), protocol=protocol)
    if _geo_gate is not None:
        return _geo_gate

    # Circuit breaker check
    if not _cb_should_allow(endpoint):
        _log(f"  CIRCUIT BREAKER OPEN — fast-failing request to {endpoint}")
        return _openai_error(503, "Service temporarily unavailable (circuit breaker open)")

    # Convert Responses API → Anthropic format
    anthro_body = openai_responses_to_anthropic(body)
    anthro_body["model"] = model_id

    # Tool filtering removed — all tools are forwarded as-is

    # Handle web_search / web_fetch (v3.3) — F3 protocol-correct
    if protocol == "anthropic":
        await _handle_web_search(anthro_body, model_id, "anthropic")
        await _handle_web_fetch(anthro_body, model_id, "anthropic")
    else:
        await _handle_web_search(body, model_id, "openai")
        await _handle_web_fetch(body, model_id, "openai")
        # resync anthro_body from mutated body (F3)
        anthro_body = openai_responses_to_anthropic(body)
        anthro_body["model"] = model_id
    # ── Orphan guard (handler-level) ──
    # Garde chaînage : vers /responses avec previous_response_id, pas de filtre.
    _chain_guard = body if "/responses" in (endpoint or "") else None
    if isinstance(body, dict):
        if "messages" in body:
            body["messages"] = _drop_orphan_tool_messages(body["messages"], _chain_guard)
        elif "input" in body:
            body["input"] = _drop_orphan_responses_input(body["input"], _chain_guard)
    if isinstance(anthro_body, dict) and "messages" in anthro_body:
        # [TROU 5] La garde ci-dessus filtre `body` — or `anthro_body` a été construit
        # AVANT elle, et le bloc qui suivait ici ne faisait RIEN tout en ayant l'air de
        # garder (`pass` + commentaire « keep for completeness »). On ne peut pas non
        # plus réutiliser `_drop_orphan_tool_messages` sur le corps Anthropic : elle
        # travaille au format Chat (`role: tool` / `tool_call_id`) et n'y trouve donc
        # rien — MESURÉ par test, l'orphelin passait quand même. Le convertisseur, lui,
        # sait écarter un `function_call_output` sans appel correspondant : on lui
        # resoumet le `body` DÉJÀ filtré, comme la resynchronisation web_search ci-dessus.
        anthro_body = openai_responses_to_anthropic(body)
        anthro_body["model"] = model_id

    # [TROU 4 — jumeau P6] Même classe de défaut que P4 : un bloc thinking forgé
    # localement (signature du proxy, pas de l'amont) ne doit jamais partir signé.
    # P1 (L8898) et P4 (L12554) le retirent ; P6 ne le faisait pas.
    if isinstance(anthro_body, dict):
        try:
            _stripped_thinking_p6 = strip_synthetic_thinking(anthro_body)
            if _stripped_thinking_p6:
                _debug(f"  [thinking] P6 : {_stripped_thinking_p6} bloc(s) thinking forge(s) retire(s)")
        except Exception as e:
            _debug(f"  [thinking] strip_synthetic_thinking failed (P6): {type(e).__name__}: {e}")

    # Apply route overrides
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

    # ── Anthropic backend (passthrough) ─────────────────────
    if protocol == "anthropic":
        # [TROU 15] Vrai si les cles payantes sont en pause : sert a ne JAMAIS tenter
        # le payant sans cle depuis la branche streaming (cf. garde plus bas).
        _paused_sans_cle = False
        try:
            a_headers = _get_auth_headers("anthropic")
        except AllKeysPausedError as e:
            # If a free model exists, try it before giving up
            if _has_free_leg(model_id):
                if is_stream:
                    # [TROU 15] Couper ici etait un MENSONGE : le 503 annoncait un essai
                    # de la jambe free qui n'avait JAMAIS lieu (mesure : 503 et ZERO
                    # appel amont), alors que le code de streaming situe plus bas (apres
                    # le `return` du non-stream) force `stream = False` en amont et tente
                    # LUI-MEME la jambe free. On le laisse donc filer, avec un drapeau
                    # qui interdit d'appeler le payant sans cle.
                    a_headers = {}
                    _paused_sans_cle = True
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
                            data = (
                                resp.json()
                                if resp.headers.get("content-type", "").startswith("application/json")
                                else {}
                            )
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
                            oai_resp = anthropic_to_openai_responses(
                                data, original_model, anthro_body.get(_TOOL_NAME_MAP_KEY)
                            )
                            # [Lot L5 — D4] Ce site est dans la branche
                            # non-streaming (`else:` de `if is_stream`) : renvoyer
                            # du SSE à un client qui a demandé du JSON lui donne un
                            # corps non parsable. On répond donc en JSON, comme le
                            # chemin non-streaming nominal (cf. plus bas).
                            return Response(
                                content=_json_dumps_str(oai_resp, ensure_ascii=False).encode(),
                                media_type="application/json",
                            )
                    except FreeRefusal as fq_err:
                        return _free_refusal_response(fq_err, "anthropic")
                    except Exception as fail_err:
                        _debug(f"  [free] free model attempt failed: {fail_err}")
            if _paused_sans_cle:
                # [TROU 15] Cles en pause ET client en streaming : la jambe free est
                # tentee par le code de streaming situe plus bas (il force
                # `stream = False` en amont puis essaie le free). Retourner ici
                # rouvrirait le mensonge : un 503 sans aucun appel amont.
                pass
            else:
                retry_after = int(e.retry_after) + 1
                return Response(
                    content=_json_dumps_str(
                        {
                            "error": {
                                "message": f"All API keys exhausted. Retry after {retry_after}s.",
                                "type": "api_error",
                            }
                        }
                    ),
                    status_code=503,
                    media_type="application/json",
                    headers={"Retry-After": str(retry_after)},
                )
        if not is_stream:
            # Response cache (mirrors the anthropic/chat handlers)
            # [Phase 1 compaction] shape-compaction jamais cachée (idem messages/chat).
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
                _debug(f"  [responses] response cache HIT ({len(cached_body)} bytes)")
                return Response(
                    content=cached_body,
                    headers={**cached_headers, "X-Cache": "HIT"},
                    media_type="application/json",
                )
            # Try free model first if available
            _geo_tunnel = getattr(request.state, "_geo_force_tunnel", False)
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
                elif _geo_tunnel:
                    # Axe A: geo-restricted paid → must route through tunnel station
                    async with _open_via_pool(
                        endpoint,
                        anthro_body,
                        a_headers,
                        is_stream=False,
                        forced_pool=getattr(request.state, "_geo_forced_pool", None),
                    ) as resp:
                        a_headers = dict(resp.headers)
                else:
                    resp, a_headers = await _do_request_with_retry(endpoint, anthro_body, a_headers, "anthropic")
            except FreeRefusal as e:
                return _free_refusal_response(e, "anthropic")
            except UpstreamError as e:
                return JSONResponse(status_code=e.status_code, content={"error": str(e)})
            account_alias = _alias_for_key(a_headers.get("x-api-key", ""))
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
                    failed_key = a_headers.get("x-api-key", "")
                    _key_pauser.pause_key(
                        failed_key,
                        _key_pauser._max_pause,
                        f"400 credit error: {_redact(resp.text, 80)}",
                    )
                    alt = _find_alternative_key(failed_key)
                    if alt:
                        _log("  400 credit error on key, retrying with alternative key")
                        a_headers = {
                            "x-api-key": alt.get("api_key", ""),
                            "Content-Type": "application/json",
                            "anthropic-version": "2023-06-01",
                        }
                        try:
                            resp, a_headers = await _do_request_with_retry(
                                endpoint, anthro_body, a_headers, "anthropic"
                            )
                            if resp.status_code == 200:
                                account_alias = _alias_for_key(a_headers.get("x-api-key", ""))
                            else:
                                return Response(
                                    content=_json_dumps_str(
                                        {"error": {"message": "All API keys exhausted. Check your billing."}}
                                    ),
                                    status_code=503,
                                    media_type="application/json",
                                )
                        except UpstreamError as e:
                            return JSONResponse(status_code=e.status_code, content={"error": str(e)})
                # Convert 429/401/403 → 503 to avoid Claude Code auth window
                if resp.status_code in (429, 401, 403):
                    # [Phase 1 compaction] shape-compaction : relayer intact
                    # (statut réel) au lieu de 503 — miroir messages/chat.
                    if _is_compaction:
                        _pass = a_headers.get("retry-after") or a_headers.get("Retry-After")
                        _pass_headers = {"Retry-After": _pass} if _pass else None
                        return Response(
                            content=resp.content,
                            status_code=resp.status_code,
                            media_type="application/json",
                            headers=_pass_headers,
                        )
                    return _openai_error(
                        503,
                        _correlated_403_message(
                            (
                                (_check_datapolicy_guard(resp, account_alias) if resp.status_code == 403 else None)
                                or _auth_window_message(resp.status_code)
                            ),
                            req_id,
                        ),
                    )  # [Étape 2B — B1] DataPolicyError → URL opt-in + [Étape 2C — C1] corrélation free→paid
                if resp.status_code == 499:
                    return _openai_error(502, "Upstream disconnected (499). Retrying may help.")
                try:
                    err_data = resp.json()
                    err_msg = err_data.get("error", {}).get("message", resp.text[:200])
                except Exception:
                    err_msg = resp.text[:200]
                return Response(
                    content=_json_dumps_str({"error": {"message": err_msg}}),
                    status_code=resp.status_code,
                    media_type="application/json",
                )
            try:
                data = _resp_json_or_empty(resp)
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
            oai_resp = anthropic_to_openai_responses(data, original_model, anthro_body.get(_TOOL_NAME_MAP_KEY))
            _response_body = _json_dumps_str(oai_resp, ensure_ascii=False).encode()
            # [Phase 1 compaction] shape-compaction : jamais mise en cache.
            if cache_key and not _is_compaction:
                _response_cache.put(cache_key, _response_body, _cached_response_headers())
            return Response(content=_response_body, media_type="application/json")
        # Anthropic streaming → collect, then emit SSE
        # [PLAN_CORRECTION_FAUX_429 Lot C1] decision documentee : le refus free
        # reste en HTTP JSON veridique (via _free_refusal_response) et NON en
        # SSE api_error — simple, et le client stream:true gere l'erreur HTTP
        # avant le parse SSE (meme forme que le chemin non-stream). Le helper
        # partage _free_refusal_response garantit UNE logique veridique pour
        # les 3 chemins (non-stream, collect-stream, SSE natif via
        # _free_stream_refuse_bytes qui en est le miroir SSE).
        anthro_body["stream"] = False
        # Try free model first if available
        _geo_tunnel = getattr(request.state, "_geo_force_tunnel", False)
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
            elif _geo_tunnel:
                model_id = _actual_model
            elif _paused_sans_cle:
                # La jambe free n'a rien donne ET aucune cle payante n'est disponible :
                # 503 VERIDIQUE (jamais « un essai free aura lieu »).
                return _anthropic_error(503, "All API keys paused and no free model available.")
            elif _geo_tunnel:
                # Axe A: geo-restricted paid → must route through tunnel station
                async with _open_via_pool(
                    endpoint,
                    anthro_body,
                    a_headers,
                    is_stream=False,
                    forced_pool=getattr(request.state, "_geo_forced_pool", None),
                ) as resp:
                    a_headers = dict(resp.headers)
            else:
                resp, a_headers = await _do_request_with_retry(endpoint, anthro_body, a_headers, "anthropic")
        except FreeRefusal as e:
            return _free_refusal_response(e, "anthropic")
        except UpstreamError as e:
            return JSONResponse(status_code=e.status_code, content={"error": str(e)})
        account_alias = _alias_for_key(a_headers.get("x-api-key", ""))
        # [Phase 1 compaction] Sur shape-compaction, mémoriser l'erreur stream
        # pour l'event SSE reconnaissable (resp fermée après _log_and_save_error).
        _comp_err: tuple[int, str] | None = None
        if resp.status_code != 200:
            if _is_compaction:
                try:
                    _comp_err = (resp.status_code, resp.text[:500])
                except Exception:
                    _comp_err = (resp.status_code, "")
            await _log_and_save_error(
                req_id,
                model_id,
                original_model,
                start_time,
                resp.status_code,
                resp.text,
                protocol,
                True,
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

            async def err_stream():
                # [Phase 1 compaction] shape-compaction : erreur SSE reconnaissable
                # (statut + body upstream) au lieu du seul [DONE] aveugle.
                if _comp_err is not None:
                    _st, _bd = _comp_err
                    yield (
                        b"data: "
                        + _json_dumps_str(
                            {"error": {"message": f"HTTP {_st}: {_bd}", "type": "api_error"}},
                            ensure_ascii=False,
                        ).encode()
                        + b"\n\ndata: [DONE]\n\n"
                    )
                    return
                yield b"data: [DONE]\n\n"

            return StreamingResponse(
                err_stream(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
            )
        try:
            data = await _resp_json_hors_boucle(resp)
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
            True,
            thinking_type,
            effort,
            client_ip,
            account_alias,
            tool_names,
            tools_used=used if used else None,
            request_body=request_body,
            response_body=data,
        )
        oai_resp = anthropic_to_openai_responses(data, original_model, anthro_body.get(_TOOL_NAME_MAP_KEY))
        # [Lot L5 — A11/A21] Séquence conforme au lieu du seul terminal.
        sse_body = responses_stream_sse(
            responses_stream_events(
                oai_resp,
                original_model,
                tool_aliases=build_tool_alias_map(body.get("tools")),
                shell_kind=detect_shell_kind(body),
            )
        )
        return Response(
            content=sse_body,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
        )

    # ── OpenAI backend (double conversion) ──────────────────
    # Convert Anthropic → Chat Completions for the backend
    # [TROU 3 — A8] Map de restauration des noms d'outils, posée AVANT le `try` :
    # les branches d'erreur (`AllKeysPausedError` → jambe free) la lisent, et une
    # affectation seulement dans le `try` les ferait planter en UnboundLocalError.
    _out_tool_map = None
    try:
        if _web_nondet_injected.get():
            # [P4 correctesse] résultats DDG/fetch injectés après capture des
            # bytes bruts → clé sur le contenu courant (raw obsolète).
            oai_body = anthropic_to_openai(anthro_body, model_id)
        else:
            # [C1 perf] raw bytes du body client (dérivation déterministe vers
            # anthro_body) → clé de cache sans re-dumps
            oai_body = anthropic_to_openai(anthro_body, model_id, raw=body_bytes)
        # Convert to Responses API format if endpoint requires it (muse-spark)
        if "/responses" in endpoint:
            oai_body = _chat_to_responses_request(oai_body)
            # [Lot L15 — B5] La chaîne P6 → P2 → P5 abandonne `store`/`truncation`
            # en route (P2, convertisseur Anthropic, ne connaît pas ces clés
            # Responses). On les relaie depuis le corps **client** d'origine —
            # ici seulement, car c'est le seul endroit où l'on sait que la
            # destination est bien un endpoint Responses ; les envoyer à un
            # upstream Anthropic serait un 400 « unknown parameter ».
            _relay_responses_storage_fields(oai_body, body)
            # [Parité SDK] Même relais pour les autres champs Responses optionnels
            # (previous_response_id, prompt_cache_key, service_tier, instructions...)
            # + include encrypted_content si store:false. Relay-only : le proxy
            # ne fabrique jamais de chaînage (pas d'état conversation).
            _relay_responses_optional_fields(oai_body, body)
            _ensure_encrypted_content_include(oai_body)
        else:
            # [audit 2026-10-30] P6 → Chat loses Responses-only hints because
            # the intermediate Anthropic body cannot carry them. Relay the
            # Chat-valid ones from the original client body.
            for _k in ("prompt_cache_key", "service_tier", "user"):
                _v = body.get(_k) if isinstance(body, dict) else None
                if isinstance(_v, str) and _v and _k not in oai_body:
                    oai_body[_k] = _v
            _md = body.get("metadata") if isinstance(body, dict) else None
            if isinstance(_md, dict) and _md and "metadata" not in oai_body:
                oai_body["metadata"] = _md
        # [TROU 3 — A8] Map de restauration des noms d'outils construite à l'aller
        # par ``_chat_to_responses_request`` (noms >64 raccourcis, clé privée
        # ``_tool_name_map``). Elle est EXTRAITE ici, avant les deux jambes
        # (free et payante), pour que le retour — ``openai_chat_to_responses`` —
        # rende au client le nom qu'il a réellement envoyé. La jambe Anthropic de
        # P6 ne construit pas de map (l'amont accepte 200 caractères) : le
        # ``.get()`` y renvoie ``None`` (no-op).
        _out_tool_map = oai_body.pop(_TOOL_NAME_MAP_KEY, None)
    except Exception as e:
        _debug(f"[responses] ✗ conversion failed: {e}")
        _log(f"  CONVERSION ERROR: anthropic_to_openai failed: {type(e).__name__}: {e}")
        return _openai_error(400, f"Request conversion failed: {e}")
    try:
        headers = _get_auth_headers("openai")
    except AllKeysPausedError as e:
        # If a free model exists, try it before giving up
        if _has_free_leg(model_id):
            try:
                free_result = await _try_free_model_first(
                    oai_body,
                    {},
                    "openai",
                    model_id,
                    forced_pool=getattr(request.state, "_geo_forced_pool", None),
                    req_id=req_id,
                )
                if free_result is not None:
                    resp, _, _actual_model, _actual_ip = free_result
                    data = _resp_json_or_empty(resp)
                    # [2026-11-12] La jambe free injecte la grille officielle :
                    # on rend au client ses propres noms d'outils (et le repli
                    # shell ``exec_command`` pour Codex).
                    adapt_chat_completion(
                        data,
                        build_tool_alias_map(body.get("tools")),
                        shell_kind=detect_shell_kind(body),
                    )
                    usage = data.get("usage", {})
                    req_in = usage.get("prompt_tokens", 0)
                    req_out = usage.get("completion_tokens", 0)
                    cache = _extract_cache_tokens(usage)
                    _update_token_usage(_actual_model, req_in, req_out, cache, _extract_cache_creation_tokens(usage))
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
                    oai_resp = openai_chat_to_responses(data, original_model, _out_tool_map)
                    # [Lot L5 — D4] Ce site s'exécute **avant** le calcul de
                    # `is_stream` (fait plus bas) : sans garde, un client
                    # `stream:false` recevait du SSE — corps non parsable en JSON.
                    # On respecte donc le mode demandé, comme les autres chemins.
                    if oai_body.get("stream"):
                        return Response(
                            content=responses_stream_sse(
                                responses_stream_events(
                                    oai_resp,
                                    original_model,
                                    tool_aliases=build_tool_alias_map(body.get("tools")),
                                    shell_kind=detect_shell_kind(body),
                                )
                            ),
                            media_type="text/event-stream",
                            headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
                        )
                    return Response(
                        content=_json_dumps_str(oai_resp, ensure_ascii=False).encode(),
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
    is_stream = oai_body["stream"]

    if not is_stream:
        # Response cache (mirrors the anthropic/chat handlers)
        # [Phase 1 compaction] shape-compaction : jamais mise en cache.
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
            _debug(f"  [responses] response cache HIT ({len(cached_body)} bytes)")
            return Response(
                content=cached_body,
                headers={**cached_headers, "X-Cache": "HIT"},
                media_type="application/json",
            )
        # Try free model first if available
        _geo_tunnel = getattr(request.state, "_geo_force_tunnel", False)
        _r6_condensed_ok = False  # [Compaction] retry condensé réussi → skip put cache (jamais de cache des résumés)
        try:
            free_result = await _try_free_model_first(
                oai_body,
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
            return JSONResponse(status_code=e.status_code, content={"error": str(e)})
        # [Compaction voie unifiée] condense-and-retry réactif (responses) :
        # 400-overflow constaté, non-stream uniquement, APRÈS free/paid et
        # AVANT le relais d'erreur. Fail-open total : enabled=false →
        # passthrough ; condensé None → fall through ; retry re-overflow →
        # relais intact ; 1 tentative max. Forme selon l'endpoint : ``input``
        # (``/responses``) ou ``messages`` (chat), retry tunnel-aware.
        if resp.status_code == 400 and not is_stream and not _is_compaction:
            try:
                _r6_cfg = get_server_compaction()
            except Exception:
                _r6_cfg = {}
            try:
                _r6_on = bool(_r6_cfg.get("enabled", False)) if isinstance(_r6_cfg, dict) else False
            except Exception:
                _r6_on = False
            if _r6_on and not _is_compaction:
                try:
                    _r6_use_input = (
                        "/responses" in (endpoint or "")
                        and isinstance(oai_body, dict)
                        and isinstance(oai_body.get("input"), list)
                    )
                    if _r6_use_input:
                        _r6_hist = oai_body.get("input")
                        _r6_api = "responses"
                    else:
                        _r6_hist = oai_body.get("messages") if isinstance(oai_body, dict) else None
                        _r6_api = "chat"
                    _r6_condensed = None
                    if isinstance(_r6_hist, list) and _r6_hist:
                        try:
                            _r6_ovr = get_server_compaction("summarizer_model_override", None)
                        except Exception:
                            _r6_ovr = None
                        (_r6_model, _r6_ep, _r6_proto, _r6_papi, _r6_free, _r6_seed) = _compaction_summarizer_plan_full(
                            model_id, _r6_ovr, endpoint=endpoint, protocol="openai", api=None
                        )
                        try:
                            _r6_mk = get_server_compaction("summary_max_tokens", 2048)
                        except Exception:
                            _r6_mk = 2048
                        try:
                            _r6_mk = min(max(int(_r6_mk), 1), 32000)
                        except Exception:
                            _r6_mk = 2048
                        try:
                            _r6_keep = get_server_compaction("keep_recent_pairs", 4)
                        except Exception:
                            _r6_keep = 4
                        try:
                            _r6_keep = int(_r6_keep) if isinstance(_r6_keep, int) else 4
                        except Exception:
                            _r6_keep = 4
                        try:
                            _r6_to = get_server_compaction("timeout_s", 60)
                        except Exception:
                            _r6_to = 60
                        try:
                            _r6_to = int(_r6_to) if isinstance(_r6_to, int) else 60
                        except Exception:
                            _r6_to = 60
                        try:
                            _r6_markers = get_server_compaction("overflow_markers", None)
                        except Exception:
                            _r6_markers = None
                        try:
                            _r6_condensed = await _maybe_condense(
                                _r6_hist,
                                status_code=resp.status_code,
                                body_text=resp.text,
                                model_id=_r6_model,
                                endpoint=_r6_ep,
                                protocol=_r6_proto,
                                auth_headers_fn=lambda proto, _f=_r6_free, _e=_r6_ep: _compaction_summarizer_headers(
                                    _f, proto, _e
                                ),
                                do_request_fn=lambda ep, b, h, pr, _f=_r6_free, _s=_r6_seed: (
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
                                summary_max_tokens=_r6_mk,
                                keep_recent_pairs=_r6_keep,
                                keep_tokens=get_server_compaction("keep_tokens", None),
                                estimate_tokens_fn=_estimate_input_tokens,
                                timeout_s=_r6_to,
                                markers=_r6_markers,
                                api=_r6_api,
                                history_api="responses" if _r6_use_input else "chat",
                                full_history=not _r6_free,
                                max_attempts=get_server_compaction("max_attempts", 1),
                                keep_tail=get_server_compaction("keep_tail", True),
                                tools=oai_body.get("tools") if isinstance(oai_body, dict) else None,
                                instructions=(oai_body.get("instructions") if isinstance(oai_body, dict) else None),
                            )
                        except Exception:
                            _r6_condensed = None
                except Exception:
                    _r6_condensed = None
                if _r6_condensed:
                    try:
                        _r6_src = dict(oai_body) if isinstance(oai_body, dict) else {}
                        _r6_retry: dict | None
                        if _r6_use_input and isinstance(_r6_src.get("input"), list):
                            _r6_retry = _r6_src
                            _r6_retry["input"] = list(_r6_condensed)
                        elif not _r6_use_input and isinstance(_r6_src.get("messages"), list):
                            _r6_retry = _r6_src
                            _r6_retry["messages"] = list(_r6_condensed)
                        else:
                            _r6_retry = None
                        if isinstance(_r6_retry, dict):
                            _r6_retry["model"] = model_id
                            _r6_retry["stream"] = False
                            try:
                                _r6_tunnel = bool(getattr(request.state, "_geo_force_tunnel", False))
                            except Exception:
                                _r6_tunnel = False
                            if _r6_tunnel:
                                async with _open_via_pool(
                                    endpoint,
                                    _r6_retry,
                                    headers,
                                    is_stream=False,
                                    forced_pool=getattr(request.state, "_geo_forced_pool", None),
                                ) as _r6_r2:
                                    _r6_h2 = dict(_r6_r2.headers) if getattr(_r6_r2, "headers", None) else headers
                                    raise _CompactionTunnelDone(_r6_r2, _r6_h2)
                            else:
                                _r6_r2, _r6_h2 = await _do_request_with_retry(endpoint, _r6_retry, headers, "openai")
                    except _CompactionTunnelDone as _r6_td:
                        _r6_r2, _r6_h2 = _r6_td.resp, _r6_td.headers
                    except Exception:
                        _r6_condensed = None
                    else:
                        if _r6_r2.status_code == 200:
                            if not isinstance(_r6_retry, dict):
                                raise RuntimeError("retry body missing after 200")
                            oai_body = _r6_retry
                            headers = _r6_h2
                            resp = _r6_r2
                            account_alias = _alias_for_key(_key_from_headers(headers, "openai"))
                            _r6_condensed_ok = True
                            _log(
                                f"  [compaction] req_id={req_id} 400-overflow → condense-and-retry once "
                                f"(model={_r6_model!r})"
                            )
                        # Re-overflow ou non-200 : fall through vers le relais intact (pas de 2e tentative).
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
                # [Étape 2 — O2] jambe paid après (ou sans) free.
                paid_status=resp.status_code,
            )
            # Convert 429/401/403 → 503 to avoid Claude Code auth window
            if resp.status_code in (429, 401, 403):
                # [Phase 1 compaction] shape-compaction : relayer intact
                # (statut + body upstream) au lieu de 503 — miroir anthropic/chat.
                if _is_compaction:
                    try:
                        err_data = _json_loads(resp.content)
                        err_msg = err_data.get("error", {})
                        if isinstance(err_msg, dict):
                            err_msg = err_msg.get("message", resp.text[:200])
                    except Exception:
                        err_msg = resp.text[:200]
                    oai_err = _json_dumps_str(
                        {"error": {"message": f"HTTP {resp.status_code}: {err_msg}", "type": "api_error"}},
                        ensure_ascii=False,
                    )
                    _pass = resp.headers.get("retry-after") or resp.headers.get("Retry-After")
                    _pass_headers = {"Retry-After": _pass} if _pass else None
                    return Response(
                        content=oai_err,
                        status_code=resp.status_code,
                        media_type="application/json",
                        headers=_pass_headers,
                    )
                return _openai_error(
                    503,
                    _correlated_403_message(
                        (
                            (_check_datapolicy_guard(resp, account_alias) if resp.status_code == 403 else None)
                            or _auth_window_message(resp.status_code)
                        ),
                        req_id,
                    ),
                )  # [Étape 2B — B1] DataPolicyError → URL opt-in + [Étape 2C — C1] corrélation free→paid
            if resp.status_code == 499:
                return _openai_error(502, "Upstream disconnected (499). Retrying may help.")
            try:
                err_data = resp.json()
                err_msg = err_data.get("error", {}).get("message", resp.text[:200])
            except Exception:
                err_msg = resp.text[:200]
            return Response(
                content=_json_dumps_str({"error": {"message": err_msg}}),
                status_code=resp.status_code,
                media_type="application/json",
            )
        try:
            data = resp.json()
        except Exception:
            _debug(f"  ✗ non-JSON response from {endpoint}")
            _log(f"  UPSTREAM DECODE ERROR: non-JSON response from {endpoint}")
            return _openai_error(502, "Upstream returned non-JSON response")
        # V5.1 : unwrap enveloppe response.created si /responses renvoie SSE en JSON
        if "/responses" in endpoint:
            data = _unwrap_responses_envelope(data)
            if data.get("status") in ("queued", "in_progress"):
                _debug(f"  [unwrap] status={data.get('status')} (non-stream) → 503 retryable")
                return _openai_error(503, f"Upstream {data.get('status')}, retry")
        # Detect Responses API format (has "output" key) vs Chat Completions (has "choices" key)
        is_responses_format = "output" in data and "choices" not in data
        # [2026-11-12] Remap des noms officiels de la grille free (``bash``,
        # ``read``…) vers les outils réellement déclarés par le client, y
        # compris le repli shell pour Codex. Fait AVANT le log ``used_tools``
        # et la sérialisation, pour que les deux voient les noms client.
        adapt_chat_completion(
            data,
            build_tool_alias_map(body.get("tools")),
            shell_kind=detect_shell_kind(body),
        )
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
        _update_token_usage(model_id, req_in, req_out, cache, _extract_cache_creation_tokens(usage))
        if is_responses_format:
            used = [
                b["name"] for b in data.get("output", []) if isinstance(b, dict) and b.get("type") == "function_call"
            ]
        else:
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
        if is_responses_format:
            # Upstream already returned Responses API format — normalize and pass through
            oai_resp = data
            oai_resp["model"] = original_model
            if "id" not in oai_resp or not oai_resp["id"].startswith("resp_"):
                oai_resp["id"] = _fast_id("resp")
        else:
            # Chat Completions format — convert to Responses API
            oai_resp = openai_chat_to_responses(data, original_model, _out_tool_map)
        _response_body = _json_dumps_str(oai_resp, ensure_ascii=False).encode()
        # [Phase 1 compaction] shape-compaction : jamais mise en cache.
        # [Compaction] retry condensé réussi : jamais de put non plus.
        if cache_key and not _is_compaction and not _r6_condensed_ok:
            _response_cache.put(cache_key, _response_body, _cached_response_headers())
        return Response(content=_response_body, media_type="application/json")

    # ── Streaming (OpenAI backend) — collect stream, emit Responses SSE ──
    # Try free model first if available
    _geo_tunnel = getattr(request.state, "_geo_force_tunnel", False)
    _stream_paid_model = model_id
    try:
        free_result = await _try_free_model_first(
            oai_body,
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
            # Axe A: geo-restricted paid → must route through tunnel station.
            # _open_via_pool closes the response on exit, so the entire
            # streaming collection must happen inside this block.
            async with _open_via_pool(
                endpoint,
                oai_body,
                headers,
                is_stream=True,
                forced_pool=getattr(request.state, "_geo_forced_pool", None),
            ) as resp:
                headers = dict(resp.headers)
                account_alias = _alias_for_key(_key_from_headers(headers, "openai"))
                # [Phase 1 compaction] Sur shape-compaction, mémoriser l'erreur
                # stream pour l'event SSE reconnaissable (resp fermée après log).
                _geo_comp_err: tuple[int, str] | None = None
                if resp.status_code != 200:
                    if _is_compaction:
                        try:
                            _geo_comp_err = (resp.status_code, resp.text[:500])
                        except Exception:
                            _geo_comp_err = (resp.status_code, "")
                    await _log_and_save_error(
                        req_id,
                        model_id,
                        original_model,
                        start_time,
                        resp.status_code,
                        resp.text,
                        protocol,
                        True,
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

                    async def err_stream():
                        # [Phase 1 compaction] shape-compaction : erreur SSE
                        # reconnaissable au lieu du seul [DONE] aveugle.
                        if _geo_comp_err is not None:
                            _st, _bd = _geo_comp_err
                            yield (
                                b"data: "
                                + _json_dumps_str(
                                    {"error": {"message": f"HTTP {_st}: {_bd}", "type": "api_error"}},
                                    ensure_ascii=False,
                                ).encode()
                                + b"\n\ndata: [DONE]\n\n"
                            )
                            return
                        yield b"data: [DONE]\n\n"

                    return StreamingResponse(
                        err_stream(),
                        media_type="text/event-stream",
                        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
                    )
                collected_chunks = []
                collected_reasoning_chunks = []
                # [audit 2026-10-30] Responses-native upstream: relay the SSE
                # bytes as they arrive instead of collecting the whole answer.
                # Only when no free model substitution changed the protocol
                # (a Chat free leg must still be converted).
                if (
                    is_stream
                    and "/responses" in (endpoint or "")
                    and model_id == _stream_paid_model
                    and bool(get_server_compaction("native_passthrough", True))
                ):
                    _native_usage: dict = {}

                    async def _native_relay():
                        _buf = b""
                        try:
                            async for _chunk in resp.aiter_bytes():
                                yield _chunk
                                with contextlib.suppress(Exception):
                                    _buf += _chunk
                                    while b"\n" in _buf:
                                        _line, _buf = _buf.split(b"\n", 1)
                                        if not _line.startswith(b"data:"):
                                            continue
                                        _raw_evt = _line[5:].strip()
                                        if not _raw_evt:
                                            continue
                                        try:
                                            _evt = json.loads(_raw_evt)
                                        except Exception:  # noqa: S112
                                            continue
                                        if isinstance(_evt, dict) and _evt.get("type") == "response.completed":
                                            _u = (_evt.get("response") or {}).get("usage")
                                            if isinstance(_u, dict):
                                                _native_usage.update(_u)
                        finally:
                            with contextlib.suppress(Exception):
                                if _native_usage:
                                    _in = int(_native_usage.get("input_tokens") or 0)
                                    _out = int(_native_usage.get("output_tokens") or 0)
                                    _det = _native_usage.get("input_tokens_details")
                                    _cache = (
                                        int((_det or {}).get("cached_tokens") or 0) if isinstance(_det, dict) else 0
                                    )
                                    _update_token_usage(model_id, _in, _out, _cache)
                                    await _save_and_log_request(
                                        req_id,
                                        model_id,
                                        original_model,
                                        start_time,
                                        _in,
                                        _out,
                                        _cache,
                                        protocol,
                                        True,
                                        thinking_type,
                                        effort,
                                        client_ip,
                                        account_alias,
                                        tool_names,
                                        request_body=request_body,
                                        response_body={"usage": _native_usage},
                                    )

                    return StreamingResponse(
                        _native_relay(),
                        media_type="text/event-stream",
                        headers={
                            "Cache-Control": "no-cache",
                            "Connection": "keep-alive",
                            "X-Accel-Buffering": "no",
                        },
                    )

                # [fix tool_calls] Meme defaut latent que sur le chemin free : les
                # deltas de tool_calls et le vrai finish_reason etaient IGNORES
                # (seuls ``content``/``reasoning_content`` etaient collectes, et
                # le finish_reason de sortie etait code en dur a "stop"). Un tour
                # d'outil arrivait donc SANS outil et annonce « termine ».
                # Reconstitution par index (forme OpenAI : id/name au 1er delta,
                # arguments fragmentes sur les deltas suivants).
                collected_tool_calls: dict[int, dict] = {}
                _finish_reason = None
                final_usage = None
                # [P4] état SSE Responses-API PAR stream
                _resp_state = ResponsesSseState()
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        continue
                    try:
                        chunk = _json_loads(data_str)
                    except Exception:  # noqa: S112
                        continue
                    if chunk is None:
                        continue
                    chunk_usage = chunk.get("usage")
                    if isinstance(chunk_usage, dict):
                        final_usage = chunk_usage
                    choices = chunk.get("choices", [])
                    if not choices or not isinstance(choices, list):
                        # 可能是 Responses API format — try converting
                        converted = _responses_sse_to_chat_deltas(data_str, parsed=chunk, state=_resp_state)
                        if converted is None:
                            continue
                        chunk = converted
                        choices = chunk.get("choices", [])
                        if not choices:
                            continue
                    if choices and isinstance(choices, list) and len(choices) > 0:
                        _ch = choices[0] if isinstance(choices[0], dict) else {}
                        if _ch.get("finish_reason"):
                            _finish_reason = _ch["finish_reason"]
                        delta = _ch.get("delta", {})
                        if isinstance(delta, dict):
                            c = delta.get("content")
                            if isinstance(c, str) and c:
                                collected_chunks.append(c)
                            rc = delta.get("reasoning_content") or delta.get("reasoning")
                            if isinstance(rc, str) and rc:
                                collected_reasoning_chunks.append(rc)
                            for _tc in delta.get("tool_calls") or []:
                                if not isinstance(_tc, dict):
                                    continue
                                _ix = _tc.get("index")
                                _ix = _ix if isinstance(_ix, int) else len(collected_tool_calls)
                                _acc = collected_tool_calls.setdefault(
                                    _ix,
                                    {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                                )
                                if _tc.get("id"):
                                    _acc["id"] = _tc["id"]
                                _fn_raw = _tc.get("function")
                                _fn: dict = _fn_raw if isinstance(_fn_raw, dict) else {}
                                if _fn.get("name"):
                                    _acc["function"]["name"] += _fn["name"]
                                if _fn.get("arguments"):
                                    _acc["function"]["arguments"] += _fn["arguments"]
                full_content = "".join(collected_chunks) or ""
                full_reasoning = "".join(collected_reasoning_chunks) or ""
                _msg_out: dict = {
                    "content": full_content,
                    "role": "assistant",
                    "reasoning_content": full_reasoning,
                }
                if collected_tool_calls:
                    _tcs: list = [collected_tool_calls[k] for k in sorted(collected_tool_calls)]
                    for _n, _t in enumerate(_tcs):
                        if not _t.get("id"):
                            _t["id"] = _fast_id("call")
                        # un nom vide ferait rejeter l'outil cote client
                        if not _t["function"].get("name"):
                            _tcs[_n] = None
                    _tcs = [t for t in _tcs if t]
                    if _tcs:
                        _msg_out["tool_calls"] = _tcs
                chat_resp = {
                    "choices": [
                        {
                            "message": _msg_out,
                            # [fix tool_calls free] vrai finish_reason de l'amont,
                            # "tool_calls" compris — un "stop" code en dur faisait
                            # croire au client que le tour etait termine.
                            "finish_reason": _finish_reason or ("tool_calls" if _msg_out.get("tool_calls") else "stop"),
                        }
                    ],
                    "usage": final_usage or {"prompt_tokens": 0, "completion_tokens": 0},
                }
                oai_resp = openai_chat_to_responses(chat_resp, original_model, _out_tool_map)
                # [Lot L5 — A11/A21] Séquence conforme au lieu du seul terminal.
                sse_body = responses_stream_sse(
                    responses_stream_events(
                        oai_resp,
                        original_model,
                        tool_aliases=build_tool_alias_map(body.get("tools")),
                        shell_kind=detect_shell_kind(body),
                    )
                )
                return Response(
                    content=sse_body,
                    media_type="text/event-stream",
                    headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
                )
        else:
            resp, headers = await _do_request_with_retry(endpoint, oai_body, headers, "openai")
    except FreeRefusal as e:
        return _free_refusal_response(e, "openai")
    except UpstreamError as e:
        return JSONResponse(status_code=e.status_code, content={"error": str(e)})
    account_alias = _alias_for_key(_key_from_headers(headers, "openai"))
    # [Phase 1 compaction] Sur shape-compaction, mémoriser l'erreur stream
    # pour l'event SSE reconnaissable (resp fermée après _log_and_save_error).
    _oai_comp_err: tuple[int, str] | None = None
    if resp.status_code != 200:
        if _is_compaction:
            try:
                _oai_comp_err = (resp.status_code, resp.text[:500])
            except Exception:
                _oai_comp_err = (resp.status_code, "")
        await _log_and_save_error(
            req_id,
            model_id,
            original_model,
            start_time,
            resp.status_code,
            resp.text,
            protocol,
            True,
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

        async def err_stream():
            # [Phase 1 compaction] shape-compaction : erreur SSE reconnaissable
            # (statut + body upstream) au lieu du seul [DONE] aveugle.
            if _oai_comp_err is not None:
                _st, _bd = _oai_comp_err
                yield (
                    b"data: "
                    + _json_dumps_str(
                        {"error": {"message": f"HTTP {_st}: {_bd}", "type": "api_error"}},
                        ensure_ascii=False,
                    ).encode()
                    + b"\n\ndata: [DONE]\n\n"
                )
                return
            yield b"data: [DONE]\n\n"

        return StreamingResponse(
            err_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
        )

    # [audit 2026-10-30] Chat?Responses true streaming: emit Responses
    # events as Chat deltas arrive (text/reasoning live, tool calls at
    # completion). Invalid/empty streams terminate with response.failed
    # instead of a silent [DONE]. A wrapper without aiter_lines must still
    # produce the structured 500 (falsifiability).
    if not callable(getattr(resp, "aiter_lines", None)):
        return _openai_error(500, "Upstream stream has no SSE interface")
    from app.protocol.mapping import ResponsesStreamEmitter as _RSE  # type: ignore[attr-defined]

    async def _chat_stream_to_responses():
        _em = _RSE(original_model)
        _t0 = int(time.time())
        # [2026-11-12] Codex déclare ``exec_command`` mais le prompt officiel
        # amont fait appeler ``bash``/``read``/``glob`` : on remappe vers ses
        # vrais outils (repli shell pour read/glob/grep).
        _client_aliases = build_tool_alias_map(
            body.get("tools") if isinstance(body, dict) else None
        )
        _shell_kind = detect_shell_kind(body)

        def _ev(event: dict) -> bytes:
            return (f"data: {_json_dumps_str(event, ensure_ascii=False)}\n\n").encode()

        yield _ev(_em.created(_t0))
        yield _ev(_em.in_progress())
        _out: list = []
        _text: list[str] = []
        _text_id: str | None = None
        _text_idx: int | None = None
        _reasoning: list[str] = []
        _reason_id: str | None = None
        _reason_idx: int | None = None
        _reason_open = False
        _tools: dict[int, dict] = {}
        # [2026-11-14] Appels retirés (outil absent du client) : si le tour
        # devient vide, un message texte de repli est émis.
        _dropped_tool_names: list[tuple[str, str]] = []
        _finish = ""
        _usage: dict = {}
        _state = ResponsesSseState()
        _failed_msg = ""
        _completed_response: dict | None = None
        _done_items: list[dict] = []
        try:
            async for _line in resp.aiter_lines():
                if not _line.startswith("data:"):
                    continue
                _raw = _line[5:].strip()
                if not _raw or _raw == "[DONE]":
                    continue
                try:
                    _chunk = _json_loads(_raw)
                except Exception:  # noqa: S112
                    continue
                if not isinstance(_chunk, dict):
                    continue
                if isinstance(_chunk.get("error"), dict):
                    _failed_msg = str(_chunk["error"].get("message") or "upstream stream error")
                    break
                _etype = _chunk.get("type")
                if _etype == "response.completed" and isinstance(_chunk.get("response"), dict):
                    _completed_response = _chunk["response"]
                elif _etype == "response.output_item.done" and isinstance(_chunk.get("item"), dict):
                    _done_items.append(_chunk["item"])
                _u = _chunk.get("usage")
                if isinstance(_u, dict):
                    _usage = _u
                _choices = _chunk.get("choices")
                if not isinstance(_choices, list) or not _choices:
                    _conv = _responses_sse_to_chat_deltas(_raw, parsed=_chunk, state=_state)
                    if _conv is None:
                        continue
                    if isinstance(_conv.get("usage"), dict):
                        _usage = _conv["usage"]
                    if _conv.get("_finish_reason"):
                        _finish = str(_conv["_finish_reason"])
                    _chunk = _conv
                    _choices = _chunk.get("choices") or []
                if not _choices or not isinstance(_choices[0], dict):
                    continue
                _choice = _choices[0]
                if _choice.get("finish_reason"):
                    _finish = str(_choice["finish_reason"])
                _raw_delta = _choice.get("delta")
                _delta = _raw_delta if isinstance(_raw_delta, dict) else {}
                _rc = _delta.get("reasoning_content") or _delta.get("reasoning")
                if isinstance(_rc, str) and _rc and not _text_id:
                    if not _reason_open:
                        _reason_id = _fast_id("rs")
                        _reason_idx = len(_out)
                        yield _ev(
                            _em.output_item_added(
                                {
                                    "id": _reason_id,
                                    "type": "reasoning",
                                    "summary": [{"type": "summary_text", "text": ""}],
                                },
                                _reason_idx,
                            )
                        )
                        _reason_open = True
                    _reasoning.append(_rc)
                    if _reason_id is not None and _reason_idx is not None:
                        yield _ev(_em.reasoning_summary_delta(_rc, _reason_id, _reason_idx))
                _c = _delta.get("content")
                if isinstance(_c, str) and _c:
                    if _reason_open and _reason_id is not None and _reason_idx is not None:
                        _full_reason = "".join(_reasoning)
                        yield _ev(
                            _em.output_item_done(
                                {
                                    "id": _reason_id,
                                    "type": "reasoning",
                                    "summary": [{"type": "summary_text", "text": _full_reason}],
                                },
                                _reason_idx,
                            )
                        )
                        _out.append(
                            {
                                "id": _reason_id,
                                "type": "reasoning",
                                "summary": [{"type": "summary_text", "text": _full_reason}],
                            }
                        )
                        _reason_open = False
                    if not _text_id:
                        _text_id = _fast_id("msg")
                        _text_idx = len(_out)
                        yield _ev(
                            _em.output_item_added(
                                {
                                    "id": _text_id,
                                    "type": "message",
                                    "role": "assistant",
                                    "content": [{"type": "output_text", "text": "", "annotations": []}],
                                },
                                _text_idx,
                            )
                        )
                        yield _ev(_em.content_part_added(_text_id, _text_idx, 0))
                    _text.append(_c)
                    if _text_id is not None and _text_idx is not None:
                        yield _ev(_em.text_delta(_c, _text_id, _text_idx, 0))
                for _tc in _delta.get("tool_calls") or []:
                    if not isinstance(_tc, dict):
                        continue
                    _ix = _tc.get("index")
                    _ix = _ix if isinstance(_ix, int) else len(_tools)
                    _acc = _tools.setdefault(
                        _ix,
                        {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                    )
                    if _tc.get("id"):
                        _acc["id"] = _tc["id"]
                    _raw_fn = _tc.get("function")
                    _fn = _raw_fn if isinstance(_raw_fn, dict) else {}
                    if _fn.get("name"):
                        _acc["function"]["name"] += str(_fn["name"])
                    if _fn.get("arguments"):
                        _acc["function"]["arguments"] += str(_fn["arguments"])
            if _failed_msg:
                yield _ev(_em.failed(message=_failed_msg))
            else:
                if _reason_open and _reason_id is not None and _reason_idx is not None:
                    _full_reason = "".join(_reasoning)
                    _ritem = {
                        "id": _reason_id,
                        "type": "reasoning",
                        "summary": [{"type": "summary_text", "text": _full_reason}],
                    }
                    yield _ev(_em.output_item_done(_ritem, _reason_idx))
                    _out.append(_ritem)
                if _text_id is not None and _text_idx is not None:
                    _full_text = "".join(_text)
                    _mitem = {
                        "id": _text_id,
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": _full_text, "annotations": []}],
                    }
                    yield _ev(_em.text_done(_full_text, _text_id, _text_idx, 0))
                    yield _ev(_em.content_part_done(_text_id, _full_text, _text_idx, 0))
                    yield _ev(_em.output_item_done(_mitem, _text_idx))
                    _out.append(_mitem)
                for _ix in sorted(_tools):
                    _acc = _tools[_ix]
                    _fn = _acc.get("function") or {}
                    _name = restore_tool_name(_fn.get("name", ""), _out_tool_map)
                    if not _name:
                        continue
                    _call_id = _acc.get("id") or _fast_id("call")
                    _args = str(_fn.get("arguments") or "{}")
                    if not tool_call_supported(_name, _client_aliases):
                        # [2026-11-14] Le client ne déclare pas cet outil :
                        # « No such tool available » côté client.
                        _dropped_tool_names.append((_name, _args))
                        continue
                    _name, _args = adapt_tool_call(
                        _name, _args, _client_aliases, shell_kind=_shell_kind
                    )
                    _args = str(_args or "{}")
                    _oix = len(_out)
                    _item = {
                        "id": _call_id,
                        "type": "function_call",
                        "call_id": _call_id,
                        "name": _name,
                        "arguments": "",
                    }
                    yield _ev(_em.output_item_added(_item, _oix))
                    if _args:
                        yield _ev(_em.function_call_arguments_delta(_args, _call_id, _oix))
                    yield _ev(_em.function_call_arguments_done(_args, _call_id, _oix))
                    _full_item = {**_item, "arguments": _args}
                    yield _ev(_em.output_item_done(_full_item, _oix))
                    _out.append(_full_item)
                _drop_note = (
                    dropped_tool_call_text(*_dropped_tool_names[0])
                    if _dropped_tool_names and not _out and not _failed_msg
                    else ""
                )
                if _drop_note:
                    _note = _drop_note
                    _drop_id = _fast_id("msg")
                    _drop_idx = len(_out)
                    yield _ev(
                        _em.output_item_added(
                            {
                                "id": _drop_id,
                                "type": "message",
                                "role": "assistant",
                                "content": [
                                    {"type": "output_text", "text": "", "annotations": []}
                                ],
                            },
                            _drop_idx,
                        )
                    )
                    yield _ev(_em.content_part_added(_drop_id, _drop_idx, 0))
                    yield _ev(_em.text_delta(_note, _drop_id, _drop_idx, 0))
                    yield _ev(_em.text_done(_note, _drop_id, _drop_idx, 0))
                    yield _ev(_em.content_part_done(_drop_id, _note, _drop_idx, 0))
                    _drop_item = {
                        "id": _drop_id,
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {"type": "output_text", "text": _note, "annotations": []}
                        ],
                    }
                    yield _ev(_em.output_item_done(_drop_item, _drop_idx))
                    _out.append(_drop_item)
                if not _out and not _failed_msg:
                    _payload: dict | None = None
                    if isinstance(_completed_response, dict) and _responses_output_has_visible_content(
                        _completed_response
                    ):
                        # L'amont a tout porté dans ``response.completed`` sans
                        # jamais émettre de delta : on rejoue cet objet.
                        _payload = dict(_completed_response)
                    elif _done_items:
                        _candidate = {
                            "id": _em.response_id,
                            "object": "response",
                            "created_at": _t0,
                            "status": "completed",
                            "model": original_model,
                            "output": _done_items,
                        }
                        if isinstance(_usage, dict) and _usage:
                            _candidate["usage"] = {
                                "input_tokens": int(_usage.get("prompt_tokens") or 0),
                                "output_tokens": int(_usage.get("completion_tokens") or 0),
                                "total_tokens": int(_usage.get("total_tokens") or 0),
                                "input_tokens_details": _usage.get("prompt_tokens_details") or {},
                            }
                        if _responses_output_has_visible_content(_candidate):
                            _payload = _candidate
                    if _payload is None:
                        # Dernier filet : l'amont répond correctement en
                        # non-streaming alors que son SSE ne porte que le
                        # cycle de vie.
                        _payload = await _responses_nonstream_payload(
                            endpoint, oai_body, headers, original_model, _out_tool_map
                        )
                    if _payload is not None:
                        _payload["id"] = _em.response_id
                        _payload["object"] = "response"
                        _payload["model"] = original_model
                        _payload.setdefault("created_at", _t0)
                        _payload.setdefault("status", "completed")
                        for _event in responses_stream_events(
                            _payload,
                            original_model,
                            emitter=_em,
                            skip_lifecycle=True,
                            tool_aliases=_client_aliases,
                            shell_kind=_shell_kind,
                        ):
                            yield _ev(_event)
                        _raw_usage = _payload.get("usage")
                        _rusage = _raw_usage if isinstance(_raw_usage, dict) else {}
                        _det = _rusage.get("input_tokens_details")
                        _cached = int((_det or {}).get("cached_tokens") or 0) if isinstance(_det, dict) else 0
                        _in_t = int(_rusage.get("input_tokens") or 0)
                        _out_t = int(_rusage.get("output_tokens") or 0)
                        with contextlib.suppress(Exception):
                            _update_token_usage(model_id, _in_t, _out_t, _cached)
                            await _save_and_log_request(
                                req_id,
                                model_id,
                                original_model,
                                start_time,
                                _in_t,
                                _out_t,
                                _cached,
                                protocol,
                                True,
                                thinking_type,
                                effort,
                                client_ip,
                                account_alias,
                                tool_names,
                                request_body=request_body,
                                response_body={"usage": _rusage, "streamed": True, "recovered": True},
                            )
                    else:
                        yield _ev(_em.failed(message="upstream stream produced no output"))
                else:
                    _cached = _extract_cache_tokens(_usage) if _usage else 0
                    _in_t = int(_usage.get("prompt_tokens") or 0) if _usage else 0
                    _out_t = int(_usage.get("completion_tokens") or 0) if _usage else 0
                    _status = "incomplete" if _finish in ("length", "content_filter") else "completed"
                    _final = {
                        "id": _em.response_id,
                        "object": "response",
                        "created_at": _t0,
                        "status": _status,
                        "model": original_model,
                        "output": _out,
                        "usage": {
                            "input_tokens": _in_t,
                            "input_tokens_details": {"cached_tokens": _cached},
                            "output_tokens": _out_t,
                            "output_tokens_details": {"reasoning_tokens": 0},
                            "total_tokens": _in_t + _out_t,
                        },
                    }
                    if _status == "incomplete":
                        _final["incomplete_details"] = {
                            "reason": "content_filter" if _finish == "content_filter" else "max_output_tokens"
                        }
                        yield _ev(_em.incomplete(_final))
                    else:
                        yield _ev(_em.completed(_final))
                    with contextlib.suppress(Exception):
                        _update_token_usage(model_id, _in_t, _out_t, _cached)
                        await _save_and_log_request(
                            req_id,
                            model_id,
                            original_model,
                            start_time,
                            _in_t,
                            _out_t,
                            _cached,
                            protocol,
                            True,
                            thinking_type,
                            effort,
                            client_ip,
                            account_alias,
                            tool_names,
                            request_body=request_body,
                            response_body={"usage": _usage or {}, "streamed": True},
                        )
        except Exception as _stream_exc:
            with contextlib.suppress(Exception):
                yield _ev(_em.failed(message=f"stream error: {type(_stream_exc).__name__}"))
        yield b"data: [DONE]\n\n"

    return StreamingResponse(
        _chat_stream_to_responses(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )

    # Collect streaming response and convert to Responses API format
    collected_chunks = []
    collected_reasoning_chunks = []
    # [fix tool_calls free] Les deltas de tool_calls et le vrai finish_reason
    # etaient IGNORES ici : seuls ``content``/``reasoning_content`` etaient
    # collectes, et le finish_reason de sortie etait code en dur a "stop".
    # Un tour d'OUTIL servi par la jambe free — le cas nominal de
    # muse-spark via /v1/responses — arrivait donc au client SANS son outil et
    # annonce « termine » : le client n'executait rien et le tour etait perdu.
    # Reconstitution par index (forme OpenAI : id/name au 1er delta, arguments
    # fragmentes sur les deltas suivants).
    collected_tool_calls_ns: dict[int, dict] = {}
    _finish_reason = None
    final_usage = None
    # [P4] état SSE Responses-API PAR stream
    _resp_state = ResponsesSseState()
    async for line in resp.aiter_lines():
        if not line.startswith("data:"):
            continue
        data_str = line[5:].strip()
        if data_str == "[DONE]":
            continue
        try:
            chunk = _json_loads(data_str)
        except Exception:  # noqa: S112
            continue
        if chunk is None:
            continue
        # Collect usage from final chunk
        chunk_usage = chunk.get("usage")
        if isinstance(chunk_usage, dict):
            final_usage = chunk_usage
        # Collect text content from delta
        choices = chunk.get("choices", [])
        if not choices or not isinstance(choices, list):
            # 可能是 Responses API format — try converting
            converted = _responses_sse_to_chat_deltas(data_str, parsed=chunk, state=_resp_state)
            if converted is None:
                continue
            chunk = converted
            choices = chunk.get("choices", [])
            if not choices:
                continue
        if choices and isinstance(choices, list) and len(choices) > 0:
            _ch0 = choices[0] if isinstance(choices[0], dict) else {}
            if _ch0.get("finish_reason"):
                _finish_reason = _ch0["finish_reason"]
            delta = _ch0.get("delta", {})
            if isinstance(delta, dict):
                c = delta.get("content")
                if isinstance(c, str) and c:
                    collected_chunks.append(c)
                # Collect reasoning content
                rc = delta.get("reasoning_content") or delta.get("reasoning")
                if isinstance(rc, str) and rc:
                    collected_reasoning_chunks.append(rc)
                for _tc in delta.get("tool_calls") or []:
                    if not isinstance(_tc, dict):
                        continue
                    _ix = _tc.get("index")
                    _ix = _ix if isinstance(_ix, int) else len(collected_tool_calls_ns)
                    _acc = collected_tool_calls_ns.setdefault(
                        _ix,
                        {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                    )
                    if _tc.get("id"):
                        _acc["id"] = _tc["id"]
                    _fn_ns_raw = _tc.get("function")
                    _fn_ns: dict = _fn_ns_raw if isinstance(_fn_ns_raw, dict) else {}
                    if _fn_ns.get("name"):
                        _acc["function"]["name"] += _fn_ns["name"]
                    if _fn_ns.get("arguments"):
                        _acc["function"]["arguments"] += _fn_ns["arguments"]

    # Build final response
    full_content = "".join(collected_chunks)
    full_reasoning = "".join(collected_reasoning_chunks)
    if not full_content:
        full_content = ""  # Ensure non-None
    if not full_reasoning:
        full_reasoning = ""  # Ensure non-None

    _msg_out_ns: dict = {
        "content": full_content,
        "role": "assistant",
        "reasoning_content": full_reasoning,
    }
    if collected_tool_calls_ns:
        _tcs = []
        for _k in sorted(collected_tool_calls_ns):
            _t = collected_tool_calls_ns[_k]
            # un tool_call sans nom serait rejete par le client : on l'ecarte
            if not _t["function"].get("name"):
                continue
            if not _t.get("id"):
                _t["id"] = _fast_id("call")
            _tcs.append(_t)
        if _tcs:
            _msg_out_ns["tool_calls"] = _tcs
            # un tour d'outil doit etre annonce comme tel, pas « stop »
            if _finish_reason in (None, "", "stop"):
                _finish_reason = "tool_calls"

    # Create Chat Completions format response for conversion
    chat_resp = {
        "choices": [
            {
                "message": _msg_out_ns,
                "finish_reason": _finish_reason or "stop",
            }
        ],
        "usage": final_usage or {"prompt_tokens": 0, "completion_tokens": 0},
    }

    # Convert to Responses API format
    oai_resp = openai_chat_to_responses(chat_resp, original_model, _out_tool_map)
    # [Lot L5 — A11/A21] Séquence conforme (`response.created` → deltas →
    # `response.completed`) au lieu d'un unique bloc terminal : le client
    # n'affichait rien avant la fin de la génération.
    sse_body = responses_stream_sse(
        responses_stream_events(
            oai_resp,
            original_model,
            tool_aliases=build_tool_alias_map(body.get("tools")),
            shell_kind=detect_shell_kind(body),
        )
    )
    return Response(
        content=sse_body,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )
