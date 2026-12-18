"""[025 T028] Activité free de la station.

Comptage des requêtes et streams free en cours pour choisir le moment d'une mise à jour.
"""

from __future__ import annotations

from vpn._mixin_base import VpnMixinBase
from vpn._runtime import get_runtime


class VpnActivityMixin(VpnMixinBase):
    """Activité free de la station"""

    def note_free_request(self) -> None:
        """Record free-request activity (used to pick an opportune
        moment for applying a pending update)."""
        rt = get_runtime()
        time = rt.time
        self._last_free_request_at = time.monotonic()

    def note_free_stream_start(self) -> None:
        """Count an open free stream (called by opencode.py when a free
        stream starts). Auto-update must not interrupt live streams ([21])."""
        self._active_free_streams += 1

    def note_free_stream_end(self) -> None:
        """Counterpart of note_free_stream_start — called when a free
        stream closes, in a finally block."""
        if self._active_free_streams > 0:
            self._active_free_streams -= 1
