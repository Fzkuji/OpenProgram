"""Other apps' conversations follow them as they are written: what was added, and what each is doing."""
from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from pathlib import Path

import pytest

from openprogram.state.store import SessionStore
from openprogram.state.store.session.external_import import claude_code, shown
from openprogram.state.store.session.external_import.claude_live import LiveTranscripts, registry
from openprogram.state.store.session.external_import.codex_live import LiveRollouts
from openprogram.state.store.session.external_import.live import Follower
from openprogram.state.store.session.external_import.shown import everything
from openprogram.state.store.record.schema import INPUT
from tests.support.sources import entry_of


def _record(uuid, parent, kind, content, second, **extra):
    record = {"type": kind, "uuid": uuid, "parentUuid": parent, "sessionId": "cli-1", "cwd": "/work/repo",
              "timestamp": f"2026-10-01T10:{second // 60:02d}:{second % 60:02d}Z",
              "entrypoint": "claude-desktop", "message": {"role": kind, "content": content}}
    if kind == "assistant":
        record["message"].update(model="claude-test", stop_reason=extra.pop("stop", "end_turn"))
    record.update(extra)
    return record


def _turn(index, parent):
    user, reply = f"u{index}", f"a{index}"
    return [_record(user, parent, "user", f"question {index}", index * 2),
            _record(reply, user, "assistant", [{"type": "text", "text": f"answer {index}"}], index * 2 + 1)]


def _write(path: Path, records, mode="w"):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, mode, encoding="utf-8") as fh:
        fh.write("".join(json.dumps(r) + "\n" for r in records))


def _whole(path):
    return everything(claude_code.parse(path))


def _new_ones(news):
    """What of each turn is given: the message, how many blocks are here already, and the text of the rest."""
    return [(turn.text, turn.skip, "".join(block.get("text") or "" for block in turn.blocks)) for turn in news.turns]


def test_a_growing_transcript_gives_what_was_added_and_the_position_of_a_whole_reading(tmp_path) -> None:
    path = tmp_path / "cli-1.jsonl"
    live, position, parent = LiveTranscripts(), {}, None
    for index in range(5):
        turn = _turn(index, parent)
        parent = turn[-1]["uuid"]
        _write(path, turn, "a")
        news, whole = live.read(path, position), _whole(path)
        assert news.position == whole.position and news.title == whole.title
        assert _new_ones(news) == [(f"question {n}", int(n < index), "" if n < index else f"answer {n}")
                                   for n in (index - 1, index) if n >= 0]
        position = news.position
    # The turns before the last one written here are let go; what tells them from others stays.
    [followed] = [live._follow(path)]
    assert (followed.fold.session.first, len(followed.fold.session.turns)) == (3, 2)


def test_turns_that_came_since_the_last_reading_are_all_given(tmp_path) -> None:
    """Else a conversation that rests for a while would be read from its start after each rest."""
    path = tmp_path / "cli-1.jsonl"
    _write(path, _turn(0, None) + _turn(1, "a0") + _turn(2, "a1"))
    live = LiveTranscripts()
    position = live.read(path, {}).position
    for index in range(3, 7):  # looked at after each, as one being answered in its app is
        _write(path, _turn(index, f"a{index - 1}"), "a")
        live.activity(path, {})
    news = live.read(path, position)
    assert news.first == 2 and [turn.skip for turn in news.turns] == [1, 0, 0, 0, 0]
    assert news.position == _whole(path).position


def test_a_rewind_reads_the_transcript_whole_again(tmp_path) -> None:
    path = tmp_path / "cli-1.jsonl"
    _write(path, _turn(0, None) + _turn(1, "a0") + _turn(2, "a1"))
    live = LiveTranscripts()
    position = live.read(path, {}).position
    # The person went back to after the first turn and asked something else.
    _write(path, [_record("u9", "a0", "user", "another question", 30),
                  _record("a9", "u9", "assistant", [{"type": "text", "text": "another answer"}], 31)], "a")
    news = live.read(path, position)
    assert news.whole and news == _whole(path)
    assert [turn.text for turn in news.turns] == ["question 0", "another question"]


def test_what_a_session_is_doing_follows_its_last_records(tmp_path) -> None:
    path = tmp_path / "cli-1.jsonl"
    live = LiveTranscripts()
    _write(path, [_record("u0", None, "user", "list the files", 0)])
    assert live.activity(path, {}).state == "thinking"
    _write(path, [_record("a0", "u0", "assistant", [{"type": "tool_use", "id": "t1", "name": "Bash",
                                                     "input": {"command": "ls"}}], 1, stop="tool_use")], "a")
    activity = live.activity(path, {})
    assert (activity.state, activity.tool) == ("tool", "bash")
    _write(path, [_record("r0", "a0", "user", [{"type": "tool_result", "tool_use_id": "t1", "content": "a.py"}], 2),
                  {"type": "api-request", "timestamp": "2026-10-01T10:00:03Z"}], "a")
    assert live.activity(path, {}).state == "thinking"
    _write(path, [_record("a1", "r0", "assistant", [{"type": "text", "text": "a.py"}], 4)], "a")
    assert live.activity(path, {}) is None
    # Claude Code's own registry says what it does when it lists the session.
    assert live.activity(path, {"cli-1": {"status": "busy", "statusUpdatedAt": 1000}}).state == "thinking"
    _write(path, [_record("u1", "a1", "user", "and the tests?", 5)], "a")
    assert live.activity(path, {"cli-1": {"status": "idle"}}) is None
    _write(path, [_record("u2", "u1", "user", "[Request interrupted by user]", 6)], "a")
    assert live.activity(path, {}) is None


def test_the_registry_lists_running_sessions_only(tmp_path) -> None:
    folder = tmp_path / "sessions"
    folder.mkdir()
    (folder / f"{os.getpid()}.json").write_text(json.dumps(
        {"pid": os.getpid(), "sessionId": "cli-1", "status": "busy", "statusUpdatedAt": 5}))
    (folder / "999999999.json").write_text(json.dumps({"pid": 999_999_999, "sessionId": "gone", "status": "busy"}))
    (folder / f"{os.getpid()}.abc.key").write_text("not read")
    assert {k: v["status"] for k, v in registry([tmp_path]).items()} == {"cli-1": "busy"}


