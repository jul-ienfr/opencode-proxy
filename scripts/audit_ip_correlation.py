#!/usr/bin/env python3
"""Audit de non-corrélation : ce que le provider voit pour chaque IP.

Pour une liste d'IP d'egress, construit l'identité observée par l'amont
(project, User-Agent, racine ``<env>``, date, empreinte du corps) et signale
les champs dont la valeur est identique sur plusieurs IP — c'est-à-dire les
corrélations qui permettent de déduire qu'un seul client est derrière.

``ua`` est volontairement partagé (le gate exige l'UA du client officiel) et
n'est pas compté comme défaut tant que la diversité de versions n'a pas été
mesurée contre le gate.

Usage :
    python scripts/audit_ip_correlation.py --ips 1.2.3.4,5.6.7.8
    python scripts/audit_ip_correlation.py --stations WARP-1,WARP-2,WARP-3
    python scripts/audit_ip_correlation.py --ips 1.2.3.4,5.6.7.8 --json

Le mode ``--ips`` audite le chemin vault (identité par IP). Le mode
``--stations`` audite le chemin station, celui qui tourne en production
(``free.station_identity: true``) : il montre notamment que l'UA y est
structurellement identique pour toutes les stations, tant que la diversité de
versions n'a pas été mesurée contre le gate.

Sortie : code 0 si aucun champ corrélé, 1 sinon.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import opencode as oc  # noqa: E402


def _csv(value: str) -> list[str]:
    return [item.strip() for item in str(value or "").split(",") if item.strip()]


def _print_ips(report: dict) -> None:
    print(f"IP auditées : {len(report['ips'])}")
    for ip in report["ips"]:
        row = report["per_ip"][ip]
        print(
            f"  {ip:20} project={row['project'][:12]:12} "
            f"root={row['env_root']:28} date={row['date']:16} "
            f"body={row['body_sha'][:12]}"
        )


def _print_stations(report: dict) -> None:
    print(f"Stations auditées : {len(report['labels'])}")
    for label in report["labels"]:
        row = report["per_label"][label]
        if "error" in row:
            print(f"  {label:16} ERREUR: {row['error']}")
            continue
        print(
            f"  {label:16} version={row['version']:6} "
            f"profile={str(row.get('profile') or 'AUCUN'):20} "
            f"project={row['project'][:12]:12} ua={row['ua']}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Audit de non-corrélation des egress (jambe free)"
    )
    parser.add_argument(
        "--ips",
        default="",
        help="IP d'egress séparées par des virgules (chemin vault)",
    )
    parser.add_argument(
        "--stations",
        default="",
        help="labels de station séparés par des virgules (chemin station, prod)",
    )
    parser.add_argument("--json", action="store_true", help="sortie JSON brute")
    args = parser.parse_args(argv)

    mode = "ips" if args.ips else ("stations" if args.stations else "")
    if not mode:
        print("indiquer --ips ou --stations", file=sys.stderr)
        return 2

    if mode == "ips":
        ips = _csv(args.ips)
        if len(ips) < 2:
            print("il faut au moins deux IP pour mesurer une corrélation", file=sys.stderr)
            return 2
        report = oc._free_correlation_report(ips)
        printer = _print_ips
    else:
        labels = _csv(args.stations)
        if len(labels) < 2:
            print("il faut au moins deux stations pour mesurer une corrélation", file=sys.stderr)
            return 2
        report = oc._free_station_correlation_report(labels)
        printer = _print_stations

    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        printer(report)
        print()
        if report["known_shared"]:
            print(
                "Partagé volontairement (mesure gate requise) : "
                + ", ".join(report["known_shared"])
            )
        if report["correlated"]:
            print("CORRÉLÉ (défaut) : " + ", ".join(report["correlated"]))
            for field in report["correlated"]:
                print(f"  {field} = {report['shared'][field]}")
        else:
            print("Aucun champ corrélé : les egress sont indistinguables entre eux.")
    return 0 if not report["correlated"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
