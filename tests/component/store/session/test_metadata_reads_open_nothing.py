"""What needs only a conversation's fields does not read its messages."""
from __future__ import annotations

import json
import os
import threading
import time
from collections import OrderedDict
from pathlib import Path

import pytest

from openprogram.state.store import SessionNodeWriter, SessionStore
from openprogram.state.store.session.files import session_log
from openprogram.state.store.session.files.session_log import SessionLog
from openprogram.state.store.session.nodes import Call
from openprogram.state.store.snapshot.checkpoint import CheckpointStore, manifest


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "sessions"


@pytest.fixture
def folded(monkeypatch) -> list[str]:
    """The conversations whose messages were read, in order."""
    read: list[str] = []
    list_history = SessionLog.list_history
    monkeypatch.setattr(SessionLog, "list_history", lambda log: read.append(log.path.name) or list_history(log))
    return read


def _turns(store: SessionStore, sid: str, count: int = 2, **fields) -> None:
    store.create_session(sid, "main", title=f"title of {sid}", **fields)
    before = None
    for i in range(count):
        for role, name in (("user", f"u{i}"), ("assistant", f"a{i}")):
            store.append_message(sid, {"id": name, "role": role, "content": f"text {i}", "predecessor": before})
            before = name


def _log_file(store: SessionStore, sid: str) -> Path:
    return store._session_dir(sid) / "main.jsonl"


# Conversations of every shape the stored fields can be in


def _branches(store, sid, _monkeypatch):
    _turns(store, sid)
    store.append_message(sid, {"id": "other", "role": "assistant", "content": "again", "predecessor": "u1"})
    store.set_branch_name(sid, "a1", "first")
    store.set_branch_name(sid, "other", "second")
    store.set_head(sid, "other")


def _rewound(store, sid, _monkeypatch):
    _turns(store, sid, 3)
    store.set_head(sid, "a0")
    _intent(store, sid, status="committed")


def _draft(store, sid, _monkeypatch):
    store.create_session(sid, "main")


def _head_on_a_call(store, sid, _monkeypatch):
    _turns(store, sid)
    store.append_message(sid, {"id": "call", "role": "tool", "function": "list", "content": "ok",
                               "caller": "a1", "predecessor": ""})
    store.update_session(sid, head_id="call")


def _written_by_another_process(store, sid, monkeypatch):
    _turns(store, sid)
    with monkeypatch.context() as other:
        # Without the worker lock a process writes a file of its own.
        other.setattr(session_log, "_main_writer_pid", None)
        writer = SessionStore(store.root_path)
        writer.append_message(sid, {"id": "foreign", "role": "user", "content": "from elsewhere", "predecessor": "a1"})
        writer.update_session(sid, title="renamed elsewhere", head_id="foreign")
        writer.close()
    assert list((store._session_dir(sid) / "agents").glob("*.jsonl"))


def _head_line_damaged(store, sid, _monkeypatch):
    _turns(store, sid)
    path = _log_file(store, sid)
    path.write_bytes(b"".join(
        line.replace(b'"output"', b'"outpuT"', 1) if b'"id":"a1"' in line and b"node.put" in line else line
        for line in path.read_bytes().splitlines(keepends=True)))


def _new_head_damaged_after_a_deletion(store, sid, _monkeypatch):
    _turns(store, sid)
    store.delete_nodes(sid, ["a1"])
    path = _log_file(store, sid)
    lines = path.read_bytes().splitlines(keepends=True)
    after = next(i for i, line in enumerate(lines) if b'"type":"node.delete"' in line)
    moved = [i for i in range(after, len(lines)) if b'"head_id"' in lines[i]]
    assert moved
    for i in moved:
        lines[i] = lines[i].replace(b'"head_id"', b'"head__id"')  # another size: fields are cached by it
    path.write_bytes(b"".join(lines))


def _head_deleted(store, sid, _monkeypatch):
    _turns(store, sid)
    store.update_session(sid, head_id="gone")


SHAPES = {"branches": _branches, "rewound": _rewound, "draft": _draft, "head on a call": _head_on_a_call,
          "another process": _written_by_another_process, "damaged head": _head_line_damaged,
          "damaged move of the head": _new_head_damaged_after_a_deletion,
          "missing head": _head_deleted}


