"""[025 T026 / FR-021] DB writer — boucle d'insertion, _save_request, compteurs.

Extraction mécanique depuis ``opencode.py`` : la boucle ``_db_writer_loop``,
``_save_request``, les compteurs de tokens et l'attribution d'hôte vivent ici ;
``opencode.py`` conserve les alias de ré-export historiques (les tests et la
façade importent ``opencode``).

L'état propre au writer (octets en attente, compteurs de tokens, registres C1)
vit dans ce module. Les objets qui appartiennent au runtime d'``opencode.py``
(connexion sqlite paresseuse, queue asyncio, contextvars de requête, verrous,
callbacks de log) sont injectés via ``WriterRuntime`` lié par ``bind_runtime``.
Importer ce module n'ouvre aucune connexion et ne démarre aucun thread.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from config import MODELS
from dashboard.events import get_event_manager
from observability import db as _app_db

_DB_RAW_SIZE_CAP = _app_db.DB_RAW_SIZE_CAP
_DB_QUEUE_BYTES_MAX: int = 256 * 1024 * 1024
_db_queue_bytes: int = 0

# Alias (PAS une sous-classe) : isinstance fonctionne dans les deux sens.
_DbRowRaw = _app_db.DbRowRaw

# [Étape 2 — O2] registres C1/O2 lus par _save_request (peek sans pop).
_FALLBACK_CTX: dict[str, dict] = {}
_FALLBACK_CTX_MAX = 512
_FALLBACK_CTX_LAST: dict[str, dict] = {}

# Token usage tracking (in-memory, restored from SQLite on startup)
_token_usage: dict[str, dict[str, int]] = {model: {"input": 0, "output": 0, "cache": 0} for model in MODELS}
_token_lock = threading.Lock()


@dataclass(frozen=True)
class WriterRuntime:
    """Seams runtime fournis par la façade, résolus À L'APPEL (patchs tests)."""

    debug: Callable[[str], None]
    log: Callable[[str], None]
    boot_phase: Callable[[str], Any]
    bump_misc_counter: Callable[[str], None]
    conn: Callable[[], Any]
    queue: Callable[[], Any]
    user_agent: Callable[[], str | None]
    free_attempt: Callable[[], dict | None]
    geo_context: Callable[[], dict | None]
    free_ip_pool: Callable[[], Any]
    materialize_row: Callable[[Any], tuple]
    insert_sync: Callable[..., Any]
    execute_batch_sync: Callable[[list], Any]
    commit_lock: Callable[[], Any]
    null_lock: Callable[[], Any]
    db_path: Callable[[], str]
    mark_token_counters_fresh: Callable[[], None]
    restore_token_counters: Callable[[], Callable[[], None]]


_runtime: WriterRuntime | None = None


def bind_runtime(runtime: WriterRuntime) -> None:
    global _runtime
    _runtime = runtime


def _rt() -> WriterRuntime:
    if _runtime is None:
        raise RuntimeError("app.db.writer: bind_runtime() n'a pas été appelé")
    return _runtime


def reset_queue_bytes() -> None:
    """Remet le compteur d'octets en file à zéro (nouvelle boucle event)."""
    global _db_queue_bytes
    _db_queue_bytes = 0


def _db_item_bytes(item) -> int:
    try:
        return _db_row_bytes(item[1]) if item and item[0] == "requests" else 0
    except Exception:
        return 0


def _db_row_bytes(row) -> int:
    """Taille approximative des corps d'une DbRowRaw (cap mémoire queue)."""
    try:
        req = getattr(row, "request_body", None)
        resp = getattr(row, "response_body", None)
        n = 0
        for b in (req, resp):
            if isinstance(b, (str, bytes, bytearray)):
                n += len(b)
            elif b is not None:
                n += 4096
        return n
    except Exception:
        return 0


_HOST_ATTR_MODULE = None


def _host_attribution_module():
    global _HOST_ATTR_MODULE
    if _HOST_ATTR_MODULE is None:
        # Import paresseux : `free/__init__` importe le pool/rotation, qui ne
        # doivent pas être chargés avant la fin de l'import d'opencode.
        from free import host_attribution

        _HOST_ATTR_MODULE = host_attribution
    return _HOST_ATTR_MODULE


