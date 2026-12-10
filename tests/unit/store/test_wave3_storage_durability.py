"""Wave 3A unit tests: storage durability, WAL PRAGMAs, ShadowGit/checkpoint caps, and store atomicity."""
from __future__ import annotations

import json
import os

from openprogram.host.processes.store import ProcessStore
from openprogram.host.resources.session import ResourceUseStore
from openprogram.runtime.execution.store.run_tables import (
    RunLogFiles,
    RunTables,
    _append_lines,
)
from openprogram.state.store.session.context_commit.store import (
    load_commit_for_head,
    save_commit,
)
from openprogram.state.store.session.context_commit.types import ContextCommit, ContextItem
from openprogram.state.store.session.session_store import SessionStore
from openprogram.state.store.shadow_git.store import ShadowGitStore
from openprogram.state.store.snapshot.checkpoint import garbage_collection
from openprogram.state.store.snapshot.checkpoint.prompt_checkpoints import (
    MAX_WRITERS_PER_PATH,
    PromptCheckpoints,
    record_writer,
)


def test_run_tables_short_write_intersection_and_compact(tmp_path, monkeypatch):
    # Partial os.write loop writes every byte atomically + syncs
    log_path = tmp_path / "partial.jsonl"
    real_write = os.write
    calls = 0

    def _chunked_write(fd, buf):
        nonlocal calls
        calls += 1
        return real_write(fd, bytes(buf[:5]))

    monkeypatch.setattr(os, "write", _chunked_write)
    _append_lines(log_path, [{"a": 123456789}, {"b": "hello"}])
    monkeypatch.undo()
    assert calls >= 2
    lines = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert lines == [{"a": 123456789}, {"b": "hello"}]

    # Multi-column index intersection & unique lookup on RunTables
    rt = RunTables(RunLogFiles(tmp_path / "rt"))
    with rt.transaction() as h:
        h.insert("execution_events", {
            "execution_id": "e1",
            "execution_sequence": 1,
            "kind": "started",
            "payload_json": "{}",
            "created_at": 1.0,
            "schema_version": 1,
        })
        h.insert("execution_events", {
            "execution_id": "e1",
            "execution_sequence": 2,
            "kind": "completed",
            "payload_json": "{}",
            "created_at": 2.0,
            "schema_version": 1,
        })
    assert "kind" in rt._lookup["execution_events"]
    assert len(list(rt.matching("execution_events", {"execution_id": "e1", "kind": "completed"}, None))) == 1
    assert len(list(rt.matching("execution_events", {"execution_id": "e1", "kind": "missing"}, None))) == 0
    rows = h.rows("execution_events", execution_id="e1", order="-created_at", limit=1)
    assert len(rows) == 1 and rows[0]["kind"] == "completed"


def test_sqlite_stores_wal_and_batched_cleanup(tmp_path, monkeypatch):
    ps = ProcessStore(tmp_path / "processes.db")
    with ps.connect() as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert db.execute("PRAGMA busy_timeout").fetchone()[0] >= 15000

    rs = ResourceUseStore(tmp_path / "session-resources.db")
    with rs.connect() as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    monkeypatch.setattr("openprogram.host.resources.session.process_identity", lambda pid: f"id:{pid}")
    id1 = rs.add("s1", "e1", "browser", "t1", "http://a")
    id2 = rs.add("s1", "e1", "browser", "t2", "http://b")
    assert len(rs.list("s1")) == 2
    monkeypatch.setattr("openprogram.host.resources.session.process_identity", lambda pid: "different")
    assert rs.list("s1") == []
    assert id1 and id2


