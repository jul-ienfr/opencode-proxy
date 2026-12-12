"""NordVPN service credentials : LF uniquement.

OpenVPN lit `credentials.txt` ligne par ligne. Sous Windows, `write_text`
traduisait `\\n` en `\\r\\n` : le mot de passe arrivait avec un `\\r` final
(25 octets au lieu de 24) et le serveur répondait `AUTH_FAILED` sur TOUS les
serveurs, quelle que soit l'IP. C'est la cause racine des tunnels « HS ».
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _module():
    spec = importlib.util.spec_from_file_location(
        "refresh_nord_credentials", ROOT / "scripts" / "refresh_nord_credentials.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def test_atomic_write_never_emits_crlf(tmp_path):
    module = _module()
    target = tmp_path / "credentials.txt"
    module._atomic_write(target, "user\npassword\n")
    raw = target.read_bytes()
    assert b"\r" not in raw
    assert raw == b"user\npassword\n"


def test_apply_credentials_writes_lf_only(monkeypatch, tmp_path):
    module = _module()
    env = tmp_path / "credentials.env"
    src = tmp_path / "credentials.txt"
    env.write_text("NORDVPN_TOKEN=abc\nOPENVPN_USER=old\nOPENVPN_PASSWORD=old\n")
    src.write_text("old\nold\n")
    monkeypatch.setattr(module, "ENV", env)
    monkeypatch.setattr(module, "SRC", src)
    module.apply_credentials("newuser", "newpass")
    for path in (env, src):
        raw = path.read_bytes()
        assert b"\r" not in raw, path
    assert src.read_bytes() == b"newuser\nnewpass\n"
