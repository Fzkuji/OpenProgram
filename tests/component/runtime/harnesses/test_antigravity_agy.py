"""An Antigravity turn run in a stand-in ``agy``, headless: the first turn starts a
conversation with ``agy -p --output-format json`` and its steps show as they are written,
the next resumes it with ``-r``, the envelope settles the reply, usage and denied actions, an
ERROR status or a timeout fails the turn, Stop kills the process, and a helper from the
``agent`` tool runs there with its conversation kept for a message sent to it later."""
from __future__ import annotations

import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.host._platform.processes import process_alive

FAKE = Path(__file__).with_name("fake_agy.py")
NPM_SHIM = """@ECHO off
GOTO start
:find_dp0
SET dp0=%~dp0
EXIT /b
:start
SETLOCAL
CALL :find_dp0

IF EXIST "%dp0%\\node.exe" (
  SET "_prog=%dp0%\\node.exe"
) ELSE (
  SET "_prog=node"
  SET PATHEXT=%PATHEXT:;.JS;=;%
)

endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & "%_prog%"  "%dp0%\\{target}" %*
"""


def install_fake_agy(tmp_path: Path, monkeypatch) -> SimpleNamespace:
    """A stand-in agy on this test's paths, the app absent; returns its log and scenario."""
    from openprogram.runtime.harnesses.antigravity import agy, client, engine

    windows = sys.platform == "win32"
    binary = tmp_path / "bin" / ("agy.cmd" if windows else "agy")
    binary.parent.mkdir(parents=True, exist_ok=True)
    if windows:  # npm's batch file, the node it finds being Python
        binary.write_text(NPM_SHIM.format(target=FAKE.name))
        shutil.copy(FAKE, binary.parent)
        which = shutil.which
        monkeypatch.setattr(shutil, "which", lambda name, **kw: sys.executable if name == "node.exe"
                            else which(name, **kw))
    else:
        binary.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" "$@"\n')
    binary.chmod(0o755)
    home = tmp_path / "antigravity-cli"
    log, scenario = tmp_path / "agy.log", tmp_path / "agy-scenario.json"
    monkeypatch.setenv("AGY_BINARY", str(binary))
    monkeypatch.setenv("FAKE_AGY_HOME", str(home))
    monkeypatch.setenv("FAKE_AGY_LOG", str(log))
    monkeypatch.setenv("FAKE_AGY_SCENARIO", str(scenario))
    monkeypatch.setenv("FAKE_AGY_STATE", str(tmp_path / "agy-turns"))
    monkeypatch.setattr(agy, "home", lambda: home)
    monkeypatch.setattr(client, "home", lambda: tmp_path / "antigravity")
    monkeypatch.setattr(client, "installed", lambda: False)
    monkeypatch.setattr(engine, "POLL_SECONDS", 0.02)
    workdir = tmp_path / "work"
    workdir.mkdir(exist_ok=True)
    monkeypatch.setattr("openprogram.runtime.conversation.session_settings.workdir.runtime_location_for",
                        lambda *_a, **_k: {"workdir": str(workdir)})

    def lines() -> list[dict]:
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    fake = SimpleNamespace(home=home, workdir=workdir, binary=binary, log=lines)
    fake.script = lambda turns: scenario.write_text(json.dumps(turns))
    fake.runs = lambda: [row for row in lines() if row["argv"][:1] != ["models"]]
    fake.script([])
    return fake


@pytest.fixture
def agy_cli(tmp_path, monkeypatch):
    import openprogram.runtime.context.session_database as session_db
    from openprogram.state.store.session.session_store import SessionStore

    fake = install_fake_agy(tmp_path, monkeypatch)
    sessions = SessionStore(tmp_path / "sessions")
    sessions.create_session("s1", "main")
    monkeypatch.setattr(session_db, "default_db", lambda: sessions)
    fake.sessions = sessions
    yield fake
    sessions.close()


def _request(text="hello", *, msg="m1", model="antigravity-harness/default", mode="bypass", source="web"):
    # A helper the agent tool starts runs beside its caller's branch, without moving its head.
    return SimpleNamespace(session_id="s1", user_msg_id=msg, user_text=text, model_override=model,
                           permission_mode=mode, thinking_effort=None, attachments=None, branch_id=None,
                           agent_id="main", source=source, advance_head=source != "agent_spawn")


