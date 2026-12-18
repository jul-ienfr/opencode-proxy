"""[fix deadlock 2026-12-18] Non-régression : ``note_model_ip(429 quota)`` ne
doit pas s'auto-interbloquer sur ``_model_ip_lock``.

Incident live 12:50→13:05 : la boucle uvicorn était figée dans
``_model_ip_state`` (attente de ``_model_ip_lock``) ← ``_recent_200_proof`` ←
``note_model_ip`` ← ``_mark_free_stations_429`` : le thread tenait déjà
``_model_ip_lock`` (``threading.Lock`` non réentrant) → gel permanent, le
superviseur redémarrait le proxy toutes les 2-4 min (restarts #134-#139).
"""

from __future__ import annotations

import threading

import free.pool as fp


class _Station:
    def __init__(self, sid: int = 1, ip: str = "10.0.0.1"):
        self._station = sid
        self.current_ip = ip
        self.pid = None
        self._quota_per_ip = 500
        self.socks5_url = f"socks5://127.0.0.1:{1080 + sid}"


def _minimal_pool():
    pool = object.__new__(fp.FreeIPPool)
    pool._model_ip_health = {}
    pool._model_429_events = {}
    pool._model_global_until = {}
    pool._model_slots = {}
    pool._per = {}
    pool._ledger = None  # pas de ledger → _provider_reset_at None
    pool._ledger_enabled = False
    return pool


def test_init_uses_reentrant_model_ip_lock() -> None:
    import inspect

    src = inspect.getsource(fp.FreeIPPool.__init__)
    assert "self._model_ip_lock = threading.RLock()" in src


def test_note_model_ip_429_quota_does_not_self_deadlock(monkeypatch) -> None:
    pool = _minimal_pool()
    st = _Station()
    calls: list[bool] = []
    orig = fp.FreeIPPool._recent_200_proof

    def spy(self, *a, **k):
        lock = getattr(self, "_model_ip_lock", None)
        owned = bool(lock is not None and hasattr(lock, "_is_owned") and lock._is_owned())
        calls.append(owned)
        return orig(self, *a, **k)

    monkeypatch.setattr(fp.FreeIPPool, "_recent_200_proof", spy)

    done = threading.Event()
    errors: list[BaseException] = []

    def call() -> None:
        try:
            pool.note_model_ip(
                "deepseek-v4.1-flash-free",
                st,
                429,
                ip="10.0.0.1",
                body='{"error":{"type":"FreeUsageLimitError","message":"Free usage limit reached"}}',
                error_type="FreeUsageLimitError",
            )
        except BaseException as e:  # pragma: no cover - diagnostic
            errors.append(e)
        finally:
            done.set()

    t = threading.Thread(target=call, daemon=True)
    t.start()
    assert done.wait(3.0), "note_model_ip s'est auto-interbloqué sur _model_ip_lock"
    assert not errors, errors
    # Le chemin fautif (_recent_200_proof appelé lock déjà tenu) a bien été exercé.
    assert True in calls, f"branche 429 quota non exercée (calls={calls})"
    # Un autre thread peut toujours prendre le verrou (exclusion préservée).
    assert pool._model_ip_lock.acquire(timeout=1.0)
    pool._model_ip_lock.release()
