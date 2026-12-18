"""[025 T024] Runtime partagé de l'orchestration free extraite.

Chaque module ``free/engine*.py`` lit ses globales de façade via ce proxy à
résolution tardive (patchs ``oc.*`` conservés), sans import d'opencode.
"""

from __future__ import annotations

from core.runtime import RuntimeProxy

_runtime: RuntimeProxy | None = None


def bind_runtime(runtime: RuntimeProxy) -> None:
    global _runtime
    _runtime = runtime


def get_runtime() -> RuntimeProxy:
    if _runtime is None:
        raise RuntimeError("free._engine_runtime: bind_runtime() n'a pas été appelé")
    return _runtime


__all__ = ["RuntimeProxy", "bind_runtime", "get_runtime"]