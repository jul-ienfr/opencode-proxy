"""[025 T023] Proxy runtime des handlers extraits d'opencode.py.

Les corps des handlers sont déplacés verbatim : chaque référence à une
globale de la façade (``_debug``, ``_route_for``, ``app``, …) est liée par un
alias local lu sur ce proxy À L'APPEL. Les monkeypatches de test sur les
globales d'opencode restent donc actifs, sans import croisé
``app.handlers`` → ``opencode``. Le proxy est partagé avec ``free/engine``.
"""

from __future__ import annotations

from core.runtime import RuntimeProxy as HandlerRuntime

_runtime: HandlerRuntime | None = None


def bind_runtime(runtime: HandlerRuntime) -> None:
    global _runtime
    _runtime = runtime


def get_runtime() -> HandlerRuntime:
    if _runtime is None:
        raise RuntimeError("app.handlers._runtime: bind_runtime() n'a pas été appelé")
    return _runtime


__all__ = ["HandlerRuntime", "bind_runtime", "get_runtime"]
