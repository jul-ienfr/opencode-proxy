# Implementation Plan: Correction proxy 4000 — jambe free conforme à l'API (CLI, notices, outils)

**Branch**: `026-proxy-4000-free-api-conformance` | **Date**: 2026-12-15
**Spec**: [spec.md](./spec.md) | **Tasks**: [tasks.md](./tasks.md) |
**Research**: [research.md](./research.md) | **Data model**: [data-model.md](./data-model.md) |
**Contracts**: [contracts/invariants.md](./contracts/invariants.md)
**Plan source** : plan opérateur du 2026-12-15 (défauts D1–D5 de la campagne
`deepseek-v4.1-flash-free`), cause D3 corrigée par la revue du 2026-12-15
(voir [research.md](./research.md) R2).

## Summary

La campagne du 2026-12-15 (29 tâches × 3 bras) prouve que le modèle free est
sain — 26/29, échecs **uniquement** sur les outils — mais que le proxy sert des
réponses non conformes à l'API par trois chemins distincts : le **CLI
officiel** sert les requêtes sans outils en exécutant ses propres outils
shell sur l'hôte (D1, incident de sécurité) ; les **notices de dépréciation**
sont celles de l'IP, sans filtre sur le modèle demandé (D2, 28/28 réponses
polluées) ; et `_strict_official_chat_body` remplace les outils du client par
ceux du payload officiel, rendant les vrais outils invisibles au modèle (D3).
D4/D5 (en-têtes de tier absents, usage nul) sont des symptômes de D1.

Le plan attaque dans l'ordre de gravité :

```mermaid
flowchart LR
  P01["P0-1 CLI hors API<br/>config + retrait handlers"] --> P02["P0-2 Notices par modele<br/>filtre dans les handlers"]
  P02 --> P03["P0-3 Outils transmis<br/>fusion dans _strict_official_chat_body"]
  P03 --> P1["P1 En-tetes / usage / catalogue<br/>tests de non-regression"]
```

Chaque lot se termine par sa preuve (quickstart) ; aucun correctif ne « masque »
le symptôme : D1 sort du code des handlers (pas seulement la config), D3 vise
le constructeur de corps fautif, D2 filtre à la source de l'émission.

## Technical Context

