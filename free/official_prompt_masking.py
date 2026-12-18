"""Anonymisation du prompt officiel de la jambe free (2026-12-12).

Le corps officiel (``free/official_payload.json``) est une capture faite sur
UNE machine : il contient le chemin de disque du serveur
(``C:\\Users\\<user>\\...``), le nom d'utilisateur et une date figée. Ce même
corps est réinjecté à l'identique pour TOUTES les IP d'egress : le provider
voit alors des centaines d'IP partageant le même chemin et le même
horodatage, preuve directe qu'un seul client est derrière.

Ce module rend le prompt officiel dépendant de l'IP d'egress :

* le bloc ``<env>`` (Working directory / Workspace root folder / Prefer
  ``<tmp>``) est reconstruit avec une racine factice **par IP** ;
* la ligne ``Today's date:`` est régénérée à la date du jour, avec un
  décalage stable par IP ;
* le reste du prompt (marqueur officiel exigé par le gate, skills,
  instructions projet) est conservé tel quel : c'est la signature du gate,
  on n'y touche pas.

Choix : le masquage ne s'applique qu'au **prompt système officiel**. Les
messages du client sont laissés intacts — ils portent le contenu réel de la
conversation, y compris les chemins que l'utilisateur cite. Masquer ces
chemins serait une perte d'information (le modèle ne saurait plus lire les
fichiers dont on parle) et resterait de toute façon visible pour le
provider via le contenu lui-même. Ce vecteur résiduel est documenté dans
``PLAN_NON_CORRELATION_IP_2026-12-12.md``.
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime, timedelta

#: Racine factice servie au provider. Format Unix : le provider n'a aucun
#: chemin Windows à interpréter, et la racine reste stable pour une IP.
ENV_PREFIX = "/workspace/oc-"

#: Bloc ``<env>`` complet du client officiel (capture 2.4.1). On reconstruit
#: ce bloc à l'identique pour ne perdre aucun champ que le gate pourrait lire.
_ENV_BLOCK_RE = re.compile(r"<env>.*?</env>", re.DOTALL)
_ENV_CWD_RE = re.compile(r"<env>\s*Working directory:\s*([^\n<]+)")
_DATE_RE = re.compile(r"Today's date:\s*[^\n]*")

#: Traces de la machine hôte dans le prompt officiel. ``_WIN_USER_PATH_RE``
#: couvre ``C:\Users\julie\Downloads\...`` ; le reste couvre les variantes
#: POSIX (``/home/<user>/...``, ``/Users/<user>/...``).
_WIN_USER_PATH_RE = re.compile(r"[A-Za-z]:[\\/]Users[\\/][^\s`\"'<>|]+(?:[\\/][^\s`\"'<>|]+)*")
_POSIX_USER_PATH_RE = re.compile(r"/(?:home|Users)/[^\s`\"'<>|]+(?:/[^\s`\"'<>|]+)*")

#: Races de dates possibles (± 1 jour). Le décalage est tiré d'un PRNG semé
#: par IP : même IP → même jour (stabilité), IP différentes → jours
#: différents (le provider ne voit plus une date unique pour tout le monde).
_DATE_JITTER_DAYS = (-1, 0, 1)


#: Marqueurs des deux prompts officiels reconnus par le gate
#: (``_has_official_system``). Sert à ne masquer QUE le prompt injecté par le
#: proxy, jamais un message système écrit par le client.
OFFICIAL_MARKERS = (
    "You are opencode, an interactive CLI tool",
    "You are an AI agent running in OpenCode",
)


def is_official_prompt(content) -> bool:
    """Le contenu porte-t-il un prompt officiel du gate ?

    Accepte une chaîne ou une liste de blocs (forme Responses). Un message
    système client ordinaire ne contient aucun marqueur : il reste intact.
    """
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = " ".join(
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        )
    else:
        return False
    return any(marker in text for marker in OFFICIAL_MARKERS)


def _seed_for(ip: str) -> int:
    """Graine stable dérivée de l'IP d'egress (pas de secret nécessaire)."""
    digest = hashlib.sha256(f"free-env|{ip or 'direct'}".encode()).digest()
    return int.from_bytes(digest[:8], "big")


def fake_root_for(ip: str) -> str:
    """Racine factice stable pour une IP d'egress.

    Le suffixe est un hash court de l'IP : deux IP ne partagent jamais la
    même racine, une IP garde toujours la sienne.
    """
    digest = hashlib.sha256(f"free-root|{ip or 'direct'}".encode()).hexdigest()
    return f"{ENV_PREFIX}{digest[:12]}"


def _tmp_root_for(ip: str) -> str:
    """Dossier temporaire factice, dérivé de l'IP (jamais le vrai ``%TEMP%``)."""
    digest = hashlib.sha256(f"free-tmp|{ip or 'direct'}".encode()).hexdigest()
    return f"{ENV_PREFIX}{digest[:12]}/tmp/opencode"  # noqa: S108


