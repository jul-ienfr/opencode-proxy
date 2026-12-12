#!/usr/bin/env python3
"""Verify capture-backed free profiles through live SOCKS5 egresses.

A profile is verified after two real 200s with visible content on two distinct
blocks, per the P0.5 rule (a 429 is transient, never a rejection). NordVPN may
be quota-refused while WARP still serves; verification exercises the same
station-identity wire the free leg sends, through the proxies given.

Usage:
    python scripts/verify_free_profiles.py --proxy socks5h://127.0.0.1:11111 \
        --proxy socks5h://127.0.0.1:11106
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

ENDPOINT = "https://opencode.ai/inference/openai/v1/chat/completions"
REGISTRY_PATH = ROOT / "free" / "profiles" / "verified_profiles.json"


def _read_content(resp, timeout_s: float = 8.0) -> tuple[str, bool]:
    """Return (first visible content, error_frame) from a streamed response."""
    import time

    deadline = time.monotonic() + timeout_s
    text = ""
    error_frame = False
    try:
        for chunk in resp.iter_content(chunk_size=4096):
            text += chunk.decode("utf-8", "replace")
            if '"error"' in text:
                error_frame = True
            if _visible(text):
                break
            if time.monotonic() > deadline:
                break
    except Exception:
        pass
    return text, error_frame


def _visible(text: str) -> bool:
    for marker in ('"content":"', '"content": "'):
        index = text.find(marker)
        while index >= 0:
            rest = text[index + len(marker):].lstrip()
            if rest and rest[0] not in ('"', "\\"):
                return True
            index = text.find(marker, index + 1)
    return False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--proxy", action="append", default=[])
    parser.add_argument("--model", default="deepseek-v4.1-flash-free")
    args = parser.parse_args()
    proxies = [p for p in args.proxy if p.strip()]
    if len(proxies) < 2:
        parser.error("at least two --proxy values are required (distinct blocks)")

    from free.impersonation import load_spec
    from free.profile_registry import ProfileEvidence, load_registry
    from free.runtime_identity import build_body, build_headers
    from free.station_identity import StationIdentityVault
    from free.runtime_identity import StationRuntimeIdentity
    import free.ip_registry.adapters.probe as probe_mod

    registry = load_registry(REGISTRY_PATH)
    vault = StationIdentityVault()
    transport = probe_mod.StationProbe(post=lambda *a, **k: None)
    client_body = {
        "model": args.model,
        "messages": [{"role": "user", "content": "Reply with only the word OK."}],
        "stream": True,
    }
    rc = 0
    for profile in registry.profiles.values():
        identity = vault.identity_for(
            f"verify-{profile.profile_id}", version=profile.version
        )
        runtime = StationRuntimeIdentity(identity=identity, profile=profile)
        body = build_body({}, runtime, client_body=client_body)
        payload = json.dumps(body, separators=(",", ":")).encode()
        blocks: set[str] = set()
        passes = rejects = quotas = transients = 0
        for proxy in proxies:
            if passes >= 2:
                break
            if proxy in blocks:
                continue
            blocks.add(proxy)
            headers = build_headers(runtime, conversation_key="verify", endpoint=ENDPOINT)
            try:
                resp = transport._curl_post(
                    ENDPOINT,
                    headers=headers,
                    content=payload,
                    proxies={"http": proxy, "https": proxy},
                    timeout=40,
                    stream=True,
                    fp_version=profile.version,
                )
            except Exception as exc:
                transients += 1
                print(f"{profile.profile_id} {proxy}: transport {type(exc).__name__}")
                continue
            status = int(getattr(resp, "status_code", 0) or 0)
            if status == 200:
                text, error_frame = _read_content(resp, timeout_s=20.0)
                content_ok = _visible(text)
                if not content_ok:
                    transients += 1
                    print(f"{profile.profile_id} {proxy}: 200 without visible content")
                else:
                    passes += 1
                    registry.record_evidence(
                        profile.profile_id,
                        ProfileEvidence(block=proxy, status=200, content_ok=True),
                    )
                    print(f"{profile.profile_id} {proxy}: PASS")
            elif status == 429:
                quotas += 1
                print(f"{profile.profile_id} {proxy}: 429 (transient, not a reject)")
            else:
                rejects += 1
                registry.record_evidence(
                    profile.profile_id,
                    ProfileEvidence(block=proxy, status=status, content_ok=False),
                )
                print(f"{profile.profile_id} {proxy}: {status} reject")
            try:
                resp.close()
            except Exception:
                pass
        state = registry.profiles[profile.profile_id]
        print(
            f"{profile.profile_id}: status={state.status} "
            f"passes={passes} rejects={rejects} quotas={quotas} transients={transients}"
        )
        if state.status != "verified":
            rc = 1
    saved = registry.save(REGISTRY_PATH)
    print(f"registry saved: {saved}")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
