"""Hermes Agent's and Cursor's conversations read from stores built here, never the real home."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.state.store.session.external_import import cursor, hermes

# -- Hermes -------------------------------------------------------------------------

HERMES_SCHEMA = """
CREATE TABLE sessions (
    id TEXT PRIMARY KEY, source TEXT NOT NULL, model TEXT, parent_session_id TEXT,
    started_at REAL NOT NULL, ended_at REAL, end_reason TEXT, cwd TEXT, billing_provider TEXT,
    title TEXT, last_activity_at REAL, hidden INTEGER NOT NULL DEFAULT 0);
CREATE TABLE messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, role TEXT NOT NULL,
    content TEXT, tool_call_id TEXT, tool_calls TEXT, tool_name TEXT, timestamp REAL NOT NULL,
    reasoning TEXT, active INTEGER NOT NULL DEFAULT 1, compacted INTEGER NOT NULL DEFAULT 0,
    display_kind TEXT, display_metadata TEXT);
"""


def _hermes_store(home: Path) -> sqlite3.Connection:
    home.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(home / "state.db")
    con.executescript(HERMES_SCHEMA)
    return con


def _session(con, sid, at, *, parent=None, ended=None, reason=None, title=None, hidden=0):
    con.execute("INSERT INTO sessions (id, source, model, parent_session_id, started_at, ended_at, end_reason, cwd,"
                " billing_provider, title, hidden) VALUES (?, 'cli', 'gpt-5.5', ?, ?, ?, ?, '/work/app', 'openai', ?, ?)",
                (sid, parent, at, ended, reason, title, hidden))


def _row(con, sid, at, role, content=None, *, calls=None, call_id=None, name=None, reasoning=None,
         active=1, compacted=0, kind=None, meta=None):
    con.execute("INSERT INTO messages (session_id, role, content, tool_call_id, tool_calls, tool_name, timestamp,"
                " reasoning, active, compacted, display_kind, display_metadata) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (sid, role, content, call_id, json.dumps(calls) if calls else None, name, at, reasoning,
                 active, compacted, kind, meta))


def _call(call_id, name, args):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def test_hermes_is_looked_for_in_its_default_folder(tmp_path, monkeypatch):
    """The import, the engine and the gateway's connector agree on it."""
    from openprogram.models.gateway.agents import hermes as connector
    from openprogram.runtime.harnesses.hermes import client

    monkeypatch.setattr(hermes.Path, "home", lambda: tmp_path)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    monkeypatch.delenv("HERMES_HOME", raising=False)
    for platform, folder in (("linux", tmp_path / ".hermes"), ("win32", tmp_path / "Local" / "hermes")):
        monkeypatch.setattr(hermes, "sys", SimpleNamespace(platform=platform))
        assert hermes.default_homes() == [] and not client.configured()
        _hermes_store(folder).close()
        (folder / "config.yaml").write_text("model: {}\n")
        assert hermes.default_homes() == [folder]
        assert client.hermes_home() == connector.home() == folder and client.configured()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "own"))
    assert client.hermes_home() == connector.home() == hermes.home() == tmp_path / "own"


