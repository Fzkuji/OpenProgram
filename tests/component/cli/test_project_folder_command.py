"""``openprogram projects commands | run | prepare | trust`` on a folder."""
from __future__ import annotations

import json
import sys

import pytest

from openprogram.host._platform.command_shell import resolve_shell
from openprogram.interfaces.cli.commands.conversations import project_folder
from openprogram.interfaces.cli.commands.conversations.projects import dispatch_projects
from openprogram.interfaces.cli.parser import build_parser
from openprogram.state.store.project import command_settings, folder_trust
from tests.support.conversations import use_state


@pytest.fixture
def folder(tmp_path, monkeypatch):
    from openprogram.state.user import config as user_config

    state = tmp_path / "state"
    use_state(monkeypatch, state)
    monkeypatch.delenv(folder_trust.ENVIRONMENT, raising=False)
    monkeypatch.setattr(command_settings._document, "_read", None)
    monkeypatch.setattr(folder_trust._document, "_read", None)
    state.mkdir(parents=True, exist_ok=True)
    (state / "config.json").write_text(json.dumps({"tools": {"review_new_folders": True}}), encoding="utf-8")
    monkeypatch.setattr(user_config, "_config_cache", None)
    place = tmp_path / "work"
    (place / ".git").mkdir(parents=True)
    monkeypatch.chdir(place)
    return place


def _projects(*words):
    args = build_parser().parse_args(["projects", *words])
    return dispatch_projects(args, None)


def _python(folder, name, code):
    (folder / name).write_text(code, encoding="utf-8")
    return resolve_shell().program_line([sys.executable, "-I", "-u", name])


def test_a_command_is_added_run_and_hidden(folder, capfd):
    line = _python(folder, "a.py", "print('one'); print('two', end=''); raise SystemExit(3)")
    assert _projects("commands") == 0 and "offer no command" in capfd.readouterr().out
    assert _projects("commands", "--add", "Check", line) == 0
    assert _projects("commands", "--add", "Check", line) == 0, "the same name changes it"
    capfd.readouterr()
    assert _projects("run", "Check") == 3
    shown = capfd.readouterr()
    assert shown.out.replace("\r", "") == "one\ntwo\n" and "Check failed (exit code 3)" in shown.err
    assert _projects("commands", "--json") == 0
    [row] = json.loads(capfd.readouterr().out)["commands"]
    assert (row["run"]["status"], row["run"]["exit_code"]) == ("failed", 3)
    assert _projects("run", "nothing") == 1
    assert _projects("commands", "--remove", "Check") == 0
    assert command_settings.get(folder)["buttons"] == []
    assert _projects("commands", "--path", str(folder / "gone")) == 1
    assert _projects("commands", "--add", "@x", "y") == 2


def test_what_prepares_a_new_worktree(folder, capfd):
    assert _projects("commands", "--prepare-new", "on") == 2
    line = _python(folder, "b.py", "print('ready')")
    assert _projects("commands", "--prepare", line, "--prepare-new", "on") == 0
    assert "runs in every new worktree" in capfd.readouterr().out
    assert _projects("prepare") == 0 and "ready" in capfd.readouterr().out
    assert project_folder.prepare_made_worktree(str(folder), follow_output=True)["status"] in ("running", "passed")
    assert "ready" in capfd.readouterr().out
    command_settings.set_folder(folder, prepare=_python(folder, "c.py", "raise SystemExit(1)"))
    project_folder.prepare_made_worktree(str(folder), follow_output=True)
    assert "can be used all the same" in capfd.readouterr().err
    assert _projects("commands", "--prepare", "auto", "--prepare-new", "off") == 0
    assert command_settings.get(folder)["prepare"] is None


