# Quickstart — preuves par lot (P0 → P1)

Commandes de validation par lot. Un lot est fermé quand **toutes** ses
commandes passent et que spec/plan/changelog/config sont mis à jour dans le
même lot (constitution XVII). Depuis la racine du dépôt, sauf mention
contraire. La batterie opérateur vit hors dépôt dans
`C:\Users\julie\OpenBot\Shared\ds-version-test\`
(`tasks.py`, `run_arm.py`, `score.py`, résultats par passe).

## P0-1 — CLI hors chemin API (US1, FR-001..FR-003)

```powershell
# 0. Defaut de demarrage : CLI desactive
Select-String -Path config.yaml -Pattern "official_cli"
# attendu : official_cli: false

# 1. Aucun handler API n'appelle le CLI (inspection des appelants)
python -m pytest tests -k "official_cli" -q
# attendu : vert ; 0 appel depuis un handler public (INV-1)

# 2. Batterie sans outils : 30/30 propres, zero artefact (SC-001)
# (variante explicite sans tools du harnais ds-version-test, T002)
# relue par score.py : aucun "^>", "$ ", "PS ", "build ·" ; contenu non vide 30/30

# 3. Hausse de 429 mesuree apres retrait (risque assume, research R5)
# comparer le taux 429 de la batterie avant/apres ; consigner dans docs/evidence/

# 4. La sonde interne CLI fonctionne toujours (appel direct en code)
python -m pytest tests -k "cli_probe" -q
```

## P0-2 — Notices par modele (US2, FR-004..FR-006)

```powershell
# 1. Tests du filtre (modele demande vs modele de notice, streaming inclus)
python -m pytest tests -k "deprecat or notice" -q
# attendu : header present ssi modele exact ; /v1/models sans notice cliente

# 2. Batterie : zero notice sur les modeles actifs (SC-002)
# relue par score.py : 0 "x-opencode-model-deprecated" sur deepseek-*-free actif
```

## P0-3 — Outils transmis (US3, FR-007..FR-010)

```powershell
# 1. Test unitaire du constructeur de corps strict (INV-4)
python -m pytest tests -k "strict_official or free_wire or tool" -q
# attendu : extras clients presents dans wire["tools"], tool_choice preserve,
#           0 texte substitut (INV-5)

# 2. Bout en bout : t1/t2/t3 (SC-003)
# ds-version-test, bras free : tool_calls 3/2/1, finish_reason=tool_calls,
# arguments conformes ; cas non honorable => 501 explicite (INV-6)
```

## P1 — En-tetes, usage, catalogue (US4/US5, FR-011..FR-013)

```powershell
# 1. En-tetes + usage sur tous les chemins restants (SC-004)
python -m pytest tests -k "tier_header or usage" -q
# attendu : headers presents (stream inclus) ; usage reel ou marque absent

# 2. Batterie complete rejouee (SC-005)
# 29/29 hors echec modele connu (i5), 0 artefact, 0 notice parasite

# 3. Source catalogue tranchee (SC-005/US5)
python -m pytest tests -k "live_models" -q
# attendu : aucun modele actif servi ne porte de notice ; cause seaglass tracee
```

## Gates avant merge (chaque lot)

```powershell
python -m pytest -m "not docker" -q -k "official_cli or notice or deprecat or tool or live_models"
python scripts/config_audit.py --strict
python scripts/platform_audit.py --strict
ruff check opencode.py config/live_models.py free/official_cli.py
```

Matrice Windows/Linux (constitution XV) : les tests ajoutés doivent passer
des deux côtés ; un `skipif(win32)` sans contrepartie est un défaut.
Aucun appel free réel ad hoc sur des IP en service (IV/XVIII) : la preuve
end-to-end est la batterie opérateur existante, rejouée telle quelle.
