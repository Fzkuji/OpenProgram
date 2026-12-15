"""The Claude app's and DeepSeek Harness's conversations come into OpenProgram and follow the apps."""
from __future__ import annotations

import json
import os
import time

import pytest
import zstandard

from openprogram.state.store import SessionStore
from openprogram.state.store.session.external_import import app_sync, deepseek_harness


def _cc(uuid, parent, kind, content, ts):
    record = {"type": kind, "uuid": uuid, "parentUuid": parent, "sessionId": "cli-1", "cwd": "/work/repo",
              "timestamp": f"2026-10-01T10:00:{ts:02d}Z", "entrypoint": "claude-desktop",
              "message": {"role": kind, "content": content}}
    if kind == "assistant":
        record["message"]["model"] = "claude-test"
    return record


def _claude_turns(count):
    records, parent = [], None
    for index in range(count):
        user, reply = f"u{index}", f"a{index}"
        records += [_cc(user, parent, "user", f"question {index}", index * 2),
                    _cc(reply, user, "assistant", [{"type": "text", "text": f"answer {index}"}], index * 2 + 1)]
        parent = reply
    return records


class Apps:
    def __init__(self, root):
        self.root = root
        self.claude_app = root / "Claude"
        self.claude_home = root / "claude"
        self.dsh = root / "dsh"

    def claude(self, cli_id, turns, *, title="Fix the parser", archived=False, activity=1000):
        transcript = self.claude_home / "projects" / "-work-repo" / f"{cli_id}.jsonl"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        transcript.write_text("".join(json.dumps(r) + "\n" for r in _claude_turns(turns)), encoding="utf-8")
        meta = self.claude_app / "claude-code-sessions" / "acct" / "org" / f"local_{cli_id}.json"
        meta.parent.mkdir(parents=True, exist_ok=True)
        meta.write_text(json.dumps({"cliSessionId": cli_id, "cwd": "/work/repo", "title": title,
                                    "model": "claude-test", "isArchived": archived,
                                    "lastActivityAt": activity * 1000}), encoding="utf-8")

    def deepseek(self, session_id, events, *, archived=False):
        log = self.dsh / "sessions" / "--work-ds--" / session_id / deepseek_harness.LOG_NAME
        log.parent.mkdir(parents=True, exist_ok=True)
        lines = [{"type": "session", "version": 4, "id": session_id, "createdAt": 1, "cwd": "/work/ds"}]
        lines += [{"seq": i, "time": 1_793_954_000_000 + i * 1000, **e} for i, e in enumerate(events)]
        log.write_bytes(zstandard.ZstdCompressor().compress("".join(json.dumps(l) + "\n" for l in lines).encode()))
        workspace = {"global": {"archivedSessionIds": [session_id] if archived else []},
                     "tables": {"workspaces": {"w": {"path": "/work/ds", "sessionIds": [session_id]}}}}
        (self.dsh / "storages").mkdir(parents=True, exist_ok=True)
        (self.dsh / "storages" / "workspace.json").write_text(json.dumps(workspace), encoding="utf-8")

    def items(self):
        return app_sync.items(claude_app=self.claude_app, claude_homes=[self.claude_home], dsh_home=self.dsh,
                              antigravity_homes=[], cursor_homes=[], hermes_homes=[])


@pytest.fixture
def apps(tmp_path):
    return Apps(tmp_path)


@pytest.fixture
def store(tmp_path):
    s = SessionStore(tmp_path / "sessions")
    yield s
    s.close()


def _sync(apps, store, tmp_path):
    return app_sync.sync(store=store, ledger_root=tmp_path / "ledger", agent_id="main", found=apps.items())


def _texts(store, session_id):
    head = store.get_session(session_id)["head_id"]
    return [m["content"] for m in store.get_branch(session_id, head) if m["role"] in ("user", "assistant")]


DEEPSEEK_TURN = [
    {"type": "model/selection", "data": {"provider": "deepseek-official", "model": "deepseek-flash"}},
    {"type": "turn/start", "data": {"turn": 0}},
    {"type": "user/message", "data": {"role": "user", "source": {"kind": "plugin", "plugin": "agents-md"},
                                      "content": [{"type": "text", "text": "AGENTS.md says hi"}]}},
    {"type": "user/message", "data": {"role": "user", "source": {"kind": "user"},
                                      "content": [{"type": "text", "text": "List the files"}]}},
    {"type": "assistant/message", "data": {"turn": 0, "step": 0, "message": {
        "role": "assistant", "source": {"kind": "model", "provider": "deepseek-official", "model": "deepseek-flash"},
        "content": [{"type": "reasoning", "text": "use ls"},
                    {"type": "tool-call", "id": "c1", "name": "bash", "arguments": "{\"command\": \"ls\"}"}]}}},
    {"type": "tool/result", "data": {"turn": 0, "step": 0, "message": {
        "role": "user", "source": {"kind": "tool", "callId": "c1"},
        "content": [{"type": "tool-result", "toolCallId": "c1", "content": [{"type": "text", "text": "a.py"}]}]}}},
    {"type": "assistant/message", "data": {"turn": 0, "step": 1, "message": {
        "role": "assistant", "source": {"kind": "model", "provider": "deepseek-official", "model": "deepseek-flash"},
        "content": [{"type": "text", "text": "There is a.py."}]}}},
    {"type": "session/title", "data": {"title": "Files", "messageSeqs": [3], "source": "llm"}},
]


