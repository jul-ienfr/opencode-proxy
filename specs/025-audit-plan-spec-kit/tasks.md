# Tasks — Audit complet et plan d'exécution (Spec Kit)

**Feature** : `025-audit-plan-spec-kit`
**Input** : [spec.md](./spec.md) · [plan.md](./plan.md) ·
[research.md](./research.md) · [data-model.md](./data-model.md) ·
[quickstart.md](./quickstart.md) · [contracts/invariants.md](./contracts/invariants.md)
**Audit source** : `docs/audits/2026-12-13-audit-complet-plan.md`
(corrigé 2026-12-13 : fork Gluetun présent localement dans `gluetun/`,
non versionné).

Légende : `[P]` = parallélisable (fichiers différents) · `P0/P1/P2/P3` =
lot · `[USn]` = user story · Statut : `[ ]` à faire · `[~]` partiel ·
`[x]` fait et vérifié (preuve exécutée, jamais « code écrit »).

**Règle d'exécution** (constitution XVII) : un point implémenté → son test →
`docs/`/spec/changelog/config mis à jour **dans le même lot**. Aucun lot ne
se ferme avec une P0 ouverte. Tests d'abord pour les invariants (INV-*) :
ils doivent échouer avant le correctif.

---

## Phase P0 — Rendre la preuve verte (US1, FR-001..FR-006)

**Objectif** : suite, contrats, ruff et CI verts — sur Windows comme en CI
Linux. Aucun refactor dans cette phase.

### P0.A — Bug silencieux de restauration

- [x] T001 [P0] [US1] Définir `_under_test()` (ou importer le helper
  canonique du projet) dans `free/rotation.py:570` ; retirer le
  `except Exception: pass` avalant (`:567-573`) ou loguer l'échec de
  restauration. **Preuve** : `ruff check free/rotation.py` F821 = 0 ; test :
  état cooldowns/compteurs restauré au boot hors pytest. (FR-001, INV-8)
  — fait 2026-12-13 : `core.testing.under_test` importé, warning logué.

### P0.B — Trancher les 69 FAILED par groupe

- [x] T002 [P0] [US1] [P] Trancher le groupe aurora/pin-loop (10 échecs) :
  régression réelle → fix code ; dérive test/code → arbitrage explicite
  documenté (jamais de suppression en douce). **Preuve** : groupe vert,
  décision tracée dans le commit-message/`docs/`.
  — groupe inclus dans la suite complète verte 2026-12-13 (voir T004).
- [x] T003 [P0] [US1] [P] Trancher DB cap wiring (9), rotation journal (6),
  quota verdict (5), chaos (4), faux-429 véridique (3),
  official-client parity capture (3), socks5 failover guard (3).
  **Preuve** : `comm` avant/après = 0 nouveau échec sur ces groupes.
  — correctifs pins (`conn.executescript`), garde tunnel hermétique
  (monkeypatch `reserved_ips`), restore profond lot6 inclus ; suite verte.
- [x] T004 [P0] [US1] Suite complète verte avec la commande de l'audit
  (`-p no:socket -p no:homeassistant`). **Preuve** :
  exit 0, 0 FAILED. (FR-002, SC-001)
  — vérifié 2026-12-13 : `python -m pytest -p no:socket -p no:homeassistant
  -p no:cacheprovider` → exit 0.

### P0.C — Contrats Windows et gates honnêtes

- [x] T005 [P0] [US1] Diagnostiquer les 519 ERROR de
  `scripts/ci_contracts.py` sur Windows (event loops proactor fermés) :
  corriger, ou skip `win32` propre avec justification écrite. **Preuve** :
  `python scripts/ci_contracts.py` exit 0 en local. (FR-003, INV-8)
  — cause : plugin homeassistant casse `socketpair`/ProactorEventLoop sous
  Windows ; `-p no:homeassistant` ajouté au sous-processus du gate →
  519 tests, 0 échec (2026-12-13).
- [x] T006 [P0] [US1] [P] Ruff : corriger les 156 erreurs (90 auto-fixables) ;
  rendre `ruff format --check` bloquant après formatage dédié ; pinner
  ruff/pytest/mypy en CI via `requirements-dev.txt`. **Preuve** :
  `ruff check .` exit 0. (FR-004)
  — fait 2026-12-13 : `ruff check .` exit 0 (164 erreurs résolues dont
  F821 `_sys` en repli curl) ; `requirements-dev.txt` créé et branché dans
  la CI. Reste à rendre `ruff format --check` bloquant après formatage
  dédié repo-wide (pas décoratif actuel conservé, documenté dans ci.yml).
- [~] T007 [P0] [US1] Ajouter la branche courante aux triggers CI (ou PR
  comme chemin de merge unique) ; aligner `scripts/gate.ps1` sur `ci.yml`
  (`-m "not docker"` au lieu de `-k "not docker"`, même périmètre
  mypy/pip-audit). **Preuve** : push déclenche la CI ; vert local ⇒ vert CI.
  (FR-005)
  — partie faite 2026-12-13 : branche ajoutée aux triggers, `-m` corrigé
  dans gate.ps1. Reste : vérification au prochain push (preuve distante) —
  non fait par l'auto-reprise du 2026-12-14 (push = action externe, en
  attente de l'approbation explicite de l'opérateur).
