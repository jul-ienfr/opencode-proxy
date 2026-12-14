"""protocol_mapping — SHIM Phase 4 refonte (compatibilité, ne pas étendre).

Domicile canonique : ``app.protocol.mapping`` (déplacement pur, contenu
identique). Ce module re-exporte toute la surface historique
(convertisseurs, caches mutables ``_anthropic_cache`` /
``_redacted_thinking_cache`` — MÊMES objets, état partagé — constantes,
état SSE ; seule ``tiktoken`` — import conditionnel du canonique, jamais
consommée via ce chemin — n'est pas reprise) pour les consommateurs
historiques : ``tests/test_conversion_*``, ``tests/test_tool_*``,
``tests/test_thinking_e2e``…, ``scripts/bench_perf.py``
(façade gelée ADR-006 §5).

Seule limite documentée : les compteurs int rebindés via ``global``
(``_conversion_hits``/``_conversion_misses``) se lisent via
``conversion_cache_stats()`` (aucun lecteur direct en repo).

Suppression prévue Phase 9 après preuve de non-usage (``grep``).
"""

import copy as copy  # noqa: F401  # surface historique (noms importés re-exportés)
import hashlib as hashlib  # noqa: F401
import json as json  # noqa: F401
import re as re  # noqa: F401
import time as time  # noqa: F401
import uuid as uuid  # noqa: F401
from collections import OrderedDict as OrderedDict  # noqa: F401
from typing import Any as Any  # noqa: F401

import orjson as _orjson  # noqa: F401

from app.protocol import (
    mapping as _mapping_facade,  # facade a injection dynamique (globals()[_name]) : invisible pour mypy
)

