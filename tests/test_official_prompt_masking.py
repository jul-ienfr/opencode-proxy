"""Anonymisation du prompt officiel de la jambe free (2026-12-12).

Le corps officiel réinjecté pour TOUTES les IP d'egress portait le chemin de
disque de la machine hôte et une date figée : le provider pouvait relier
toutes les IP à un seul client. Ces tests verrouillent le masque.

Le prompt système du CLIENT est laissé intact (il porte la conversation
réelle) : c'est une limite documentée, pas un oubli.
"""

import json
import re

import pytest

import opencode as oc
from free.official_prompt_masking import (
    date_for,
    fake_root_for,
    residual_paths,
    sanitize_prompt_content,
    sanitize_system_prompt,
)

_ROOT = __import__("pathlib").Path(__file__).resolve().parent.parent


def _official_system() -> str:
    data = json.loads((_ROOT / "free" / "official_payload.json").read_text(encoding="utf-8"))
    for message in data["body"]["messages"]:
        if message.get("role") == "system":
            return message["content"]
    raise AssertionError("prompt systeme absent du gabarit")


def test_gabarit_brut_contient_bien_les_traces_de_la_machine():
    """Témoin : sans le masque, le gabarit expose le chemin hôte."""
    system = _official_system()
    assert residual_paths(system), "le gabarit devrait exposer un chemin hôte"
    assert "Today's date:" in system


def test_masque_supprime_toute_trace_de_chemin():
    system = _official_system()
    masked = sanitize_system_prompt(system, "10.9.9.1")
    assert residual_paths(masked) == []


def test_masque_conserve_le_marqueur_du_gate():
    """Le gate exige le marqueur officiel : le masque ne doit pas le toucher."""
    system = _official_system()
    masked = sanitize_system_prompt(system, "10.9.9.1")
    assert "You are an AI agent running in OpenCode" in masked
    assert "You are an AI agent running in OpenCode" in system


def test_masque_conserve_les_outils_et_la_longueur_du_prompt():
    system = _official_system()
    masked = sanitize_system_prompt(system, "10.9.9.1")
    # Le prompt officiel perd les chemins (plus courts) mais garde sa masse.
    assert len(masked) > len(system) * 0.95
    assert "<available_skills>" in masked


def test_racine_factice_distincte_par_ip():
    assert fake_root_for("10.9.9.1") != fake_root_for("10.9.9.2")
    assert fake_root_for("10.9.9.1") == fake_root_for("10.9.9.1")
    assert fake_root_for("10.9.9.1").startswith("/workspace/oc-")


def test_date_reelle_et_decalee_par_ip():
    """La date figée du gabarit est remplacée par la date du jour (±1 j)."""
    system = _official_system()
    masked = sanitize_system_prompt(system, "10.9.9.1")
    found = re.findall(r"Today's date:\s*([^\n]*)", masked)
    assert len(found) == 1
    assert found[0] != "Sat Nov 28 2026"
    assert re.fullmatch(r"\w{3} \w{3} \d{1,2} \d{4}", found[0].strip())
    # Deux IP peuvent afficher des jours différents (jitter ±1).
    dates = {
        date_for(f"10.9.9.{i}")
        for i in range(20)
    }
    assert len(dates) >= 2


def test_masque_idempotent():
    system = _official_system()
    once = sanitize_system_prompt(system, "10.9.9.1")
    twice = sanitize_system_prompt(once, "10.9.9.1")
    assert once == twice


def test_masque_forme_liste_responses():
    """La forme Responses porte l'instruction dans une liste de blocs."""
    system = _official_system()
    content = [{"type": "input_text", "text": system}]
    masked = sanitize_prompt_content(content, "10.9.9.1")
    assert isinstance(masked, list)
    assert residual_paths(masked) == []
    assert "You are an AI agent running in OpenCode" in masked[0]["text"]


def test_masque_ne_touche_pas_aux_messages_client():
    """Le systeme du CLIENT est laisse intact : c'est la conversation reelle.

    Limite assumee : le provider voit les chemins que l'utilisateur cite.
    """
    client_system = "Tu travailles dans C:\\Users\\julie\\projet"
    wire = {
        "model": "m",
        "messages": [
            {"role": "system", "content": client_system},
            {"role": "user", "content": "salut"},
        ],
    }
    out = oc._free_mask_official_prompt(wire, "10.9.9.1")
    assert out["messages"][0]["content"] == client_system


def test_masque_ne_mute_pas_le_corps_entrant():
    wire = {
        "model": "m",
        "messages": [{"role": "system", "content": _official_system()}],
    }
    before = json.dumps(wire, sort_keys=True)
    oc._free_mask_official_prompt(wire, "10.9.9.1")
    assert json.dumps(wire, sort_keys=True) == before


@pytest.mark.parametrize(
    "body",
    [
        {
            "model": "deepseek-v4.1-flash-free",
            "messages": [{"role": "user", "content": "salut"}],
            "stream": True,
        },
        {
            "model": "deepseek-v4.1-flash-free",
            "messages": [
                {
                    "role": "user",
                    "content": "You are a summarization agent creating a context checkpoint",
                }
            ],
            "stream": True,
        },
    ],
)
def test_wire_free_ne_laisse_pas_de_trace_hote(body):
    """Le wire construit pour une IP ne doit porter aucune trace hôte."""
    wire, _forced = oc._free_wire_body(body, force_stream=True, egress_ip="10.9.9.1")
    texts = []
    for field in ("messages", "input"):
        for item in wire.get(field) or []:
            if isinstance(item, dict):
                content = item.get("content")
                if isinstance(content, str):
                    texts.append(content)
                elif isinstance(content, list):
                    texts.extend(
                        p.get("text", "")
                        for p in content
                        if isinstance(p, dict)
                    )
    assert residual_paths(" ".join(texts)) == []


