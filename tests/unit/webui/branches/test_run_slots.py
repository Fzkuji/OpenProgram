"""Claims shared between workers, refusals, and the durable operation records.

An operation's record outlives its process only as a cancelled one, and a
conversation-wide operation (a rewind that restores files) makes new
executions of that conversation wait for it.
"""
from __future__ import annotations

import json
import os

import pytest

from openprogram.interfaces.server.server_runtime.run_slots import (
    branch_running_refusal,
    busy_refusal,
)
from openprogram.state.store.session import operations


def test_a_claim_is_mirrored_to_the_other_workers_as_it_is(monkeypatch):
    """What another worker reads of a claim is that claim, with the worker's id."""
    from openprogram.interfaces.server.server_runtime import run_slots
    from openprogram.runtime.execution.branch_holder import Claim

    stored: dict = {}

    class Backend:
        def set(self, _namespace, key, raw, **_options):
            stored[key] = raw

        def get(self, _namespace, key):
            return stored.get(key)

        def list_prefix(self, _namespace, prefix):
            return [key for key in stored if key.startswith(prefix)]

        def publish(self, *_args):
            pass

    monkeypatch.setattr(run_slots, "get_state_backend_adapter", Backend)
    monkeypatch.setattr(run_slots, "_cluster_slot_sync_enabled", lambda: True)
    claim = Claim("s1", "branch_b", owner="msg", kind="retry", execution_id="exec", version=2)
    run_slots._mirror_slot_put(("s1", "branch_b"), claim)
    assert run_slots.claims_elsewhere() == [], "its own claims are not another worker's"
    monkeypatch.setattr(run_slots, "cluster_worker_id", lambda: "another")
    [seen] = run_slots.claims_elsewhere("s1")
    for name in ("session_id", "branch_id", "owner", "kind", "scope", "label", "execution_id", "op_id", "version",
                 "started_at"):
        assert getattr(seen, name) == getattr(claim, name), name
    assert seen.worker_id
    assert run_slots.claims_elsewhere("s2") == []


def test_refusals_name_what_runs():
    refusal = busy_refusal("compact", branch_id="branch_b", op_id="op_1")
    assert (refusal["code"], refusal["kind"], refusal["branch_id"], refusal["op_id"]) == (
        "run_active", "compact", "branch_b", "op_1")
    assert refusal["error"] == "Context is being compacted on this branch; try again after it ends."
    waiting = branch_running_refusal([{"branch_id": "b", "branch_name": "nightly",
                                       "execution_id": "e", "status_version": 3,
                                       "reason_code": "wait_open"}])
    assert waiting["code"] == "branch_running" and waiting["blocking"]["execution_id"] == "e"
    assert waiting["error"].startswith("Branch “nightly” is waiting for an approval")


@pytest.fixture
def conversations(tmp_path, monkeypatch):
    from openprogram.state.store.session.session_store import SessionStore, shared

    store = SessionStore(tmp_path / "projects")
    monkeypatch.setattr(shared, "_default_store", store)
    for session_id in ("s1", "s2"):
        store.create_session(session_id, "main")
    return store


def test_a_restart_marks_running_operations_cancelled(conversations, monkeypatch):
    operations.record_operation("s1", {"op_id": "op_live", "kind": "compact", "branch_id": None})
    assert [op["op_id"] for op in operations.running_operations("s1")] == ["op_live"]

    # The process that ran it is gone: it counts as cancelled.
    with monkeypatch.context() as later:
        later.setattr("openprogram.state.store.catalog.catalog.this_process", lambda: "2 another start")
        later.setattr("openprogram.state.store.catalog.catalog.is_process", lambda process: process.startswith("2 "))
        assert operations.running_operations("s1") == []
        assert [(op["op_id"], op["status"], op["reason_code"]) for op in operations.interrupted_operations("s1")] == [
            ("op_live", "cancelled", "restart")]
        # The next operation on that branch replaces it.
        operations.record_operation("s1", {"op_id": "op_next", "kind": "rewind", "branch_id": None})
        operations.finish_operation("s1", "op_next")
    assert conversations._open("s1")[0].items("op") == {}


def test_a_conversation_without_a_record_gets_none_for_an_operation(conversations):
    operations.record_operation("new", {"op_id": "op", "kind": "reply", "branch_id": None})
    operations.finish_operation("new", "op")
    assert operations.running_operations("new") == [] and not conversations.is_created("new")


def test_new_executions_wait_for_a_rewind_that_restores_files(conversations, tmp_path, monkeypatch):
    from openprogram.runtime.execution.model import CapabilitySet
    from openprogram.runtime.execution.store import ExecutionConflict, ExecutionStore

    store = ExecutionStore(tmp_path / "runtime" / "executions.sqlite3")
    store.create_revision(revision_id="rev_1", manifest={"entrypoint": "rev_1", "schema": 1})

    operations.record_operation("s1", {"op_id": "op_files", "kind": "rewind", "branch_id": None,
                                       "scope": "conversation"})
    assert operations.workspace_hold("s1")["op_id"] == "op_files"
    # Another conversation is not held.
    assert operations.workspace_hold("s2") is None

    waits: list[float] = []

    def rewind_ends_while_waiting(seconds):
        # The rewind ends while admission waits for it.
        waits.append(seconds)
        operations.finish_operation("s1", "op_files")

    monkeypatch.setattr(operations.time, "sleep", rewind_ends_while_waiting)
    record = store.create_execution(session_id="s1", revision_id="rev_1", execution_id="exec_1",
                                    run_id="run_1", capabilities=CapabilitySet())
    assert record.execution_id == "exec_1" and waits and operations.workspace_hold("s1") is None

    operations.record_operation("s1", {"op_id": "op_stuck", "kind": "rewind", "branch_id": None,
                                       "scope": "conversation"})
    monkeypatch.setattr(operations, "wait_for_workspace", lambda session_id, **_kw: False)
    with pytest.raises(ExecutionConflict):
        store.create_execution(session_id="s1", revision_id="rev_1", execution_id="exec_2",
                               run_id="run_2", capabilities=CapabilitySet())

