"""Desired hot VPN settings persisted per station.

The fork applies ``PUT /v1/vpn/settings`` in memory.  A tunnel or loop restart
then falls back to the container environment (original hostname/transport).
This module stores the desired ``type``/``protocol``/``hostname`` so the
watchdog can re-apply it after a restart, without recreating the container.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PATH = ROOT / "logs" / "hot_settings.json"


def load() -> dict[str, dict]:
    try:
        raw = json.loads(PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict] = {}
    for station, value in raw.items():
        if not isinstance(value, dict):
            continue
        hostname = str(value.get("hostname") or "").strip()
        vpn_type = str(value.get("type") or "").strip().lower()
        if not hostname or vpn_type not in ("wireguard", "openvpn"):
            continue
        protocol = str(value.get("protocol") or "").strip().lower() or None
        if vpn_type == "openvpn" and protocol not in ("udp", "tcp"):
            protocol = "udp"
        out[str(station)] = {
            "type": vpn_type,
            "hostname": hostname,
            "protocol": protocol,
        }
    return out


def save(
    station: int,
    vpn_type: str,
    hostname: str,
    protocol: str | None = None,
) -> None:
    station_key = str(int(station))
    hostname = str(hostname or "").strip()
    vpn_type = str(vpn_type or "").strip().lower()
    if not hostname or vpn_type not in ("wireguard", "openvpn"):
        return
    protocol = str(protocol or "").strip().lower() or None
    if vpn_type == "openvpn" and protocol not in ("udp", "tcp"):
        protocol = "udp"
    current = load()
    current[station_key] = {
        "type": vpn_type,
        "hostname": hostname,
        "protocol": protocol if vpn_type == "openvpn" else None,
    }
    PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix="hot_settings-", suffix=".json", dir=str(PATH.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(current, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, PATH)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def settings_body(desired: dict) -> dict:
    """Build the in-place PUT body for a desired entry."""
    vpn_type = str(desired.get("type") or "").strip().lower()
    hostname = str(desired.get("hostname") or "").strip()
    selection: dict[str, object] = {
        "vpn": vpn_type,
        "hostnames": [hostname],
    }
    if vpn_type == "wireguard":
        selection["wireguard"] = {
            "endpoint_ip": "0.0.0.0",  # noqa: S104
            "endpoint_port": 0,
            "public_key": "",
        }
    else:
        protocol = str(desired.get("protocol") or "udp").strip().lower()
        if protocol not in ("udp", "tcp"):
            protocol = "udp"
        selection["openvpn"] = {
            "protocol": protocol,
            "endpoint_ip": "0.0.0.0",  # noqa: S104
            "custom_port": 0,
        }
    return {"type": vpn_type, "provider": {"server_selection": selection}}


__all__ = ["load", "save", "settings_body", "PATH"]