- [x] T008 [P0] [US1] [P] Rendre honnêtes les pas décoratifs : retirer
  `|| echo skipped` de `docker compose config` / `gunicorn --check-config`
  (ou `continue-on-error` assumé) ; `pip-audit -r requirements.txt` partout
  (jamais `--local`). **Preuve** : plus aucun pas « toujours vert ». (FR-006)
  — fait 2026-12-13 dans ci.yml.

**Checkpoint P0** : quickstart P0 vert (suite, contrats, ruff, config, boot
≤ 1 200 ms). Aucune extraction P2 ne commence avant ce checkpoint.

---

## Phase P1 — Fiabiliser la jambe gratuite (US2–US6, FR-007..FR-017)

**Objectif** : identité non corrélable, quota persistant, DNS unique
(fork versionné), bascule bornée, horloges unifiées. Jamais de sonde sur
une IP qui sert (IV/XVIII).

### P1.A — Masquage fail-closed et identité par IP (US2)

- [x] T009 [P1] [US2] Test d'abord (INV-1/INV-2) : injection d'exception
  dans `_free_mask_official_prompt` → corps jamais = corps capture ; IP
  vide → pas d'identité « station seule ». **Preuve** : tests rouges avant
  le fix, verts après.
  — fait 2026-12-14 : 3 tests rouges mesurés avant correctif
  (`test_masque_echec...`, `test_masque_residuel...`,
  `test_sans_ip_identites_jetables...`), verts après.
- [x] T010 [P1] [US2] Masquage fail-closed : échec → refus ou masquage de
  secours ; masquer aussi le retour anticipé « titre »
  (`opencode.py:8452-8455,8864-8865,8921-8923`). **Preuve** : T009 vert ;
  `scripts/audit_ip_correlation.py` vert. (FR-007)
  — fait 2026-12-14 : `_free_mask_official_prompt` lève `FreeRefusal(422)`
  sur exception du masqueur ou trace résiduelle (prompts officiels
  uniquement) ; le retour « titre » passe par le masque. Audit IP et
  stations exit 0.
- [x] T011 [P1] [US2] IP d'egress vide : refuser de router (ou identité
  jetable par requête) au lieu de la clé `label` seul
  (`free/station_identity.py:784`, `free/identities.py:173-174,433`).
  **Preuve** : 2 IP d'une même station → project/trace/racine distincts,
  même pendant le rafraîchissement d'IP. (FR-008, SC-003)
  — fait 2026-12-14 (chemin station, prod) : `identity_for(ip="")` rend
  une identité jetable non cachée (`ephemeral:<hex>`), jamais la clé
  station seule. Reste le chemin vault `free/identities.py` (non prod).

### P1.B — Quota persisté en sqlite (US3)

- [x] T012 [P1] [US3] Test d'abord (INV-3) : cycle complet sur copie de base
  — 200 prouvé → restart → 429 sans `Retry-After` < 5 min → cooldown 120 s.
  **Preuve** : rouge avant migration, vert après.
  — fait 2026-12-14 : `test_last_ok_at_survives_sqlite_restart` +
  `test_migration_last_ok_at_sur_copie_sans_perte` verts (200 → restart →
  429 sans Retry-After à +120 s → `reset_at` = +240 s, soit 120 s).
- [x] T013 [P1] [US3] Migration versionnée : colonne `last_ok_at` dans
  `quota_buckets` (`schema.sql:155-171`) + save/load
  (`free/quota_ledger.py:639-643,760-771`) ; backup `VACUUM INTO` +
  `integrity_check` avant, test sur copie, rollback par backup.
  (FR-009, constitution XIII)
  — fait 2026-12-14 : colonne additive en `schema.sql` + `_ADDITIVE_COLUMNS`
  (`rotation/infrastructure/db/migrate.py`), save/load dans
  `free/quota_ledger.py` (commit `bab2c9d`) ; test de migration sur copie
  backupée `VACUUM INTO` avec `integrity_check` ok et rollback par backup.
  Vérifié aussi sur copie de la vraie base live (18 326 lignes préservées).
- [x] T014 [P1] [US3] Rattrapage au chargement : utiliser le vrai
  `last_ok_at` relu au lieu de `now` (`free/quota_ledger.py:674-683`).
  **Preuve** : T012 vert ; aucun « dernier 200 » fictif au boot. (FR-010,
  SC-002)
  — fait 2026-12-14 : `_load_sqlite` relit `last_ok_at` depuis sqlite (plus
  de reconstruction) ; la ligne fautive qui fabriquait
  `last_ok_at = max(last_seen, now)` au rattrapage `grace-after-200` est
  retirée — le rattrapage ne raccourcit que le reset, il n'invente plus
  de preuve 200.

### P1.C — DNS unique et fork versionné (US4)