_HAS_SYNTHETIC_REASONING_KEY = _mapping_facade._HAS_SYNTHETIC_REASONING_KEY  # type: ignore[attr-defined]
_IS_LOCAL_SIG_CACHE_MAX = _mapping_facade._IS_LOCAL_SIG_CACHE_MAX  # type: ignore[attr-defined]
_JSON_LIB = _mapping_facade._JSON_LIB  # type: ignore[attr-defined]
_P_CLASS_BMP = _mapping_facade._P_CLASS_BMP  # type: ignore[attr-defined]
_REDACTED_THINKING_CACHE_MAX = _mapping_facade._REDACTED_THINKING_CACHE_MAX  # type: ignore[attr-defined]
_SCHEMA_PROFILES = _mapping_facade._SCHEMA_PROFILES  # type: ignore[attr-defined]
_TOOL_NAME_MAP_KEY = _mapping_facade._TOOL_NAME_MAP_KEY  # type: ignore[attr-defined]
_TOOL_NAME_RE = _mapping_facade._TOOL_NAME_RE  # type: ignore[attr-defined]
CACHE_REWRITE_MODELS = _mapping_facade.CACHE_REWRITE_MODELS  # type: ignore[attr-defined]
THINKING_MODELS = _mapping_facade.THINKING_MODELS  # type: ignore[attr-defined]
TOOL_NAME_MAX_LEN = _mapping_facade.TOOL_NAME_MAX_LEN  # type: ignore[attr-defined]
ResponsesSseState = _mapping_facade.ResponsesSseState  # type: ignore[attr-defined]
_anthropic_cache = _mapping_facade._anthropic_cache  # type: ignore[attr-defined]
_anthropic_cache_key = _mapping_facade._anthropic_cache_key  # type: ignore[attr-defined]
_anthropic_cache_max = _mapping_facade._anthropic_cache_max  # type: ignore[attr-defined]
_anthropic_to_responses_request = _mapping_facade._anthropic_to_responses_request  # type: ignore[attr-defined]
_cfg_settings = _mapping_facade._cfg_settings  # type: ignore[attr-defined]
_chat_to_responses_request = _mapping_facade._chat_to_responses_request  # type: ignore[attr-defined]
_conversion_epoch = _mapping_facade._conversion_epoch  # type: ignore[attr-defined]
_conversion_hits = _mapping_facade._conversion_hits  # type: ignore[attr-defined]
_conversion_misses = _mapping_facade._conversion_misses  # type: ignore[attr-defined]
_drop_orphan_responses_input = _mapping_facade._drop_orphan_responses_input  # type: ignore[attr-defined]
_drop_orphan_tool_messages = _mapping_facade._drop_orphan_tool_messages  # type: ignore[attr-defined]
_effort_to_reasoning = _mapping_facade._effort_to_reasoning  # type: ignore[attr-defined]
_encoding = _mapping_facade._encoding  # type: ignore[attr-defined]
_extract_cache_creation_tokens = _mapping_facade._extract_cache_creation_tokens  # type: ignore[attr-defined]
_extract_cache_tokens = _mapping_facade._extract_cache_tokens  # type: ignore[attr-defined]
_extract_text = _mapping_facade._extract_text  # type: ignore[attr-defined]
_find_split_point = _mapping_facade._find_split_point  # type: ignore[attr-defined]
_inverse_tool_name_lookup = _mapping_facade._inverse_tool_name_lookup  # type: ignore[attr-defined]
_is_local_sig_cache = _mapping_facade._is_local_sig_cache  # type: ignore[attr-defined]
_is_local_signature = _mapping_facade._is_local_signature  # type: ignore[attr-defined]
_json_dumps = _mapping_facade._json_dumps  # type: ignore[attr-defined]
_json_dumps_str = _mapping_facade._json_dumps_str  # type: ignore[attr-defined]
_json_loads = _mapping_facade._json_loads  # type: ignore[attr-defined]
_local_signature = _mapping_facade._local_signature  # type: ignore[attr-defined]
_looks_encrypted_reasoning = _mapping_facade._looks_encrypted_reasoning  # type: ignore[attr-defined]
_normalize_tool_schema = _mapping_facade._normalize_tool_schema  # type: ignore[attr-defined]
_orig_anthropic_to_openai = _mapping_facade._orig_anthropic_to_openai  # type: ignore[attr-defined]
_reasoning_seen_ids = _mapping_facade._reasoning_seen_ids  # type: ignore[attr-defined]
_redacted_thinking_cache = _mapping_facade._redacted_thinking_cache  # type: ignore[attr-defined]
_register_defensive_short = _mapping_facade._register_defensive_short  # type: ignore[attr-defined]
_remap_responses_history_names = _mapping_facade._remap_responses_history_names  # type: ignore[attr-defined]
_remap_responses_tool_choice = _mapping_facade._remap_responses_tool_choice  # type: ignore[attr-defined]
_resolve_schema_profile = _mapping_facade._resolve_schema_profile  # type: ignore[attr-defined]
_responses_sse_to_chat_deltas = _mapping_facade._responses_sse_to_chat_deltas  # type: ignore[attr-defined]
_responses_to_anthropic_response = _mapping_facade._responses_to_anthropic_response  # type: ignore[attr-defined]
_responses_to_chat_response = _mapping_facade._responses_to_chat_response  # type: ignore[attr-defined]
_responses_tool_cache = _mapping_facade._responses_tool_cache  # type: ignore[attr-defined]
_responses_tool_index_map = _mapping_facade._responses_tool_index_map  # type: ignore[attr-defined]
_restructure_for_cache = _mapping_facade._restructure_for_cache  # type: ignore[attr-defined]
_rewrite_unicode_properties = _mapping_facade._rewrite_unicode_properties  # type: ignore[attr-defined]
_sanitize_native_responses_request = _mapping_facade._sanitize_native_responses_request  # type: ignore[attr-defined]
_short_tool_name = _mapping_facade._short_tool_name  # type: ignore[attr-defined]
_strip_billing_header = _mapping_facade._strip_billing_header  # type: ignore[attr-defined]
_thinking_cfg = _mapping_facade._thinking_cfg  # type: ignore[attr-defined]
anthropic_to_openai = _mapping_facade.anthropic_to_openai  # type: ignore[attr-defined]
anthropic_to_openai_response = _mapping_facade.anthropic_to_openai_response  # type: ignore[attr-defined]
anthropic_to_openai_responses = _mapping_facade.anthropic_to_openai_responses  # type: ignore[attr-defined]
conversion_cache_stats = _mapping_facade.conversion_cache_stats  # type: ignore[attr-defined]
openai_chat_to_responses = _mapping_facade.openai_chat_to_responses  # type: ignore[attr-defined]
openai_responses_to_anthropic = _mapping_facade.openai_responses_to_anthropic  # type: ignore[attr-defined]
openai_to_anthropic = _mapping_facade.openai_to_anthropic  # type: ignore[attr-defined]
openai_to_anthropic_request = _mapping_facade.openai_to_anthropic_request  # type: ignore[attr-defined]
restore_tool_name = _mapping_facade.restore_tool_name  # type: ignore[attr-defined]
sanitize_tool_names = _mapping_facade.sanitize_tool_names  # type: ignore[attr-defined]
strip_synthetic_thinking = _mapping_facade.strip_synthetic_thinking  # type: ignore[attr-defined]

