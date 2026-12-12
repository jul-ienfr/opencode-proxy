#!/usr/bin/env python3
"""Rotation d'egress au niveau du CLI, avec option DEGRESSIVE.

Mode normal : chaque echec consomme une sortie a la meme cadence.
Mode --degressive : la premiere rotation est immediate, puis l'attente
croît (1s, 2s, 4s, 8s, plafond 60s) : agressif au debut quand les IP
fraiches sont nombreuses, calme ensuite pour ne pas bruler le catalogue.

Exemple :
    python scripts/rotate_cli.py --degressive --probe 4
    python scripts/rotate_cli.py --once
"""

from __future__ import annotations

import argparse
import itertools
import json
import subprocess
import sys
import time
import urllib.request

ENDPOINTS = [f"socks5h://127.0.0.1:{p}" for p in range(1080, 1086)]
ENDPOINTS += [f"socks5h://127.0.0.1:{p}" for p in (11080, 11085, 11086, 11087, 11111)]
PROBE_URL = "https://api.ipify.org"


def probe(endpoint: str, timeout: int = 12) -> str:
    try:
        out = subprocess.run(
            ["curl", "-s", "-m", str(timeout), "--socks5-hostname", endpoint.replace("socks5h://", ""), PROBE_URL],
            capture_output=True, text=True, timeout=timeout + 5,
        )
        ip = (out.stdout or "").strip()
        return ip if ip and ip.count(".") == 3 or (ip and ":" in ip) else ""
    except Exception:
        return ""


def wait_degressive(attempt: int, cap: float) -> None:
    delay = min(cap, float(2 ** max(0, attempt - 1)))
    if delay > 0:
        time.sleep(delay)


def wait_flat(attempt: int, cap: float) -> None:
    del attempt
    time.sleep(min(cap, 5.0))


def main() -> int:
    ap = argparse.ArgumentParser(description="Rotation d'egress CLI")
    ap.add_argument("--degressive", action="store_true", help="attente croissante entre tentatives")
    ap.add_argument("--cap", type=float, default=60.0, help="plafond d'attente (s)")
    ap.add_argument("--probe", type=int, default=1, help="sondes par sortie")
    ap.add_argument("--once", action="store_true", help="une seule passe, sans attente")
    args = ap.parse_args()

    picks = []
    for attempt, endpoint in enumerate(itertools.cycle(ENDPOINTS)):
        if attempt >= len(ENDPOINTS) and args.once:
            break
        ip = ""
        for _ in range(max(1, args.probe)):
            ip = probe(endpoint)
            if ip:
                break
        print(json.dumps({"endpoint": endpoint, "ip": ip or None}), flush=True)
        picks.append((endpoint, ip))
        if ip and args.once:
            return 0
        if ip:
            return 0
        if args.once:
            continue
        if args.degressive:
            wait_degressive(attempt + 1, args.cap)
        else:
            wait_flat(attempt + 1, args.cap)
    return 0


if __name__ == "__main__":
    sys.exit(main())
