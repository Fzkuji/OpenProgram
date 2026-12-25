"""What needs only the fields of a conversation, or its tree, does not read what was said in it."""
from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

import pytest

from openprogram.state.store import SessionNodeWriter, SessionStore
from openprogram.state.store.session.conversation import Conversation
from openprogram.state.store.session.nodes import Call
from openprogram.state.store.snapshot.checkpoint import CheckpointStore
from tests.component.store.catalog.test_catalog_costs import opened_alone
from tests.support.rewinds import note_rewind


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "sessions"


@pytest.fixture
def whole(monkeypatch) -> list[str]:
    """The conversations all nodes of which were read, in order."""
    read: list[str] = []
    every = Conversation.nodes_by_seq.fget
    monkeypatch.setattr(Conversation, "nodes_by_seq", property(lambda self: read.append(self.session_id) or every(self)))
    return read


def _turns(store: SessionStore, sid: str, count: int = 2, **fields) -> None:
    store.create_session(sid, "main", title=f"title of {sid}", **fields)
    before = None
    for i in range(count):
        for role, name in (("user", f"u{i}"), ("assistant", f"a{i}")):
            store.append_message(sid, {"id": name, "role": role, "content": f"text {i}", "predecessor": before})
            before = name


# Conversations of every shape the fields can be in


def _branches(store, sid):
    _turns(store, sid)
    store.append_message(sid, {"id": "other", "role": "assistant", "content": "again", "predecessor": "u1"})
    store.set_branch_name(sid, "a1", "first")
    store.set_branch_name(sid, "other", "second")
    store.set_head(sid, "other")


def _rewound(store, sid):
    _turns(store, sid, 3)
    store.set_head(sid, "a0")
    note_rewind(store._session_dir(sid), status="committed")


def _draft(store, sid):
    store.create_session(sid, "main")


def _head_on_a_call(store, sid):
    _turns(store, sid)
    store.append_message(sid, {"id": "call", "role": "tool", "function": "list", "content": "ok",
                               "caller": "a1", "predecessor": ""})
    store.update_session(sid, head_id="call")


def _written_by_another_store(store, sid):
    _turns(store, sid)
    writer = SessionStore(store.root_path)
    writer.append_message(sid, {"id": "foreign", "role": "user", "content": "from elsewhere", "predecessor": "a1"})
    writer.update_session(sid, title="renamed elsewhere", head_id="foreign")


def _head_deleted(store, sid):
    _turns(store, sid)
    store.update_session(sid, head_id="gone")


SHAPES = {"branches": _branches, "rewound": _rewound, "draft": _draft, "head on a call": _head_on_a_call,
          "another store": _written_by_another_store, "missing head": _head_deleted}
HEADS = {"branches": "other", "rewound": "a0", "draft": None, "head on a call": "a1", "another store": "foreign",
         "missing head": "gone"}


@pytest.mark.parametrize("shape", SHAPES)
def test_the_fields_and_the_branches_are_read_without_the_messages(root, whole, shape):
    SHAPES[shape](SessionStore(root), "s")
    whole.clear()

    store = SessionStore(root)
    assert store.get_session("s")["head_id"] == HEADS[shape]
    store.branch_entries("s"), store.get_branch_meta("s", "a1"), store.merged_heads("s"), store.session_workdir("s")
    assert store.list_archived_branches("s") == []
    assert whole == []


def test_a_head_another_store_moves_is_followed(root):
    writer = SessionStore(root)
    _head_on_a_call(writer, "s")
    cold = SessionStore(root)
    writer.set_head("s", "a0")
    assert cold.get_session("s")["head_id"] == "a0"
    writer.update_session("s", head_id="call")
    assert cold.get_session("s")["head_id"] == "a1"
    writer.set_head("s", "a1")
    assert cold.get_session("s")["head_id"] == "a1"


