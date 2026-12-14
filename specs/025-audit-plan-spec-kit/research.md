# Research — Audit complet et plan d'exécution (2026-12-14)

Phase 0 de `/speckit.plan`. Chaque décision est adossée à une preuve lue ou
exécutée (audit du 2026-12-13 + vérification fork Gluetun du 2026-12-13).

## D1 — Ordre des lots : preuve verte d'abord, jambe free ensuite

**Décision** : P0 (preuve) → P1 (jambe free) → P2 (modularité) → P3 (hygiène).

**Preuves** : suite 69 FAILED, contrats 519/519 ERROR, ruff 156, mypy 383
(audit §1) ; les échecs se concentrent sur les domaines critiques (aurora 10,
DB cap 9, rotation journal 6, quota verdict 5, chaos 4 — audit §3).
Extraire avant de verdir rendrait chaque régression intriçable.

**Alternative rejetée** : corriger la jambe free d'abord. Sans preuve verte,
les correctifs P1 (masquage, sqlite) ne seraient pas prouvés.

## D2 — Priorité DNS réelle : l'échelle prime en fail-open, le legacy est le dernier recours

**Décision** : FR-011 retire les trois `DNS_UPSTREAM_RESOLVER_TYPE` forcés
divergents ; l'échelle fail-open `doh,dot,plain` + plain NordVPN devient la
seule config de référence, le legacy ne restant qu'en filet documenté.

**Preuves lues dans le fork** (`gluetun/`, présent localement) :

- `cmd/gluetun/main.go:393-398` — échelle active seulement si
  `CONTROL_PLANE_ENABLED=true` **et** `DNS_LADDER` non vide ; échelle vide =
  mode désactivé explicite, le DNS amont reprend la main.
- `internal/configuration/settings/control.go:506-512,617-625` — même
  sémantique côté validation/défauts (commentaires `[local fork 2026-12-10]`).
- `internal/dns/settings.go:48-79` — le dialer legacy est construit d'abord
  selon `DNS_UPSTREAM_RESOLVER_TYPE`.
- `internal/dns/settings.go:121-126` — le middleware échelle est ajouté en
  **innermost**, par-dessus le dialer legacy.
- `internal/dns/ladder_middleware.go:32-48` — échelle épuisée :
  `failClosed=false` → `next.ServeDNS` (legacy) ; `failClosed=true` →
  SERVFAIL (`DNS ladder exhausted`).

**Conséquence compose** :

| Source | Type forcé | Échelle | Effet réel (fork) |
|---|---|---|---|
| `docker-compose.yml:76-78,256,362,632` | `doh` | absente | échelle désactivée → DoH legacy seul (mesuré mort dans son propre commentaire `:71-75`) |
| `deploy/compose/compose-control-plane-*.yml:21,29,35` | `dot` | `doh,dot,plain`, `DNS_FAIL_CLOSED=false` | échelle prime ; `dot` legacy = dernier recours |
| `deploy/compose/compose-dns-chain.yml:28-34` | `plain` | `doh,dot,plain`, `DNS_FAIL_CLOSED=false` | échelle prime ; `plain` legacy ≈ dernier étage échelle (redondant) |

**Non vérifié** : correspondance octet-pour-octet dossier local ↔ image
`gluetun-016:local` (construite le 2026-12-13, aucun hash de liaison) — c'est
FR-013 qui le ferme.

## D3 — Le fork est présent mais non versionné : le versionner, pas le redécouvrir

**Décision** : FR-013 — `gluetun/` entre dans le dépôt (fichiers suivis ou
sous-module), image pinée par digest/version.

**Preuves** : `/gluetun/` dans `.git/info/exclude` (ligne 62) ;
`git ls-files gluetun` = 0 fichier ; pas de `.gitmodules` ; pas de `.git`
imbriqué (même repo) ; `Dockerfile` du fork présent avec défauts DNS
(`DNS_UPSTREAM_RESOLVER_TYPE=DoT`, `Dockerfile:225`).

