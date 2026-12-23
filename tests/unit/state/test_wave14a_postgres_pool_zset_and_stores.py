"""Wave 14A tests: pooled Postgres RelationalStore & StateAdapter, Redis ZSET queues, 10 RelationalStore migrations & HA startup."""
from __future__ import annotations

import contextlib
import re
import sqlite3
import threading
import time
from typing import Any

import pytest

from openprogram.host.backend.sandbox_snapshots import SandboxSnapshotRegistry
from openprogram.interfaces.server.rbac import APIKeyStore
from openprogram.operations.telemetry.trace_store import TraceAnalyticsStore
from openprogram.runtime.evals.models import EvalAssertion, EvalCase, EvalRunReport
from openprogram.runtime.evals.store import EvalStore
from openprogram.runtime.events.triggers import TriggerRuleStore
from openprogram.runtime.events.webhooks import WebhookStore
from openprogram.runtime.execution import default_control_service
from openprogram.runtime.execution.recovery.startup import recover_execution_startup
from openprogram.runtime.execution.workflow_engine import (
    WorkflowEngine,
    WorkflowRunRecord,
    WorkflowStateStore,
)
from openprogram.runtime.permissions.approvals.escalation import ApprovalEscalationRouter
from openprogram.state.audit_chain import AuditChainStore
from openprogram.state.backend_adapter import (
    PostgresStateAdapter,
    RedisStateAdapter,
    reset_state_backend_adapter,
)
from openprogram.state.relational import RelationalStore, SchemaMigration, jsonb_value
from openprogram.state.secrets.vault import SecretVaultStore
from openprogram.state.store.project.work_board import ProjectWorkBoard


class _Clock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now


def _pg_sql_to_sqlite(sql: str) -> str:
    """Convert Postgres-translated SQL emitted by RelationalStore/PostgresStateAdapter back into executable SQLite."""
    out = re.sub(r"\bBIGSERIAL\s+PRIMARY\s+KEY\b", "INTEGER PRIMARY KEY AUTOINCREMENT", sql, flags=re.IGNORECASE)
    out = re.sub(r"\bDOUBLE\s+PRECISION\b", "REAL", out, flags=re.IGNORECASE)
    out = re.sub(r"\bBYTEA\b", "BLOB", out, flags=re.IGNORECASE)
    out = re.sub(r"\bJSONB\b", "TEXT", out, flags=re.IGNORECASE)
    out = re.sub(r"\bADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\b", "ADD COLUMN", out, flags=re.IGNORECASE)
    out = re.sub(r"\s+FOR\s+UPDATE\s+SKIP\s+LOCKED\b", "", out, flags=re.IGNORECASE)
    out = out.replace("%%", "%").replace("%s", "?")
    return out


class _MockPgCursor:
    def __init__(self, inner: sqlite3.Cursor | None = None, *, rows: list[tuple[Any, ...]] | None = None, cols: list[str] | None = None, rowcount: int = 0) -> None:
        self._inner = inner
        self._rows = list(rows or [])
        self._idx = 0
        if inner is not None:
            self.description = inner.description
            self.rowcount = inner.rowcount
            self.lastrowid = inner.lastrowid
        else:
            self.description = [(c,) for c in (cols or ())] if cols else None
            self.rowcount = rowcount
            self.lastrowid = None

    def fetchone(self):
        if self._inner is not None:
            row = self._inner.fetchone()
            return tuple(row) if isinstance(row, sqlite3.Row) else row
        if self._idx >= len(self._rows):
            return None
        r = self._rows[self._idx]
        self._idx += 1
        return r

    def fetchall(self):
        if self._inner is not None:
            return [tuple(r) if isinstance(r, sqlite3.Row) else r for r in self._inner.fetchall()]
        rest = self._rows[self._idx :]
        self._idx = len(self._rows)
        return rest