from config import CACHE_MIN_PROMPT_SIZE as CACHE_MIN_PROMPT_SIZE  # noqa: E402,F401
from config import yaml_get as yaml_get  # noqa: E402,F401
from dashboard.display import debug as _debug  # noqa: E402,F401
from dashboard.display import log as _log  # noqa: E402,F401

__all__ = [
    "CACHE_REWRITE_MODELS",
    "ResponsesSseState",
    "THINKING_MODELS",
    "TOOL_NAME_MAX_LEN",
    "_HAS_SYNTHETIC_REASONING_KEY",
    "_JSON_LIB",
    "_IS_LOCAL_SIG_CACHE_MAX",
    "_REDACTED_THINKING_CACHE_MAX",
    "_SCHEMA_PROFILES",
    "_TOOL_NAME_MAP_KEY",
    "_TOOL_NAME_RE",
    "_anthropic_cache",
    "_anthropic_cache_key",
    "_anthropic_cache_max",
    "_anthropic_to_responses_request",
    "_cfg_settings",
    "_chat_to_responses_request",
    "_conversion_epoch",
    "_conversion_hits",
    "_conversion_misses",
    "_drop_orphan_responses_input",
    "_drop_orphan_tool_messages",
    "_effort_to_reasoning",
    "_encoding",
    "_extract_cache_creation_tokens",
    "_extract_cache_tokens",
    "_extract_text",
    "_find_split_point",
    "_inverse_tool_name_lookup",
    "_is_local_sig_cache",
    "_is_local_signature",
    "_json_dumps",
    "_json_dumps_str",
    "_json_loads",
    "_local_signature",
    "_looks_encrypted_reasoning",
    "_normalize_tool_schema",
    "_orig_anthropic_to_openai",
    "_P_CLASS_BMP",
    "_reasoning_seen_ids",
    "_redacted_thinking_cache",
    "_register_defensive_short",
    "_remap_responses_history_names",
    "_remap_responses_tool_choice",
    "_resolve_schema_profile",
    "_rewrite_unicode_properties",
    "_responses_sse_to_chat_deltas",
    "_responses_to_anthropic_response",
    "_responses_to_chat_response",
    "_responses_tool_cache",
    "_responses_tool_index_map",
    "_restructure_for_cache",
    "_sanitize_native_responses_request",
    "_short_tool_name",
    "_strip_billing_header",
    "_thinking_cfg",
    "anthropic_to_openai",
    "anthropic_to_openai_response",
    "anthropic_to_openai_responses",
    "conversion_cache_stats",
    "openai_chat_to_responses",
    "openai_responses_to_anthropic",
    "openai_to_anthropic",
    "openai_to_anthropic_request",
    "restore_tool_name",
    "sanitize_tool_names",
    "strip_synthetic_thinking",
]
