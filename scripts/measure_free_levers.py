#!/usr/bin/env python3
"""Mesure live d'un levier de la jambe free, via le proxy local.

La procédure d'activation (PLAN_NON_CORRELATION_IP_2026-12-12.md §5.4) exige
deux 200 avec contenu sur deux IP neuves, une requête Chat **et** une requête
Responses. Ce script fait la mesure sur l'egress que le proxy choisit.

Un seul levier à la fois : lancer avec la variable d'environnement du levier
positionnée sur le process du proxy, jamais deux ensemble.

Usage :
    python scripts/measure_free_levers.py
    python scripts/measure_free_levers.py --chat-model deepseek-v4.1-flash-free \
        --responses-model muse-spark-1.3-contributor-free

Sortie : code 0 si les deux requêtes rendent 200 avec contenu, 1 sinon.
"""

from __future__ import annotations

import argparse
import json
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

DEFAULT_BASE = "http://localhost:4000"
DEFAULT_CHAT_MODEL = "deepseek-v4.1-flash-free"
DEFAULT_RESPONSES_MODEL = "muse-spark-1.3-contributor-free"


def _post(url: str, payload: dict, timeout: float) -> tuple[int, str]:
    data = json.dumps(payload).encode()
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return int(response.status), response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read().decode("utf-8", "replace")
    except Exception as exc:  # transport, timeout
        return 0, str(exc)


def _has_content(body: str) -> bool:
    try:
        data = json.loads(body)
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    if data.get("choices"):
        for choice in data["choices"]:
            message = choice.get("message") or {}
            if str(message.get("content") or "").strip():
                return True
        return False
    if data.get("output"):
        return bool(json.dumps(data["output"]).strip("[] \n"))
    if data.get("content"):
        return True
    return False


def _report(label: str, status: int, body: str) -> bool:
    ok = status == 200 and _has_content(body)
    preview = body.replace("\n", " ")[:180]
    print(f"{label:10} HTTP={status:<4} contenu={'oui' if ok else 'non'}  {preview}")
    return ok


def _env_file_flag(name: str) -> str:
    """État du levier dans `.env` — c'est ce que le proxy charge au boot.

    Le script tourne dans son propre process : lire `os.environ` afficherait
    son état à lui, pas celui du proxy. On lit donc le fichier.
    """
    try:
        for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition("=")
            if key.strip() == name:
                return value.strip() or "0"
    except Exception:
        pass
    return "0"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Mesure live d'un levier free")
    parser.add_argument("--base", default=DEFAULT_BASE)
    parser.add_argument("--chat-model", default=DEFAULT_CHAT_MODEL)
    parser.add_argument("--responses-model", default=DEFAULT_RESPONSES_MODEL)
    parser.add_argument("--timeout", type=float, default=120.0)
    args = parser.parse_args(argv)

    print(f"leviers -> identité={_env_file_flag('OPENCODE_FREE_IDENTITY_DIVERSITY')}"
          f" tls={_env_file_flag('OPENCODE_FREE_TLS_DIVERSITY')} (état .env)")

    chat_status, chat_body = _post(
        f"{args.base}/v1/chat/completions",
        {
            "model": args.chat_model,
            "messages": [{"role": "user", "content": "Réponds juste: ok"}],
            "max_tokens": 16,
        },
        args.timeout,
    )
    chat_ok = _report("chat", chat_status, chat_body)

    responses_status, responses_body = _post(
        f"{args.base}/v1/responses",
        {
            "model": args.responses_model,
            "input": [{"role": "user", "content": "Réponds juste: ok"}],
            "max_output_tokens": 16,
        },
        args.timeout,
    )
    responses_ok = _report("responses", responses_status, responses_body)

    print()
    if chat_ok and responses_ok:
        print("MESURE OK : deux 200 avec contenu — le levier peut être activé.")
        return 0
    print("MESURE KO : ne pas activer le levier sur cette base.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
