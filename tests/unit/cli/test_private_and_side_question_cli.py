"""``openprogram --private`` and the plain chat's ``/btw`` and ``/model auto``."""
from __future__ import annotations

import io
import sys
from types import SimpleNamespace

import pytest
from rich.console import Console

from openprogram.interfaces.cli import application, chat, ink
from openprogram.interfaces.cli.repl import handlers


def _console() -> Console:
    return Console(file=io.StringIO(), width=200)


def _said(console: Console) -> str:
    return " ".join(console.file.getvalue().split())


@pytest.mark.parametrize("argv", [["--private"], ["tui", "--private"], ["--private", "chat"]])
def test_private_reaches_the_terminal_ui(monkeypatch, argv):
    launched = []
    monkeypatch.setattr(sys, "argv", ["openprogram", *argv])
    monkeypatch.setattr(application, "_maybe_redirect_for_tui", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(application, "_needs_first_run_setup", lambda: False)
    monkeypatch.setattr(application, "_choose_surface", lambda: pytest.fail("a private chat has its surface"))
    monkeypatch.setattr(ink, "run_ink_tui", lambda **kwargs: launched.append(kwargs))
    application.main()
    assert [one["private"] for one in launched] == [True]
    assert application._looks_like_tui_invocation(argv)


@pytest.mark.parametrize(("argv", "why"), [
    (["--private", "-p", "hello", "--continue"], "not with --resume or --continue"),
    (["--private", "--resume", "local_1"], "not with --resume"),
    (["--private", "status"], "for the terminal chat"),
])
def test_private_is_refused_where_it_has_no_meaning(monkeypatch, capsys, argv, why):
    monkeypatch.setattr(sys, "argv", ["openprogram", *argv])
    with pytest.raises(SystemExit) as caught:
        application.main()
    assert caught.value.code == 2
    assert why in " ".join(capsys.readouterr().err.split())


def test_a_private_chat_does_not_fall_back_to_the_plain_chat(monkeypatch):
    def fail(**_kwargs):
        raise RuntimeError("no raw input")

    monkeypatch.setattr(ink, "run_ink_tui", fail)
    monkeypatch.setattr(chat, "_get_chat_runtime", lambda: pytest.fail("the plain chat writes to disk"))
    with pytest.raises(SystemExit) as caught:
        chat.run_cli_chat(tui=True, private=True)
    assert caught.value.code == 1


def test_btw_prints_the_answer_and_says_why_there_is_none(monkeypatch):
    from openprogram.runtime.conversation.turn_runtime import side_question

    asked = []
    monkeypatch.setattr(side_question, "answer", lambda sid, question: asked.append((sid, question)) or "It is [main.py].")
    console = _console()
    assert handlers._handle_slash("/btw which file is that?", console, None, session_id="s1") is False
    assert asked == [("s1", "which file is that?")]
    assert "It is [main.py]." in _said(console)

    def refuse(_sid, _question):
        raise side_question.SideQuestionError("no_conversation")

    monkeypatch.setattr(side_question, "answer", refuse)
    console = _console()
    handlers._handle_slash("/btw what now?", console, None, session_id="s1")
    assert "nothing in this conversation to ask about" in _said(console)


def test_model_auto_is_listed_and_chosen(monkeypatch):
    from openprogram.models import listing
    from openprogram.models.providers.catalog import last_used
    from openprogram.runtime.agent_registry import runtime_registry

    kept = []
    monkeypatch.setattr(listing, "list_enabled_models", lambda: [{"provider": "openai", "id": "gpt-y", "name": "GPT Y"}])
    monkeypatch.setattr(last_used, "record_last_used_model", lambda *pair: kept.append(pair))
    monkeypatch.setattr(runtime_registry, "_model_for", lambda _agent: ("auto", "auto"))
    monkeypatch.setattr(runtime_registry, "invalidate", lambda _agent: None)
    agent = SimpleNamespace(id="main", model=SimpleNamespace(provider="", id=""))
    console = _console()
    handlers._handle_model([], console, agent)
    assert "one of them is picked for each message ← current" in _said(console)
    for name in ("auto", "auto/auto"):
        handlers._handle_model([name], _console(), agent)
    assert kept == [("auto", "auto"), ("auto", "auto")]
