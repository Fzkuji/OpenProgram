"""A hook written for Claude Code or Codex runs as it is (runtime/events/claude_hooks.py)."""
from __future__ import annotations

import json
import sys
import time

import pytest

from openprogram.host import runtime_facts
from openprogram.runtime.events import create_event_bus, make_event
from openprogram.runtime.events.claude_hooks import condition_holds, hook_input, matcher_problem, matches
from openprogram.runtime.events.shell_hooks import install_config_hooks
from openprogram.state.settings import _validate_hooks


def _tool(name, args=None, kind="tool.before", **payload):
    return make_event(kind, "tool", {"tool": name, "tool_call_id": "c1", "args": args or {}, **payload},
                      {"session": "s1"})


@pytest.mark.parametrize("matcher, tool, runs", [
    ("Bash", "bash", True), ("bash", "bash", True), ("Bash", "read", False),
    ("Edit|Write", "write", True), ("Edit, Write", "edit", True), ("Write", "apply_patch", True),
    ("^Bash$", "bash", True), ("Edit.*", "edit", True), ("Task", "agent", True),
    ("mcp__github__.*", "github__delete", True), ("mcp__github__.*", "gitlab__delete", False),
    ("mcp__github__delete", "github__delete", True), ("github__delete", "github__delete", True),
    ("", "read", True), ("*", "read", True), ("Bash(", "bash", False),
])
def test_a_matcher_reads_both_names_of_a_tool(matcher, tool, runs):
    assert matches(matcher, _tool(tool)) is runs


def test_an_event_without_a_subject_ignores_the_matcher():
    assert matches("Bash", make_event("turn.stop", "system", {"session_id": "s"}))
    assert not matches("resume", make_event("session.start", "system", {"session_id": "s"}))
    assert matches("startup|resume", make_event("session.context", "user", {"session_id": "s", "source": "resume"}))
    approval = make_event("notification.emit", "agent", {"title": "Approval needed", "kind": "permission_prompt"})
    assert matches("permission_prompt", approval) and not matches("idle_prompt", approval)
    assert matches("manual", make_event("context.pre_compact", "system", {"trigger": "manual"}))


def test_the_input_has_claude_codes_fields(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime_facts, "session_workdir", lambda session: str(tmp_path) if session == "s1" else None)
    said = hook_input(_tool("write", {"file_path": "/x"}, "tool.after", result_text="done", is_error=False))
    assert said == {
        "session_id": "s1", "cwd": str(tmp_path), "hook_event_name": "PostToolUse", "tool_name": "Write",
        "tool_input": {"file_path": "/x"}, "tool_use_id": "c1", "tool_response": "done"}
    assert hook_input(_tool("github__delete"))["tool_name"] == "mcp__github__delete"
    assert hook_input(make_event("turn.stop", "system", {"session_id": "s1", "last_text": "bye"}))[
        "last_assistant_message"] == "bye"
    assert hook_input(make_event("goal.update", "system", {})) == {}


SCRIPT = """
import json, os, sys
said = json.load(sys.stdin)
if "rm" in said["tool_input"]["command"] and os.environ["CLAUDE_PROJECT_DIR"] == said["cwd"] == os.getcwd():
    print("no " + said["tool_name"], file=sys.stderr)
    sys.exit(2)
"""


def test_a_claude_code_hook_of_the_configuration_guards_its_tool_only(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime_facts, "session_workdir", lambda session: str(tmp_path))
    script = tmp_path / "guard.py"
    script.write_text(SCRIPT, encoding="utf-8")
    bus = create_event_bus()
    entry = {"matcher": "Bash", "command": sys.executable, "args": [str(script)], "timeout": 60}
    assert _validate_hooks({"tool.before": [entry]}) is None
    assert install_config_hooks(bus, {"tool.before": [entry]}) == 1
    denied = bus.emit_gate(_tool("bash", {"command": "rm x"}))
    assert not denied.allowed and denied.reasons == ["no Bash"]
    assert bus.emit_gate(_tool("bash", {"command": "ls"})).allowed
    assert bus.emit_gate(_tool("write", {"command": "rm x"})).allowed


def test_a_condition_names_the_calls_a_hook_is_for(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime_facts, "session_workdir", lambda session: str(tmp_path))
    git = "Bash(git *)"
    assert condition_holds(git, _tool("bash", {"command": "cd x && git push"}))
    assert not condition_holds(git, _tool("bash", {"command": "ls"}))
    assert not condition_holds(git, _tool("read", {"file_path": "git x"}))
    inside, outside = str(tmp_path / "src" / "a.py"), str(tmp_path / "lib" / "src" / "a.py")
    assert condition_holds("Edit(src/**)", _tool("write", {"file_path": inside}))
    assert not condition_holds("Edit(src/**)", _tool("write", {"file_path": outside}))
    assert condition_holds("Edit(*.py)", _tool("edit", {"file_path": outside}))
    # One that has no meaning here is held to its tool, and runs on no event about something else.
    assert condition_holds("Skill(deploy)", _tool("skill", {"name": "x"}))
    assert not condition_holds(git, make_event("turn.stop", "system", {}))
    assert condition_holds("", make_event("turn.stop", "system", {}))


