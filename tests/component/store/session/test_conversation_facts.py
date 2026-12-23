"""The values kept beside a conversation that need its messages (``checkpoint/facts.json``).

One rule is tested from every side: an accepted file says what the conversation's
files say now. The expected values come from a copy of the conversation without
any checkpoint, read by a store that has never seen it.
"""
from __future__ import annotations

import ast
import errno
import hashlib
import inspect
import json
import os
import random
import shutil
import textwrap
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.runtime.permissions.authority import owner_authority
from openprogram.state import authority
from openprogram.state.memory import chat_references, policy, waiting_turns, writing
from openprogram.state.store.session import _message_adapter, branch_config, memory_index, nodes
from openprogram.state.store.session.context_commit import store as commit_store
from openprogram.state.store.session.context_commit.types import ContextCommit
from openprogram.state.store.session.files import session_log
from openprogram.state.store.session.files.session_log import SessionLog
from openprogram.state.store.session.reading import text_clip
from openprogram.state.store.session.session_store import SessionStore, branches, facts, messages, preview, shared
from openprogram.state.store.snapshot.checkpoint import CheckpointStore, manifest

SID = "s"
OWNER = owner_authority("owner/install/0123456789abcdef")


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    yield
    facts.set_facts_refresher(None)


@pytest.fixture
def root(tmp_path) -> Path:
    return tmp_path / "sessions"


@pytest.fixture
def folds(monkeypatch) -> list[str]:
    """The conversations whose messages were read, in order."""
    read: list[str] = []
    list_history = SessionLog.list_history
    monkeypatch.setattr(SessionLog, "list_history", lambda log: read.append(log.path.name) or list_history(log))
    return read


def _user(name: str, text: str, before: str | None, **fields) -> dict:
    return {"id": name, "role": "user", "content": text, "predecessor": before, **OWNER, **fields}


def _reply(name: str, text: str, before: str, **fields) -> dict:
    return {"id": name, "role": "assistant", "content": text, "predecessor": before, **OWNER, **fields}


def _written(root: Path, sid: str = SID, turns: int = 2) -> None:
    store = SessionStore(root)
    store.create_session(sid, "main", title="first title")
    before = None
    for i in range(turns):
        store.append_message(sid, _user(f"u{i}", f"question {i}", before, timestamp=100.0 + i))
        store.append_message(sid, _reply(f"a{i}", f"answer {i}", f"u{i}"))
        before = f"a{i}"
    store.close()


def _folder(root: Path, sid: str = SID) -> Path:
    return SessionStore(root, read_only=True)._session_dir(sid)


def _file(root: Path, sid: str = SID) -> Path:
    return _folder(root, sid) / "checkpoint" / "facts.json"


def _from_the_files(root: Path, sid: str = SID) -> dict | None:
    """The facts of a copy without checkpoints, in a store that never saw it."""
    copy = root.parent / "copy"
    shutil.rmtree(copy, ignore_errors=True)
    folder = _folder(root, sid)
    shutil.copytree(folder, copy / folder.relative_to(root), ignore=shutil.ignore_patterns("checkpoint"))
    store = SessionStore(copy, read_only=True)
    pair = store._open(sid)
    return None if pair is None else facts.compute_facts(pair[1], sid, store._merged_in_commits(sid))


def _append_raw(path: Path, *lines: bytes) -> None:
    path.parent.mkdir(exist_ok=True)
    with open(path, "ab") as handle:
        handle.write(b"".join(lines))


def _stop_a_rewind(folder: Path) -> None:
    """Leave the journal of a rewind of three turns to the second that wrote nothing else."""
    path = CheckpointStore(folder)._rewind_intent_path("key")
    path.parent.mkdir(parents=True, exist_ok=True)
    manifest.save(path, {
        "version": 1, "transaction_id": "rewind_test", "idempotency_key": "key", "turn_ids": [],
        "expected_head_id": "a2", "target_head_id": "a1", "target_msg_id": "u2", "status": "prepared",
        "actions": [], "conflicts": [], "unavailable": [], "error": None})


# What the values are