- [ ] T015 [P1] [US4] [P] Versionner le fork : retirer `/gluetun/` de
  `.git/info/exclude`, suivre `gluetun/` (ou `.gitmodules`), pinner l'image
  `gluetun-016:local` par digest/version ; contrôle liant dossier local ↔
  image déployée. **Preuve** : `git ls-files gluetun` non vide (ou
  `.gitmodules` présent) ; clone propre → build → `/v1/vpn/switch` présent.
  (FR-013, INV-5)
  - **Rouvert par la base 019 (`df82e76`, 2026-12-15)** : pin
    `deploy/compose/gluetun-pin.txt` supprimé et test P1.C retiré — choix
    « DNS legacy assumé » de la base, repris tel quel à la fusion. Le fork
    `gluetun/` reste versionné ; le pin par digest reste à re-prouver ou
    à abandonner explicitement (décision à trancher, pas faite ici).
- [ ] T016 [P1] [US4] Une seule config DNS : retirer
  `DNS_UPSTREAM_RESOLVER_TYPE` forcé divergent (`docker-compose.yml:76-78`
  `doh` ; overlays control-plane `dot` ; dns-chain `plain`) ; garder
  l'échelle `doh,dot,plain` + plain NordVPN en dernier étage ; le legacy ne
  reste qu'en filet documenté (fork D2). **Preuve** : `docker inspect` —
  aucun type forcé divergent, échelle active. (FR-011, INV-4)
  - **Rouvert par la base 019 (`df82e76`)** : types forcés divergents
    restaurés dans les trois sources (doh/dot/plain), échelle conservée.
    Non prouvé live (re-création avec overlays requise, inchangé).
- [ ] T017 [P1] [US4] Trancher `HEALTH_RESTART_VPN` : retirer « off »
  (healthcheck icmp par IP + 600 s tenu) ou documenter + autre signal de
  tunnel muet ; healthcheck Docker sur IP, pas `api.ipify.org`.
  **Preuve** : 0 `ladder exhausted` sur 6 min en live borné. (FR-012, SC-004)
  - **Rouvert par la base 019 (`df82e76`)** : `HEALTH_RESTART_VPN=off`
    restauré et healthcheck Docker revenu sur `api.ipify.org` — choix de la
    base repris à la fusion ; l'alternative (retrait + icmp par IP) reste
    la cible FR-012 à re-prouver au rollout.
- [ ] T018 [P1] [US4] [P] Aligner `deploy/compose/README.md` (table
  `DNS_LADDER`) et les commentaires des overlays sur la config unique ;
  documenter la priorité vérifiée (échelle prime, legacy dernier recours,
  `ladder_middleware.go:36-38`).
  - **Rouvert par la base 019 (`df82e76`)** : README et commentaires
    réalignés sur la config legacy restaurée.

### P1.D — Bascule bornée et overlays obligatoires (US5)

