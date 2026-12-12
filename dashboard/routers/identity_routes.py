"""Non-corrélation des egress : ce que le provider voit par IP ou par station.

Deux vues en lecture seule sur les rapports d'identité de la jambe free :

* ``/api/free/correlation?ips=a,b`` — chemin vault (identité par IP) ;
* ``/api/free/correlation/stations?labels=A,B`` — chemin station (production).

Les getters sont injectés : le routeur ne dépend pas d'``opencode`` et reste
testable seul.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from fastapi import FastAPI, Request


def _csv(value: str) -> list[str]:
    return [item.strip() for item in str(value or "").split(",") if item.strip()]


def register_identity_routes(
    app: FastAPI,
    *,
    token_checker: Callable[[Request], Any],
    ip_report_getter: Callable[[list[str]], dict[str, Any]],
    station_report_getter: Callable[[list[str]], dict[str, Any]],
) -> None:
    @app.get("/api/free/correlation")
    async def get_ip_correlation(request: Request, ips: str = ""):
        err = token_checker(request)
        if err:
            return err
        values = _csv(ips)
        if len(values) < 2:
            return {"error": "indiquer au moins deux IP : ?ips=1.2.3.4,5.6.7.8"}
        return await asyncio.to_thread(ip_report_getter, values)

    @app.get("/api/free/correlation/stations")
    async def get_station_correlation(request: Request, labels: str = ""):
        err = token_checker(request)
        if err:
            return err
        values = _csv(labels)
        if len(values) < 2:
            return {"error": "indiquer au moins deux labels : ?labels=WARP-1,WARP-2"}
        return await asyncio.to_thread(station_report_getter, values)
