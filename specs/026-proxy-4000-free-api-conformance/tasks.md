---
description: "Task list for proxy 4000 free API conformance correction"
---

# Tasks: Correction proxy 4000 -- jambe free conforme a l'API (CLI, notices, outils)

**Input**: Design documents from `/specs/026-proxy-4000-free-api-conformance/`

**Prerequisites**: plan.md (required), spec.md (required for user stories), research.md, data-model.md, contracts/

**Tests**: Tests are included -- each P0 lot starts with a failing test or a named battery check (constitution XVII: `[x]` requires executed proof, never "code written").

**Organization**: Tasks are grouped by user story to enable independent implementation and testing of each story. `[P]` = parallelisable (different files).

## Format: `[ID] [P?] [Story] Description`

- **[P]**: Can run in parallel (different files, no dependencies)
- **[Story]**: Which user story this task belongs to (US1..US5)
- Include exact file paths in descriptions

## Path Conventions

- **Single project**: paths are repository-root relative (`opencode.py`, `config/`, `tests/`)
- Battery: external operator harness `C:\Users\julie\OpenBot\Shared\ds-version-test\`

## Phase 1: Setup (Shared Infrastructure)

**Purpose**: Reproducible measurement before any fix -- without these, SC-001 cannot be proven after the fact.

- [x] T001 Cartographier tous les appelants API de `_official_cli_free_attempt`
  / `free/official_cli.run` dans `opencode.py` (handlers chat confirmes
  `:27876-27899` ; verifier messages, responses et le second essai sur 429,
  `opencode.py:17673` d'apres la revue du 2026-12-15). **Preuve** :
  liste exhaustive des sites dans `docs/evidence/` ; distinction
  handlers API (a retirer) vs sondes internes directes (a conserver).
  (FR-002, INV-1)
- [x] T002 [P] Preparer la variante de batterie explicite **sans `tools`** :
  reverifier `run_arm.py:79` (outil factice toujours envoye, d'apres la revue
  du 2026-12-15), ajouter le mode sans outils dans
  `C:\Users\julie\OpenBot\Shared\ds-version-test\`, et mesurer la baseline
  429 actuelle en **une** passe bornee. **Preuve** : baseline consignÃ©e
  (taux 429, artefacts presents) avant tout correctif. (SC-001, research R6)

**Checkpoint**: Baseline mesuree, appelants cartographies -- les correctifs P0 peuvent commencer.

---

## Phase 2: Foundational (Blocking Prerequisites)

**Purpose**: The immediate, reversible safety flip. No user story work on tools/notices starts before the CLI stops serving ordinary API requests (D1 executes shell on the host).

- [x] T003 [P0] [US1] Poser `free.official_cli: false` dans `config.yaml:1064`
  (defaut sur, reversible par config). **Preuve** : recherche
  `official_cli` dans `config.yaml` -> `false` ; redemarrage du proxy,
  batterie sans outils (T002) rejouee -> 0 artefact (SC-001).
  (FR-001, INV-1/INV-2)

**Checkpoint**: Incident D1 contenu par config -- test T004 verrouille le code ensuite.

---

## Phase 3: User Story 1 - CLI hors API (Priority: P1) MVP

**Goal**: Aucune requete API ordinaire ne passe plus par le CLI officiel, meme si le flag est reactive ; les sondes internes conservent `run()`.

**Independent Test**: Reactiver `free.official_cli: true` en local -> batterie sans outils toujours propre (chemin direct) ; `cli_probe` interne toujours vert.

### Tests for User Story 1

- [x] T004 [US1] Test de non-regression ecrit **avant** le retrait :
  `tests/test_official_cli_api.py` asserte qu'aucun handler public n'appelle
  `_official_cli_free_attempt` (inspection des appelants ou handler chat avec
  flag actif) et que la reponse ne contient aucun artefact (banniere,
  commandes shell, prefixe PS). **Preuve** : rouge avant T005 (flag actif ->
  chemin CLI), vert apres. (FR-002, FR-003, INV-1/INV-2, SC-001)

### Implementation for User Story 1

- [x] T005 [US1] Retirer/garder les appels CLI des handlers API listes en
  T001 (`opencode.py:27876-27899` et sites jumeaux) ; conserver
  `free/official_cli.run()` pour les sondes internes directes
  (`free/ip_registry/adapters/cli_probe.py` inchange). **Preuve** : T004
  vert avec flag a `true` ; `python -m pytest tests -k "cli_probe" -q` vert.
  (FR-002, INV-1)

**Checkpoint**: US1 livrable seule -- requetes API servies par le chemin direct, sondes CLI intactes.

---

## Phase 4: User Story 2 - Notices par modele (Priority: P1)

**Goal**: Les en-tetes de depreciations n'apparaissent que pour le modele exact de la notice ; `/v1/models` propre.

**Independent Test**: Notice injectee pour X -> header present ssi X demande/resolu (stream inclus), absent sinon ; `/v1/models` sans champ notice cliente.

### Tests for User Story 2

- [x] T006 [US2] Tests ecrits **avant** le filtre dans
  `tests/test_live_models.py` (existe deja : middleware `:500-514`) :
  modele actif + notice pour un autre modele -> 0 en-tete ; modele exact ->
  en-tetes presents ; streaming inclus ; `/v1/models` -> pas de notice
  cliente. **Preuve** : rouges avant T007 (comportement actuel
  `opencode.py:5606`, `:27825`), verts apres. (FR-004, FR-005, INV-3, SC-002)

### Implementation for User Story 2

- [x] T007 [US2] Filtrer dans les handlers ou le body est deja parse :
  comparer modele demande **et** modele free resolu au `model` de la notice ;
  retirer l'emission non filtree du middleware
  (`opencode.py:5581-5630`) et le champ notice de `/v1/models`
  (`opencode.py:27823-27829`). Aucune relecture de body en ASGI.
  `notice_for()` (`config/live_models.py:935`) peut recevoir le modele en
  parametre si tous les appelants sont couverts. **Preuve** : T006 vert ;
  batterie -> 0 notice sur les modeles actifs (SC-002).
  (FR-004, FR-005, FR-006, INV-3)

**Checkpoint**: US2 livrable seule -- zero pollution croisÃ©e entre modeles.

---

## Phase 5: User Story 3 - Outils transmis (Priority: P1)

**Goal**: Les outils du client arrivent sur le fil free fusionnes a la grille officielle ; jamais de texte substitut ; refus explicite si non honorable.

**Independent Test**: Test unitaire `_strict_official_chat_body` avec `tools` client -> extras presents dans `wire["tools"]` ; batterie t1/t2/t3 -> `tool_calls` 3/2/1.

### Tests for User Story 3

- [x] T008 [US3] Tests ecrits **avant** le correctif dans
  `tests/test_free_wire_body.py` (ou fichier existant couvrant
  `_strict_official_chat_body`) : body avec `get_weather` client ->
  `wire["tools"]` contient la grille officielle **et** `get_weather`,
  `tool_choice` preserve, system client ou note d'outils presente ;
  reponse amont hors liste cliente -> 0 texte substitut
  ("the assistant tried to call ... was skipped"). Reverifier au passage
  les lignes citees en revue (`app/protocol/tool_aliases.py:379,445`).
  **Preuve** : rouges avant T009 (`opencode.py:8413`, `:8383-8387`), verts
  apres. (FR-007, FR-008, FR-009, INV-4/INV-5, SC-003)

### Implementation for User Story 3

- [x] T009 [US3] Fusionner dans `_strict_official_chat_body`
  (`opencode.py:8326-8436`) comme `_free_wire_body` (`:8460-8464`) : 10 noms
  officiels exacts en tete (ordre du gate), puis extras clients non
  officiels ; preserver system client ou note des outils disponibles ;
  preserver `tool_choice`. Garder `_free_filter_exposed_tools` en sortie.
  **Preuve** : T008 vert ; grille officielle seule inchangee quand le client
  ne declare rien. (FR-007, FR-008, INV-4)
- [x] T010 [US3] [P] Rendre le retour explicite : la ou un appel d'outil ne
  peut ni etre mappe ni etre honore, renvoyer une erreur de protocole
  explicite et journalisee au lieu du texte substitut
  (`app/protocol/tool_aliases.py` `dropped_tool_call_text` et ses appelants) ;
  aligner la capacite `tools` de `/v1/models` ; sous `strict_free: true`
  (`config.yaml:701`), chemin non honorable -> refus 501 avant l'appel amont,
  **aucun** repli payant. **Preuve** : T008 vert (0 texte substitut) ;
  batterie t1/t2/t3 -> `tool_calls` 3/2/1, `finish_reason=tool_calls`,
  arguments conformes (SC-003) ; cas non honorable -> 501 vu en test.
  (FR-009, FR-010, INV-5/INV-6)

**Checkpoint**: US3 livrable seule -- les clients agentiques recuperent leurs outils en free-first.

---

## Phase 6: User Story 4 - En-tetes et usage (Priority: P2)

**Goal**: Verrouiller par tests les en-tetes de tier et l'usage fidele sur les chemins directs restants (streaming inclus) -- symptomes de D1 devenus non-regression.

**Independent Test**: 100 reponses mixtes -> en-tetes 100 % quand applicables ; `usage` reel ou marque absent.

- [x] T011 [US4] [P] Tests de non-regression dans les fichiers de tests
  existants des handlers : reponse directe et `http.response.start` du
  streaming portent les en-tetes de tier quand applicables ;
  `usage` relaye de l'amont, ou marqueur d'absence explicite (jamais 0/0/0).
  **Preuve** : verts sur le chemin direct actuel ; toute regression future
  du chemin CLI ferait echouer T004. (FR-011, FR-012, INV-7/INV-8, SC-004)

---

## Phase 7: User Story 5 - Source catalogue (Priority: P3)

**Goal**: Trancher pourquoi `seaglass-alpha-free` genere une notice sur ce client et corriger la source.

**Independent Test**: Catalogue vivant + resume des notices -> aucun modele actif servi ne porte de notice ; cause tracee.

- [x] T012 [US5] [P] Trancher la source dans `config/live_models.py` et ses
  donnees : entree encore presente dans le live, mapping obsolete, ou
  fenetre de notice (ancien usage) ? Corriger la source (retrait
  d'entree / mapping) ou documenter la fenetre legitime bornÃ©e dans la spec.
  **Preuve** : `python -m pytest tests -k "live_models" -q` vert ; cause
  ecrite dans spec.md (US5) ou `docs/` ; 0 notice sur les modeles actifs
  (SC-005). (FR-013, INV-9)

---

## Phase 8: Polish and Cross-Cutting Concerns

**Purpose**: Critere global et gates -- la batterie complete fait foi.

- [x] T013 Batterie complete rejouee (bras free, chemin direct) :
  0 artefact CLI, 0 notice parasite, 3/3 outils, echec modele i5 seul
  tolere s'il se reproduit. Consigner JSON brut dans `docs/evidence/`
  (constitution contraintes techniques). **Preuve** : sortie `score.py`
  archivee ; SC-005. (US1+US2+US3+US4)
- [x] T014 Gates du lot : tests cibles verts, config_audit strict,
  platform_audit strict, ruff sur le perimetre touche. Mettre a jour
  spec/plan/changelog/config dans le meme lot. **Preuve** : toutes les
  commandes vertes ; changelog date. (SC-006, constitution XVII)

**Checkpoint**: Critere global atteint -- 0 artefact, 3/3 outils, 0 notice.

---

## Dependencies and Execution Order

### Phase Dependencies

- **Setup (Phase 1)**: No dependencies - can start immediately. T002 is
  blocking for SC-001 proof but not for the T003 config flip.
- **Foundational (Phase 2)**: Depends on Setup; T003 (config flip) is the
  immediate safety containment and blocks nothing else mechanically, but
  P0-1 code work (Phase 3) must land before P0-3 relies on direct-path
  behaviour.
- **User Stories (Phase 3+)**: All depend on Foundational completion of
  their own lot. US1 (Phase 3) -> US2 (Phase 4) -> US3 (Phase 5) sequential
  order recommended (same files `opencode.py` touched by T005/T007/T009/T010);
  US4/US5 (Phases 6-7) are verification-only and can run in parallel in
  different test files.
- **Polish (Final Phase)**: Depends on US1-US3 being complete; T013 battery
  is the global criterion.

### User Story Dependencies

- **User Story 1 (P1)**: Can start after Foundational (Phase 2) - No dependencies on other stories. MVP.
- **User Story 2 (P1)**: Can start after Foundational - independent files
  mostly (`config/live_models.py`, handlers), can overlap US1.
- **User Story 3 (P1)**: Can start after Foundational - needs US1 landed
  conceptually (direct path is the only path), but tests (T008) are
  independent.
- **User Story 4 (P2)**: Depends on US1 (symptom of D1) - verification only.
- **User Story 5 (P3)**: Independent - source investigation can run anytime.

### Within Each User Story

- Tests (Phase sections) MUST be written and FAIL before implementation
- Models before services (n/a -- no new models, see data-model.md)
- Core implementation before integration
- Story complete before moving to next priority

### Parallel Opportunities

- T002 [P] (external battery) + T001 (code mapping) -- different surfaces.
- T006 tests (notices) can be written while T005 lands, different files.
- T010 [P] with T009 once fusion exists (return path in `tool_aliases.py`).
- T011 [P] and T012 [P] -- different files (handler tests vs
  `config/live_models.py` data).
- US1 and US2 implementation overlap only if different `opencode.py`
  regions are edited in sequence; default = sequential.

---

## Parallel Example: User Story 1

```bash
# Launch independent verification together:
Task: "T003 flip config.yaml official_cli to false + battery baseline (T002)"
Task: "T001 map CLI callers in opencode.py handlers"
```

---

## Implementation Strategy

### MVP First (User Story 1 Only)

1. Complete Phase 1: Setup (baseline + caller map)
2. Complete Phase 2: Foundational (config flip -- incident contained, reversible)
3. Complete Phase 3: User Story 1 (code-level guarantee)
4. **STOP and VALIDATE**: battery without tools clean with flag on; `cli_probe` green
5. Deploy/demo if ready

### Incremental Delivery

1. Complete Setup + Foundational -> Foundation ready
2. Add User Story 1 -> Test independently -> Deploy/Demo (MVP!)
3. Add User Story 2 -> Test independently -> Deploy/Demo
4. Add User Story 3 -> Test independently -> Deploy/Demo
5. Add User Stories 4-5 + Polish -> global criterion SC-005
Each story adds value without breaking previous stories.

### Parallel Team Strategy

With multiple developers:

1. Team completes Setup + Foundational together
2. Once Foundational phase completes, all user stories can start in parallel (if staffed)
3. Stories complete and integrate independently -- except US1/US2/US3 touch
   `opencode.py`; serialize those edits per region.

---

## Notes

- `[P]` tasks = different files, no dependencies
- `[Story]` label maps task to specific user story for traceability
- Each user story should be independently completable and testable
- Verify tests fail before implementing (`[x]` only with executed proof)
- Commit after each task or logical group; stop at any checkpoint to
  validate story independently
- Avoid: vague tasks, same file conflicts, cross-story dependencies that break independence
- Aucune sonde quota sur IP en service ; validation par tests + batterie
  operateur existante uniquement (constitution IV/XVIII)