def _reset_host_attribution() -> None:
    _host_attribution_module().reset()


def _note_host_attribution(server_host: str | None) -> None:
    _host_attribution_module().note(server_host)


def _host_attribution_snapshot() -> dict[str, float | int]:
    return _host_attribution_module().snapshot()


def _attribute_server_host(
    server_host: str | None,
    station,
    free_model_ip: str | None,
) -> str | None:
    """Resolve the serving hostname from the most reliable available source.

    Priority: explicit value (stream path) → manager ``_current_host`` →
    last measured quality for the same ``(station, egress)``.  Attribution
    must never fall back to the API entry IP: it is not the egress.
    """

    if server_host:
        return str(server_host)
    if not station:
        return None
    try:
        sid = int(getattr(station, "_station", station) or 0)
    except Exception:
        sid = 0
    if sid <= 0:
        return None
    try:
        for manager in getattr(_rt().free_ip_pool(), "_stations", None) or []:
            if int(getattr(manager, "_station", -1)) != sid:
                continue
            host = getattr(manager, "_current_host", None) or getattr(manager, "current_host", None) or None
            if host:
                return str(host)
    except Exception:
        pass
    if free_model_ip:
        try:
            from free.quality import get_quality_registry

            item = get_quality_registry()._items.get((sid, str(free_model_ip)))
            if item is not None and item.server_host:
                return str(item.server_host)
        except Exception:
            pass
    return None


