# Feature Specification: Audit complet et plan d'exécution — qualité, fiabilité, performance, maintenabilité, modularité et jambe gratuite

**Feature Branch**: `025-audit-plan-spec-kit`
**Created**: 2026-12-14
**Status**: Draft
**Input**: demande opérateur du 2026-12-13 (« audit du projet, puis un plan »,
critères : qualité, fiabilité, performance, maintenabilité, modularité,
fonctionnement optimal de la branche gratuite avec tous les critères déjà
donnés) et correction du 2026-12-13 sur le fork Gluetun.

**Audit source** : `docs/audits/2026-12-13-audit-complet-plan.md` (version
corrigée le 2026-12-13 : le fork Gluetun est **présent localement** dans
`gluetun/`, source Go complète, mais **non versionné** — `/gluetun/` figure
dans `.git/info/exclude`, 0 fichier suivi, pas de `.gitmodules`).

**Constitution** : `.specify/memory/constitution.md` v1.3.2 (principes I–XVIII).
Cette spec ne déroge à aucun principe ; elle les applique.

---

## 1. Pourquoi cette feature existe

Le proxy sert en production locale (15/19 stations utilisables au moment de
l'audit du 2026-12-13, `/health` OK, 6/6 stations NordVPN `connected`), mais
la **preuve de non-régression est rouge des deux côtés** et la jambe gratuite
a **trois défauts de fond** qui attaquent directement son objectif — ne pas
être corrélable et ne pas brûler de quota :

| Contrôle mesuré (2026-12-13) | Résultat |
|---|---|
| Suite pytest complète | **69 FAILED** / ~10 300 items collectés |
| `scripts/ci_contracts.py` (gate bloquante CI) | **519/519 ERROR** (artefact Windows event-loop, gate muette) |
| `ruff check .` | **156 erreurs**, dont un vrai bug F821 (`free/rotation.py:570`) |
| `mypy opencode.py free/rotation.py` | **383 erreurs** (config non stricte) |
| `config_audit --strict` | 0 clé morte, 3 clés fantômes |
| Taille modules | 8 violations > 1 500 lignes (`opencode.py` : 34 160) |
| Boot | imports lourds différés, mais 1,06–1,20 s (budget CI : 1 200 ms) |

Cette feature transforme l'audit en **plan Spec Kit exécutable et traçable** :
chaque constat de l'audit devient une exigence fonctionnelle (FR), chaque
exigence une tâche (T) avec preuve attendue, dans l'ordre P0 → P1 → P2 → P3.

Elle ne recommence pas l'audit (019 et 024 existent) : elle le **consolide**
avec les mesures fraîches du 2026-12-13 et la correction Gluetun, puis le
rend exécutable lot par lot, sans big bang.

## 2. Objectif

1. **P0 — Rendre la preuve verte** : suite complète, contrats, ruff, CI
   déclenchée sur la branche courante, gates honnêtes. Aucun refactor avant.
2. **P1 — Fiabiliser la jambe gratuite** : masquage fail-closed, `last_ok_at`
   persisté en sqlite, une seule config DNS (avec fork versionné), bascule
   VPN à deadline globale, horloges de blocage unifiées, promotion sans
   preuve supprimée.
3. **P2 — Modularité par extraction** : handlers protocole, orchestration
   free, `lifespan`, DB writer, rupture du cycle `opencode ⇄ dashboard/free`,
   dé-substitution des nouveaux monolithes (`free/pool`, `vpn/manager`).
4. **P3 — Hygiène durable** : ruff/mypy durcis par paliers, couverture par
   module sur les critiques, tests docker en job dédié, nettoyage d'arbre,
   clés de config fantômes supprimées.

## 3. Périmètre

**Inclus** : `opencode.py` (monolithe), `free/*` (pool, rotation, identité,
quota, control plane), `vpn/*`, `dashboard/*`, `config/*`, `docker-compose.yml`
et overlays `deploy/compose/`, le fork local `gluetun/` (source Go) et son
image `gluetun-016:local`, CI (`.github/workflows/`), gates locales
(`scripts/gate.ps1`, `ci_contracts.py`, `config_audit.py`).

**Hors périmètre** : jambe payante (inchangée), second compte, bascule payante
silencieuse (interdite par le principe X), réécriture big-bang, tout appel
free réel de validation sur des IP qui servent (les sondes consomment le
quota — principe IV/XVIII : 1 sonde par IP candidate, jamais sur une IP en
service).

## 4. Contraintes dures (constitution)

- **I/VII** : disponibilité mesurée, aucune preuve aucun succès ; `usable`
  réservé à une preuve 200 avec contenu.
- **II/V** : station, session, IP = trois cycles de vie distincts ; claim
  exclusif par IP d'egress.
- **III/XIII** : `registry.db` seule autorité ; migrations versionnées,
  testées sur copie, réversibles par backup.
- **IV/XVIII** : `reset_at` fournisseur uniquement ; un 429 de format bloque
  l'IP 24 h sans consommer son quota ; validation d'un correctif de format
  sur IP neuve uniquement.
- **VII (audit free)** : le masquage du prompt officiel est fail-closed —
  un échec de masquage ne renvoie **jamais** le corps capture tel quel.
- **IV (audit free)** : la règle « 120 s si 429 sans `Retry-After` survenant
  < 5 min après un 200 prouvé » doit survivre à un restart (persistance).
- **XI** : DNS en chaîne de fallback ordonnée et unique ; aucun resolver
  unique ne peut rendre une station inutilisable.
- **XIV/XVII** : strangler, zéro nouveau monolithe (> 1 500 lignes refusé),
  0 P0 ouverte aux gates.
- **XV/XVI** : matrice Windows/Linux ; aucun processus lancé par le service
  n'ouvre de fenêtre (`core.process.run_hidden`).
- **Free uniquement** (principe X) : jamais de repli payant silencieux.

## 5. Scénarios utilisateurs

### US1 — La preuve de non-régression est verte (P0, critique)

Un opérateur lance la suite complète, les contrats et les gates ; ils
passent, sur cette machine Windows, avec le même périmètre qu'en CI Linux.

**Pourquoi cette priorité** : sans preuve verte, tout refactor est aveugle ;
l'audit a mesuré 69 FAILED + 519 ERROR contrats + ruff rouge + mypy 383.

**Test indépendant** : `pytest -p no:socket -p no:homeassistant` (commande de
l'audit) exit 0 ; `python scripts/ci_contracts.py` exit 0 en local ;
`ruff check .` exit 0 ; `config_audit --strict` 0/0.

**Scénarios d'acceptation** :

1. Given le bug `free/rotation.py:570` (`_under_test` indéfini avalé par un
   `except: pass`), When le moteur de rotation démarre hors pytest, Then
   l'état cooldowns/compteurs est restauré et aucune exception silencieuse
   n'est avalée.
2. Given les 69 échecs groupés (aurora 10, DB cap 9, rotation journal 6,
   quota verdict 5, chaos 4…), When un groupe est tranché, Then soit le code
   est corrigé (régression réelle), soit le test est corrigé avec arbitrage
   explicite — jamais de suppression en douce.
3. Given les 519 ERROR Windows des contrats, When la gate tourne en local,
   Then elle passe ou est skippée proprement sur `win32` avec justification —
   jamais rouge silencieuse.
4. Given un push sur la branche courante, When la CI se déclenche, Then elle
   couvre la branche (triggers alignés) et un vert local implique un vert CI
   (périmètres `gate.ps1`/`ci.yml` alignés, outils pinnés).

### US2 — La jambe free n'est pas corrélable par le prompt (P1, critique)

Un client free dont le masquage échoue ne part jamais avec la capture hôte :
même avec une exception interne, le corps envoyé ne révèle ni le chemin ni la
date de la machine pour toutes les IP.

**Pourquoi cette priorité** : c'est le seul vecteur qui annule toute
l'identité par IP (audit §6, risque n°1).

**Test indépendant** : forcer une exception dans `_free_mask_official_prompt`
et vérifier que le corps renvoyé n'est jamais le corps capture ; comparer
project/trace/racine pour 2 IP d'une même station pendant le rafraîchissement.

**Scénarios d'acceptation** :

1. Given `_free_mask_official_prompt` lève, When la requête est préparée,
   Then la requête part masquée ou est refusée — jamais en clair.
2. Given le retour anticipé « titre » (`opencode.py:8452-8455`), When il est
   pris, Then le masquage a été appliqué avant.
3. Given une station dont `current_ip` est vide, When une requête free est
   routée, Then elle n'utilise pas l'identité « station seule » partagée
   entre ses IP (refus de route ou identité jetable par requête).

### US3 — Le quota survit au restart (P1, critique)

Après un restart du proxy, un 429 sans `Retry-After` survenant < 5 min après
le dernier 200 prouvé donne un cooldown court (120 s), pas un parcage
jusqu'à minuit.

**Pourquoi cette priorité** : aujourd'hui `last_ok_at` n'existe pas en sqlite
(`quota_buckets` sans la colonne) — la règle 120 s/5 min est aveugle après
restart (audit §6).

**Test indépendant** : 200 prouvé → restart du service → 429 sans
`Retry-After` < 5 min → cooldown = 120 s (pas minuit).

**Scénarios d'acceptation** :

1. Given un 200 prouvé persisté, When le service redémarre, Then
   `last_ok_at` est relu depuis sqlite (pas remplacé par `now`).
2. Given le rattrapage au chargement, When des lignes sont parquées, Then le
   vrai `last_ok_at` est utilisé, pas un « dernier 200 » fictif au boot.

### US4 — Une seule config DNS, et le fork est versionné (P1, haute)

Quel que soit le fichier compose chargé, le comportement DNS est le même et
documenté ; le fork Gluetun qui porte `/v1/vpn/switch` et l'échelle DNS est
dans le dépôt (ou lié par un mécanisme versionné), reproductible par un
clone frais.

**Pourquoi cette priorité** : trois configs contradictoires coexistent
(principal `doh`, control-plane `dot`, dns-chain `plain`) ; la priorité réelle
est désormais lue dans le fork (voir §7), mais le fork lui-même n'est suivi
par aucun git.

**Test indépendant** : `docker inspect` des conteneurs — aucun
`DNS_UPSTREAM_RESOLVER_TYPE` forcé divergent, échelle active, 0
`ladder exhausted` sur 6 min ; `git ls-files gluetun` non vide **ou**
`.gitmodules` présent.

**Scénarios d'acceptation** :

1. Given les overlays chargés, When le DNS échoue sur DoH puis DoT, Then
   l'échelle tombe sur `plain` (NordVPN), puis sur le legacy documenté —
   jamais de coupure sèche avec `HEALTH_RESTART_VPN=off` sans autre signal.
2. Given un clone frais du dépôt, When l'opérateur construit l'image,
   Then le fork reconstruit est identique (digest/source versionnés).
3. Given `gluetun/` local, When il diverge de l'image déployée, Then un
   contrôle le détecte (hash ou digest d'image piné).

### US5 — La bascule VPN est bornée globalement (P1, haute)

Un switch d'hôte VPN ne dépasse jamais sa deadline totale, quel que soit le
nombre de retries ; une station sans overlay control-plane échoue au boot
avec une erreur explicite, pas en silence au premier switch.

**Test indépendant** : mesurer la durée totale d'un switch en échec (3
retries) ≤ borne globale ; démarrer sans overlay → erreur de boot explicite.

**Scénarios d'acceptation** :

1. Given un POST `wait=true` en timeout, When les retries se rejouent,
   Then la deadline globale (pas par requête) borne le total.
2. Given le compose principal seul, When le service démarre, Then l'absence
   de l'image fork / des ports 8001-8006 est signalée explicitement.

### US6 — Un seul horloge de blocage, aucune promotion sans preuve (P1, haute)

La couche pool et le ledger quota partagent le même verdict de blocage ; un
modèle annoncé mais jamais sondé n'est jamais servi.

**Test indépendant** : IP libérée par le ledger = routable partout ; 429
global confirmé sur ≥ 2 IP avant cooldown modèle ; `/api/free-models` = 0
modèle `served` non prouvé.

**Scénarios d'acceptation** :

1. Given un verdict ledger de 120 s, When le pool consulte l'IP, Then il ne
   bloque pas 900 s au-delà.
2. Given un seul 200, When il arrive, Then l'historique modèle n'est pas
   intégralement effacé (confirmation en 2 temps).
3. Given la sonde absente/levée, When un modèle est annoncé, Then sa
   promotion est `unproven` non routable, pas `announce-only` servi.

### US7 — Modularité par extraction, sans big bang (P2, moyenne)

Chaque extraction (handlers, orchestration free, lifespan, DB writer)
préserve les alias de ré-export pour les 163 fichiers de tests qui importent
`opencode`, et fait baisser le nombre d'imports tardifs et les fichiers
> 1 500 lignes vers la baseline assumée.

**Test indépendant** : `module_size_audit` vert sans relever la baseline ;
suite complète verte après chaque extraction.

**Scénarios d'acceptation** :

1. Given un handler extrait vers `app/handlers/`, When les tests importent
   l'ancien chemin, Then l'alias de compat répond.
2. Given le cycle `opencode ⇄ dashboard/free`, When une extraction sort un
   import prod d'`opencode`, Then le nombre d'imports tardifs baisse et le
   risque de double exécution (`__main__` vs `opencode`) diminue.

### US8 — Hygiène durable et gates qui ne mentent pas (P3, basse)

Ruff/mypy durcis par paliers, couverture par module sur les critiques, tests
docker en job dédié, arbre nettoyé des `tmp_*`/`*.bak*`, aucune clé de config
fantôme, plus aucun pas CI « toujours vert ».

**Test indépendant** : `ruff check .` + `mypy` par paliers verts ; pas de pas
`|| echo skipped` trompeur ; `config_audit --strict` 0/0.

**Scénarios d'acceptation** :

1. Given un palier ruff (`B023`, `E501`, `S`, `PERF`/`SIM`), When il est
   activé en bloquant, Then le code du périmètre est conforme.
2. Given un test docker, When la gate par défaut tourne, Then il est dans le
   job dédié, pas exécuté par surprise via un filtre `-k`.

### Edge Cases

- **IP vide pendant le rafraîchissement** : identité de station seule
  partagée entre les IP de la station (US2-3) — refus de route ou identité
  jetable, jamais de partage silencieux.
- **429 de format vs quota** (principe XVIII) : toute validation se fait sur
  IP neuve ; une IP grillée reste en 429 pendant 24 h même avec le bon
  format — ne pas la re-sonder pour « prouver » un correctif.
- **WARP 2-12 partagent la même IPv4 NAT** (`104.28.230.202`) : un seul
  bucket quota côté IPv4 ; dimensionner sur les IPv6 distinctes.
- **Boot à 1,20 s** : le budget CI de 1 200 ms a une marge quasi nulle sur
  runner partagé — tout nouvel import lourd au boot est refusé.
- **Windows vs Linux** : les contrats et la suite doivent passer des deux
  côtés (matrice) ; un `skipif(win32)` sans contrepartie est un défaut.

## 6. Exigences fonctionnelles

### P0 — Preuve verte

- **FR-001** : le système DEUT restaurer l'état de rotation au boot sans
  exception avalée (`_under_test` défini ou importé du helper canonique ;
  échec de restauration logué, jamais `except: pass`).
- **FR-002** : la suite complète (`-p no:socket -p no:homeassistant`) DOIT
  passer à 0 FAILED ; chaque groupe tranché est documenté (fix code ou fix
  test arbitré).
- **FR-003** : `scripts/ci_contracts.py` DOIT passer en local Windows ou
  être skippé proprement sur `win32` avec justification écrite.
- **FR-004** : `ruff check .` DOIT passer à 0 erreur ; `ruff format --check`
  devient bloquant après formatage dédié ; ruff/pytest/mypy pinnés en CI via
  `requirements-dev.txt`.
- **FR-005** : la CI DOIT se déclencher sur la branche courante et
  `gate.ps1`/`ci.yml` DOIVENT partager le même périmètre (dont
  `-m "not docker"`, même périmètre mypy/pip-audit).
- **FR-006** : aucun pas CI décoratif (`|| echo skipped` sur
  `docker compose config` / `gunicorn --check-config`) ; `pip-audit -r
  requirements.txt` partout, jamais `--local`.

### P1 — Jambe gratuite fiable

- **FR-007** : le masquage du prompt officiel est **fail-closed** : échec du
  masque → requête refusée ou corps masqué de secours, jamais le corps
  capture ; le retour anticipé « titre » est masqué aussi.
- **FR-008** : IP d'egress vide → pas d'identité « station seule » réutilisée
  entre les IP d'une station (refus de route ou identité jetable par requête).
- **FR-009** : `last_ok_at` est **persisté en sqlite** (colonne
  `quota_buckets` + save/load) ; le rattrapage au chargement utilise le vrai
  champ, pas `now`.
- **FR-010** : la règle 120 s après 200 (< 5 min, sans `Retry-After`) reste
  correcte **après restart** (preuve par test de cycle complet).
- **FR-011** : une **seule** configuration DNS fait foi : échelle fail-open
  `doh,dot,plain` + plain NordVPN en dernier étage ; `DNS_UPSTREAM_RESOLVER_TYPE`
  n'est plus forcé de façon divergente entre les trois sources (il ne reste
  qu'en filet documenté derrier l'échelle, cf. §7).
- **FR-012** : `HEALTH_RESTART_VPN` est tranché : retiré (healthcheck icmp
  par IP + 600 s tenu) ou documenté avec un autre signal de tunnel muet ; le
  healthcheck Docker vise des IP, pas `api.ipify.org`.
- **FR-013** : le fork Gluetun est **versionné** (fichiers suivis, ou
  sous-module/`gluetun/` dans le dépôt) et son image est pinée par
  digest/version ; un clone frais reproduit le fork.
- **FR-014** : la bascule VPN a une **deadline globale** côté client (pas
  seulement par requête) ; une station sans overlay control-plane échoue au
  boot avec une erreur explicite.
- **FR-015** : les horloges de blocage sont **unifiées** : le pool ne bloque
  pas au-delà du verdict du ledger ; un seul 200 n'efface pas tout
  l'historique modèle (confirmation en 2 temps ; 429 global confirmé sur
  ≥ 2 IP avant cooldown modèle).