def _run(req, *, history=None, cancel=None, on_event=None):
    from openprogram.runtime.harnesses.antigravity.engine import AntigravityEngine

    frames: list[dict] = []
    blocks: list[dict] = []

    def seen(frame):
        frames.append(frame)
        if on_event is not None:
            on_event(frame["data"]["event"])
    result = AntigravityEngine().run_turn(
        req=req, history=history or [], on_event=seen, cancel_event=cancel or threading.Event(),
        assistant_msg_id=f"{req.user_msg_id}_reply", ordered_blocks_out=blocks, execution_context=None)
    return result, [f["data"]["event"] for f in frames], blocks


def _records(fake):
    from openprogram.runtime.harnesses import handoff
    return handoff.read_records(fake.sessions, "s1", "antigravity-harness")


def test_a_first_turn_runs_agy_headless_and_shows_its_steps_as_they_come(agy_cli):
    agy_cli.script([{
        "steps": [
            {"source": "MODEL", "type": "PLANNER_RESPONSE", "thinking": "Look first.",
             "tool_calls": [{"name": "run_command", "args": {"CommandLine": "ls", "Cwd": "/w"}}]},
            {"source": "MODEL", "type": "RUN_COMMAND", "content": "Created At: x\na.txt"},
            {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "There is a.txt."},
        ],
        "sleep": 1.0,
        "envelope": {"response": "There is a.txt.", "num_turns": 2,
                     "usage": {"input_tokens": 120, "output_tokens": 30, "thinking_tokens": 10,
                               "cache_read_tokens": 40}},
    }])
    seen_while_running: list[str] = []

    def on_event(event):
        if _alive(agy_cli):
            seen_while_running.append(event["type"])
    (text, usage, calls), events, _ = _run(_request("what is here?", model="antigravity-harness/gemini-3-pro"),
                                          on_event=on_event)
    [run] = agy_cli.runs()
    argv = run["argv"]
    assert argv[:2] == ["-p", "what is here?"] and argv[argv.index("--output-format") + 1] == "json"
    assert "-r" not in argv and argv[argv.index("--model") + 1] == "gemini-3-pro"
    assert Path(run["cwd"]).resolve() == agy_cli.workdir.resolve()
    assert text == "There is a.txt."
    assert [e["type"] for e in events] == ["thinking", "tool_use", "tool_result", "text"]
    assert "tool_use" in seen_while_running  # shown before agy ended
    assert events[1]["tool"] == "bash" and events[2]["result"] == "a.txt" and calls[0]["tool"] == "bash"
    assert usage["input_tokens"] == 120 and usage["output_tokens"] == 40 and usage["cache_read_tokens"] == 40
    record = next(iter(_records(agy_cli).values()))
    assert record["thread_id"] == "conv-1" and record["via"] == "agy" and record["own_turns"] == ["step:0"]
    assert record["seen"] == "m1_reply"


def _alive(fake) -> bool:
    """Whether the stand-in agy is still running (it sleeps before it prints its envelope)."""
    runs = fake.runs()
    if not runs:
        return False
    return process_alive(runs[-1]["pid"])


def test_the_next_turn_resumes_the_same_conversation_with_r(agy_cli):
    agy_cli.script([{"envelope": {"response": "one"}}, {"envelope": {"response": "two"}}])
    _run(_request("first"))
    history = [{"id": "m1", "role": "user", "content": "first"}, {"id": "m1_reply", "role": "assistant", "content": "one"}]
    (text, _, _), _, _ = _run(_request("second", msg="m2"), history=history)
    first, second = agy_cli.runs()
    assert text == "two" and "-r" not in first["argv"]
    assert second["argv"][second["argv"].index("-r") + 1] == "conv-1" and second["argv"][:2] == ["-p", "second"]
    assert "--model" not in second["argv"]  # default: agy's own choice
    assert next(iter(_records(agy_cli).values()))["own_turns"] == ["step:0", "step:1"]


def test_turns_said_here_reach_a_new_agy_conversation_as_a_handoff(agy_cli):
    agy_cli.script([{"envelope": {"response": "ok"}}])
    history = [{"id": "h1", "role": "user", "content": "earlier question"},
               {"id": "h1_reply", "role": "assistant", "content": "earlier answer"}]
    _run(_request("go on", msg="m2"), history=history)
    prompt = agy_cli.runs()[0]["argv"][1]
    assert "earlier question" in prompt and "earlier answer" in prompt and prompt.endswith("go on")


