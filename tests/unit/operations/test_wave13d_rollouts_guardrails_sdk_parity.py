"""Wave 13D tests: prompt canary rollouts & auto-rollback, online guardrails & judge, and full Wave-13 SDK v2 parity."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi import FastAPI
import httpx
import pytest

from openprogram.interfaces.sdk.client import AsyncOpenProgram
from openprogram.interfaces.sdk.sync import OpenProgram
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes import openai_files_batches as _routes_files_batches
from openprogram.interfaces.server.routes.execution import evals as _routes_evals
from openprogram.interfaces.server.routes.execution import sandboxes as _routes_sandboxes
from openprogram.interfaces.server.routes.identity import saml as _routes_saml
from openprogram.interfaces.server.routes.settings import analytics as _routes_analytics
from openprogram.interfaces.server.routes.settings import routing as _routes_routing
from openprogram.interfaces.server.saml import reset_saml_config_store
from openprogram.models.providers.streaming.routing import reset_adaptive_model_router
from openprogram.operations.pr_watchdog import reset_pr_watchdog_service
from openprogram.operations.sandbox_manager import reset_sandbox_manager
from openprogram.operations.telemetry.prompt_rollouts import (
    PromptRolloutManager,
    reset_prompt_rollout_manager,
)
from openprogram.runtime.evals.online_guardrails import (
    GuardrailPipeline,
    JsonSchemaGuardrail,
    RegexGuardrail,
    RubricJudgeGuardrail,
    SecretLeakGuardrail,
    reset_guardrail_pipeline,
)
from openprogram.state.api_batches import reset_batch_job_store
from openprogram.state.api_files import reset_api_file_store


def _auth_state() -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=(),
    )


def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import openprogram.state.paths as paths

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.setattr(paths, "_root_mode_checked", set())
    state = home / ".openprogram"
    state.mkdir(parents=True, exist_ok=True)
    return state


def _reset_all_singletons() -> None:
    reset_prompt_rollout_manager()
    reset_guardrail_pipeline()
    reset_api_file_store()
    reset_batch_job_store()
    reset_sandbox_manager()
    reset_pr_watchdog_service()
    reset_saml_config_store()
    reset_adaptive_model_router()
    reset_api_key_store()


# ---------------------------------------------------------------------------
# 1. Prompt Canary Rollout & Auto-Rollback
# ---------------------------------------------------------------------------


def test_prompt_rollout_bucketing_auto_rollback_and_promote(tmp_path):
    mgr = PromptRolloutManager(tmp_path / "rollouts.sqlite")
    try:
        cfg = mgr.set_rollout(
            "planner",
            workspace_id="ws-a",
            baseline_version=1,
            canary_version=2,
            canary_percent=50,
            min_samples=5,
            max_error_rate=0.2,
            max_p95_latency_ms=500.0,
            auto_rollback=True,
        )
        assert cfg["rollout"]["status"] == "active"
        assert cfg["rollout"]["canary_percent"] == 50

        # Same sticky key always resolves to the same arm & version
        first = mgr.resolve_version("planner", workspace_id="ws-a", sticky_key="user-42")
        second = mgr.resolve_version("planner", workspace_id="ws-a", sticky_key="user-42")
        assert first == second
        assert first["arm"] in {"baseline", "canary"}

        # Separate workspace stays unconfigured/isolated
        iso = mgr.resolve_version("planner", workspace_id="ws-other", sticky_key="user-42", default_version=3)
        assert iso["version"] == 3
        assert iso["arm"] == "default"

        # Verify ~50% traffic distribution across deterministic sticky keys
        arms = [
            mgr.resolve_version("planner", workspace_id="ws-a", sticky_key=f"k-{idx}")["arm"]
            for idx in range(100)
        ]
        canary_count = sum(1 for a in arms if a == "canary")
        assert 25 <= canary_count <= 75

        # Below min_samples: unhealthy samples do not prematurely roll back
        for _ in range(4):
            r = mgr.record_outcome("planner", 2, ok=False, latency_ms=100.0, workspace_id="ws-a")
            assert r["evaluation"]["action"] == "insufficient_samples"

        # 5th sample breaches max_error_rate=0.2 -> triggers automatic rollback
        breach = mgr.record_outcome("planner", 2, ok=True, latency_ms=100.0, workspace_id="ws-a")
        ev = breach["evaluation"]
        assert ev["action"] == "rolled_back"
        assert ev["rolled_back"] is True
        assert "error_rate" in ev["reason"]
        assert ev["rollout"]["status"] == "rolled_back"
        assert ev["rollout"]["canary_percent"] == 0

        # After rollback, sticky keys route exclusively to baseline v1
        post = mgr.resolve_version("planner", workspace_id="ws-a", sticky_key="k-1")
        assert post["version"] == 1
        assert post["arm"] == "baseline"
        assert post["status"] == "rolled_back"

        # Healthy latency + low error canary can be promoted
        mgr.set_rollout(
            "planner",
            workspace_id="ws-a",
            baseline_version=1,
            canary_version=3,
            canary_percent=20,
            min_samples=3,
            max_error_rate=0.1,
            max_p95_latency_ms=200.0,
            auto_rollback=True,
        )
        for _ in range(3):
            res = mgr.record_outcome("planner", 3, ok=True, latency_ms=45.0, workspace_id="ws-a")
        assert res["evaluation"]["action"] == "healthy"
        promoted = mgr.promote_canary("planner", workspace_id="ws-a")
        assert promoted["rollout"]["baseline_version"] == 3
        assert promoted["rollout"]["status"] == "promoted"

        # Latency SLA breach auto-rollback
        mgr.set_rollout(
            "coder",
            workspace_id="ws-a",
            baseline_version=1,
            canary_version=2,
            canary_percent=100,
            min_samples=2,
            max_error_rate=0.5,
            max_p95_latency_ms=100.0,
            auto_rollback=True,
        )
        mgr.record_outcome("coder", 2, ok=True, latency_ms=50.0, workspace_id="ws-a")
        slow = mgr.record_outcome("coder", 2, ok=True, latency_ms=250.0, workspace_id="ws-a")
        assert slow["evaluation"]["action"] == "rolled_back"
        assert "p95_latency_ms" in slow["evaluation"]["reason"]
    finally:
        mgr.close()


# ---------------------------------------------------------------------------
# 2. Online Guardrails & Rubric Judge Pipeline
# ---------------------------------------------------------------------------


def test_online_guardrails_evaluators_and_modes():
    # Secret leak detection & redaction
    sec_guard = SecretLeakGuardrail(mode="redact", block_on_match=True)
    sec_v, sec_clean = sec_guard.evaluate("token=sk-1234567890abcdefghijklmnop")
    assert sec_v.passed is False
    assert "sk-1234567890abcdefghijklmnop" not in sec_clean

    # Regex deny + require
    rx_guard = RegexGuardrail(deny_patterns=[r"rm\s+-rf"], require_patterns=[r"summary:"])
    assert rx_guard.evaluate("summary: safe changes").passed is True
    bad_rx = rx_guard.evaluate("run rm -rf /")
    assert bad_rx.passed is False
    assert "rm\\s+-rf" in bad_rx.reason

    # JSON schema contract (including fenced JSON extraction)
    js_guard = JsonSchemaGuardrail(
        schema={
            "type": "object",
            "required": ["status", "score"],
            "properties": {"status": {"type": "string", "enum": ["ok", "fail"]}, "score": {"type": "integer"}},
        }
    )
    assert js_guard.evaluate('```json\n{"status": "ok", "score": 9}\n```').passed is True
    assert js_guard.evaluate('{"status": "bad", "score": "nope"}').passed is False

    # Rubric judge builtin + custom judge_fn
    rubric = [
        {"name": "grounding", "weight": 2.0, "keywords": ["verified", "tests"], "min_chars": 20},
        {"name": "no_stub", "weight": 1.0, "forbidden_keywords": ["TODO"]},
    ]
    judge = RubricJudgeGuardrail(rubric=rubric, min_score=0.8)
    assert judge.evaluate("All tests passed and verified cleanly.").passed is True
    assert judge.evaluate("TODO fix later").passed is False

    # Enforce vs shadow pipeline modes & rolling metrics
    async_scores: list[str] = []

    async def _async_judge(text: str, **_kw):
        async_scores.append(text)
        return {"score": 0.9 if "good" in text else 0.2, "reason": "async-llm-judge"}

    async def _run():
        pipe = GuardrailPipeline(judge_fn=_async_judge)
        rules = {
            "secret_leak": True,
            "deny_regex": [r"DROP TABLE"],
            "json_schema": {"type": "object", "required": ["answer"]},
            "rubric": [{"name": "quality", "weight": 1.0}],
            "min_rubric_score": 0.5,
        }
        enforced = await pipe.aevaluate(
            '{"answer": "bad DROP TABLE sk-abcdefghij123456789012"}',
            mode="enforce",
            rules=rules,
            workspace_id="ws-g1",
            trace_id="tr-1",
        )
        assert enforced.passed is False
        assert enforced.blocked is True
        assert "sk-abcdefghij123456789012" not in enforced.sanitized_text

        shadowed = await pipe.aevaluate(
            '{"answer": "DROP TABLE"}',
            mode="shadow",
            rules=rules,
            workspace_id="ws-g1",
            trace_id="tr-2",
        )
        assert shadowed.passed is False
        assert shadowed.blocked is False

        ok_rep = await pipe.aevaluate(
            '{"answer": "good response"}',
            mode="enforce",
            rules=rules,
            workspace_id="ws-g1",
            trace_id="tr-3",
        )
        assert ok_rep.passed is True
        assert ok_rep.blocked is False

        summary = pipe.summary(workspace_id="ws-g1")
        assert summary["total_evaluated"] == 3
        assert summary["passed_count"] == 1
        assert summary["blocked_count"] == 1
        assert summary["shadow_violations"] == 1
        assert summary["evaluator_failures"]["regex"] == 2
        assert len(async_scores) == 3

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. End-to-end HTTP Routes + Full Wave-13 SDK v2 Async & Sync Parity
# ---------------------------------------------------------------------------


def _build_full_wave13_app():
    auth = _auth_state()
    raw_app = FastAPI()
    _routes_files_batches.register(raw_app)
    _routes_sandboxes.register(raw_app)
    _routes_routing.register(raw_app)
    _routes_analytics.register(raw_app)
    _routes_evals.register(raw_app)
    _routes_saml.register(raw_app)

    async def _echo_batch_executor(item: dict[str, Any]):
        return 200, {"id": item["custom_id"], "echo": item["body"]}

    raw_app.state.batch_item_executor = _echo_batch_executor
    return OwnerAuthMiddleware(raw_app, auth_state=auth)


def test_wave13d_routes_rbac_and_sdk_v2_full_parity(tmp_path, monkeypatch):
    _isolate_home(tmp_path, monkeypatch)
    _reset_all_singletons()
    app = _build_full_wave13_app()

    try:
        keys = get_api_key_store()
        admin_token, _ = keys.issue_key(
            "sdk-admin",
            scopes=(
                "analytics:*",
                "evals:*",
                "chat:read",
                "chat:write",
                "sandboxes:manage",
                "executions:write",
                "workflows:run",
                "system:reload",
                "orgs:*",
                "read:*",
            ),
            workspace_id="ws-sdk",
            org_id="acme-org",
        )
        member_token, _ = keys.issue_key(
            "sdk-member",
            scopes=("analytics:read", "analytics:write", "evals:read", "evals:run"),
            workspace_id="ws-13d",
        )
        viewer_token, _ = keys.issue_key(
            "sdk-viewer",
            scopes=("analytics:read", "evals:read", "read:*"),
            workspace_id="ws-13d",
        )

        # Forward AsyncOpenProgram HTTP calls straight into our FastAPI app via ASGITransport
        class _ASGINativeConn:
            def __init__(self, token: str) -> None:
                self._token = token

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
                    if "json" in ctype:
                        return resp.json()
                    return resp.text

        async def _verify_async_and_rbac():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:18100",
            ) as raw_cli:
                # Viewer cannot mutate prompt rollouts or evaluate guardrails
                r_rollout_deny = await raw_cli.put(
                    "/api/analytics/prompts/agent-sys/rollout",
                    json={"baseline_version": 1, "canary_version": 2, "canary_percent": 10},
                    headers={"Authorization": f"Bearer {viewer_token}"},
                )
                assert r_rollout_deny.status_code == 403
                r_guard_deny = await raw_cli.post(
                    "/api/evals/guardrails/evaluate",
                    json={"text": "hello"},
                    headers={"Authorization": f"Bearer {viewer_token}"},
                )
                assert r_guard_deny.status_code == 403

                # Scoped member cannot cross into another workspace on rollouts or guardrails
                r_ws_deny = await raw_cli.put(
                    "/api/analytics/prompts/agent-sys/rollout",
                    json={"workspace_id": "ws-other", "baseline_version": 1},
                    headers={"Authorization": f"Bearer {member_token}"},
                )
                assert r_ws_deny.status_code == 403
                r_gws_deny = await raw_cli.post(
                    "/api/evals/guardrails/evaluate",
                    json={"workspace_id": "ws-other", "text": "hello"},
                    headers={"Authorization": f"Bearer {member_token}"},
                )
                assert r_gws_deny.status_code == 403

            sdk = AsyncOpenProgram(url="http://127.0.0.1:18100")
            conn = _ASGINativeConn(admin_token)
            monkeypatch.setattr(sdk, "_connected", lambda: asyncio.sleep(0, result=conn))

            # 1) Files & Batches
            jsonl = '{"custom_id": "r1", "method": "POST", "url": "/v1/responses", "body": {"input": "hi"}}\n'
            f_created = await sdk.files.upload("batch.jsonl", content=jsonl, purpose="batch")
            fid = f_created["id"]
            assert (await sdk.files.get(fid))["filename"] == "batch.jsonl"
            assert any(item["id"] == fid for item in (await sdk.files.list(purpose="batch"))["data"])
            assert "custom_id" in str(await sdk.files.get_content(fid))

            b_res = await sdk.batches.create(fid, "/v1/responses", execute_immediately=True)
            assert b_res["status"] == "completed"
            assert any(item["id"] == b_res["id"] for item in (await sdk.batches.list())["data"])
            assert (await sdk.batches.get(b_res["id"]))["id"] == b_res["id"]
            b_queued = await sdk.batches.create(fid, "/v1/responses", execute_immediately=False)
            assert (await sdk.batches.cancel(b_queued["id"]))["status"] in {"cancelling", "cancelled"}
            assert (await sdk.files.delete(fid))["deleted"] is True

            # 2) Sandboxes + CoW + Egress + PR Watchdog
            sb = (await sdk.sandboxes.create(allowed_domains=["pypi.org"], ttl_s=600.0))["sandbox"]
            sid = sb["sandbox_id"]
            assert (await sdk.sandboxes.get(sid))["sandbox"]["sandbox_id"] == sid
            assert any(s["sandbox_id"] == sid for s in (await sdk.sandboxes.list())["sandboxes"])
            exec_res = await sdk.sandboxes.exec(sid, "echo sdk-sandbox-ok")
            assert exec_res["exit_code"] == 0
            assert "sdk-sandbox-ok" in exec_res["stdout"]
            snap = (await sdk.sandboxes.snapshot(sid, label="v1"))["snapshot"]
            assert any(s["snapshot_id"] == snap["snapshot_id"] for s in (await sdk.sandboxes.list_snapshots(sid))["snapshots"])
            forked = (await sdk.sandboxes.fork(sid, snapshot_id=snap["snapshot_id"]))["sandbox"]
            assert forked["sandbox_id"] != sid
            eg_ok = await sdk.sandboxes.check_egress(sid, "pypi.org", port=443, resolved_ips=["151.101.0.223"])
            assert eg_ok["decision"]["allowed"] is True
            eg_no = await sdk.sandboxes.check_egress(sid, "169.254.169.254", port=80)
            assert eg_no["decision"]["allowed"] is False
            assert (await sdk.sandboxes.delete(forked["sandbox_id"]))["deleted"] is True
            assert (await sdk.sandboxes.delete(sid))["deleted"] is True

            repo_dir = tmp_path / "repo"
            repo_dir.mkdir(exist_ok=True)
            wd = (await sdk.watchdog_runs.create(str(repo_dir), "feat/sdk", pr_number=17))["run"]
            rid = wd["run_id"]
            assert any(r["run_id"] == rid for r in (await sdk.watchdog_runs.list())["runs"])
            assert (await sdk.watchdog_runs.get(rid))["run"]["run_id"] == rid
            ev_wd = (await sdk.watchdog_runs.evaluate(rid))["run"]
            assert ev_wd["run_id"] == rid

            # 3) Routing health, Prompt Rollouts, Guardrails, SAML
            rh = await sdk.routing.get_health()
            assert "routes" in rh and "summary" in rh

            r_set = await sdk.prompts.set_rollout(
                "sys-prompt",
                baseline_version=1,
                canary_version=2,
                canary_percent=100,
                min_samples=1,
                max_error_rate=0.1,
                workspace_id="ws-sdk",
            )
            assert r_set["rollout"]["canary_version"] == 2
            assert (await sdk.prompts.get_rollout("sys-prompt", workspace_id="ws-sdk"))["rollout"]["canary_percent"] == 100
            resolved = await sdk.prompts.resolve("sys-prompt", sticky_key="s1", workspace_id="ws-sdk")
            assert resolved["version"] == 2
            rolled = await sdk.prompts.evaluate_rollout(
                "sys-prompt", version=2, ok=False, latency_ms=50.0, workspace_id="ws-sdk"
            )
            assert rolled["rolled_back"] is True

            gr = (
                await sdk.evals.guardrails.evaluate(
                    '{"ok": true}',
                    mode="enforce",
                    rules={"json_schema": {"type": "object", "required": ["ok"]}},
                    workspace_id="ws-sdk",
                    trace_id="tr-sdk",
                )
            )["report"]
            assert gr["passed"] is True
            gs = (await sdk.evals.guardrails.get_summary(workspace_id="ws-sdk"))["summary"]
            assert gs["total_evaluated"] == 1

            saml_cfg = await sdk.orgs.set_saml(
                "acme-org",
                {
                    "sp_entity_id": "https://sp.acme.test/metadata",
                    "acs_url": "https://sp.acme.test/api/auth/saml/acme-org/acs",
                    "idp_entity_id": "https://idp.acme.test/entity",
                    "idp_sso_url": "https://idp.acme.test/sso",
                    "idp_cert_pem": "-----BEGIN CERTIFICATE-----\nTEST\n-----END CERTIFICATE-----",
                },
            )
            assert saml_cfg["config"]["org_id"] == "acme-org"
            assert (await sdk.orgs.get_saml("acme-org"))["config"]["idp_sso_url"] == "https://idp.acme.test/sso"

        asyncio.run(_verify_async_and_rbac())

        # Sync OpenProgram wrapper parity smoke across every Wave-13 surface
        sync_sdk = OpenProgram(url="http://127.0.0.1:18100", start=False)
        sync_conn = _ASGINativeConn(admin_token)
        monkeypatch.setattr(sync_sdk._client, "_connected", lambda: asyncio.sleep(0, result=sync_conn))
        try:
            rh_sync = sync_sdk.routing.get_health()
            assert "routes" in rh_sync
            sf = sync_sdk.files.upload("sync.txt", content="hello sync", purpose="assistants")
            assert sync_sdk.files.get(sf["id"])["filename"] == "sync.txt"
            assert sync_sdk.files.delete(sf["id"])["deleted"] is True

            ssb = sync_sdk.sandboxes.create(allowed_domains=["github.com"])["sandbox"]
            assert sync_sdk.sandboxes.exec(ssb["sandbox_id"], "echo sync-ok")["exit_code"] == 0
            assert sync_sdk.sandboxes.check_egress(ssb["sandbox_id"], "github.com")["decision"]["allowed"] is True
            assert sync_sdk.sandboxes.delete(ssb["sandbox_id"])["deleted"] is True

            assert sync_sdk.prompts.set_rollout("sync-p", baseline_version=1, canary_version=2, canary_percent=10)["rollout"]["canary_percent"] == 10
            assert sync_sdk.prompts.resolve("sync-p", sticky_key="u1")["version"] in {1, 2}
            assert sync_sdk.evals.guardrails.evaluate("safe text", rules={"secret_leak": True})["report"]["passed"] is True
            assert sync_sdk.evals.guardrails.get_summary()["summary"]["total_evaluated"] >= 1
            assert sync_sdk.orgs.get_saml("acme-org")["config"]["org_id"] == "acme-org"
        finally:
            sync_sdk.close()
    finally:
        _reset_all_singletons()