def test_a_codex_rollout_says_when_a_turn_and_a_tool_run(tmp_path) -> None:
    path = tmp_path / "rollout-1.jsonl"
    live = LiveRollouts()
    _write(path, [{"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t", "started_at": 100}}])
    assert live.activity(path).state == "thinking"
    _write(path, [{"type": "response_item", "payload": {"type": "function_call", "call_id": "c1",
                                                        "name": "exec_command", "arguments": "{}"}}], "a")
    assert (live.activity(path).state, live.activity(path).tool) == ("tool", "exec_command")
    _write(path, [{"type": "response_item", "payload": {"type": "function_call_output", "call_id": "c1", "output": "ok"}},
                  {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t"}}], "a")
    assert live.activity(path) is None


class _App:
    """The Claude app's files: one conversation's index entry, its transcript and registry entry."""

    def __init__(self, root: Path) -> None:
        self.claude_home = root / "claude"
        self.claude_app = root / "Claude"
        self.transcript = self.claude_home / "projects" / "-work-repo" / "cli-1.jsonl"
        meta = self.claude_app / "claude-code-sessions" / "acct" / "org" / "local_cli-1.json"
        meta.parent.mkdir(parents=True)
        meta.write_text(json.dumps({"cliSessionId": "cli-1", "cwd": "/work/repo", "title": "Fix it",
                                    "model": "claude-test", "lastActivityAt": 1000}))

    def status(self, status: str) -> None:
        folder = self.claude_home / "sessions"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{os.getpid()}.json").write_text(json.dumps(
            {"pid": os.getpid(), "sessionId": "cli-1", "status": status, "statusUpdatedAt": 1}))


@pytest.fixture
def store(tmp_path):
    s = SessionStore(tmp_path / "sessions")
    yield s
    s.close()


def _reply(store, session_id):
    head = store.get_session(session_id)["head_id"]
    return [m for m in store.get_branch(session_id, head) if m["role"] == "assistant"][-1]


def test_a_turn_being_answered_in_the_app_is_written_running_then_done(tmp_path, store, monkeypatch) -> None:
    from openprogram.state.store.session.external_import import service
    monkeypatch.setattr(service, "_default_agent_id", lambda: "main")
    app = _App(tmp_path)
    follower = Follower(claude_homes=[app.claude_home], claude_app=app.claude_app, dsh_home=tmp_path / "dsh", antigravity_homes=[], cursor_homes=[], hermes_homes=[],
                        codex_home=tmp_path / "codex", store=store)
    _write(app.transcript, _turn(0, None))
    app.status("idle")
    changed, _ = follower.wake(everything=True)
    assert changed
    # The person asks in the app; Claude Code runs a tool.
    _write(app.transcript, [_record("u1", "a0", "user", "list the files", 2),
                            _record("a1", "u1", "assistant", [{"type": "tool_use", "id": "t1", "name": "Bash",
                                                              "input": {"command": "ls"}}], 3, stop="tool_use")], "a")
    app.status("busy")
    changed, activity = follower.wake()
    [(session_id, doing)] = activity.items()
    assert (doing["state"], doing["tool"], doing["app"]) == ("tool", "bash", "Claude")
    reply = _reply(store, session_id)
    assert reply["status"] == "running"
    # The turn ends: written done, nothing is running any more, and clients are notified.
    _write(app.transcript, [_record("r1", "a1", "user", [{"type": "tool_result", "tool_use_id": "t1", "content": "a.py"}], 4),
                            _record("a2", "r1", "assistant", [{"type": "text", "text": "There is a.py."}], 5)], "a")
    app.status("idle")
    changed, activity = follower.wake()
    assert changed and activity == {}
    reply = _reply(store, session_id)
    assert reply["status"] != "running" and reply["content"] == "There is a.py."
    assert follower.wake() == (False, None)


def test_a_turn_sent_here_waits_for_the_apps_own_turn(monkeypatch) -> None:
    from openprogram.runtime.harnesses import turn as harness_turn
    from openprogram.runtime.harnesses.claude_code import engine
    from openprogram.state.store.session.external_import import claude_live

    turn = engine.ClaudeTurn.__new__(engine.ClaudeTurn)
    turn.req = type("Req", (), {"session_id": "local_x"})()
    turn.cancel_event = threading.Event()
    monkeypatch.setattr(engine.handoff, "read_records", lambda *_a: {"main": {"thread_id": "cli-1"}})
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: None)
    monkeypatch.setattr(harness_turn, "APP_WAIT_SECONDS", 0.01)
    monkeypatch.setattr(harness_turn, "APP_SYNCED_SECONDS", 0.0)
    looks = iter(["busy", "busy", "idle"])
    monkeypatch.setattr(claude_live, "registry", lambda: {"cli-1": {"status": next(looks), "pid": -1}})
    turn.wait_for_app(engine.PROVIDER)
    with pytest.raises(StopIteration):
        next(looks)  # it looked until the app's turn ended


def _dsh_log(path: Path, events) -> None:
    import zstandard
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [{"type": "session", "cwd": "/work/repo"}] + [
        {"type": kind, "seq": n, "time": 1_000_000 + n * 1000, "data": data} for n, (kind, data) in enumerate(events)]
    path.write_bytes(zstandard.ZstdCompressor().compress("".join(json.dumps(r) + "\n" for r in lines).encode()))


def test_a_deepseek_harness_turn_runs_from_its_start_to_its_end(tmp_path) -> None:
    from openprogram.state.store.session.external_import import deepseek_harness
    path = tmp_path / "s" / deepseek_harness.LOG_NAME
    call = {"message": {"content": [{"type": "tool-call", "id": "c1", "name": "shell", "arguments": "{}"}]}}
    result = {"message": {"content": [{"type": "tool-result", "toolCallId": "c1", "content": []}]}}
    _dsh_log(path, [("turn/start", {"turn": 1})])
    assert deepseek_harness.activity(path).state == "thinking"
    _dsh_log(path, [("turn/start", {"turn": 1}), ("assistant/message", call)])
    doing = deepseek_harness.activity(path)
    assert (doing.state, doing.tool, doing.since) == ("tool", "shell", 1000.0)
    _dsh_log(path, [("turn/start", {"turn": 1}), ("assistant/message", call), ("tool/result", result)])
    assert deepseek_harness.activity(path).state == "thinking"
    _dsh_log(path, [("turn/start", {"turn": 1}), ("assistant/message", call), ("tool/result", result),
                    ("turn/end", {"turn": 1, "reason": {"kind": "completed"}})])
    assert deepseek_harness.activity(path) is None


def _step(index, source, kind, second, **fields):
    return {"step_index": index, "source": source, "type": kind, "status": "DONE",
            "created_at": f"2026-11-28T21:00:{second:02d}Z", **fields}


class _Antigravity:
    """Antigravity's data folder: one conversation's transcript and its summary row."""

    def __init__(self, root: Path, cid: str = "conv-1") -> None:
        import sqlite3
        self.home = root / "antigravity"
        self.transcript = self.home / "brain" / cid / ".system_generated" / "logs" / "transcript_full.jsonl"
        self.transcript.parent.mkdir(parents=True)
        con = sqlite3.connect(self.home / "conversation_summaries.db")
        con.execute("CREATE TABLE conversation_summaries (conversation_id text, title text, preview text, "
                    "last_modified_time datetime, workspace_uris text, parent_conversation_id text, agent_name text)")
        con.execute("INSERT INTO conversation_summaries VALUES (?, 'Check the repo', '', '2026-11-28 21:00:00+00:00', "
                    "'[\"file:///work/my%20repo\"]', '', '')", (cid,))
        con.execute("INSERT INTO conversation_summaries VALUES ('sub-1', 'A subagent', '', "
                    "'2026-11-28 21:00:00+00:00', '[]', ?, 'Researcher')", (cid,))
        con.commit()
        con.close()

    def write(self, steps, mode="a") -> None:
        _write(self.transcript, steps, mode)

    def sub(self, steps, cid: str = "sub-1") -> Path:
        path = self.home / "brain" / cid / ".system_generated" / "logs" / "transcript_full.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        _write(path, steps, "a")
        return path


