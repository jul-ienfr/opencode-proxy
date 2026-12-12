"""Durcissement de la jambe free : diversité TLS et credential console.

Deux mécanismes posés le 2026-12-12 :

* la diversité TLS par IP est **inerte par défaut** — le gate est sensible au
  couple UA↔face réseau, elle s'active après mesure live ;
* le credential console est **refusé** sur la jambe free sans acquittement
  mono-IP explicite : un compte unique lierait toutes les IP.
"""

from __future__ import annotations

import pytest

import opencode as oc
from free.console_auth import apply_console_auth


@pytest.fixture(autouse=True)
def _no_tls_impersonate(monkeypatch):
    """Neutralise le preset global pour tester l'override Bun."""
    monkeypatch.setattr(oc, "_OPENCODE_TLS_IMPERSONATE", "")


def test_tls_variation_inerte_par_defaut(monkeypatch):
    monkeypatch.delenv("OPENCODE_FREE_TLS_DIVERSITY", raising=False)
    a = oc._free_fp_override("2.4.1", (), "10.0.0.1")
    b = oc._free_fp_override("2.4.1", (), "10.0.0.2")
    assert a["extra_fp"] == b["extra_fp"]
    assert "tls_cert_compression" not in a["extra_fp"]
    assert "tls_record_size_limit" not in a["extra_fp"]


def test_tls_variation_active_differe_par_ip(monkeypatch):
    monkeypatch.setenv("OPENCODE_FREE_TLS_DIVERSITY", "1")
    a = oc._free_fp_override("2.4.1", (), "10.0.0.1")
    b = oc._free_fp_override("2.4.1", (), "10.0.0.2")
    assert a["extra_fp"] != b["extra_fp"]
    # Le JA3 et les signature algorithms restent l'ancre vérifiée du gate.
    assert a["ja3"] == b["ja3"] == oc._OPENCODE_JA3
    assert (
        a["extra_fp"]["tls_signature_algorithms"]
        == b["extra_fp"]["tls_signature_algorithms"]
    )
    # Stable pour une même IP.
    again = oc._free_fp_override("2.4.1", (), "10.0.0.1")
    assert again["extra_fp"] == a["extra_fp"]


def test_tls_variation_sans_ip_ne_varie_pas(monkeypatch):
    monkeypatch.setenv("OPENCODE_FREE_TLS_DIVERSITY", "1")
    a = oc._free_fp_override("2.4.1", (), "")
    assert "tls_cert_compression" not in a["extra_fp"]


def test_console_credential_refuse_sans_acquittement(monkeypatch):
    """Flag d'activation seul : le credential ne doit PAS partir."""
    monkeypatch.setenv("OPENCODE_ALLOW_CONSOLE_CREDENTIAL", "1")
    monkeypatch.delenv("OPENCODE_CONSOLE_SINGLE_IP", raising=False)
    monkeypatch.setenv("OPENCODE_CONSOLE_TOKEN", "secret-token")
    headers = {
        "Authorization": "Bearer public",
        "User-Agent": "opencode/latest/2.4.1/cli",
    }
    out = apply_console_auth(dict(headers))
    assert out["Authorization"] == "Bearer public"
    assert "x-opencode-org-id" not in out
    assert out["User-Agent"] == headers["User-Agent"]


def test_console_credential_accepte_avec_acquittement(monkeypatch):
    monkeypatch.setenv("OPENCODE_ALLOW_CONSOLE_CREDENTIAL", "1")
    monkeypatch.setenv("OPENCODE_CONSOLE_SINGLE_IP", "1")
    monkeypatch.setenv("OPENCODE_CONSOLE_TOKEN", "secret-token")
    monkeypatch.setenv("OPENCODE_CONSOLE_ORG", "org-42")
    out = apply_console_auth({"Authorization": "Bearer public"})
    assert out["Authorization"] == "Bearer secret-token"
    assert out["x-opencode-org-id"] == "org-42"


def test_console_credential_inerte_sans_flag(monkeypatch):
    monkeypatch.delenv("OPENCODE_ALLOW_CONSOLE_CREDENTIAL", raising=False)
    monkeypatch.delenv("OPENCODE_CONSOLE_SINGLE_IP", raising=False)
    monkeypatch.setenv("OPENCODE_CONSOLE_TOKEN", "secret-token")
    out = apply_console_auth({"Authorization": "Bearer public"})
    assert out["Authorization"] == "Bearer public"


# ── Diversité d'identité (versions/UA/corps) ──────────────────────────────

class _Profile:
    def __init__(self, version):
        self.version = version


class _Registry:
    """Stub minimal : seules les versions vérifiées comptent."""

    def __init__(self, versions):
        self._versions = list(versions)

    def verified(self):
        return [_Profile(v) for v in self._versions]


def test_diversite_identite_inerte_par_defaut(monkeypatch):
    """Sans flag : une seule version (la plus récente), comportement historique."""
    from free.runtime_identity import runtime_profile_versions

    monkeypatch.delenv("OPENCODE_FREE_IDENTITY_DIVERSITY", raising=False)
    assert runtime_profile_versions(_Registry(["2.3.0", "2.4.1"])) == ("2.4.1",)
    assert runtime_profile_versions(_Registry(["2.4.1"])) == ("2.4.1",)


def test_diversite_identite_active_rend_la_pool(monkeypatch):
    """Avec le flag : la pool entière, triée du plus récent au plus ancien."""
    from free.runtime_identity import runtime_profile_versions

    monkeypatch.setenv("OPENCODE_FREE_IDENTITY_DIVERSITY", "1")
    assert runtime_profile_versions(_Registry(["2.3.0", "2.4.1"])) == (
        "2.4.1",
        "2.3.0",
    )
    # Le plancher de runtime reste appliqué : 2.2.5 n'est pas une version servie.
    assert runtime_profile_versions(_Registry(["2.2.5", "2.3.0"])) == ("2.3.0",)


def test_diversite_identite_ne_cree_aucune_version(monkeypatch):
    """Le flag ne fabrique rien : registre vide → pool vide."""
    from free.runtime_identity import runtime_profile_versions

    monkeypatch.setenv("OPENCODE_FREE_IDENTITY_DIVERSITY", "1")
    assert runtime_profile_versions(_Registry([])) == ()
