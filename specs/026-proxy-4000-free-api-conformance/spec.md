# Feature Specification: Correction proxy 4000 — jambe free conforme à l'API (CLI, notices, outils)

**Feature Branch**: `026-proxy-4000-free-api-conformance`

**Created**: 2026-12-15

**Status**: Draft

**Input**: Plan opérateur du 2026-12-15 (« Plan de correction — proxy 4000,
jambe free », défauts D1–D5 issus de la campagne `deepseek-v4.1-flash-free` :
29 tâches × 3 bras) et revue du 2026-12-15 qui corrige la cause de D3
(`_strict_official_chat_body`, voir [research.md](./research.md) R2).

**Constitution** : `.specify/memory/constitution.md` v1.3.2 (principes I–XVIII).
Cette spec ne déroge à aucun principe ; elle les applique.

**Preuve de départ (campagne du 2026-12-15)** :

| Bras | Score | Échecs |
|---|---|---|
| `deepseek-v4.1-flash-1214` (OpenRouter) | 28/29 | i5 |
| `deepseek-v4.1-flash-1017` (OpenRouter) | 28/29 | i5 (même échec) |
| `deepseek-v4.1-flash-free` (port 4000) | 26/29 | t1, t2, t3 (outils uniquement) |

La campagne a révélé cinq défauts du proxy (D1 CLI servi à des requêtes API,
D2 notices de dépréciation erronées, D3 outils inopérants, D4 en-têtes de tier
absents sur le chemin CLI, D5 usage nul sur le chemin CLI). D4 et D5 sont des
symptômes de D1 : une fois le CLI hors du chemin API, ils deviennent des tests
de non-régression, pas des chantiers.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Une requête API normale n'est jamais servie par le CLI officiel (Priority: P1)