def test_an_antigravity_conversation_reads_as_its_turns(tmp_path) -> None:
    from openprogram.state.store.session.external_import import antigravity
    app = _Antigravity(tmp_path)
    (app.home / "brain" / "sub-1" / antigravity.TRANSCRIPT).parent.mkdir(parents=True)
    (app.home / "brain" / "sub-1" / antigravity.TRANSCRIPT).write_text("")
    app.write([_step(0, "USER_EXPLICIT", "USER_INPUT", 0,
                     content="<USER_REQUEST>\nlist the files\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nnow\n</ADDITIONAL_METADATA>"),
               _step(1, "MODEL", "PLANNER_RESPONSE", 1, model="gemini-test", thinking="Look first.",
                     tool_calls=[{"name": "run_command", "args": {"CommandLine": "ls"}}]),
               _step(2, "MODEL", "GENERIC", 2, content="Created At: x\nCompleted At: y\na.py"),
               _step(3, "SYSTEM", "SYSTEM_MESSAGE", 3, content="a reminder"),
               _step(4, "MODEL", "PLANNER_RESPONSE", 4, model="gemini-test", content="There is a.py.")])
    [conversation] = antigravity.conversations([app.home])
    assert (conversation.title, conversation.cwd) == ("Check the repo", str(Path("/work/my repo")))
    assert [s.id for s in conversation.subagents] == ["sub-1"]
    session = antigravity.parse(conversation)
    [turn] = session.turns
    assert turn.user_text == "list the files" and turn.model == "gemini-test"
    [tool] = turn.tools()
    assert (tool.name, tool.arguments, tool.result) == ("run_command", {"CommandLine": "ls"}, "a.py")
    assert turn.reply_text() == "There is a.py."


def test_what_an_antigravity_conversation_is_doing_follows_its_steps(tmp_path) -> None:
    from openprogram.state.store.session.external_import.antigravity import LiveTranscripts
    app = _Antigravity(tmp_path)
    live = LiveTranscripts()
    app.write([_step(0, "USER_EXPLICIT", "USER_INPUT", 0, content="<USER_REQUEST>\nls\n</USER_REQUEST>")])
    assert live.activity(app.transcript).state == "thinking"
    app.write([_step(1, "MODEL", "PLANNER_RESPONSE", 1, tool_calls=[{"name": "run_command", "args": {}},
                                                                    {"name": "view_file", "args": {}}])])
    assert (live.activity(app.transcript).state, live.activity(app.transcript).tool) == ("tool", "run_command")
    app.write([_step(2, "MODEL", "GENERIC", 2, content="ok")])
    assert live.activity(app.transcript).tool == "view_file"
    app.write([_step(3, "MODEL", "GENERIC", 3, content="ok")])
    assert live.activity(app.transcript).state == "thinking"
    app.write([_step(4, "MODEL", "PLANNER_RESPONSE", 4, content="Done.")])
    assert live.activity(app.transcript) is None


def test_an_antigravity_turn_is_written_running_then_done(tmp_path, store, monkeypatch) -> None:
    from openprogram.state.store.session.external_import import service
    monkeypatch.setattr(service, "_default_agent_id", lambda: "main")
    app = _Antigravity(tmp_path)
    follower = Follower(claude_homes=[tmp_path / "claude"], claude_app=tmp_path / "Claude", dsh_home=tmp_path / "dsh",
                        codex_home=tmp_path / "codex", antigravity_homes=[app.home], cursor_homes=[], hermes_homes=[], store=store)
    app.write([_step(0, "USER_EXPLICIT", "USER_INPUT", 0, content="<USER_REQUEST>\nls\n</USER_REQUEST>"),
               _step(1, "MODEL", "PLANNER_RESPONSE", 1, tool_calls=[{"name": "run_command", "args": {}}])])
    changed, activity = follower.wake(everything=True)
    [(session_id, doing)] = activity.items()
    assert (doing["state"], doing["tool"], doing["app"]) == ("tool", "run_command", "Antigravity")
    row = store.get_session(session_id)
    assert (row["source"], row["title"]) == ("antigravity", "Check the repo")
    assert _reply(store, session_id)["status"] == "running"
    app.write([_step(2, "MODEL", "GENERIC", 2, content="a.py"),
               _step(3, "MODEL", "PLANNER_RESPONSE", 3, content="There is a.py.")])
    changed, activity = follower.wake()
    assert changed and activity == {}
    reply = _reply(store, session_id)
    assert reply["status"] != "running" and reply["content"] == "There is a.py."
    # The next turn goes on in the same conversation.
    app.write([_step(4, "USER_EXPLICIT", "USER_INPUT", 4, content="<USER_REQUEST>\nthanks\n</USER_REQUEST>"),
               _step(5, "MODEL", "PLANNER_RESPONSE", 5, content="You're welcome.")])
    follower.wake()
    assert _reply(store, session_id)["content"] == "You're welcome."
    assert len([m for m in store.get_branch(session_id, store.get_session(session_id)["head_id"])
                if m["role"] == "user"]) == 2


def test_a_subagents_work_and_a_document_show_in_their_antigravity_conversation(tmp_path) -> None:
    from openprogram.state.store.session.external_import import antigravity
    app = _Antigravity(tmp_path)
    plan = app.home / "brain" / "conv-1" / "plan.md"
    app.write([_step(0, "USER_EXPLICIT", "USER_INPUT", 0, content="<USER_REQUEST>\nresearch it\n</USER_REQUEST>"),
               _step(1, "MODEL", "PLANNER_RESPONSE", 1,
                     tool_calls=[{"name": "invoke_subagent", "args": {"Prompt": "find papers"}}]),
               _step(2, "MODEL", "GENERIC", 2, content="Started subagent, conversation sub-1."),
               _step(5, "MODEL", "PLANNER_RESPONSE", 5,
                     tool_calls=[{"name": "write_file", "args": {"Path": str(plan), "Content": "draft"}}]),
               _step(6, "MODEL", "GENERIC", 6, content="written"),
               _step(7, "MODEL", "PLANNER_RESPONSE", 7, content="Here is the plan.")])
    app.sub([_step(0, "MODEL_PARENT", "USER_INPUT", 3, content="find papers"),
             _step(1, "MODEL", "PLANNER_RESPONSE", 3, tool_calls=[{"name": "search_web", "args": {"query": "agents"}}]),
             _step(2, "MODEL", "GENERIC", 4, content="results"),
             _step(3, "MODEL", "PLANNER_RESPONSE", 4, content="Found two papers.")])
    plan.write_text("# Plan\n\nStep one.")
    plan.with_name("plan.md.metadata.json").write_text("{}")
    [conversation] = antigravity.conversations([app.home])
    [turn] = antigravity.parse(conversation).turns
    spawn, write = turn.tools()
    assert spawn.result.startswith("Started subagent, conversation sub-1.")
    assert "- search_web: agents" in spawn.result and "Found two papers." in spawn.result
    texts = [b["text"] for b in turn.blocks if isinstance(b, dict) and b["type"] == "text"]
    assert texts == ["**plan.md**\n\n# Plan\n\nStep one.", "Here is the plan."]


def test_an_antigravity_conversation_runs_while_its_subagent_does(tmp_path) -> None:
    from openprogram.state.store.session.external_import import antigravity
    app = _Antigravity(tmp_path)
    app.write([_step(0, "USER_EXPLICIT", "USER_INPUT", 0, content="<USER_REQUEST>\nresearch it\n</USER_REQUEST>"),
               _step(1, "MODEL", "PLANNER_RESPONSE", 1, content="A subagent is on it.")])
    sub = app.sub([_step(0, "MODEL_PARENT", "USER_INPUT", 2, content="find papers")])
    [conversation] = antigravity.conversations([app.home])
    doing = antigravity.activity(conversation)
    assert (doing.state, doing.tool) == ("tool", "Researcher")
    _write(sub, [_step(1, "MODEL", "PLANNER_RESPONSE", 3, content="Found two papers.")], "a")
    assert antigravity.activity(conversation) is None