def test_the_facts_are_what_the_messages_say(root):
    from openprogram.programs.tools.agents.send_message.list_agents.list_agents import _read_line

    _written(root)
    store = SessionStore(root)
    store.append_message(SID, _reply("other", "another\n answer " + "x" * 90, "u1"))
    store.append_message(SID, _user("later", "by a schedule", "other", automation="reminder", timestamp=900.0))
    store.set_branch_name(SID, "a1", "first")
    shared._default_store = store
    answer = store.conversation_facts(SID)
    assert answer["preview"] == "by a schedule"
    assert answer["last_person_at"] == facts.last_person_at(store.get_branch(SID)) == 101.0
    rows = {row["head_msg_id"]: row for row in answer["branches"]}
    assert set(rows) == {row["head_msg_id"] for row in store.list_branches(SID)} == {"a1", "later"}
    for head, row in rows.items():
        assert _read_line(store, SID, head) == {name: row[name] for name in branches.LINE_FACTS}
        assert [{k: v for k, v in row.items() if k not in branches.LINE_FACTS}] == [
            shown for shown in store.list_branches(SID) if shown["head_msg_id"] == head]
    assert rows["a1"]["last_text"] == "answer 1"
    # The reminder is visible but is not a person's input. Shared turns count once.
    assert [turn.message_id for turn in writing._records(SID, store.get_branch(SID, "later"))] == [
        "u0", "a0", "u1", "other",
    ]
    assert answer["memory"] == [[None, False, {"agent_id": None}, 5]]


def test_no_conversation_and_a_draft(root):
    store = SessionStore(root)
    assert store.conversation_facts("none") is None and store.conversation_facts("../x") is None
    store.create_session("draft", "main")
    assert store.conversation_facts("draft") == {"preview": "", "last_person_at": 0.0, "branches": [], "memory": []}


def test_a_broken_chain_is_unknown_and_not_a_smaller_number(root, monkeypatch):
    _written(root)
    store = SessionStore(root)
    _log, idx = store._open(SID)
    node = idx.nodes_by_id["a0"]
    node.predecessor = None  # As older versions could leave a reply.
    answer = facts.compute_facts(idx, SID)
    assert answer["last_person_at"] is None and answer["memory"] is None and answer["preview"] == "question 1"
    (row,) = answer["branches"]
    assert [row[name] for name in branches.LINE_FACTS] == [None, None, None]


# When a file holds


def test_a_second_process_reads_the_file_and_no_message(root, folds):
    _written(root)
    folds.clear()
    first = SessionStore(root).conversation_facts(SID)
    assert folds == [SID] and _file(root).is_file()
    expected = _from_the_files(root)
    folds.clear()
    store = SessionStore(root)
    assert store.conversation_facts(SID) == first == store.facts_for([SID], wait=0)[SID] == expected
    assert [row["head_msg_id"] for row in store.list_branches(SID)] == ["a1"]
    assert folds == [] and store.in_memory() == set()


@pytest.mark.parametrize("change", [
    lambda store: store.update_session(SID, title="second title"),
    lambda store: store.update_session(SID, unread=True),
    lambda store: store.append_turn_record(SID, "turn.event", {"id": "t", "text": "quoted \\ text"}),
], ids=["renamed", "read marker", "a run's line"])
def test_what_no_value_depends_on_costs_no_fold(root, folds, change):
    _written(root)
    before = SessionStore(root).conversation_facts(SID)
    size = (_folder(root) / "main.jsonl").stat().st_size
    writer = SessionStore(root)
    change(writer)
    writer.close()
    assert (_folder(root) / "main.jsonl").stat().st_size > size
    folds.clear()
    assert SessionStore(root).conversation_facts(SID) == before
    assert folds == []
    assert _from_the_files(root) == before


@pytest.mark.parametrize("change", [
    lambda store: store.append_message(SID, _user("u9", "one more", "a1")),
    lambda store: store.update_node(SID, "a1", output="a longer answer"),
    lambda store: store.set_branch_name(SID, "a1", "named"),
    lambda store: store.set_head(SID, "a0"),
    lambda store: store.mark_merged(SID, ["a1"]),
    lambda store: store.update_session(SID, agent_id="other"),
], ids=["message", "patch", "branch name", "head", "merged", "agent"])
def test_what_a_value_depends_on_makes_the_file_stale(root, change):
    _written(root)
    before = SessionStore(root).conversation_facts(SID)
    writer = SessionStore(root)
    writer.ensure_branch_config(SID)
    change(writer)
    writer.close()
    store = SessionStore(root)
    assert store.facts_for([SID], wait=0) == {SID: None}
    after = store.conversation_facts(SID)
    assert after == _from_the_files(root) and after != before
    assert SessionStore(root).facts_for([SID], wait=0) == {SID: after}


def test_a_merge_only_the_context_commits_tell_of_is_noticed(root):
    _written(root)
    writer = SessionStore(root)
    writer.append_message(SID, _reply("other", "another", "u1"))
    assert len(SessionStore(root).conversation_facts(SID)["branches"]) == 2
    _merge_commits(writer, time.time())
    writer.close()
    store = SessionStore(root)
    assert store.facts_for([SID], wait=0) == {SID: None}
    assert [row["head_msg_id"] for row in store.conversation_facts(SID)["branches"]] == ["a1"]
    assert SessionStore(root).facts_for([SID], wait=0)[SID] == _from_the_files(root)


