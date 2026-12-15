"""P1.C (US4/INV-4/INV-5) — config DNS unique + fork Gluetun versionné.

Verrouille les invariants du lot :
- une seule config DNS fait foi : échelle fail-open ``doh,dot,plain`` +
  plain NordVPN en dernier étage ;
- aucun ``DNS_UPSTREAM_RESOLVER_TYPE`` forcé divergent entre les sources
  (``docker-compose.yml``, overlays control-plane 1..6, dns-chain) ;
- ``HEALTH_RESTART_VPN`` retiré (défaut fork ``on``) avec healthcheck
  icmp par IP + 600 s tenu ;
- healthcheck Docker sur IP, jamais ``api.ipify.org`` (indépendant du DNS) ;
- fork versionné (``git ls-files gluetun`` non vide) et image pinée
  (``deploy/compose/gluetun-pin.txt`` : digest + sha256 de l'entrypoint).
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
EXPECTED_LADDER = "doh,dot,plain"
PLAIN_NORDVPN = ["103.86.96.100:53", "103.86.99.100:53"]


def _load(rel: str) -> dict:
    return yaml.safe_load((ROOT / rel).read_text(encoding="utf-8"))


def _env_dict(environment) -> dict[str, str]:
    """Normalise une env compose (dict ou liste ``K=V``) en dict."""
    if isinstance(environment, dict):
        return {str(k): str(v) for k, v in environment.items()}
    out: dict[str, str] = {}
    for item in environment or []:
        text = str(item)
        if "=" in text:
            key, value = text.split("=", 1)
            out[key.strip()] = value.strip()
    return out


def _resolved_env(compose: dict, service: str) -> dict[str, str]:
    """Env effective d'un service, ancres x-gluetun-multi-env résolues.

    Les formes réelles du fichier varient selon le service (dict avec
    ``<<``, liste ``K=V``, ou dict plat) : on normalise les trois.
    """
    svc = compose.get("services", {}).get(service, {}) or {}
    env = svc.get("environment")
    anchor = (compose.get("x-gluetun-multi-env") or {})
    if isinstance(env, dict) and env.get("<<") == "*gluetun-multi-env":
        merged = {k: str(v) for k, v in anchor.items()}
        merged.update(_env_dict({k: v for k, v in env.items() if k != "<<"}))
        return merged
    return _env_dict(env)


def _legacy_type_of(env: dict[str, str]) -> str:
    """Type legacy forcé d'un bloc env, "" si absent."""
    return str(env.get("DNS_UPSTREAM_RESOLVER_TYPE", "") or "").strip().lower()


def _overlay_env(n: int) -> dict[str, str]:
    data = _load(f"deploy/compose/compose-control-plane-{n}.yml")
    svc_name = "vpn-gluetun" if n == 1 else f"vpn-gluetun-{n}"
    svc = data["services"][svc_name]
    return _env_dict(svc.get("environment"))


def _dns_chain_env() -> dict[str, str]:
    data = _load("deploy/compose/compose-dns-chain.yml")
    return _env_dict(data["services"]["vpn-gluetun"].get("environment"))


def _main_envs() -> dict[str, dict[str, str]]:
    compose = _load("docker-compose.yml")
    out: dict[str, dict[str, str]] = {}
    for name in compose.get("services", {}):
        out[name] = _resolved_env(compose, name)
    # Ancre partagée stations 3..10 : vérifiée directement aussi.
    anchor = compose.get("x-gluetun-multi-env") or {}
    out["x-gluetun-multi-env"] = {k: str(v) for k, v in anchor.items()}
    return out


def test_single_dns_config_no_divergent_legacy_type():
    """INV-4 : aucun type legacy forcé divergent entre les trois sources."""
    sources: dict[str, dict[str, str]] = {}
    sources.update(_main_envs())
    for n in range(1, 7):
        sources[f"control-plane-{n}"] = _overlay_env(n)
    sources["dns-chain"] = _dns_chain_env()

    for label, env in sources.items():
        upstream = _legacy_type_of(env)
        assert upstream in ("", "plain"), (
            f"{label}: DNS_UPSTREAM_RESOLVER_TYPE forcé divergent {upstream!r} "
            "(attendu absent ou legacy unique 'plain')"
        )


