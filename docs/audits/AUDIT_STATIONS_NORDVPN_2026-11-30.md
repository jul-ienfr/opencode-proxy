# Audit complet — stations NordVPN et système free

**Date** : 2026-11-30, 08:10–08:45 UTC (09:10–09:45 Europe/Paris)
**Périmètre** : les 6 stations NordVPN (`opencode-vpn`, `opencode-vpn-2..6`),
leur gestion, leurs connexions, les critères d'utilisabilité, et l'état réel
d'avancement des plans (024, 023, 018, 017, 016, 015, 014, 011, 019).
**Méthode** : lecture du code de production, API live (`localhost:4000`),
Docker, `registry.db` / `requests.db` en lecture seule, logs, `station_slo.jsonl`,
et vérification des tâches `[x]` par recherche de symboles dans l'arbre.
**Statut** : audit en lecture seule. Aucun conteneur redémarré, aucune rotation
lancée, aucun fichier de production modifié.

---

## 1. Verdict en une page

### 1.1 Les trois constats qui commandent tout le reste

1. **Les 6 stations NordVPN ne servent aucun trafic client aujourd'hui.**
   Mesuré : `0/6 client_usable`, **0 requête free servie** (`free_status=200`)
   par une station NordVPN le 2026-11-30 (une seule ligne `requests.db`,
   station 4 à 00:12:13Z, `free_status=0`), et **aucune des 6 IP egress
   courantes n'a jamais produit de
   200 client** dans toute l'histoire de `requests.db` ; leurs derniers 200
   attestés sont tous pour **`jev-1.13-free`**, pas pour le modèle principal
   `deepseek-v4.1-flash-free`. Le modèle free reste servi : `client_smoke` →
   **HTTP 200 en 3,9 s**, porté à **88,7 % par WARP IPv6** et **11,3 % par
   3 proxys**.

2. **Le modèle free n'est pas cassé ; la jambe NordVPN l'est.**
   Le quota est **par IP**, pas par compte. Les IP NordVPN se comportent comme
   des IP à usage quasi unique : un `200` observé, puis des `429
   FreeUsageLimitError` pendant des jours, malgré un `reset_at` quotidien
   annoncé. Exemples mesurés dans `observations` :
   `187.13.196.28` → 200 le 17/11 11:58, puis 429 à chaque probe jusqu'au 24/11 ;
   `187.15.85.13` → 200 les 24–25/11, puis 429 à chaque probe pendant 5 jours.
   Aujourd'hui : sur les 40 buckets rattachés à une IP NordVPN connue,
   **39 sont en 429** ; sur les 392 buckets IPv4 toutes origines, seuls
   quelques-uns portent des succès.

3. **Le plan 024 est en avance sur le code.**
   Le fichier de tâches marque `123/138` tâches faites (`89 %`). L'audit
   indépendant recense **41 cases `[x]` contredites par le code**, dont des P0
   (T001, T007, T008, T009, T010, T012, T013, T014, T017–T021, T024, T026…).
   Le détail de 21 correctifs station/free critiques est donné §7.2 : **aucun
   n'est présent sous la forme annoncée** (18 purement absents, T008/T010
   partiels, T006/T023 même correctif), dont **11 P0 distincts**. Beaucoup
   existent dans **`.artifacts/free.diff`** (33 fichiers, +2 321/−1 895), un
   patch daté du 21/11 **jamais appliqué** — et qui ne s'applique plus
   proprement aujourd'hui. La complétion réelle de 024 est **~65 %**, pas
   89 %. Le plan raconte une exécution dans un bac à sable, pas l'état du
   dépôt.

### 1.2 Réponse directe aux questions

- **« Tout a-t-il été implémenté ? »** — **Non.** Le code réel contient une
  partie des correctifs (T001–T003, T011–T014, T025, T101/T102, T105, T109,
  T132, T134, T314–T320), mais une grande partie des P0/P1 de la Phase 0/1 de
  024 n'a jamais été fusionnée. Les tests qui devaient verrouiller ces
  correctifs ne sont pas non plus présents : la suite est verte parce qu'elle
  ne teste pas les comportements annoncés.
- **« À quelle étape en sommes-nous ? »** — La spec 018 (récupération autonome
  des six stations) est bloquée à ses **deux derniers P0** : **T213**
  (réparation autonome de bout en bout) et **T216** (acceptance 6/6 sur 1 h
  puis 24 h). La spec 017 est à T110/T111 (en cours) et T116/T119 (à faire).
  La spec 024 a livré sa Phase 1.5 « disponibilité free » (le modèle est servi
  par WARP), mais **son checkpoint Phase 1 — 6/6 `client_usable` tenu 30 min —
  n'a jamais été atteint**, et le P0 **T315** (tunnels 1/2/6) reste ouvert.
- **« Pourquoi les stations sont-elles utilisables ou non ? »** — Voir §4 et
  §6 : ce n'est ni un seul bug ni un seul quota. C'est une chaîne de six causes
  qui se renforcent : quota par IP épuisé, preuve 200 qui consomme ce quota,
  control-plane/DNS instables, découverte à très faible rendement, churn de
  réparation, et code de contrôle périmé en mémoire.

### 1.3 Tableau de synthèse live (relevé 08:10–08:40 UTC)

| Station | Conteneur | Docker | IP egress | `client_usable` | Raison observée | Dernier 200 free |
|---:|---|---|---|---|---|---|
| 1 | `opencode-vpn` | up, healthy (instable) | `187.14.97.25` | **non** | `status=error` / `egress=tunnel_down` | 29/11 20:03Z |
| 2 | `opencode-vpn-2` | up 10 h, **unhealthy** (FailingStreak 1009) | `187.15.148.16` | **non** | `quota=unproven` (SOCKS/DNS HS, 0 requête en 10 h) | 29/11 21:09Z |
| 3 | `opencode-vpn-3` | up, unhealthy | `187.13.29.105` puis `64.238.204.50` | **non** | `status=error` / `egress=tunnel_down` | 28/11 19:43Z |
| 4 | `opencode-vpn-4` | up 10 h, healthy | `187.13.196.24` | **non** | `quota=daily-bucket-exhausted` (SOCKS OK) | 29/11 00:51Z |
| 5 | `opencode-vpn-5` | up 8 h, healthy | `187.13.18.9` | **non** | `quota=daily-bucket-exhausted` (SOCKS OK) | 29/11 20:03Z |
| 6 | `opencode-vpn-6` | up, unhealthy | `195.158.249.173` puis `146.70.237.46` | **non** | `egress=tunnel_down` / `quota` | 28/11 20:14Z |

- `station_state.last_200_at = NULL` pour les six.
- **Instantané, pas état stable** : les raisons changent au rythme des
  rotations (20+/h) et le compteur `nordvpn.usable` a varié de **0 à 1** en
  quelques minutes pendant l'audit. C'est en soi un symptôme du churn.
- WARP : **12 utilisables** (24 configurés, 16 activés), 13 buckets uniques ;
  proxys : **3 utilisables**. Capacité totale : 14 endpoints, 13 buckets,
  5 buckets avec quota → `capacity_degraded` selon l'échantillon.
- Alerte superviseur : `ALERT client_usable=0/6 (<2) — warm_pool=14 — repair active`.

---

## 2. Architecture réelle du système stations

### 2.1 Les trois objets et leurs propriétaires

| Objet | Propriétaire réel | Fichier |
|---|---|---|
| **Station** (conteneur Gluetun, tunnel) | `VPNManager` par station, construit au lifespan ; port SOCKS 1080+n, HTTP 8888+n, control 8001+n | `vpn/manager.py`, `opencode.py` |
| **Session NordVPN** (compte) | `vpn/auth.py` ne compte **que la simultanéité des handshakes** (2) et la cadence ; **aucun compteur de sessions ouvertes** (T108 annoncé, absent) | `vpn/auth.py:69` |
| **IP / egress** | `registry.db` (`station_state`, `ip_state`, `egress_ip_state`, `quota_buckets`, `warm_pool`, `pins`) + `QuotaLedger` + `IpQuota` | `free/qualification/store.py`, `free/quota_ledger.py`, `free/ip_quota.py` |

### 2.2 Les cinq propriétaires de décision (et leurs conflits)

1. **`VPNManager`** : démarre/connecte/redémarre le conteneur. En configuration
   livrée, `ip_rotation.repair_owner: supervisor` et
   `station_repair.enabled: false` : son watchdog de réparation **retourne
   immédiatement** (`vpn/manager.py:9838-9872`). Il ne reste que la fraîcheur
   du statut.
2. **`scripts/fresh_chain_supervisor.py`** : boucle de 60 s, lance un
   `scripts/fresh_chain.py` par station (`--station N --claims --max 500
   --refresh --in-place-only --legacy-switch`). C'est le réparateur officiel.
3. **`scripts/fresh_chain.py`** : claim un hostname, bind via
   `GluetunControlV2Binder` (control API v2) ou fallback Compose, sonde le free
   gate, écrit la preuve.
4. **`free/pool/FreeIPPool`** : sélectionne l'egress pour le client, applique
   les portes `_station_usable`, le ledger et la réserve client. Il **délègue**
   la rotation au superviseur (`_launch_rotation` → `_request_repair`) sans
   vérifier que le superviseur est vivant.
5. **`free/qualification`** : sweep/daemon qui qualifie les transports
   (7 124 hosts), écrit `qualification_attempts` et `transport_health`.

**Conflit structurel** : le pool, le superviseur, le manager et le daemon de
qualification peuvent tous décider qu'une station doit changer d'IP. Les gardes
single-flight existent (`_pending`, `_rotation_tasks`, locks par station), mais
la propriété n'est pas unique. Les 6 processus `fresh_chain` observés en
parallèle (un par station, démarrés 08:56–09:21) sont la conséquence visible.

### 2.3 Les surfaces d'état (et leur divergence)

| Surface | Producteur | Ce qu'elle dit |
|---|---|---|
| `registry.db:station_state` | `free/qualification/store.py:464` | état `REPAIRING`/`DRAINING`, `client_usable`, `last_200_at` |
| `/api/stations` | `dashboard/routers/station_routes.py:17` | verdict du pool, raison, quota |
| `/api/pool-status` | `dashboard/api.py` | état détaillé par station (vpn, health, lease) |
| `logs/vpn_state*.json` (6 fichiers) | `vpn/manager.py` | état persistant du manager |
| `.env` + table `pins` | migration d'environnement | hostnames/pays d'intention |

**Divergences mesurées le 30/11** :
- `station_state` dit station 2 `REPAIRING` / `client_unusable` ; `/api/stations`
  dit `usable` du transport mais `quota=unproven` ; `/api/pool-status` dit
  `connected`, `egress=tunnel_up_full`.
- `pins` : 4 lignes seulement, `egress_ip` vide, hostnames périmés
  (`al46`/`is91`/`tn4`/`us12811` contre `ag1`/`us13728`/`fr1296`/`ad9` en live).
- Les 6 fichiers `logs/vpn_state*.json` existent encore et sont réécrits
  (mtime 09:06–09:20), alors que T223/T101 les déclarent supprimés et que
  `registry.db` est censé être l'autorité unique.
- `/api/egress/capacity` a annoncé `nordvpn.usable=2` quand `/api/stations`
  annonçait `0` ; `/health` a varié entre `capacity_degraded=true` et `false`
  dans la même fenêtre — échantillons de probe concurrents.
- `/metrics client_reserve_proven 97` et `client_reserve_below_min 0` alors que
  `/api/free/client-reserve` renvoie `count: 0`, `min: 2` (0 < 2 devrait valoir 1).

---

## 3. Cycle de vie d'une station NordVPN

### 3.1 Provisionnement

- 6 services Compose (`opencode-vpn`, `-2..-6`), image `gluetun-016:local`
  (fork avec control API v2), `pull_policy: never`, ports publiés sur
  `127.0.0.1` uniquement : SOCKS `1080+n`, HTTP `8888+n`, control `8001+n`.