**Alternative rejetée** : laisser le dossier hors git et documenter l'image
seule. Un clone frais ne reproduirait ni `/v1/vpn/switch` ni l'échelle — et
c'est exactement le défaut que l'audit avait d'abord signalé à tort comme
« hors dépôt ».

## D4 — Masquage fail-closed, pas de masquage « best effort »

**Décision** : FR-007 — échec de `_free_mask_official_prompt` → requête
refusée ou corps masqué de secours ; jamais le corps capture. IP vide →
pas d'identité « station seule » réutilisée (FR-008).

**Preuves** : échec → corps renvoyé non masqué (`opencode.py:8864-8865,
8921-8923`) ; retour anticipé « titre » sans masque (`:8452-8455`) ; IP vide →
clé `label` seul (`free/station_identity.py:784`), deux IP d'une station
partagent project/trace/racine tant que `current_ip` n'est pas rafraîchi.

**Alternative rejetée** : logger et continuer. Le masquage est le seul
vecteur qui annule toute l'identité par IP (audit §6, risque n°1) ; un
échec silencieux est pire qu'un refus explicite.

## D5 — `last_ok_at` persisté en sqlite, migration sur copie

**Décision** : FR-009 — colonne dans `quota_buckets`
(`rotation/infrastructure/db/schema.sql:155-171`) + save/load
(`free/quota_ledger.py:639-643,760-771`) ; migration versionnée testée sur
copie, rollback par backup (constitution XIII).

**Preuves** : champ présent en dict/JSON (`free/quota_ledger.py:141,160,189,431`)
mais absent de la table sqlite ; save/load sqlite l'ignorent ; le rattrapage
remplace le vrai `last_ok_at` par `now` (`:674-683`). Règle correcte en mémoire
(`:458-471`, `rate-limited-after-200`, +120 s) mais aveugle après restart.

**Alternative rejetée** : recomputer au boot. Faux « dernier 200 » = mauvaise
décision 120 s/minuit dans les deux sens.

## D6 — Extraction par strangler avec façade, dans l'ordre handlers → free → boot → db

**Décision** : FR-018→FR-023, dans cet ordre, alias de ré-export conservés.

**Preuves** : `opencode.py` 34 160 lignes, 620 fonctions, 245 imports
tardifs, 38 `global` ; handlers protocole ~9 092 lignes de span (`messages`
3 658, `chat_completions` 3 012, `responses` 1 971) ; `lifespan` 1 192 lignes,
31 `create_task`, 19 imports tardifs ; cycle structurel
`opencode ⇄ dashboard/free` tenu par 19 sites d'imports tardifs
(13 fichiers prod importent `opencode`) ; risque de double exécution
(`__main__` vs `opencode`) documenté, 163 fichiers de tests importent le
module. Nouveaux monolithes : `free/pool/__init__.py` 8 907,
`vpn/manager.py` 11 576.

**Alternative rejetée** : réécriture directe. Viole la constitution XIV
(strangler) et casse les 163 importateurs de tests d'un coup.

## Ce qui n'a pas été vérifié (limites assumées)

- **Aucun appel free réel** Chat+Responses par station : sonder consomme le
  quota des IP (constitution IV/XVIII). Preuves retenues : statuts API
  (`tunnel_up_full`), egress distincts, logs healthcheck 6 min, corrélation.
- **Dossier `gluetun/` ↔ image déployée** : correspondance non prouvée
  (voir D2/D3) — FR-013.
- **Ligne de totaux pytest tronquée** (UTF-16 PowerShell) : 69 FAILED exact,
  total collecté estimé (~10 300).
- **519 ERROR contrats** : très probablement un artefact Windows
  (event loops proactor) plutôt que 519 régressions — P0 doit le trancher
  dans un sens ou dans l'autre (FR-003).
- **`pip-audit --local`** : les 754 vulnérabilités portent sur
  l'environnement du runner, pas sur `requirements.txt` (FR-006 aligne).
