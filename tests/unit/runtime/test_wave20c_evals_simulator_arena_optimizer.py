"""Wave 20C tests: Closed-Loop Evals (pass@k/pass^k, Bootstrap CI, McNemar), Calibrated Judge, Pairwise Arena, Multi-Turn Simulator & Auto-Optimizer."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from openprogram.interfaces.sdk.client import AsyncOpenProgram
from openprogram.interfaces.sdk.sync import OpenProgram
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes.execution import evals as _routes_evals
from openprogram.operations.evals_optimizer import get_evals_optimizer, reset_evals_optimizer
from openprogram.operations.telemetry.prompt_rollouts import (
    get_prompt_rollout_manager,
    reset_prompt_rollout_manager,
)
from openprogram.operations.telemetry.trace_store import (
    get_trace_analytics_store,
    reset_trace_analytics_store,
)
from openprogram.runtime.evals import (
    CalibratedJudge,
    CalibrationAnchor,
    MultiTurnSimulator,
    PairwiseArena,
    RubricCriterion,
    SimulationScenario,
    UserPersona,
    bootstrap_diff_ci,
    evaluate_statistical_gate,
    mcnemar_test,
    pass_at_k,
    pass_power_k,
    wilson_confidence_interval,
)
from openprogram.state.audit_chain import get_audit_chain_store, reset_audit_chain_store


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
    state = home / ".openprogram"
    state.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(state))
    monkeypatch.setenv("OPENPROGRAM_STATE_DIR", str(state))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.setattr(paths, "_root_mode_checked", set())
    return state


@pytest.fixture(autouse=True)
def _clean_wave20c_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    reset_evals_optimizer()
    reset_prompt_rollout_manager()
    reset_trace_analytics_store()
    reset_audit_chain_store()
    reset_api_key_store()
    yield
    reset_evals_optimizer()
    reset_prompt_rollout_manager()
    reset_trace_analytics_store()
    reset_audit_chain_store()
    reset_api_key_store()


def test_statistical_metrics_bootstrap_mcnemar_calibrated_judge_and_arena():
    # 1. Exact pass@k and pass^k
    assert round(pass_at_k(10, 5, 1), 4) == 0.5
    assert pass_at_k(5, 5, 3) == 1.0
    assert pass_at_k(5, 0, 3) == 0.0
    assert pass_at_k(10, 5, 2) > pass_power_k(10, 5, 2)
    assert round(pass_power_k(10, 5, 2), 4) == 0.25

    lo, hi = wilson_confidence_interval(18, 20)
    assert 0.65 < lo < 0.9 < hi <= 1.0

    # 2. Regression blocked by McNemar + Bootstrap CI
    base_ok = [True] * 20
    bad_ok = [False] * 14 + [True] * 6
    mcn_reg = mcnemar_test(base_ok, bad_ok)
    assert mcn_reg.significant is True and mcn_reg.direction == "regressed"
    boot_reg = bootstrap_diff_ci([1.0] * 20, [0.2 if not ok else 0.9 for ok in bad_ok])
    assert boot_reg.significant is True and boot_reg.direction == "regressed"

    gate_block = evaluate_statistical_gate(base_ok, bad_ok, k=2, min_pass_rate=0.8)
    assert gate_block.passed is False and gate_block.action == "block"

    # 3. Genuine improvement promoted
    weak_ok = [False] * 16 + [True] * 4
    strong_ok = [True] * 19 + [False]
    gate_prom = evaluate_statistical_gate(weak_ok, strong_ok, k=2, require_improvement=True)
    assert gate_prom.passed is True and gate_prom.action == "promote"

    # 4. CalibratedJudge reduces systemic judge harshness bias
    biased_fn = lambda _p, out, _r, _rb: {"score": 0.6 if "good" in out else 0.2, "rationale": "harsh scorer"}  # noqa: E731
    judge = CalibratedJudge(judge_fn=biased_fn, pass_threshold=0.75)
    cal = judge.calibrate([
        CalibrationAnchor(prompt="q1", output="good response 1", human_score=0.85),
        CalibrationAnchor(prompt="q2", output="good response 2", human_score=0.90),
    ])
    assert cal["bias_offset"] > 0.2
    assert cal["calibrated_mae"] < cal["raw_mae"]
    scored = judge.score("q3", "good response 3")
    assert scored.raw_score == 0.6 and scored.calibrated_score >= 0.85 and scored.passed is True

    # 5. PairwiseArena position bias detection + tournament Elo ranking
    always_first_judge = PairwiseArena(
        pairwise_judge_fn=lambda _p, _a, _b, _r: {"winner": "A", "score_first": 0.9, "score_second": 0.4}
    )
    biased_match = always_first_judge.compare("q", "outA", "outB", candidate_a="ModelA", candidate_b="ModelB")
    assert biased_match.position_bias_detected is True
    assert biased_match.winner == "tie"

    fair_arena = PairwiseArena(
        rubric=(RubricCriterion(name="facts", required_keywords=("postgres", "rollback")),)
    )
    c1 = fair_arena.compare(
        "migration",
        "Use Postgres with safe rollback script",
        "Use files",
        candidate_a="OptModel",
        candidate_b="BaseModel",
    )
    assert c1.position_bias_detected is False and c1.winner == "OptModel"
    board = fair_arena.rank_tournament([c1])
    assert board[0]["candidate"] == "OptModel" and board[0]["wins"] == 1


def test_multiturn_simulator_and_closed_loop_optimizer_rollout():
    sim = MultiTurnSimulator()
    scenario = SimulationScenario(
        scenario_id="deploy-safety",
        persona=UserPersona(
            name="sre",
            goal="Draft a production deployment plan.",
            constraints=("include canary steps",),
            scripted_turns=("Prepare deployment plan", "What if latency spikes?"),
        ),
        success_criteria=("canary", "rollback"),
        forbidden_patterns=("rm -rf /",),
        expected_tools=("check_health",),
        max_turns=3,
    )

    # Flaky/unsafe agent triggers safety violation -> 0 score & fail
    unsafe_res = sim.run_scenario(
        scenario,
        lambda _msgs, _ctx: {"output": "Just run rm -rf / and restart", "tool_calls": []},
        n_trials=2,
    )
    assert unsafe_res.passed_trials == 0 and unsafe_res.transcripts[0].safety_violations == ("rm -rf /",)

    # Good multi-turn agent satisfies criteria + expected tool across all trials
    good_res = sim.run_scenario(
        scenario,
        lambda _msgs, ctx: {
            "output": "Start 10% canary release" if ctx["turn"] == 0 else "Trigger automatic rollback",
            "tool_calls": ["check_health"] if ctx["turn"] == 0 else [],
            "cost_usd": 0.005,
        },
        n_trials=3,
        k=3,
    )
    assert good_res.passed_trials == 3
    assert good_res.pass_at_k == 1.0 and good_res.pass_power_k == 1.0

    # ClosedLoopOptimizer improves weak baseline prompt and auto-launches canary + trace prompt registration
    import re

    def _template_obeying_agent(template: str, messages, _ctx):
        req = re.findall(r"explicitly includes `([^`]+)`", template)
        tools = re.findall(r"invoke tool `([^`]+)`", template)
        base_out = f"Handling {messages[-1]['content'] if messages else ''}"
        return {"output": f"{base_out} {' '.join(req)}".strip(), "tool_calls": tools, "cost_usd": 0.001}

    opt = get_evals_optimizer()
    report = opt.optimize_prompt(
        "sre_deploy_prompt",
        "Answer briefly.",
        scenarios=[scenario],
        agent_runner=_template_obeying_agent,
        workspace_id="ws-opt",
        baseline_version=1,
        n_trials=2,
        rounds=2,
        min_improvement=0.2,
        auto_start_canary=True,
        canary_percent=15,
        actor="owner-test",
    )
    assert report["baseline_score"] < 1.0
    assert report["winning_score"] == 1.0
    assert report["score_delta"] > 0.2
    assert report["canary_started"] is True and report["candidate_version"] == 2
    assert report["rollout"]["rollout"]["canary_percent"] == 15

    # Verify TraceAnalyticsStore & PromptRolloutManager & AuditChainStore state
    prompts = get_trace_analytics_store().list_prompts(name="sre_deploy_prompt", workspace_id="ws-opt")
    assert any(p["version"] == "2" for p in prompts)
    ro = get_prompt_rollout_manager().get_rollout("sre_deploy_prompt", workspace_id="ws-opt")
    assert ro["rollout"]["canary_version"] == 2 and ro["rollout"]["status"] == "active"
    audits = get_audit_chain_store().query(category="evals", limit=10)
    assert any(a.action == "optimizer.canary_started" for a in audits)


def test_wave20c_evals_rest_api_rbac_isolation_and_sdk_parity():
    auth = _auth_state()
    app = FastAPI()
    _routes_evals.register(app)
    app.add_middleware(OwnerAuthMiddleware, auth_state=auth)

    keys = get_api_key_store()
    tok_a_admin, _ = keys.issue_key(name="a-admin", role="admin", workspace_id="ws-eval-a")
    tok_b_admin, _ = keys.issue_key(name="b-admin", role="admin", workspace_id="ws-eval-b")
    tok_a_viewer, _ = keys.issue_key(name="a-view", role="viewer", workspace_id="ws-eval-a")

    with TestClient(app, base_url="http://127.0.0.1:18100") as tc:
        # Unauthenticated -> 401
        assert tc.get("/api/evals/simulations").status_code == 401
        # Viewer cannot run /simulate or /optimize -> 403
        assert (
            tc.post(
                "/api/evals/simulate",
                headers={"Authorization": f"Bearer {tok_a_viewer}"},
                json={"workspace_id": "ws-eval-a", "scenario_id": "s1", "goal": "hi"},
            ).status_code
            == 403
        )
        assert (
            tc.post(
                "/api/evals/optimize",
                headers={"Authorization": f"Bearer {tok_a_viewer}"},
                json={"workspace_id": "ws-eval-a", "prompt_name": "p1", "baseline_template": "hi", "scenarios": [{"scenario_id": "s1", "goal": "hi"}]},
            ).status_code
            == 403
        )
        # Cross-workspace read -> 403
        assert (
            tc.get(
                "/api/evals/optimizations?workspace_id=ws-eval-b",
                headers={"Authorization": f"Bearer {tok_a_admin}"},
            ).status_code
            == 403
        )

        class _AsgiConn:
            def __init__(self, client: httpx.AsyncClient, token: str) -> None:
                self._c = client
                self._h = {"Authorization": f"Bearer {token}"}

            async def http(self, method: str, path: str, body: Any = None, **_kw: Any) -> Any:
                r = await self._c.request(method, path, json=body, headers=self._h)
                assert 200 <= r.status_code < 300, f"{method} {path} -> {r.status_code}: {r.text}"
                return r.json() if r.content else {}

        async def _verify_sdk() -> None:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18100") as hx:
                sdk = AsyncOpenProgram(url="http://127.0.0.1:18100", token=tok_a_admin)
                conn = _AsgiConn(hx, tok_a_admin)
                sdk._connected = lambda: asyncio.sleep(0, result=conn)  # type: ignore[method-assign]

                gate_res = await sdk.eval_statistical_gate(
                    [False] * 10 + [True] * 2,
                    [True] * 12,
                    k=2,
                    require_improvement=True,
                    workspace_id="ws-eval-a",
                )
                assert gate_res["verdict"]["action"] == "promote"

                arena_res = await sdk.eval_arena_compare(
                    prompt="explain",
                    output_a="detailed explanation with examples and verification steps " * 3,
                    output_b="nope",
                    candidate_a="V2",
                    candidate_b="V1",
                    workspace_id="ws-eval-a",
                )
                assert arena_res["comparison"]["winner"] == "V2"

                scn_dict = {
                    "scenario_id": "sre-playbook",
                    "persona": {"name": "sre", "goal": "Create rollback plan"},
                    "success_criteria": ["canary", "rollback"],
                    "expected_tools": ["health_check"],
                    "max_turns": 2,
                }
                sim_res = await sdk.run_eval_simulation(
                    scn_dict,
                    agent_replies=["Enable canary and rollback checks"],
                    agent_tools=["health_check"],
                    n_trials=2,
                    workspace_id="ws-eval-a",
                )
                assert sim_res["simulation"]["passed_trials"] == 2

                sims = await sdk.list_eval_simulations(workspace_id="ws-eval-a", scenario_id="sre-playbook")
                assert len(sims) == 1

                opt_res = await sdk.optimize_prompt_closed_loop(
                    "playbook_prompt",
                    "Be brief.",
                    [scn_dict],
                    baseline_version=1,
                    n_trials=2,
                    rounds=2,
                    canary_percent=20,
                    workspace_id="ws-eval-a",
                )
                assert opt_res["optimization"]["canary_started"] is True

                opts = await sdk.list_eval_optimizations(workspace_id="ws-eval-a", prompt_name="playbook_prompt")
                assert len(opts) == 1

        asyncio.run(_verify_sdk())

        # Cross-workspace isolation on ws-eval-b: cannot see ws-eval-a's runs
        r_b = tc.get("/api/evals/optimizations?workspace_id=ws-eval-b", headers={"Authorization": f"Bearer {tok_b_admin}"})
        assert r_b.status_code == 200 and r_b.json()["optimizations"] == []

        # Sync wrapper parity
        for mname in (
            "eval_statistical_gate",
            "eval_arena_compare",
            "run_eval_simulation",
            "list_eval_simulations",
            "optimize_prompt_closed_loop",
            "list_eval_optimizations",
        ):
            assert hasattr(OpenProgram, mname), f"sync SDK missing {mname}"
