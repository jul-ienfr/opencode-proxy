#!/usr/bin/env python3
"""Watchdog des sorties WARP en namespace (ports 19111-19114).

Cloudflare coupe le demon WARP apres plusieurs heures ; le conteneur reste
alors "Up" mais ne tunnelise plus (warp=off, IP de l'hote). Ce watchdog
verifie la sortie reelle et, en cas de panne :
  1. redemarre warp-ns-N (re-enregistrement WARP),
  2. redemarre tinyproxy-ns-N (le netns partage est detache par le restart),
  3. re-verifie que warp=on.

Usage: pythonw scripts/warp_ns_watchdog.py
"""
from __future__ import annotations

import datetime as dt
import subprocess
import sys
import time

PORTS = {1: 19111, 2: 19112, 3: 19113, 4: 19114}
INTERVAL_S = 180
CHECK_TIMEOUT_S = 25
WARP_START_WAIT_S = 60
LOG_PATH = "logs/warp_ns_watchdog.log"
MAX_LOG_BYTES = 5 * 1024 * 1024


def log(message: str) -> None:
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    line = f"{stamp} {message}"
    print(line, flush=True)
    try:
        if _log_size() > MAX_LOG_BYTES:
            with open(LOG_PATH, "w", encoding="utf-8") as handle:
                handle.write("log rotated\n")
        with open(LOG_PATH, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


def _log_size() -> int:
    try:
        import os

        return os.path.getsize(LOG_PATH)
    except OSError:
        return 0


def egress_ok(port: int) -> tuple[bool, str]:
    """True si le proxy sort reellement par WARP (warp=on)."""
    try:
        proc = subprocess.run(
            [
                "curl",
                "-s",
                "-m",
                str(CHECK_TIMEOUT_S),
                "-x",
                f"http://127.0.0.1:{port}",
                "https://www.cloudflare.com/cdn-cgi/trace",
            ],
            capture_output=True,
            text=True,
            timeout=CHECK_TIMEOUT_S + 10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"curl: {type(exc).__name__}"
    body = proc.stdout or ""
    warp = ""
    ip = ""
    for line in body.splitlines():
        if line.startswith("warp="):
            warp = line.split("=", 1)[1].strip()
        elif line.startswith("ip="):
            ip = line.split("=", 1)[1].strip()
    if warp == "on" and ip:
        return True, f"warp=on ip={ip}"
    return False, f"warp={warp or '-'} ip={ip or '-'}"


def restart(name: str, wait_s: int = 0) -> None:
    try:
        subprocess.run(
            ["docker", "restart", name],
            capture_output=True,
            timeout=120,
            check=False,
        )
        log(f"redemarrage {name}")
    except (OSError, subprocess.SubprocessError) as exc:
        log(f"echec redemarrage {name}: {type(exc).__name__}")
        return
    if wait_s > 0:
        time.sleep(wait_s)


def repair(n: int, port: int) -> bool:
    """Repare un namespace et retourne True si la sortie WARP revient."""
    log(f"warp-ns-{n} (port {port}) KO, reparation")
    restart(f"warp-ns-{n}", WARP_START_WAIT_S)
    restart(f"tinyproxy-ns-{n}", 5)
    for attempt in range(1, 4):
        ok, detail = egress_ok(port)
        if ok:
            log(f"warp-ns-{n} repare: {detail}")
            return True
        log(f"warp-ns-{n} toujours KO apres reparation ({attempt}/3): {detail}")
        time.sleep(20)
    return False


def main() -> int:
    log("watchdog WARP demarre")
    while True:
        for n, port in PORTS.items():
            ok, detail = egress_ok(port)
            if ok:
                continue
            repair(n, port)
        time.sleep(INTERVAL_S)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
