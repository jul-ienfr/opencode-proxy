# Audit complet opencode-proxy — 2026-12-13 (branche 019-audit-optimisation-flotte-free)

> Périmètre : qualité, fiabilité, performance, maintenabilité, modularité + branche
> gratuite (identité, quota, VPN/DNS, routage). Méthode : lecture code/config,
> comptages AST, exécutions réelles (ruff, mypy, config_audit, module_size_audit,
> ci_contracts, suite pytest complète, sondes Docker/live bornées). Aucun code modifié.

## Verdict en une phrase

Le proxy tourne et sert (15/19 stations utilisables au moment de l'audit), mais la
preuve de non-régression est rouge des deux côtés — suite complète : 69 FAILED,
contrats CI : 519/519 en ERROR — et la jambe gratuite a 3 défauts de fond (masquage
du prompt fail-open, `last_ok_at` perdu en base sqlite, DNS à trois configurations
contradictoires) qui menacent directement son objectif : ne pas être corrélable et
ne pas brûler de quota.

---

## 1. État mesuré (preuves d'exécution, 2026-12-13)

| Contrôle | Résultat | Détail |
|---|---|---|
| Suite pytest complète (`-p no:socket -p no:homeassistant`) | **69 FAILED** sur ~10 300 items collectés (~99,3 % verts, ligne de totaux tronquée dans le log) | Groupes : `test_graceful_aurora` 10, `test_db_cap_wiring` 9, `test_rotation_journal` 6, `test_quota_verdict` 5, `test_023_chaos` 4, `test_faux_429_veridique` 3, `test_official_client_parity_capture` 3, `test_socks5_failover_guard` 3. Log : `.audit-logs-wt/pytest_audit_019.log` |
| `scripts/ci_contracts.py` (gate bloquante CI) | **519 tests, 519 ERROR, exit 1** (51,2 s, 29 fichiers) | Erreurs d'environnement Windows (event loops proactor fermés) plutôt que 519 régressions — mais la gate « BLOQUANT ~6 s » ne prouve rien sur cette machine |
| `ruff check .` | **156 erreurs, exit 1** | I001×43, E701×26, E702×22, F401×16, E402×13, E401×11, UP017×9 ; dont 1 vrai bug : `F821 _under_test` non défini (`free/rotation.py:570`) |
| `mypy opencode.py free/rotation.py` | **383 erreurs dans 48 fichiers** | Config `strict=false`, `check_untyped_defs=false` : les corps non typés ne sont pas vérifiés |
| `scripts/config_audit.py --strict` | exit 0, **0 clé morte**, 3 clés lues mais absentes du fichier | `ip_rotation.ip_quota.connection_probe_*` (défauts appliqués, utilisateur trompé) |
| `scripts/module_size_audit.py` | **8 violations** (max 1500) | `opencode.py` 34 160, `free/pool/__init__.py` 8 907, `vpn/manager.py` 11 576, `dashboard/api.py` 3 087, `config/settings.py` 2 830… |
| Boot perf | `import opencode` ≈ 1 064–1 201 ms ; **aucun module lourd chargé au boot** (httpx/rich/tiktoken différés) | Contrat Phase 3b-1 tenu ; budget CI 1 200 ms tout juste |
| Git | branche `019-audit-optimisation-flotte-free`, arbre propre (5 `tmp_bz_*.html` non suivis), 1 760 fichiers suivis | CI ne déclenche **pas** sur cette branche (triggers : `main, one, one-nvpn-align` + PR) |
| Live | `/health` OK ; `/api/vpn-status` frais (3,25 s) ; 6 stations NordVPN `connected/tunnel_up_full` ; WARP-1 → `104.28.198.200`, WARP-2 → `104.28.230.202`, NordVPN-2 → `186.247.44.117` | 0 échec healthcheck sur 6 min (opencode-vpn) ; corrélation stations WARP-1/WARP-2 : `correlated: []` |
| Sécurité deps | `pip-audit --local` : **754 vulnérabilités connues dans 63 packages** (environnement du runner, pas `requirements.txt`) + crash d'encodage cp1252 | La CI audite `--local` (bruité) ; la gate locale audite `-r requirements.txt` — divergentes |

## 2. Qualité

- **Le bug `free/rotation.py:570` est le symptôme le plus grave** : `_under_test()`
  n'est définie nulle part ; l'appel est englobé dans `try/except Exception: pass`
  (`:567-573`), donc le moteur de rotation **ne restaure jamais silencieusement son
  état cooldowns/compteurs au boot**. C'est exactement le mode de panne que le
  commentaire (`:565-566`) voulait éviter (« burst rotations post-restart »).
- **348 `except Exception: pass`** dans `opencode.py` seul (sur 1 041 handlers,
  33 % muets). Aucun `except` nu, aucun TODO/FIXME — la dette est tracée par tags
  en commentaires (`[Phase …]`, `[audit …]`, centaines d'occurrences), pas par un
  registre. Un bug avalé ne laisse aucune trace.
- Ruff restreint aux familles E/F/I/UP/B/C4 ; `E501` ignoré (le `line-length = 120`
  déclaré n'est pas appliqué), `B023` ignoré (fermetures sur variables de boucle —
  classe de bug réelle passée sous silence). `ruff format --check` et `mypy .`
  complet sont en `continue-on-error` en CI ; les pas `docker compose config` et
  `gunicorn --check-config` sortent toujours verts (`|| echo skipped`).
- La CI installe ruff/pytest/mypy **sans versions** alors que `requirements-dev.txt`
  pinné existe et n'est pas consommé : la gate peut changer sans changement de code.
- `pip-audit` en CI audite l'environnement du runner (`--local`), pas les
  dépendances déclarées : bloquant mais potentiellement aléatoire.

## 3. Fiabilité

- **Suite rouge et contrats en erreur totale** : la protection formelle (ruff
  bloquant, mypy partiel bloquant, contrats, couverture 60 %, quality gate
  qualification) est riche sur le papier, mais la dernière preuve d'exécution
  complète est rouge (69 FAILED + 519 ERROR contrats + ruff rouge + mypy 383).
  Les échecs se concentrent sur les domaines critiques : aurora/pin-loop (10),
  DB cap wiring (9), rotation journal (6), quota verdict (5), chaos (4).
- **Trous de couverture** : `vpn/manager.py` (11 576 l.) n'a que 11 fichiers de
  test qui l'importent explicitement ; `app/protocol/mapping_*.py` (~5 800 l.)
  zéro référence directe ; `gui/` zéro test ; `dashboard/quota.py` 2 fichiers.
  Le seuil global de 60 % masque les monolithes non exercés.
- **~490 items = 1 meta-test** (`test_no_real_config_write`, scan AST paramétré) ;
  67 fonctions « pending » sautées en bloc (`allow_module_level` skip) ;
  8 tests docker exclus du gate par défaut ; fichiers entiers skippés selon la
  machine (`_research/`, dumps `logs/`, plateforme). Le « ~6 700 tests » surestime
  nettement la protection réelle.
- **Harnais qui altère le produit** : 14 fixtures `autouse` dans `conftest.py`
  patchent retry (0,5 s au lieu de 180 s), réserve client, hot-reload… La suite
  mesure un système reconfiguré — symptôme d'un couplage fort aux états
  module-level (49 `ContextVar`, 215 assignations top-level dans `opencode.py`).
- **Divergence gate locale / CI** : `scripts/gate.ps1` lance `pytest -k "not docker"`
  (filtre sur les noms — les tests marqués `docker` sans « docker » dans le nom
  **s'exécuteraient**), `mypy .` bloquant (CI : non), `pip-audit -r` (CI : `--local`).
  Un vert local ne préjuge pas du vert CI, et réciproquement. CI Linux-only alors
  que la prod visée est Windows : les tests `skipif(platform != win32)` ne tournent
  jamais en CI.
- **Boot** : `lifespan` fait 1 192 lignes avec 31 `create_task` et 19 imports
  tardifs ; un échec au démarrage est un point de défaillance unique non testable
  hors boot complet.

## 4. Performance

- **Points forts mesurés** : imports lourds différés au boot (contrat tenu),
  pré-compression brotli/gzip au build, pool curl, EWMA/p95 latence par IP.
- **Budget boot limite** : `import opencode` ≈ 1,06–1,20 s sur cette machine
  (budget CI : 1 200 ms sur runner partagé — marge quasi nulle).
- **Latences free élevées côté stations** : EWMA ~4,5 s, p95 ~6,3 s relevés dans
  `/api/vpn-status` (station 3). Le sélecteur qualité mesuré est **éteint**
  (`stations.quality.enabled: false`, `config.yaml:67`) → routage legacy
  round-robin, donc pas d'arbitrage par la latence réelle.
- `quality_score: 0.5` partout au moment du relevé : le score ne discrimine pas.

## 5. Maintenabilité & modularité

| Fichier | Lignes | Rôle réel |
|---|---|---|
| `opencode.py` | **34 160** | 620 fonctions, 472 top-level, 32 routes FastAPI, 245 imports tardifs, 38 noms `global` |
| `vpn/manager.py` | 11 576 | canonique (shim racine `vpn_manager.py`) |
| `free/pool/__init__.py` | 8 907 | pool free — nouveau monolithe |
| `dashboard/api.py` | 3 087 | subsiste malgré 44 routeurs extraits |
| `config/settings.py` | 2 830 | config + routes + geo |

- **L'extraction a déplacé la masse sans la résorber** : `free/pool/__init__.py`
  (8 907 l.) et `vpn/manager.py` (11 576 l.) sont devenus les nouveaux monolithes.
  Les handlers protocole totalisent ~9 092 lignes de span (`messages` 3 658,
  `chat_completions` 3 012, `responses` 1 971) avec retry/fallback/free
  ré-implémentés par protocole.
- **Cycle structurel `opencode ⇄ dashboard` et `opencode ⇄ free`** tenu uniquement
  par imports tardifs + `except: pass` : 13 fichiers prod importent `opencode`
  (19 sites, tous tardifs), dont des mutations directes
  (`opencode_module.API_KEY_ROUTING = …`). Risque documenté de double exécution
  (`__main__` vs `opencode`) — 163 fichiers de test importent le module.
- **Couplages forts mesurés** : état global mutable à vie de module
  (`_free_model_cooldowns`, `_route_cache`, `_CONVERSATION_SESSIONS`, connexions
  sqlite créées à l'import), 49 `ContextVar` d'état de requête implicite.
- **Hygiène d'arbre** : 18 fichiers `tmp_*`, 38 `*.bak*`, 10 `*_reverify.xml`,
  10 `ruff_*.json`, 13 `PLAN_*.md` à la racine ; `test_free_quota.py` orphelin
  hors `testpaths`. Le `.gitignore` est par ailleurs sérieux (secrets, logs, DB).

## 6. Branche gratuite — conformité

Mode réel vérifié : `free.station_identity: true` (`config.yaml:1060`), donc le
chemin **station** est celui de prod ; `control_plane.mode: active`,
`switch_timeout_s: 60`, retries 3 (`config.yaml:1237-1250`) ; flotte 6 stations.

| Critère | Verdict | Preuve |
|---|---|---|
| Identité par (station, IP egress réel) | **Partiel** | Clé `label\|ip`, project/trace HMAC, racine `<env>` suffixée hash IP (`free/station_identity.py:526-533,784`). **IP vide → clé = label seul** : deux IP d'une même station partagent project/trace/racine tant que `current_ip` n'est pas rafraîchi après rotation |
| Fallback littéral `global` | **Partiel** | Avec IP connue : jamais (dérivation 40 hex, migration des anciens vaults). Reste : sans IP, `"global"` (`free/identities.py:173-174,433`) |
| Plafond LRU vault | Conforme (station, 512 LRU) / Partiel (vault FIFO) | `free/station_identity.py:41,788-800` ; `free/identities.py:482,549-581` |
| Masquage prompt officiel | **Partiel — fail-open** | Échec du masque → corps renvoyé **non masqué** (`opencode.py:8864-8865,8921-8923`) ; retour anticipé « titre » sans masque (`:8452-8455`). C'est le seul vecteur qui annule toute l'identité par IP |
| Remappage tool calls après changement de racine | Conforme | `opencode.py:11161-11204`, `free/station_identity.py:262-332` |
| Leviers diversité identité/TLS, console | Conforme | Éteints par défaut, une version vérifiée, JA3 jamais touché, console double opt-in (`free/runtime_identity.py:54-84`, `opencode.py:7102-7125`, `free/console_auth.py:31-73`) |
| Quota `last_ok_at` persisté | **Non-conforme (sqlite prod)** | Présent en dict/JSON (`free/quota_ledger.py:141,160,189,431`) mais la table `quota_buckets` n'a pas la colonne (`rotation/infrastructure/db/schema.sql:155-171`) et save/load sqlite l'ignorent (`:639-643,760-771`) → **perdu à chaque restart** |
| Règle 120 s après 200 (< 5 min, sans Retry-After) | Conforme en mémoire | `free/quota_ledger.py:458-471` (`rate-limited-after-200`, reset +120 s) |
| Rattrapage des lignes parquées au chargement | Partiel | sqlite uniquement, et remplace le vrai `last_ok_at` par `now` (`:674-683`) — « dernier 200 » fictif au boot |
| Bascule VPN bornée | Partiel | Retry borné ×3 conforme ; mais POST `wait=true` : timeout HTTP = wait + 135 s rejoué ×3 (`free/control_plane/client.py:454-457,488`) → pas de deadline globale 60 s (pire cas ≈ 3 × 195 s) |
| Ports de contrôle 8001-8006 | Partiel — **fragile** | Absents du compose principal (8000 non publié, `docker-compose.yml:273-274`) ; présents uniquement dans les 6 overlays `deploy/compose/` (image fork `gluetun-016:local`, `pull_policy: never`). Le runtime les applique via `vpn/compose_layout.py` + `vpn/manager.py:6638`, et les conteneurs live les ont bien (vérifié `docker port`). Mais un `docker compose up` nu sur le compose principal = image upstream **sans `/v1/vpn/switch`** ; stations 7-10 : aucun overlay |
| DNS échelle fail-open | **Partiel — priorité vérifiée dans le fork** | Compose principal force `doh` (`docker-compose.yml:76-78`) alors que son propre commentaire dit DoH mort (`:71-75`) ; overlays control-plane forcent `dot` + échelle `doh,dot,plain`, `DNS_FAIL_CLOSED=false` ; overlay dns-chain force `plain`. **Le fork est présent localement** (`gluetun/`, source Go complète, mais `/gluetun/` est dans `.git/info/exclude` : 0 fichier suivi, aucun `.gitmodules` — copie locale non versionnée) : `cmd/gluetun/main.go:393-398` active l'échelle seulement si `CONTROL_PLANE_ENABLED=true` **et** `DNS_LADDER` non vide ; `internal/dns/settings.go:121-126,79` installe le middleware échelle en **innermost** par-dessus le dialer legacy (construit d'abord `:48-79` selon `DNS_UPSTREAM_RESOLVER_TYPE`) ; `internal/dns/ladder_middleware.go:32-48` : échelle épuisée → `failClosed=false` retombe sur le legacy (`next.ServeDNS`), `failClosed=true` refuse (SERVFAIL). Donc en prod (`DNS_FAIL_CLOSED=false`) : **l'échelle prime, le type legacy ne sert qu'en dernier recours** — mais il reste invoqué à chaque épuisement, et le compose principal seul (sans overlay) n'active jamais l'échelle. Conteneurs live : `DNS_LADDER` présent, `HEALTH_RESTART_VPN=off` présent |
| Healthcheck indépendant DNS | Partiel | `HEALTH_SMALL_CHECK_TYPE=icmp` + `600s` conformes ; mais cible nommée `HEALTH_ICMP_TARGET_IPS` (pas `HEALTH_TARGET_ADDRESSES`) et **`HEALTH_RESTART_VPN: "off"` présent** dans les overlays — choix documenté anti-boucle, mais il masque un tunnel muet au lieu de le guérir. Healthcheck Docker dépend du DNS (`wget http://api.ipify.org`) |
| Routage découverte/probe | Partiel | Découverte + sonde bornées conformes (`config/discovery.py:746-923`) ; mais **gate absente/levée → promotion announce-only sans preuve** (`config/settings.py:1863-1869`) : modèles « free » 401/403 au premier appel réel |
| Tier + fallback pool | Partiel | Classification explicite avec garde anti-faux-free conforme ; mais un seul 200 efface cooldown **et** historique (`free/pool/__init__.py:2428-2434`), et la couche pool peut bloquer 900 s une IP que le ledger libère à 120 s (`:2464-2466` vs `free/quota_ledger.py:468`) — deux horloges divergentes, churn de rotations |

### Top 5 risques de la jambe free (classés)

1. **Corrélation par le prompt officiel (masquage fail-open)** — une exception dans
   `_free_mask_official_prompt` renvoie la capture hôte telle quelle : même chemin,
   même date pour toutes les IP. Aggravant : IP d'egress vide → identité = station
   seule, partagée entre les IP de la station.
2. **Perte de `last_ok_at` en base sqlite** — la règle 120 s/5 min est aveugle après
   restart ; seul le rattrapage heuristique évite le parcage à minuit, avec un
   « dernier 200 » fictif.
3. **DNS à trois configurations contradictoires** — selon le fichier chargé, DoH
   (mesuré mort), DoT ou plain. Priorité vérifiée dans le fork (`gluetun/`,
   présent mais non versionné) : avec `DNS_FAIL_CLOSED=false` l'échelle
   `doh,dot,plain` prime et le type legacy n'est que le dernier recours
   (`ladder_middleware.go:36-38`) ; sans overlay, l'échelle n'est jamais
   active. Reste le risque tunnel muet masqué par `HEALTH_RESTART_VPN=off`.
4. **Bascule VPN dépendante d'overlays manuels, sans deadline globale** — compose
   principal seul = pas de `/v1/vpn/switch` ; switch borné seulement par requête,
   pas globalement.
5. **Routage : promotion sans preuve + deux horloges de blocage divergentes** —
   ids promus sur annonce quand la sonde est absente ; pool (900 s) vs ledger (120 s).

### Ce qui fonctionne déjà (vérifié en live)

- Identité par IP réelle et distincte sur les stations sondées (project différent
  par IP, audit corrélation stations : 0 champ corrélé sur WARP-1/WARP-2).
- Règle 120 s après 200 implémentée en mémoire, retry switch borné ×3,
  échelle DNS fail-open posée dans les overlays, healthcheck icmp + 600 s.
- 6/6 stations NordVPN `connected`, 0 échec healthcheck sur 6 min, egress
  distincts confirmés (WARP-1/WARP-2/Nord-2, IPv4 distinctes ; WARP 2-12
  partagent l'IPv4 NAT `104.28.230.202` mais ont des IPv6 distinctes — le bucket
  quota IPv4 est donc partagé entre elles, point à intégrer au dimensionnement).

---

## 7. Plan priorisé

Ordre : d'abord ne plus casser (P0), puis la jambe free (P1), puis la structure (P2),
puis l'hygiène (P3). Chaque lot se termine par sa preuve ; pas de lot « big bang ».

### P0 — Rendre la preuve verte (avant tout refactor)

| # | Action | Preuve attendue |
|---|---|---|
| P0.1 | Corriger `free/rotation.py:570` : définir `_under_test()` (ou importer le helper canonique du projet) ; retirer le `except: pass` avalant ou loguer l'échec de restauration | ruff F821 = 0 ; test : état restauré au boot hors pytest |
| P0.2 | Trancher les 69 FAILED par groupe : aurora/pin-loop (10), DB cap wiring (9), rotation journal (6), quota verdict (5), chaos (4)… Pour chaque groupe : régression réelle → fix code ; dérive test/code → arbitrage explicite (corriger le test ou le code, jamais supprimer en douce) | Suite complète verte (même commande `-p no:socket -p no:homeassistant`) ; `comm` avant/après = 0 nouveau échec |
| P0.3 | Diagnostiquer les 519 ERROR de `ci_contracts.py` sur Windows (event loops proactor fermés) : la gate doit soit passer sur Windows, soit être documentée/skipée proprement sur `win32` — jamais rouge silencieuse | `python scripts/ci_contracts.py` exit 0 en local |
| P0.4 | Ruff : corriger les 156 erreurs (90 auto-fixables) ; rendre `ruff format --check` bloquant après un formatage dédié ; pinner ruff/pytest/mypy en CI via `requirements-dev.txt` | `ruff check .` exit 0 ; CI verte sur PR |
| P0.5 | Ajouter la branche courante aux triggers CI (ou imposer la PR comme chemin de merge unique) ; aligner `gate.ps1` sur `ci.yml` (`-m "not docker"` au lieu de `-k`, même périmètre mypy/pip-audit) | Push sur la branche déclenche la CI ; vert local ⇒ vert CI |
| P0.6 | Rendre les pas décoratifs honnêtes : `docker compose config` / `gunicorn --check-config` sans `\|\| echo skipped` (ou en `continue-on-error` assumé) ; `pip-audit -r requirements.txt` partout | Plus aucun pas « toujours vert » |

### P1 — Fiabiliser la jambe gratuite (cœur de cible)

| # | Action | Preuve attendue |
|---|---|---|
| P1.1 | **Masquage fail-closed** : échec de `_free_mask_official_prompt` → ne jamais renvoyer le corps capture ; masquer aussi le retour anticipé « titre » (`opencode.py:8452-8455,8864-8865,8921-8923`) ; IP vide → refuser de router (ou identité jetable par requête) au lieu de retomber sur la station seule (`free/station_identity.py:784`) | Tests : corps jamais non masqué ; 2 IP d'une même station → project/trace/racine distincts même pendant le rafraîchissement d'IP ; `scripts/audit_ip_correlation.py` vert |
| P1.2 | **Persister `last_ok_at` en sqlite** : colonne dans `quota_buckets` (`schema.sql:155-171`) + save/load (`free/quota_ledger.py:639-643,760-771`) ; le rattrapage au chargement utilise le vrai champ au lieu de `now` | Test restart : 200 → restart → 429 sans Retry-After < 5 min → cooldown 120 s (pas minuit) |
| P1.3 | **Une seule config DNS + versionner le fork** : le fork est présent (`gluetun/`) mais exclu du dépôt (`.git/info/exclude:/gluetun/`) — le versionner (sous-module ou dépôt lié) ou documenter sa livraison, sinon un clone frais ne reproduit ni `/v1/vpn/switch` ni l'échelle. Supprimer `DNS_UPSTREAM_RESOLVER_TYPE` forcé des trois sources (garder l'échelle fail-open `doh,dot,plain` + plain NordVPN en dernier étage ; le type legacy ne doit plus être qu'un filet documenté, voir `ladder_middleware.go:36-38`) ; trancher `HEALTH_RESTART_VPN` : soit on le retire (healthcheck icmp par IP + 600 s tenu), soit on documente pourquoi « off » reste et on ajoute un autre signal de tunnel muet ; aligner le healthcheck Docker sur des IP plutôt que `api.ipify.org` | `docker inspect` : aucun type legacy forcé, échelle active, 0 `ladder exhausted` sur 6 min, IP distinctes par station ; `git ls-files gluetun` non vide ou `.gitmodules` présent |
| P1.4 | **Bascule bornée globalement** : deadline totale côté client free/control_plane (pas seulement par requête : `client.py:454-457,488`) ; rendre les overlays control-plane obligatoires — soit dans le compose principal, soit avec un garde-fou au boot qui refuse de démarrer sans image fork/ports publiés | Un switch ne dépasse jamais la borne totale ; station sans overlay = erreur explicite au boot, pas échec silencieux |
| P1.5 | **Unifier les horloges de blocage** : la couche pool ne doit pas bloquer au-delà du verdict du ledger (900 s vs 120 s) ; un seul 200 n'efface pas tout l'historique modèle (confirmation en 2 temps) | Tests : IP libérée par le ledger = routable partout ; 429 global confirmé sur ≥2 IP avant cooldown modèle |
| P1.6 | **Routage** : promotion announce-only supprimée ou marquée `unproven` non routable tant que la sonde n'a pas parlé (`config/settings.py:1863-1869`) ; activer `stations.quality.enabled` après mesure (sondes légères, pas d'inférence) ; dimensionner la flotte WARP sur les IPv6 distinctes (l'IPv4 NAT partagée = 1 seul bucket) | `/api/free-models` : 0 modèle `served` non prouvé ; capacité affichée = buckets réels |
| P1.7 | Mesurer les leviers un par un, un seul à la fois, sur egress réellement distincts (baseline → identité → TLS, 200 + contenu sur Chat **et** Responses, 2 IP neuves) ; ne jamais activer UA+TLS ensemble sans validation individuelle | Tableau egress/levier/verdict ; aucun levier « validé » sans mesure live |

### P2 — Modularité (par extraction, façade de compat maintenue)

Ordre issu de l'audit monolithe (chaque extraction garde des alias de ré-export
dans `opencode.py` pour les 163 fichiers de tests qui l'importent) :

1. **Handlers + ponts streaming → `app/handlers/`** (`messages` 3 658 l.,
   `chat_completions` 3 012, `responses` 1 971, `systemone` + générateurs
   imbriqués). Pourquoi d'abord : plus gros spans, déjà adossés à `app/protocol`.
2. **Orchestration free → `free/engine.py`** (`_try_free_model_first`,
   `_open_free_stream`, cooldowns, probes, `_free_wire_body`) avec état explicite
   injecté (remplace `ContextVar` + globaux) — rend quota/429 testable sans boot.
3. **Boot → `server/lifespan.py`** (`lifespan` 1 192 l. + superviseurs subprocess
   dédupliqués ×4) — supprime 19 imports tardifs.
4. **DB writer → `app/db/writer.py`** (`_db_writer_loop`, `_save_request`,
   token counters) — extraction mécanique, ~700 lignes, retire la connexion
   créée à l'import.
5. **Routes admin restantes → `dashboard/routers/`** + rupture du cycle : sortir
   les 19 imports prod d'`opencode` vers des modules neutres
   (`_apply_station_count` → `ops/`, `_get_free_fp_kwargs` → `free/fp.py`, caches
   geo → `config/geo.py`). C'est l'étape qui supprime réellement le cycle
   `opencode ⇄ dashboard/free` et le risque de double exécution.
6. **Dé-substituer les nouveaux monolithes** : `free/pool/__init__.py` (8 907 l.)
   et `vpn/manager.py` (11 576 l.) en sous-modules par responsabilité, avec le
   même test de taille (`test_module_size_gate`) comme garde-fou — il doit passer
   sans relever la baseline.

Critère de sortie P2 : aucun fichier prod > 1 500 lignes hors baseline assumée et
justifiée ; `module_size_audit` vert ; imports tardifs dans `opencode.py` en forte
baisse ; plus aucun import prod d'`opencode` hors façade.

### P3 — Hygiène & gates durables

| # | Action |
|---|---|
| P3.1 | Durcir ruff par paliers : réactiver `B023`, appliquer `E501` (ou assumer `line-length` déclarative), ajouter `S` (sécurité) et `PERF`/`SIM` en mode warning puis bloquant |
| P3.2 | Mypy par paliers : `check_untyped_defs=true` sur les packages extraits (P2), puis extension de la liste bloquante à `free/`, `vpn/`, `app/protocol/` |
| P3.3 | Seuils de couverture **par module** sur les critiques (`vpn/manager.py`, handlers protocole, `free/pool`) en plus du global 60 % ; traiter les 67 « pending » : implémenter ou supprimer (jamais de skip éternel) |
| P3.4 | Tests docker : un job CI dédié (pas le gate par défaut) ; xfail en `strict=True` ; ne plus dépendre de fichiers gitignorés (`_research/`, `logs/`) — fixtures versionnées |
| P3.5 | Nettoyage d'arbre : supprimer/ignorer les `tmp_*`, `*.bak*`, `*_reverify.xml`, `ruff_*.json` ; archiver les 13 `PLAN_*.md` racine dans `docs/` ; intégrer ou supprimer `test_free_quota.py` et les scripts `tmp_*` de `scripts/` |
| P3.6 | Ajouter les 3 clés `ip_rotation.ip_quota.connection_probe_*` absentes de `config.yaml` (ou retirer leur lecture) — plus aucun réglage fantôme |
| P3.7 | Épingler les sha256 des binaires Docker/compose du `Dockerfile` (TODO déjà noté ligne 27-28) |

## 8. Ce qui n'a pas été vérifié (limites de cet audit)

- **Non vérifié en live** : un appel free réel de bout en bout sur Chat+Responses
  par station (les sondes quota consomment le budget des IP — une seule sonde par
  IP candidate, jamais sur une IP qui sert). Les preuves ci-dessus sont : statut
  API (`tunnel_up_full`, `client_usable` en attente de preuve client),
  egress IP distincts, corrélation stations, logs healthcheck 6 min.
- Le fork Gluetun est **présent localement** (`gluetun/`, source Go complète,
  image `gluetun-016:local` construite le 2026-12-13) mais **non versionné**
  (`/gluetun/` dans `.git/info/exclude`, 0 fichier suivi, pas de `.gitmodules`) :
  la priorité échelle vs type legacy a pu être lue dans le code (voir §6), mais
  rien ne garantit que ce dossier local = le code de l'image déployée, ni qu'un
  clone frais reproduise le fork. À versionner ou à documenter comme livrable
  séparé (voir P1.3).
- La ligne de totaux pytest est tronquée dans le log (encodage UTF-16 de
  PowerShell) : le nombre de passed/skipped est estimé (~10 300 items collectés),
  le nombre de FAILED (69) est exact.
- Les 519 ERROR des contrats sont très probablement un artefact d'environnement
  Windows (event loops) et non 519 régressions — mais tant que la gate ne passe
  pas en local, elle ne prouve rien dans les deux sens (P0.3).
- `pip-audit` : les 754 vulnérabilités portent sur l'environnement Python local
  complet, pas sur le seul périmètre du projet.