def test_shadow_git_batched_add_size_cap_and_flag_filename(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_STATE_DIR", str(tmp_path / "state"))
    proj = tmp_path / "proj"
    proj.mkdir()
    flag_file = proj / "-dash-name.txt"
    flag_file.write_text("hello", encoding="utf-8")
    big_file = proj / "big.bin"
    big_file.write_bytes(b"x" * 200)

    store = ShadowGitStore(str(proj))
    monkeypatch.setattr(store, "MAX_TRACKED_FILE_BYTES", 50)
    sha = store.commit_turn("t1", [str(flag_file), str(big_file)], "safe")
    assert sha is not None
    diff_out = store.diff(f"{sha}^", sha)
    assert "-dash-name.txt" in diff_out
    assert "big.bin" not in diff_out
    assert store.head_sha() == sha


def test_prompt_checkpoints_cache_started_cap_and_gc_intent_protection(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_STATE_DIR", str(tmp_path / "state"))
    sess_dir = tmp_path / "session1"
    cp = PromptCheckpoints(sess_dir)
    target = tmp_path / "work.txt"
    target.write_text("v1", encoding="utf-8")
    cp.capture("u1", turn_id="turn1")
    cp.track(str(target), turn_id="turn1")

    reads = 0
    orig_loads = json.loads

    def _counting_loads(text, *a, **kw):
        nonlocal reads
        reads += 1
        return orig_loads(text, *a, **kw)

    first = cp.all()
    monkeypatch.setattr("openprogram.state.store.snapshot.checkpoint.prompt_checkpoints.json.loads", _counting_loads)
    second = cp.all()
    assert len(first) == len(second) == 1
    assert reads == 0  # served from stat-validated cache

    # Started writers stay bounded by MAX_WRITERS_PER_PATH
    for i in range(MAX_WRITERS_PER_PATH + 10):
        record_writer(str(target), f"sess-{i}", i + 1, "started")
    from openprogram.state.store.snapshot.checkpoint.prompt_checkpoints import _read_writers
    _fin, started = _read_writers(str(target))
    assert len(started) == MAX_WRITERS_PER_PATH

    # GC skips turn directory referenced by an open intent and respects byte cap
    root = cp.root
    open_turn = root / "turn-open"
    closed_turn = root / "turn-closed"
    (root / "intents").mkdir(parents=True, exist_ok=True)
    open_turn.mkdir(parents=True, exist_ok=True)
    closed_turn.mkdir(parents=True, exist_ok=True)
    (open_turn / "blob.bin").write_bytes(b"a" * 64)
    (closed_turn / "blob.bin").write_bytes(b"b" * 64)
    os.utime(open_turn, (1000, 1000))
    os.utime(closed_turn, (2000, 2000))
    (root / "intents" / "i1.json").write_text(json.dumps({"turn_ids": ["turn-open"], "status": "prepared"}), encoding="utf-8")
    (root / "turn-hist" / "intents").mkdir(parents=True, exist_ok=True)
    (root / "turn-hist").mkdir(parents=True, exist_ok=True)
    (root / "turn-hist" / "blob.bin").write_bytes(b"h" * 64)
    os.utime(root / "turn-hist", (1500, 1500))
    (root / "turn-hist" / "intents" / "h1.json").write_text(
        json.dumps({"turn_id": "turn-hist", "status": "prepared"}), encoding="utf-8",
    )
    removed = garbage_collection.evict_old(sess_dir, max_turns=10, max_total_bytes=80)
    assert removed == 1
    assert open_turn.exists()
    assert (root / "turn-hist").exists()
    assert not closed_turn.exists()


def test_session_index_merge_context_commit_cache_and_metadata_lock(tmp_path):
    s1 = SessionStore(tmp_path / "projects")
    s2 = SessionStore(tmp_path / "projects")
    try:
        s1.create_session("sess_a", "main", title="A")
        s2._load_index()
        s2.create_session("sess_b", "main", title="B")
        s1._save_index()
        on_disk = json.loads((tmp_path / "projects" / "sessions-index.json").read_text(encoding="utf-8")) if (tmp_path / "projects" / "sessions-index.json").exists() else json.loads(s1._index_path().read_text(encoding="utf-8"))
        assert "sess_a" in on_disk and "sess_b" in on_disk

        # merge_node_metadata_batch takes one head_file_lock around the whole batch
        s1.append_message("sess_a", {"id": "n1", "role": "user", "content": "hi", "predecessor": None, "timestamp": 1.0})
        s1.append_message("sess_a", {"id": "n2", "role": "assistant", "content": "ok", "predecessor": "n1", "timestamp": 2.0})
        locks = 0
        orig_lock = s1._head_file_lock

        def _count_lock(slog):
            nonlocal locks
            locks += 1
            return orig_lock(slog)

        s1._head_file_lock = _count_lock
        s1.merge_node_metadata_batch("sess_a", {"n1": {"k": 1}, "n2": {"k": 2}})
        assert locks == 1

        # ContextCommit save + stat-cached load_commit_for_head
        c = ContextCommit(
            id="c1",
            session_id="sess_a",
            commit_parent=None,
            created_at=5.0,
            head_node_id="n2",
            rules_version="1",
            total_tokens=10,
            items=[ContextItem(source_node_id="n1", role="user")],
        )
        save_commit(s1, c)
        loaded = load_commit_for_head(s1, "sess_a", "n2")
        assert loaded is not None and loaded.id == "c1"
    finally:
        s1.close()
        s2.close()


def test_project_settings_atomic_save(tmp_path, monkeypatch):
    from openprogram.state.store.project import project_store

    monkeypatch.setenv("OPENPROGRAM_STATE_DIR", str(tmp_path / "state"))
    work = tmp_path / "repo"
    work.mkdir()
    proj = project_store.resolve_project(str(work))
    project_store.save_project_settings(proj.id, {"model": "claude-sonnet", "nested": {"k": 1}})
    project_store.clear_project_settings_cache()
    loaded = project_store.load_project_settings(proj.id)
    assert loaded == {"model": "claude-sonnet", "nested": {"k": 1}}


def test_startup_cleanup_pruned_session_not_resurrected_and_index_locking(tmp_path):
    store = SessionStore(tmp_path / "projects_prune")
    try:
        store.create_session("sess_keep", "main", title="Keep")
        store._update_index_entry("sess_stale_shell", title="Ghost")
        store._save_index()
        # Simulate startup cleanup dropping a stale log-less shell id
        with store._index_lock:
            store._pruned_ids.add("sess_stale_shell")
            store._index.pop("sess_stale_shell", None)
        store._save_index()
        disk = json.loads(store._index_path().read_text(encoding="utf-8"))
        assert "sess_keep" in disk
        assert "sess_stale_shell" not in disk
    finally:
        store.close()

    # RunLogFiles index writes take the same index lock as compaction
    tables = RunTables(RunLogFiles(tmp_path / "run_locks"))
    tables.log.add_to_index("exec-lock-1", "sess-lock-1")
    tables.log.add_many_to_index([("exec-lock-2", "sess-lock-2")])
    assert tables.log._index_lock_path().exists()
    entries = tables.log.read_index()
    assert entries["exec-lock-1"] == "sess-lock-1"
    assert entries["exec-lock-2"] == "sess-lock-2"
