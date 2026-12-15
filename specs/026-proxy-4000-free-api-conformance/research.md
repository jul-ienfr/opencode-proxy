# Research — Correction proxy 4000, jambe free conforme à l'API (2026-12-15)

Phase 0 de `/speckit.plan`. Chaque décision est adossée à une preuve lue dans
le code actuel du dépôt (vérifié le 2026-12-15) ou à la campagne opérateur
(`ds-version-test`, 29 tâches × 3 bras). Ce fichier corrige la cause de D3 du
plan d'origine : les outils client **partent** sur le fil ; c'est le prompt
officiel injecté qui les rend invisibles au modèle.

## R1 — D1 confirmé : le fast path CLI sert des requêtes API entières

**Décision** : FR-001/002 — `free.official_cli: false` immédiatement, puis
retrait des appels CLI des handlers API dans le code (pas seulement la config).

**Preuves lues** :

- `config.yaml:1064` → `free.official_cli: true` (lu le 2026-12-15).
- `opencode.py:27876` : le handler `chat_completions` teste
  `_oc_enabled()` **avant** tout routage et retourne la réponse CLI avant le
  marquage de tier (`opencode.py:27885-27899`) — c'est la cause directe de D4.
- `opencode.py:16799-16815` `_official_cli_fast_path_applies()` : s'applique à
  toute requête free **sans `tools`** (modèle `*-free`, cible résolue).
- `opencode.py:16818-16963` `_official_cli_free_attempt()` : extrait
  uniquement le **dernier message utilisateur** (`:16868-16873`), lance
  `free/official_cli.run()` et renvoie la transcription nettoyée des seules
  lignes `>` / `build ·` (`:16953-16961`) — les `$ python ...` et leurs erreurs
  passent dans la réponse cliente.
- `free/official_cli.py:103-108` : `run()` exécute le binaire officiel
  (`opencode run <prompt> --model …`) avec `cwd` = racine du dépôt. Le CLI
  officiel exécute ses propres outils shell sur l'hôte : D1 est un incident
  de sécurité, pas seulement de conformité API.
- `usage` CLI codé à zéro (`opencode.py:16918-16922`) — cause directe de D5.

**Alternative rejetée** : garder le fast path derrière un en-tête interne HTTP
(`x-opencode-internal-probe: 1`). Un en-tête se forge depuis n'importe quel
client local ; retirer l'appel des handlers est la seule garantie durable.
Le module `run()` reste pour les sondes internes directes (preuve d'identité
par IP), il sort seulement du chemin API.

## R2 — D3 corrigé : les outils client partent, le prompt officiel les masque

**Décision** : FR-007/008/009 — le correctif vise `_strict_official_chat_body`
(fusion des extras client + préservation system/`tool_choice`), pas le filtre
de sortie. Refus explicite si le chemin ne peut pas honorer les outils.

**Preuves lues** :

- t1/t2/t3 ne passent **pas** par le CLI : le fast path exige l'absence de
  `tools` (`opencode.py:16814`), et la passe `results3` de la campagne montre
  en-têtes de tier complets + usage réel sur les trois tâches outils — c'est
  le chemin HTTP direct.
- `opencode.py:8326-8436` `_strict_official_chat_body()` : pour un chat
  non-summary, il supprime les messages `system` du client
  (`:8383-8387`), injecte le system officiel, et remplace `tools` par
  `copy.deepcopy(payload.get("tools") or [])` (`:8413`) — ceux du payload
  officiel uniquement. Ensuite seulement, `_free_filter_exposed_tools`
  (`:8435`) filtre cette liste officielle : il ne peut pas ressusciter
  `get_weather`, qui n'y est plus.
- La fusion correcte existe déjà dans `_free_wire_body`
  (`opencode.py:8439+`, docstring `:8460-8464`) : « 10 officiels (copie, ordre
  exact) puis les outils du client dont le nom n'est pas officiel […] Le
  function calling des clients tiers survit. » Le chemin chat court-circuite
  cette fusion.
