# Plan — non-corrélation des IP d'egress sur la jambe free

**Date** : 2026-12-12
**Objet** : le provider ne doit pas pouvoir déduire que plusieurs IP d'egress
servent le même client.
**Statut** : étape 1 implémentée et testée. Étapes 2+ à valider.

---

## 0. Verdict

L'identité par IP existe déjà (`x-opencode-project`, `ses_`, `msg_`, pool TLS
par IP). **Trois fuites la traversent** et permettent au provider de relier
toutes les IP :

| # | Fuite | Constat mesuré | État |
|---|---|---|---|
| L1 | Chemin de la machine hôte dans le prompt officiel | `C:\Users\julie\Downloads\opencode-proxy-one` + `…\AGENTS.md` + `…\Temp\opencode`, réinjectés à l'identique pour toutes les IP | **corrigé (étape 1)** |
| L2 | Date figée dans le prompt officiel | `Today's date: Sat Nov 28 2026` sur chaque requête, toutes IP | **corrigé (étape 1)** |
| L3 | Empreinte TLS unique | Un seul JA3 (`1523504b…`), un seul ordre d'extensions, un seul `sigalgs` pour toutes les IP | **mécanisme posé, inerte** (étape 3) — activation après mesure |
| L4 | UA et corps à 2 valeurs | Chemin station : un seul profil (`oc-2.4.1-cli-14`) pour toutes les stations → un seul UA. Chemin vault : 2 versions | **partiel (étape 2)** — diversité UA en attente de mesure live |
| L5 | Projet `global` | 6 identités du vault portaient `project: global` | **corrigé (étape 2)** |
| L5b | Identité de station par label, pas par IP | `x-opencode-project`, `b3`/`traceparent` et racine `<env>` identiques pour **deux IP d'une même station** (mesuré : `7acb45da…` sur 10.9.9.1 et 10.9.9.2) | **corrigé (2026-12-12)** — dérivation `(label, IP)`, vault borné, remap des tool calls aligné |
| L6 | Chaînage serveur | `previous_response_id` / `conversation` relayés tels quels | **laissé en place** — l'utilisateur mesure d'abord l'impact sur le cache prefix |
| L7 | Credential console | écraserait l'UA et poserait un `x-opencode-org-id` unique | **corrigé (étape 4)** |

---

## 1. Décisions actées

1. **Masquage limité au prompt système officiel.** Les messages du client
   restent intacts : ils portent la conversation réelle, chemins compris. Les
   masquer priverait le modèle de la connaissance des fichiers dont on parle
   sans supprimer le vecteur (le provider voit le contenu de la conversation).
2. **Chaînage serveur laissé en place.** L'utilisateur mesure d'abord l'impact
   sur le cache prefix avant de trancher.
3. **Pas de restauration des captures effacées** (`1.18.31`, `1.19.3`,
   `1.19.5`, `2.2.5`). La diversité de corps se fera sans elles.

---

## 2. Étape 1 — traces machine et date (implémentée)

### 2.1 Module

`free/official_prompt_masking.py` :

| Fonction | Rôle |
|---|---|
| `fake_root_for(ip)` | racine factice stable et distincte par IP : `/workspace/oc-<hash12>` |
| `date_for(ip)` | date du jour, décalée de ±1 jour selon l'IP (PRNG semé par IP) |
| `sanitize_system_prompt(text, ip)` | remplace le bloc `<env>`, la date, et tout chemin d'utilisateur résiduel |
| `sanitize_prompt_content(content, ip)` | idem pour une chaîne **ou** une liste de blocs (forme Responses) |
| `is_official_prompt(content)` | vrai seulement pour un contenu portant un marqueur du gate — protège les messages système du client |
| `residual_paths(content)` | garde : liste les chemins d'utilisateur encore présents |

Le bloc `<env>` est **reconstruit entier** : `Working directory`,
`Workspace root folder`, `Is directory a git repo`, `Platform`, `Prefer <tmp>`.
Le champ `Platform: win32` est conservé (fait, pas identité).

### 2.2 Branchement

`opencode.py::_free_mask_official_prompt(wire, egress_ip)` est appelé :

1. en sortie de `_free_wire_body` — couvre le chemin Chat strict et le chemin
   summary ;
2. dans `_strict_official_chat_body` — couvre le retour anticipé « corps déjà
   conforme » ;
3. en sortie de `_free_wire_head`, **après** `_station_free_body` — couvre le
   chemin station (qui reconstruit le corps depuis la capture).

Deux **retours anticipés** laissaient passer la capture brute et sont
désormais masqués aussi :