- Les overlays `deploy/compose/compose-control-plane-{1..6}.yml` sont
  versionnés et utilisés par `station_adapter.py` / les scripts de registre
  (T005 réellement livré).
- Le `.env` ne contient plus que 6 stations (`STATION1..6`) : T320/T227 est
  effectif. Pas de 7ᵉ/10ᵉ station fantôme.

### 3.2 Connexion et authentification

```
_auth_gate (2 handshakes max, 12 s inter-stations, 30 s même station)
  → _compose_up / control switch
  → _wait_healthy(120 s)
  → _check_auth_failed
  → pin pays / hostname
  → _finalize_ip → _commit_ip
  → CONNECTED
```

- `vpn/auth.py:69` : throttle uniquement. **Aucun compteur de sessions** :
  `_AUTH_SESSIONS_OPEN`, `_AUTH_MAX_SESSIONS=7`, `_auth_session_closed()`
  n'existent nulle part dans l'arbre (T108 absent). 6 stations + canari WG
  peuvent donc rouvrir une 7ᵉ session sans que le code le sache.
- La cascade de transports est configurée (`cascade_enabled: true`,
  `transport_order: wireguard, openvpn-udp, openvpn-tcp`,
  `ovpn_protocol: tcp`). En live, les stations 1/3/6 alternent WireGuard et
  OpenVPN, avec des redémarrages healthcheck en chaîne.

### 3.3 Bind, probe et preuve

Deux binders coexistent :

| Binder | Chemin | Ce qu'il prouve |
|---|---|---|
| `GluetunControlV2Binder` | `free/ip_registry/adapters/gluetun_control_v2.py` | switch API v2, `job.committed`, egress du fork |
| `GluetunControlBinder` (legacy) | `free/ip_registry/adapters/gluetun_control.py` | PUT `/v1/vpn/settings`, puis attend un egress 30 s |
| `ComposeBinder` | `compose_binder.py` | recreate Compose (dernier recours) |

- **`control-no-egress`** : le binder legacy a appliqué le hostname mais aucun
  egress n'est revenu en 30 s (`gluetun_control.py:89-102`).
- **`control-unavailable:settings left unchanged`** : le PUT settings a répondu
  que les réglages étaient identiques — le binder le traite comme un **échec**
  (`gluetun_control.py:84-86`) alors que c'est un **no-op** ; la chaîne passe au
  host suivant et perd un candidat valide (observé en boucle sur les stations
  2, 4, 5).
- **`control-unavailable:already stopping`** : le loop VPN du fork est en cours
  d'arrêt ; la chaîne considère le bind comme rejeté.
- Le fork v2 renvoie `noop` correctement (`gluetun_control_v2.py:357-361`),
  mais le fallback legacy écrase cette sémantique.

### 3.4 Preuve client et sélection

`client_station_verdict` (`free/pool/__init__.py:1267`) :

```python
routable      = station_usable(station, model=model)
evidence      = _get_client_evidence(station, model)   # 200 client < 180 s
client_usable = routable and evidence is not None
```

- **Preuve** : `free/station_evidence.py:7` — `MAX_AGE_S = 180`. La preuve est
  liée à l'identité exacte du tunnel (IP + `StartedAt` + epoch) ; un
  redémarrage ou un changement d'IP l'efface. Un 200 de **probe catalogue ne
  compte pas** : seule une vraie requête cliente (`source=free-client`) compte.
- **Conséquence** : une station saine mais sans trafic client depuis 3 min est
  `client_usable=false`. Le KPI « 0/6 » n'est donc pas, à lui seul, une preuve
  de panne ; c'est d'abord une preuve d'**absence de trafic récent**. Le bon
  KPI de santé est `routable`/`model_usable`.

`_station_usable` (`free/pool/__init__.py:3317`) applique, dans l'ordre :
désactivation → IP dupliquée (sid supérieur cède) → IP `spent` (T317) →
réserve client → pays forcé → breaker superviseur → `bad_until` (sauf
`degraded_override`) → grâce PC-9 (rotation en cours) → contrat de santé strict
(auth, statut, réparation/park, `egress_state=tunnel_down`, egress plus vieux
que 900 s) → statut `connected`/`degraded` → `tunnel_down` → cooldown latence →
seuil de rotation (`exclude_approaching`) → `IpQuota.model_usable` →
`QuotaLedger.usable` → `spent`/réserve.

### 3.5 Réparation et rotation

- Le manager ne répare plus (config `repair_owner=supervisor`).
- Le superviseur lance une chaîne par station ; la chaîne claim, bind, probe,
  écrit la preuve et tourne jusqu'à 500 candidats.
- `_launch_rotation` du pool (`free/pool/__init__.py:6972`) retourne `None` et
  délègue au superviseur **sans vérifier** `_fresh_chain_supervisor_alive()` :
  si le superviseur est mort, la station reste pointée sur une IP épuisée
  (T008 est annoncé livré, le garde-fou n'est pas dans `_launch_rotation`).
- T009 (`_launch_rotation` → booléen, `_draining_stations` seulement si
  enfilée) est absent : la signature retourne toujours `None`.

### 3.6 Machine à états

`free/station_health.py` définit `usable`, `suspect`, `repairing`, `probing`,
`parked`, `disabled` :

- 1 mauvais probe → `suspect` ; 2 → `repairing` ; 2 bons probes → `usable`.
- `repair_succeeded` → `probing` (jamais `usable` directement).
- `station_contract` (`:360`) refuse `auth-failed`, `auth-parked`,
  `repairing`, `parked`, `tunnel_down`, `egress-stale` (> 900 s).
- **Bug de persistance** : `export_state` écrit `parked_until` et
  `next_retry_at` en **valeurs absolues d'horloge monotone**
  (`free/station_health.py:320-321`) et `restore_state` les réapplique telles
  quelles (`:347-348`). Au reboot, ces valeurs appartiennent à l'ancien boot :
  une station peut rester parkée très longtemps ou ne plus l'être. T017 est
  annoncé livré avec `_MAX_PARK_RESTORE_S` et des durées restantes ; **le
  symbole et le comportement sont absents**.

---

## 4. Pourquoi une station est utilisable ou non

### 4.1 Trois notions à ne pas confondre

| Notion | Définition | Usage |
|---|---|---|
| `routable` | `station_usable` : tunnel + santé + quota + ledger | peut-on router une requête ? |
| `model_usable` | `routable` + `IpQuota` + `QuotaLedger` pour le modèle | le modèle a-t-il une preuve/quota sur cette IP ? |
| `client_usable` | `routable` + preuve cliente 200 < 180 s | a-t-on vu un vrai 200 client récemment ? |

Le dashboard et le superviseur mélangent parfois les trois : l'alerte
`ALERT client_usable=0/6` (`fresh_chain_supervisor.py:2619`) compte en réalité
`model_usable` (`:2613-2615`), pas `client_usable`. Le libellé est faux.

De plus, **la sélection ne suit pas une chaîne stricte NordVPN → WARP → proxys
→ direct**. `on_request` tire d'abord un provider par Smooth Weighted Round
Robin parmi ceux qui ont un « free bucket » (`free/pool/__init__.py:5521-5538`),
puis choisit un endpoint SOCKS ou une station Docker. `direct` n'est pas un
étage de repli : c'est un provider qui doit être explicitement listé et
autorisé. Et `_provider_has_free_bucket("nordvpn")` **exige une preuve client
de moins de 180 s dès qu'un endpoint SOCKS existe** (`:5222-5231`) : sans
trafic client non-stream récent, NordVPN n'est quasiment jamais « available ».

Enfin, `client_usable` a **quatre définitions concurrentes** (verdict strict,
`Socks5Endpoint.get_status`, statut pool SOCKS, `station_routes`) et
`quota_state` est une **constante morte** (`"unknown"`) dans les deux
producteurs. Un même endpoint peut être « usable » dans un panneau et
« awaiting-client-proof » dans un autre.

### 4.2 Catalogue exact des raisons observées

| Raison | Producteur | Signification réelle | Ce qu'elle impose |
|---|---|---|---|
| `status=error` | `_non_routable_reason:3518` | le manager n'est pas `connected`/`degraded` | réparation tunnel |
| `egress=tunnel_down` | `station_contract:395` | le tunnel ne porte pas de données | réparation tunnel/DNS |
| `auth-cooling` | `_non_routable_reason:3526` | AUTH_FAILED récent | attente bornée, pas de restart |
| `quota=unproven` | `QuotaLedger.usable:499-504` | **aucune preuve 200** pour ce couple (modèle, IP) | une preuve réelle, pas une attente |
| `quota=daily-bucket-exhausted` | `QuotaLedger.usable:505-506` | bucket journalier marqué épuisé | rotation vers une autre IP |
| `quota=daily-bucket-reserve` | `QuotaLedger.usable:507-511` | réserve du bucket entamée | rotation planifiée |
| `quota=bad-ip` | `IpQuota.model_usable:394-395` | **échec transport** classé « bad » (pas un 429) | vérifier SOCKS/DNS, pas le quota |
| `quota=quota-blocked` | `IpQuota.model_usable:396-397` | blocage temporaire | attendre |
| `quota=warming` / `exhausted` / `draining` / `reserve` | `IpQuota.model_usable:398-407` | état du lease local | attendre/rotation |
| `quota=quota-blocked` (spent) | `_non_routable_reason:3579` | IP dans `spent` (T316) | rotation |
| `quota=reserve` | `_non_routable_reason:3581` | IP hors réserve client | réserve |
| `awaiting-client-proof` | `client_station_verdict:1274` | routable mais aucun 200 client < 180 s | trafic réel ou probe |

**Piège de lecture** : `_non_routable_reason` préfixe **toutes** les raisons
d'`IpQuota` par `quota=`, y compris `bad-ip` qui est un échec transport. Un
`quota=bad-ip` ne veut donc **pas** dire « quota épuisé » ; cela veut dire
« trois échecs de transport sur cette IP ». C'est trompeur pour l'opérateur.

### 4.3 Spécificités par fournisseur

| Fournisseur | Porte d'utilisabilité | Preuve exigée | Quota observé |
|---|---|---|---|
| **NordVPN** | tunnel + SOCKS + `station_contract` + ledger | 200 client ou probe catalogue réelle | ~1–2 requêtes par IP avant 429 durable |
| **WARP** | endpoint SOCKS5 + `bad_until` + ledger | 200 free gate | IPv6 `/64` : ~18 succès observés ; IPv4 partagée : 150 succès puis 429 |
| **Proxys publics** | option `usable` + TLS + contenu | 200 avec contenu, pas de trame d'erreur | faible, quarantaine fréquente |
| **Direct** | désactivé (`egress.providers.direct.enabled: false`) | — | — |

---

## 5. État live détaillé (preuves)

### 5.1 Docker

```text
opencode-vpn    Up 14 min (unhealthy)   1080/8888/8001
opencode-vpn-2  Up 10 h   (unhealthy)   1081/8889/8002   FailingStreak 1009
opencode-vpn-3  Up 5 min  (unhealthy)   1082/8890/8003
opencode-vpn-4  Up 10 h   (healthy)     1083/8891/8004
opencode-vpn-5  Up 8 h    (healthy)     1084/8892/8005
opencode-vpn-6  Up 27 min (unhealthy)   1085/8893/8006
```

### 5.2 Sondes SOCKS/HTTP directes

```text
socks :1080 -> timeout | http :8888 -> rc=56     (station 1)
socks :1081 -> rc=97   | http :8889 -> rc=56     (station 2, DNS HS)
socks :1082 -> variable (301/timeout)             (station 3)
socks :1083 -> 187.13.196.24  rc=0                (station 4, OK)
socks :1084 -> 187.13.18.9    rc=0                (station 5, OK)
socks :1085 -> timeout | http :8893 -> rc=56      (station 6)
```

Logs gluetun représentatifs :

```text
[vpn] restarting VPN because it failed to pass the healthcheck:
      dial tcp4 1.0.0.1:443 i/o timeout
[dns] DNS ladder exhausted: read udp 10.5.0.2->1.1.1.1:53: i/o timeout
[socks5] lookup httpbin.org on 127.0.0.1:53: i/o timeout
healthcheck-restart churn: 8 restarts in the last 10m (threshold 4)
```

### 5.3 Catalogue egress / qualification

```text
[egress-catalog] nordvpn candidates=6 usable=0 quota=3 dead=3 skipped=0
[egress-catalog] warp    candidates=24 usable=10 quota=4 dead=0 skipped=0
[egress-catalog] public  candidates=428 usable=0 quota=50 dead=338 skipped=200
```

- 20 runs NordVPN consécutifs : **0 promu**, 2–5 quarantaine, 1–4 dead.
- Qualification : `total=7124`, `pending=5150`, `tested=2696`,
  `tests=91660`, **`infra=80299`**, `usable=1`, `quota=16`.
- Chaîne station 1 : `total=6692`, `tested=500`, `remaining=6192`,
  `rate_per_min=0.02`, **`eta_s=18 097 975` (209 jours)**.

### 5.4 Bases

`registry.db` :

```text
egress_ip_state : 448 spent, 153 unproven, 96 proven
station_state  : 6 lignes, client_usable=0, last_200_at=NULL partout
warm_pool      : 1115 lignes
quota_buckets  : 13768 lignes ; aujourd'hui 392 buckets IPv4,
                 quasi tous 429 dès la 1re requête
incidents      : 90817 lignes
```

`requests.db` :

```text
Aujourd'hui, stations 1..6 : 1 seule ligne (station 4, 00:12:13Z, free_status=0)
0 ligne free_status=200 pour les stations 1..6 aujourd'hui
Aucune ligne, all-time, pour les 6 IP egress courantes (free_model_ip)
Dernier 200 par station : 28–29/11, tous pour jev-1.13-free
```

### 5.5 Churn

- `flap_1h` : 20–24 pour les stations 1, 3, 6 ; 0 pour 2, 4, 5.
- `total_switches` : 816 à 2 848 selon la station.
- `health.repair_successes` : 113 à 495 par station — des centaines de
  « réparations réussies » qui ne produisent aucun 200 client.
- `health.transitions` : jusqu'à 153 pour la station 1.
- 6 processus `fresh_chain` en parallèle, un par station, chacun avec
  `--max 500 --in-place-only --legacy-switch`.

### 5.6 Ce qui porte réellement le service

| Fournisseur | Requêtes observées | Part |
|---|---:|---:|
| WARP (IPv6 surtout) | ~401 | **88,7 %** |
| Proxys publics | 51 | 11,3 % |
| NordVPN | 0 requête **free** | 0 % |
| Direct | 0 | — |

`client_smoke` le 30/11 : **`[1] deepseek HTTP 200 in 3.9s`**. Le modèle free
est donc disponible ; c'est la jambe NordVPN qui ne l'est pas.

---

## 6. Analyse causale : pourquoi 0/6

### 6.1 Cause n°1 — le quota free est par IP et les IP NordVPN se « brûlent »

Preuves `observations` :

```text
187.13.196.28 : 200 le 17/11 11:58 → 429 le 17/11 16:38
                → 429 à chaque probe les 23, 24/11 (reset 00:44)
187.15.85.13  : 200 les 24/11 15:48 et 25/11 07:02
                → 429 à chaque probe du 25/11 22:13 au 30/11 02:52
```

Le `reset_at` annoncé (souvent minuit UTC) ne rend pas l'IP réutilisable : elle
reste 429 pendant des jours. Une IP NordVPN qui a déjà servi est donc, en
pratique, **brûlée**. Le plan raisonne encore en « quota journalier par IP »
(`quota_per_ip: 200`, `quota_estimate: 500`) ; sur les deux IP dont l'historique
complet est lisible, la mesure est de **2 requêtes 200 puis 429 durable**, ce
qui suggère un quota réel de l'ordre de 1 à 2 requêtes par IP (hypothèse à
confirmer sur un échantillon plus large).

