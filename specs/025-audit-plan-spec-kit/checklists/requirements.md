# Checklist: Requirements Quality — Audit complet et plan d'exécution

**Purpose**: vérifier que spec/plan/tasks décrivent des exigences de qualité
mesurables, traçables à l'audit du 2026-12-13 et à la constitution v1.3.2.
**Created**: 2026-12-14
**Feature**: [../spec.md](../spec.md) · [../plan.md](../plan.md) · [../tasks.md](../tasks.md)

**Note**: artefact de revue qualité des exigences (`/speckit.checklist`).
`[x]` = critère de qualité des exigences satisfait après revue — pas « code
livré ». L'implémentation ne démarre que lorsque les cases bloquantes sont
revues ; `/speckit.implement` lit cet état sans le modifier.

## Traçabilité audit → exigences → tâches

- [ ] CHK001 Chaque constat chiffré de l'audit (§1 : 69 FAILED, 519 ERROR,
  ruff 156, mypy 383, 8 violations de taille, boot 1,06–1,20 s) est couvert
  par au moins un FR et une tâche T avec preuve attendue.
- [ ] CHK002 Les 3 défauts de fond de la jambe free (masquage fail-open,
  `last_ok_at` sqlite, DNS contradictoire) ont chacun un scénario US, des FR,
  des invariants et des tâches dédiées — pas une mention vague.
- [ ] CHK003 La correction Gluetun est intégrée partout où l'audit la citait :
  spec §7, plan (Constitution Check + D2/D3 de research), FR-011/FR-013,
  INV-4/INV-5, tâches DNS/fork. Aucune occurrence résiduelle de « fork hors
  dépôt » dans le périmètre 025.
- [ ] CHK004 Les limites honnêtes de l'audit sont reprises : aucun appel free
  réel sur IP en service ; dossier local ↔ image non prouvés ; totaux pytest
  estimés ; 519 ERROR à trancher.

## Mesurabilité

- [ ] CHK005 Chaque FR est vérifiable par une commande, un test ou une
  inspection nommée (quickstart.md) — aucun « améliorer » sans seuil.
- [ ] CHK006 Les critères SC-001..SC-009 sont chiffrés (0 FAILED, 120 s,
  6 min, ≤ 1 200 ms, 0 `ladder exhausted`, 0 modèle `served` non prouvé).
- [ ] CHK007 Les seuils vivent dans `config.yaml` quand ils sont
  opérationnels (constitution) ; les valeurs citées sont des défauts
  documentés, pas des constantes cachées.

## Constitution

- [ ] CHK008 Aucun FR ne contredit les principes I–XVIII ; les gates du
  Constitution Check du plan sont revérifiées après chaque lot.
- [ ] CHK009 Free uniquement (X) : aucun repli payant, aucun second compte,
  aucune sonde sur IP en service (IV/XVIII) dans les tâches.
- [ ] CHK010 Migration `last_ok_at` versionnée, testée sur copie, rollback
  par backup (XIII) — tâche explicite, pas implicite.
- [ ] CHK011 Matrice Windows/Linux (XV) et exécution silencieuse (XVI)
  rappelées dans les preuves P0/P3.

## Ordre et indépendance

- [ ] CHK012 L'ordre P0 → P1 → P2 → P3 est justifié (research D1) ; P2
  n'utilise pas de big bang (strangler + façade, XIV).
- [ ] CHK013 Chaque user story est testable indépendamment (test nommé dans
  la spec) et livrable seule (MVP = US1, puis incréments).
- [ ] CHK014 Les tasks parallélisables (`[P]`) touchent des fichiers
  différents ; les dépendances sont explicites dans tasks.md.

## Notes

- Marquer `[x]` seulement après revue confirmant le critère de qualité.
- Laisser décoché tant qu'une clarification ou une correction est requise.
- `checklists/requirements.md` suit le cycle `/speckit.specify` /
  `/speckit.clarify` ; ne pas le confondre avec l'état d'implémentation.
