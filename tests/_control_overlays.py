"""[P1.D/025, INV-6] Harnais partagé : overlays control-plane nominaux.

Les stations 1..6 exigent leur overlay (erreur explicite sinon). Les
harnais qui composent un ``docker-compose.yml`` temporaire doivent donc
fournir les six overlays versionnés nominaux, sinon le manager/binder
échoue avant tout docker — exactement le garde-fou voulu.
"""

from __future__ import annotations

from pathlib import Path


def seed_control_overlays(root: str | Path) -> None:
    """Crée les 6 overlays nominaux sous ``deploy/compose/`` si absents."""
    base = Path(root)
    for station in range(1, 7):
        path = base / "deploy" / "compose" / f"compose-control-plane-{station}.yml"
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_text("services: {}\n", encoding="utf-8")


__all__ = ["seed_control_overlays"]
