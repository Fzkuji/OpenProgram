"""Queryable status for the background memory writer."""
from __future__ import annotations

import atexit
import json
import sys
import threading
import time
from datetime import datetime
from types import SimpleNamespace

import pytest

from openprogram.state.memory.backend import MemoryWriteFailureCode


def _close_store(store) -> None:
    store._flush_index()
    atexit.unregister(store._flush_index)


@pytest.fixture
def environment(tmp_path, monkeypatch):
    import openprogram.state.paths as paths
    from openprogram.runtime.context.session_database import SessionDB
    from openprogram.state.memory import set_backend, store

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "state")
    db = SessionDB(tmp_path / "sessions")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    try:
        yield db, store.ensure()
    finally:
        set_backend(None)
        _close_store(db)


def _append(db, session_id: str, node_id: str, predecessor: str | None = None,
            *, role: str = "user", content: str | None = None, **metadata):
    from openprogram.runtime.permissions.authority import local_owner_authority

    message = {
        "id": node_id,
        "role": role,
        "content": content if content is not None else node_id,
        **local_owner_authority(),
        **metadata,
    }
    if predecessor is not None:
        message["predecessor"] = predecessor
    db.append_message(session_id, message)


def test_status_counts_all_eligible_unmarked_session_turns_read_only(
    environment, monkeypatch,
):
    from openprogram.state.memory import store
    from openprogram.state.memory.management.transaction import (
        workspace_revision,
    )
    from openprogram.state.memory.retrieval import inspect
    from openprogram.state.memory import writing

    db, root = environment
    _append(db, "one", "u1")
    _append(db, "one", "a1", "u1", role="assistant")
    _append(db, "two", "u2")
    _append(db, "two", "runtime", "u2", display="runtime")
    db.merge_node_metadata("one", "u1", {
        writing.WRITTEN_NODE_MARKER: store.workspace_id(),
    })
    before_rows = {
        sid: db.get_messages(sid) for sid in ("one", "two")
    }
    before_revision = workspace_revision(root)
    monkeypatch.setattr(
        writing, "_agent",
        lambda *_a, **_kw: pytest.fail("status must not create a writer agent"),
    )

    result = inspect.status(root)

    assert result["writer"] == {
        "last_outcome": None,
        "last_success_at": None,
        "last_failure": None,
        "pending_turns": 2,
    }
    assert {sid: db.get_messages(sid) for sid in ("one", "two")} == before_rows
    assert workspace_revision(root) == before_revision


def test_success_and_per_turn_failure_are_persisted_without_sensitive_text(
    environment, monkeypatch,
):
    from openprogram.runtime.conversation import turn_runtime as dispatcher
    from openprogram.state.memory import store
    from openprogram.state.memory import writing
    from openprogram.state.memory.management.transaction import (
        workspace_revision,
    )
    from openprogram.state.memory.retrieval import inspect

    db, root = environment
    _append(db, "written", "u1", content="remember this")
    monkeypatch.setattr(writing, "_counter", lambda: len)
    monkeypatch.setattr(writing, "_agent", lambda *_a, **_kw: object())
    monkeypatch.setattr(writing, "organize_topics", lambda *_a, **_kw: [])
    monkeypatch.setattr(writing, "extract_facts", lambda *_a, **_kw: None)
    monkeypatch.setattr(writing, "_run_agent", lambda *_a, **_kw: [{
        "tool": "commit", "status": "ok",
        "topic_paths": ["topics/note.md"],
    }])

    assert writing.write_session(
        "written", db.get_branch("written"), token_threshold=1, force=True,
    ) is True
    after_success = inspect.status(root)
    stamp = after_success["writer"]["last_success_at"]
    assert datetime.fromisoformat(stamp).tzinfo is not None
    assert after_success["writer"]["pending_turns"] == 0

    revision = workspace_revision(root)
    secret = "private prompt text api_key=sk-must-not-be-stored"
    failure = SimpleNamespace(
        reason=secret,
        retryable=True,
        reason_code=MemoryWriteFailureCode.MODEL_TRANSPORT,
    )
    monkeypatch.setattr(
        "openprogram.state.memory.get_backend",
        lambda: type("UnavailableProvider", (), {
            "write": lambda self, **_kwargs: failure,
        })(),
    )
    dispatcher._memory_write("written")

    result = inspect.status(root)
    assert result["writer"]["last_success_at"] == stamp
    assert (
        result["writer"]["last_failure"]["reason_code"]
        == MemoryWriteFailureCode.MODEL_TRANSPORT
    )
    assert result["writer"]["last_failure"]["retryable"] is True
    status_path = store.state_dir() / "writer-status.json"
    serialized = status_path.read_text(encoding="utf-8")
    assert secret not in serialized
    assert "sk-must-not-be-stored" not in serialized
    assert list(status_path.parent.glob("writer-status.json.*.tmp")) == []
    assert workspace_revision(root) == revision


