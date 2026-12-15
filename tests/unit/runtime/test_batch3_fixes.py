"""Regression tests for Batch 3 fixes: storage amplification, locking, EventBus, UI/API consolidation."""
from __future__ import annotations

import gc
import json
import time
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


def test_session_state_file_periodic_checkpoint_and_release_guard(tmp_path, monkeypatch):
    from openprogram.state.store.session.files import session_state_file as ssf
    from openprogram.state.store.session.session_store.service import SessionStore

    store = SessionStore(tmp_path / "projects")
    store._open("s1", create_if_missing=True)[0]._ensure_init()  # noqa: SLF001
    session_dir = store._session_dir("s1")  # noqa: SLF001

    monkeypatch.setattr(ssf, "CHECKPOINT_AFTER_BYTES", 200)
    writes = []
    monkeypatch.setattr(
        ssf, "write_records_checkpoint",
        lambda d, o, i, dmg, f, rr: writes.append((dict(o), list(rr or []))),
    )
    store.write_state_line(session_dir, "a.txt", "x" * 120)
    store.write_state_line(session_dir, "b.txt", "y" * 120)

    files = ssf.read_files(session_dir)
    assert files == {"a.txt": "x" * 120, "b.txt": "y" * 120}
    assert len(writes) == 1

    # Appending another batch past CHECKPOINT_AFTER_BYTES refreshes the checkpoint.
    store.write_state_line(session_dir, "a.txt", "z" * 240)
    ssf.read_files(session_dir)
    assert len(writes) == 2

    # When run_rows have been released (None), read_files must not overwrite checkpoint with empty rows.
    state = ssf._folded_for(session_dir)  # noqa: SLF001
    with state.lock:
        state.run_rows = None
    store.write_state_line(session_dir, "b.txt", "w" * 240)
    ssf.read_files(session_dir)
    assert len(writes) == 2


def test_read_tracking_append_only_ledger_and_legacy_fallback(tmp_path, monkeypatch):
    from openprogram.state.store.session.session_store.service import SessionStore
    from openprogram.state.store.snapshot import read_tracking

    store = SessionStore(tmp_path / "projects")
    store._open("sess-rt", create_if_missing=True)[0]._ensure_init()  # noqa: SLF001
    target = tmp_path / "file.py"
    target.write_text("v1\n", encoding="utf-8")

    # Seed legacy SessionStateFile entry
    legacy = store.state_file("sess-rt", read_tracking.LEDGER_FILE)
    legacy.write_text(json.dumps({
        "node": "n0", "env": "local",
        "path": read_tracking.path_key(str(target)),
        "hash": "legacy-hash", "size": 3, "ts": 10.0,
    }) + "\n")

    monkeypatch.setattr("openprogram.state.store.current.current_store", lambda: store)
    monkeypatch.setattr(store, "get_branch", lambda sid, anchor: [{"id": "n0", "timestamp": 1.0}, {"id": "n1", "timestamp": 11.0}])
    monkeypatch.setattr(read_tracking, "current_anchor", lambda: "n1")

    tracked, rec = read_tracking.branch_baseline("sess-rt", read_tracking.LOCAL_ENV, str(target))
    assert tracked is True
    assert rec is not None and rec["hash"] == "legacy-hash"

    # Writing a new baseline appends to real read_baselines.jsonl (migrating legacy once), not SessionStateFile.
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
    db._open("sess-ao", create_if_missing=True)[0]._ensure_init()  # noqa: SLF001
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


def test_run_tables_index_rollback_tail_read_and_event_trimming(tmp_path, monkeypatch):
    from openprogram.runtime.execution.store import run_tables as rt

    log = rt.RunLogFiles(tmp_path / "runs")
    tables = rt.RunTables(log)

    # 1. Index rollback when writing the index raises
    def broken_add(*_args):
        raise OSError("disk full")

    # New executions go to the index in one batch where the log offers it.
    monkeypatch.setattr(log, "add_to_index", broken_add)
    monkeypatch.setattr(log, "add_many_to_index", broken_add)
    now = time.time()
    try:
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
    except OSError:
        pass
    else:
        raise AssertionError("expected OSError")

    assert "exec_1" not in tables._index  # noqa: SLF001
    assert tables.handle.get("executions", "exec_1") is None

    # 2. Incremental tail read
    log.index_path.write_text(
        json.dumps({"e": "e1", "s": "s1"}) + "\n" + json.dumps({"e": "e2", "s": "s2"}) + "\n",
        encoding="utf-8",
    )
    delta1 = tables._read_newer_index()  # noqa: SLF001
    assert delta1["e1"] == "s1" and delta1["e2"] == "s2"
    with log.index_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"e": "e3", "s": "s3"}) + "\n")
    delta2 = tables._read_newer_index()  # noqa: SLF001
    assert delta2["e3"] == "s3"

    # 3. Memory execution_events retention preserves LOGGED_EVENT_KINDS
    monkeypatch.setattr(rt, "MAX_MEMORY_EXECUTION_EVENTS", 8)
    with tables.transaction() as handle:
        for seq in range(1, 13):
            handle.insert("execution_events", {
                "sequence": seq,
                "execution_id": "exec_x",
                "execution_sequence": seq,
                "kind": rt._RESTART_REQUESTED if seq == 2 else "delta",  # noqa: SLF001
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