- `_strict_official_chat_body`, branche « corps déjà conforme » (le corps part
  tel quel, donc avec le chemin de la capture) ;
- `_free_wire_body`, branche « signature OK » (aucun champ à reconstruire).

Le masque est **idempotent** et **ne mute jamais** le corps d'entrée.

### 2.3 Invariants préservés

- Marqueur du gate (`You are an AI agent running in OpenCode`) : conservé.
- Bloc `<env>` valide (`_free_env_block_valid`) : conservé.
- Grille des 14 outils : inchangée.
- Messages client : inchangés, y compris leurs chemins.
- Échec du masquage : journalisé, jamais bloquant (`fail-soft`).

### 2.4 Vérification

```
python -m pytest -p no:socket -p no:homeassistant \
  tests/test_official_prompt_masking.py \
  tests/test_free_body_conformite.py \
  tests/test_free_wire_complet.py \
  tests/test_per_ip_identity.py \
  tests/test_official_client_parity.py \
  tests/test_tool_call_path_healing.py \
  tests/test_wire_admission_wiring.py \
  tests/test_identity_generator.py \
  tests/test_responses_conformance_l15.py \
  tests/test_invariant_a0.py
```

- `tests/test_official_prompt_masking.py` : **14 passed**
- Suites free existantes : **92 passed**
- Suites adjacentes : **130 passed**

---

## 3. Étape 2 — projet jamais `global` (implémentée)

### 3.1 Correction

`free/identities.py::project_for` renvoyait le **littéral** `global` quand la
base était vide ou valait `global`. Six identités du vault en portaient la
valeur : le provider pouvait les relier entre elles.

Désormais `global` n'est qu'une **graine** : dès qu'une IP est connue, le
project est dérivé en 40 hex, distinct par IP. Sans IP (sonde locale), la
valeur historique reste — aucune IP d'egress n'est concernée.

- `free/identities.py::project_for` — dérivation systématique par IP.
- `free/identities.py::IpIdentity._load_or_mint` — **migration** : un fichier
  figé sur `global` est re-dérivé puis re-persisté au chargement.
- `opencode.py::_official_free_headers` — le repli hors vault (sondes) ne
  pose plus `global` : project dérivé d'une graine locale stable.

### 3.2 Vérification

- `python -m pytest ... tests/test_per_ip_identity.py` : **14 passed**
- migration contrôlée sur un fichier legacy : `project` re-dérivé en 40 hex,
  fichier réécrit.

### 3.3 Reste à faire (bloqué sur mesure)

La diversité d'UA et de corps dépend du gate : `runtime_profile_versions`
(`free/runtime_identity.py`) ne garde volontairement que la version la plus
récente, parce que mélanger 2.3.0 et 2.4.1 a déjà produit des `format_429`.
L'élargir sans mesure brûlerait des IP. L'instrument de mesure est en place
(§6) ; la décision se prend sur données.

---

## 4. Étape 5 — audit de non-corrélation (implémentée)

`opencode.py` :

| Fonction | Rôle |
|---|---|
| `_free_correlation_report(ips)` | chemin vault : project, UA, racine `<env>`, date, empreinte du corps par IP |
| `_free_station_correlation_report(labels)` | chemin **station** (celui qui tourne en prod) : project, UA, profil, version |

Chacun renvoie `shared` (champs à valeur unique), `known_shared` (partagé
volontairement) et `correlated` (défaut réel). `ua` est dans l'allowlist tant
que la diversité n'est pas mesurée.

`scripts/audit_ip_correlation.py` expose les deux modes (`--ips`, `--stations`)
et sort en code 1 si un champ corrélé apparaît — utilisable comme garde.

### Constats de l'état live (audit exécuté)

- Chemin **vault** : project, racine, date et empreinte de corps distincts
  par IP → aucun champ corrélé.
- Chemin **station** : les trois stations auditées reçoivent le **même**
  profil `oc-2.4.1-cli-14` et le **même** UA → `ua` est partagé. C'est la
  fuite L4, désormais mesurée au lieu d'être supposée.
- Le registre de profils (`free/profiles/verified_profiles.json`) avait deux
  profils `expires_at` dépassés. Au premier `verified()`, ils passent STALE et
  ne sont plus rendus ; au suivant, ils sont **re-promus** VERIFIED parce que
  leurs preuves (`pass_blocks`) sont toujours présentes. Conséquence : la
  première requête free après expiration peut échouer en « aucun profil
  vérifié », les suivantes passent. Fragilité préexistante, hors périmètre de
  ce plan, à traiter séparément (TTL ou re-vérification explicite).

---

