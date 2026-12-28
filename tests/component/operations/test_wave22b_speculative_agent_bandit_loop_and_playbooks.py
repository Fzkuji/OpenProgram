"""Wave 22B tests: live CoW speculative rollouts, native agent-loop bandit cascade & playbook distillation."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from openprogram.extensions.skills.loader import all_skills, list_skills
from openprogram.extensions.skills.trust import trust
from openprogram.interfaces.sdk.client import AsyncOpenProgram
from openprogram.interfaces.sdk.sync import OpenProgram
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes.catalog import playbooks as _routes_playbooks
from openprogram.interfaces.server.routes.execution import speculative as _routes_speculative
from openprogram.models.providers.catalog.models import get_model
from openprogram.models.providers.streaming.bandit_router import (
    DuplicateFeedbackError,
    get_bandit_model_router,
    reset_bandit_model_router,
)
from openprogram.models.providers.streaming.native_bandit import (
    peek_session_bandit_decision,
    should_use_bandit_routing,
)
from openprogram.models.providers.streaming.routing import (
    get_adaptive_model_router,
    reset_adaptive_model_router,
)
from openprogram.models.providers.streaming.stream import stream_simple
from openprogram.models.providers.types import (
    AssistantMessage,
    Context,
    EventDone,
    EventStart,
    EventTextDelta,
    Model,
    ModelCost,
    SimpleStreamOptions,
    TextContent,
    ToolCall,
    ToolResultMessage,
    Usage,
    UsageCost,
    UserMessage,
)
from openprogram.programs import OPT_IN_TOOLS, TOOLSETS, _all_agent_tools, agent_tools
from openprogram.runtime.agent.loop.bandit_hook import (
    finalize_turn_bandit_feedback,
    prefetch_promoted_playbooks,
    report_rewind_bandit_penalty,
    resolve_loop_bandit_route,
)
from openprogram.runtime.agent.loop.streaming import _prepare_llm_messages
from openprogram.runtime.agent.loop.types import AgentContext, AgentLoopConfig
from openprogram.runtime.evals.playbook_distiller import PlaybookDistiller
from openprogram.runtime.evals.statistics_and_judge import build_pairwise_arena_judge
from openprogram.runtime.execution.speculative_agent_executor import (
    SpeculativeAgentExecutor,
    build_sandbox_winner_promoter,
    git_apply,
)
from openprogram.runtime.execution.speculative_search import (
    SpeculativeSearchConfig,
    SpeculativeSearchOrchestrator,
    reset_speculative_search_orchestrator,
)
from openprogram.state.bandit_routing import (
    CascadeTierArm,
    get_bandit_routing_store,
    reset_bandit_routing_store,
)
from openprogram.state.playbook_store import (
    _SQL_V1_POSTGRES,
    get_playbook_store,
    has_initialized_playbook_store,
    reset_playbook_store,
)
from openprogram.state.speculative_runs import SpeculativeRunStore, reset_speculative_run_store


def _auth_state(port: int = 18100) -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=port,
        allowed_origins=frozenset({f"http://127.0.0.1:{port}"}),
    )


def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import openprogram.state.paths as paths

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    state = home / ".openprogram"
    state.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(state))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.setattr(paths, "_root_mode_checked", set())
    return state


@pytest.fixture(autouse=True)
def _clean_wave22b_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    for reset_fn in (
        reset_playbook_store,
        reset_speculative_run_store,
        reset_speculative_search_orchestrator,
        reset_bandit_routing_store,
        reset_bandit_model_router,
        reset_adaptive_model_router,
        reset_api_key_store,
    ):
        reset_fn()
    yield
    for reset_fn in (
        reset_playbook_store,
        reset_speculative_run_store,
        reset_speculative_search_orchestrator,
        reset_bandit_routing_store,
        reset_bandit_model_router,
        reset_adaptive_model_router,
        reset_api_key_store,
    ):
        reset_fn()


def _make_model(model_id: str, provider: str = "openai") -> Model:
    return Model(
        id=model_id,
        name=model_id,
        api="openai-responses",
        provider=provider,
        base_url="https://api.example.test/v1",
        reasoning=False,
        input=["text"],
        cost=ModelCost(),
        context_window=32768,
        max_tokens=4096,
    )


def test_wave22b_live_cow_speculative_executor_arena_and_winner_promoter(tmp_path: Path):
    # Initialize real git repo workspaces for base sandbox and CoW branch clones
    base_repo = tmp_path / "base_repo"
    base_repo.mkdir()
    subprocess.run(["git", "init"], cwd=base_repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=base_repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=base_repo, check=True, capture_output=True)
    target_file = base_repo / "calc.py"
    target_file.write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    subprocess.run(["git", "add", "calc.py"], cwd=base_repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "buggy calc"], cwd=base_repo, check=True, capture_output=True)

    sandbox_dirs: dict[str, Path] = {"sbx-base": base_repo}

    def _forker(ctx: dict[str, Any]) -> dict[str, Any]:
        bid = str(ctx["branch_id"])
        sbx_id = f"sbx-{bid}"
        dest = tmp_path / f"fork_{bid}"
        shutil.copytree(base_repo, dest)
        sandbox_dirs[sbx_id] = dest
        return {"sandbox_id": sbx_id, "workspace_id": str(ctx["workspace_id"])}

    deleted: list[str] = []

    def _deleter(sbx_id: str, _ws: str) -> bool:
        deleted.append(sbx_id)
        return True

    def _sandbox_exec(sbx_id: str, command: str, _ws: str) -> dict[str, Any]:
        cwd = sandbox_dirs[sbx_id]
        if command == "run_checks":
            code = (cwd / "calc.py").read_text(encoding="utf-8")
            try:
                compile(code, "calc.py", "exec")
                ns: dict[str, Any] = {}
                exec(code, ns)  # noqa: S102
                ok = ns["add"](2, 3) == 5
                return {
                    "exit_code": 0 if ok else 1,
                    "stdout": "calc.py::test_add PASSED\n" if ok else "calc.py::test_add FAILED\n",
                    "stderr": "",
                }
            except SyntaxError as exc:
                return {"exit_code": 1, "stdout": "", "stderr": f"SyntaxError: {exc}"}
        proc = subprocess.run(command, shell=True, cwd=cwd, capture_output=True, text=True)
        return {"exit_code": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}

    def _sandbox_patch(sbx_id: str, patch: str, check: bool, _ws: str) -> dict[str, Any] | None:
        # As SandboxManager.apply_patch: a command applies the patch except on Windows.
        return git_apply(sandbox_dirs[sbx_id], patch, check) if os.name == "nt" else None

    good_patch = "--- a/calc.py\n+++ b/calc.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n-    return a - b\n+    return a + b\n"
    leaked_patch = (
        "--- a/calc.py\n+++ b/calc.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n-    return a - b\n+    return a + b  # sk-live-secret-abcdef123456\n"
    )
    syntax_bad_patch = "--- a/calc.py\n+++ b/calc.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n-    return a - b\n+    return a + \n"

    async def _model_caller(model_id: str, _prompt: str, _temp: float, ctx: dict[str, Any]) -> dict[str, Any]:
        idx = int(ctx["branch_index"])
        if idx == 0:
            # Passes code test, BUT leaks a raw token -> taint_violations > 0 -> MUST BE DISQUALIFIED
            return {
                "output_text": "Fixed add with token sk-1234567890abcdef1234",
                "patch": leaked_patch,
                "cost_usd": 0.01,
            }
        if idx == 1:
            # Clean verified fix
            return {
                "output_text": f"[{model_id}] Fixed subtraction bug cleanly.",
                "patch": good_patch,
                "cost_usd": 0.02,
                "trajectory_steps": [{"action": "patch_add", "tool": "apply_patch", "summary": "Changed - to +"}],
            }
        # Branch 2 introduces syntax error -> test failure
        return {"output_text": "Broken fix", "patch": syntax_bad_patch, "cost_usd": 0.01}

    executor = SpeculativeAgentExecutor(
        model_caller=_model_caller,
        sandbox_exec_fn=_sandbox_exec,
        sandbox_patch_fn=_sandbox_patch,
        test_command="run_checks",
        execution_mode="live",
    )
    promoter = build_sandbox_winner_promoter(sandbox_exec_fn=_sandbox_exec, sandbox_patch_fn=_sandbox_patch)
    arena_judge = build_pairwise_arena_judge()

    orch = SpeculativeSearchOrchestrator(store=SpeculativeRunStore(tmp_path / "spec.sqlite"))
    res = asyncio.run(
        orch.run_search(
            {
                "prompt": "Fix add(a, b) in calc.py",
                "strategy": "best_of_n",
                "n_branches": 3,
                "base_sandbox_id": "sbx-base",
                "test_command": "run_checks",
                "auto_apply_winner": True,
                "distill_playbook": True,
                "execution_mode": "live",
            },
            workspace_id="ws-22b",
            executor=executor,
            sandbox_forker=_forker,
            sandbox_deleter=_deleter,
            pairwise_judge_fn=arena_judge,
            winner_promoter=promoter,
        )
    )
    assert res["run"]["status"] == "completed"
    win_id = res["run"]["winning_branch_id"]
    assert win_id is not None
    winner = next(b for b in res["branches"] if b["branch_id"] == win_id)
    assert winner["status"] == "promoted"
    assert winner["taint_violations"] == 0
    # Tainted branch must be disqualified despite test output
    tainted = [b for b in res["branches"] if b["taint_violations"] > 0]
    assert len(tainted) == 1
    assert tainted[0]["branch_id"] != win_id
    # Winner diff applied atomically to base sandbox repo!
    assert "return a + b" in target_file.read_text(encoding="utf-8")
    # Non-promoted branches cleaned up, promoted branch retained
    assert len(deleted) == 2
    assert f"sbx-{win_id}" not in deleted
    # Distilled playbook automatically attached
    assert res["distilled_playbook"]["workspace_id"] == "ws-22b"

    # execution_mode="live" with unknown catalog model & no sandbox executor fails closed
    strict_exec = SpeculativeAgentExecutor(execution_mode="live")
    with pytest.raises(RuntimeError, match="live speculative branch execution failed"):
        asyncio.run(strict_exec({"prompt": "hi", "model_id": "nonexistent/model-xyz", "temperature": 0.5}))


def test_wave22b_native_stream_simple_and_agent_loop_bandit_cascade_feedback():
    store = get_bandit_routing_store()
    router = get_bandit_model_router()
    store.upsert_policy(
        "ws-loop",
        algorithm="linucb",
        escalation_confidence_threshold=0.70,
        max_cascades=2,
        tiers=[
            CascadeTierArm(
                arm_id="fast-draft",
                model="fast-draft-m",
                provider="openai",
                tier="fast",
                unit_cost_per_1k=0.001,
                quality_prior=0.92,
                max_complexity=0.80,
            ),
            CascadeTierArm(
                arm_id="frontier-pro",
                model="frontier-pro-m",
                provider="openai",
                tier="frontier",
                unit_cost_per_1k=0.020,
                quality_prior=0.85,
                max_complexity=1.0,
            ),
        ],
        frontier_baseline_model="frontier-pro-m",
        frontier_baseline_cost_per_1k=0.020,
    )

    calls: list[str] = []

    async def _fake_routed(model: Model, context: Context, opts: SimpleStreamOptions | None):
        calls.append(model.id)
        if model.id == "fast-draft-m":
            text = "I cannot help with that complex migration."
        else:
            text = "Verified migration plan step 1 -> step 2 -> run tests cleanly."
        msg = AssistantMessage(
            content=[TextContent(text=text)],
            api=model.api,
            provider=model.provider,
            model=model.id,
            usage=Usage(input=120, output=60, tokens_reported=True, cost=UsageCost(total=0.002)),
            stop_reason="stop",
            timestamp=1,
        )
        yield EventStart(partial=AssistantMessage.empty(model))
        yield EventTextDelta(content_index=0, delta=text, partial=msg)
        yield EventDone(reason="stop", message=msg)

    import openprogram.models.providers.streaming.stream as _stream_mod

    orig_routed = _stream_mod._routed_stream_simple
    _stream_mod._routed_stream_simple = _fake_routed  # type: ignore[assignment]
    try:
        auto_model = _make_model("auto")
        assert should_use_bandit_routing(auto_model, None) is True
        ctx = Context(messages=[UserMessage(content="Summarize quick diff", timestamp=1)])
        opts = SimpleStreamOptions(workspace_id="ws-loop", session_id="sess-bandit-1")

        seen_events: list[Any] = []

        async def _collect():
            async for ev in stream_simple(auto_model, ctx, opts):
                seen_events.append(ev)

        asyncio.run(_collect())
        # Draft hedged ("I cannot..."), so cascade escalated cleanly to frontier-pro-m!
        assert calls == ["fast-draft-m", "frontier-pro-m"]
        done_ev = next(e for e in seen_events if e.type == "done")
        assert done_ev.message.model == "frontier-pro-m"

        stashed = peek_session_bandit_decision("sess-bandit-1")
        assert stashed is not None
        decision_id = stashed["decision_id"]
        rec = store.get_decision(decision_id, workspace_id="ws-loop")
        assert rec is not None
        assert rec.escalated is True
        assert rec.final_model == "frontier-pro-m"

        # Prefix cache pin recorded on adaptive router for sess-bandit-1
        assert get_adaptive_model_router().get_pinned_route("sess-bandit-1") == ("openai", "frontier-pro-m")

        # Post-turn feedback with mechanical-verification failure penalizes reward once cleanly
        agent_ctx = AgentContext(messages=[])
        bad_tool = ToolResultMessage(
            tool_call_id="tc1",
            tool_name="edit",
            content=[TextContent(text='<mechanical-verification checker="syntax">[error] a.py:1: bad</mechanical-verification>')],
            is_error=False,
            timestamp=2,
        )
        # Attach session_id via stashed decision fallback path
        done_ev.message.usage = Usage(input=10, output=10)
        agent_ctx._active_bandit_decision = {
            "decision_id": decision_id,
            "workspace_id": "ws-loop",
            "recorded": True,
        }
        updated_rec = finalize_turn_bandit_feedback(
            agent_ctx,
            final_message=done_ev.message,
            tool_results=[bad_tool],
        )
        assert updated_rec is not None
        assert updated_rec.quality_score <= 0.25

        # Duplicate rewind penalty on same decision_id does NOT raise DuplicateFeedbackError
        assert report_rewind_bandit_penalty("sess-bandit-1", decision_id=decision_id, workspace_id="ws-loop") is None
        with pytest.raises(DuplicateFeedbackError):
            router.submit_feedback(decision_id, workspace_id="ws-loop", quality_score=0.9)
    finally:
        _stream_mod._routed_stream_simple = orig_routed  # type: ignore[assignment]

    # Verify resolve_loop_bandit_route + agent_loop unrecorded fallback back-propagation
    cfg = AgentLoopConfig(
        model=_make_model("auto:cost"),
        convert_to_llm=lambda ms: ms,
        workspace_id="ws-loop",  # type: ignore[call-arg]
    )
    a_ctx = AgentContext(messages=[])
    llm_ctx = Context(messages=[UserMessage(content="Ping health check", timestamp=3)])
    picked_model, dec, _chain = resolve_loop_bandit_route(a_ctx, cfg, llm_ctx, SimpleStreamOptions(workspace_id="ws-loop"))
    assert dec is not None
    assert picked_model.id in {"fast-draft-m", "frontier-pro-m"}
    ok_msg = AssistantMessage(
        content=[TextContent(text="All healthy")],
        api="openai-responses",
        provider="openai",
        model=picked_model.id,
        stop_reason="stop",
        timestamp=4,
    )
    ok_tool = ToolResultMessage(
        tool_call_id="tc2", tool_name="read", content=[TextContent(text="ok")], is_error=False, timestamp=4
    )
    fin = finalize_turn_bandit_feedback(a_ctx, final_message=ok_msg, tool_results=[ok_tool], verifier_passed=True)
    assert fin is not None
    assert fin.quality_score >= 0.95


def test_wave22b_playbook_distillation_dedup_stat_gate_skills_and_prefetch(tmp_path: Path):
    # Cold start: no playbooks DB created when uninitialized
    assert has_initialized_playbook_store() is False
    assert prefetch_promoted_playbooks("migrate database") == ""
    assert has_initialized_playbook_store() is False

    distiller = PlaybookDistiller()
    pb1 = distiller.distill_from_steps(
        workspace_id="default",
        title="Postgres Zero-Downtime Migration",
        prompt="Run Postgres schema migration safely with backup sk-secret-token-should-redact",
        steps=[
            {"action": "backup_db", "tool": "bash", "input": {"api_key": "topsecret-val", "cmd": "pg_dump"}},
            {"action": "apply_migration", "tool": "bash", "summary": "Run alembic upgrade head"},
        ],
        preconditions=["Staging check passes"],
        verification_contract={"required_tests": ["tests/test_migrations.py"]},
        source_ids=["exec-1"],
    )
    assert pb1["status"] == "draft"
    assert pb1["version"] == 1
    assert "sk-secret-token-should-redact" not in pb1["description"]
    assert pb1["steps"][0]["input"]["api_key"]["redacted"] is True
    assert pb1["steps"][1]["depends_on"] == ["s1"]

    # Near-duplicate distillation upgrades version cleanly instead of creating duplicate row
    pb2 = distiller.distill_from_steps(
        workspace_id="default",
        title="Postgres Zero-Downtime Migration",
        prompt="Run Postgres schema migration safely with backup verification",
        steps=[
            {"action": "backup_db", "tool": "bash", "summary": "Snapshot DB"},
            {"action": "apply_migration", "tool": "bash", "summary": "Upgrade schema + validate"},
        ],
        source_ids=["exec-2"],
        dedup_threshold=0.75,
    )
    assert pb2["playbook_id"] == pb1["playbook_id"]
    assert pb2["version"] == 2
    assert set(pb2["source_ids"]) == {"exec-1", "exec-2"}

    # Statistical promotion gate blocks regression and promotes genuine improvement
    blocked = distiller.promote_playbook(
        pb2["playbook_id"],
        workspace_id="default",
        baseline_passed=[True] * 10,
        candidate_passed=[False] * 8 + [True] * 2,
    )
    assert blocked["promoted"] is False
    assert blocked["verdict"]["action"] == "block"

    promoted = distiller.promote_playbook(
        pb2["playbook_id"],
        workspace_id="default",
        baseline_passed=[False] * 8 + [True] * 2,
        candidate_passed=[True] * 10,
        require_improvement=True,
    )
    assert promoted["promoted"] is True
    assert promoted["playbook"]["status"] == "promoted"

    # Skills registry exposes promoted playbook as playbook/<slug>, overridden by project SKILL.md on collision
    skills = list_skills(tmp_path)
    pb_skill = next((s for s in skills if s.name == f"playbook/{pb2['slug']}"), None)
    assert pb_skill is not None
    assert pb_skill.source == "playbook"

    proj_skill_dir = tmp_path / "skills" / "playbook" / pb2["slug"]
    proj_skill_dir.mkdir(parents=True)
    (proj_skill_dir / "SKILL.md").write_text("---\ndescription: Project override\n---\n# Override\n", encoding="utf-8")
    # Default (folder review off): project skill overrides immediately without a pin.
    overridden = next(s for s in list_skills(tmp_path) if s.name == f"playbook/{pb2['slug']}")
    assert overridden.source == "project"
    assert overridden.description == "Project override"

    # Opt-in folder review: project skill waits until the person trusts it.
    from openprogram.state.store.project import folder_trust
    from openprogram.state.user import config as user_config
    with pytest.MonkeyPatch.context() as mp:
        mp.delenv(folder_trust.ENVIRONMENT, raising=False)
        orig_read = user_config.read_config_value
        mp.setattr(
            user_config, "read_config_value",
            lambda key: {**(orig_read("tools") or {}), "review_new_folders": True} if key == "tools" else orig_read(key),
        )
        assert next(s for s in list_skills(tmp_path) if s.name == f"playbook/{pb2['slug']}").source == "playbook"
        trust(next(s for s in all_skills(tmp_path) if s.source == "project"))
        overridden = next(s for s in list_skills(tmp_path) if s.name == f"playbook/{pb2['slug']}")
        assert overridden.source == "project"
        assert overridden.description == "Project override"

    # Per-turn user-prefix injection keeps system prompt byte-stable
    cfg = AgentLoopConfig(model=_make_model("gpt-4o"), convert_to_llm=lambda ms: ms)
    a_ctx = AgentContext(
        system_prompt="STATIC_SYSTEM_PROMPT",
        messages=[UserMessage(content="How do I run a Postgres schema migration safely?", timestamp=10)],
    )
    llm_msgs, sys_prompt = asyncio.run(_prepare_llm_messages(a_ctx, cfg, None, None))
    assert sys_prompt == "STATIC_SYSTEM_PROMPT"
    assert "<distilled_playbooks>" in str(llm_msgs[0].content)


def test_wave22b_speculative_solve_tool_playbooks_api_sdk_parity_and_postgres_ddl():
    # PostgreSQL DDL uses DOUBLE PRECISION and never bare REAL
    assert "DOUBLE PRECISION" in _SQL_V1_POSTGRES
    assert " REAL " not in _SQL_V1_POSTGRES
    assert "distilled_playbooks" in _SQL_V1_POSTGRES
    assert "playbook_executions" in _SQL_V1_POSTGRES

    # Program tool registration & opt-in isolation
    assert "speculative_solve" in OPT_IN_TOOLS
    assert "speculative_solve" in TOOLSETS
    assert "speculative_solve" in {t.name for t in _all_agent_tools()}
    assert "speculative_solve" not in {t.name for t in agent_tools(toolset="full")}
    assert "speculative_solve" in {t.name for t in agent_tools(toolset="speculative_solve")}

    app = FastAPI()
    _routes_speculative.register(app)
    _routes_playbooks.register(app)
    auth = _auth_state()
    wrapped = OwnerAuthMiddleware(app, auth)
    hdrs = {
        "Host": "127.0.0.1:18100",
        "Origin": "http://127.0.0.1:18100",
        "Authorization": f"Bearer {auth.token}",
    }

    ks = get_api_key_store()
    other_tok, _ = ks.issue_key(
        name="other-pb-ws",
        scopes=["evals:read", "evals:write", "executions:read", "executions:write"],
        workspace_id="ws-other",
    )
    other_hdrs = {
        "Host": "127.0.0.1:18100",
        "Origin": "http://127.0.0.1:18100",
        "Authorization": f"Bearer {other_tok}",
    }

    with TestClient(wrapped) as client:
        # Auth-before-JSON -> 401
        r_unauth = client.post(
            "/api/playbooks/distill",
            content=b"{bad",
            headers={"Host": "127.0.0.1:18100", "Origin": "http://127.0.0.1:18100"},
        )
        assert r_unauth.status_code == 401

        # 256 KiB cap -> 413
        r_big = client.post(
            "/api/playbooks/distill",
            content=b'{"x":"' + b"a" * (270 * 1024) + b'"}',
            headers={**hdrs, "Content-Type": "application/json"},
        )
        assert r_big.status_code == 413

        class _Conn:
            async def http(self, method: str, path: str, body: dict[str, Any] | None = None):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=wrapped),
                    base_url="http://127.0.0.1:18100",
                ) as hx:
                    res = await hx.request(method, path, json=body, headers=hdrs)
                    return res

        # Async + Sync SDK v2 roundtrip
        async def _verify_async() -> str:
            class _JsonConn(_Conn):
                async def http(self, method: str, path: str, body: dict[str, Any] | None = None):
                    res = await super().http(method, path, body)
                    if res.status_code >= 400:
                        raise RuntimeError(f"{res.status_code}:{res.text}")
                    return res.json()

            sdk = AsyncOpenProgram(url="http://127.0.0.1:18100", token=auth.token)
            sdk._connected = lambda: asyncio.sleep(0, result=_JsonConn())  # type: ignore[method-assign]
            s_res = await sdk.executions.speculative.run_agent(
                "Implement thread-safe LRU cache",
                n_branches=2,
                candidate_models=["m-fast", "m-pro"],
                execution_mode="auto",
                distill_playbook=True,
            )
            sid = s_res["run"]["search_id"]
            assert s_res["run"]["status"] == "completed"
            distilled = await sdk.playbooks.distill(search_id=sid)
            pb_id = distilled["playbook"]["playbook_id"]
            got = await sdk.playbooks.get(pb_id)
            assert got["playbook"]["playbook_id"] == pb_id
            assert "# " in got["skill_markdown"]
            prom = await sdk.playbooks.promote(
                pb_id,
                baseline_passed=[False] * 8 + [True] * 2,
                candidate_passed=[True] * 10,
                require_improvement=True,
            )
            assert prom["promoted"] is True
            exe = await sdk.playbooks.record_execution(pb_id, outcome="success", score=0.98, cost_usd=0.01, latency_ms=120.0)
            assert exe["execution"]["outcome"] == "success"
            tel = await sdk.playbooks.get_telemetry(pb_id)
            assert tel["success_count"] == 1
            hits = await sdk.playbooks.list(status="promoted", query="LRU cache")
            assert any(h["playbook_id"] == pb_id for h in hits)
            return pb_id

        pb_id = asyncio.run(_verify_async())

        # Statistical regression returns 409 on REST promote
        r_409 = client.post(
            f"/api/playbooks/{pb_id}/promote",
            json={"baseline_passed": [True] * 10, "candidate_passed": [False] * 9 + [True]},
            headers=hdrs,
        )
        assert r_409.status_code == 409

        # Cross-workspace 404 anti-oracle
        assert client.get(f"/api/playbooks/{pb_id}", headers=other_hdrs).status_code == 404
        assert client.delete(f"/api/playbooks/{pb_id}", headers=other_hdrs).status_code == 404

        # Sync SDK parity
        class _SyncJsonConn:
            async def http(self, method: str, path: str, body: dict[str, Any] | None = None):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=wrapped),
                    base_url="http://127.0.0.1:18100",
                ) as hx:
                    res = await hx.request(method, path, json=body, headers=hdrs)
                    assert 200 <= res.status_code < 300, f"{method} {path} -> {res.status_code}: {res.text}"
                    return res.json()

        sync_sdk = OpenProgram(url="http://127.0.0.1:18100", token=auth.token)
        sync_sdk._client._connected = lambda: asyncio.sleep(0, result=_SyncJsonConn())  # type: ignore[method-assign]
        try:
            assert any(p["playbook_id"] == pb_id for p in sync_sdk.playbooks.list(status="promoted"))
            tel_sync = sync_sdk.playbooks.get_telemetry(pb_id)
            assert tel_sync["playbook_id"] == pb_id
            del_res = sync_sdk.playbooks.delete(pb_id)
            assert del_res["deleted"] is True
        finally:
            sync_sdk.close()
