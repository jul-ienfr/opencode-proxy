#!/usr/bin/env python3
"""Bascule officielle du fork sur une station + suivi seconde par seconde.

Usage: python -I scripts/switch_test.py <station> <hostname> [deadline_s]
"""
from __future__ import annotations

import json
import socket
import subprocess
import sys
import time
import urllib.request

STATION = int(sys.argv[1])
HOST = sys.argv[2]
DEADLINE = int(sys.argv[3]) if len(sys.argv) > 3 else 150
CTRL = 8000 + STATION
PROXY = 8887 + STATION


def key() -> str:
    for line in open("credentials.env", encoding="utf-8-sig"):  # noqa: SIM115
        if line.startswith("VPN_CONTROL_API_KEY="):
            return line.split("=", 1)[1].strip()
    raise SystemExit("clé absente")


def call(method: str, path: str, body: dict | None, idem: str = "") -> tuple[int, str]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"http://127.0.0.1:{CTRL}{path}", data=data, method=method)
    req.add_header("X-API-Key", key())
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if idem:
        req.add_header("Idempotency-Key", idem)
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            return resp.status, resp.read().decode()[:400]
    except Exception as exc:  # noqa: BLE001
        return getattr(exc, "code", 0) or 0, f"{type(exc).__name__}: {exc}"


def dns_ok() -> str:
    try:
        return socket.gethostbyname("api.ipify.org")
    except Exception as exc:  # noqa: BLE001
        return f"ERR:{type(exc).__name__}"


def egress() -> str:
    try:
        out = subprocess.run(
            ["curl.exe", "-s", "--max-time", "6", "-x", f"http://127.0.0.1:{PROXY}", "https://api.ipify.org"],
            capture_output=True, text=True, timeout=15,
        ).stdout.strip()
        return out or "-"
    except Exception:  # noqa: BLE001
        return "-"


print("etat avant:", call("GET", "/v1/vpn/state", None)[1][:180], flush=True)
body = {
    "target": {"hostname": HOST},
    "constraints": {},
    "options": {"wait": True, "timeout_s": 120, "verify": {"quorum": 1, "min_sources": 1}},
    "idempotency_key": f"test-{STATION}-{int(time.time())}",
}
t0 = time.time()
code, payload = call("POST", "/v1/vpn/switch", body, idem=body["idempotency_key"])
print(f"switch -> {code} en {time.time()-t0:.1f}s: {payload}", flush=True)
start = time.time()
while time.time() - start < DEADLINE:
    ip = egress()
    print(f"t+{time.time()-start:5.1f}s egress={ip} dns={dns_ok()}", flush=True)
    if ip and ip != "-" and ip[0].isdigit():
        print("OK: tunnel revenu", flush=True)
        sys.exit(0)
    time.sleep(5)
print("ECHEC: pas de sortie apres la bascule", flush=True)
sys.exit(1)
