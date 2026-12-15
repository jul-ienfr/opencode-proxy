"""Tests du moteur de sonde CLI (verdict et échéance quotidienne)."""

from pathlib import Path

from free.ip_registry.adapters.cli_probe import (
    CliStationProbe,
    classify_cli_output_line,
    seconds_to_utc_midnight,
)


def test_classify_limit_message():
    assert (
        classify_cli_output_line(
            'message="stream error" error="AI_APICallError: Free usage limit reached."'
        )
        == "limit"
    )
    assert classify_cli_output_line("Free usage limit reached.") == "limit"
    assert classify_cli_output_line("usage limit reached") == "limit"


def test_classify_ok_line():
    assert classify_cli_output_line("OK") == "ok"
    assert classify_cli_output_line("  OK  \n") == "ok"
    assert classify_cli_output_line("\x1b[0mOK\x1b[0m\n") == "ok"


def test_classify_other_lines_are_neutral():
    assert classify_cli_output_line("> build · deepseek-v4.1-flash-free") == ""
    assert classify_cli_output_line("") == ""
    assert classify_cli_output_line("OK, but not exactly") == ""


def test_seconds_to_utc_midnight_is_bounded():
    value = seconds_to_utc_midnight()
    assert 60.0 <= value <= 86_400.0


def test_station_homes_are_isolated(tmp_path):
    """[6/6] Un home CLI par station : plus de verrou SQLite partagé.

    Les chaînes parallèles mouraient en « unable to open database file »
    sur le home commun → status=0 partout → aucun 200 possible.
    """
    ref = tmp_path / "oc-cli-home"
    share = ref / ".local" / "share" / "opencode"
    share.mkdir(parents=True)
    (share / "auth.json").write_text("{}", encoding="utf-8")
    (ref / ".local" / "state" / "opencode" / "locks").mkdir(parents=True)
    (ref / ".local" / "state" / "opencode" / "locks" / "x.lock").write_text(
        "", encoding="utf-8"
    )

    probe = CliStationProbe(home=ref)
    home1 = probe._station_home(1)
    home2 = probe._station_home(2)
    assert home1 != home2
    assert home1.name.endswith("-station1")
    assert home2.name.endswith("-station2")
    # Auth copiée, base verrouillée JAMAIS copiée (DB neuve par station).
    assert (home1 / ".local" / "share" / "opencode" / "auth.json").is_file()
    assert not (home1 / ".local" / "state" / "opencode" / "locks" / "x.lock").exists()
    assert not (home1 / ".local" / "share" / "opencode" / "opencode.db").exists()
    # Deuxième appel : réutilise, ne recopille pas.
    assert probe._station_home(1) == home1
    env = probe._env(3)
    assert env["HOME"].endswith("-station3")
    assert Path(env["HOME"], ".local", "share", "opencode").is_dir()
