"""A conversation's executions are kept and follow only what changed."""
from __future__ import annotations

import copy
import gc
import hashlib
import random
import sys
import weakref

import pytest

from openprogram.runtime.execution.store.run_tables import RunTables
from openprogram.runtime.execution import CapabilitySet, ExecutionStore
from openprogram.runtime.execution.conversation_runs import ConversationRuns, _Callers, conversation_runs
from openprogram.runtime.execution.conversation_scope import conversation_execution_scope
from openprogram.runtime.execution.model import _json
from openprogram.runtime.execution.projections.session_executions import listed_executions
from openprogram.state.store import SessionNodeWriter
from openprogram.state.store.session.nodes import Call
from openprogram.state.store.session.session_store import SessionStore

HERE = "conversation"


@pytest.fixture
def messages(tmp_path, monkeypatch):
    database = SessionStore(tmp_path / "sessions")
    for session_id in (HERE, "elsewhere", "third"):
        database.create_session(session_id, "main")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: database)
    yield database
    database.close()


@pytest.fixture
def store(tmp_path, messages):
    store = ExecutionStore(tmp_path / "runs.sqlite3")
    store.create_revision(revision_id="r1", manifest={"entrypoint": "agent"})
    return store


def admit(store, execution_id, session_id=HERE, *, user=None, assistant=None, parent=None, caller=None):
    """``caller`` is the (session, message, node) a called Job names."""
    payload = None
    if caller is not None:
        called_from, message_id, node_id = caller
        payload = {
            "version": 1, "kind": "job_agent",
            "turn_request": {"session_id": session_id, "user_text": "run", "agent_id": "main", "source": "job",
                             "spawn_caller": node_id, "spawned_from_session": called_from},
            "job_context": {
                "parent_execution_id": parent, "run_id": "run", "branch_frontier": None,
                "caller": {"execution_id": "caller", "session_id": called_from, "msg_id": message_id, "node_id": node_id},
                "worktree_id": "w", "authority_snapshot": {}, "deferred_inbox": None,
                "chain": {"messages": 1, "generations": 1}, "relation": "owned", "origin_turn_id": message_id,
                "resource_hints": {"admission_id": "a", "budget_scope_id": "s", "effective_limits": {},
                                   "resolved_limits_snapshot": None, "caller_generations": 0},
            },
        }
    parent_run = store.get_execution(parent).run_id if parent else None
    return store.admit_execution(
        execution_id=execution_id, session_id=session_id, revision_id="r1", input_ref="i",
        input_hash=hashlib.sha256(_json(payload).encode()).hexdigest() if payload else "h",
        entrypoint="agent", trusted_actor={"subject": "u"}, config_snapshot_ref="c", capabilities=CapabilitySet(),
        user_message_id=user, assistant_message_id=assistant, parent_execution_id=parent, run_id=parent_run,
        job_agent_payload=payload)


def say(database, session_id, node_id, *, called_by=None):
    """A reply after the conversation's last message, or a call some message made."""
    edges = ({"role": "tool", "caller": called_by} if called_by
             else {"role": "llm", "predecessor": database.read_index(session_id, lambda index: index.head_id) or "ROOT"})
    SessionNodeWriter(database, session_id).append(Call(id=node_id, **edges))


def set_status(store, execution_id, status):
    with store._transaction() as tables:
        tables.update("executions", {"status": status, "status_version": lambda row: row["status_version"] + 1},
                      execution_id=execution_id)


def members(store, session_id=HERE):
    executions, parents = conversation_execution_scope(store, session_id)
    assert {item.execution_id for item in executions} == set(parents)
    return parents


def test_its_own_runs_and_everything_under_them_belong_to_it(store):
    admit(store, "turn", user="u", assistant="a")
    admit(store, "helper", parent="turn")
    admit(store, "deeper", parent="helper")
    admit(store, "stranger", "elsewhere")

    assert members(store) == {"turn": None, "helper": "turn", "deeper": "helper"}
    runs = conversation_runs(store, HERE)
    assert runs.under("turn") == ["helper", "deeper"]
    assert runs.root_of("deeper") == "turn"
    assert runs.sessions() == {HERE}


