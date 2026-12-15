"""Wave 9E tests: RepoCodeIndex, bash streaming, Docker warm pool, eval versioning/diff/matrix, SDK & CLI."""
from __future__ import annotations

import asyncio
import json

from fastapi import FastAPI, Request
import httpx

import openprogram.runtime.execution as exec_pkg
from openprogram.host.backend.docker import (
    DockerWarmPool,
    get_docker_warm_pool,
    reset_docker_warm_pool,
)
from openprogram.interfaces.cli.commands.conversations.execution import (
    _cmd_evals_diff,
    _cmd_evals_matrix,
)
from openprogram.interfaces.cli.parser import build_parser
from openprogram.interfaces.sdk.client import AsyncOpenProgram
from openprogram.interfaces.server.routes.execution import evals as eval_routes
from openprogram.operations.worker.idle_reaper import IdleResourceReaper
from openprogram.programs.tools.code.semble.shared import get_repo_code_index
from openprogram.programs.tools.files.bash import session as bash_session
from openprogram.runtime.evals import (
    EvalAssertion,
    EvalCase,
    EvalCaseResult,
    EvalRunReport,
    EvalRunner,
    diff_eval_runs,
    get_eval_store,
    reset_eval_store,
)
from openprogram.runtime.execution.attempts import AttemptStore
from openprogram.runtime.execution.model import CapabilitySet
from openprogram.runtime.execution.recovery.effects import (
    EffectClassification,
    EffectStatus,
    EffectStore,
)
from openprogram.runtime.execution.store import ExecutionStore
from openprogram.runtime.permissions.authority import owner_authority