def test_wire_free_differe_entre_ips():
    """Deux IP ne doivent pas produire le meme corps."""
    body = {
        "model": "deepseek-v4.1-flash-free",
        "messages": [{"role": "user", "content": "salut"}],
        "stream": True,
    }
    a, _ = oc._free_wire_body(body, force_stream=True, egress_ip="10.9.9.1")
    b, _ = oc._free_wire_body(body, force_stream=True, egress_ip="10.9.9.2")
    assert json.dumps(a, sort_keys=True) != json.dumps(b, sort_keys=True)


def test_wire_free_conserve_le_marqueur_du_gate():
    body = {
        "model": "deepseek-v4.1-flash-free",
        "messages": [{"role": "user", "content": "salut"}],
        "stream": True,
    }
    wire, _ = oc._free_wire_body(body, force_stream=True, egress_ip="10.9.9.1")
    system = next(
        m["content"]
        for m in wire["messages"]
        if m.get("role") == "system"
    )
    assert "You are an AI agent running in OpenCode" in system


def test_corps_deja_officiel_est_masque(monkeypatch):
    """Le retour anticipé « corps déjà conforme » ne doit pas fuiter le chemin.

    C'est le trou le plus vicieux : le corps passe TEL QUEL, donc la capture
    brute avec `C:\\Users\\...` partirait sans masque.
    """
    monkeypatch.setattr(oc, "_resolve_effort", lambda *_a, **_k: None)
    payload = oc._official_free_payload()
    body = {
        "model": "deepseek-v4.1-flash-free",
        "messages": [payload["system"], {"role": "user", "content": "ping"}],
        "tools": payload["tools"],
        "stream": True,
        "stream_options": payload["stream_options"],
        "max_completion_tokens": payload["max_completion_tokens"],
    }
    wire, _forced = oc._free_wire_body(body, force_stream=True, egress_ip="10.9.9.1")
    assert residual_paths(wire["messages"][0]["content"]) == []
    assert "You are an AI agent running in OpenCode" in wire["messages"][0]["content"]


def test_corps_signature_ok_est_masque():
    """Chemin « signature OK » (grille déjà officielle) : masqué lui aussi."""
    payload = oc._official_free_payload()
    body = {
        "model": "deepseek-v4.1-flash-free",
        "messages": [payload["system"], {"role": "user", "content": "ping"}],
        "tools": payload["tools"],
        "stream": True,
        "stream_options": payload["stream_options"],
        "max_completion_tokens": payload["max_completion_tokens"],
        # Une clé de plus : sort du chemin strict, tombe sur `_signature_ok`.
        "tool_choice": "auto",
    }
    wire, _forced = oc._free_wire_body(body, force_stream=True, egress_ip="10.9.9.1")
    assert residual_paths(wire["messages"][0]["content"]) == []


def test_masque_echec_refuse_jamais_le_corps_capture(monkeypatch):
    """INV-1/FR-007 : une exception dans le masqueur ne renvoie jamais le
    corps capture tel quel (fail-closed, pas fail-soft)."""
    import free.official_prompt_masking as masking
    from core.errors import FreeRefusal

    def _boom(_content, _ip):
        raise RuntimeError("masque casse")

    monkeypatch.setattr(masking, "sanitize_prompt_content", _boom)
    wire = {
        "model": "m",
        "messages": [
            {"role": "system", "content": _official_system()},
            {"role": "user", "content": "ping"},
        ],
    }
    with pytest.raises(FreeRefusal) as excinfo:
        oc._free_mask_official_prompt(wire, "10.9.9.1")
    assert _official_system() not in str(excinfo.value)


def test_masque_residuel_refuse_au_lieu_de_laisser_partir(monkeypatch):
    """Si une trace de chemin hôte survit au masque, la requête est refusée."""
    import free.official_prompt_masking as masking
    from core.errors import FreeRefusal

    monkeypatch.setattr(masking, "sanitize_prompt_content", lambda c, _ip: c)
    wire = {
        "model": "m",
        "messages": [
            {"role": "system", "content": _official_system()},
            {"role": "user", "content": "ping"},
        ],
    }
    with pytest.raises(FreeRefusal):
        oc._free_mask_official_prompt(wire, "10.9.9.1")


def test_retour_titre_est_masque():
    """INV-1/FR-007 : le retour anticipé « titre » porte aussi un prompt
    officiel masqué, jamais la capture brute."""
    payload = oc._official_free_payload()
    body = {
        "model": "deepseek-v4.1-flash-free",
        "messages": [
            payload["system"],
            {"role": "user", "content": "You are a title generator. Generate a brief title."},
        ],
        "stream": True,
    }
    wire, _forced = oc._free_wire_body(body, force_stream=True, egress_ip="10.9.9.1")
    assert residual_paths(wire["messages"][0]["content"]) == []