def test_a_deepseek_harness_log_is_read_only_as_it_grows(tmp_path) -> None:
    import zstandard
    from openprogram.state.store.session.external_import import deepseek_harness
    path = tmp_path / "s" / deepseek_harness.LOG_NAME
    path.parent.mkdir(parents=True)

    def frame(*records) -> bytes:
        return zstandard.ZstdCompressor().compress("".join(json.dumps(r) + "\n" for r in records).encode())

    call = {"message": {"content": [{"type": "tool-call", "id": "c1", "name": "shell", "arguments": "{}"}]}}
    start = frame({"type": "session"}, {"type": "turn/start", "time": 1_000_000, "data": {}})
    path.write_bytes(start)
    assert deepseek_harness.activity(path).state == "thinking"
    tool = frame({"type": "assistant/message", "time": 1_001_000, "data": call})
    with open(path, "ab") as fh:
        fh.write(tool[:5])  # a frame being written is read once it is whole
    assert deepseek_harness.activity(path).state == "thinking"
    with open(path, "ab") as fh:
        fh.write(tool[5:])
    assert deepseek_harness.activity(path).tool == "shell"
    with open(path, "ab") as fh:
        fh.write(frame({"type": "turn/end", "time": 1_002_000, "data": {}}))
    assert deepseek_harness.activity(path) is None
    # Written again from the start: read whole again.
    path.write_bytes(frame({"type": "session", "id": "other"}, {"type": "turn/start", "time": 2_000_000, "data": {}}))
    assert deepseek_harness.activity(path).since == 2000.0


def test_other_apps_calls_are_written_as_openprograms_own_tools() -> None:
    from openprogram.state.store.session.external_import.model import ExternalSession, ToolBlock, Turn

    def named(agent, name, args, result=None):
        turn = Turn(user_text="go", blocks=[ToolBlock("c1", name, args, result)])
        [block] = everything(ExternalSession(agent=agent, source_id="x", path=Path("x"), turns=[turn])).turns[0].blocks
        return block["name"], json.loads(block["input"]), block["result"]

    assert named("antigravity", "run_command", {"CommandLine": "ls", "Cwd": "/w"}) == (
        "bash", {"command": "ls", "workdir": "/w"}, None)
    assert named("antigravity", "read_file", {"Path": "/a.py", "StartLine": 3, "EndLine": 7})[:2] == (
        "read", {"file_path": "/a.py", "offset": 3, "limit": 5})
    assert named("antigravity", "edit_file", {"Path": "/a.py", "Target": "x", "Replacement": "y"})[:2] == (
        "edit", {"file_path": "/a.py", "old_string": "x", "new_string": "y"})
    assert named("cursor", "run_terminal_command_v2", {"command": "make", "cwd": "/w"}, '{"output": "ok"}') == (
        "bash", {"command": "make", "workdir": "/w"}, "ok")
    assert named("cursor", "todo_write", {"merge": True},
                 '{"finalTodos": [{"content": "a", "status": "in_progress"}]}')[:2] == (
        "todo_write", {"todos": [{"content": "a", "status": "in_progress"}]})
    assert named("cursor", "mcp-codegraph-codegraph_explore",
                 {"serverIdentifier": "user-codegraph", "toolName": "explore", "args": {"query": "q"}})[:2] == (
        "mcp__codegraph__explore", {"query": "q"})
    assert named("hermes", "search_files", {"pattern": "*.py", "target": "files", "path": "."})[:2] == (
        "glob", {"pattern": "*.py", "path": "."})
    assert named("hermes", "patch", {"mode": "replace", "path": "/a", "old_string": "x", "new_string": "y"})[0] == "edit"
    assert named("codex", "exec_command", {"cmd": "ls"})[:2] == ("bash", {"command": "ls"})
    # A subagent's call, and a tool with no counterpart, keep their app's names.
    assert named("antigravity", "invoke_subagent", {"Prompt": "p"})[0] == "invoke_subagent"
    assert named("cursor", "task_v2", {"prompt": "p"})[0] == "task_v2"


def test_a_conversation_shown_by_an_earlier_rule_is_corrected_in_place_once(tmp_path, store, monkeypatch) -> None:
    from openprogram.state.store.session.external_import import service
    monkeypatch.setattr(service, "_default_agent_id", lambda: "main")
    app = _Antigravity(tmp_path)
    follower = Follower(claude_homes=[tmp_path / "claude"], claude_app=tmp_path / "Claude", dsh_home=tmp_path / "dsh",
                        codex_home=tmp_path / "codex", antigravity_homes=[app.home], cursor_homes=[], hermes_homes=[],
                        store=store)
    app.write([_step(0, "USER_EXPLICIT", "USER_INPUT", 0, content="<USER_REQUEST>\nls\n</USER_REQUEST>"),
               _step(1, "MODEL", "PLANNER_RESPONSE", 1, tool_calls=[{"name": "run_command", "args": {"CommandLine": "ls"}}]),
               _step(2, "MODEL", "GENERIC", 2, content="a.py"),
               _step(3, "MODEL", "PLANNER_RESPONSE", 3, content="There is a.py.")])
    follower.wake(everything=True)
    [session_id] = [s["id"] for s in store.list_sessions(limit=10)]
    [tool] = [n for n in store.get_nodes(session_id) if n.metadata and n.metadata.get("tool_call_id")]
    assert (tool.name, json.loads(tool.input)) == ("bash", {"command": "ls"})
    # As written before the names were OpenProgram's own: the app's names, by an earlier rule.
    conversation = store._open(session_id)[0]
    with store._head_file_lock(conversation), conversation.writing() as w:
        reply, call = w.find(tool.caller), w.find(tool.id)
        w.correct(call, name="run_command", bodies={INPUT: '{"CommandLine": "ls"}'}, revised=True)
        w.set(reply, attrs={"import_digest": "of another rule"})
    monkeypatch.setattr(shown, "RULES", shown.RULES + 1)
    follower.wake(everything=True)
    assert [n.name for n in store.get_nodes(session_id) if n.id == tool.id] == ["run_command"]     # nothing to read
    app.write([_step(4, "USER_EXPLICIT", "USER_INPUT", 4, content="<USER_REQUEST>\nthanks\n</USER_REQUEST>"),
               _step(5, "MODEL", "PLANNER_RESPONSE", 5, content="Any time.")])
    follower.wake(everything=True)
    [tool] = [n for n in store.get_nodes(session_id) if n.metadata and n.metadata.get("tool_call_id")]
    assert (tool.name, json.loads(tool.input)) == ("bash", {"command": "ls"})
    assert len(store.get_messages(session_id)) == 5 and len(store.list_branches(session_id)) == 1