## 5. Étapes 3 et 4 — TLS par IP et garde console (mécanismes en place)

### 5.1 Diversité TLS par IP — inerte par défaut

`opencode.py::_free_tls_variation(egress_ip)` dérive, par IP, des options
`ExtraFingerprints` stables :

| Option | Valeur |
|---|---|
| `tls_cert_compression` | `zlib` ou `brotli` selon l'IP |
| `tls_record_size_limit` | 16 385 – 20 480 selon l'IP |
| `tls_permute_extensions` | actif pour une IP sur deux |

**Ce qui ne bouge pas** : `ja3`, `tls_signature_algorithms`, `tls_grease`.
C'est l'ancre vérifiée du gate. `http2_stream_weight` est volontairement exclu
(la jambe free force HTTP/1.1, l'option serait sans effet sur le fil).

Interrupteur : `OPENCODE_FREE_TLS_DIVERSITY=1`. **Désactivé par défaut** — le
gate est sensible au couple UA↔face réseau, et élargir sans mesure live peut
produire un `format_429` qui brûle l'IP.

**Procédure de mesure avant activation** : prendre une IP neuve, envoyer une
requête free avec le flag actif, vérifier un 200 avec contenu ; répéter sur
deux IP distinctes ; n'activer en production qu'après deux 200 sur deux IP.

### 5.2 Credential console — refusé sans acquittement

`free/console_auth.py` : le credential console est **un compte**. Posé sur la
jambe free, il lie toutes les IP à ce compte et annule l'identité par IP. Il
faut désormais **deux** variables pour qu'il parte :
`OPENCODE_ALLOW_CONSOLE_CREDENTIAL=1` **et** `OPENCODE_CONSOLE_SINGLE_IP=1`
(diagnostic mono-IP explicite). Sans la seconde, l'en-tête reste anonyme et une
erreur est journalisée.

Le refus **ne lève pas** : les trois appelants enveloppent l'appel dans
`try/except`, un `raise` serait avalé. Le credential n'est simplement pas posé.

### 5.3 Diversité d'identité — versions, UA et corps (inerte par défaut)

`free/runtime_identity.py::runtime_profile_versions` ne rend, par défaut, que
la version vérifiée la plus récente : toutes les stations reçoivent le même
profil, donc le même UA et le même corps. Sous
`OPENCODE_FREE_IDENTITY_DIVERSITY=1`, la **pool entière** est rendue et chaque
station reçoit une version par HMAC de son label — donc un UA et un corps
distincts.

Ce levier ne fabrique aucune identité : il ne sert que des versions adossées à
des captures mesurées (`2.4.1`, `2.3.0`). Le client reste `cli` (le seul
vérifié) ; `desktop`/`app` demanderaient leur propre mesure.

**Portée réelle** : deux versions → au mieux deux groupes sur les six stations.
Ce n'est pas une unicité par IP, c'est un premier découpage. Pour aller plus
loin il faudrait de nouvelles captures officielles — écarté (décision 3).

### 5.4 Procédure de mesure puis d'activation

À appliquer à chaque levier inerte (TLS §5.1, identité §5.3). Un levier à la
fois, jamais deux ensemble : un refus ne doit pas être ambigu.

1. Choisir une **IP neuve** (jamais servie, ou après reset quotidien), sur une
   seule station.
2. Activer le levier pour cette station uniquement (variable d'environnement
   du process, ou station de test).
3. Envoyer **deux** requêtes free réelles : une Chat (`/chat/completions`) et
   une Responses (`/responses`), avec un prompt court.
4. Critère de passage : **deux 200 avec contenu**, pas de `403`
   `FreeTierError`, pas de `429` `FreeUsageLimitError` sur un corps qui n'a
   rien d'autre de suspect.
5. Répéter les étapes 1–4 sur une **seconde IP neuve**. Un seul 200 ne prouve
   rien : le gate a déjà rendu des verdicts différents sur la même IP.
6. Activer en production, puis surveiller 24 h : taux de 200, `format_429`
   dans l'admission wire (`egress.wire.client_mode: observe` les journalise
   sans bloquer), et le rapport `scripts/audit_ip_correlation.py` qui doit
   montrer un champ de moins dans `known_shared`.
7. **Rollback** : retirer la variable et redémarrer le process. Aucune donnée
   n'est migrée, l'état revient au comportement d'avant.

Un `format_429` pendant la mesure signifie que la variante n'est pas acceptable
pour le gate : la retirer, ne pas insister sur la même IP (elle est brûlée pour
ce format, cf. constitution XVIII).

### 5.5 Vérification

