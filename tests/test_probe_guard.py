"""[2026-11-30] Ne jamais re-sonder une IP dont le 429 est encore actif.

Le gateway renvoie `Retry-After` ~4-5 h. Une sonde toutes les 30 min
**re-armait la fenêtre** : l'IP ne se libérait jamais. C'est la cause du
« 0/6 » persistant alors que les tunnels étaient sains.
"""

from __future__ import annotations

import opencode as oc


class _Ledger:
    def __init__(self, result):
        self.result = result

    def usable(self, ip, model):
        return self.result


class _Pool:
    def __init__(self, result):
        self._result = result

    def _get_ledger(self):
        return _Ledger(self._result)


def test_probe_is_blocked_while_the_429_window_is_active():
    assert (
        oc._free_gate_probe_allowed(
            _Pool((False, "daily-bucket-exhausted")), "1.2.3.4", "m"
        )
        is False
    )
    assert (
        oc._free_gate_probe_allowed(
            _Pool((False, "daily-bucket-reserve")), "1.2.3.4", "m"
        )
        is False
    )


def test_probe_is_allowed_for_an_unproven_ip():
    assert (
        oc._free_gate_probe_allowed(_Pool((False, "unproven")), "1.2.3.4", "m")
        is True
    )
    assert oc._free_gate_probe_allowed(_Pool((True, None)), "1.2.3.4", "m") is True
    assert oc._free_gate_probe_allowed(_Pool((False, "x")), "", "m") is True