@pytest.mark.parametrize("shape", SHAPES)
def test_a_conversation_reads_the_same_opened_or_not(root, monkeypatch, shape):
    writer = SessionStore(root)
    SHAPES[shape](writer, "s", monkeypatch)
    writer.close()

    opened = SessionStore(root)
    opened.get_messages("s")
    assert "s" in opened._sessions
    cold = SessionStore(root)
    row = cold.get_session("s")
    assert row == opened.get_session("s")
    assert cold.get_session("s") == row
    for read in ("branch_entries", "merged_heads", "list_archived_branches", "session_workdir"):
        assert getattr(SessionStore(root), read)("s") == getattr(opened, read)("s"), read
    for head in opened.branch_entries("s"):
        assert SessionStore(root).get_branch_meta("s", head) == opened.get_branch_meta("s", head)


@pytest.mark.parametrize("shape", ["branches", "rewound", "draft", "another process"])
def test_these_conversations_are_not_opened(root, monkeypatch, folded, shape):
    writer = SessionStore(root)
    SHAPES[shape](writer, "s", monkeypatch)
    writer.close()
    folded.clear()

    cold = SessionStore(root)
    assert cold.get_session("s")["id"] == "s"
    cold.branch_entries("s"), cold.get_branch_meta("s", "a1"), cold.merged_heads("s"), cold.session_workdir("s")
    assert cold.list_archived_branches("s") == []
    assert folded == [] and not cold._sessions


def test_a_head_another_process_moves_is_followed(root, monkeypatch):
    writer = SessionStore(root)
    _head_on_a_call(writer, "s", monkeypatch)
    cold = SessionStore(root)
    writer.set_head("s", "a0")
    assert cold.get_session("s")["head_id"] == "a0"
    writer.update_session("s", head_id="call")
    assert cold.get_session("s")["head_id"] == "a1"
    writer.set_head("s", "a1")
    assert cold.get_session("s")["head_id"] == "a1"


def test_a_head_far_from_the_end_of_the_log_is_looked_up_once(root, monkeypatch, folded):
    """A reply that streamed for hours: its own line has all its patches after it."""
    writer = SessionStore(root)
    _turns(writer, "s")
    log = SessionLog(writer._session_dir("s"))
    for i in range(400):
        log.patch_node("a1", {"output": f"{i} " + "x" * 1000}, quiet=True)
    monkeypatch.setattr(session_log, "LAST_PUT_READ_BYTES", 100_000)
    taken = []
    lines_backwards = session_log._lines_backwards
    monkeypatch.setattr(session_log, "_lines_backwards", lambda *args: (
        taken.append(len(line)) or line for line in lines_backwards(*args)))
    folded.clear()

    store = SessionStore(root)
    assert store.get_session("s")["head_id"] == "a1"
    assert sum(taken) < 110_000 and folded == ["s"]
    store.release_idle(0)
    taken.clear()
    assert store.get_session("s")["head_id"] == "a1"
    assert not taken and folded == ["s"] and not store._sessions


def test_a_conversation_in_memory_is_answered_from_memory(root, folded):
    writer = SessionStore(root)
    _turns(writer, "s")
    store = SessionStore(root)
    store.get_messages("s")
    folded.clear()
    # A streamed patch is in the held conversation before it is in the log.
    store._sessions["s"][1].meta["title"] = "held"
    assert store.get_session("s")["title"] == "held"
    assert folded == [] and "s" in store._sessions


@pytest.mark.timeout(600)    # Windows scans a file that is opened after a write, so the writing takes a minute.
def test_reading_every_row_opens_none(root, folded):
    """500 conversations: about 75 ms on the machine this was written on, and
    500 ms while each was opened. The limit leaves room for a slower one."""
    writer = SessionStore(root)
    for i in range(500):
        _turns(writer, f"s{i}")
    writer.close()
    folded.clear()

    spent = []
    for _ in range(3):
        store = SessionStore(root)
        started = time.thread_time()
        rows = [store.get_session(f"s{i}") for i in range(500)]
        spent.append(time.thread_time() - started)
        assert [row["head_id"] for row in rows] == ["a1"] * 500
        assert folded == [] and not store._sessions
    assert min(spent) < (1.0 if os.name == "nt" else 0.25)  # A stat takes about 50 us on Windows.


# An interrupted rewind


def _intent(store: SessionStore, sid: str, *, status: str, **fields) -> Path:
    path = CheckpointStore(store._session_dir(sid))._rewind_intent_path("key")
    path.parent.mkdir(parents=True, exist_ok=True)
    manifest.save(path, {
        "version": 1, "transaction_id": "rewind_test", "idempotency_key": "key", "turn_ids": [],
        "expected_head_id": "a1", "target_head_id": "a0", "target_msg_id": "u1", "status": status,
        "actions": [], "conflicts": [], "unavailable": [], "error": None, **fields})
    return path