class _MockPgConn:
    """Thread-safe PG connection facade backed by shared SQLite to verify PG SQL syntax + execution."""

    def __init__(
        self,
        sqlite_conn: sqlite3.Connection,
        sql_lock: threading.Lock,
        conn_id: int,
        log: list[tuple[int, str]],
        *,
        autocommit: bool = True,
        closed: bool = False,
    ) -> None:
        self._sqlite = sqlite_conn
        self._sql_lock = sql_lock
        self.conn_id = conn_id
        self.log = log
        self.autocommit = autocommit
        self.closed = closed
        self.close_calls = 0

    def execute(self, sql: str, params=()):
        if self.closed:
            raise RuntimeError("connection is closed")
        self.log.append((self.conn_id, sql))
        upper = sql.strip().upper()
        if "PG_ADVISORY_LOCK" in upper or "PG_ADVISORY_UNLOCK" in upper or "PG_ADVISORY_XACT_LOCK" in upper:
            return _MockPgCursor(rows=[(1,)], cols=["ok"], rowcount=1)
        if upper in {"BEGIN", "COMMIT", "ROLLBACK"} or upper.startswith(("SAVEPOINT ", "ROLLBACK TO SAVEPOINT ", "RELEASE SAVEPOINT ")):
            with self._sql_lock:
                if upper == "BEGIN":
                    self._sqlite.execute("BEGIN IMMEDIATE")
                else:
                    self._sqlite.execute(sql)
            return _MockPgCursor(rows=[], cols=None, rowcount=0)
        translated = _pg_sql_to_sqlite(sql)
        with self._sql_lock:
            cur = self._sqlite.execute(translated, tuple(params)) if params else self._sqlite.execute(translated)
            return _MockPgCursor(cur)

    def commit(self) -> None:
        with self._sql_lock:
            self._sqlite.commit()

    def rollback(self) -> None:
        with self._sql_lock:
            if self._sqlite.in_transaction:
                self._sqlite.rollback()

    def close(self) -> None:
        self.closed = True
        self.close_calls += 1


class _MockPgPool:
    def __init__(self, *, autocommit: bool = True) -> None:
        self._sqlite = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
        self._sqlite.row_factory = sqlite3.Row
        self._sql_lock = threading.Lock()
        self._next_id = 0
        self._autocommit = autocommit
        self.sql_log: list[tuple[int, str]] = []
        self.active_checkouts = 0
        self.max_concurrent_checkouts = 0
        self.closed = False
        self._pool_lock = threading.Lock()

    @contextlib.contextmanager
    def connection(self):
        with self._pool_lock:
            self._next_id += 1
            cid = self._next_id
            self.active_checkouts += 1
            self.max_concurrent_checkouts = max(self.max_concurrent_checkouts, self.active_checkouts)
        conn = _MockPgConn(
            self._sqlite,
            self._sql_lock,
            cid,
            self.sql_log,
            autocommit=self._autocommit,
        )
        try:
            yield conn
        finally:
            with self._pool_lock:
                self.active_checkouts -= 1

    def get_stats(self) -> dict[str, int]:
        return {"max_concurrent": self.max_concurrent_checkouts}

    def close(self) -> None:
        self.closed = True
        self._sqlite.close()