- Au retour, `tool_call_supported` rejette les noms hors liste cliente et
  `dropped_tool_call_text` produit le texte constaté
  (`app/protocol/tool_aliases.py:379,445`, d'après la revue du 2026-12-15).

**Conséquence** : le plan d'origine (« les outils du client ne sont ni transmis
ni honorés ») est faux dans sa cause. P0-3 doit fusionner dans
`_strict_official_chat_body` comme `_free_wire_body` le fait ailleurs, ajouter
la note d'outils disponibles, préserver `tool_choice`. Le fallback payant
(option 2 du plan d'origine) se heurte à `strict_free: true`
(`config.yaml:701`, lu le 2026-12-15) : défaut = erreur explicite 501.

## R3 — D2 confirmé : la notice est celle de l'IP, sans filtre modèle

**Décision** : FR-004/005/006 — filtrer dans les handlers où le body est déjà
parsé (modèle demandé + modèle free résolu) ; `/v1/models` ne porte plus de
notice cliente ; aucun middleware ASGI ne relit le corps.

**Preuves lues** :

- `opencode.py:5581-5630` `ModelDeprecationNoticeMiddleware` : ASGI pur, lit
  seulement `scope["client"]`, appelle `_cfg_live.notice_for(ip, "")`
  (`:5606`) et pose les en-têtes sur `http.response.start` — sans jamais
  regarder le modèle demandé.
- `config/live_models.py:935-948` `notice_for()` : renvoie la **dernière**
  notice de la clé cliente, sans paramètre modèle.
- `opencode.py:27823-27829` : le même `notice_for()` pollue le payload de
  `/v1/models` (champ `notice`), alors qu'il n'y a aucun modèle demandé.
- Amplification locale (revue du 2026-12-15) : toutes les requêtes viennent de
  `127.0.0.1`, la notice vit 7 jours, et elle est créée parce que cette IP a
  utilisé `seaglass-alpha-free` — un seul ancien usage pollue tous les clients
  locaux pendant une semaine. La source exacte (entrée live / mapping /
  fenêtre) est tranchée par FR-013/US5.

**Alternative rejetée** : passer le modèle à `notice_for()` via lecture du
body dans le middleware. Rejouer `receive` en ASGI casse le streaming ou
exige un buffer ; les handlers parsant déjà le body, le filtre y est gratuit
et sûr.

## R4 — D4/D5 sont des symptômes de D1, pas des chantiers

**Décision** : FR-011/012 en P1, vérifiés par tests de non-régression une fois
le CLI sorti du chemin API.

**Preuves** : le fast path CLI retourne la réponse avant tout marquage de tier
(`opencode.py:27885-27899`, en-têtes `X-Free-IP` seulement) et son `usage` est
codé 0/0/0 (`opencode.py:16918-16922`). Le chemin direct pose déjà les
en-têtes (constantes `opencode.py:5636-5642`, émission `:5650`) et propage
l'usage réel (confirmé par `results3`). Si le CLI sort du chemin API, il ne
reste qu'à verrouiller par test sur les chemins directs/streaming/Responses.

## R5 — Ordre : CLI (sécurité) → notices → outils → vérifications

**Décision** : P0-1 (config + retrait handlers) → P0-2 (notices) → P0-3
(outils dans `_strict_official_chat_body`) → P1 (en-têtes/usage/source,
tests).

**Preuves / raisonnement** : D1 exécute du shell non demandé sur l'hôte — il
passe avant tout. Le flip `official_cli: false` est immédiat et réversible ;
le chemin direct est déjà prouvé par `results3` (plus rapide et complet que
le CLI). Les notices sont rapides et indépendantes. Les outils touchent le
format le plus sensible du gate free (grille officielle exacte) : ils viennent
en dernier, avec la batterie t1/t2/t3 comme preuve. Le risque de hausse de 429
après retrait du CLI est mesuré (quickstart), jamais compensé par une
réouverture du chemin API.

## R6 — Méthode de campagne : la passe CLI est invalide pour juger le modèle

**Décision** : critères de sortie mesurés sur le chemin direct ; variante de
batterie explicite sans `tools` pour SC-001.

**Preuves** : la passe CLI ignore historique, température et paramètres (R1) :
elle ne peut rien prouver sur le modèle. Les conclusions solides viennent de
`results3` (chemin direct). Le harnais `run_arm.py` envoie toujours un outil
factice (d'après la revue du 2026-12-15) : sans variante sans outils, D1
n'est plus reproductible après correctif — d'où T002.

## Ce qui n'a pas été vérifié (limites assumées)

- **Cartographie complète des appelants CLI** : seul le handler chat
  (`opencode.py:27876`) est prouvé lu ; les autres handlers (messages,
  responses, second essai sur 429) sont couverts par T001 avant tout retrait.
- **Lignes exactes de `tool_aliases.py`** : citées d'après la revue du
  2026-12-15 (`:379`, `:445`), non relues dans cette passe — T007 les revérifie.
- **Harnais `run_arm.py:79`** : outil factice toujours envoyé, d'après la
  revue du 2026-12-15 — à revérifier en T002 avant d'écrire la variante.
- **Source `seaglass-alpha-free`** : entrée live, mapping ou fenêtre de
  notice — tranchée par US5/FR-013, pas supposée ici.
- **Identité 1017 vs 1214** : indiscernable sur cette batterie (saturée,
  un essai, conditions non identiques) — hors périmètre, jamais présenté
  comme preuve.