async def _save_request(
    req_id,
    model,
    original_model,
    duration_ms,
    tokens_input,
    tokens_output,
    tokens_cache,
    success=True,
    error=None,
    protocol=None,
    is_stream=False,
    thinking=None,
    effort=None,
    client_ip=None,
    account_alias=None,
    tools=None,
    tools_used=None,
    request_body=None,
    response_body=None,
    free_model_ip=None,
    identity=None,
    geo_country=None,
    geo_blocked=None,
    geo_direct_country=None,
    geo_direct_ip=None,
    geo_via_vpn=None,
    geo_allowed=None,
    station=None,
    # [Étape 2 — O2] jambes fallback corrélées par req_id : passés
    # explicitement par les sites paid (statut upstream), lus sinon depuis
    # le ctx C1 (statut free — peek sans pop, le pop reste à l'émission B1).
    # None = pas de fallback (paid direct ou free direct).
    free_status=None,
    paid_status=None,
    ttfb_ms=None,
    stop_reason=None,
    aborted=False,
    server_host=None,
):
    rt = _rt()
    # [D1 perf] plus de sérialisation inline : tools_json / truncate / redact
    # sont exécutés dans le thread writer (_materialize_db_row). Estimation
    # rapide côté caller uniquement pour ne PAS épingler 10 Mo en queue.
    if request_body is not None and _app_db.quick_body_size(request_body) > _DB_RAW_SIZE_CAP:
        request_body = _app_db.compact_body_stub(request_body)
    if response_body is not None and _app_db.quick_body_size(response_body) > _DB_RAW_SIZE_CAP:
        response_body = _app_db.compact_body_stub(response_body)
    global _db_queue_bytes
    client_user_agent = rt.user_agent()
    # [012 T028] Identifiant de requête client + numéro de tentative, posés par
    # le middleware de retry (None hors middleware). `final_status` est le
    # statut effectif de cette tentative ; la ligne finale d'un client est
    # celle qui porte le plus grand `attempt_no`.
    client_request_id = None
    attempt_no = None
    try:
        from streaming.retry_until_success import attempt_no_var, client_request_id_var

        client_request_id = client_request_id_var.get()
        attempt_no = attempt_no_var.get()
    except Exception:
        pass
    final_status = paid_status if paid_status is not None else free_status
    if final_status is None:
        final_status = 200 if success else 500
    try:
        final_status = int(final_status)
    except (TypeError, ValueError):
        final_status = None
    # Leaf reader for the free-channel stamp: the two writers set
    # _current_free_attempt (IP + identity profile) right before the free
    # request leaves; any save site in the same task picks it up — including
    # paid-fallback rows, which keep the free IP/identity of the attempt.
    if free_model_ip is None or identity is None:
        _attempt = rt.free_attempt()
        if _attempt:
            if free_model_ip is None:
                free_model_ip = _attempt.get("ip") or None
            if identity is None:
                identity = _attempt.get("identity") or None
    # [plan v10 §4 Lot 4] n° de station pour les filtres ?station= dashboard :
    # lu depuis le contextvar free si non fourni explicitement.
    if station is None:
        try:
            _att_st = (rt.free_attempt() or {}).get("station")
            station = int(getattr(_att_st, "_station", 0) or 0) or None
        except Exception:
            station = None
    # [P0.5] Attribution de secours par IP : le ContextVar peut être vide au
    # moment du save (tâche de fond, retry, rotation), mais l'IP qui a servi
    # reste dans l'historique du pool. Sans cela, ~56 % des lignes sont
    # inexploitables pour le diagnostic par station.
    if station is None and free_model_ip:
        try:
            _pool = rt.free_ip_pool()
            _pool_st = _pool.station_for_ip(free_model_ip) if _pool else None
            if _pool_st is not None:
                station = int(getattr(_pool_st, "_station", 0) or 0) or None
        except Exception:
            pass
    # [présélection IP] Hostname du serveur qui a réellement servi : explicite
    # (stream), manager, ou dernière qualité mesurée pour (station, egress).
    server_host = _attribute_server_host(server_host, station, free_model_ip)
    if free_model_ip and station:
        _note_host_attribution(server_host)
    # [30] UTC everywhere - Z suffix
    timestamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    timestamp = _app_db.normalize_timestamp_utc(timestamp)
    # Geo direct extra — pull from ContextVar set by _enforce_geo_gate
    if geo_direct_country is None or geo_direct_ip is None or geo_via_vpn is None or geo_allowed is None:
        try:
            _g = rt.geo_context()
            if _g:
                if geo_direct_country is None:
                    geo_direct_country = _g.get("direct_country")
                if geo_direct_ip is None:
                    geo_direct_ip = _g.get("direct_ip")
                if geo_via_vpn is None:
                    geo_via_vpn = _g.get("via_vpn")
                if geo_allowed is None:
                    _al = _g.get("allowed")
                    if isinstance(_al, list):
                        geo_allowed = ",".join(_al)
                    elif isinstance(_al, str):
                        geo_allowed = _al
                if geo_country is None and _g.get("current_country"):
                    geo_country = _g.get("current_country")
                if geo_blocked is None and _g.get("blocked") is not None:
                    geo_blocked = _g.get("blocked")
        except Exception:
            pass
    # [Étape 2 — O2] persistance free_status/paid_status corrélés par req_id :
    # le push C1 (jambe free, au swap) a déposé {free_model, free_status} dans
    # _FALLBACK_CTX ; le site paid passe paid_status explicitement. Peek ici
    # (SANS pop — le pop one-shot reste à l'émission B1 corrélée). Logging +
    # DB seulement, jamais de body (C0). Aucun changement endpoint/géo (X1-X2).
    if free_status is None:
        try:
            _fb = (_FALLBACK_CTX.get(str(req_id)) or _FALLBACK_CTX_LAST.get(str(req_id))) if req_id else None
            if _fb is not None:
                free_status = _fb.get("free_status")
        except Exception:
            pass
    if free_status is not None or paid_status is not None:
        try:
            rt.debug(
                f"  [fallback] req_id={req_id} persist free_status={free_status} "
                f"paid_status={paid_status} model={model!r}"
            )
        except Exception:
            pass
    # normalize geo_allowed list → string for DB
    if isinstance(geo_allowed, list):
        geo_allowed = ",".join(geo_allowed)
    # [024 T205] Télémétrie à 100 % : ces trois colonnes ne doivent plus
    # rester NULL. `free_status=0` = « pas de jambe free pour cette requête »
    # (les vrais codes 200/400/429/5xx restent ceux de la jambe free) ;
    # `ttfb_ms` d'un non-stream vaut la durée totale ; `stop_reason` a un
    # défaut explicite au lieu de NULL. Normalisation APRÈS le calcul de
    # `final_status` pour ne pas casser le statut effectif de la ligne.
    if free_status is None:
        free_status = 0
    if ttfb_ms is None:
        try:
            ttfb_ms = max(0, int(duration_ms))
        except (TypeError, ValueError):
            ttfb_ms = 0
    if stop_reason is None:
        stop_reason = "end_turn" if success else "error"
    head = (
        req_id,
        timestamp,
        model,
        original_model,
        duration_ms,
        tokens_input,
        tokens_output,
        tokens_cache,
        1 if success else 0,
        error,
        protocol,
        1 if is_stream else 0,
        thinking,
        effort,
        client_ip,
        account_alias,
    )
    tail = (
        client_user_agent,
        free_model_ip,
        identity,
        geo_country,
        geo_blocked,
        geo_direct_country,
        geo_direct_ip,
        1 if geo_via_vpn else 0,
        geo_allowed,
        station,
        free_status,
        paid_status,
        ttfb_ms,
        stop_reason,
        1 if aborted else 0,
        server_host,
        client_request_id,
        attempt_no,
        final_status,
    )
    item = _DbRowRaw(
        head,
        tail,
        request_body=request_body,
        response_body=response_body,
        tools=tools,
        tools_used=tools_used,
    )
    _row_sz = _db_row_bytes(item)
    if _row_sz and _db_queue_bytes + _row_sz > _DB_QUEUE_BYTES_MAX:
        # [P0.7] La queue est bornée en lignes (10 000) mais pas en octets :
        # 10 000 corps de 0,5–2 Mo = plusieurs Go de RSS. On garde la ligne
        # (métadonnées, station, latence) et on jette les corps.
        rt.bump_misc_counter("db_queue_bytes_drop")
        rt.debug(f"  [db] queue bytes cap ({_db_queue_bytes // 1048576} Mo) — corps droppés req_id={req_id}")
        item = _DbRowRaw(
            head,
            tail,
            request_body=None,
            response_body=None,
            tools=tools,
            tools_used=tools_used,
        )
        _row_sz = 0
    queue = rt.queue()
    try:
        queue.put_nowait(("requests", item))
    except asyncio.QueueFull:
        # [Lot 0] compteur d'alerte QueueFull (fallback synchrone — la ligne
        # n'est PAS perdue, elle est insérée hors loop) — signalé au runtime
        # par logging.warning (visible hors DEBUG) + métrique.
        rt.bump_misc_counter("db_queuefull")
        logging.warning(
            "[db] queue full (%d) — fallback synchrone pour req_id=%s",
            queue.qsize(),
            req_id,
        )
        rt.debug(f"  [db] queue full ({queue.qsize()}), fallback synchrone req_id={req_id}")
        try:
            # [D1] matérialisation dans le thread (fallback = même CPU hors loop)
            row = await asyncio.to_thread(rt.materialize_row, item)
            await asyncio.to_thread(rt.insert_sync, *row)
        except Exception as e:
            # [P1-7] Échec du fallback = vraie perte : compteur dédié.
            rt.bump_misc_counter("db_fallback_failed")
            logging.warning("[db] fallback insert FAILED req_id=%s: %s: %s", req_id, type(e).__name__, e)
            rt.debug(f"  [db] fallback insert failed: {e}")
    else:
        _db_queue_bytes += _row_sz
        rt.debug(f"  [db] _save_request: queued req_id={req_id} model={model} success={success} qsize={queue.qsize()}")
    # Notify dashboard SSE clients about the update
    try:
        get_event_manager().publish("stats_updated", {"time": timestamp})
        # Also publish request detail via SSE — reuse original Python objects
        tools_used_deduped = list(dict.fromkeys(tools_used)) if tools_used else []
        get_event_manager().publish(
            "request_completed",
            {
                "id": req_id,
                "timestamp": timestamp,
                "model": model,
                "original_model": original_model,
                "duration_ms": duration_ms,
                "tokens_input": tokens_input,
                "tokens_output": tokens_output,
                "tokens_cache": tokens_cache,
                "success": success,
                "error": error,
                "protocol": protocol,
                "is_stream": is_stream,
                "thinking": thinking,
                "effort": effort,
                "client_ip": client_ip,
                "account_alias": account_alias,
                "free_model_ip": free_model_ip,
                "identity": identity,
                "geo_country": geo_country,
                "geo_blocked": geo_blocked,
                "geo_direct_country": geo_direct_country,
                "geo_direct_ip": geo_direct_ip,
                "geo_via_vpn": bool(geo_via_vpn),
                "geo_allowed": geo_allowed,
                # [Étape 2 — O2] jambes fallback corrélées par req_id (SSE temps réel).
                "free_status": free_status,
                "paid_status": paid_status,
                "tools": tools or [],
                "tools_used": tools_used_deduped,
            },
        )
    except Exception as e:
        rt.debug(f"  ✗ SSE publish failed: {type(e).__name__}: {e}")