**Language/Version** : Python 3.12+ (proxy)
**Primary Dependencies** : FastAPI (handlers + middlewares ASGI), curl_cffi
(empreinte TLS du chemin direct), binaire officiel OpenCode du dépôt
(`_research/oc-1.19.3/bin/opencode.exe`) — sondes internes uniquement après
cette feature
**Storage** : aucun changement de schéma ; état des notices en mémoire
(`config/live_models.py`), `config.yaml` (`free.official_cli`,
`strict_free`)
**Testing** : pytest (tests ciblés par lot), batterie opérateur
`C:\Users\julie\OpenBot\Shared\ds-version-test\` (29 tâches × 3 bras,
`results1/2/3`), `config_audit.py --strict`, `platform_audit.py`, ruff sur le
périmètre touché
**Target Platform** : Windows 11 (poste opérateur, prod locale), Linux (CI) —
constitution XV : matrice des deux côtés
**Project Type** : service web unique (proxy port 4000) + jambe free par
stations VPN
**Performance Goals** : aucun ajout de latence sur le chemin de requête —
le filtrage des notices se fait sur le body déjà parsé (pas de relecture
ASGI), aucun buffer ajouté au streaming ; boot inchangé
**Constraints** : free uniquement, `strict_free: true` tenu (X, pas de repli
payant silencieux) ; grille officielle du gate free préservée (exactitude des
10 outils officiels, ordre) ; seuils dans `config.yaml` ; preuves bornées,
aucune sonde quota sur IP en service (IV/XVIII)
**Scale/Scope** : 3 constructeurs/handler touchés (`opencode.py`,
`config/live_models.py`), 1 flag config, batterie de 29 tâches comme preuve
end-to-end

## Constitution Check

*GATE : doit passer avant la Phase 0 et être revérifié après chaque phase.
Principe XVII : les cinq propriétés sont des gates mesurables, pas des
intentions.*

| Principe | Gate | Statut actuel (2026-12-15) | Cible après ce plan |
|---|---|---|---|
| I — disponibilité mesurée | `usable` = preuve 200 ; métriques sourcées | ⚠️ réponses CLI non mesurables (usage 0) | PASS (FR-011/012, chemin direct seul) |
| IV/XVIII — reset barrière, format-429 | `reset_at` fournisseur ; preuves bornées | ✅ tenu | PASS (inchangé : aucune sonde ad hoc) |
| VII — aucune preuve, aucun succès | le contenu servi est mesuré, pas une transcription | ❌ le CLI sert une transcription loguée comme réponse | PASS (FR-001/003) |
| X — dégradation explicite, reste free | jamais de repli payant silencieux | ⚠️ fallback payant envisagé en plan d'origine | PASS (501 explicite ; `strict_free` tenu, FR-010) |
| XII — option GUI/config à effet réel | chaque flag a consommateur + effet observable | ❌ `official_cli` a un effet dangereux via les handlers | PASS (flag sans effet sur l'API ; effet réel limité aux sondes, FR-002) |
| XIV/XVII — modularité, gates | pas de nouveau monolithe ; gates vertes par lot | ✅ tenu (correctifs ciblés) | PASS (quickstart, SC-006) |
| XV — multiplateforme | tests Windows + Linux | ❌ risque de `skipif(win32)` paresseux | PASS (aucun skip sans contrepartie) |
| XVI — exécution silencieuse | `run_hidden` partout | ✅ CLI déjà via `run_hidden` | PASS (inchangé) |
| XVII — qualité mesurable | chaque FR a test ou preuve live | ❌ D1–D5 sans test (découverts par campagne) | PASS (INV-1..INV-9, SC-001..SC-006) |

**Écarts assumés et tracés** : aucun écart de principe n'est introduit. Le seul
comportement observable qui change par design est la disparition des en-têtes
de notice parasites (FR-004) et du chemin CLI API (FR-001) — couverts par
tests de non-régression, pas par une simple suppression.

## Project Structure

### Documentation (this feature)

```text
specs/026-proxy-4000-free-api-conformance/
├── spec.md                  # exigences FR-001..FR-013, scénarios US1..US5
├── plan.md                  # ce fichier
├── research.md              # Phase 0 : décisions R1..R6 (cause D3 corrigée)
├── data-model.md            # Phase 1 : entités, aucun schéma nouveau
├── quickstart.md            # Phase 1 : commandes de preuve par lot
├── contracts/
│   └── invariants.md        # INV-1..INV-9 testables
├── checklists/
│   └── requirements.md      # qualité des exigences (speckit.checklist)
└── tasks.md                 # Phase 2 : T001.. par lot P0-1..P1
```

### Source Code (repository root)

```text
config.yaml:1064             # free.official_cli: true -> false (FR-001, T003)
config.yaml:701              # strict_free: true — tenu, inchangé (FR-010)
opencode.py:27876-27899      # fast path CLI dans chat_completions — retire (FR-002, T004)
opencode.py:16799-16963      # _official_cli_fast_path_applies / _attempt — hors handlers API
opencode.py:8326-8436        # _strict_official_chat_body — fusion outils + system (FR-007/008, T007)
opencode.py:8439+            # _free_wire_body — reference de fusion (10 officiels + extras)
opencode.py:5581-5630        # ModelDeprecationNoticeMiddleware — retire l'emission non filtree (FR-004/006, T005)
opencode.py:27823-27829      # notice dans /v1/models — retiree (FR-005, T005)
config/live_models.py:935    # notice_for() — filtre par modele ou emission dans les handlers (T005/T006)
app/protocol/tool_aliases.py # dropped_tool_call_text — jamais de texte substitut (FR-009, T008)
free/official_cli.py         # run() conserve pour les sondes internes directes (FR-002)
tests/                       # non-regression : CLI hors API, notices, outils, headers/usage
```

**Structure Decision** : correctifs ciblés dans les fichiers existants, aucun
nouveau module. Le CLI officiel reste un outil de sonde interne
(`free/official_cli.run()` appelé en code) ; les handlers API ne l'appellent
plus. Le filtrage des notices vit dans les handlers (body déjà parsé), pas
dans le middleware ASGI. La fusion d'outils réplique le régime prouvé de
`_free_wire_body` dans `_strict_official_chat_body`.

## Complexity Tracking

| Violation / écart | Pourquoi il est nécessaire | Alternative plus simple rejetée parce que |
|---|---|---|
| Retirer les appels CLI des handlers au lieu du seul flip config | Un flag réactivable rouvre un chemin qui exécute du shell sur l'hôte pour des requêtes API ordinaires (R1) | `official_cli: false` seul : réversible par inadvertance, aucune garantie pour les appelants API |
| Garder `free/official_cli.run()` (sondes) plutôt que supprimer le module | La preuve d'identité par IP (format réellement client) dépend de ce chemin en appel direct | Suppression totale : casserait `cli_probe` et la preuve de format, hors sujet de D1 |
| Refus 501 explicite pour les outils non honorables | `strict_free: true` interdit le repli payant silencieux (X) ; un texte substitut est pire qu'une erreur | Fallback payant borné : coût + violation de `strict_free` sans décision opérateur tracée |
| Filtrer les notices dans les handlers plutôt que dans le middleware ASGI | Le body n'existe pas dans un middleware sans rejeu `receive` (risque streaming) | Lecture du body en ASGI : bufferisation, latence, fragilité sur les flux |

## Ordre d'exécution

```mermaid
flowchart TD
  P01["P0-1 — CLI hors API<br/>FR-001..FR-003"] --> P02["P0-2 — Notices par modele<br/>FR-004..FR-006"]
  P02 --> P03["P0-3 — Outils<br/>FR-007..FR-010"]
  P03 --> P1["P1 — Headers, usage, catalogue<br/>FR-011..FR-013"]
