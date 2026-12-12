# Captures free OpenCode 2.4.1 / 2.3.0

Les deux dernières versions officielles sont conservées :

- `2.4.1.json` : capture active, 14 outils ;
- `2.3.0.json` : version précédente, 13 outils.

Chaque capture contient le corps brut, l'ordre des en-têtes, l'UA, les
empreintes TLS et les métadonnées de session. Le `ses_` stocké n'est qu'un
exemple : le runtime en mint un neuf par requête et réécrit les quatre
en-têtes de session avec le même ID.

## Régénérer

```powershell
python scripts/mint_capture.py --verify
```

- mint un `ses_` neuf (`opencode._mint_oc_id("ses", "descending")`) ;
- régénère `b3` / `traceparent` ;
- met à jour `Content-Length`, `body_bytes`, `_body_sha256`, `minted_at` ;
- `--verify` envoie la capture et attend un 200.

Pour amorcer depuis un corps capturé :

```powershell
python scripts/mint_capture.py --from-raw chemin\vers\3_req.bin --verify
```

## Tester

```powershell
python scripts/test_free_egress.py --repeat 5 --proxy direct
python scripts/test_free_egress.py --station 2 --repeat 3
python scripts/test_free_egress.py --mint --repeat 3
```

`--repeat N` produit N requêtes avec N `ses_` différents. `--reuse-session`
réutilise explicitement le `ses_` de la capture (debug). Un `ses_` aléatoire
(`secrets.token_hex(6)`) est un **faux quota** : le gate répond
`FreeUsageLimitError` avec `Retry-After` jusqu'à 00:00 UTC. Vérifier le
préfixe avec `scripts/test_session_id.py`.
