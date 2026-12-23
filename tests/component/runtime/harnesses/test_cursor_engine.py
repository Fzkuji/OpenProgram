"""A Cursor turn against a stand-in ``cursor-agent``: a new chat is made with ``create-chat``
and answered with ``-p``, the next message resumes it in its folder, its lines show as frames
and cards with OpenProgram's tool names, Full access runs it with ``--force``, Stop ends it,
a run with no sign-in says to sign in, and its turns are kept as the engine's own so the sync
does not write them twice."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

FAKE = Path(__file__).with_name("fake_cursor_agent.py")


@pytest.fixture
def cursor_agent(tmp_path, monkeypatch):
    from openprogram.runtime.harnesses.cursor import client, engine
    import openprogram.runtime.context.session_database as session_db
    from openprogram.state.store.session.session_store import SessionStore

    if sys.platform == "win32":
        # As Cursor installs it: a batch file, and the node.exe and index.js it runs in a
        # versions folder; the node here is Python.
        binary = tmp_path / "cursor-agent" / "cursor-agent.cmd"
        version = binary.parent / "versions" / "2025.11.06-8fe8a63"
        version.mkdir(parents=True)
        (version / "index.js").write_text(
            f"import runpy, sys; sys.argv[0] = {str(FAKE)!r}; runpy.run_path(sys.argv[0], run_name='__main__')",
            encoding="utf-8")
        binary.write_text(f'@"{sys.executable}" "%~dp0versions\\{version.name}\\index.js" %*\n', encoding="utf-8")
        which = client.shutil.which
        monkeypatch.setattr(client.shutil, "which", lambda name, **kw: sys.executable if name == "node.exe"
                            else which(name, **kw))
    else:
        binary = tmp_path / "cursor-agent"
        binary.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" "$@"\n')
        binary.chmod(0o755)
    log = tmp_path / "cursor.log"
    scenario = tmp_path / "scenario.json"
    home = tmp_path / ".cursor"
    home.mkdir()
    monkeypatch.setenv("CURSOR_AGENT_BINARY", str(binary))
    monkeypatch.setenv("CURSOR_CONFIG_DIR", str(home))
    monkeypatch.setenv("FAKE_CURSOR_LOG", str(log))
    monkeypatch.setenv("FAKE_CURSOR_SCENARIO", str(scenario))
    monkeypatch.setenv("FAKE_CURSOR_STATE", str(tmp_path / "turns"))
    monkeypatch.setattr(client, "signed_in", lambda: True)
    monkeypatch.setattr(engine, "POLL_SECONDS", 0.02)
    sessions = SessionStore(tmp_path / "sessions")
    sessions.create_session("s1", "main")
    monkeypatch.setattr(session_db, "default_db", lambda: sessions)
    workdir = tmp_path / "work"
    workdir.mkdir()
    monkeypatch.setattr("openprogram.runtime.conversation.session_settings.workdir.runtime_location_for",
                        lambda *_a, **_k: {"workdir": str(workdir)})

    def lines():
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    fake = SimpleNamespace(sessions=sessions, workdir=workdir, home=home, tmp=tmp_path, binary=binary, log=lines)
    fake.script = lambda turns: scenario.write_text(json.dumps(turns))
    fake.turns = lambda: [row for row in lines() if "-p" in row["argv"]]
    yield fake
    sessions.close()


def _request(text="hello", *, msg="m1", mode="bypass", model="cursor-harness/auto"):
    return SimpleNamespace(session_id="s1", user_msg_id=msg, user_text=text, model_override=model,
                           permission_mode=mode, thinking_effort=None, attachments=None, branch_id=None,
                           agent_id="main", source="web")


def _run(req, *, history=None, cancel=None, on_event=None):
    from openprogram.runtime.harnesses.cursor.engine import CursorEngine

    frames: list[dict] = []
    blocks: list[dict] = []

    def seen(frame):
        frames.append(frame)
        if on_event is not None:
            on_event(frame["data"]["event"])
    result = CursorEngine().run_turn(
        req=req, history=history or [], on_event=seen, cancel_event=cancel or threading.Event(),
        assistant_msg_id=f"{req.user_msg_id}_reply", ordered_blocks_out=blocks, execution_context=None)
    return result, [f["data"]["event"] for f in frames], blocks


def _record(fake):
    from openprogram.runtime.harnesses import handoff
    return next(iter(handoff.read_records(fake.sessions, "s1", "cursor-harness").values()))


def _say(text):
    return {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}


def _tool(subtype, call_id, kind, args, result=None):
    body = {"args": args, **({"result": result} if result is not None else {})}
    return {"type": "tool_call", "subtype": subtype, "call_id": call_id, "tool_call": {kind: body}}


def _chat(fake, chat_id):
    from openprogram.state.store.session.external_import import cursor
    [conversation] = [c for c in cursor.conversations([fake.home]) if c.id == chat_id]
    return cursor.parse(conversation)


def test_a_new_chat_is_made_and_its_reply_shows_with_openprograms_tool_names(cursor_agent):
    cursor_agent.script([[
        {"type": "thinking", "subtype": "delta", "text": "Look "},
        {"type": "thinking", "subtype": "delta", "text": "first."},
        _tool("started", "t1", "shellToolCall", {"command": "ls", "workingDirectory": "/w"}),
        _tool("completed", "t1", "shellToolCall", {"command": "ls"},
              {"success": {"stdout": "a.txt\n", "stderr": "", "exitCode": 0}}),
        _tool("started", "t2", "readToolCall", {"path": "a.txt"}),
        _tool("completed", "t2", "readToolCall", {"path": "a.txt"}, {"success": {"content": "hi", "totalLines": 1}}),
        {"type": "something_new", "x": 1},
        _say("There is "), _say("a.txt."),
    ]])
    (text, _, calls), events, blocks = _run(_request("what is here?"))
    assert text == "There is a.txt."
    assert [e["type"] for e in events] == ["thinking", "thinking", "tool_use", "tool_result", "tool_use",
                                           "tool_result", "text", "text"]
    assert events[2]["tool"] == "bash" and json.loads(events[2]["input"]) == {"command": "ls", "workdir": "/w"}
    assert events[3]["result"].strip() == "a.txt" and not events[3]["is_error"]
    assert events[4]["tool"] == "read" and json.loads(events[4]["input"]) == {"file_path": "a.txt"}
    assert [c["tool"] for c in calls] == ["bash", "read"]
    assert blocks[0] == {"type": "thinking", "text": "Look first.", "round_start": True}
    create, turn = cursor_agent.log()
    assert create["argv"] == ["create-chat"] and Path(create["cwd"]).resolve() == cursor_agent.workdir.resolve()
    record = _record(cursor_agent)
    chat_id = record["thread_id"]
    assert turn["argv"][:5] == ["-p", "--output-format", "stream-json", "--resume", chat_id]
    assert "--model" not in turn["argv"] and turn["argv"][-1] == "what is here?"
    # Its turn is the engine's own, by the id the app's reader gives it.
    session = _chat(cursor_agent, chat_id)
    assert [t.user_text for t in session.turns] == ["what is here?"]
    assert record["own_turns"] == [session.turns[0].turn_id] and record["seen"] == "m1_reply"


def test_the_next_message_resumes_the_chat_in_its_folder(cursor_agent):
    cursor_agent.script([[_say("one")], [_say("two")]])
    _run(_request("first"))
    chat_id = _record(cursor_agent)["thread_id"]
    history = [{"id": "m1", "role": "user", "content": "first"}, {"id": "m1_reply", "role": "assistant", "content": "one"}]
    (text, _, _), _, _ = _run(_request("second", msg="m2", model="cursor-harness/gpt-5"), history=history)
    assert text == "two"
    runs = cursor_agent.turns()
    assert len([r for r in cursor_agent.log() if r["argv"] == ["create-chat"]]) == 1
    assert runs[-1]["argv"][3:7] == ["--resume", chat_id, "--model", "gpt-5"] and runs[-1]["argv"][-1] == "second"
    session = _chat(cursor_agent, chat_id)
    assert _record(cursor_agent)["own_turns"] == [t.turn_id for t in session.turns] and len(session.turns) == 2


def test_turns_said_here_reach_the_chat_before_the_message(cursor_agent):
    cursor_agent.script([[_say("ok")]])
    history = [{"id": "h1", "role": "user", "content": "earlier question"},
               {"id": "h1_reply", "role": "assistant", "content": "earlier answer"}]
    _run(_request("now this", msg="m2"), history=history)
    prompt = cursor_agent.turns()[-1]["argv"][-1]
    assert "User: earlier question" in prompt and "Assistant: earlier answer" in prompt
    assert prompt.endswith("now this")


def test_full_access_runs_it_with_force_and_other_modes_without(cursor_agent):
    cursor_agent.script([
        [_say("a")],
        [_tool("started", "t1", "shellToolCall", {"command": "rm -rf build"}),
         _tool("completed", "t1", "shellToolCall", {"command": "rm -rf build"},
               {"rejected": {"command": "rm -rf build", "reason": "not allowed"}}),
         _say("It was refused.")],
    ])
    _run(_request("x", mode="bypass"))
    assert "--force" in cursor_agent.turns()[-1]["argv"]
    history = [{"id": "m1", "role": "user", "content": "x"}, {"id": "m1_reply", "role": "assistant", "content": "a"}]
    _, events, _ = _run(_request("y", msg="m2", mode="ask"), history=history)
    assert "--force" not in cursor_agent.turns()[-1]["argv"]
    [result] = [e for e in events if e["type"] == "tool_result"]
    assert result["is_error"] and result["result"].startswith("Cursor did not run this")


def test_stop_ends_the_run(cursor_agent):
    cursor_agent.script([[_tool("started", "t1", "shellToolCall", {"command": "sleep 9"}), {"sleep": 20}]])
    cancel = threading.Event()
    began = time.monotonic()
    # Stopped once its call shows, however long the stand-in takes to start.
    (_, _, _), events, _ = _run(_request("wait"), cancel=cancel,
                                on_event=lambda e: e["type"] == "tool_use" and cancel.set())
    assert time.monotonic() - began < 10
    assert events[-1]["type"] == "tool_result" and events[-1]["outcome"] == "cancelled"
    assert _record(cursor_agent)["seen"] == "m1_reply"


def test_not_signed_in_says_to_sign_in_without_running_it(cursor_agent, monkeypatch):
    from openprogram.models.providers.failures.errors import ErrorReason, LLMError
    from openprogram.runtime.harnesses.cursor import client
    monkeypatch.setattr(client, "signed_in", lambda: False)
    with pytest.raises(LLMError, match="cursor-agent login") as caught:
        _run(_request("hi"))
    assert caught.value.reason == ErrorReason.AUTHENTICATION and cursor_agent.log() == []


def test_a_sign_in_screen_stops_the_run_and_says_to_sign_in(cursor_agent):
    from openprogram.models.providers.failures.errors import LLMError
    cursor_agent.script([[{"signin": True}]])
    began = time.monotonic()
    with pytest.raises(LLMError, match="cursor-agent login"):
        _run(_request("hi"))
    assert time.monotonic() - began < 10


def test_a_failed_run_fails_the_turn(cursor_agent):
    from openprogram.models.providers.failures.errors import LLMError
    cursor_agent.script([[{"exit": 1, "stderr": "Error: model unavailable"}]])
    with pytest.raises(LLMError, match="model unavailable"):
        _run(_request("hi"))


def test_a_picture_is_not_passed_on_and_the_message_says_so(cursor_agent):
    cursor_agent.script([[_say("ok")]])
    req = _request("look")
    req.attachments = [{"type": "image", "media_type": "image/png", "data": "aGk="}]
    _run(req)
    assert cursor_agent.turns()[-1]["argv"][-1] == "look\n\n[1 attached image could not be passed on to Cursor.]"


def test_the_sync_writes_only_the_turns_made_in_the_terminal(cursor_agent, monkeypatch):
    """The engine's turn is not written twice; one typed in ``cursor-agent`` later follows it."""
    from openprogram.state.store.session.external_import import app_sync
    from openprogram.state.store.session.external_import.model import CURSOR
    monkeypatch.setitem(app_sync.ENGINES, CURSOR, ("cursor-harness", "cursor"))
    monkeypatch.setattr(app_sync, "FOLLOWED", (*app_sync.FOLLOWED, CURSOR))
    store = cursor_agent.sessions
    cursor_agent.script([[_say("first")], [_say("second")]])
    _run(_request("one"))
    store.append_message("s1", {"id": "m1", "role": "user", "content": "one", "parent_id": None,
                                "caller": "ROOT", "predecessor": "ROOT", "created_at": 1000})
    store.append_message("s1", {"id": "m1_reply", "role": "assistant", "content": "first",
                                "parent_id": "m1", "caller": "ROOT", "predecessor": "m1", "created_at": 1001})
    store.set_head("s1", "m1_reply")
    record = _record(cursor_agent)
    subprocess.run([str(cursor_agent.binary), "-p", "--output-format", "stream-json", "--resume",
                    record["thread_id"], "two"], cwd=record["cwd"], check=True, capture_output=True,
                   env=os.environ.copy())
    found = app_sync.items(claude_app=cursor_agent.tmp / "none", claude_homes=[cursor_agent.tmp / "none"],
                           dsh_home=cursor_agent.tmp / "none", antigravity_homes=[],
                           cursor_homes=[cursor_agent.home], hermes_homes=[])
    [result] = app_sync.sync(store=store, ledger_root=cursor_agent.tmp / "ledger", agent_id="main", found=found)
    assert result["session_id"] == "s1" and result["turns_added"] == 1
    head = store.get_session("s1")["head_id"]
    texts = [m["content"] for m in store.get_branch("s1", head) if m["role"] in ("user", "assistant")]
    assert texts == ["one", "first", "two", "second"]