def test_ladder_fail_open_with_nordvpn_plain_last():
    """INV-4 : échelle doh,dot,plain, fail-open, plain NordVPN dernier."""
    for n in range(1, 7):
        env = _overlay_env(n)
        assert env.get("DNS_LADDER") == EXPECTED_LADDER, f"control-plane-{n}"
        assert env.get("DNS_FAIL_CLOSED") == "false", f"control-plane-{n}"
        plain = env.get("DNS_TIER_ADDRESSES_PLAIN", "")
        assert plain.startswith("103.86.96.100:53"), f"control-plane-{n}: {plain}"
        assert "103.86.99.100:53" in plain, f"control-plane-{n}: {plain}"

    chain = _dns_chain_env()
    assert chain.get("DNS_LADDER") == EXPECTED_LADDER
    assert chain.get("DNS_FAIL_CLOSED") == "false"
    assert chain.get("DNS_TIER_ADDRESSES_PLAIN", "").startswith("103.86.96.100:53")

    for label, env in _main_envs().items():
        # Le compose principal seul n'active pas l'échelle (pas de control
        # plane) : il ne doit porter aucun type divergent (cf. test ci-dessus)
        # et son filet legacy, s'il existe, est le plain NordVPN.
        if _legacy_type_of(env) == "plain":
            plain = env.get("DNS_UPSTREAM_PLAIN_ADDRESSES", "")
            assert plain.startswith("103.86.96.100:53"), f"{label}: {plain}"


def test_health_restart_vpn_removed_icmp_600_kept():
    """FR-012 : HEALTH_RESTART_VPN off retiré, icmp par IP + 600 s tenus."""
    for n in range(1, 7):
        env = _overlay_env(n)
        assert "HEALTH_RESTART_VPN" not in env, f"control-plane-{n}"
        assert env.get("HEALTH_SMALL_CHECK_TYPE") == "icmp", f"control-plane-{n}"
        assert env.get("HEALTH_ICMP_TARGET_IPS") == "1.1.1.1,8.8.8.8", f"control-plane-{n}"
        assert env.get("HEALTH_VPN_DURATION_INITIAL") == "600s", f"control-plane-{n}"
    assert "HEALTH_RESTART_VPN" not in _dns_chain_env()


def test_docker_healthcheck_on_ip_not_hostname():
    """FR-012 : healthcheck Docker indépendant du DNS (IP, pas de nom)."""
    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "api.ipify.org" not in text
    assert "http://1.1.1.1" in text


def test_compose_readme_matches_real_ladder():
    """T018 : la doc des overlays affiche la vraie échelle."""
    text = (ROOT / "deploy" / "compose" / "README.md").read_text(encoding="utf-8")
    assert "`doh,dot,plain`" in text
    assert "`doh,plain,dot`" not in text


def test_fork_versioned_and_image_pinned():
    """INV-5 : fork suivi par git + pin digest/entrypoint présent."""
    tracked = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "--", "gluetun"],
        capture_output=True, text=True, check=False,
    )
    assert tracked.returncode == 0 and tracked.stdout.strip(), (
        "gluetun/ doit être versionné (git ls-files gluetun non vide)"
    )
    pin = ROOT / "deploy" / "compose" / "gluetun-pin.txt"
    assert pin.is_file(), "deploy/compose/gluetun-pin.txt manquant"
    content = pin.read_text(encoding="utf-8")
    assert "gluetun-016:local" in content
    assert "sha256:" in content
    assert "entrypoint_sha256=" in content
    # Le fork versionné doit porter l'API de contrôle (route switch,
    # préfixée /v1 au montage : pattern "/vpn/switch" dans le routeur).
    router = ROOT / "gluetun" / "internal" / "control" / "api" / "router.go"
    assert router.is_file()
    assert '"/vpn/switch"' in router.read_text(encoding="utf-8")