def test_a_deepseek_harness_log_reads_as_turns(apps) -> None:
    apps.deepseek("session-1", DEEPSEEK_TURN)
    [conversation] = deepseek_harness.conversations(apps.dsh)
    session = deepseek_harness.parse(conversation)
    assert (session.title, session.cwd, session.model) == ("Files", "/work/ds", "deepseek-flash")
    [turn] = session.turns
    assert turn.user_text == "List the files"
    tool = turn.tools()[0]
    assert (tool.name, tool.arguments, tool.result) == ("bash", {"command": "ls"}, "a.py")
    assert turn.reply_text() == "There is a.py." and turn.blocks[0] == {"type": "thinking", "text": "use ls"}


def test_conversations_started_in_a_terminal_come_in(apps) -> None:
    """``claude`` in a terminal writes ``entrypoint: cli``; the Agent SDK's and ``claude -p``'s stay out."""
    apps.claude("app-1", 1)
    for cli_id, entrypoint in (("term-1", "cli"), ("sdk-1", "sdk-cli")):
        records = _claude_turns(1)
        for record in records:
            record["entrypoint"] = entrypoint
            record["sessionId"] = cli_id
        path = apps.claude_home / "projects" / "-work-repo" / f"{cli_id}.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    assert sorted(item.id for item in apps.items()) == ["app-1", "term-1"]


def test_archived_conversations_stay_out(apps) -> None:
    apps.claude("old", 1, archived=True)
    apps.deepseek("session-1", DEEPSEEK_TURN, archived=True)
    assert apps.items() == []


def test_app_conversations_arrive_and_follow_the_app(apps, store, tmp_path) -> None:
    apps.claude("cli-1", 1)
    apps.deepseek("session-1", DEEPSEEK_TURN)
    results = {r["agent"]: r for r in _sync(apps, store, tmp_path)}
    assert {r["status"] for r in results.values()} == {"created"}
    claude = results["claude-code"]["session_id"]
    row = store.get_session(claude)
    assert (row["source"], row["title"], row["model_override"]) == ("claude-code", "Fix the parser", "claude-test")
    # A turn sent here runs in the person's Claude Code, in the same session.
    [record] = row["harness_threads"]["claude-code-harness"].values()
    assert record["thread_id"] == "cli-1" and record["seen"] == row["head_id"]
    assert _texts(store, claude) == ["question 0", "answer 0"]
    assert store.get_session(results["deepseek-harness"]["session_id"])["source"] == "deepseek-harness"
    assert _sync(apps, store, tmp_path) == []  # nothing new: not read again

    # The person went on here, then in the app: the app's turn follows.
    head = row["head_id"]
    store.append_message(claude, {"id": "mine", "role": "user", "content": "said here",
                                  "parent_id": head, "caller": "ROOT",
                                  "predecessor": head, "created_at": 2000})
    store.set_head(claude, "mine")
    apps.claude("cli-1", 2, activity=3000)
    [result] = _sync(apps, store, tmp_path)
    assert (result["status"], result["turns_added"]) == ("appended", 1)
    assert _texts(store, claude) == ["question 0", "answer 0", "said here", "question 1", "answer 1"]


def _reply(message_id, text, turn):
    return {"type": "assistant/message", "data": {"turn": turn, "step": 0, "message": {
        "id": message_id, "role": "assistant", "source": {"kind": "model", "model": "deepseek-flash"},
        "content": [{"type": "text", "text": text}]}}}


def _ask(text):
    return {"type": "user/message", "data": {"role": "user", "source": {"kind": "user"},
                                             "content": [{"type": "text", "text": text}]}}


