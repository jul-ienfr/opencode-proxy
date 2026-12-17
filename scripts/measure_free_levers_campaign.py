#!/usr/bin/env python3
"""Campagne de mesure T022 (spec 025, FR-017) : leviers identité/TLS un par un.

Protocole (PLAN_NON_CORRELATION_IP_2026-12-12.md §5.4) :

* trois états mesurés séparément — baseline (0/0), identité seule (1/0),
  TLS seule (0/1) — jamais deux leviers ensemble ;
* deux egress distincts par état, chacun sur une IP neuve (bloc absent du
  ledger du jour), vérifiée avant envoi ;
* Chat **et** Responses sur chaque egress, 200 avec contenu exigé pour les
  deux.

Le script peut d'abord faire tourner les stations WARP de la campagne
(``--rotate``) pour obtenir des /64 frais, puis exécuter les mesures via
``scripts/measure_free_wire.py`` dans un sous-processus par egress (les flags
du levier sont posés dans l'environnement de CE process, jamais dans ``.env``).

Usage :
    python scripts/measure_free_levers_campaign.py --rotate --plan plan.json
    python scripts/measure_free_levers_campaign.py --plan plan.json \
        --out-json resultats.json --out-md tableau.md
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from free.egress_probe import resolve_egress  # noqa: E402
from free.quota_ledger import quota_block  # noqa: E402
from free.warp_rotation import WarpRotator  # noqa: E402

DEFAULT_BASE = "http://localhost:4000"
REGISTRY_DB = ROOT / "logs" / "registry.db"
CONFIG_YAML = ROOT / "config.yaml"

#: Un état = un seul levier actif. Les libellés WARP 1/5 IPv6 reçoivent la
#: version 2.3.0 sous diversité d'identité (HMAC du label) : c'est l'effet du
#: levier que la mesure doit exercer.
STATES = (
    {"name": "baseline", "identity": 0, "tls": 0},
    {"name": "identite", "identity": 1, "tls": 0},
    {"name": "tls", "identity": 0, "tls": 1},
)
EGRESSES = {
    "baseline": (("WARP 4 IPv6", "warp-4", 11087), ("WARP 3 IPv6", "warp-3", 11086)),
    "identite": (("WARP 11 IPv6", "warp-11", 11110), ("WARP 5 IPv6", "warp-5", 11103)),
    "tls": (("WARP 8 IPv6", "warp-8", 11107), ("WARP 9 IPv6", "warp-9", 11108)),
}


def _proxy_url(port: int) -> str:
    return f"socks5h://127.0.0.1:{port}"


def _today() -> str:
    return time.strftime("%Y%m%d", time.gmtime())


def _ledger_blocks_today(db_path: Path = REGISTRY_DB) -> set[str]:
    """Blocs déjà servis aujourd'hui (UTC) — un bloc absent est « neuf »."""
    if not db_path.exists():
        return set()
    blocks: set[str] = set()
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
        try:
            rows = con.execute(
                "SELECT DISTINCT ip FROM quota_buckets WHERE day = ?", (_today(),)
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return set()
    for (raw,) in rows:
        block = quota_block(raw)
        if block:
            blocks.add(block)
    return blocks


def _ledger_row_today(ip: str, db_path: Path = REGISTRY_DB) -> tuple[int, int] | None:
    """(used, successes) du bloc aujourd'hui, ou None si le bloc est neuf."""
    block = quota_block(ip)
    if not block or not db_path.exists():
        return None
    raw = block.split("/")[0].rstrip(":")
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
        try:
            row = con.execute(
                "SELECT COALESCE(SUM(used), 0), COALESCE(SUM(successes), 0) "
                "FROM quota_buckets WHERE day = ? AND ip = ?",
                (_today(), raw),
            ).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    if not row or (int(row[0] or 0) == 0 and int(row[1] or 0) == 0):
        return None
    return int(row[0] or 0), int(row[1] or 0)


def _config_warp_rows() -> list[dict]:
    try:
        import yaml

        data = yaml.safe_load(CONFIG_YAML.read_text(encoding="utf-8")) or {}
    except Exception:
        return []
    rows = (data.get("ip_rotation") or {}).get("socks5_proxies") or []
    return [
        dict(row)
        for row in rows
        if isinstance(row, dict)
        and row.get("managed")
        and row.get("ipv6")
        and row.get("enabled", True)
    ]


def _current_blocks() -> set[str]:
    """Blocs de tous les WARP IPv6 vivants + blocs déjà servis aujourd'hui."""
    blocks = _ledger_blocks_today()
    for row in _config_warp_rows():
        port = int(row.get("port") or 0)
        live = resolve_egress(proxy_url=_proxy_url(port), ipv6=True, timeout_s=8.0) if port else None
        block = quota_block(live or row.get("egress_ip") or "")
        if block:
            blocks.add(block)
    return blocks


def build_plan() -> dict:
    states = []
    for state in STATES:
        egresses = []
        for label, container, port in EGRESSES[state["name"]]:
            live = resolve_egress(proxy_url=_proxy_url(port), ipv6=True, timeout_s=10.0)
            if not live:
                raise RuntimeError(f"egress introuvable pour {label} (port {port})")
            egresses.append(
                {
                    "label": label,
                    "container": container,
                    "port": port,
                    "proxy": _proxy_url(port),
                    "ip": live,
                    "block": quota_block(live) or "",
                }
            )
        states.append({**state, "egresses": egresses})
    return {"date": time.strftime("%Y-%m-%d", time.gmtime()), "states": states}


def _refresh_proxy_egress(base: str) -> dict:
    request = urllib.request.Request(f"{base}/api/vpn/socks5/refresh-egress", method="POST", data=b"{}")
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read().decode("utf-8", "replace"))
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def rotate_plan(plan: dict, *, base: str = DEFAULT_BASE, only: set[str] | None = None) -> dict:
    forbidden = _current_blocks()
    rotator = WarpRotator()
    for state in plan["states"]:
        for egress in state["egresses"]:
            if only and egress["label"] not in only:
                continue
            endpoint = SimpleNamespace(
                label=egress["label"],
                container=egress["container"],
                port=int(egress["port"]),
                ipv6=True,
                egress_ip=egress["ip"],
                block=egress.get("block") or quota_block(egress["ip"]) or "",
                image="caomingjun/warp:latest",
                provider="warp",
                managed=True,
            )
            result = rotator.rotate(endpoint, forbidden_blocks=forbidden)
            print(
                f"[rotate] {egress['label']}: ok={result.ok} {result.old_ip} -> "
                f"{result.new_ip} ({result.reason}, essais={result.attempts})"
            )
            # Même en échec (bloc dupliqué), le conteneur tourne sur la
            # dernière IP observée : on la garde pour ne pas figer le plan.
            if result.new_ip:
                egress["ip"] = result.new_ip
                egress["block"] = result.block or quota_block(result.new_ip) or ""
                if egress["block"]:
                    forbidden.add(egress["block"])
            refresh = _refresh_proxy_egress(base)
            print(f"[refresh-egress] {egress['label']} ok={refresh.get('ok')}")
    return plan