def _merge_commits(writer: SessionStore, now: float) -> None:
    for name, head, parents in (("c1", "a1", []), ("c2", "other", []), ("c3", "a1", ["c1", "c2"])):
        commit_store.save_commit(writer, ContextCommit(
            id=name, session_id=SID, commit_parent=None, commit_parents=parents, created_at=now,
            head_node_id=head, rules_version="1", total_tokens=0))


@pytest.mark.parametrize("refused", ["c2.json", "c3.json", "commits"])
def test_commits_that_could_not_be_read_are_not_taken_for_none(root, monkeypatch, refused):
    """A refusal that passes (no file handle left, a sharing violation) stores no value."""
    _written(root)
    writer = SessionStore(root)
    writer.append_message(SID, _reply("other", "another", "u1"))
    _merge_commits(writer, 5.0)
    writer.close()
    monkeypatch.setattr(commit_store, "_COMMIT_CACHE", OrderedDict())
    store = SessionStore(root)
    read_text, listdir = Path.read_text, os.listdir

    def refusing(real):
        def read(path=".", *args, **kwargs):
            if Path(path).name == refused:
                raise OSError(errno.EMFILE, "Too many open files", str(path))
            return real(path, *args, **kwargs)
        return read

    with monkeypatch.context() as failing:
        failing.setattr(Path, "read_text", refusing(read_text))
        failing.setattr(os, "listdir", refusing(listdir))
        assert len(store.conversation_facts(SID)["branches"]) == 2
    assert not _file(root).exists()
    assert [row["head_msg_id"] for row in store.conversation_facts(SID)["branches"]] == ["a1"]
    assert SessionStore(root).facts_for([SID], wait=0)[SID] == _from_the_files(root)


def test_a_commit_within_the_same_folder_time_is_noticed(root):
    """Where the file system's clock is coarse, two commits leave the folder one time."""
    _written(root)
    store = SessionStore(root)
    store.append_message(SID, _reply("other", "another", "u1"))
    folder = _folder(root) / "context" / "commits"
    folder.mkdir(parents=True)
    commit_store.save_commit(store, ContextCommit(
        id="c0", session_id=SID, commit_parent=None, commit_parents=[], created_at=1.0, head_node_id="a0",
        rules_version="1", total_tokens=0))
    os.utime(folder, ns=(10**18, 10**18))
    assert store.merged_heads(SID) == set()
    _merge_commits(store, 5.0)
    os.utime(folder, ns=(10**18, 10**18))
    assert store.merged_heads(SID) == {"other"}


def test_an_agent_log_that_cannot_be_listed_makes_the_file_unknown(root, monkeypatch):
    _written(root)
    SessionStore(root).conversation_facts(SID)
    (_folder(root) / "agents").mkdir(exist_ok=True)
    store, listdir = SessionStore(root), os.listdir

    def refused(path="."):
        if Path(path).name == "agents":
            raise OSError(errno.EMFILE, "Too many open files", str(path))
        return listdir(path)

    with monkeypatch.context() as failing:
        failing.setattr(os, "listdir", refused)
        assert store.facts_for([SID], wait=0) == {SID: None}
    assert store.facts_for([SID], wait=0)[SID]


def test_the_folder_a_conversation_was_moved_from_is_not_asked(root):
    """A migration copies the folder, records the copy and may fail to remove the first one."""
    _written(root)
    store = SessionStore(root)
    first = _folder(root)
    store._record_location(SID, first)
    assert store.conversation_facts(SID)["preview"] == "question 1"
    moved = root / "project" / "chats" / SID
    shutil.copytree(first, moved)
    writer = SessionStore(root)
    writer._record_location(SID, moved)
    writer.append_message(SID, _user("u9", "one more", "a1"))
    writer.close()
    assert first.is_dir() and store.facts_for([SID], wait=0) == {SID: None}
    assert store.conversation_facts(SID)["preview"] == "one more"
    assert store.facts_for([SID], wait=0)[SID]["preview"] == "one more"


def test_a_folder_replaced_by_a_link_is_not_read(root, tmp_path):
    _written(root)
    store = SessionStore(root)
    assert store.conversation_facts(SID)
    folder = _folder(root)
    folder.rename(tmp_path / "elsewhere")
    try:
        folder.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    except OSError:
        pytest.skip("links cannot be made here")
    assert store.conversation_facts(SID) is None and store.list_branches(SID) == []


def _cut(path):
    path.write_bytes(path.read_bytes()[:-9])


def _change_a_count(path):
    raw = path.read_bytes()
    assert b'"messages":4' in raw
    path.write_bytes(raw.replace(b'"messages":4', b'"messages":5'))