class _FakeZSetRedis:
    """Minimal Redis mock implementing ZSET commands whose scan_iter intentionally fails."""

    def __init__(self, clock: _Clock) -> None:
        self._clock = clock
        self._kv: dict[str, bytes] = {}
        self._ttls: dict[str, float] = {}
        self._zsets: dict[str, dict[str, float]] = {}

    def ping(self) -> bool:
        return True

    def _evict_if_expired(self, key: str) -> None:
        exp = self._ttls.get(key)
        if exp is not None and exp <= self._clock():
            self._kv.pop(key, None)
            self._ttls.pop(key, None)

    def get(self, key: str):
        self._evict_if_expired(key)
        return self._kv.get(key)

    def set(self, key: str, value: bytes | str, nx: bool = False, ex: int | None = None):
        self._evict_if_expired(key)
        if nx and key in self._kv:
            return False
        self._kv[key] = value.encode("utf-8") if isinstance(value, str) else bytes(value)
        if ex is not None:
            self._ttls[key] = self._clock() + int(ex)
        else:
            self._ttls.pop(key, None)
        return True

    def delete(self, key: str) -> int:
        self._ttls.pop(key, None)
        return 1 if self._kv.pop(key, None) is not None else 0

    def expire(self, key: str, ttl: int) -> bool:
        if key in self._kv:
            self._ttls[key] = self._clock() + int(ttl)
            return True
        return False

    def scan_iter(self, match: str = "*"):
        raise AssertionError(f"SCAN must not be called when ZSET queue indexing is available (match={match})")

    def zadd(self, key: str, mapping: dict[str, float]) -> int:
        z = self._zsets.setdefault(key, {})
        added = 0
        for member, score in mapping.items():
            if member not in z:
                added += 1
            z[str(member)] = float(score)
        return added

    @staticmethod
    def _parse_bound(bound: Any, *, upper: bool = False) -> tuple[float, bool]:
        if isinstance(bound, (int, float)):
            return float(bound), True
        s = str(bound).strip()
        if s == "-inf":
            return float("-inf"), True
        if s == "+inf":
            return float("inf"), True
        if s.startswith("("):
            return float(s[1:]), False
        return float(s), True

    def _filter_range(self, key: str, min_score: Any, max_score: Any) -> list[tuple[str, float]]:
        lo, lo_inc = self._parse_bound(min_score)
        hi, hi_inc = self._parse_bound(max_score)
        items = list(self._zsets.get(key, {}).items())
        out: list[tuple[str, float]] = []
        for member, score in items:
            lo_ok = score >= lo if lo_inc else score > lo
            hi_ok = score <= hi if hi_inc else score < hi
            if lo_ok and hi_ok:
                out.append((member, score))
        out.sort(key=lambda pair: (pair[1], pair[0]))
        return out

    def zrangebyscore(self, key: str, min_score: Any, max_score: Any, *, start: int = 0, num: int | None = None):
        matched = [m for m, _ in self._filter_range(key, min_score, max_score)]
        if start or num is not None:
            end = None if num is None else start + num
            matched = matched[start:end]
        return matched

    def zrem(self, key: str, *members: str) -> int:
        z = self._zsets.get(key)
        if not z:
            return 0
        removed = 0
        for m in members:
            if z.pop(str(m), None) is not None:
                removed += 1
        return removed

    def zcard(self, key: str) -> int:
        return len(self._zsets.get(key, {}))

    def zcount(self, key: str, min_score: Any, max_score: Any) -> int:
        return len(self._filter_range(key, min_score, max_score))


def test_relational_store_pooled_postgres_jsonb_migrations_and_concurrency() -> None:
    pool = _MockPgPool(autocommit=True)
    store = RelationalStore(dialect="postgres", pool=pool, store_name="wave14a_pg")
    try:
        hc = store.health_check()
        assert hc["ok"] is True
        assert hc["dialect"] == "postgres"
        assert hc["pooled"] is True
        assert "pool_stats" in hc

        # JSONB translation outside quotes + preserved quoted literals + jsonb_value helper
        migrations = [
            SchemaMigration(
                version=1,
                description="create items table with jsonb",
                sql_sqlite="CREATE TABLE items (id INTEGER PRIMARY KEY AUTOINCREMENT, doc /*jsonb*/ TEXT NOT NULL, note TEXT DEFAULT '/*jsonb*/ TEXT')",
            )
        ]
        applied = store.apply_migrations("wave14a_pg", migrations)
        assert applied == [1]

        create_sqls = [sql for _, sql in pool.sql_log if "CREATE TABLE items" in sql]
        assert len(create_sqls) == 1
        assert "doc JSONB NOT NULL" in create_sqls[0]
        assert "'/*jsonb*/ TEXT'" in create_sqls[0]
        assert "BIGSERIAL PRIMARY KEY" in create_sqls[0]

        lock_calls = [(cid, sql) for cid, sql in pool.sql_log if "pg_advisory_lock" in sql]
        unlock_calls = [(cid, sql) for cid, sql in pool.sql_log if "pg_advisory_unlock" in sql]
        assert len(lock_calls) == 1 and len(unlock_calls) == 1
        assert lock_calls[0][0] == unlock_calls[0][0]  # Exact same pooled connection

        # Nested savepoint + outer rollback leaves DB clean and returns pooled connection
        store.execute("INSERT INTO items (doc) VALUES (?)", ('{"k": 1}',))
        with pytest.raises(RuntimeError, match="abort"):
            with store.transaction():
                store.execute("INSERT INTO items (doc) VALUES (?)", ('{"k": 2}',))
                with pytest.raises(ValueError):
                    with store.transaction():
                        store.execute("INSERT INTO items (doc) VALUES (?)", ('{"k": 3}',))
                        raise ValueError("inner")
                rows_mid = store.fetchall("SELECT doc FROM items")
                assert len(rows_mid) == 2
                raise RuntimeError("abort")
        assert len(store.fetchall("SELECT doc FROM items")) == 1
        assert pool.active_checkouts == 0

        # Pooled execute() & transaction() must never acquire coarse self._lock
        class _ForbiddenLock:
            def __enter__(self):
                raise AssertionError("pooled query/transaction must not acquire coarse self._lock")

            def __exit__(self, *_exc):
                return False

        orig_lock = store._lock
        store._lock = _ForbiddenLock()
        try:
            row = store.fetchone("SELECT COUNT(*) AS n FROM items")
            assert row is not None and int(row["n"]) == 1
            with store.transaction():
                store.execute("INSERT INTO items (doc) VALUES (?)", ('{"k": 4}',))
            assert len(store.fetchall("SELECT doc FROM items")) == 2
        finally:
            store._lock = orig_lock
        assert pool.active_checkouts == 0

        assert jsonb_value({"a": 1}) == {"a": 1}
        assert jsonb_value('{"a": 2}') == {"a": 2}
        assert jsonb_value(b"[1, 2]") == [1, 2]
        assert jsonb_value("  ", default={}) == {}
        assert jsonb_value("not-json", default={"fallback": True}) == {"fallback": True}
    finally:
        store.close()
        assert pool.closed is False  # caller-supplied pool stays open
        pool.close()


