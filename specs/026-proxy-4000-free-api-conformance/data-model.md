# Data Model — Correction proxy 4000, jambe free conforme à l'API

Phase 1 de `/speckit.plan`. **Aucune nouvelle base, aucun schéma modifié** :
cette feature ne change que le routage des requêtes et la construction des
corps/en-têtes. Les entités ci-dessous sont celles que le plan devient garant
de respecter. Constitution III : `registry.db` reste l'autorité ; aucun état
nouveau n'est introduit.

## Entités

### Requête API cliente

Body entrant sur les handlers publics (`/v1/chat/completions`,
`/v1/messages`, `/v1/responses`, équivalents Anthropic).

| Attribut | Règle |
|---|---|
| `model` | modèle demandé par le client ; `*-free` déclenche la jambe free |
| `messages` / `input` | historique complet ; jamais réduit au dernier message utilisateur (FR-003) |
| `tools` | outils déclarés par le client ; transmis ou refus explicite (FR-007) |
| `tool_choice` | sémantique préservée sur le fil free (FR-008) |
| `stream` + paramètres | génération demandée par le client, respectée par le chemin direct (FR-003) |

### Corps fil free

Body envoyé à l'amont free, construit par `_strict_official_chat_body`
(chat) ou `_free_wire_body` (autres régimes).

| Attribut | Règle |
|---|---|
| `model` | modèle free résolu |
| `messages` | system officiel masqué par IP + messages client non-system ; system client préservé ou note d'outils équivalente (FR-008) |
| `tools` | grille officielle (copie exacte, ordre du gate) **fusionnée** aux outils extras du client (`_free_wire_body:8460-8464`) ; jamais la grille officielle seule quand le client déclare des outils (FR-007) |
| `stream` | `true` forcé selon le régime du gate, avec reconstitution côté proxy (inchangé) |
| `max_completion_tokens` | plafond officiel borné par la demande client (inchangé) |
| `reasoning_effort` | résolu pour le modèle réellement envoyé (inchangé) |

### Notice de dépréciation

Objet `{model, message, expires_at}` stocké par clé cliente dans
`config/live_models.py` (création : usage d'un modèle retiré ; durée de vie
7 jours d'après la revue du 2026-12-15).

| Attribut | Règle |
|---|---|
| `model` | modèle déprécié de la notice ; seul ce modèle exact déclenche les en-têtes (FR-004) |
| clé cliente | IP/compte ; en local, `127.0.0.1` partagée entre clients — le filtre modèle lève la pollution croisée entre modèles |
| exposition | en-têtes sur la réponse du handler (body déjà parsé) ; **jamais** dans `/v1/models` (FR-005/006) |

### Réponse servie

Surface observable prouvée par la batterie et les tests.

| Attribut | Règle |
|---|---|
| en-têtes tier | `x-opencode-proxy-tier`, `-model`, `-requested-model`, `-fallback` quand applicables, y compris au `http.response.start` du streaming (FR-011) |
| `usage` | réel de l'amont, ou explicitement absent — jamais 0/0/0 fabriqué (FR-012) |
| `tool_calls` / `finish_reason` | noms clients et `tool_calls` quand le client déclare des outils et que l'amont répond par un appel ; jamais de texte substitut (FR-009) |
| en-têtes notice | présents ssi modèle demandé == modèle de notice (FR-004) |

### Entrée de catalogue vivant

Modèle présent dans le live de `config/live_models.py`, mapping de noms et
état de notice associé.

| Attribut | Règle |
|---|---|
| modèle actif servi | aucune notice associée (US5) |
| `seaglass-alpha-free` | source tranchée et tracée (entrée / mapping / fenêtre) — FR-013 |

### Sonde CLI interne (hors chemin API)

`free/official_cli.run(prompt, model, proxy_port)` + binaire officiel du
dépôt, appelés **directement en code** par des sondes de preuve d'identité
par IP (ex. `free/ip_registry/adapters/cli_probe.py`).

| Attribut | Règle |
|---|---|
| appelants légitimes | code interne uniquement ; **aucun handler API** (FR-002) |
| `cwd` / HOME isolé | inchangés (`free/official_cli.py:65-95,103-108`) — la sonde garde son comportement prouvé |

## Relations

```mermaid
erDiagram
  REQUETE_CLIENTE ||--|| CORPS_FIL_FREE : "_strict_official_chat_body / _free_wire_body"
  CORPS_FIL_FREE ||--o{ REPONSE_SERVIE : "200 amont"
  REPONSE_SERVIE ||--o| NOTICE : "en-tetes ssi modele exact"
  CATALOGUE_VIVANT ||--o{ NOTICE : "source FR-013"
  SONDE_CLI {
    string module
    string appelant_interne
  }
  SONDE_CLI }o--|| CORPS_FIL_FREE : "jamais via handler API"
```

## Changements d'état persisté

Aucun. `config.yaml` : `free.official_cli: false` (FR-001) est le seul
changement de configuration. Les notices existantes continuent d'expirer
selon leur `expires_at` ; FR-004 les rend simplement invisibles aux modèles
non concernés.
