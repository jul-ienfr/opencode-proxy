#!/usr/bin/env python3
"""PUT /v1/vpn/settings borne : timeout dur + retry, etat `stopping` transitoire."""

import json
import sys
import time
import urllib.request

KEY = [
    l.split("=", 1)[1].strip()
    for l in open("credentials.env", encoding="utf-8-sig").read().splitlines()  # noqa: SIM115
    if l.startswith("VPN_CONTROL_API_KEY=")
][0]


def status(port, t=4):
    req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/vpn/status")
    req.add_header("X-API-Key", KEY)
    try:
        return json.load(urllib.request.urlopen(req, timeout=t)).get("status")
    except Exception:
        return None


def put(port, hostname, country, attempt_timeout=15, tries=5):
    body = json.dumps(
        {"provider": {"server_selection": {"countries": [country] if country else [], "hostnames": [hostname]}}}
    ).encode()
    for i in range(tries):
        for _ in range(3):
            if status(port) == "running":
                break
            time.sleep(2)
        req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/vpn/settings", data=body, method="PUT")
        req.add_header("Content-Type", "application/json")
        req.add_header("X-API-Key", KEY)
        try:
            return urllib.request.urlopen(req, timeout=attempt_timeout).status
        except Exception as e:
            if getattr(e, "code", None):
                return e.code
            time.sleep(3)
    return "timeout-bounded"


if __name__ == "__main__":
    port = int(sys.argv[1])
    print(put(port, sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else ""))
