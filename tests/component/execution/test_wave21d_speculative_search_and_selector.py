"""Wave 21D tests: Speculative Best-of-N / Beam Tree-Search Engine, CoW Racing & Arena Selector."""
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
from openprogram.interfaces.server.routes.execution import speculative as _routes_speculative
from openprogram.interfaces.server.routes.settings import routing as _routes_routing  # noqa: F401
from openprogram.operations.sandbox_manager import get_sandbox_manager, reset_sandbox_manager
from openprogram.runtime.execution.branch_selector import (
    BranchCandidate,
    select_winning_branch,
)
from openprogram.runtime.execution.speculative_search import (
    BranchExecutionResult,
    SpeculativeSearchOrchestrator,
    get_speculative_search_orchestrator,
    reset_speculative_search_orchestrator,
)
from openprogram.state.sandbox.images import reset_sandbox_image_store
from openprogram.state.speculative_runs import (
    _SQL_V1_POSTGRES,
    SpeculativeRunStore,
    reset_speculative_run_store,
)
from openprogram.state.test_quarantine import (
    FlakyTestQuarantineStore,
    reset_flaky_test_quarantine_store,
)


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
    monkeypatch.setenv("OPENPROGRAM_STATE_DIR", str(state))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.setattr(paths, "_root_mode_checked", set())
    return state


@pytest.fixture(autouse=True)
def _clean_wave21d_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    reset_speculative_search_orchestrator()
    reset_speculative_run_store()
    reset_flaky_test_quarantine_store()
    reset_sandbox_manager()
    reset_sandbox_image_store()
    reset_api_key_store()
    yield
    reset_speculative_search_orchestrator()
    reset_speculative_run_store()
    reset_flaky_test_quarantine_store()
    reset_sandbox_manager()
    reset_sandbox_image_store()
    reset_api_key_store()


def test_wave21d_lexicographic_selector_taint_quarantine_arena_and_diff(tmp_path: Path):
    qstore = FlakyTestQuarantineStore(tmp_path / "quarantine.sqlite")
    qstore.set_quarantine("test_flaky_net", quarantined=True, workspace_id="ws-sel", reason="flaky")
    assert qstore.is_quarantined("test_flaky_net", workspace_id="ws-sel")

    def _judge(prompt: str, a: str, b: str, ref: str):
        del prompt, ref
        if "ELEGANT" in a and "ELEGANT" not in b:
            return {"winner": "A", "score_first": 0.9, "score_second": 0.4, "rationale": "cleaner"}
        if "ELEGANT" in b and "ELEGANT" not in a:
            return {"winner": "B", "score_first": 0.4, "score_second": 0.9, "rationale": "cleaner"}
        return {"winner": "tie", "score_first": 0.6, "score_second": 0.6}

    candidates = [
        # Highest verifier score, BUT 1 taint violation -> MUST lose
        BranchCandidate(
            branch_id="b-tainted",
            model_id="m1",
            output_text="leaked secret",
            taint_violations=1,
            verifier_passed=True,
            verifier_score=1.0,
            test_results={"test_core": True},
        ),
        # Fails real non-flaky test
        BranchCandidate(
            branch_id="b-real-fail",
            model_id="m2",
            output_text="broken fix",
            verifier_passed=True,
            verifier_score=0.9,
            test_results={"test_core": False},
        ),
        # Only fails quarantined flaky test -> non_flaky_pass_rate == 1.0, ties with b-tie-big
        BranchCandidate(
            branch_id="b-winner",
            model_id="m3",
            output_text="ELEGANT minimal fix",
            verifier_passed=True,
            verifier_score=0.9,
            test_results={"test_core": True, "test_flaky_net": False},
            diff_lines_changed=12,
            impact_files_count=1,
        ),
        # Also passes tests cleanly, slightly less preferred by Arena judge and larger diff
        BranchCandidate(
            branch_id="b-runner-up",
            model_id="m4",
            output_text="verbose workaround fix",
            verifier_passed=True,
            verifier_score=0.9,
            test_results={"test_core": True},
            diff_lines_changed=90,
            impact_files_count=4,
        ),
    ]

    rep = select_winning_branch(
        "Fix bug without breaking invariants",
        candidates,
        workspace_id="ws-sel",
        pairwise_judge_fn=_judge,
        quarantine_store=qstore,
    )
    assert rep.winning_branch_id == "b-winner"
    by_id = {r["branch_id"]: r for r in rep.rankings}
    assert by_id["b-tainted"]["disqualified_taint"] is True
    assert "test_flaky_net" in by_id["b-winner"]["ignored_flaky_tests"]
    assert by_id["b-winner"]["non_flaky_pass_rate"] == 1.0
    assert by_id["b-winner"]["arena_elo"] > by_id["b-runner-up"]["arena_elo"]
    assert len(rep.contrastive_pairs) == 3
    qstore.close()