def _run_measure(egress: dict, state: dict, *, timeout: float) -> dict:
    env = os.environ.copy()
    env["OPENCODE_FREE_IDENTITY_DIVERSITY"] = "1" if state["identity"] else "0"
    env["OPENCODE_FREE_TLS_DIVERSITY"] = "1" if state["tls"] else "0"
    env["PYTHONIOENCODING"] = "utf-8"
    tmp = ROOT / "logs" / f"measure_levers_{state['name']}_{egress['container']}.json"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    if tmp.exists():
        tmp.unlink()
    cmd = [
        sys.executable,
        str(ROOT / "scripts" / "measure_free_wire.py"),
        "--proxy",
        egress["proxy"],
        "--label",
        egress["label"],
        "--ip",
        egress["ip"],
        "--timeout",
        str(timeout),
        "--json-out",
        str(tmp),
    ]
    started = time.monotonic()
    proc = subprocess.run(
        cmd,
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout * 3 + 60,
        check=False,
    )
    duration = round(time.monotonic() - started, 1)
    result: dict = {}
    if tmp.exists():
        try:
            result = json.loads(tmp.read_text(encoding="utf-8"))
        except Exception as exc:
            result = {"error": f"json illisible: {exc}"}
    return {
        "state": state["name"],
        "identity": state["identity"],
        "tls": state["tls"],
        "egress": egress,
        "exit_code": proc.returncode,
        "duration_s": duration,
        "result": result,
        "stdout": (proc.stdout or "").strip(),
        "stderr": (proc.stderr or "").strip()[-500:],
    }