def test_postgres_state_adapter_pooled_kv_locks_and_skip_locked_queue() -> None:
    pool = _MockPgPool(autocommit=False)
    clock = _Clock(5000.0)
    adapter = PostgresStateAdapter(pool=pool, table_prefix="w14_pg", clock=clock)
    try:
        hc = adapter.health_check()
        assert hc == {"backend": "postgres", "ok": True, "pooled": True}

        adapter.set("ns", "k1", b"v1")
        assert adapter.get("ns", "k1") == b"v1"
        assert adapter.cas("ns", "k1", b"wrong", b"v2") is False
        assert adapter.cas("ns", "k1", b"v1", b"v2") is True
        assert adapter.acquire("lock1", owner="node-a", ttl_s=10.0) is True
        assert adapter.acquire("lock1", owner="node-b", ttl_s=10.0) is False

        jid = adapter.enqueue("jobs", b"payload-1", priority=5, dedupe_key="d1")
        assert adapter.enqueue("jobs", b"payload-dup", priority=9, dedupe_key="d1") == jid
        leased = adapter.lease_next("jobs", consumer="worker-1", visibility_timeout_s=15.0)
        assert leased is not None and leased.job_id == jid and leased.payload == b"payload-1"
        assert adapter.queue_depth("jobs") == {"ready": 0, "leased": 1, "total": 1}
        assert adapter.extend_lease("jobs", jid, consumer="worker-2") is False
        assert adapter.extend_lease("jobs", jid, consumer="worker-1", visibility_timeout_s=30.0) is True
        clock.now += 20.0
        assert adapter.lease_next("jobs", consumer="worker-2") is None
        assert adapter.ack("jobs", jid, consumer="worker-1") is True
        assert adapter.queue_depth("jobs") == {"ready": 0, "leased": 0, "total": 0}
        assert any("FOR UPDATE SKIP LOCKED" in sql for _, sql in pool.sql_log)
    finally:
        adapter.close()
        pool.close()


def test_redis_state_adapter_zset_queue_avoids_scan() -> None:
    clock = _Clock(2000.0)
    fake_redis = _FakeZSetRedis(clock)
    adapter = RedisStateAdapter(client=fake_redis, clock=clock)

    j_low = adapter.enqueue("q", b"low", priority=1, dedupe_key="dup1")
    assert adapter.enqueue("q", b"low-2", priority=99, dedupe_key="dup1") == j_low
    j_high = adapter.enqueue("q", b"high", priority=10)
    j_delayed = adapter.enqueue("q", b"future", priority=50, delay_s=30.0)

    assert adapter.queue_depth("q") == {"ready": 2, "leased": 0, "total": 3}

    leased_1 = adapter.lease_next("q", consumer="w1", visibility_timeout_s=10.0)
    assert leased_1 is not None and leased_1.job_id == j_high and leased_1.payload == b"high"
    assert adapter.queue_depth("q") == {"ready": 1, "leased": 1, "total": 3}

    # nack returns leased job back to ready immediately
    assert adapter.nack("q", j_high, consumer="w1", delay_s=0.0) is True
    assert adapter.queue_depth("q") == {"ready": 2, "leased": 0, "total": 3}

    # visibility expiry redelivers leased job after timeout (attempt 3 after nack + re-lease)
    leased_2 = adapter.lease_next("q", consumer="w1", visibility_timeout_s=5.0)
    assert leased_2 is not None and leased_2.job_id == j_high and leased_2.attempts == 2
    clock.now += 4.0
    assert adapter.extend_lease("q", j_high, consumer="w1", visibility_timeout_s=5.0) is True
    clock.now += 4.0
    assert adapter.queue_depth("q") == {"ready": 1, "leased": 1, "total": 3}
    clock.now += 2.0
    redelivered = adapter.lease_next("q", consumer="w2", visibility_timeout_s=5.0)
    assert redelivered is not None and redelivered.job_id == j_high and redelivered.attempts == 3

    # advance clock so delayed job becomes ready and ack all
    clock.now += 30.0
    assert adapter.ack("q", j_high, consumer="w2") is True
    got_rem = {
        adapter.lease_next("q", consumer="w2", visibility_timeout_s=5.0).job_id,
        adapter.lease_next("q", consumer="w2", visibility_timeout_s=5.0).job_id,
    }
    assert got_rem == {j_low, j_delayed}
    assert adapter.ack("q", j_low, consumer="w2") is True
    assert adapter.ack("q", j_delayed, consumer="w2") is True
    assert adapter.queue_depth("q") == {"ready": 0, "leased": 0, "total": 0}


