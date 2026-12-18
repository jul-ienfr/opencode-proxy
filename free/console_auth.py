"""Free-leg console credentials.

The free tier moved from the anonymous ``Bearer public`` token to the
OpenCode Console credential used by the 2.4.1 client.  The proxy reads the
access token and organisation from the environment so it can replay the
official free request without a paid key.

Values are populated from ``opencode auth export`` (integration ``opencode``).
When they are absent the historical ``Bearer public`` behaviour is kept.
"""

from __future__ import annotations

import contextlib
import os

DEFAULT_CONSOLE_UA = "opencode/latest/2.4.1/cli"


def console_token() -> str:
    return (os.getenv("OPENCODE_CONSOLE_TOKEN") or "").strip()


def console_org() -> str:
    return (os.getenv("OPENCODE_CONSOLE_ORG") or "").strip()


def console_ua() -> str:
    return (os.getenv("OPENCODE_CONSOLE_UA") or "").strip() or DEFAULT_CONSOLE_UA


def _console_allowed() -> bool:
    flag = (os.getenv("OPENCODE_ALLOW_CONSOLE_CREDENTIAL") or "").strip().lower()
    return flag in ("1", "true", "yes", "on")


def _single_ip_ack() -> bool:
    """Le credential est-il explicitement autorisé pour un diagnostic mono-IP ?

    [2026-12-12] Le credential console est **un compte** : posé sur la jambe
    free, il lie TOUTES les IP d'egress à ce compte et annule toute l'identité
    par IP (project, ses_, UA deviennent secondaires). On ne l'accepte donc que
    si l'opérateur l'a explicitement reconnu, en plus du flag d'activation.
    """
    flag = (os.getenv("OPENCODE_CONSOLE_SINGLE_IP") or "").strip().lower()
    return flag in ("1", "true", "yes", "on")


def apply_console_auth(headers: dict) -> dict:
    """Overwrite the free-leg auth/UA with the Console credential, in place.

    Disabled by default: the free leg must not depend on a personal account.
    Set ``OPENCODE_ALLOW_CONSOLE_CREDENTIAL=1`` **and**
    ``OPENCODE_CONSOLE_SINGLE_IP=1`` only for an explicit, temporary
    diagnostic on a single egress IP.

    Sans la double activation, l'en-tête reste anonyme : un credential unique
    sur plusieurs IP est une corrélation directe, plus forte que tout ce que
    l'identité par IP peut effacer.
    """
    if not _console_allowed():
        return headers
    if not _single_ip_ack():
        with contextlib.suppress(Exception):
            import logging as _logging

            _logging.getLogger("free.console_auth").error(
                "[console-auth] credential refusé sur la jambe free : un compte "
                "unique lierait toutes les IP. Poser OPENCODE_CONSOLE_SINGLE_IP=1 "
                "pour un diagnostic mono-IP explicite."
            )
        return headers
    token = console_token()
    if not token:
        return headers
    headers["Authorization"] = "Bearer " + token
    org = console_org()
    if org:
        headers["x-opencode-org-id"] = org
    headers["User-Agent"] = console_ua()
    return headers