def _bump_token_counters_sync(model, timestamp, tokens_input, tokens_output, tokens_cache) -> None:
    """Incrémente l'agrégat quotidien (appelé par le writer, sous lock).

    [Phase 8 plan boot] Le lock est DÉJÀ tenu par execute_batch_sync — on passe
    un no-op lock pour ne pas se verrouiller soi-même (threading.Lock n'est pas
    réentrant). Fail-soft intégral : la comptabilité ne casse jamais l'insertion.
    """
    try:
        date = str(timestamp or "")[:10]
        if len(date) != 10 or model is None:
            return
        rt = _rt()
        _app_db.bump_token_counters(
            rt.conn(),
            rt.null_lock(),
            model=str(model),
            date=date,
            tokens_input=max(0, int(tokens_input or 0)),
            tokens_output=max(0, int(tokens_output or 0)),
            tokens_cache=max(0, int(tokens_cache or 0)),
        )
    except Exception:
        pass


async def _db_writer_loop():
    """Single writer: batches DB inserts from queue, no per-request to_thread."""
    global _db_queue_bytes
    rt = _rt()
    batch: list[tuple] = []
    while True:
        try:
            item = await rt.queue().get()
            _db_queue_bytes = max(0, _db_queue_bytes - _db_item_bytes(item))
            batch.append(item)
            while len(batch) < 32:
                try:
                    nxt = await asyncio.wait_for(rt.queue().get(), timeout=0.05)
                    _db_queue_bytes = max(0, _db_queue_bytes - _db_item_bytes(nxt))
                    batch.append(nxt)
                except TimeoutError:
                    break
            # [plan v10 §14.3.15] si to_thread lève, l'ancien code laissait le
            # batch rempli → ré-exécution des mêmes items au prochain tour
            # (doublons) + task_done décalé. Vidange/tâches dans finally.
            try:
                await asyncio.to_thread(rt.execute_batch_sync, batch)
            finally:
                n_done = len(batch)
                batch = []
                for _ in range(n_done):
                    rt.queue().task_done()
            if n_done >= 32:
                rt.debug(f"  [db] writer batch {n_done} committed")
        except asyncio.CancelledError:
            if batch:
                try:
                    await asyncio.to_thread(rt.execute_batch_sync, batch)
                except Exception:
                    pass
            break
        except Exception as e:
            # [P1-7] Le batch est déjà vidangé (finally) : aucune perte, aucun
            # doublon — mais l'erreur mérite un compteur + warning.
            rt.bump_misc_counter("db_writer_error")
            logging.warning("[db] writer error: %s: %s", type(e).__name__, e)
            rt.debug(f"  [db] writer error: {type(e).__name__}: {e}")
            await asyncio.sleep(0.1)