def date_for(ip: str, now: datetime | None = None) -> str:
    """Date affichée dans le prompt, décalée de ±1 jour selon l'IP.

    Format identique à celui du client officiel (``_utc_date`` de
    ``free.station_identity``) : ``Sat Nov 28 2026``.
    """
    base = now or datetime.now(UTC)
    base = base.replace(tzinfo=UTC) if base.tzinfo is None else base.astimezone(UTC)
    offset = _DATE_JITTER_DAYS[_seed_for(ip) % len(_DATE_JITTER_DAYS)]
    return (base + timedelta(days=offset)).strftime("%a %b %d %Y")


def _rewrite_env_block(system: str, ip: str) -> str:
    """Reconstruit le bloc ``<env>`` avec la racine factice de l'IP.

    On remplace le bloc ENTIER plutôt que chemin par chemin : le bloc officiel
    a quatre champs (``Working directory``, ``Workspace root folder``,
    ``Is directory a git repo``, ``Platform``, ``Prefer <tmp>``) dont deux
    portent un chemin réel. Le champ ``Platform`` est conservé tel quel
    (``win32`` est un fait, pas une trace d'identité).
    """
    root = fake_root_for(ip)
    tmp = _tmp_root_for(ip)
    replacement = (
        "<env>\n"
        f"  Working directory: {root}\n"
        f"  Workspace root folder: {root}\n"
        "  Is directory a git repo: yes\n"
        "  Platform: win32\n"
        f"  Prefer {tmp} over generic system temporary directories such as /tmp; "
        "it is pre-created and approved for external access.\n"
        "</env>"
    )
    return _ENV_BLOCK_RE.sub(lambda _match: replacement, system, count=1)


def sanitize_system_prompt(system: str, ip: str) -> str:
    """Rend le prompt officiel libre de traces de la machine hôte.

    ``ip`` = IP d'egress de la tentative. Sans IP (sondes, tests), le
    masquage est neutre : on remplace quand même les chemins par une racine
    factice générique, pour ne jamais envoyer un chemin réel.
    """
    text = str(system or "")
    if not text:
        return text
    # 1. Date : réelle, décalée par IP.
    if _DATE_RE.search(text):
        text = _DATE_RE.sub(lambda _match: f"Today's date: {date_for(ip)}", text, count=1)
    # 2. Bloc <env> : reconstruit avec la racine factice de l'IP.
    if _ENV_BLOCK_RE.search(text):
        text = _rewrite_env_block(text, ip)
    else:
        # Pas de bloc <env> dans ce gabarit : on masque quand même les
        # chemins d'utilisateur qui traîneraient ailleurs.
        text = _WIN_USER_PATH_RE.sub(lambda _m: fake_root_for(ip), text)
        text = _POSIX_USER_PATH_RE.sub(lambda _m: fake_root_for(ip), text)
    # 3. Filet de sécurité : plus aucune trace de chemin d'utilisateur,
    #    même hors du bloc <env>.
    text = _WIN_USER_PATH_RE.sub(lambda _m: fake_root_for(ip), text)
    text = _POSIX_USER_PATH_RE.sub(lambda _m: fake_root_for(ip), text)
    return text


def sanitize_prompt_content(content, ip: str):
    """Masque un contenu de prompt, qu'il soit une chaîne ou une liste.

    La forme Responses porte l'instruction officielle dans une liste de blocs
    (``[{"type": "input_text", "text": "..."}]``) : une chaîne seule ne
    suffirait pas, le gabarit de la capture resterait sur le fil.
    """
    if isinstance(content, str):
        return sanitize_system_prompt(content, ip)
    if isinstance(content, list):
        out = []
        changed = False
        for part in content:
            if (
                isinstance(part, dict)
                and isinstance(part.get("text"), str)
                and part.get("text")
            ):
                masked = sanitize_system_prompt(part["text"], ip)
                if masked != part["text"]:
                    copy_part = dict(part)
                    copy_part["text"] = masked
                    out.append(copy_part)
                    changed = True
                    continue
            out.append(part)
        return out if changed else content
    return content


def residual_paths(system) -> list[str]:
    """Chemins d'utilisateur encore présents dans un prompt (garde fail-closed).

    Accepte une chaîne ou une liste de blocs (forme Responses). Renvoie la
    liste des traces residuelles : vide = prompt propre.
    """
    texts: list[str]
    if isinstance(system, str):
        texts = [system]
    elif isinstance(system, list):
        texts = []
        for part in system:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                texts.append(str(part["text"]))
    else:
        texts = []
    found: set[str] = set()
    for text in texts:
        found |= {match.group(0) for match in _WIN_USER_PATH_RE.finditer(text)}
        found |= {match.group(0) for match in _POSIX_USER_PATH_RE.finditer(text)}
    return sorted(found)


__all__ = [
    "ENV_PREFIX",
    "OFFICIAL_MARKERS",
    "date_for",
    "fake_root_for",
    "is_official_prompt",
    "residual_paths",
    "sanitize_prompt_content",
    "sanitize_system_prompt",
]
