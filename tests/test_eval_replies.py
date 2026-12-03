"""The eval tool's pure parts (the real-model run itself is manual)."""

from cutover.tools.eval_replies import DEFAULT_FIXTURES, confusion_table, main


def test_default_fixtures_path_exists():
    assert DEFAULT_FIXTURES.exists()


def test_confusion_table_counts():
    table = confusion_table([("COMPLETED", "COMPLETED"), ("BLOCKED", "COMPLETED"), ("BLOCKED", "BLOCKED"),
                             ("UNCLEAR", "ERROR")])
    lines = table.splitlines()
    assert lines[0].split()[-7:] == ["COMPL", "BLOCK", "UNAVL", "PROGR", "QUEST", "UNCLR", "ERROR"]
    blocked = next(line for line in lines if line.startswith("BLOCKED"))
    assert blocked.split()[1:3] == ["1", "1"]
    assert next(line for line in lines if line.startswith("UNCLEAR")).split()[-1] == "1"


def test_refuses_without_api_key(monkeypatch, capsys):
    from cutover.config import get_settings

    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    get_settings.cache_clear()
    try:
        assert main([]) == 2
    finally:
        get_settings.cache_clear()
    assert "ANTHROPIC_API_KEY" in capsys.readouterr().err