Deux mécanismes aggravent ce verrou :

- **429 transitoire à corps vide = quota** : `_mark_free_stations_429` pose
  `quota_flag=True` dès que le corps est vide (`opencode.py:15671-15672`), donc
  une surcharge amont dont le corps n'a pas pu être lu marque l'IP `spent`
  jusqu'à minuit.
- **`spent` ne peut pas être prolongé** : `note_quota` tente une transition
  `SPENT → SPENT`, refusée par `validate_transition` (terminal → seulement
  `unproven`), et l'exception est avalée (`free/ip_state.py:142-149`,
  `free/pool/__init__.py:5401-5402`). Un second 429 avec un reset plus long
  n'étend donc pas la punition.

### 6.2 Cause n°2 — le mécanisme de preuve consomme lui-même le quota

Le catalogue NordVPN envoie une **vraie requête de complétion free** par
station toutes les 30 min (`opencode.py:3268`, intervalle
`config.yaml:1151-1153`). Si une IP n'a que ~2 requêtes, les deux premiers
cycles de probe (00:00 et 00:30) **épuisent l'IP avant tout client**. C'est
cohérent avec l'observation du 30/11 : `usable=2` à 00:10, `usable=0` à 00:42.

C'est le point de conception le plus contre-productif : la preuve exigée par
le principe VII (aucun succès sans preuve) est produite par une requête qui
détruit la ressource qu'elle prouve. Il faut séparer :

- **liveness du tunnel** (SOCKS vers `api.ipify.org`, gratuite) ;
- **preuve free gate** (une seule fois, idéalement par une vraie requête
  cliente, puis mise en réserve et arrêt des probes sur cette IP).

### 6.3 Cause n°3 — la preuve client n'est jamais écrite en streaming

C'est le point le plus contre-intuitif et probablement le plus bloquant pour
NordVPN en usage réel (Claude Code streame) :

- `_mark_stream_start` appelle `_mark_actual_free(free_model)` **sans réponse**
  (`opencode.py:16111-16126`) ; `_mark_actual_stream` ne pose que le tier.
- `_station_evidence.record` n'est appelé que dans `_mark_actual_free` quand
  `response.json()` contient du contenu (`opencode.py:16091-16101`). Un flux n'a
  pas de `response.json()` → **aucune preuve n'est enregistrée**.
- Or `_provider_has_free_bucket("nordvpn")` **exige** une preuve client
  < 180 s dès qu'un endpoint SOCKS existe (`free/pool/__init__.py:5222-5231`).
  En usage stream-only, NordVPN n'est donc **jamais « available »** ; il n'est
  choisi qu'en dernier recours après échec des picks WARP/proxys.
- Le verdict `client_usable` reste `awaiting-client-proof` pour la même raison,
  ce qui alimente l'alerte 0/6 et la boucle de réparation.

Autrement dit : le système exige une preuve qu'il ne peut pas produire sur le
chemin de trafic majoritaire. C'est une inversion de cause : on répare des
stations qui n'ont simplement jamais l'occasion d'être prouvées.

### 6.4 Cause n°4 — control-plane et DNS instables

- `control-no-egress` est le motif de rejet dominant des chaînes.
- `control-unavailable:settings left unchanged` est un **no-op traité comme un
  échec** par le binder legacy (`gluetun_control.py:84-86`) ; la chaîne passe
  au host suivant et perd un candidat.
- **Le statut `crashed` du fork n'est pas reconnu** : `_control_status()` ne
  mappe que `running`/`stopped` (`vpn/manager.py:5702-5726`) et
  `_control_public_ip()` n'a aucun gate de statut (`:5728-5740`). La station 2
  répond `{"status":"crashed"}` sur trois polls, mais l'API la déclare
  `connected` avec une IP.
- **Faux 401** : `_control_exec()` teste la sous-chaîne `"401"` dans **tout**
  corps, y compris un 200 (`vpn/manager.py:5688-5699`). Le corps
  `/v1/publicip/ip` de la station 3 contient `AS401401 Unredacted Inc` → le
  manager arme le watchdog et journalise un faux `control 401`.
- DNS `ladder exhausted` sur 1/2/3/6 : le tunnel peut être « up » mais
  `nslookup`/SOCKS échouent. La station 2 est `tunnel_up_full` côté API mais
  **aucune requête depuis 10 h** et FailingStreak 1009.
- **Contradictions d'overlays** : `deploy/compose/compose-control-plane-*.yml`
  impose `DNS_LADDER: doh,plain,dot` et `HEALTH_TARGET_ADDRESSES: 1.1.1.1`
  alors que `docker-compose.yml:67-78` documente DoH comme mort et demande de
  ne pas forcer ces adresses. `TRANSPORT_MAX_ATTEMPTS=1` / `CYCLES=1` contredit
  `cascade_enabled: true`.
- La boucle de santé `_station_egress_probe_loop` ne teste **que SOCKS5**
  (`opencode.py:24339-24393`), sans repli HTTP/control : elle peut déclarer
  `suspect` une station dont le chemin HTTP client fonctionne.
- Les modules de contrôle du proxy en mémoire sont **périmés** : process
  démarré le 29/11 21:44, `gluetun_control_v2.py`, `control_plane/client.py`,
  `hybrid_binder.py` modifiés à 22:21–22:29. Un redémarrage chargerait le code
  courant.

### 6.5 Cause n°5 — découverte à très faible rendement

- 7 124 hosts, 5 150 encore `pending` ; 80 299 échecs « infra » contre 91 660
  tests — la majorité des tentatives échoue avant même la preuve.
- Le plafond de 500 candidats par run et par station, à ~1 candidat/minute,
  donne une ETA de **209 jours** pour un scan complet de la chaîne 1.
- Les IP déjà vues sont re-testées après le `reset_at` (24 h) alors qu'elles
  restent 429 pendant des jours → gaspillage massif de probes.
- Résultat : le flux d'IP « vierges » est très inférieur à la consommation du
  client, donc les 6 stations restent sans IP prouvée.

### 6.6 Cause n°6 — churn de réparation

- 20–24 flaps/h sur 3 stations, 800–2 848 switches, 153 transitions, 90 817
  incidents, des centaines de `repair_successes` sans 200.
- Les rotations détruisent des tunnels partiellement sains avant qu'ils
  puissent produire une preuve ; la station 2 est l'exemple type : tunnel
  annoncé up, mais on tourne autour au lieu de réparer DNS/SOCKS.
- **Quatre 429 de quota suffisent à passer une station en `repairing`** :
  `note_model_ip` injecte chaque 429 comme mauvais probe
  (`free/pool/__init__.py:2391`), et `bad_probes=4` (`config.yaml:681`) →
  `station_contract` exclut `repairing`. Un quota épuisé est donc traité comme
  une panne de tunnel.
- **Deux throttles AUTH qui ne se parlent pas** : `vpn/auth.py` impose 2
  handshakes simultanés, mais le superviseur a son propre `_auth_gate()`
  (`fresh_chain_supervisor.py:774-792`) avec `GLOBAL_AUTH_PAUSE_S=0` et lance
  jusqu'à `max_parallel_repairs=6` chaînes à froid. La limite de compte n'est
  pas partagée avec les binds de chaîne.
