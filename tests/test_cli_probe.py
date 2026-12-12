"""Tests du moteur de sonde CLI (verdict et échéance quotidienne)."""

from free.ip_registry.adapters.cli_probe import (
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