def test_only_cursor_agent_chats_go_on_in_the_engine(cursor_agent, monkeypatch):
    """The editor's chats cannot be resumed by ``cursor-agent``: they stay on OpenProgram's own engine."""
    from openprogram.state.store.session.external_import import app_sync
    from openprogram.state.store.session.external_import.model import CURSOR
    monkeypatch.setitem(app_sync.ENGINES, CURSOR, ("cursor-harness", "cursor"))
    cursor_agent.script([[_say("ok")]])
    _run(_request("one"))
    [item] = app_sync._cursor_items([cursor_agent.home])
    assert item.engine and app_sync._provider(item) == "cursor-harness"
    editor = app_sync.Item(CURSOR, "e1", "", None, 0.0, lambda: None, engine=False)
    assert app_sync._provider(editor) is None


#: What cmd.exe would cut at the line break, replace or run.
HARD_MESSAGE = 'Fix this 5" disk & echo INJECTED\n\n100% of %PATH% stays: a&b "c d"\\'


def test_the_message_reaches_cursor_agent_as_it_was_written(cursor_agent):
    _run(_request(HARD_MESSAGE))
    assert cursor_agent.turns()[0]["argv"][-1] == HARD_MESSAGE


def test_the_agents_commands_get_cursor_agents_folder_on_path_not_its_nodes(cursor_agent):
    """The Node that Cursor brings must not replace the person's own in the commands it runs."""
    _run(_request("hi"))
    for run in cursor_agent.log():
        first = run["path"].split(os.pathsep)[0]
        assert os.path.normcase(first) == os.path.normcase(str(cursor_agent.binary.parent)), run["argv"]