def test_wave21d_strategies_cow_fork_early_prune_beam_search_and_budget(tmp_path: Path):
    store = SpeculativeRunStore(tmp_path / "spec.sqlite")
    orch = SpeculativeSearchOrchestrator(store)
    mgr = get_sandbox_manager()
    base = mgr.create_sandbox(driver="local_cow", workspace_id="ws-race")
    mgr.write_file(base["sandbox_id"], "app.py", b"x = 1\n", workspace_id="ws-race")

    leased: list[str] = []
    released: list[str] = []

    def _fork(ctx: dict[str, Any]) -> dict[str, Any]:
        return mgr.fork_live_sandbox(str(ctx["sandbox_id"]), checkpoint_id=ctx.get("checkpoint_id"), workspace_id="ws-race")

    def _place(ctx: dict[str, Any]) -> dict[str, Any]:
        lid = f"lease-{ctx['branch_id']}"
        leased.append(lid)
        return {"node_id": "node-gpu-1", "lease": {"lease_id": lid}}

    def _release(lid: str) -> None:
        released.append(lid)

    # 1. best_of_n with CoW sandbox forking & placement lease release
    async def _cow_exec(ctx: dict[str, Any]) -> BranchExecutionResult:
        sb_id = ctx["sandbox_id"]
        assert sb_id and sb_id != base["sandbox_id"]
        idx = ctx["branch_index"]
        mgr.write_file(sb_id, "app.py", f"x = {idx + 10}\n".encode("utf-8"), workspace_id="ws-race")
        score = 0.7 if idx != 1 else 0.96
        return BranchExecutionResult(
            output_text=f"branch-{idx} ok",
            verifier_passed=True,
            verifier_score=score,
            cost_usd=0.05,
        )

    res1 = asyncio.run(
        orch.run_search(
            {
                "prompt": "Optimize app.py",
                "strategy": "best_of_n",
                "n_branches": 3,
                "base_sandbox_id": base["sandbox_id"],
                "placement": {"min_cpu_cores": 2},
                "auto_apply_winner": True,
            },
            workspace_id="ws-race",
            executor=_cow_exec,
            sandbox_forker=_fork,
            placement_resolver=_place,
            placement_releaser=_release,
        )
    )
    assert res1["run"]["status"] == "completed"
    win_bid = res1["run"]["winning_branch_id"]
    win_branch = next(b for b in res1["branches"] if b["branch_id"] == win_bid)
    assert win_branch["status"] == "promoted"
    assert mgr.read_file(base["sandbox_id"], "app.py", workspace_id="ws-race")["text"] == "x = 1\n"
    assert set(leased) == set(released) and len(leased) == 3

    # 2. early_prune_race with first_verified_wins=True cancels slow sibling branch
    async def _race_exec(ctx: dict[str, Any]) -> BranchExecutionResult:
        idx = ctx["branch_index"]
        if idx == 0:
            # Fast verified winner
            return BranchExecutionResult(
                output_text="fast verified solution",
                verifier_passed=True,
                verifier_score=1.0,
                cost_usd=0.02,
            )
        # Slow sibling awaits indefinitely until cancelled
        await asyncio.Future()
        raise AssertionError("unreachable")

    res2 = asyncio.run(
        orch.run_search(
            {
                "prompt": "Solve fast",
                "strategy": "early_prune_race",
                "n_branches": 2,
                "max_concurrency": 2,
                "first_verified_wins": True,
            },
            workspace_id="ws-race",
            executor=_race_exec,
        )
    )
    assert res2["run"]["status"] == "completed"
    statuses = {b["status"] for b in res2["branches"]}
    assert statuses == {"verified", "pruned"}
    pruned = next(b for b in res2["branches"] if b["status"] == "pruned")
    assert pruned["prune_reason"] == "first_verified_winner"

    # 3. beam_tree_search expands top checkpoint across depth=0 -> depth=1
    async def _beam_exec(ctx: dict[str, Any]) -> BranchExecutionResult:
        d = ctx["depth"]
        idx = ctx["branch_index"]
        if d == 0:
            score = 0.95 if idx == 1 else 0.40
            return BranchExecutionResult(
                output_text=f"root-{idx}",
                verifier_passed=(idx == 1),
                verifier_score=score,
                checkpoint_id=f"cp-{idx}",
                cost_usd=0.03,
            )
        # Depth 1 children MUST descend strictly from root-1 ("cp-1")
        assert ctx["parent_checkpoint_id"] == "cp-1"
        assert ctx["parent_output"] == "root-1"
        return BranchExecutionResult(
            output_text=f"leaf-{idx}",
            verifier_passed=True,
            verifier_score=0.98 if idx == 2 else 0.85,
            cost_usd=0.02,
        )

    res3 = asyncio.run(
        orch.run_search(
            {
                "prompt": "Multi-step refactor",
                "strategy": "beam_tree_search",
                "n_branches": 2,
                "beam_width": 1,
                "max_depth": 2,
            },
            workspace_id="ws-race",
            executor=_beam_exec,
        )
    )
    assert res3["run"]["status"] == "completed"
    depth1 = [b for b in res3["branches"] if b["depth"] == 1]
    assert len(depth1) == 2
    root1 = next(b for b in res3["branches"] if b["depth"] == 0 and b["output_text"] == "root-1")
    assert all(b["parent_branch_id"] == root1["branch_id"] for b in depth1)

    # 4. Budget cap trips remaining unstarted branches cleanly
    async def _costly_exec(ctx: dict[str, Any]) -> BranchExecutionResult:
        return BranchExecutionResult(output_text="expensive", verifier_passed=True, verifier_score=0.9, cost_usd=0.06)

    res4 = asyncio.run(
        orch.run_search(
            {"prompt": "Cost check", "n_branches": 3, "max_concurrency": 1, "max_budget_usd": 0.05},
            workspace_id="ws-race",
            executor=_costly_exec,
        )
    )
    assert res4["run"]["status"] == "budget_exceeded"
    assert any(b["prune_reason"] == "budget_exceeded" for b in res4["branches"])


