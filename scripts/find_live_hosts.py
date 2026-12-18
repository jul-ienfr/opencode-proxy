"""Trouve des hotes NordVPN dont le tunnel porte reellement du trafic."""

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


def alive(container):
    try:
        p = subprocess.run(
            [
                "docker",
                "exec",
                container,
                "sh",
                "-c",
                'wget -q -T 6 -O - http://104.16.132.229/cdn-cgi/trace --header="Host: cloudflare.com" 2>/dev/null | '
                'grep -m1 '
                '"^ip="',
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        return bool(p.stdout.strip())
    except Exception:
        return False


d = json.load(open("logs/gluetun_nordvpn.json", encoding="utf-8"))["servers"]  # noqa: SIM115
used = {
    "al109.nordvpn.com",
    "al110.nordvpn.com",
    "al111.nordvpn.com",
    "al112.nordvpn.com",
    "al113.nordvpn.com",
    "al114.nordvpn.com",
}
cands = [
    s["hostname"]
    for s in d
    if s.get("vpn") == "wireguard" and (s.get("hostname") or "").startswith("al1") and s["hostname"] not in used
]
targets = [(6, "opencode-vpn-6", 8006)]
i = 0
for st, c, port in targets:
    for host in cands:
        if i >= 40:
            break
        i += 1
        code = put(port, host)
        time.sleep(18)
        ok = alive(c)
        print("st", st, host, "put", code, "alive", ok, flush=True)
        if ok:
            break
print("done")