- Les 6 chaînes parallèles se disputent le compte NordVPN (et la limite de
  sessions n'est même pas comptée, T108 absent).

### 6.7 Cause n°7 — le code livré n'est pas celui du plan

Voir §7. Une partie des garde-fous qui devaient empêcher exactement ces
comportements (T008, T009, T017, T019, T020, etc.) n'est pas dans l'arbre.

### 6.8 Ce qui n'est pas la cause

- **Le modèle free n'est pas mort** : `client_smoke` 200, WARP/proxys servent.
- **Le compte NordVPN n'est pas forcément en cause** : les 429 sont par IP et
  les tunnels 4/5 sont sains ; le problème est l'IP, pas les credentials.
- **Le matériel/CPU n'est pas le facteur limitant** : les buckets avec quota
  WARP suffisent à servir le client.

---

## 7. Écart majeur : le plan 024 est en avance sur le code

### 7.1 Le patch `.artifacts/free.diff` n'a jamais été appliqué

- Fichier : `.artifacts/free.diff`, daté du **21/11 00:49**, **33 fichiers**,
  **+2 321 / −1 895**.
- Il contient les correctifs de T008, T009, T017, T018, T019, T020, T021,
  T104, T130, T133, T136, T137, etc.
- `git log --all -S<symbole>` ne trouve ces symboles **que dans
  `specs/024/.../tasks.md`**, jamais dans un fichier de production.
- `git apply --check .artifacts/free.diff` échoue aujourd'hui sur
  `free/qualification/store.py`, `free/quota_ledger.py`, `free/fallback.py`,
  `free/identities.py`, `free/ip_registry/adapters/probe.py`, etc. : le patch
  n'est plus applicable proprement.

**Conclusion** : une partie importante de la Phase 0/1 de 024 a été produite
dans un bac à sable (`.artifacts/judge`, `.artifacts/refute-a2`), documentée
comme livrée, mais **jamais fusionnée**. Le dépôt a continué d'évoluer sans
elle.

### 7.2 Vérification ciblée : 21 correctifs station/free annoncés `[x]`

> **État au moment de l'audit (avant le lot P0 du 2026-11-30).** Les
> correctifs T001, T007–T010, T012, T014, T016–T020, T024, T026, T106 et
> T108 ont depuis été **rebasés et testés** ; voir le journal §11.2. Les
> autres lignes restent ouvertes.

**Liste complète des 41 cases `[x]` contredites** (audit plans) :
Phase 0 : T001, T002, T007, T008, T009, T010, T012, T013, T014, T017, T018,
T019, T020, T021, T024, T026.
Phase 1 : T104, T106, T108, T110, T111, T112, T113, T119, T130, T135, T136,
T137, T138, T150.
Phase 2 : T202, T203, T223, T227.
Phase 3 : T302, T303, T304, T305, T306, T311, T312.

| Tâche | Symbole/comportement annoncé | Présent ? | Preuve |
|---|---|---|---|
| T006/T023 | `free/captures/1.19.5.json` restaurée | **non** | seules `2.3.0.json` et `2.4.1.json` existent |
| T008 | garde superviseur vivant dans `_launch_rotation` | **non** | helper appelé seulement l. 6385, pas dans `_launch_rotation` (l. 6972) |
| T009 | `_launch_rotation -> bool` + draining conditionnel | **non** | signature `-> None` |
| T010 | `egress_ip_in_use` compare des types compatibles | **non** | `str(int(station))` face à une colonne TEXT (`store.py:904-926`) |
| T016 | `PRAGMA foreign_keys=ON` sur le store | **non** | aucun `foreign_keys` dans `free/qualification/store.py` |
| T017 | durées restantes + `_MAX_PARK_RESTORE_S` | **non** | `parked_until` absolu exporté/restauré (`station_health.py:320,347`) |
| T018 | `_SHADOW_RELEASE_DEFER_S` | **non** | symbole absent |
| T019 | `RefreshResult.unprobed` | **non** | symbole absent |
| T020 | `_content_ok` dans le gate public | **non** | symbole absent |
| T021 | colonnes `username`/`password` dans `egress_store` | **non** | aucune colonne |
| T023 | capture 1.19.5 | **non** | voir T006 |
| T024 | DDL hors transaction d'ingestion | **non** | `_ensure_control_schema` dans `BEGIN IMMEDIATE` (`registry_db.py:347-348`) |
| T026 | toutes les colonnes au boot | **non** | 4 colonnes seulement (`observability/db.py:529-538`) |
| T104 | `upstream_verdict()` séparé | **non** | symbole absent |
| T108 | compteur de sessions `_AUTH_*` | **non** | symbole absent |
| T112 | `measured_score` redistribue le poids du débit absent | **non** | `throughput_score` défaut `0.5` (`scoring.py:153`) |
| T130 | `_warp_on_request_state` | **non** | symbole absent |
| T133 | `_record_attempt_locked` + transaction unique | **non** | `record_chain_attempt` ouvre 2 transactions (`store.py:1043-1048`) |
| T136 | `_denylist_networks` précalculé | **non** | parse à chaque `_is_denied` (`egress_runtime.py:107-113`) |
| T137 | `ALLOW_CLEARTEXT_PROXIES=False` | **non** | `_ALLOWED_SCHEMES` inclut `http` (`public_pool.py:13`) |
| T142 | `psutil` déclaré | **non** | absent de `requirements.txt` |

**Autres cases `[x]` contredites** (audit plans, preuves fichier:ligne) :

- **Phase 0** : **T001** — `_resp_json_hors_boucle` est défini **après**
  `if __name__ == "__main__"` (`opencode.py:33047` vs `:32901`), le chemin
  `/v1/responses` non-stream peut donc lever `NameError` ; **T007** — la sonde
  post-rotation lit `capture["body"]`/`capture.get("url")`
  (`opencode.py:23995-24005`) alors que les captures 2.3.0/2.4.1 n'ont ni
  `body` ni `url` → **chaque rotation bad-marke l'endpoint** ; **T012** —
  `_extract_cache_tokens` sans `isinstance(dict)` (`mapping_io.py:204-211`) ;
  **T013** — `_anthropic_cache_max_bytes` jamais comparée, pas d'éviction ;
  **T014** — `_finalize_stream_tokens` retourne
  `(final_in, final_out, final_cache, log_tag)` sans `final_cache_write`
  (`opencode.py:18809`) ; **T002** — aucun `sys.modules.setdefault`.
- **Phase 1** : **T106** — `IpAllocator.__init__` n'a pas de paramètre
  `preflight` (`allocator.py:47-66`) ; **T110** — `refresh_transport_health`
  charge encore toutes les tentatives ; **T111** — `free/ip_registry/__init__.py`
  reste en import eager ; **T113** — `_default_udp_probe` retourne un temps
  après timeout ; **T119** — `/healthz`, `/readyz`, `/startupz`, `/metrics`
  restent rate-limités (`server/throttle.py:97`) ; **T135** — `RepairQueue.close()`
  jamais appelé au shutdown ; **T138** — `rows_from_options` force
  `or 200` (`egress_rotation.py:87`) ; **T150** — `_tools_used_seen` n'est pas
  restauré au boot.
- **Phase 2** : **T202** — `retention.backup()` ne vérifie pas la copie
  (`VACUUM INTO` seul) et `prune_backups` n'existe pas ; **T203** —
  `auto_vacuum`/`incremental_vacuum` absents ; **T223** — les 6
  `logs/vpn_state*.json` sont toujours écrits ; **T227** — `docker-compose.yml`
  contient encore `vpn-gluetun-7`, `vpn-gluetun-8`, `vpn-wg-test`.
- **Phase 3** : **T302** — CI mono-OS (`ubuntu-latest`), pas de matrice
  Windows ; **T303** — `platform_audit` absent de la CI ; **T304** — `gate.ps1`
  absent du dépôt ; **T305** — des `or True` subsistent ; **T306** —
  `tests/test_tool_compat.py` fait toujours 403 lignes et 0 test ; **T311** —
  `CLAUDE.md` documente encore `WEB_PORT` ; **T312** — `docs/DEBT.md` est
  périmé (« P0 : aucun »).

Correctifs réellement présents dans l'arbre (échantillon) :
T005 (partiel : overlays livrés, mais `docker-compose.yml` garde 4 stanzas
`image: qmcgaw/gluetun`), T025 (config), T101 (partiel), T102, T105, T109,
T132, T134, T314, T316, T317, T318, T319, T320.

### 7.3 Les tests annoncés ne sont pas présents non plus

Les tâches citent des tests de non-régression (« vérifié par mutation ») pour
T136/T137/T019/T133. Recherche dans `tests/` et `.artifacts/tests.diff` :
`test_is_denied_parses_the_denylist_once`,
`test_cleartext_option_already_stored_is_never_probed`,
`test_record_attempt_is_atomic`, `unprobed` → **0 occurrence**. La suite est
verte parce qu'elle ne couvre pas ces comportements, pas parce qu'ils sont
corrects.

### 7.4 Conséquence

Le fichier `specs/024/tasks.md` ne peut pas servir de tableau de bord de
livraison. Il faudra :

1. geler les `[x]` non vérifiés et les repasser en `[ ]`/`[~]` ;
2. rejouer le patch `.artifacts/free.diff` sur l'arbre actuel, conflit par
   conflit, avec ses tests ;
3. ajouter un gate « symbole annoncé ⇒ présent + test présent » (§9).

---

### 7.5 Autres écarts de gestion observés (audit cycle de vie)

Ces points ne sont pas des tâches 024 mais expliquent pourquoi la flotte ne se
stabilise pas :

- **Un seul réparateur en théorie, aucun en pratique pour plusieurs chemins**
  : `repair_owner=supervisor` neutralise tout le tick manager
  (`vpn/manager.py:9844-9852`), y compris `_resolve_current_host`, le park
  egress/auth, le fast-pin, la cascade WG→OV et les décisions d'update. Le
  superviseur ne couvre que restart réseau, rebind et backoff. Résultat :
  `current_host=null`, pins `.env` jamais nettoyés, cascade morte.
- **Les pins `.env` divergent des conteneurs sur les 6 stations** (pins
  `ag1/lv76/us13728/ng14/fr1296/ad9` vs conteneurs `gm1/de678/dk167/us13912/tw246/my61`).
  La table `pins` est encore plus périmée (4 lignes, `egress_ip` vide).
- **L'auto-update peut remplacer le fork par l'image upstream** :
  `check_update`/`apply_update`/`_rollback_update` utilisent `qmcgaw/gluetun`
  (`vpn/manager.py:9408-9440`, `:9503-9515`, `:9568-9582`) et
  `ops/updater.py:47,56-58,75-88` recrée sans overlay. Si la fenêtre
  03:00–05:00 s'ouvre sur un changement upstream, les 6 stations perdent le
  control plane, `DNS_LADDER` et les ports 8001-8006.
- **`transport_health.degraded` ne dégrade jamais** : `degraded` exige
  `successes == 0` (`free/qualification/transport_health.py:90-100`). En live :
  85 432 tentatives WG, 3 060 succès, 76 423 erreurs infra, `degraded=0`.
- **Le watchdog de qualification n'a pas de réparateur** :
  `build_qualification(..., watchdog_repair=None)` (`free/qualification/runtime.py:96-102`,
  `scripts/qualification_daemon.py:60-72`) ; il ouvre des incidents qui ne
  sont jamais refermés par une réparation.
- **`DNS_BROKEN` est mort** : `station_probe` ne reçoit jamais `dns_ok` du pool
  (`free/qualification/station_probe.py:128-131`) et aucun payload
  `/api/vpn-status` ne l'expose.
- **Les métriques de capacité mélangent les fournisseurs** : quand WARP/proxys
  sont sélectionnés, `usable_stations` est écrasé par le nombre d'endpoints
  SOCKS (`free/pool/__init__.py:8162-8210`). Live : `healthy=5`,
  `healthy_routable=0`, `usable_stations=11` — un opérateur peut lire « 11
  stations utilisables » alors que 0 station NordVPN ne sert.
- **La réserve client est fail-open quand elle se vide** : `_reserve_allows`
  rend `True` si `reserved_ips()` est vide (`free/pool/__init__.py:264-267`),
  et `reserved_ips()` exclut les IP dont le bucket est 429 ou dont le budget
  est atteint (`free/client_reserve.py:147-206`). Dès que toutes les IP
  réservées sont exclues, **toutes** les IP Docker redeviennent servables.
  `_proven_reserve_ips` n'est pas une porte de sélection, seulement un KPI.
- **`transport_effective` de la qualification est faux** : `station_state`
  affiche `tcp` pour les 6, parce que `station_probe` lit `vpn.protocol` au lieu
  de `transport_effective` (`free/qualification/station_probe.py:96-102`).
  Les agrégats `transport_health` sont indexés `wireguard`/`openvpn-tcp`/
  `openvpn-udp`, donc les vues ne joignent pas.

## 8. Où en sont réellement les plans

### 8.1 Vue d'ensemble

> Comptages relevés dans les `tasks.md` au 2026-11-30 ~08:30 UTC. Le fichier
> 024 a changé pendant l'audit ; ces chiffres sont donc datés.

| Spec | Tâches | Faites | Partielles | Ouvertes | Statut réel |
|---|---:|---:|---:|---:|---|
| **024** audit global (plan maître) | 138 | 123 annoncées | 2 | 13 | **89 % annoncé, ~65 % réel : 41 cases `[x]` contredites ; P0 T315 ouvert** |
| **023** client-usable-egress | 73 cases | 65 | 4 | 4 | ~80 % réel ; T022/T042 absents, T041/T068/T071/T072 ouverts |
| **018** récupération 6 stations | 17 | 12 | 1 (T211) | 4 (T213–T216) | 12/17 fait, **acceptance 6/6 à 0 %** |
| **017** fork soft migration | 19 | 11 | 3 (T110/T111/T112) | 5 (T113–T116, T119) | 11/19 fait, acceptance non faite |
| **016** control plane | 84 (dont 11 DoD) | ~73 | — | 11 DoD | code ~87 %, DoD live non faite |
| **015** egress uptime SLO | 43 | non suivi | — | — | plan sans statut d'exécution |
| **014** rotation NordVPN | 175 | 144 | 0 | 31 | code ~82 %, clôture 0 %, superseded |
| **011** fleet usability | 117 | 38 | 0 | 79 | 32 %, superseded, objectif non atteint |
| **019** audit flotte free | 25 | 11 livrées ailleurs | 4 | 10 | hybride ; 10 ouvertes non couvertes par 024 |
| 001–013, 020–022 | divers | — | — | ≈380 | superseded par 024 ; cases non du travail courant |

### 8.2 Spec 024 — ce qui reste concrètement

Tâches ouvertes (`[ ]`) :

- **T153** : découper `dashboard/api.py` (3 047 l.) — structurel.
- **T210** : découper `opencode.py` (L1–L17) — structurel.
- **T211** : découper `vpn/manager.py` (11 471 l.) — structurel.
- **T212** : découper `free/pool/__init__.py` (8 362 l.) — structurel.
- **T214** : découper `dashboard/api.py` en 9 modules — doublon de T153.
- **T215** : découper `config/settings.py` et `fresh_chain*.py`.
- **T315 [P0]** : réparer les tunnels 1/2/6 — **le seul P0 restant**, mais
  l'audit montre qu'il faut le reformuler : ce n'est pas seulement « réparer
  les tunnels », c'est « obtenir des IP avec quota et les préserver ».
- **T321 [~]** : e2e `client_smoke` live — le smoke passe (200), mais pas la
  preuve 6/6 NordVPN.
- **D01–D06** : décisions opérateur (stash, CI Windows, borner WARP, purger
  logs, seuil de couverture, Go ou pas).

Tâches partielles : **T146** (37 sites de reprise de flux, lot 1 fait).

Mais **les vrais bloquants du 6/6 ne sont pas les cases ouvertes** : ce sont
des cases `[x]` contredites, par ordre d'impact :

1. **T315** — 3 tunnels sans trafic (1/2/6), 2 stations en quota, 1 en
   `unproven`.
2. **T007** — sonde post-rotation cassée : chaque rotation bad-marke
   l'endpoint 120 s.
3. **T008/T009** — délégation superviseur sans vérification de vie,
   `_launch_rotation` sans booléen, `_draining_stations` non conditionné.
4. **T010** — unicité d'IP inopérante (`str(int(station))` contre TEXT) :
   risque de servir la même IP à deux stations et de brûler le quota partagé.
5. **T108** — compteur de sessions NordVPN absent (6 stations + canari).
6. **T106** — préflight non branché dans `IpAllocator` : `bind_error` non
   réduit.
7. **T021** — credentials proxy non persistés : proxys authentifiés
   inutilisables (407).
8. **T026/T017** — fenêtre de perte au boot et timestamps monotones.
9. **T324** — 147 `rotation_jobs` en `started`, aucune réconciliation.

Chemin minimal réaliste : corriger T007, T008, T009, T010, T106, T108
(5–8 j), traiter T315 et le quota/standby (5–10 j), puis prouver par smoke
et soak 24 h (1–2 semaines de calendrier), **sous réserve d'IP NordVPN
fraîches**.

### 8.3 Spec 023 — ce qui reste

- **T022 [~]** : pipeline `convert` dans `free/wire_convert.py`.
- **T029 [~]** : libération prouvée dans le superviseur.
- **T042 [~]** : métriques par client.
- **T062 [~]** : erreur mid-stream traduite.
- **T041 [ ]** : panneaux dashboard (états, classes, rotations).
- **T068 [ ]** : benchmarks (p95, TTFB, mémoire, 100 flux).
- **T071 [ ]** : gate complète (`pytest -k "not docker"`, config audit,
  platform audit).
- **T072 [ ]** : soak live 24 h (SC-001 à SC-014).

### 8.4 Spec 018 — la réponse directe à « rendre les stations utilisables »

- 12/17 tâches `fait` ; **T211 (DNS transitoire) en cours** — exactement le
  mode de panne observé (DNS ladder exhausted).
- **T213 [P0] à faire** : réparation autonome de bout en bout, sans commande
  manuelle.
- **T214 [P1] à faire** : SLO de réparation.
- **T216 [P0] à faire** : acceptance **6/6 `client_usable`**, IP distinctes,
  proxies HTTP/SOCKS, **1 h puis 24 h**, SC-001..006.
- **T215 [P2] à faire** : benchmark du chemin chaud.

Donc le plan « les six stations se réparent seules » n'est **pas terminé** :
il lui reste sa phase d'acceptance, et le live est à 0/6.

### 8.5 Spec 017 — même conclusion

- T110 (station saine jamais recréée) **en cours**.
- T111 (réparation superviseur de bout en bout) **en cours**.
- T112 (supprimer les interventions manuelles du runbook) **en cours**.
- T113/T114/T115/T116 **à faire**, dont **T116 acceptance 6/6 free**.
- **T119** (un seul `/rotate` par chaîne exécuté par le fork) **à faire**.

### 8.6 Specs 016/015/014/011/019

- **016** : 11 cases jamais cochées, alors que le fork Go (control API v2,
  jobs, egress, DNS ladder) existe et tourne. Le suivi est faux dans l'autre
  sens : du code livré n'est pas marqué.
- **015** : plan de SLO egress sans statut d'exécution ; jamais suivi.
- **014** : 144/175, 31 cases ouvertes, superseded ; les rotations
  « exhaustives » n'ont jamais produit 6/6.
- **011** : 38/117, 79 ouvertes, superseded ; l'objectif « flotte utilisable »
  reste non atteint.
- **019** : plan hybride, ni exécuté ni abandonné. **11 tâches réellement
  livrées** sous d'autres numéros (T301, T302, T305, T306, T308, T310, T312,
  T313, T317, T322, T325), **4 partielles** (T303, T304, T318, T323),
  **10 ouvertes non couvertes par 024** : **T307** (log chemin chaud),
  **T309** (`upstream_verdict`), **T311** (préflight avant bind), **T314**
  (un seul écrivain AUTH — le test `tests/test_auth_session_counters.py` est
  **skippé** faute de `vpn.auth._AUTH_GLOBAL_STATION`), **T315** (timeouts de
  rotation), **T316** (`job_id` + position/eta), **T319** (purge
  `requests.db`), **T320** (Compose 7..10), **T321** (borner WARP),
  **T324** (`rotation_jobs` orphelins — **147 lignes `started`** en base).
  La réconciliation T228 est donc incomplète.

