# Implementation Plan: Audit complet et plan d'exécution (Spec Kit)

**Branch**: `025-audit-plan-spec-kit` | **Date**: 2026-12-14
**Spec**: [spec.md](./spec.md) | **Tasks**: [tasks.md](./tasks.md) |
**Research**: [research.md](./research.md) | **Data model**: [data-model.md](./data-model.md) |
**Contracts**: [contracts/invariants.md](./contracts/invariants.md)
**Audit source** : `docs/audits/2026-12-13-audit-complet-plan.md` (corrigé
2026-12-13 : fork Gluetun présent localement, non versionné).

## Summary

L'audit du 2026-12-13 établit que le proxy **tourne et sert** (15/19 stations
utilisables, `/health` OK, 6/6 NordVPN `connected`, corrélation WARP-1/WARP-2 :
0 champ partagé), mais que la **preuve de non-régression est rouge partout**
(69 FAILED, contrats 519/519 ERROR, ruff 156, mypy 383) et que la **jambe
gratuite a 3 défauts de fond** : masquage du prompt **fail-open**
(`opencode.py:8921-8923`), `last_ok_at` **perdu en sqlite** (pas de colonne
`quota_buckets`), DNS à **trois configs contradictoires** — avec une priorité
désormais vérifiée dans le fork (échelle prime en fail-open, legacy en dernier
recours ; voir [research.md](./research.md) §D2).

Le plan attaque dans l'ordre imposé par les preuves :

```mermaid
flowchart LR
  P0["P0 Rendre la preuve verte<br/>69 FAILED, contrats, ruff, CI"] --> P1["P1 Fiabiliser la jambe free<br/>masquage, sqlite, DNS, bascule"]
  P1 --> P2["P2 Modularité par extraction<br/>handlers, free/engine, lifespan, db writer"]
  P2 --> P3["P3 Hygiène durable<br/>ruff/mypy durcis, couverture par module"]
```

Chaque lot se termine par sa preuve ; aucun lot « big bang » (strangler,
constitution XIV). Aucune phase ne touche la jambe payante.

## Technical Context

**Language/Version** : Python 3.12+ (proxy), Go (fork Gluetun local)
**Primary Dependencies** : FastAPI, curl_cffi (empreinte TLS), SQLite WAL,
Docker Compose + fork Gluetun `gluetun-016:local` (présent dans `gluetun/`,
non versionné — FR-013)
**Storage** : `registry.db` (autorité, constitution III), `quota_buckets`
(sqlite, colonne `last_ok_at` à ajouter), exports JSON en lecture seule
**Testing** : pytest (~10 300 items), `scripts/ci_contracts.py` (519 tests),
ruff, mypy, `config_audit.py --strict`, `module_size_audit.py`,
`platform_audit.py`, `scripts/audit_ip_correlation.py`
**Target Platform** : Windows 11 (poste opérateur, prod locale), Linux (CI) —
constitution XV : matrice des deux côtés
**Project Type** : service web unique + flotte de stations VPN (6 NordVPN +
WARP) + fork Gluetun Go
**Performance Goals** : boot `import opencode` ≤ 1 200 ms avec marge (mesuré
1,06–1,20 s) ; aucun import lourd nouveau au boot ; API catalogue p95 < 500 ms
pour 1 000 options (constitution XVII)
**Constraints** : free uniquement (X) ; 6 stations ; quota par IP (II/V) ;
`reset_at` fournisseur uniquement (IV) ; format-429 = quarantaine IP 24 h
(XVIII) ; aucun processus lancé n'ouvre de fenêtre (XVI) ; seuils dans
`config.yaml`
**Scale/Scope** : 368 fichiers prod, ~145 k lignes Python, monolithe
`opencode.py` 34 160 lignes, 19 stations au moment de l'audit (15 utilisables)

## Constitution Check

*GATE : doit passer avant la Phase 0 et être revérifié après chaque phase.
Principe XVII : les cinq propriétés sont des gates mesurables, pas des
intentions.*

| Principe | Gate | Statut actuel (audit 13/12) | Cible après ce plan |
|---|---|---|---|
| I — disponibilité mesurée | preuves horodatées, `usable` = preuve 200 | ⚠️ partiel (masquage/identité) | PASS (FR-007/008/016) |
| II/V — 3 objets, unicité IP | claim exclusif, cooldown sur l'IP | ⚠️ IP vide = identité station | PASS (FR-008) |
| III/XIII — autorité + migrations | `registry.db` seule vérité, migrations testées | ❌ `last_ok_at` absent en sqlite | PASS (FR-009, migration sur copie) |
| IV/XVIII — reset barrière, format-429 | `reset_at` fournisseur ; 24 h sur format | ⚠️ règle 120 s aveugle après restart | PASS (FR-010) |
| VII — aucune preuve, aucun succès | 200 avec contenu ; masquage fail-closed | ❌ fail-open mesuré (`:8921-8923`) | PASS (FR-007) |
| X — dégradation explicite, reste free | jamais de repli payant silencieux | ✅ tenu | PASS (inchangé) |
| XI — fallbacks multiples | DNS ordonné, aucune dépendance unique | ❌ 3 configs DNS contradictoires | PASS (FR-011/012) |
| XIV/XVII — modularité, gates | ≤ 1 500 l./module, 0 P0 aux gates | ❌ 8 violations, suite rouge | PASS (P0 + P2 + P3) |
| XV — multiplateforme | gate non-Docker Windows + Linux | ❌ contrats muets en Windows | PASS (FR-003/005) |
| XVI — exécution silencieuse | `run_hidden`, 0 fenêtre | ✅ tenu (à conserver) | PASS (inchangé) |
| XVII — qualité mesurable | ruff/mypy/config verts, couverture | ❌ ruff 156, mypy 383, 69 FAILED | PASS (FR-001–006) |

