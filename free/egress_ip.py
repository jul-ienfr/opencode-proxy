"""Lecture d'IP d'egress — 023 (T030).

Un changement d'IP ne se déclare que sur une adresse globale. Les sentinels et
valeurs de test sont rejetés : le ``live 1.2.3.4`` du 2026-11-17 ne doit plus
libérer une IP prouvée.
"""

from __future__ import annotations

import ipaddress
from collections import Counter
from dataclasses import dataclass, field

#: Valeurs observées dans des lectures dégradées, jamais de vraies IP.
SENTINELS: frozenset[str] = frozenset(
    {
        "",
        "unknown",
        "none",
        "null",
        "0.0.0.0",
        "255.255.255.255",
        "1.2.3.4",
        "127.0.0.1",
        "::",
        "::1",
    }
)


def is_global_ip(value: str) -> bool:
    """True pour une adresse publique plausible, jamais pour un sentinel."""
    raw = str(value or "").strip()
    if raw.lower() in SENTINELS:
        return False
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if addr.is_unspecified or addr.is_loopback or addr.is_link_local:
        return False
    if addr.is_multicast or addr.is_private or addr.is_reserved:
        return False
    if not addr.is_global:
        return False
    return True


@dataclass(frozen=True)
class IpObservation:
    """Une lecture d'IP d'egress par une source (T030)."""

    source: str
    ip: str


@dataclass(frozen=True)
class AgreeVerdict:
    """Verdict de concordance des sources (principe VII : aucune preuve,
    aucun succès — un désaccord ou un sentinel ne promeut jamais)."""

    ok: bool
    ip: str = ""
    reason: str = ""
    counts: dict = field(default_factory=dict)


def agree(observations) -> AgreeVerdict:
    """Promet une IP seulement si des sources concordent sur une globale.

    - sentinel ou non-globale (privée/réservée/loopback…) ⇒ rejet, même si
      toutes les sources disent la même chose (`1.2.3.4` du 2026-11-17) ;
    - sources discordantes (≥ 2 IPs globales distinctes) ⇒ rejet
      `disagreement`, aucune promotion ;
    - une seule IP globale concordante ⇒ `ok=True`, `reason="agreed"`.
    """
    obs = list(observations or [])
    if not obs:
        return AgreeVerdict(ok=False, ip="", reason="no-observations")

    def _ip_of(o):
        try:
            return str(getattr(o, "ip", "") or "").strip()
        except Exception:
            return ""

    ips = [_ip_of(o) for o in obs]
    # Sentinel / non-globale d'abord : une source invalide bloque tout —
    # un sentinel ne peut jamais « écraser » une source valide (023 chaos).
    for raw in ips:
        if not is_global_ip(raw):
            return AgreeVerdict(
                ok=False, ip="", reason=f"rejected-sentinel-or-non-global:{raw!r}",
                counts=dict(Counter(ips)),
            )
    distinct = set(ips)
    if len(distinct) != 1:
        return AgreeVerdict(
            ok=False, ip="", reason="disagreement:" + ",".join(sorted(distinct)),
            counts=dict(Counter(ips)),
        )
    only = ips[0]
    return AgreeVerdict(ok=True, ip=only, reason="agreed", counts=dict(Counter(ips)))
