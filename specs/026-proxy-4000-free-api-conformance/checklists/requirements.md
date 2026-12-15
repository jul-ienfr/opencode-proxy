# Checklist: Requirements Quality — Correction proxy 4000 (jambe free conforme à l'API)

**Purpose**: vérifier que spec/plan/tasks décrivent des exigences de qualité
mesurables, traçables à la campagne du 2026-12-15 (D1–D5) et à la
constitution v1.3.2.
**Created**: 2026-12-15
**Feature**: [../spec.md](../spec.md) · [../plan.md](../plan.md) · [../tasks.md](../tasks.md)

**Note**: artefact de revue qualité des exigences (`/speckit.checklist`).
`[x]` = critère de qualité des exigences satisfait après revue — pas « code
livré ». L'implémentation ne démarre que lorsque les cases bloquantes sont
revues ; `/speckit.implement` lit cet état sans le modifier.

## Traçabilité campagne → exigences → tâches

- [x] CHK001 Chaque défaut de la campagne (D1 CLI servi en API, D2 notices
  28/28 erronées, D3 outils t1/t2/t3 à 0 `tool_calls`, D4 en-têtes de tier
  3/28, D5 usage nul) est couvert par au moins un FR, un invariant et une
  tâche T avec preuve attendue.
- [x] CHK002 La correction de cause D3 (revue du 2026-12-15 :
  `_strict_official_chat_body:8413` remplace `tools`, `:8383-8387` supprime le
  system client) est présente partout où le plan d'origine citait l'ancienne
  cause : spec US3/FR-007/008, research R2, plan (Summary + Structure),
  INV-4, tâches P0-3. Aucune occurrence résiduelle de « les outils du client
  ne sont ni transmis ni honorés » comme diagnostic.
- [x] CHK003 D4/D5 sont traités comme symptômes de D1 (US4 en P2, tests de
  non-régression), pas comme chantiers séparés avec double implémentation.
- [x] CHK004 Les limites honnêtes de la campagne sont reprises : passe CLI
  invalide pour juger le modèle ; harnais à variante sans outils requise ;
  identité 1017/1214 indiscernable (jamais présentée comme preuve).

## Mesurabilité

- [x] CHK005 Chaque FR est vérifiable par une commande, un test ou la batterie
  nommée (quickstart.md) — aucun « améliorer la conformité » sans seuil.
- [x] CHK006 Les critères SC-001..SC-006 sont chiffrés (30/30 propres, 0
  notice parasite, `tool_calls` 3/2/1, en-têtes 100 %, gates vertes).
- [x] CHK007 Les seuils et flags vivent dans `config.yaml` quand ils sont
  opérationnels (`free.official_cli`, `strict_free`) ; les défauts cités sont
  documentés, pas des constantes cachées.

## Constitution

- [x] CHK008 Aucun FR ne contredit les principes I–XVIII ; les gates du
  Constitution Check du plan sont revérifiées après chaque lot.
- [x] CHK009 Free uniquement (X) : aucun repli payant silencieux dans les
  tâches ; refus 501 explicite par défaut ; `strict_free: true` tenu.
- [x] CHK010 Aucune sonde quota sur IP en service (IV/XVIII) : preuves =
  tests + batterie opérateur existante, bornées.
- [x] CHK011 Matrice Windows/Linux (XV) rappelée dans quickstart ; exécution
  silencieuse (XVI) inchangée (CLI déjà via `run_hidden`).

## Ordre et indépendance

- [x] CHK012 L'ordre P0-1 → P0-2 → P0-3 → P1 est justifié (research R5 :
  sécurité CLI d'abord) ; le critère global SC-005 est mesuré sur le chemin
  direct.
- [x] CHK013 Chaque user story est testable indépendamment (test nommé dans
  la spec) et livrable seule (MVP = US1, puis incréments).
- [x] CHK014 Les tasks parallélisables (`[P]`) touchent des fichiers
  différents ; les dépendances sont explicites dans tasks.md.

## Notes

- Marquer `[x]` seulement après revue confirmant le critère de qualité.
- Laisser décoché tant qu'une clarification ou une correction est requise.
- `checklists/requirements.md` suit le cycle `/speckit.specify` /
  `/speckit.clarify` ; ne pas le confondre avec l'état d'implémentation.
