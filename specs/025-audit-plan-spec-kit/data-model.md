# Data Model — Audit complet et plan d'exécution

Phase 1 de `/speckit.plan`. Aucune nouvelle base ; un seul changement de
schéma (migration `last_ok_at`), plus les entités déjà en place que le plan
devient garant de respecter. Constitution III/XIII : `registry.db` seule
autorité, migrations versionnées testées sur copie, rollback par backup.

## Entités

### Station

Slot d'exécution : conteneur, tunnel VPN, port SOCKS, état unique (propriétaire :
superviseur, constitution VIII).

| Attribut | Type | Règle |
|---|---|---|
| `station` | label (`1`..`6` NordVPN, WARP-*) | unicité de slot |
| `client_usable` | bool | vrai **uniquement** sur preuve 200 avec contenu (I/VII) |
| `current_ip` | IP ou vide | source de l'identité (station, IP) ; vide = cas FR-008 |
| `tunnel_up_full` | bool | transport seulement, jamais synonyme de `usable` |

### IP d'egress

Ressource périssable, claim exclusif par station (V).

| Attribut | Type | Règle |
|---|---|---|
| `ip` | IP publique | clé du bucket quota ; une station à la fois |
| `reset_at` | timestamp fournisseur | barrière dure (IV) ; jamais estimé localement |
| `last_ok_at` | timestamp ou NULL | **persisté en sqlite** (nouveau, FR-009) |
| `format_blocked_until` | timestamp | quarantaine 24 h après format-429 (XVIII) |
| `hostname` | nom serveur | une IP sans hostname = ligne de journal en attente (constitution XXX) |

### Bucket quota (`quota_buckets`)

Autorité sqlite des verdicts quota. Schéma actuel
(`rotation/infrastructure/db/schema.sql:155-171`) + colonne ajoutée :

| Colonne | État |
|---|---|
| clé IP, `reset_at`, compteurs | existant |
| `last_ok_at` | **ajouté par migration** (FR-009) : écrit à chaque 200 prouvé, relu au boot |
| `format_blocked_until` | existant (XVIII) — inchangé |

Rattrapage au chargement : utiliser le vrai `last_ok_at` relu ; ne jamais le
remplacer par `now` (défaut actuel `free/quota_ledger.py:674-683`).

### Identité par (station, IP)

| Attribut | Dérivation | Règle |
|---|---|---|
| `project` / `trace` | HMAC(station, IP) | distincts par IP réelle (audit §6) |
| racine `<env>` | suffixe = hash IP | distincte par IP |
| clé vault | `label\|ip` | jamais `label` seul en prod (FR-008) ; sans IP : refus ou identité jetable |
| plafond vault | 512 LRU (station) | conforme ; vault FIFO = partiel assumé (audit) |

### Échelle DNS (fork Gluetun)

| Attribut | Valeur de référence |
|---|---|
| `DNS_LADDER` | `doh,dot,plain` (ordre configuré ; re-tri interne DoH d'abord, plain en dernier — `ladder_config.go:73-95`) |
| `DNS_FAIL_CLOSED` | `false` en prod (repli legacy documenté, D2) |
| étages plain | adresses NordVPN (`103.86.96.100:53`, `103.86.99.100:53`) en tête |
| activation | `CONTROL_PLANE_ENABLED=true` **et** `DNS_LADDER` non vide (D2) |
| quarantaine | échecs → cooldown 5 s → 60 s (overlays) |

### Preuve (gate)

Résultat horodaté d'une exécution, référencé par la tâche qui l'exige :
pytest, `ci_contracts.py`, ruff, mypy, `config_audit.py --strict`,
`module_size_audit.py`, `audit_ip_correlation.py`, `docker inspect`,
logs healthcheck. Une tâche `[x]` pointe sa preuve (constitution XVII).

## Migration (FR-009)

1. Backup `VACUUM INTO` vérifié + `integrity_check` (constitution XIII).
2. `ALTER TABLE quota_buckets ADD COLUMN last_ok_at ...` versionnée,
   idempotente, testée sur **copie** de la base avant prod.
3. Save/load sqlite (`free/quota_ledger.py:639-643,760-771`) écrivent/lisent
   le champ ; le chemin JSON/dict existant (`:141,160,189,431`) reste
   compatible pendant la transition.
4. Rollback = restauration du backup ; aucune donnée existante n'est
   réécrite pendant la migration.

## Relations

```mermaid
erDiagram
  STATION ||--o{ IP_EGRESS : "claim exclusif (V)"
  IP_EGRESS ||--|| BUCKET_QUOTA : "1 bucket par IP"
  BUCKET_QUOTA {
    string ip
    timestamp reset_at
    timestamp last_ok_at
    timestamp format_blocked_until
  }
  STATION ||--o{ IDENTITE : "par (station, IP)"
  IP_EGRESS ||--o{ IDENTITE : "project/trace/racine distincts"
```
