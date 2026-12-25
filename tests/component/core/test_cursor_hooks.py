"""A hook written for Cursor reads its fields and answers in its words (runtime/events/cursor_hooks.py)."""
from __future__ import annotations

import json
import sys

import pytest

from openprogram.host import runtime_facts
from openprogram.runtime.events import create_event_bus, make_event
from openprogram.runtime.events.cursor_hooks import CURSOR_EVENTS, hook_input
from openprogram.runtime.events.hook_protocol import get_hook_directives, merge_hook_directives
from openprogram.runtime.events.registry import EVENTS
from openprogram.runtime.events.shell_hooks import install_config_hooks


def _tool(name, args, kind="tool.before", **payload):
    return make_event(kind, "tool", {"tool": name, "tool_call_id": "c1", "args": args, **payload}, {"session": "s1"})


@pytest.fixture
def ask(monkeypatch, tmp_path):
    """``ask(cursor event, answer, bus event)``: whether it goes on, and what the hook said."""
    monkeypatch.setattr(runtime_facts, "session_workdir", lambda session: str(tmp_path))
    folder = tmp_path / ".cursor"
    folder.mkdir()

    def run(name, answer, event, **entry):
        code = ("import json, os, pathlib, sys; pathlib.Path('read.json').write_text(sys.stdin.read()); "
                f"print({json.dumps(answer)!r})")
        bus = create_event_bus()
        install_config_hooks(bus, {event.type: [
            {"command": sys.executable, "args": ["-c", code], "cwd": str(folder), "cursor_event": name, **entry}]})
        outcome = bus.emit_gate(event)
        read = folder / "read.json"
        said = json.loads(read.read_text()) if read.exists() else None
        read.unlink(missing_ok=True)
        return outcome, said, merge_hook_directives(get_hook_directives(event))
    return run


def test_every_event_of_cursor_stands_for_one_here():
    assert {event for event, _tools in CURSOR_EVENTS.values()} <= EVENTS.keys()


def test_a_command_is_refused_in_cursors_words(ask):
    refusal = {"permission": "deny", "user_message": "no network", "agent_message": "use the cache"}
    outcome, said, _ = ask("beforeShellExecution", refusal, _tool("bash", {"command": "curl x"}), matcher="curl|wget")
    assert outcome.reasons == ["use the cache"]
    assert (said["command"], said["hook_event_name"], said["conversation_id"]) == ("curl x", "beforeShellExecution", "s1")
    # Its matcher reads the command, and the event is about commands alone.
    assert ask("beforeShellExecution", refusal, _tool("bash", {"command": "ls"}), matcher="curl|wget")[:2][1] is None
    assert ask("beforeShellExecution", refusal, _tool("read", {"file_path": "x"}))[0].allowed


def test_a_tool_is_named_as_cursor_names_it(ask):
    outcome, said, answer = ask("preToolUse", {"permission": "allow", "updated_input": {"command": "ls -l"}},
                                _tool("bash", {"command": "ls"}), matcher="Shell")
    assert outcome.allowed and said["tool_name"] == "Shell" and answer.updated_input == {"command": "ls -l"}
    assert ask("preToolUse", {}, _tool("read", {}), matcher="Shell")[1] is None
    assert hook_input("beforeMCPExecution", _tool("github__delete", {"id": 1}))["mcp_server_name"] == "github"


def test_a_message_is_refused_by_continue_and_a_told_event_answers_nothing(ask):
    message = make_event("turn.before", "user", {"session_id": "s1", "text": "hello"})
    outcome, said, _ = ask("beforeSubmitPrompt", {"continue": False, "user_message": "not today"}, message)
    assert outcome.reasons == ["not today"] and said["prompt"] == "hello"
    edited = _tool("edit", {"file_path": "a", "old_string": "1", "new_string": "2"}, "tool.finished", result_text="ok")
    outcome, said, answer = ask("afterFileEdit", {"permission": "deny", "additional_context": "x"}, edited)
    assert outcome.allowed and answer.additional_context is None
    assert said["edits"] == [{"old_string": "1", "new_string": "2"}]


@pytest.mark.parametrize(("done", "entry", "goes_on"), [
    (0, {}, True), (4, {}, True), (5, {}, False), (9, {"loop_limit": None}, True), (1, {"loop_limit": 1}, False)])
def test_a_follow_up_message_goes_on_as_often_as_the_limit_lets_it(ask, done, entry, goes_on):
    stop = make_event("turn.stop", "system", {"session_id": "s1", "continuations": done})
    outcome, said, _ = ask("stop", {"followup_message": "run the tests"}, stop, **entry)
    assert outcome.reasons == (["run the tests"] if goes_on else [])
    assert said is None or said["loop_count"] == done