def test_hermes_turns_tools_results_and_what_is_left_out(tmp_path):
    home = tmp_path / ".hermes"
    con = _hermes_store(home)
    t0 = time.time() - 3600
    summary = (hermes.SUMMARY_STARTS[0] + " Earlier turns…\nThe user asked about tests.\n" + hermes.HANDOFF_END)
    _session(con, "main", t0, title="Go tests")
    _row(con, "main", t0 + 1, "user", "[System: the session resumed]", kind="hidden")
    _row(con, "main", t0 + 2, "user", "\x00json:" + json.dumps(
        [{"type": "text", "text": "How do I run the tests?"},
         {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}}]), compacted=1, active=0)
    _row(con, "main", t0 + 3, "assistant", "", reasoning="Check the Makefile.",
         calls=[_call("call_1", "read_file", {"path": "Makefile"}), _call("call_2", "terminal", {"command": "ls"})],
         compacted=1, active=0)
    _row(con, "main", t0 + 4, "tool", "test: go test -race", call_id="call_1", name="read_file", compacted=1, active=0)
    _row(con, "main", t0 + 5, "tool", "Makefile", call_id="call_2", compacted=1, active=0)
    _row(con, "main", t0 + 6, "assistant", "Run them with -race.", compacted=1, active=0)
    # the same row again, live, as a compaction copies it: read once
    _row(con, "main", t0 + 6, "assistant", "Run them with -race.")
    _row(con, "main", t0 + 7, "user", "Remember the plan", meta=json.dumps({"model_only": True}))
    _row(con, "main", t0 + 8, "user", "dropped by a rewind", active=0)
    _row(con, "main", t0 + 9, "user", summary + "\n\nAlways add -count=1 too.")
    _row(con, "main", t0 + 10, "assistant", "Noted.")
    _row(con, "main", t0 + 11, "user", '[SYSTEM: Background process proc_1 matched watch pattern "Traceback".]')
    _row(con, "main", t0 + 12, "assistant", "The process failed.")
    # a compaction of an older Hermes went on in a child: the same conversation
    _session(con, "old", t0 - 100, ended=t0 - 50, reason="compression", title="Old")
    _row(con, "old", t0 - 90, "user", "first part")
    _row(con, "old", t0 - 80, "assistant", "ok")
    _session(con, "old-2", t0 - 50, parent="old", title="Old #2")
    _row(con, "old-2", t0 - 40, "user", "second part")
    # a subagent's session, and one Hermes hides: not listed
    _session(con, "sub", t0, parent="main", title="Subagent")
    _row(con, "sub", t0 + 1, "user", "find the lexer")
    _session(con, "gone", t0, hidden=1)
    _row(con, "gone", t0 + 1, "user", "hidden away")
    con.commit()
    con.close()
    profile = _hermes_store(home / "profiles" / "work")
    _session(profile, "w1", t0, title="Work")
    _row(profile, "w1", t0 + 1, "user", "Use pnpm.")
    profile.commit()
    profile.close()

    found = hermes.conversations([home, home / "profiles" / "work"])
    assert sorted(c.id for c in found) == ["main", "old", "w1"]
    old = next(c for c in found if c.id == "old")
    assert old.sessions == ["old", "old-2"] and old.title == "Old #2"
    assert [t.user_text for t in hermes.parse(old).turns] == ["first part", "second part"]

    session = hermes.parse(next(c for c in found if c.id == "main"))
    assert session.agent == hermes.AGENT and session.title == "Go tests" and session.cwd == "/work/app"
    assert session.model == "gpt-5.5" and session.model_provider == "openai"
    assert [t.user_text for t in session.turns] == ["How do I run the tests?\n\n[image]", "Always add -count=1 too."]
    first = session.turns[0]
    assert first.images == [("iVBORw0KGgo=", "image/png", "[image]")]
    assert first.blocks[0] == {"type": "thinking", "text": "Check the Makefile."}
    tools = first.tools()
    assert [(t.call_id, t.name, t.arguments, t.result) for t in tools] == [
        ("call_1", "read_file", {"path": "Makefile"}, "test: go test -race"),
        ("call_2", "terminal", {"command": "ls"}, "Makefile")]
    assert first.reply_text() == "Run them with -race."
    # Hermes's notice is not a turn of its own: its answer stays in the turn it came in
    assert session.turns[1].reply_text() == "Noted.\n\nThe process failed."


