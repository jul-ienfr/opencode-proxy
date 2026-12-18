#!/usr/bin/env python3
"""Teste le client OFFICIEL sur chaque station, modele gratuit.

Usage: python scripts/cli_probe_stations.py 1 2 3
Chaque station utilise son propre USERPROFILE isole (auth.json copie) et son
proxy HTTP 8887+N. Aucune requete brute : on passe par opencode.exe, donc le
format est exactement celui du client officiel.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXE = ROOT / "_research" / "oc-1.19.3" / "bin" / "opencode.exe"
MODEL = "opencode/deepseek-v4.1-flash-free"
PROMPT = "Réponds uniquement: OK"
TIMEOUT_S = 75


def probe(station: int) -> dict:
    home = ROOT / "logs" / f"oc-cli-s{station}"
    proxy = f"http://127.0.0.1:{8887 + station}"
    env = os.environ.copy()
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["HTTPS_PROXY"] = proxy
    env["HTTP_PROXY"] = proxy
    env.pop("ALL_PROXY", None)
    result: dict = {"station": station, "proxy": proxy}
    log_path = home / ".local" / "share" / "opencode" / "log" / "opencode.log"
    with contextlib.suppress(OSError):
        log_path.unlink()
    try:
        proc = subprocess.run(
            [str(EXE), "run", PROMPT, "--model", MODEL],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=TIMEOUT_S,
        )
        result["exit"] = proc.returncode
        out = (proc.stdout or "") + "\n" + (proc.stderr or "")
    except subprocess.TimeoutExpired as exc:
        result["exit"] = "timeout"
        out = ""
        for part in (exc.stdout, exc.stderr):
            if part:
                out += part.decode() if isinstance(part, bytes) else part
    except OSError as exc:
        result["exit"] = type(exc).__name__
        out = ""

    log_path = home / ".local" / "share" / "opencode" / "log" / "opencode.log"
    log = ""
    with contextlib.suppress(OSError):
        log = log_path.read_text(encoding="utf-8", errors="replace")[-20000:]
    blob = out + "\n" + log

    quota = "Free usage limit reached" in blob
    result["quota_429"] = quota
    m = re.search(r"AI_APICallError: ([^\n\"]+)", blob)
    if m:
        result["error"] = m.group(1)[:160]
    clean = re.sub(r"\x1b\[[0-9;]*m", "", out)
    lines = [line.strip() for line in clean.splitlines() if line.strip()]
    result["stdout_tail"] = " | ".join(lines[-5:])[:200]
    result["said_ok"] = "OK" in clean
    result["ok"] = (not quota) and result["exit"] == 0 and result["said_ok"]
    return result


def main() -> int:
    stations = [int(arg) for arg in sys.argv[1:]] or [1]
    for station in stations:
        result = probe(station)
        print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