**Écarts assumés et tracés** : aucun écart de principe n'est introduit. Les
violations ci-dessus sont l'état mesuré que le plan ferme ; la dette est
suivie dans `debt.md` (constitution XIV) au fil des lots.

## Project Structure

### Documentation (this feature)

```text
specs/025-audit-plan-spec-kit/
├── spec.md                  # exigences FR-001..FR-028, scénarios US1..US8
├── plan.md                  # ce fichier
├── research.md              # Phase 0 : décisions D1..D6 (DNS/fork inclus)
├── data-model.md            # Phase 1 : entités + migration last_ok_at
├── quickstart.md            # Phase 1 : commandes de preuve par lot
├── contracts/
│   └── invariants.md        # invariants testables (masquage, quota, DNS)
├── checklists/
│   └── requirements.md      # qualité des exigences (speckit.checklist)
└── tasks.md                 # Phase 2 : T001.. par lot P0..P3
```

### Source Code (repository root)

```text
opencode.py                  # monolithe 34 160 l. — extraction P2 (façade conservée)
app/handlers/                # P2.1 : messages, chat_completions, responses, systemone
app/db/writer.py             # P2.4 : _db_writer_loop, _save_request, compteurs
server/lifespan.py           # P2.3 : lifespan 1 192 l. + superviseurs dédupliqués
free/engine.py               # P2.2 : orchestration free (état injecté)
free/pool/__init__.py        # 8 907 l. — dé-substitué en sous-modules (P2.6, FR-023)
free/quota_ledger.py         # FR-009/010 : last_ok_at en sqlite
free/station_identity.py     # FR-007/008 : fail-closed, IP vide
free/rotation.py:570         # FR-001 : _under_test indéfini
vpn/manager.py               # 11 576 l. — dé-substitué (P2.6, FR-023)
dashboard/api.py             # 3 087 l. — routes restantes → dashboard/routers/
config/settings.py           # FR-016 : promotion announce-only
docker-compose.yml           # FR-011 : DNS_UPSTREAM_RESOLVER_TYPE=doh (à retirer)
deploy/compose/              # FR-011/014 : overlays control-plane + dns-chain
gluetun/                     # fork Go présent, NON versionné (FR-013)
scripts/                     # gates : ci_contracts, config_audit, gate.ps1
tests/                       # ~10 300 items ; groupes FAILED à trancher (P0)
```

**Structure Decision** : extraction par strangler (constitution XIV) — chaque
nouveau module vit à côté de l'ancien, garde des alias de ré-export dans
`opencode.py` pour les 163 fichiers de tests qui l'importent, puis
l'ancien chemin est décommissionné quand la suite est verte. Aucun nouveau
fichier > 1 500 lignes (gate `test_module_size_gate`).

## Complexity Tracking

| Violation / écart | Pourquoi il est nécessaire | Alternative plus simple rejetée parce que |
|---|---|---|
| Façade `opencode.py` conservée pendant P2 | 163 fichiers de tests importent le monolithe ; casser les imports d'un coup = big bang | Réécriture directe : viole XIV (strangler) et rend la preuve illisible |
| Colonne `last_ok_at` ajoutée à `quota_buckets` | La règle 120 s/5 min doit survivre au restart (FR-009/010) | Recomputage au boot : fabrique un « dernier 200 » fictif (défaut actuel) |
| Fork Gluetun versionné dans le dépôt | Sans lui, ni `/v1/vpn/switch` ni l'échelle DNS ne sont reproductibles (FR-013) | Image externe non tracée : c'est l'état actuel, précisément le défaut |

## Ordre d'exécution

```mermaid
flowchart TD
  P0["P0 — Preuve verte<br/>FR-001..FR-006"] --> P1["P1 — Jambe free fiable<br/>FR-007..FR-017"]
  P1 --> P2["P2 — Modularité<br/>FR-018..FR-023"]
  P2 --> P3["P3 — Hygiène durable<br/>FR-024..FR-028"]
```

- **P0** ferme FR-001→FR-006 (US1). Aucun refactor avant la preuve verte.
- **P1** ferme FR-007→FR-017 (US2–US6) : masquage fail-closed, persistance
  quota, DNS unique + fork versionné, deadline globale, horloges unifiées.
- **P2** ferme FR-018→FR-023 (US7) : extractions dans l'ordre handlers →
  free/engine → lifespan → DB writer → cycle → dé-substitution.
- **P3** ferme FR-024→FR-028 (US8) : durcissements par paliers, couverture
  par module, docker en job dédié, nettoyage, sha256 épinglés.

Chaque lot se termine par les commandes de `quickstart.md` et met à jour
spec/plan/changelog/config/`debt.md` dans le même lot (constitution XVII).