def test_a_bracket_in_a_folder_name_is_no_pattern(monkeypatch, tmp_path):
    folder = tmp_path / "app [old]"
    folder.mkdir()
    monkeypatch.setattr(runtime_facts, "session_workdir", lambda session: str(folder))
    for name, holds in (("src/a.py", True), ("lib/a.py", False)):
        call = _tool("edit", {"file_path": str(folder / name)})
        assert condition_holds("Edit(src/**)", call) is holds
        assert condition_holds("Edit(src/a.py)", call) is holds


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell commands are read on Windows")
def test_a_condition_holds_for_a_powershell_command_that_cannot_be_read(monkeypatch):
    from openprogram.runtime.permissions import rule
    parse = rule.parse_command
    monkeypatch.setattr(rule, "parse_command", lambda tool, args, shell=None: parse(tool, args, shell="powershell"))
    hidden = _tool("bash", {"command": "$what = 'Remove-' + 'Item'; & $what $target -Recurse"})
    assert condition_holds("Bash(rm *)", hidden)
    assert not condition_holds("Bash(rm *)", _tool("bash", {"command": "Get-ChildItem"}))


@pytest.mark.parametrize("fields", [
    {"command": sys.executable, "args": ["-c", "raise SystemExit(3)"]},
    {"command": "no-such-program-here", "args": []},
    {"type": "http", "url": "http://127.0.0.1:9/none", "timeout": 1},
    {"type": "prompt", "prompt": "p"},
])
def test_a_hook_that_cannot_run_does_not_have_the_conversation_go_on(monkeypatch, fields):
    import openprogram.models.providers.streaming.background_llm as background
    monkeypatch.setattr(background, "build_background_llm", lambda **_: None)
    bus, entry = create_event_bus(), {**fields, "fail_closed": True}
    install_config_hooks(bus, {"turn.stop": [entry], "tool.before": [entry]})
    assert not bus.emit_gate(_tool("bash", {"command": "ls"})).allowed
    assert bus.emit_gate(make_event("turn.stop", "system", {})).allowed


def test_the_bus_starts_no_turn_for_a_gate_that_failed():
    bus = create_event_bus()

    def broken(_event):
        raise RuntimeError("x")

    for event in ("turn.stop", "tool.before"):
        bus.subscribe_gate(event, broken, fail_closed=True)
    assert bus.emit_gate(make_event("turn.stop", "system", {})).allowed
    assert not bus.emit_gate(_tool("bash", {"command": "ls"})).allowed


def test_an_entry_can_be_switched_off_and_can_refuse_what_it_did_not_check(tmp_path):
    crash = {"command": sys.executable, "args": ["-c", "raise SystemExit(3)"]}
    for entry, allowed in ((crash, True), ({**crash, "fail_closed": True}, False),
                           ({**crash, "fail_closed": True, "enabled": False}, True)):
        assert _validate_hooks({"tool.before": [entry]}) is None
        bus = create_event_bus()
        install_config_hooks(bus, {"tool.before": [entry]})
        assert bus.emit_gate(_tool("bash", {"command": "ls"})).allowed is allowed


def test_a_background_hook_of_a_gate_event_runs_and_decides_nothing(tmp_path):
    bus, ran = create_event_bus(), tmp_path / "ran"
    code = f"import sys, pathlib; pathlib.Path({str(ran)!r}).write_text('x'); sys.exit(2)"
    entry = {"command": sys.executable, "args": ["-c", code], "async": True}
    assert install_config_hooks(bus, {"turn.stop": [entry]}) == 1
    assert bus.emit_gate(make_event("turn.stop", "system", {})).allowed
    until = time.monotonic() + 30
    while not ran.exists() and time.monotonic() < until:
        time.sleep(0.05)
    assert ran.exists()


def test_the_setting_takes_every_kind_of_hook_and_names_a_bad_matcher():
    assert _validate_hooks({"tool.before": [
        {"type": "http", "url": "https://a.example"}, {"type": "prompt", "prompt": "p"}]}) is None
    assert "url" in _validate_hooks({"tool.before": [{"type": "http", "command": "x"}]})
    assert "matcher" in _validate_hooks({"tool.before": [{"command": "x", "matcher": "Bash("}]})
    assert "matcher" in _validate_hooks({"tool.before": [{"command": "x", "matcher": 3}]})
    assert matcher_problem("Bash(") and not matcher_problem("Bash|Edit") and not matcher_problem("*")


def test_the_event_log_keeps_the_arguments_once():
    from openprogram.runtime.events.event_log import _serialize_event
    _, before = _serialize_event(_tool("bash", {"command": "ls"}))
    _, after = _serialize_event(_tool("bash", {"command": "ls"}, "tool.after", result_text="x"))
    assert json.loads(before)["payload"]["args"] and "args" not in json.loads(after)["payload"]
