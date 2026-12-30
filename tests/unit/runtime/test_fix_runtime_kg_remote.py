"""Regression tests for Branch 4 (fix-runtime-kg-remote)."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import sqlite3
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from openprogram.state.memory.knowledge_graph import BiTemporalKnowledgeGraph


# ---------------------------------------------------------------------------
# 1. Knowledge Graph correctness & performance
# ---------------------------------------------------------------------------


def _make_kg(tmp_path) -> BiTemporalKnowledgeGraph:
    return BiTemporalKnowledgeGraph(db_path=tmp_path / "kg.sqlite")


def test_kg_add_memory_upsert_replaces_old_edges(tmp_path):
    kg = _make_kg(tmp_path)
    try:
        kg.add_memory(
            "Alice works_at OldCorp.",
            memory_id="mem_upsert",
            workspace_id="ws1",
            triples=[("Alice", "works_at", "OldCorp", "Alice works_at OldCorp")],
        )
        before = kg.query_graph(workspace_id="ws1", entity="Alice")
        assert any(e["target_name"] == "OldCorp" for e in before["edges"])

        kg.add_memory(
            "Alice works_at NewCorp.",
            memory_id="mem_upsert",
            workspace_id="ws1",
            triples=[("Alice", "works_at", "NewCorp", "Alice works_at NewCorp")],
        )
        after = kg.query_graph(workspace_id="ws1", entity="Alice", include_invalid=True)
        targets = [e["target_name"] for e in after["edges"]]
        assert targets == ["NewCorp"]
    finally:
        kg.close()


def test_kg_supersedes_memory_invalidates_edges(tmp_path):
    kg = _make_kg(tmp_path)
    try:
        m1 = kg.add_memory(
            "Bob lives in Paris.",
            memory_id="mem_1",
            workspace_id="ws1",
            triples=[("Bob", "lives_in", "Paris", "Bob lives in Paris")],
            valid_at=100.0,
        )
        m2 = kg.add_memory(
            "Bob moved to Berlin.",
            memory_id="mem_2",
            workspace_id="ws1",
            supersedes_memory_id=m1.memory_id,
            triples=[("Bob", "lives_in", "Berlin", "Bob lives in Berlin")],
            valid_at=200.0,
        )
        active = kg.query_graph(workspace_id="ws1", entity="Bob")
        assert [e["target_name"] for e in active["edges"]] == ["Berlin"]

        all_edges = kg.query_graph(workspace_id="ws1", entity="Bob", include_invalid=True)
        old_edges = [e for e in all_edges["edges"] if e["memory_id"] == m1.memory_id]
        assert old_edges and old_edges[0]["invalid_at"] == 200.0
        assert old_edges[0]["expired_at"] is not None
        assert old_edges[0]["superseded_by"] == m2.memory_id
    finally:
        kg.close()


def test_kg_update_memory_invalidates_and_reextracts_edges(tmp_path):
    kg = _make_kg(tmp_path)
    try:
        mem = kg.add_memory(
            "ServiceA uses Redis.",
            memory_id="mem_upd",
            workspace_id="ws1",
            triples=[("ServiceA", "uses", "Redis", "ServiceA uses Redis")],
        )
        kg.update_memory(mem.memory_id, workspace_id="ws1", content="ServiceA uses Postgres.")
        active = kg.query_graph(workspace_id="ws1", entity="ServiceA")
        assert active["edges"]
        assert all(e["target_name"] != "Redis" for e in active["edges"])
        assert any(e["target_name"] == "Postgres" for e in active["edges"])

        all_edges = kg.query_graph(workspace_id="ws1", entity="ServiceA", include_invalid=True)
        redis_edges = [e for e in all_edges["edges"] if e["target_name"] == "Redis"]
        assert redis_edges and redis_edges[0]["invalid_at"] is not None
    finally:
        kg.close()


def test_kg_functional_relations_isolated_by_project_agent_session(tmp_path):
    kg = _make_kg(tmp_path)
    try:
        kg.add_memory(
            "Alice lives in Tokyo.",
            memory_id="m_proj_a",
            workspace_id="ws1",
            user_id=None,
            project_id="proj_a",
            agent_id="agent_1",
            session_id="sess_1",
            triples=[("Alice", "lives_in", "Tokyo", "Alice lives in Tokyo")],
        )
        kg.add_memory(
            "Alice lives in London.",
            memory_id="m_proj_b",
            workspace_id="ws1",
            user_id=None,
            project_id="proj_b",
            agent_id="agent_1",
            session_id="sess_1",
            triples=[("Alice", "lives_in", "London", "Alice lives in London")],
        )
        kg.add_memory(
            "Alice lives in Madrid.",
            memory_id="m_agent_2",
            workspace_id="ws1",
            user_id=None,
            project_id="proj_a",
            agent_id="agent_2",
            session_id="sess_1",
            triples=[("Alice", "lives_in", "Madrid", "Alice lives in Madrid")],
        )
        kg.add_memory(
            "Alice lives in Rome.",
            memory_id="m_sess_2",
            workspace_id="ws1",
            user_id=None,
            project_id="proj_a",
            agent_id="agent_1",
            session_id="sess_2",
            triples=[("Alice", "lives_in", "Rome", "Alice lives in Rome")],
        )
        # All four distinct scopes coexist as active facts.
        active = kg.query_graph(workspace_id="ws1", entity="Alice")
        assert {e["target_name"] for e in active["edges"]} == {"Tokyo", "London", "Madrid", "Rome"}

        # Same scope supersedes only its matching scope.
        kg.add_memory(
            "Alice lives in Seoul.",
            memory_id="m_proj_a_v2",
            workspace_id="ws1",
            user_id=None,
            project_id="proj_a",
            agent_id="agent_1",
            session_id="sess_1",
            triples=[("Alice", "lives_in", "Seoul", "Alice lives in Seoul")],
        )
        active2 = kg.query_graph(workspace_id="ws1", entity="Alice")
        assert {e["target_name"] for e in active2["edges"]} == {"Seoul", "London", "Madrid", "Rome"}
    finally:
        kg.close()


def test_kg_hybrid_search_batches_access_count_and_caches_embeddings(tmp_path):
    kg = _make_kg(tmp_path)
    try:
        for i in range(5):
            kg.add_memory(
                f"Alpha deployment note {i} uses Kubernetes.",
                memory_id=f"m_batch_{i}",
                workspace_id="ws1",
                triples=[(f"Alpha{i}", "uses", "Kubernetes", f"Alpha{i} uses Kubernetes")],
            )
        hits = kg.hybrid_search("Alpha Kubernetes", workspace_id="ws1", top_k=5)
        assert len(hits) == 5
        assert len(kg._emb_cache) == 5
        for i in range(5):
            mem = kg.get_memory(f"m_batch_{i}", workspace_id="ws1")
            assert mem is not None and mem["memory"]["access_count"] == 1
        # Second search reuses cached vectors and increments access_count again.
        hits2 = kg.hybrid_search("Alpha Kubernetes", workspace_id="ws1", top_k=5)
        assert len(hits2) == 5
        for i in range(5):
            mem = kg.get_memory(f"m_batch_{i}", workspace_id="ws1")
            assert mem is not None and mem["memory"]["access_count"] == 2
    finally:
        kg.close()


def test_kg_query_graph_scoped_bfs(tmp_path):
    kg = _make_kg(tmp_path)
    try:
        kg.add_memory("NodeA connects NodeB.", memory_id="g1", workspace_id="ws1", triples=[("NodeA", "links", "NodeB", "a-b")])
        kg.add_memory("NodeB connects NodeC.", memory_id="g2", workspace_id="ws1", triples=[("NodeB", "links", "NodeC", "b-c")])
        kg.add_memory("UnrelatedX links UnrelatedY.", memory_id="g3", workspace_id="ws1", triples=[("UnrelatedX", "links", "UnrelatedY", "x-y")])

        res = kg.query_graph(workspace_id="ws1", entity="NodeA", hops=1)
        names = {e["display_name"] for e in res["entities"]}
        assert "NodeA" in names and "NodeB" in names
        assert "UnrelatedX" not in names and "NodeC" not in names

        res2 = kg.query_graph(workspace_id="ws1", entity="NodeA", hops=2)
        names2 = {e["display_name"] for e in res2["entities"]}
        assert {"NodeA", "NodeB", "NodeC"}.issubset(names2)
        assert "UnrelatedX" not in names2
    finally:
        kg.close()


# ---------------------------------------------------------------------------
# 2. Memory scheduler, writing, and TopicIndex
# ---------------------------------------------------------------------------


def test_memory_scheduler_isolates_failing_agent_space(monkeypatch):
    from contextlib import nullcontext
    from openprogram.state.memory import scheduler as mem_sched

    calls: list[str] = []

    class FakeBackend:
        def reorganize(self, *, model=None):
            calls.append(current[0])
            if current[0] == "bad":
                raise RuntimeError("boom")
            return {"status": "ok", "space": current[0]}

    current = ["personal"]

    class SpaceCtx:
        def __init__(self, name):
            self.name = name

        def __enter__(self):
            self.prev = current[0]
            current[0] = self.name
            return self

        def __exit__(self, *_args):
            current[0] = self.prev

    monkeypatch.setattr(mem_sched, "get_backend", lambda: FakeBackend())
    monkeypatch.setattr(
        mem_sched,
        "_agent_spaces",
        lambda: [("bad", SpaceCtx("bad")), ("good", SpaceCtx("good"))],
    )
    monkeypatch.setattr(mem_sched, "reorganize_projects", lambda *, model=None: {"proj": {"status": "ok"}})

    report = mem_sched.reorganize_spaces()
    assert report["status"] == "ok"
    assert report["agents"]["bad"]["status"] == "failed"
    assert report["agents"]["good"]["status"] == "ok"
    assert report["projects"]["proj"]["status"] == "ok"
    assert calls == ["personal", "bad", "good"]
    assert nullcontext() is not None


def test_memory_writing_force_loads_branches_once(monkeypatch):
    from openprogram.state.memory import writing

    calls = {"force_branches": 0, "get_branch": 0}

    class FakeDB:
        def get_branch(self, _sid, _head=None):
            calls["get_branch"] += 1
            return []

    monkeypatch.setattr("openprogram.state.memory.is_enabled", lambda: True)
    monkeypatch.setattr(writing, "_branch", lambda _sid: (_ for _ in ()).throw(AssertionError("unexpected _branch")))
    monkeypatch.setattr(writing, "_records", lambda _sid, _msgs: [object()])
    monkeypatch.setattr("openprogram.state.memory.store.ensure", lambda: None)
    monkeypatch.setattr(writing, "_pending", lambda _sid, _rows: [])

    def fake_force_branches(_sid, _fallback):
        calls["force_branches"] += 1
        return FakeDB(), [("head1", [{"role": "user", "content": "hi"}])]

    monkeypatch.setattr(writing, "_force_branches", fake_force_branches)

    assert writing._write_workspace("s1", token_threshold=100, force=True) is None
    assert calls["force_branches"] == 1
    assert calls["get_branch"] == 0


def test_topic_index_contents_uses_in_clause(tmp_path):
    from openprogram.state.memory.retrieval.index import TopicIndex

    ws = tmp_path / "ws"
    (ws / "topics").mkdir(parents=True)
    idx = TopicIndex(ws)

    seen_sql: list[str] = []
    real_ask = idx.ask

    def spy_ask(fn, *args, **kwargs):
        class SpyConn:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, params=()):
                seen_sql.append(sql)
                return self._inner.execute(sql, params)

        return real_ask(lambda db: fn(SpyConn(db)), *args, **kwargs)

    idx.ask = spy_ask
    idx.note(
        lambda w: w.sql(
            "INSERT INTO file(path, stamp, sha256, ids, cited, outside, clashes) VALUES(?,?,?,?,?,?,?)",
            ("topics/a.md", "1", "abc", "[]", 0, 0, "[]"),
        )
    )
    out = idx._contents(["topics/a.md"])
    assert out == {"topics/a.md": ("abc", [])}
    assert any("WHERE path IN (" in sql for sql in seen_sql)


# ---------------------------------------------------------------------------
# 3. SSH, RemoteFS dd chunking, forward locality cache, http_proxy pooling
# ---------------------------------------------------------------------------


def test_ssh_options_and_feed_disable_control_master(monkeypatch):
    from openprogram.host.backend import ssh as ssh_mod

    backend = ssh_mod.SshBackend("user@example.com")
    opts = backend._options()
    assert "ConnectTimeout=20" in opts
    assert "ServerAliveInterval=15" in opts
    assert "ServerAliveCountMax=3" in opts

    captured: dict = {}

    def fake_start_feed(_machine_id, argv, script, **_kwargs):
        captured["argv"] = argv
        captured["script"] = script
        return MagicMock()

    monkeypatch.setattr(ssh_mod, "start_feed", fake_start_feed)
    backend.feed("echo hi")
    argv = captured["argv"]
    assert "-S" in argv and argv[argv.index("-S") + 1] == "none"
    assert "ControlMaster=no" in argv


def test_forward_locality_cache_avoids_repeated_thread_hops(monkeypatch):
    from openprogram.interfaces.server.remote_machines import forward

    forward.invalidate_local_cache()
    calls = 0

    class FakeDB:
        def get_session_meta(self, sid):
            nonlocal calls
            calls += 1
            return {"id": sid} if sid == "local-1" else None

    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: FakeDB())

    async def run():
        assert await forward._is_local_async("local-1") is True
        assert await forward._is_local_async("local-1") is True
        assert await forward._is_local_async("remote-1") is False
        assert await forward._is_local_async("remote-1") is False
        assert calls == 2

        forward.invalidate_local_cache("local-1")
        assert await forward._is_local_async("local-1") is True
        assert calls == 3

    asyncio.run(run())
    forward.invalidate_local_cache()


def test_http_proxy_reuses_pooled_client_and_updates_preferred_route(monkeypatch):
    from openprogram.interfaces.server.remote_machines import http_proxy, links
    import httpx

    created = []
    calls = []

    class FakeClient:
        def __init__(self, **kwargs):
            self.is_closed = False
            created.append(kwargs)

        async def request(self, method, url, **_kwargs):
            calls.append(url)
            if url.startswith("http://10.0.0.1"):
                raise httpx.ConnectError("dead lan")
            return httpx.Response(200, json={"ok": True})

        async def aclose(self):
            self.is_closed = True

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(
        "openprogram.host.machines.get_machine",
        lambda _mid: SimpleNamespace(enabled=True),
    )
    monkeypatch.setattr("openprogram.host.machines.peer.is_paired", lambda _m: True)
    monkeypatch.setattr(
        "openprogram.host.machines.peer.credential",
        lambda _m: (["http://10.0.0.1:18100", "https://peer-a.tail1.ts.net"], "tok"),
    )
    monkeypatch.setattr("openprogram.host.machines.peer._trust_env", lambda _r: False)
    monkeypatch.setattr("openprogram.host.machines.proof.trusted", lambda _r, _t, **_k: True)
    links._route.clear()

    async def run():
        try:
            r1 = await http_proxy.forward_http_request(
                machine_id="peer-a",
                method="GET",
                path="/api/sessions",
                query_items=[],
                headers=[],
                body=b"",
            )
            assert r1.status_code == 200
            assert links.route_of("peer-a") == "https://peer-a.tail1.ts.net"

            r2 = await http_proxy.forward_http_request(
                machine_id="peer-a",
                method="GET",
                path="/api/sessions",
                query_items=[],
                headers=[],
                body=b"",
            )
            assert r2.status_code == 200
            # Second call goes directly to the preferred route and reuses the pooled clients
            # (one client for is_local=True LAN timeout, one for is_local=False remote Funnel timeout).
            assert calls == [
                "http://10.0.0.1:18100/api/sessions",
                "https://peer-a.tail1.ts.net/api/sessions",
                "https://peer-a.tail1.ts.net/api/sessions",
            ]
            assert len(created) == 2
        finally:
            await http_proxy.close_http_clients()

    asyncio.run(run())
    links._route.clear()


# ---------------------------------------------------------------------------
# 4. Channels, scheduler lease, secure_relay, jobs, speculative pool, compaction, always-on
# ---------------------------------------------------------------------------


def test_channel_take_after_restart_respects_deadline(monkeypatch):
    from openprogram.interfaces.channels.inbound import _conversation as conv
    from openprogram.runtime.execution.branch_holder import BranchTaken

    monkeypatch.setattr("openprogram.runtime.conversation.run_control.is_worker_draining", lambda: False)
    monkeypatch.setattr("openprogram.runtime.execution.default_store", lambda: object())
    monkeypatch.setattr("openprogram.runtime.execution.recovery.restart.conversation_settling", lambda *_a: True)

    with pytest.raises(BranchTaken):
        conv._take_after_restart("s-stuck", "owner-1", max_wait_s=0.01)


def test_channel_default_session_lock_bounds_idle_entries():
    from openprogram.interfaces.channels.inbound import _conversation as conv

    conv._SESSION_LOCKS.clear()
    for i in range(conv._MAX_IDLE_SESSION_LOCKS + 50):
        conv._default_session_lock_for(f"idle-{i}")
    assert len(conv._SESSION_LOCKS) <= conv._MAX_IDLE_SESSION_LOCKS
    conv._SESSION_LOCKS.clear()


def test_wechat_caches_evict_by_ttl_and_max_size():
    from openprogram.interfaces.channels.delivery import _transport as tr

    tr._WECHAT_CONTEXT.clear()
    tr._WECHAT_TICKETS.clear()

    # Expired entry is evicted on get.
    tr._WECHAT_CONTEXT[("acct", "old")] = ("tok-old", time.time() - tr._WECHAT_CONTEXT_TTL - 10)
    assert tr._cache_get(tr._WECHAT_CONTEXT, ("acct", "old"), ttl=tr._WECHAT_CONTEXT_TTL) is None

    # Max bound enforced.
    for i in range(tr._WECHAT_CACHE_MAX + 20):
        tr.remember_wechat_context("acct", f"u-{i}", f"tok-{i}")
    assert len(tr._WECHAT_CONTEXT) <= tr._WECHAT_CACHE_MAX
    tr._WECHAT_CONTEXT.clear()


def test_scheduler_tick_releases_lock_when_lease_or_claim_fails(monkeypatch):
    from openprogram.runtime.scheduler import worker

    released: list[tuple[str, str]] = []

    class FakeLock:
        def acquire(self, key, *, owner, ttl_s):
            return True

        def release(self, key, *, owner):
            released.append((key, owner))
            return True

    entry = {"id": "job-1", "schedule": "* * * * *", "command": "echo hi"}
    monkeypatch.setattr("openprogram.runtime.scheduler.run_finish.finish_kept", lambda: None)
    monkeypatch.setattr(worker, "_stop_overdue_commands", lambda _now: None)
    monkeypatch.setattr(worker, "_load", lambda _p: [entry])
    monkeypatch.setattr(worker, "_record_missed", lambda *_a: False)
    monkeypatch.setattr(worker, "_entry_due", lambda *_a, **_k: True)
    monkeypatch.setattr(worker, "claim_scheduler_lease", lambda *_a, **_k: False)

    now = dt.datetime(2026, 1, 1, 12, 0)
    worker._tick({}, now=now, lock_adapter=FakeLock(), worker_id="w1")
    assert released == [("scheduler:job-1:2026-01-01T12:00", "w1")]


def test_secure_relay_writes_error_payload_on_fill_exception(monkeypatch):
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    from openprogram.runtime.permissions.approvals import secure_relay

    written: dict[str, bytes] = {}

    class FakeStore:
        def set(self, _space, key, value, ttl_s=None):
            written[key] = value

    def boom(_values):
        raise RuntimeError("form crashed")

    receiver = object.__new__(secure_relay.Receiver)
    receiver._wait_id = "wait123"
    receiver._fill = boom

    own = X25519PrivateKey.generate()
    pub = secure_relay._raw(own.public_key())
    sealed = secure_relay._seal(pub, "wait123", {"call": "c1", "values": {"pw": "secret"}})

    receiver._take(FakeStore(), own, sealed)
    payload = json.loads(written["wait123/said/c1"])
    assert payload["code"] == "secure_input_failed"
    assert "RuntimeError" in payload["message"]
    assert "secret" not in payload["message"]


def test_await_job_preserves_zero_timeout_and_uses_monotonic(monkeypatch):
    from openprogram.runtime.jobs.runner.service import JobRunner
    from openprogram.runtime.jobs.runner import shared

    runner = object.__new__(JobRunner)
    runner._lock = threading.Lock()
    runner._done_events = {}
    job = SimpleNamespace(id="j1", status=shared.JobStatus.RUNNING)
    runner.get_job = lambda _jid: job

    sleep_calls: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda s: sleep_calls.append(s))

    res = runner.await_job("j1", timeout=0.0)
    assert res is job
    assert sleep_calls == []


def test_await_job_durable_backoff(monkeypatch):
    from openprogram.runtime.jobs.runner.service import JobRunner
    from openprogram.runtime.jobs.runner import shared

    runner = object.__new__(JobRunner)
    runner._lock = threading.Lock()
    runner._done_events = {}
    job = SimpleNamespace(id="j1", status=shared.JobStatus.RUNNING)
    runner.get_job = lambda _jid: job
    runner.stopped_execution = lambda _jid: None

    sleeps: list[float] = []
    fake_now = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: fake_now[0])

    def fake_sleep(s):
        sleeps.append(round(s, 3))
        fake_now[0] += s

    monkeypatch.setattr(time, "sleep", fake_sleep)
    runner.await_job_durable("j1", timeout=2.0)
    assert len(sleeps) < 12  # exponential backoff, not flat 40 polls at 0.05s
    assert sleeps[0] == 0.05
    assert sleeps[-2] >= 0.3


def test_speculative_read_pool_reset_cancels_tasks_and_clears_occupancy():
    from openprogram.runtime.agent.loop.tool_dispatch import SpeculativeReadPool, _SpeculativeEntry

    async def run():
        pool = SpeculativeReadPool([])
        pool.occupancy = 0.75

        async def never():
            await asyncio.sleep(60)

        task = asyncio.create_task(never())
        pool._entries["c1"] = _SpeculativeEntry("read", "dig", task, MagicMock())
        pool._poisoned = True

        pool.reset()
        await asyncio.sleep(0)
        assert task.cancelled()
        assert not pool.has_entries
        assert pool._poisoned is False
        assert pool.occupancy is None

    asyncio.run(run())


def test_compaction_request_readable_strips_tool_result_details():
    from openprogram.models.providers.types import TextContent, ToolResultMessage
    from openprogram.runtime.context.compaction.request import RequestCompactor

    msg = ToolResultMessage(
        tool_call_id="tc1",
        tool_name="read",
        content=[TextContent(text="hello")],
        details={"huge": "x" * 1000},
        timestamp=0,
    )
    readable = RequestCompactor._readable(msg)
    assert readable.details is None
    assert "huge" not in readable.model_dump_json()


def test_compaction_request_summarized_excludes_synthetic_and_media_from_budget(monkeypatch):
    from openprogram.models.providers.types import (
        ImageContent,
        SimpleStreamOptions,
        TextContent,
        UserMessage,
    )
    from openprogram.runtime.context.compaction.request import RequestCompactor

    async def fake_summarize_text(*_args, **_kwargs):
        return "summary text"

    monkeypatch.setattr(
        "openprogram.runtime.context.compaction.bounded_summary.summarize_text",
        fake_summarize_text,
    )
    real_user = UserMessage(
        role="user",
        content=[
            TextContent(text="keep me"),
            ImageContent(data="A" * 120_000, mime_type="image/png"),
        ],
        timestamp=1,
    )
    synth_user = UserMessage(
        role="user",
        content=[TextContent(text="synthetic note")],
        timestamp=2,
    )
    synth_user = synth_user.model_copy(update={"synthetic_note": True}) if hasattr(synth_user, "synthetic_note") else synth_user
    # Ensure _is_synthetic_user recognises it via RuntimeNote class or synthetic_note flag.
    class RuntimeNote(UserMessage):
        pass

    synth_note = RuntimeNote(role="user", content=[TextContent(text="runtime note")], timestamp=2)

    model = SimpleNamespace(provider="openai", max_tokens=4096)
    compactor = RequestCompactor(session_id="s-comp")
    retained, rest = asyncio.run(
        compactor._summarized([real_user, synth_note], 2, model, SimpleStreamOptions(), None)
    )
    assert rest == []
    # real_user is kept despite huge image payload; synth_note is excluded.
    assert any(getattr(m, "timestamp", None) == 1 for m in retained)
    assert not any(type(m).__name__ == "RuntimeNote" for m in retained)


def test_recover_reports_uses_lightweight_catalog_query(monkeypatch):
    from openprogram.runtime.conversation.always_on import runtime as ao_runtime

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE conversation (id TEXT, agent TEXT, listed INTEGER, rule INTEGER)")
    conn.execute("INSERT INTO conversation VALUES ('s1', 'agent_a', 1, 8)")
    conn.execute("INSERT INTO conversation VALUES ('s2', '', 1, 8)")
    conn.execute("INSERT INTO conversation VALUES ('s_old', 'agent_b', 1, 0)")
    conn.execute("INSERT INTO conversation VALUES ('s_hidden', 'agent_c', 0, 8)")

    class FakeCatalog:
        def ask(self, fn):
            return fn(conn)

    class FakeDB:
        catalog = FakeCatalog()

        def list_sessions(self, **_kwargs):
            raise AssertionError("recover_reports should not hydrate full list_sessions")

    seen: dict[str, str] = {}
    monkeypatch.setattr(ao_runtime, "_db", lambda: FakeDB())
    monkeypatch.setattr(ao_runtime.store, "with_reports", lambda agents: (seen.update(agents) or []))

    ao_runtime.recover_reports(0.0)
    assert seen == {"s1": "agent_a", "s2": "main"}