def test_hermes_activity_thinking_tool_done(tmp_path):
    home = tmp_path / ".hermes"
    con = _hermes_store(home)
    t0 = time.time() - 30
    _session(con, "s", t0)
    _row(con, "s", t0, "user", "earlier")
    _row(con, "s", t0 + 1, "assistant", "done before")
    _row(con, "s", t0 + 2, "user", "run the tests")
    con.commit()
    [conversation] = hermes.conversations([home])
    assert hermes.activity(conversation) == hermes.Activity("thinking", None, t0 + 2)
    assert hermes.activity(conversation) == hermes.Activity("thinking", None, t0 + 2)  # unchanged: from the cache
    _row(con, "s", t0 + 3, "assistant", "", calls=[_call("c1", "terminal", {"command": "make test"})])
    con.commit()
    assert hermes.activity(conversation) == hermes.Activity("tool", "terminal", t0 + 2)
    assert hermes.activity(f"{conversation.path}#s") == hermes.Activity("tool", "terminal", t0 + 2)
    _row(con, "s", t0 + 4, "tool", "ok", call_id="c1", name="terminal")
    con.commit()
    assert hermes.activity(conversation).state == "thinking"
    _row(con, "s", t0 + 5, "assistant", "All pass.")
    con.commit()
    assert hermes.activity(conversation) is None
    # a turn left open long ago is not running
    _row(con, "s", t0 - hermes.QUIET_SECONDS, "user", "stale")
    con.execute("UPDATE messages SET timestamp = ? WHERE session_id = 's'", (t0 - 2 * hermes.QUIET_SECONDS,))
    con.commit()
    con.close()
    assert hermes.activity(conversation) is None


# -- Cursor's editor ----------------------------------------------------------------