```

- **P0-1** ferme FR-001→FR-003 (US1) : flip config immédiat, cartographie des
  appelants, retrait des handlers, batterie sans outils 30/30. C'est un
  incident de sécurité : il passe avant tout le reste.
- **P0-2** ferme FR-004→FR-006 (US2) : filtre par modèle exact dans les
  handlers, `/v1/models` propre.
- **P0-3** ferme FR-007→FR-010 (US3) : fusion des outils dans
  `_strict_official_chat_body`, plus jamais de texte substitut, 501 explicite
  si non honorable.
- **P1** ferme FR-011→FR-013 (US4/US5) : en-têtes/usage verrouillés par tests,
  source `seaglass-alpha-free` tranchée. Ce sont des vérifications, pas des
  chantiers (symptômes de D1).

Chaque lot se termine par les commandes de `quickstart.md`. Critère global :
batterie rejouée à 0 artefact, 3/3 outils, 0 notice parasite (SC-005).

## Risques et rollback

- **Hausse de 429 après P0-1** : le CLI contournait les 429 d'identité. Le
  chemin direct est déjà prouvé par la passe `results3` (plus rapide et
  complet) ; la rotation d'IP et le ledger absorbent. Le taux est mesuré
  avant/après dans `docs/evidence/` ; jamais de réouverture du chemin API.
- **Rollback P0-1** : `official_cli: false` est le défaut sûr ; le retrait
  code des handlers se revert par commit (le module CLI et ses sondes ne
  bougent pas).
- **Rollback P0-3** : la fusion d'outils est additive (extras clients après
  la grille) ; revert = retour au comportement actuel, sans perte d'état.
- **Coût d'un éventuel fallback payant** : écarté par défaut (501 explicite) ;
  toute exception exigerait budget + journalisation + décision opérateur
  tracée dans la spec.
