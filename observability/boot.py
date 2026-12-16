"""[025 T027 / FR-022] Horloge et jalons de boot partagés (module neutre).

Aucun import ``opencode`` ici : la façade importe ``BOOT_T0`` /
``log_boot_phase`` et le tray (``gui/tray.py``) fait de même sans créer de
cycle. ``dashboard.display`` reste importé paresseusement à l'appel.
"""

from __future__ import annotations

import time

BOOT_T0 = time.monotonic()


def log_boot_phase(name: str) -> float:
    """Log un jalon boot + retourne le temps écoulé depuis BOOT_T0."""
    try:
        from dashboard.display import debug as _dbg

        elapsed = time.monotonic() - BOOT_T0
        _dbg(f"  [boot+{elapsed:.1f}s] {name}")
        return elapsed
    except Exception:
        return time.monotonic() - BOOT_T0


__all__ = ["BOOT_T0", "log_boot_phase"]