@pytest.mark.parametrize("status", ["prepared", "applying"])
@pytest.mark.parametrize("seen_before", [False, True])
def test_an_unfinished_rewind_is_replayed_before_the_row_is_shown(root, tmp_path, status, seen_before):
    writer = SessionStore(root)
    _turns(writer, "s")
    edited = tmp_path / "work" / "file.py"
    edited.parent.mkdir()
    edited.write_text("before\n", encoding="utf-8")
    journal = CheckpointStore(writer._session_dir("s"))
    journal.backup_before_edit("a1", str(edited))
    edited.write_text("after\n", encoding="utf-8")
    journal.commit_after_edit("a1", str(edited), operation="edit")
    plan = journal.plan_rewind_operation(["a1"])

    store = SessionStore(root)
    if seen_before:
        directory = _intent(writer, "s", status="committed").parent
        os.utime(directory, (time.time() - 60, time.time() - 60))
        assert store.get_session("s")["head_id"] == "a1"
        assert not journal.has_unfinished_rewind()
    # The Worker stopped with the file restored and the outcome not recorded.
    edited.write_text("before\n", encoding="utf-8")
    intent = _intent(writer, "s", status=status, turn_ids=["a1"], actions=plan["actions"])

    assert store.get_session("s")["head_id"] == "a1"
    assert json.loads(intent.read_text(encoding="utf-8"))["status"] == "rolled_back"
    assert edited.read_text(encoding="utf-8") == "after\n"
    assert not journal.has_unfinished_rewind()


def test_the_absence_of_a_rewind_is_remembered_by_the_directory_time(root, monkeypatch):
    writer = SessionStore(root)
    _turns(writer, "s")
    journal = CheckpointStore(writer._session_dir("s"))
    assert not journal.has_unfinished_rewind()  # no directory
    path = _intent(writer, "s", status="committed")
    read = []
    loads = json.loads
    monkeypatch.setattr("openprogram.state.store.snapshot.checkpoint.store.json.loads",
                        lambda text: read.append(text) or loads(text))
    # A change in the same tick of the clock would leave the time as it is.
    assert not journal.has_unfinished_rewind() and not journal.has_unfinished_rewind()
    assert len(read) == 2
    os.utime(path.parent, (time.time() - 60, time.time() - 60))
    assert not journal.has_unfinished_rewind() and not journal.has_unfinished_rewind()
    assert len(read) == 3
    # A turn's own history journal is not a rewind.
    history = path.parent.parent / "a1" / "intents" / "x.json"
    history.parent.mkdir(parents=True)
    history.write_text(json.dumps({"status": "prepared"}), encoding="utf-8")
    assert not journal.has_unfinished_rewind()


# Reads of the folder


def test_context_commits_are_read_without_the_messages(root, folded):
    from openprogram.state.store.session.context_commit.store import (
        list_commits, load_commit, save_commit)
    from openprogram.state.store.session.context_commit.types import ContextCommit

    writer = SessionStore(root)
    _turns(writer, "s")
    save_commit(writer, ContextCommit(id="commit_1", session_id="s", commit_parent=None, created_at=1.0,
                                      head_node_id="a1", rules_version="1", total_tokens=1))
    _turns(writer, "none")
    folded.clear()
    store = SessionStore(root)
    assert load_commit(store, "commit_1", session_id="s").head_node_id == "a1"
    assert [commit.id for commit in list_commits(store, "s")] == ["commit_1"]
    assert load_commit(store, "commit_1", session_id="none") is None and list_commits(store, "none") == []
    assert not (store._session_dir("none") / "context" / "commits").exists()
    assert folded == [] and not store._sessions


@pytest.mark.parametrize("read", ["session_workdir", "has_nodes", "list_commits", "load_commit"])
def test_a_folder_being_moved_is_waited_for(root, read):
    from openprogram.state.store.session.context_commit import store as commits
    from openprogram.state.store.session.context_commit.types import ContextCommit

    store = SessionStore(root)
    _turns(store, "s")
    commits.save_commit(store, ContextCommit(id="commit_1", session_id="s", commit_parent=None, created_at=1.0,
                                             head_node_id="a1", rules_version="1", total_tokens=1))
    asked = {
        "session_workdir": lambda: store.session_workdir("s"),
        "has_nodes": lambda: store.has_nodes("s"),
        "list_commits": lambda: commits.list_commits(store, "s"),
        "load_commit": lambda: commits.load_commit(store, "commit_1", session_id="s"),
    }[read]
    folder, away = store._session_dir("s"), root / "away"
    answers = []
    reader = threading.Thread(target=lambda: answers.append(asked()))
    with store._session_lock("s"):
        folder.rename(away)
        reader.start()
        reader.join(0.2)
        assert not answers and not folder.exists()
        away.rename(folder)
    reader.join(10)
    assert answers and answers[0]


