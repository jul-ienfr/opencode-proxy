#!/usr/bin/env python3
"""Re-apply persisted hot VPN settings after a tunnel/loop restart.

The fork keeps ``PUT /v1/vpn/settings`` in memory; a tunnel or loop restart
reverts to the container environment (original hostname/transport).  This
watchdog reads the desired settings written by the fresh chain and re-applies
them in place, without recreating or restarting the container.
"""

from __future__ import annotations

import json
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
ENV_PATH = ROOT / "credentials.env"
DESIRED_PATH = ROOT / "logs" / "hot_settings.json"
LOG_PATH = ROOT / "logs" / "hot_settings_watchdog.log"
PORTS = {station: 8000 + station for station in range(1, 7)}
INTERVAL_S = 10.0
GET_TIMEOUT_S = 6.0
PUT_TIMEOUT_S = 75.0


def log(message: str) -> None:
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        with LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(f"{stamp} {message}\n")
    except OSError:
        pass


def api_key() -> str:
    try:
        for line in ENV_PATH.read_text(encoding="utf-8-sig").splitlines():
            if line.strip().startswith("VPN_CONTROL_API_KEY="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


def load_desired() -> dict[str, dict]:
    try:
        from free.hot_settings import load

        return load()
    except Exception as exc:  # noqa: BLE001 - must stay alive
        log(f"desired load failed: {type(exc).__name__}: {str(exc)[:160]}")
        return {}


def settings_body(desired: dict) -> dict:
    from free.hot_settings import settings_body as build

    return build(desired)


def get_settings(port: int, key: str) -> dict:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/vpn/settings",
        headers={"X-API-Key": key},
    )
    with urllib.request.urlopen(request, timeout=GET_TIMEOUT_S) as response:
        payload = json.load(response)
    return payload if isinstance(payload, dict) else {}


def put_settings(port: int, key: str, body: dict) -> str:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/vpn/settings",
        data=json.dumps(body).encode("utf-8"),
        method="PUT",
        headers={
            "Content-Type": "application/json",
            "X-API-Key": key,
        },
    )
    with urllib.request.urlopen(request, timeout=PUT_TIMEOUT_S) as response:
        return response.read(160).decode("utf-8", "replace").strip()


def actual_matches(actual: dict, desired: dict) -> bool:
    if str(actual.get("type") or "").strip().lower() != desired["type"]:
        return False
    selection = (actual.get("provider") or {}).get("server_selection") or {}
    hostnames = selection.get("hostnames") or []
    host = str(hostnames[0] if hostnames else "").strip().lower()
    if host != desired["hostname"].strip().lower():
        return False
    if desired["type"] == "openvpn":
        protocol = str(
            (selection.get("openvpn") or {}).get("protocol") or ""
        ).strip().lower()
        if protocol != (desired.get("protocol") or "udp"):
            return False
    return True


def rotation_in_progress(station: str) -> bool:
    return any((ROOT / "logs").glob(f"fresh_chain_{station}*.lock"))


def main() -> None:
    key = api_key()
    if not key:
        log("no VPN_CONTROL_API_KEY — idle")
        return
    log("started")
    initial = load_desired()
    log(f"tracking {len(initial)} station(s)")
    while True:
        desired_all = load_desired()
        for station, desired in desired_all.items():
            try:
                station_id = int(station)
            except (TypeError, ValueError):
                continue
            port = PORTS.get(station_id)
            if port is None or rotation_in_progress(station):
                continue
            try:
                actual = get_settings(port, key)
            except Exception as exc:  # noqa: BLE001 - a station can be down
                log(f"station {station_id}: settings read failed: {type(exc).__name__}")
                continue
            if actual_matches(actual, desired):
                continue
            try:
                outcome = put_settings(port, key, settings_body(desired))
                log(
                    f"station {station_id}: re-applied {desired['type']} "
                    f"{desired['hostname']} -> {outcome[:120]}"
                )
            except Exception as exc:  # noqa: BLE001 - retry next cycle
                log(
                    f"station {station_id}: re-apply failed: "
                    f"{type(exc).__name__}: {str(exc)[:160]}"
                )
        time.sleep(INTERVAL_S)


if __name__ == "__main__":
    main()