def _verdict(row: dict) -> str:
    result = row.get("result") or {}
    protocols = {item.get("protocol"): item for item in result.get("protocols") or []}
    chat = protocols.get("chat") or {}
    responses = protocols.get("responses") or {}
    if result.get("ok") and chat.get("ok") and responses.get("ok"):
        return "VALIDÉ"
    return "ÉCHEC"


def _markdown(plan: dict, rows: list[dict]) -> str:
    lines = [
        "| État (identité/TLS) | Egress | IP de sortie | Version | Chat | Responses | Verdict |",
        "|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        egress = row["egress"]
        result = row.get("result") or {}
        protocols = {item.get("protocol"): item for item in result.get("protocols") or []}
        chat = protocols.get("chat") or {}
        responses = protocols.get("responses") or {}
        chat_cell = f"{chat.get('status', 0)} {'contenu' if chat.get('content') else 'vide'}"
        resp_cell = f"{responses.get('status', 0)} {'contenu' if responses.get('content') else 'vide'}"
        lines.append(
            f"| {row['state']} ({row['identity']}/{row['tls']}) | {egress['label']} | "
            f"`{egress['ip']}` | {result.get('version', '?')} | {chat_cell} | {resp_cell} | "
            f"{_verdict(row)} |"
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Campagne de mesure T022 des leviers free")
    parser.add_argument("--plan", default=str(ROOT / "logs" / "measure_levers_plan.json"))
    parser.add_argument("--rotate", action="store_true", help="faire tourner les WARP de la campagne")
    parser.add_argument("--rotate-label", action="append", default=[], help="ne faire tourner que ce label")
    parser.add_argument("--only-label", action="append", default=[], help="ne mesurer que ce label (fusionne avec "
    "--out-json)")
    parser.add_argument("--measure", action="store_true", help="exécuter les mesures (défaut)")
    parser.add_argument("--base", default=DEFAULT_BASE)
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--out-json", default="")
    parser.add_argument("--out-md", default="")
    args = parser.parse_args(argv)
    do_measure = args.measure or not args.rotate

    plan_path = Path(args.plan)
    if plan_path.exists():
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
    else:
        plan = build_plan()
    if args.rotate:
        plan = rotate_plan(plan, base=args.base, only=set(args.rotate_label) or None)
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    if not do_measure:
        return 0

    only_labels = set(args.only_label)
    rows: list[dict] = []
    if only_labels and args.out_json and Path(args.out_json).exists():
        try:
            previous = json.loads(Path(args.out_json).read_text(encoding="utf-8"))
            rows = [row for row in previous.get("rows") or [] if row.get("egress", {}).get("label") not in only_labels]
        except Exception:
            rows = []
    for state in plan["states"]:
        for egress in state["egresses"]:
            if only_labels and egress["label"] not in only_labels:
                continue
            ledger_before = _ledger_row_today(egress["ip"])
            row = _run_measure(egress, state, timeout=args.timeout)
            row["ledger_before"] = ledger_before
            row["fresh_before"] = ledger_before is None
            rows.append(row)
            print(
                f"[measure] {state['name']:8} {egress['label']:14} {egress['ip']:32} "
                f"fresh={row['fresh_before']} exit={row['exit_code']} {_verdict(row)}"
            )

    payload = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "protocol": "baseline -> identite -> TLS, un levier à la fois, 2 IP neuves/état, Chat + Responses",
        "plan": plan,
        "rows": rows,
        "all_ok": all(_verdict(row) == "VALIDÉ" for row in rows),
        "all_fresh": all(row["fresh_before"] for row in rows),
    }
    table = _markdown(plan, rows)
    print()
    print(table)
    if args.out_json:
        out = Path(args.out_json)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.out_md:
        out = Path(args.out_md)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(table, encoding="utf-8")
    return 0 if payload["all_ok"] and payload["all_fresh"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