def test_an_error_status_fails_the_turn(agy_cli):
    from openprogram.models.providers.failures.errors import LLMError
    agy_cli.script([{"envelope": {"status": "ERROR", "response": "quota exceeded\nmore"}, "exit": 1}])
    with pytest.raises(LLMError, match="quota exceeded"):
        _run(_request("hi"))


def test_a_run_that_hits_its_time_limit_fails_the_turn(agy_cli):
    from openprogram.models.providers.failures.errors import LLMError
    agy_cli.script([{"envelope": None, "exit": 3}])
    with pytest.raises(LLMError, match="time limit"):
        _run(_request("hi"))


def test_a_run_without_a_sign_in_says_to_sign_in(agy_cli):
    from openprogram.models.providers.failures.errors import ErrorReason, LLMError
    agy_cli.script([{"envelope": None, "exit": 1, "stderr": "Error: not signed in. Run agy to sign in."}])
    with pytest.raises(LLMError, match="Run `agy` in a terminal") as caught:
        _run(_request("hi"))
    assert caught.value.reason == ErrorReason.AUTHENTICATION


def test_denied_actions_show_in_the_reply_as_agy_reports_them(agy_cli):
    agy_cli.script([{"envelope": {"response": "I could not delete it.",
                                  "denied_actions": ["run_command: rm -rf build", {"tool": "write_file", "path": "/etc/x"}]}}])
    (text, _, _), _, _ = _run(_request("clean up"))
    assert text.startswith("I could not delete it.")
    assert "- run_command: rm -rf build" in text and '"tool": "write_file"' in text and "permissions.allow" in text


def test_plan_mode_runs_agy_read_only(agy_cli):
    agy_cli.script([{"envelope": {"response": "plan"}}])
    _run(_request("plan it", mode="plan"))
    argv = agy_cli.runs()[0]["argv"]
    assert argv[argv.index("--mode") + 1] == "plan"


def test_stop_kills_the_agy_process(agy_cli):
    agy_cli.script([{"steps": [{"source": "MODEL", "type": "PLANNER_RESPONSE",
                                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "sleep 9"}}]}],
                     "sleep": 30}])
    cancel = threading.Event()
    stopped_at: list[float] = []

    def stop_once_it_works(event):
        if event["type"] == "tool_use" and not cancel.is_set():
            stopped_at.append(time.monotonic())
            cancel.set()
    (_, _, _), events, _ = _run(_request("wait"), cancel=cancel, on_event=stop_once_it_works)
    assert time.monotonic() - stopped_at[0] < 10
    assert not process_alive(agy_cli.runs()[0]["pid"])
    assert events[-1]["type"] == "tool_result" and events[-1]["outcome"] == "cancelled"


def test_the_app_running_takes_a_new_chat_but_a_helper_runs_in_agy(agy_cli, monkeypatch):
    from openprogram.runtime.harnesses.antigravity import client, engine
    monkeypatch.setattr(client, "installed", lambda: True)
    monkeypatch.setattr(client, "hub", lambda: (1, "token"))
    turn = engine.AntigravityTurn(req=_request("hi"), history=[], on_event=lambda e: None, cancel_event=None,
                                  assistant_msg_id="m1_reply", ordered_blocks_out=None)
    from openprogram.runtime.harnesses import handoff
    assert turn._way({}, handoff.ThreadPlan("start"))[0] == "app"
    agy_cli.script([{"envelope": {"response": "done"}}])
    (text, _, _), _, _ = _run(_request("do it", msg="h1", source="agent_spawn"))
    assert text == "done" and len(agy_cli.runs()) == 1
    assert list(_records(agy_cli)) == ["agent:h1"]


def test_models_come_from_agy_when_only_agy_is_installed(agy_cli):
    from openprogram.runtime.harnesses import models
    entry = models.read_antigravity()
    assert entry["installed"] and entry["cli"]["installed"]
    assert [m["id"] for m in entry["models"]] == ["gemini-3-flash", "gemini-3-flash-lite", "gemini-3-pro"]
    assert entry["models"][0].get("default")