def test_a_deepseek_conversation_goes_on_in_its_session(apps, store, tmp_path) -> None:
    """It runs on the DeepSeek Harness engine; the turns that engine ran are not written twice."""
    first = [DEEPSEEK_TURN[0], _ask("one"), _reply("r1", "first", 0)]
    apps.deepseek("session-1", first)
    [result] = _sync(apps, store, tmp_path)
    session_id = result["session_id"]
    row = store.get_session(session_id)
    config = row.get("branch_config") or {}
    settings = next(iter(config.values()), config) if config and "harness" not in config else config
    assert (row.get("harness") or settings.get("harness")) == "deepseek-harness"
    assert (row.get("model_override") or settings.get("model_override")) == "deepseek-official:deepseek-flash"
    [record] = row["harness_threads"]["deepseek-harness"].values()
    assert record["thread_id"] == "session-1" and record["seen"] == row["head_id"]

    # A turn ran here in the session (its reply r2), then one in the app (r3).
    head = row["head_id"]
    store.append_message(session_id, {"id": "mine", "role": "user", "content": "two", "parent_id": head,
                                      "caller": "ROOT", "predecessor": head, "created_at": 2000})
    store.append_message(session_id, {"id": "mine_reply", "role": "assistant", "content": "second",
                                      "parent_id": "mine", "caller": "ROOT", "predecessor": "mine",
                                      "created_at": 2001})
    store.set_head(session_id, "mine_reply")
    from openprogram.runtime.harnesses import handoff
    handoff.write_record(store, session_id, "deepseek-harness", "b", {
        "thread_id": "session-1", "seen": "mine_reply", "at": time.time() + 1, "own_turns": ["r2"]})
    apps.deepseek("session-1", first + [_ask("two"), _reply("r2", "second", 1), _ask("three"), _reply("r3", "third", 2)])
    for log in apps.dsh.glob("sessions/*/session-1/*"):
        os.utime(log, (time.time() + 60, time.time() + 60))
    [result] = _sync(apps, store, tmp_path)
    assert result["turns_added"] == 1
    assert _texts(store, session_id) == ["one", "first", "two", "second", "three", "third"]
    records = store.get_session(session_id)["harness_threads"]["deepseek-harness"]
    assert records["b"]["seen"] == store.get_session(session_id)["head_id"] and records["b"]["synced_at"]


def _own_conversation(store, *, seen="mine_reply"):
    """A conversation here whose DeepSeek Harness engine started the app's session-1 (reply r1)."""
    store.create_session("mine", "main", title="Mine")
    store.append_message("mine", {"id": "q", "role": "user", "content": "one", "parent_id": None,
                                  "caller": "ROOT", "predecessor": "ROOT", "created_at": 1000})
    store.append_message("mine", {"id": "mine_reply", "role": "assistant", "content": "first",
                                  "parent_id": "q", "caller": "ROOT", "predecessor": "q", "created_at": 1001})
    store.set_head("mine", "mine_reply")
    from openprogram.runtime.harnesses import handoff
    handoff.write_record(store, "mine", "deepseek-harness", "b", {
        "thread_id": "session-1", "seen": seen, "at": time.time(), "own_turns": ["r1"]})


def test_a_session_an_engine_started_gets_the_apps_later_turns(apps, store, tmp_path) -> None:
    """Not a new conversation: the turn made in the app follows the engine's own."""
    _own_conversation(store)
    apps.deepseek("session-1", [DEEPSEEK_TURN[0], _ask("one"), _reply("r1", "first", 0),
                                _ask("two"), _reply("r2", "second", 1)])
    [result] = _sync(apps, store, tmp_path)
    assert result["session_id"] == "mine" and result["turns_added"] == 1
    assert _texts(store, "mine") == ["one", "first", "two", "second"]
    assert [s["id"] for s in store.list_sessions(limit=10)] == ["mine"]


def test_app_turns_follow_their_thread_when_another_branch_is_shown(apps, store, tmp_path) -> None:
    _own_conversation(store)
    store.append_message("mine", {"id": "other", "role": "user", "content": "elsewhere", "parent_id": "q",
                                  "caller": "ROOT", "predecessor": "q", "created_at": 1002})
    store.set_head("mine", "other")
    apps.deepseek("session-1", [DEEPSEEK_TURN[0], _ask("one"), _reply("r1", "first", 0),
                                _ask("two"), _reply("r2", "second", 1)])
    _sync(apps, store, tmp_path)
    assert store.get_session("mine")["head_id"] == "other"
    [record] = store.get_session("mine")["harness_threads"]["deepseek-harness"].values()
    assert [m["content"] for m in store.get_branch("mine", record["seen"])][-2:] == ["two", "second"]


def test_a_conversation_synced_before_its_engine_is_put_on_it(apps, store, tmp_path) -> None:
    apps.claude("cli-1", 1)
    [result] = _sync(apps, store, tmp_path)
    session_id = result["session_id"]
    store.update_session(session_id, harness_threads={})
    store.update_branch_config(session_id, None, {"harness": None, "provider_override": None})
    assert _sync(apps, store, tmp_path) == []  # nothing new in the app
    row = store.get_session(session_id)
    [record] = row["harness_threads"]["claude-code-harness"].values()
    assert record["thread_id"] == "cli-1" and record["seen"] == row["head_id"]


