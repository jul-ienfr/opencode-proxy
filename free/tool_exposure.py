"""Filtre des outils officiels exposés à l'amont free.

Un outil que le client n'a pas déclaré ne doit jamais être proposé au modèle :
il répondrait par un nom que le client ne sait pas exécuter (incident
`execute`). La liste minimale du gate reste toujours présente.
"""
from __future__ import annotations

GATE_REQUIRED_TOOL_NAMES = frozenset({
    "bash", "edit", "glob", "grep", "read", "skill", "task",
    "todowrite", "webfetch", "write", "shell", "subagent",
})

def exposed_names(client_names=None) -> frozenset[str]:
    names = set(GATE_REQUIRED_TOOL_NAMES)
    names.update(str(n).strip() for n in (client_names or ()) if str(n).strip())
    return frozenset(names)

def _tool_name(tool) -> str:
    if not isinstance(tool, dict):
        return ""
    _raw_fn = tool.get("function")
    fn = _raw_fn if isinstance(_raw_fn, dict) else tool
    return str(fn.get("name") or "").strip()

def filter_tools(tools, client_names=None):
    """Retourne une copie de `tools` sans les noms non exposables.

    Sans liste de noms client, on ne filtre pas : retirer des outils qu'on ne
    sait pas déclarés casserait un client dont la grille n'a pas été lue.

    [026/US3] Un outil déclare par le client (nom exact present dans
    `client_names`) est toujours expose, meme hors grille gate : sinon les
    extras clients fusionnes dans le corps strict seraient retires ici
    avant l'envoi et le modele ne les verrait jamais (defauts t1/t2/t3).
    """
    if not isinstance(tools, list):
        return tools
    names = {str(n).strip() for n in (client_names or ()) if str(n).strip()}
    if not names:
        return tools
    allowed = exposed_names(names)
    return [
        t
        for t in tools
        if not _tool_name(t) or _tool_name(t) in allowed or _tool_name(t) in names
    ]