- **FR-016** : la promotion `announce-only` sans preuve est supprimée ou
  marquée `unproven` non routable ; `stations.quality.enabled` est activé
  après mesure (sondes légères, pas d'inférence) ; la capacité WARP est
  dimensionnée sur les IPv6 distinctes.
- **FR-017** : les leviers diversité identité/TLS sont mesurés un par un, un
  seul à la fois, sur egress réellement distincts (Chat **et** Responses) ;
  aucun levier « validé » sans mesure live.

### P2 — Modularité

- **FR-018** : handlers protocole → `app/handlers/` (`messages`,
  `chat_completions`, `responses`, `systemone` + générateurs), avec alias de
  ré-export dans `opencode.py`.
- **FR-019** : orchestration free → `free/engine.py` avec état explicite
  injecté (remplace `ContextVar` + globaux pour ce périmètre).
- **FR-020** : boot → `server/lifespan.py` (superviseurs subprocess
  dédupliqués) — supprime les imports tardifs du boot.
- **FR-021** : DB writer → `app/db/writer.py` (extraction mécanique, retire la
  connexion créée à l'import).
- **FR-022** : rupture du cycle `opencode ⇄ dashboard/free` : sortir les
  imports prod d'`opencode` vers des modules neutres (`ops/`, `free/fp.py`,
  `config/geo.py`…).
- **FR-023** : dé-substituer `free/pool/__init__.py` (8 907 l.) et
  `vpn/manager.py` (11 576 l.) en sous-modules par responsabilité ;
  `test_module_size_gate` passe sans relever la baseline.

### P3 — Hygiène durable

- **FR-024** : ruff durci par paliers (`B023`, `E501`, `S`, `PERF`/`SIM`) ;
  mypy par paliers (`check_untyped_defs` sur les packages extraits, puis
  extension de la liste bloquante à `free/`, `vpn/`, `app/protocol/`).
- **FR-025** : seuils de couverture **par module** sur les critiques
  (`vpn/manager.py`, handlers protocole, `free/pool`) en plus du global
  60 % ; les 67 « pending » sont implémentés ou supprimés.
- **FR-026** : tests docker en job CI dédié (jamais dans la gate par défaut
  par filtre de nom) ; plus de dépendance à des fichiers gitignorés
  (`_research/`, `logs/`) — fixtures versionnées.
- **FR-027** : arbre nettoyé (`tmp_*`, `*.bak*`, `*_reverify.xml`,
  `ruff_*.json`, `PLAN_*.md` racine archivés) ; `test_free_quota.py` intégré
  ou supprimé ; les 3 clés `ip_rotation.ip_quota.connection_probe_*`
  présentes dans `config.yaml` ou leur lecture retirée.
- **FR-028** : les sha256 des binaires Docker/compose du `Dockerfile` sont
  épinglés.

### Entités clés

- **Station** : slot conteneur + tunnel + port SOCKS ; machine à états unique,
  propriétaire unique (superviseur). Attributs audit : `client_usable`
  (preuve 200 requise), `current_ip` (peut être vide → FR-008).
- **IP d'egress** : ressource périssable, claim exclusif ; porte `reset_at`
  (fournisseur), `last_ok_at` (persisté, FR-009), `format_blocked_until`
  (principe XVIII).
- **Bucket quota** (`quota_buckets`, sqlite) : clé par IP ; colonnes actuelles
  + `last_ok_at` à ajouter (migration versionnée, principe XIII).
- **Identité par (station, IP)** : project/trace HMAC, racine `<env>` suffixée
  du hash IP ; vault LRU 512 (station) — jamais de clé `label` seul en prod.
- **Échelle DNS** : tiers ordonnés `doh,dot,plain`, fail-open vers le legacy
  documenté ; activée seulement si `CONTROL_PLANE_ENABLED=true` et
  `DNS_LADDER` non vide (fork, §7).
- **Preuve (gate)** : résultat horodaté d'une exécution (pytest, contrats,
  ruff, mypy, config_audit, sondes Docker/live bornées) — référencée par
  fichier:ligne ou chemin de log.

