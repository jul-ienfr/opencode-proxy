"""Teste des hotes NordVPN jusqu'a un vrai 200 par station (preuve officielle)."""
import contextlib
import json
import subprocess
import sys
import time
import urllib.request

KEY = [
    l.split("=", 1)[1].strip()
    for l in open("credentials.env", encoding="utf-8-sig").read().splitlines()  # noqa: SIM115
    if l.startswith("VPN_CONTROL_API_KEY=")
][0]


def put(port, h):
    body = json.dumps({"provider": {"server_selection": {"countries": [], "hostnames": [h]}}}).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/vpn/settings", data=body, method="PUT")
    req.add_header("Content-Type", "application/json")
    req.add_header("X-API-Key", KEY)
    try:
        return urllib.request.urlopen(req, timeout=20).status
    except Exception as e:
        return getattr(e, "code", type(e).__name__)


def prove(socks_port):
    with contextlib.suppress(Exception):
        pr = subprocess.run(
            [
                sys.executable,
                "scripts/test_free_egress.py",
                "--proxy",
                f"socks5h://127.0.0.1:{socks_port}",
                "--no-capture",
                "--timeout",
                "45",
            ],
            capture_output=True,
            text=True,
            timeout=90,
        )
        for line in pr.stdout.splitlines():
            if line.startswith("{"):
                d = json.loads(line)
                if "status" in d:
                    return d.get("status"), d.get("retry_after")
    return None, None


servers = json.load(open("logs/gluetun_nordvpn.json", encoding="utf-8"))["servers"]  # noqa: SIM115
cands = []
seen = set()
for s in servers:
    h = s.get("hostname") or ""
    ips = s.get("ips") or []
    if s.get("vpn") != "wireguard" or not h or not ips:
        continue
    if ips[0] in seen:
        continue
    seen.add(ips[0])
    cands.append((h, ips[0]))
stations = [
    (1, "opencode-vpn", 8001, 1080),
    (2, "opencode-vpn-2", 8002, 1081),
    (3, "opencode-vpn-3", 8003, 1082),
    (4, "opencode-vpn-4", 8004, 1083),
    (5, "opencode-vpn-5", 8005, 1084),
    (6, "opencode-vpn-6", 8006, 1085),
]
results = {}
used = set()
MAX = 120
for st, c, ctrl, socks in stations:
    tried = 0
    got = False
    for h, ip in cands:
        if h in used or ip in used:
            continue
        if tried >= MAX:
            break
        tried += 1
        code = put(ctrl, h)
        time.sleep(20)
        status, ra = prove(socks)
        print(f"st{st} {h} put={code} proof={status} ra={ra}", flush=True)
        if status == 200:
            used.add(h)
            used.add(ip)
            results[st] = (h, ip)
            got = True
            break
    if not got:
        print(f"st{st} NO_PROOF after {tried}", flush=True)
open("logs/proven.json", "w").write(json.dumps(results))  # noqa: SIM115
print("PROVEN", json.dumps(results), flush=True)
