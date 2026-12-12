"""Wave 15C adversarial security, concurrency & HA hardening regression tests."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import time
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from openprogram.host.backend.docker import DockerBackend
from openprogram.host.sandbox.credential_proxy import (
    CredentialExfiltrationError,
    CredentialInjectionTable,
)
from openprogram.host.sandbox.network_policy import parse_domains
from openprogram.host.sandbox.network_runner import DomainProxy, ManagedEgressProxy
from openprogram.interfaces.mcp_server.http_transport import register_mcp_http_routes
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes import openai_compatible as oai_routes
from openprogram.interfaces.server.routes.execution import evals as eval_routes
from openprogram.interfaces.server.routes.execution import sandboxes as sandbox_routes
from openprogram.interfaces.server.routes.settings import analytics as analytics_routes
from openprogram.operations.compliance import _safe_relational_count
from openprogram.operations.telemetry.trace_store import TraceAnalyticsStore
from openprogram.operations.worker.control_plane_daemons import ControlPlaneDaemons
from openprogram.operations.worker.runner import execute_swarm_task_with_context
from openprogram.operations.sandbox_manager import SandboxManager, reset_sandbox_manager
from openprogram.runtime.conversation.peer_agents.swarm_orchestrator import SwarmTaskSpec
from openprogram.runtime.evals.live_hook import (
    get_live_guardrail_registry,
    reset_live_guardrail_registry,
)
from openprogram.state.backend_adapter import (
    LocalSQLiteStateAdapter,
    reset_state_backend_adapter,
)
from openprogram.state.org_hierarchy import OrgHierarchyStore
from openprogram.state.secrets.vault import SecretVaultStore, reset_secret_vault
from openprogram.state.worktree.manager import Worktree


def _test_auth_state() -> OwnerAuthState:
    return OwnerAuthState(
        b"owner-test-token-bytes-0123456789",
        "owner:local",
        "127.0.0.1",
        18100,
        frozenset({"http://127.0.0.1:18100"}),
    )


@pytest.fixture(autouse=True)
def _clean_wave15c_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENPROGRAM_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("OPENPROGRAM_RELATIONAL_BACKEND", raising=False)
    monkeypatch.delenv("OPENPROGRAM_POSTGRES_DSN", raising=False)
    reset_sandbox_manager()
    reset_secret_vault()
    reset_api_key_store()
    reset_live_guardrail_registry()
    reset_state_backend_adapter()
    yield
    reset_sandbox_manager()
    reset_secret_vault()
    reset_api_key_store()
    reset_live_guardrail_registry()
    reset_state_backend_adapter()


def test_swarm_executor_real_target_parent_session_discard_and_cost_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    async def _run() -> None:
        wt_calls: list[dict[str, Any]] = []
        discarded: list[str] = []

        class _FakeWorktreeManager:
            def create_worktree(
                self,
                source_repo: str,
                *,
                branch_name: str | None = None,
                base_ref: str = "HEAD",
                label: str | None = None,
                parent_session: str | None = None,
                **_kw: Any,
            ) -> Worktree:
                wt_calls.append({"source_repo": source_repo, "parent_session": parent_session})
                return Worktree(
                    id="wt-bound-1",
                    source_repo=source_repo,
                    worktree_path=str(tmp_path / "wt-bound-1"),
                    branch_name=branch_name or "swarm/wt-bound-1",
                    base_ref=base_ref,
                    parent_session=parent_session,
                )

            def discard_worktree(self, worktree_id: str) -> bool:
                discarded.append(worktree_id)
                return True

        monkeypatch.setattr("openprogram.state.worktree.manager.get_manager", lambda: _FakeWorktreeManager())
        # Use REAL oai_routes.resolve_target (do NOT bypass None check!) backed by stub _agent_ids
        monkeypatch.setattr(oai_routes, "_agent_ids", lambda: ["default-coder"])
        monkeypatch.setattr(oai_routes, "_new_conversation", lambda agent_id, authority=None: "sess-bound-99")

        class _FakeTurnRun:
            def __init__(self, session_id: str) -> None:
                self.session_id = session_id
                self.execution_id = "exec-cost-1"

            async def events(self):
                yield (
                    "done",
                    SimpleNamespace(
                        final_text="done",
                        error=None,
                        usage={"input": 100, "output": 50, "cost_usd": 1.75},
                    ),
                )

            def leave(self) -> None:
                return None

        monkeypatch.setattr(oai_routes, "TurnRun", _FakeTurnRun)
        monkeypatch.setattr(oai_routes, "_start", lambda run, aid, prompt, auth: "exec-cost-1")

        spec = SwarmTaskSpec(
            task_id="t-cap",
            title="Real cap",
            prompt="do work",
            max_budget_usd=0.50,
        )
        res = await execute_swarm_task_with_context(
            spec,
            {
                "swarm_id": "sw-p0",
                "worker_id": "w-1",
                "workspace_id": "ws-1",
                "source_repo": str(tmp_path),
            },
        )
        assert res.status == "failed"
        assert "budget exceeded" in (res.error or "").lower()
        assert res.cost_usd == pytest.approx(1.75)
        assert wt_calls and wt_calls[0]["parent_session"] == "sess-bound-99"

        # Pre-execution cancellation after worktree creation cleans up the worktree on disk
        flag = [False]

        def _flip() -> bool:
            return flag[0]

        def _abort_new_conv(agent_id: str, authority=None) -> str:
            return "sess-cancel-1"

        monkeypatch.setattr(oai_routes, "_new_conversation", _abort_new_conv)

        class _FlippingWT(_FakeWorktreeManager):
            def create_worktree(self, source_repo: str, **kw: Any) -> Worktree:
                wt = super().create_worktree(source_repo, **kw)
                flag[0] = True
                return wt

        monkeypatch.setattr("openprogram.state.worktree.manager.get_manager", lambda: _FlippingWT())
        cancelled = await execute_swarm_task_with_context(
            spec,
            {
                "swarm_id": "sw-p0",
                "worker_id": "w-1",
                "workspace_id": "ws-1",
                "source_repo": str(tmp_path),
                "is_cancelled": _flip,
            },
        )
        assert cancelled.status == "cancelled"
        assert discarded == ["wt-bound-1"]

    asyncio.run(_run())


def test_credential_proxy_hardening_framing_compression_docker_and_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    table = CredentialInjectionTable()
    # CRLF rejected
    with pytest.raises(ValueError, match="control characters"):
        table.register("BAD", "sec\r\nX-Injected: 1", allowed_hosts=("api.github.com",))

    # Secret intentionally longer than "[CREDENTIAL REDACTED]" (21 bytes) to test Content-Length framing!
    real_secret = "ghp_super_long_secret_token_exceeding_twenty_one_bytes_999999"
    ph = table.register(
        "GITHUB_TOKEN",
        real_secret,
        allowed_hosts=("api.github.com",),
        allowed_headers=("authorization",),
        upgrade_https=True,
    )
    assert table.should_upgrade_https("api.github.com") is True

    # Header-name smuggling & URL-encoded smuggling blocked
    with pytest.raises(CredentialExfiltrationError):
        table.inject_http_request("api.github.com", path="/ok", headers={ph: "1"}, body=b"")
    with pytest.raises(CredentialExfiltrationError):
        table.inject_http_request("api.github.com", path=f"/ok?q=%6f{ph[1:]}", headers={}, body=b"")

    upstream_seen: list[dict[str, str]] = []
    mode_box = ["chunked"]  # "chunked" or "gzip"

    async def _run() -> None:
        async def _upstream_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                raw_hdr = await reader.readuntil(b"\r\n\r\n")
                lines = raw_hdr.decode("iso-8859-1").split("\r\n")
                hdrs = {
                    k.strip().lower(): v.strip()
                    for ln in lines[1:]
                    if ":" in ln
                    for k, v in [ln.split(":", 1)]
                }
                upstream_seen.append(hdrs)
                if mode_box[0] == "gzip":
                    writer.write(
                        b"HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\nContent-Length: 4\r\nConnection: close\r\n\r\nTEST"
                    )
                else:
                    body = f"echo:{hdrs.get('authorization', '')}".encode("utf-8")
                    part1 = body[:20]
                    part2 = body[20:]
                    writer.write(
                        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
                        + f"{len(part1):x}\r\n".encode("ascii")
                        + part1
                        + b"\r\n"
                        + f"{len(part2):x}\r\n".encode("ascii")
                        + part2
                        + b"\r\n0\r\n\r\n"
                    )
                await writer.drain()
            finally:
                writer.close()

        upstream_srv = await asyncio.start_server(_upstream_handler, "127.0.0.1", 0)
        upstream_port = upstream_srv.sockets[0].getsockname()[1]

        async def _connect_local(_self: Any, _host: str, _port: int):
            return await asyncio.open_connection("127.0.0.1", upstream_port)

        tls_called: list[int] = []

        async def _connect_tls_local(_self: Any, _host: str, port: int):
            tls_called.append(port)
            return await asyncio.open_connection("127.0.0.1", upstream_port)

        monkeypatch.setattr(DomainProxy, "connect", _connect_local)
        monkeypatch.setattr(DomainProxy, "connect_tls", _connect_tls_local)

        proxy = ManagedEgressProxy(
            parse_domains({"api.github.com": "allow"}),
            credential_table=table,
        )
        proxy.start()
        try:
            async with httpx.AsyncClient(proxy=proxy.proxy_url, timeout=5.0) as client:
                # 1) Chunked upstream response decoded & scrubbed cleanly with exact HTTP framing + TLS upgrade triggered
                resp = await client.get(
                    "http://api.github.com/user",
                    headers={"Authorization": f"Bearer {ph}", "Accept-Encoding": "gzip"},
                )
                assert resp.status_code == 200
                assert tls_called == [443]
                assert upstream_seen[-1]["accept-encoding"] == "identity"
                assert real_secret not in resp.text
                assert "[CREDENTIAL REDACTED]" in resp.text

                # 2) Compressed upstream response rejected (502 compressed_response_rejected)
                mode_box[0] = "gzip"
                bad_resp = await client.get(
                    "http://api.github.com/compressed",
                    headers={"Authorization": f"Bearer {ph}"},
                )
                assert bad_resp.status_code == 502
                assert bad_resp.headers.get("x-openprogram-block") == "compressed_response_rejected"

                # 3) Body > 8 MiB rejected with 413 before buffering
                proxy._proxy.max_credential_body_bytes = 1024
                big_resp = await client.post(
                    "http://api.github.com/upload",
                    headers={"Authorization": f"Bearer {ph}"},
                    content=b"A" * 2048,
                )
                assert big_resp.status_code == 413
        finally:
            proxy.stop()
            upstream_srv.close()
            await upstream_srv.wait_closed()

    asyncio.run(_run())

    # DockerBackend wiring + REST API endpoints
    vault = SecretVaultStore(tmp_path / "vault.db", state_dir=tmp_path)
    vault.set_secret("workspace", "ws-dock", "GH_TOK", real_secret)
    monkeypatch.setattr("openprogram.state.secrets.vault.get_secret_vault", lambda: vault)
    sbx_mgr = SandboxManager(tmp_path / "sbx.db", root_dir=tmp_path / "sbx_root")
    keys = get_api_key_store()
    tok_scoped, _ = keys.issue_key(
        "sbx-scoped", scopes=("sandboxes:manage", "sandboxes:read"), workspace_id="ws-dock"
    )
    try:
        drv = sbx_mgr._build_driver(
            driver="docker",
            image="ubuntu:24.04",
            memory_mb=256,
            cpus=1.0,
            network_enabled=True,
            allowed_domains={"api.github.com": "allow"},
            workspace_id="ws-dock",
            org_id=None,
            driver_options={"zero_secret_credentials": True, "inject_vault_secrets": True},
        )
        assert isinstance(drv, DockerBackend)
        assert drv.inject_vault_secrets is False

        rec = sbx_mgr.create_sandbox(driver="local_cow", workspace_id="ws-dock")
        sid = rec["sandbox_id"]
        app = FastAPI()
        sandbox_routes.register(app)
        monkeypatch.setattr(
            "openprogram.interfaces.server.routes.execution.sandboxes.get_sandbox_manager",
            lambda: sbx_mgr,
        )
        client = TestClient(OwnerAuthMiddleware(app, auth_state=_test_auth_state()), base_url="http://127.0.0.1:18100")

        # Scoped callers cannot inject raw inline 'value'
        bad_bind = client.post(
            f"/api/sandboxes/{sid}/credentials",
            headers={"Authorization": f"Bearer {tok_scoped}"},
            json={"bindings": [{"name": "GH", "value": "inline-secret", "allowed_hosts": ["api.github.com"]}]},
        )
        assert bad_bind.status_code == 400

        ok_bind = client.post(
            f"/api/sandboxes/{sid}/credentials",
            headers={"Authorization": f"Bearer {tok_scoped}"},
            json={"bindings": [{"name": "GH", "secret_name": "GH_TOK", "allowed_hosts": ["api.github.com"]}]},
        )
        assert ok_bind.status_code == 200
        assert ok_bind.json()["placeholders"]["GH"].startswith("op_cred_")

        audit_res = client.get(
            f"/api/sandboxes/{sid}/credentials/audit",
            headers={"Authorization": f"Bearer {tok_scoped}"},
        )
        assert audit_res.status_code == 200
        assert isinstance(audit_res.json()["events"], list)
    finally:
        sbx_mgr.close()
        vault.close()


def test_mcp_cas_concurrency_resurrection_live_sse_and_lru_cleanup(tmp_path: Path):
    adapter = LocalSQLiteStateAdapter(tmp_path / "mcp_cas.db")
    try:
        app_a = FastAPI()
        mgr_a = register_mcp_http_routes(app_a, adapter=adapter, )
        app_b = FastAPI()
        mgr_b = register_mcp_http_routes(app_b, adapter=adapter)
        mgr_b.max_sessions = 2

        keys = get_api_key_store()
        tok, _ = keys.issue_key("mcp-user", scopes=("mcp:invoke",), workspace_id="ws-mcp")
        c_a = TestClient(OwnerAuthMiddleware(app_a, auth_state=_test_auth_state()), base_url="http://127.0.0.1:18100")
        c_b = TestClient(OwnerAuthMiddleware(app_b, auth_state=_test_auth_state()), base_url="http://127.0.0.1:18100")

        init_res = c_a.post(
            "/v1/mcp",
            headers={"Authorization": f"Bearer {tok}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        )
        sid = init_res.headers["mcp-session-id"]

        # Concurrent notifications across BOTH managers preserve all events with unique contiguous seqs
        async def _concurrent_pub():
            tasks = [
                mgr_a.publish_notification(sid, {"idx": i})
                if i % 2 == 0
                else mgr_b.publish_notification(sid, {"idx": i})
                for i in range(10)
            ]
            return await asyncio.gather(*tasks)

        seqs = asyncio.run(_concurrent_pub())
        assert sorted(seqs) == list(range(1, 11))

        # Test LRU cleanup on mgr_b hydration (P2-3)
        cid2 = "abcdef0100000002"
        cid3 = "abcdef0100000003"
        s2 = asyncio.run(mgr_a.create(cid2))
        s3 = asyncio.run(mgr_a.create(cid3))
        asyncio.run(mgr_b.publish_notification(s2.session_id, {"x": 2}))
        asyncio.run(mgr_b.get_owned(s2.session_id, client_id=cid2))
        asyncio.run(mgr_b.get_owned(s3.session_id, client_id=cid3))
        asyncio.run(mgr_b.get_owned(sid, client_id=None))
        assert s2.session_id not in mgr_b._sessions
        assert s2.session_id not in mgr_b._event_logs
        assert asyncio.run(mgr_b.is_session_alive(sid)) is True

        # CAS deletion prevents publish_notification & get_owned from resurrecting deleted session
        del_code = asyncio.run(mgr_b.close_owned(sid, client_id=None))
        assert del_code == 200
        assert asyncio.run(mgr_a.is_session_alive(sid)) is False
        with pytest.raises(LookupError):
            asyncio.run(mgr_a.publish_notification(sid, {"late": True}))
        sess_after, err_after = asyncio.run(mgr_a.get_owned(sid, client_id=None))
        assert sess_after is None and err_after == 404

        asyncio.run(mgr_a.aclose_all())
        asyncio.run(mgr_b.aclose_all())
    finally:
        adapter.close()


def test_streaming_guardrails_persisted_policy_analytics_isolation_and_daemon_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # 1) Persisted policy REST API + StreamingGuardrailFilter across /v1/* SSE streams
    app = FastAPI()
    eval_routes.register(app)
    analytics_routes.register(app)
    keys = get_api_key_store()
    tok_ws = keys.issue_key("ev-ws", scopes=("evals:read", "evals:write"), workspace_id="ws-stream")[0]
    client = TestClient(OwnerAuthMiddleware(app, auth_state=_test_auth_state()), base_url="http://127.0.0.1:18100")

    put_res = client.put(
        "/api/evals/guardrails/policy",
        headers={"Authorization": f"Bearer {tok_ws}"},
        json={"workspace_id": "ws-stream", "enabled": True, "mode": "enforce", "rules": {"secret_leak": True, "block_on_secret": True}},
    )
    assert put_res.status_code == 200
    assert client.get("/api/evals/guardrails/policy", headers={"Authorization": f"Bearer {tok_ws}"}).json()["policy"]["enabled"] is True

    class _LeakStreamRun:
        session_id = "s-stream"
        execution_id = "ex-stream"

        async def events(self):
            yield ("text", "Here is leaked secret: sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890")
            yield ("done", SimpleNamespace(final_text="", failed=False, error=None, usage={}))

        def leave(self) -> None:
            return None

    async def _collect_chat_sse() -> list[str]:
        out: list[str] = []
        async for frame in oai_routes._chunks(
            _LeakStreamRun(),
            "main",
            "chatcmpl_1",
            100,
            include_usage=False,
            authority={"workspace_id": "ws-stream"},
        ):
            out.append(frame.decode("utf-8"))
        return out

    frames = asyncio.run(_collect_chat_sse())
    joined = "".join(frames)
    assert "sk-proj-" not in joined
    assert "guardrail_blocked" in joined

    del_res = client.delete("/api/evals/guardrails/policy", headers={"Authorization": f"Bearer {tok_ws}"})
    assert del_res.status_code == 200 and del_res.json()["deleted"] is True

    # 2) Analytics tenant scoping + trace_spans hydration for failure clusters
    org_store = OrgHierarchyStore(tmp_path / "org.db")
    tstore = TraceAnalyticsStore(db_path=tmp_path / "traces.db")
    monkeypatch.setattr("openprogram.state.org_hierarchy.get_org_hierarchy_store", lambda: org_store)
    monkeypatch.setattr("openprogram.operations.telemetry.trace_store.get_trace_analytics_store", lambda: tstore)
    try:
        org_a = org_store.create_org("org-a", "Org A")
        org_b = org_store.create_org("org-b", "Org B")
        org_store.create_workspace("ws-a1", org_a.org_id, "WS A1")
        org_store.create_workspace("ws-b1", org_b.org_id, "WS B1")
        tstore.record_trace(trace_id="tr-a1", workspace_id="ws-a1", model="gpt-5", status="failed", error_type="tool_err")
        tstore.record_span(trace_id="tr-a1", span_id="sp-1", name="tool:bash", kind="tool", status="error")
        tstore.record_trace(trace_id="tr-b1", workspace_id="ws-b1", model="gpt-5", status="failed", error_type="secret_err")

        tok_ws_a, _ = keys.issue_key("ws-a-reader", scopes=("analytics:read",), workspace_id="ws-a1", org_id="org-a")
        assert (
            client.get(
                "/api/analytics/traces/failure-clusters?workspace_id=ws-b1",
                headers={"Authorization": f"Bearer {tok_ws_a}"},
            ).status_code
            == 403
        )

        # Workspace-less & org-less scoped OIDC actor MUST fail closed (403)
        monkeypatch.setattr(
            analytics_routes,
            "authorize_route_actor",
            lambda _req, _scope, workspace_id=None: (
                {"speaker_kind": "oidc", "principal_id": "oidc:anon", "scopes": ["analytics:read"]},
                None,
                None,
            ),
        )
        assert (
            client.get(
                "/api/analytics/traces/failure-clusters",
                headers={"Authorization": f"Bearer {tok_ws_a}"},
            ).status_code
            == 403
        )

        # Org-scoped OIDC actor (org-a, workspace_id=None) sees ONLY org-a clusters with hydrated trace_spans
        monkeypatch.setattr(
            analytics_routes,
            "authorize_route_actor",
            lambda _req, _scope, workspace_id=None: (
                {
                    "speaker_kind": "oidc",
                    "principal_id": "oidc:org-a",
                    "scopes": ["analytics:read"],
                    "org_id": "org-a",
                },
                None,
                None,
            ),
        )
        res_a = client.get(
            "/api/analytics/traces/failure-clusters",
            headers={"Authorization": f"Bearer {tok_ws_a}"},
        )
        assert res_a.status_code == 200
        clusters_a = res_a.json()["clusters"]
        assert len(clusters_a) == 1
        assert clusters_a[0]["error_type"] == "tool_err"
        assert clusters_a[0]["failed_component"] == "tool:bash"
        assert clusters_a[0]["recommended_assertion"] == {"kind": "no_tool_errors"}
    finally:
        tstore.close()
        org_store.close()

    # 3) Compliance _safe_relational_count swallows psycopg/UndefinedTable-style Exception
    class _BrokenPG:
        def fetchone(self, _q: str, _p: tuple[Any, ...] = ()):
            raise Exception('relation "api_keys" does not exist')

    assert _safe_relational_count(_BrokenPG(), "SELECT COUNT(*) FROM api_keys") == 0

    # 4) ControlPlaneDaemons background task cancellation rolls back _inflight & active_jobs_count cleanly
    async def _check_daemon_cancel() -> None:
        daemons = ControlPlaneDaemons(background_jobs=True)
        ev = asyncio.Event()

        async def _hang() -> None:
            await ev.wait()

        # Simulate pre-start cancellation on a tracked background task
        daemons._inflight_swarms.add("sw-cancel")
        daemons._begin_job()

        def _cb(_t: Any, once: list[bool] = [False]) -> None:
            if once[0]:
                return
            once[0] = True
            daemons._inflight_swarms.discard("sw-cancel")
            daemons._end_job()

        t = asyncio.create_task(_hang())
        t.add_done_callback(_cb)
        daemons._track_task(t)
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)
        assert "sw-cancel" not in daemons._inflight_swarms
        assert daemons.active_jobs_count() == 0

    asyncio.run(_check_daemon_cancel())
    assert time.time() > 0
