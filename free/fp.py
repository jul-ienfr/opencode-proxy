"""[025 T027 / FR-022] Ponts neutres de la jambe free — aucun import d'opencode.

Les modules ``free/*``, ``dashboard/*`` et ``gui/*`` ne doivent plus importer
``opencode`` (cycle) : cette feuille légère expose les valeurs/outils purs et
des fournisseurs injectés par la façade, résolus À L'APPEL pour préserver les
seams de test historiques (``oc._get_free_fp_kwargs``,
``oc._do_free_request_curl_cffi``).

Contient :
- ``get_free_fp_kwargs`` : délègue au fournisseur lié par ``opencode.py`` ;
- ``get_free_requester`` : même principe pour le requester curl_cffi free ;
- ``official_project_id`` / ``OPENCODE_PROJECT`` : dérivation fidèle du
  ``x-opencode-project`` du client officiel ;
- ``serialize_json_body`` : sérialisation orjson compacte du wire officiel.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Callable
from typing import Any

import orjson as _orjson

from app.protocol.mapping_tools import _HAS_SYNTHETIC_REASONING_KEY, _TOOL_NAME_MAP_KEY

_FPProvider = Callable[[str, tuple, str], tuple[str, "dict | None"]]
_fp_provider: _FPProvider | None = None


def bind_free_fp_provider(provider: _FPProvider) -> None:
    """Lie le fournisseur (version, header_names, egress_ip) -> (impersonate, fp)."""
    global _fp_provider
    _fp_provider = provider


def get_free_fp_kwargs(
    version: str = "", header_names=(), egress_ip: str = ""
) -> tuple[str, dict | None]:
    """(impersonate, fp_override) — provider opencode résolu à l'appel."""
    provider = _fp_provider
    if provider is None:
        raise RuntimeError("free.fp: fournisseur d'empreinte non lié (opencode non chargé)")
    return provider(version, header_names, egress_ip)


_requester_provider: Callable[[], Any] | None = None


def bind_free_requester(provider: Callable[[], Any]) -> None:
    """Lie le résolveur du requester free (curl_cffi) de la façade."""
    global _requester_provider
    _requester_provider = provider


def get_free_requester() -> Any:
    """Requester free (``_do_free_request_curl_cffi``) résolu à l'appel."""
    provider = _requester_provider
    if provider is None:
        raise RuntimeError("free.fp: requester free non lié (opencode non chargé)")
    return provider()


def serialize_json_body(body) -> bytes:
    """Pré-sérialise le corps JSON une seule fois (orjson compact).

    [tool-names ≤64] strip défensif de la clé privée ``_tool_name_map`` et du
    marqueur interne ``_has_synthetic_reasoning_items`` (jamais envoyés à
    l'upstream). Ne mute jamais le dict appelant (copie filtrante seulement
    si une clé privée est présente).
    """
    if isinstance(body, (bytes, bytearray, memoryview)):
        return bytes(body)
    if isinstance(body, dict) and (_TOOL_NAME_MAP_KEY in body or _HAS_SYNTHETIC_REASONING_KEY in body):
        body = {k: v for k, v in body.items() if k != _TOOL_NAME_MAP_KEY and k != _HAS_SYNTHETIC_REASONING_KEY}
    return _orjson.dumps(body)


def official_project_id() -> str:
    """``x-opencode-project`` officiel = ID de projet, PAS une constante.

    Dérivation extraite du binaire 1.18.31 (``Project.resolve``) :
        let F = repo.discover(dir)
        if(!F) return {id: ID.global}                      # hors dépôt git
        let I = readFileString(join(commonDirectory,"opencode"))  # fichier .git/opencode
        let L = (git remote get-url origin → hash) ?? I ?? rootCommit
        return {id: L ?? ID.global}

    Donc : hors dépôt → « global » ; sinon le contenu de
    ``<git-common-dir>/opencode`` s'il existe, à défaut le commit racine.
    """
    import subprocess as _sp

    def _git(*args: str) -> str:
        try:
            r = _sp.run(  # noqa: S603
                ["git", *args],  # noqa: S607
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                creationflags=0x08000000 if os.name == "nt" else 0,
            )
            return r.stdout.strip() if r.returncode == 0 else ""
        except Exception:
            return ""

    with contextlib.suppress(Exception):
        common = _git("rev-parse", "--git-common-dir")
        if common:
            p = common if os.path.isabs(common) else os.path.join(os.getcwd(), common)
            f = os.path.join(p, "opencode")
            if os.path.isfile(f):
                with open(f, encoding="utf-8", errors="replace") as fh:
                    v = fh.read().strip()
                if v:
                    return v
        root = _git("rev-list", "--max-parents=0", "HEAD").splitlines()
        if root and root[0].strip():
            return root[0].strip()
    return "global"


# Résolu une fois au chargement (le client le fait aussi par session) puis
# mémoïsé : pas de `git` sur le chemin chaud d'une requête.
OPENCODE_PROJECT = os.getenv("OPENCODE_PROJECT") or official_project_id()

__all__ = [
    "OPENCODE_PROJECT",
    "bind_free_fp_provider",
    "bind_free_requester",
    "get_free_fp_kwargs",
    "get_free_requester",
    "official_project_id",
    "serialize_json_body",
]