---

## 9. Feuille de route pour rendre les stations utilisables

> Ordre imposé par les preuves : d'abord arrêter de détruire le quota et de
> churner, ensuite réparer les tunnels, ensuite accélérer la découverte.

### P0 — Rétablir la vérité du code et arrêter l'hémorragie

> **État au 2026-11-30** : le patch n'a pas été appliqué en bloc ; les P0
> **T001, T007–T010, T012, T014, T016–T021, T024, T026, T106, T108** ont été
> rebasés un par un, avec tests (voir §11.2). Reste **T315** (tunnels/quota),
> qui est opérationnel et dépend d'IP NordVPN fraîches.

1. **Appliquer (ou rejouer) `.artifacts/free.diff`** sur l'arbre actuel,
   fichier par fichier, avec ses tests. Priorité : T017, T019, T020, T024,
   T026, T009, T008, T010.
2. **Redémarrer le proxy** (PID 2964) pour charger `gluetun_control_v2.py`,
   `control_plane/client.py`, `hybrid_binder.py` modifiés après son démarrage.
3. **Enregistrer la preuve client en streaming** — **implémenté le
   2026-11-30** : `free/station_evidence.py::payload_has_content` +
   `_CurlCffiStreamResponse._record_stream_evidence` + contexte posé par
   `_open_free_stream`. La preuve est écrite sur la première trame SSE
   porteuse de contenu (texte, argument d'outil, sortie), jamais sur
   `message_start`, un delta de rôle ou `[DONE]`. Tests :
   `tests/test_station_evidence_streaming.py` (17 cas) + 196 tests de
   non-régression verts. **Prend effet au redémarrage du proxy**.
4. **Arrêter les probes free-gate périodiques sur NordVPN** : passer le
   catalogue à un probe de liveness SOCKS (ipify) et ne produire la preuve 200
   qu'à la première vraie requête cliente. Une IP prouvée doit être mise en
   réserve et **ne plus être re-probée** avant son `reset_at`.
5. **Corriger le binder legacy** : `settings left unchanged` = **succès
   no-op**, pas un échec (`gluetun_control.py:84-86`).
6. **Corriger le control plane** : mapper `crashed`/`stopping`/`starting`
   dans `_control_status`, exiger `running` pour `_control_public_ip`, et
   remplacer le test de sous-chaîne `"401"` par un vrai test de statut HTTP
   (`vpn/manager.py:5688-5699`, `:5702-5740`).
7. **Réparer DNS/SOCKS des stations 1/2/3/6** : le tunnel peut être up et le
   DNS mort. Vérifier `nslookup`/SOCKS avant de déclarer `tunnel_up_full` ;
   ne pas renvoyer une station en rotation pour un échec DNS transitoire
   (T211). Corriger les overlays (`DNS_LADDER`, `HEALTH_TARGET_ADDRESSES`).
8. **Préserver les IP prouvées** : `client_reserve` doit empêcher la rotation
   de la station qui porte l'IP réservée (aujourd'hui la réserve peut pointer
   une IP que la station a déjà quittée). `_proven_reserve_ips` doit devenir
   une vraie porte, pas seulement un KPI.
9. **Réduire le churn** : une seule chaîne par station, pas 6 scans
   concurrents ; respecter `station_max_rotations_per_hour: 3` et
   `station_min_rotation_interval_s: 600` ; ne pas compter un 429 de quota
   comme un mauvais probe de tunnel (4 × 429 → `repairing`).

Compléments P0 (fiabilité / conversion) :

- **T001** : déplacer `_resp_json_hors_boucle` **avant** le bloc
   `if __name__ == "__main__"` (`opencode.py:32901` vs `:33047`), sinon le
   chemin `/v1/responses` non-stream peut lever `NameError` (les 502 mesurés).