def test_failure_before_agent_creation_is_reported_by_per_turn_path(
    environment, monkeypatch,
):
    from openprogram.runtime.conversation import turn_runtime as dispatcher
    from openprogram.state.memory import store
    from openprogram.state.memory import writing
    from openprogram.state.memory.local_backend import LocalMemoryBackend
    from openprogram.state.memory.retrieval import inspect

    db, root = environment
    private_turn = "private conversation body " + "x" * 17_000
    _append(db, "agent-error", "u1", content=private_turn)
    monkeypatch.setattr(writing, "_counter", lambda: len)

    def fail_before_agent():
        raise RuntimeError(
            "prompt=" + private_turn + " credential=sk-private-credential"
        )

    monkeypatch.setattr(writing, "_agent", lambda *_a, **_kw: fail_before_agent())
    monkeypatch.setattr(
        "openprogram.state.memory.get_backend", lambda: LocalMemoryBackend(),
    )

    writing.note_compacted("agent-error")
    dispatcher._memory_write("agent-error")

    writer = inspect.status(root)["writer"]
    assert writer["last_failure"] == {
        "at": writer["last_failure"]["at"],
        "reason_code": MemoryWriteFailureCode.WRITER_FAILURE_UNKNOWN,
        "retryable": False,
    }
    serialized = (store.state_dir() / "writer-status.json").read_text(
        encoding="utf-8"
    )
    assert private_turn not in serialized
    assert "sk-private-credential" not in serialized
    assert writer["pending_turns"] == 1
    assert db.get_branch("agent-error")[0].get(writing.WRITTEN_NODE_MARKER) is None


def test_idle_watcher_records_retryable_failure(environment, monkeypatch):
    from openprogram.state.memory.session_watcher import _process_session
    from openprogram.state.memory.retrieval import inspect

    db, root = environment
    _append(db, "idle", "u1")
    left = SimpleNamespace(
        reason="model temporarily unavailable", retryable=True,
        reason_code=None,
    )
    monkeypatch.setattr(
        "openprogram.state.memory.get_backend",
        lambda: type("IdleProvider", (), {
            "write": lambda self, *args, **kwargs: left,
        })(),
    )

    assert _process_session("idle", db.get_branch("idle")) is left
    failure = inspect.status(root)["writer"]["last_failure"]
    assert failure["reason_code"] == MemoryWriteFailureCode.WRITER_FAILURE_UNKNOWN
    assert failure["retryable"] is True


@pytest.mark.parametrize("entrypoint", ["per-turn", "idle"])
def test_status_root_failure_never_escapes_memory_hooks(
    environment, monkeypatch, entrypoint,
):
    from openprogram.runtime.conversation import turn_runtime as dispatcher
    from openprogram.state.memory import store
    from openprogram.state.memory.session_watcher import _process_session

    db, _root = environment
    _append(db, "status-io", "u1")
    left = SimpleNamespace(
        reason="details stay outside status",
        retryable=False,
        reason_code=MemoryWriteFailureCode.MODEL_TRANSPORT,
    )
    monkeypatch.setattr(
        "openprogram.state.memory.get_backend",
        lambda: type("FailingProvider", (), {
            "write": lambda self, *args, **kwargs: left,
        })(),
    )

    def inaccessible_root():
        raise OSError("state directory is read-only")

    monkeypatch.setattr(store, "root", inaccessible_root)
    if entrypoint == "per-turn":
        assert dispatcher._memory_write("status-io") is None
    else:
        assert _process_session("status-io", db.get_branch("status-io")) is left


