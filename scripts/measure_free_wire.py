#!/usr/bin/env python3
"""Mesure le wire free RÉEL du proxy sur un egress donné.

Contrairement à ``test_free_egress.py`` (constructeur de corps autonome), ce
script passe par le chemin de production : identité de station (project,
session, version), masquage du prompt, empreinte TLS. C'est ce que le proxy
envoie réellement.

Usage :
    python scripts/measure_free_wire.py --proxy socks5h://127.0.0.1:11109 \
        --label WARP-10 --ip 2a09:bac5:32d1:14dc::214:6a

Les leviers sont lus dans l'environnement du process : lancer avec
OPENCODE_FREE_IDENTITY_DIVERSITY=1 ou OPENCODE_FREE_TLS_DIVERSITY=1 pour
mesurer un levier, sans le mélanger à l'autre.

Sortie : code 0 si 200 avec contenu, 1 sinon.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from curl_cffi import requests as curl_requests  # noqa: E402

import opencode as oc  # noqa: E402

ENDPOINT = "https://opencode.ai/inference/openai/v1/chat/completions"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Mesure le wire free réel")
    parser.add_argument("--proxy", required=True, help="socks5h://… ou http://…")
    parser.add_argument("--label", default="WARP-10")
    parser.add_argument("--ip", required=True, help="IP d'egress vue par l'amont")
    parser.add_argument("--model", default="deepseek-v4.1-flash-free")
    parser.add_argument("--timeout", type=float, default=45.0)
    args = parser.parse_args(argv)

    body = {
        "model": args.model,
        "messages": [{"role": "user", "content": "Réponds juste: ok"}],
        "stream": True,
        "max_tokens": 16,
    }
    station = SimpleNamespace(label=args.label, current_ip=args.ip)
    runtime = oc._station_identity_runtime(station, args.ip)
    if runtime is None or getattr(runtime, "profile", None) is None:
        # Le registre marque STALE au premier `verified()` quand `expires_at`
        # est passé, puis re-promeut au suivant (les preuves sont toujours là).
        runtime = oc._station_identity_runtime(station, args.ip)
    if runtime is None or getattr(runtime, "profile", None) is None:
        print("identité de station indisponible (profil non vérifié)")
        return 1
    head = oc._free_wire_head(
        body,
        ENDPOINT,
        station=station,
        proxy_url=args.proxy,
        egress_ip=args.ip,
        station_runtime=runtime,
    )

    kwargs = {
        "proxy": args.proxy,
        "headers": dict(head.headers),
        "data": json.dumps(head.wire_body, ensure_ascii=False).encode(),
        "timeout": args.timeout,
    }
    if head.fp:
        kwargs.update(head.fp)
    if args.proxy.startswith("https://"):
        from curl_cffi import CurlOpt

        kwargs["curl_options"] = {
            CurlOpt.PROXY_SSL_VERIFYPEER: 0,
            CurlOpt.PROXY_SSL_VERIFYHOST: 0,
        }

    try:
        response = curl_requests.post(ENDPOINT, **kwargs)
    except Exception as exc:
        print(f"transport KO: {exc}")
        return 1

    status = int(getattr(response, "status_code", 0) or 0)
    text = str(getattr(response, "text", "") or "")
    content = "content" in text and '"content":"' in text.replace(" ", "")
    ok = status == 200 and ("chat.completion.chunk" in text or content)
    print(
        f"label={args.label} ip={args.ip} version={runtime.version} "
        f"project={runtime.identity.project[:12]} HTTP={status} "
        f"contenu={'oui' if ok else 'non'}"
    )
    print(text[:220].replace("\n", " "))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
