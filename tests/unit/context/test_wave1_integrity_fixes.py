"""Wave 1 Commit 1C unit regression tests for context, state, memory, worktree, and MCP integrity."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.models.providers.types import Context, Model, UserMessage


# ---------------------------------------------------------------------------
# 1. Forked compaction cut_idx coverage & Persister store routing
# ---------------------------------------------------------------------------

def test_fork_source_rejects_stale_anchor_before_cut_idx():
    from openprogram.runtime.context.compaction import fork

    fork.forget()
    try:
        model = Model(
            id="m", name="m", api="openai-responses", provider="openai",
            base_url="https://example.invalid", context_window=200_000, max_tokens=16_000,
        )
        ctx = Context(system_prompt="sys", messages=[UserMessage(content="hi", timestamp=1)], tools=[])
        # Anchor u1 only saw turns up to u1, while compaction covers [u1, a1, u2, a2].
        fork.remember_request("s1", "u1", model, ctx)
        chain = ["u1", "a1", "u2", "a2", "u3", "a3"]
        covered = ["u1", "a1", "u2", "a2"]
        assert fork.fork_source("s1", chain, model, prompt="sum", output_tokens=4096, covered_ids=covered) is None

        # Anchor at u3 (at or after the last covered node a2) IS eligible.
        fork.remember_request("s1", "u3", model, ctx)
        picked = fork.fork_source("s1", chain, model, prompt="sum", output_tokens=4096, covered_ids=covered)
        assert picked is not None and picked.anchor_id == "u3"
    finally:
        fork.forget()


def test_compaction_persister_writes_to_context_turn_store_not_global_default(tmp_path, monkeypatch):
    from openprogram.runtime.context.compaction.persistence import Persister
    from openprogram.runtime.context.compaction.summarize import Summarizer
    from openprogram.runtime.context.engine import DefaultContextEngine
    from openprogram.runtime.context.model import Context as CtxModel
    from openprogram.state.store.session.session_store import SessionStore

    global_store = SessionStore(tmp_path / "global")
    isolated_store = SessionStore(tmp_path / "isolated")
    try:
        monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: global_store)
        isolated_store.create_session("s1", "main")
        prev = None
        for i in range(6):
            isolated_store.append_message("s1", {"id": f"u{i}", "role": "user", "content": "q " * 1500, "predecessor": prev, "timestamp": float(i * 2 + 1)})
            isolated_store.append_message("s1", {"id": f"a{i}", "role": "assistant", "content": "r " * 1500, "predecessor": f"u{i}", "status": "done", "timestamp": float(i * 2 + 2)})
            prev = f"a{i}"
        isolated_store.set_head("s1", prev)

        engine = DefaultContextEngine(summarizer=Summarizer(), persister=Persister())
        monkeypatch.setattr(engine, "_occupancy_tokens", lambda *_a, **_k: 50_000)

        async def _fake_summary(**_kw):
            return "## Summary\nok"

        monkeypatch.setattr(engine.summarizer, "_llm_summary", _fake_summary)

        model = Model(
            id="m", name="m", api="openai-completions", provider="openai",
            base_url="https://example.invalid", context_window=64_000, max_tokens=4096,
        )
        with CtxModel.for_session(isolated_store, "s1").bind():
            result = asyncio.run(engine.compact(agent=None, session_id="s1", model=model, user_initiated=True))
        assert result.ok is True
        assert result.summary_id is not None
        # Summary node must exist in isolated_store, NOT global_store!
        assert any(n.id == result.summary_id for n in isolated_store.get_nodes("s1"))
        assert global_store.get_session("s1") is None
    finally:
        global_store.close()
        isolated_store.close()


# ---------------------------------------------------------------------------
# 2. read_tracking compaction invalidation
# ---------------------------------------------------------------------------

def test_read_tracking_invalidates_baseline_after_side_branch_summary(tmp_path, monkeypatch):
    from openprogram.state.store import _current_turn_id
    from openprogram.state.store.session.session_store import SessionStore
    from openprogram.state.store.snapshot import read_tracking

    store = SessionStore(tmp_path / "sessions")
    try:
        monkeypatch.setattr("openprogram.state.store.current.current_store", lambda: store)
        store.create_session("s1", "main")
        store.append_message("s1", {"id": "u1", "role": "user", "content": "read file", "predecessor": None, "timestamp": 100.0})
        store.append_message("s1", {"id": "a1", "role": "assistant", "content": "ok", "predecessor": "u1", "timestamp": 101.0, "status": "done"})
        store.append_message("s1", {"id": "u2", "role": "user", "content": "edit", "predecessor": "a1", "timestamp": 105.0})
        store.set_head("s1", "u2")

        target = tmp_path / "foo.txt"
        target.write_text("hello", encoding="utf-8")

        tok = _current_turn_id.set("u1")
        try:
            read_tracking.record_baseline("s1", "local", str(target), "h1", 5)
        finally:
            _current_turn_id.reset(tok)

        # Before compaction: baseline on u1 is valid for turn u2.
        tok2 = _current_turn_id.set("u2")
        try:
            tracked, rec = read_tracking.branch_baseline("s1", "local", str(target))
            assert tracked is True and rec is not None

            # Insert side-branch compaction summary covering u1/a1 (just like Persister.insert_summary_node).
            store.append_message("s1", {
                "id": "summary_abc123",
                "role": "llm",
                "content": "summary",
                "predecessor": None,
                "timestamp": 100.0 - 1e-6,
                "type": "compactionSummary",
                "extra": {"compaction": True, "covers_ids": ["u1", "a1"], "compacted_at": time.time() + 10.0},
            })

            tracked2, rec2 = read_tracking.branch_baseline("s1", "local", str(target))
            assert tracked2 is True and rec2 is None
        finally:
            _current_turn_id.reset(tok2)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 3. search_index OperationalError lock preserves DB + FTS5 avoids full scan
# ---------------------------------------------------------------------------

def test_search_index_does_not_unlink_on_locked_error_and_avoids_unconditional_scan(tmp_path, monkeypatch):
    from openprogram.runtime.context.session_database import SessionDB
    from openprogram.state.store.session.reading.search_index import SessionSearchIndex

    def _visible_extractor(s, sid):
        return [
            {**r, "_search_text": str(r.get("content") or "")}
            for r in s.get_messages(sid)
            if r.get("content")
        ]

    db_file = tmp_path / "search_index.sqlite"
    idx = SessionSearchIndex(db_file)
    # Force initialization and close cleanly so real SQLite file exists on disk.
    db = SessionDB(tmp_path / "sessions.sqlite")
    try:
        db.create_session("s1", "main")
        db.append_message("s1", {"id": "m1", "role": "user", "content": "alpha needle beta", "timestamp": 1.0, "predecessor": None})
        idx.sync_pending(db, target_session_id=None, visible_extractor=_visible_extractor)
        assert [h["id"] for h in idx.query_index(db, "needle")] == ["m1"]
        assert db_file.exists()
        idx.close()

        # Simulate transient OperationalError("database is locked") on reopen -> must NOT unlink db_file!
        idx2 = SessionSearchIndex(db_file)
        orig_ensure = SessionSearchIndex._ensure_schema

        def _raise_locked_on_disk(self, conn):
            db_list = conn.execute("PRAGMA database_list").fetchall()
            if any(row[2] for row in db_list):
                raise sqlite3.OperationalError("database is locked")
            return orig_ensure(self, conn)

        monkeypatch.setattr(SessionSearchIndex, "_ensure_schema", _raise_locked_on_disk)
        conn = idx2._open_and_init()
        assert db_file.exists()
        conn.close()
    finally:
        db.close()

    # Verify FTS5 hit does NOT run instr(lower(content), ?) full-table scan when len(hits) < limit.
    db2 = SessionDB(tmp_path / "sessions2.sqlite")
    try:
        db2.create_session("s1", "main")
        db2.append_message("s1", {"id": "m1", "role": "user", "content": "unique_fts_token", "timestamp": 1.0, "predecessor": None})
        idx3 = db2.get_search_index()
        idx3.sync_pending(db2, target_session_id=None, visible_extractor=_visible_extractor)
        assert [h["id"] for h in idx3.query_index(db2, "unique_fts_token", limit=50)] == ["m1"]

        executed_sql: list[str] = []
        orig_conn = idx3._connect()

        class _SpyConn:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, params=()):
                executed_sql.append(sql)
                return self._inner.execute(sql, params)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        monkeypatch.setattr(idx3, "_connect", lambda: _SpyConn(orig_conn))
        hits = idx3.query_index(db2, "unique_fts_token", limit=50)
        assert [h["id"] for h in hits] == ["m1"]
        assert not any("instr(lower(content)" in sql for sql in executed_sql)
    finally:
        db2.close()


# ---------------------------------------------------------------------------
# 4. Crash-safe memory stranded *-block-backup recovery
# ---------------------------------------------------------------------------

def test_memory_recovers_stranded_block_backup_on_ensure_and_next_install(tmp_path, monkeypatch):
    from openprogram.state.memory import store as mem_store
    from openprogram.state.memory.management.block_views import recover_stranded_install_backup
    from openprogram.state.memory.workspace_layout import runtime_dir

    mem_dir = tmp_path / "memory"
    (mem_dir / ".git").mkdir(parents=True)
    (mem_dir / ".git" / "openprogram-memory-ready").write_text("", encoding="utf-8")
    backup = mem_dir / f"{runtime_dir(mem_dir).name}-block-backup"
    (backup / "topics").mkdir(parents=True)
    (backup / "topics" / "core.md").write_text("# Core\nimportant user memory\n", encoding="utf-8")
    (backup / "MEMORY.md").write_text("# Map\n", encoding="utf-8")

    # Simulate crash after moving topics/ to backup before installing replacement:
    assert not (mem_dir / "topics").exists()
    assert recover_stranded_install_backup(mem_dir) is True
    assert (mem_dir / "topics" / "core.md").read_text(encoding="utf-8") == "# Core\nimportant user memory\n"
    assert (mem_dir / "MEMORY.md").read_text(encoding="utf-8") == "# Map\n"
    assert not backup.exists()

    # Also verify store.ensure() triggers recovery automatically when backup is stranded.
    monkeypatch.setattr(mem_store, "root", lambda: mem_dir)
    monkeypatch.setattr(mem_store, "_ensure_git_history", lambda _base: None)
    monkeypatch.setattr(mem_store, "_migrate_permissions_once", lambda _base: None)
    monkeypatch.setattr(mem_store, "cite_chats_directly", lambda _base: None)
    (backup / "topics").mkdir(parents=True)
    (backup / "topics" / "extra.md").write_text("saved", encoding="utf-8")
    (mem_dir / "topics" / "core.md").unlink()
    (mem_dir / "topics").rmdir()
    mem_store.ensure()
    assert (mem_dir / "topics" / "extra.md").read_text(encoding="utf-8") == "saved"
    assert not backup.exists()


# ---------------------------------------------------------------------------
# 5. Hybrid memory recall: zero-freq BM25=0, embedding floor, coverage preservation
# ---------------------------------------------------------------------------

def test_bm25plus_scores_zero_for_unmatched_docs_and_relevant_keeps_semantic_hits():
    from openprogram.state.memory.local_backend import relevant
    from openprogram.state.memory.retrieval.bm25 import bm25plus_scores

    scores = bm25plus_scores([["apple", "banana"], ["carrot", "potato"]], ["apple"])
    assert scores[0] > 0.0
    assert scores[1] == 0.0

    # Strong semantic hit (#1 embedding) that happened to rank in BM25 with low lexical coverage
    # must NOT be killed by RECALL_MIN_COVERAGE, while lexical-only low-coverage noise IS dropped.
    hits = [
        {"content": "semantic top hit", "final_score": 0.015, "similarity": 0.85, "coverage": 0.12, "matched_by": ["bm25", "embedding"], "layer": "personal"},
        {"content": "lexical noise", "final_score": 0.014, "coverage": 0.12, "matched_by": ["bm25"], "layer": "personal"},
        {"content": "weak semantic", "final_score": 0.013, "similarity": 0.05, "coverage": 0.10, "matched_by": ["embedding"], "layer": "personal"},
    ]
    kept = [h["content"] for h in relevant(hits)]
    assert kept == ["semantic top hit"]


# ---------------------------------------------------------------------------
# 6. Worktree store refuses silent wipe on corrupt/unreadable JSON + CAS transition
# ---------------------------------------------------------------------------

def test_worktree_store_raises_on_corrupt_json_and_cas_transition_checks_disk(tmp_path, monkeypatch):
    from openprogram.state.worktree import manager as wt_mgr
    from openprogram.state.worktree import store as wt_store
    from openprogram.state.worktree.types import Worktree, WorktreeStatus

    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    monkeypatch.setattr(wt_mgr, "_broadcast_worktree_status", lambda _wt: None)

    wt1 = Worktree(
        id="wt_1", source_repo=str(tmp_path / "repo"), worktree_path=str(tmp_path / "wt1"),
        branch_name="b1", base_ref="main", status=WorktreeStatus.ACTIVE,
    )
    wt_store.save_worktree(wt1)

    # Corrupt worktrees.json must raise rather than silently wiping wt1 when saving wt2!
    (tmp_path / "worktrees.json").write_text("{broken json", encoding="utf-8")
    wt2 = Worktree(
        id="wt_2", source_repo=str(tmp_path / "repo"), worktree_path=str(tmp_path / "wt2"),
        branch_name="b2", base_ref="main", status=WorktreeStatus.ACTIVE,
    )
    with pytest.raises(RuntimeError):
        wt_store.save_worktree(wt2)

    # Restore valid store with wt1 ACTIVE, then simulate stale in-memory handle after concurrent DISCARDED
    (tmp_path / "worktrees.json").unlink()
    wt_store.save_worktree(wt1)
    stale_wt = wt_store.load_worktree("wt_1")
    assert stale_wt is not None
    # Concurrent writer moves wt_1 to DISCARDED on disk:
    mgr = wt_mgr.WorktreeManager()
    mgr._transition(wt1, WorktreeStatus.DISCARDED)
    # Stale handle still thinks status is ACTIVE -> CAS transition to COMMITTING must fail!
    with pytest.raises(wt_mgr.WorktreeError, match="illegal worktree transition"):
        mgr._transition(stale_wt, WorktreeStatus.COMMITTING)


# ---------------------------------------------------------------------------
# 7. MCPService._on_question_asked works on running loop without deadlock
# ---------------------------------------------------------------------------

def test_mcp_service_on_question_asked_schedules_decline_on_running_loop(tmp_path, monkeypatch):
    from openprogram.interfaces.mcp_server.service import ActiveMCPRequest, MCPClientContext, MCPService
    from openprogram.runtime.permissions import authority
    from openprogram.state.store.session.session_store import SessionStore

    store = SessionStore(tmp_path / "sessions")
    submitted: list[dict] = []

    class _FakeBus:
        def subscribe(self, _cb, types=None):
            return lambda: None

    async def _fake_submit(ctrl, **kwargs):
        submitted.append(kwargs)
        return SimpleNamespace(status="ok")

    try:
        cid = "0123456789abcdef"
        svc = MCPService(
            MCPClientContext(cid, authority.mcp_client_authority(cid)),
            session_db=store,
            question_registry_getter=lambda: SimpleNamespace(
                list_pending=lambda _sid: [SimpleNamespace(id="q1", execution_id="exec1", wait_generation=2)]
            ),
            event_bus_getter=lambda: _FakeBus(),
        )
        svc._active_by_request["req1"] = ActiveMCPRequest(
            request_id="req1",
            session_id="s1",
            client_id=cid,
            thread_cancel=threading.Event(),
            tool_cancel=asyncio.Event(),
            execution_id="exec1",
        )
        svc._request_by_session["s1"] = "req1"

        monkeypatch.setattr("openprogram.runtime.execution.default_store", lambda: SimpleNamespace(
            get_execution=lambda eid: SimpleNamespace(status_version=3) if eid == "exec1" else None
        ))
        monkeypatch.setattr("openprogram.runtime.execution.default_control_service", lambda: object())
        monkeypatch.setattr("openprogram.runtime.execution.submit_wait_command", _fake_submit)

        async def _exercise():
            svc._loop = asyncio.get_running_loop()
            svc._on_question_asked(SimpleNamespace(payload={"id": "q1", "session_id": "s1", "execution_id": "exec1"}))
            await asyncio.sleep(0)
            await asyncio.sleep(0)

        asyncio.run(_exercise())
        assert len(submitted) == 1
        assert submitted[0]["wait_id"] == "q1"
        assert submitted[0]["generation"] == 2

        # When run_coroutine_threadsafe fails (loop closes concurrently), cleanup ownership is released.
        released: list[tuple[str, object]] = []
        monkeypatch.setattr(svc, "_release_cancel_cleanup", lambda sid, ev: released.append((sid, ev)))

        class _ClosingLoop:
            def is_running(self):
                return True

        svc._loop = _ClosingLoop()  # type: ignore[assignment]
        monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", lambda _coro, _loop: (_ for _ in ()).throw(RuntimeError("Event loop is closed")))
        monkeypatch.setattr(asyncio, "run", lambda coro: (coro.close(), (_ for _ in ()).throw(RuntimeError("sync failed")))[1])
        svc._on_question_asked(SimpleNamespace(payload={"id": "q1", "session_id": "s1", "execution_id": "exec1"}))
        assert len(released) == 1 and released[0][0] == "s1"
    finally:
        store.close()