def test_all_ten_migrated_control_plane_stores_work_under_postgres_dialect(tmp_path) -> None:
    def _make_pg_store(name: str) -> tuple[RelationalStore, _MockPgPool]:
        pool = _MockPgPool(autocommit=True)
        return RelationalStore(dialect="postgres", pool=pool, store_name=name), pool

    def _assert_clean_pg_sql(pool: _MockPgPool, label: str) -> None:
        assert pool.sql_log, f"{label} emitted no SQL"
        for _, sql in pool.sql_log:
            upper = sql.upper()
            assert "PRAGMA" not in upper, f"{label} leaked PRAGMA: {sql}"
            assert "BEGIN IMMEDIATE" not in upper, f"{label} leaked BEGIN IMMEDIATE: {sql}"
            assert "AUTOINCREMENT" not in upper, f"{label} leaked AUTOINCREMENT: {sql}"
            assert "INSERT OR IGNORE" not in upper, f"{label} leaked INSERT OR IGNORE: {sql}"
            assert "?" not in sql, f"{label} leaked SQLite '?' param placeholder: {sql}"

    # 1. SecretVaultStore
    s1, p1 = _make_pg_store("secret_vault")
    vault = SecretVaultStore(tmp_path / "secrets.db", state_dir=tmp_path, store=s1)
    vault.set_secret("org", "acme", "API_KEY", "super-secret-value")
    assert vault.get_secret_value("org", "acme", "API_KEY") == "super-secret-value"
    assert vault.resolve_env(org_id="acme") == {"API_KEY": "super-secret-value"}
    assert vault.delete_secret("org", "acme", "API_KEY") is True
    vault.close()
    _assert_clean_pg_sql(p1, "SecretVaultStore")
    p1.close()

    # 2. AuditChainStore (verifies RETURNING seq + transaction chain)
    s2, p2 = _make_pg_store("audit_chain")
    audit = AuditChainStore(tmp_path / "audit.db", state_dir=tmp_path, hmac_key=b"k" * 32, store=s2)
    e1 = audit.append(category="auth", action="login", outcome="success", workspace_id="ws1")
    e2 = audit.append(category="rbac", action="issue", outcome="success", workspace_id="ws1")
    assert e2.seq > e1.seq >= 1
    assert audit.verify_chain().valid is True
    audit.set_retention_lock("ws1", retain_until=time.time() + 100.0, legal_hold=True, set_by="admin")
    assert audit.is_purge_blocked("ws1")[0] is True
    audit.close()
    assert any("RETURNING seq" in sql for _, sql in p2.sql_log)
    _assert_clean_pg_sql(p2, "AuditChainStore")
    p2.close()

    # 3. ProjectWorkBoard (verifies RETURNING seq + aliased FROM subquery)
    s3, p3 = _make_pg_store("work_board")
    board = ProjectWorkBoard(tmp_path / "wb.db", store=s3)
    parent = board.create_item("Parent task", priority=5)
    child = board.create_item("Child task", priority=10, depends_on=[parent.item_id])
    assert [i.item_id for i in board.list_ready_items()] == [parent.item_id]
    assert board.claim(parent.item_id, "agent-1") is not None
    board.transition(parent.item_id, "done", owner_id="agent-1")
    assert [i.item_id for i in board.list_ready_items()] == [child.item_id]
    msg = board.append_team_message("team-x", sender_id="lead", recipient_id=None, body="go")
    assert msg["seq"] >= 1
    assert len(board.list_recent_team_messages("team-x")) == 1
    board.close()
    assert any("RETURNING seq" in sql for _, sql in p3.sql_log)
    assert any("AS recent_team_msgs" in sql for _, sql in p3.sql_log)
    _assert_clean_pg_sql(p3, "ProjectWorkBoard")
    p3.close()

    # 4. TraceAnalyticsStore
    s4, p4 = _make_pg_store("trace_analytics")
    traces = TraceAnalyticsStore(db_path=tmp_path / "traces.db", store=s4)
    p = traces.register_prompt("sys", "v1", "Hello world")
    traces.record_trace(trace_id="tr_pg_1", model="gpt-5", prompt_hash=p["prompt_hash"], input_tokens=10, output_tokens=20)
    traces.record_span("tr_pg_1", name="llm", kind="chat", duration_ms=12.5)
    fetched = traces.get_trace("tr_pg_1")
    assert fetched is not None and len(fetched["spans"]) == 1
    traces.close()
    _assert_clean_pg_sql(p4, "TraceAnalyticsStore")
    p4.close()

    # 5. EvalStore
    s5, p5 = _make_pg_store("evals")
    evals = EvalStore(tmp_path / "evals.db", store=s5)
    suite = evals.create_suite("smoke", [EvalCase(case_id="c1", execution_id="ex1", assertions=(EvalAssertion("contains", "ok"),))])
    suite_v2 = evals.update_suite(suite.suite_id, description="v2")
    assert suite_v2.version == 2
    assert evals.get_suite_version(suite.suite_id, 1) is not None
    evals.save_run(EvalRunReport(run_id="r1", suite_id=suite.suite_id, total_cases=1, passed_cases=1, pass_rate=1.0, mean_score=1.0, cases=(), created_at=time.time()))
    assert evals.get_run("r1") is not None
    evals.close()
    _assert_clean_pg_sql(p5, "EvalStore")
    p5.close()

    # 6. TriggerRuleStore
    s6, p6 = _make_pg_store("trigger_rules")
    triggers = TriggerRuleStore(tmp_path / "triggers.db", state_dir=tmp_path, store=s6)
    rule, raw_sec = triggers.create_rule(name="gh", source="github", event_type="push", workflow_name="ci")
    got_rule = triggers.get_rule_with_secret(rule.trigger_id)
    assert got_rule is not None and got_rule[1] == raw_sec
    assert triggers.claim_delivery("d1", rule.trigger_id, "ex1") is None
    assert triggers.claim_delivery("d1", rule.trigger_id, "ex2") == "ex1"
    triggers.close()
    _assert_clean_pg_sql(p6, "TriggerRuleStore")
    p6.close()

    # 7. WebhookStore
    s7, p7 = _make_pg_store("webhooks")
    webhooks = WebhookStore(tmp_path / "webhooks.db", state_dir=tmp_path, store=s7)
    sub, _ = webhooks.create_subscription("https://127.0.0.1/hook", allow_private_urls=True)
    deliv = webhooks.enqueue_delivery(webhook_id=sub.webhook_id, event_id="ev1", event_type="done", payload={"ok": True})
    assert webhooks.claim_delivery(deliv.delivery_id) is True
    assert webhooks.claim_delivery(deliv.delivery_id) is False
    webhooks.record_attempt_outcome(deliv.delivery_id, ok=True, status_code=200)
    webhooks.close()
    _assert_clean_pg_sql(p7, "WebhookStore")
    p7.close()

    # 8. ApprovalEscalationRouter
    s8, p8 = _make_pg_store("approval_escalations")
    esc = ApprovalEscalationRouter(db_path=tmp_path / "esc.db", signing_secret=b"s" * 32, store=s8)
    esc.register_wait("w1", execution_id="ex1", tool="bash")
    tok = esc.issue_signed_token("w1", "approve")
    consumed = esc.verify_and_consume_token(tok)
    assert consumed["decision"] == "approve"
    with pytest.raises(ValueError, match="token_already_used"):
        esc.verify_and_consume_token(tok)
    esc.close()
    _assert_clean_pg_sql(p8, "ApprovalEscalationRouter")
    p8.close()

    # 9. APIKeyStore
    s9, p9 = _make_pg_store("rbac_api_keys")
    keys = APIKeyStore(tmp_path / "keys.db", store=s9)
    raw_k, rec = keys.issue_key("deploy-bot", workspace_id="ws-pg", role="admin")
    auth = keys.authenticate(raw_k)
    assert auth is not None and auth["workspace_id"] == "ws-pg"
    assert keys.revoke_key(rec.key_id) is True
    assert keys.authenticate(raw_k) is None
    keys.close()
    _assert_clean_pg_sql(p9, "APIKeyStore")
    p9.close()

    # 10. SandboxSnapshotRegistry
    s10, p10 = _make_pg_store("sandbox_snapshots")
    snaps = SandboxSnapshotRegistry(tmp_path / "snaps.db", store=s10)
    rec_s = snaps.record(backend_id="docker", source_ref="c1", artifact_ref="img1", execution_id="ex1", checkpoint_id="cp1")
    assert snaps.get(rec_s.snapshot_id) is not None
    assert snaps.latest_for_execution("ex1", checkpoint_id="cp1") is not None
    snaps.close()
    _assert_clean_pg_sql(p10, "SandboxSnapshotRegistry")
    p10.close()