def test_reading_every_row_reads_no_conversation_whole(root, whole):
    """500 conversations of which each is a file: the limit leaves room for a slower machine."""
    writer = SessionStore(root)
    _turns(writer, "s0")
    folder = writer._session_dir("s0")
    writer.close()
    for i in range(1, 500):
        shutil.copytree(folder, folder.with_name(f"s{i}"))
    whole.clear()

    spent = []
    for _ in range(3):
        store = SessionStore(root)
        started = time.thread_time()
        rows = [store.get_session(f"s{i}") for i in range(500)]
        spent.append(time.thread_time() - started)
        assert [row["head_id"] for row in rows] == ["a1"] * 500
        assert whole == []
    limit = 2.5
    if min(spent) > limit and os.name == "nt":
        # Windows charges the thread for the filters every opened file passes, by several times more under load.
        limit = 10 * opened_alone(folder.parent)
    assert min(spent) < limit


# An interrupted rewind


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
    journal.commit_after_edit("a1", str(edited), operation="edit", after=edited.read_bytes())
    plan = journal.plan_rewind_operation(["a1"])

    store = SessionStore(root)
    if seen_before:
        note_rewind(writer._session_dir("s"), "earlier", status="committed")
        assert store.get_session("s")["head_id"] == "a1"
        assert not journal.has_unfinished_rewind()
    # The Worker stopped with the file restored and the outcome not recorded.
    edited.write_text("before\n", encoding="utf-8")
    note_rewind(writer._session_dir("s"), status=status, turn_ids=["a1"], actions=plan["actions"])

    assert store.get_session("s")["head_id"] == "a1"
    assert journal.operations.read("key")["status"] == "rolled_back"
    assert edited.read_text(encoding="utf-8") == "after\n"
    assert not journal.has_unfinished_rewind()


def test_whether_a_rewind_is_unfinished_costs_one_read_however_many_there_were(root):
    writer = SessionStore(root)
    _turns(writer, "s")
    for number in range(40):
        journal = note_rewind(writer._session_dir("s"), f"k{number}", status="committed")
    asked = []
    journal.operations._item = lambda space, key: asked.append((space, key))
    assert not journal.has_unfinished_rewind() and len(asked) == 1


# Reads of the folder


def test_a_linked_folder_is_not_a_session(root, tmp_path):
    outside = SessionStore(tmp_path / "outside")
    _turns(outside, "s")
    store = SessionStore(root)
    try:
        store.conversations_path.mkdir(parents=True)
        (store.conversations_path / "s").symlink_to(outside._session_dir("s"), target_is_directory=True)
    except OSError:
        pytest.skip("this system does not let the test make a link")
    assert store.read_disk_meta("s") is None
    assert store.get_session("s") is None


def test_whether_a_session_has_messages_reads_none(root, whole):
    store = SessionStore(root)
    store.update_session("draft", permission_mode="ask")  # a setting picked before the first message
    assert not store.has_nodes("draft") and not store.is_created("draft")
    _turns(store, "s", 1)
    whole.clear()
    assert store.has_nodes("s") and store.is_created("s")
    assert not store.has_nodes("nobody") and not store.has_nodes("../s")
    assert whole == []


# Lists


def test_the_import_list_of_200_conversations_reads_none(root, tmp_path, whole):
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
    where = {"homes": {"claude-code": home, "codex": tmp_path / "codex"}}
    writer = SessionStore(root)
    assert len(service.import_transcripts(store=writer, agent_id="main", **where)) == 200
    writer.close()
    whole.clear()

    store = SessionStore(root)
    rows = service.list_candidates(store=store, **where)
    assert [row["state"] for row in rows] == ["imported"] * 200
    assert whole == []


def test_the_resources_of_a_long_conversation_read_it_once(root, tmp_path, monkeypatch, whole):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from openprogram.interfaces.server.routes.execution import processes
    from openprogram.programs.applications.browser.pages import BrowserResourceStore

    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    writer = SessionStore(root)
    SessionNodeWriter(writer, "s").append_many([
        Call(id=f"n{seq}", role="user" if seq % 2 else "llm", predecessor=f"n{seq - 1}" if seq > 1 else "ROOT", seq=seq)
        for seq in range(1, 1001)])
    writer.set_head("s", "n1000")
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
    whole.clear()
    with TestClient(app) as client:
        response = client.get("/api/session/s/resources")
    assert response.status_code == 200
    assert [row["resource_id"] for row in response.json()["items"] if row.get("source") == "browser"] == ["page:1"]
    assert len(whole) <= 1
    assert len(asked) < 10, "a branch record is not asked for once per message"
