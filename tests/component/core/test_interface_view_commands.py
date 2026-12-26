"""``/simple-view`` and ``/hide-personal`` write the settings every window follows; ``openprogram setup`` asks too."""
from __future__ import annotations

import pytest

from openprogram.host._platform.language import speaking
from openprogram.interfaces.cli.setup_sections import prompts, sections
from openprogram.runtime.commands import interface_view
from openprogram.state.settings import get_settings, setting_value
from tests.component.core.test_vim_command import _run, config, isolated_commands  # noqa: F401


def test_both_are_off_until_somebody_chooses(config):
    assert setting_value("interface.view") == "full"
    assert setting_value("interface.hide_personal") is False
    rows = {row["key"]: row["widget"] for row in get_settings(key_prefix="interface.")}
    assert rows == {"interface.language": "enum", "interface.view": "enum", "interface.hide_personal": "toggle"}


def test_a_command_toggles_and_tells_the_open_windows(isolated_commands, config):
    stored, signals = config
    assert _run("/simple-view").text == interface_view.SIMPLE_TEXT
    assert _run("/hide-personal").text == interface_view.HIDDEN_TEXT
    assert stored == {"interface": {"view": "simple", "hide_personal": True}}
    assert _run("/simple-view").text == interface_view.FULL_TEXT
    assert _run("/hide-personal off").text == interface_view.SHOWN_TEXT
    assert stored == {"interface": {"view": "full", "hide_personal": False}}
    assert signals == ["settings"] * 4


def test_on_and_off_are_taken_as_said_and_other_words_change_nothing(isolated_commands, config):
    stored, signals = config
    for _ in range(2):
        assert _run("/simple-view ON").text == interface_view.SIMPLE_TEXT
    assert stored["interface"]["view"] == "simple"
    signals.clear()
    for command in ("/simple-view", "/hide-personal"):
        assert _run(f"{command} perhaps").text.startswith(f"Usage: {command} [on|off]")
    assert stored == {"interface": {"view": "simple"}} and signals == []


def test_a_setting_that_cannot_be_saved_says_why(isolated_commands, config, monkeypatch):
    _stored, signals = config
    monkeypatch.setattr("openprogram.state.settings.set_setting", lambda key, value: {"error": "the disk is full"})
    assert _run("/hide-personal on").text == "/hide-personal: the disk is full"
    assert signals == []


@pytest.mark.parametrize(("answer", "view"), [
    ("Everyday tasks: writing, files, research", "simple"), ("Writing code", "full"), ("Both", "full"),
])
def test_setup_stores_the_view_that_fits_the_answer(config, monkeypatch, capsys, answer, view):
    stored, _signals = config
    monkeypatch.setattr(prompts, "_choose_one", lambda question, choices, default: answer)
    assert sections.run_view_section() == 0
    assert stored == {"interface": {"view": view}}
    assert "/simple-view" in capsys.readouterr().out


def test_setup_in_chinese_stores_what_the_same_number_stores_in_english(config, monkeypatch, capsys):
    stored, _signals = config
    monkeypatch.setattr(prompts, "_have_questionary", lambda: False)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "1")
    said = []
    for language in ("en", "zh"):
        stored.clear()
        with speaking(language):
            assert sections.run_view_section() == 0
        assert stored == {"interface": {"view": "simple"}}
        said.append(capsys.readouterr().out)
    assert "1) Everyday tasks" in said[0] and "1) 日常事务" in said[1]


def test_a_cancelled_question_stores_nothing(config, monkeypatch):
    stored, _signals = config
    monkeypatch.setattr(prompts, "_choose_one", lambda question, choices, default: None)
    assert sections.run_view_section() == 1
    assert stored == {}
