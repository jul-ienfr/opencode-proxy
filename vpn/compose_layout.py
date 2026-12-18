"""Resolve the control-plane layer shared by NordVPN station boot and repair."""

from pathlib import Path


class MissingControlPlaneOverlay(FileNotFoundError):
    """Station 1..6 without its control-plane overlay (INV-6)."""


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


def required_control_plane_overlay(root: str | Path, station: int) -> Path:
    """Overlay obligatoire pour les stations 1..6 (FR-014, INV-6).

    Lève une erreur explicite plutôt que de démarrer silencieusement sur
    l'image upstream sans control plane.
    """
    overlay = control_plane_overlay(root, station)
    if overlay is None:
        raise MissingControlPlaneOverlay(
            f"overlay control-plane manquant pour la station {station} "
            f"(compose-control-plane-{station}.yml introuvable sous "
            f"{Path(root) / 'deploy' / 'compose'} ni {Path(root) / 'logs'})"
        )
    return overlay
