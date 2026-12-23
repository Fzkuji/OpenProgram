"""Wave 12E tests: immutable billing + Stripe metering, VCR matrix/PR gates, Streamable HTTP MCP & OAuth refresh."""
from __future__ import annotations

import asyncio
from pathlib import Path
import time

from fastapi import FastAPI
import httpx
import pytest
from starlette.testclient import TestClient

from openprogram.extensions.mcp.token_storage import (
    FileTokenStorage,
    refresh_all_expiring_mcp_tokens,
)
from openprogram.interfaces.mcp_server.http_transport import register_mcp_http_routes
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import (
    get_api_key_store,
    reset_api_key_store,
)
from openprogram.interfaces.server.routes.execution import evals as _routes_evals
from openprogram.interfaces.server.routes.settings import usage as _routes_usage
from openprogram.models.usage.event import UsageEvent
from openprogram.models.usage.ledger import UsageLedger
from openprogram.operations.billing import (
    BillingPeriodStore,
    StripeMeterExporter,
    reset_billing_period_store,
)
from openprogram.operations.worker.idle_reaper import IdleResourceReaper
from openprogram.runtime.evals import (
    AgentVCRCassette,
    EvalAssertion,
    EvalCase,
    EvalRunner,
    capture_execution_to_cassette,
    get_eval_store,
    reset_eval_store,
)
from openprogram.runtime.execution import AttemptStore, ExecutionCheckpointStore, ExecutionStore
from openprogram.runtime.execution.model import ExecutionStatus
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken


def _setup_state_env(monkeypatch, tmp_path: Path) -> Path:
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(state_dir))
    return state_dir


def _auth_state() -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=frozenset({"http://127.0.0.1:18100"}),
    )