## 7. Fait vérifié — priorité DNS dans le fork Gluetun

Le fork est présent localement (`gluetun/`, source Go complète) mais **non
versionné** (`/gluetun/` dans `.git/info/exclude`, 0 fichier suivi, pas de
`.gitmodules` ; image `gluetun-016:local` construite le 2026-12-13).

Priorité réelle, lue dans le code :

1. `gluetun/cmd/gluetun/main.go:393-398` : l'échelle ne s'active que si
   `CONTROL_PLANE_ENABLED=true` **et** `DNS_LADDER` non vide. Échelle vide =
   désactivée explicitement, le DNS amont d'origine reprend la main
   (`internal/configuration/settings/control.go:506-512,617-625`).
2. `gluetun/internal/dns/settings.go:48-79` : le dialer legacy est construit
   d'abord selon `DNS_UPSTREAM_RESOLVER_TYPE` (`dot`/`doh`/`plain`).
3. `gluetun/internal/dns/settings.go:121-126` : le middleware échelle est
   ensuite ajouté en **innermost**, par-dessus le dialer legacy.
4. `gluetun/internal/dns/ladder_middleware.go:32-48` : échelle épuisée →
   `failClosed=false` retombe sur le legacy (`next.ServeDNS`) ;
   `failClosed=true` refuse (SERVFAIL, `DNS ladder exhausted`).