def test_status_store_failure_never_changes_per_turn_return(
    environment, monkeypatch,
):
    from openprogram.runtime.conversation import turn_runtime as dispatcher
    from openprogram.state.memory.runtime import writer_status

    _db, _root = environment
    left = SimpleNamespace(
        reason="details stay outside status",
        retryable=True,
        reason_code=MemoryWriteFailureCode.MODEL_TRANSPORT,
    )
    monkeypatch.setattr(
        "openprogram.state.memory.get_backend",
        lambda: type("FailingProvider", (), {
            "write": lambda self, **kwargs: left,
        })(),
    )
    monkeypatch.setattr(
        writer_status._WriterStatusStore,
        "record_failure",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("status down")),
    )

    assert dispatcher._memory_write("status-store-error") is None


def test_concurrent_success_and_failure_preserve_both_fields(
    environment, monkeypatch,
):
    from openprogram.state.memory.runtime import writer_status

    _db, root = environment
    original_load = writer_status._WriterStatusStore.load

    def slow_load(self):
        payload = original_load(self)
        time.sleep(0.05)
        return payload

    monkeypatch.setattr(writer_status._WriterStatusStore, "load", slow_load)
    start = threading.Barrier(3)
    threads = [
        threading.Thread(
            target=lambda: (
                start.wait(), writer_status.record_success(root)
            ),
        ),
        threading.Thread(
            target=lambda: (
                start.wait(), writer_status.record_failure(
                    root, MemoryWriteFailureCode.MODEL_TRANSPORT, retryable=True,
                )
            ),
        ),
    ]
    for thread in threads:
        thread.start()
    start.wait()
    for thread in threads:
        thread.join(timeout=30)
        assert not thread.is_alive()

    result = writer_status._WriterStatusStore(root).load()
    assert result["last_success_at"] is not None
    assert result["last_failure"] is not None
    assert (
        result["last_failure"]["reason_code"]
        == MemoryWriteFailureCode.MODEL_TRANSPORT
    )
    assert result["last_failure"]["retryable"] is True


def test_memory_get_overview_exposes_the_same_writer_contract(environment):
    from openprogram.programs.tools.knowledge.memory import memory as memory_tools

    _db, _root = environment
    overview = memory_tools.memory_get()
    line = next(row for row in overview.splitlines() if row.startswith("writer: "))
    assert json.loads(line[len("writer: "):]) == {
        "last_outcome": None,
        "last_success_at": None,
        "last_failure": None,
        "pending_turns": 0,
    }


def test_cli_memory_status_exposes_the_same_writer_contract(
    environment, monkeypatch, capsys,
):
    from openprogram.interfaces.cli import application as cli

    _db, _root = environment
    monkeypatch.setattr(sys, "argv", ["openprogram", "memory", "status"])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code == 0
    output = capsys.readouterr().out
    result = json.loads(output[output.index("{"):])
    assert result["writer"] == {
        "last_outcome": None,
        "last_success_at": None,
        "last_failure": None,
        "pending_turns": 0,
    }


def test_persisted_status_carries_a_schema_version(environment):
    from openprogram.state.memory.runtime import writer_status

    _db, root = environment
    writer_status.record_failure(root, MemoryWriteFailureCode.MODEL_TRANSPORT, retryable=True)
    path = writer_status.runtime_dir(root) / writer_status.STATUS_FILE
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["version"] == writer_status.STATUS_SCHEMA_VERSION
    assert payload["last_outcome"] == "failure"

    # A file from another schema version is not half-interpreted.
    path.write_text(
        json.dumps({**payload, "version": 999}), encoding="utf-8",
    )
    assert writer_status._WriterStatusStore(root).load() == {
        "last_outcome": None,
        "last_success_at": None,
        "last_failure": None,
    }


