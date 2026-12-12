"""Resolve the control-plane layer shared by NordVPN station boot and repair."""

from pathlib import Path


def control_plane_overlay(root: str | Path, station: int) -> Path | None:
    """Use the versioned overlay; accept the old logs path for legacy installs."""
    if not 1 <= station <= 6:
        return None
    root = Path(root)
    filename = f"compose-control-plane-{station}.yml"
    for directory in (root / "deploy" / "compose", root / "logs"):
        candidate = directory / filename
        if candidate.is_file():
            return candidate
    return None
