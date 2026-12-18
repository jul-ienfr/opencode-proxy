"""
Protocol mapping: Anthropic <-> OpenAI <-> Responses — FAÇADE.

[T213 2026-11-23] Le monolithe historique (6 329 l.) a été découpé en
sous-modules cohérents :

* ``mapping_io``              — socle : orjson/json, ids d'outils stables,
  usage/cache tokens, effort, schémas, cache-control Anthropic ;
* ``mapping_convert``         — conversion Anthropic→OpenAI + cache de
  conversion (hit/miss, LRU borné) ;
* ``mapping_anthropic``       — OpenAI→Anthropic, signatures locales, thinking
  synthétique ;
* ``mapping_responses``       — conversions Responses API ↔ Anthropic ;
* ``mapping_tools``           — sanitize des noms d'outils, scrubbing d'IDs,
  modalités de modèle, défauts d'échantillonnage ;
* ``mapping_relay``           — relais de champs optionnels, remap
  d'historique/outils ;
* ``mapping_responses_request`` — construction des requêtes/réponses
  Responses ↔ Chat/Anthropic ;
* ``mapping_stream``          — streaming Responses (état SSE, emitter).

Le CORPS des fonctions est identique à l'octet près au monolithe d'origine :
seul le découpage change. Cette façade ré-exporte l'intégralité des symboles
pour que les imports existants (``from app.protocol.mapping import X``)
continuent de fonctionner sans aucune modification des appelants.
"""

import sys as _sys
import types as _types

from . import mapping_anthropic as _p_anthropic
from . import mapping_convert as _p_convert
from . import mapping_io as _p_io
from . import mapping_relay as _p_relay
from . import mapping_responses as _p_responses
from . import mapping_responses_request as _p_responses_request
from . import mapping_stream as _p_stream
from . import mapping_tools as _p_tools
from .mapping_anthropic import (  # noqa: F401 — ré-export typé
    _local_signature as _local_signature,
)
from .mapping_anthropic import (
    _responses_part_to_anthropic as _responses_part_to_anthropic,
)
from .mapping_anthropic import (
    anthropic_to_openai_response as anthropic_to_openai_response,
)
from .mapping_anthropic import (
    openai_to_anthropic as openai_to_anthropic,
)
from .mapping_anthropic import (
    openai_to_anthropic_request as openai_to_anthropic_request,
)
from .mapping_anthropic import (
    strip_synthetic_thinking as strip_synthetic_thinking,
)
from .mapping_convert import (  # noqa: F401 — ré-export typé
    anthropic_to_openai as anthropic_to_openai,
)
from .mapping_io import (
    _MAX_COMPLETION_MODELS_DEFAULT as _MAX_COMPLETION_MODELS_DEFAULT,
)