def test_a_long_message_shortens_the_handoff_before_it_fails(cursor_agent):
    """Windows starts a program with 32,767 characters at most; the message itself is never cut,
    and one that cannot be sent leaves no empty chat behind."""
    from openprogram.models.providers.failures.errors import LLMError
    history = [{"id": f"h{n}", "role": "user", "content": f"turn {n} " + "x" * 1000} for n in range(40)]
    message = "read this log: " + "y" * 20_000
    _run(_request(message), history=history)
    prompt = cursor_agent.turns()[0]["argv"][-1]
    assert prompt.endswith(message) and "turn 39 " in prompt and "[Earlier turns left out]" in prompt
    if sys.platform != "win32":
        return
    runs = len(cursor_agent.log())
    with pytest.raises(LLMError, match="the message is too long: Windows starts"):
        _run(_request("y" * 33_000, msg="m2"))
    assert len(cursor_agent.log()) == runs


@pytest.mark.skipif(sys.platform != "win32", reason="Windows batch files")
def test_a_batch_file_with_no_known_program_behind_it_never_cuts_a_message(cursor_agent):
    """One line is quoted for cmd.exe; a line break, which it cannot carry, is refused."""
    from openprogram.models.providers.failures.errors import LLMError
    [script] = cursor_agent.binary.parent.glob("versions/*/index.js")
    script.rename(script.with_name("main.js"))
    cursor_agent.binary.write_text(cursor_agent.binary.read_text(encoding="utf-8").replace("index.js", "main.js"),
                                   encoding="utf-8")
    message = HARD_MESSAGE.replace("\n", " ")
    _run(_request(message))
    assert cursor_agent.turns()[0]["argv"][-1] == message
    with pytest.raises(LLMError, match="line breaks"):
        _run(_request(HARD_MESSAGE, msg="m2"))
    with pytest.raises(LLMError, match="too long"):
        _run(_request("y" * 9_000, msg="m3"))
    assert len(cursor_agent.turns()) == 1