`python -m pytest ... tests/test_free_tls_and_console.py` : **9 passed**
(diversité TLS inerte/active/stable par IP et JA3 inchangé ; console refusée
sans acquittement, acceptée avec ; pool d'identité inerte par défaut, complète
sous flag, plancher runtime respecté, aucune version inventée).

### 5.6 Dashboard — mesure visible sans script

`dashboard/routers/identity_routes.py`, enregistré dans `dashboard/api.py` :

| Route | Rôle |
|---|---|
| `GET /api/free/correlation?ips=a,b` | rapport du chemin vault |
| `GET /api/free/correlation/stations?labels=A,B` | rapport du chemin station (prod) |

Les rapports sont calculés hors boucle (`asyncio.to_thread`) et protégés par le
même `token_checker` que le reste du dashboard. Moins de deux valeurs → erreur
explicite. Getters injectés : le routeur ne dépend pas d'`opencode` et se teste
seul (`tests/test_identity_routes.py`, **5 passed**).

---

## 6. Limite résiduelle (assumée)

**Les chemins réels cités dans les messages du client restent visibles du
provider.** C'est le prix du choix « messages client intacts » :

- le prompt système officiel ne porte plus aucune trace de la machine ;
- mais si l'utilisateur écrit « lis `C:\Users\julie\projet\main.py` », ce
  chemin part tel quel vers l'upstream.

Conséquence : un provider qui compare le *contenu* de deux conversations peut
encore les relier si elles parlent des mêmes fichiers. Ce n'est pas corrigeable
sans casser la fonction (le modèle doit savoir de quel fichier on parle) et
sans mentir sur le contenu.

Le masquage des chemins dans les messages existe (`sanitize_text` +
`_WIN_USER_PATH_RE`) mais il est **lossy** : il remplace le chemin entier par
la racine, donc le modèle perd le nom du fichier. Il reste désactivable
(`free.workspace_path_masking`), non activé par cette étape.

---

## 7. Étapes suivantes (non implémentées)

| Étape | Contenu | Prérequis |
|---|---|---|
| mesure TLS | activer `OPENCODE_FREE_TLS_DIVERSITY` selon la procédure §5.4 | deux 200 sur deux IP neuves |
| mesure identité | activer `OPENCODE_FREE_IDENTITY_DIVERSITY` selon §5.4 | deux 200 sur deux IP neuves, chat **et** responses |
| client `desktop` | diversifier aussi `x-opencode-client` | capture/measure d'un client desktop |
| dashboard | exposer `_free_correlation_report` dans l'UI | **fait** : `GET /api/free/correlation`, `GET /api/free/correlation/stations` |
| génération par rotation | nouvelle identité quand une IP revient | décision produit (voir ci-dessous) |

**Conséquence à anticiper** : le `wire_fp` est calculé sur le corps masqué, donc
il devient **propre à chaque IP**. Les 85 IP `proven` de `registry.db` portent
l'ancien `wire_fp` ; le mode d'admission est `observe`, donc rien n'est bloqué,
mais un passage en `convert` exigerait de les repasser en `unproven` puis de
les re-prouver.

**Sur la génération par rotation** : elle n'a pas été implémentée. Une IP qui
revient avec le même project est le comportement d'un vrai client ; incrémenter
la génération à chaque retour rendrait le project instable sans casser de
corrélation, puisque le provider relie de toute façon par l'IP. À trancher
côté produit, pas côté code.

---

## 8. Critères d'acceptation
| Métrique | Cible | Mesuré |
|---|---|---|
| `C:\Users\…` dans le prompt officiel envoyé | 0 | 0 |
| `Today's date:` figée au 28 nov. | 0 | 0 |
| Marqueur du gate présent | oui | oui |
| Bloc `<env>` valide pour le gate | oui | oui |
| Corps identiques entre deux IP | 0 paire | 0 |
| Messages client modifiés | 0 | 0 |

---

## 9. Vérification globale (2026-12-12)

Suite complète : **6 815 passed, 59 failed**, 13 skipped. Les 59 échecs sont
**préexistants** et étrangers à ce plan :

- les modules qu'ils visent sont modifiés dans le worktree
  (`M free/quota_ledger.py`, `M observability/db.py`, `M scripts/fresh_chain.py`)
  alors que leurs tests ne le sont pas ;
- les symboles testés n'existent plus nulle part dans l'arbre
  (`enforce_size_cap`, `configured_size_cap`, `cleanup_legacy_backups`,
  `rotation_journal`, `_rotation_cause`, `_db_caps`, `egress_ip.agree`) ;
- `qualification_architecture` attend `global_pause_enabled: false` alors que
  `config.yaml` porte `true`.

