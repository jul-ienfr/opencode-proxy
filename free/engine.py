"""[025 T024] Orchestration free : ``_try_free_model_first`` extrait d'opencode.py.

Corps déplacé verbatim ; globales de la façade liées via
``free._engine_runtime.get_runtime()`` (résolution tardive, patchs ``oc.*``
conservés). ``_open_free_stream`` et ``_free_wire_body`` sont ré-exportés
depuis leurs sous-modules pour l'ancien chemin ``free.engine.*``.
"""

from __future__ import annotations

# ruff: noqa: F821, F841  # noms de la façade injectés par le proxy runtime
from free._engine_runtime import get_runtime
from free.engine_stream import _open_free_stream as _open_free_stream
from free.engine_wire import _free_wire_body as _free_wire_body


async def _try_free_model_first(body, headers, protocol, model_id, forced_pool=None, req_id=None, is_compaction="auto"):
    rt = get_runtime()
    API_BASE_FREE = rt.API_BASE_FREE
    FreeQuotaExhausted = rt.FreeQuotaExhausted
    FreeRefusal = rt.FreeRefusal
    IP_ROTATION = rt.IP_ROTATION
    UpstreamError = rt.UpstreamError
    _CurlCffiResponse = rt._CurlCffiResponse
    _EmptyAfterToolDropError = rt._EmptyAfterToolDropError
    _FREE_POOL_MODES = rt._FREE_POOL_MODES
    _HAS_SYNTHETIC_REASONING_KEY = rt._HAS_SYNTHETIC_REASONING_KEY
    _TOOL_NAME_MAP_KEY = rt._TOOL_NAME_MAP_KEY
    _anthropic_to_responses_request = rt._anthropic_to_responses_request
    _body_conversation_key = rt._body_conversation_key
    _cfg_settings = rt._cfg_settings
    _chat_to_responses_request = rt._chat_to_responses_request
    _current_free_attempt = rt._current_free_attempt
    _current_free_attempted = rt._current_free_attempted
    _current_free_identity = rt._current_free_identity
    _debug = rt._debug
    _direct_fallback_allowed = rt._direct_fallback_allowed
    _do_free_direct_request = rt._do_free_direct_request
    _do_free_request_curl_cffi = rt._do_free_request_curl_cffi
    _fallback_ctx_push = rt._fallback_ctx_push
    _free_admission_refusal = rt._free_admission_refusal
    _free_affinity_key = rt._free_affinity_key
    _free_bucket_retry_after = rt._free_bucket_retry_after
    _free_candidate_chain = rt._free_candidate_chain
    _free_direct_egress_ip = rt._free_direct_egress_ip
    _free_exception_fallback_mode = rt._free_exception_fallback_mode
    _free_ip_pool = rt._free_ip_pool
    _free_min_retry_after = rt._free_min_retry_after
    _free_model_slot = rt._free_model_slot
    _free_parallel_should_hedge = rt._free_parallel_should_hedge
    _free_proxy_mode = rt._free_proxy_mode
    _free_responses_body_object = rt._free_responses_body_object
    _free_retry_delay_seconds = rt._free_retry_delay_seconds
    _free_stations_exhausted = rt._free_stations_exhausted
    _free_trial_dead_active = rt._free_trial_dead_active
    _get_cached_public_ip = rt._get_cached_public_ip
    _hedged_fetch = rt._hedged_fetch
    _ip_vault = rt._ip_vault
    _is_compaction_shape = rt._is_compaction_shape
    _is_model_slot_timeout = rt._is_model_slot_timeout
    _is_retriable_datapolicy = rt._is_retriable_datapolicy
    _json_dumps = rt._json_dumps
    _log = rt._log
    _log_fallback = rt._log_fallback
    _log_free_model_usage = rt._log_free_model_usage
    _mark_actual_free = rt._mark_actual_free
    _mark_free_stations_429 = rt._mark_free_stations_429
    _mark_requested_model = rt._mark_requested_model
    _official_cli_free_attempt = rt._official_cli_free_attempt
    _official_free_headers = rt._official_free_headers
    _per_ip_identity_enabled = rt._per_ip_identity_enabled
    _persist_free_400_wire = rt._persist_free_400_wire
    _pool_best_station = rt._pool_best_station
    _pool_best_station_excluding_many = rt._pool_best_station_excluding_many
    _pool_pick_candidates = rt._pool_pick_candidates
    _record_station_quality = rt._record_station_quality
    _redact = rt._redact
    _register_failover_exhausted_cb = rt._register_failover_exhausted_cb
    _resolve_effort = rt._resolve_effort
    _resolve_free_model = rt._resolve_free_model
    _responses_to_anthropic_response = rt._responses_to_anthropic_response
    _responses_to_chat_response = rt._responses_to_chat_response
    _sanitize_native_responses_request = rt._sanitize_native_responses_request
    _set_free_cooldown = rt._set_free_cooldown
    _summary_paid_bypass_enabled = rt._summary_paid_bypass_enabled
    _trial_dead_stations = rt._trial_dead_stations
    _truncate = rt._truncate
    _vpn_manager = rt._vpn_manager
    _wait_for_fresh_free = rt._wait_for_fresh_free
    anthropic_to_openai = rt.anthropic_to_openai
    asyncio = rt.asyncio
    effective_free_max_attempts = rt.effective_free_max_attempts
    ensure_min_tokens = rt.ensure_min_tokens
    get_server_compaction = rt.get_server_compaction
    openai_to_anthropic = rt.openai_to_anthropic
    time = rt.time
    """Try the free model equivalent before falling back to paid.

    If the model has a free equivalent in FREE_MODEL_MAP, attempt the request
    via the free endpoint first. On 429 (quota exhausted) or any other
    non-200, returns None to signal the caller should use the paid model
    instead, and sets a per-(model, IP) cooldown ([4]).

    [plan 19/08 §1] max_free_attempts free strikes per request, each on a
    DIFFERENT station: a 429 or dead tunnel consumes one attempt and the
    next lands on a fresh station (fresh IP = fresh quota). Only after the
    budget is spent does the request fall back to paid (or to the
    residential-IP direct fallback on tunnel failure, station-first mode).

    When VPN rotation is enabled, free requests go through a VPN tunnel.
    [0]/[42] restored: a 429 answers with a background IP rotation
    (single-flight) so the next free attempt lands on a fresh IP with a
    fresh cooldown key — exactly the path that unblocks the model.

    Every attempt is logged to free_model_usage table for quota analysis.

    Returns (response, headers, actual_model_name, free_ip) if free model succeeded,
    or None if fallback needed.

    ⚠️ Le créneau ``headers`` vaut **None** sur le chemin nominal (hedge) : la jambe free
    ne s'authentifie pas (cf. ``resp_headers`` initialisé à None et le commentaire
    « resp_headers stays None for hedge »). Il n'est renseigné que lorsque l'aide a
    elle-même basculé sur le payant. **Ne jamais écrire** ``resp, headers, ... =
    free_result`` : cela écraserait des en-têtes payants valides par ``None``, et toute
    lecture ultérieure en ``.get()`` levait ``AttributeError`` avalée par le
    ``except Exception`` du handler — soit un **HTTP 500** sur ``/v1/chat/completions``
    non-stream mesuré en réel le 14/09/2026 (A27). Les 14 sites de dépouillement
    utilisent donc ``_`` pour ce créneau.
    """
    try:
        _mark_requested_model(model_id)
    except Exception:
        pass
    # [audit 2026-10-30] summary_paid_bypass (opt-in): a detected client
    # compaction request skips the free leg entirely so strict_free cannot
    # refuse it; the caller falls back to paid as configured.
    try:
        if _summary_paid_bypass_enabled(body):
            _debug(f"  [compaction] summary_paid_bypass → paid leg for {model_id!r}")
            return None
    except Exception:
        pass

    # [Compaction summary-lean] Sur trafic compactage détecté uniquement :
    # sorties d'outils tronquées (l'amont free digère mal les résumés de
    # plusieurs Mo). Jamais sur tours normaux (risque sémantique).
    # is_compaction=True forcé par l'appelant, "auto" = détection locale.
    try:
        _lean_on = get_server_compaction("summary_lean", True)
    except Exception:
        _lean_on = True
    if _lean_on:
        try:
            _is_comp = bool(is_compaction) if isinstance(is_compaction, bool) else bool(_is_compaction_shape(body))
        except Exception:
            _is_comp = False
        if _is_comp:
            try:
                _mc = get_server_compaction("summary_lean_max_chars", 2000)
            except Exception:
                _mc = 2000
            try:
                from app.compaction.lean import lean_summary_body as _lean_fn

                body, _cut = _lean_fn(body, max_chars=_mc)
                if _cut:
                    _debug(f"  [compaction] summary-lean: {_cut} chars d'outputs d'outils tronqués")
            except Exception:
                pass
            # [Compaction official-cap] même gate : sortie plafonnée comme
            # l'officiel (min(outputLimit,4096)) — borne les générations
            # runaway qui font thrasher les clients en attente.
            try:
                from app.compaction.summarizer import cap_summary_max_tokens as _cap_fn
                from app.compaction.summarizer import should_clamp_summary as _should_cap_fn

                try:
                    _cc = get_server_compaction("summary_clamp_max_tokens", 32000)
                except Exception:
                    _cc = 4096
                if _should_cap_fn(body, _cc):
                    body, _capped = _cap_fn(body, _cc)
                    if _capped:
                        _debug("  [compaction] summary max_tokens clampé (cap officiel)")
            except Exception:
                pass

    free_model = _resolve_free_model(model_id)
    if not free_model:
        return None  # No free equivalent, proceed with paid
    try:
        _current_free_attempted.set(True)
    except Exception:
        pass

    # [strict_free 2026-10-24 no-block] Si TOUTE la chaîne (primaire +
    # candidats même endpoint) est trial-morte sur toutes les stations :
    # changer d'IP (rotations) et re-tenter au lieu de bloquer — une IP
    # neuve = un bucket neuf. Refus honnête avec le vrai Retry-After
    # seulement si rien n'a bougé (jambe paid interdite en strict_free,
    # l'amont dit non partout — attendre n'y changerait rien).
    try:
        _chain = _free_candidate_chain(model_id, free_model)
        _pool_ok = bool(
            _free_ip_pool is not None
            and getattr(_free_ip_pool, "enabled", False)
            and list(getattr(_free_ip_pool, "_stations", None) or [])
        )
        if _pool_ok and IP_ROTATION.get("strict_free", False) and _free_proxy_mode() in ("vpn", "socks5"):
            # Fail-open si la chaîne est vide : c'est un défaut de résolution,
            # pas une preuve d'épuisement. L'ancien `_all_dead = True` initial
            # fabriquait un 429 « toutes stations épuisées » sans aucun appel
            # upstream (big-pickle, 2026-10-29).
            if not _chain:
                _log(
                    f"  [free] req_id={req_id} chaîne de candidats VIDE pour {free_model!r} "
                    f"— tentative directe (fail-open, pas de 429 fabriqué)"
                )
            _all_dead = bool(_chain)
            for _cm in _chain:
                try:
                    if not _free_stations_exhausted(_cm):
                        _all_dead = False
                        break
                except Exception:
                    _all_dead = False
                    break
            if _all_dead:
                _log(
                    f"  [free] req_id={req_id} chaîne épuisée {free_model!r} "
                    f"(+{max(0, len(_chain) - 1)} candidats) — rotation + nouvelle tentative (pas de blocage)"
                )
                if await _wait_for_fresh_free(_chain):
                    _debug(f"  [free] req_id={req_id} clé fraîche apparue — on retente l'amont")
                    free_model = _resolve_free_model(model_id) or free_model
                else:
                    _ra = _free_min_retry_after(_chain)
                    _log(
                        f"  [free] req_id={req_id} toujours épuisé après attente — "
                        f"refus honnête, Retry-After={_ra or '?'}s"
                    )
                    try:
                        _fallback_ctx_push(req_id, free_model, 429)
                    except Exception:
                        pass
                    raise FreeQuotaExhausted(
                        _free_bucket_retry_after(free_model, _ra),
                        status=429,
                        body="FreeUsageLimitError: all free candidates trial-dead",
                    )
    except FreeQuotaExhausted:
        raise
    except Exception:
        pass

    free_endpoint = _cfg_settings._free_endpoint_for(free_model)
    if API_BASE_FREE != _cfg_settings.API_BASE_FREE:
        if "/responses" in free_endpoint:
            free_endpoint = (
                API_BASE_FREE.replace("/chat/completions", "/responses").replace(
                    "/v1/chat/completions", "/v1/responses"
                )
                if "/chat/completions" in API_BASE_FREE
                else free_endpoint
            )
        else:
            free_endpoint = API_BASE_FREE

    # [plan 19/08 §1] pre-flight: ANY station with a fresh (model, IP) key?
    # A hot key on the best station is not a dead end — each other station
    # carries a different IP = a fresh key. The legacy check (best station
    # hot → paid) leaked paid traffic whenever the fleet carried another
    # warm station; only a request whose EVERY station is hot/bad/down must
    # skip the free path. No pool (or VPN off) → legacy direct-mode attempt
    # (residential IP), no gating.
    #
    # [fix 20/08] Gate removed — the multi-attempt loop already handles
    # station exhaustion naturally (tries each station, falls back to paid
    # after budget). The pre-flight gate caused non-streaming to skip free
    # while streaming (no gate) worked fine.
    # if _free_ip_pool and _free_ip_pool.enabled and _free_stations_exhausted(free_model):
    #     _debug(f"  [free] skipping free model {free_model!r} (no station with a fresh key)")
    #     return None

    _debug(f"  [free] req_id={req_id} trying free model {free_model!r} instead of {model_id!r}")
    # [PLAN-corrections-429 G4] branche le hook pool→opencode avec le modèle
    # courant en closure (la pool appelle cb(station) sans connaître le modèle).
    try:
        _register_failover_exhausted_cb(lambda: free_model)
    except Exception:
        pass

    if _free_proxy_mode() == "direct":
        # Mode direct : aucune station ne porte la requête. Sortir sur l'IP
        # publique de la machine et ne jamais toucher au pool (sinon le 200
        # vient d'une IP VPN qui n'est pas celle du mode choisi).
        station = None
    else:
        try:
            station = (
                _pool_best_station(_free_ip_pool, forced_pool, model=free_model)
                if _free_ip_pool
                else None
            )
        except TypeError:
            station = _free_ip_pool._best_station() if _free_ip_pool else None

    # Get current public IP for logging (VPN or direct)
    free_ip = ""
    if _free_proxy_mode() == "direct":
        free_ip = await _free_direct_egress_ip()
    else:
        vpn = station or _vpn_manager
        if vpn and vpn.current_ip:
            free_ip = vpn.current_ip
        else:
            free_ip = await _get_cached_public_ip()

    # Ensure VPN is connected if rotation is enabled; on_request returns
    # the BEST station (may differ from the pre-flight pick — e.g. the
    # preferred one rotated while we were fetching the public IP).
    # [free_parallel hedge] skip pre-increment when hedge will race —
    # winner-only compta (loser not counted).
    _hedge_pre = False
    try:
        if (
            _free_proxy_mode() != "direct"
            and _free_ip_pool
            and _free_ip_pool.enabled
            and _free_parallel_should_hedge(body, forced_pool)
        ):
            _hedge_pre = True
            _debug("  [free] hedge pre-check true — skipping on_request")
    except Exception:
        _hedge_pre = False
    if _free_proxy_mode() != "direct" and _free_ip_pool and _free_ip_pool.enabled and not _hedge_pre:
        try:
            _, station = await _free_ip_pool.on_request(
                forced_pool, model=free_model, conversation_key=_free_affinity_key(body)
            )
        except TypeError:
            _, station = await _free_ip_pool.on_request()
        vpn = station or _vpn_manager
        if vpn and vpn.current_ip:
            free_ip = vpn.current_ip

    # [gate 2026-09-17 + copie exacte 2026-09-18] La jambe free parle en
    # client officiel anonyme (Bearer public + IDs ses_/msg_ par IP) —
    # jamais avec la clé payante du client. UNE installation par IP
    # (vault : UA versionnée + ses_/msg_/project isolés — cf. free.identities).
    # Le profil reste informatif (porteur TLS + UA officiel de la jambe geo).
    free_profile = _current_free_identity(station)
    try:
        _fi_snap = {}
        _vv0 = _ip_vault()
        if _vv0 is not None and _per_ip_identity_enabled() and free_ip:
            _fi_snap = _vv0.snapshot(free_ip)
    except Exception:
        _fi_snap = {}
    _current_free_attempt.set(
        {
            "ip": free_ip,
            "identity": free_profile.get("impersonate") or "",
            "wire_version": (_fi_snap or {}).get("version"),
            "wire_client": (_fi_snap or {}).get("client"),
            "station": station,
            "instance": _fi_snap,
        }
    )
    try:
        if _fi_snap:
            _debug(
                f"  [free-identity] ip={free_ip} wire={_fi_snap.get('version')}/{_fi_snap.get('client')} "
                f"carrier={free_profile.get('impersonate')} proj={str(_fi_snap.get('project'))[:12]}... "
                f"ses={str(_fi_snap.get('ses'))[:12]}..."
            )
    except Exception:
        pass
    # Session par conversation quand le corps porte un chaînage (parité request.ts),
    # scopée à l'IP d'egress (vault).
    free_headers = _official_free_headers(free_endpoint or "", _body_conversation_key(body), free_ip or None)
    free_api_key = "free (no auth)"
    free_workspace = "free (no auth)"

    _is_responses = "/responses" in free_endpoint
    if _is_responses:
        if "input" in body:
            free_body = dict(body)
            free_body["model"] = free_model
            # Sanitize-aller branche verbatim (client déjà en format Responses) :
            # helper commun tools[] + historique function_call + tool_choice
            # (P0-1/P0-2), map transportée par requête (clé privée
            # _tool_name_map), stripée avant envoi wire.
            free_body = _sanitize_native_responses_request(free_body)
        elif protocol == "anthropic":
            free_body = _anthropic_to_responses_request({**body, "model": free_model})
        else:
            free_body = _chat_to_responses_request({**body, "model": free_model})
    else:
        if protocol == "anthropic":
            # [Parité protocole — défaut mesuré, lot L1/P1] Le client parle
            # Anthropic mais l'endpoint free parle Chat. Sans conversion, le
            # corps partait verbatim : un endpoint Chat ne lit pas le `system`
            # top-level (system prompt PERDU) ni `tools[].input_schema`
            # (attendu : `tools[].function.parameters`) — et la réponse Chat
            # `choices` était rendue telle quelle à un client Anthropic.
            _conv_body = anthropic_to_openai({**body, "model": free_model}, free_model)
            free_body = {k: v for k, v in _conv_body.items() if k != _HAS_SYNTHETIC_REASONING_KEY}
        else:
            free_body = dict(body)
            free_body["model"] = free_model
    # [TROU 7 volet « effort »] Le champ d'effort ci-dessus a été posé pour le
    # modèle **payant** (ex. ``chat_completions`` → ``_resolve_effort(body,
    # model_id)``). La jambe free ne le recalculait jamais : dès que le plafond
    # du modèle free est plus bas que celui du payant (cas vivant
    # ``deepseek-v4-flash`` → ``deepseek-v4-flash-free``, ``max`` → ``high``),
    # l'amont free recevait un ``reasoning_effort`` hors plafond. Recalcul avec
    # le modèle free, **même source unique** ``config.effort_policy`` — aucune
    # table locale. Le corps de référence est celui reçu par la fonction (celui
    # sur lequel la décision payante a été prise) : on y réinjecte la valeur
    # payante déjà appliquée, de sorte que la décision free ne puisse que
    # **rabaisser** (jamais relever) le niveau réellement demandé. Aucun effort
    # n'est inventé : sans ``reasoning_effort`` d'entrée, on ne touche à rien.
    _paid_effort = body.get("reasoning_effort") if isinstance(body, dict) else None
    if _paid_effort is None:
        # Forme « effort » top-level, ou ``reasoning_effort`` posé seulement sur
        # la copie de travail : on lit le corps réellement construit.
        _paid_decision = _resolve_effort(body if isinstance(body, dict) else {}, model_id)
        if _paid_decision.wants and _paid_decision.level:
            # [correctif Muse 2026-12-11] Forme Responses native
            # (`reasoning.effort`) ou `thinking`/`effort` converti : la
            # décision payante est la référence même sans `reasoning_effort`
            # top-level. Sans cela, la jambe free ne la recalculait jamais.
            _paid_effort = _paid_decision.level
        else:
            _paid_effort = free_body.get("reasoning_effort") if isinstance(free_body, dict) else None
    if _paid_effort is not None:
        # La sonde ne porte QUE la decision payante : `_resolve_effort` donne la
        # priorite a `effort` / `output_config.effort` sur `reasoning_effort`, donc
        # recopier le corps laissait une forme plus prioritaire l'emporter et
        # pouvait RELEVER le niveau au-dessus de la decision payante.
        _free_effort_body = {"reasoning_effort": _paid_effort}
        _free_decision = _resolve_effort(_free_effort_body, free_model)
        if _free_decision.wants and _free_decision.level:
            free_body["reasoning_effort"] = _free_decision.level
            # [correctif Muse 2026-12-11] Corps Responses natif : l'effort vit
            # dans `reasoning.effort`, pas dans `reasoning_effort`. Sans ce
            # réalignement, un client Responses gardait son niveau d'origine
            # (ex. `max` sur Spark, plafond xhigh).
            _free_reasoning = free_body.get("reasoning")
            if isinstance(_free_reasoning, dict) and _free_reasoning.get("effort"):
                _adjusted = dict(_free_reasoning)
                _adjusted["effort"] = _free_decision.level
                free_body["reasoning"] = _adjusted
            if _free_decision.level != _paid_effort:
                _debug(
                    f"  [free] effort: {model_id} → {free_model} : "
                    f"reasoning_effort={_paid_effort} rabaissé à {_free_decision.level} "
                    f"(plafond du modèle free)"
                )
        # Plafond free à « désactivé » : le champ ne doit pas partir du tout.
        elif not _free_decision.wants:
            free_body.pop("reasoning_effort", None)
            _free_reasoning = free_body.get("reasoning")
            if isinstance(_free_reasoning, dict) and _free_reasoning.get("effort"):
                free_body.pop("reasoning", None)

    # [tool-names ≤64] strip de la clé privée AVANT tout envoi wire : la map
    # est conservée pour le restore-retour, jamais sérialisée à l'upstream.
    _tool_name_map = free_body.pop(_TOOL_NAME_MAP_KEY, None)
    free_body = ensure_min_tokens(free_body)
    _free_is_responses = _is_responses

    t0 = time.monotonic()

    # Determine routing based on proxy mode
    proxy_mode = "direct"
    if _vpn_manager:
        proxy_mode = _vpn_manager.proxy_mode

    # [fix 2026-10-24] défini hors branche : le handling partagé (429/5xx)
    # lit `_hedge_done` dans TOUS les modes — en direct sans hedge il
    # n'était jamais assigné → UnboundLocalError au lieu du repli payant.
    _hedge_done = False
    if proxy_mode in _FREE_POOL_MODES and _free_ip_pool and _free_ip_pool.enabled:
        # VPN/socks5 mode: use curl_cffi for TLS fingerprint evasion,
        # routed through the chosen station's tunnel or static SOCKS5
        # proxy for a fresh IP — station.socks5_url guarantees the
        # request egresses the same endpoint stamped in the contextvar.
        #
        # [plan 19/08 §1] multi-attempt loop: up to max_free_attempts free
        # strikes per request, each on a DIFFERENT station (cumulative
        # exclusion — never re-strike the same IP twice). A 429 or a dead
        # tunnel consumes one attempt and the loop continues on the next
        # station (fresh IP = fresh quota); only after the budget is spent
        # does the request fall back to paid (or to the residential-IP
        # direct fallback on tunnel failure — its bucket is long consumed,
        # so direct is reached only when every tunnel is down: paid
        # fallback is correct behaviour then).
        free_max = effective_free_max_attempts(forced_pool)
        station_first = _free_exception_fallback_mode() == "station-first"
        # [free_parallel hedge] N-wide race, first wins, winner-only compta, streaming OFF
        resp = resp_headers = None
        _cli_tried = False
        _hedge_cands = []
        try:
            if (
                _free_proxy_mode() != "direct"
                and not free_body.get("stream")
                and _free_ip_pool
                and _free_parallel_should_hedge(free_body, forced_pool)
            ):
                _hedge_cands = _pool_pick_candidates(
                    _free_ip_pool, forced_pool, model=free_model
                )
                # bound already in _hedged_fetch via hedge_max, but we check length
                if len(_hedge_cands) >= 2:
                    _debug(
                        f"  [free] hedge start N={len(_hedge_cands)} "
                        f"stagger={getattr(_free_ip_pool, '_free_parallel_hedge_delay_ms', '?')}ms"
                    )
                    try:
                        resp, winner = await _hedged_fetch(
                            _hedge_cands, free_body, free_headers, free_endpoint, forced_pool
                        )
                        # hedged_fetch already did note_hedge_winner + _current_free_attempt
                        # [PLAN-corrections-429 G1] filet 429 = TOUTES les stations
                        # hedged ont 429 → bad-mark chacune (le handling partagé
                        # ci-dessous reste idempotent sur la gagnante-filet).
                        if resp is not None and getattr(resp, "status_code", 500) == 429:
                            try:
                                _ra_all = (
                                    resp.headers.get("retry-after", "") if getattr(resp, "headers", None) else ""
                                ) or ""
                            except Exception:
                                _ra_all = ""
                            # [fix rotation-storm générique] corps threadé : pas de
                            # rotation sur une surcharge transitoire amont
                            # partagée par toutes les stations.
                            try:
                                _b_all = (getattr(resp, "text", "") or "")[:2000]
                            except Exception:
                                _b_all = ""
                            _mark_free_stations_429(
                                free_model, _ra_all, stations=list(_hedge_cands), forced_pool=forced_pool, body=_b_all
                            )
                        station = winner
                        if winner and getattr(winner, "current_ip", None):
                            free_ip = winner.current_ip
                        elif winner and getattr(winner, "pid", None):
                            free_ip = winner.pid
                        try:
                            if winner is not None and getattr(
                                _free_ip_pool, "socks5_mode", False
                            ):
                                _free_ip_pool.pin_socks5_conversation(
                                    _free_affinity_key(free_body), winner
                                )
                        except Exception:
                            pass
                        # set headers for outer shared handling (resp_headers stays None for hedge)
                        _hedge_done = True
                        _debug(
                            f"  [free] hedge winner station {getattr(winner, '_station', '?')} "
                            f"status={resp.status_code if resp else '?'}"
                        )
                    except Exception as he:
                        # [P0] Admission saturée : refus immédiat, pas de
                        # repli séquentiel qui re-brûlerait le budget.
                        if _is_model_slot_timeout(he):
                            raise _free_admission_refusal(he) from he
                        _debug(f"  [free] hedge failed, fallback sequential: {he}")
                        resp = None
                        _hedge_done = False
        except Exception as he:
            if _is_model_slot_timeout(he):
                raise _free_admission_refusal(he) from he
            _debug(f"  [free] hedge check failed: {he}")
        # if hedge succeeded (resp is HTTP response, even 429), skip sequential loop and go to shared handling
        # if hedge failed or not enabled, run sequential multi-attempt loop
        tried: set = set()
        _ledger_skipped: set = set()
        _preselected_skipped = False
        # [PLAN_CORRECTION_FAUX_429 Lot A3] cause terminale mémorisée : le bloc
        # resp-is-None ne doit JAMAIS inventer un 429 — il rejoue la dernière
        # cause réelle (dernier HTTP vu ou dernière erreur tunnel).
        _last_free_status: int | None = None
        _last_retry_after: str = ""
        _last_body: str = ""
        _last_tunnel_exc: Exception | None = None
        if not _hedge_done:
            if station is not None:
                tried.add(station)  # on_request pick = first strike (dual-clutch)
            _free_used = 0
        else:
            # hedge consumed 1 logical attempt; shared handling below will treat resp
            _free_used = 1
            tried = set(_hedge_cands)  # mark all hedged candidates as tried to avoid re-strike in fallback
        # [cross-provider] Quand toutes les stations Docker sont épuisées
        # (429/quota), la MÊME requête doit pouvoir essayer WARP/proxys avant
        # de rendre un 429 alors qu'un autre egress est sain.
        _cross_provider = False
        _free_budget = free_max
        while not _hedge_done and resp is None and _free_used < _free_budget:
            if _cross_provider and _free_ip_pool is not None:
                try:
                    _dead = _trial_dead_stations(free_model)
                except Exception:
                    _dead = set()
                _excl = (set(tried) if tried else set()) | _dead
                attempt = _free_ip_pool._socks5_next(
                    excluded=_excl, model=free_model
                )
                if attempt is None and _dead:
                    attempt = _free_ip_pool._socks5_next(
                        excluded=tried, model=free_model
                    )
            elif (
                _free_used == 0
                and station is not None
                and not _preselected_skipped
                and not _free_trial_dead_active(free_model, station)
            ):
                # [trial-dead] la clé (modèle, IP) de la station pré-choisie
                # est cliniquement morte : ne pas y brûler le 1er essai quand
                # d'autres egress vivent (repli ci-dessous sinon — jamais de
                # fail-closed inventé : au pire on retente comme avant).
                attempt = station
            elif _free_ip_pool and _free_proxy_mode() != "direct":
                if getattr(_free_ip_pool, "socks5_mode", False):
                    # [Axe 3.1] Static list — next round-robin proxy NOT in
                    # ``tried`` (never re-strike the same proxy twice). The
                    # two-pass walk admits an at-quota proxy on the second
                    # pass so a request still gets its free shot.
                    # [trial-dead] les proxies morts d'abord, repli legacy
                    # si rien d'autre (pas de stranding).
                    try:
                        _dead = _trial_dead_stations(free_model)
                    except Exception:
                        _dead = set()
                    _excl = (set(tried) if tried else set()) | _dead
                    attempt = _free_ip_pool._socks5_next(excluded=_excl)
                    if attempt is None and _dead:
                        attempt = _free_ip_pool._socks5_next(excluded=tried)
                else:
                    # [trial-dead] même discipline côté docker : les clés
                    # (modèle, IP) mortes sont sautées en premier, retentées
                    # en repli (early-recovery toujours possible).
                    try:
                        _dead = _trial_dead_stations(free_model)
                    except Exception:
                        _dead = set()
                    _excl = (set(tried) if tried else set()) | _dead
                    if _excl:
                        attempt = _pool_best_station_excluding_many(
                            _free_ip_pool,
                            _excl,
                            forced_pool,
                            model=free_model,
                        )
                        if attempt is None and _dead:
                            attempt = (
                                _pool_best_station_excluding_many(
                                    _free_ip_pool,
                                    tried,
                                    forced_pool,
                                    model=free_model,
                                )
                                if tried
                                else _pool_best_station(
                                    _free_ip_pool,
                                    forced_pool,
                                    model=free_model,
                                )
                            )
                    else:
                        attempt = _pool_best_station(
                            _free_ip_pool,
                            forced_pool,
                            model=free_model,
                        )
                if attempt is not None:
                    tried.add(attempt)
            else:
                attempt = None
            if attempt is None:
                if (
                    not _cross_provider
                    and _free_ip_pool is not None
                    and _free_proxy_mode() != "direct"
                    and not getattr(_free_ip_pool, "socks5_mode", False)
                ):
                    # Toutes les stations Docker sont épuisées : deux essais
                    # WARP/proxys dans la même requête, puis repli normal.
                    _cross_provider = True
                    _free_budget = _free_used + 2
                    continue
                break  # no station left → direct fallback below
            # [P0 2026-11-10] Garde ledger AU DISPATCH : une IP dont le bucket
            # journalier est déjà 429 n'est jamais re-strikée, même si la
            # sélection a couru entre-temps (rotation, hedge, course d'IP).
            if _free_ip_pool is not None and hasattr(_free_ip_pool, "model_bucket_usable"):
                try:
                    _dispatch_ok = bool(
                        _free_ip_pool.model_bucket_usable(free_model, attempt)
                    )
                except Exception:
                    _dispatch_ok = True
                if not _dispatch_ok:
                    _log(
                        f"  FREE ledger: station {getattr(attempt, '_station', '?')} "
                        f"bucket exhausted for {free_model!r} — dispatch skipped"
                    )
                    if attempt is station:
                        _preselected_skipped = True
                    if attempt in _ledger_skipped:
                        break
                    _ledger_skipped.add(attempt)
                    tried.add(attempt)
                    continue
            _free_used += 1
            _free_elapsed = int((time.monotonic() - t0) * 1000)
            try:
                async with _free_model_slot(free_model, attempt):
                    resp = await _do_free_request_curl_cffi(
                        free_body,
                        free_headers,
                        attempt.socks5_url,
                        station=attempt,
                        endpoint=free_endpoint,
                    )
                if attempt.current_ip:
                    free_ip = attempt.current_ip
                elif getattr(attempt, "pid", None):
                    # [Axe 3.1] Static proxy: no docker IP — log its id so
                    # usage rows distinguish the proxies.
                    free_ip = attempt.pid
                try:
                    _seq_inst = _ip_vault().snapshot(free_ip) if _per_ip_identity_enabled() else {}
                except Exception:
                    _seq_inst = {}
                _current_free_attempt.set(
                    {
                        "ip": free_ip,
                        "identity": _current_free_identity(attempt).get("impersonate") or "",
                        "station": attempt,
                        "instance": _seq_inst,
                    }
                )
                station = attempt  # cooldown key + on_quota_exhausted must target THIS IP
                if resp.status_code == 429 and _free_used < free_max:
                    # 429 = quota OU surcharge transitoire — le corps lu
                    # ci-dessous distingue (cf. is_free_quota_failure) : on ne
                    # rotate que pour un vrai quota.
                    _log_free_model_usage(
                        model_id,
                        free_model,
                        free_api_key,
                        free_workspace,
                        429,
                        0,
                        0,
                        _free_elapsed,
                        ip=free_ip,
                    )
                    try:
                        _body_429_seq = (getattr(resp, "text", "") or "")[:2000]
                    except Exception:
                        _body_429_seq = ""
                    _mark_free_stations_429(
                        free_model,
                        resp.headers.get("retry-after", "") or "",
                        stations=[attempt],
                        forced_pool=forced_pool,
                        body=_body_429_seq,
                    )
                    _log(
                        f"  FREE {free_model!r} RATE LIMITED (429) on station {attempt._station} → "
                        f"retry station fraîche (essai {_free_used + 1}/{free_max})"
                    )
                    # [PLAN_CORRECTION_FAUX_429 A3] mémorise la cause (vrai 429)
                    _last_free_status = 429
                    try:
                        _last_retry_after = resp.headers.get("retry-after", "") or ""
                    except Exception:
                        _last_retry_after = ""
                    try:
                        _last_body = (getattr(resp, "text", "") or "")[:2000]
                    except Exception:
                        _last_body = ""
                    _last_tunnel_exc = None
                    # [official-cli 2026-12-12] La requête reconstruite est
                    # refusée (429) sur des IP où le client officiel réel
                    # répond encore 200 : l'amont limite l'identité de la
                    # requête, pas l'IP d'egress. Essai unique via le client
                    # officiel (format/session réels) avant la rotation.
                    # Même limite que le fast path : le CLI ne transporte pas
                    # les outils, donc une requête agentique ne doit pas
                    # dégrader un 429 en réponse texte sans tool_calls.
                    if (
                        not _cli_tried
                        and protocol == "openai"
                        and not str(free_model).startswith("jev-")
                        and not (
                            free_body.get("tools")
                            if isinstance(free_body, dict)
                            else None
                        )
                    ):
                        _cli_tried = True
                        try:
                            _cli_result = await _official_cli_free_attempt(
                                free_body, free_model
                            )
                        except Exception:
                            _cli_result = None
                        if _cli_result is not None:
                            _cli_resp, _cli_ip = _cli_result
                            _log(
                                "  [official-cli] 429 contourné via le client officiel"
                            )
                            return (
                                _cli_resp,
                                None,
                                free_model,
                                (_cli_ip or free_ip),
                            )
                    # 429 sur la première station : ne pas brûler tout le
                    # budget sur les autres stations du même provider alors
                    # que WARP/proxys peuvent servir CE modèle. La boucle
                    # bascule sur _socks5_next au prochain tour.
                    if (
                        not _cross_provider
                        and _free_used >= 1
                        and _free_proxy_mode() != "direct"
                        and not getattr(_free_ip_pool, "socks5_mode", False)
                    ):
                        _cross_provider = True
                        _free_budget = _free_used + 2
                    resp = None
                    # [reliability P0] 429 sur plusieurs IP = limite modèle
                    # globale : arrêter d'essayer les stations restantes.
                    try:
                        if (
                            _free_ip_pool is not None
                            and hasattr(_free_ip_pool, "model_global_remaining")
                            and _free_ip_pool.model_global_remaining(free_model) > 0
                            and not _cross_provider
                        ):
                            break
                    except Exception:
                        pass
                    try:
                        _dly = _free_retry_delay_seconds(_free_used)
                        if _dly > 0:
                            await asyncio.sleep(_dly)
                    except Exception:
                        pass
                    continue
                # V4 100% : 403/400 DataPolicyError → retry station fraîche sans pause_key (body déjà corrigé)
                if _is_retriable_datapolicy(resp) and _free_used < free_max:
                    _debug(
                        f"  [datapolicy] {resp.status_code} DataPolicyError on station {attempt._station} → retry "
                        f"fraîche"
                    )
                    _log(
                        f"  FREE {free_model!r} DataPolicyError (403/400) on station {attempt._station} → retry "
                        f"station fraîche (essai "
                        f"{_free_used + 1}/{free_max})"
                    )
                    _log_free_model_usage(
                        model_id,
                        free_model,
                        free_api_key,
                        free_workspace,
                        resp.status_code,
                        0,
                        0,
                        _free_elapsed,
                        ip=free_ip,
                    )
                    resp = None
                    continue
                # [fix msg_6cfde942e100-106c] 37x 400 deepseek-v4-flash-free meme IP
                # 19:48-19:50 -> fallback payant silencieux 401 Insufficient balance.
                # Le 400 n'etait jamais classe retriable hors DataPolicyError, donc
                # le multi-station ne re-tentait pas et consommait un seul strike.
                # Instrumentation: body pour trier validation vs quota deguise.
                if resp.status_code == 400 and _free_used < free_max:
                    try:
                        _b400 = (getattr(resp, "text", "") or "")[:512]
                    except Exception:
                        _b400 = ""
                    _debug(
                        f"  [free-400] req_id={req_id} leg=free {free_model!r} 400 station {attempt._station} "
                        f"({_free_used}/{free_max}) body={_b400!r} -> retry "
                        f"fraiche"
                    )
                    _log_free_model_usage(
                        model_id, free_model, free_api_key, free_workspace, 400, 0, 0, _free_elapsed, ip=free_ip
                    )
                    # [PLAN_CORRECTION_FAUX_429 A3] mémorise la cause (400 réel)
                    _last_free_status = 400
                    try:
                        _last_retry_after = resp.headers.get("retry-after", "") or ""
                    except Exception:
                        _last_retry_after = ""
                    _last_body = _b400
                    _last_tunnel_exc = None
                    resp = None
                    try:
                        _dly = _free_retry_delay_seconds(_free_used)
                        if _dly > 0:
                            await asyncio.sleep(_dly)
                    except Exception:
                        pass
                    continue
                # [PLAN_CORRECTION_FAUX_429 Lot B1] 5xx transitoire (502/503/504…)
                # → retry station fraîche tant que le budget dure (miroir du
                # comportement streaming 9920-9944). Un 503 de tunnel qui flap
                # ne doit pas tuer la requête au premier essai.
                try:
                    _code5 = int(getattr(resp, "status_code", 0) or 0)
                except Exception:
                    _code5 = 0
                if 500 <= _code5 <= 599 and _free_used < free_max:
                    try:
                        _b5 = (getattr(resp, "text", "") or "")[:512]
                    except Exception:
                        _b5 = ""
                    _log_free_model_usage(
                        model_id, free_model, free_api_key, free_workspace, _code5, 0, 0, _free_elapsed, ip=free_ip
                    )
                    _log(
                        f"  FREE {free_model!r} upstream {_code5} on station {attempt._station} → "
                        f"retry station fraîche (essai {_free_used + 1}/{free_max})"
                    )
                    _debug(
                        f"  [free-5xx] req_id={req_id} leg=free {free_model!r} {_code5} station {attempt._station} "
                        f"({_free_used}/{free_max}) body={_b5!r} -> retry "
                        f"fraiche"
                    )
                    _last_free_status = _code5
                    try:
                        _last_retry_after = resp.headers.get("retry-after", "") or ""
                    except Exception:
                        _last_retry_after = ""
                    _last_body = _b5
                    _last_tunnel_exc = None
                    resp = None
                    try:
                        _dly = _free_retry_delay_seconds(_free_used)
                        if _dly > 0:
                            await asyncio.sleep(_dly)
                    except Exception:
                        pass
                    continue
                break  # 200, final-429 or other status → shared handling below
            except _EmptyAfterToolDropError:
                # [Cas l2/c8] Contribution amont valide mais tour vide après
                # retrait : ce n'est pas un tunnel mort. Ne pas bad-mark la
                # station ni épuiser le budget d'essais sur les autres IP —
                # échouer explicitement (502) au client.
                raise
            except Exception as e:
                # [P0 2026-11-10] Admission fail-closed : ne jamais la traiter
                # comme un tunnel mort (elle n'a envoyé AUCUNE requête).
                if _is_model_slot_timeout(e):
                    _log(
                        f"  FREE admission saturated model={free_model!r} "
                        f"station {getattr(attempt, '_station', '?')} — refus 503 "
                        f"(retry-after {getattr(e, 'retry_after_s', 2)}s)"
                    )
                    raise _free_admission_refusal(e) from e
                _debug(f"  [free] curl_cffi error (station {attempt._station}): {e}")
                # [PLAN_CORRECTION_FAUX_429 A3] mémorise l'erreur tunnel (cause terminale)
                _last_tunnel_exc = e
                # [proxy_mode] in vpn/socks5 mode a dead tunnel NEVER falls
                # back to the residential-IP direct path — retry another
                # station while the budget lasts, then return None (paid) or
                # FreeQuotaExhausted (strict_free) via the resp-is-None block
                # below. free_exception_fallback only applies in direct mode.
                if (station_first or proxy_mode in _FREE_POOL_MODES) and _free_used < free_max:
                    # [plan 19/08 §2] station-first: a dead tunnel retries
                    # another station BEFORE the residential-IP direct
                    # fallback (whose bucket is long exhausted).
                    _log(
                        f"  FREE via station {attempt._station} tunnel FAILED ({e}) → "
                        f"retry station fraîche (essai {_free_used + 1}/{free_max})"
                    )
                    try:
                        _dly = _free_retry_delay_seconds(_free_used)
                        if _dly > 0:
                            await asyncio.sleep(_dly)
                    except Exception:
                        pass
                    continue
                # station-first budget spent, or direct mode → legacy fallback
                # (reachable in direct proxy_mode only)
                if proxy_mode in _FREE_POOL_MODES:
                    _log(
                        f"  FREE via station {attempt._station} tunnel FAILED ({e}) — attempts exhausted, no direct "
                        f"fallback (proxy_mode={proxy_mode}) → "
                        f"paid"
                    )
                else:
                    _log(
                        f"  FREE via station {attempt._station} tunnel FAILED ({e}) → direct fallback (residential IP)"
                    )
                resp = None
                break
        if resp is None:
            # [proxy_mode] vpn/socks5 never falls back to direct here — this
            # block is also reached after the 400/datapolicy retry budget is
            # exhausted, not only on dead tunnels: paid (or strict_free refus).
            if proxy_mode in _FREE_POOL_MODES:
                _log(f"  FREE attempts exhausted — no direct fallback (proxy_mode={proxy_mode}) → paid fallback")
                # [GUI strict_free] tunnels épuisés + strict/refuser → refus
                # local, ZÉRO jambe paid (même avec clés payantes valides).
                # [PLAN_CORRECTION_FAUX_429 Lot A3] refus VÉRIDIQUE : rejoue la
                # dernière cause réelle — jamais de « quota » sans 429 vu.
                if IP_ROTATION.get("strict_free", False):
                    if _last_free_status == 429:
                        raise FreeQuotaExhausted(
                            _free_bucket_retry_after(free_model, _last_retry_after),
                            status=429,
                            body=_last_body,
                        )
                    if _last_free_status is not None:
                        raise FreeRefusal(
                            status=_last_free_status,
                            body=_last_body,
                            retry_after=_last_retry_after,
                        )
                    _tun_msg = (
                        f"no usable VPN station/tunnel: {_last_tunnel_exc}"
                        if _last_tunnel_exc is not None
                        else "no usable VPN station/tunnel"
                    )
                    # [docker-autostart 2026-10-07] daemon down connu →
                    # message actionnable au lieu du curl brut.
                    try:
                        from vpn.manager import docker_daemon_status as _dd_status

                        if _dd_status().get("reachable") is False:
                            _tun_msg = (
                                "Docker daemon unreachable (Docker Desktop arrêté ?) — "
                                "relance automatique en cours, réessayez dans ~1 min"
                            )
                    except Exception:
                        pass
                    try:
                        _fallback_ctx_push(req_id, free_model, 503)
                    except Exception:
                        pass
                    raise FreeRefusal(status=503, body=_tun_msg, retry_after="")
                return None
            # [PC-16] fail-closed optionnel : jamais de sortie hors tunnel.
            if not _direct_fallback_allowed():
                _log("  [POLICY] direct fallback refusé (enforce_vpn_only) → paid fallback")
                return None
            _log("  FREE via VPN tunnels FAILED → direct fallback (residential IP)")
            try:
                # [gate body 2026-09-18] envoi free-only : grille tools +
                # stream forcé + collecte (le sender partagé paid doit rester
                # non-stream — jamais de stream ici).
                resp, resp_headers = await _do_free_direct_request(free_endpoint, free_body, free_headers)
            except UpstreamError:
                _log_free_model_usage(model_id, free_model, free_api_key, free_workspace, 502, ip=free_ip)
                return None
    else:
        try:
            resp, resp_headers = await _do_free_direct_request(free_endpoint, free_body, free_headers)
        except UpstreamError:
            _log_free_model_usage(model_id, free_model, free_api_key, free_workspace, 502, ip=free_ip)
            return None

    elapsed_ms = int((time.monotonic() - t0) * 1000)

    if _free_is_responses and resp.status_code == 200:
        try:
            _ctype = resp.headers.get("content-type", "")
            if _ctype.startswith("application/json"):
                rdata = resp.json()
            elif "text/event-stream" in _ctype or not _ctype:
                # [TROU 6 - D2] Flux SSE : le corps n'est pas du JSON. Sans ce
                # chemin, une reponse 200 du free etait classee « vide » et
                # remplacee par un repli payant (503 si les cles sont en pause).
                rdata = await _free_responses_body_object(resp)
            else:
                rdata = {}
            _debug(f"  [free] raw response keys: {list(rdata.keys()) if isinstance(rdata, dict) else 'not dict'}")
            # Guard empty response (131x observed -> 0 tokens success should be treated as failure)
            if not isinstance(rdata, dict) or not rdata:
                _debug("  [free] empty JSON response — treating as failure, fallback to paid")
                _log_free_model_usage(model_id, free_model, free_api_key, free_workspace, 502, ip=free_ip)
                return None
            if isinstance(rdata, dict) and "output" in rdata:
                _debug(f"  [free] output items: {len(rdata.get('output', []))} items")
                for i, item in enumerate(rdata.get("output", [])[:3]):
                    if isinstance(item, dict):
                        itype = item.get("type", "?")
                        ikeys = list(item.keys())
                        # log reasoning summary lengths for debug (the user issue: incomplete thinking)
                        if itype == "reasoning":
                            summ = item.get("summary", [])
                            if isinstance(summ, list):
                                total_len = sum(len(s.get("text", "")) for s in summ if isinstance(s, dict))
                                _debug(
                                    f"  [free] item {i}: type={itype}, keys={ikeys} summary_len={total_len} "
                                    f"summary_parts={len(summ)} "
                                    f"encrypted={bool(item.get('encrypted_content'))}"
                                )
                            else:
                                _debug(
                                    f"  [free] item {i}: type={itype}, keys={ikeys} summary_nolist "
                                    f"encrypted={bool(item.get('encrypted_content'))}"
                                )
                        else:
                            _debug(f"  [free] item {i}: type={itype}, keys={ikeys}")
                        if itype == "message":
                            # also log text length
                            txt_len = 0
                            for blk in item.get("content", []) or []:
                                if isinstance(blk, dict) and blk.get("type") == "output_text":
                                    txt_len += len(blk.get("text", ""))
                            if txt_len:
                                _debug(f"  [free] item {i} message text_len={txt_len}")
                if not rdata.get("output"):
                    _debug("  [free] empty output array — treating as failure, fallback to paid")
                    _log_free_model_usage(model_id, free_model, free_api_key, free_workspace, 502, ip=free_ip)
                    return None
            if protocol == "anthropic":
                cdata = _responses_to_anthropic_response(rdata, free_model, _tool_name_map)
                usage = cdata.get("usage", {})
                tokens_in = usage.get("input_tokens", 0)
                tokens_out = usage.get("output_tokens", 0)
            else:
                cdata = _responses_to_chat_response(rdata, free_model, _tool_name_map)
                usage = cdata.get("usage", {})
                tokens_in = usage.get("prompt_tokens", 0)
                tokens_out = usage.get("completion_tokens", 0)
            _log_free_model_usage(
                model_id,
                free_model,
                free_api_key,
                free_workspace,
                resp.status_code,
                tokens_in,
                tokens_out,
                elapsed_ms,
                ip=free_ip,
            )
            _debug(f"  [free] {free_model!r} succeeded ({tokens_in}+{tokens_out} tokens) via /responses")
            wrapped = _CurlCffiResponse.__new__(_CurlCffiResponse)
            wrapped._resp = resp._resp if hasattr(resp, "_resp") else resp
            wrapped.status_code = 200
            wrapped.headers = dict(resp.headers)
            wrapped._converted = cdata
            orig_json = wrapped._resp.json if hasattr(wrapped._resp, "json") else (lambda: cdata)
            wrapped.json = lambda: cdata
            # [C3 perf] un seul dump : content (bytes) puis text = decode()
            _c3_bytes = _json_dumps(cdata)
            wrapped.content = _c3_bytes
            wrapped.text = _c3_bytes.decode()
            _mark_actual_free(free_model, response=wrapped, transport_response=resp)
            return wrapped, resp_headers, free_model, free_ip
        except Exception as e:
            _debug(f"  [free] /responses conversion failed: {e}")

    if not _free_is_responses and protocol == "anthropic" and resp.status_code == 200:
        # [Parité protocole — défaut mesuré, lot L1/P1] Symétrique de la
        # conversion d'aller : l'endpoint free parle Chat, le client parle
        # Anthropic. Sans ce bloc, la réponse Chat (`choices`) était rendue
        # verbatim au client Anthropic sous un HTTP 200 — ni `content`, ni
        # `stop_reason`, ni `usage.input_tokens`.
        try:
            rdata = resp.json()
            cdata = openai_to_anthropic(rdata, free_model, _tool_name_map)
            wrapped = _CurlCffiResponse.__new__(_CurlCffiResponse)
            wrapped._resp = resp._resp if hasattr(resp, "_resp") else resp
            wrapped.status_code = 200
            wrapped.headers = dict(resp.headers)
            wrapped._converted = cdata
            wrapped.json = lambda: cdata
            # [C3 perf] un seul dump : content (bytes) puis text = decode()
            _c3_bytes = _json_dumps(cdata)
            wrapped.content = _c3_bytes
            wrapped.text = _c3_bytes.decode()
            _mark_actual_free(free_model, response=wrapped, transport_response=resp)
            return wrapped, resp_headers, free_model, free_ip
        except Exception as e:
            _debug(f"  [free] chat→anthropic conversion failed: {e}")

    tokens_in = tokens_out = 0
    if resp.status_code == 200:
        try:
            data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
            usage = data.get("usage", {})
            tokens_in = usage.get("prompt_tokens", 0) or usage.get("input_tokens", 0)
            tokens_out = usage.get("completion_tokens", 0) or usage.get("output_tokens", 0)
        except Exception:
            pass

    _log_free_model_usage(
        model_id,
        free_model,
        free_api_key,
        free_workspace,
        resp.status_code,
        tokens_in,
        tokens_out,
        elapsed_ms,
        ip=free_ip,
    )

    # [plan v10 §3.6.1 Lot 3] mesure latence-adaptive par (station, ip) —
    # succès ET échec ; décision soft/hard + garde-fous (anti-flap, paused,
    # global_degraded) appliqués par le moteur/superviseur, fail-soft total.
    try:
        import shared_state as _ss_lat

        _eng = getattr(_ss_lat, "latency_engine", None)
        if _eng is None:
            from latency_rotation import get_engine as _get_eng

            _eng = _get_eng()
            _ss_lat.latency_engine = _eng
        if isinstance(station, object) and getattr(station, "_station", None) is not None:
            _sid = int(station._station)
            _dec = _eng.record_request(_sid, str(free_ip or "direct"), float(elapsed_ms), free_model, resp.status_code)
            _record_station_quality(
                station,
                str(free_ip or "direct"),
                float(elapsed_ms),
                resp.status_code,
                latency=False,
                model=free_model,
            )
            # [v10 §12.1.3] alerte proactive SSE : une lente avant le seuil
            if _dec.get("action") == "warn":
                try:
                    from dashboard.events import get_event_manager as _gem

                    _gem().publish(
                        "vpn_event",
                        {
                            "reason": "slow_ip_warn",
                            "station": _sid,
                            "ip": str(free_ip or ""),
                            "ewma_ms": _dec.get("ewma"),
                            "consecutive_slow": 1,
                        },
                    )
                except Exception:
                    pass
            if _dec.get("action") in ("soft", "hard"):
                for _sup in getattr(_ss_lat, "station_supervisors", None) or []:
                    if _sup.station == _sid:
                        await _sup.react_to_decision(_dec, station_obj=station)
                        break
    except Exception as _e_lat:
        _debug(f"  [free] latency engine skip: {_e_lat}")

    if resp.status_code == 200:
        _debug(f"  [free] {free_model!r} succeeded ({tokens_in}+{tokens_out} tokens)")
        _log(f"  FREE {free_model!r} OK ({tokens_in}+{tokens_out} tokens, saved paid quota)")
        _mark_actual_free(free_model, response=resp)
        return resp, resp_headers, free_model, free_ip

    # 429 = vrai quota OU surcharge transitoire amont (cf. is_free_quota_failure) →
    # cooldown (+ rotation seulement si quota) puis repli silencieux sur le payant.
    if resp.status_code == 429:
        # Read and log the 429 response body for quota analysis
        try:
            body_429 = resp.text[:500] if hasattr(resp, "text") else ""
        except Exception:
            body_429 = ""
        # Extract retry-after header (seconds until quota resets)
        retry_after = resp.headers.get("retry-after", "")
        # Also log response headers (may contain X-RateLimit-*)
        headers_429 = {
            k: v
            for k, v in resp.headers.items()
            if k.lower()
            in (
                "retry-after",
                "x-ratelimit-limit",
                "x-ratelimit-remaining",
                "x-ratelimit-reset",
                "content-type",
            )
        }
        _debug(f"  [free] {free_model!r} 429 body={_redact(body_429)!r} headers={headers_429}")
        _log(f"  FREE {free_model!r} RATE LIMITED (429) retry-after={retry_after}s → falling back to paid {model_id!r}")

        # [PLAN-corrections-429 G1/G3/G5] Action immédiate sur LA station
        # concernée (helper unifié : cooldown et/ou rotation selon
        # on_429_action). Idempotent avec la boucle multi-attempt.
        # Sauf sortie de hedge : le câblage G1 a DÉJÀ bad-marké les N
        # stations hedged — re-marquer ici re-rotaterait la gagnante-filet
        # (le cooldown est idempotent, la rotation ne l'est pas).
        if not _hedge_done:
            # [fix rotation-storm] ``body_429`` distingue un vrai quota
            # (rotation utile) d'une surcharge transitoire (pas de rotation).
            _mark_free_stations_429(free_model, retry_after, stations=[station], forced_pool=forced_pool, body=body_429)

        if IP_ROTATION.get("strict_free", False):
            # [audit 2026-10-30] En tunnel (vpn/socks5), strict_free ne doit
            # JAMAIS tomber sur la jambe payante : l'ancien code le faisait
            # si `free_exception_fallback == direct` (mode non v?rifi?) ou si
            # une rotation ?tait en vol (_free_stations_exhausted()==False).
            # Le chemin stream avait d?j? ce garde-fou ; le non-stream non.
            _sf_mode = _free_proxy_mode()
            if _sf_mode in ("vpn", "socks5"):
                try:
                    _full429 = (getattr(resp, "text", "") or "")[:2000]
                except Exception:
                    _full429 = body_429
                raise FreeQuotaExhausted(
                    _free_bucket_retry_after(free_model, retry_after), status=429, body=_full429
                )
            if _free_exception_fallback_mode() == "direct":
                return None
            if _free_stations_exhausted(free_model):
                try:
                    _full429 = (getattr(resp, "text", "") or "")[:2000]
                except Exception:
                    _full429 = body_429
                raise FreeQuotaExhausted(
                    _free_bucket_retry_after(free_model, retry_after), status=429, body=_full429
                )
        return None

    # Other errors → cooldown (60 s) so the next request doesn't retry the
    # free model immediately, then fall back to paid
    try:
        _dbg_body = _truncate(free_body) if "free_body" in locals() else ""
        _dbg_resp = _redact(getattr(resp, "text", "")[:2000]) if hasattr(resp, "text") else ""
    except Exception:
        _dbg_body, _dbg_resp = "", ""
    # [LOT0-400] wire complet du 400 non-stream (dump disque + structure log).
    try:
        if resp.status_code == 400 and "free_body" in locals():
            _persist_free_400_wire(req_id, free_model, "free-nonstream", free_body, 400)
    except Exception:
        pass
    # [GUI strict_free] Activer les modèles gratuits = ON + mode épuisement
    # strict/refuser → TOUT échec free non-429 refuse, ZÉRO jambe paid, même
    # avec des clés payantes valides. Seul le fallback-payant autorise paid.
    if IP_ROTATION.get("strict_free", False):
        # [Étape 2A — A2] + [GUI strict_free] : refus au lieu du fallback
        # paid silencieux (bruit trompeur « model/region »).
        # [PLAN_CORRECTION_FAUX_429 Lot A2/D1/D2] refus VÉRIDIQUE : statut +
        # body upstream réels, Retry-After réel uniquement (jamais « or 60 »),
        # log du body tronqué + push ctx pour persistance free_status en DB.
        try:
            _ref_body = (getattr(resp, "text", "") or "")[:2000]
        except Exception:
            _ref_body = ""
        try:
            _ref_ra = resp.headers.get("retry-after", "") or ""
        except Exception:
            _ref_ra = ""
        _debug(
            f"  [free] req_id={req_id} leg=free→refuse {free_model!r} free_status={resp.status_code} "
            f"body={_redact(_ref_body, 300)!r} (strict_free, no paid "
            f"leg)"
        )
        _log(
            f"  [free] req_id={req_id} leg=free→refuse {free_model!r} free_status={resp.status_code} (strict_free, no "
            f"paid "
            f"leg)"
        )
        try:
            _fallback_ctx_push(req_id, free_model, resp.status_code)
        except Exception:
            pass
        try:
            _log_fallback(req_id, "free→refuse", free_model, resp.status_code, model_id)
        except Exception:
            pass
        _set_free_cooldown(free_model, 60, station)
        raise FreeRefusal(status=resp.status_code, body=_ref_body, retry_after=_ref_ra)
    _debug(
        f"  [free] req_id={req_id} leg=free→paid {free_model!r} free_status={resp.status_code} "
        f"body={_redact(_dbg_body, 500)} resp={_redact(_dbg_resp, 500)} → falling back to "
        f"paid"
    )
    _log_fallback(req_id, "free→paid", free_model, resp.status_code, model_id)  # [O1] unifié
    _fallback_ctx_push(
        req_id, free_model, resp.status_code
    )  # [O1] push C1 au tail non-stream (uniforme stream/non-stream)
    _set_free_cooldown(free_model, 60, station)
    return None
