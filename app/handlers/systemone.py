"""[025 T023] Handlers SystemOne + orchestration free, extraits d'opencode.py.

Corps déplacés verbatim ; les globales de la façade sont liées via
``app.handlers._runtime.get_runtime()`` (résolution À L'APPEL, patchs de test
oc.* conservés). Ré-enregistrement des routes dans la façade (opencode.py).
"""

from __future__ import annotations

# ruff: noqa: F821, F841  # noms de la façade injectés par le proxy runtime
from typing import Any

from fastapi import Request

from app.handlers._runtime import get_runtime


async def _systemone_free_via_pool(endpoint: str, body: dict, headers: dict, forced_pool=None, req_id=None):
    rt = get_runtime()
    httpx = rt.httpx
    UpstreamError = rt.UpstreamError
    _EmptyAfterToolDropError = rt._EmptyAfterToolDropError
    _FREE_POOL_MODES = rt._FREE_POOL_MODES
    _body_conversation_key = rt._body_conversation_key
    _current_free_attempt = rt._current_free_attempt
    _current_free_identity = rt._current_free_identity
    _debug = rt._debug
    _direct_fallback_allowed = rt._direct_fallback_allowed
    _do_free_request_curl_cffi = rt._do_free_request_curl_cffi
    _ensure_http_client = rt._ensure_http_client
    _fallback_ctx_push = rt._fallback_ctx_push
    _free_429_cooldown_seconds = rt._free_429_cooldown_seconds
    _free_admission_refusal = rt._free_admission_refusal
    _free_affinity_key = rt._free_affinity_key
    _free_cooldown_active = rt._free_cooldown_active
    _free_ip_pool = rt._free_ip_pool
    _free_model_slot = rt._free_model_slot
    _free_parallel_should_hedge = rt._free_parallel_should_hedge
    _free_proxy_mode = rt._free_proxy_mode
    _free_retry_delay_seconds = rt._free_retry_delay_seconds
    _free_trial_dead_active = rt._free_trial_dead_active
    _get_cached_public_ip = rt._get_cached_public_ip
    _hedged_fetch = rt._hedged_fetch
    _ip_vault = rt._ip_vault
    _is_model_slot_timeout = rt._is_model_slot_timeout
    _json_loads = rt._json_loads
    _log = rt._log
    _log_fallback = rt._log_fallback
    _log_free_model_usage = rt._log_free_model_usage
    _mark_free_stations_429 = rt._mark_free_stations_429
    _official_free_headers = rt._official_free_headers
    _parse_retry_after = rt._parse_retry_after
    _per_ip_identity_enabled = rt._per_ip_identity_enabled
    _pool_pick_candidates = rt._pool_pick_candidates
    _record_station_quality = rt._record_station_quality
    _register_failover_exhausted_cb = rt._register_failover_exhausted_cb
    _serialize_json_body = rt._serialize_json_body
    _set_free_cooldown = rt._set_free_cooldown
    _trial_dead_stations = rt._trial_dead_stations
    _vpn_manager = rt._vpn_manager
    asyncio = rt.asyncio
    effective_free_max_attempts = rt.effective_free_max_attempts
    time = rt.time
    under_test = rt.under_test
    """[Lot 1 parité 429] Jambe free SystemOne (Jev) via le pool de tunnels.

    Même mécanique 429 que les autres modèles free, protocole SystemOne
    inchangé (passthrough ``{model, state, questions}`` tel quel — ni
    conversion chat/responses, ni grille tools, ni effort : le hedge
    free_parallel et la boucle multi-station sont partagés avec la jambe
    générique, ``_free_wire_body`` retourne un corps sans ``input``/``messages``
    inchangé, et ``_do_free_request_curl_cffi`` le POSTe en non-stream).

    * ``Bearer public`` (jamais la clé payante — A.0) VIA tunnel poolé
      (curl_cffi, face Bun officielle reconstruite en interne) : boucle
      multi-station (``effective_free_max_attempts``) ; chaque 429 → usage
      loggé + ``_mark_free_stations_429`` (cooldown (modèle, IP) + rotation
      + compteur selon ``on_429_action``) puis retry station fraîche ;
      5xx → retry station fraîche ; tunnel mort → station suivante.
    * Le 429 FINAL (budget épuisé) est relayé tel quel — un vrai 429 amont,
      jamais un 429 fabriqué.
    * Pool indispo → repli direct (option B) UNIQUEMENT en ``proxy_mode``
      direct (et direct autorisé) ; en vpn/socks5 : fail-closed
      (``UpstreamError`` 503, jamais de direct résidentiel). Sur le direct,
      un 429 pose le cooldown clé ``direct`` + compteur, avec UN retry après
      ``Retry-After`` (≤ 60 s) quand l'amont en prononce un.

    Retourne un objet réponse httpx-like (``status_code``/``headers``/
    ``text``/``content``) comme l'appel direct qu'il remplace ; lève
    ``UpstreamError`` (cause réelle : tunnels tous morts → 502).
    """
    # ``headers`` (Bearer public + Content-Type posés par le handler) est
    # volontairement ignoré : le tunnel reconstruit la face Bun officielle
    # exacte via _official_free_headers, et le repli direct aussi — un jeu
    # minimal sans UA Bun risquerait le gate 403.
    free_model = (body.get("model") if isinstance(body, dict) else "") or "jev-1.13-free"
    paid_model = free_model[:-5] if free_model.endswith("-free") else free_model
    proxy_mode = _free_proxy_mode()
    pool = _free_ip_pool
    # [fix 2026-11-01] Une limite free globale doit être relayée en 429,
    # JAMAIS transformée en 502 « all tunnels failed (None) » : le client
    # officiel affiche le vrai refus, et le proxy n'enchaîne pas rotations
    # ni AUTH pour rien.
    if pool is not None and hasattr(pool, "model_global_remaining"):
        try:
            _mg = float(pool.model_global_remaining(free_model) or 0.0)
        except Exception:
            _mg = 0.0
        if _mg > 0:
            raise UpstreamError(
                f"Free usage limit reached for {free_model}. Retry after {int(_mg)}s.",
                status_code=429,
            )
    t0 = time.monotonic()
    # forced_pool=None aujourd'hui (pas de _enforce_geo_gate sur systemone —
    # aucun routage géo) ; threadé pour parité future avec la jambe générique.
    free_max = effective_free_max_attempts(forced_pool)
    station = None
    free_ip = ""
    tried: set = set()

    # [Lot 1 FIX f] Sentinelle egress direct : pid=None + current_ip="" pour
    # que _free_cooldown_key rende "{model}|direct" de façon déterministe
    # (jamais de station tunnel stale sur le chemin direct pool-indispo).
    class _DirectEgress:
        pid = None
        current_ip = ""

    _direct_station = _DirectEgress()
    _last_tunnel_exc: Exception | None = None
    resp = None

    pool_ok = bool(pool is not None and pool.enabled and proxy_mode in _FREE_POOL_MODES)
    if pool_ok:
        _register_failover_exhausted_cb(lambda: free_model)
        try:
            # pool_ok ⇒ pool non-None (assert de typage, sans effet runtime) ;
            # un vieux double sans le paramètre lève TypeError → couvert par le except
            # ci-dessous (repli direct/fail-closed, jamais de crash).
            assert pool is not None
            try:
                _, station = await pool.on_request(
                    forced_pool, model=free_model, conversation_key=_free_affinity_key(body)
                )
            except TypeError:
                _, station = await pool.on_request(forced_pool)
        except Exception as e:
            _debug(f"  [systemone-free] on_request failed ({e}) → repli direct/fail-closed")
            station = None
            pool_ok = False
        else:
            vpn = station or _vpn_manager
            if vpn is not None and getattr(vpn, "current_ip", None):
                free_ip = vpn.current_ip

    if pool_ok:
        # Boucle multi-station miroir de _try_free_model_first (sans les
        # conversions chat/responses/effort/min_tokens, sans objet
        # pour SystemOne) — hedge free_parallel INCLUS (parité chat).
        _debug(
            f"[systemone-free] pool ok: model={free_model} free_max={free_max} "
            f"station={getattr(station, 'pid', station)} "
            f"socks_mode={getattr(pool, 'socks5_mode', None)}"
        )
        _hedge_done = False
        _hedge_cands: list[Any] = []
        try:
            if (
                pool is not None
                and _free_parallel_should_hedge(body, forced_pool)
            ):
                _hedge_cands = _pool_pick_candidates(
                    pool, forced_pool, model=free_model
                )
                if len(_hedge_cands) >= 2:
                    _debug(
                        f"  [systemone-free] hedge start N={len(_hedge_cands)} "
                        f"stagger={getattr(pool, '_free_parallel_hedge_delay_ms', '?')}ms"
                    )
                    try:
                        resp, winner = await _hedged_fetch(_hedge_cands, body, headers, endpoint, forced_pool)
                        # [G1] filet 429 = TOUTES les stations hedged ont 429 →
                        # bad-mark chacune (le handling partagé ci-dessous reste
                        # idempotent sur la gagnante-filet).
                        if resp is not None and getattr(resp, "status_code", 500) == 429:
                            try:
                                _ra_all = (
                                    resp.headers.get("retry-after", "") if getattr(resp, "headers", None) else ""
                                ) or ""
                            except Exception:
                                _ra_all = ""
                            # [fix rotation-storm systemone] corps threadé : pas de rotation sur
                            # une surcharge transitoire amont partagée par toutes
                            # les stations.
                            try:
                                _b_all = (getattr(resp, "text", "") or "")[:2000]
                            except Exception:
                                _b_all = ""
                            _mark_free_stations_429(
                                free_model, _ra_all, stations=list(_hedge_cands), forced_pool=forced_pool, body=_b_all
                            )
                        station = winner
                        if winner is not None and getattr(winner, "current_ip", None):
                            free_ip = winner.current_ip
                        elif winner is not None and getattr(winner, "pid", None):
                            free_ip = winner.pid
                        try:
                            if winner is not None and getattr(pool, "socks5_mode", False):
                                pool.pin_socks5_conversation(_free_affinity_key(body), winner)
                        except Exception:
                            pass
                        _hedge_done = True
                        _debug(
                            f"  [systemone-free] hedge winner station {getattr(winner, '_station', '?')} "
                            f"status={resp.status_code if resp else '?'}"
                        )
                    except Exception as he:
                        if _is_model_slot_timeout(he):
                            raise _free_admission_refusal(he) from he
                        _debug(f"  [systemone-free] hedge failed, fallback sequential: {he}")
                        resp = None
                        _hedge_done = False
        except Exception as he:
            if _is_model_slot_timeout(he):
                raise _free_admission_refusal(he) from he
            _debug(f"  [systemone-free] hedge check failed: {he}")
        if _hedge_done:
            # Le hedge a consommé 1 essai logique ; le handling partagé
            # ci-dessous traite resp (200, 429 filet ou autre statut).
            _free_used = 1
            tried = set(_hedge_cands)  # jamais re-frapper un candidat hedgé
        else:
            if station is not None:
                tried.add(station)  # on_request pick = first strike
            _free_used = 0
        _s1_ledger_skipped: set = set()
        _s1_preselected_skipped = False
        while not _hedge_done and resp is None and _free_used < free_max:
            if (
                _free_used == 0
                and station is not None
                and not _s1_preselected_skipped
                and not _free_trial_dead_active(free_model, station)
            ):
                # [trial-dead] voir boucle générique : ne pas brûler le 1er
                # essai sur une clé (modèle, IP) cliniquement morte.
                attempt = station
            elif pool is not None:
                if getattr(pool, "socks5_mode", False):
                    # _socks5_next n'a pas de forced_pool (proxies statiques
                    # sans sémantique pays) — l'exclusion cumulative suffit.
                    # [trial-dead] proxies morts d'abord, repli legacy sinon.
                    try:
                        _s1_dead = _trial_dead_stations(free_model)
                    except Exception:
                        _s1_dead = set()
                    _s1_excl = (set(tried) if tried else set()) | _s1_dead
                    attempt = pool._socks5_next(excluded=_s1_excl)
                    if attempt is None and _s1_dead:
                        attempt = pool._socks5_next(excluded=tried)
                else:
                    # forced_pool threadé (géo future) ; repli no-arg pour les
                    # vieux doubles de test sans le paramètre.
                    # [trial-dead] clés mortes sautées d'abord, retentées en
                    # repli (early-recovery toujours possible).
                    try:
                        _s1_dead = _trial_dead_stations(free_model)
                    except Exception:
                        _s1_dead = set()
                    _s1_excl = (set(tried) if tried else set()) | _s1_dead
                    if _s1_excl:
                        try:
                            attempt = pool._best_station_excluding_many(
                                _s1_excl, forced_pool, model=free_model
                            )
                        except TypeError:
                            attempt = pool._best_station_excluding_many(_s1_excl)
                        if attempt is None and _s1_dead:
                            try:
                                attempt = (
                                    pool._best_station_excluding_many(
                                        tried, forced_pool, model=free_model
                                    )
                                    if tried
                                    else pool._best_station(
                                        forced_pool, model=free_model
                                    )
                                )
                            except TypeError:
                                attempt = pool._best_station_excluding_many(tried) if tried else pool._best_station()
                    else:
                        try:
                            attempt = (
                                pool._best_station_excluding_many(
                                    tried, forced_pool, model=free_model
                                )
                                if tried
                                else pool._best_station(forced_pool, model=free_model)
                            )
                        except TypeError:
                            attempt = pool._best_station_excluding_many(tried) if tried else pool._best_station()
                if attempt is not None:
                    tried.add(attempt)
            else:
                attempt = None
            if attempt is None:
                _log(
                    f"  [systemone-free] no station available "
                    f"(tried={len(tried)}, free_used={_free_used}, free_max={free_max})"
                )
                break  # plus de station → fail-closed ci-dessous
            # [P0 2026-11-10] Même garde ledger qu'en chat : jamais de dispatch
            # sur une IP déjà 429 pour ce modèle.
            if pool is not None and hasattr(pool, "model_bucket_usable"):
                try:
                    _s1_ok = bool(pool.model_bucket_usable(free_model, attempt))
                except Exception:
                    _s1_ok = True
                if not _s1_ok:
                    _log(
                        f"  [systemone-free] ledger: station "
                        f"{getattr(attempt, '_station', '?')} bucket exhausted — skipped"
                    )
                    if attempt is station:
                        _s1_preselected_skipped = True
                    if attempt in _s1_ledger_skipped:
                        break
                    _s1_ledger_skipped.add(attempt)
                    tried.add(attempt)
                    continue
            _free_used += 1
            _free_elapsed = int((time.monotonic() - t0) * 1000)
            try:
                async with _free_model_slot(free_model, attempt):
                    resp = await _do_free_request_curl_cffi(
                        body,
                        headers,
                        attempt.socks5_url,
                        station=attempt,
                        endpoint=endpoint,
                    )
            except _EmptyAfterToolDropError:
                raise  # [Cas l2/c8] tour vide après retrait : échec explicite, pas de retry station
            except Exception as e:
                if _is_model_slot_timeout(e):
                    _log(
                        f"  [systemone-free] admission saturated — refus 503 "
                        f"(retry-after {getattr(e, 'retry_after_s', 2)}s)"
                    )
                    raise _free_admission_refusal(e) from e
                _debug(f"  [systemone-free] tunnel error (station {getattr(attempt, '_station', '?')}): {e}")
                _last_tunnel_exc = e
                try:
                    _dly = _free_retry_delay_seconds(_free_used)
                    if _dly > 0:
                        await asyncio.sleep(_dly)
                except Exception:
                    pass
                continue
            if attempt.current_ip:
                free_ip = attempt.current_ip
            elif getattr(attempt, "pid", None):
                free_ip = attempt.pid
            try:
                _s1_inst = _ip_vault().snapshot(free_ip) if (_per_ip_identity_enabled() and free_ip) else {}
            except Exception:
                _s1_inst = {}
            _current_free_attempt.set(
                {
                    "ip": free_ip,
                    "identity": _current_free_identity(attempt).get("impersonate") or "",
                    "station": attempt,
                    "instance": _s1_inst,
                }
            )
            station = attempt  # cooldown + on_quota_exhausted ciblent CETTE IP
            try:
                _code = int(getattr(resp, "status_code", 0) or 0)
            except Exception:
                _code = 0
            try:
                _ra = (resp.headers.get("retry-after", "") or "") if getattr(resp, "headers", None) else ""
            except Exception:
                _ra = ""
            if _code == 200:
                # [Lot 1 FIX c] Succès : logger l'usage (compteurs + DB) comme
                # la jambe générique (L7716) — tokens best-effort depuis le
                # JSON SystemOne {model, answers, usage{input_tokens,
                # output_tokens}}, 0/0 si illisible.
                try:
                    _ok_data = _json_loads(resp.content)
                    _ok_usage = _ok_data.get("usage", {}) if isinstance(_ok_data, dict) else {}
                    _ok_in = int(_ok_usage.get("input_tokens", 0) or 0)
                    _ok_out = int(_ok_usage.get("output_tokens", 0) or 0)
                except Exception:
                    _ok_in, _ok_out = 0, 0
                _log_free_model_usage(
                    paid_model,
                    free_model,
                    "free (no auth)",
                    "free (no auth)",
                    200,
                    _ok_in,
                    _ok_out,
                    _free_elapsed,
                    ip=free_ip,
                )
                break
            if _code == 429:
                # 429 = quota OU surcharge transitoire (cf. is_free_quota_failure) :
                # cooldown+rotation via le helper partagé (rotation seulement si
                # vrai quota), puis station FRAÎCHE tant que le budget dure.
                _log_free_model_usage(
                    paid_model,
                    free_model,
                    "free (no auth)",
                    "free (no auth)",
                    429,
                    0,
                    0,
                    _free_elapsed,
                    ip=free_ip,
                )
                try:
                    _b429 = (getattr(resp, "text", "") or "")[:2000]
                except Exception:
                    _b429 = ""
                _mark_free_stations_429(free_model, _ra, stations=[attempt], forced_pool=forced_pool, body=_b429)
                _log(
                    f"  FREE {free_model!r} RATE LIMITED (429) on station {getattr(attempt, '_station', '?')} → "
                    f"retry station fraîche (essai {_free_used + 1}/{free_max})"
                )
                if _free_used < free_max:
                    resp = None
                    try:
                        _dly = _free_retry_delay_seconds(_free_used)
                        if _dly > 0:
                            await asyncio.sleep(_dly)
                    except Exception:
                        pass
                    continue
                break  # 429 final → relayé tel quel (vrai 429 amont)
            if 500 <= _code <= 599 and _free_used < free_max:
                # 5xx transitoire (flap tunnel) → retry station fraîche.
                try:
                    _b5 = (getattr(resp, "text", "") or "")[:512]
                except Exception:
                    _b5 = ""
                _log_free_model_usage(
                    paid_model,
                    free_model,
                    "free (no auth)",
                    "free (no auth)",
                    _code,
                    0,
                    0,
                    _free_elapsed,
                    ip=free_ip,
                )
                _log(
                    f"  FREE {free_model!r} upstream {_code} on station {getattr(attempt, '_station', '?')} → "
                    f"retry station fraîche (essai {_free_used + 1}/{free_max})"
                )
                resp = None
                try:
                    _dly = _free_retry_delay_seconds(_free_used)
                    if _dly > 0:
                        await asyncio.sleep(_dly)
                except Exception:
                    pass
                continue
            break  # 200, 429 final ou autre statut → relayé tel quel
        if resp is not None:
            try:
                _final_code = int(getattr(resp, "status_code", 0) or 0)
            except Exception:
                _final_code = 0
            if _final_code == 429:
                # [Lot 1 FIX e] 429 FINAL (budget épuisé) : bookkeeping
                # best-effort pour que free_status=429 persiste (ctx O2 + log
                # fallback) — le VRAI 429 amont est relayé tel quel par le
                # handler (jamais de 429 fabriqué).
                try:
                    _fallback_ctx_push(req_id, free_model, 429)
                except Exception:
                    pass
                try:
                    _log_fallback(req_id, "free→refuse", free_model, 429, paid_model)
                except Exception:
                    pass
            if _final_code == 200 and _hedge_done:
                # Succès hedge (boucle séquentielle sautée, son log d'usage
                # in-loop ne tourne pas) : même log d'usage que le 200
                # in-loop — compteurs + DB, une seule fois.
                try:
                    _ok_data = _json_loads(resp.content)
                    _ok_usage = _ok_data.get("usage", {}) if isinstance(_ok_data, dict) else {}
                    _ok_in = int(_ok_usage.get("input_tokens", 0) or 0)
                    _ok_out = int(_ok_usage.get("output_tokens", 0) or 0)
                except Exception:
                    _ok_in, _ok_out = 0, 0
                _log_free_model_usage(
                    paid_model,
                    free_model,
                    "free (no auth)",
                    "free (no auth)",
                    200,
                    _ok_in,
                    _ok_out,
                    int((time.monotonic() - t0) * 1000),
                    ip=free_ip,
                )
            return resp
        # Que des tunnels morts (les 429, eux, sont relayés ci-dessus) :
        # fail-closed en vpn/socks5, jamais de direct résidentiel.
        # [Lot 1 FIX e] Bookkeeping best-effort AVANT de lever (strict_free
        # refuse déjà en config ; ici PAS de FreeRefusal — le handler ne
        # catch que UpstreamError). Ordre : ctx C1 (persistance
        # free_status=502 via _FALLBACK_CTX_LAST) → log fallback → cooldown
        # 60 s → moteur latence (pattern L7731-7766, échec silencieux).
        # [fix 2026-11-01] Si aucun tunnel n'a même été tenté (attempt=None)
        # parce que tous les couples (modèle, IP) sont en limite free, le vrai
        # statut est 429 — pas 502 « all tunnels failed (None) ».
        if _last_tunnel_exc is None:
            try:
                _mg_end = float(pool.model_global_remaining(free_model)) if pool is not None else 0.0
            except Exception:
                _mg_end = 0.0
            if _mg_end > 0:
                raise UpstreamError(
                    f"Free usage limit reached for {free_model}. Retry after {int(_mg_end)}s.",
                    status_code=429,
                )
        _dead_ms = int((time.monotonic() - t0) * 1000)
        try:
            _fallback_ctx_push(req_id, free_model, 502)
        except Exception:
            pass
        try:
            _log_fallback(req_id, "free→refuse", free_model, 502, paid_model)
        except Exception:
            pass
        try:
            _set_free_cooldown(free_model, 60, station)
        except Exception:
            pass
        try:
            import shared_state as _ss_lat_dead

            _eng = getattr(_ss_lat_dead, "latency_engine", None)
            if _eng is None:
                from latency_rotation import get_engine as _get_eng

                _eng = _get_eng()
                setattr(_ss_lat_dead, "latency_engine", _eng)  # noqa: B010 — attribut dynamique, mypy l'interdit en accès direct
            _st_lat = getattr(station, "_station", None) if isinstance(station, object) else None
            if _st_lat is not None:
                _eng.record_request(int(_st_lat), str(free_ip or "direct"), float(_dead_ms), free_model, 502)
                _record_station_quality(station, str(free_ip or "direct"), float(_dead_ms), 502, model=free_model)
        except Exception as _e_lat:
            _debug(f"  [systemone-free] latency engine skip: {_e_lat}")
        raise UpstreamError(
            f"free {free_model}: all tunnels failed ({_last_tunnel_exc})",
            status_code=502,
        )

    # ── Pool indispo : option B (direct) ou fail-closed ──
    if proxy_mode in _FREE_POOL_MODES or not _direct_fallback_allowed():
        raise UpstreamError(
            f"free {free_model}: pool indisponible (proxy_mode={proxy_mode}) — pas de direct résidentiel",
            status_code=503,
        )
    try:
        _sys_direct_ip = await _get_cached_public_ip()
    except Exception:
        _sys_direct_ip = "direct"
    wire_headers = _official_free_headers(endpoint or "", _body_conversation_key(body), _sys_direct_ip or None)
    # [Lot 1] SystemOne répond du JSON brut `{model, answers, usage}` (jamais
    # de SSE) : PAS de `_do_free_direct_request` ici — son stream forcé +
    # collecte `_collect_chat_completion` transformerait le JSON en
    # UpstreamError 502 « empty SSE collection ». POST httpx non-stream nu.
    for _dt in range(2):  # essai + UN retry borné après Retry-After
        try:
            resp = await _ensure_http_client().post(endpoint, content=_serialize_json_body(body), headers=wire_headers)
        except httpx.RequestError as e:
            raise UpstreamError(f"free {free_model} direct failed: {type(e).__name__}: {e}", status_code=502) from e
        except Exception as e:
            raise UpstreamError(f"free {free_model} direct failed: {e}", status_code=502) from e
        if resp.status_code != 429:
            if resp.status_code == 200:
                # [Lot 1 FIX c] Succès direct : même log d'usage que la jambe
                # générique — tokens best-effort depuis le JSON SystemOne.
                try:
                    _d_data = _json_loads(resp.content)
                    _d_usage = _d_data.get("usage", {}) if isinstance(_d_data, dict) else {}
                    _d_in = int(_d_usage.get("input_tokens", 0) or 0)
                    _d_out = int(_d_usage.get("output_tokens", 0) or 0)
                except Exception:
                    _d_in, _d_out = 0, 0
                _log_free_model_usage(
                    paid_model,
                    free_model,
                    "free (no auth)",
                    "free (no auth)",
                    200,
                    _d_in,
                    _d_out,
                    int((time.monotonic() - t0) * 1000),
                    ip="direct",
                )
            return resp
        try:
            _ra = (resp.headers.get("retry-after", "") or "") if getattr(resp, "headers", None) else ""
        except Exception:
            _ra = ""
        _log_free_model_usage(
            paid_model,
            free_model,
            "free (no auth)",
            "free (no auth)",
            429,
            0,
            0,
            int((time.monotonic() - t0) * 1000),
            ip="direct",
        )
        # [Lot 1 FIX f] Clé direct déterministe : jamais la station tunnel
        # stale ni la ContextVar du chemin pool. stations=[] = compteur seul
        # (pas d'action par station), puis cooldown explicite sur la
        # sentinelle _direct_station → "{model}|direct".
        # [Lot 1 FIX d] Divergence documentée vs direct générique
        # (single-shot) : SystemOne n'a pas de jambe paid de repli (le
        # handler relaie directement), donc UN retry borné après un VRAI
        # Retry-After est l'équivalent parité — mais jamais de seconde vague
        # si le cooldown direct est déjà actif (check AVANT de poser le
        # cooldown de ce 429, sinon le check serait trivialement vrai).
        try:
            if _free_cooldown_active(free_model, station=_direct_station):
                _log(f"  FREE {free_model!r} RATE LIMITED (429) direct → cooldown actif, relai sans retry")
                break
        except Exception:
            pass
        _current_free_attempt.set({"ip": "direct", "identity": "", "station": None})
        # [fix rotation-storm] stations=[] = compteur seul (jamais de rotation
        # sur ce site) ; le corps sert à poser un cooldown honnête — transitoire
        # amont = cooldown court (cf. _mark_free_stations_429).
        try:
            _b429_direct = (getattr(resp, "text", "") or "")[:2000]
        except Exception:
            _b429_direct = ""
        try:
            _mark_free_stations_429(free_model, _ra, stations=[], body=_b429_direct)
        except Exception:
            pass
        try:
            _set_free_cooldown(free_model, _free_429_cooldown_seconds(_ra), station=_direct_station)
        except Exception:
            pass
        _log(f"  FREE {free_model!r} RATE LIMITED (429) direct → {'retry après Retry-After' if _dt == 0 else 'relai'}")
        if _dt > 0:
            break
        # [P0-5] Parse centralisé : secondes ou date HTTP, borné à 60 s
        # (parité du chemin existant — jamais de seconde vague au-delà).
        _parsed_wait = _parse_retry_after(_ra, max_s=60.0)
        if _parsed_wait is None:
            break  # pas de Retry-After exploitable → on relaie le vrai 429
        _wait = _parsed_wait
        try:
            if under_test():
                _wait = 0.0
        except Exception:
            pass
        if _wait > 0:
            await asyncio.sleep(_wait)
    return resp