def _of_another_version(path):
    content = json.loads(path.read_bytes())
    content.pop("crc")
    content["facts_version"] += 1
    content["facts"]["preview"] = "of another rule"
    content["crc"] = f"{facts.crc32(session_log._json_dumps_bytes(content)[:-1]):08x}"
    path.write_bytes(session_log._json_dumps_bytes(content))


@pytest.mark.parametrize("damage", [
    _cut, _change_a_count, _of_another_version, lambda path: path.unlink(), lambda path: path.write_bytes(b""),
    lambda path: path.write_bytes(b"[1,2]" * 9), lambda path: (path.unlink(), path.mkdir()),
], ids=["cut", "changed", "version", "deleted", "empty", "no record", "a folder"])
def test_a_file_that_cannot_be_used_gives_the_same_answers(root, damage):
    _written(root)
    before = SessionStore(root).conversation_facts(SID)
    damage(_file(root))
    store = SessionStore(root)
    assert store.facts_for([SID], wait=0) == {SID: None}
    assert store.conversation_facts(SID) == before == store.facts_for([SID])[SID]


def test_a_log_that_was_cut_or_replaced_makes_the_file_stale(root):
    _written(root)
    SessionStore(root).conversation_facts(SID)
    log = _folder(root) / "main.jsonl"
    lines = log.read_bytes().splitlines(keepends=True)
    log.write_bytes(b"".join(lines[:-4]))
    store = SessionStore(root)
    assert store.facts_for([SID], wait=0) == {SID: None}
    assert store.conversation_facts(SID) == _from_the_files(root)


def test_a_log_replaced_by_one_of_the_same_length_makes_the_file_stale(root):
    _written(root)
    before = SessionStore(root).conversation_facts(SID)
    log = _folder(root) / "main.jsonl"
    records = [session_log.decode_line(line) for line in log.read_bytes().splitlines()]
    records[-1]["ts"] += 1
    replaced = b"".join(session_log.encode_record(r["ts"], r["type"], r["data"]) for r in records)
    replaced = b"".join(
        line if b"question 1" not in line else session_log.encode_record(
            r["ts"], r["type"], json.loads(json.dumps(r["data"]).replace("question 1", "question 2")))
        for r, line in zip(records, replaced.splitlines(keepends=True), strict=True))
    assert len(replaced) == log.stat().st_size
    log.write_bytes(replaced)
    store = SessionStore(root)
    assert store.facts_for([SID], wait=0) == {SID: None}
    assert store.conversation_facts(SID) == _from_the_files(root) != before


def test_a_damaged_line_that_names_no_message_makes_the_file_stale(root):
    """With a line lost, a head that is nowhere resolves to the newest message."""
    _written(root)
    writer = SessionStore(root)
    writer.update_session(SID, head_id="gone")
    writer.close()
    before = SessionStore(root).conversation_facts(SID)
    _append_raw(_folder(root) / "main.jsonl", b'{"ts":1,"type":"nod\x00 cut by a disk fault\n')
    store = SessionStore(root)
    assert store.facts_for([SID], wait=0) == {SID: None}
    after = store.conversation_facts(SID)
    assert after == _from_the_files(root) and after["last_person_at"] == 101.0 != before["last_person_at"]


def test_an_unfinished_rewind_is_finished_before_any_fact(root, tmp_path):
    _written(root, turns=3)
    SessionStore(root).conversation_facts(SID)
    _stop_a_rewind(_folder(root))
    store = SessionStore(root)
    assert store.facts_for([SID], wait=0) == {SID: None}
    assert store.conversation_facts(SID) == _from_the_files(root)
    assert not CheckpointStore(_folder(root)).has_unfinished_rewind()


# Who writes it


def test_a_conversation_changed_in_memory_is_answered_and_not_written(root):
    _written(root)
    store = SessionStore(root)
    store.append_message(SID, _user("u9", "one more", "a1"))
    answer = store.conversation_facts(SID)
    assert answer["preview"] == "one more" and answer == _from_the_files(root)
    assert not _file(root).exists()
    # Read again from its files by whoever asks next.
    assert SessionStore(root).conversation_facts(SID) == answer and _file(root).exists()