def test_last_outcome_orders_two_writes_inside_one_timestamp(
    environment, monkeypatch,
):
    from openprogram.state.memory.runtime import writer_status

    _db, root = environment
    monkeypatch.setattr(
        writer_status, "_now", lambda: "2026-08-11T00:00:00+00:00",
    )
    writer_status.record_failure(root, MemoryWriteFailureCode.MODEL_TRANSPORT, retryable=True)
    writer_status.record_success(root)
    assert writer_status._WriterStatusStore(root).load()["last_outcome"] == (
        "success"
    )
    writer_status.record_failure(root, "COMMIT_REJECTED", retryable=False)
    stored = writer_status._WriterStatusStore(root).load()
    assert stored["last_outcome"] == "failure"
    assert stored["last_success_at"] == "2026-08-11T00:00:00+00:00"


# The number of waiting turns


@pytest.fixture
def opened(monkeypatch) -> list[str]:
    """The conversations whose messages were read, in order."""
    from openprogram.state.store.session.files.session_log import SessionLog

    read: list[str] = []
    list_history = SessionLog.list_history
    monkeypatch.setattr(SessionLog, "list_history", lambda log: read.append(log.path.name) or list_history(log))
    return read


@pytest.fixture
def refresher():
    """Installs what brings facts up to date; the default one again afterwards."""
    from openprogram.state.store.session.session_store.facts import set_facts_refresher

    yield set_facts_refresher
    set_facts_refresher(None)


def _another(db):
    """The store of another process on the same files."""
    from openprogram.state.store import SessionStore

    db._flush_index()
    return SessionStore(db.root_path)


def _count(root, store) -> tuple[int | None, int]:
    from openprogram.state.memory.runtime import writer_status

    return writer_status.pending_turn_count(root, session_store=store)


def _every_kind_of_turn(db) -> None:
    """Conversations with everything that decides whether a turn is counted."""
    from openprogram.state.memory.writing import WRITTEN_NODE_MARKER

    # Three branches on a shared beginning, one of them archived.
    _append(db, "branches", "u1")
    _append(db, "branches", "a1", "u1", role="assistant")
    for name in ("left", "right", "retired"):
        _append(db, "branches", name, "a1")
    db.set_branch_name("branches", "retired", "done")
    db.set_branch_meta("branches", "retired", archived=True)
    # A branch that ends in a scheduled run, and one the owner replied on:
    # the reply counts, the scheduler's own prompt does not.
    _append(db, "scheduled", "s1")
    _append(db, "scheduled", "task", "s1", source="scheduler")
    _append(db, "scheduled", "task_a", "task", role="assistant")
    _append(db, "scheduled", "task2", "s1", source="scheduler")
    _append(db, "scheduled", "reply", "task2")
    # Deleted turns.
    for name, before in (("d1", None), ("d2", "d1"), ("d3", "d2")):
        _append(db, "deleted", name, before)
    db.delete_nodes("deleted", ["d3"])
    # A speaker whose words may not become memory, and the runtime's own turns.
    _append(db, "speakers", "p1")
    _append(db, "speakers", "p2", "p1", speaker_kind="external", authority_tier="paired")
    _append(db, "speakers", "p3", "p2", display="runtime")
    _append(db, "speakers", "p4", "p3", content="  ")
    # Another tool's history, continued here.
    _append(db, "imported", "i1", source="import")
    _append(db, "imported", "i2", "i1", role="assistant", source="import")
    _append(db, "imported", "i3", "i2")
    # Written by this workspace, by another one and by none; archived whole.
    for name, before, marker in (("w1", None, "w-00000001"), ("w2", "w1", "w-00000002"), ("w3", "w2", None)):
        _append(db, "written", name, before, **({WRITTEN_NODE_MARKER: marker} if marker else {}))
    db.set_archived("written", True)
    db.create_session("draft", "main")