def test_immutable_billing_period_stripe_meter_export_and_routes(monkeypatch, tmp_path: Path):
    _setup_state_env(monkeypatch, tmp_path)
    reset_api_key_store()
    ledger = UsageLedger(tmp_path / "usage.sqlite")
    store = BillingPeriodStore(tmp_path / "billing.sqlite")
    keys = get_api_key_store()
    try:
        ledger.append(
            UsageEvent(
                ts=1_700_000_100.0,
                workspace_id="ws_alpha",
                provider="anthropic",
                model_id="claude-sonnet-4",
                call_kind="turn",
                input_tokens=100,
                output_tokens=50,
                total_tokens=150,
                cost_total=0.05,
                cost_source="catalog",
            )
        )
        ledger.append(
            UsageEvent(
                ts=1_700_000_200.0,
                workspace_id="ws_beta",
                provider="anthropic",
                model_id="claude-sonnet-4",
                call_kind="turn",
                input_tokens=400,
                output_tokens=100,
                total_tokens=500,
                cost_total=0.20,
                cost_source="catalog",
            )
        )

        # Immutable period finalization + idempotency
        p1 = store.finalize_period("ws_alpha", 1_700_000_000.0, 1_700_001_000.0, ledger=ledger)
        assert p1.status == "finalized"
        assert p1.total_tokens == 150
        assert p1.total_cost_usd == 0.05
        assert store.verify_integrity(p1.period_id) is True

        # Recording late event after finalization cannot mutate already finalized period
        ledger.append(
            UsageEvent(
                ts=1_700_000_300.0,
                workspace_id="ws_alpha",
                provider="anthropic",
                model_id="claude-sonnet-4",
                call_kind="turn",
                input_tokens=999,
                output_tokens=1,
                total_tokens=1000,
                cost_total=1.0,
                cost_source="catalog",
            )
        )
        p1_again = store.finalize_period("ws_alpha", 1_700_000_000.0, 1_700_001_000.0, ledger=ledger)
        assert p1_again == p1

        # Idempotent Stripe Meter Events export (HTTP POST called once even on retry)
        posted: list[dict[str, str]] = []

        def _stripe_handler(request: httpx.Request) -> httpx.Response:
            body_text = request.content.decode("utf-8")
            posted.append({
                "path": request.url.path,
                "auth": request.headers.get("authorization", ""),
                "idem": request.headers.get("idempotency-key", ""),
                "body": body_text,
            })
            return httpx.Response(200, json={"identifier": request.headers.get("idempotency-key")})

        exporter = StripeMeterExporter()
        transport = httpx.MockTransport(_stripe_handler)
        r1 = exporter.export_period(
            p1,
            stripe_customer_id="cus_alpha_1",
            api_key="sk_test_dummy_123",
            store=store,
            transport=transport,
        )
        r2 = exporter.export_period(
            p1,
            stripe_customer_id="cus_alpha_1",
            api_key="sk_test_dummy_123",
            store=store,
            transport=transport,
        )
        assert r1["already_exported"] is False
        assert r1["value"] == 150
        assert r2["already_exported"] is True
        assert len(posted) == 1
        assert "payload%5Bstripe_customer_id%5D=cus_alpha_1" in posted[0]["body"]

        # REST route RBAC + workspace isolation check
        monkeypatch.setattr(_routes_usage, "_ledger", lambda: ledger)
        app = FastAPI()
        _routes_usage.register(app)
        client = TestClient(OwnerAuthMiddleware(app, auth_state=_auth_state()), base_url="http://127.0.0.1:18100")

        raw_alpha, _ = keys.issue_key(
            "alpha-billing",
            workspace_id="ws_alpha",
            scopes=("usage:read", "usage:export"),
        )
        raw_beta, _ = keys.issue_key(
            "beta-billing",
            workspace_id="ws_beta",
            scopes=("usage:read", "usage:export"),
        )

        # Unauthenticated rejected
        assert client.get("/api/usage/billing/periods").status_code == 401
        # Alpha finalizes and lists its period
        fin_resp = client.post(
            "/api/usage/billing/periods/finalize",
            headers={"Authorization": f"Bearer {raw_alpha}"},
            json={"period_start": 1_700_000_000.0, "period_end": 1_700_002_000.0},
        )
        assert fin_resp.status_code == 200
        bp_id = fin_resp.json()["period"]["period_id"]
        list_resp = client.get(
            "/api/usage/billing/periods",
            headers={"Authorization": f"Bearer {raw_alpha}"},
        )
        assert list_resp.status_code == 200
        assert any(item["period_id"] == bp_id for item in list_resp.json()["periods"])
        # Beta cannot export Alpha's billing period
        cross_resp = client.post(
            f"/api/usage/billing/periods/{bp_id}/export-stripe",
            headers={"Authorization": f"Bearer {raw_beta}"},
            json={"stripe_customer_id": "cus_beta"},
        )
        assert cross_resp.status_code == 403
    finally:
        reset_billing_period_store()
        reset_api_key_store()
        store.close()
        ledger.close()