def test_a_writer_stopped_between_its_line_and_its_node_leaves_no_wrong_file(root, monkeypatch):
    """The log is ahead of this process's memory: no answer may join the two."""
    _written(root)
    store = SessionStore(root)
    store.get_messages(SID)  # Held as read, so its positions could still be stored.
    logged, go_on = threading.Event(), threading.Event()
    patch_node = SessionLog.patch_node

    def paused(log, *args, **kwargs):
        patch_node(log, *args, **kwargs)
        logged.set()
        assert go_on.wait(30)

    monkeypatch.setattr(SessionLog, "patch_node", paused)
    writer = threading.Thread(target=store.update_node, args=(SID, "a1"), kwargs={"output": "a much longer answer"})
    writer.start()
    assert logged.wait(30)
    asked: list = []
    here = threading.Thread(target=lambda: asked.append(store.conversation_facts(SID)))
    here.start()
    try:
        here.join(0.2)
        assert here.is_alive() and asked == []  # Waits for the writer, not for half of its change.
        # Another process has locks of its own and reads the files, which hold the line.
        monkeypatch.setattr(shared, "conversation_lock", lambda *_a: threading.RLock())
        elsewhere = SessionStore(root, read_only=True)
        assert elsewhere.facts_for([SID], wait=0) == {SID: None}
        assert elsewhere.conversation_facts(SID)["branches"][0]["last_text"] == "a much longer answer"
    finally:
        go_on.set()
        writer.join(30)
        here.join(30)
    assert asked == [_from_the_files(root)] == [SessionStore(root).conversation_facts(SID)]


def test_a_conversation_is_forgotten_before_a_waiting_writer_goes_on(root, monkeypatch):
    """An index handed out and then forgotten would take a write no later reader sees in memory."""
    _written(root)
    store = SessionStore(root)
    passing_through, locked = store.passing_through, []

    @contextmanager
    def watched(session_id):
        with passing_through(session_id):
            yield
        locked.append(store._session_lock(SID).held_by_current_thread())

    monkeypatch.setattr(store, "passing_through", watched)
    assert store.conversation_facts(SID)
    assert locked == [True] and store.in_memory() == set()


def test_fields_newer_than_the_messages_are_not_stored(root, monkeypatch):
    """Another process moves the head while this one reads the conversation."""
    _written(root)
    other = SessionStore(root)
    list_history = SessionLog.list_history

    def then_moved(log):
        read = list_history(log)
        monkeypatch.setattr(SessionLog, "list_history", list_history)
        monkeypatch.setattr(shared, "conversation_lock", lambda *_a: threading.RLock())
        other.append_message(SID, _user("u9", "one more", "a1"))
        return read

    monkeypatch.setattr(SessionLog, "list_history", then_moved)
    store = SessionStore(root)
    with store.reading_cached_index():  # The write is not read in by a second look.
        store.conversation_facts(SID)
    assert not _file(root).exists()
    assert store.conversation_facts(SID) == _from_the_files(root)


def _late(store: SessionStore, name: str, before: str, stamp: int) -> bytes:
    node = shared._msg_to_node(_reply(name, f"late {name}", before))
    node.seq = 10_000 + stamp % 1000
    return session_log.encode_record(stamp, "node.put", {"payload": node.to_dict()})