def test_an_app_model_name_maps_onto_agys_own():
    from openprogram.runtime.harnesses.antigravity import agy
    listed = [{"id": "gemini-3-flash"}, {"id": "gemini-3-flash-lite"}, {"id": "gemini-3-pro"}]
    assert agy.model_arg("flash", listed) == "gemini-3-flash"
    assert agy.model_arg("flash_lite", listed) == "gemini-3-flash-lite"
    assert agy.model_arg("default", listed) is None and agy.model_arg("gpt-9", listed) is None

    grouped = agy._parse_models(
        "* gemini-4-neon-high\n"
        "  gemini-4-neon-low\n"
        "  gemini-4-neon-xhigh\n"
        "  gemini-pro-orchestrator\n"
        "  gemini-pro-orchestrator-neon\n"
    )
    assert [m["id"] for m in grouped] == ["gemini-4-neon", "gemini-pro-orchestrator"]
    assert grouped[0]["default"] is True and grouped[0]["efforts"] == ["low", "high", "xhigh"]
    assert agy.model_and_effort("gemini-4-neon", grouped, effort="xhigh") == ("gemini-4-neon-xhigh", None)
    assert agy.model_and_effort("gemini-pro-orchestrator-neon", grouped, effort="high") == ("gemini-pro-orchestrator-neon", None)
    assert agy.model_and_effort("gemini-3-pro", listed, effort="high") == ("gemini-3-pro", "high")
    argv = agy.turn_args("/bin/agy", "hi", model="gemini-3-pro", effort="high")
    assert argv[argv.index("--effort") + 1] == "high"


def test_on_windows_agy_cmd_is_found(tmp_path, monkeypatch):
    from openprogram.runtime.harnesses.antigravity import agy
    from openprogram.runtime.harnesses.claude_code import client as cc_client

    home = tmp_path / "home"
    roaming = home / "AppData" / "Roaming"
    local = home / "AppData" / "Local"
    npm = roaming / "npm"
    for d in (home, roaming, local, npm):
        d.mkdir(parents=True, exist_ok=True)
    cmd = npm / "agy.cmd"
    cmd.write_text("@echo off\r\n")
    cmd.chmod(0o755)

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("APPDATA", str(roaming))
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("COMSPEC", r"C:\Windows\system32\cmd.exe")
    monkeypatch.delenv("AGY_BINARY", raising=False)
    monkeypatch.setattr(agy, "_found", (None, 0.0))
    monkeypatch.setattr(cc_client, "_login_dirs", lambda: [])

    found = agy.binary_path()
    assert found is not None and os.path.normpath(found) == os.path.normpath(str(cmd))
    argv = agy.turn_args(found, "hello")
    assert argv[:2] == [found, "-p"]


#: What cmd.exe would cut at the line break, replace or run.
HARD_MESSAGE = 'Fix this 5" disk & echo INJECTED\n\n100% of %PATH% stays: a&b "c d"\\'


def test_the_message_reaches_agy_as_it_was_written(agy_cli):
    _run(_request(HARD_MESSAGE))
    assert agy_cli.runs()[0]["argv"][:2] == ["-p", HARD_MESSAGE]


def test_the_agents_commands_get_agys_folder_on_path_not_its_nodes(agy_cli):
    _run(_request("hi"))
    first = agy_cli.runs()[0]["path"].split(os.pathsep)[0]
    assert os.path.normcase(first) == os.path.normcase(str(agy_cli.binary.parent))


def test_a_long_message_shortens_the_handoff_before_it_fails(agy_cli):
    """Windows starts a program with 32,767 characters at most; the message itself is never cut."""
    from openprogram.models.providers.failures.errors import LLMError
    history = [{"id": f"h{n}", "role": "user", "content": f"turn {n} " + "x" * 1000} for n in range(40)]
    message = "read this log: " + "y" * 20_000
    _run(_request(message), history=history)
    prompt = agy_cli.runs()[0]["argv"][1]
    assert prompt.endswith(message) and "turn 39 " in prompt and "[Earlier turns left out]" in prompt
    if sys.platform != "win32":
        return
    with pytest.raises(LLMError, match="the message is too long: Windows starts"):
        _run(_request("y" * 33_000, msg="m2"))
    assert len(agy_cli.runs()) == 1
