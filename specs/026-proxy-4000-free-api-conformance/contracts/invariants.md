# Contracts — invariants testables

Phase 1 de `/speckit.plan`. Chaque invariant est testable sans appel free
réel supplémentaire sur des IP en service (constitution IV/XVIII) : tests
unitaires/intégration sur les constructeurs de corps et les handlers quand
c'est possible, batterie opérateur existante (`ds-version-test`) comme preuve
end-to-end bornée.

## INV-1 — Aucune requête API ordinaire ne passe par le CLI (FR-001/002/003, US1)

- Aucun handler public (`/v1/chat/completions`, `/v1/messages`,
  `/v1/responses`, équivalents Anthropic) n'appelle
  `_official_cli_free_attempt` / `free.official_cli.run` — vérifié par
  inspection des appelants (T001) et maintenu par un test de non-régression.
- `free.official_cli: false` par défaut ; même à `true`, les requêtes API
  suivent le chemin HTTP direct.
- `run()` reste appelable directement par les sondes internes.

## INV-2 — Réponse API sans artefact de transcription (FR-003, US1)

- 30 prompts sans `tools` → 0 ligne `^>`, 0 `$ `, 0 `PS `, 0 `build ·`,
  contenu non vide 30/30.
- L'historique et les paramètres de la requête sont ceux du client (pas de
  réduction au dernier message utilisateur).

## INV-3 — Notices filtrées par modèle exact (FR-004/005/006, US2)

- Notice pour le modèle X ⇒ en-têtes présents **uniquement** quand le modèle
  demandé (ou le free résolu) vaut X ; absents pour tout autre modèle actif,
  y compris en streaming.
- `/v1/models` ne contient pas de champ notice cliente par IP.
- Aucune relecture de body en middleware ASGI (pas de rejeu `receive`).

## INV-4 — Outils client transmis sur le fil (FR-007/008, US3)

- Body avec `tools` client ⇒ corps fil = grille officielle fusionnée aux
  extras clients (10 officiels en tête, ordre exact du gate), system client
  ou note d'outils présente, `tool_choice` préservé.
- Test unitaire sur `_strict_official_chat_body` : `get_weather` client présent
  dans `wire["tools"]` après construction.

## INV-5 — Jamais de texte substitut pour un appel d'outil (FR-009, US3)

- `tool_calls` amont hors liste cliente ⇒ mapping sur un outil client ou
  erreur explicite journalisée ; la chaîne
  « (the assistant tried to call … was skipped.) » ne peut plus apparaître
  dans une réponse servie.
- `finish_reason=tool_calls` et arguments conformes au schéma déclaré quand
  le client déclare des outils honorables.

## INV-6 — Capacité `tools` cohérente, `strict_free` tenu (FR-010, US3)

- `/v1/models` déclare `tools` ssi le chemin free les honore réellement.
- Sous `strict_free: true` : aucun repli payant silencieux ; chemin non
  honorable ⇒ refus 501 explicite avant l'appel amont.

## INV-7 — En-têtes de tier complets sur tous les chemins (FR-011, US4)

- Réponses directes et démarrage de flux : `x-opencode-proxy-tier`, `-model`,
  `-requested-model`, `-fallback` présents quand applicables.
- Aucune bufferisation ajoutée au streaming pour poser les en-têtes.

## INV-8 — Usage fidèle ou marqué absent (FR-012, US4)

- Amont avec `usage` ⇒ compteurs relayés tels quels.
- Amont sans `usage` ⇒ marqueur d'absence explicite ; jamais 0/0/0 silencieux.

## INV-9 — Catalogue sans notice parasite sur les actifs (FR-013, US5)

- Aucun modèle actif servi ne porte de notice.
- La source `seaglass-alpha-free` est tranchée (entrée/mapping/fenêtre) et
  tracée dans la spec ou `docs/`.