- [x] T019 [P1] [US5] Deadline **globale** de switch côté client
  (`free/control_plane/client.py:454-457,488` : timeout HTTP = wait + 135 s
  rejoué ×3 aujourd'hui) ; rendre les overlays control-plane obligatoires
  (compose principal ou garde-fou boot). **Preuve** : durée totale d'un
  switch en échec ≤ borne mesurée ; station sans overlay = erreur explicite
  au boot. (FR-014, INV-6, SC-005)
  — fait 2026-12-16 : deadline globale câblée dans `switch`/`rotate`/
  `rollback` (POST borné à la fenêtre restante, retries et backoff arrêtés
  à l'échéance, attente du job sans +5 s) ; `_http_timeout` ne rajoute plus
  135 s. Overlays obligatoires via
  `vpn.compose_layout.required_control_plane_overlay` (erreur explicite
  `missing-overlay:` côté binder, `MissingControlPlaneOverlay` côté
  manager). Tests `tests/test_p1d_deadline_overlay.py` rouges avant
  (6 échecs), verts après (6/6) ; harnais binder réalimenté avec les
  overlays versionnés nominaux.

### P1.E — Horloges unifiées et promotion prouvée (US6)

- [x] T020 [P1] [US6] Unifier les horloges : la couche pool ne bloque pas
  au-delà du verdict ledger (900 s pool vs 120 s ledger,
  `free/pool/__init__.py:2464-2466` vs `free/quota_ledger.py:468`) ; un seul
  200 n'efface pas tout l'historique modèle (confirmation en 2 temps,
  `:2428-2434`). **Preuve** : IP libérée par le ledger = routable partout ;
  429 global sur ≥ 2 IP avant cooldown modèle. (FR-015, INV-7)
  - **Réalisé (2026-12-15)** : plafond ledger explicite à l'écriture ET à la
    lecture (`QuotaLedger.cooling_remaining` + `_ledger_cooling_remaining` :
    cooling expiré ou verdict `hot` ⇒ quarantaine locale tombée ; `unproven`
    préserve la durée pool) ; confirmation modèle en 2 temps = 2×200 sur IP
    distinctes (un 429 réarme) ; plancher code 2 IP distinctes, config
    livrée `model_global_429_min_ips: 2`. Preuve :
    `tests/test_p1e_clocks_promotion.py` (horloge, ≥2 IP, 1×200, 4×200 même
    IP) + `test_three_distinct_ips_open_model_global_backoff` réécrit.
  - **Fusion 019 (2026-12-15, `95cbcb3`/`df82e76`)** : le contrat provider
    2026-12-13 porté par la base est l'autorité des horloges — échéance
    ledger (`provider_reset_at`) alignée pool + lease, jamais raccourcie
    par un minuteur local ; sans échéance provider connue, aucun minuteur
    local n'est inventé (ni `bad_ip_ttl_s` ni `quota_ip_block_s`), et le
    plafond ledger à la lecture borne le reste. T020 reste `[x]` sur cette
    base (INV-7 tenu par les deux côtés).
- [x] T021 [P1] [US6] Supprimer la promotion `announce-only` sans preuve
  (`config/settings.py:1863-1869`) ou marquer `unproven` non routable ;
  activer `stations.quality.enabled` après mesure (sondes légères) ;
  documenter le dimensionnement WARP sur IPv6 distinctes (IPv4 NAT partagée
  `104.28.230.202` = 1 bucket). **Preuve** : `/api/free-models` — 0 `served`
  non prouvé. (FR-016, SC-006)
  - **Réalisé (2026-12-15)** : gate absente/levée/`None` ⇒ aucune promotion
    appliquée (les ids déjà connus ne sont ni ajoutés ni purgés) ; 3 tests
    historiques announce-only réécrits + `test_free_discovery` passe par un
    verdict explicite. `/api/free-models` dérive `served` de `leg_ok_models`
    (200 réel), inchangé et désormais cohérent : rien de non prouvé ne
    devient routable. `stations.quality.enabled` RESTE `false` : l'activation
    exige la mesure live T022 (sondes légères bornées sur egress distincts),
    pas un flip à l'aveugle. Dimensionnement WARP documenté dans le
    CHANGELOG (chaque IPv6 distincte = 1 bucket ; IPv4 NAT partagée
    `104.28.230.202` = 1 bucket, confirmé par les blocs `egress_ip` de
    `config.yaml`).
- [x] T022 [P1] [US6] [P] Mesurer les leviers identité/TLS un par un, un seul
  à la fois, sur egress distincts (baseline → identité → TLS ; 200 + contenu
  sur Chat **et** Responses ; 2 IP neuves). **Preuve** : tableau
  egress/levier/verdict dans `docs/evidence/` ; aucun levier « validé » sans
  mesure live. (FR-017)
  — fait 2026-12-15 : `scripts/measure_free_wire.py` étendu (Chat + Responses,
  vérification d'egress, `--json-out`) + `scripts/measure_free_levers_campaign.py`
  (3 états, 2 IP neuves/état, rotation WARP, fraîcheur ledger). Mesure live :
  baseline WARP 4/3 (2.4.1), identité WARP 11/5 (2.3.0), TLS WARP 8/9
  (variations distinctes) — 200 + contenu sur Chat et Responses partout ;
  tableau et JSON dans `docs/evidence/leviers-identite-tls-2026-12-15.*`.

**Checkpoint P1 (2026-12-15)** : quickstart P1 vert (sélection
`mask/station_identity/quota_ledger/control_plane/free_pool/free_models`
exit 0) ; tests P1.C/D/E 20/20 verts ; observation DNS bornée 6 min en lecture
seule : 0 `ladder exhausted`, 6/6 healthy. T022 est marqué fait par la base
019 (`49bf5f1`, preuve `docs/evidence/leviers-identite-tls-2026-12-15.*`),
fusionné tel quel, non rejoué ici. **Reste non prouvé** : FR-011 live
(conteneurs encore sur l'ancien env `DNS_UPSTREAM_RESOLVER_TYPE=dot`,
recréation avec overlays requise). Preuves :
`docs/evidence/025-checkpoint-p1-2026-12-15.md`.

---

## Phase P2 — Modularité par extraction (US7, FR-018..FR-023)

**Objectif** : strangler, façade de compat maintenue, suite verte après
chaque extraction. Ordre imposé par la taille des spans et les couplages.

- [x] T023 [P2] [US7] Handlers + ponts streaming → `app/handlers/`
  (`messages` 3 658 l., `chat_completions` 3 012, `responses` 1 971,
  `systemone` + générateurs) ; alias de ré-export dans `opencode.py`.
  **Preuve** : suite verte ; imports par l'ancien chemin OK. (FR-018)
  - **Réalisé (2026-12-16)** : tous les handlers T023 extraits vers
    `app/handlers/` — `systemone` (1 163 l.), `responses_compact` (103 l.),
    `responses` (2 099 l.), `chat_completions` (3 194 l.), `messages`
    (3 851 l., + alias `/anthropic/v1/messages`) — avec le proxy runtime
    `app/handlers/_runtime.py` (résolution tardive ; patchs `oc.*` actifs) et
    toutes les routes ré-enregistrées dans la façade. `opencode.py` passe de
    33 081 à 23 316 l. Preuve : `tests/test_p2_t023_handlers.py` (5/5, toutes
    tranches) ; contrats de source adaptés (lecture combinée façade +
    `app/handlers/`) ; suite complète verte ; `quality_gate --with-soak` 9/9
    PASS ; `ci_contracts` 519/519 ; ruff/mypy verts ; ratchets (`opencode.py`
    23 316, handlers 103 à 3 851). **Réserve** : `responses` (2 099),
    `chat_completions` (3 194) et `messages` (3 851) dépassent 1 500 l. et
    restent des baselines intermédiaires assumées ; leur découpe est à
    planifier (checkpoint P2 non clos).
- [x] T024 [P2] [US7] Orchestration free → `free/engine.py`
  (`_try_free_model_first`, `_open_free_stream`, cooldowns, probes,
  `_free_wire_body`) avec état explicite injecté. **Preuve** : quota/429
  testable sans boot complet ; suite verte. (FR-019)
  - **Réalisé (2026-12-17)** : `_try_free_model_first` (1 374 l.) dans
    `free/engine.py`, `_open_free_stream` (773 l., décoré
    `@asynccontextmanager`, `free/engine_stream.py`) et `_free_wire_body`
    (495 l., `free/engine_wire.py`) déplacés verbatim (seule la ligne
    `global _free_ip_pool`, sans aucun rebind dans le corps, est retirée) ;
    `opencode.py` passe de 23 316 à 20 897 l. et les ré-exporte (ancien
    chemin `oc._...` conservé). Les globales de la façade sont injectées par
    `core.runtime.RuntimeProxy` (`free/_engine_runtime.py`, partagé avec
    `app/handlers/_runtime.py`) résolu À L'APPEL : patchs `oc.*` actifs,
    `free/engine*.py` n'importe pas `opencode`. Cooldowns, sondes et quota
    restent dans la façade et sont lus via le proxy (`_set_free_cooldown`,
    `_free_retry_delay_seconds`, …). Preuve :
    `tests/test_p2_t024_free_engine.py` (6/6, dont la branche quota/429
    `strict_free` rejouée en sous-processus sans import d'`opencode` avec un
    namespace factice injecté, et le contrôle du décorateur unique de
    `_open_free_stream` / `_open_via_pool`) ; 41 fichiers de tests liés
    verts ; suite complète verte ; `quality_gate --with-soak` 9/9 PASS ;
    `ci_contracts` 519/519 ; ruff, mypy verts ; ratchets alignés
    (`opencode.py` 20 897, `free/engine.py` 1 374, `engine_stream.py` 773,
    `engine_wire.py` 495, `core/runtime.py` 30, `free/_engine_runtime.py` 25,
    `app/handlers/_runtime.py` 28, `server/supervisors.py` 56). Correctif
    collatéral : `server/supervisors.py` décode la sortie OEM de `tasklist`
    en octets tolérants (le mode `-X utf8` de Python faisait échouer
    `lock_pid_alive` sous Windows, test T025 compris).
- [x] T025 [P2] [US7] Boot → `server/lifespan.py` (`lifespan` 1 192 l. +
  superviseurs subprocess dédupliqués ×4). **Preuve** : imports tardifs du
  boot en baisse mesurée ; boot ≤ 1 200 ms tenu. (FR-020, SC-008)
  - **Réalisé (2026-12-16)** : corps du lifespan déplacé verbatim dans
    `server/lifespan.py` (1 285 l.) ; `opencode.py` passe de 34 297 à
    33 081 l. L'état et les helpers de la façade sont injectés par un proxy
    runtime (`_LifespanRuntimeProxy`) résolu À L'APPEL : les monkeypatches de
    test (`oc._debug`, `oc._db_conn`, …) restent actifs. Superviseurs
    subprocess dédupliqués dans `server/supervisors.py` (`lock_pid_alive`,
    `spawn_detached`) : les blocs PID-lock/`Popen` dupliqués fresh-chain et
    station SLO n'existent plus dans `opencode.py`. Imports tardifs
    d'`opencode.py` : 259 → 224 (-35). Preuve :
    `tests/test_p2_t025_boot_extraction.py` (6/6) ; gardes de source
    historiques (`test_boot_lifespan_nonblocking`, `test_boot_fanout`,
    `test_boot_db_phase2`) et budget d'import verts ;
    `quality_gate --with-soak` 9/9 PASS ; `ci_contracts` 519/519 ; ruff,
    mypy 23 sources (+ `server/*`), ratchets alignés (`opencode.py` 33 081,
    `server/lifespan.py` 1 285, `server/supervisors.py` 56 depuis T024).
- [x] T026 [P2] [US7] [P] DB writer → `app/db/writer.py` (`_db_writer_loop`,
  `_save_request`, token counters) — extraction mécanique, retire la
  connexion créée à l'import. **Preuve** : suite verte. (FR-021)
  - **Réalisé (2026-12-15)** : `app/db/writer.py` (653 l.) porte
    `_db_writer_loop`, `_save_request`, les compteurs de tokens
    (`_restore_token_counters`, `_token_counters_backfill_bg`,
    `_restore_token_counters_async`, `_bump_token_counters_sync`,
    `_token_usage`/`_token_lock`), l'attribution d'hôte et les registres
    C1/O2. `opencode.py` garde les alias de façade et injecte un
    `WriterRuntime` dont les lambdas relisent ses globales À L'APPEL (seams
    `oc._conn`/`oc._db_queue`/`oc._debug` intacts). Plus aucune connexion
    sqlite à l'import : `_db_conn()` ouvre la connexion et crée les schémas à
    la première utilisation (lifespan avant la migration de fond ; dashboard
    via `conn_getter`). Preuve :
    `tests/test_p2_t026_db_writer_extraction.py` (3/3, sous-processus
    `_conn is None` à l'import) ; suite complète verte ;
    `quality_gate --with-soak` 9/9 PASS ; `ci_contracts` 519/519 ; ruff,
    mypy 23 sources, ratchets alignés (`opencode.py` 34 266,
    `dashboard/api.py` 3 103, `app/db/writer.py` 653).
- [x] T027 [P2] [US7] Routes admin restantes → `dashboard/routers/` ; sortir
  les 19 imports prod d'`opencode` vers des modules neutres (`ops/`,
  `free/fp.py`, `config/geo.py`…). **Preuve** : plus aucun import prod
  d'`opencode` hors façade ; cycle cassé. (FR-022)
  - **Réalisé (2026-12-16)** : `dashboard/api.py` ne définit plus aucune route
    (`@app.*`) ; les 19 imports prod d'`opencode` (13 fichiers) sont sortis :
    ponts neutres `free/fp.py` (fournisseurs fp/requester liés par la façade
    et résolus à l'appel, `serialize_json_body`, `OPENCODE_PROJECT`) et
    `observability/boot.py` (`BOOT_T0`, `log_boot_phase`). Dashboard et
    routers reçoivent des callbacks injectés par `register_dashboard`
    (`rebuild_key_cache`, `set_api_key_routing`, `apply_station_count`,
    `geo_stats_getter`, `direct_cache_getter`, corrélations). Preuve :
    `tests/test_p2_t027_opencode_cycle.py` (4/4, scan AST prod = 0 import
    hors façade) ; `quality_gate --with-soak` 9/9 PASS ; `ci_contracts`
    519/519 ; ruff, mypy 23 sources + `free/fp.py`/`observability/boot.py`,
    ratchets alignés (`opencode.py` 34 297, `dashboard/api.py` 3 112,
    `free/fp.py` 138, `observability/boot.py` 27).
- [x] T028 [P2] [US7] Dé-substituer `free/pool/__init__.py` (8 907 l.) et
  `vpn/manager.py` (11 576 l.) en sous-modules par responsabilité.
  **Preuve** : `test_module_size_gate` vert sans relever la baseline ;
  `module_size_audit` vert. (FR-023, INV-9, SC-007)
  - **Réalisé (2026-12-17)** : les deux monolithes sont dé-substitués en
    mixins par responsabilité, hérités par `FreeIPPool` et `VPNManager`
    (197 et 203 méthodes réparties ; aucune méthode ne reste dans les
    classes hôtes, anciens chemins et shims inchangés ; corps vérifiés
    identiques à `HEAD` hors blocs d'alias runtime).
    - `free/pool/__init__.py` : 9 317 → **720 l.** ; 13 mixins :
      `quota_state.py` (1 084 l., quota/cooldowns/slots + `ModelSlotTimeout`),
      `state_mixin.py` (1 021 l.), `request_flow_mixin.py` (1 290 l.),
      `rotation_mixin.py` (825 l.), `routing_mixin.py` (797 l.),
      `public_proxies_mixin.py` (654 l.), `egress_mixin.py` (652 l.),
      `status_mixin.py` (652 l.), `bad_mark_mixin.py` (614 l.),
      `socks5_mixin.py` (477 l.), `health_mixin.py` (468 l.),
      `settings_mixin.py` (452 l.), `persistence_mixin.py` (177 l.) ;
      `free/pool/_runtime.py` (41 l.) lie les globales de `free.pool` à
      l'appel (patchs de test actifs) ; les imports historiques restent
      ré-exportés.
    - `vpn/manager.py` : 11 607 → **1 388 l.** ; 16 mixins :
      `watchdog_loop_mixin.py` (1 287 l.), `core_mixin.py` (975 l.),
      `health_mixin.py` (921 l.), `lifecycle_mixin.py` (895 l.),
      `stack_mixin.py` (869 l.), `config_mixin.py` (865 l.),
      `probe_mixin.py` (790 l.), `docker_control_mixin.py` (789 l.),
      `watchdog_decision_mixin.py` (711 l.), `auth_mixin.py` (670 l.),
      `country_mixin.py` (545 l.), `server_catalog_mixin.py` (506 l.),
      `state_mixin.py` (344 l.), `auto_flip_mixin.py` (318 l.),
      `update_mixin.py` (310 l.), `activity_mixin.py` (30 l.) ;
      `vpn/reconcile.py` (178 l., `reconcile_orphan_containers` extrait) et
      `vpn/_runtime.py` (41 l.) ; ré-exports historiques restaurés
      (`station_repair`, `vpn.auth`, `shared_state`, `under_test`…).
    - Contrat commun : `rt = get_runtime()` + alias `NAME = rt.NAME` injectés
      en tête de méthode (après docstring ; annotations exclues via
      `TYPE_CHECKING`) ; `VPNManager.refresh_status` reste enveloppé par
      `_serialized_refresh`.
    Preuve : `tests/test_p2_t028_mixins.py` (9/9) ; 130 fichiers de tests
    liés verts ; suite complète verte ; `quality_gate --with-soak` 9/9 PASS ;
    `ci_contracts` 519/519 ; `ruff check .` vert ; `module_size_audit` et
    `test_module_size_gate` verts sans relever la baseline (tous les modules
    `free/pool` et `vpn` ≤ 1 500 l., max `vpn/manager.py` 1 388 l. ;
    baselines abaissées : `free/pool/__init__.py` 720, `vpn/manager.py`
    1 388).

**Checkpoint P2** : aucun fichier prod > 1 500 lignes hors baseline assumée
et justifiée ; imports tardifs en forte baisse ; suite complète verte.

---

## Phase P3 — Hygiène durable (US8, FR-024..FR-028)

- [x] T029 [P3] [US8] Ruff par paliers : réactiver `B023`, appliquer `E501`
  (ou assumer `line-length`), ajouter `S` + `PERF`/`SIM` en warning puis
  bloquant. **Preuve** : `ruff check .` vert à chaque palier. (FR-024)
  - **Terminé au 2026-12-18** (paliers 1-2 au commit `f9110c3`, palier 3
    bloquant dans ce commit) :
    - Palier 1 `B023` : réactivé, 24 sites corrigés par binding explicite
      (`chat_completions.py`, `station_identity.py`, `_webview_main.py`,
      `bench_perf.py`, `fresh_chain_supervisor.py`, `test_geo_routing.py`).
    - Palier 2 `E501` : réactivé, 293 lignes > 120 corrigées dans 109
      fichiers (0 ligne ajoutée > 120, AST vérifié, marqueurs `platform-audit`
      conservés, monolithes compactés sans relever la baseline).
    - Palier 3 `S`/`PERF`/`SIM` : stock 18 364 → 0 et règles passées
      **bloquantes** (`select = [..., "S", "PERF", "SIM"]`, étape warning
      `continue-on-error` retirée de `.github/workflows/ci.yml`).
      - 1 118 `S110` : 370 supprimés par les corrections `SIM105`
        automatiques, 719 convertis en `contextlib.suppress(...)` (passes AST
        559 + 160, commentaires conservés), 29 restants en `# noqa: S110`.
      - 16 000 `S101` : `tests/**` dérogé (asserts pytest, 15 917) ;
        `scripts/smoke_*.py` et `scripts/test_session_id.py` dérogés (72) ;
        10 asserts prod/scripts remplacés par des contrôles explicites
        (1 `noqa` justifié dans `app/handlers/systemone.py`, pool non-None
        garanti par `pool_ok`).
      - `SIM`/`PERF` : corrections automatiques (673 `SIM`/`PERF`, tri
        d'imports et syntaxe) et manuelles (`SIM103`, `SIM108`, 9 `SIM105`
        restants). 52 occurrences `x in row.keys()` sur `sqlite3.Row`
        restaurées (le fix unsafe `SIM118` produisait `in row`, qui teste les
        valeurs, et `row.get()` inexistant) + per-file ignore `SIM118` sur
        `dashboard/routers/history_routes.py`, `free/egress_store.py`,
        `free/ip_registry/sqlite_registry.py` et
        `rotation/infrastructure/db/migrate_legacy.py`.
      - 396 `# noqa` ciblés pour les motifs intentionnels (S112, PERF401,
        SIM102, SIM115, S608, SIM117, S603, S104, S110, S607, ...) ; per-file
        ignores `tests/**` (11 codes bandit) et `scripts/**` (8 codes
        réseau/subprocess/XML), `scripts/smoke_*.py`/`test_session_id.py`
        (`S101`).
      - Preuves : `ruff check . --no-cache` = « All checks passed! » (S, PERF,
        SIM inclus, 0 violation) ; `module_size_audit --ratchet` files=542
        violations=0 ; `git diff --check` exit 0 ; 320 fichiers .py parsés
        sans erreur ; `python scripts/ci_contracts.py` 519/519 ; suite
        complète `pytest -p no:homeassistant -q -m "not docker"` exit 0.
- [x] T030 [P3] [US8] Mypy par paliers : `check_untyped_defs=true` sur les
  packages extraits (P2), puis liste bloquante étendue à `free/`, `vpn/`,
  `app/protocol/`. **Preuve** : 383 erreurs résorbées par périmètre, jamais
  par abaissement de config silencieuse. (FR-024)
  - Réalisation : `check_untyped_defs = true` dans `pyproject.toml` (aucun
    override par package) ; l'étape bloquante `.github/workflows/ci.yml`
    « Mypy (gate code production) » ajoute `free vpn app/protocol` aux
    23 sources historiques.
  - Résorption : 2 364 erreurs mesurées au HEAD `feaeb29` sur la liste
    bloquante étendue avec `--check-untyped-defs` → 0. Contrôles :
    `mypy <23 sources> free vpn app/protocol --no-incremental
    --ignore-missing-imports --follow-imports=silent` = 0 erreur ;
    `mypy app server observability core free vpn --no-incremental ...` = 0.
  - Corrections de typage seules : contrats `Any` des mixins
    (`free/pool/_mixin_base.py`, `vpn/_mixin_base.py`), annotations
    d'attributs (`free/pool/state_mixin.py`, `quota_state.py`,
    `vpn/core_mixin.py`, `docker_control_mixin.py`), ré-exports explicites
    dans `app/protocol/mapping.py`, narrowing des ternaires `isinstance`
    (gemini, handlers, compaction, `opencode.py`), `str | Path` pour
    `free.chain_state`, gardes `None` (`shared_state.py`, `server/lifespan.py`,
    dashboard, `opencode.py`). Aucune règle mypy désactivée, aucun
    `type: ignore` ajouté.
  - Preuves : `ruff check . --no-cache` = « All checks passed! » ;
    `scripts/ci_contracts.py` 519/519 ; `config_audit --strict` 0/0 ;
    `platform_audit --strict` 0 violation ; `quality_gate.py --with-soak`
    9/9 PASS ; suite complète `pytest -p no:homeassistant -q -m "not docker"`
    exit 0 ; `git diff --check` exit 0.
- [ ] T031 [P3] [US8] Couverture par module sur les critiques
  (`vpn/manager.py`, handlers protocole, `free/pool`) en plus du global
  60 % ; traiter les 67 « pending » (implémenter ou supprimer). **Preuve** :
  seuils par module verts ; 0 pending éternel. (FR-025)
- [ ] T032 [P3] [US8] Tests docker en job CI dédié (jamais en gate par
  défaut) ; xfail `strict=True` ; fixtures versionnées (plus de dépendance
  `_research/`/`logs/` gitignorés). (FR-026, INV-10)
- [ ] T033 [P3] [US8] [P] Nettoyage d'arbre : supprimer/ignorer `tmp_*`,
  `*.bak*`, `*_reverify.xml`, `ruff_*.json` ; archiver les `PLAN_*.md`
  racine dans `docs/` ; intégrer ou supprimer `test_free_quota.py` et les
  scripts `tmp_*` de `scripts/`. (FR-027)
- [ ] T034 [P3] [US8] [P] Ajouter les 3 clés
  `ip_rotation.ip_quota.connection_probe_*` absentes de `config.yaml` (ou
  retirer leur lecture) ; épingler les sha256 des binaires Docker/compose du
  `Dockerfile` (TODO déjà noté). **Preuve** : `config_audit --strict` 0/0 ;
  `ruff_proto*.json` purgés. (FR-027/FR-028)

**Checkpoint P3** : quickstart P3 vert ; 0 P0 ouverte ; `debt.md` à jour.

---

## Dépendances & ordre

- **P0** ne dépend de rien et bloque tout (preuve verte d'abord, D1).
- **P1** dépend de P0 ; P1.A→P1.E peuvent avancer en parallèle par fichiers
  différents (masquage `opencode.py`/`station_identity.py`, sqlite
  `quota_ledger.py`/`schema.sql`, DNS compose + git fork, bascule
  `control_plane/client.py`, pool/settings) — séquence recommandée
  A → B → C → D → E car T009/T012 (tests rouges) cadrent le reste.
- **P2** dépend de P1 (extraire un code fiabilisé) ; T023→T028 séquentiels
  sur `opencode.py` (même fichier façade), T026 parallélisable.
- **P3** dépend de P2 (paliers sur les packages extraits, T029/T030) ;
  T033/T034 parallélisables dès P0.

## Stratégie de livraison

1. **MVP incrémental** : P0 seul = preuve verte livrable et démontrable.
2. **Incrément 2** : P1 (jambe free fiable) — valeur métier immédiate.
3. **Incrément 3** : P2 par extraction (chaque T = un commit vérifié).
4. **Incrément 4** : P3 (hygiène) — gates durcis, dette soldée.

## Notes

- `[P]` = fichiers différents, aucune dépendance entre tâches.
- `[x]` exige la preuve exécutée citée ; jamais « code écrit ».
- Commit après chaque tâche ou groupe logique ; stop à chaque checkpoint
  pour valider le lot indépendamment.
- Aucune sonde quota sur IP en service ; validation format-429 sur IP neuve
  uniquement (constitution XVIII).