def test_repo_code_index_incremental_and_call_graph(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    repo = tmp_path / "repo"
    repo.mkdir()
    py_file = repo / "app.py"
    py_file.write_text(
        "import os\n\n"
        "def helper(x):\n"
        "    return str(x)\n\n"
        "class Worker:\n"
        "    def run(self, task):\n"
        "        return helper(task)\n",
        encoding="utf-8",
    )
    ts_file = repo / "web.ts"
    ts_file.write_text("export async function renderView() { return 1; }\n", encoding="utf-8")

    idx = get_repo_code_index(repo, refresh=False)
    try:
        first = idx.refresh()
        assert first == {"reindexed": 2, "skipped": 0, "removed": 0}

        second = idx.refresh()
        assert second == {"reindexed": 0, "skipped": 2, "removed": 0}

        py_syms = idx.search_symbols("helper")
        assert len(py_syms) == 1
        assert py_syms[0]["kind"] == "function"
        assert py_syms[0]["signature"] == "(x)"

        ts_syms = idx.search_symbols("renderView")
        assert len(ts_syms) == 1
        assert ts_syms[0]["relpath"] == "web.ts"

        refs = idx.find_references("helper")
        assert any(r["caller"] == "Worker.run" and r["callee"] == "helper" for r in refs)

        cg = idx.call_graph("Worker.run", depth=2)
        assert any(e["callee"] == "helper" for e in cg["edges"])

        # Modify one file -> incremental reindex only touches modified file
        py_file.write_text(py_file.read_text(encoding="utf-8") + "\ndef extra():\n    return helper(2)\n", encoding="utf-8")
        third = idx.refresh()
        assert third == {"reindexed": 1, "skipped": 1, "removed": 0}
        assert len(idx.search_symbols("extra")) == 1

        # Remove file -> pruned from index
        ts_file.unlink()
        fourth = idx.refresh()
        assert fourth["removed"] == 1
        assert idx.search_symbols("renderView") == []
    finally:
        idx.close()


def test_bash_session_collect_streams_coalesced_updates(monkeypatch):
    chunks = [(b"line-1\n", 0), (b"line-2\n", 0), (b"", 0)]
    states = [
        {"id": "proc_1", "status": "running", "supervisor_pid": 0},
        {"id": "proc_1", "status": "running", "supervisor_pid": 0},
        {"id": "proc_1", "status": "exited", "exit_code": 0, "supervisor_pid": 0},
    ]
    call_idx = {"i": 0}

    class FakeStore:
        def get(self, pid):
            i = min(call_idx["i"], len(states) - 1)
            return dict(states[i])

        def take(self, pid):
            i = call_idx["i"]
            call_idx["i"] += 1
            if i < len(chunks):
                return chunks[i]
            return b"", 0

        def update(self, pid, **fields):
            rec = self.get(pid)
            rec.update(fields)
            return rec

    class FakeWatch:
        def __init__(self, record):
            self.ended = False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def wake(self):
            return None

        def wait(self, timeout):
            return None

    monkeypatch.setattr(bash_session.channel, "Watch", FakeWatch)
    monkeypatch.setattr("openprogram.host.cancellation.on_cancel", lambda cb: (lambda: None))

    emitted: list[str] = []
    clock = iter([0.0, 1.0, 1.0, 2.0, 2.0, 3.0, 3.0, 4.0, 5.0])
    monkeypatch.setattr(bash_session.time, "monotonic", lambda: next(clock, 10.0))

    reply = bash_session.collect(
        FakeStore(),
        "proc_1",
        5000,
        0.0,
        on_update=emitted.append,
        stream_interval_s=0.1,
    )
    assert reply.running is False
    assert "line-1" in reply.output and "line-2" in reply.output
    assert "".join(emitted) == "line-1\nline-2\n"


def test_docker_warm_pool_reuse_capacity_and_idle_reaper(monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DOCKER_WARM_POOL_SIZE", "2")
    reset_docker_warm_pool()
    now = [100.0]
    destroyed: list[list[str]] = []
    pool = DockerWarmPool(max_warm=2, ttl_s=60.0, clock=lambda: now[0])
    try:
        created = []

        def make_cid(tag: str):
            def _c():
                created.append(tag)
                return tag

            return _c

        assert pool.acquire("py:3.12", creator=make_cid("c1")) == "c1"
        assert pool.release("py:3.12", "c1", destroyer=destroyed.append) is True
        assert pool.warm_count == 1
        # Warm hit avoids creator
        assert pool.acquire("py:3.12", creator=make_cid("unused")) == "c1"
        assert created == ["c1"]

        # Exceed max_warm=2 -> evicts oldest
        assert pool.release("py:3.12", "c1", destroyer=destroyed.append) is True
        assert pool.release("py:3.12", "c2", destroyer=destroyed.append) is True
        assert pool.release("py:3.12", "c3", destroyer=destroyed.append) is True
        assert destroyed == [["c1"]]
        assert pool.warm_count == 2

        # TTL expiration via drain_idle + IdleResourceReaper wiring
        now[0] = 200.0
        assert sorted(pool.drain_idle(destroyer=destroyed.append)) == ["c2", "c3"]
        assert pool.warm_count == 0
    finally:
        reset_docker_warm_pool()

    # Check IdleResourceReaper calls warm pool drain_idle cleanly
    global_pool = get_docker_warm_pool()
    assert global_pool.max_warm == 2
    reaper = IdleResourceReaper()
    monkeypatch.setattr("openprogram.host.backend.docker.reap_idle_containers", lambda **kw: [])
    monkeypatch.setattr(global_pool, "drain_idle", lambda **kw: ["warm-1"])
    stats = reaper.run_once()
    assert stats.containers_reaped == 1
    reset_docker_warm_pool()


def test_eval_suite_versioning_diff_ab_matrix_and_routes(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    reset_eval_store()

    # Diff helper tests
    r_base = EvalRunReport(
        run_id="run_base",
        suite_id="suite_x",
        total_cases=2,
        passed_cases=1,
        pass_rate=0.5,
        mean_score=0.6,
        cases=(
            EvalCaseResult(case_id="c1", execution_id="ex1", passed=True, score=1.0),
            EvalCaseResult(case_id="c2", execution_id="ex2", passed=False, score=0.2),
        ),
        created_at=10.0,
    )
    r_cand = EvalRunReport(
        run_id="run_cand",
        suite_id="suite_x",
        total_cases=2,
        passed_cases=1,
        pass_rate=0.5,
        mean_score=0.55,
        cases=(
            EvalCaseResult(case_id="c1", execution_id="ex1", passed=False, score=0.1),
            EvalCaseResult(case_id="c2", execution_id="ex2", passed=True, score=1.0),
        ),
        created_at=20.0,
    )
    diff = diff_eval_runs(r_base, r_cand)
    assert diff.regressions[0].case_id == "c1"
    assert diff.improvements[0].case_id == "c2"
    assert diff.mean_score_delta == -0.05

    # Versioned suite + A/B matrix execution against real ExecutionStore
    exec_store = ExecutionStore(tmp_path / "exec.sqlite")
    try:
        rev = exec_store.create_revision(manifest={"entrypoint": "agent"})
        exec_rec = exec_store.create_execution(
            execution_id="ex_1",
            run_id="run_1",
            session_id="sess_1",
            revision_id=rev.revision_id,
            capabilities=CapabilitySet(),
        )
        attempts = AttemptStore(exec_store)
        leased, reserved = attempts.lease(
            exec_rec.execution_id, expected_version=exec_rec.status_version, owner_id="w1", attempt_id="att_1",
        )
        attempts.activate(
            leased.attempt_id, generation=leased.generation, expected_execution_version=reserved.status_version,
        )
        effects = EffectStore(exec_store)
        eff = effects.register(
            effect_id="eff_1",
            execution_id=exec_rec.execution_id,
            attempt_id=leased.attempt_id,
            action_id="tool:read_file",
            classification=EffectClassification.IDEMPOTENT,
            idempotency_key="ik_1",
            metadata={"tokens_in": 10, "tokens_out": 5, "cost_usd": 0.01},
        )
        effects.mark_dispatched(eff.effect_id, expected_status=EffectStatus.PLANNED)
        effects.resolve(
            eff.effect_id,
            expected_status=EffectStatus.DISPATCHED,
            outcome=EffectStatus.COMMITTED,
            receipt={"answer": "baseline_ok"},
        )

        store = get_eval_store()
        suite = store.create_suite(
            "regression-suite",
            [
                EvalCase(
                    case_id="c1",
                    execution_id="ex_1",
                    assertions=(EvalAssertion(kind="contains", value="winner_ok"),),
                )
            ],
            suite_id="suite_v",
        )
        assert suite.version == 1

        updated = store.update_suite(
            "suite_v",
            [
                EvalCase(
                    case_id="c1",
                    execution_id="ex_1",
                    assertions=(EvalAssertion(kind="contains", value="winner_ok"),),
                    description="v2 case",
                )
            ],
            description="v2",
        )
        assert updated.version == 2
        assert updated.parent_version == 1
        assert store.get_suite_version("suite_v", 1).description == ""

        matrix = asyncio.run(
            EvalRunner(store=store).run_ab_matrix(
                "suite_v",
                [
                    {
                        "name": "cand_a",
                        "fork_at_step": 0,
                        "override_tool_results": {"tool:read_file": {"answer": "loser"}},
                    },
                    {
                        "name": "cand_b",
                        "fork_at_step": 0,
                        "override_tool_results": {"tool:read_file": {"answer": "winner_ok"}},
                    },
                ],
                execution_store=exec_store,
                version=2,
            )
        )
        assert matrix["suite_version"] == 2
        assert matrix["ranking"][0]["variant"] == "cand_b"
        assert matrix["ranking"][0]["pass_rate"] == 1.0
        assert matrix["ranking"][1]["variant"] == "cand_a"
        assert matrix["ranking"][1]["pass_rate"] == 0.0

        # HTTP routes via ASGITransport with canonical owner authority
        app = FastAPI()
        auth = owner_authority("owner/install/0123456789abcdef")

        @app.middleware("http")
        async def _inject_owner(request: Request, call_next):
            state = request.scope.get("state")
            if not isinstance(state, dict):
                state = {}
                request.scope["state"] = state
            state["authority"] = auth
            return await call_next(request)

        eval_routes.register(app)
        monkeypatch.setattr(exec_pkg, "default_store", lambda: exec_store)

        async def _call_routes():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                b_id = matrix["ranking"][1]["run_id"]
                c_id = matrix["ranking"][0]["run_id"]
                r_diff = await client.get(f"/api/evals/runs/{b_id}/diff/{c_id}")
                assert r_diff.status_code == 200
                assert r_diff.json()["diff"]["pass_rate_delta"] == 1.0

                r_ver = await client.post(
                    "/api/evals/suites/suite_v/versions",
                    json={"description": "v3 via api"},
                )
                assert r_ver.status_code == 200
                assert r_ver.json()["suite"]["version"] == 3

                r_mat = await client.post(
                    "/api/evals/suites/suite_v/matrix",
                    json={
                        "variants": [
                            {
                                "name": "m1",
                                "fork_at_step": 0,
                                "override_tool_results": {"tool:read_file": {"answer": "winner_ok"}},
                            }
                        ]
                    },
                )
                assert r_mat.status_code == 200
                assert r_mat.json()["ranking"][0]["pass_rate"] == 1.0

        asyncio.run(_call_routes())
    finally:
        reset_eval_store()


def test_wave9_sdk_and_cli_parity(monkeypatch, capsys):
    calls: list[tuple[str, str, dict | None]] = []

    class FakeConn:
        async def http(self, method: str, path: str, body=None, **kwargs):
            calls.append((method, path, body))
            return {"ok": True, "keys": [], "events": [], "webhooks": []}

        async def close(self):
            return None

    sdk = AsyncOpenProgram(url="http://127.0.0.1:0", token="tok")
    fake_conn = FakeConn()

    async def _fake_connected():
        return fake_conn

    monkeypatch.setattr(sdk, "_connected", _fake_connected)

    async def _run_sdk():
        await sdk.api_keys.create("ci-key", role="developer", workspace_id="ws_1")
        await sdk.api_keys.list(workspace_id="ws_1")
        await sdk.api_keys.revoke("key_1")
        await sdk.audit.verify_chain()
        await sdk.usage.list_workspaces(since=10.0)
        await sdk.usage.export(fmt="csv")
        await sdk.webhooks.create("https://example.com/hook", event_types=["turn.completed"])
        await sdk.triggers.create("gh-trigger", workflow_name="wf1", source="github", event_type="push")
        await sdk.system.reload_config()
        await sdk.evals.runs.diff("run_1", "run_2")
        await sdk.evals.suites.run_matrix("suite_1", [{"name": "v1"}], version=2)

    asyncio.run(_run_sdk())
    paths = [(m, p) for m, p, _ in calls]
    assert ("POST", "/api/auth/keys") in paths
    assert ("GET", "/api/auth/keys?workspace_id=ws_1") in paths
    assert ("DELETE", "/api/auth/keys/key_1") in paths
    assert ("GET", "/api/audit/verify") in paths
    assert ("GET", "/api/usage/workspaces?since=10.0") in paths
    assert ("GET", "/api/usage/export?format=csv") in paths
    assert ("POST", "/api/webhooks") in paths
    assert ("POST", "/api/triggers") in paths
    assert ("POST", "/api/system/reload") in paths
    assert ("GET", "/api/evals/runs/run_1/diff/run_2") in paths
    assert ("POST", "/api/evals/suites/suite_1/matrix") in paths

    parser = build_parser()
    ns_diff = parser.parse_args(["evals", "diff", "run_a", "run_b"])
    assert ns_diff.command == "evals" and ns_diff.evals_verb == "diff"

    ns_mat = parser.parse_args([
        "evals", "matrix", "suite_1", "--variants", json.dumps([{"name": "a"}]), "--version", "2"
    ])
    assert ns_mat.command == "evals" and ns_mat.evals_verb == "matrix" and ns_mat.version == 2

    req_calls: list[tuple[str, str, dict | None]] = []

    def fake_worker(method: str, path: str, body=None):
        req_calls.append((method, path, body))
        return 200, {"ok": True}

    monkeypatch.setattr("openprogram.interfaces.cli.commands.conversations.execution._worker_request", fake_worker)
    assert _cmd_evals_diff("run_a", "run_b") == 0
    assert _cmd_evals_matrix("suite_1", variants_json='[{"name":"a"}]', version=2) == 0
    assert req_calls == [
        ("GET", "/api/evals/runs/run_a/diff/run_b", None),
        ("POST", "/api/evals/suites/suite_1/matrix", {"variants": [{"name": "a"}], "version": 2}),
    ]
    _ = capsys.readouterr()
