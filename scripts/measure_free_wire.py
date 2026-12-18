#!/usr/bin/env python3
"""Mesure le wire free RÉEL du proxy sur un egress donné.

Contrairement à ``test_free_egress.py`` (constructeur de corps autonome), ce
script passe par le chemin de production : identité de station (project,
session, version), masquage du prompt, empreinte TLS. C'est ce que le proxy
envoie réellement.

La procédure T022 (spec 025, FR-017) exige Chat **et** Responses, un seul
levier à la fois, sur des egress distincts. Le script envoie donc les deux
requêtes par défaut (``--protocol both``), vérifie l'IP de sortie avant
l'envoi et peut écrire un résultat JSON exploitable par la campagne
(``--json-out``).

Usage :
    python scripts/measure_free_wire.py --proxy socks5h://127.0.0.1:11109 \
        --label WARP-10 --ip 2a09:bac5:32d3:26b4::3db:50

    OPENCODE_FREE_IDENTITY_DIVERSITY=1 python scripts/measure_free_wire.py ...

Les leviers sont lus dans l'environnement du process : lancer avec
OPENCODE_FREE_IDENTITY_DIVERSITY=1 ou OPENCODE_FREE_TLS_DIVERSITY=1 pour
mesurer un levier, sans le mélanger à l'autre.

Sortie : code 0 si chaque protocole demandé rend 200 avec contenu, 1 sinon.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from curl_cffi import CurlOpt  # noqa: E402
from curl_cffi import requests as curl_requests  # noqa: E402

import opencode as oc  # noqa: E402
from free.runtime_identity import identity_diversity_enabled  # noqa: E402

CHAT_ENDPOINT = "https://opencode.ai/inference/openai/v1/chat/completions"
RESPONSES_ENDPOINT = "https://opencode.ai/inference/openai/v1/responses"
DEFAULT_CHAT_MODEL = "deepseek-v4.1-flash-free"
DEFAULT_RESPONSES_MODEL = "muse-ember-1.1-free"
PROMPT = "Réponds juste: ok"


def _request_body(protocol: str, model: str) -> dict:
    if protocol == "responses":
        # Muse-ember raisonne avant de répondre : 16 tokens partaient tous en
        # reasoning (statut `incomplete`, aucun texte). 2048 + effort minimal
        # donnent un contenu visible sans allonger la mesure.
        return {
            "model": model,
            "input": [{"role": "user", "content": PROMPT}],
            "stream": True,
            "max_output_tokens": 2048,
            "reasoning": {"effort": "minimal"},
        }
    return {
        "model": model,
        "messages": [{"role": "user", "content": PROMPT}],
        "stream": True,
        "max_tokens": 16,
    }


def _sse_events(text: str) -> list[dict]:
    events: list[dict] = []
    for line in str(text or "").splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            event = json.loads(payload)
        except (ValueError, TypeError):
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def _chat_has_content(text: str) -> bool:
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        data = None
    if isinstance(data, dict):
        for choice in data.get("choices") or []:
            message = choice.get("message") or {}
            if str(message.get("content") or "").strip():
                return True
    for event in _sse_events(text):
        for choice in event.get("choices") or []:
            delta = choice.get("delta") or {}
            if str(delta.get("content") or "").strip():
                return True
    return False


def _responses_text(obj: dict) -> str:
    parts: list[str] = []
    for item in obj.get("output") or []:
        if not isinstance(item, dict):
            continue
        for part in item.get("content") or []:
            if isinstance(part, dict) and part.get("type") in ("output_text", "text"):
                parts.append(str(part.get("text") or ""))  # noqa: PERF401
    return "".join(parts)


def _responses_has_content(text: str) -> bool:
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        data = None
    if isinstance(data, dict) and _responses_text(data).strip():
        return True
    for event in _sse_events(text):
        if event.get("type") == "response.output_text.delta" and str(event.get("delta") or "").strip():
            return True
        response = event.get("response")
        if isinstance(response, dict) and _responses_text(response).strip():
            return True
    return False


def _has_content(protocol: str, text: str) -> bool:
    if protocol == "responses":
        return _responses_has_content(text)
    return _chat_has_content(text)


def _verify_egress(proxy: str, expected_ip: str) -> str | None:
    if not proxy.startswith("socks5"):
        return None
    from free.egress_probe import resolve_egress

    try:
        ipv6 = ipaddress.ip_address(expected_ip).version == 6
    except ValueError:
        ipv6 = False
    return resolve_egress(proxy_url=proxy, ipv6=ipv6, timeout_s=10.0)


def _send(endpoint: str, head, proxy: str, timeout: float, ip_version: int) -> tuple[int, str, str]:
    curl_options = {CurlOpt.IPRESOLVE: 2 if ip_version == 6 else 1}
    if proxy.startswith("https://"):
        curl_options.update(
            {
                CurlOpt.PROXY_SSL_VERIFYPEER: 0,
                CurlOpt.PROXY_SSL_VERIFYHOST: 0,
            }
        )
    kwargs = {
        "proxy": proxy,
        "headers": dict(head.headers),
        "data": json.dumps(head.wire_body, ensure_ascii=False).encode(),
        "timeout": timeout,
        "curl_options": curl_options,
    }
    if head.fp:
        kwargs.update(head.fp)
    try:
        response = curl_requests.post(endpoint, **kwargs)
    except Exception as exc:
        return 0, "", f"transport: {exc}"
    status = int(getattr(response, "status_code", 0) or 0)
    text = str(getattr(response, "text", "") or "")
    return status, text, ""


def _header(headers: dict, name: str) -> str:
    wanted = name.lower()
    for key, value in (headers or {}).items():
        if str(key).lower() == wanted:
            return str(value)
    return ""


def _tls_variation(version: str, egress_ip: str) -> dict:
    try:
        fp = oc._free_fp_override(version, (), egress_ip) or {}
    except Exception:
        return {}
    extra = fp.get("extra_fp") or {}
    return {
        key: extra[key]
        for key in ("tls_cert_compression", "tls_record_size_limit", "tls_permute_extensions")
        if key in extra
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Mesure le wire free réel")
    parser.add_argument("--proxy", required=True, help="socks5h://… ou http://…")
    parser.add_argument("--label", default="WARP-10")
    parser.add_argument("--ip", required=True, help="IP d'egress vue par l'amont")
    parser.add_argument("--model", default=DEFAULT_CHAT_MODEL)
    parser.add_argument("--responses-model", default=DEFAULT_RESPONSES_MODEL)
    parser.add_argument("--protocol", choices=("chat", "responses", "both"), default="both")
    parser.add_argument("--timeout", type=float, default=90.0)
    parser.add_argument("--json-out", default="", help="écrit le résultat JSON dans ce fichier")
    args = parser.parse_args(argv)

    try:
        ip_version = ipaddress.ip_address(args.ip).version
    except ValueError:
        print(f"IP d'egress invalide: {args.ip!r}")
        return 1

    observed_ip = _verify_egress(args.proxy, args.ip)
    if observed_ip and observed_ip != args.ip:
        print(f"egress divergent: attendu={args.ip} observé={observed_ip}")
        return 1

    station = SimpleNamespace(
        label=args.label,
        current_ip=args.ip,
        ipv6=ip_version == 6,
        managed=True,
        provider="warp",
        container=args.label.lower().replace(" ", "-"),
    )
    runtime = oc._station_identity_runtime(station, args.ip)
    if runtime is None or getattr(runtime, "profile", None) is None:
        # Le registre marque STALE au premier `verified()` quand `expires_at`
        # est passé, puis re-promeut au suivant (les preuves sont toujours là).
        runtime = oc._station_identity_runtime(station, args.ip)
    if runtime is None or getattr(runtime, "profile", None) is None:
        print("identité de station indisponible (profil non vérifié)")
        return 1

    protocols = ("chat", "responses") if args.protocol == "both" else (args.protocol,)
    results: list[dict] = []
    user_agent = ""
    for protocol in protocols:
        model = args.responses_model if protocol == "responses" else args.model
        endpoint = RESPONSES_ENDPOINT if protocol == "responses" else CHAT_ENDPOINT
        body = _request_body(protocol, model)
        try:
            head = oc._free_wire_head(
                body,
                endpoint,
                station=station,
                proxy_url=args.proxy,
                egress_ip=args.ip,
                station_runtime=runtime,
            )
        except Exception as exc:
            results.append(
                {
                    "protocol": protocol,
                    "model": model,
                    "endpoint": endpoint,
                    "status": 0,
                    "content": False,
                    "ok": False,
                    "error": f"wire: {exc}",
                    "preview": "",
                }
            )
            continue
        if not user_agent:
            user_agent = _header(head.headers, "User-Agent")
        status, text, error = _send(endpoint, head, args.proxy, args.timeout, ip_version)
        has_content = _has_content(protocol, text)
        ok = status == 200 and has_content
        results.append(
            {
                "protocol": protocol,
                "model": model,
                "endpoint": endpoint,
                "status": status,
                "content": has_content,
                "ok": ok,
                "error": error,
                "preview": text[:220].replace("\n", " "),
            }
        )

    result = {
        "measured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "label": args.label,
        "proxy": args.proxy,
        "expected_ip": args.ip,
        "observed_ip": observed_ip or "",
        "levers": {
            "identity": identity_diversity_enabled(),
            "tls": oc._free_tls_diversity_enabled(),
        },
        "version": runtime.version,
        "client": runtime.client,
        "profile_id": runtime.profile_id,
        "project": runtime.identity.project,
        "user_agent": user_agent,
        "tls_variation": _tls_variation(runtime.version, args.ip),
        "protocols": results,
        "ok": all(item["ok"] for item in results),
    }

    print(
        f"label={args.label} ip={args.ip} observed={observed_ip or '?'} "
        f"version={runtime.version} project={runtime.identity.project[:12]} "
        f"levers=identity:{int(result['levers']['identity'])} tls:{int(result['levers']['tls'])}"
    )
    for item in results:
        print(
            f"{item['protocol']:10} HTTP={item['status']:<4} "
            f"contenu={'oui' if item['content'] else 'non'}  {item['preview']}"
        )
    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print()
    if result["ok"]:
        print("MESURE OK : 200 avec contenu sur chaque protocole demandé.")
        return 0
    print("MESURE KO : ne pas valider le levier sur cette base.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