@pytest.mark.parametrize("seed", range(6))
def test_after_every_change_the_facts_are_those_of_the_files(root, seed):
    """Changes from two stores and lines of a second process, in a random order.

    A store that holds the conversation, one that reads it from its files and one
    that only reads the stored file are asked after each; the last may not know.
    """
    from openprogram.runtime.conversation.rewinds.rewind import plan_rewind, rewind_to

    pick = random.Random(seed)
    _written(root)
    held, second = SessionStore(root), SessionStore(root)
    shared._default_store = held
    held.ensure_branch_config(SID)
    folder = _folder(root)
    for step in range(45):
        writer = pick.choice((held, second))
        ids = [node.id for node in held.get_nodes(SID)]
        replies = [name for name in ids if held.get_node(SID, name).is_llm()]
        questions = [name for name in held.get_branch_ids(SID) if held.get_node(SID, name).is_user()]
        name = f"n{step}"
        head = held.get_session(SID)["head_id"]

        def message():
            writer.append_message(SID, _user(name, f"question {step}", head, timestamp=1000.0 + step))
            writer.append_message(SID, _reply(f"{name}a", "", name, status="running"))

        def again():
            writer.append_message(SID, _user(name, "asked", head))
            writer.append_message(SID, _user(name, "asked again", head))
            log = SessionLog(folder)
            node = shared._msg_to_node(_user(name, "asked in other words", head))
            node.seq = held.get_node(SID, name).seq
            log.write_history(node.seq, node.role, node.id, node.to_dict())

        def patch():
            writer.update_node(SID, pick.choice(replies), output=f"patched {step}", status="done")

        def stream():
            node_id = pick.choice(replies)
            text = str(held.get_node(SID, node_id).output or "")
            writer.update_stream_progress(SID, node_id, output=text + " more", change={"output_tail": " more"})

        def delete():
            if len(ids) > 5:
                writer.delete_nodes(SID, [pick.choice(replies)])

        def branch():
            writer.append_message(SID, _reply(name, "another answer", pick.choice(questions)))
            if pick.random() < 0.5:
                writer.set_head(SID, name)
            writer.set_branch_name(SID, name, f"branch {step}")

        def merge():
            writer.mark_merged(SID, [pick.choice(writer.list_branches(SID))["head_msg_id"]])

        def archive():
            row = pick.choice(writer.list_branches(SID))
            writer.set_branch_meta(SID, row["head_msg_id"], archived=not row["archived"])

        def rewind():
            target = pick.choice(questions)
            plan = plan_rewind(SID, target)
            if plan.get("plan_hash"):
                rewind_to(SID, target, idempotency_key=plan["idempotency_key"],
                          expected_plan_hash=plan["plan_hash"])

        def marked():
            writer.merge_node_metadata(SID, pick.choice(ids), {waiting_turns.WRITTEN_NODE_MARKER: "workspace"})

        def rename():
            writer.update_session(SID, title=f"title {step}", unread=bool(step % 2))

        def damaged():
            whole = _late(writer, name, head, session_log._next_timestamp())
            _append_raw(folder / "main.jsonl", whole.replace(b"late", b"lost", 1))

        def late():
            stamp = session_log._next_timestamp() - pick.choice((0, 10**7, 10**9))
            _append_raw(folder / "agents" / "other.jsonl", _late(writer, name, pick.choice(ids), stamp))

        change = pick.choice([message, message, again, patch, stream, delete, branch, merge, archive, rewind,
                              marked, rename, damaged, late])
        if change in (patch, stream, delete) and not replies or change in (branch, rewind) and not questions:
            continue
        if change in (merge, archive) and not writer.list_branches(SID):
            continue
        change()
        expected = _from_the_files(root)
        told = f"seed {seed}, step {step}: {change.__name__}"
        reader = SessionStore(root, read_only=True)
        stored = reader.facts_for([SID], wait=0)[SID]
        assert stored in (None, expected), told
        assert held.conversation_facts(SID) == expected, told
        assert second.conversation_facts(SID) == expected, told
        assert reader.conversation_facts(SID) == expected, told
        assert SessionStore(root, read_only=True).facts_for([SID], wait=0)[SID] == expected, told
        assert reader.list_branches(SID) == held.list_branches(SID), told


# Many conversations


def test_facts_for_works_out_what_is_missing_within_its_time(root, monkeypatch):
    for sid in ("s1", "s2", "s3"):
        _written(root, sid)
    SessionStore(root).conversation_facts("s1")
    store = SessionStore(root)
    known = store.facts_for(["s1", "s2", "none"])
    assert known["s2"] == _from_the_files(root, "s2") and known["none"] is None and known["s1"]
    assert store.in_memory() == set()

    slow, compute = threading.Event(), facts.compute_facts
    monkeypatch.setattr(facts, "compute_facts", lambda *args: slow.wait(30) and compute(*args))
    began = time.monotonic()
    assert store.facts_for(["s1", "s3"], wait=0.05)["s3"] is None
    assert store.facts_for(["s3"], wait=0.05) == {"s3": None}  # The first is still at it.
    assert time.monotonic() - began < 5
    slow.set()
    # The conversation it had begun is finished, so its file is there.
    deadline = time.monotonic() + 30
    while not _file(root, "s3").exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert SessionStore(root).facts_for(["s3"], wait=0)["s3"]


def test_a_refresher_that_fails_leaves_what_the_files_say(root):
    for sid in ("one", "two"):
        _written(root, sid)
    store = SessionStore(root)
    known = store.conversation_facts("one")

    def fails(*_asked):
        raise RuntimeError("can't start new thread")

    facts.set_facts_refresher(fails)
    assert store.facts_for(["one", "two"]) == {"one": known, "two": None}


def test_a_refresher_answers_or_leaves_files(root):
    for sid in ("s1", "s2", "s3"):
        _written(root, sid)
    asked = []

    def elsewhere(store, session_ids, wait):
        asked.append((session_ids, wait))
        SessionStore(root).conversation_facts("s1")
        return {"s2": {"preview": "given"}}

    facts.set_facts_refresher(elsewhere)
    store = SessionStore(root)
    answer = store.facts_for(["s1", "s2", "s3"], wait=60)
    assert asked == [(["s1", "s2", "s3"], facts.MAX_WAIT_SECONDS)]
    assert answer == {"s1": _from_the_files(root, "s1"), "s2": {"preview": "given"}, "s3": None}
    assert store.facts_for(["s2"], wait=0) == {"s2": None} and len(asked) == 1


def test_a_row_made_from_the_logs_takes_its_preview_from_the_facts(root, monkeypatch):
    from openprogram.state.store.session.session_store import index

    _written(root)
    SessionStore(root).conversation_facts(SID)
    (root / ".chats-index.json").unlink()
    monkeypatch.setattr(index, "_lines_backwards", lambda _path: pytest.fail("the log was searched"))
    (row,) = SessionStore(root).list_sessions()
    assert row["preview"] == "question 1"