def test_wave21d_rest_security_sse_promote_sdk_v2_and_postgres_ddl():
    # 1. PostgreSQL v1 DDL compatibility
    assert "DOUBLE PRECISION" in _SQL_V1_POSTGRES
    assert " REAL " not in _SQL_V1_POSTGRES
    assert "speculative_runs" in _SQL_V1_POSTGRES
    assert "speculative_branches" in _SQL_V1_POSTGRES

    app = FastAPI()
    _routes_speculative.register(app)
    auth = _auth_state()
    wrapped = OwnerAuthMiddleware(app, auth)
    hdrs = {
        "Host": "127.0.0.1:18100",
        "Origin": "http://127.0.0.1:18100",
        "Authorization": f"Bearer {auth.token}",
    }

    key_store = get_api_key_store()
    other_tok, _ = key_store.issue_key(
        name="other-spec-ws",
        scopes=["executions:read", "executions:write"],
        workspace_id="ws-other",
    )

    with TestClient(wrapped) as client:
        # Auth-before-JSON: unauthenticated invalid JSON -> 401
        r_unauth = client.post(
            "/api/executions/speculative",
            content=b"{not-json",
            headers={"Host": "127.0.0.1:18100", "Origin": "http://127.0.0.1:18100"},
        )
        assert r_unauth.status_code == 401

        # Reject bool in integer field / invalid strategy
        assert client.post(
            "/api/executions/speculative",
            json={"prompt": "hi", "n_branches": True},
            headers=hdrs,
        ).status_code == 400
        assert client.post(
            "/api/executions/speculative",
            json={"prompt": "hi", "strategy": "unknown_algo"},
            headers=hdrs,
        ).status_code == 400

        # Seed a tainted branch directly to verify promote guard returns 400
        st = get_speculative_search_orchestrator().store()
        t_run = st.create_run(workspace_id="default", prompt="guard")
        t_branch = st.create_branch(search_id=t_run["search_id"], model_id="m")
        st.update_branch(t_branch["branch_id"], status="completed", taint_violations=1)
        r_taint = client.post(
            f"/api/executions/speculative/{t_run['search_id']}/promote/{t_branch['branch_id']}",
            headers=hdrs,
        )
        assert r_taint.status_code == 400

        class _Conn:
            async def http(self, method: str, path: str, body: dict[str, Any] | None = None):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=wrapped),
                    base_url="http://127.0.0.1:18100",
                ) as hx:
                    res = await hx.request(method, path, json=body, headers=hdrs)
                    assert 200 <= res.status_code < 300, f"{method} {path} -> {res.status_code}: {res.text}"
                    return res.json()

        async def _verify_async_sdk() -> tuple[str, str]:
            sdk = AsyncOpenProgram(url="http://127.0.0.1:18100", token=auth.token)
            sdk._connected = lambda: asyncio.sleep(0, result=_Conn())  # type: ignore[method-assign]
            res = await sdk.executions.speculative.run(
                "Implement binary search",
                strategy="best_of_n",
                n_branches=3,
                candidate_models=["m-fast", "m-pro"],
            )
            sid = res["run"]["search_id"]
            assert res["run"]["winning_branch_id"] is not None
            runs = await sdk.executions.speculative.list()
            assert any(r["search_id"] == sid for r in runs)
            got = await sdk.executions.speculative.get(sid)
            assert len(got["branches"]) == 3
            win_b = got["run"]["winning_branch_id"]
            prom = await sdk.executions.speculative.promote(sid, win_b)
            assert prom["branch"]["status"] == "promoted"
            return sid, win_b

        sid, _win_b = asyncio.run(_verify_async_sdk())

        # Cross-workspace isolation (ws-other receives 404 anti-oracle)
        r_cross = client.get(
            f"/api/executions/speculative/{sid}",
            headers={"Host": "127.0.0.1:18100", "Origin": "http://127.0.0.1:18100", "Authorization": f"Bearer {other_tok}"},
        )
        assert r_cross.status_code == 404

        # SSE events stream emits branch events + search.completed
        r_sse = client.get(f"/api/executions/speculative/{sid}/events", headers=hdrs)
        assert r_sse.status_code == 200
        assert "search.completed" in r_sse.text

        # Synchronous OpenProgram parity + cancel route
        sync_sdk = OpenProgram(url="http://127.0.0.1:18100", token=auth.token)
        sync_sdk._client._connected = lambda: asyncio.sleep(0, result=_Conn())  # type: ignore[method-assign]
        try:
            assert any(r["search_id"] == sid for r in sync_sdk.executions.speculative.list())
            can = sync_sdk.executions.speculative.cancel(sid)
            assert can["run"]["status"] == "cancelled"
        finally:
            sync_sdk.close()