def test_turns_an_earlier_reading_counted_do_not_stop_the_sync(apps, store, tmp_path) -> None:
    """An earlier reading counted a turn this one does not (Claude Code's interruption note):
    the app's new turns still come, numbered past what was written."""
    from openprogram.state.store.session.external_import.ledger import locked
    from openprogram.state.store.session.external_import.writer import node_prefix, user_id
    apps.claude("cli-1", 2)
    [created] = _sync(apps, store, tmp_path)
    session_id = created["session_id"]
    # As an earlier reading wrote it: a Stop's note as a third turn, last in the ledger.
    note = user_id(node_prefix("claude-code", "cli-1"), 2)
    head = store.get_session(session_id)["head_id"]
    store.append_message(session_id, {"id": note, "role": "user", "content": "[Request interrupted by user]",
                                      "parent_id": head, "caller": "ROOT", "predecessor": head,
                                      "created_at": 1500, "import_fingerprint": "note"})
    store.set_head(session_id, note)
    with locked(tmp_path / "ledger") as ledger:
        entry = ledger.get("claude-code", "cli-1")
        ledger.put("claude-code", "cli-1", {**entry, "turns": 3, "last_fingerprint": "note",
                                            "last_node_id": note + "_reply", "last_digest": "note"})
    apps.claude("cli-1", 3, activity=3000)
    [result] = _sync(apps, store, tmp_path)
    assert (result["status"], result["turns_added"]) == ("appended", 1)
    texts = _texts(store, session_id)
    assert texts[-2:] == ["question 2", "answer 2"] and texts.count("question 1") == 1
    assert store.message_exists(session_id, user_id(node_prefix("claude-code", "cli-1"), 3))
    assert _sync(apps, store, tmp_path) == []


def test_a_rewind_in_the_app_leaves_the_conversation_as_it_is(apps, store, tmp_path) -> None:
    apps.claude("cli-1", 3)
    [created] = _sync(apps, store, tmp_path)
    before = _texts(store, created["session_id"])
    apps.claude("cli-1", 2, activity=3000)  # the app went back a turn
    _sync(apps, store, tmp_path)
    assert _texts(store, created["session_id"]) == before


def test_a_turn_still_running_after_a_note_is_completed(apps, store, tmp_path) -> None:
    """An earlier reading wrote A, a Stop's note, then B while B was still running: B's answer still comes."""
    from openprogram.state.store.session.external_import import claude_code
    from openprogram.state.store.session.external_import.codex_sync import _write_records
    from openprogram.state.store.session.external_import.ledger import locked
    from openprogram.state.store.session.external_import.writer import node_prefix, reply_id, user_id, write_turns
    apps.claude("cli-1", 1)
    [created] = _sync(apps, store, tmp_path)
    session_id = created["session_id"]
    prefix = node_prefix("claude-code", "cli-1")
    # As the earlier reading wrote it: the note as turn 1, then B unanswered as turn 2.
    head = store.get_session(session_id)["head_id"]
    note = user_id(prefix, 1)
    store.append_message(session_id, {"id": note, "role": "user", "content": "[Request interrupted by user]",
                                      "parent_id": head, "caller": "ROOT", "predecessor": head, "created_at": 1500,
                                      "import_fingerprint": "note"})
    apps.claude("cli-1", 2)
    session = claude_code.parse(apps.claude_home / "projects" / "-work-repo" / "cli-1.jsonl")
    session.turns[1].blocks = []
    last = write_turns(store, session_id, session, indices=[1], predecessor=note, offset=1)
    assert last == reply_id(prefix, 2)
    store.set_head(session_id, last)
    _write_records(store, session_id, "cli-1", head, last, provider="claude-code-harness")
    with locked(tmp_path / "ledger") as ledger:
        entry = ledger.get("claude-code", "cli-1")
        ledger.put("claude-code", "cli-1", {**entry, "turns": 3, "offset": 0, "last_node_id": last,
                                            "last_fingerprint": session.turns[1].fingerprint(),
                                            "last_digest": session.turns[1].digest()})
    apps.claude("cli-1", 3, activity=3000)
    [result] = _sync(apps, store, tmp_path)
    assert result["status"] == "appended"
    texts = _texts(store, session_id)
    assert texts.count("answer 1") == 1 and texts.count("question 1") == 1
    assert texts[-2:] == ["question 2", "answer 2"]


def test_a_message_written_as_stopped_stays_while_the_next_one_waits(apps, store, tmp_path) -> None:
    def touch(at):
        for log in apps.dsh.glob("sessions/*/session-1/*"):
            os.utime(log, (at, at))

    first = [DEEPSEEK_TURN[0], _ask("one"), _reply("r1", "first", 0), _ask("stopped")]
    apps.deepseek("session-1", first)
    touch(time.time() - 600)
    [result] = _sync(apps, store, tmp_path)
    assert _texts(store, result["session_id"])[:3] == ["one", "first", "stopped"]
    apps.deepseek("session-1", first + [_ask("waiting")])
    touch(time.time())
    [again] = _sync(apps, store, tmp_path)
    assert again["status"] == "unchanged" and again["waiting"]
    assert _texts(store, result["session_id"])[:3] == ["one", "first", "stopped"]