def test_a_called_job_hangs_under_the_turn_its_call_was_made_in(store, messages):
    say(messages, HERE, "a")
    say(messages, HERE, "tool", called_by="a")
    admit(store, "turn", user="u", assistant="a")
    assert members(store) == {"turn": None}

    admit(store, "job", "elsewhere", caller=(HERE, "tool", "tool"))
    admit(store, "under_job", "elsewhere", parent="job")
    admit(store, "stranger", "elsewhere")

    assert members(store) == {"turn": None, "job": "turn", "under_job": "job"}
    assert conversation_runs(store, HERE).sessions() == {HERE, "elsewhere"}


def test_a_job_called_from_a_message_not_stored_yet_is_placed_once_it_is(store, messages):
    admit(store, "turn", user="u", assistant="a")
    admit(store, "job", "elsewhere", caller=(HERE, "tool", "tool"))
    assert members(store) == {"turn": None, "job": None}

    say(messages, HERE, "a")
    say(messages, HERE, "tool", called_by="a")
    assert members(store) == {"turn": None, "job": "turn"}


def test_a_job_called_by_a_member_in_another_conversation_belongs_too(store, messages):
    say(messages, HERE, "a")
    say(messages, "elsewhere", "theirs")
    admit(store, "turn", user="u", assistant="a")
    admit(store, "helper", "elsewhere", assistant="theirs", caller=(HERE, "a", "a"))
    admit(store, "job", "third", caller=("elsewhere", "theirs", "theirs"))
    assert members(store) == {"turn": None, "helper": "turn", "job": "helper"}


def test_a_message_two_turns_answer_names_no_caller(store, messages):
    say(messages, HERE, "a")
    admit(store, "turn", assistant="a")
    admit(store, "job", "elsewhere", caller=(HERE, "a", "a"))
    assert members(store)["job"] == "turn"

    admit(store, "again", assistant="a")
    assert members(store) == {"turn": None, "again": None, "job": None}


def test_a_status_change_is_seen_and_reads_that_execution_only(store, monkeypatch):
    for number in range(5):
        admit(store, f"e{number}")
    assert len(members(store)) == 5
    assert set(conversation_runs(store, HERE).still_open()) == {f"e{number}" for number in range(5)}
    read = []
    original = store._record
    monkeypatch.setattr(conversation_runs(store, HERE), "_record",
                        lambda row: read.append(row["execution_id"]) or original(row))

    set_status(store, "e3", "completed")

    executions, _ = conversation_execution_scope(store, HERE)
    assert {item.execution_id: item.status.value for item in executions}["e3"] == "completed"
    assert "e3" not in conversation_runs(store, HERE).still_open()
    assert read == ["e3"]


def test_an_execution_that_is_gone_takes_what_hung_by_it_along(store, messages):
    say(messages, HERE, "a")
    say(messages, "elsewhere", "theirs")
    admit(store, "turn", assistant="a")
    admit(store, "helper", "elsewhere", assistant="theirs", caller=(HERE, "a", "a"))
    admit(store, "deeper", "third", caller=("elsewhere", "theirs", "theirs"))
    assert len(members(store)) == 3
    store.tables.forget_session("elsewhere")
    assert members(store) == {"turn": None}


def test_a_caller_cannot_change_the_kept_answer(store):
    admit(store, "turn")
    members(store).clear()
    assert members(store) == {"turn": None}


def test_what_is_kept_for_a_reading_of_the_tables_goes_with_it(store):
    admit(store, "turn")
    readings = []
    for _ in range(5):
        assert store.fresh_view().tables is store.tables  # No second set of tables is made for a look.
        view = copy.copy(store)
        view.tables = RunTables(store.tables.records)
        assert {item.execution_id for item in conversation_execution_scope(view, HERE)[0]} == {"turn"}
        readings.append(weakref.ref(view.tables))
        del view
    gc.collect()
    assert [reading() for reading in readings] == [None] * 5


def called_elsewhere(store, messages):
    """A turn here, and a helper it called that runs in another conversation."""
    say(messages, HERE, "a")
    admit(store, "turn", assistant="a")
    admit(store, "helper", "elsewhere", caller=(HERE, "a", "a"))


def test_a_conversation_dropped_after_the_members_were_brought_up_to_date_is_read_as_it_is_now(
        store, messages, monkeypatch):
    called_elsewhere(store, messages)
    assert members(store) == {"turn": None, "helper": "turn"}

    def then_dropped(*args):
        runs = conversation_runs(*args)
        # Another thread: the idle sweep, or a delete.
        store.tables.forget_session("elsewhere")
        return runs

    monkeypatch.setattr("openprogram.runtime.execution.projections.session_executions.conversation_runs", then_dropped)
    listed, total = listed_executions(store, HERE, newest=50)
    assert ([item.record.execution_id for item in listed], total) == (["turn"], 1)