def test_vcr_secret_redaction_matrix_capture_and_pr_eval_gate(monkeypatch, tmp_path: Path):
    _setup_state_env(monkeypatch, tmp_path)
    reset_eval_store()
    exec_store = ExecutionStore(tmp_path / "exec.sqlite")
    eval_store = get_eval_store()
    try:
        exec_store.create_revision(manifest={"workflow": "eval_wf"}, revision_id="rev_eval")
        ex = exec_store.create_execution(session_id="sess_eval", revision_id="rev_eval")
        att, ex = AttemptStore(exec_store).lease(ex.execution_id, expected_version=ex.status_version, owner_id="o1")
        att, ex = AttemptStore(exec_store).activate(
            att.attempt_id, generation=att.generation, expected_execution_version=ex.status_version
        )
        exec_store.append_audit_event(
            execution_id=ex.execution_id,
            actor={"speaker_id": "owner"},
            action="assistant.reply",
            result="ok",
            surface="chat",
            payload={
                "text": "Deploy succeeded with API token",
                "authorization": "Bearer super-secret-jwt",
                "api_key": "sk-proj-secret1234567890",
            },
        )
        ExecutionCheckpointStore(exec_store).publish(
            ex.execution_id,
            expected_version=ex.status_version,
            revision_id="rev_eval",
            parent_checkpoint_id=None,
            frontier=[],
            state_refs={},
            completed_actions=[],
            effect_receipts=[],
            child_frontier={},
            pending_command_ids=[],
            created_by_attempt_id=att.attempt_id,
        )

        exec_store.transition_execution(
            ex.execution_id,
            expected_version=exec_store.get_execution(ex.execution_id).status_version,
            target=ExecutionStatus.COMPLETED,
        )

        # Sanitized capture to VCR cassette
        cassette_path = tmp_path / "prod_capture.jsonl"
        vcr = AgentVCRCassette(tmp_path / "interaction.jsonl", mode="record")
        vcr.record_interaction(
            "llm",
            {"authorization": "Bearer topsecret", "prompt": "use key sk-abcdef123456789012345"},
            {"api_key": "sk-live-secret-9999999999", "text": "done"},
        )
        vcr.save()
        raw_jsonl = (tmp_path / "interaction.jsonl").read_text(encoding="utf-8")
        assert "topsecret" not in raw_jsonl
        assert "sk-abcdef123456789012345" not in raw_jsonl
        assert "sk-live-secret-9999999999" not in raw_jsonl
        assert "<REDACTED>" in raw_jsonl

        # Export prod execution to cassette via capture_execution_to_cassette
        cap = capture_execution_to_cassette(exec_store, ex.execution_id, cassette_path, include_audit=True)
        assert cap["execution_id"] == ex.execution_id
        assert cap["steps"] >= 1

        suite = eval_store.create_suite(
            name="vcr-gate-suite",
            cases=[
                EvalCase(
                    case_id="case_1",
                    execution_id=ex.execution_id,
                    assertions=(EvalAssertion(kind="no_tool_errors"),),
                )
            ],
        )

        runner = EvalRunner(store=eval_store)
        matrix_cassette = tmp_path / "matrix_vcr.jsonl"

        # Record matrix run
        rec_matrix = asyncio.run(
            runner.run_ab_matrix(
                suite.suite_id,
                [{"name": "baseline"}, {"name": "tuned", "override_params": {"temp": 0.1}}],
                execution_store=exec_store,
                vcr_mode="record",
                cassette_path=matrix_cassette,
            )
        )
        assert matrix_cassette.is_file()
        assert len(rec_matrix["runs"]) == 2
        assert rec_matrix["ranking"][0]["pass_rate"] == 1.0

        # Replay matrix offline with execution_store=None!
        rep_matrix = asyncio.run(
            runner.run_ab_matrix(
                suite.suite_id,
                [{"name": "baseline"}],
                execution_store=None,
                vcr_mode="replay",
                cassette_path=matrix_cassette,
            )
        )
        assert rep_matrix["vcr_mode"] == "replay"
        assert rep_matrix["runs"][0]["pass_rate"] == 1.0

        # PR gate pass, then regression block
        gate_pass = asyncio.run(
            runner.evaluate_pr_gate(
                suite.suite_id,
                min_pass_rate=0.95,
                vcr_mode="replay",
                cassette_path=matrix_cassette,
            )
        )
        assert gate_pass["passed_gate"] is True

        gate_fail = asyncio.run(
            runner.evaluate_pr_gate(
                suite.suite_id,
                baseline_run_id=gate_pass["report"]["run_id"],
                min_pass_rate=0.95,
                custom_rubric=lambda _b: (False, 0.0, "forced regression"),
                vcr_mode="replay",
                cassette_path=matrix_cassette,
            )
        )
        assert gate_fail["passed_gate"] is False
        assert any("regression" in r or "below min_pass_rate" in r for r in gate_fail["reasons"])

        # REST routes: reject path traversal in cassette_name + invoke /gate
        app = FastAPI()
        _routes_evals.register(app)
        reset_api_key_store()
        keys = get_api_key_store()
        try:
            raw_eval, _ = keys.issue_key("eval-ci", scopes=("evals:read", "evals:run"))
            client = TestClient(OwnerAuthMiddleware(app, auth_state=_auth_state()), base_url="http://127.0.0.1:18100")
            bad = client.post(
                f"/api/evals/suites/{suite.suite_id}/matrix",
                headers={"Authorization": f"Bearer {raw_eval}"},
                json={"variants": [{"name": "v1"}], "vcr_mode": "replay", "cassette_name": "../../etc/passwd"},
            )
            assert bad.status_code == 400

            state_cassette_dir = tmp_path / "state" / "eval_cassettes" / "ws_default"
            state_cassette_dir.mkdir(parents=True, exist_ok=True)
            (state_cassette_dir / "suite.jsonl").write_text(matrix_cassette.read_text(encoding="utf-8"), encoding="utf-8")

            ok_gate = client.post(
                f"/api/evals/suites/{suite.suite_id}/gate",
                headers={"Authorization": f"Bearer {raw_eval}"},
                json={"min_pass_rate": 0.9, "vcr_mode": "replay", "cassette_name": "suite.jsonl"},
            )
            assert ok_gate.status_code == 200
            assert ok_gate.json()["passed_gate"] is True

            # Reject NaN / negative thresholds
            nan_gate = client.post(
                f"/api/evals/suites/{suite.suite_id}/gate",
                headers={"Authorization": f"Bearer {raw_eval}"},
                json={"min_pass_rate": "nan", "vcr_mode": "replay", "cassette_name": "suite.jsonl"},
            )
            assert nan_gate.status_code == 400
            neg_gate = client.post(
                f"/api/evals/suites/{suite.suite_id}/gate",
                headers={"Authorization": f"Bearer {raw_eval}"},
                json={"min_pass_rate": -0.1, "vcr_mode": "replay", "cassette_name": "suite.jsonl"},
            )
            assert neg_gate.status_code == 400

            # Workspace cassette isolation: ws_other cannot replay ws_default's cassette
            raw_other_ws, _ = keys.issue_key(
                "eval-other-ws", scopes=("evals:read", "evals:run"), workspace_id="ws_other"
            )
            cross_ws = client.post(
                f"/api/evals/suites/{suite.suite_id}/gate",
                headers={"Authorization": f"Bearer {raw_other_ws}"},
                json={"min_pass_rate": 0.9, "vcr_mode": "replay", "cassette_name": "suite.jsonl"},
            )
            assert cross_ws.status_code in (400, 403, 404)

            # Foreign bound session cannot reuse baseline_run_id from sess_eval even on its own suite
            ex_other = exec_store.create_execution(session_id="sess_other", revision_id="rev_eval")
            suite_other = eval_store.create_suite(
                name="other-sess-suite",
                cases=[
                    EvalCase(
                        case_id="case_other",
                        execution_id=ex_other.execution_id,
                        assertions=(EvalAssertion(kind="no_tool_errors"),),
                    )
                ],
            )
            monkeypatch.setattr("openprogram.runtime.execution.default_store", lambda: exec_store)
            monkeypatch.setattr(_routes_evals, "_require_owner", lambda _req, scope=None: ("owner", "sess_other", None))
            cross_gate = client.post(
                f"/api/evals/suites/{suite_other.suite_id}/gate",
                headers={"Authorization": f"Bearer {raw_eval}"},
                json={
                    "baseline_run_id": gate_pass["report"]["run_id"],
                    "min_pass_rate": 0.9,
                    "vcr_mode": "replay",
                    "cassette_name": "suite.jsonl",
                },
            )
            assert cross_gate.status_code == 403
        finally:
            reset_api_key_store()
    finally:
        reset_eval_store()
        reset_api_key_store()