def test_a_thousand_stored_facts_are_read_at_once(root):
    _written(root, "s0", turns=4)
    SessionStore(root).conversation_facts("s0")
    folder = _folder(root, "s0")
    ids = [f"s{i}" for i in range(1000)]
    for sid in ids[1:]:
        shutil.copytree(folder, folder.parent / sid)
    store = SessionStore(root, read_only=True)
    store.facts_for(ids, wait=0)
    took = []
    for _ in range(5):
        began = time.perf_counter()
        read = store.facts_for(ids, wait=0)
        took.append(time.perf_counter() - began)
    assert None not in read.values()
    began = time.perf_counter()
    for _ in range(2):
        for sid in ids:
            (folder.parent / sid / "main.jsonl").open("rb").close()
    opened = time.perf_counter() - began
    print(f"1,000 conversations: {min(took) * 1000:.0f} ms; to open their two files: {opened * 1000:.0f} ms")
    # The best of five; where opening a file is slow already, in proportion to it.
    assert min(took) < max(0.150, 5 * opened)


# The turns memory may still write


def _messages() -> list[dict]:
    """One message of every kind the rule tells apart."""
    from openprogram.state.authority import runtime_authority

    kinds = {
        "plain": {}, "reply": {"role": "assistant"}, "call": {"role": "tool"}, "blank": {"content": "  "},
        "blocks": {"content": [{"type": "text", "text": "words"}]}, "imported": {"source": "import"},
        "agent": {"agent_id": "main"}, "report": {"agent_id": "main", "always_on_report": "r1"},
        "stamped": {"memory_policy": {"agent_id": "main", "epoch": 1}}, "bad stamp": {"memory_policy": "x"},
        "nested stamp": {"metadata": {"memory_policy": {}}},
        "marked": {waiting_turns.WRITTEN_NODE_MARKER: "here"},
        "marked elsewhere": {waiting_turns.WRITTEN_NODE_MARKER: "there"},
        "reminder": {"automation": "reminder"},
        "scheduled": {"source": "scheduler"},
        "delivery": {"message_origin": "agent_delivery"},
        "agent": {"origin": "agent"},
        "runtime": runtime_authority(OWNER, "hook_continue"), "runtime row": {"display": "runtime"},
        "guest": {**OWNER, "speaker_kind": "external", "authority_tier": "guest"},
    }
    return [{"id": name, "role": "user", "content": "words", **OWNER, **fields} for name, fields in kinds.items()]


@pytest.mark.parametrize("message", _messages(), ids=lambda message: message["id"])
def test_a_group_counts_what_the_writer_reads(message, monkeypatch):
    """The stored part and the live part of the rule together are the writer's rule."""
    from openprogram.state.memory.management import config

    settings = SimpleNamespace(writer_imported_sessions=True)
    monkeypatch.setattr(config, "load_memory_config", lambda: settings)
    monkeypatch.setattr(writing, "load_memory_config", lambda: settings)
    try:
        citable = message["role"] in ("user", "assistant") and chat_references.citable(message)
        citable = citable and not chat_references.is_runtime_turn(message) and message["content"] != "  "
    except policy.MemoryPolicyError:
        citable = None
    groups = json.loads(json.dumps(waiting_turns.waiting_groups([[message]])))
    count = waiting_turns.waiting_counts({"s": groups}, None)["s"]
    assert count == (None if citable is None else int(citable))
    if citable:
        assert len(writing._records("s", [message])) == 1


def test_the_settings_are_applied_when_the_number_is_asked_for(monkeypatch):
    from openprogram.state.memory.management import config

    rows = [
        {"id": "u1", "role": "user", "content": "x", waiting_turns.WRITTEN_NODE_MARKER: "here"},
        {"id": "a1", "role": "assistant", "content": "x", "agent_id": "one"},
        {"id": "u2", "role": "user", "content": "x", "agent_id": "one"},
        {"id": "u3", "role": "user", "content": "x", "source": "import"},
    ]
    groups = waiting_turns.waiting_groups([rows, rows[:2]])
    assert [group[3] for group in groups] == [1, 2, 1]
    settings = SimpleNamespace(writer_imported_sessions=False)
    monkeypatch.setattr(config, "load_memory_config", lambda: settings)
    asked: list[dict] = []
    allowed = {"one": True}
    monkeypatch.setattr(waiting_turns, "source_matches_execution",
                        lambda fields: asked.append(fields) or allowed.get(fields.get("agent_id"), True))
    count = waiting_turns.waiting_counts
    assert count({"s": groups, "t": groups, "u": None}, "here") == {"s": 2, "t": 2, "u": None}
    assert asked == [{"agent_id": "one"}]  # Once for both conversations.
    assert count({"s": groups}, "elsewhere") == {"s": 3}
    settings.writer_imported_sessions = True
    assert count({"s": groups}, "here") == {"s": 3}
    allowed["one"] = False
    assert count({"s": groups}, "here") == {"s": 1}

    def unreadable(_fields):
        raise policy.MemoryPolicyError("the Agent's setting cannot be read")

    monkeypatch.setattr(waiting_turns, "source_matches_execution", unreadable)
    assert count({"s": groups}, "here") == {"s": None}


