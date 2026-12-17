"""[025 T028] Réconciliation des conteneurs orphelins au boot de la flotte.

Déplacé verbatim de ``vpn/manager.py`` (FR-023) ; les globales du module
hôte (``logger``, ``_default_docker_runner``, inspecteurs…) sont liées à
l'appel via ``vpn._runtime`` pour garder les monkeypatches actifs.
"""

from __future__ import annotations

import subprocess

from vpn._runtime import get_runtime


async def reconcile_orphan_containers(managers: list, runner=None) -> list[str]:
    """[plan 18/08 §2.2] Remove fleet containers the boot must not keep.

    A crash (or a stack flip that died mid-way) leaves docker containers
    that do not match the manager registry: either a station retired by a
    downscale that never got its ``docker rm -f``, or a container booted on
    the stale stack (the 19/08 case) that survives into the new process.
    Called in lifespan BEFORE the start() gather, so the fleet comes up
    exactly as configured; start() then creates/repairs what is missing.

    Rules (fail-soft — a docker error is logged, never raised, so a broken
    docker daemon cannot block boot):
      * enumerate ``docker ps -a`` filtered on the fleet prefix (anchored
        name regex ^/opencode-vpn: excludes opencode-proxy and the
        opencode-wg-test canary, which do not share the prefix);
      * a name outside {m._docker_container for m in managers} is an orphan
        → ``docker rm -f`` (named volumes survive: rm without -v);
      * an expected name whose container runs VPN_TYPE != that station's
        _stack_effective is a stale-stack survivor → removed too (start()
        recreates it on the right stack — no wait for the watchdog);
      * "No such container" from rm is success (a compose teardown raced
        the boot — nothing to remove).

    ``runner`` is an injectable async callable (args, timeout, env) ->
    CompletedProcess for offline tests; the default is the module-level
    _docker_cli via asyncio.to_thread (no funnel — boot time).

    Returns the list of removed container names.
    """
    rt = get_runtime()
    _default_docker_runner = rt._default_docker_runner
    _env_value_from_inspect = rt._env_value_from_inspect
    _stack_from_env_file = rt._stack_from_env_file
    json = rt.json
    logger = rt.logger
    os = rt.os
    if not managers:
        return []
    run = runner or _default_docker_runner
    expected = {m._docker_container for m in managers}
    removed: list[str] = []

    async def _rm(name: str) -> None:
        try:
            res = await run(["rm", "-f", name], 30, None)
        except (RuntimeError, subprocess.SubprocessError) as e:
            logger.warning("[vpn] boot reconcile: rm %s failed — %s", name, e)
            return
        if res.returncode != 0 and "No such container" not in (res.stderr or ""):
            logger.warning(
                "[vpn] boot reconcile: rm %s failed rc=%d: %s",
                name,
                res.returncode,
                res.stderr.strip(),
            )

    try:
        result = await run(["ps", "-a", "--filter", "name=^/opencode-vpn", "--format", "{{.Names}}"], 30, None)
    except (RuntimeError, subprocess.SubprocessError) as e:
        logger.warning("[vpn] boot reconcile: ps failed — %s", e)
        return []
    if result.returncode != 0:
        logger.warning("[vpn] boot reconcile: ps failed rc=%d: %s", result.returncode, result.stderr.strip())
        return []
    names = [ln.strip() for ln in result.stdout.splitlines() if ln.strip()]
    by_name = {m._docker_container: m for m in managers}

    for name in names:
        # inspect une seule fois : sert à la grâce ET au check de stack
        try:
            insp = await run(["inspect", name], 15, None)
        except (RuntimeError, subprocess.SubprocessError):
            insp = None
        info = None
        if insp is not None and insp.returncode == 0:
            try:
                info = json.loads(insp.stdout)[0]
            except (json.JSONDecodeError, IndexError, KeyError):
                info = None  # payload vide/malformé : traité comme inconnu

        # [plan v10 incident 25/08 matin] PÉRIODE DE GRÂCE : un conteneur
        # démarré depuis <120 s n'est JAMAIS un orphelin — les courses
        # (watchdog qui recrée vs reconcile qui purge) supprimaient des
        # stations fraîchement recréées, en boucle. Garde effective :
        # tout conteneur VIVANT absent du registre est conservé (plus bas).
        # [P6] le calcul mort `age_sec` (jamais lu) est supprimé.

        m = by_name.get(name)
        if name not in expected:
            # [incident 25/08 v2] conteneur VIVANT absent du registre = course
            # probable (watchdog qui recrée vs lifespan qui purge) → JAMAIS
            # supprimé tant qu'il tourne. Seuls les conteneurs arrêtés sortis
            # du registre sont purgés (vrais restes de downscale).
            running = bool((info or {}).get("State", {}).get("Running"))
            if running:
                logger.warning(
                    "[vpn] boot reconcile: %s running mais absent du registre — conservé (course probable)",
                    name,
                )
                continue
            removed.append(name)
            await _rm(name)
            continue
        if m is None:
            continue
        vpn_type = _env_value_from_inspect(info or {}, "VPN_TYPE")
        # [011] Ne jamais détruire une station vivante au boot sur simple
        # divergence de stack : le reconcile desired-state la recréera une
        # seule fois si nécessaire. Sans cette garde, une flotte dont le
        # .env/mémoire divergent était rm -f toutes les ~10 min.
        _running = bool((info or {}).get("State", {}).get("Running"))
        if _running and vpn_type in ("openvpn", "wireguard"):
            logger.warning(
                "[vpn] boot reconcile: %s running stack=%s — conservé "
                "(station vivante, reconcile non destructif)",
                name,
                vpn_type,
            )
            continue
        # [plan v10 §14.1.1] stack attendue = .env PERSISTÉ par station, pas
        # l'heuristique fichier-clé recalculée au boot : une flotte basculée
        # OpenVPN avec wireguard.env encore présent voyait tous ses tunnels
        # sains rm -f puis recréés WG à chaque reboot.
        try:
            _env_path = os.path.join(os.path.dirname(m._compose_file_path()), ".env")
            expected_stack = _stack_from_env_file(_env_path, m._station)
        except Exception:
            expected_stack = None
        if expected_stack is None:
            expected_stack = m._stack_effective or "openvpn"  # fallback historique
        # [audit 2026-09-09] règle keep mémoire+réalité : la mémoire
        # (m._stack_effective, restaurée depuis vpn_state{n}.json ET rejouée
        # par apply_mixed_slot()) DEVANCE le .env quand le conteneur RÉEL la
        # confirme. Le .env est un cache d'intention que les flips auto
        # per-station / cascades ne re-sync pas toujours : sans cette règle,
        # chaque reboot faisait rm -f de tunnels SAINS (s1 09:17, s3 09:49).
        # Consensus à 2 voix sur 3 (mémoire + inspect vs fichier) : on garde
        # le conteneur, et on re-sync le .env plus tard via _apply_stack.
        _mem_eff = getattr(m, "_stack_effective", None)
        if (
            vpn_type is not None
            and _mem_eff in ("wireguard", "openvpn")
            and vpn_type == _mem_eff
            and vpn_type != expected_stack
        ):
            logger.info(
                "[vpn] boot reconcile: %s stack=%s == mémoire (≠ .env=%s) — conservé (fichier stale, pas de rm)",
                name,
                vpn_type,
                expected_stack,
            )
            continue
        if vpn_type is not None and vpn_type != expected_stack:
            logger.warning(
                "[vpn] boot reconcile: %s stack=%s != attendu=%s (source .env) -> rm",
                name,
                vpn_type,
                expected_stack,
            )
            removed.append(name)
            await _rm(name)
    if removed:
        logger.warning("[vpn] boot reconcile removed %d container(s): %s", len(removed), ", ".join(removed))
    return removed
