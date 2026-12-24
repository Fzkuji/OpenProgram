"""The setup import from the command line and as ``/import`` in a conversation."""
from __future__ import annotations

import argparse
import json

import pytest

from openprogram.interfaces.cli.commands.maintenance import app_import as cli
from openprogram.interfaces.cli.parser import _add_import_command
from openprogram.operations import import_loading
from openprogram.operations.app_import.command import import_command
from tests.support.app_setup import KEY, _claude, _write, home, state  # noqa: F401


@pytest.fixture
def run(home, capsys, monkeypatch):  # noqa: F811
    monkeypatch.setattr(cli, "_worker", lambda: None)
    parser = argparse.ArgumentParser()
    _add_import_command(parser.add_subparsers())

    def call(*arguments):
        code = cli.cmd_import(parser.parse_args(["import", *arguments]))
        out = capsys.readouterr()
        return code, out.out, out.err
    return call


def test_a_person_sees_imports_and_takes_back_from_the_command_line(home, state, run):  # noqa: F811
    _claude(home)
    _write(home / ".cursor" / "hooks.json", json.dumps({"version": 1, "hooks": {"afterAgentThought": [{"command": "x"}]}}))
    code, out, _ = run("--list")
    assert code == 0 and "Cursor: 1 not listed: hooks for events or of types OpenProgram does not have" in out
    code, out, _ = run("--show", "claude-code/skill/tidy")
    assert code == 0 and "--- SKILL.md" in out and "Tidies." in out and KEY not in out
    assert run("--show", "claude-code/skill/none")[0] == 2
    assert run("--history")[1] == "Nothing has been imported yet.\n"
    code, out, _ = run("--only", "skill", "--yes")
    assert code == 0 and "Imported 1." in out and "--undo" in out
    source = home / ".claude" / "skills" / "tidy" / "SKILL.md"
    source.write_text(source.read_text(encoding="utf-8") + "More.\n", encoding="utf-8")
    assert "[ update] tidy" in run("--list", "--only", "skill")[1]
    assert "+More." in run("--show", "claude-code/skill/tidy")[1]
    assert run("--undo")[0] == 2 and (state / "skills" / "tidy").is_dir()
    code, out, _ = run("--undo", "--yes")
    assert code == 0 and "tidy: taken back" in out and not (state / "skills" / "tidy").exists()
    assert "undone" in run("--history")[1]
    assert run("--undo", "--yes", "--json")[0] == 1


def test_the_command_line_says_the_name_before_and_after(home, run):  # noqa: F811
    _write(home / ".codex" / "prompts" / "review.md", "Look.\n")
    assert "OpenProgram uses this name itself; added as /review-codex" in run("--list")[1]
    assert "added as /review-codex" in run("--show", "codex/command/review.md")[1]
    assert "/review is /review-codex here." in run("--yes")[1]
    assert "/review is /review-codex here" in run("--list")[1]
    assert "review: added, /review is /review-codex" in run("--history")[1]


def test_import_in_a_conversation(home, state, monkeypatch):  # noqa: F811
    loaded = []
    monkeypatch.setattr(import_loading, "_load", loaded.append)
    say = lambda words, **context: import_command(context, words)["text"]  # noqa: E731
    assert say("").startswith("Nothing new")
    _claude(home)
    assert "Claude Code (claude-code): 1 MCP server, 1 skill, 1 command" in say("")
    assert say("nowhere").startswith("Usage: /import")
    assert "owner" in say("all", scoped=True) and not (state / "skills" / "tidy").exists()
    assert say("codex").startswith("Nothing new is ticked")
    assert say("claude-code").startswith("Imported 1 MCP server, 1 skill, 1 command")
    assert (state / "skills" / "tidy").is_dir() and "1 skill" in say("history")
    assert "Taken back" in say("undo") and not (state / "skills" / "tidy").exists()
    assert "no import to undo" in say("undo") and len(loaded) == 2


def test_import_is_a_command_of_every_surface():
    from openprogram.runtime.commands.dispatch import invoke
    found = invoke("/import history", session_id="")
    assert found.ok and found.kind == "local" and callable(found.local_handler)