def test_a_conversation_deleted_in_its_app_is_archived_here_and_comes_back_with_it(tmp_path, store, monkeypatch) -> None:
    import shutil
    from openprogram.state.store.session.external_import import service
    monkeypatch.setattr(service, "_default_agent_id", lambda: "main")
    app = _Antigravity(tmp_path)
    other = app.home / "brain" / "conv-2" / ".system_generated" / "logs" / "transcript_full.jsonl"
    other.parent.mkdir(parents=True)
    _write(other, [_step(0, "USER_EXPLICIT", "USER_INPUT", 0, content="<USER_REQUEST>\nhi\n</USER_REQUEST>"),
                   _step(1, "MODEL", "PLANNER_RESPONSE", 1, content="Hello.")], "a")
    app.write([_step(0, "USER_EXPLICIT", "USER_INPUT", 0, content="<USER_REQUEST>\nls\n</USER_REQUEST>"),
               _step(1, "MODEL", "PLANNER_RESPONSE", 1, content="Done.")])
    follower = Follower(claude_homes=[tmp_path / "claude"], claude_app=tmp_path / "Claude", dsh_home=tmp_path / "dsh",
                        codex_home=tmp_path / "codex", antigravity_homes=[app.home], cursor_homes=[], hermes_homes=[],
                        store=store)
    follower.wake(everything=True)
    session_id = entry_of(store, "antigravity", "conv-1")["session_id"]
    kept = shutil.copytree(app.home / "brain" / "conv-1", tmp_path / "kept")
    shutil.rmtree(app.home / "brain" / "conv-1")
    follower.wake(everything=True)
    assert store.get_session(session_id)["archived"]
    shutil.copytree(kept, app.home / "brain" / "conv-1")
    follower.wake(everything=True)
    assert not store.get_session(session_id)["archived"]
    # Taken out of the archive here while the app has it no more: it stays out.
    shutil.rmtree(app.home / "brain" / "conv-1")
    follower.wake(everything=True)
    store.update_session(session_id, archived=False)
    follower.wake(everything=True)
    assert not store.get_session(session_id)["archived"]


def test_antigravity_activity_tracks_system_wakeups_and_running_tool_steps(tmp_path) -> None:
    from openprogram.state.store.session.external_import.antigravity import LiveTranscripts

    app = _Antigravity(tmp_path)
    live = LiveTranscripts()
    app.write([
        _step(0, "USER_EXPLICIT", "USER_INPUT", 0, content="<USER_REQUEST>\ngo\n</USER_REQUEST>"),
        _step(1, "MODEL", "PLANNER_RESPONSE", 1, content="Launched background command."),
        {"step_index": 2, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE",
         "created_at": "2026-11-28T21:00:02Z", "content": "Background task finished."},
    ])
    assert live.activity(app.transcript) is None

    # Model resumes after SYSTEM_MESSAGE wakeup with a tool call -> re-opens active state.
    app.write([
        _step(3, "MODEL", "PLANNER_RESPONSE", 3, tool_calls=[{"name": "run_command", "args": {}}]),
        {"step_index": 4, "source": "MODEL", "type": "GENERIC", "status": "RUNNING",
         "created_at": "2026-11-28T21:00:04Z", "content": "running..."},
    ], "a")
    doing = live.activity(app.transcript)
    assert doing is not None and (doing.state, doing.tool) == ("tool", "run_command")

    # Once the tool result reaches DONE, it drops waiting -> model is thinking until final reply.
    app.write([
        {"step_index": 4, "source": "MODEL", "type": "GENERIC", "status": "DONE",
         "created_at": "2026-11-28T21:00:05Z", "content": "done"},
    ], "a")
    thinking = live.activity(app.transcript)
    assert thinking is not None and thinking.state == "thinking"

    app.write([_step(5, "MODEL", "PLANNER_RESPONSE", 6, content="All finished.")], "a")
    assert live.activity(app.transcript) is None


def test_follower_marks_projects_changed_on_relocate_and_watches_subagents(
    tmp_path, store, monkeypatch
) -> None:
    from openprogram.state.store.project import project_store as _projects
    from openprogram.state.store.session.external_import import placing, service

    monkeypatch.setattr(service, "_default_agent_id", lambda: "main")
    target = tmp_path / "target-project"
    target.mkdir()
    proj = _projects.resolve_project(target)
    monkeypatch.setattr(placing, "folder_project", lambda cwd: proj.id if cwd == str(target) else None)

    app = _Antigravity(tmp_path)
    sub = app.sub([_step(0, "MODEL_PARENT", "USER_INPUT", 2, content="inspect")])
    app.write([
        _step(0, "USER_EXPLICIT", "USER_INPUT", 0, content="<USER_REQUEST>\ngo\n</USER_REQUEST>"),
        _step(1, "MODEL", "PLANNER_RESPONSE", 1, content="ok"),
    ])
    follower = Follower(
        claude_homes=[tmp_path / "claude"], claude_app=tmp_path / "Claude", dsh_home=tmp_path / "dsh",
        codex_home=tmp_path / "codex", antigravity_homes=[app.home], cursor_homes=[], hermes_homes=[],
        store=store,
    )
    changed, _ = follower.wake(everything=True)
    assert changed is True and follower.projects_changed is False
    assert sub in follower._hot

    # Plain append in place without relocation does not trigger projects_changed.
    app.write([
        _step(2, "USER_EXPLICIT", "USER_INPUT", 3, content="<USER_REQUEST>\nnext\n</USER_REQUEST>"),
        _step(3, "MODEL", "PLANNER_RESPONSE", 4, content="done"),
    ], "a")
    changed, _ = follower.wake()
    assert changed is True and follower.projects_changed is False

    # Simulated legacy placed=True/cwd=None relocation via _place_once sets projects_changed=True.
    [row] = store.list_sessions(limit=5)
    sid = row["id"]
    full = store.get_session(sid)
    store.update_session(sid, imported_from={**full["imported_from"], "placed": True, "cwd": None})
    import sqlite3
    con = sqlite3.connect(app.home / "conversation_summaries.db")
    con.execute("UPDATE conversation_summaries SET workspace_uris = ? WHERE conversation_id = 'conv-1'",
                (json.dumps([target.as_uri()]),))
    con.commit()
    con.close()
    changed, _ = follower.wake(everything=True)
    assert changed is True and follower.projects_changed is True
    assert store.get_session(sid)["project_id"] == proj.id


def test_antigravity_syncs_when_transcript_grows_without_advancing_mtime(tmp_path, store, monkeypatch) -> None:
    import sqlite3
    import time
    from datetime import datetime, timezone
    from openprogram.state.store.session.external_import import service

    monkeypatch.setattr(service, "_default_agent_id", lambda: "main")
    app = _Antigravity(tmp_path)
    now = time.time()
    summary_iso = datetime.fromtimestamp(now + 100, tz=timezone.utc).isoformat()
    con = sqlite3.connect(app.home / "conversation_summaries.db")
    con.execute("UPDATE conversation_summaries SET last_modified_time = ? WHERE conversation_id = 'conv-1'",
                (summary_iso,))
    con.commit()
    con.close()

    app.write([
        _step(0, "USER_EXPLICIT", "USER_INPUT", 0, content="<USER_REQUEST>\nhi\n</USER_REQUEST>"),
        _step(1, "MODEL", "PLANNER_RESPONSE", 1, content="hello"),
    ])
    # Pin transcript mtime before conversation_summaries.db's last_modified_time.
    pinned = (now - 10, now - 10)
    os.utime(app.transcript, pinned)

    follower = Follower(
        claude_homes=[tmp_path / "claude"], claude_app=tmp_path / "Claude", dsh_home=tmp_path / "dsh",
        codex_home=tmp_path / "codex", antigravity_homes=[app.home], cursor_homes=[], hermes_homes=[],
        store=store,
    )
    changed, _ = follower.wake(everything=True)
    assert changed is True
    [row] = store.list_sessions(limit=5)
    sid = row["id"]

    # Append a new turn, then restore the same mtime so updated_at does not move.
    app.write([
        _step(2, "USER_EXPLICIT", "USER_INPUT", 2, content="<USER_REQUEST>\nnext\n</USER_REQUEST>"),
        _step(3, "MODEL", "PLANNER_RESPONSE", 3, content="fresh answer"),
    ], "a")
    os.utime(app.transcript, pinned)

    assert follower.hot_changed() == {str(app.transcript)}
    changed, _ = follower.wake()
    assert changed is True
    assert _reply(store, sid)["content"] == "fresh answer"


