"""[025 T023] Proxy runtime des handlers extraits d'opencode.py.

Les corps des handlers sont déplacés verbatim : chaque référence à une
globale de la façade (``_debug``, ``_route_for``, ``app``, …) est liée par un
alias local lu sur ce proxy À L'APPEL. Les monkeypatches de test sur les
globales d'opencode (``monkeypatch.setattr(oc, "_systemone_free_via_pool", …)``)
restent donc actifs, sans import croisé ``app.handlers`` → ``opencode``.
"""

from __future__ import annotations

from typing import Any

_runtime: HandlerRuntime | None = None


class HandlerRuntime:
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


def bind_runtime(runtime: HandlerRuntime) -> None:
    global _runtime
    _runtime = runtime


def get_runtime() -> HandlerRuntime:
    if _runtime is None:
        raise RuntimeError("app.handlers._runtime: bind_runtime() n'a pas été appelé")
    return _runtime


__all__ = ["HandlerRuntime", "bind_runtime", "get_runtime"]
