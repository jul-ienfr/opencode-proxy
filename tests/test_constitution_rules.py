"""Constitution 1.3.0 — les règles multiplateforme, silencieuses et 429 existent.

Un principe non testé dérive.  Ce test vérifie que les règles XV/XVI/XVII
restent dans la constitution et que leurs gates exécutables existent.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONSTITUTION = ROOT / ".specify" / "memory" / "constitution.md"


def test_constitution_declares_version_1_3_2():
    text = CONSTITUTION.read_text(encoding="utf-8")
    assert "**Version** : 1.3.2" in text


def test_constitution_declares_the_new_principles():
    text = CONSTITUTION.read_text(encoding="utf-8")
    for heading in (
        "### XV. Multiplateforme par construction",
        "### XVI. Aucune fenêtre intempestive, exécution silencieuse",
        "### XVII. Fiabilité, performance, qualité, modularité, maintenabilité",
        "### XVIII. Un 429 de format bloque l'IP 24 h, il ne consomme pas son quota",
    ):
        assert heading in text
    assert "Windows, Linux et macOS" in text
    assert "CREATE_NO_WINDOW" in text
    assert "core.process.run_hidden" in text
    # [XVIII] Un 429 de format quarantaine l'IP 24 h, sans la condamner comme
    # quota consommé.
    assert "format_429" in text
    assert "format_blocked_until" in text
    assert "86 400" in text
    # [XVIII amendé 2026-12-09] Une IP grillée reste en 429 les 24 h pleines,
    # même avec le bon format ensuite : retester la même IP ne valide rien.
    assert "Une fois l'IP grillée" in text
    assert "elle reste en 429" in text
    assert "24 h complètes" in text
    assert "IP neuve, jamais grillée" in text
    # [I/VII] `usable` = preuve 200, jamais un tunnel up.
    assert "`usable`** est réservé à une **preuve 200**" in text
    assert "transport_usable" in text


def test_the_constitution_has_executable_gates():
    assert (ROOT / "core" / "process.py").is_file()
    assert (ROOT / "scripts" / "platform_audit.py").is_file()
    assert (ROOT / "tests" / "test_platform_audit.py").is_file()
    assert (ROOT / "tests" / "test_option_map.py").is_file()