def test_antigravity_tool_output_and_subagent_updates_refresh_stored_turn(tmp_path, store, monkeypatch) -> None:
    from openprogram.state.store.session.external_import import service

    monkeypatch.setattr(service, "_default_agent_id", lambda: "main")
    app = _Antigravity(tmp_path)
    app.write([
        _step(0, "USER_EXPLICIT", "USER_INPUT", 0, content="<USER_REQUEST>\ncheck\n</USER_REQUEST>"),
        _step(1, "MODEL", "PLANNER_RESPONSE", 1, tool_calls=[
            {"name": "run_command", "args": {"CommandLine": "ls"}},
            {"name": "invoke_subagent", "args": {"Prompt": "inspect"}},
        ]),
        {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "RUNNING",
         "created_at": "2026-11-28T21:00:02Z", "content": "running..."},
        _step(3, "MODEL", "GENERIC", 3, content="Started subagent, conversation sub-1."),
    ])
    app.sub([_step(0, "MODEL_PARENT", "USER_INPUT", 4, content="inspect")])

    follower = Follower(
        claude_homes=[tmp_path / "claude"], claude_app=tmp_path / "Claude", dsh_home=tmp_path / "dsh",
        codex_home=tmp_path / "codex", antigravity_homes=[app.home], cursor_homes=[], hermes_homes=[],
        store=store,
    )
    changed, _ = follower.wake(everything=True)
    assert changed is True
    [row] = store.list_sessions(limit=5)
    sid = row["id"]

    # Tool completes with final output and subagent finishes; turn is still at step 3,
    # so only tool results change (no new Turn added).
    app.write([
        _step(2, "MODEL", "GENERIC", 5, content="Created At: t1\nCompleted At: t2\nfinal output"),
    ], "a")
    app.sub([_step(1, "MODEL", "PLANNER_RESPONSE", 6, content="Subagent findings.")])

    changed, activity = follower.wake()
    assert changed is True
    assert activity[sid]["state"] == "thinking"
    tool_outputs = [n.output for n in store.get_nodes(sid) if n.role == "code"]
    assert any("final output" in str(o) for o in tool_outputs)
    assert any("Subagent findings." in str(o) for o in tool_outputs)

    # Final model reply ends the turn.
    app.write([_step(4, "MODEL", "PLANNER_RESPONSE", 7, content="All verified.")], "a")
    changed, activity = follower.wake()
    assert changed is True and activity == {}
    assert _reply(store, sid)["content"] == "All verified."


