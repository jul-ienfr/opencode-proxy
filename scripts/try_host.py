#!/usr/bin/env python3
"""PUT borne d'un hote NordVPN puis verification reelle de la sortie.

Usage: python scripts/try_host.py <station 1-6> <hostname> [deadline_s]

Verifie DEUX choses a travers le proxy HTTP de la station :
  1. sortie brute  : CONNECT vers https://1.1.1.1/cdn-cgi/trace (sans DNS)
  2. DNS + sortie  : https://api.ipify.org (resolution via l'echelle DNS)

Aucune requete OpenCode n'est envoyee : le quota gratuit n'est pas touche.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.request


def api_key() -> str:
    for line in open("credentials.env", encoding="utf-8-sig"):  # noqa: SIM115
        if line.startswith("VPN_CONTROL_API_KEY="):
            return line.split("=", 1)[1].strip()
    raise SystemExit("VPN_CONTROL_API_KEY absent de credentials.env")


KEY = api_key()


def put(port: int, hostname: str) -> int | str:
    body = json.dumps(
        {"provider": {"server_selection": {"countries": [], "hostnames": [hostname]}}}
    ).encode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/vpn/settings", data=body, method="PUT"
    )
    req.add_header("Content-Type", "application/json")
    req.add_header("X-API-Key", KEY)
    try:
        return urllib.request.urlopen(req, timeout=20).status
    except Exception as exc:  # noqa: BLE001
        return getattr(exc, "code", None) or type(exc).__name__


def proxy_test(proxy_port: int, url: str, timeout: int = 15) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            [
                "curl",
                "-k",
                "-s",
                "-m",
                str(timeout),
                "-x",
                f"http://127.0.0.1:{proxy_port}",
                "-w",
                "\n%{http_code}",
                url,
            ],
            capture_output=True,
            text=True,
            timeout=timeout + 10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 0, type(exc).__name__
    body = proc.stdout or ""
    parts = body.rsplit("\n", 1)
    code = 0
    text = body
    if len(parts) == 2 and parts[1].strip().isdigit():
        code = int(parts[1].strip())
        text = parts[0]
    return code, text


def wait_proxy(port: int) -> str | None:
    for _ in range(10):
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/vpn/status")
            req.add_header("X-API-Key", KEY)
            status = json.load(urllib.request.urlopen(req, timeout=4)).get("status")
            if status == "running":
                return None
        except Exception:  # noqa: BLE001, S110
            pass
        time.sleep(2)
    return "status indisponible"


def main() -> int:
    station = int(sys.argv[1])
    hostname = sys.argv[2]
    deadline_s = int(sys.argv[3]) if len(sys.argv) > 3 else 100
    control_port = 8000 + station
    proxy_port = 8887 + station

    code = put(control_port, hostname)
    print(f"PUT {hostname} -> {code}", flush=True)
    wait_proxy(control_port)

    start = time.time()
    raw_ip = ""
    dns = 0
    while time.time() - start < deadline_s:
        rcode, text = proxy_test(proxy_port, "https://1.1.1.1/cdn-cgi/trace")
        for line in text.splitlines():
            if line.startswith("ip="):
                raw_ip = line.split("=", 1)[1].strip()
        if rcode == 200 and raw_ip:
            dns, _ = proxy_test(proxy_port, "https://api.ipify.org")
            if dns == 200:
                break
        time.sleep(6)

    result = {
        "station": station,
        "hostname": hostname,
        "raw_ip": raw_ip,
        "dns_status": dns,
        "ok": bool(raw_ip) and dns == 200,
    }
    print(json.dumps(result), flush=True)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
