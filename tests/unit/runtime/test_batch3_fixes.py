"""Regression tests for Batch 3 fixes: storage amplification, locking, EventBus, UI/API consolidation."""
from __future__ import annotations

import gc
import json
import time

import pytest
from types import SimpleNamespace


def test_keyed_locks_weak_reclaim_and_reentrant():
    from openprogram.host._platform.locking import KeyedLocks

    locks = KeyedLocks()
    lock = locks("ephemeral")
    with lock:
        assert lock.locked()
    del lock
    gc.collect()
    assert len(locks._locks) == 0  # noqa: SLF001

    rlocks = KeyedLocks(reentrant=True)
    with rlocks("k1"):
        with rlocks("k1"):
            pass


def test_the_newest_read_of_a_file_on_the_branch_is_its_baseline(tmp_path, monkeypatch):
    from openprogram.state.store.session.session_store.service import SessionStore
    from openprogram.state.store.snapshot import read_tracking

    store = SessionStore(tmp_path / "projects")
    store.create_session("sess-rt", "main")
    target = tmp_path / "file.py"
    target.write_text("v1\n", encoding="utf-8")

    monkeypatch.setattr("openprogram.state.store.current.current_store", lambda: store)
    monkeypatch.setattr(store, "get_branch_ids", lambda sid, anchor: ["n0", "n1"])
    assert read_tracking.branch_baseline("sess-rt", read_tracking.LOCAL_ENV, str(target)) == (False, None)

    monkeypatch.setattr(read_tracking, "current_anchor", lambda: "n0")
    read_tracking.record_baseline("sess-rt", read_tracking.LOCAL_ENV, str(target), "old-hash", 3)
    monkeypatch.setattr(read_tracking, "current_anchor", lambda: "n1")
    tracked, rec = read_tracking.branch_baseline("sess-rt", read_tracking.LOCAL_ENV, str(target))
    assert tracked is True
    assert rec is not None and rec["hash"] == "old-hash"

    read_tracking.record_baseline("sess-rt", read_tracking.LOCAL_ENV, str(target), "new-hash", 3)
    real_ledger = store._session_dir("sess-rt") / read_tracking.LEDGER_FILE  # noqa: SLF001
    assert real_ledger.exists()
    tracked2, rec2 = read_tracking.branch_baseline("sess-rt", read_tracking.LOCAL_ENV, str(target))
    assert tracked2 is True
    assert rec2 is not None and rec2["hash"] == "new-hash"


def test_always_on_reports_real_file_with_legacy_fallback(tmp_path, monkeypatch):
    from openprogram.runtime.conversation.always_on import store as ao_store
    from openprogram.state.store.session.session_store.service import SessionStore

    db = SessionStore(tmp_path / "projects")
    db.create_session("sess-ao", "main")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)

    legacy = db.state_file("sess-ao", "always_on_reports.jsonl")
    legacy.write_text(json.dumps({"id": "rep0", "at": 1.0, "kind": "finding", "title": "Old"}) + "\n")

    rows = ao_store.load_reports("sess-ao")
    assert [r["id"] for r in rows] == ["rep0"]

    rep = ao_store.add_report("sess-ao", title="New", body="Body")
    real_file = db._session_dir("sess-ao") / "always_on_reports.jsonl"  # noqa: SLF001
    assert real_file.exists()
    rows2 = ao_store.load_reports("sess-ao")
    assert [r["id"] for r in rows2] == [rep["id"], "rep0"]


def test_run_tables_roll_back_and_trim_their_events(tmp_path, monkeypatch):
    from openprogram.runtime.execution.store import run_tables as rt

    tables = rt.RunTables(rt.RunRecords(tmp_path / "runs"))
    now = time.time()

    def add_run():
        with tables.transaction() as handle:
            handle.insert("runs", {
                "run_id": "run_1", "session_id": "s1", "created_at": now,
            })
            handle.insert("executions", {
                "execution_id": "exec_1", "run_id": "run_1", "session_id": "s1",
                "revision_id": "rev_1", "status": "running", "status_version": 1,
                "owner_lease_json": "{}", "safe_point_json": "{}",
                "capabilities_json": "{}", "effect_summary_json": "{}",
                "created_at": now, "updated_at": now,
            })

    # 1. Nothing is left in memory of a change the record did not take
    def broken_put(*_args, **_kwargs):
        raise OSError("disk full")

    with monkeypatch.context() as broken:
        broken.setattr(rt.RunWrite, "put", broken_put)
        with pytest.raises(OSError, match="disk full"):
            add_run()
    assert tables.records.session_of("exec_1") is None
    assert tables.handle.get("executions", "exec_1") is None

    # 2. The same change is written once the disk takes it
    add_run()
    assert tables.records.session_of("exec_1") == "s1"

    # 3. Memory execution_events retention preserves LOGGED_EVENT_KINDS
    monkeypatch.setattr(rt, "MAX_MEMORY_EXECUTION_EVENTS", 8)
    with tables.transaction() as handle:
        for seq in range(1, 13):
            handle.insert("execution_events", {
                "sequence": seq,
                "execution_id": "exec_1",
                "execution_sequence": seq,
                "kind": rt.RESTART_REQUESTED if seq == 2 else "delta",
                "payload_json": "{}",
                "created_at": now,
                "schema_version": 1,
            })
    remaining = tables.stored["execution_events"]
    assert len(remaining) <= 7
    assert (2,) in remaining


def test_job_runner_descendant_jobs_avoids_full_store_scan(monkeypatch):
    import threading
    from openprogram.runtime.jobs.runner.cancellation import CancellationOperations
    from openprogram.runtime.jobs.types import Job, JobStatus

    class DummyExecStore:
        def get_execution(self, _job_id):
            return SimpleNamespace(session_id="s-root")

    class DummyCancellation(CancellationOperations):
        def __init__(self):
            self._lock = threading.Lock()
            self._jobs = {"root": {"session_id": "s-root"}}
            self._execution_store = DummyExecStore()

        def _find_session_for_job(self, job_id):
            return "s-root" if job_id == "root" else None

        def list_jobs(self, *a, **k):
            raise AssertionError("list_jobs() full-store scan must not be called")

    by_session = {
        "s-root": [
            Job(id="root", prompt="p", agent_id="a1", parent_session_id="s-root", status=JobStatus.RUNNING),
            Job(id="child-1", prompt="p", agent_id="a1", parent_session_id="s-child", caller_session_id="s-root",
                parent_job_id="root", status=JobStatus.RUNNING),
        ],
        "s-child": [
            Job(id="grand-1", prompt="p", agent_id="a1", parent_session_id="s-child",
                parent_job_id="child-1", status=JobStatus.QUEUED),
        ],
    }
    monkeypatch.setattr("openprogram.runtime.jobs.runner.shared._store_list", lambda sid: by_session.get(sid, []))

    ops = DummyCancellation()
    desc = ops._descendant_jobs("root")  # noqa: SLF001
    assert [j.id for j in desc] == ["child-1", "grand-1"]