def _antigravity(home, cid, steps):
    from openprogram.state.store.session.external_import.antigravity import TRANSCRIPT
    path = home / "brain" / cid / TRANSCRIPT
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [{"step_index": i, "status": "DONE", "created_at": f"2026-11-30T05:06:{i:02d}Z", **s} for i, s in enumerate(steps)]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def _ag_turn(ask, answer):
    return [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": f"<USER_REQUEST>\n{ask}\n</USER_REQUEST>"},
            {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": answer}]


def test_an_antigravity_conversation_the_engine_started_gets_the_apps_later_turns(store, tmp_path) -> None:
    """Its own turn is not written twice; the one made in the app follows it."""
    home = tmp_path / "antigravity"
    store.create_session("mine", "main", title="Mine")
    store.append_message("mine", {"id": "q", "role": "user", "content": "one", "parent_id": None,
                                  "caller": "ROOT", "predecessor": "ROOT", "created_at": 1000})
    store.append_message("mine", {"id": "mine_reply", "role": "assistant", "content": "first",
                                  "parent_id": "q", "caller": "ROOT", "predecessor": "q", "created_at": 1001})
    store.set_head("mine", "mine_reply")
    from openprogram.runtime.harnesses import handoff
    handoff.write_record(store, "mine", "antigravity-harness", "b", {
        "thread_id": "c1", "seen": "mine_reply", "at": time.time(), "own_turns": ["step:0"]})
    _antigravity(home, "c1", _ag_turn("one", "first") + _ag_turn("two", "second"))
    found = app_sync.items(claude_app=tmp_path / "none", claude_homes=[tmp_path / "none"], dsh_home=tmp_path / "none",
                           antigravity_homes=[home], cursor_homes=[], hermes_homes=[])
    [result] = app_sync.sync(store=store, ledger_root=tmp_path / "ledger", agent_id="main", found=found)
    assert result["session_id"] == "mine" and result["turns_added"] == 1
    assert _texts(store, "mine") == ["one", "first", "two", "second"]
    assert [s["id"] for s in store.list_sessions(limit=10)] == ["mine"]


def _ag_sync(home, store, tmp_path, *, live=None):
    found = app_sync.items(claude_app=tmp_path / "none", claude_homes=[tmp_path / "none"], dsh_home=tmp_path / "none",
                           antigravity_homes=[home], cursor_homes=[], hermes_homes=[])
    return app_sync.sync(store=store, ledger_root=tmp_path / "ledger", agent_id="main", found=found, live=live)


def test_rewind_and_continue_branches_from_common_ancestor_and_syncs_new_turns(store, tmp_path) -> None:
    """Rewinding a turn in Antigravity and continuing branches past the shared ancestor cleanly."""
    from openprogram.state.store.session.external_import.ledger import Ledger
    from openprogram.state.store.session.external_import.writer import node_prefix, user_id

    home = tmp_path / "antigravity"
    steps = _ag_turn("q0", "a0") + _ag_turn("q1", "a1") + _ag_turn("q2 old", "a2 old")
    _antigravity(home, "c1", steps)
    [created] = _ag_sync(home, store, tmp_path, live={"c1": True})
    sid = created["session_id"]
    prefix = node_prefix("antigravity", "c1")
    old_turn2_id = user_id(prefix, 2)
    assert store.message_exists(sid, old_turn2_id)

    # Rewind turn 2 and continue with two brand-new turns at later step indices/timestamps.
    rewound = _ag_turn("q0", "a0") + _ag_turn("q1", "a1") + [
        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-11-30T05:07:00Z",
         "content": "<USER_REQUEST>\nq2 new\n</USER_REQUEST>"},
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-11-30T05:07:01Z",
         "content": "a2 new"},
        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-11-30T05:07:10Z",
         "content": "<USER_REQUEST>\nq3 new\n</USER_REQUEST>"},
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-11-30T05:07:11Z",
         "content": "a3 new"},
    ]
    _antigravity(home, "c1", rewound)
    [appended] = _ag_sync(home, store, tmp_path)
    assert (appended["status"], appended["turns_added"]) == ("appended", 2)
    assert _texts(store, sid) == ["q0", "a0", "q1", "a1", "q2 new", "a2 new", "q3 new", "a3 new"]
    assert store.message_exists(sid, old_turn2_id)
    assert Ledger(tmp_path / "ledger").load().get("antigravity", "c1").get("open") is None

    # A subsequent turn after the rewind appends normally onto the new branch.
    continued = rewound + [
        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-11-30T05:08:00Z",
         "content": "<USER_REQUEST>\nq4\n</USER_REQUEST>"},
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-11-30T05:08:01Z",
         "content": "a4"},
    ]
    _antigravity(home, "c1", continued)
    [follow] = _ag_sync(home, store, tmp_path)
    assert (follow["status"], follow["turns_added"]) == ("appended", 1)
    assert _texts(store, sid) == ["q0", "a0", "q1", "a1", "q2 new", "a2 new", "q3 new", "a3 new", "q4", "a4"]