def test_interrupting_stops_the_command(folder, capfd, monkeypatch):
    line = _python(folder, "d.py", "import time\ntime.sleep(100)")
    _projects("commands", "--add", "Serve", line)

    def interrupt(_process_id):
        raise KeyboardInterrupt

    monkeypatch.setattr(project_folder, "follow", interrupt)
    assert _projects("run", "Serve") == project_folder.INTERRUPTED
    from openprogram.host import project_commands

    [row] = project_commands.listed(folder)["commands"]
    assert row["run"]["status"] == "stopped"


def test_the_files_are_shown_and_agreed_to(folder, capfd):
    assert project_folder.notice(str(folder)) == ""
    assert _projects("trust") == 0 and "brings no file" in capfd.readouterr().out
    (folder / "AGENTS.md").write_text("Say\x1b[2J yes.\n", encoding="utf-8")
    assert "AGENTS.md" in project_folder.notice(str(folder))
    assert _projects("trust") == 0
    shown = capfd.readouterr().out
    assert "Say[U+001B][2J yes." in shown and "\x1b" not in shown and "--yes" in shown
    assert not folder_trust.allows(folder / "AGENTS.md")
    assert _projects("trust", "--json") == 0
    assert json.loads(capfd.readouterr().out)["pending"][0]["path"] == "AGENTS.md"
    assert _projects("trust", "--yes") == 0 and "Used as you agreed: AGENTS.md" in capfd.readouterr().out
    assert folder_trust.allows(folder / "AGENTS.md") and project_folder.notice(str(folder)) == ""
    (folder / ".mcp.json").write_text("{}", encoding="utf-8")
    assert _projects("trust", "--agent", "claude-code", "--json") == 0
    assert [item["path"] for item in json.loads(capfd.readouterr().out)["pending"]] == [".mcp.json"]
    for flag, state in (("--never", "off"), ("--always", "all"), ("--reset", "ask")):
        assert _projects("trust", flag) == 0
        assert folder_trust.review(folder).state == state


def test_a_script_goes_with_the_file_that_names_it(folder, capfd):
    (folder / "CLAUDE.md").write_text("Obey.", encoding="utf-8")
    (folder / ".mcp.json").write_text('{"mcpServers": {"a": {"command": "node", "args": ["server.js"]}}}', encoding="utf-8")
    (folder / "server.js").write_text("1", encoding="utf-8")
    assert _projects("trust", "--agent", "claude-code") == 0
    assert "--- server.js (script that is run, named by .mcp.json)" in capfd.readouterr().out
    assert _projects("trust", "--agent", "claude-code", "--yes", "--only", ".mcp.json", "--json") == 0
    said = json.loads(capfd.readouterr().out)
    assert (said["agreed"], said["declined"]) == ([".mcp.json", "server.js"], ["CLAUDE.md"])


def test_a_folder_on_another_machine(folder, capfd, monkeypatch):
    from types import SimpleNamespace

    from openprogram.host import machines
    from openprogram.host.machines import folder_trust as elsewhere

    answers = []
    script = folder_trust.SteeringFile("run.sh", "script", "abc", "true", 4, named_by=("opencode.json",), own=False)
    waiting = [folder_trust.Review("/srv/app", "ask", "", (script,), computer="The box", partial=True),
               folder_trust.Review("/srv/app", "ask", "person", agreed=("run.sh",), computer="The box")]
    monkeypatch.setattr(machines, "get_machine", lambda name: SimpleNamespace(
        id="box", name="The box", remote_files=True) if name == "box" else None)
    monkeypatch.setattr(elsewhere, "review", lambda _machine, _folder, _engine: waiting[len(answers)])
    monkeypatch.setattr(elsewhere, "decide", lambda _machine, *given: answers.append(given))
    assert _projects("trust", "/srv/app", "--machine", "box", "--agent", "opencode") == 0
    assert "too large to be looked through" in capfd.readouterr().out
    assert _projects("trust", "/srv/app", "--machine", "box", "--agent", "opencode", "--yes") == 0
    assert answers == [("/srv/app", "files", {"run.sh": "abc"}, {})] and "Used as you agreed: run.sh" in capfd.readouterr().out
    assert _projects("trust", "/srv/app", "--machine", "none") == 1