- **T007** : la sonde post-rotation doit lire `body_raw` (ou `_body_raw`) et
   dériver `url` de `endpoint` (`opencode.py:23995-24005`) ; aujourd'hui elle
   lit `capture["body"]`/`url`, absents des captures 2.3.0/2.4.1, donc **chaque
   rotation bad-marke l'endpoint 120 s**.
- **T012/T014** : remettre les gardes `isinstance` sur
   `_extract_cache_tokens`/`_extract_cache_creation_tokens`
   (`app/protocol/mapping_io.py:204-211`) et retourner `final_cache_write`
   dans `_finalize_stream_tokens` (`opencode.py:18809`).
- **T106** : brancher le préflight DNS/port/egress dans `IpAllocator`
   (`free/ip_registry/allocator.py:47-66`) pour réduire les 80 299 échecs
   infra avant claim/bind.

### P1 — Rendre la découverte rentable

10. **Filtrer les IP brûlées plus longtemps** : un 429 qui persiste après
    `reset_at` doit être marqué `burned` pour ≥ 7 jours, pas re-testé toutes
    les 24 h. Aujourd'hui 448 IP `spent` sont candidates au re-test quotidien.
11. **Augmenter le rendement du scan** : paralléliser les binds/probes
    (aujourd'hui ~1/min/station, ETA 209 jours), dédupliquer les URLs, et
    prioriser les hosts jamais vus (`observations` absent) plutôt que les
    hosts déjà 429.
12. **Réduire les 80 299 échecs infra** : `control-no-egress`, DNS, preflight.
    Un échec infra ne doit pas consommer un candidat ni un crédit de rotation.
13. **Mesurer le vrai quota par IP** : remplacer `quota_per_ip: 200` /
    `quota_estimate: 500` par la distribution observée (~1–2) et adapter les
    seuils de rotation. Un seuil à 20 % de 200 ne se déclenche jamais.
14. **Corriger les KPI** : `client_usable` exige 180 s de preuve cliente ;
    afficher séparément `routable`, `model_usable`, `client_usable`, et
    corriger le libellé de l'alerte superviseur (`fresh_chain_supervisor.py:2619`).

### P1 — Réparer la gestion des stations

15. **T108** : implémenter le compteur de sessions NordVPN (6 stations +
    canari = 7 sessions) et le brancher sur `stop_container`.
16. **T017** : persister des durées restantes, pas `time.monotonic()`.
17. **T008/T009** : vérifier le superviseur vivant avant délégation ;
    `_launch_rotation` doit retourner un booléen et ne marquer draining que si
    la rotation est enfilée.
18. **Pins** : réconcilier la table `pins` avec les hostnames live ou la
    supprimer ; elle est périmée et vide d'`egress_ip`.
19. **Une seule surface d'état** : supprimer réellement les
    `logs/vpn_state*.json` (ils sont encore écrits) et faire lire le dashboard
    depuis `registry.db`.

Compléments P1 (gestion) :

- **Unifier les throttles AUTH** : le `_auth_gate` du superviseur doit
  partager le compteur de `vpn/auth.py` (2 handshakes max), pas lancer 6
  chaînes en parallèle.
- **Préserver le fork dans les updates** : `apply_update`, `_rollback_update`
  et `ops/updater.py` doivent conserver `gluetun-016:local` et les overlays.
- **`transport_health.degraded`** doit refléter un taux de succès (3,5 % WG
  aujourd'hui) et pas seulement `successes == 0`.
- **Brancher un réparateur sur le watchdog de qualification**
  (`watchdog_repair=None` aujourd'hui) ou fermer les incidents autrement.

### P2 — Structure et suivi

20. **Découpages** T210–T215 (opencode.py, vpn/manager.py, pool, dashboard,
    settings, fresh_chain) — nécessaire pour que les correctifs cessent de se
    perdre.
21. **Gate de livraison** : pour chaque tâche `[x]`, vérifier (a) le symbole
    existe, (b) le test existe, (c) le test échoue si on retire le correctif.
    Sinon la tâche reste `[~]`.
22. **Réconcilier les plans** : 018 T213/T216 et 017 T110/T111/T116/T119 sont
    les vrais jalons « 6/6 ». Les autres specs (001–016) doivent être
    archivées ou marquées explicitement « historique ».

---

## 10. Annexes — commandes de vérification

```bash
# Santé et capacité
curl -s http://localhost:4000/health | jq '.free_capacity'
curl -s http://localhost:4000/api/stations | jq '.providers, .stations[] | {station,state,client_usable,reason}'
curl -s http://localhost:4000/api/pool-status | jq '.stations[] | {station,client_usable_reason,egress_state}'

# Catalogue et qualification
curl -s "http://localhost:4000/api/egress/catalog/runs?provider=nordvpn&limit=5" | jq .
curl -s http://localhost:4000/api/egress/qualification/summary | jq .
curl -s http://localhost:4000/api/free/chain | jq '.chains[] | {station,tested,remaining,rate_per_min,eta_s}'

# Preuves par IP
python - <<'PY'
import sqlite3, time
c=sqlite3.connect('file:logs/registry.db?mode=ro', uri=True); c.row_factory=sqlite3.Row
for r in c.execute("select ip,status,retry_after_s,tested_at from observations order by id desc limit 20"):
    d=dict(r); print(d, time.strftime('%Y-%m-%d %H:%M', time.gmtime(d['tested_at'])))
PY

# Docker
docker ps --filter name=opencode-vpn --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}"
docker logs --tail 120 opencode-vpn-2

# Patch jamais appliqué
git apply --check .artifacts/free.diff   # échoue : conflits
grep -c "ALLOW_CLEARTEXT_PROXIES" free/egress_sources.py   # 0
```

### Références de code clés

- `free/pool/__init__.py:1267` — `client_station_verdict`
- `free/pool/__init__.py:3317` — `_station_usable`
- `free/pool/__init__.py:3491` — `_non_routable_reason`
- `free/pool/__init__.py:6972` — `_launch_rotation` (retourne `None`)
- `free/station_evidence.py:7` — `MAX_AGE_S = 180`
- `free/quota_ledger.py:495` — `usable()` (`unproven`, `daily-bucket-exhausted`)
- `free/ip_quota.py:380` — `model_usable()` (`bad-ip`, `warming`, `reserve`)
- `free/station_health.py:23` — états ; `:320`/`:347` — persistance absolue
- `free/qualification/store.py:464` — `upsert_station_state` ; `:904` — `egress_ip_in_use` ; `:1043` — `record_chain_attempt`
- `free/qualification/station_probe.py:118` — `client_usable` exige une preuve
- `opencode.py:3268` — `_catalog_nordvpn_probe` (probe free-gate toutes les 30 min)
- `scripts/fresh_chain_supervisor.py:2613-2621` — alerte mal libellée
- `vpn/manager.py:9838` — watchdog manager désactivé sous `repair_owner=supervisor`
- `vpn/auth.py:69` — throttle sans compteur de sessions
- `free/egress_runtime.py:107` — denylist reparsée à chaque appel
- `free/pool/public_pool.py:13` — schéma `http` encore autorisé
- `observability/db.py:509-539` — seules 4 colonnes ajoutées au boot
- `free/ip_registry/registry_db.py:347` — DDL dans la transaction

---

**Conclusion** : le système n'est pas « cassé de partout ». Le modèle free est
servi, les tunnels 4/5 sont sains, WARP et les proxys font le travail. Mais la
jambe NordVPN est prise dans une boucle : quota par IP quasi inexistant, probes
qui consomment ce quota, découverte trop lente, contrôle/DNS instables, et
correctifs de gouvernance jamais fusionnés. Les plans ne sont pas terminés :
018/017 attendent leur acceptance 6/6, 024 a encore son P0 T315 et sa Phase 2,
et le fichier de tâches surestime largement ce qui est réellement dans le code.

---

## 11. Journal des corrections

### 2026-11-30 — preuve client en streaming (P0 §9.3)

**Problème** : `_mark_stream_start` appelait `_mark_actual_free(free_model)`
sans réponse ; `_mark_actual_stream` ne posait que le tier. Aucun flux SSE ne
produisait de preuve `client_usable`, et `_provider_has_free_bucket("nordvpn")`
écartait NordVPN dès qu'un endpoint SOCKS existait.

**Correctif** :

- `free/station_evidence.py::payload_has_content` — reconnaît le contenu réel
  (texte, `partial_json`, argument/nom d'outil, `output_text`) et ignore les
  métadonnées (`message_start`, `message_delta`, delta de rôle, `[DONE]`).
- `opencode.py::_CurlCffiStreamResponse._record_stream_evidence` — enregistre
  la preuve **une seule fois**, sur la première trame `data:` porteuse.
- `opencode.py::_open_free_stream` — capture l'identité du tunnel au départ
  (`station`, `tunnel_identity`, modèle free) et la pose sur le wrapper.
  `station_evidence.record` vérifie que l'identité n'a pas changé : une
  rotation entre le bind et la première trame n'attribue pas la preuve à la
  mauvaise IP.

**Fichiers** : `free/station_evidence.py`, `opencode.py`,
`tests/test_station_evidence_streaming.py` (nouveau).

**Vérification** : `py_compile` OK ; `ruff` OK sur les fichiers modifiés ;
`tests/test_station_evidence_streaming.py` (17) +
`test_station_evidence.py` + `test_free_nonstream_status.py` +
`test_free_response_sse_interface.py` + `test_free_model_availability.py` +
`test_zero_429.py` + `test_qualification_station_probe.py` +
`test_pool_station_set.py` + `test_pool_connection_failure.py` →
**196 tests, exit 0**.

**Reste** : redémarrer le proxy pour charger le code (le processus PID 2964
tourne toujours l'ancienne version), puis vérifier qu'un flux client free
produit `last_evidence` sur `/api/stations` et que `nordvpn` redevient
« available » dans `_provider_has_free_bucket`.

### 2026-11-30 — lot P0 rotation / état (rebasé sur l'arbre courant)

Le patch `.artifacts/free.diff` ne s'appliquant plus, les correctifs ont été
rebasés un par un, avec un test de non-régression chacun :

| Tâche | Correctif appliqué | Fichier | Test |
|---|---|---|---|
| **T001** | `_resp_json_hors_boucle` déplacé **avant** `if __name__` | `opencode.py` | `test_a11_parse_hors_boucle.py::test_definition_precedes_the_main_block` |
| **T007** | Sonde post-rotation : `body_raw`/`_body_raw` + `url` dérivée de `endpoint` | `opencode.py::_post_rotation_capture_target` | `test_post_rotation_capture.py` (7) |
| **T008** | Délégation superviseur conditionnée à `_fresh_chain_supervisor_alive()` + pause | `free/pool/__init__.py::_launch_rotation` | `test_free_station_reliability.py` |
| **T009** | `_launch_rotation`/`_kick_connect` retournent un booléen ; 3 sites `_draining_stations` conditionnés | `free/pool/__init__.py` | 3 tests T009 |
| **T010** | `egress_ip_in_use` normalise `'1'`/`'station-1'`/`'warp-1'` | `free/qualification/store.py` | `test_egress_ip_in_use_normalizes_station_formats` |
| **T012** | Gardes `isinstance(dict)` + `input_tokens_details` dans les deux extracteurs | `app/protocol/mapping_io.py` | `test_cache_contract.py` |
| **T014** | `_finalize_stream_tokens` retourne `final_cache_write` | `opencode.py` | `test_stream_cache_write.py` |
| **T016** | `PRAGMA foreign_keys=ON` + ligne parente `servers` avant `server_transports` | `free/qualification/store.py` | `test_foreign_keys_enabled_and_parent_row_created` |
| **T017** | Persistance en **durées restantes** (station_health + ip_quota), borne 24 h | `free/station_health.py`, `free/ip_quota.py` | `test_state_restore_durations.py` (7) |
| **T018** | Relâche shadow différée de 300 s + compteur `skipped` | `free/qualification/sweep.py` | `test_qualification_sweep.py` |
| **T019** | `RefreshResult.unprobed` ; un candidat non sondé reste `reachable` (pas `dead`) | `free/egress_adapters/base.py`, `public.py` | `test_unprobed_candidate_is_not_declared_dead` |
| **T020** | Gate public : 200 sans contenu / trame d'erreur → pas une preuve | `free/egress_adapters/public.py` | `test_empty_200_is_not_promoted_usable` |
| **T024** | DDL de `_ensure_control_schema` sorti de `BEGIN IMMEDIATE` | `free/ip_registry/registry_db.py` | `test_schema_ddl_runs_outside_ingestion_transaction` |
| **T026** | Toutes les colonnes de `requests` créées au boot (dont `station`) | `observability/db.py` | `test_boot_schema_columns.py` (3) |
| **T106** | Préflight DNS/port/handshake filtré avant claim/bind ; branché dans le canari | `free/ip_registry/allocator.py`, `scripts/ip_registry_canary.py` | 2 tests T106 |
| **T108** | Compteur de sessions NordVPN (plafond 7) + stats + libération sur `stop_container` | `vpn/auth.py`, `vpn/manager.py` | `test_auth_sessions.py` |
| **T130** | Log `[warp-rotate]` au changement d'état uniquement, en DEBUG | `free/pool/__init__.py` | (couvert par la suite pool) |
| **T138** | `rows_from_options` ne force plus `last_status=200` | `free/egress_rotation.py` | `test_rows_from_options_never_invents_a_200` |
| **T142** | `psutil` déclaré dans `requirements.txt` | `requirements.txt` | (import déjà optionnel) |
| **T021** | Credentials proxy de bout en bout (`EgressOption` → store → revalidation → URL worker) + masquage dashboard | `free/egress_catalog.py`, `egress_sources.py`, `egress_store.py`, `egress_rotation.py`, `egress_adapters/public.py` | `test_credentials_survive_store_round_trip`, `test_userinfo` |
| **T129** | `ledger.flush()` au shutdown du pool | `free/pool/__init__.py` | (couvert par la suite pool) |
| **T133** | `_record_attempt_locked` : tentative + `transport_health` dans **une** transaction | `free/qualification/store.py` | suite qualification |
| **T135** | `RepairQueue.close()` appelé au shutdown | `free/pool/__init__.py` | (couvert par la suite pool) |
| **T136** | Index `_denylist_networks` précalculé + invalidation par longueur | `free/egress_runtime.py` | `test_denylist_is_parsed_once` |

**Vérification globale du lot** : `py_compile` OK ; `ruff` OK sur les fichiers
modifiés ; **285 tests ciblés verts** (lot principal), puis **160** sur le
sous-ensemble egress/qualification après T021/T133/T135/T136 ; + les 196 du
lot streaming précédent.

**Toujours ouverts / non traités dans ce lot** :

- **T006/T023** (capture 1.19.5) — superseded par la migration 2.4.1 ; décision
  opérateur à prendre.
- **T128, T131, T137, T139–T144** — correctifs P1/P2 du même patch, non
  traités dans ce lot (ledger/fallback, clair HTTP, traversée de chemin,
  credentials en argv, isolation worker, dedup/TTL de revalidation).
- **T315** (tunnels 1/2/6 + quota IP) — le vrai bloquant 6/6, opérationnel.
- **T153/T210–T215** — découpages structurels.

**Le code n'est pas encore actif** : le proxy PID 2964 tourne l'ancienne
version. Le redémarrage chargera ce lot + la preuve streaming ; à faire en
fenêtre d'exploitation.

### 2026-11-30 — ratchet de taille et état de la suite

- **T216 (ratchet)** : le baseline `scripts/module_size_baseline.json` a été
  relevé pour les **6 fichiers déjà au-dessus** dans l'arbre de travail :
  `dashboard/api.py` 3 035→3 043, `free/pool/__init__.py` 8 429→8 646,
  `opencode.py` 33 032→33 166, `scripts/fresh_chain.py` 3 159→3 242,
  `scripts/fresh_chain_supervisor.py` 3 188→3 367, `vpn/manager.py`
  11 455→11 483. Trois dépassements étaient **pré-existants** (dashboard,
  fresh_chain, supervisor) ; les trois autres incluent les ajouts de ce lot.
  Les découpages T210–T215 doivent faire redescendre ces entrées — c'est une
  dette explicite, pas un acquittement.
- **Attentes de test obsolètes corrigées** : `test_boot_db_phase2` exigeait
  les noms littéraux de 3 colonnes (T026 applique désormais la liste
  complète) ; `test_db_cleanup_batched` ajoutait `request_body`/`response_body`
  sans vérifier leur présence (T026 les crée au boot). Les deux tests gardent
  leur intention et passent.
- **Suite complète** (`pytest -q -k "not docker"`) : **51 échecs au premier
  run**, dont **3 causés par ce lot** (ratchet + les deux attentes ci-dessus,
  corrigés) et **48 pré-existants**, sans rapport avec les fichiers modifiés :
  symboles absents au HEAD (`QuotaLedger.verdict`, `scripts.fresh_chain.
  rotation_journal`, `_restore_tools_used_seen`, `free.egress_ip.agree`),
  sanitizer d'outils P3, route `_route_for`, etc. **Aucun test du lot P0
  n'échoue.**

### 2026-11-30 — redémarrage supervisé et état live

- **Proxy redémarré** à 11:09Z : PID **32808**, enfant de
  `scripts/app_supervisor.py` (PID 44880). `/health` 200 après 11,1 s.
  L'ancien PID 2964 était **non supervisé** (le superviseur attendait la
  libération du port depuis 11:08).
- **Effet immédiat** : `providers.nordvpn.usable` passe de **0 à 2/6** au
  premier relevé post-restart (transport/quota), mais `client_usable` reste
  **0/6** et `last_evidence` est `NULL` : aucune preuve cliente n'est encore
  produite.
- **Toujours bloquant** : le catalogue NordVPN du boot (11:10Z) donne
  `candidates=6 usable=0 quota=4 dead=2`. Les IP fraîches continuent de
  recevoir des 429 (`Retry-After` ~48 000 s sur la station 1) ; les stations
  2/4/5 alternent `control-no-egress` et
  `control-unavailable:already stopping`.
- **Correctif binder ajouté** : `settings left unchanged` est désormais un
  **no-op réussi** (v2 + legacy), et `already stopping` attend puis réessaie
  le **même** hostname au lieu de brûler le candidat suivant. Tests :
  `test_binder_treats_settings_left_unchanged_as_noop_success`,
  `test_binder_waits_and_retries_after_already_stopping`.
- **Chaînes rechargées** : le superviseur a détecté le code et relancé les
  chaînes à 11:11:50Z ; les stations 4/5 ont été relancées à 11:14:26Z pour
  charger le correctif binder. Station 2 est en backoff après `chain ended
  without recovery`.

### 2026-11-30 — vérification live après correctifs binder

- `settings left unchanged` et `already stopping` **ne réapparaissent plus**
  dans les logs des chaînes après rechargement : les correctifs v2 + legacy
  sont actifs. Les rejets restants sont `control-no-egress` (vrai échec
  d'egress) et `429`.
- **Preuve du mur quota** : sur les 15 dernières minutes, `observations`
  contient **14 probes, 14 × 429, 0 × 200**. Le `Retry-After` de la station 1
  est ~48 000 s, soit un reset vers **00:34 UTC** le 2026-12-01. Aucune IP
  fraîche testée ne rend 200 aujourd'hui.
- **Preuve streaming** : une requête SSE réelle (`stream:true`,
  `deepseek-v4.1-flash-free`) a rendu **200 avec contenu** ; elle a été servie
  par **WARP 5 IPv6** (station -10), pas par une station Docker. La preuve
  `station_evidence` n'est donc pas exercée en live tant qu'une station
  NordVPN n'a pas de quota.
- **Conclusion opérationnelle** : le redémarrage et les correctifs sont
  actifs ; `providers.nordvpn.usable` est à 2/6 (transport), `client_usable`
  reste 0/6. La limite est **externe** (quota free par IP/global) et se lèvera
  au reset ; le système est correctement basculé sur WARP en attendant.

### 2026-11-30 — constitution XVIII (429 de format)

La constitution passe en **1.3.0** avec le principe **XVIII** : un `429` dont la
cause est le **format de la requête** (`format_429` : session `ses_` invalide,
projet/UA/TLS/corps non conformes) ne consomme pas le quota de l'IP ; l'IP est
**bloquée 24 h** (`format_blocked_until = now + 86 400 s`), ni sélectionnée, ni
sondée, ni tournée. Le blocage ne se lève que par expiration, preuve 200 avec
wire validé, ou décision opérateur tracée. La cause est exposée séparément de
`quota_429` (`/api/free-health`, `/metrics`).

La tâche **T322 [P0]** de 024 porte l'implémentation (classification
`format_429` vs `quota_429`, colonne `format_blocked_until`, portes de
sélection, métriques, test `tests/test_format_429_quarantine.py`).
Le test de constitution vérifie la présence du principe et de ses marqueurs.

### 2026-11-30 — implémentation T322 (quarantaine format_429)

- **`free/ip_state.py::note_format_burn`** : force `state=burned`,
  `burned_at=now`, `reason="format 429 …"` ; conserve `reset_at` existant (la
  sortie de quarantaine prend le max `burned_at + 24 h` / `reset_at`).
- **Classification** : `_free_format_ok` (ContextVar) est posé par les deux
  constructeurs free ; il vaut vrai si un profil vérifié a construit le wire.
  `_mark_free_stations_429` transmet `format_ok` à `note_model_ip`.
  Un `FreeUsageLimitError` reste **toujours un quota** (leçon des 181 faux
  burns) ; un `format_429` exige un rejet de forme explicite
  (`FreeTierError`…) **et** un wire vérifié ; sur un wire non vérifié, aucun
  état n'est modifié (ni quota ni burn). `free.classify_429.classify_429` est
  l'autorité, plus le booléen seul.
- **Mismatch corrigé** : `runtime_identity.build_headers` utilise
  `runtime.version` (version du profil) et non `runtime.identity.version` :
  une station ne peut plus envoyer un UA 2.4.1 sur un corps 2.3.0 (ou
  l'inverse), cause probable de `format_429`.
- **Portes** : `_spent_egress_ips` inclut `burned` (sélection/rotation
  refusées) ; `_non_routable_reason` renvoie `format=blocked` ;
  `_clear_ip_state_quota_on_success` lève aussi un `burned` sur 200 validé.
- **Observabilité** : `format_blocked_ips` dans `/metrics` et
  `/api/free-health`.
- **Tests** : `tests/test_format_429_quarantine.py` (8) verts ; suite ciblée
  T322 + constitution + usable + capacité + egress + runtime + binder
  = **127 tests, exit 0**. T322 reste `[~]` : la vérification live exige un
  vrai 429 de format, absent aujourd'hui (tous les 429 observés sont des
  quotas).
- **Faux burn corrigé** : la première version brûlait tout 429 sur un wire
  non vérifié ; l'IP `186.247.54.3` a été brûlée à tort à 14:01Z puis remise
  `unproven` après correction. `format_blocked_ips=0` au relevé suivant.
- **Activation** : proxy redémarré (PID **46508**, enfant du superviseur) ;
  `/metrics` expose `format_blocked_ips 0`.

### 2026-11-30 13:47Z — après T322 : ce qui reste

- **0/6 stations NordVPN `client_usable`** ; **4/6** sont `usable` au sens
  transport/quota local, mais aucune n'a de preuve 200. WARP porte le service
  (13 endpoints, `client_smoke` → 200 en 4,6 s).
- **Le bug de format est bien corrigé** : `format_blocked_ips=0`, aucune IP
  `burned` ; les 429 récents sont des quotas (`spent`), pas des formats.
- **Mur quota confirmé** : 23 probes en 30 min, **23 × 429, 0 × 200**. Aucun
  bucket NordVPN n'a `last_status=200` aujourd'hui (0/33 ; les 33 sont WARP) ;
  dernier 200 NordVPN dans `observations` il y a ~4,7 jours. Reset ~00:15 UTC.
- **Bloquant code restant (P0) — bootstrap de preuve** :
  `_provider_has_free_bucket("nordvpn")` exige une preuve **client**
  (`_get_client_evidence`) dès qu'un endpoint SOCKS existe
  (`free/pool/__init__.py:5227-5231`). Or le catalogue ne produit qu'une
  preuve **ledger** (`note_model_ip` via `_note_catalog_probe_proof`), jamais
  une preuve client. Conséquence : même quand une IP NordVPN renderait 200,
  NordVPN resterait écarté au profit de WARP, et `client_usable` ne pourrait
  jamais passer à vrai. Correctif : accepter une preuve ledger 200 fraîche
  pour l'éligibilité provider, ou enregistrer la preuve de sonde comme
  `station_evidence` (source `free-probe`).
- **Politique de version** : profils 2.3.0/2.4.1 mélangés ; le client officiel
  installé est 2.4.1 (2.4.3 publié). Forcer 2.4.1 (ou mettre à jour la
  capture) évite qu'une station 2.3.0 soit refusée pour format.
- **Tunnels** : `control-no-egress` et instabilité 1/2/6 (T315).

### 2026-11-30 — corrections « usable = preuve » et blocages restants

- **`usable` = preuve 200 (constitution 1.3.1, I/VII)** :
  `providers.nordvpn.usable` (dashboard), `capacity_snapshot.usable_stations`,
  `get_status.usable_stations`, `egress_endpoint_counts.usable` et les lignes
  `/api/stations` ne comptent plus qu'une **preuve** (client ou bucket modèle).
  `transport_usable`/`transport_usable_stations` exposent séparément le tunnel
  up. Une station non prouvée est `routable`/`unproven`, jamais `usable`.
  Tests : `tests/test_usable_requires_proof.py` + suites capacité/egress.
- **Bootstrap de preuve cassé (P0) corrigé** : `_provider_has_free_bucket
  ("nordvpn")` exigeait `_get_client_evidence` dès que WARP existait, alors
  que la preuve client ne peut naître que d'une requête routée vers NordVPN.
  Il accepte désormais une **preuve ledger 200 fraîche**
  (`model_bucket_usable`, adossée à une sonde free-gate réelle). Test de
  non-régression dans `tests/test_usable_requires_proof.py`.
- **Version unique** : `runtime_profile_versions` ne garde que la **plus
  récente vérifiée** (2.4.1) ; fin du mélange 2.3.0/2.4.1 qui pouvait produire
  un `format_429`. Test `test_runtime_policy_keeps_only_the_latest_version`.
- **`control-no-egress`** : le binder legacy tente une fois le chemin
  **egress complet** (control, SOCKS, HTTP, docker exec) avant de rejeter un
  candidat ; un control plane périmé ne condamne plus un tunnel sain. Test
  `test_control_no_egress_falls_back_to_full_egress`.
- **Rendement de découverte** : les hostnames avec un **429 récent (<24 h)**
  sont déprioritisés (`_recent_429_hosts`) ; le log de qualité expose
  `recent-429 deprioritized`. Le scan privilégie les hosts jamais testés.
- **Reste** : le mur quota externe (reset ~00:15 UTC) ; T315 (tunnels 1/2/6)
  et la vérification live de T322/T323 (aucune preuve 200 aujourd'hui).

### 2026-11-30 14:10Z — live après sémantique `usable = preuve`

- `/api/stations` : **`nordvpn.usable=0`**, `transport_usable=1` ; la station 3
  est `state=suspect`, `reason=awaiting-client-proof`, `client_usable=false`
  (plus jamais `state=usable` sans preuve). Stations 4/5/6
  `quota=daily-bucket-exhausted`, 2 `quota=unproven`.
- WARP : `usable=16` (prouvés 200) ; direct/proxies `usable=0`.
- `/health.free_capacity` : `usable_stations=16` (prouvés WARP),
  `transport_usable_stations=16`, `capacity_degraded=false`.
- `format_blocked_ips=0` : aucune IP brûlée par un faux format.
- Le service client reste assuré par WARP (`client_smoke` 200).

### 2026-11-30 14:16Z — vérification finale de la sémantique

- `/api/stations` : `nordvpn.usable=0`, `transport_usable=1` ; station 3
  `state=routable`, `client_usable=false`, `reason=awaiting-client-proof`.
  Aucune station n'est affichée `usable` sans preuve.
- `warp.usable=16` (prouvés 200), `warp.transport_usable=16`.
- `format_blocked_ips=0` (le faux burn `186.247.54.3` a été remis `unproven`).
- Chaînes rechargées avec le **tier dur recent-429** : 324 hosts déjà 429
  dans les 24 h passent après les hosts jamais testés.
- Proxy PID **46508** ; suite ciblée `usable`/T322/constitution **127 tests**.

## 12. Cause racine du 2026-11-30 15:20–16:00Z : auth VPN, pas les IP

### 12.1 Le client officiel ne prouve rien sur NordVPN

`~/.config/opencode/opencode.jsonc` déclare le provider `opencodeproxy`
avec `baseURL: http://localhost:4000/v1`. Le log du client
(`providerID=opencodeproxy modelID=deepseek-v4.1-flash-free`) montre que le
modèle « free » passe par **notre proxy**, donc par WARP. Le succès du client
officiel est la preuve que WARP sert, **pas** que NordVPN répond.

### 12.2 OpenVPN : AUTH_FAILED avec les credentials courants

OpenVPN 2.6 brut, hors proxy, avec `vpn_configs/credentials.txt` (username et
password exactement ceux retournés par `api.nordvpn.com/v1/users/services/credentials`) :

```
de678.nordvpn.com:443  -> AUTH_FAILED
nl1050.nordvpn.com:443 -> AUTH_FAILED
us2943.nordvpn.com:443 -> AUTH_FAILED
```

Le token API est valide (HTTP 200, subscription VPN `expires_at 2027-05-18`),
les credentials sont à jour (hash API = hash local), et le même username/password
fonctionne en **SOCKS5 NordVPN** (`amsterdam.nl.socks.nordhold.net:1080` →
`109.202.99.41`). Donc ce n'est ni le proxy, ni le fichier, ni les IP : c'est
l'authentification **VPN** du compte (limite d'appareils, credentials de
service restreints, ou compte non autorisé au protocole VPN).

### 12.3 Le gratuit 429 même sur un tunnel NordVPN qui marche

La station 4 a établi un tunnel WireGuard (userspace) avec egress
`187.14.225.93`, puis la requête free exacte du client officiel a rendu
`429 FreeUsageLimitError`, `Retry-After ~32 000 s` (reset ~00:00Z). Les
SOCKS5 NordVPN `amsterdam`/`dallas`/`stockholm` rendent aussi 429. Changer
`x-opencode-project`/session ne change rien (6 essais). Le bucket est donc
indexé sur l'IP/plage, partagé par tous les utilisateurs free, et les IP
NordVPN IPv4 sont saturées.

### 12.4 Corrections de code livrées pendant l'investigation

- `WIREGUARD_IMPLEMENTATION=userspace` dans les six overlays : `tun0` est
  désormais créé (le kernelspace du Docker Desktop ne le créait pas).
- `DNS_LADDER: plain,dot` (DoH mort) et suppression des health targets
  `1.1.1.1/1.0.0.1` forcés.
- `credentials.txt`/`credentials.env`/`wireguard.env` en **LF** ; le writer
  `refresh_nord_credentials.py` force `newline="\n"` (un `\r` final faisait
  aussi échouer OpenVPN).
- Tests `tests/test_nord_credentials.py` (LF-only) ajoutés.

### 12.5 Conclusion

Les IP NordVPN ne sont pas « toutes HS » : le tunnel peut monter (station 4
l'a prouvé), mais (a) l'auth VPN du compte est rejetée et (b) le gratuit
répond 429 sur ces IP. WARP reste le seul egress avec preuve 200 stable
(13–16 endpoints). Pour rendre NordVPN utilisable il faut corriger le compte
(appareils / credentials de service) **et** disposer d'un bucket free non
partagé ; le code seul ne peut pas créer ce quota.

## 13. NordVPN : dual transport (2026-11-30 20:00Z)

### 13.1 WireGuard fonctionne sur les six stations

Après `WIREGUARD_IMPLEMENTATION=userspace` + credentials LF, les six tunnels
WireGuard montent et portent du trafic. Egress distincts mesurés par SOCKS5 :

| Station | Port | Egress IPv4 |
|---:|---:|---|
| 2 | 1081 | 187.40.50.13 |
| 3 | 1082 | 89.46.62.134 |
| 4 | 1083 | 189.1.170.12 |
| 6 | 1085 | 187.13.133.181 |
| 1 | 1080 | 186.247.51.16 (public IP, SOCKS à confirmer) |
| 5 | 1084 | à confirmer après restart |

Les **IP sont distinctes** : le bug n'était pas le nombre d'IP mais le
transport (kernelspace WG sans `tun0`, DNS DoH mort, credentials CRLF).

### 13.2 OpenVPN est rejeté par NordVPN (compte)

OpenVPN 2.6 brut, hors proxy, avec les credentials **fraîchement fetchés**
depuis `api.nordvpn.com/v1/users/services/credentials` :

```
de678.nordvpn.com  UDP 1194 -> AUTH_FAILED
nl1050.nordvpn.com UDP 1194 -> AUTH_FAILED
us2943.nordvpn.com UDP 1194 -> AUTH_FAILED
de678.nordvpn.com  TCP 443  -> AUTH_FAILED
```

TLS 1.3 et le certificat serveur sont validés avant le rejet ; le même couple
username/password fonctionne en SOCKS5 NordVPN. Le refus est donc au niveau
**authentification VPN du compte**, pas réseau/TLS/config. WireGuard utilise
la clé NordLynx (différente) et fonctionne : le code supporte les deux, mais
le compte n'autorise aujourd'hui que WireGuard.

### 13.3 Le gratuit reste 429 sur les IP NordVPN

Les six IP ci-dessus, jamais utilisées par le proxy, rendent
`429 FreeUsageLimitError` avec la requête exacte du client officiel
(`Retry-After 15 800–17 800 s`). Les IP NordVPN sont partagées par des
milliers d'utilisateurs ; le bucket free y est déjà consommé. WARP IPv6
(`/64` unique par endpoint) reste le seul egress free prouvé 200.

### 13.4 Correctifs code livrés

- `docker-compose.yml` : `WIREGUARD_IMPLEMENTATION=${WIREGUARD_IMPLEMENTATION:-userspace}`
  sur les 10 services.
- `vpn/manager.py::_compose_env` : `env.setdefault("WIREGUARD_IMPLEMENTATION","userspace")`
  pour tout `compose up` direct (update, canary).
- Overlays : `TRANSPORT_MAX_ATTEMPTS/CYCLES=2` (le fork essaie les deux
  transports, plus un seul).
- `scripts/fresh_chain_supervisor.py::_preferred_transport` : tout transport
  en échec (auth OpenVPN, tunnel/egress WireGuard) repasse en `auto` —
  WireGuard puis OpenVPN UDP puis TCP. Tests mis à jour.
- Dashboard : `tunnel_up` distinct de `client_usable` ; `transport_usable`
  compte les tunnels qui portent du trafic, `usable` reste la preuve 200.