def test_repeated_rewind_never_collides_on_node_ids(store, tmp_path) -> None:
    home = tmp_path / "antigravity"
    _antigravity(home, "c1", _ag_turn("q0", "a0") + _ag_turn("q1", "a1") + _ag_turn("q2a", "a2a"))
    [created] = _ag_sync(home, store, tmp_path)
    sid = created["session_id"]

    _antigravity(home, "c1", _ag_turn("q0", "a0") + _ag_turn("q1", "a1") + [
        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-11-30T05:07:00Z",
         "content": "<USER_REQUEST>\nq2b\n</USER_REQUEST>"},
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-11-30T05:07:01Z", "content": "a2b"},
    ])
    [first_rewind] = _ag_sync(home, store, tmp_path)
    assert (first_rewind["status"], first_rewind["turns_added"]) == ("appended", 1)

    _antigravity(home, "c1", _ag_turn("q0", "a0") + _ag_turn("q1", "a1") + [
        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-11-30T05:08:00Z",
         "content": "<USER_REQUEST>\nq2c\n</USER_REQUEST>"},
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-11-30T05:08:01Z", "content": "a2c"},
        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-11-30T05:08:10Z",
         "content": "<USER_REQUEST>\nq3c\n</USER_REQUEST>"},
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-11-30T05:08:11Z", "content": "a3c"},
    ])
    [second_rewind] = _ag_sync(home, store, tmp_path)
    assert (second_rewind["status"], second_rewind["turns_added"]) == ("appended", 2)
    assert _texts(store, sid) == ["q0", "a0", "q1", "a1", "q2c", "a2c", "q3c", "a3c"]


def test_rewind_from_turn_zero_branches_from_root(store, tmp_path) -> None:
    home = tmp_path / "antigravity"
    _antigravity(home, "c1", _ag_turn("first0", "ans0") + _ag_turn("first1", "ans1"))
    [created] = _ag_sync(home, store, tmp_path)
    sid = created["session_id"]

    _antigravity(home, "c1", [
        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-11-30T05:09:00Z",
         "content": "<USER_REQUEST>\nreplacement0\n</USER_REQUEST>"},
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-11-30T05:09:01Z",
         "content": "replacement ans0"},
    ])
    [appended] = _ag_sync(home, store, tmp_path)
    assert (appended["status"], appended["turns_added"]) == ("appended", 1)
    assert _texts(store, sid) == ["replacement0", "replacement ans0"]


def test_pure_truncation_keeps_branch_and_clears_stale_open(apps, store, tmp_path) -> None:
    from openprogram.state.store.session.external_import.ledger import Ledger

    apps.claude("cli-1", 3)
    [created] = app_sync.sync(store=store, ledger_root=tmp_path / "ledger", agent_id="main",
                              found=apps.items(), live={"cli-1": True})
    assert Ledger(tmp_path / "ledger").load().get("claude-code", "cli-1").get("open") is True
    before = _texts(store, created["session_id"])

    apps.claude("cli-1", 2, activity=3000)
    app_sync.sync(store=store, ledger_root=tmp_path / "ledger", agent_id="main", found=apps.items())
    assert _texts(store, created["session_id"]) == before
    assert Ledger(tmp_path / "ledger").load().get("claude-code", "cli-1").get("open") is None


def test_missing_cwd_defers_project_placement_until_available(monkeypatch, store, tmp_path) -> None:
    from openprogram.state.store.session.external_import import codex_sync

    seen_cwds = []
    monkeypatch.setattr(codex_sync, "_folder_project", lambda cwd: seen_cwds.append(cwd) or None)
    home = tmp_path / "antigravity"
    _antigravity(home, "c1", _ag_turn("q0", "a0"))
    found = app_sync.items(claude_app=tmp_path / "none", claude_homes=[tmp_path / "none"], dsh_home=tmp_path / "none",
                           antigravity_homes=[home], cursor_homes=[], hermes_homes=[])
    assert len(found) == 1
    found[0].cwd = None
    [created] = app_sync.sync(store=store, ledger_root=tmp_path / "ledger", agent_id="main", found=found)
    sid = created["session_id"]
    assert seen_cwds == []
    assert store.get_session(sid)["imported_from"].get("placed") is False

    # Later, cwd is populated by the app: _place_once runs and records placed=True.
    found[0].cwd = str(tmp_path / "repo")
    app_sync.sync(store=store, ledger_root=tmp_path / "ledger", agent_id="main", found=found)
    assert seen_cwds == [str(tmp_path / "repo")]
    row = store.get_session(sid)
    assert row["imported_from"].get("placed") is True
    assert row["imported_from"].get("cwd") == str(tmp_path / "repo")