def test_a_job_placed_while_a_member_is_dropped_is_placed_as_the_members_now_stand(store, messages, monkeypatch):
    called_elsewhere(store, messages)
    say(messages, "elsewhere", "theirs")
    assert members(store) == {"turn": None, "helper": "turn"}
    admit(store, "job", "third", caller=("elsewhere", "theirs", "theirs"))
    search = ConversationRuns._turns_above

    def while_dropped(self, caller):
        # Another thread drops the helper while this one reads messages.
        store.tables.forget_session("elsewhere")
        return search(self, caller)

    monkeypatch.setattr(ConversationRuns, "_turns_above", while_dropped)
    assert members(store) == {"turn": None}


def calls_for(action) -> int:
    count = 0

    def profile(_frame, event, _arg):
        nonlocal count
        count += event == "call"

    sys.setprofile(profile)
    try:
        action()
    finally:
        sys.setprofile(None)
    return count


def test_a_change_costs_the_same_however_many_executions_there_are(store):
    costs = []
    for total in (20, 400):
        while len(members(store)) < total:
            for number in range(len(members(store)), total):
                admit(store, f"e{number:04}", user=f"u{number}", assistant=f"a{number}")
        for change in (lambda: set_status(store, "e0003", "running"),
                       lambda total=total: admit(store, f"new{total}", user=f"nu{total}", assistant=f"na{total}")):
            change()
            costs.append(calls_for(lambda: conversation_runs(store, HERE).still_open()))
    status_small, admit_small, status_large, admit_large = costs
    # ``open`` lists what has not ended, which here is everything: the same for both sizes but for that.
    assert status_large - status_small < 2 * 400
    assert admit_large - admit_small < 2 * 400


def reading(runs) -> tuple:
    """Everything a reader can ask of the members."""
    with runs.reading():
        records, parents = runs.whole()
        return (records, parents, runs.still_open(), runs.without_message(), runs.sessions(),
                {key: runs.number_of(key) for key in parents}, {key: runs.under(key) for key in parents})


@pytest.mark.parametrize("seed", range(12))
def test_following_the_changes_gives_what_starting_over_gives(store, messages, seed):
    chance = random.Random(seed)
    sessions = [HERE, "elsewhere", "third"]
    admitted: list[str] = []
    spoken: list[tuple[str, str]] = []
    for step in range(60):
        kind = chance.random()
        if kind < 0.2 and admitted:
            set_status(store, chance.choice(admitted), chance.choice(["running", "completed", "failed"]))
        elif kind < 0.27:
            # Dropped from memory (the idle sweep), and read in again or not yet.
            session_id = chance.choice(sessions)
            store.tables.forget_session(session_id)
            if chance.random() < 0.5:
                store.tables.ensure_session(session_id)
        elif kind < 0.45:
            session_id, node_id = chance.choice(sessions), f"n{step}"
            callers = [node for sid, node in spoken if sid == session_id]
            if callers and chance.random() < 0.5:
                say(messages, session_id, node_id, called_by=chance.choice(callers))
            else:
                say(messages, session_id, node_id)
            spoken.append((session_id, node_id))
        else:
            session_id = chance.choice(sessions)
            here = [node for sid, node in spoken if sid == session_id]
            call = None
            if chance.random() < 0.4 and spoken:
                called_from, node_id = chance.choice([*spoken, (chance.choice(sessions), f"n{step + 5}")])
                call = (called_from, node_id, node_id)
            parents = [key for key in admitted
                       if (found := store.get_execution(key)) is not None and found.session_id == session_id]
            admit(store, f"e{step}", session_id,
                  assistant=chance.choice([None, *here]) if here else None,
                  parent=chance.choice(parents) if parents and chance.random() < 0.3 else None, caller=call)
            admitted.append(f"e{step}")
        if chance.random() < 0.6:
            for session_id in sessions:
                kept = conversation_runs(store, session_id)
                fresh = ConversationRuns(store, session_id, _Callers())
                fresh.follow()
                assert reading(kept) == reading(fresh), (step, session_id)
