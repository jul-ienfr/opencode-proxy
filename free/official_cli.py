"""Sonde interne via le binaire officiel OpenCode.

[2026-12-15, demande operateur] Le CLI officiel est reactive : le fast path
API (`_official_cli_free_attempt`, borne aux requetes sans outils) et le
contournement 429 l'utilisent de nouveau. Le CLI ne transporte que le
dernier message utilisateur ; une requete agentique (avec `tools`) suit le
chemin HTTP free complet. ``run()`` est aussi utilise par les sondes
internes qui l'appellent directement en code, avec le format *reellement*
client du binaire du depot (_research/oc-*/bin/opencode.exe).

`enabled()` groupe le flag `free.official_cli` (defaut `False` dans le code,
`true` dans config.yaml deploye).
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from core.process import run_hidden

ROOT = Path(__file__).resolve().parent.parent
CLI_CANDIDATES = (
    ROOT
    / "_research"
    / "oc-1.19.3"
    / "bin"
    / "opencode.exe",  # platform-audit: allow binaire officiel du dépôt (adapter)
)


def cli_path() -> Path | None:
    override = os.getenv("OFFICIAL_CLI_PATH", "").strip()
    if override and Path(override).is_file():
        return Path(override)
    for candidate in CLI_CANDIDATES:
        if candidate.is_file():
            return candidate
    return None


def enabled() -> bool:
    raw = os.getenv("FREE_OFFICIAL_CLI", "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    try:
        import yaml

        cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8")) or {}
        return bool((cfg.get("free") or {}).get("official_cli", False))
    except Exception:
        return False


def run(prompt: str, model: str, proxy_port: int, *, timeout_s: float = 120.0,
        station: int | None = None,
        home: str | Path | None = None) -> tuple[int, str]:
    """Émet UNE requête via le client officiel à travers la station donnée.

    Retourne (code, sortie). 0 = le client a répondu sans erreur.
    ``proxy_port`` est le proxy **HTTP** de la station (8887+n), celui qui a
    prouvé le 200 ; le client officiel ne gère pas le SOCKS ``socks5h``.
    Le HOME isolé ``logs/oc-cli-s<station>`` est celui préparé (auth copiée).
    """

    binary = cli_path()
    if binary is None:
        return 127, "official-cli: binaire introuvable"
    if home is None:
        if station is not None:
            candidate = ROOT / "logs" / f"oc-cli-s{int(station)}"
        else:
            candidate = ROOT / "logs" / "oc-cli-home"
        home = candidate if candidate.is_dir() else ROOT / "logs" / "oc-cli-home"
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    # Match the probe that proved the 200: no ALL_PROXY and no NO_PROXY that
    # an empty value could turn into "bypass everything" in the CLI runtime.
    for key in ("ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
        env.pop(key, None)
    # The proxy process carries its own OPENCODE_* secrets (workspace key,
    # paid/free routing). The isolated CLI HOME owns its auth; inheriting the
    # proxy key makes the official client authenticate as the proxy account,
    # which is exactly the identity the upstream refuses.
    for key in list(env):
        if key.startswith("OPENCODE_") or key in ("PROXY", "proxychains4"):
            env.pop(key, None)
    proxy = f"http://127.0.0.1:{int(proxy_port)}"
    env.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "HTTPS_PROXY": proxy,
            "HTTP_PROXY": proxy,
            "https_proxy": proxy,
            "http_proxy": proxy,
        }
    )
    model_arg = str(model or "").strip()
    if model_arg and "/" not in model_arg:
        model_arg = f"opencode/{model_arg}"
    try:
        # Le binaire officiel est un exe console Windows : sans
        # CREATE_NO_WINDOW, chaque requête free qui passe par ce fast path
        # ouvrait une fenêtre MS-DOS visible (jusqu'à timeout_s).
        proc = run_hidden(
            [str(binary), "run", prompt, "--model", model_arg],
            timeout=timeout_s,
            env=env,
            cwd=str(ROOT),
        )
        return int(proc.returncode), (proc.stdout or "") + (proc.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, "official-cli: timeout"
    except Exception as exc:  # pragma: no cover - opérationnel
        return 1, f"official-cli: {type(exc).__name__}: {exc}"
