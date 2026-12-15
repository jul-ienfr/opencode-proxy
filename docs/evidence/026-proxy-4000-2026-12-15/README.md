# 026 — Preuves batterie 2026-12-15 (port 4000, bras free)

Rejeu après correctifs T010/T012 (proxy relancé sur le nouveau code, PID
démarré le 2026-12-15, `pythonw -u opencode.py`).

**Suite FR-010 + cas l2/c8** (`battery-l2-c8-after-fix.jsonl`) : capacité
`tools.supported=True` exposée sur `/v1/models`, note système « aucun outil »
quand le client n'en déclare pas, et `tools=[]` explicitement retiré des
appels natifs. Rejeu l2/c8 sans outils : les deux reviennent en texte réel
(`finish_reason=stop`, contenu non vide), plus aucun tour vide.

| Fichier | Contenu |
|---|---|
| `battery-with-tools-free.jsonl` | 29 tâches, harnais d'origine (outil factice `noop`) |
| `battery-no-tools-free.jsonl` | 25 tâches hors outils, variante `--no-tools` (026/T002) |
| `scores-no-tools.json` | sortie `score.py` de la passe sans outils |

## Résultats

- **Avec outils : 28/29.** t1/t2/t3 = 3/2/1 appels `get_weather`,
  `finish_reason=tool_calls`, arguments conformes au schéma.
  0 artefact CLI, 0 notice, en-têtes de tier 29/29, usage réel 29/29.
  Seul échec : c4 (boucle reasoning jusqu'à `finish_reason=length`,
  16000 tokens de reasoning, contenu vide) — échec modèle, pas proxy.
- **Sans outils : 25/25 réponses, 0 artefact, 0 notice, en-têtes 25/25.**
  Notes 22/25 : l2 et c8 vides (appel d'outil natif parasite émis par
  l'amont, retiré sans texte substitut), i2 faux (modèle).
- `/v1/models` après redémarrage : plus d'en-tête
  `x-opencode-model-deprecated` (avant : `seaglass-alpha-free`).

## Baseline T002 (avant correctifs, campagne d'origine)

Passe CLI : 25/28 réponses avec artefacts (`> build ·`, `$ python ...`),
28/28 avec notice `seaglass-alpha-free`, outils 0/3. Voir
`specs/026-proxy-4000-free-api-conformance/research.md` (R1/R2/R6).
