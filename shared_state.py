"""
Shared state module for cross-module access.

Avoids circular imports and module loading issues between opencode.py
and dashboard/api.py by providing a single source of truth for
shared objects like VPN manager and free IP pool.
"""

from __future__ import annotations

import asyncio
from typing import Any

vpn_manager: Any = None
vpn_manager_2: Any = None  # retro-compat alias for station 2 (see vpn_managers)
free_ip_pool: Any = None
# Cross-station shared rotation registry (SharedRotationState) — created by
# opencode.py's lifespan once the VPN subsystem boots (None before then).
shared_rotation: Any = None
# [plan 18/08 §4] Active VPN station registry — SOURCE OF TRUTH for the
# N-station hot-reload (GUI dropdown 1-10). 1-indexed list: [0] = station 1,
# [1] = station 2, ... Set by opencode.py's lifespan and updated by
# `_apply_station_count` on hot reload. `vpn_manager` (and any legacy
# manager_2 references in callers) remain retro-compat aliases — all reads
# here must go through the registry.
vpn_managers: list = []
# [plan v10 §4 Lot 1] Superviseurs par station (StationSupervisor) — alignés
# 1:1 avec vpn_managers (même ordre, même sid). Les managers NUS restent la
# registry source de vérité pour les consumers existants ; les superviseurs
# portent l'état d'isolation (tracker latence, breaker local, warm-up).
# Escape hatch : supervisor.enabled=false dans config.yaml → liste vide.
station_supervisors: list = []
# [v6 100%] boot_error — set by lifespan after gather(m.start()) if connected < n (P0-2)
boot_error: str | None = None
# [vitesse max] boot non-bloquant — gate + handles des tâches de fond :
# docker_ready: None (ensure en cours) / True (daemon UP) / False (fail-soft).
# reconcile_task / boot_fanout_task : handles annulés/attendus (borné 5 s) au
# shutdown pour éviter "task destroyed pending".
docker_ready: bool | None = None
reconcile_task: asyncio.Task[Any] | None = None
boot_fanout_task: asyncio.Task[Any] | None = None
# [plan v10 §3.6] moteur latence-adaptive (latency_rotation.LatencyEngine),
# publié par le lifespan ; None avant le boot / après shutdown.
latency_engine: Any = None
# [plan C] docker event watcher (docker_events.DockerEventWatcher), démarqué
# en tâche de fond ; None avant le boot / après shutdown.
docker_event_watcher: Any = None
# [013-egress-catalog] runtime du catalogue egress (free.egress_catalog),
# publié par le lifespan ; None avant le boot / après shutdown.
egress_catalog_runtime: Any = None
# [qualifiers 2026-11-11] manager des slots 7-10 ; None avant le boot / fermé.
qualifier_manager: Any = None
