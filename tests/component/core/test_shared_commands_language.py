"""The replies of the shared slash commands come in the language of whoever sent them."""
from __future__ import annotations

import re

import pytest

from openprogram.host._platform import language
from openprogram.runtime.commands import registry
from openprogram.runtime.conversation.turn_admission import local_commands

HAN = re.compile(r"[\u4e00-\u9fff]")

#: Commands with an answer that needs no model, no network and nothing set up.
ASKED = ["/knowledge", "/knowledge list", "/knowledge show nothing", "/knowledge search", "/routine", "/routine show nothing",
         "/routine nonsense words", "/research", "/research help", "/research start", "/usage", "/usage x", "/hooks", "/hooks off 9",
         "/vim", "/vim x", "/simple-view x", "/keybindings x", "/references", "/references add", "/references remove nothing",
         "/import x", "/import history", "/import undo", "/goal", "/goal clear", "/terminal-setup nothing", "/pull-requests"]


@pytest.fixture(autouse=True)
def own_state(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENPROGRAM_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))


def _answer(text: str, code: str) -> str:
    with language.speaking(code):
        resolved = local_commands.resolve(text, "s-language")
        assert resolved is not None, text
        return local_commands.run(resolved, "s-language").text


@pytest.mark.parametrize("text", ASKED)
def test_a_reply_is_whole_in_the_language_of_the_sender(text: str) -> None:
    chinese, english = _answer(text, "zh"), _answer(text, "en")
    assert english and not HAN.search(english), english
    assert HAN.search(chinese), chinese
    # The first line that is a sentence says it in Chinese, not only a word further down.
    assert HAN.search(next(line for line in chinese.splitlines() if line.strip())), chinese


def test_the_list_of_commands_describes_them_in_both_languages() -> None:
    registry.register_shared_builtins()
    shared = [spec for spec in registry._buckets["builtin"].values() if callable(spec.builtin_handler)]
    assert len(shared) > 15
    for spec in shared:
        with language.speaking("zh"):
            assert HAN.search(spec.to_view()["description"]), spec.name
        assert not HAN.search(spec.to_view()["description"]), spec.name


def test_a_command_that_fails_says_so_in_that_language() -> None:
    def fails(_context, _args):
        raise ValueError("no such thing")

    class Resolved:
        kind, command_name, raw_args, local_handler = "local", "broken", "", staticmethod(fails)

    with language.speaking("zh"):
        assert local_commands.run(Resolved, "s1").text == "/broken 失败：ValueError: no such thing"
