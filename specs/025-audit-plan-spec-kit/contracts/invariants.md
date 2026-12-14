# Contracts — invariants testables

Phase 1 de `/speckit.plan`. Chaque invariant est testable sans appel free
réel sur IP en service (constitution IV/XVIII) : tests unitaires/intégration,
inspections Docker, ou sondes bornées sur IP candidates neuves.

## INV-1 — Masquage fail-closed (FR-007, US2)

- Échec de `_free_mask_official_prompt` ⇒ le corps envoyé n'est **jamais** le
  corps capture (refus ou masquage de secours), y compris sur le retour
  anticipé « titre » (`opencode.py:8452-8455,8864-8865,8921-8923`).
- Test : injecter une exception dans le masqueur ; asserter le corps != corps
  capture et contenant le masque, ou un refus explicite.

## INV-2 — Identité par IP, jamais « station seule » en prod (FR-008, US2)

- `current_ip` vide ⇒ pas de clé `label` seul réutilisée entre les IP d'une
  station : refus de route ou identité jetable par requête.
- 2 IP d'une même station ⇒ project/trace/racine `<env>` distincts.
- Test : `scripts/audit_ip_correlation.py` vert + test unitaire identité.

## INV-3 — Quota : `last_ok_at` survit au restart (FR-009/010, US3)

- 200 prouvé → restart → 429 sans `Retry-After` < 5 min ⇒ cooldown 120 s
  (`rate-limited-after-200`), jamais minuit.
- `last_ok_at` relu depuis sqlite ; le rattrapage ne remplace pas le champ
  par `now`.
- Test : cycle complet sur base copiée (migration testée sur copie, XIII).

## INV-4 — DNS : une seule config, échelle fail-open (FR-011/012, US4)

- `docker inspect` : aucun `DNS_UPSTREAM_RESOLVER_TYPE` forcé divergent entre
  les sources ; `DNS_LADDER=doh,dot,plain`, `DNS_FAIL_CLOSED=false`,
  plain NordVPN en dernier étage échelle.
- Échelle épuisée ⇒ repli legacy **documenté** (fork, D2) ; 0
  `ladder exhausted` bloquant sur 6 min en live borné.
- `HEALTH_RESTART_VPN` tranché et documenté ; healthcheck Docker sur IP.

## INV-5 — Fork versionné et reproductible (FR-013, US4)

- `git ls-files gluetun` non vide **ou** `.gitmodules` présent et initialisé.
- Image pinée par digest/version ; le dossier local et l'image déployée sont
  reliés par un hash/digest vérifiable.
- Test : clone frais (ou checkout propre) → build → même comportement
  (`/v1/vpn/switch` présent, échelle active).

## INV-6 — Bascule VPN : deadline globale (FR-014, US5)

- Durée totale d'un switch en échec (retries inclus) ≤ borne globale
  configurée (`switch_timeout_s`, `config.yaml:1237-1250`), pas par requête.
- Station sans overlay control-plane ⇒ erreur explicite au boot.

## INV-7 — Horloges de blocage unifiées, promotion prouvée (FR-015/016, US6)

- Verdict ledger (ex. 120 s) ⇒ aucune couche ne bloque au-delà (900 s pool
  supprimé comme autorité divergente).
- Un seul 200 n'efface pas tout l'historique modèle ; 429 global confirmé
  sur ≥ 2 IP avant cooldown modèle.
- `/api/free-models` : 0 modèle `served` sans preuve (`unproven` non
  routable tant que la sonde n'a pas parlé).

## INV-8 — Preuve verte et gates honnêtes (FR-001..FR-006, US1)

- `pytest` complet 0 FAILED ; `ci_contracts.py` exit 0 en local (ou skip
  `win32` justifié) ; `ruff check .` 0 ; `config_audit --strict` 0/0.
- Aucun pas CI `|| echo skipped` trompeur ; `pip-audit -r requirements.txt`.
- Matrice Windows/Linux : vert local ⇒ vert CI sur la branche courante.

## INV-9 — Modularité mesurée (FR-018..FR-023, US7)

- `module_size_audit` vert **sans relever la baseline** ; aucun nouveau
  fichier > 1 500 lignes.
- Imports tardifs dans `opencode.py` en baisse mesurée ; alias de ré-export
  fonctionnels pour les importateurs existants.

## INV-10 — Hygiène durable (FR-024..FR-028, US8)

- Ruff/mypy par paliers verts sur leur périmètre ; couverture par module sur
  les critiques ; tests docker hors gate par défaut (job dédié).
- 0 clé de config fantôme ; arbre sans `tmp_*`/`*.bak*` à la racine ;
  sha256 Docker/compose épinglés dans le `Dockerfile`.