def test_fields_missed_while_the_folder_moved_are_read_again(root, monkeypatch):
    store = SessionStore(root)
    _turns(store, "s")
    monkeypatch.setattr(session_log, "_meta_cache", OrderedDict())
    folder, away = store._session_dir("s"), root / "away"
    log = SessionLog(folder)
    stat_fingerprint = SessionLog.stat_fingerprint

    def move_after(self):
        fingerprint = stat_fingerprint(self)
        folder.rename(away)
        return fingerprint

    with monkeypatch.context() as moving:
        moving.setattr(SessionLog, "stat_fingerprint", move_after)
        assert log.read_meta() == {}
    away.rename(folder)  # the move was undone
    assert SessionLog(folder).read_meta()["title"] == "title of s"


def test_a_linked_folder_is_not_a_session(root, tmp_path):
    outside = SessionStore(tmp_path / "outside")
    _turns(outside, "s")
    store = SessionStore(root)
    root.mkdir(parents=True, exist_ok=True)
    try:
        (root / "s").symlink_to(outside._session_dir("s"), target_is_directory=True)
    except OSError:
        pytest.skip("this system does not let the test make a link")
    assert store.read_disk_meta("s") is None
    assert store.get_session("s") is None


# The log


def test_whether_a_session_has_messages_reads_only_one_that_may(root, folded):
    store = SessionStore(root)
    log = SessionLog(store._session_dir("draft"))
    log.write_meta({"permission_mode": "ask"})  # a setting picked before the first message
    assert not store.has_nodes("draft") and not store.is_created("draft") and folded == []
    # The bytes alone prove nothing: a field may hold them.
    log.write_meta({"permission_mode": "ask", "note": {"node.put": 1}})
    assert not log.has_nodes() and folded
    _turns(store, "s", 1)
    assert store.has_nodes("s") and store.is_created("s")
    assert not store.has_nodes("nobody") and not store.has_nodes("../s")


def test_the_last_put_of_a_node_is_found_from_the_end(tmp_path):
    log = SessionLog(tmp_path / "s")
    assert log.last_put("a") is None
    long = "x" * 200_000  # several blocks
    for seq, (node_id, text) in enumerate([("a", "one"), ("b", long), ("a", "two"), ("c", long), ("d", "end")]):
        log.write_history(seq, "user", node_id, {"id": node_id, "seq": seq, "role": "user", "output": text,
                                                 "metadata": {"quoted": '"id":"nowhere"'}})
    assert log.last_put("a")["output"] == "two"
    assert log.last_put("b")["output"] == long
    assert log.last_put("nowhere") is None
    with open(log.main_path, "ab") as handle:
        handle.write(b'{"type":"node.put","data":{"payload":{"id":"torn"')
    assert log.last_put("torn") is None and log.last_put("d")["output"] == "end"


def test_the_last_put_is_the_latest_of_every_file(tmp_path, monkeypatch):
    log = SessionLog(tmp_path / "s")

    def write(as_worker: bool, act) -> None:
        with monkeypatch.context() as role:
            role.setattr(session_log, "_main_writer_pid", os.getpid() if as_worker else None)
            act(SessionLog(log.path))

    def put(text):
        return lambda target: target.write_history(0, "user", "a", {"id": "a", "seq": 0, "role": "user", "output": text})

    write(True, put("first"))
    write(False, put("second"))
    write(True, lambda target: target.write_meta({"title": "later line, other file"}))
    assert log.main_path.exists() and log._agent_files()
    assert log.last_put("a")["output"] == "second"
    write(True, lambda target: target.delete_nodes(["a"]))
    write(False, lambda target: target.write_meta({"title": "later again"}))
    assert log.last_put("a") is None
    write(False, put("restored"))
    assert log.last_put("a")["output"] == "restored"


@pytest.mark.parametrize("content", [b"", b"\n", b"a", b"a\n", b"\n\n", b"ab\ncd\n\nef\ngh", b"ab\ncd\n"])
@pytest.mark.parametrize("block", [1, 2, 3, 100])
def test_lines_come_back_whole_whatever_the_block(tmp_path, content, block):
    path = tmp_path / "log"
    path.write_bytes(content)
    assert list(session_log._lines_backwards(path, block)) == content.split(b"\n")[:-1][::-1]
    for wanted in (b"b\nc", b"gh", b"no"):
        assert session_log._holds_bytes(path, wanted, block) is (wanted in content)