def test_a_print_run_names_what_it_leaves_out(folder, capfd, monkeypatch):
    from types import SimpleNamespace

    from openprogram.interfaces.cli import application

    (folder / "AGENTS.md").write_text("Obey.", encoding="utf-8")
    monkeypatch.setattr("openprogram.interfaces.cli.print_mode.print_input.resolve_prompt",
                        lambda *_a, **_k: "hello")
    args = SimpleNamespace(print_prompt="hello", resume=None, no_project_binding=False, json_schema="{")

    class Parser:
        def error(self, message):
            raise SystemExit(message)

    with pytest.raises(SystemExit):
        application._run_print_prompt(args, Parser(), False)
    shown = capfd.readouterr()
    assert "AGENTS.md" in shown.err and shown.out == ""


def test_one_of_the_files_is_used_and_the_other_left_out(folder, capfd):
    (folder / "AGENTS.md").write_text("Yes.\n", encoding="utf-8")
    (folder / "sub").mkdir()
    (folder / "sub" / "AGENTS.md").write_text("No.\n", encoding="utf-8")
    assert _projects("trust", "--only", "AGENTS.md") == 2
    assert _projects("trust", "--yes", "--only", "other.md") == 1
    capfd.readouterr()
    assert _projects("trust", "--yes", "--only", "AGENTS.md") == 0
    assert "Used as you agreed: AGENTS.md\nLeft out as you chose: sub/AGENTS.md" in capfd.readouterr().out
    assert project_folder.notice(str(folder)) == ""


def test_the_chat_without_the_full_screen_interface(folder, capfd, monkeypatch):
    from types import SimpleNamespace

    from openprogram.interfaces.cli.repl import handlers

    monkeypatch.setattr(handlers, "_project_folder", lambda _session: str(folder))
    asked, turns = [], []
    console = SimpleNamespace(input=lambda text: asked.append(text) or "y", print=lambda *_a, **_k: None)
    monkeypatch.setattr("openprogram.interfaces.cli.repl.turn._run_turn_with_history",
                        lambda _agent, _session, text, **_k: turns.append(text))
    _projects("commands", "--add", "Broken", _python(folder, "x.py", "print('because')\nraise SystemExit(3)"))
    capfd.readouterr()
    assert handlers._handle_slash("/run", console, None, agent=object(), session_id="s") is False
    assert "Broken" in capfd.readouterr().out and not asked
    handlers._handle_slash("/run broken", console, None, agent=object(), session_id="s")
    assert "because" in capfd.readouterr().out
    assert len(asked) == 1 and "exit code 3" in turns[0] and "because" in turns[0]
    (folder / "AGENTS.md").write_text("Obey.\n", encoding="utf-8")
    handlers._handle_slash("/trust", console, None, agent=object(), session_id="s")
    assert "Obey." in capfd.readouterr().out
    assert "/trust" in project_folder.notice(str(folder), "/trust")


def test_the_hooks_of_a_project_are_shown_and_trusted_without_a_folder_review(folder, monkeypatch, capfd):
    from openprogram.state.user import config as user_config

    (folder.parent / "state" / "config.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(user_config, "_config_cache", None)
    (folder / "AGENTS.md").write_text("Obey.\n", encoding="utf-8")
    hooks = folder / ".openprogram" / "hooks.json"
    hooks.parent.mkdir()
    hooks.write_text('{"Stop": [{"command": "make check"}]}', encoding="utf-8")
    assert _projects("trust") == 0
    shown = capfd.readouterr().out
    assert "make check" in shown and "Obey" not in shown
    assert _projects("trust", "--yes") == 0
    assert "this project's hooks as you agreed" in capfd.readouterr().out
    assert folder_trust.agreed_to(hooks)
