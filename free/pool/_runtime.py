"""[025 T028] Proxy runtime des mixins extraits de ``free.pool``.

Les méthodes déplacées dans ``free/pool/*_mixin.py`` lisent les globales du
paquet ``free.pool`` À L'APPEL via ce proxy : les monkeypatches de test sur
``free.pool.<nom>`` (``_yaml_get``, ``_reserve_allows``, quotas, helpers…)
restent actifs, sans import circulaire à l'import.
"""

from __future__ import annotations

import sys
from typing import Any


class PoolRuntime:
    """Vue dynamique du namespace de ``free.pool`` (résolue à l'appel)."""

    def __getattr__(self, name: str) -> Any:
        module = sys.modules.get("free.pool")
        if module is None:
            raise AttributeError(name)
        try:
            return getattr(module, name)
        except AttributeError as exc:
            raise AttributeError(name) from exc

    def set(self, name: str, value: Any) -> None:
        module = sys.modules.get("free.pool")
        if module is None:
            raise RuntimeError("free.pool n'est pas importé")
        setattr(module, name, value)


_runtime = PoolRuntime()


def get_runtime() -> PoolRuntime:
    return _runtime


__all__ = ["PoolRuntime", "get_runtime"]
