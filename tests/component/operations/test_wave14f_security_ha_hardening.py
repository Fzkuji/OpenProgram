"""Wave 14F regression & hardening tests covering P0/P1/P2 fixes across Waves 14A–14E."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import gzip
import io
import json
from pathlib import Path
import tarfile
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from openprogram.host.backend.docker import DockerBackend
from openprogram.host.sandbox.network_policy import EgressPolicyEvaluator
from openprogram.host.sandbox.network_runner import DomainProxy
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import (
    APIKeyStore,
    get_api_key_store,
    reset_api_key_store,
)
from openprogram.interfaces.server.routes.execution import sandboxes as sandbox_routes
from openprogram.interfaces.server.routes.identity import dlp as dlp_routes
from openprogram.interfaces.server.routes.settings import analytics as analytics_routes
from openprogram.models.providers.streaming.routing import AdaptiveModelRouter
from openprogram.operations.backup import (
    _decompress_gzip_bounded,
    _restore_postgres_logical,
    _snapshot_postgres_logical,
)
from openprogram.operations.sandbox_manager import SandboxManager
from openprogram.operations.telemetry.exporters import (
    OTLPHttpJsonExporter,
    OTLPJsonCounter,
    OTLPJsonHistogram,
    OTLPJsonTracerProvider,
)
from openprogram.operations.telemetry.trace_store import (
    TraceAnalyticsStore,
    get_trace_analytics_store,
    reset_trace_analytics_store,
)
from openprogram.runtime.conversation.peer_agents.swarm_orchestrator import (
    DistributedSwarmOrchestrator,
    SwarmTaskSpec,
)
from openprogram.runtime.evals.store import get_eval_store, reset_eval_store
from openprogram.runtime.execution import ExecutionStore
from openprogram.runtime.execution.workflow_engine import (
    WorkflowDefinition,
    WorkflowEngine,
    WorkflowRegistry,
    WorkflowStateStore,
)
from openprogram.runtime.execution.workflows import StepDefinition
from openprogram.state.api_batches import BatchJobStore
from openprogram.state.api_files import ApiFileStore
from openprogram.state.audit_chain import (
    AuditChainStore,
    get_audit_chain_store,
    reset_audit_chain_store,
)
from openprogram.state.authority import ROLE_DEFAULT_SCOPES, build_worker_authority
from openprogram.state.backend_adapter import RedisStateAdapter
from openprogram.state.safeguards.dlp import (
    AnomalyDetector,
    DLPPolicy,
    DLPPolicyEngine,
    StreamingDLPFilter,
    get_anomaly_detector,
    get_dlp_engine,
    reset_anomaly_detector,
    reset_dlp_engine,
)
from openprogram.state.object_store import LocalFSObjectStore, unpack_directory_tar_gz
from openprogram.state.org_hierarchy import (
    get_org_hierarchy_store,
    reset_org_hierarchy_store,
)
from openprogram.state.relational import (
    RelationalStore,
    close_shared_postgres_pools,
)
from openprogram.state.secrets.removal import PIIRedactionPolicy


@pytest.fixture(autouse=True)
def _clean_singletons(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENPROGRAM_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("OPENPROGRAM_DISTRIBUTED_CONTROL_PLANE", raising=False)
    monkeypatch.delenv("OPENPROGRAM_RELATIONAL_BACKEND", raising=False)
    monkeypatch.delenv("OPENPROGRAM_POSTGRES_DSN", raising=False)
    reset_dlp_engine()
    reset_anomaly_detector()
    reset_audit_chain_store()
    reset_api_key_store()
    reset_org_hierarchy_store()
    reset_trace_analytics_store()
    reset_eval_store()
    yield
    reset_dlp_engine()
    reset_anomaly_detector()
    reset_audit_chain_store()
    reset_api_key_store()
    reset_org_hierarchy_store()
    reset_trace_analytics_store()
    reset_eval_store()
    close_shared_postgres_pools()


def _owner_state() -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=(),
    )


def _make_test_app() -> tuple[FastAPI, dict[str, str]]:
    raw_app = FastAPI()
    raw_app.include_router(dlp_routes.router)
    analytics_routes.register(raw_app)
    sandbox_routes.register(raw_app)
    app = OwnerAuthMiddleware(raw_app, auth_state=_owner_state())

    orgs = get_org_hierarchy_store()
    orgs.create_org("org_a", "Org A")
    orgs.create_org("org_b", "Org B")
    orgs.create_workspace("ws_a", org_id="org_a", name="WS A")
    orgs.create_workspace("ws_b", org_id="org_b", name="WS B")

    keys = get_api_key_store()
    org_a_key, _ = keys.issue_key(
        "org-a-admin",
        role="admin",
        org_id="org_a",
        workspace_id="ws_a",
    )
    ws_a_member_key, _ = keys.issue_key(
        "ws-a-analytics-only",
        role="member",
        scopes=("analytics:read", "analytics:write"),
        org_id="org_a",
        workspace_id="ws_a",
    )
    return app, {"org_a": org_a_key, "ws_a_analytics_only": ws_a_member_key}


def test_p0_sandbox_driver_options_blocked_docker_network_icc_and_local_cow_egress(
    tmp_path, monkeypatch
) -> None:
    # 1. Tenant driver_options blocklist blocks container escape / attach options
    for opt in (
        "container",
        "internal_network",
        "hardened",
        "proxy_bind_host",
        "proxy_advertise_host",
        "strict_egress",
        "read_only",
        "use_warm_pool",
    ):
        _, err = sandbox_routes._sanitize_driver_options(
            {opt: "evil"},
            driver="docker",
            unrestricted=False,
        )
        assert err is not None and err.status_code == 403

    # 2. DockerBackend rejects reserved networks and enables enable_icc=false
    for bad_net in ("host", "bridge", "none", "default", "container:other", "bad net!"):
        dk = DockerBackend(network=True, internal_network=bad_net)
        with pytest.raises(ValueError):
            dk._resolved_internal_network()

    cmds: list[list[str]] = []

    def _fake_run(cmd, **_kwargs):
        cmds.append(list(cmd))

        class _R:
            def __init__(self, rc: int) -> None:
                self.returncode = rc
                self.stderr = ""

        return _R(1 if cmd[1:3] == ["network", "inspect"] else 0)

    dk_ok = DockerBackend(network=True, strict_egress=True, allowed_domains={"pypi.org": "allow"})
    assert dk_ok._ensure_internal_network(runner=_fake_run) is None
    create_cmd = next(c for c in cmds if c[:3] == ["docker", "network", "create"])
    assert "--internal" in create_cmd
    assert "com.docker.network.bridge.enable_icc=false" in create_cmd

    # 3. Caller cannot attach arbitrary Docker container via SandboxManager.create_sandbox
    mgr = SandboxManager(tmp_path / "sbx.db", root_dir=tmp_path / "sbx")
    try:
        sbx = mgr.create_sandbox(
            driver="docker",
            driver_options={"container": "op-other-tenant"},
        )
        assert sbx["backend_ref"] == f"op-{sbx['sandbox_id']}"

        # 4. local_cow with allowed_domains=None + strict_egress=True enforces proxy / fails closed on Linux
        sbx_strict = mgr.create_sandbox(
            driver="local_cow",
            network_enabled=True,
            allowed_domains=None,
            allowed_ports=(443,),
            driver_options={"strict_egress": True},
        )
        monkeypatch.setattr("sys.platform", "linux")
        with pytest.raises(PermissionError):
            mgr._prepare_local_exec(sbx_strict, "echo hi", sbx_strict["workdir"])

        # With allowed_ports restricted and non-strict, still routes through ManagedEgressProxy (not unrestricted)
        sbx_ports = mgr.create_sandbox(
            driver="local_cow",
            network_enabled=True,
            allowed_domains=None,
            allowed_ports=(8443,),
        )
        _, _, env, mode, _ = mgr._prepare_local_exec(sbx_ports, "echo hi", sbx_ports["workdir"])
        assert mode == "managed_proxy"
        assert "HTTP_PROXY" in env and env["HTTP_PROXY"].startswith("http://openprogram:")
    finally:
        mgr.close()

    # 5. DomainProxy single audit accounting (P2-2)
    ev = EgressPolicyEvaluator({"example.com": "allow"}, allowed_ports=(8443,))
    proxy = DomainProxy({"example.com": "allow"}, "tok", allowed_ports=(8443,), evaluator=ev)

    async def _run_proxy_check():
        dec = proxy.evaluator.evaluate("example.com", port=8443, record=False)
        assert dec.allowed is True
        dec_final = proxy.evaluator.evaluate("example.com", port=8443, resolved_ips=("93.184.216.34",))
        assert dec_final.allowed is True

    asyncio.run(_run_proxy_check())
    assert ev.stats()["allowed"] == 1


def test_p0_attenuated_authority_and_durable_batch_timer_leases(tmp_path) -> None:
    files = ApiFileStore(tmp_path / "files.db", blobs_dir=tmp_path / "files_blob")
    batches = BatchJobStore(tmp_path / "batches.db")
    try:
        up = files.create_file(
            "reqs.jsonl",
            b'{"custom_id":"r1","method":"POST","url":"/v1/chat/completions","body":{"model":"m1","messages":[{"role":"user","content":"hi"}]}}\n',
            purpose="batch",
            workspace_id="ws_member",
        )
        member_auth = {
            "speaker_kind": "api_key",
            "speaker_id": "api_key/k1",
            "speaker_display": "member-key",
            "principal_id": "apikey:k1",
            "authority_tier": "paired",
            "role": "member",
            "scopes": sorted(ROLE_DEFAULT_SCOPES["member"]),
            "workspace_id": "ws_member",
            "org_id": "org_1",
        }
        b = batches.create_batch(
            input_file_id=up["id"],
            endpoint="/v1/chat/completions",
            workspace_id="ws_member",
            org_id="org_1",
            authority=member_auth,
            file_store=files,
        )
        replayed = build_worker_authority(b.get("authority"), fallback_principal="system:batch_worker")
        assert replayed["role"] == "member"
        assert replayed["authority_tier"] == "paired"
        assert replayed["workspace_id"] == "ws_member"

        # Batch expired lease reclaim + bad-input marks failed
        claimed1 = batches.claim_next_pending_batch(worker_id="w1", lease_ttl_s=60)
        assert claimed1 is not None and claimed1["claimed_by"] == "w1"
        batches._store.execute(
            "UPDATE api_batches SET lease_expires_at = 1 WHERE batch_id = ?",
            (b["id"],),
        )
        reclaimed = batches.claim_next_pending_batch(worker_id="w2", lease_ttl_s=60)
        assert reclaimed is not None and reclaimed["claimed_by"] == "w2"

        files.delete_file(up["id"], workspace_id="ws_member")
        with pytest.raises(FileNotFoundError):
            batches.execute_batch(
                b["id"], lambda _item: (200, {}), file_store=files, already_claimed=True
            )
        failed_rec = batches.get_batch(b["id"])
        assert failed_rec is not None and failed_rec["status"] == "failed"

        # Swarm persists caller authority rather than elevating to owner
        orch = DistributedSwarmOrchestrator(state_dir=tmp_path / "swarm_state")
        srec = orch.create_swarm(
            workspace_id="ws_member",
            org_id="org_1",
            tasks=[SwarmTaskSpec(task_id="t1", title="T1", prompt="do work")],
            authority=member_auth,
        )
        assert srec.authority is not None
        assert srec.authority["authority_tier"] == "paired"
        assert srec.authority["role"] == "member"

        # Durable timer lease retries transient failure instead of dropping timer
        wf_store = WorkflowStateStore(tmp_path / "wf.sqlite")
        reg = WorkflowRegistry()
        attempts = {"n": 0}

        def _steps(_inp, rt):
            async def s1(_prev):
                await rt.sleep(10.0, key="k")
                return "ok"

            return [StepDefinition(name="s1", fn=s1)]

        reg.register(WorkflowDefinition(name="t_wf", steps_factory=_steps))
        clock_now = [100.0]
        eng = WorkflowEngine(
            registry=reg,
            state_store=wf_store,
            execution_store=ExecutionStore(tmp_path / "exec"),
            clock=lambda: clock_now[0],
        )
        try:
            wf = asyncio.run(eng.start("t_wf", {}))
            clock_now[0] = 115.0
            orig_resume = eng.resume_from_signal

            async def _flaky_resume(*args, **kwargs):
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise RuntimeError("transient resume glitch")
                return await orig_resume(*args, **kwargs)

            eng.resume_from_signal = _flaky_resume  # type: ignore[method-assign]
            r1 = asyncio.run(eng.process_due_timers())
            assert r1[0]["status"] == "failed"
            tmrs = wf_store.list_timers(wf.execution_id)
            assert tmrs[0]["status"] == "pending"  # Released, not permanently lost!

            clock_now[0] = 125.0
            r2 = asyncio.run(eng.process_due_timers())
            assert r2[0]["status"] == "completed"
            tmrs2 = wf_store.list_timers(wf.execution_id)
            assert tmrs2[0]["status"] == "fired"
        finally:
            eng.close()
    finally:
        files.close()
        batches.close()


def test_p0_dlp_streaming_window_tenant_isolation_and_audit_wiring(tmp_path) -> None:
    # 1. Regex ReDoS & count bounds rejected
    with pytest.raises(ValueError, match="nested quantifiers"):
        DLPPolicy.from_dict({"mode": "redact", "custom_patterns": [["evil", "(a+)+b"]]})
    with pytest.raises(ValueError, match="at most"):
        DLPPolicy.from_dict({
            "mode": "redact",
            "custom_patterns": [[f"p{i}", "abc"] for i in range(40)],
        })

    # 2. StreamingDLPFilter catches split-chunk secrets in both redact & block modes
    db_p = tmp_path / "dlp.sqlite"
    engine_a = DLPPolicyEngine(db_path=db_p)
    engine_b = DLPPolicyEngine(db_path=db_p)
    try:
        engine_a.set_policy(
            DLPPolicy(enabled=True, mode="redact", pii_policy=PIIRedactionPolicy()),
            workspace_id="ws_stream",
        )
        # Cross-worker reload without manual call!
        assert engine_b.get_policy(workspace_id="ws_stream").mode == "redact"

        flt_redact = StreamingDLPFilter(engine_b, workspace_id="ws_stream", holdback_chars=64)
        secret_msg = "Here is token sk-proj-abcdefghijklmnopqrstuvwxyz123456 end"
        emitted: list[str] = []
        for i in range(0, len(secret_msg), 3):
            out, dec = flt_redact.push(secret_msg[i:i + 3])
            assert dec is None
            if out:
                emitted.append(out)
        tail, _ = flt_redact.finish()
        emitted.append(tail)
        joined = "".join(emitted)
        assert "abcdefghijklmnopqrstuvwxyz123456" not in joined

        # Block mode buffers until clean or aborts before emitting blocked token
        engine_a.set_policy(DLPPolicy(enabled=True, mode="block"), workspace_id="ws_block")
        flt_block = StreamingDLPFilter(engine_b, workspace_id="ws_block", holdback_chars=64)
        out1, dec1 = flt_block.push("leak sk-12345")
        assert out1 == ""
        out2, dec2 = flt_block.push("67890abcdefghij")
        assert out2 == ""
        out3, dec3 = flt_block.push("klmnopqrstuvwxyz!")
        assert out3 == "" and dec3 is not None and dec3.blocked is True

        # Audit chain .append() works without AttributeError + AnomalyDetector persists alerts
        chain = get_audit_chain_store()
        engine_b.inspect_text(
            "secret=sk-testsecretkey1234567890abcdef",
            direction="response_egress",
            workspace_id="ws_stream",
            record_audit=True,
        )
        entries = chain.query(category="dlp")
        assert len(entries) >= 1 and entries[0].action == "dlp.redact"

        det = get_anomaly_detector()
        alerts = det.record_event("user_x", dlp_hits=10)
        assert alerts and alerts[0].kind == "dlp_burst"
        det2 = AnomalyDetector(persist=True)
        try:
            assert any(a.actor_key == "user_x" for a in det2.get_alerts("user_x"))
        finally:
            det2.close()
    finally:
        engine_a.close()
        engine_b.close()

    # 3. Org-scoped tenant isolation & evals:write check on analytics/DLP routes
    app, tokens = _make_test_app()
    client = TestClient(app, base_url="http://127.0.0.1:18100")

    # org_a key CANNOT read or write ws_b (org_b's workspace)
    r_dlp_forb = client.put(
        "/api/identity/dlp",
        headers={"Authorization": f"Bearer {tokens['org_a']}"},
        json={"scope_type": "workspace", "scope_id": "ws_b", "mode": "off", "enabled": False},
    )
    assert r_dlp_forb.status_code == 403

    r_anom_all = client.get(
        "/api/identity/dlp/anomalies?actor_key=workspace:ws_b",
        headers={"Authorization": f"Bearer {tokens['org_a']}"},
    )
    # Restricted to caller's own principal rather than dumping ws_b!
    assert r_anom_all.status_code == 200
    assert all(a["actor_key"] != "workspace:ws_b" for a in r_anom_all.json()["alerts"])

    ts = get_trace_analytics_store()
    ts.record_trace(trace_id="tr_b", workspace_id="ws_b", status="failed")
    ts.record_trace(trace_id="tr_a", workspace_id="ws_a", status="failed")
    assert client.get(
        "/api/analytics/traces/tr_a",
        headers={"Authorization": f"Bearer {tokens['org_a']}"},
    ).status_code == 200
    assert client.get(
        "/api/analytics/traces/tr_b",
        headers={"Authorization": f"Bearer {tokens['org_a']}"},
    ).status_code == 403

    # Key lacking evals:write gets 403 on promote-eval; cross-workspace suite_id gets 403
    assert client.post(
        "/api/analytics/traces/tr_a/promote-eval",
        headers={"Authorization": f"Bearer {tokens['ws_a_analytics_only']}"},
        json={},
    ).status_code == 403

    get_eval_store().create_suite("WS B Suite", [], suite_id="suite_b", workspace_id="ws_b")
    assert client.post(
        "/api/analytics/traces/tr_a/promote-eval",
        headers={"Authorization": f"Bearer {tokens['org_a']}"},
        json={"suite_id": "suite_b"},
    ).status_code == 403

    # Also verify org-scoped actor (workspace_id=None) enforces org membership
    org_actor = {
        "speaker_kind": "oidc",
        "speaker_id": "oidc/org_a_admin",
        "speaker_display": "org-a-oidc",
        "principal_id": "oidc:org_a_admin",
        "authority_tier": "paired",
        "interaction": "non-interactive",
        "role": "admin",
        "scopes": ["dlp:*", "analytics:*", "evals:*"],
        "org_id": "org_a",
        "workspace_id": None,
    }
    assert dlp_routes._resolve_scope("workspace", "ws_a", org_actor)[3] is True
    assert dlp_routes._resolve_scope("workspace", "ws_b", org_actor)[3] is False


def test_p1_postgres_pool_tx_cleanup_pitr_object_store_otlp_redis_and_router(tmp_path) -> None:
    # 1. _pooled_transaction ALWAYS exits pool context when BEGIN or SQL raises
    events: list[str] = []

    class _FailBeginConn:
        autocommit = True

        def execute(self, sql: str, params=()):
            del params
            u = sql.strip().upper()
            if u == "BEGIN":
                raise RuntimeError("begin boom")
            events.append(u)
            return None

    class _Pool:
        @contextmanager
        def connection(self):
            events.append("enter")
            try:
                yield _FailBeginConn()
            finally:
                events.append("exit")

    st = RelationalStore(dialect="postgres", pool=_Pool(), store_name="tx_fail_test")
    events.clear()
    with pytest.raises(RuntimeError, match="begin boom"):
        with st.transaction():
            pass
    assert events == ["enter", "ROLLBACK", "exit"]

    # 2. PITR logical snapshot & restore + bounded gzip
    src_store = RelationalStore(dialect="sqlite", db_path=tmp_path / "pitr_src.db", store_name="pitr_src")
    src_store.execute("CREATE TABLE t1 (id INTEGER PRIMARY KEY, doc TEXT)")
    src_store.execute("INSERT INTO t1 (id, doc) VALUES (1, ?)", (json.dumps({"k": "v"}),))
    snap = _snapshot_postgres_logical(src_store, tables=["t1"])
    src_store.close()

    dst_store = RelationalStore(dialect="sqlite", db_path=tmp_path / "pitr_dst.db", store_name="pitr_dst")
    dst_store.execute("CREATE TABLE t1 (id INTEGER PRIMARY KEY, doc TEXT)")
    restored = _restore_postgres_logical(snap, dst_store)
    assert restored == ["postgres:t1"]
    dst_store.close()

    big_gz = gzip.compress(b"a" * 2048)
    with pytest.raises(ValueError, match="uncompressed limit"):
        _decompress_gzip_bounded(big_gz, max_bytes=1024)

    # 3. ObjectStore segment-boundary list_keys + tar bounds
    obj_store = LocalFSObjectStore(tmp_path / "obj")
    obj_store.put("ws_1/a.txt", b"a")
    obj_store.put("ws_10/b.txt", b"b")
    assert obj_store.list_keys("ws_1") == ["ws_1/a.txt"]

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        ti = tarfile.TarInfo("big.txt")
        ti.size = 512
        tar.addfile(ti, io.BytesIO(b"x" * 512))
    with pytest.raises(ValueError, match="declared size exceeds limit"):
        unpack_directory_tar_gz(buf.getvalue(), tmp_path / "tar_out", max_total_bytes=100)

    # 4. OTLP cardinality cap + trace tree virtual turn root depth >= 2
    cnt = OTLPJsonCounter("req_total", max_series=16)
    for i in range(30):
        cnt.add(1, {"idx": str(i)})
    snap_m = cnt.snapshot_otlp(1000)
    assert snap_m is not None and len(snap_m["sum"]["dataPoints"]) == 17  # 16 + overflow
    hist = OTLPJsonHistogram("dur", max_series=16)
    for i in range(25):
        hist.record(float(i), {"idx": str(i)})
    assert len(hist.snapshot_otlp(1000)["histogram"]["dataPoints"]) == 17

    exp = OTLPHttpJsonExporter("http://localhost:4318")
    tp = OTLPJsonTracerProvider(exp, max_batch_size=100, flush_interval_s=None)
    assert tp._flush_thread is None
    tp.shutdown()

    ts = TraceAnalyticsStore(db_path=tmp_path / "tree.db")
    try:
        ts.record_trace(trace_id="tr_deep", status="completed", latency_ms=50.0)
        ts.record_span("tr_deep", span_id="sp_llm_1", parent_span_id="sp_turn_1", name="chat", kind="llm")
        ts.record_span("tr_deep", span_id="sp_tool_1", parent_span_id="sp_turn_1", name="bash", kind="tool")
        tree = ts.get_trace_tree("tr_deep")
        assert tree is not None and tree["max_depth"] >= 2
    finally:
        ts.close()

    # 5. Redis priority bucket anti-starvation + dedupe race
    class _FullRedis:
        def __init__(self) -> None:
            self.kv: dict[str, bytes] = {}
            self.sets: dict[str, set[str]] = {}
            self.zsets: dict[str, dict[str, float]] = {}

        def get(self, k: str):
            return self.kv.get(k)

        def mget(self, ks):
            return [self.kv.get(k) for k in ks]

        def set(self, k: str, v: bytes, nx: bool = False, ex: int | None = None):
            del ex
            val = v if isinstance(v, bytes) else str(v).encode()
            if nx and k in self.kv:
                return False
            self.kv[k] = val
            return True

        def delete(self, *ks):
            return sum(1 for k in ks if self.kv.pop(k, None) is not None)

        def sadd(self, k: str, *vs):
            s = self.sets.setdefault(k, set())
            for v in vs:
                s.add(str(v))

        def smembers(self, k: str):
            return set(self.sets.get(k, set()))

        def srem(self, k: str, *vs):
            s = self.sets.get(k, set())
            for v in vs:
                s.discard(str(v))

        def zadd(self, k: str, m: dict[str, float]):
            self.zsets.setdefault(k, {}).update({str(a): float(b) for a, b in m.items()})

        def zrangebyscore(self, k: str, lo: Any, hi: Any, *, start: int = 0, num: int | None = None):
            lo_v = float("-inf") if lo == "-inf" else float(str(lo).lstrip("("))
            hi_v = float("inf") if hi == "+inf" else float(hi)
            items = [(m, s) for m, s in self.zsets.get(k, {}).items() if lo_v <= s <= hi_v]
            items.sort(key=lambda x: (x[1], x[0]))
            res = [m for m, _ in items]
            return res[start:None if num is None else start + num]

        def zrem(self, k: str, *ms):
            z = self.zsets.get(k, {})
            for m in ms:
                z.pop(str(m), None)

        def zcard(self, k: str) -> int:
            return len(self.zsets.get(k, {}))

        def zcount(self, k: str, lo: Any, hi: Any) -> int:
            return len(self.zrangebyscore(k, lo, hi))

    clock_t = [100.0]
    rq = RedisStateAdapter(client=_FullRedis(), clock=lambda: clock_t[0])
    # Flood 80 low-priority jobs BEFORE high-priority job
    for i in range(80):
        rq.enqueue("q", f"low-{i}".encode(), priority=0)
    hi_id = rq.enqueue("q", b"high-priority", priority=10)
    leased = rq.lease_next("q", consumer="c1")
    assert leased is not None and leased.job_id == hi_id and leased.payload == b"high-priority"
    assert rq.ack("q", hi_id, consumer="c1") is True

    # 6. Router CAS exhaustion does NOT clobber peer stats
    class _ContendedKV:
        def __init__(self) -> None:
            self.data = json.dumps({"provider": "p", "model_id": "m", "samples": 99, "ewma_latency_ms": 50.0}).encode()
            self.set_calls = 0

        def get(self, ns, k):
            del ns, k
            return self.data

        def cas(self, ns, k, expected, new_val, ttl_s=None):
            del ns, k, expected, new_val, ttl_s
            return False  # Force CAS exhaustion

        def set(self, ns, k, val, ttl_s=None):
            del ns, k, val, ttl_s
            self.set_calls += 1

    kv_contended = _ContendedKV()
    router = AdaptiveModelRouter(adapter=kv_contended)
    router.record_outcome("p", "m", latency_ms=100.0, ok=True)
    assert kv_contended.set_calls == 0  # Did NOT clobber peer stats!