def test_windows_msix_claude_desktop_sessions_are_discovered_and_synced(tmp_path, store, monkeypatch) -> None:
    from types import SimpleNamespace
    from openprogram.models.gateway.agents import desktop_dirs
    from openprogram.state.store.session.external_import import app_sync, service

    monkeypatch.setattr(service, "_default_agent_id", lambda: "main")
    home = tmp_path / "home"
    roaming = home / "AppData" / "Roaming"
    local = home / "AppData" / "Local"
    pkg_roaming = local / "Packages" / "Claude_pzs8sxrjxfjjc" / "LocalCache" / "Roaming" / "Claude"
    pkg_3p = local / "Packages" / "Claude_pzs8sxrjxfjjc" / "LocalCache" / "Local" / "Claude-3p"
    claude_home = home / ".claude"
    for folder in (roaming, local, pkg_roaming, pkg_3p, claude_home):
        folder.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(desktop_dirs, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("APPDATA", str(roaming))
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.delenv("CLAUDE_APP_DIR", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)

    dirs = app_sync.claude_app_dirs()
    assert pkg_roaming in dirs and pkg_3p in dirs

    transcript = claude_home / "projects" / "-work-repo" / "cli-win.jsonl"
    _write(transcript, _turn(0, None))
    meta = pkg_3p / "claude-code-sessions" / "acct" / "org" / "local_cli-win.json"
    meta.parent.mkdir(parents=True, exist_ok=True)
    meta.write_text(json.dumps({
        "cliSessionId": "cli-win", "cwd": "/work/repo", "title": "Win MSIX",
        "model": "claude-test", "lastActivityAt": 2000,
    }))

    follower = Follower(
        claude_homes=[claude_home], dsh_home=tmp_path / "dsh", codex_home=tmp_path / "codex",
        antigravity_homes=[], cursor_homes=[], hermes_homes=[], store=store,
    )
    assert (pkg_3p / "claude-code-sessions") in follower.roots()
    changed, _ = follower.wake(everything=True)
    assert changed is True
    [row] = store.list_sessions(limit=5)
    assert row["title"] == "Win MSIX"


def _two(tmp_path, store):
    """Two conversations in the Claude app, followed: (the app, the second's transcript, the follower)."""
    app = _App(tmp_path)
    _write(app.transcript, _turn(0, None))
    other = app.transcript.with_name("cli-2.jsonl")
    _write(other, [{**record, "sessionId": "cli-2"} for record in _turn(0, None)])
    meta = app.claude_app / "claude-code-sessions" / "acct" / "org" / "local_cli-2.json"
    meta.write_text(json.dumps({"cliSessionId": "cli-2", "cwd": "/work/repo", "title": "Other",
                                "model": "claude-test", "lastActivityAt": 1000}))
    follower = Follower(claude_homes=[app.claude_home], claude_app=app.claude_app, dsh_home=tmp_path / "dsh",
                        codex_home=tmp_path / "codex", antigravity_homes=[], cursor_homes=[], hermes_homes=[],
                        store=store)
    follower.wake(everything=True)
    assert len(follower.sessions_changed) == 2
    return app, other, follower


def test_a_changed_file_reads_its_own_conversation_and_lists_nothing(tmp_path, store, monkeypatch) -> None:
    app, other, follower = _two(tmp_path, store)
    follower._rests.clear()
    looked, listed = [], []
    due = follower._due
    monkeypatch.setattr(follower, "_due", lambda key, *rest: looked.append(key) or due(key, *rest))
    monkeypatch.setattr(follower, "_list", lambda agent: listed.append(agent))
    _write(other, [{**record, "sessionId": "cli-2"} for record in _turn(1, "a0")], "a")
    changed, _ = follower.wake(paths=follower.told([str(other)]))
    assert changed is True
    assert looked == [("claude-code", "cli-2")] and listed == []
    [session_id] = follower.sessions_changed
    assert _reply(store, session_id)["content"] == "answer 1"


def test_files_that_hold_no_conversation_wake_nothing(tmp_path, store) -> None:
    _app, other, follower = _two(tmp_path, store)
    codex = tmp_path / "codex"
    # SQLite writes the ``-shm`` file again each time the loop reads Codex's own database.
    assert follower.told([str(codex / "state_5.sqlite-shm"), str(codex / "log" / "codex-tui.log"),
                          str(other.parent / "cli-2" / "subagents" / "agent-1.jsonl")]) == set()


def test_a_conversation_read_lately_rests_unless_its_turn_ends(tmp_path, store) -> None:
    app, _other, follower = _two(tmp_path, store)
    key = ("claude-code", "cli-1")
    path = [str(app.transcript)]
    question = _record("u1", "a0", "user", "question 1", 2)
    app.status("busy")
    _write(app.transcript, [question], "a")
    follower.wake(paths=[*path, str(app.claude_home / "sessions" / f"{os.getpid()}.json")])
    assert key in follower._open
    follower._rests[key] = time.monotonic() + 60
    _write(app.transcript, [_record("a1", "u1", "assistant", [{"type": "text", "text": "so far"}], 3, stop=None)], "a")
    assert follower.wake(paths=path)[0] is False
    assert follower.next_due() == follower._rests[key]
    app.status("idle")
    _write(app.transcript, [_record("a2", "a1", "assistant", [{"type": "text", "text": "done"}], 4)], "a")
    assert follower.wake(paths=[*path, str(app.claude_home / "sessions" / f"{os.getpid()}.json")])[0] is True
    assert key not in follower._open and follower.next_due() is None
    [session_id] = follower.sessions_changed
    assert "done" in _reply(store, session_id)["content"]


def test_opening_a_conversation_reads_it_again_only_when_its_files_moved(tmp_path, store, monkeypatch) -> None:
    from openprogram.state.store.session.external_import import live

    app, _other, follower = _two(tmp_path, store)
    key = ("claude-code", "cli-1")
    opened = entry_of(store, *key)["session_id"]
    read = []
    sync = live.bring.sync
    monkeypatch.setattr(live.bring, "sync", lambda found, **kw: read.extend(
        (item.agent, item.id) for item in found) or sync(found, **kw))

    # Opened as it stands: nothing of it is read again.
    assert follower.wake(paths=[], refresh=[opened])[0] is False
    assert read == []

    # It grew and was read lately: opening it does not wait for its rest to end.
    _write(app.transcript, _turn(1, "a0"), "a")
    follower._rests[key] = time.monotonic() + 60
    assert follower.wake(paths=[], refresh=[opened])[0] is True
    assert read == [key]
    assert _reply(store, opened)["content"] == "answer 1"


def test_only_a_conversation_dear_to_read_twice_in_a_row_rests(tmp_path, store, monkeypatch) -> None:
    from openprogram.state.store.session.external_import import live

    _app, _other, follower = _two(tmp_path, store)
    key = ("claude-code", "cli-1")
    item, clock = follower._items["claude-code"]["cli-1"], [0.0]
    monkeypatch.setattr(live.time, "thread_time", lambda: clock[0])
    cost = [0.0]

    def sync(_found, **_kw):
        clock[0] += cost[0]
        return []

    monkeypatch.setattr(live.bring, "sync", sync)
    rests = []
    for cost[0] in (0.0, 0.5, 0.01, 0.5, 0.5):
        follower._sync({key: item}, {})
        rests.append(round(follower._rests[key] - time.monotonic(), 1))
    assert rests == [0.0, 0.0, 0.1, 0.1, 5.0] and live.REST == 10


def test_a_new_conversation_is_listed_and_one_the_app_leaves_out_only_once(tmp_path, store, monkeypatch) -> None:
    app, _other, follower = _two(tmp_path, store)
    for agent in follower._listed_at:
        follower._listed_at[agent] = (float("-inf"), 0.0)
    made = app.transcript.with_name("cli-3.jsonl")
    _write(made, [{**record, "sessionId": "cli-3", "entrypoint": "cli"} for record in _turn(0, None)])
    assert follower.wake(paths=[str(made)])[0] is True
    assert len(follower.sessions_changed) == 1

    for agent in follower._listed_at:
        follower._listed_at[agent] = (float("-inf"), 0.0)
    listed = []
    listing = follower._list
    monkeypatch.setattr(follower, "_list", lambda agent: listed.append(agent) or listing(agent))
    run = app.transcript.with_name("sdk-1.jsonl")
    _write(run, [{**record, "sessionId": "sdk-1", "entrypoint": "sdk-py"} for record in _turn(0, None)])
    follower.wake(paths=[str(run)])
    _write(run, _turn(1, "a0"), "a")
    follower.wake(paths=[str(run)])
    assert listed == ["claude-code"]


def test_the_loop_names_what_changed_and_stops_at_once(tmp_path, store) -> None:
    from openprogram.state.store.session.external_import import live

    app, other, follower = _two(tmp_path, store)
    follower._rests.clear()
    told: list[set[str]] = []

    async def follow() -> float:
        stop = asyncio.Event()
        loop = asyncio.create_task(live.run(stop, told.append, follower=follower))
        await asyncio.sleep(1.5)
        told.clear()
        _write(other, [{**record, "sessionId": "cli-2"} for record in _turn(1, "a0")], "a")
        deadline = time.monotonic() + 10
        while not told and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        began = time.monotonic()
        stop.set()
        await asyncio.wait_for(loop, 5)
        return time.monotonic() - began

    took = asyncio.run(follow())
    assert told == [{entry_of(store, "claude-code", "cli-2")["session_id"]}]
    assert took < 1.0


def test_a_long_turn_writes_only_the_calls_that_are_new(tmp_path, store, monkeypatch) -> None:
    app, _other, follower = _two(tmp_path, store)

    def call(index, parent):
        return [_record(f"c{index}", parent, "assistant", [{"type": "tool_use", "id": f"t{index}", "name": "Bash",
                                                            "input": {"command": f"ls {index}"}}], 4 + index * 2, stop="tool_use"),
                _record(f"r{index}", f"c{index}", "user", [{"type": "tool_result", "tool_use_id": f"t{index}",
                                                             "content": f"out {index}"}], 5 + index * 2)]

    _write(app.transcript, [_record("u1", "a0", "user", "question 1", 3), *call(0, "u1"), *call(1, "r0")], "a")
    follower._rests.clear()
    follower.wake(paths=[str(app.transcript)])
    [session_id] = follower.sessions_changed

    def calls():
        """What is stored of each call, and when it was last written."""
        return dict(store._open(session_id)[0].ask(lambda db: db.execute(
            "SELECT id, changed FROM node WHERE role='code'").fetchall()))

    before = calls()
    _write(app.transcript, call(2, "r1"), "a")
    follower._rests.clear()
    follower.wake(paths=[str(app.transcript)])
    [session_id] = follower.sessions_changed
    outputs = {m.get("content") for m in store.get_messages(session_id)}
    assert len(before) == 2 and before.items() <= calls().items() and len(calls()) == 3
    assert {"out 0", "out 1", "out 2"} <= {n.output for n in store.read_index(session_id, lambda i: list(i.nodes_by_id.values()))}, outputs


def test_a_grown_turn_is_searched_for_secrets_only_where_it_grew(tmp_path, monkeypatch) -> None:
    from openprogram.state.store.session.external_import import sanitize

    secret = "ghp_" + "a1B2" * 9
    path = tmp_path / "cli-1.jsonl"
    live = LiveTranscripts()
    _write(path, _turn(0, None) + [_record("u1", "a0", "user", "question 1", 2), _record(
        "a1", "u1", "assistant", [{"type": "text", "text": f"the first answer holds {secret}"}], 3, stop="tool_use")])
    searched = []
    search = sanitize._without_secrets
    monkeypatch.setattr(sanitize, "_without_secrets", lambda text: searched.append(text) or search(text))
    first = live.read(path, {})
    assert first.turns[1].blocks[0]["text"] == "the first answer holds [secret removed]"
    searched.clear()
    _write(path, [_record("a2", "a1", "assistant", [{"type": "text", "text": f"more: {secret}"}], 4)], "a")
    second = live.read(path, first.position)
    assert [block["text"] for block in second.turns[0].blocks] == ["\n\nmore: [secret removed]"]
    assert [text for text in searched if "answer holds" in text] == []


def test_inbound_model_and_effort_sync_updates_branch_and_respects_local_override(tmp_path, store, monkeypatch) -> None:
    from openprogram.state.store.session.branch_config import config_for_branch
    from openprogram.state.store.session.external_import import service

    monkeypatch.setattr(service, "_default_agent_id", lambda: "main")
    ag = _Antigravity(tmp_path, "conv-model")
    ag.write([
        _step(0, "USER_EXPLICIT", "USER_INPUT", 0, content=(
            "<USER_SETTINGS_CHANGE>\n"
            "The user changed setting `Model Selection` from Gemini Carbon (Medium) to Gemini Neon (High).\n"
            "</USER_SETTINGS_CHANGE>\n"
            "<USER_REQUEST>\nstart\n</USER_REQUEST>"
        )),
        _step(1, "MODEL", "PLANNER_RESPONSE", 1, content="ready"),
    ])
    follower = Follower(
        claude_homes=[tmp_path / "claude"], claude_app=tmp_path / "Claude",
        dsh_home=tmp_path / "dsh", codex_home=tmp_path / "codex",
        antigravity_homes=[ag.home], cursor_homes=[], hermes_homes=[],
        store=store,
    )
    changed, _ = follower.wake(everything=True)
    assert changed
    sid = entry_of(store, "antigravity", "conv-model")["session_id"]
    row = store.get_session(sid)
    cfg = config_for_branch(row, row.get("active_branch_id"))
    assert (cfg["model_override"], cfg["thinking_effort"]) == ("gemini-4-neon", "high")

    # User overrides locally in OpenProgram -> next pass with unchanged external model must NOT clobber.
    store.update_branch_config(sid, row.get("active_branch_id"), {"model_override": "gemini-4-carbon", "thinking_effort": "low"})
    ag.write([
        _step(2, "USER_EXPLICIT", "USER_INPUT", 2, content="<USER_REQUEST>\nsecond\n</USER_REQUEST>"),
        _step(3, "MODEL", "PLANNER_RESPONSE", 3, content="ok"),
    ])
    follower._rests.clear()
    follower.wake(paths=[str(ag.transcript)])
    row = store.get_session(sid)
    cfg = config_for_branch(row, row.get("active_branch_id"))
    assert (cfg["model_override"], cfg["thinking_effort"]) == ("gemini-4-carbon", "low")

    # Now Antigravity itself switches to Claude Opus 5.5 (Medium) -> sync adopts the external switch!
    ag.write([
        _step(4, "USER_EXPLICIT", "USER_INPUT", 4, content=(
            "<USER_SETTINGS_CHANGE>\n"
            "The user changed setting `Model Selection` from Gemini Neon (High) to Claude Opus 5.5 (Medium).\n"
            "</USER_SETTINGS_CHANGE>\n"
            "<USER_REQUEST>\nthird\n</USER_REQUEST>"
        )),
        _step(5, "MODEL", "PLANNER_RESPONSE", 5, content="switched"),
    ])
    follower._rests.clear()
    follower.wake(paths=[str(ag.transcript)])
    row = store.get_session(sid)
    cfg = config_for_branch(row, row.get("active_branch_id"))
    assert (cfg["model_override"], cfg["thinking_effort"]) == ("claude-opus-5-5", "medium")


def test_claude_desktop_at_rest_effort_and_deepseek_reasoning_effort_sync(tmp_path, store, monkeypatch) -> None:
    from openprogram.state.store.session.branch_config import config_for_branch
    from openprogram.state.store.session.external_import import deepseek_harness, service

    monkeypatch.setattr(service, "_default_agent_id", lambda: "main")
    app = _App(tmp_path)
    meta_path = app.claude_app / "claude-code-sessions" / "acct" / "org" / "local_cli-1.json"
    meta_path.write_text(json.dumps({
        "cliSessionId": "cli-1", "cwd": "/work/repo", "title": "Fix it",
        "model": "claude-opus-5-6", "effort": "medium", "lastActivityAt": 1000,
    }), encoding="utf-8")
    _write(app.transcript, _turn(0, None))
    app.status("idle")
    follower = Follower(
        claude_homes=[app.claude_home], claude_app=app.claude_app,
        dsh_home=tmp_path / "dsh", antigravity_homes=[], cursor_homes=[], hermes_homes=[],
        codex_home=tmp_path / "codex", store=store,
    )
    follower.wake(everything=True)
    sid = entry_of(store, "claude-code", "cli-1")["session_id"]
    row = store.get_session(sid)
    cfg = config_for_branch(row, row.get("active_branch_id"))
    assert (cfg["model_override"], cfg["thinking_effort"]) == ("claude-opus-5-6", "medium")

    # Claude Desktop changes effort at rest (no new transcript turn).
    meta_path.write_text(json.dumps({
        "cliSessionId": "cli-1", "cwd": "/work/repo", "title": "Fix it",
        "model": "claude-opus-5-6", "effort": "max", "lastActivityAt": 1000,
    }), encoding="utf-8")
    follower._rests.clear()
    follower.wake(everything=True)
    row = store.get_session(sid)
    cfg = config_for_branch(row, row.get("active_branch_id"))
    assert cfg["thinking_effort"] == "max"

    # DeepSeek Harness extracts reasoningEffort from model/selection.
    dsh_log = tmp_path / "dsh-test" / deepseek_harness.LOG_NAME
    _dsh_log(dsh_log, [
        ("model/selection", {"provider": "deepseek-official", "model": "deepseek-v4-pro", "reasoningEffort": "high"}),
        ("turn/start", {"turn": 1}),
        ("user/message", {"message": {"content": [{"type": "text", "text": "hi"}]}}),
        ("assistant/message", {"message": {"content": [{"type": "text", "text": "hello"}]}}),
        ("turn/end", {"turn": 1, "reason": {"kind": "completed"}}),
    ])
    parsed = deepseek_harness.parse(deepseek_harness.Conversation(
        id="dsh-1", path=dsh_log, cwd="/work/repo", updated_at=1.0,
    ))
    assert parsed.model == "deepseek-v4-pro"
    assert parsed.thinking_effort == "high"


def test_the_loop_runs_on_tick_periodically(tmp_path, store) -> None:
    from openprogram.state.store.session.external_import import live

    _app, _other, follower = _two(tmp_path, store)
    ticks: list[float] = []

    async def follow() -> None:
        stop = asyncio.Event()
        loop = asyncio.create_task(live.run(
            stop, lambda _sids: None, follower=follower,
            on_tick=lambda: ticks.append(time.monotonic()),
            tick_seconds=0.05,
        ))
        deadline = time.monotonic() + 5.0
        while len(ticks) < 2 and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        stop.set()
        await asyncio.wait_for(loop, 5)

    asyncio.run(follow())
    assert len(ticks) >= 2