def test_recover_execution_startup_preserves_peer_leased_workflows(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENPROGRAM_DISTRIBUTED_CONTROL_PLANE", "1")
    reset_state_backend_adapter()

    from openprogram.state.backend_adapter import get_state_backend_adapter

    ctrl = default_control_service()
    exec_store = ctrl.executions
    wf_path = exec_store.path.parent / "workflows.sqlite"

    wf_store = WorkflowStateStore(wf_path)
    now = time.time()
    # Active peer-leased workflow run + genuinely orphaned unleased workflow run
    wf_store.upsert_run(
        WorkflowRunRecord(
            execution_id="wf_active_peer",
            attempt_id="att_1",
            workflow_name="demo",
            session_id="workflow",
            status="running",
            input_data={},
            outputs={},
            suspended_signal=None,
            retry_count=0,
            max_retries=1,
            last_error=None,
            created_at=now - 10,
            updated_at=now,
        )
    )
    wf_store.upsert_run(
        WorkflowRunRecord(
            execution_id="wf_orphaned",
            attempt_id="att_2",
            workflow_name="demo",
            session_id="workflow",
            status="running",
            input_data={},
            outputs={},
            suspended_signal=None,
            retry_count=0,
            max_retries=1,
            last_error=None,
            created_at=now - 10,
            updated_at=now - 5,
        )
    )
    wf_store.close()

    # Hold distributed lock on wf_active_peer as a live peer worker would
    adapter = get_state_backend_adapter()
    assert adapter.acquire("workflow:wf_active_peer", owner="peer-worker-9", ttl_s=60.0) is True

    try:
        res = recover_execution_startup(control_service=ctrl)
        assert res.workflows_reconciled == 1

        check_store = WorkflowStateStore(wf_path)
        try:
            active_row = check_store.get_run("wf_active_peer")
            orphaned_row = check_store.get_run("wf_orphaned")
            assert active_row is not None and active_row.status == "running"
            assert orphaned_row is not None and orphaned_row.status == "dead_lettered"
        finally:
            check_store.close()

        # Also verify postgres dialect invokes reconciliation even when workflows.sqlite is absent
        wf_path.unlink()
        monkeypatch.setenv("OPENPROGRAM_RELATIONAL_BACKEND", "postgres")
        monkeypatch.setenv("OPENPROGRAM_POSTGRES_DSN", "postgresql://unused")
        called: list[bool] = []
        monkeypatch.setattr(WorkflowEngine, "reconcile_startup", lambda self: (called.append(True), 0)[1])
        pg_fake_store = _MockPgPool(autocommit=True)
        monkeypatch.setattr(
            "openprogram.state.relational.open_relational_store",
            lambda store_name, sqlite_path, **kw: RelationalStore(dialect="postgres", pool=pg_fake_store, store_name=store_name),
        )
        try:
            res_pg = recover_execution_startup(control_service=ctrl)
            assert res_pg.workflows_reconciled == 0
            assert called == [True]
        finally:
            pg_fake_store.close()
    finally:
        reset_state_backend_adapter()
