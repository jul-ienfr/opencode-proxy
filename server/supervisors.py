"""[025 T025 / FR-020] Superviseurs subprocess : helpers partagés.

Déduplique les vérifications PID de verrou et lancements détachés des
superviseurs fresh-chain et station SLO (ex-``_fresh_chain_supervisor_alive``,
``_ensure_fresh_chain_supervisor``, ``_station_slo_alive``,
``_ensure_station_slo_sampler`` dans ``opencode.py``). Stdlib uniquement
(``server/*`` reste pur, aucun import projet).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path


def lock_pid_alive(lock_path: Path) -> bool:
    """True quand le fichier de verrou pointe sur un PID vivant."""
    try:
        if not lock_path.exists():
            return False
        data = json.loads(lock_path.read_text(encoding="utf-8"))
        pid = int(data.get("pid") or 0)
        if pid <= 0:
            return False
        if sys.platform == "win32":
            # tasklist écrit en page de code OEM : décoder les octets de façon
            # tolérante (le mode UTF-8 de Python ferait échouer text=True).
            r = subprocess.run(  # noqa: S603
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],  # noqa: S607
                capture_output=True,
                timeout=5,
                creationflags=0x08000000,
            )
            out = (r.stdout or b"").decode("mbcs", errors="ignore")
            return str(pid) in out
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def spawn_detached(args: list[str], cwd: str) -> None:
    """Lance un superviseur détaché, sans console visible sous Windows."""
    subprocess.Popen(  # noqa: S603
        list(args),
        cwd=str(cwd),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=0x08000000 if sys.platform == "win32" else 0,
    )


__all__ = ["lock_pid_alive", "spawn_detached"]
