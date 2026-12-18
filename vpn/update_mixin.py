"""[025 T028] Mise à jour de l'image Gluetun.

Détection d'image/digest, check_update, verrou de mise à jour, apply_update, rollback, fenêtre opportune et boucle
updater.
"""

from __future__ import annotations

import contextlib

from vpn._mixin_base import VpnMixinBase
from vpn._runtime import get_runtime


class VpnUpdateMixin(VpnMixinBase):
    """Mise à jour de l'image Gluetun"""

    async def _docker_image_id(self, image: str) -> str | None:
        rt = get_runtime()
        asyncio = rt.asyncio
        result = await asyncio.to_thread(self._docker_run, ["image", "inspect", image, "--format", "{{.Id}}"], 30)
        if result.returncode != 0:
            return None
        return result.stdout.strip() or None

    async def _docker_repo_digest(self, image: str) -> str | None:
        rt = get_runtime()
        asyncio = rt.asyncio
        result = await asyncio.to_thread(
            self._docker_run,
            ["image", "inspect", image, "--format", "{{index .RepoDigests 0}}"],
            30,
        )
        if result.returncode != 0:
            return None
        return result.stdout.strip() or None

    async def check_update(self) -> bool:
        """Check whether a newer gluetun image is available (non-disruptive).

        `docker compose pull` downloads the new image but never touches the
        running container. A digest change before/after means an update is
        available; the previous image ID is kept for rollback.
        """
        rt = get_runtime()
        asyncio = rt.asyncio
        logger = rt.logger
        time = rt.time
        if not self._update_enabled:
            return False
        try:
            image = "qmcgaw/gluetun"
            old_digest = await self._docker_repo_digest(image)
            if not old_digest:
                return False  # image not installed yet — nothing to update
            old_id = await self._docker_image_id(image)
            compose_file = self._compose_file_path()
            result = await asyncio.to_thread(
                self._docker_run,
                ["compose", "-f", compose_file, "pull", self._compose_service],
                300,
                env=self._compose_env(),
            )
            if result.returncode != 0:
                raise RuntimeError(result.stderr.strip() or result.stdout.strip())
            new_digest = await self._docker_repo_digest(image)
            self._update_checked_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            self._update_last_error = None
            if new_digest and new_digest != old_digest:
                self._update_available = True
                self._update_current_digest = old_digest
                self._update_new_digest = new_digest
                self._update_old_image_id = old_id
                self._update_known_since = self._update_known_since or time.monotonic()
                logger.info("[vpn-update] new gluetun image available: %s", new_digest[:19])
                return True
            self._update_available = False
            self._update_new_digest = None
            return False
        except Exception as e:
            self._update_last_error = str(e)
            logger.warning("[vpn-update] check failed: %s", e)
            return False

    def _acquire_update_lock(self) -> bool:
        """Cross-instance lock: refuse if another process is applying an
        update right now. Stale locks (older than 15 min) are broken."""
        rt = get_runtime()
        os = rt.os
        time = rt.time
        try:
            os.makedirs(os.path.dirname(self._UPDATE_LOCK_PATH), exist_ok=True)
            fd = os.open(self._UPDATE_LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(self._UPDATE_LOCK_PATH) > 900:
                    os.remove(self._UPDATE_LOCK_PATH)
                    return self._acquire_update_lock()
            except OSError:
                pass
            return False
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return True

    def _release_update_lock(self) -> None:
        rt = get_runtime()
        os = rt.os
        with contextlib.suppress(OSError):
            os.remove(self._UPDATE_LOCK_PATH)

    async def apply_update(self, check_opportune: bool = False) -> dict:
        """Apply a pending update: recreate the container with the new image,
        verify the tunnel, roll back on failure (best-effort).

        Args:
            check_opportune: re-check opportune-ness INSIDE the lock
                ([21] TOCTOU fix) and skip when live free streams would be
                cut. The background updater and the manual /api/vpn/update
                endpoint pass True; the lock is held across the whole apply
                (which can take minutes), so the check must happen here, not
                before acquiring.
        """
        rt = get_runtime()
        _auth_connect_done = rt._auth_connect_done
        _auth_gate = rt._auth_gate
        _auth_record_failure = rt._auth_record_failure
        asyncio = rt.asyncio
        logger = rt.logger
        time = rt.time
        async with self._lock:
            if not self._update_available:
                return {"ok": False, "error": "aucune mise à jour disponible"}
            if check_opportune and not self._update_opportune():
                return {"ok": False, "error": "pas opportun (trafic actif)"}
            if check_opportune and self._active_free_streams > 0:
                return {"ok": False, "error": "streams gratuits actifs — mise à jour reportée"}
            if not self._acquire_update_lock():
                return {"ok": False, "error": "une autre instance applique déjà une mise à jour"}
            try:
                compose_file = self._compose_file_path()
                # [fiab 09/09] recréation = VRAI AUTH : gate, slot libéré dès
                # le compose lancé (le wait ne fait que poller).
                await _auth_gate()
                try:
                    result = await asyncio.to_thread(
                        self._docker_run,
                        [
                            "compose",
                            "-f",
                            compose_file,
                            "up",
                            "-d",
                            "--pull",
                            "never",
                            self._compose_service,
                        ],
                        120,
                        env=self._compose_env(),
                    )
                finally:
                    _auth_connect_done()
                if result.returncode != 0:
                    raise RuntimeError(result.stderr.strip() or result.stdout.strip())
                started_at = await self._wait_healthy(timeout=120)
                if started_at is None:
                    raise RuntimeError("tunnel non sain après mise à jour")
                if await self._check_auth_failed(started_at):
                    self._auth_failed = True
                    _auth_record_failure()
                    raise RuntimeError("AUTH_FAILED après mise à jour")
                self._auth_failed = False
                # Fresh IP + NEW identity: the recreate re-picked a server, so
                # validate the IP is not recent on either station and advance
                # the identity ([plan] C.4). Failure rolls back below.
                if not await self._finalize_ip(allow_stale=False):
                    raise RuntimeError("impossible de finaliser une nouvelle IP après mise à jour")
                # force: container was just recreated — a cached status
                # would report the pre-update container ([37]).
                # The recreate IS a gluetun recovery: snap the churn scan
                # window AFTER it, or pre-update restart markers would
                # re-arm the egress watchdog for nothing (same anti
                # stale-marker pattern as the watchdog recovery).
                self._restart_churn_recovered_at = time.time()
                self._churn_next_due = 0.0  # [v10 §14.1.10] re-scan frais immédiat
                await self.refresh_status(force=True)
                self._update_available = False
                self._update_applied_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                self._update_known_since = None
                self._update_old_image_id = None
                self.save_state()
                logger.info(
                    "[vpn-update] applied — container recreated with new image (IP %s)",
                    self._current_ip,
                )
                return {"ok": True, "ip": self._current_ip}
            except Exception as e:
                self._update_last_error = str(e)
                logger.error("[vpn-update] apply failed, rolling back: %s", e)
                await self._rollback_update(self._update_old_image_id)
                return {"ok": False, "error": str(e)}
            finally:
                self._release_update_lock()

    async def _rollback_update(self, old_image_id: str | None) -> None:
        """Best-effort rollback: re-tag the previous image and recreate."""
        rt = get_runtime()
        asyncio = rt.asyncio
        logger = rt.logger
        time = rt.time
        if not old_image_id:
            logger.error("[vpn-update] no previous image ID — cannot roll back")
            return
        try:
            image = "qmcgaw/gluetun"
            await asyncio.to_thread(self._docker_run, ["tag", old_image_id, image], 30)
            compose_file = self._compose_file_path()
            await asyncio.to_thread(
                self._docker_run,
                [
                    "compose",
                    "-f",
                    compose_file,
                    "up",
                    "-d",
                    "--pull",
                    "never",
                    self._compose_service,
                ],
                120,
                env=self._compose_env(),
            )
            # force: container was just recreated — see _apply_update ([37]).
            # Same churn-scan snap as _apply_update (the recreate is a
            # recovery; pre-rollback markers must not re-arm the watchdog).
            self._restart_churn_recovered_at = time.time()
            self._churn_next_due = 0.0  # [v10 §14.1.10] re-scan frais immédiat
            await self.refresh_status(force=True)
            logger.warning("[vpn-update] rolled back to previous image %s", old_image_id[:19])
        except Exception as e:
            logger.error("[vpn-update] rollback failed: %s", e)

    def _update_opportune(self) -> bool:
        """Decide whether NOW is a good moment to apply a pending update.

        - tunnel down           → apply immediately (no traffic at risk)
        - nightly window (03:00-05:00 local) AND idle ≥ N min → apply
        - known for > max_defer_hours → apply anyway
        - otherwise             → wait for the next tick
        """
        rt = get_runtime()
        VPNState = rt.VPNState
        logger = rt.logger
        time = rt.time
        if self._status != VPNState.CONNECTED:
            return True  # tunnel down: nothing to disrupt
        if (
            self._update_known_since
            and time.monotonic() - self._update_known_since > self._update_max_defer_hours * 3600
        ):
            logger.info("[vpn-update] deferring >%dh — applying anyway", self._update_max_defer_hours)
            return True
        try:
            start_str, end_str = self._update_apply_window.split("-")
            start_h = int(start_str.split(":")[0])
            end_h = int(end_str.split(":")[0])
        except (ValueError, AttributeError):
            start_h, end_h = 3, 5
        in_window = start_h <= time.localtime().tm_hour < end_h
        if not in_window:
            return False
        return bool(
            self._last_free_request_at is None
            or time.monotonic() - self._last_free_request_at >= self._update_idle_minutes * 60
        )

    async def _updater_loop(self) -> None:
        """Background loop: detect available updates and apply them at the
        most opportune moment, pour TOUTE la flotte depuis la station 1.

        [roadmap] L'ancien loop par manager comparait le digest du tag partagé
        avant/après son propre pull : après la première station, les autres ne
        voyaient plus de delta et restaient sur l'ancienne image. Un seul
        updater coordonné élimine cette course.
        """
        rt = get_runtime()
        asyncio = rt.asyncio
        logger = rt.logger
        shared_state = rt.shared_state
        if int(getattr(self, "_station", 1)) != 1:
            return
        try:
            _idx = max(0, int(getattr(self, "_station", 1)) - 1)
            await asyncio.sleep(_idx * 90)
        except asyncio.CancelledError:
            raise
        while True:
            try:
                if await self.check_update() and self._update_opportune():
                    managers = list(getattr(shared_state, "vpn_managers", None) or [])
                    from ops.updater import apply_fleet_update

                    res = await apply_fleet_update(managers, self)
                    if not res.get("ok"):
                        logger.warning("[vpn-update] fleet update failed: %s", res.get("errors"))
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error("[vpn-update] background loop error: %s", e)
            await asyncio.sleep(self._update_check_interval)