@pytest.mark.parametrize("imported", [False, True])
@pytest.mark.parametrize("workspace, left", [("w-00000001", 2), ("w-00000002", 2), (None, 3)])
def test_the_number_is_the_one_counted_from_the_messages(
    environment, monkeypatch, opened, workspace, left, imported,
):
    from openprogram.state.memory.workspace_layout import ensure_runtime_dir
    from openprogram.state import authority
    from tests.support.waiting_turns import counted_from_the_messages

    db, root = environment
    # Every tier may append today; the table is what denies one.
    monkeypatch.setitem(authority.TIER_CAPABILITIES, "paired", frozenset({"reply"}))
    monkeypatch.setattr("openprogram.state.user.config.read_config",
                        lambda: {"memory": {"writer": {"imported_sessions": imported}}})
    _every_kind_of_turn(db)
    if workspace:
        (ensure_runtime_dir(root) / "workspace-id").write_text(workspace)
    counted = counted_from_the_messages(db, workspace)
    assert counted == {"branches": 4, "scheduled": 2, "deleted": 2, "speakers": 1,
                       "imported": 3 if imported else 1, "written": left, "draft": 0}
    db.close()
    first = _another(db)
    assert _count(root, first) == (sum(counted.values()), 0)

    # The facts are beside the logs now: another process reads those alone.
    opened.clear()
    second = _another(db)
    assert _count(root, second) == (sum(counted.values()), 0)
    assert opened == [] and second.in_memory() == set()


def test_an_agents_memory_setting_changes_the_number_without_a_write(environment, monkeypatch, opened):
    from openprogram.runtime.agent_registry import manager

    db, root = environment
    agent = SimpleNamespace(id="scout", memory=None, memory_policy_epoch=0, created_at=0)
    monkeypatch.setattr(manager, "get", lambda agent_id: agent if agent_id == "scout" else None)
    _append(db, "one", "u1", agent_id="scout")
    _append(db, "one", "u2", "u1")
    db.close()
    store = _another(db)
    assert _count(root, store) == (2, 0)
    files = {path: path.read_bytes() for path in db.root_path.rglob("*.json*")}
    opened.clear()
    for mode, number in (("off", 1), ("read_write", 2), ("read_only", 1)):
        agent.memory = {"mode": mode, "read_spaces": ["global"], "write_space": "global"}
        assert _count(root, store) == (number, 0), mode
    assert opened == [] and files == {path: path.read_bytes() for path in db.root_path.rglob("*.json*")}


def test_the_number_is_null_until_every_conversation_was_worked_out_once(environment, monkeypatch, refresher):
    from openprogram.state.memory.runtime import writer_status

    db, root = environment
    monkeypatch.setattr(writer_status, "time", SimpleNamespace(monotonic=lambda: now))
    now = 1000.0
    for sid in ("one", "two"):
        _append(db, sid, "u")
    store, able = _another(db), {"one"}
    refresher(lambda _store, ids, _wait: {sid: _another(db).conversation_facts(sid) for sid in ids if sid in able})
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
    shown = writer_status.status(root)
    assert shown["pending_turns"] is None and "pending_turns_unknown" not in shown
    able.add("two")
    shown = writer_status.status(root)
    assert shown["pending_turns"] == 2 and "pending_turns_unknown" not in shown
    # Afterwards a conversation that is not known in time is left out and told of.
    able.clear()
    _append(store, "three", "u")
    _append(store, "two", "v", "u")
    shown = writer_status.status(root)
    assert (shown["pending_turns"], shown["pending_turns_unknown"]) == (1, 2)