async def systemone(request: Request):
    rt = get_runtime()
    API_KEY = rt.API_KEY
    AllKeysPausedError = rt.AllKeysPausedError
    IP_ROTATION = rt.IP_ROTATION
    JSONResponse = rt.JSONResponse
    MAX_BODY_SIZE = rt.MAX_BODY_SIZE
    MODELS = rt.MODELS
    Request = rt.Request
    UpstreamError = rt.UpstreamError
    _SYSTEMONE_ENDPOINT = rt._SYSTEMONE_ENDPOINT
    _alias_for_key = rt._alias_for_key
    _current_client_ip = rt._current_client_ip
    _current_user_agent = rt._current_user_agent
    _debug = rt._debug
    _do_request_with_retry = rt._do_request_with_retry
    _fallback_ctx_push = rt._fallback_ctx_push
    _fast_id = rt._fast_id
    _get_client_ip = rt._get_client_ip
    _has_free_leg = rt._has_free_leg
    _json_loads = rt._json_loads
    _key_from_headers = rt._key_from_headers
    _log = rt._log
    _log_and_save_error = rt._log_and_save_error
    _log_fallback = rt._log_fallback
    _mark_requested_model = rt._mark_requested_model
    _openai_error = rt._openai_error
    _resolve_free_model = rt._resolve_free_model
    _route_for = rt._route_for
    _save_and_log_request = rt._save_and_log_request
    _systemone_free_via_pool = rt._systemone_free_via_pool
    _update_token_usage = rt._update_token_usage
    app = rt.app
    email = rt.email
    get_model_config = rt.get_model_config
    get_next_api_key = rt.get_next_api_key
    time = rt.time
    """Passthrough TypeSafe SystemOne (Jev) — PAS un endpoint de chat.

    Jev n'est ni un LLM de chat ni un modèle à tool calls : il évalue un
    `state` contre des questions typées (`noul`/`choice`/`score`) et renvoie
    des réponses structurées. Ce handler relaie le corps tel quel vers
    l'endpoint amont dédié (docs : https://opencode.ai/docs/fr/zen/#jev) :
      POST https://opencode.ai/inference/v1/systemone
      { "model": "jev-1.13[-free]", "state": "...",
        "questions": { "<id>": { "type": "noul|choice|score", ... } } }

    Routage d'auth :
      * `jev-1.13` (payant) → free-first comme les jambes chat quand un
        équivalent free existe (`_has_free_leg` : `jev-1.13-free` via
        `_systemone_free_via_pool`) ; repli vers la clé Zen du pool
        (round-robin + failover 401/429/403, même mécanique que la jambe
        paid) UNIQUEMENT si le fallback-payant est autorisé
        (`strict_free` OFF) ; `strict_free` ON → l'erreur free est relayée
        telle quelle, ZÉRO jambe paid (refus) ;
      * `jev-1.13-free` → `Bearer public` (jamais la clé payante) VIA le
        pool de tunnels comme les autres modèles free
        (`_systemone_free_via_pool` : cooldown (modèle, IP) + rotation +
        retry station fraîche sur 429 — Lot 1 parité 429). Repli direct
        non-stream nu UNIQUEMENT si le pool est indispo en proxy_mode
        direct ; fail-closed (503) en vpn/socks5.

    La réponse amont `{model, answers, usage}` est relayée telle quelle ;
    `usage` (input/output_tokens) alimente les compteurs + la DB comme
    les autres endpoints.
    """
    req_id = _fast_id("sysone")
    start_time = time.monotonic()
    client_ip = _get_client_ip(request)
    _current_user_agent.set(request.headers.get("user-agent"))
    _current_client_ip.set(client_ip)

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
    if not isinstance(body, dict):
        return _openai_error(400, "body must be a JSON object")

    original_model = body.get("model", "")
    _mark_requested_model(original_model)
    request_body = body
    _debug(f"[systemone] req_id={req_id} model={original_model!r} ip={client_ip}")
    route = _route_for(original_model)
    if route is None:
        _debug(f"[systemone] ✗ no route found for {original_model!r}")
        available = sorted(m for m in list(MODELS) if "jev" in m.lower())
        return JSONResponse(
            status_code=404,
            content={
                "error": f"Model not found: {original_model!r}",
                "available_models": available,
            },
        )
    model_id = route["model"]
    cfg = get_model_config(model_id)
    endpoint = cfg.get("endpoint") or _SYSTEMONE_ENDPOINT
    if "systemone" not in (endpoint or ""):
        # Garde : un modèle non-Jev routé ici par erreur ne doit jamais
        # recevoir un payload {state, questions} sur un endpoint de chat.
        _debug(f"[systemone] ✗ model {model_id!r} has non-systemone endpoint {endpoint!r}")
        return _openai_error(400, f"model {model_id!r} is not a SystemOne model")
    _debug(f"[systemone] route: {original_model!r} → {model_id} | endpoint={endpoint}")

    # ── Validation du format SystemOne (doc TypeSafe) ──
    # `state` : string non-vide OU objet non-vide, relayé tel quel vers
    # l'amont (passthrough — le proxy ne valide pas plus strict que
    # opencode.ai ; stringifier un dict ici casserait l'évaluation amont).
    _state = body.get("state")
    if isinstance(_state, str):
        _state_ok = bool(_state.strip())
    elif isinstance(_state, dict):
        _state_ok = bool(_state)
    else:
        _state_ok = False
    if not _state_ok:
        return _openai_error(400, "missing required field: 'state' (string or object)")
    questions = body.get("questions")
    if not isinstance(questions, dict) or not questions:
        return _openai_error(400, "missing required field: 'questions' (non-empty object)")
    for qid, q in questions.items():
        if not isinstance(q, dict) or q.get("type") not in ("noul", "choice", "score"):
            return _openai_error(
                400,
                f"questions[{qid!r}].type must be one of 'noul', 'choice', 'score'",
            )

    body = dict(body)
    body["model"] = model_id

    is_free = model_id.endswith("-free")
    # Paid Jev avec équivalent free → free-first comme les jambes chat
    # (`_has_free_leg` + `_resolve_free_model`, ex. jev-1.13 → jev-1.13-free).
    # Repli paid UNIQUEMENT si fallback-payant autorisé (strict_free OFF) ;
    # strict_free ON → erreur free relayée, zéro jambe paid (refus).
    free_first_model = None
    if not is_free:
        try:
            if _has_free_leg(model_id):
                free_first_model = _resolve_free_model(model_id)
        except Exception:
            free_first_model = None
        if not free_first_model or free_first_model == model_id:
            free_first_model = None
    free_headers = {"Authorization": "Bearer public", "Content-Type": "application/json"}
    if is_free:
        headers = dict(free_headers)
        account_alias = ""
    elif free_first_model:
        # Clé payante acquise au repli uniquement (pas de conso au succès free).
        headers = None
        account_alias = ""
    else:
        try:
            entry = get_next_api_key()
        except AllKeysPausedError:
            return _openai_error(503, "All API keys exhausted. Check your billing.")
        except Exception as e:
            _debug(f"[systemone] ✗ no usable key: {type(e).__name__}: {e}")
            return _openai_error(503, "All API keys exhausted. Check your billing.")
        headers = {"Authorization": f"Bearer {entry.get('api_key', API_KEY)}", "Content-Type": "application/json"}
        account_alias = _alias_for_key(entry.get("api_key", ""))

    _log(
        f"→ {original_model!r} → {model_id} | systemone | free={is_free} | free_first={free_first_model!r} | "
        f"ip={client_ip}"
    )

    free_status_before_paid = None
    if free_first_model:
        # ── Jambe free d'abord (paid jev) ──────────────────────────
        free_body = dict(body)
        free_body["model"] = free_first_model
        try:
            free_resp = await _systemone_free_via_pool(
                endpoint, free_body, dict(free_headers), forced_pool=None, req_id=req_id
            )
            free_err = None
        except UpstreamError as e:
            free_resp, free_err = None, e
        try:
            free_status_before_paid = (
                int(getattr(free_resp, "status_code", 0) or (free_err.status_code if free_err else 0)) or 0
            )
        except Exception:
            free_status_before_paid = 0
        if free_resp is not None and free_status_before_paid == 200:
            try:
                data = _json_loads(free_resp.content)
            except Exception:
                await _log_and_save_error(
                    req_id,
                    free_first_model,
                    original_model,
                    start_time,
                    502,
                    "Upstream returned non-JSON response",
                    "openai",
                    False,
                    "none",
                    "none",
                    client_ip,
                    "",
                    [],
                    request_body=request_body,
                    response_body={"error": "non-JSON upstream"},
                    free_status=200,
                    paid_status=None,
                )
                return _openai_error(502, "Upstream returned non-JSON response")
            usage = data.get("usage", {}) if isinstance(data, dict) else {}
            req_in = int(usage.get("input_tokens", 0) or 0)
            req_out = int(usage.get("output_tokens", 0) or 0)
            await _save_and_log_request(
                req_id,
                free_first_model,
                original_model,
                start_time,
                req_in,
                req_out,
                0,
                "openai",
                False,
                "none",
                "none",
                client_ip,
                "",
                [],
                request_body=request_body,
                response_body=data,
                free_status=200,
                paid_status=None,
            )
            _update_token_usage(free_first_model, req_in, req_out, 0)
            return JSONResponse(status_code=200, content=data)
        # Échec free : refus (strict_free, zéro paid) ou repli paid.
        try:
            _fallback_ctx_push(req_id, free_first_model, free_status_before_paid or 502)
        except Exception:
            pass
        if IP_ROTATION.get("strict_free", False):
            try:
                _log_fallback(req_id, "free→refuse", free_first_model, free_status_before_paid or 502, model_id)
            except Exception:
                pass
            if free_resp is not None:
                try:
                    err_content = _json_loads(free_resp.content)
                except Exception:
                    try:
                        err_content = {"error": (free_resp.text or "")[:500]}
                    except Exception:
                        err_content = {"error": f"upstream status {free_status_before_paid}"}
                _ra_headers = {}
                try:
                    _ra_raw = (
                        ((free_resp.headers.get("retry-after", "") or "").strip())
                        if getattr(free_resp, "headers", None)
                        else ""
                    )
                except Exception:
                    _ra_raw = ""
                if _ra_raw:
                    _ra_ok = False
                    try:
                        if 0 < float(_ra_raw) <= 86400:
                            _ra_ok = True
                    except (TypeError, ValueError):
                        try:
                            _ra_dt = email.utils.parsedate_to_datetime(_ra_raw)
                            if _ra_dt is not None and _ra_dt.timestamp() > time.time():
                                _ra_ok = True
                        except Exception:
                            _ra_ok = False
                    if _ra_ok:
                        _ra_headers = {"Retry-After": _ra_raw}
                await _log_and_save_error(
                    req_id,
                    free_first_model,
                    original_model,
                    start_time,
                    free_status_before_paid or 502,
                    (getattr(free_resp, "text", "") or "")[:2000],
                    "openai",
                    False,
                    "none",
                    "none",
                    client_ip,
                    "",
                    [],
                    request_body=request_body,
                    response_body=err_content if isinstance(err_content, dict) else {"error": str(err_content)[:2000]},
                    free_status=free_status_before_paid or 502,
                    paid_status=None,
                )
                return JSONResponse(
                    status_code=free_status_before_paid or 502,
                    content=err_content,
                    headers=_ra_headers or None,
                )
            await _log_and_save_error(
                req_id,
                free_first_model,
                original_model,
                start_time,
                (free_err.status_code if free_err else 502),
                str(free_err or "free leg failed"),
                "openai",
                False,
                "none",
                "none",
                client_ip,
                "",
                [],
                request_body=request_body,
                response_body={"error": str(free_err or "free leg failed")[:2000]},
                free_status=(free_err.status_code if free_err else 502),
                paid_status=None,
            )
            return JSONResponse(
                status_code=(free_err.status_code if free_err else 502),
                content={"error": str(free_err or "free leg failed")},
            )
        try:
            _log_fallback(req_id, "free→paid", free_first_model, free_status_before_paid or 502, model_id)
        except Exception:
            pass
        try:
            entry = get_next_api_key()
        except AllKeysPausedError:
            return _openai_error(503, "All API keys exhausted. Check your billing.")
        except Exception as e:
            _debug(f"[systemone] ✗ no usable key: {type(e).__name__}: {e}")
            return _openai_error(503, "All API keys exhausted. Check your billing.")
        headers = {"Authorization": f"Bearer {entry.get('api_key', API_KEY)}", "Content-Type": "application/json"}
        account_alias = _alias_for_key(entry.get("api_key", ""))

    try:
        if is_free:
            # [Lot 1 parité 429 — Option A] Bearer public VIA tunnel pool
            # (curl_cffi, Bun face) : rotation d'IP + cooldown (modèle, IP)
            # gratuits, au lieu du direct sec. Fallback direct (option B)
            # uniquement si le pool est indispo (proxy_mode fail-closed :
            # jamais de direct quand vpn/socks5 est configuré). forced_pool=None
            # (pas de géo sur systemone) + req_id (ctx fallback persistance).
            resp = await _systemone_free_via_pool(
                endpoint,
                body,
                headers if isinstance(headers, dict) else dict(free_headers),
                forced_pool=None,
                req_id=req_id,
            )
        else:
            resp, headers = await _do_request_with_retry(endpoint, body, headers, "openai")
    except UpstreamError as e:
        await _log_and_save_error(
            req_id,
            model_id,
            original_model,
            start_time,
            e.status_code,
            str(e),
            "openai",
            False,
            "none",
            "none",
            client_ip,
            account_alias,
            [],
            request_body=request_body,
            response_body={"error": str(e)[:2000]},
            free_status=e.status_code if is_free else free_status_before_paid,
            paid_status=None if is_free else e.status_code,
        )
        return JSONResponse(status_code=e.status_code, content={"error": str(e)})
    if not is_free:
        account_alias = _alias_for_key(_key_from_headers(headers, "openai"))

    if resp.status_code != 200:
        try:
            err_text = resp.text
        except Exception:
            err_text = f"upstream status {resp.status_code}"
        await _log_and_save_error(
            req_id,
            model_id,
            original_model,
            start_time,
            resp.status_code,
            err_text,
            "openai",
            False,
            "none",
            "none",
            client_ip,
            account_alias,
            [],
            request_body=request_body,
            response_body={"error": err_text[:2000]},
            free_status=resp.status_code if is_free else free_status_before_paid,
            paid_status=None if is_free else resp.status_code,
        )
        # Relayer le statut amont (402 solde vide, 401/429 quota…) tel quel,
        # avec le corps amont quand il est lisible.
        try:
            err_content = _json_loads(resp.content)
        except Exception:
            err_content = {"error": err_text[:500]}
        # [Lot 1 FIX g] Forward du VRAI Retry-After amont (véridicité : jamais
        # de valeur inventée — omis si absent/invalide). Valide = secondes
        # 0<v<=86400 ou date HTTP future (email.utils déjà importé).
        _ra_headers = {}
        try:
            _ra_raw = ((resp.headers.get("retry-after", "") or "").strip()) if getattr(resp, "headers", None) else ""
        except Exception:
            _ra_raw = ""
        if _ra_raw:
            _ra_ok = False
            try:
                if 0 < float(_ra_raw) <= 86400:
                    _ra_ok = True
            except (TypeError, ValueError):
                try:
                    _ra_dt = email.utils.parsedate_to_datetime(_ra_raw)
                    if _ra_dt is not None and _ra_dt.timestamp() > time.time():
                        _ra_ok = True
                except Exception:
                    _ra_ok = False
            if _ra_ok:
                _ra_headers = {"Retry-After": _ra_raw}
        return JSONResponse(status_code=resp.status_code, content=err_content, headers=_ra_headers or None)

    try:
        data = _json_loads(resp.content)
    except Exception:
        await _log_and_save_error(
            req_id,
            model_id,
            original_model,
            start_time,
            502,
            "Upstream returned non-JSON response",
            "openai",
            False,
            "none",
            "none",
            client_ip,
            account_alias,
            [],
            request_body=request_body,
            response_body={"error": "non-JSON upstream"},
            free_status=502 if is_free else free_status_before_paid,
            paid_status=None if is_free else 502,
        )
        return _openai_error(502, "Upstream returned non-JSON response")

    usage = data.get("usage", {}) if isinstance(data, dict) else {}
    req_in = int(usage.get("input_tokens", 0) or 0)
    req_out = int(usage.get("output_tokens", 0) or 0)
    await _save_and_log_request(
        req_id,
        model_id,
        original_model,
        start_time,
        req_in,
        req_out,
        0,
        "openai",
        False,
        "none",
        "none",
        client_ip,
        account_alias,
        [],
        request_body=request_body,
        response_body=data,
        free_status=200 if is_free else free_status_before_paid,
        paid_status=None if is_free else 200,
    )
    _update_token_usage(model_id, req_in, req_out, 0)
    return JSONResponse(status_code=200, content=data)