# [025 T030] Ré-exports explicites pour mypy : mêmes objets que la fusion
# dynamique ci-dessous (les sous-modules restent la source unique).
from .mapping_io import (  # noqa: F401 — ré-export typé
    CACHE_REWRITE_MODELS as CACHE_REWRITE_MODELS,
)
from .mapping_io import (
    _drop_orphan_responses_input as _drop_orphan_responses_input,
)
from .mapping_io import (
    _drop_orphan_tool_messages as _drop_orphan_tool_messages,
)
from .mapping_io import (
    _effort_to_reasoning as _effort_to_reasoning,
)
from .mapping_io import (
    _extract_cache_tokens as _extract_cache_tokens,
)
from .mapping_io import (
    _extract_text as _extract_text,
)
from .mapping_io import (
    _json_dumps_str as _json_dumps_str,
)
from .mapping_io import (
    _set_output_token_limit as _set_output_token_limit,
)
from .mapping_io import (
    _wants_max_completion_tokens as _wants_max_completion_tokens,
)
from .mapping_io import (
    anthropic_usage_from_openai as anthropic_usage_from_openai,
)
from .mapping_relay import (  # noqa: F401 — ré-export typé
    _ensure_encrypted_content_include as _ensure_encrypted_content_include,
)
from .mapping_relay import (
    _is_responses_reasoning_model as _is_responses_reasoning_model,
)
from .mapping_relay import (
    _normalize_responses_input_items as _normalize_responses_input_items,
)
from .mapping_relay import (
    _relay_responses_optional_fields as _relay_responses_optional_fields,
)
from .mapping_relay import (
    _relay_responses_storage_fields as _relay_responses_storage_fields,
)
from .mapping_relay import (
    _sanitize_chat_tools as _sanitize_chat_tools,
)
from .mapping_relay import (
    _sanitize_native_responses_request as _sanitize_native_responses_request,
)
from .mapping_relay import (
    _sorted_chat_tools as _sorted_chat_tools,
)
from .mapping_relay import (
    _strip_responses_item_ids as _strip_responses_item_ids,
)
from .mapping_relay import (
    _tool_sort_key as _tool_sort_key,
)
from .mapping_responses import (  # noqa: F401 — ré-export typé
    anthropic_to_openai_responses as anthropic_to_openai_responses,
)
from .mapping_responses import (
    openai_chat_to_responses as openai_chat_to_responses,
)
from .mapping_responses import (
    openai_responses_to_anthropic as openai_responses_to_anthropic,
)
from .mapping_responses_request import (  # noqa: F401 — ré-export typé
    _anthropic_to_responses_request as _anthropic_to_responses_request,
)
from .mapping_responses_request import (
    _chat_to_responses_request as _chat_to_responses_request,
)
from .mapping_responses_request import (
    _responses_to_anthropic_response as _responses_to_anthropic_response,
)
from .mapping_responses_request import (
    _responses_to_chat_response as _responses_to_chat_response,
)
from .mapping_stream import (  # noqa: F401 — ré-export typé
    ResponsesStreamEmitter as ResponsesStreamEmitter,
)
from .mapping_stream import (
    _responses_sse_to_chat_deltas as _responses_sse_to_chat_deltas,
)
from .mapping_stream import (
    responses_stream_events as responses_stream_events,
)
from .mapping_stream import (
    responses_stream_sse as responses_stream_sse,
)
from .mapping_tools import (  # noqa: F401 — ré-export typé
    ensure_deepseek_reasoning as ensure_deepseek_reasoning,
)
from .mapping_tools import (
    restore_tool_name as restore_tool_name,
)

_LIB_PARTS = (
    _p_io,
    _p_convert,
    _p_anthropic,
    _p_responses,
    _p_tools,
    _p_relay,
    _p_responses_request,
    _p_stream,
)

# ── Injection inter-modules ────────────────────────────────────────────────
# Chaque fonction Python résout ses références libres dans les ``__globals__``
# de SON module. Les sous-modules s'appellent mutuellement (souvent en avant :
# ``anthropic_to_openai`` appelle ``filter_empty_anthropic_messages`` défini
# plus loin). On fusionne donc tous les symboles définis par les sous-modules,
# puis on injecte dans chaque module les noms qui lui manquent : les appels
# croisés, forward comme backward, se résolvent alors au runtime sans réécrire
# le corps des fonctions.
#
# Les globals MUTABLES (caches, compteurs) restent définis dans un seul
# sous-module et ne sont jamais réassignés ailleurs (seuls ``_get_encoding`` et
# l'incrément hit/miss utilisent ``global``) : l'objet partagé est injecté par
# référence, donc les mutations restent visibles partout.
_merged: dict = {}
for _part in _LIB_PARTS:
    _merged.update(vars(_part))

for _part in _LIB_PARTS:
    _namespace = vars(_part)
    for _name, _value in _merged.items():
        if _name.startswith("__"):
            continue
        if _name not in _namespace:
            _namespace[_name] = _value

# Ré-export de tous les symboles dans l'espace de noms de la façade.
for _name, _value in _merged.items():
    if _name.startswith("__"):
        continue
    globals()[_name] = _value


class _MappingFacade(_types.ModuleType):
    """Façade de module qui propage les écritures d'attributs aux sous-modules.

    ``monkeypatch.setattr(app.protocol.mapping, "yaml_get", fake)`` (ou tout
    autre patch ciblant la façade, comme les tests le faisaient sur le
    monolithe) doit rester visible par les fonctions des sous-modules : celles-ci
    résolvent leurs références libres dans les ``__globals__`` de LEUR module.
    On répercute donc chaque ``setattr`` sur la façade vers tous les
    sous-modules. Lecture/écriture via le nom de la façade et via un sous-module
    restent ainsi cohérentes.
    """

    def __setattr__(self, name, value):
        super().__setattr__(name, value)
        for _part in _LIB_PARTS:
            setattr(_part, name, value)


_sys.modules[__name__].__class__ = _MappingFacade