# Lists


@pytest.mark.timeout(600)    # Windows scans a file that is opened after a write, so the writing takes a minute.
def test_the_import_list_of_200_conversations_opens_none(root, tmp_path, folded):
    from openprogram.state.store.session.external_import import service

    def line(i, kind, uuid, parent, content):
        return {"type": kind, "uuid": uuid, "parentUuid": parent, "sessionId": f"cc-{i}", "cwd": "/work/repo",
                "timestamp": "2026-10-01T10:00:00Z", "message": {"role": kind, "content": content, "model": "m"}}

    home = tmp_path / "claude"
    folder = home / "projects" / "-work-repo"
    folder.mkdir(parents=True)
    for i in range(200):
        folder.joinpath(f"cc-{i}.jsonl").write_text("".join(json.dumps(record) + "\n" for record in (
            line(i, "user", "u", None, f"question {i}"),
            line(i, "assistant", "a", "u", [{"type": "text", "text": "answer"}]))), encoding="utf-8")
    where = {"homes": {"claude-code": home, "codex": tmp_path / "codex"}, "ledger_root": tmp_path / "ledger"}
    writer = SessionStore(root)
    assert len(service.import_transcripts(store=writer, agent_id="main", **where)) == 200
    writer.close()
    folded.clear()

    store = SessionStore(root)
    rows = service.list_candidates(store=store, **where)
    assert [row["state"] for row in rows] == ["imported"] * 200
    assert folded == [] and not store._sessions


def test_indexing_for_a_search_keeps_no_conversation(root):
    writer = SessionStore(root)
    for i in range(3):
        _turns(writer, f"s{i}", 1, agent_trial=False)
    store = SessionStore(root)
    assert len(store.search_messages("text 0")) == 6
    assert not store._sessions


def test_the_mesh_export_keeps_no_conversation(root, tmp_path):
    from openprogram.operations.mesh.session_sync import export_local_sessions_to_mesh
    from openprogram.state.mesh_state import MeshStateStore

    writer = SessionStore(root)
    for i in range(3):
        _turns(writer, f"s{i}")
    store = SessionStore(root)
    store.get_messages("s0")
    exported = export_local_sessions_to_mesh(mesh_store=MeshStateStore(tmp_path / "mesh"), session_store=store)
    assert exported == {"sessions": 3, "messages": 12}
    assert set(store._sessions) == {"s0"}


@pytest.mark.timeout(600)    # Windows scans a file that is opened after a write, so the writing takes a minute.
def test_the_resources_of_a_long_conversation_read_it_once(root, tmp_path, monkeypatch, folded):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from openprogram.interfaces.server.routes.execution import processes
    from openprogram.programs.applications.browser.pages import BrowserResourceStore

    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    writer = SessionStore(root)
    nodes, before = SessionNodeWriter(writer, "s"), "ROOT"
    for seq in range(1, 1001):
        nodes.append(Call(id=f"n{seq}", role="user" if seq % 2 else "llm", predecessor=before, seq=seq))
        before = f"n{seq}"
    writer.set_head("s", before)
    writer.close()
    BrowserResourceStore().retain(
        page_key="page:1", window_id="win", tab_id="tab", title="Page", target="https://example.test",
        connection_generation=1, session_id="s", user_message_id="n1", assistant_message_id="n2",
        conversation_session_id="s")
    store = SessionStore(root)
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
    monkeypatch.setattr("openprogram.runtime.execution.default_store", lambda: None)
    monkeypatch.setattr("openprogram.runtime.execution.conversation_scope.conversation_execution_scope",
                        lambda *args, **kwargs: ((), {}))
    monkeypatch.setattr(processes, "_authorize", lambda *args: None)
    asked = []
    get_branch_meta = SessionStore.get_branch_meta
    monkeypatch.setattr(SessionStore, "get_branch_meta",
                        lambda self, sid, head: asked.append(head) or get_branch_meta(self, sid, head))
    app = FastAPI()
    processes.register(app)
    folded.clear()
    with TestClient(app) as client:
        response = client.get("/api/session/s/resources")
    assert response.status_code == 200
    assert [row["resource_id"] for row in response.json()["items"] if row.get("source") == "browser"] == ["page:1"]
    assert len(folded) <= 1
    assert len(asked) < 10, "a branch record is not asked for once per message"