def _restore_token_counters():
    """Restore in-memory token counters from SQLite on startup.

    Phase 2 chantier boot : lecture sur une connexion dédiée courte (jamais
    la connexion partagée du writer) — le writer peut insérer en parallèle
    et le lock d'écriture n'est jamais tenu pendant le GROUP BY (~6 Go).

    [Phase 8 plan boot] La source est désormais ``token_counters_daily``
    (agrégat par modèle/jour alimenté par le writer) et NON plus un
    ``GROUP BY`` sur les millions de lignes de ``requests`` : quelques
    centaines de lignes, <10 ms. Si la table est encore vide (première base
    migrée), on replie sur l'agrégat historique pour ne pas afficher des
    compteurs à zéro, et le backfill de fond posera les données définitives.
    """
    _ro = None
    rt = _rt()
    try:
        _ro = sqlite3.connect(f"file:{rt.db_path()}?mode=ro", uri=True, timeout=5.0)
        _ro.row_factory = sqlite3.Row
        counts = _app_db.restore_token_counters(_ro)
        total_in, total_out, total_cache = 0, 0, 0
        n_models = 0
        for model, vals in counts.items():
            if model in _token_usage:
                # [audit 2026-10-30] Old rows may contain negative deltas;
                # never restore a negative dashboard counter.
                _vin = max(0, int(vals["input"] or 0))
                _vout = max(0, int(vals["output"] or 0))
                _vcache = max(0, int(vals["cache"] or 0))
                _token_usage[model]["input"] = _vin
                _token_usage[model]["output"] = _vout
                _token_usage[model]["cache"] = _vcache
                rt.debug(f"  [db] restored {model}: in={_vin} out={_vout} cache={_vcache}")
                total_in += _vin
                total_out += _vout
                total_cache += _vcache
                n_models += 1
        if not counts:
            # Première exécution après migration : l'agrégat n'existe pas
            # encore, le backfill de fond le remplira. On prévient l'opérateur
            # plutôt que d'afficher silencieusement des zéros.
            rt.debug("  [db] token_counters_daily vide — backfill de fond requis")
            rt.log("  Token counters: agrégat quotidien en cours de construction (backfill)")
        rt.debug(
            f"  [db] token counters restored: {n_models} models, total in={total_in} out={total_out} "
            f"cache={total_cache}"
        )
        rt.log(f"  Restored token counters for {n_models} models (daily aggregate)")
    except Exception as e:
        rt.debug(f"  [db] restore token counters FAILED: {type(e).__name__}: {e}")
        rt.log(f"  Warning: Could not restore token counters: {e}")
    finally:
        if _ro is not None:
            try:
                _ro.close()
            except Exception:
                pass
        rt.mark_token_counters_fresh()
        rt.boot_phase("token counters restored")


