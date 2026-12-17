"""[025 T024] Orchestration free : ``_open_free_stream`` extrait d'opencode.py.

Corps déplacé verbatim ; globales liées via ``free._engine_runtime``.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

# ruff: noqa: F821, F841  # noms de la façade injectés par le proxy runtime
from free._engine_runtime import get_runtime


@asynccontextmanager
async def _open_free_stream(
    endpoint,
    body,
    headers,
    use_free: bool,
    count_request: bool = True,
    fresh_station: bool = False,
    direct_fallback: bool = True,
    forced_pool=None,
    forced_station=None,
):
    rt = get_runtime()
    UpstreamError = rt.UpstreamError
    _CurlCffiStreamResponse = rt._CurlCffiStreamResponse
    _FreeAdmissionResponse = rt._FreeAdmissionResponse
    _FreeTunnelFailure = rt._FreeTunnelFailure
    _TTFBWatchdogTimeout = rt._TTFBWatchdogTimeout
    _acquire_free_model_slot = rt._acquire_free_model_slot
    _alias_for_api_key = rt._alias_for_api_key
    _assert_secure_free_endpoint = rt._assert_secure_free_endpoint
    _body_conversation_key = rt._body_conversation_key
    _bump_ttfb_failover = rt._bump_ttfb_failover
    _curl_proxy_url = rt._curl_proxy_url
    _current_free_attempt = rt._current_free_attempt
    _current_free_identity = rt._current_free_identity
    _debug = rt._debug
    _direct_fallback_allowed = rt._direct_fallback_allowed
    _enrich_paid_wire_headers = rt._enrich_paid_wire_headers
    _ensure_anthropic_beta = rt._ensure_anthropic_beta
    _ensure_http_client = rt._ensure_http_client
    _evict_later = rt._evict_later
    _find_alternative_key = rt._find_alternative_key
    _free_affinity_key = rt._free_affinity_key
    _free_direct_egress_ip = rt._free_direct_egress_ip
    _free_format_ok = rt._free_format_ok
    _free_ip_pool = rt._free_ip_pool
    _free_proxy_mode = rt._free_proxy_mode
    _free_retry_delay_seconds = rt._free_retry_delay_seconds
    _free_usage_ip = rt._free_usage_ip
    _free_wire_head = rt._free_wire_head
    _fresh_http_client = rt._fresh_http_client
    _get_auth_headers = rt._get_auth_headers
    _get_pooled_curl_session = rt._get_pooled_curl_session
    _ip_vault = rt._ip_vault
    _is_connect_error = rt._is_connect_error
    _is_model_slot_timeout = rt._is_model_slot_timeout
    _key_from_headers = rt._key_from_headers
    _log = rt._log
    _mark_actual_stream = rt._mark_actual_stream
    _note_static_egress_ok = rt._note_static_egress_ok
    _observe_latency_ms = rt._observe_latency_ms
    _official_free_headers = rt._official_free_headers
    _open_free_stream_hedged = rt._open_free_stream_hedged
    _open_via_pool = rt._open_via_pool
    _per_ip_identity_enabled = rt._per_ip_identity_enabled
    _release_free_model_slot = rt._release_free_model_slot
    _safe_proxy_label = rt._safe_proxy_label
    _serialize_json_body = rt._serialize_json_body
    _set_free_path_map = rt._set_free_path_map
    _signal_connection_failure = rt._signal_connection_failure
    _station_evidence = rt._station_evidence
    _station_free_headers = rt._station_free_headers
    _station_identity_enabled = rt._station_identity_enabled
    _station_identity_runtime = rt._station_identity_runtime
    _stream_hedge_enabled = rt._stream_hedge_enabled
    _trial_dead_stations = rt._trial_dead_stations
    _ttfb_watchdog_enabled = rt._ttfb_watchdog_enabled
    _ttfb_watchdog_timeout_s = rt._ttfb_watchdog_timeout_s
    _with_json_content_type = rt._with_json_content_type
    asyncio = rt.asyncio
    time = rt.time
    """Context manager: upstream stream, routed through the VPN when free.

    use_free=True and VPN available → curl_cffi stream via the SOCKS5 tunnel
    (fresh IP = fresh free quota) with the frozen official-client face
    (headers + TLS, cf. _official_free_headers).
    Direct fallback (VPN down) → httpx stream with the same official face
    (invariant A.0). use_free=False →
    normal paid httpx stream, headers untouched. All paths yield the same
    response interface.

    count_request=False skips the quota counter on this attempt ([19]): the
    callers' retry loop re-enters this function on network errors, and each
    re-entry must not advance the per-IP request count (1 request = 1 count,
    whatever the number of attempts).

    fresh_station=True asks the pool for a DIFFERENT station than the one
    that just disconnected ([17/08 21:44] "Server disconnected without
    sending a response"): re-striking the same station = re-striking a dead
    IP, a guaranteed ✘ under the per-IP quota model. Uses the ContextVar's
    stored station as the failed one to exclude, then rotates it in the
    background.

    direct_fallback=False ([plan 19/08 §2] station-first mode): a tunnel
    exception RE-RAISES as _FreeTunnelFailure instead of falling through to
    the direct residential fallback — the caller's retry loop then tries
    another station (fresh IP = fresh quota). True = legacy behavior (the
    direct fallback is the existing semantics).

    [PC-16] enforce_vpn_only=true force direct_fallback=False à l'entrée
    (fail-closed : jamais de sortie hors tunnel).
    """
    if not _direct_fallback_allowed():
        direct_fallback = False
    # [2026-10-25] Hedge de flux (opt-in, GUI) : course de 2 stations, la
    # première qui émet un token gagne. Les sondes passent `forced_station`,
    # donc ce branchement ne se rejoue pas récursivement.
    if (
        use_free
        and forced_station is None
        and _free_proxy_mode() != "direct"
        and _stream_hedge_enabled()
        and isinstance(body, dict)
        and body.get("stream")
    ):
        async with _open_free_stream_hedged(
            endpoint,
            body,
            headers,
            use_free,
            count_request,
            fresh_station,
            direct_fallback,
            forced_pool,
        ) as _hedged_resp:
            yield _hedged_resp
        return
    # [PLAN_CORRECTION_FAUX_429 Lot B2] delai court plafonne avant re-tentative free (fresh_station)
    if use_free and fresh_station and not count_request:
        try:
            _b2 = _free_retry_delay_seconds(1)
            if _b2 > 0:
                await asyncio.sleep(_b2)
        except Exception:
            pass
    _debug(
        f"  [free-stream] _open_free_stream called: use_free={use_free} pool={_free_ip_pool is not None} "
        f"pool_enabled={_free_ip_pool.enabled if _free_ip_pool else False}"
    )
    if use_free and _free_proxy_mode() != "direct" and _free_ip_pool and _free_ip_pool.enabled:
        _debug("  [free-stream] getting proxy from pool...")
        # [2026-10-29] Exclure les stations dont la clé (modèle, IP) est
        # trial-exhausted. Le pool ne connaît pas le modèle ; sans cet
        # ensemble, le chemin streaming re-strikait une IP morte alors qu'une
        # station fraîche existait, brûlait son budget d'essais et rendait un
        # 429 « quota épuisé » alors que la flotte avait encore du quota.
        _free_model_name = ""
        try:
            if isinstance(body, dict):
                _free_model_name = str(body.get("model") or "")
        except Exception:
            _free_model_name = ""
        try:
            _dead_stations = _trial_dead_stations(_free_model_name) if _free_model_name else set()
        except Exception:
            _dead_stations = set()
        if forced_station is not None:
            # [2026-10-25] Sonde de hedge : station imposée, aucun compteur
            # avancé ici (note_hedge_winner s'en charge pour le gagnant).
            station = forced_station
            proxy_url = getattr(forced_station, "socks5_url", None)
        elif count_request:
            try:
                proxy_url, station = await _free_ip_pool.on_request(
                    forced_pool,
                    excluded=_dead_stations,
                    model=_free_model_name,
                    conversation_key=_free_affinity_key(body),
                )
            except TypeError:
                try:
                    proxy_url, station = await _free_ip_pool.on_request(forced_pool)
                except TypeError:
                    proxy_url, station = await _free_ip_pool.on_request()
        elif fresh_station:
            _prev = dict(_current_free_attempt.get() or {})
            # [fix quota-vs-breaker] A previous 429 quota is marked in the
            # ContextVar by _free_429_stream_decision. Tell the pool so this
            # retry does NOT feed the correlated timeout breaker (a per-IP
            # daily quota is not a tunnel/upstream failure) while still
            # rotating the exhausted station and picking another one.
            # The marker is consumed once: if this retry fails for another
            # reason, the next attempt must not inherit the quota label.
            _rate_limited = bool(_prev.pop("rate_limited", False))
            if _rate_limited:
                _current_free_attempt.set(_prev)
            try:
                proxy_url, station = await _free_ip_pool.on_disconnect_retry(
                    _prev.get("station"),
                    forced_pool,
                    rate_limited=_rate_limited,
                    excluded=_dead_stations,
                    model=_free_model_name,
                )
            except TypeError:
                try:
                    proxy_url, station = await _free_ip_pool.on_disconnect_retry(
                        _prev.get("station"), forced_pool, rate_limited=_rate_limited
                    )
                except TypeError:
                    try:
                        proxy_url, station = await _free_ip_pool.on_disconnect_retry(_prev.get("station"), forced_pool)
                    except TypeError:
                        proxy_url, station = await _free_ip_pool.on_disconnect_retry(_prev.get("station"))
        else:
            # Retry after a network error: re-use the SAME station/proxy as
            # the original attempt. Reading the fresh ``proxy_url`` property
            # here would recompute ``_best_station()`` — a background 429
            # rotation could then pick the OTHER station, so the retry would
            # ship the retried request on a different IP than the one whose
            # (model, IP) cooldown key was counted (finding h). The original
            # attempt stored its proxy + station in the ContextVar.
            _attempt = _current_free_attempt.get() or {}
            proxy_url = _attempt.get("proxy_url")
            station = _attempt.get("station") if proxy_url else None
        _debug(f"  [free-stream] pool result: proxy_url={proxy_url is not None}")
        # [P0 2026-11-10] Garde ledger AU DISPATCH (stream) : une IP dont le
        # bucket journalier est déjà 429 n'est jamais re-strikée. La sélection
        # l'exclut déjà, mais une rotation concurrente peut avoir changé l'IP
        # entre le choix et l'ouverture du tunnel.
        if (
            proxy_url
            and station is not None
            and _free_ip_pool is not None
            and hasattr(_free_ip_pool, "model_bucket_usable")
        ):
            try:
                _ledger_ok = bool(
                    _free_ip_pool.model_bucket_usable(_free_model_name, station)
                )
            except Exception:
                _ledger_ok = True
            if not _ledger_ok:
                _log(
                    "  FREE STREAM ledger: station "
                    f"{getattr(station, '_station', '?')} bucket exhausted for "
                    f"{_free_model_name!r} — fresh station"
                )
                try:
                    _fresh_proxy, _fresh_station = await _free_ip_pool.on_disconnect_retry(
                        station,
                        forced_pool,
                        model=_free_model_name,
                        excluded=_dead_stations,
                    )
                except TypeError:
                    _fresh_proxy, _fresh_station = None, None
                if _fresh_proxy:
                    proxy_url, station = _fresh_proxy, _fresh_station
                else:
                    proxy_url, station = None, None
        if not proxy_url:
            _debug(
                "  [free-stream] ⚠️ no VPN proxy — free endpoint is geo-restricted, direct connection will likely 400"
            )
            if not direct_fallback and (_free_proxy_mode() in ("vpn", "socks5") or not _direct_fallback_allowed()):
                # [proxy_mode] vpn/socks5: never open a direct free stream —
                # re-raise so the caller's retry loop strikes another station
                # or, budget spent, falls back to PAID (never residential-IP direct).
                # [PC-16] enforce_vpn_only étend ce fail-closed au mode direct.
                _log(
                    "  FREE STREAM: no usable station "
                    f"(proxy_mode={_free_proxy_mode()}) → no direct stream, caller retries/paid"
                )
                raise _FreeTunnelFailure(station, RuntimeError("no usable VPN station"))
        # [2026-11-13] Même sans station (free direct), le prompt officiel fait
        # émettre ``/workspace/...`` : la map doit exister avant le premier
        # chunk pour que les tool_calls soient remappés vers le cwd client.
        # [2026-12-12] L'IP d'egress n'est pas encore connue ici ; la map est
        # reposée plus bas avec elle (``_egress_ip_s``) dès que la station est
        # choisie.
        _set_free_path_map(body, None, "")
        _slot_token = None
        _wrapped_stream = None
        if proxy_url:
            try:
                station = station or (_free_ip_pool.active_station if proxy_url else None)
                profile = _current_free_identity(station)
                _egress_ip_s = ""
                try:
                    _egress_ip_s = str(_free_usage_ip(station) or "")
                except Exception:
                    _egress_ip_s = ""
                _inst_snap = {}
                try:
                    _vv = _ip_vault()
                    if _vv is not None and _per_ip_identity_enabled() and _egress_ip_s:
                        _inst_snap = _vv.snapshot(_egress_ip_s)
                except Exception:
                    _inst_snap = {}
                _current_free_attempt.set(
                    {
                        "ip": _free_usage_ip(station),
                        "identity": profile.get("impersonate") or "",
                        "wire_version": (_inst_snap or {}).get("version"),
                        "wire_client": (_inst_snap or {}).get("client"),
                        "station": station,
                        "proxy_url": proxy_url,
                        "instance": _inst_snap,
                    }
                )
                # [gate 2026-09-17 + copie exacte 2026-09-18] Identité
                # officielle par IP (vault : UA versionnée + ses_/msg_ isolés),
                # face Bun rejouée, UA par endpoint — même sur les ré-essais.
                # Session par conversation quand le corps porte un chaînage.
                _station_runtime = None
                if _station_identity_enabled() and station is not None:
                    _station_runtime = _station_identity_runtime(
                        station, _egress_ip_s or ""
                    )
                    if _station_runtime is not None and _station_runtime.profile is None:
                        raise RuntimeError("free station identity: aucun profil vérifié")
                if _station_runtime is not None:
                    req_headers = _station_free_headers(
                        _station_runtime, _body_conversation_key(body), endpoint or ""
                    )
                    _ident_version = _station_runtime.version
                else:
                    req_headers = _official_free_headers(
                        endpoint or "", _body_conversation_key(body), _egress_ip_s or None
                    )
                    _ident_version = str((_inst_snap or {}).get("version") or "")
                # [T322] Voir _do_free_request_curl_cffi : un 429 sur un wire
                # sans profil vérifié est un format_429, pas un quota.
                try:
                    if _station_identity_enabled():
                        _free_format_ok.set(
                            _station_runtime is not None
                            and getattr(_station_runtime, "profile", None) is not None
                        )
                    else:
                        _free_format_ok.set(True)
                except Exception:
                    pass
                # [023 T220] Tête + corps + admission wire en un seul point.
                _head = _free_wire_head(
                    body,
                    endpoint or "",
                    station=station,
                    proxy_url=proxy_url,
                    egress_ip=_egress_ip_s or None,
                    station_runtime=_station_runtime,
                    ident_version=_ident_version,
                )
                req_headers = _head.headers
                _free_impersonate = _head.impersonate
                _free_fp = _head.fp
                wire_body = _head.wire_body
                _set_free_path_map(body, _station_runtime, _egress_ip_s or "")
                # [2026-11-08] Même pin de famille que le POST non-stream :
                # le flux doit sortir par l'egress IPv4 ou IPv6 de la station,
                # pas par la famille que le résolveur choisit par défaut.
                _station_ipv6 = bool(getattr(station, "ipv6", False))
                _station_ipv4_pin = (
                    bool(getattr(station, "managed", False)) and not _station_ipv6
                )
                _curl_options = None
                try:
                    from curl_cffi import CurlOpt

                    if _station_ipv6:
                        _curl_options = {CurlOpt.IPRESOLVE: 2}
                    elif _station_ipv4_pin:
                        _curl_options = {CurlOpt.IPRESOLVE: 1}
                except Exception:
                    _curl_options = None
                _stream_variant = f"free-{_ident_version}" if _ident_version else ""
                if _station_ipv6:
                    _stream_variant = (
                        f"{_stream_variant}-ipv6" if _stream_variant else "free-ipv6"
                    )
                elif _station_ipv4_pin:
                    _stream_variant = (
                        f"{_stream_variant}-ipv4" if _stream_variant else "free-ipv4"
                    )
                # [P1.1 perf] timeout posé AU NIVEAU DE LA FACTORY
                # de session poolée (_curl_timeout : connect 10 + read config
                # upstream.timeout.read) : le POST ci-dessous n'a plus besoin
                # d'un timeout par appel — toutes les sessions poolées
                # l'héritent. SOCKS5+TLS handshake ≈ 1-2 s sur un tunnel
                # sain — aucune requête légitime n'est impactée ; un tunnel
                # mort est détecté par le watchdog cancel_streams AVANT le
                # read (filet ultime > idle SSE).
                _debug(
                    f"  [free-stream] creating curl_cffi session proxy={_safe_proxy_label(_curl_proxy_url(proxy_url))} "
                    f"(pooled)"
                )
                _pool_kwargs: dict = {
                    "egress_ip": _egress_ip_s or None,
                    "variant": _stream_variant,
                }
                if _curl_options:
                    _pool_kwargs["curl_options"] = _curl_options
                pool2, slot2 = await _get_pooled_curl_session(
                    proxy_url,
                    _free_impersonate,
                    _free_fp,
                    **_pool_kwargs,
                )
                # [A1 perf] emprunt SANS verrou pendant le POST : seuls les
                # headers transitent sous l'emprunt, le corps est consommé
                # après restitution — sémantique inchangée, parallélisme OK.
                resp: Any = None
                try:
                    _debug(f"  [free-stream] posting to {endpoint} (pooled)")
                    _slot_token = await _acquire_free_model_slot(
                        _free_model_name or str(body.get("model") or ""), station
                    )
                    _assert_secure_free_endpoint(endpoint, station=station, proxy_url=proxy_url)
                    _t0_ttfb = time.monotonic()
                    resp = await slot2.sess.post(
                        endpoint,
                        content=_serialize_json_body(wire_body),
                        headers=req_headers,
                        stream=True,
                    )
                    _note_static_egress_ok(station, getattr(resp, "status_code", 0))
                except asyncio.CancelledError:
                    # [P2.1] éviction différée : close réel au lieu du
                    # discard (socket qui fuyait à chaque stop client en stream).
                    _evict_later(pool2, slot2)
                    _release_free_model_slot(_slot_token)
                    _slot_token = None
                    raise
                except BaseException:
                    _evict_later(pool2, slot2)
                    _release_free_model_slot(_slot_token)
                    _slot_token = None
                    raise
                await pool2.checkin(slot2)
                _debug(f"  [free-stream] response status={resp.status_code}")
                wrapped = _CurlCffiStreamResponse(resp)
                _wrapped_stream = wrapped
                # Le jeton est rendu par aclose() : le flux garde sa place
                # (modèle, station/IP) tant qu'il est vivant.
                wrapped._slot_token = _slot_token
                wrapped._slot_pool = _free_ip_pool
                _slot_token = None
                # [v10 §3.6.1 Lot 5] TTFB streaming : la 1ʳᵉ lecture du
                # consommateur recordera la mesure au moteur.
                wrapped._ttfb_ctx = (
                    station,
                    _t0_ttfb,
                    str(body.get("model") or body.get("original_model") or ""),
                )
                # [preuve streaming] Capture l'identité du tunnel AU DÉPART,
                # comme le chemin non-stream (station_evidence.record vérifie
                # ensuite que l'identité n'a pas changé). La preuve n'est
                # écrite qu'à la première trame SSE avec contenu.
                try:
                    _ev_identity = (
                        _station_evidence.tunnel_identity(station)
                        if station is not None
                        else None
                    )
                    if use_free and _ev_identity is not None:
                        _ev_model = str(
                            _free_model_name
                            or body.get("model")
                            or body.get("original_model")
                            or ""
                        )
                        if _ev_model:
                            wrapped._evidence_ctx = (station, _ev_identity, _ev_model)
                            wrapped.station_tunnel = (station, _ev_identity, _ev_model)
                except Exception:
                    pass
                # IP de l'attempt (pré-rotation) : la qualité et la mesure de
                # débit doivent rester attachées à l'IP qui a réellement servi.
                try:
                    wrapped._free_ip = str((_current_free_attempt.get() or {}).get("ip") or "")
                except Exception:
                    wrapped._free_ip = ""
                # [plan 18/08 §am.22] register the in-flight stream so the
                # watchdog can cancel it the moment egress death is CONFIRMED
                # (egress_dead) — a client reading a dead tunnel must get the
                # error in ≤ ~10 s, not after the up-to-600 s read timeout.
                # asyncio.current_task() IS the request task (no task spawned
                # here). Unregistered in the finally below. The registry is
                # OPTIONAL pool protocol — a double without it (invariant
                # tests) must not break the request path: hasattr guard.
                if _free_ip_pool is not None and hasattr(_free_ip_pool, "register_stream"):
                    _free_ip_pool.register_stream(station, asyncio.current_task())
                # [P6] wire note_free_stream_start/end : le garde auto-update
                # (_update_opportune) était inerte — le compteur n'était jamais
                # alimenté, une apply_update pouvait couper un stream libre vif.
                _stream_station = station if station is not None else None
                try:
                    if _stream_station is not None and hasattr(_stream_station, "note_free_stream_start"):
                        _stream_station.note_free_stream_start()
                except Exception:
                    _stream_station = None
                try:
                    _mark_actual_stream(use_free, body, wrapped)
                    yield wrapped
                finally:
                    if _stream_station is not None and hasattr(_stream_station, "note_free_stream_end"):
                        try:
                            _stream_station.note_free_stream_end()
                        except Exception:
                            pass
                    if _free_ip_pool is not None and hasattr(_free_ip_pool, "unregister_stream"):
                        _free_ip_pool.unregister_stream(station, asyncio.current_task())
                    try:
                        # [P0 2026-11-10] Fermer le WRAPPER, pas la réponse brute :
                        # c'est lui qui rend le jeton de concurrence (modèle, IP).
                        # Fermer `resp` seul laissait le slot orphelin à chaque
                        # flux dont le consommateur n'appelait pas aclose().
                        if _wrapped_stream is not None:
                            await _wrapped_stream.aclose()
                        else:
                            await resp.aclose()
                    except Exception:
                        pass
                    # pooled session stays open (don't close)
                return
            except Exception as e:
                # [P0 2026-11-10] Admission fail-closed : aucune requête n'est
                # partie, aucune rotation n'est due. On rend un 503 synthétique
                # avec Retry-After ; les boucles stream le refusent sans retry.
                if _is_model_slot_timeout(e):
                    _log(
                        "  FREE STREAM admission saturated "
                        f"model={_free_model_name!r} station="
                        f"{getattr(station, '_station', '?')} — refus 503 "
                        f"(retry-after {getattr(e, 'retry_after_s', 2)}s)"
                    )
                    yield _FreeAdmissionResponse(getattr(e, "retry_after_s", 2.0))
                    return
                # [reliability P0] Ne jamais laisser un jeton de concurrence
                # orphelin si l'ouverture échoue avant le yield.
                try:
                    if _wrapped_stream is not None:
                        await _wrapped_stream.aclose()
                except Exception:
                    pass
                _release_free_model_slot(_slot_token)
                _slot_token = None
                # [plan 18/08 §1a] a REAL connection failure (dead SOCKS5
                # tunnel) is invisible to the pool — the station stays
                # "connected" and every request re-strikes it. Signal
                # fire-and-forget BEFORE the direct fallback (bad-mark →
                # instant failover; arm+wake → live tick repair). No
                # re-raise: the direct fallback is the existing semantics.
                # Never on HTTP answers (429/5xx are not exceptions here).
                if station is not None and _is_connect_error(e):
                    # [fix 20/08][Axe 1.5] A notify-path failure must never
                    # pre-empt the station-first retry ordering below: Axe 1.5
                    # makes _signal_connection_failure log-and-RE-RAISE (with
                    # full traceback, inside itself), which would otherwise
                    # escape this generator untyped and bypass the caller's
                    # `except _FreeTunnelFailure` fresh-station retry (plan
                    # 19/08 §2). Guard the signal: the defect is already
                    # logged with traceback inside — swallow it here and
                    # continue to the raise below either way. The bad-mark
                    # usually already landed, so later requests stay
                    # protected and THIS request still fails over cleanly.
                    # (asyncio.CancelledError is BaseException-derived and
                    # passes through this guard untouched.)
                    try:
                        _signal_connection_failure(station)
                    except Exception:
                        _log(
                            "[free-ip] notify-step raised at the call site "
                            "(traceback above) — swallowed to preserve the "
                            "station-first retry"
                        )
                if not direct_fallback:
                    # [plan 19/08 §2] station-first mode with remaining free
                    # budget → re-raise so the caller's retry loop strikes
                    # ANOTHER station (fresh IP = fresh quota) before the
                    # residential-IP direct fallback is ever considered.
                    raise _FreeTunnelFailure(station, e) from e
                _debug(f"  [stream] curl_cffi proxy stream failed: {e}, falling back to direct stream")
                _log(f"  FREE STREAM via VPN tunnel FAILED ({e}) → direct fallback (residential IP)")
    if use_free and _station_identity_enabled():
        _prev_station = (_current_free_attempt.get() or {}).get("station")
        if getattr(_prev_station, "label", ""):
            raise _FreeTunnelFailure(
                _prev_station,
                RuntimeError("station identity: pas de fallback direct"),
            )
    if use_free:
        # Direct fallback to the free endpoint: same Bun/curl_cffi face as
        # the VPN path. L'ancien httpx avait une empreinte différente et le
        # gate free renvoyait un flux vide/403 (502 côté client).
        profile = _current_free_identity()
        _prev_attempt = _current_free_attempt.get() or {}
        try:
            _direct_ip = await _free_direct_egress_ip()
        except Exception:
            _direct_ip = ""
        _direct_inst = {}
        try:
            _vv2 = _ip_vault()
            if _vv2 is not None and _per_ip_identity_enabled() and _direct_ip:
                _direct_inst = _vv2.snapshot(_direct_ip)
        except Exception:
            _direct_inst = {}
        _current_free_attempt.set(
            {
                "ip": _direct_ip or _free_usage_ip(),
                "identity": profile.get("impersonate") or "",
                "station": _prev_attempt.get("station"),
                "proxy_url": None,
                "instance": _direct_inst,
            }
        )
        _ident_version = str((_direct_inst or {}).get("version") or "")
        # [023 T220] Tête + corps + admission wire en un seul point (direct).
        _head = _free_wire_head(
            body,
            endpoint or "",
            station=None,
            proxy_url=None,
            egress_ip=_direct_ip or None,
            station_runtime=None,
            ident_version=_ident_version,
        )
        free_headers = _head.headers
        _free_impersonate = _head.impersonate
        _free_fp = _head.fp
        wire_body = _head.wire_body
        _dpool = None
        _dslot = None
        try:
            _dpool, _dslot = await _get_pooled_curl_session(
                None,
                _free_impersonate,
                _free_fp,
                egress_ip=_direct_ip or None,
                variant=f"free-{_ident_version}" if _ident_version else "",
            )
            _dresp = await _dslot.sess.post(
                endpoint,
                content=_serialize_json_body(wire_body),
                headers=free_headers,
                stream=True,
            )
        except BaseException:
            if _dpool is not None and _dslot is not None:
                _evict_later(_dpool, _dslot)
            raise
        await _dpool.checkin(_dslot)
        _dwrapped = _CurlCffiStreamResponse(_dresp)
        _dwrapped._free_ip = _direct_ip
        _dwrapped._ttfb_ctx = (
            None,
            time.monotonic(),
            str(body.get("model") or body.get("original_model") or ""),
        )
        _mark_actual_stream(use_free, body, _dwrapped)
        try:
            yield _dwrapped
        finally:
            try:
                await _dresp.aclose()
            except Exception:
                pass
        return
    # [Axe A] Paid request with forced tunnel: route through VPN pool when
    # geo gate set _geo_force_tunnel=True (direct IP not in allowed set).
    # Reuses _open_via_pool which selects a station from forced_pool via
    # _free_ip_pool.on_request() and streams through curl_cffi + SOCKS5.
    if forced_pool and _free_ip_pool and _free_ip_pool.enabled:
        async with _open_via_pool(endpoint, body, headers, is_stream=True, forced_pool=forced_pool) as resp:
            _mark_actual_stream(False, body, resp)
            yield resp
        return
    # [plan-perf Lot 2] Branche paid direct (httpx stream) — watchdog TTFB :
    # borne l'attente SANS premier byte (entrée du context manager = headers
    # reçus). Failover : stage 1 = même clé, connexion neuve garantie (client
    # jetable) ; stage 2 = clé alternative ; borne dure 2 tentatives, ensuite
    # UpstreamError 504 (comportement client existant). Jamais en cours de
    # stream : dès le premier byte, la boucle SSE locale prend le relais
    # (keepalive 15 s) et le watchdog est désarmé — un silence intra-stream
    # (reasoning long, gros tool call) ne déclenche AUCUN failover.
    _ttfb_stage = 0
    _ttfb_on = _ttfb_watchdog_enabled()
    _s_protocol = "anthropic" if (headers or {}).get("x-api-key") else "openai"
    while True:
        # [Parité client] stream paid direct : même identité que le non-stream
        # (UA officielle + x-opencode-*, beta si Anthropic). Ici (tête de boucle)
        # car le failover TTFB remplace headers en fin de boucle.
        if _s_protocol == "anthropic":
            # body passé pour le beta thinking-binding-controls-2026-08-01 (C2, parité 5.1+).
            headers = _ensure_anthropic_beta(headers, body)
        else:
            headers = _enrich_paid_wire_headers(headers, endpoint, _body_conversation_key(body))
        _ttfb_fc = None
        _ttfb_t0 = time.monotonic()
        try:
            _s_client = _fresh_http_client() if (_ttfb_on and _ttfb_stage >= 1) else _ensure_http_client()
            if _ttfb_on and _ttfb_stage >= 1:
                _ttfb_fc = _s_client
            _stream_ctx = _s_client.stream(
                "POST",
                endpoint,
                content=_serialize_json_body(body),
                headers=_with_json_content_type(headers),
            )
            try:
                if _ttfb_on:
                    try:
                        resp = await asyncio.wait_for(
                            _stream_ctx.__aenter__(),
                            timeout=_ttfb_watchdog_timeout_s(),
                        )
                    except TimeoutError as _te:
                        try:
                            await _stream_ctx.__aexit__(TimeoutError, _te, None)
                        except Exception:
                            pass
                        raise _TTFBWatchdogTimeout(
                            f"TTFB watchdog : headers muets après {_ttfb_watchdog_timeout_s():.3g}s"
                        ) from _te
                else:
                    resp = await _stream_ctx.__aenter__()
            except _TTFBWatchdogTimeout:
                raise
            # Premier byte reçu → observer puis désarmer : le yield ci-dessous
            # peut rester muet 10 min sur un reasoning — Jamais de watchdog.
            _observe_latency_ms("proxy_ttfb_upstream_ms", (time.monotonic() - _ttfb_t0) * 1000.0) if _ttfb_on else None
            try:
                _mark_actual_stream(False, body, resp)
                yield resp
            finally:
                try:
                    await _stream_ctx.__aexit__(None, None, None)
                except Exception:
                    pass
            return
        except _TTFBWatchdogTimeout as _we:
            if _ttfb_stage >= 2:
                _bump_ttfb_failover("exhausted", "abort_504")
                raise UpstreamError(f"Upstream TTFB watchdog: {_we}", status_code=504, original=_we) from _we
            _ttfb_stage += 1
            _cur_key = _key_from_headers(headers, _s_protocol)
            if _ttfb_stage == 1:
                _bump_ttfb_failover(_alias_for_api_key(_cur_key), "same_key_new_conn")
                _log(f"  TTFB watchdog (stream) → même clé, connexion neuve ({_we})")
            else:
                _alt = _find_alternative_key(_cur_key)
                if not _alt:
                    _bump_ttfb_failover(_alias_for_api_key(_cur_key), "no_alt_504")
                    raise UpstreamError(
                        f"Upstream TTFB watchdog (stream, aucune clé alternative): {_we}",
                        status_code=504,
                        original=_we,
                    ) from _we
                _bump_ttfb_failover(str(_alt.get("alias", "?")), "alt_key")
                _log(f"  TTFB watchdog (stream) → clé alternative alias={_alt.get('alias', '?')}")
                headers = _get_auth_headers(_s_protocol, entry=_alt)
            continue
        finally:
            if _ttfb_fc is not None:
                try:
                    await _ttfb_fc.aclose()
                except Exception:
                    pass
