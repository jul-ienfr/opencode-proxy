"""[025 T024] Orchestration free : ``_free_wire_body`` extrait d'opencode.py.

Corps déplacé verbatim ; globales liées via ``free._engine_runtime``.
"""

from __future__ import annotations

import contextlib

# ruff: noqa: F821, F841  # noms de la façade injectés par le proxy runtime
from free._engine_runtime import get_runtime


def _free_wire_body(
    body,
    force_stream: bool = False,
    egress_ip: str | None = None,
    version: str | None = None,
):
    rt = get_runtime()
    _AVAILABLE_TOOLS_NOTE = rt._AVAILABLE_TOOLS_NOTE
    _FREE_MAX_OUTPUT_TOKENS = rt._FREE_MAX_OUTPUT_TOKENS
    _FREE_NO_TOOLS_NOTE = rt._FREE_NO_TOOLS_NOTE
    _FREE_SUMMARY_NOTE = rt._FREE_SUMMARY_NOTE
    _conversation_session_id = rt._conversation_session_id
    _debug = rt._debug
    _filter_free_tools = rt._filter_free_tools
    _free_client_tools_note = rt._free_client_tools_note
    _free_ensure_env_block = rt._free_ensure_env_block
    _free_env_block_valid = rt._free_env_block_valid
    _free_filter_exposed_tools = rt._free_filter_exposed_tools
    _free_is_summary_request = rt._free_is_summary_request
    _free_is_title_request = rt._free_is_title_request
    _free_mask_official_prompt = rt._free_mask_official_prompt
    _free_max_client_system_chars = rt._free_max_client_system_chars
    _free_max_client_tools = rt._free_max_client_tools
    _free_max_summary_chars = rt._free_max_summary_chars
    _free_max_wire_bytes = rt._free_max_wire_bytes
    _free_official_placeholder_defs = rt._free_official_placeholder_defs
    _free_session_id = rt._free_session_id
    _free_shim_tool = rt._free_shim_tool
    _free_summary_max_tokens = rt._free_summary_max_tokens
    _free_tool_display_name = rt._free_tool_display_name
    _free_tool_name = rt._free_tool_name
    _has_official_system = rt._has_official_system
    _inject_official_system = rt._inject_official_system
    _log = rt._log
    _official_free_payload = rt._official_free_payload
    _quick_body_size = rt._quick_body_size
    _reorder_client_body = rt._reorder_client_body
    _replace_free_tools_note = rt._replace_free_tools_note
    _sanitize_free_messages = rt._sanitize_free_messages
    _select_free_client_tools = rt._select_free_client_tools
    _sorted_chat_tools = rt._sorted_chat_tools
    _strict_official_chat_body = rt._strict_official_chat_body
    _trim_free_wire_messages = rt._trim_free_wire_messages
    _truncate_summary_middle = rt._truncate_summary_middle
    copy = rt.copy
    """Copie d'envoi jambe free : copie officielle + stream (±prompt_cache_key).

    [2026-10-25] DEUX régimes, mesurés sur le vrai endpoint :
      * corps réduit (peu/pas de tools, pas de prompt système) -> 403
        ``FreeTierError: free tier can only be used from within OpenCode``,
        ou 429 ``FreeUsageLimitError`` ;
      * copie intégrale du client officiel (10 tools + prompt système,
        ordre « model, max_tokens, messages, tools, tool_choice, stream,
        stream_options ») -> 200, sur la MÊME IP, à la même seconde.
    La régression du 23/10 23:17 UTC correspond exactement au durcissement
    de ce gate : l'ancienne mesure (« read seul suffit », 21/10) ne vaut plus.
    On envoie donc la copie figée dans ``free/official_payload.json``
    (capture intégrale du client 1.18.31) dès que le corps n'en porte pas
    déjà la signature ; un corps déjà conforme passe TEL QUEL.

    [2026-10-25 bis] Le gate exige les 10 noms officiels EXACTEMENT (renommer
    ``read`` en ``read_file`` -> refus) mais ACCEPTE des outils en plus
    (10+1 et 10+3 mesurés -> 200). On fusionne donc au lieu de remplacer :
    10 officiels (copie, ordre exact) puis les outils du client dont le nom
    n'est pas officiel. Le function calling des clients tiers survit.

    Ne mute JAMAIS l'entrée (copie défensive quand un patch est requis —
    les appelants réutilisent le même dict sur retries/hedges ; la fonction
    est idempotente). Retourne (wire, stream_forcé_ici) : quand
    stream_forcé_ici est True, l'appelant a basculé un corps non-stream en
    stream:true pour passer le gate et doit LIRE du SSE puis reconstituer
    du JSON (collecteurs ci-dessous).
    """
    if not isinstance(body, dict):
        return body, False
    # [2026-10-30] Plafond de sortie officiel (32000). Voir la constante :
    # Hermes demande 128000 et se fait refuser sur les gros contextes, alors
    # que le harnais DeepSeek (32768) passe. On ne touche qu'a la copie free.
    _clamped = {
        _k: _FREE_MAX_OUTPUT_TOKENS
        for _k in ("max_tokens", "max_completion_tokens", "max_output_tokens")
        if isinstance(body.get(_k), int)
        and not isinstance(body.get(_k), bool)
        and (body.get(_k) or 0) > _FREE_MAX_OUTPUT_TOKENS
    }
    need_clamp = bool(_clamped)
    is_resp = "input" in body
    is_chat = "messages" in body
    if not is_resp and not is_chat:
        return body, False
    if is_chat and _free_is_title_request(body):
        # Petit modèle de titre : copie officielle dédiée, jamais la grille
        # principale (mesuré : 2 477 octets, 0 outil). Le masque s'applique
        # aussi ici (FR-007/INV-1) : le corps titre peut porter le prompt
        # officiel de capture, jamais envoyé tel quel.
        return _free_filter_exposed_tools(_free_mask_official_prompt(body, egress_ip)), False
    if is_chat and not _free_is_summary_request(body):
        _version = str(version or "2.4.1")
        return _strict_official_chat_body(body, _version, egress_ip)
    # [2026-10-29] La porte free refuse certains outils (mesuré : subagent_fork)
    # en renvoyant un faux quota. On les retire de la copie d'envoi, sans
    # toucher au corps client ni aux autres outils.
    _filtered_tools, _removed_tools = _filter_free_tools(body.get("tools"))
    if _removed_tools:
        body = dict(body)
        body["tools"] = _filtered_tools
        _log(f"  [free] outil(s) retiré(s) avant envoi (non autorisés upstream) : "
        f"{', '.join(sorted(set(_removed_tools)))}")
    if is_chat and isinstance(body.get("messages"), list):
        _clean_messages, _changed_messages = _sanitize_free_messages(body["messages"])
        if _changed_messages:
            body = dict(body)
            body["messages"] = _clean_messages
            _log(f"  [free] rôle(s) de message normalisé(s) : {_changed_messages}")
    tools = body.get("tools")
    if isinstance(tools, list):
        if is_chat:
            have = {
                t.get("function", {}).get("name")
                for t in tools
                if isinstance(t, dict) and isinstance(t.get("function"), dict)
            }
        else:
            have = {t.get("name") for t in tools if isinstance(t, dict)}
    else:
        have = set()
    # [V6.2.2] Mesuré le 2026-10-21 contre la passerelle (4 corps, même modèle,
    # même tunnel) : sans outil -> 403 ; `read` seul -> 200 ; `bash` seul -> 403 ;
    # `read` + `bash` -> 200. `bash` n'ajoute donc RIEN de nécessaire : il ne
    # remplace pas `read` et ne change pas le verdict en sa présence. On ne
    # l'injecte plus — moins d'octets, même passage, un shim de moins à
    # maintenir. Le registre peut le réintroduire par configuration si une
    # mesure future le réhabilite.
    _payload = _official_free_payload()
    # [2026-10-25] Règle MESURÉE avec témoins intercalés :
    #   * un prompt système OFFICIEL (1.18.31 ou 2.1.4) + l'outil `read`
    #     -> 200, quels que soient les autres outils ;
    #   * système court/custom + `read`             -> 429 ;
    #   * système officiel SANS `read`              -> 429 ;
    #   * sans système + 10 outils                  -> 429.
    # Donc : prompt officiel reconnu + `read` = signature suffisante. On ne
    # réinjecte PAS la copie v1 quand le client est déjà un client officiel
    # (v1 ou v2) : cela écrasait les outils v2 (shell/execute/subagent…) par
    # des outils que le client ne sait pas exécuter.
    _has_official_sys = _has_official_system(body.get("messages"))
    _signature_ok = bool(_has_official_sys and "read" in have)
    _client_tools = tools if isinstance(tools, list) else []
    _is_summary = bool(is_chat and _free_is_summary_request(body))
    need_tools = is_chat and bool(_payload["tools"]) and not _signature_ok
    need_system = is_chat and isinstance(_payload.get("system"), dict) and not _has_official_sys
    _summary_token_cap = _free_summary_max_tokens() if _is_summary else 0
    need_summary_tokens = bool(_is_summary and _summary_token_cap > 0)
    missing = [n for n in ("read",) if n not in have] if is_resp else []
    # [2026-11-06] Garde <env> : même un corps « signature OK » peut avoir
    # perdu son bloc (prompt officiel recopié sans l'environnement, ou
    # <env> vide en tête). On le vérifie AVANT le retour rapide, sinon la
    # garde ne s'appliquerait jamais au cas où elle sert.
    need_env = bool(is_chat and not _free_env_block_valid(body.get("messages")))
    # [2026-11-06] Le gate refuse `tool_choice: "none"` (mesuré sur le summary).
    # L'ancien code ne le corrigeait que quand il injectait lui-même la grille :
    # un client « signature OK » qui désactive les outils partait avec `none`
    # et prenait un faux quota. On le retire toujours de la copie free.
    need_tc_none = bool(is_chat and body.get("tool_choice") == "none")
    need_stream = force_stream and body.get("stream") is not True
    # [2026-11-01] Le client officiel envoie TOUJOURS stream_options quand il
    # streame. Un client qui pose stream:true sans stream_options avait un
    # corps différent de l'officiel → faux quota possible.
    need_stream_options = bool(
        is_chat
        and body.get("stream") is True
        and "stream_options" not in body
        and isinstance(_payload.get("stream_options"), dict)
    )
    need_key = is_resp and not body.get("prompt_cache_key")
    will_have_tools = bool(tools) or need_tools or bool(missing)
    # Le client v1 pose « auto » dès qu'il a des tools ; le v2 ne le pose pas.
    # On n'ajoute `tool_choice` que quand NOUS injectons la grille, pour ne pas
    # déformer un corps officiel déjà valide. Client sans AUCUN outil : "none",
    # pour que le modèle n'appelle pas le `read` technique qu'on ajoute pour
    # le gate (il ne pourrait pas l'exécuter).
    need_tc = is_chat and need_tools and "tool_choice" not in body
    # Idem pour l'ordre des clés : un corps officiel (signature ok) traverse
    # tel quel, quel que soit son ordre (v2 utilise max_completion_tokens).
    need_order = is_chat and will_have_tools and not _signature_ok
    need_order = bool(need_order or need_stream_options)
    _wire_cap = _free_max_wire_bytes()
    if (
        not missing
        and not need_tools
        and not need_system
        and not need_stream
        and not need_stream_options
        and not need_key
        and not need_tc
        and not need_order
        and not need_clamp
        and not need_summary_tokens
        and not need_env
        and not need_tc_none
    ):
        # [2026-12-12] Corps « signature OK » : rien à reconstruire, mais le
        # prompt officiel qu'il porte peut encore exposer le chemin de la
        # capture. Le masque s'applique avant l'envoi.
        return (
            _free_filter_exposed_tools(_free_mask_official_prompt(body, egress_ip)),
            False,
        )
    wire = dict(body)
    if need_summary_tokens:
        # Le summary Hermes n'a pas de max_tokens ; le gate/officiel en attend
        # un. On plafonne la sortie pour reduire le temps de generation free.
        _existing_max = wire.get("max_tokens")
        if isinstance(_existing_max, int) and not isinstance(_existing_max, bool) and _existing_max > 0:
            wire["max_tokens"] = min(_existing_max, _summary_token_cap)
        else:
            wire["max_tokens"] = _summary_token_cap
        for _max_key in ("max_completion_tokens", "max_output_tokens"):
            _max_val = wire.get(_max_key)
            if isinstance(_max_val, int) and not isinstance(_max_val, bool) and _max_val > _summary_token_cap:
                wire[_max_key] = _summary_token_cap
        wire.setdefault("reasoning_effort", "none")
    if _is_summary:
        # La compaction Hermes peut envoyer 54-96 Ko de transcript. On garde
        # le debut (instructions) et la fin (template), et on coupe le milieu :
        # 5x plus rapide, resume encore structure/usable.
        _max_summary = _free_max_summary_chars()
        if _max_summary > 0 and isinstance(wire.get("messages"), list):
            _new_summary_messages = []
            for _summary_msg in wire["messages"]:
                if (
                    isinstance(_summary_msg, dict)
                    and _summary_msg.get("role") == "user"
                    and isinstance(_summary_msg.get("content"), str)
                    and len(_summary_msg["content"]) > _max_summary
                ):
                    _summary_msg = dict(_summary_msg)
                    _summary_msg["content"] = _truncate_summary_middle(
                        _summary_msg["content"], _max_summary
                    )
                _new_summary_messages.append(_summary_msg)
            wire["messages"] = _new_summary_messages
    if _clamped:
        _clamp_apply = _clamped
        if _is_summary:
            # Le summary a son propre plafond (4096) : ne pas le réécraser
            # avec le plafond général 32000.
            _clamp_apply = {
                k: v
                for k, v in _clamped.items()
                if k not in ("max_tokens", "max_completion_tokens", "max_output_tokens")
            }
        wire.update(_clamp_apply)
        # La copie est superficielle : `ensure_deepseek_reasoning` peut annoter
        # les messages. On isole l'entree client avant de lui passer la liste.
        if isinstance(wire.get("messages"), list):
            wire["messages"] = copy.deepcopy(wire["messages"])
        _debug(
            "  [free] plafond de sortie clampé "
            f"{ {k: body.get(k) for k in _clamped} } -> {_FREE_MAX_OUTPUT_TOKENS} (officiel)"
        )
    if need_tools:
        # [2026-10-30] Le gate free exige la GRILLE OFFICIELLE (les 10 noms
        # mesures : bash, edit, glob, grep, read, skill, task, todowrite,
        # webfetch, write). L'ancien code n'injectait que `read` : Hermes
        # (read_file/terminal/patch...) n'avait aucun nom officiel et prenait
        # un faux quota, alors que le harnais DeepSeek (bash/edit/read/glob/
        # grep/write...) passait. On restaure la fusion documentee : 10
        # officiels devant, puis au plus `free.max_client_tools` outils client
        # (defaut 8) pour ne pas depasser le budget du gate.
        _official_defs = [t for t in (_payload.get("tools") or []) if isinstance(t, dict)]
        _official_names = {_free_tool_name(t) for t in _official_defs}
        _have_official = len(_official_names & have)
        _extras = []
        _gate_allowed_names = []
        _gate_forbidden_names = []
        if not _official_defs:
            # Repli historique si le payload officiel est absent.
            wire["tools"] = list(_client_tools)
            _gate_allowed_names = [_free_tool_display_name(t) for t in _client_tools]
        elif _have_official >= 5:
            # Client deja aligne sur la grille officielle (harnais DeepSeek) :
            # on conserve ses outils tels quels, on ne les remplace pas.
            wire["tools"] = list(_client_tools)
            if "read" not in have:
                _read_def = next(
                    (t for t in _official_defs if _free_tool_name(t) == "read"),
                    None,
                )
                if _read_def is not None:
                    wire["tools"] = [copy.deepcopy(_read_def)] + list(_client_tools)
        else:
            # Grille officielle (noms exiges par le gate) + outils client.
            # Si le client fournit deja un nom officiel (read, bash...), on
            # garde SA definition (schema executable cote client) ; sinon on
            # met un placeholder « ne pas appeler ».
            # Preserver un outil client au nom officiel EXACT (casse comprise) :
            # `Bash` n'est pas `bash`, le gate exige `bash`. On garde alors
            # `Bash` en extra appelable et `bash` en placeholder interdit.
            _client_by_exact_name = {}
            for _client_tool in _client_tools:
                if not isinstance(_client_tool, dict):
                    continue
                _client_fn = _client_tool.get("function")
                if isinstance(_client_fn, dict):
                    _client_by_exact_name[str(_client_fn.get("name") or "").strip()] = _client_tool
            _official_exact_names = {
                str(t.get("function", {}).get("name") or "").strip() for t in _official_defs
            }
            _grid = []
            _preserved_official = []
            _placeholder_official = []
            for _official in _official_defs:
                _name = str(_official.get("function", {}).get("name") or "").strip()
                _client_def = _client_by_exact_name.get(_name)
                if _client_def is not None:
                    _preserved_official.append(_name)
                    _grid.append(copy.deepcopy(_client_def))
                else:
                    _placeholder_official.append(_name)
                    _grid.append(_free_official_placeholder_defs([_official])[0])
            _extras = [
                t
                for t in _client_tools
                if isinstance(t, dict)
                and str((t.get("function") or {}).get("name") or "").strip()
                not in _official_exact_names
            ]
            _extras = _select_free_client_tools(_extras, _free_max_client_tools())
            wire["tools"] = _grid + _extras
            _gate_allowed_names = _preserved_official + [
                _free_tool_display_name(t) for t in _extras
            ]
            _gate_forbidden_names = _placeholder_official
            _log(
                f"  [free] grille officielle injectee ({len(_grid)} outils, "
                f"{len(_placeholder_official)} placeholder(s)) "
                f"+ {len(_extras)} outil(s) client (max {_free_max_client_tools()})"
            )
    elif missing:
        base = list(tools) if isinstance(tools, list) else []
        base.extend(_free_shim_tool(n, is_resp) for n in missing)
        wire["tools"] = base
    if need_system:
        # Prompt officiel en tête (obligatoire pour le gate) + consigne qui
        # limite le modèle aux outils réellement déclarés. Un client sans
        # aucun outil reçoit une note « ne pas appeler » : le gate exige
        # `tool_choice: auto`, pas `none`.
        _note_official = (
            _AVAILABLE_TOOLS_NOTE
            if (_client_tools or _is_summary)
            else _FREE_NO_TOOLS_NOTE
        )
        wire["messages"] = _inject_official_system(wire.get("messages"), _payload["system"], note=_note_official)
    if need_tools and not _signature_ok and _have_official < 5 and (_client_tools or _is_summary):
        # [2026-10-30] Prompt client Hermes = 31 Ko ; le gate free n'a pas le
        # budget. On garde son debut (identite/consignes) et la note finale qui
        # interdit d'appeler les outils officiels de compatibilite.
        _max_sys = _free_max_client_system_chars()
        _messages = wire.get("messages")
        if isinstance(_messages, list):
            _gate_note = (
                _FREE_SUMMARY_NOTE
                if _is_summary
                else _free_client_tools_note(_gate_allowed_names, _gate_forbidden_names)
            )
            _sys_indices = [
                i
                for i, m in enumerate(_messages)
                if isinstance(m, dict) and m.get("role") == "system"
            ]
            _last_sys_idx = _sys_indices[-1] if _sys_indices else -1
            _new_sys_messages = []
            for _sys_idx, _sys_msg in enumerate(_messages):
                if not isinstance(_sys_msg, dict) or _sys_msg.get("role") != "system":
                    _new_sys_messages.append(_sys_msg)
                    continue
                _sys_content = _sys_msg.get("content")
                if _sys_idx == 0:
                    # Le prompt OFFICIEL ne doit JAMAIS etre tronque : c'est la
                    # signature du gate. Un summary Hermes n'a pas de systeme
                    # client ; l'ancien code le coupait a 4 Ko et prenait un
                    # faux 429 (mesure 2026-10-30).
                    _sys_copy = dict(_sys_msg)
                    if _last_sys_idx == 0:
                        _sys_copy["content"] = _replace_free_tools_note(_sys_content or "", _gate_note)  # type: ignore[arg-type]
                    _new_sys_messages.append(_sys_copy)
                    continue
                if _max_sys > 0 and isinstance(_sys_content, str) and len(_sys_content) > _max_sys:
                    _sys_content = _sys_content[:_max_sys].rstrip()
                _sys_copy = dict(_sys_msg)
                _sys_copy["content"] = _replace_free_tools_note(_sys_content or "", _gate_note)  # type: ignore[arg-type]
                _new_sys_messages.append(_sys_copy)
            wire["messages"] = _new_sys_messages
    if is_chat and need_order and not need_tools:
        # Tri ICU de parité v1, uniquement sur des tools fournis par le client :
        # la copie officielle, elle, garde son ordre exact.
        wire["tools"] = _sorted_chat_tools(wire.get("tools") or [])
    if need_tc:
        # Le gate free refuse `tool_choice: none` (mesuré sur le summary).
        # On aligne donc toujours sur l'officiel `auto` ; pour un client sans
        # outil, la note système interdit explicitement tout appel.
        wire["tool_choice"] = "auto"
    if need_key:
        with contextlib.suppress(Exception):
            # Parité options() : promptCacheKey = sessionID de la conversation
            # (meilleur hit-rate que la session globale quand le corps porte
            # un chaînage `conversation` ; repli global sinon).
            _conv = body.get("conversation") if isinstance(body, dict) else None
            wire["prompt_cache_key"] = (
                _conversation_session_id(_conv, egress_ip)
                if isinstance(_conv, str) and _conv
                else _free_session_id(egress_ip)
            )
    forced = False
    if need_stream:
        wire["stream"] = True
        # Le corps officiel porte toujours stream_options (include_usage).
        if "stream_options" not in wire and isinstance(_payload.get("stream_options"), dict):
            wire["stream_options"] = copy.deepcopy(_payload["stream_options"])
        forced = True
    # Client déjà en stream:true mais sans stream_options : aligner sur
    # l'officiel (le gate peut comparer la forme complète).
    if wire.get("stream") is True and "stream_options" not in wire and isinstance(_payload.get("stream_options"), dict):
        wire["stream_options"] = copy.deepcopy(_payload["stream_options"])
    if need_order:
        # [2026-11-04] Client 2.2.5 : `max_completion_tokens`, pas
        # `max_tokens`. On convertit la copie free, jamais le corps client.
        if "max_tokens" in wire and "max_completion_tokens" not in wire:
            wire["max_completion_tokens"] = wire.pop("max_tokens")
        if "max_completion_tokens" not in wire:
            _mt_official = _payload.get("max_completion_tokens") or _payload.get("max_tokens")
            if isinstance(_mt_official, int) and _mt_official > 0:
                wire["max_completion_tokens"] = _mt_official
        wire = _reorder_client_body(wire)
    # [2026-10-31] Le plafond gate s'applique à la COPIE FREE FINALE
    # (system officiel + outils + messages), pas au corps client. L'ancien
    # test comparait `body` AVANT injection : un corps de 80 Ko + 25 Ko
    # d'ossature (105 Ko wire) passait sans trim et se prenait le gate.
    if _wire_cap > 0:
        try:
            _wire_size = _quick_body_size(wire)
        except Exception:
            _wire_size = 0
        if _wire_size > _wire_cap:
            # Hermes rejoue 299 messages (~318 Ko) a chaque tour et prend un
            # 429. On tronque la COPIE free (systemes + outils + fin de
            # l'historique), jamais le corps client.
            wire, _trimmed_messages = _trim_free_wire_messages(wire, _wire_cap)
            if _trimmed_messages:
                _log(
                    f"  [free] historique tronqué pour la jambe free : "
                    f"{_trimmed_messages} message(s) retiré(s) "
                    f"(wire={_wire_size} o, budget {_wire_cap} o)"
                )
    if need_env:
        _env_messages = _free_ensure_env_block(wire.get("messages"))
        if _env_messages is not wire.get("messages"):
            wire = dict(wire)
            wire["messages"] = _env_messages
    if need_tc_none:
        wire.pop("tool_choice", None)
    # ── [ALIGNEMENT 2026-10-20] DeepSeek « thinking mode » ──────────────────
    # L'amont exige que CHAQUE message assistant porte `reasoning_content`,
    # même vide : sans lui, 400 « The `reasoning_content` in the thinking mode
    # must be passed back to the API » (reproduit en production le 2026-10-20,
    # corps de 359 Ko, 24 outils). Le proxy sait faire ce remplissage
    # (`mapping.ensure_deepseek_reasoning`, port de `transform.ts`) mais ne
    # l'appliquait PAS au corps de la jambe free : la règle existait d'un côté
    # de la conversion et pas de l'autre.
    # Invariant préservé : si le client a fourni un `reasoning_content` non
    # vide, il voyage TEL QUEL (vérifié : `_free_wire_body` ne touche pas aux
    # messages au-delà de cette règle).
    try:
        from app.protocol.mapping import ensure_deepseek_reasoning as _ensure_ds_reasoning  # type: ignore[attr-defined]

        _ensure_ds_reasoning(wire.get("messages") or [], str(wire.get("model") or ""))
    except Exception:  # noqa: S110
        pass  # jamais bloquant : un corps sans défaut vaut mieux qu'un 500 local
    # Toute liste d'outils qui part en amont passe par le même filtre, y
    # compris la grille officielle reconstruite pour un summary.
    wire = _free_filter_exposed_tools(wire)
    wire = _free_mask_official_prompt(wire, egress_ip)
    return wire, forced
