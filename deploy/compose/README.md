# Overlays Compose — control plane des stations

Ces 6 fichiers portent **la configuration qui fait fonctionner la flotte
VPN**. Ils étaient auparavant dans `logs/` (donc **ignorés par git**), ce qui
signifiait qu'un `git clone` neuf ne reproduisait pas une flotte
fonctionnelle, et qu'une purge de `logs/` détruisait le control plane.

**Sortis de `logs/` le 2026-11-20** (finding V-33 de l'audit).

---

## Ce qu'ils apportent

Chaque overlay surcharge **une** station du `docker-compose.yml` principal
avec :

| Clé | Valeur | Rôle |
|---|---|---|
| `image` | `gluetun-016:local` | **le fork**, seul à porter l'API de contrôle v2 |
| `pull_policy` | `never` | interdit tout retour à l'image upstream |
| `ports` | `127.0.0.1:800N:8000` | expose le control plane (8001…8006) |
| `CONTROL_PLANE_ENABLED` | `"true"` | active `/v1/vpn/*` |
| `CONTROL_EGRESS_SOURCES` | 5 sources | mesure d'egress multi-sources (principe XI) |
| `DNS_LADDER` | `doh,dot,plain` | chaîne de repli DNS (fail-open, plain NordVPN dernier) |
| `TRANSPORT_*` | 100 s / 1 essai | budget de transport borné |

## Pourquoi `pull_policy: never`

Le Compose principal seul déclare l'image **upstream** pour les six
stations. Pour une recréation NordVPN, le manager et le binder chargent
l'overlay de la station depuis ce répertoire ; l'ancien chemin sous `logs/`
n'est utilisé que si l'overlay versionné n'existe pas.

L'image upstream **n'a pas** l'API de contrôle v2 : les rotations tombent en
**404**. `free/ip_registry/adapters/compose_binder.py:121` l'affirme
explicitement :

```python
if not tag.startswith("gluetun-016:"):
    # A legacy image cannot serve the control plane; migrate it on
    # the next bind, one station at a time.
    return True
```

`pull_policy: never` empêche Compose de remplacer le fork par l'upstream lors
d'une recréation.

## Comment les utiliser

```bash
# station 1 seule
docker compose -f docker-compose.yml -f deploy/compose/compose-control-plane-1.yml up -d vpn-gluetun

# les 6 stations
for n in 1 2 3 4 5 6; do
  service=vpn-gluetun
  if [ "$n" -gt 1 ]; then service="$service-$n"; fi
  docker compose -f docker-compose.yml \
                 -f "deploy/compose/compose-control-plane-$n.yml" \
                 up -d --no-deps "$service"
done
```

**Attention** : le nom du service est `vpn-gluetun` pour la station 1, et
`vpn-gluetun-N` pour les autres.

## Limites de déploiement

Le démarrage et la recréation par le manager, le changement de transport et
le binder utilisent l'overlay de la station. Une commande Compose manuelle
sans overlay suit toujours l'image upstream du fichier principal. Les chemins
d'auto-update ont leur propre logique : ne pas les utiliser pour promouvoir un
build local du fork sans vérifier le plan de mise à jour.

## Historique

| Date | Événement |
|---|---|
| 2026-11-14 08:45 | création des 6 overlays dans `logs/` |
| 2026-11-20 | **déplacés ici et versionnés** (finding V-33) |
| 2026-11-20 | `docker-compose.yml` corrigé pour déclarer le fork sur les 6 services (T005) |

## Voir aussi

- `docs/audits/2026-11-20-audit-complet/00-verifications-croisees.md` §V-29, V-33, V-35
- `specs/024-audit-optimisation-globale/tasks.md` — tâche T005
- `ops/runbooks/control-plane.md` — prérequis et déploiement