Un client qui appelle `/v1/chat/completions` (ou les autres handlers
d'API) sur un modèle free reçoit une réponse produite par le chemin HTTP
direct du proxy : historique complet, paramètres de génération et capacités
déclarées respectés, aucun artefact de terminal. Le binaire officiel
`opencode run` ne sert plus qu'aux sondes internes qui l'appellent
directement en code.

**Why this priority**: D1 est un incident de sécurité, pas seulement de
conformité. Le CLI officiel exécute ses propres outils shell sur la machine
hôte, avec le dépôt pour répertoire de travail
(`free/official_cli.py:103-108`). La première passe de la campagne montre des
commandes `$ python ...` réellement tentées et leurs erreurs dans les
réponses. Servir des requêtes API ordinaires par ce chemin exécute du code
non demandé sur l'hôte.

**Independent Test**: 30 prompts sans `tools` envoyés à
`/v1/chat/completions` sur un modèle free actif → aucune ligne `^>`, aucun
`$ `, aucun `PS `, aucune bannière `build ·`, contenu non vide 30/30 ;
inspection : aucun handler API n'appelle `_official_cli_free_attempt`.

**Acceptance Scenarios**:

1. **Given** une requête cliente ordinaire (modèle `*-free`, sans en-tête
   interne de sonde), **When** elle est postée sur l'API, **Then** elle est
   servie par le chemin HTTP direct, avec historique et paramètres intacts,
   et la réponse ne contient aucun artefact de transcription CLI.
2. **Given** `free.official_cli` réactivé dans `config.yaml`, **When** une
   requête API ordinaire arrive, **Then** elle suit quand même le chemin
   HTTP direct (la protection est dans le code des handlers, pas seulement
   dans la config).
3. **Given** une sonde interne qui appelle `free.official_cli.run()`
   directement en code, **When** elle s'exécute, **Then** elle fonctionne
   toujours (le module CLI n'est pas supprimé, il sort du chemin API).

---

### User Story 2 - Les notices de dépréciation ne concernent que le modèle demandé (Priority: P1)

Un client qui demande un modèle actif ne reçoit jamais d'en-tête
`x-opencode-model-deprecated` / `x-opencode-notice` pour un autre modèle.
La notice n'apparaît que lorsque le modèle demandé (ou le modèle free résolu)
est exactement le modèle déprécié de la notice.

**Why this priority**: 28/28 réponses free de la campagne portaient la notice
`seaglass-alpha-free` alors que le modèle demandé était
`deepseek-v4.1-flash-free`. Le middleware renvoie la dernière notice de l'IP
sans filtrer sur le modèle (`opencode.py:5581-5630` →
`config/live_models.py:935-948`). Le client croit utiliser un modèle déprécié ;
logs et dashboards sont pollués en permanence.

**Independent Test**: requête sur un modèle actif → aucun en-tête de notice ;
notice injectée pour un modèle X → en-tête présent uniquement quand X est le
modèle demandé/résolu ; réponse `/v1/models` → aucune notice cliente par IP.

**Acceptance Scenarios**:

1. **Given** une notice active pour `seaglass-alpha-free`, **When** un client
   demande `deepseek-v4.1-flash-free`, **Then** la réponse ne porte ni
   `x-opencode-model-deprecated`, ni `x-opencode-notice`, ni `warning` associé.
2. **Given** une notice active pour le modèle demandé, **When** la réponse est
   servie (y compris en streaming), **Then** les en-têtes de notice sont
   présents et exacts.
3. **Given** une liste `/v1/models` (aucun modèle demandé), **When** la réponse
   est construite, **Then** elle ne contient pas de notice cliente par IP
   (la synthèse opérateur reste disponible sur l'endpoint dashboard dédié).

---

### User Story 3 - Les outils du client sont transmis ou refusés explicitement, jamais remplacés par du texte (Priority: P1)

Un client agentique qui déclare des outils (`get_weather`, `shell`, …) sur la
jambe free voit ces outils réellement transmis au modèle amont, et les appels
reçus en retour portent les noms déclarés par le client. Si le chemin free ne
peut pas honorer les outils, la requête est refusée explicitement — jamais
convertie en texte « l'assistant a essayé d'appeler… ».

**Why this priority**: t1/t2/t3 de la campagne → 0 `tool_calls`, contenu
« (the assistant tried to call 'shell', which this client does not provide;
the call was skipped.) ». Cause vérifiée en revue du 2026-12-15 : les tâches
outils ne passent **pas** par le CLI (le fast path exige l'absence de `tools`,
`opencode.py:16814`) ; elles passent par le chemin HTTP direct, où
`_strict_official_chat_body` remplace `tools` par ceux du payload officiel
(`opencode.py:8413`) et supprime le system client (`opencode.py:8383-8387`).
Le modèle voit donc le toolset natif du harnais (`shell`, `webfetch`), pas les
outils du client. Les clients agentiques (opencode, Claude Code…) perdent
leurs outils dès que la requête part en free-first — c'est-à-dire presque
toujours.

**Independent Test**: t1/t2/t3 (ou équivalents) → `tool_calls` émis avec les
noms du client (3/2/1 appels attendus), `finish_reason=tool_calls`, arguments
conformes au schéma déclaré ; 0 occurrence du texte substitut ; cas non
honorable → erreur explicite (400/501), jamais de texte avalé.

**Acceptance Scenarios**:

1. **Given** un body avec `tools` client non officiels, **When** le corps fil
   free est construit, **Then** il contient la grille officielle fusionnée
   aux outils extras du client (même fusion que `_free_wire_body`,
   `opencode.py:8460-8464`), le system client ou une note des outils
   disponibles est présent, et `tool_choice` est préservé.
2. **Given** un appel amont portant un nom hors liste cliente (ex. `shell`
   natif du harnais), **When** la réponse est convertie, **Then** elle ne
   produit pas le texte « (the assistant tried to call …) » : soit l'appel
   est mappé sur un outil client, soit une erreur explicite est renvoyée et
   journalisée.
3. **Given** `strict_free: true` (`config.yaml:701`) et un chemin free qui ne
   peut pas honorer les outils, **When** la requête arrive, **Then** refus
   501 explicite par défaut — aucun repli payant silencieux (toute exception
   payante bornée exige une décision opérateur tracée, voir Assumptions).

---

### User Story 4 - En-têtes de tier et usage cohérents sur tous les chemins (Priority: P2)

Toute réponse servie porte les en-têtes de traçabilité du proxy
(`x-opencode-proxy-tier`, `-model`, `-requested-model`, `-fallback`, quand
applicables) et un `usage` fidèle à l'amont — ou explicitement marqué absent,
jamais fabriqué à zéro en silence.

**Why this priority**: seules 3/28 réponses free portaient
`x-opencode-proxy-tier` (chemin direct uniquement) et le chemin CLI codait
`usage` à zéro (`opencode.py:16918-16922`). Après le retrait du CLI du chemin
API (US1), ce sont des symptômes de D1 : le chantier devient un test de
non-régression qui verrouille le comportement sur tous les chemins restants
(direct, streaming, Responses).

**Independent Test**: 100 réponses mixtes (stream/non-stream, avec/sans
outils) → 100 % des en-têtes présents quand applicables ; `usage` égal à
celui de l'amont quand il est fourni, `null` explicite sinon.

**Acceptance Scenarios**:

1. **Given** une requête free servie en streaming, **When** `http.response.start`
   part, **Then** les en-têtes de tier sont présents sans bufferisation du corps.
2. **Given** un amont qui fournit `usage`, **When** la réponse est renvoyée,
   **Then** les compteurs sont ceux de l'amont ; **Given** un amont qui ne le
   fournit pas, **Then** `usage` est marqué absent explicitement (pas 0/0/0).

---

### User Story 5 - Catalogue cohérent : zéro notice parasite sur les modèles actifs (Priority: P3)

La source de la notice `seaglass-alpha-free` vue par des clients actifs est
tranchée : entrée retirée du catalogue vivant, mapping obsolète corrigé, ou
notice expirée avec cause documentée. Aucun modèle actif ne génère de notice.

**Why this priority**: filtrer les notices par modèle (US2) masque le symptôme ;
la source (entrée live, mapping, ou ancien usage dans la fenêtre de notice)
doit être comprise pour que le catalogue reste propre durablement.

**Independent Test**: `/v1/models` et le résumé des notices → aucun modèle
actif servi ne porte de notice ; la cause `seaglass-alpha-free` est tracée
(entrée/mapping/expiration) dans la spec ou `docs/`.

**Acceptance Scenarios**:

1. **Given** un modèle actif et servi, **When** sa notice est consultée,
   **Then** aucune notice n'est associée.
2. **Given** `seaglass-alpha-free` absent ou inactif du live, **When** un
   client l'a utilisé récemment, **Then** le comportement est celui décidé et
   documenté (notice légitime bornée dans le temps, ou purge de la source).

   *Tranché le 2026-12-15 (T012)* : `seaglass-alpha-free` est un modèle
   retiré de l'amont, utilisé une seule fois le 2026-11-28 par `127.0.0.1`
   (`logs/requests.db`). La notice était recréée à chaque démarrage car
   `announced` n'était jamais persisté (`config/settings.py`) et le premier
   relevé notifiait les modèles déjà absents. Correctif : `announced`
   restauré au chargement, premier relevé complet = baseline sans
   notification. Preuve : `test_first_sync_absent_model_does_not_notify_again`.

---

### Edge Cases

- **Hausse de 429 après retrait du CLI** : le CLI officiel était un
  contournement des 429 d'identité. Le retrait peut augmenter les 429 ; la
  rotation d'IP et le ledger existants absorbent. Le taux est mesuré avant/
  après (quickstart) — jamais de réactivation du CLI API comme rustine.
- **Streaming + notices** : le middleware ASGI ne peut pas lire le body sans
  rejouer `receive`. Le filtrage se fait dans les handlers où le body est déjà
  parsé ; le streaming ne doit subir ni bufferisation ni délai ajouté.
- **IP cliente partagée (`127.0.0.1`)** : toutes les requêtes locales partagent
  la même clé de notice. Le filtrage par modèle demandé lève la pollution
  croisée entre modèles ; l'isolation par client reste hors périmètre.
- **Requêtes Responses (`input` au lieu de `messages`)** : elles ne doivent
  jamais partir par le CLI non plus (le CLI ne transporte que du texte
  `messages`) ; la cartographie des appelants (tasks T001) couvre tous les
  handlers, pas seulement chat.
- **Outil natif émis quand même par l'amont** : si le modèle appelle un nom
  hors liste cliente malgré la fusion, le retour reste explicite (FR-009) —
  le texte substitut actuel est interdit dans tous les cas.
- **Sondes internes CLI** : `free/ip_registry/adapters/cli_probe.py` et
  `free/official_cli.run()` restent légitimes hors handlers API ; leur
  suppression casserait la preuve d'identité par IP (US1-3).

## Requirements *(mandatory)*

### Functional Requirements

#### P0 — CLI hors chemin API (D1)

- **FR-001**: Le système NE DOIT PAS servir une requête API ordinaire (tout
  handler public `/v1/*`, `/anthropic/*`) via le binaire officiel
  `opencode run`. Défaut de démarrage : `free.official_cli: false`
  (`config.yaml:1064`).
- **FR-002**: Le système DOIT retirer ou garder les appels CLI des handlers
  API dans le code, de sorte qu'une réactivation de `free.official_cli`
  seule ne rouvre pas le chemin CLI aux requêtes API. `free.official_cli.run()`
  DOIT rester disponible pour les sondes internes qui l'appellent directement.
- **FR-003**: Le chemin HTTP direct DOIT respecter l'historique complet, les
  paramètres de génération et `stream` de la requête cliente (aucune
  extraction du seul dernier message utilisateur pour une requête API).

#### P0 — Notices filtrées par modèle (D2)

- **FR-004**: Le système DOIT n'émettre `x-opencode-model-deprecated` /
  `x-opencode-notice` / `warning` que si le modèle demandé — ou le modèle
  free résolu — est exactement le modèle de la notice.
- **FR-005**: Le système NE DOIT PAS attacher de notice cliente par IP à la
  réponse de liste `/v1/models` (aucun modèle demandé) ; la synthèse opérateur
  reste exposée par l'endpoint dashboard existant.
- **FR-006**: Le filtrage des notices NE DOIT PAS exiger la relecture du corps
  dans un middleware ASGI (pas de rejeu `receive`, pas de bufferisation) ; il
  s'applique là où le body est déjà parsé.

#### P0 — Outils transmis ou refus explicite (D3)

- **FR-007**: Quand `body.tools` est non vide, le système DOIT transmettre les
  outils du client sur le fil free (grille officielle fusionnée aux extras
  clients, comme `_free_wire_body`) — ou refuser la requête avant l'appel
  amont. Il NE DOIT PAS remplacer silencieusement `tools` par ceux du payload
  officiel seuls.
- **FR-008**: Le corps fil free construit en mode strict DOIT préserver le
  system client (ou une note équivalente des outils disponibles) et la
  sémantique de `tool_choice`.
- **FR-009**: Le système NE DOIT JAMAIS convertir un appel d'outil non
  supporté ou hors liste cliente en texte assistant substitut
  (« the assistant tried to call … was skipped ») ; il DOIT mapper l'appel
  ou renvoyer une erreur de protocole explicite et journalisée.
- **FR-010**: La capacité `tools` déclarée dans `/v1/models` DOIT être
  cohérente avec le comportement réel ; sous `strict_free: true`, aucun repli
  payant silencieux pour les requêtes à outils (exception bornée uniquement
  sur décision opérateur tracée).

#### P1 — En-têtes et usage (D4/D5, conséquences de D1)

- **FR-011**: Le système DOIT poser `x-opencode-proxy-tier`, `-model`,
  `-requested-model` et `-fallback` (quand applicables) sur toute réponse
  servie, y compris le démarrage de flux streaming.
- **FR-012**: Le système DOIT propager l'`usage` réel de l'amont ; quand
  l'amont ne le fournit pas, il DOIT le marquer explicitement absent
  (`usage: null` ou équivalent documenté), jamais des zéros fabriqués.

#### P1 — Source catalogue (D2, racine)

- **FR-013**: Le système DOIT identifier et corriger la source de la notice
  `seaglass-alpha-free` sur les clients actifs (entrée du live, mapping
  obsolète ou fenêtre de notice), avec la cause tracée dans la spec ou `docs/`.

### Key Entities *(include if feature involves data)*

- **Requête API cliente** : body entrant (`model`, `messages` ou `input`,
  `tools`, `tool_choice`, `stream`, paramètres). Jamais réduite au dernier
  message utilisateur sur le chemin API (FR-003).
- **Corps fil free** : body envoyé à l'amont free — modèle, messages
  (system officiel masqué + messages client non-system), tools (grille
  officielle + extras client), stream forcé selon le régime du gate.
- **Notice de dépréciation** : `{model, message, expires_at}` indexée par clé
  cliente (IP/compte) dans `config/live_models.py`. Ne doit produire un
  en-tête que pour son propre modèle (FR-004).
- **Réponse servie** : en-têtes de tier, `usage`, `finish_reason`,
  `tool_calls` — la surface observable qui fait foi pour US3/US4.
- **Entrée de catalogue vivant** : modèle servi ou retiré, état de notice
  associé (US5).

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: 30/30 prompts sans `tools` → 0 artefact (`^>`, `$ `, `PS `,
  `build ·`), contenu non vide 30/30 (US1).
- **SC-002**: 0 en-tête de notice sur les modèles actifs (batterie + tests) ;
  en-tête présent uniquement sur le modèle déprécié testé (US2).
- **SC-003**: 3/3 tâches outils → `tool_calls` avec noms clients,
  `finish_reason=tool_calls`, 0 texte substitut (US3).
- **SC-004**: 100 % des réponses de la batterie portent les en-têtes de tier
  applicables ; `usage` non nul quand l'amont le fournit, marqué absent sinon
  (US4).
- **SC-005**: batterie complète rejouée → 29/29 hors échec modèle connu i5
  éventuel, 0 artefact CLI, 0 notice parasite (critère global du plan).
- **SC-006**: gates vertes sur les fichiers touchés — tests ciblés verts,
  `config_audit --strict` 0/0, `platform_audit` OK (aucun appel CLI depuis un
  handler API), `ruff check` sur le périmètre touché.

## Assumptions

- **Décision par défaut outils** : si un chemin free ne peut pas honorer les
  outils, refus 501 explicite (pas de fallback payant). `strict_free: true`
  (`config.yaml:701`) reste la règle ; toute exception payante bornée et
  journalisée exige une décision opérateur tracée avant implémentation.
- **CLI conservé pour les sondes** : `free/official_cli.py` et ses appelants
  internes directs (ex. `free/ip_registry/adapters/cli_probe.py`) restent en
  place ; seul le routage depuis les handlers API est retiré.
- **Pas de nouvelle dépendance externe** ; les seuils et flags restent dans
  `config.yaml` (constitution, contraintes techniques).
- **Batterie rejouable** : la campagne vit dans
  `C:\Users\julie\OpenBot\Shared\ds-version-test\` ; le harnais actuel envoie
  toujours un outil factice (`run_arm.py:79` d'après la revue du 2026-12-15,
  à revérifier en T002) — une variante explicite sans `tools` est requise
  pour SC-001.
- **Identité 1017/1214 hors périmètre** : la batterie est saturée (28/29 des
  deux côtés, plafond), un seul essai à température 0, conditions non
  identiques (reasoning coupé côté OpenRouter, présent côté free dans la
  passe directe). L'indice catalogue (entrée du 17/10/2026 sans suffixe)
  reste le meilleur élément en faveur de 1017 — pas une preuve, et rien dans
  cette feature ne doit le présenter comme tel.
- **Validation bornée** : preuves par tests et par la batterie opérateur
  existante ; aucune sonde quota ad hoc sur des IP en service
  (constitution IV/XVIII).

## Hors périmètre explicite

- Jambe payante et routage général (inchangés), second compte, repli payant
  silencieux (principe X).
- Suppression du module CLI officiel ou du binaire du dépôt (sondes internes).
- Tranche de l'identité `deepseek-v4.1-flash-1017` vs `-1214` (voir Assumptions).
- Isolation des notices par client au-delà du filtrage par modèle (clé IP
  locale partagée — voir Edge Cases).
