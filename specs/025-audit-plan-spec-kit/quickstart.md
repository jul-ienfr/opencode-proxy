# Quickstart — preuves par lot (P0 → P3)

Commandes de validation par lot. Un lot est fermé quand **toutes** ses
commandes passent et que spec/plan/changelog/config/`debt.md` sont mis à jour
dans le même lot (constitution XVII). Depuis la racine du dépôt.

## P0 — Preuve verte

```powershell
# 1. Bug rotation restauré (FR-001)
python -m pytest tests -k "rotation" -q
ruff check free/rotation.py          # F821 _under_test = 0

# 2. Suite complète (FR-002) — même commande que l'audit
python -m pytest -p no:socket -p no:homeassistant -q

# 3. Contrats en local Windows (FR-003)
python scripts/ci_contracts.py

# 4. Ruff (FR-004)
ruff check .
ruff format --check .

# 5. Config (FR-006/FR-027 partiel)
python scripts/config_audit.py --strict

# 6. Boot budget (garde-fou, constitution XVII)
python -c "import time; t=time.time(); import opencode; print(int((time.time()-t)*1000))"
```

## P1 — Jambe gratuite fiable

```powershell
# Masquage fail-closed + identité IP vide (FR-007/008, US2)
python -m pytest tests -k "mask or station_identity" -q
python scripts/audit_ip_correlation.py

# Quota persisté : cycle 200 -> restart -> 429 < 5 min (FR-009/010, US3)
python -m pytest tests -k "quota_ledger" -q

# DNS unique + fork versionné (FR-011/012/013, US4)
docker inspect <conteneurs> --format "{{json .Config.Env}}" | Select-String "DNS_"
docker compose -f docker-compose.yml -f deploy/compose/compose-control-plane-1.yml config
git ls-files gluetun | Measure-Object -Line   # > 0, ou .gitmodules présent

# Bascule bornée (FR-014, US5)
python -m pytest tests -k "control_plane" -q

# Horloges unifiées + promotion prouvée (FR-015/016, US6)
python -m pytest tests -k "free_pool or free_models" -q
```

Live (borné, jamais sur IP en service) : vérifier sur 6 min — 0
`ladder exhausted`, healthcheck icmp OK, egress distincts par station.

## P2 — Modularité

```powershell
# Taille des modules sans relever la baseline (FR-023)
python scripts/module_size_audit.py
python -m pytest tests -k "module_size" -q

# Suite complète après chaque extraction (FR-018..FR-022)
python -m pytest -p no:socket -p no:homeassistant -q

# Imports tardifs dans opencode.py (doit baisser)
python -c "import ast; t=ast.parse(open('opencode.py',encoding='utf-8').read()); print(sum(1 for n in ast.walk(t) if isinstance(n,(ast.Import,ast.ImportFrom))))"
```

## P3 — Hygiène durable

```powershell
ruff check .                         # paliers B023/E501/S/PERF/SIM activés et verts
mypy opencode.py free vpn app/protocol   # liste bloquante étendue
python scripts/config_audit.py --strict  # 0 dead / 0 missing
python scripts/platform_audit.py --strict
python -m pytest -m "not docker" -q  # gate par défaut (job docker séparé en CI)
```

## Gates avant merge (chaque lot)

```powershell
python -m pytest -m "not docker" -q
python scripts/config_audit.py --strict
python scripts/platform_audit.py --strict
python -m pytest tests/test_option_map.py -q
npm run check   # si l'UI dashboard est touchée
```

Matrice CI Windows + Linux (constitution XV) : un vert local doit impliquer
un vert CI (FR-005).
