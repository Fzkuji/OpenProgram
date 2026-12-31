"""The values kept beside a conversation that need its messages (``facts.json``).

One rule is tested from every side: an accepted file says what the conversation's
record says now. The expected values come from a copy of the record, read by a
store that has never seen it.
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
import sqlite3
import time
from collections import OrderedDict
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.runtime.permissions.authority import owner_authority
from openprogram.state import authority
from openprogram.state.memory import chat_references, policy, waiting_turns, writing
from openprogram.state.messages import failure_text
from openprogram.state.store.record import close_all, copy as copy_record
from openprogram.state.store.record.database import close_below
from openprogram.state.store.session import _message_adapter, branch_config, conversation, nodes, record_form
from openprogram.state.store.session.reading import text_clip
from openprogram.state.store.session.session_store import SessionStore, branches, facts, messages, preview, shared
from openprogram.state.store.snapshot.checkpoint import CheckpointStore
from tests.support.rewinds import note_rewind
from tests.support.run_rows import write_run_rows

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
    select = conversation.Conversation._select
    monkeypatch.setattr(conversation.Conversation, "_select", lambda of, *asked: (
        (read and read[-1] == of.session_id) or read.append(of.session_id)) and None or select(of, *asked))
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
    return _folder(root, sid) / facts.FACTS_FILE


def _from_the_files(root: Path, sid: str = SID) -> dict | None:
    """The facts of a copy of the record, in a store that never saw it."""
    where = root.parent / "copy"
    close_below(where)      # Windows removes no folder with an open file
    shutil.rmtree(where, ignore_errors=True)
    there = SessionStore(where)
    target = there._session_dir(sid)
    target.mkdir(parents=True)
    source = SessionStore(root, read_only=True)._open(sid)[0]
    copy_record(source.record, target / "record.sqlite")
    store = SessionStore(where, read_only=True)
    pair = store._open(sid)
    return None if pair is None else facts.compute_facts(pair[1], sid)


def _stop_a_rewind(folder: Path) -> None:
    """A process that was killed in a rewind: it still stands as one that writes this conversation."""
    killed = SessionStore(folder.parents[1])
    with killed._opened_for_write(folder.name):
        note_rewind(folder, expected_head_id="a2", target_head_id="a1", target_msg_id="u2")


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
    # Active-branch-only ingestion counts turns on head ("later"), excluding sibling fork "a1".
    assert answer["memory"] == [[None, False, {"agent_id": None}, 4]]


def test_what_is_said_to_live_control_is_a_persons_word():
    said = {"role": "user", "content": "open notes", "automation": "live_control"}
    assert facts.written_by_a_person(said) and not facts.written_by_a_person({**said, "display": "runtime"})
    assert not facts.written_by_a_person({**said, "automation": "reminder"})


def test_no_conversation_and_a_draft(root):
    store = SessionStore(root)
    assert store.conversation_facts("none") is None and store.conversation_facts("../x") is None
    store.create_session("draft", "main")
    assert store.conversation_facts("draft") == {"preview": "", "last_person_at": 0.0, "branches": [], "memory": []}


def test_a_broken_chain_is_unknown_and_not_a_smaller_number(root, monkeypatch):
    _written(root)
    store = SessionStore(root)
    store.update_node(SID, "a0", predecessor=None)  # As older versions could leave a reply.
    _log, idx = store._open(SID)
    answer = facts.compute_facts(idx, SID)
    assert answer["last_person_at"] is None and answer["memory"] is None and answer["preview"] == "question 1"
    row = next(row for row in answer["branches"] if row["head_msg_id"] == "a1")
    assert [row[name] for name in branches.LINE_FACTS] == [None, None, None]


# When a file holds


def test_branch_list_without_facts_reads_the_edges_once(root, monkeypatch):
    _written(root, turns=12)
    _file(root).unlink(missing_ok=True)
    store = SessionStore(root, read_only=True)
    reads = []
    after = conversation.Conversation._after

    def tracked(self, node_id, edge):
        reads.append((node_id, edge))
        return after(self, node_id, edge)

    monkeypatch.setattr(conversation.Conversation, "_after", tracked)
    with closing(store):
        assert [row["head_msg_id"] for row in store.list_branches(SID)] == ["a11"]
    assert not reads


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
    assert folds == []


@pytest.mark.parametrize("change", [
    lambda store: store.update_session(SID, title="second title"),
    lambda store: store.update_session(SID, unread=True),
    lambda store: write_run_rows(store, SID, [("executions", {"execution_id": "e", "status": "running"})]),
], ids=["renamed", "read marker", "a run's line"])
def test_what_no_value_depends_on_costs_no_fold(root, folds, change):
    _written(root)
    before = SessionStore(root).conversation_facts(SID)
    writer = SessionStore(root)
    stamp = writer.stamp_of(SID)
    change(writer)
    assert writer.stamp_of(SID) > stamp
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


def test_a_merge_into_one_reply_is_noticed(root):
    _written(root)
    writer = SessionStore(root)
    writer.append_message(SID, _reply("other", "another", "u1"))
    assert len(SessionStore(root).conversation_facts(SID)["branches"]) == 2
    writer.mark_merged(SID, ["other"], reply_id="a1", merged_from=[{"session_id": SID, "head_id": "other"}])
    writer.close()
    store = SessionStore(root)
    assert store.facts_for([SID], wait=0) == {SID: None}
    assert [row["head_msg_id"] for row in store.conversation_facts(SID)["branches"]] == ["a1"]
    assert SessionStore(root).facts_for([SID], wait=0)[SID] == _from_the_files(root)


def _cut(path):
    path.write_bytes(path.read_bytes()[:-9])


def _change_a_count(path):
    raw = path.read_bytes()
    assert b'"messages":4' in raw
    path.write_bytes(raw.replace(b'"messages":4', b'"messages":5'))


def _of_another_version(path):
    content = json.loads(path.read_bytes())
    content.pop("crc")
    content["version"] += 1
    content["facts"]["preview"] = "of another rule"
    content["crc"] = facts.crc32(facts.dumps(content).encode())
    path.write_text(facts.dumps(content))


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


def test_a_record_put_back_from_a_backup_makes_the_file_stale(root, tmp_path):
    """Its stamp is an older one, and a number is not newer because it is larger."""
    from openprogram.state.store.record import put_in_place

    _written(root)
    store = SessionStore(root)
    copy_record(store._open(SID)[0].record, tmp_path / "backup")
    store.append_message(SID, _user("u9", "one more", "a1"))
    assert store.conversation_facts(SID)["preview"] == "one more"
    close_all()
    put_in_place(tmp_path / "backup", _folder(root) / "record.sqlite")
    store = SessionStore(root)
    assert store.conversation_facts(SID) == _from_the_files(root)
    assert store.conversation_facts(SID)["preview"] == "question 1"


def test_an_unfinished_rewind_is_finished_before_any_fact(root, tmp_path):
    _written(root, turns=3)
    SessionStore(root).conversation_facts(SID)
    _stop_a_rewind(_folder(root))
    store = SessionStore(root)
    known = store.facts_for([SID], wait=0)[SID]
    assert not CheckpointStore(_folder(root)).has_unfinished_rewind()
    assert known in (None, _from_the_files(root))
    assert store.conversation_facts(SID) == _from_the_files(root)


# Who writes it


def test_a_change_while_the_messages_are_read_leaves_no_file_that_holds(root, monkeypatch):
    """The stamp in the file is the one before the reading, so the next reader works them out again."""
    _written(root)
    other, compute = SessionStore(root), facts.compute_facts

    def then_moved(*args):
        found = compute(*args)
        monkeypatch.setattr(facts, "compute_facts", compute)
        other.append_message(SID, _user("u9", "one more", "a1"))
        return found

    monkeypatch.setattr(facts, "compute_facts", then_moved)
    store = SessionStore(root)
    assert store.conversation_facts(SID)["preview"] == "question 1"
    assert store.facts_for([SID], wait=0) == {SID: None}
    assert store.conversation_facts(SID) == _from_the_files(root)


@pytest.mark.parametrize("seed", range(6))
def test_after_every_change_the_facts_are_those_of_the_files(root, seed):
    """Changes from two stores in a random order.

    Both and one that only reads the stored file are asked after each; the last may not know.
    """
    from openprogram.runtime.conversation.rewinds.rewind import plan_rewind, rewind_to

    pick = random.Random(seed)
    _written(root)
    held, second = SessionStore(root), SessionStore(root)
    shared._default_store = held
    held.ensure_branch_config(SID)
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

        change = pick.choice([message, message, patch, stream, delete, branch, merge, archive, rewind, marked, rename])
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


def test_a_thousand_stored_facts_are_read_at_once(root):
    _written(root, "s0", turns=4)
    SessionStore(root).conversation_facts("s0")
    folder = _folder(root, "s0")
    close_all()
    ids = [f"s{i}" for i in range(1000)]
    for sid in ids[1:]:
        shutil.copytree(folder, folder.parent / sid)
        with closing(sqlite3.connect(folder.parent / sid / "record.sqlite")) as copied, copied:
            copied.execute("PRAGMA synchronous=OFF")    # two flushes of the drive for each copy, which nothing here needs
            copied.execute("UPDATE item SET value=? WHERE space='field' AND key='id'", (json.dumps(sid),))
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
            (folder.parent / sid / "record.sqlite").open("rb").close()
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
DEFINED_BY = (
    facts.compute_facts, facts.last_text, failure_text.words_of, failure_text.headline, facts.written_by_a_person, facts.last_person_at, preview.message_preview,
    branches.branch_nodes, branches.branch_rows, branches.live_heads, branch_config.branch_record,
    branch_config._live_at, branch_config._as_record, _message_adapter._node_to_msg, nodes.call_as_read,
    nodes.is_spawn_branch_root, conversation.Conversation.get_branch, conversation.Conversation.read_meta,
    conversation.Conversation.head_id.fget, conversation.Conversation.all_nodes,
    conversation.Conversation.is_first_message, record_form.call_of_row, record_form.fields_of, record_form.RecordSource,
    messages._is_conversation_node, shared._is_hidden_context_node, shared._node_caller,
    shared._node_conv_predecessor, text_clip.shorten,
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
RECORDED = {1: "84a91e45ede455cc", 2: "0a2621bcb0fd1d23", 3: "09027a091660bbf6", 4: "869fa2dc64d1af5b",
            5: "b82db85d6ab2c387", 6: "27d7d619426e0313", 7: "7ed7564ef0c5f4d8", 8: "998ef2f56a28b0f1",
            9: "a37f972590d05ab5"}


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
