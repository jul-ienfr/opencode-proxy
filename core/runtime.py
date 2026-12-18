"""[025 T024] Proxy runtime neutre pour les modules extraits.

Un module déplacé (handlers, free engine) garde son corps verbatim : chaque
globale de la façade est liée par un alias local lu sur ce proxy À L'APPEL.
Les monkeypatches de test sur les globales d'opencode restent actifs, sans
import croisé du module extrait vers ``opencode``.
"""

from __future__ import annotations

from typing import Any


class RuntimeProxy:
    """Vue dynamique du namespace de la façade (dict live de ``globals()``)."""

    def __init__(self, namespace: dict[str, Any]):
        self._namespace = namespace

    def __getattr__(self, name: str) -> Any:
        try:
            return self._namespace[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def set(self, name: str, value: Any) -> None:
        self._namespace[name] = value


__all__ = ["RuntimeProxy"]