def test_streamable_http_mcp_transport_and_proactive_oauth_refresh(monkeypatch, tmp_path: Path):
    _setup_state_env(monkeypatch, tmp_path)
    reset_api_key_store()
    app = FastAPI()
    mgr = register_mcp_http_routes(app)
    keys = get_api_key_store()
    try:
        # 1. Streamable HTTP MCP transport lifecycle (/v1/mcp & /api/mcp/http; /mcp left for SPA)
        raw_mcp, _ = keys.issue_key("mcp-agent", scopes=("mcp:invoke",), workspace_id="ws_mcp_1")
        raw_other_mcp, _ = keys.issue_key("mcp-other", scopes=("mcp:invoke",), workspace_id="ws_mcp_2")
        client = TestClient(OwnerAuthMiddleware(app, auth_state=_auth_state()), base_url="http://127.0.0.1:18100")

        # Unauthenticated rejected
        unauth = client.post("/v1/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert unauth.status_code == 401
        assert client.post("/api/mcp/http", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"}).status_code == 401
        # Legacy /mcp is protected as a WebUI route by OwnerAuthMiddleware (403 for API keys) and not mounted in http_transport (404 directly)
        assert client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {raw_mcp}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        ).status_code == 403
        assert TestClient(app).post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"}).status_code == 404

        # Initialize returns Mcp-Session-Id + protocolVersion
        init_resp = client.post(
            "/v1/mcp",
            headers={"Authorization": f"Bearer {raw_mcp}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        )
        assert init_resp.status_code == 200
        sid = init_resp.headers["mcp-session-id"]
        assert len(sid) >= 32
        assert init_resp.json()["result"]["protocolVersion"] == "2025-11-25"

        # Alternate /api/mcp/http alias honors same session & ownership enforcement
        other_post = client.post(
            "/api/mcp/http",
            headers={"Authorization": f"Bearer {raw_other_mcp}", "Mcp-Session-Id": sid},
            json={"jsonrpc": "2.0", "id": 99, "method": "ping"},
        )
        assert other_post.status_code == 403
        assert (
            client.get(
                "/v1/mcp?once=1",
                headers={"Authorization": f"Bearer {raw_other_mcp}", "Mcp-Session-Id": sid},
            ).status_code
            == 403
        )
        assert (
            client.delete(
                "/v1/mcp",
                headers={"Authorization": f"Bearer {raw_other_mcp}", "Mcp-Session-Id": sid},
            ).status_code
            == 403
        )

        # Notification returns 202 Accepted
        note_resp = client.post(
            "/v1/mcp",
            headers={"Authorization": f"Bearer {raw_mcp}", "Mcp-Session-Id": sid},
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        assert note_resp.status_code == 202

        # tools/list as SSE when Accept prefers text/event-stream
        sse_resp = client.post(
            "/v1/mcp",
            headers={
                "Authorization": f"Bearer {raw_mcp}",
                "Mcp-Session-Id": sid,
                "Accept": "text/event-stream",
            },
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        )
        assert sse_resp.status_code == 200
        assert "text/event-stream" in sse_resp.headers["content-type"]
        assert "event: message" in sse_resp.text
        assert "tools_list" in sse_resp.text

        # GET /v1/mcp?once=1 SSE notification channel
        get_sse = client.get(
            "/v1/mcp?once=1",
            headers={"Authorization": f"Bearer {raw_mcp}", "Mcp-Session-Id": sid},
        )
        assert get_sse.status_code == 200
        assert "event: ready" in get_sse.text

        # tools/call tools_list over JSON; runtime tool_call denied without wildcard scope
        call_resp = client.post(
            "/api/mcp/http",
            headers={"Authorization": f"Bearer {raw_mcp}", "Mcp-Session-Id": sid},
            json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "tools_list", "arguments": {}}},
        )
        assert call_resp.status_code == 200
        assert call_resp.json()["result"]["isError"] is False

        denied_runtime = client.post(
            "/v1/mcp",
            headers={"Authorization": f"Bearer {raw_mcp}", "Mcp-Session-Id": sid},
            json={
                "jsonrpc": "2.0",
                "id": 30,
                "method": "tools/call",
                "params": {"name": "tool_call", "arguments": {"name": "bash", "arguments": {}}},
            },
        )
        assert denied_runtime.status_code == 200
        assert denied_runtime.json()["error"]["code"] == -32003

        # DELETE /v1/mcp tears down session cleanly
        del_resp = client.delete(
            "/v1/mcp",
            headers={"Authorization": f"Bearer {raw_mcp}", "Mcp-Session-Id": sid},
        )
        assert del_resp.status_code == 200
        assert del_resp.json()["closed"] is True
        after_del = client.post(
            "/v1/mcp",
            headers={"Authorization": f"Bearer {raw_mcp}", "Mcp-Session-Id": sid},
            json={"jsonrpc": "2.0", "id": 4, "method": "ping"},
        )
        assert after_del.status_code == 404

        # 2. Proactive MCP OAuth token refresh (expiring refreshed, unrotated refresh_token preserved, fresh skipped)
        expiring = FileTokenStorage("expiring_srv")
        fresh = FileTokenStorage("fresh_srv")
        now_ts = time.time()

        async def _seed_tokens():
            await expiring.set_tokens(
                OAuthToken(access_token="old_acc", token_type="Bearer", expires_in=60, refresh_token="keep_rt_1")
            )
            await expiring.set_client_info(
                OAuthClientInformationFull(
                    client_id="cid_1",
                    client_secret="csec_1",
                    redirect_uris=["http://127.0.0.1:9999/callback"],
                )
            )
            expiring.set_discovery({"oauth_metadata": {"token_endpoint": "https://auth.example.com/oauth/token"}})

            await fresh.set_tokens(
                OAuthToken(access_token="fresh_acc", token_type="Bearer", expires_in=3600, refresh_token="rt_fresh")
            )
            fresh.set_discovery({"oauth_metadata": {"token_endpoint": "https://auth.example.com/oauth/token"}})

        asyncio.run(_seed_tokens())

        refresh_calls: list[str] = []

        def _oauth_handler(request: httpx.Request) -> httpx.Response:
            refresh_calls.append(request.content.decode("utf-8"))
            # Omit refresh_token to verify RFC 6749 §6 preservation of keep_rt_1
            return httpx.Response(200, json={"access_token": "new_acc_2", "token_type": "Bearer", "expires_in": 3600})

        assert expiring.needs_proactive_refresh(margin_s=300.0, now=now_ts) is True
        assert fresh.needs_proactive_refresh(margin_s=300.0, now=now_ts) is False

        res = refresh_all_expiring_mcp_tokens(
            margin_s=300.0,
            transport=httpx.MockTransport(_oauth_handler),
            now=now_ts,
        )
        assert res["checked"] == 2
        assert res["refreshed"] == 1
        assert len(refresh_calls) == 1
        assert "refresh_token=keep_rt_1" in refresh_calls[0]

        updated_tok = asyncio.run(expiring.get_tokens())
        assert updated_tok is not None
        assert updated_tok.access_token == "new_acc_2"
        assert updated_tok.refresh_token == "keep_rt_1"

        # 3. IdleResourceReaper wires mcp_tokens_refreshed into ReapReport
        reaper = IdleResourceReaper(
            lsp_reaper=lambda _s: [],
            mcp_reaper=lambda _s: [],
            docker_reaper=lambda **_kw: [],
            worktree_reaper=lambda **_kw: [],
            approval_escalator=lambda: 0,
            mcp_token_refresher=lambda: refresh_all_expiring_mcp_tokens(
                margin_s=300.0,
                transport=httpx.MockTransport(_oauth_handler),
                now=now_ts,
            ),
        )
        report = reaper.run_once()
        # expiring_srv now has expires_in=3600, so 0 refreshed and no duplicate HTTP call!
        assert report.mcp_tokens_refreshed == 0
        assert len(refresh_calls) == 1
    finally:
        asyncio.run(mgr.aclose_all())
        reset_api_key_store()


def test_wave12f1_ssrf_redaction_docker_and_cow_hardening(monkeypatch, tmp_path: Path):
    from openprogram.extensions.mcp.token_storage import refresh_expiring_mcp_token
    from openprogram.host.backend.docker import DockerBackend
    from openprogram.host.backend.sandbox_snapshots import LocalCowSandboxDriver
    from openprogram.host.security.url_policy import URLPolicyError
    from openprogram.runtime.execution.counterfactual import _sanitize_pty_spec

    _setup_state_env(monkeypatch, tmp_path)

    # 1. SSRF pinning blocks cloud metadata endpoint in MCP OAuth refresh & Stripe exporter
    ssrf_store = FileTokenStorage("ssrf_srv")

    async def _seed_ssrf():
        await ssrf_store.set_tokens(
            OAuthToken(access_token="acc", token_type="Bearer", expires_in=30, refresh_token="rt_ssrf")
        )
        await ssrf_store.set_client_info(
            OAuthClientInformationFull(
                client_id="cid_s",
                redirect_uris=["http://127.0.0.1:9999/callback"],
            )
        )
        ssrf_store.set_discovery({"oauth_metadata": {"token_endpoint": "http://169.254.169.254/latest/meta-data"}})

    asyncio.run(_seed_ssrf())
    with pytest.raises(URLPolicyError):
        refresh_expiring_mcp_token("ssrf_srv", margin_s=300.0, transport=None)

    ledger = UsageLedger(tmp_path / "usage_ssrf.sqlite")
    bstore = BillingPeriodStore(tmp_path / "billing_ssrf.sqlite")
    try:
        ledger.append(
            UsageEvent(
                ts=1_700_000_100.0,
                workspace_id="ws_ssrf",
                provider="anthropic",
                model_id="claude-sonnet-4",
                call_kind="turn",
                input_tokens=10,
                output_tokens=5,
                total_tokens=15,
                cost_total=0.01,
                cost_source="catalog",
            )
        )
        period = bstore.finalize_period("ws_ssrf", 1_700_000_000.0, 1_700_001_000.0, ledger=ledger)
        exporter = StripeMeterExporter()
        with pytest.raises(URLPolicyError):
            exporter.export_period(
                period,
                stripe_customer_id="cus_ssrf",
                api_key="sk_test_dummy",
                store=bstore,
                api_base_url="http://169.254.169.254",
            )
    finally:
        bstore.close()
        ledger.close()

    # 2. _sanitize_pty_spec strips credential fields from pty_stream_spec
    sanitized = _sanitize_pty_spec(
        {
            "mode": "remote_ws",
            "url": "wss://sandbox.example.com/pty?token=secret123",
            "headers": {"Authorization": "Bearer live_tok"},
            "api_key": "sk-secret",
            "env": {"OPENAI_API_KEY": "sk-live"},
            "argv": ["docker", "exec", "cid", "sh"],
        }
    )
    assert "headers" not in sanitized
    assert "api_key" not in sanitized
    assert "env" not in sanitized
    assert sanitized["mode"] == "remote_ws"
    assert "live_tok" not in str(sanitized)

    # 3. DockerBackend.pty_stream_spec retains hardening & network=none when container is None
    docker_be = DockerBackend(image="ubuntu:24.04", hardened=True, network=False)
    spec = docker_be.pty_stream_spec()
    joined = " ".join(spec["argv"])
    assert "--network none" in joined
    assert "--cap-drop ALL" in joined

    # 4. LocalCowSandboxDriver rejects dst inside src and preserves symlinks
    driver = LocalCowSandboxDriver()
    ws = tmp_path / "cow_ws"
    ws.mkdir()
    (ws / "hello.txt").write_text("hi", encoding="utf-8")
    (ws / "link.txt").symlink_to("hello.txt")
    with pytest.raises(ValueError):
        driver.snapshot(ws, ws / "nested_snap")
    snap_out = tmp_path / "cow_snap"
    driver.snapshot(ws, snap_out)
    assert (snap_out / "link.txt").is_symlink()

