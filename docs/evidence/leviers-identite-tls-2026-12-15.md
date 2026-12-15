# Leviers identité / TLS — mesure live T022 (2026-12-15)

**Tâche** : `specs/025-audit-plan-spec-kit/tasks.md` T022 (FR-017, US6).
**Protocole** : `PLAN_NON_CORRELATION_IP_2026-12-12.md` §5.4 — baseline (0/0)
→ identité seule (1/0) → TLS seule (0/1), **un seul levier actif à la fois**,
deux egress distincts par état sur des blocs `/64` neufs, **Chat et
Responses** exigés en 200 avec contenu.

**Outils** : `scripts/measure_free_wire.py` (wire réel du chemin station :
identité, masquage, empreinte TLS ; vérifie l'IP de sortie avant envoi) et
`scripts/measure_free_levers_campaign.py` (orchestration, rotation WARP,
fraîcheur, table de preuve). Résultat brut :
[`leviers-identite-tls-2026-12-15.json`](./leviers-identite-tls-2026-12-15.json)
(plan des egress : [`leviers-identite-tls-2026-12-15.plan.json`](./leviers-identite-tls-2026-12-15.plan.json)).

## Tableau egress / levier / verdict

| État (identité/TLS) | Egress | IP de sortie | Version | TLS varié | Chat | Responses | Verdict |
|---|---|---|---|---|---|---|---|
| baseline (0/0) | WARP 4 IPv6 | `2a09:bac5:32d1:28b4::40e:24` | 2.4.1 | — | 200 contenu | 200 contenu | **VALIDÉ** |
| baseline (0/0) | WARP 3 IPv6 | `2a09:bac5:32d1:14dc::214:ac` | 2.4.1 | — | 200 contenu | 200 contenu | **VALIDÉ** |
| identité (1/0) | WARP 11 IPv6 | `2a09:bac5:32d1:28a0::40c:5` | 2.3.0 | — | 200 contenu | 200 contenu | **VALIDÉ** |
| identité (1/0) | WARP 5 IPv6 | `2a09:bac5:32d4:14e6::215:125` | 2.3.0 | — | 200 contenu | 200 contenu | **VALIDÉ** |
| identité (1/0) — contrôle | WARP 1 IPv6 | `2a09:bac5:32d0:14e6::215:a` | 2.4.1 | — | 200 contenu | 200 contenu | **VALIDÉ** |
| TLS (0/1) | WARP 8 IPv6 | `2a09:bac5:32d3:1519::21a:10` | 2.4.1 | `zlib`, 16487, permute | 200 contenu | 200 contenu | **VALIDÉ** |
| TLS (0/1) | WARP 9 IPv6 | `2a09:bac5:32d6:28b4::40e:1c` | 2.4.1 | `zlib`, 19673, permute | 200 contenu | 200 contenu | **VALIDÉ** |

- **Identité** : sous `OPENCODE_FREE_IDENTITY_DIVERSITY=1`, la version est
  choisie par HMAC du label. WARP 11 et WARP 5 reçoivent **2.3.0**
  (`opencode/latest/2.3.0/cli`, corps 2.3.0) : ce sont les deux IP neuves qui
  exercent réellement le levier. WARP 1 reçoit 2.4.1 (même profil que la
  baseline) : conservé comme contrôle que le chemin diversité rend aussi 200.
- **TLS** : sous `OPENCODE_FREE_TLS_DIVERSITY=1`, chaque IP reçoit une
  variation stable (`tls_cert_compression`, `tls_record_size_limit`,
  `tls_permute_extensions`) ; JA3 et `tls_signature_algorithms` inchangés.
  Les deux IP ont des variations distinctes (16487 vs 19673).
- **Fraîcheur** : les six blocs `/64` principaux (WARP 4, 3, 11, 5, 8, 9)
  étaient absents du ledger du jour (`quota_buckets`, `day=20261215`) avant
  mesure, tous distincts. WARP 3, 1, 11, 8, 9 et 5 ont été obtenus par
  rotation WARP pendant la campagne (`WarpRotator.rotate`, blocs interdits =
  ledger du jour + blocs vivants) ; WARP 4 tournait déjà sur un bloc neuf
  absent du ledger. L'egress observé avant envoi égalait l'IP attendue.
- **Contenu** : Chat = `delta.content` non vide dans le flux SSE ; Responses =
  `response.output_text.delta` non vide ou texte dans `response.output`
  (`muse-ember-1.1-free`, `max_output_tokens=2048`, `reasoning.effort=minimal`).
  Un 200 sans texte (statut `incomplete`, reasoning seul) ne compte pas.

## Commandes reproductibles

```bash
# 1. Plan + rotation des WARP de la campagne (blocs /64 neufs, refresh proxy)
python scripts/measure_free_levers_campaign.py --rotate \
  --plan docs/evidence/leviers-identite-tls-2026-12-15.plan.json

# 2. Mesure : 3 états × 2 egress, un levier à la fois, Chat + Responses
python scripts/measure_free_levers_campaign.py \
  --plan docs/evidence/leviers-identite-tls-2026-12-15.plan.json \
  --out-json docs/evidence/leviers-identite-tls-2026-12-15.json \
  --out-md docs/evidence/leviers-identite-tls-2026-12-15.table.md

# Mesure unitaire d'un egress (un seul levier dans l'environnement du process)
OPENCODE_FREE_IDENTITY_DIVERSITY=0 OPENCODE_FREE_TLS_DIVERSITY=0 \
  python scripts/measure_free_wire.py --proxy socks5h://127.0.0.1:11087 \
  --label "WARP 4 IPv6" --ip 2a09:bac5:32d1:28b4::40e:24
```

## Conclusion

Les deux leviers sont **validés séparément** sur deux IP neuves chacun, avec
200 + contenu sur Chat **et** Responses : identité seule (version 2.3.0 sur
WARP 11 et WARP 5), TLS seule (variations distinctes sur WARP 8 et WARP 9).
Aucun levier n'est invalidé. L'état de production reste celui déjà posé le
2026-12-12 : `OPENCODE_FREE_IDENTITY_DIVERSITY=1` et
`OPENCODE_FREE_TLS_DIVERSITY=1` dans `.env` et les lanceurs ; relus dans
l'environnement du process proxy (PID 28988) le 2026-12-15 à 21:30 UTC.
Rollback inchangé : retirer la variable et redémarrer le process.