def test_place_once_relocates_legacy_placed_without_cwd_and_respects_retry_cap(monkeypatch, store, tmp_path) -> None:
    from openprogram.state.store.project import project_store as _projects
    from openprogram.state.store.session.external_import import codex_sync

    target = tmp_path / "target-project"
    target.mkdir()
    proj = _projects.resolve_project(target)
    monkeypatch.setattr(codex_sync, "_folder_project", lambda cwd: proj.id if cwd == str(target) else None)

    home = tmp_path / "antigravity"
    _antigravity(home, "c1", _ag_turn("q0", "a0"))
    found = app_sync.items(claude_app=tmp_path / "none", claude_homes=[tmp_path / "none"], dsh_home=tmp_path / "none",
                           antigravity_homes=[home], cursor_homes=[], hermes_homes=[])
    found[0].cwd = None
    [created] = app_sync.sync(store=store, ledger_root=tmp_path / "ledger", agent_id="main", found=found)
    sid = created["session_id"]

    # Simulate an older worker that stamped placed=True with cwd=None before c296f73e4.
    row = store.get_session(sid)
    store.update_session(sid, imported_from={**row["imported_from"], "placed": True, "cwd": None})
    found[0].cwd = str(target)
    app_sync.sync(store=store, ledger_root=tmp_path / "ledger", agent_id="main", found=found)
    updated = store.get_session(sid)
    assert updated["project_id"] == proj.id
    assert updated["imported_from"].get("cwd") == str(target)

    # A session that already exhausted _PLACE_TRIES stays put even without cwd.
    store.create_session("capped", "main", imported_from={"placed": True, "cwd": None, "place_tries": codex_sync._PLACE_TRIES})
    codex_sync._place_once(store, "capped", store.get_session("capped"), str(target))
    assert (store.get_session("capped").get("project_id") or "default") == "default"


def test_append_repairs_clobbered_interrupted_tip_and_flags_refreshed(store, tmp_path) -> None:
    import os
    from openprogram.state.store.session.external_import.antigravity import TRANSCRIPT

    home = tmp_path / "antigravity"
    _antigravity(home, "c1", [
        {"source": "USER_EXPLICIT", "type": "USER_INPUT",
         "content": "<USER_REQUEST>\nq0\n</USER_REQUEST>"},
        {"source": "MODEL", "type": "PLANNER_RESPONSE",
         "tool_calls": [{"name": "run_command", "args": {"CommandLine": "ls"}}]},
    ])
    [created] = _ag_sync(home, store, tmp_path, live={"c1": True})
    sid = created["session_id"]
    head = store.get_session(sid)["head_id"]

    # Simulate a previous worker restart clobbering the imported node to interrupted,
    # then a newer file timestamp arriving while still open (same turns, digest, and open flag).
    store.update_node(sid, head, output="[interrupted] worker restarted mid-turn",
                      metadata={"status": "interrupted", "source": "import"})
    path = home / "brain" / "c1" / TRANSCRIPT
    now = time.time() + 10
    os.utime(path, (now, now))

    [repaired] = _ag_sync(home, store, tmp_path, live={"c1": True})
    assert repaired["status"] == "unchanged" and repaired.get("refreshed") is True
    [node] = store.get_messages_by_id(sid, [head])
    assert node["status"] == "running" and node["content"] == ""

    # Now finish the turn in Antigravity and confirm refreshed=True on completion too.
    _antigravity(home, "c1", _ag_turn("q0", "a0"))
    os.utime(path, (now + 10, now + 10))
    [finished] = _ag_sync(home, store, tmp_path)
    assert finished["status"] == "unchanged" and finished.get("refreshed") is True
    [done_node] = store.get_messages_by_id(sid, [head])
    assert done_node["status"] == "completed" and done_node["content"] == "a0"