@pytest.mark.skipif(sys.platform != "win32", reason="Windows batch files")
def test_the_newest_installed_version_is_started_with_its_own_node(tmp_path):
    from openprogram.runtime.harnesses.cursor import client
    binary = tmp_path / "cursor-agent.cmd"
    binary.write_text("@echo off\n")
    assert client.command(str(binary)) == [str(binary)]
    for name in ("2025.9.18-7ae6800", "2025.11.06-8fe8a63", "2025.11.06.partial-download", "tmp"):
        folder = tmp_path / "versions" / name
        folder.mkdir(parents=True)
        if name[-1] != "d" and name != "tmp":
            (folder / "index.js").write_text("")
            (folder / "node.exe").write_text("")
    newest = tmp_path / "versions" / "2025.11.06-8fe8a63"
    assert client.command(str(binary)) == [str(newest / "node.exe"), str(newest / "index.js")]


@pytest.mark.parametrize("platform", ["darwin", "linux", "win32"])
def test_the_sign_in_is_read_from_cursors_files_alone(tmp_path, monkeypatch, platform):
    """No process and no keychain: ``CURSOR_API_KEY``, ``auth.json`` or the config's account."""
    from openprogram.runtime.harnesses.cursor import client
    home = tmp_path / ".cursor"
    home.mkdir()
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(client, "_config_dir", lambda: home)
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("CURSOR_API_KEY", raising=False)
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: pytest.fail("a process was started"))
    assert client.signed_in() is False
    (home / "cli-config.json").write_text(json.dumps({"authInfo": {"email": "a@example.com"}}))
    assert client.signed_in() is True
    (home / "cli-config.json").write_text("{}")
    assert client.signed_in() is False  # a logout shows at once
    auth = {"darwin": home, "linux": tmp_path / "xdg" / "cursor", "win32": tmp_path / "roaming" / "Cursor"}[platform]
    auth.mkdir(parents=True, exist_ok=True)
    (auth / "auth.json").write_text("{}")
    assert client.signed_in() is True
    (auth / "auth.json").unlink()
    monkeypatch.setenv("CURSOR_API_KEY", "k")
    assert client.signed_in() is True
