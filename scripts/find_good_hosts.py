"""Trouve des hotes NordVPN ou tunnel + DNS + opencode.ai:443 fonctionnent."""

import json
import subprocess
import time
import urllib.request

KEY = [
    l.split("=", 1)[1].strip()
    for l in open("credentials.env", encoding="utf-8-sig").read().splitlines()  # noqa: SIM115
    if l.startswith("VPN_CONTROL_API_KEY=")
][0]


def put(port, host):
    body = json.dumps({"provider": {"server_selection": {"countries": [], "hostnames": [host]}}}).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/vpn/settings", data=body, method="PUT")
    req.add_header("Content-Type", "application/json")
    req.add_header("X-API-Key", KEY)
    try:
        return urllib.request.urlopen(req, timeout=15).status
    except Exception as e:
        return getattr(e, "code", type(e).__name__)


def sh(c, cmd, t=25):
    try:
        p = subprocess.run(["docker", "exec", c, "sh", "-c", cmd], capture_output=True, text=True, timeout=t)
        return p.stdout.strip()
    except Exception:
        return ""


def good(c):
    ip = sh(
        c,
        'wget -q -T 8 -O - http://104.16.132.229/cdn-cgi/trace --header="Host: cloudflare.com" 2>/dev/null | grep -m1 '
        '"^ip="',
    )
    dns = sh(c, 'nslookup opencode.ai 2>/dev/null | grep -c "Address: 1"')
    oc = sh(c, "wget -q -T 10 -O /dev/null --no-check-certificate https://opencode.ai/ && echo OK", t=30)
    return bool(ip), (dns in ("1", "2")), ("OK" in oc), ip


d = json.load(open("logs/gluetun_nordvpn.json", encoding="utf-8"))["servers"]  # noqa: SIM115
cands = []
seen = set()
for s in d:
    h = s.get("hostname") or ""
    ips = s.get("ips") or []
    if s.get("vpn") != "wireguard" or not h or not ips:
        continue
    ip = ips[0]
    if ip in seen:
        continue
    seen.add(ip)
    cands.append((h, ip))
targets = [
    (2, "opencode-vpn-2", 8002),
    (3, "opencode-vpn-3", 8003),
    (4, "opencode-vpn-4", 8004),
    (5, "opencode-vpn-5", 8005),
    (6, "opencode-vpn-6", 8006),
]
used = {"af7.nordvpn.com", "187.40.233.45"}
found = {1: ("af7.nordvpn.com", "187.40.233.45")}
MAX = 30
for st, c, port in targets:
    tried = 0
    for host, ip in cands:
        if host in used or ip in used:
            continue
        if tried >= MAX:
            break
        tried += 1
        put(port, host)
        time.sleep(15)
        ipok, dnsok, ocok, real = good(c)
        print("st", st, host, "ip", real or "-", "dns", dnsok, "oc", ocok, flush=True)
        if ipok:
            used.add(ip)
        if ipok and dnsok and ocok:
            used.add(host)
            found[st] = (host, real)
            break
open("logs/found-hosts.json", "w").write(json.dumps(found))  # noqa: SIM115
print("FOUND", json.dumps(found), flush=True)