Donc en prod (overlays avec `DNS_FAIL_CLOSED=false`) : **l'échelle
`doh,dot,plain` prime, le type legacy n'est qu'un dernier recours** — mais il
est invoqué à chaque épuisement, et le compose principal seul (sans overlay)
n'active jamais l'échelle. C'est ce fait qui motive FR-011/FR-013.

**Non vérifié** : que le dossier local corresponde octet pour octet à l'image
déployée — aucun hash ne relie les deux aujourd'hui (FR-013 doit le fermer).

## 8. Critères de succès mesurables

- **SC-001** : suite complète vert à 0 FAILED (même commande que l'audit) ;
  `ci_contracts.py` exit 0 en local ; `ruff check .` exit 0 ;
  `config_audit --strict` 0 dead / 0 missing.
- **SC-002** : test restart quota vert (200 → restart → 429 < 5 min sans
  `Retry-After` → cooldown 120 s) ; `last_ok_at` présent en sqlite.
- **SC-003** : `scripts/audit_ip_correlation.py` vert ; corps jamais non
  masqué en injection d'échec ; 2 IP d'une même station → identités
  distinctes pendant le rafraîchissement d'IP.
- **SC-004** : `docker inspect` — aucun type legacy forcé divergent, échelle
  active, 0 `ladder exhausted` sur 6 min, IP distinctes par station ;
  `git ls-files gluetun` non vide ou `.gitmodules` présent.
- **SC-005** : un switch en échec borné par la deadline globale (mesuré) ;
  boot sans overlay = erreur explicite.
- **SC-006** : `/api/free-models` — 0 modèle `served` non prouvé ; IP libérée
  par le ledger routable partout (test).
- **SC-007** : `module_size_audit` vert sans relever la baseline ; imports
  tardifs dans `opencode.py` en forte baisse mesurée.
- **SC-008** : boot `import opencode` ≤ 1 200 ms avec marge (pas de nouvel
  import lourd au boot).
- **SC-009** : chaque lot P0–P3 se termine par sa preuve ; 0 P0 ouverte aux
  gates en fin de lot (constitution, flux de développement).

## 9. Hypothèses et décisions par défaut

- **Ordre imposé** : P0 → P1 → P2 → P3, un lot à la fois ; pas de big bang
  (strangler, principe XIV).
- **Aucun appel free réel** sur des IP en service pendant la validation
  (principe IV/XVIII) : preuves = tests, statuts API, egress, logs, sondes
  bornées sur IP candidates neuves uniquement.
- **Pas de nouvelle dépendance externe** sans justification écrite dans
  `plan.md` (constitution, contraintes techniques).
- **Le fork Gluetun** est traité comme code du projet : il entre dans le
  dépôt (FR-013) ; l'image reste pinée par version/digest.
- **Les seuils** restent dans `config.yaml`, jamais en dur (constitution).
- **Preuves live** dans `docs/evidence/` ; chaque tâche met à jour spec,
  changelog, config et carte du dashboard dans le même lot (principe XVII,
  maintenabilité).

## 10. Hors périmètre explicite

- Jambe payante, second compte, repli payant (principe X).
- Réécriture du proxy dans un autre langage (hors sujet de cet audit ; le
  fork Go existant est conservé et versionné).
- Modification des réglages WARP de `config.yaml` hors FR-016 (dimensionnement
  IPv6 documenté, pas de changement de comportement silencieux).
- Toute sonde quota sur une IP qui sert déjà du trafic client.