def _editor_store(home: Path) -> sqlite3.Connection:
    db = home / cursor.EDITOR_DB
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE cursorDiskKV (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")
    con.execute("CREATE TABLE ItemTable (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")
    return con


def _iso(at: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(at)) + f".{int(at * 1000) % 1000:03d}Z"


def _composer(con, cid, bubbles, at, **chat):
    headers = []
    for k, bubble in enumerate(bubbles):
        bid = f"b{k}"
        bubble = {"bubbleId": bid, "createdAt": _iso(at + k), **bubble}
        con.execute("INSERT INTO cursorDiskKV VALUES (?, ?)", (f"bubbleId:{cid}:{bid}", json.dumps(bubble)))
        headers.append({"bubbleId": bid, "type": bubble["type"], "createdAt": bubble["createdAt"]})
    value = {"composerId": cid, "createdAt": int(at * 1000), "status": "completed",
             "fullConversationHeadersOnly": headers, **chat}
    con.execute("INSERT INTO cursorDiskKV VALUES (?, ?)", (f"composerData:{cid}", json.dumps(value)))


def test_cursor_editor_chat_and_what_is_left_out(tmp_path):
    home = tmp_path / "User"
    con = _editor_store(home)
    t0 = time.time() - 3600
    _composer(con, "c1", [
        {"type": 1, "text": "<user_info>OS: darwin</user_info>\n<user_query>port the parser</user_query>",
         "images": [{"uuid": "i1"}], "modelInfo": {"modelName": "grok-4.6"}},
        {"type": 2, "thinking": {"text": "Look first."}},
        {"type": 2, "toolFormerData": {"toolCallId": "t1", "name": "read_file_v2", "status": "completed",
                                       "rawArgs": json.dumps({"path": "a.go"}), "result": "package a"}},
        {"type": 2, "toolFormerData": {"toolCallId": "t2", "name": "edit_file_v2", "status": "error"}},
        {"type": 2, "toolFormerData": {"toolCallId": "t3", "name": "task_v2", "status": "loading"}},
        {"type": 2, "text": "Ported."},
        {"type": 1, "text": "subagent finished", "isSimulatedMsg": True, "simulatedMsgReason": 3},
        {"type": 2, "text": "The explorer found it."},
        {"type": 1, "text": "now the tests"},
        {"type": 2, "text": "Done."},
    ], t0, name="Port the parser", workspaceIdentifier={"uri": {"fsPath": "/work/cur"}})
    _composer(con, "sub", [{"type": 1, "text": "explore"}], t0, subagentInfo={"parentComposerId": "c1"})
    _composer(con, "best", [{"type": 1, "text": "try"}], t0, isBestOfNSubcomposer=True)
    _composer(con, "empty", [], t0)
    _composer(con, "c2", [{"type": 1, "text": "tidy imports"}, {"type": 2, "text": "Tidied."}], t0 - 60)
    con.commit()
    con.close()
    space = home / "workspaceStorage" / "abc"
    space.mkdir(parents=True)
    (space / "workspace.json").write_text(json.dumps({"folder": "file:///work/other%20dir"}))
    ws = sqlite3.connect(space / "state.vscdb")
    ws.execute("CREATE TABLE ItemTable (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")
    ws.execute("INSERT INTO ItemTable VALUES ('composer.composerData', ?)",
               (json.dumps({"allComposers": [{"composerId": "c2"}]}),))
    ws.commit()
    ws.close()

    found = cursor.conversations([home])
    assert [c.id for c in found] == ["c1", "c2"]
    c1, c2 = found
    assert (c1.title, c1.cwd, c1.in_editor) == ("Port the parser", "/work/cur", True)
    assert c2.cwd == str(Path("/work/other dir")) and c2.title == ""

    session = cursor.parse(c1)
    assert session.agent == cursor.AGENT and session.model == "grok-4.6"
    assert [t.user_text for t in session.turns] == ["port the parser\n\n[image]", "now the tests"]
    first = session.turns[0]
    assert first.images == [("", "", "[image]")]
    assert first.blocks[0] == {"type": "thinking", "text": "Look first."}
    assert [(t.name, t.arguments, t.result, t.is_error) for t in first.tools()] == [
        ("read_file_v2", {"path": "a.go"}, "package a", False),
        ("edit_file_v2", None, "error", True),
        ("task_v2", None, "", False)]  # left loading by a chat no longer at work
    assert first.reply_text() == "Ported.\n\nThe explorer found it."
    assert cursor.parse(c2).title == "tidy imports"


def test_cursor_chat_folder_from_a_uri_without_fspath(tmp_path):
    home = tmp_path / "User"
    con = _editor_store(home)
    folder = tmp_path.resolve() / "my proj#1 é"
    # VS Code's serialized URI: its path starts with a slash and is not escaped.
    path = folder.as_posix() if folder.as_posix().startswith("/") else "/" + folder.as_posix()
    _composer(con, "c1", [{"type": 1, "text": "hi"}], time.time() - 3600, workspaceIdentifier={
        "uri": {"$mid": 1, "path": path, "scheme": "file"}})
    con.commit()
    con.close()
    assert [c.cwd for c in cursor.conversations([home])] == [str(folder)]


def test_cursor_editor_activity(tmp_path):
    home = tmp_path / "User"
    con = _editor_store(home)
    t0 = time.time() - 30
    bubbles = [{"type": 1, "text": "port it"}]
    _composer(con, "c1", bubbles, t0, status="generating")
    con.commit()
    [conversation] = cursor.conversations([home])
    since = cursor.parse_timestamp(_iso(t0))
    assert cursor.activity(conversation) == cursor.Activity("thinking", None, since)
    bubbles.append({"type": 2, "toolFormerData": {"toolCallId": "t1", "name": "run_terminal_command_v2",
                                                  "status": "loading"}})
    _composer(con, "c1", bubbles, t0, status="generating")
    con.commit()
    assert cursor.activity(conversation) == cursor.Activity("tool", "run_terminal_command_v2", since)
    assert cursor.activity(f"{conversation.path}#c1").tool == "run_terminal_command_v2"
    _composer(con, "c1", bubbles + [{"type": 2, "text": "Done."}], t0, status="completed")
    con.commit()
    con.close()
    assert cursor.activity(conversation) is None


# -- cursor-agent -------------------------------------------------------------------


def _pb_bytes(field: int, value: bytes) -> bytes:
    return _varint(field << 3 | 2) + _varint(len(value)) + value


def _pb_varint(field: int, value: int) -> bytes:
    return _varint(field << 3) + _varint(value)


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        byte, n = n & 0x7F, n >> 7
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _cli_chat(home: Path, cid: str, messages: list, *, archived=(), meta=None, meta_json=None) -> Path:
    folder = home / "chats" / hashlib.md5(b"/work/cur").hexdigest() / cid
    folder.mkdir(parents=True)
    con = sqlite3.connect(folder / cursor.STORE)
    con.execute("CREATE TABLE blobs (id TEXT PRIMARY KEY, data BLOB)")
    con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")

    def put(data: bytes) -> bytes:
        digest = hashlib.sha256(data).digest()
        con.execute("INSERT OR REPLACE INTO blobs VALUES (?, ?)", (digest.hex(), data))
        return digest

    root = b""
    if archived:
        archive = b"".join(_pb_bytes(1, put(json.dumps(m).encode())) for m in archived)
        root += _pb_bytes(13, put(archive + _pb_bytes(2, b"what came before")))
    root += b"".join(_pb_bytes(1, put(json.dumps(m).encode())) for m in messages)
    root += _pb_varint(17, 2) + _pb_varint(26, 1790500000000)
    value = {"agentId": cid, "name": "New Agent", "createdAt": 1790500000000,
             "latestRootBlobId": put(root).hex(), **(meta or {})}
    con.execute("INSERT INTO meta VALUES ('0', ?)", (json.dumps(value).encode().hex(),))
    con.commit()
    con.close()
    if meta_json is not None:
        (folder / "meta.json").write_text(json.dumps(meta_json))
    return folder / cursor.STORE


def test_cursor_agent_chat_and_subagent(tmp_path):
    home = tmp_path / ".cursor"
    _cli_chat(home, "main", archived=[
        {"role": "system", "content": "You are a coding agent."},
        {"role": "user", "content": [{"type": "text", "text": "<user_info>OS</user_info>\n<user_query>Start the port</user_query>"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "Looking."},
                                          {"type": "tool-call", "toolCallId": "c1", "toolName": "Read", "args": {"path": "a.go"}}]},
        {"role": "tool", "content": [{"type": "tool-result", "toolCallId": "c1", "toolName": "Read", "result": "package a"}]},
    ], messages=[
        {"role": "user", "content": [{"type": "text", "text": "<system_reminder>be brief</system_reminder>"}]},
        {"role": "user", "content": [{"type": "text", "text": "<user_query>Now the tests</user_query>"},
                                     {"type": "image", "image": "iVBORw0KGgo=", "mimeType": "image/png"}]},
        {"role": "assistant", "content": [{"type": "reasoning", "text": "hm"},
                                          {"type": "tool-call", "toolCallId": "c2", "toolName": "Shell", "input": {"command": "go test"}}]},
        {"role": "tool", "content": [{"type": "tool-result", "toolCallId": "c2", "toolName": "Shell",
                                      "output": {"type": "text", "value": "ok"}}]},
        {"role": "assistant", "content": "Done."},
    ], meta={"lastUsedModel": "claude-4.6-sonnet"},
        meta_json={"title": "Port the parser", "createdAtMs": 1790500000000, "updatedAtMs": 1790503600000, "cwd": "/work/cur"})
    _cli_chat(home, "sub", [{"role": "user", "content": "<user_query>Find the lexer</user_query>"}],
              meta={"subagentInfo": {"parentAgentId": "main", "rootParentAgentId": "main"}})
    _cli_chat(home, "sub2", [{"role": "user", "content": "explore"}], meta_json={"isSubagent": True})

    [conversation] = cursor.conversations([home])
    assert (conversation.id, conversation.title, conversation.cwd, conversation.in_editor) == (
        "main", "Port the parser", "/work/cur", False)
    session = cursor.parse(conversation)
    assert session.model == "claude-4.6-sonnet"
    assert [t.user_text for t in session.turns] == ["Start the port", "Now the tests\n\n[image]"]
    assert session.turns[0].timestamp == 1790500000.0 and session.turns[-1].ended_at == 1790503600.0
    assert [(t.name, t.arguments, t.result) for t in session.turns[0].tools()] == [("Read", {"path": "a.go"}, "package a")]
    last = session.turns[1]
    assert last.images == [("iVBORw0KGgo=", "image/png", "[image]")]
    assert last.blocks[0] == {"type": "thinking", "text": "hm"}
    assert [(t.name, t.result) for t in last.tools()] == [("Shell", "ok")]
    assert last.reply_text() == "Done."
    # read without a byte written beside the store
    assert sorted(p.name for p in conversation.path.parent.iterdir()) == ["meta.json", "store.db"]


def test_cursor_agent_activity(tmp_path):
    home = tmp_path / ".cursor"
    user = {"role": "user", "content": "<user_query>go</user_query>"}
    call = {"role": "assistant", "content": [{"type": "tool-call", "toolCallId": "c1", "toolName": "Shell", "input": {}}]}
    result = {"role": "tool", "content": [{"type": "tool-result", "toolCallId": "c1", "result": "ok"}]}
    cases = {"a": ([user], cursor.Activity("thinking")),
             "b": ([user, call], cursor.Activity("tool", "Shell")),
             "c": ([user, call, result], cursor.Activity("thinking")),
             "d": ([user, call, result, {"role": "assistant", "content": "Done."}], None)}
    for cid, (messages, want) in cases.items():
        store = _cli_chat(home / cid, cid, messages)
        assert cursor.activity(store) == want
        assert cursor.activity(store) == want


@pytest.fixture
def store(tmp_path):
    from openprogram.state.store import SessionStore
    s = SessionStore(tmp_path / "sessions")
    yield s
    s.close()


def test_a_hermes_turn_is_written_running_then_done_here(tmp_path, store, monkeypatch):
    from openprogram.state.store.session.external_import import service
    from openprogram.state.store.session.external_import.live import Follower
    monkeypatch.setattr(service, "_default_agent_id", lambda: "main")
    home = tmp_path / ".hermes"
    con = _hermes_store(home)
    now = time.time()
    _session(con, "s1", now - 5, title="Check the build")
    _row(con, "s1", now - 4, "user", "is the build green?")
    _row(con, "s1", now - 3, "assistant", "", calls=[_call("c1", "terminal", {"command": "make"})])
    con.commit()
    follower = Follower(claude_homes=[tmp_path / "claude"], claude_app=tmp_path / "Claude", dsh_home=tmp_path / "dsh",
                        codex_home=tmp_path / "codex", antigravity_homes=[], cursor_homes=[], hermes_homes=[home],
                        store=store, ledger_root=tmp_path / "ledger")
    _changed, activity = follower.wake(everything=True)
    [(session_id, doing)] = activity.items()
    assert (doing["state"], doing["tool"], doing["app"]) == ("tool", "terminal", "Hermes")
    assert (store.get_session(session_id)["source"], store.get_session(session_id)["title"]) == ("hermes", "Check the build")
    _row(con, "s1", now - 2, "tool", "ok", call_id="c1", name="terminal")
    _row(con, "s1", now - 1, "assistant", "Green.")
    con.execute("UPDATE sessions SET ended_at = ? WHERE id = 's1'", (now,))
    con.commit()
    _changed, activity = follower.wake()
    assert activity == {}
    head = store.get_session(session_id)["head_id"]
    reply = [m for m in store.get_branch(session_id, head) if m["role"] == "assistant"][-1]
    assert reply["content"] == "Green."


def test_cursor_agent_chats_name_their_calls_as_openprogram_does() -> None:
    from openprogram.state.store.session.external_import.model import CURSOR
    from openprogram.state.store.session.external_import.tool_names import named_call
    assert named_call(CURSOR, "Shell", {"command": "go test"})[:2] == ("bash", {"command": "go test"})
    assert named_call(CURSOR, "Read", {"path": "a.go"})[0] == "read"
    name, args, _ = named_call(CURSOR, "StrReplace", {"path": "a.go", "old_string": "x", "new_string": "y"})
    assert name == "edit" and args["file_path"] == "a.go"