def test_a_conversation_that_cannot_be_read_does_not_hide_the_number_for_good(
    environment, monkeypatch, refresher,
):
    from openprogram.state.memory.runtime import writer_status

    db, root = environment
    monkeypatch.setattr(writer_status, "time", SimpleNamespace(monotonic=lambda: now))
    now = 1000.0
    for sid in ("one", "two"):
        _append(db, sid, "u")
    _another(db).conversation_facts("one")
    refresher(lambda *_asked: {})
    store = _another(db)
    assert _count(root, store) == (None, 1)
    now += writer_status._MISSING_SETTLED_SECONDS - 1
    assert _count(root, store) == (None, 1)
    now += 1
    assert _count(root, store) == (1, 1)


def test_the_number_stays_null_while_conversations_are_still_worked_out(environment, monkeypatch, refresher):
    """Asked rarely, one conversation at a time: the others are still to come."""
    from openprogram.state.memory.runtime import writer_status

    db, root = environment
    monkeypatch.setattr(writer_status, "time", SimpleNamespace(monotonic=lambda: now))
    now = 1000.0
    for sid in ("one", "two", "three"):
        _append(db, sid, "u")
    store = _another(db)
    refresher(lambda _store, ids, _wait: {ids[0]: _another(db).conversation_facts(ids[0])})
    for number in (None, None, 3):
        assert _count(root, store)[0] == number
        now += 10 * writer_status._MISSING_SETTLED_SECONDS


def test_a_running_conversation_does_not_hold_the_number_back_again(environment, refresher):
    db, root = environment
    for sid in ("one", "two"):
        _append(db, sid, "u")
    store, able = _another(db), "one"
    refresher(lambda _store, ids, _wait: {able: _another(db).conversation_facts(able)} if able in ids else {})
    assert _count(root, store) == (None, 1)
    able = "two"
    _append(store, "one", "v", "u")  # Behind again; both have been worked out once.
    assert _count(root, store) == (1, 1)


def test_a_turn_that_names_no_speaker_leaves_out_only_its_conversation(environment):
    from openprogram.state import authority
    from openprogram.state.memory.runtime import writer_status

    db, root = environment
    _append(db, "one", "u1")
    _append(db, "two", "u2")
    db.append_message("unnamed", {"id": "u3", "role": "user", "content": "x", authority.MESSAGE_SCHEMA_FIELD: 1})
    shown = writer_status.status(root)
    assert (shown["pending_turns"], shown["pending_turns_unknown"]) == (2, 1)


def test_callers_at_the_same_time_share_one_computation(environment, monkeypatch, refresher):
    from openprogram.state.memory.runtime import writer_status

    db, root = environment
    for sid in ("one", "two"):
        _append(db, sid, "u")
    store = _another(db)
    begun, go_on, waiting, computed = threading.Event(), threading.Event(), threading.Semaphore(0), []

    class Shared(writer_status.Future):
        def result(self, timeout=None):
            waiting.release()
            return super().result(timeout)

    def slow(_store, ids, _wait):
        computed.append(sorted(ids))
        begun.set()
        assert go_on.wait(30)
        return {sid: _another(db).conversation_facts(sid) for sid in ids}

    refresher(slow)
    monkeypatch.setattr(writer_status, "Future", Shared)
    numbers = []
    callers = [threading.Thread(target=lambda: numbers.append(_count(root, store))) for _ in range(10)]
    callers[0].start()
    assert begun.wait(30)
    for caller in callers[1:]:
        caller.start()
    try:
        assert all(waiting.acquire(timeout=30) for _ in callers[1:])
    finally:
        go_on.set()
        for caller in callers:
            caller.join(30)
    assert numbers == [(2, 0)] * 10 and computed == [["one", "two"]]


def test_a_computation_that_fails_is_not_kept(environment, monkeypatch):
    from openprogram.state.memory.runtime import writer_status

    db, root = environment
    _append(db, "one", "u")
    facts_for = db.facts_for
    monkeypatch.setattr(db, "facts_for", lambda _ids, wait: (_ for _ in ()).throw(OSError("disk")))
    assert writer_status.status(root)["pending_turns"] is None
    monkeypatch.setattr(db, "facts_for", facts_for)
    assert writer_status.status(root)["pending_turns"] == 1