async def _token_counters_backfill_bg() -> None:
    """Fond post-ready : agrège l'historique `requests` UNE fois (Phase 8).

    C'est le seul endroit qui paie le gros ``GROUP BY``, et seulement tant que
    le curseur ``token_backfill_done`` n'est pas posé. Ensuite le writer
    entretient l'agrégat au fil de l'eau et plus aucun scan n'est nécessaire.
    """
    rt = _rt()
    if _app_db.get_meta(rt.conn(), "token_backfill_done") == _app_db.DAY_BUCKET_VERSION:
        return
    try:

        def _run() -> int:
            with rt.commit_lock():
                return _app_db.backfill_token_counters(rt.conn(), rt.null_lock())

        n = await asyncio.to_thread(_run)
        if n:
            rt.debug(f"  [db] token counters backfill: {n} lignes (model,date) agrégées")
            rt.boot_phase("token counters backfill done")
            # Les compteurs en mémoire valent 0 tant que le backfill n'a pas
            # eu lieu : on les rafraîchit depuis l'agrégat tout neuf.
            await asyncio.to_thread(rt.restore_token_counters())
    except Exception as e:
        rt.debug(f"  [db] token counters backfill FAILED: {type(e).__name__}: {e}")


def _restore_token_counters_async() -> None:
    """Lance le restore compteurs en thread daemon (non-bloquant, Phase 2).

    Fallback synchrone si le thread ne peut pas démarrer (sémantique exacte
    conservée). Les compteurs valent 0 le temps du rattrapage — /usage peut
    exposer stale:true via _token_counters_stale.
    """
    target = _rt().restore_token_counters()
    try:
        threading.Thread(target=target, name="token-restore", daemon=True).start()
    except Exception:
        target()
