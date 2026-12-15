"""Wave 17B tests: code-graph impact, flaky quarantine, workflow fork/DAG, trigger swarm/DLQ, SDK/CLI/OpenAPI."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from pathlib import Path
import time
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from openprogram.interfaces.cli.commands.maintenance.enterprise import (
    dispatch_policies,
    dispatch_quotas,
    dispatch_routing,
)
from openprogram.interfaces.cli.parser import build_parser
from openprogram.interfaces.sdk.client import AsyncOpenProgram
from openprogram.interfaces.sdk.sync import OpenProgram
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rate_limit import reset_default_rate_limiter
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes.execution import evals as _routes_evals
from openprogram.interfaces.server.routes.execution import sandboxes as _routes_sandboxes
from openprogram.interfaces.server.routes.execution import swarms as _routes_swarms
from openprogram.interfaces.server.routes.execution import webhooks as _routes_webhooks
from openprogram.interfaces.server.routes.execution import workflows as _routes_workflows
from openprogram.interfaces.server.routes.identity import api_keys as _routes_api_keys
from openprogram.interfaces.server.routes.identity import policies as _routes_policies
from openprogram.interfaces.server.routes.identity import quotas as _routes_quotas
from openprogram.interfaces.server.routes.settings import analytics as _routes_analytics
from openprogram.interfaces.server.routes.settings import routing as _routes_routing
from openprogram.interfaces.server.routes.settings import system as _routes_system
from openprogram.models.providers.streaming.response_cache import reset_gateway_response_cache
from openprogram.models.providers.streaming.routing_policy import reset_gateway_routing_policy_store
from openprogram.operations.sandbox_manager import reset_sandbox_manager
from openprogram.programs.tools.code.repo_graph import _repo_code_graph_impl
from openprogram.runtime.conversation.peer_agents.swarm_orchestrator import (
    SwarmTaskOutcome,
    get_swarm_orchestrator,
    reset_swarm_orchestrator,
)
from openprogram.runtime.events.triggers import reset_trigger_store
from openprogram.runtime.execution.workflow_engine import (
    WorkflowDefinition,
    get_workflow_engine,
    reset_workflow_engine,
)
from openprogram.runtime.execution.workflows import StepDefinition
from openprogram.runtime.verification.gates import select_impacted_tests, selective_pytest_verifier
from openprogram.state.abac_policy import reset_abac_policy_engine
from openprogram.state.audit_chain import reset_audit_chain_store
from openprogram.state.backend_adapter import reset_state_backend_adapter
from openprogram.state.code_index import RepoCodeIndex, close_pooled_repo_indices
from openprogram.state.org_hierarchy import reset_org_hierarchy_store
from openprogram.state.tenant_quotas import reset_tenant_quota_store
from openprogram.state.test_quarantine import (
    get_flaky_test_quarantine_store,
    reset_flaky_test_quarantine_store,
)


def _auth_state() -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=frozenset({"http://127.0.0.1:18100"}),
    )


def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import openprogram.state.paths as paths

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(home / ".openprogram"))
    monkeypatch.setenv("OPENPROGRAM_STATE_DIR", str(home / ".openprogram"))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.setattr(paths, "_root_mode_checked", set())
    state = home / ".openprogram"
    state.mkdir(parents=True, exist_ok=True)
    return state


@pytest.fixture(autouse=True)
def _clean_wave17b_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    close_pooled_repo_indices()
    reset_flaky_test_quarantine_store()
    reset_trigger_store()
    reset_workflow_engine()
    reset_swarm_orchestrator()
    reset_tenant_quota_store()
    reset_gateway_routing_policy_store()
    reset_default_rate_limiter()
    reset_gateway_response_cache()
    reset_sandbox_manager()
    reset_abac_policy_engine()
    reset_audit_chain_store()
    reset_org_hierarchy_store()
    reset_api_key_store()
    reset_state_backend_adapter()
    yield
    close_pooled_repo_indices()
    reset_flaky_test_quarantine_store()
    reset_trigger_store()
    reset_workflow_engine()
    reset_swarm_orchestrator()
    reset_tenant_quota_store()
    reset_gateway_routing_policy_store()
    reset_default_rate_limiter()
    reset_gateway_response_cache()
    reset_sandbox_manager()
    reset_abac_policy_engine()
    reset_audit_chain_store()
    reset_org_hierarchy_store()
    reset_api_key_store()
    reset_state_backend_adapter()


def _sign_openprogram_webhook(secret: str, body: bytes) -> dict[str, str]:
    ts = str(int(time.time()))
    basestring = f"{ts}.".encode("utf-8") + body
    mac = hmac.new(secret.encode("utf-8"), basestring, hashlib.sha256).hexdigest()
    return {
        "X-OpenProgram-Timestamp": ts,
        "X-OpenProgram-Signature-256": f"sha256={mac}",
    }


def test_wave17b_call_graph_impact_analysis_selective_pytest_and_flaky_quarantine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = tmp_path / "mini_repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "pkg" / "core.py").write_text(
        "def compute_score(x: int) -> int:\n    return x * 2\n",
        encoding="utf-8",
    )
    (repo / "pkg" / "service.py").write_text(
        "from pkg.core import compute_score\n\ndef evaluate_user(v: int) -> int:\n    return compute_score(v) + 1\n",
        encoding="utf-8",
    )
    (repo / "pkg" / "other.py").write_text(
        "def unrelated() -> int:\n    return 42\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_service.py").write_text(
        "from pkg.service import evaluate_user\n\ndef test_eval():\n    assert evaluate_user(3) == 7\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_other.py").write_text(
        "from pkg.other import unrelated\n\ndef test_other():\n    assert unrelated() == 42\n",
        encoding="utf-8",
    )

    idx = RepoCodeIndex(repo, db_path=tmp_path / "idx.sqlite")
    try:
        stats = idx.refresh()
        assert stats["reindexed"] == 6
        impact = idx.impact_analysis(["pkg/core.py"], depth=3)
        assert impact["impacted_test_files"] == ["tests/test_service.py"]
        assert "pkg/service.py" in impact["impacted_source_files"]
        assert "tests/test_other.py" not in impact["impacted_files"]
    finally:
        idx.close()

    tool_imp = _repo_code_graph_impl("impact_analysis", "pkg/core.py", root=str(repo), depth=3, allowed_root=repo)
    assert tool_imp["impacted_test_files"] == ["tests/test_service.py"]

    # Auto-quarantine on flip instability (pass -> fail -> pass -> fail)
    qstore = get_flaky_test_quarantine_store()
    qstore.record_outcome("tests/test_service.py", passed=True, workspace_id="ws-imp")
    qstore.record_outcome("tests/test_service.py", passed=False, workspace_id="ws-imp")
    rec = qstore.record_outcome("tests/test_service.py", passed=True, workspace_id="ws-imp")
    assert rec.flaky_flips == 2 and rec.quarantined is True and rec.quarantine_reason == "auto_flaky_flip_threshold"

    plan = select_impacted_tests(repo, ["pkg/core.py"], workspace_id="ws-imp", exclude_quarantined=True)
    assert plan["selected_tests"] == []
    assert plan["skipped_quarantined"] == ["tests/test_service.py"]

    # Unquarantine -> selective_pytest_verifier invokes mocked pytest runner on tests/test_service.py
    qstore.set_quarantine("tests/test_service.py", quarantined=False, workspace_id="ws-imp")
    seen_cmds: list[list[str]] = []

    def _mock_runner(cmd, **_kw):
        seen_cmds.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="1 passed", stderr="")

    rep = selective_pytest_verifier(
        ["pkg/core.py"],
        repo_root=repo,
        workspace_id="ws-imp",
        runner=_mock_runner,
    )
    assert rep.passed is True and rep.checker == "selective_pytest"
    assert len(seen_cmds) == 1 and any(arg.endswith("tests/test_service.py") for arg in seen_cmds[0])

    # REST /api/evals/tests/{impact,quarantine}: scoped path escape blocked (403) + workspace quarantine
    app = FastAPI()
    _routes_evals.register(app)
    keys = get_api_key_store()
    tok_eval_r = keys.issue_key("ev-r", role="member", scopes=("evals:read", "evals:write"), workspace_id="ws-imp")[0]
    tok_other = keys.issue_key("ev-o", role="admin", workspace_id="ws-other")[0]
    monkeypatch.chdir(repo)
    client = TestClient(OwnerAuthMiddleware(app, auth_state=_auth_state()), base_url="http://127.0.0.1:18100")

    escape_r = client.post(
        "/api/evals/tests/impact",
        headers={"Authorization": f"Bearer {tok_eval_r}"},
        json={"changed_files": ["pkg/core.py"], "repo_root": "/"},
    )
    assert escape_r.status_code == 403

    ok_imp = client.post(
        "/api/evals/tests/impact",
        headers={"Authorization": f"Bearer {tok_eval_r}"},
        json={"changed_files": ["pkg/core.py"]},
    )
    assert ok_imp.status_code == 200 and ok_imp.json()["selected_tests"] == ["tests/test_service.py"]

    q_set = client.post(
        "/api/evals/tests/quarantine",
        headers={"Authorization": f"Bearer {tok_eval_r}"},
        json={"test_id": "tests/test_service.py", "quarantined": True, "reason": "timing flake"},
    )
    assert q_set.status_code == 200 and q_set.json()["record"]["quarantined"] is True
    q_list_other = client.get("/api/evals/tests/quarantine", headers={"Authorization": f"Bearer {tok_other}"})
    assert q_list_other.status_code == 200 and q_list_other.json()["tests"] == []


def test_wave17b_workflow_checkpoint_fork_and_dag_mermaid_export():
    engine = get_workflow_engine()
    step_counts = {"s1": 0, "s2": 0, "s3": 0}

    def _s1(inp: dict[str, Any]) -> dict[str, Any]:
        step_counts["s1"] += 1
        return {"s1": inp.get("base", 10)}

    def _s2(inp: dict[str, Any]) -> dict[str, Any]:
        step_counts["s2"] += 1
        return {"s2": inp.get("mode", "v1")}

    def _s3(inp: dict[str, Any]) -> dict[str, Any]:
        step_counts["s3"] += 1
        if inp.get("fail_s3"):
            raise RuntimeError("s3 transient failure")
        return {"s3": f"ok:{inp.get('mode', 'v1')}"}

    engine.registry.register(
        WorkflowDefinition(
            name="forkable_wf",
            max_retries=0,
            steps_factory=lambda _inp: [
                StepDefinition(name="s1", fn=_s1),
                StepDefinition(name="s2", fn=_s2),
                StepDefinition(name="s3", fn=_s3),
            ],
        )
    )

    app = FastAPI()
    _routes_workflows.register(app)
    keys = get_api_key_store()
    tok_wf = keys.issue_key("wf-adm", role="admin", workspace_id="ws-wf")[0]
    tok_other = keys.issue_key("wf-oth", role="admin", workspace_id="ws-other")[0]
    client = TestClient(OwnerAuthMiddleware(app, auth_state=_auth_state()), base_url="http://127.0.0.1:18100")

    r_run = client.post(
        "/api/workflows/forkable_wf/run",
        headers={"Authorization": f"Bearer {tok_wf}"},
        json={"input_data": {"base": 7, "mode": "bad", "fail_s3": True}},
    )
    assert r_run.status_code == 201
    src_eid = r_run.json()["run"]["execution_id"]
    assert r_run.json()["run"]["status"] == "dead_lettered"
    assert step_counts == {"s1": 1, "s2": 1, "s3": 1}

    # Cross-workspace fork forbidden
    assert (
        client.post(
            f"/api/workflows/runs/{src_eid}/fork",
            headers={"Authorization": f"Bearer {tok_other}"},
            json={"from_step": "s2"},
        ).status_code
        == 403
    )

    # Fork from step s2 with fixed input -> s1 replayed from checkpoint (count stays 1!), s2 & s3 run again
    r_fork = client.post(
        f"/api/workflows/runs/{src_eid}/fork",
        headers={"Authorization": f"Bearer {tok_wf}"},
        json={"from_step": "s2", "override_input": {"mode": "fixed", "fail_s3": False}},
    )
    assert r_fork.status_code == 201
    fork_run = r_fork.json()["run"]
    assert fork_run["status"] == "completed"
    assert fork_run["outputs"]["s1"] == {"s1": 7}
    assert fork_run["outputs"]["s3"] == {"s3": "ok:fixed"}
    assert step_counts == {"s1": 1, "s2": 2, "s3": 2}

    # DAG / Mermaid flowchart export + cross-workspace run_id blocked
    assert (
        client.get(
            f"/api/workflows/forkable_wf/diagram?run_id={fork_run['execution_id']}",
            headers={"Authorization": f"Bearer {tok_other}"},
        ).status_code
        == 403
    )
    diag = client.get(
        f"/api/workflows/forkable_wf/diagram?run_id={fork_run['execution_id']}",
        headers={"Authorization": f"Bearer {tok_wf}"},
    )
    assert diag.status_code == 200
    djson = diag.json()
    assert djson["mermaid"].startswith("flowchart TD")
    assert "n0 --> n1" in djson["mermaid"]
    assert all(n["status"] == "committed" for n in djson["nodes"])


def test_wave17b_trigger_to_swarm_and_trigger_dlq_replay():
    orch = get_swarm_orchestrator()

    app = FastAPI()
    _routes_webhooks.register(app)
    _routes_workflows.register(app)
    _routes_swarms.register(app)
    keys = get_api_key_store()
    tok_t = keys.issue_key("trg-adm", role="admin", workspace_id="ws-trg")[0]
    tok_other = keys.issue_key("trg-oth", role="admin", workspace_id="ws-other")[0]
    client = TestClient(OwnerAuthMiddleware(app, auth_state=_auth_state()), base_url="http://127.0.0.1:18100")

    # 1) Trigger -> Swarm dispatch (queued cleanly + executable by orchestrator)
    sw_rule_res = client.post(
        "/api/triggers",
        headers={"Authorization": f"Bearer {tok_t}"},
        json={
            "name": "pr-swarm",
            "source": "openprogram",
            "event_type": "pr.opened",
            "workflow_name": "proj-trg",
            "workspace_id": "ws-trg",
            "target_type": "swarm",
            "target_config": {"project_id": "proj-trg", "max_concurrency": 2},
        },
    )
    assert sw_rule_res.status_code == 201
    sw_tid = sw_rule_res.json()["trigger"]["trigger_id"]
    sw_secret = sw_rule_res.json()["secret"]
    sw_body = json.dumps({"pr": 42}).encode("utf-8")
    hook_sw = client.post(
        f"/hooks/triggers/{sw_tid}",
        content=sw_body,
        headers={
            "X-OpenProgram-Event": "pr.opened",
            "X-OpenProgram-Delivery-Id": "deliv-sw-1",
            **_sign_openprogram_webhook(sw_secret, sw_body),
        },
    )
    assert hook_sw.status_code == 200
    sw_id = hook_sw.json()["swarm_id"]
    assert hook_sw.json()["target_type"] == "swarm" and isinstance(sw_id, str) and sw_id.startswith("swm_")
    sw_done = asyncio.run(
        orch.run_swarm(
            sw_id,
            executor=lambda spec, _deps: SwarmTaskOutcome(
                task_id=spec.task_id, status="completed", output={"done": spec.task_id}
            ),
        )
    )
    assert sw_done.status == "completed"

    # 2) Failed trigger dispatch captures into trigger_dlq with sensitive headers stripped
    wf_rule_res = client.post(
        "/api/triggers",
        headers={"Authorization": f"Bearer {tok_t}"},
        json={
            "name": "wf-missing",
            "source": "openprogram",
            "event_type": "deploy.req",
            "workflow_name": "delayed_wf",
            "workspace_id": "ws-trg",
        },
    )
    wf_tid = wf_rule_res.json()["trigger"]["trigger_id"]
    wf_secret = wf_rule_res.json()["secret"]
    wf_body = json.dumps({"env": "staging"}).encode("utf-8")
    sig_hdrs = _sign_openprogram_webhook(wf_secret, wf_body)
    hook_fail = client.post(
        f"/hooks/triggers/{wf_tid}",
        content=wf_body,
        headers={
            "X-OpenProgram-Event": "deploy.req",
            "X-OpenProgram-Delivery-Id": "deliv-wf-fail-1",
            **sig_hdrs,
            "Authorization": "Bearer super-secret-should-strip",
        },
    )
    assert hook_fail.status_code == 200
    dlq_id = hook_fail.json()["dlq_id"]
    assert dlq_id.startswith("tdlq_")

    dlq_list = client.get("/api/triggers/dlq", headers={"Authorization": f"Bearer {tok_t}"})
    assert dlq_list.status_code == 200 and len(dlq_list.json()["dlq"]) == 1
    stored_hdrs = dlq_list.json()["dlq"][0]["headers"]
    assert "authorization" not in stored_hdrs and "x-openprogram-signature-256" not in stored_hdrs

    # Cross-workspace replay denied
    assert (
        client.post(
            f"/api/triggers/dlq/{dlq_id}/replay",
            headers={"Authorization": f"Bearer {tok_other}"},
        ).status_code
        == 403
    )

    # Register workflow and replay DLQ item cleanly
    get_workflow_engine().registry.register(
        WorkflowDefinition(
            name="delayed_wf",
            steps_factory=lambda inp: [StepDefinition(name="deploy", fn=lambda _i: {"deployed": inp.get("event")})],
        )
    )
    replayed = client.post(
        f"/api/triggers/dlq/{dlq_id}/replay",
        headers={"Authorization": f"Bearer {tok_t}"},
    )
    assert replayed.status_code == 200 and replayed.json()["execution_id"].startswith("wftrgr_")
    dlq_after = client.get("/api/triggers/dlq?status=replayed", headers={"Authorization": f"Bearer {tok_t}"})
    assert len(dlq_after.json()["dlq"]) == 1 and dlq_after.json()["dlq"][0]["replay_count"] == 1


def test_wave17b_sdk_v2_and_openapi_typescript_contract_parity():
    raw_app = FastAPI()
    _routes_routing.register(raw_app)
    _routes_quotas.register(raw_app)
    _routes_policies.register(raw_app)
    _routes_api_keys.register(raw_app)
    _routes_workflows.register(raw_app)
    _routes_webhooks.register(raw_app)
    _routes_evals.register(raw_app)
    _routes_analytics.register(raw_app)
    _routes_sandboxes.register(raw_app)
    _routes_system.register(raw_app)
    app = OwnerAuthMiddleware(raw_app, auth_state=_auth_state())

    get_workflow_engine().registry.register(
        WorkflowDefinition(
            name="sdk_wf",
            steps_factory=lambda _i: [StepDefinition(name="only", fn=lambda _x: {"ok": True})],
        )
    )

    keys = get_api_key_store()
    admin_tok = keys.issue_key("sdk17-adm", role="admin", workspace_id="ws-sdk")[0]
    rot_target_tok, rot_target_rec = keys.issue_key("sdk17-rot", role="member", workspace_id="ws-sdk")
    assert rot_target_tok.startswith("opk_")

    class _ASGINativeConn:
        def __init__(self, token: str) -> None:
            self._token = token

        async def close(self) -> None:
            return None

        async def http(self, method: str, path: str, body: dict | None = None) -> Any:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:18100",
            ) as cli:
                resp = await cli.request(
                    method,
                    path,
                    json=body,
                    headers={"Authorization": f"Bearer {self._token}"},
                )
                if resp.status_code >= 400:
                    from openprogram.interfaces.sdk.errors import RequestError

                    payload = resp.json() if "json" in (resp.headers.get("content-type") or "") else {"error": resp.text}
                    raise RequestError(str(payload.get("error") or resp.text), status=resp.status_code, payload=payload)
                ctype = (resp.headers.get("content-type") or "").lower()
                return resp.json() if "json" in ctype else resp.text

    # 1) AsyncOpenProgram parity
    async def _exercise_async():
        sdk = AsyncOpenProgram(url="http://127.0.0.1:18100", token=admin_tok, start=False)
        sdk._connection = _ASGINativeConn(admin_tok)  # type: ignore[assignment]
        q_res = await sdk.quotas.set("ws-sdk", rpm=15, burst=5)
        assert q_res["quota"]["rpm"] == 15
        assert (await sdk.quotas.get("ws-sdk"))["quota"]["rpm"] == 15

        rp = await sdk.routing.set_policy(workspace_id="ws-sdk", downgrade_model_map={"m1": "m2"})
        assert rp["policy"]["downgrade_model_map"] == {"m1": "m2"}
        assert (await sdk.routing.get_cache_stats(workspace_id="ws-sdk"))["enabled"] is False

        pol = await sdk.policies.upsert(name="deny-del", effect="deny", conditions={"action": {"eq": "x"}}, workspace_id="ws-sdk")
        pid = pol["policy"]["policy_id"]
        assert (await sdk.policies.evaluate(action="x", workspace_id="ws-sdk"))["effect"] == "deny"
        assert (await sdk.policies.delete(pid))["deleted"] is True

        diag = await sdk.workflows.get_diagram("sdk_wf")
        assert diag["workflow_name"] == "sdk_wf"
        assert (await sdk.system.get_liveness())["status"] == "alive"
        assert (await sdk.system.get_readiness())["status"] == "ready"

    asyncio.run(_exercise_async())

    # 2) Sync OpenProgram parity
    def _build_sync() -> OpenProgram:
        cli = OpenProgram(url="http://127.0.0.1:18100", token=admin_tok, start=False)
        cli._client._connection = _ASGINativeConn(admin_tok)  # type: ignore[assignment]
        return cli

    with _build_sync() as sync_sdk:
        rot_res = sync_sdk.rotate_api_key(rot_target_rec.key_id, grace_seconds=120)
        assert rot_res["key"].startswith("opk_")
        qt_res = sync_sdk.record_test_quarantine("tests/test_sync.py", quarantined=True, workspace_id="ws-sdk")
        assert qt_res["record"]["quarantined"] is True
        assert len(sync_sdk.list_quarantined_tests(workspace_id="ws-sdk")["tests"]) == 1
        assert "dlq" in sync_sdk.list_trigger_dlq(workspace_id="ws-sdk")

    # Verify method parity between AsyncOpenProgram & OpenProgram for Wave 14-17B additions
    parity_methods = (
        "get_routing_policy", "set_routing_policy", "delete_routing_policy",
        "routing_shadow_summary", "routing_cache_stats", "invalidate_routing_cache",
        "replay_trace", "trace_tree", "add_trace_feedback", "trace_failure_clusters",
        "put_prompt_template", "get_prompt_template",
        "list_quotas", "get_quota", "set_quota", "delete_quota", "rotate_api_key",
        "list_policies", "upsert_policy", "evaluate_policy", "delete_policy",
        "sandbox_write_file", "sandbox_read_file", "sandbox_list_files",
        "sandbox_warm_pool_status", "configure_sandbox_warm_pool",
        "fork_workflow_run", "workflow_diagram", "list_trigger_dlq", "replay_trigger_dlq",
        "test_impact", "list_quarantined_tests", "record_test_quarantine",
        "healthz_live", "healthz_ready",
    )
    for m in parity_methods:
        assert callable(getattr(AsyncOpenProgram, m)), f"AsyncOpenProgram missing {m}"
        assert callable(getattr(OpenProgram, m)), f"OpenProgram missing {m}"

    # 3) OpenAPI 3.1 + TypeScript contract bundle parity
    with TestClient(app, base_url="http://127.0.0.1:18100") as client:
        oa = client.get("/api/system/contracts/openapi", headers={"Authorization": f"Bearer {admin_tok}"})
        assert oa.status_code == 200
        paths = oa.json()["paths"]
        assert "x-openprogram-event-catalog" in oa.json()
        for expected_path in (
            "/api/identity/quotas/{tenant_id}",
            "/api/routing/policy",
            "/api/workflows/runs/{execution_id}/fork",
            "/api/triggers/dlq",
            "/api/evals/tests/quarantine",
        ):
            assert expected_path in paths
        ts_r = client.get("/api/system/contracts/typescript", headers={"Authorization": f"Bearer {admin_tok}"})
        assert ts_r.status_code == 200 and "export interface" in ts_r.text


def test_wave17b_cli_enterprise_routing_policies_quotas(capsys):
    parser = build_parser()

    # 1) quotas set / get / list / delete
    args = parser.parse_args(["quotas", "set", "ws-cli", "--rpm", "45", "--burst", "10", "--tpm", "2000", "--json"])
    assert dispatch_quotas(args, args._cmd_parser) == 0
    assert json.loads(capsys.readouterr().out)["quota"]["rpm"] == 45

    args = parser.parse_args(["quotas", "get", "ws-cli", "--json"])
    assert dispatch_quotas(args, args._cmd_parser) == 0
    assert json.loads(capsys.readouterr().out)["quota"]["burst"] == 10

    args = parser.parse_args(["quotas", "delete", "ws-cli", "--json"])
    assert dispatch_quotas(args, args._cmd_parser) == 0
    assert json.loads(capsys.readouterr().out)["deleted"] is True

    # 2) routing policy-set / policy-get / cache-stats
    args = parser.parse_args(
        ["routing", "policy-set", "--workspace", "ws-cli", "--downgrade-json", '{"m1": "m2"}', "--json"]
    )
    assert dispatch_routing(args, args._cmd_parser) == 0
    assert json.loads(capsys.readouterr().out)["policy"]["downgrade_model_map"] == {"m1": "m2"}

    args = parser.parse_args(["routing", "policy-get", "--workspace", "ws-cli", "--json"])
    assert dispatch_routing(args, args._cmd_parser) == 0
    assert json.loads(capsys.readouterr().out)["policy"]["workspace_id"] == "ws-cli"

    args = parser.parse_args(["routing", "cache-stats", "--workspace", "ws-cli", "--json"])
    assert dispatch_routing(args, args._cmd_parser) == 0
    assert "hit_rate" in json.loads(capsys.readouterr().out)

    # 3) policies simulate / list
    args = parser.parse_args(["policies", "simulate", "workflow:run", "--workspace", "ws-cli", "--json"])
    assert dispatch_policies(args, args._cmd_parser) == 0
    assert json.loads(capsys.readouterr().out)["effect"] == "abstain"