def test_a_turn_that_names_no_speaker_makes_the_number_unknown():
    unnamed = {"id": "u1", "role": "user", "content": "x", authority.MESSAGE_SCHEMA_FIELD: 1}
    groups = waiting_turns.waiting_groups([[{"id": "u0", "role": "user", "content": "x"}, unnamed]])
    assert waiting_turns.waiting_counts({"s": groups}, None) == {"s": None}
    with pytest.raises(ValueError, match="requires authority"):
        writing._records("s", [unnamed])


def test_the_number_is_the_writers_for_a_whole_conversation(root):
    from tests.support.waiting_turns import counted_from_the_messages

    _written(root, turns=3)
    store = SessionStore(root)
    store.append_message(SID, _reply("other", "another", "u1"))
    store.append_message(SID, _user("task", "run it", "a2", source="scheduler"))
    store.append_message(SID, _reply("task_a", "ran", "task"))
    store.merge_node_metadata(SID, "u0", {waiting_turns.WRITTEN_NODE_MARKER: "here"})
    groups = {sid: known["memory"] for sid, known in store.facts_for([SID]).items()}
    assert waiting_turns.waiting_counts(groups, None) == counted_from_the_messages(store, None)


# The rule and its version

#: Everything the values are made by. A name is a function, or a table one reads.
#: The fold itself is not here: ``_CHECKPOINT_VERSION`` stands for it.
DEFINED_BY = (
    facts.compute_facts, facts.written_by_a_person, facts.last_person_at, preview.message_preview,
    branches.branch_nodes, branches.branch_rows, branches.live_heads, branch_config.branch_record,
    branch_config._live_at, branch_config._as_record, _message_adapter._node_to_msg, nodes.call_as_read,
    nodes.is_spawn_branch_root, memory_index.SessionMemoryIndex.rebuild, memory_index.SessionMemoryIndex.append,
    memory_index.SessionMemoryIndex.take_meta, memory_index.SessionMemoryIndex.get_branch,
    memory_index.SessionMemoryIndex._conversation_head, memory_index._continues_chat,
    messages._is_conversation_node, shared._is_hidden_context_node, shared._is_first_conv_node, shared._node_caller,
    shared._node_conv_predecessor, SessionStore._read_merged_in_commits, commit_store.list_commits, text_clip.shorten,
    waiting_turns.waiting_groups, waiting_turns.turn_source, waiting_turns.text_of, waiting_turns.scheduled_branch,
    waiting_turns.current_marker, waiting_turns.source_version,
    waiting_turns._policy_key, policy.node_policy, chat_references.is_runtime_turn, authority.unwrap_owner_input,
    authority.normalize_authority, authority.is_legacy_message, authority.has_capability,
)
TABLES = {"capabilities": {tier: sorted(names) for tier, names in authority.TIER_CAPABILITIES.items()},
          "runtime_sources": sorted(chat_references.RUNTIME_SOURCES),
          "names": [waiting_turns.WRITTEN_NODE_MARKER, waiting_turns.WRITTEN_SOURCE_VERSION,
                    waiting_turns.IMPORTED_SOURCE, branches.LINE_FACTS]}

#: ``FACTS_VERSION`` → the digest of what it was made by.
RECORDED = {1: "84a91e45ede455cc", 2: "0a2621bcb0fd1d23"}


def _code(function) -> str:
    """The function without its comments and docstring, which change no value."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and ast.get_docstring(node) is not None:
            node.body = body[1:] or [ast.Pass()]
    return ast.unparse(tree)


def test_a_change_of_the_rule_raises_its_version():
    digest = hashlib.sha256("\n".join(
        [*map(_code, DEFINED_BY), json.dumps(TABLES, sort_keys=True)]).encode()).hexdigest()[:16]
    assert RECORDED.get(facts.FACTS_VERSION) == digest, (
        "a function the stored facts are made by changed. If it can answer differently, raise FACTS_VERSION "
        f"(session_store/facts.py). Then record {facts.FACTS_VERSION}: {digest!r} for the version in force; "
        "never change the digest of a version that was released with other answers.")