def test_app_sync_incremental_redaction_skips_prior_turns_on_append(apps, store, tmp_path, monkeypatch) -> None:
    apps.claude("c-inc", 2, activity=1000)
    [created] = _sync(apps, store, tmp_path)
    sid = created["session_id"]

    seen_starts: list[int] = []
    real_remove_secrets = app_sync.remove_secrets

    def spy_remove_secrets(session, *, start: int = 0):
        seen_starts.append(start)
        return real_remove_secrets(session, start=start)

    monkeypatch.setattr(app_sync, "remove_secrets", spy_remove_secrets)

    # Append turn 2 with a credential in the new turn and ensure prior turns are not re-scanned.
    records = _claude_turns(2)
    parent = records[-1]["uuid"]
    records += [
        {
            "type": "user",
            "uuid": "u2",
            "parentUuid": parent,
            "sessionId": "cli-1",
            "cwd": "/work/repo",
            "timestamp": "2026-10-01T10:00:10Z",
            "entrypoint": "claude-desktop",
            "message": {"role": "user", "content": "pwd=supersecret999"},
        },
        {
            "type": "assistant",
            "uuid": "a2",
            "parentUuid": "u2",
            "sessionId": "cli-1",
            "cwd": "/work/repo",
            "timestamp": "2026-10-01T10:00:11Z",
            "entrypoint": "claude-desktop",
            "message": {
                "role": "assistant",
                "model": "claude-test",
                "content": [{"type": "text", "text": "sk-ant-12345678901234567890"}],
            },
        },
    ]
    transcript = apps.claude_home / "projects" / "-work-repo" / "c-inc.jsonl"
    transcript.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    meta = apps.claude_app / "claude-code-sessions" / "acct" / "org" / "local_c-inc.json"
    meta.write_text(json.dumps({"cliSessionId": "c-inc", "cwd": "/work/repo", "title": "Fix the parser",
                                "model": "claude-test", "isArchived": False,
                                "lastActivityAt": 2000 * 1000}), encoding="utf-8")

    [appended] = _sync(apps, store, tmp_path)
    assert appended["status"] == "appended" and appended["turns_added"] == 1
    assert seen_starts == [1]  # started at done - 1 instead of 0
    branch = store.get_branch(sid)
    assert "[secret removed]" in branch[-2]["content"]
    assert "[secret removed]" in branch[-1]["content"]
    assert "supersecret999" not in branch[-1]["content"]



def test_a_conversation_synced_with_the_apps_additions_is_shown_as_typed(apps, store, tmp_path, monkeypatch) -> None:
    """Messages synced while they kept what the Claude app adds around them lose it, their
    title too, and stay the turns they were: the app's next turn follows, with no branch."""
    from openprogram.state.store.session.external_import import claude_code, codex_sync
    from openprogram.state.store.session.external_import.sanitize import identity_text

    viewed = '<artifact-view-context artifact="a1">\n{"context":{}}\n</artifact-view-context>\n\ndo it'
    ended = "<side-sessions-event>None of the sessions is working now.</side-sessions-event>"
    path = apps.claude_home / "projects" / "-work-repo" / "term-1.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)

    def write(texts):
        records, parent = [], None
        for index, text in enumerate(texts):
            user, reply = f"u{index}", f"a{index}"
            records += [_cc(user, parent, "user", text, index * 2),
                        _cc(reply, user, "assistant", [{"type": "text", "text": f"answer {index}"}], index * 2 + 1)]
            parent = reply
        for record in records:
            record.update(entrypoint="cli", sessionId="term-1")
        path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")

    # As a sync read it before: the first cleaner alone, and no mark of this repair.
    write([viewed, ended])
    os.utime(path, (1000, 1000))
    with monkeypatch.context() as before:
        before.setattr(claude_code._user_message, "__defaults__", (identity_text,))
        before.setattr(claude_code, "shown_user_text", lambda text: "")
        marks = {k: v for k, v in codex_sync.REPAIRED.items() if k != "cleaned"}
        before.setattr(app_sync, "REPAIRED", marks)
        [created] = _sync(apps, store, tmp_path)
    session_id = created["session_id"]
    assert _texts(store, session_id) == [viewed, "answer 0", ended, "answer 1"]
    assert store.get_session(session_id)["title"].startswith("<artifact-view-context")

    write([viewed, ended, "and then"])
    os.utime(path, (3000, 3000))
    [result] = _sync(apps, store, tmp_path)
    assert (result["status"], result["turns_added"]) == ("appended", 1)
    assert _texts(store, session_id) == ["do it", "answer 0", "[Background sessions finished]", "answer 1",
                                         "and then", "answer 2"]
    row = store.get_session(session_id)
    assert row["title"] == "do it" and row["imported_from"]["cleaned"] is True
    assert sum(1 for m in store.get_messages(session_id) if m["role"] == "user" and m.get("content")) == 3


def test_a_conversation_deleted_here_is_not_synced_in_again(apps, store, tmp_path) -> None:
    """Its app still has it: deleted here by the person, it stays deleted, new turns and all."""
    apps.claude("cli-1", 1)
    [created] = _sync(apps, store, tmp_path)
    assert created["status"] == "created"
    store.delete_session(created["session_id"])

    apps.claude("cli-1", 2, activity=2000)
    assert _sync(apps, store, tmp_path) == []
    assert _sync(apps, store, tmp_path) == []
    assert store.list_sessions() == []