Autrement dit : un refactor est en cours sur la branche et les tests ne l'ont
pas suivi. Les corriger suppose de trancher, pour chaque fonctionnalité retirée,
entre « supprimer le test » et « restaurer la fonction » — décision du refactor,
pas de ce plan.

Corrigés en revanche (8 échecs causés par ce plan) : `tests/unit/test_console_auth.py`
(double activation), `tests/test_free_official_payload.py` (4, prompt masqué),
`tests/test_official_wire_e2e.py` (project plus jamais `global`),
`tests/test_module_size_gate.py` (baseline des 3 monolithes ayant grossi),
`tests/test_no_hardcoded_urls.py` (littéraux d'URL retirés des rapports).

---

## 10. Identité de station par IP (2026-12-12, correctif L5b)

**Le trou restant** : en production, la jambe free passe par le chemin
*station* (`free.station_identity: true`). `StationIdentity` dérivait
`project`, `trace` et `env_cwd` du **label** seul. Deux IP successives d'une
même station portaient donc le même `x-opencode-project` (mesuré :
`7acb45da…` pour 10.9.9.1 et 10.9.9.2), même `b3`/`traceparent`, même racine.
Le provider pouvait les relier — c'était exactement la question posée.

**Correctif** :

- `StationIdentity` porte un champ `ip` ; `project` et `trace` sont dérivés de
  `"{label}|{ip}"`, et `env_cwd` reçoit un suffixe stable par IP.
- `StationIdentityVault.identity_for(label, ip=…)` : clé `(label, IP)`, LRU
  bornée à `MAX_IDENTITIES = 512` (une identité par IP de rotation).
- `resolve_station_identity(…, ip=…)` et `_station_identity_runtime(station,
  egress_ip)` : l'IP réellement utilisée pour sortir pilote l'identité.
- Sans IP, le comportement historique par label est conservé (sondes, tests).

**Effet secondaire corrigé dans la foulée** : le prompt officiel portant
désormais une racine `<env>` **par IP**, la map de remappage des tool calls
(`_set_free_path_map`) devait couvrir cette racine même quand
`free.workspace_path_masking` est à `false`. Elle est construite avec l'IP,
avec repli sur la racine réelle du gabarit quand le client n'expose pas de cwd,
et `translate_paths` choisit désormais la racine qui correspond réellement au
préfixe (plusieurs racines coexistent : station et IP).

**Preuve** : deux IP de `WARP-1` donnent deux `project`, deux `trace`, deux
`env_cwd` distincts, et un tool call émis sous `/workspace/oc-<ip>` est remappé
vers le vrai chemin du client. Tests : `tests/test_per_ip_identity.py`
(2 nouveaux), suite complète **6 817 passed / 59 failed** (les 59 préexistants,
aucun nouveau).

---

## 11. Mesure live des leviers (2026-12-12, faite)

Le blocage n'était pas le quota : les conteneurs WARP sortent tous par la
**même IPv4 NAT** (`104.28.230.202`), donc un seul bucket pour toute la
flotte, et les replis bouclaient dessus. Une IP fraîche répond 200.

Mesure avec le **wire réel** du proxy (`scripts/measure_free_wire.py`, chemin
station : identité, masquage, empreinte TLS), un levier à la fois, sur trois
egress distincts :

| État | Egress | Version | HTTP | Contenu |
|---|---|---|---|---|
| défaut (0/0) | WARP-11 | 2.4.1 | 200 | oui |
| identité (1/0) | WARP-12 | 2.3.0 | 200 | oui |
| TLS (0/1) | WARP-10 | 2.4.1 | 200 | oui |

Les deux leviers sont donc validés séparément, puis allumés ensemble et
vérifiés dans l'environnement du process (`OPENCODE_FREE_IDENTITY_DIVERSITY=1`,
`OPENCODE_FREE_TLS_DIVERSITY=1`). Suite complète : 6 817 passed, 59 failed
(préexistants, aucun nouveau).

À retenir pour la suite : un `429` de la flotte peut venir d'une IPv4 NAT
partagée, pas du provider. Mesurer sur une IP réellement distincte avant de
conclure à l'épuisement.

**Remesure complète T022 (2026-12-15)** : protocole §5.4 rejoué sur 2 blocs
`/64` neufs par état, Chat **et** Responses, avec
`scripts/measure_free_levers_campaign.py` — tableau et JSON dans
`docs/evidence/leviers-identite-tls-2026-12-15.md`. Les deux leviers restent
validés séparément (identité 2.3.0 sur WARP 11/5, TLS sur WARP 8/9).
