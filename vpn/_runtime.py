"""[025 T028] Proxy runtime des mixins extraits de ``vpn.manager``.

Les méthodes déplacées dans ``vpn/*_mixin.py`` lisent les globales du module
``vpn.manager`` À L'APPEL via ce proxy : les monkeypatches de test sur
``vpn.manager.<nom>`` (locks, logger, gates auth, shared_state…) restent
actifs, sans import circulaire à l'import.
"""

from __future__ import annotations

import sys
from typing import Any


class ManagerRuntime:
    """Vue dynamique du namespace de ``vpn.manager`` (résolue à l'appel)."""

    def __getattr__(self, name: str) -> Any:
        module = sys.modules.get("vpn.manager")
        if module is None:
            raise AttributeError(name)
        try:
            return getattr(module, name)
        except AttributeError as exc:
            raise AttributeError(name) from exc

    def set(self, name: str, value: Any) -> None:
        module = sys.modules.get("vpn.manager")
        if module is None:
            raise RuntimeError("vpn.manager n'est pas importé")
        setattr(module, name, value)


_runtime = ManagerRuntime()


def get_runtime() -> ManagerRuntime:
    return _runtime


__all__ = ["ManagerRuntime", "get_runtime"]
