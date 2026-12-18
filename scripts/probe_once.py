#!/usr/bin/env python3
"""Un seul probe sur une station, avec le corps 429 complet.

Usage: python -I scripts/probe_once.py <station> <model>
N'envoie qu'une requête, sur l'IP courante de la station (déjà testée).
"""
from __future__ import annotations

import sys

sys.path.insert(0, ".")

from curl_cffi import requests as curl_requests  # noqa: E402

import opencode as oc  # noqa: E402
from free.ip_registry.adapters.probe import ENDPOINT, StationProbe  # noqa: E402

station = int(sys.argv[1])
model = sys.argv[2] if len(sys.argv) > 2 else "deepseek-v4.1-flash-free"
probe = StationProbe(validate_sse=False)
body = probe._wire_bytes(model, "2.4.1")
headers = probe._headers("0.0.0.0", "2.4.1")  # noqa: S104

# L'IP réelle de la station sert de graine d'identité, comme dans le probe.
import subprocess  # noqa: E402

port = 8887 + station
try:
    ip = subprocess.run(
        ["curl.exe", "-s", "--max-time", "6", "-x", f"http://127.0.0.1:{port}", "https://api.ipify.org"],
        capture_output=True, text=True, timeout=15,
    ).stdout.strip()
except Exception:
    ip = ""
print("ip station:", ip, flush=True)
headers = probe._headers(ip or "0.0.0.0", "2.4.1")  # noqa: S104
if len(sys.argv) > 3 and sys.argv[3] == "fresh":
    import random
    import string

    alphabet = string.ascii_letters + string.digits
    fresh = "ses_" + "".join(random.choice(alphabet) for _ in range(20))
    for name in (
        "x-opencode-session",
        "x-opencode-session-id",
        "x-session-affinity",
        "x-session-id",
    ):
        if name in headers:
            headers[name] = fresh
    print("session fraîche:", fresh, flush=True)

impersonate, fp = oc._get_free_fp_kwargs("2.4.1")
kwargs = {}
if impersonate:
    kwargs["impersonate"] = impersonate
if fp:
    kwargs.update(fp)
resp = curl_requests.post(
    ENDPOINT,
    headers=headers,
    content=body,
    proxies={"http": f"socks5h://127.0.0.1:{1079 + station}", "https": f"socks5h://127.0.0.1:{1079 + station}"},
    timeout=45,
    stream=True,
    **kwargs,
)
print("status:", resp.status_code, flush=True)
print("retry-after:", resp.headers.get("retry-after"), flush=True)
text = ""
try:
    text = resp.text
except Exception:
    text = ""
print("body:", text[:600], flush=True)
