"""Unit tests for Wave 8D: pre-finish verification gate verifiers and built-in eval harness."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from fastapi import FastAPI

from openprogram.interfaces.server.routes.execution import evals as eval_routes
from openprogram.runtime.conversation.turn_runtime import install_pre_finish_verification_gate
from openprogram.runtime.evals import reset_eval_store
from openprogram.runtime.events.bus import Event, EventBus
from openprogram.runtime.execution.attempts import AttemptStore
from openprogram.runtime.execution.model import CapabilitySet
from openprogram.runtime.execution.recovery.effects import (
    EffectClassification,
    EffectStatus,
    EffectStore,
)
from openprogram.runtime.execution.store import ExecutionStore
from openprogram.runtime.permissions.authority import owner_authority
from openprogram.runtime.verification.gates import (
    SessionDirtyFiles,
    compose_verifiers,
    get_dirty_files,
    lsp_diagnostics_verifier,
    ruff_check_verifier,
    targeted_pytest_verifier,
)


def test_real_verifiers_and_install_pre_finish_verification_gate(tmp_path):
    bad_py = tmp_path / "broken.py"
    bad_py.write_text("import os\n", encoding="utf-8")

    def _fake_ruff(cmd, **kwargs):
        return SimpleNamespace(
            returncode=1,
            stdout=json.dumps([
                {"filename": str(bad_py), "location": {"row": 1}, "code": "F401", "message": "unused import"}
            ]),
            stderr="",
        )

    def _fake_pytest(cmd, **kwargs):
        return SimpleNamespace(returncode=1, stdout="1 failed in 0.1s", stderr="")

    r_ruff = ruff_check_verifier([str(bad_py)], runner=_fake_ruff)
    assert not r_ruff.passed and r_ruff.issues[0].checker == "ruff"

    test_py = tmp_path / "test_sample.py"
    test_py.write_text("def test_x(): pass\n", encoding="utf-8")
    r_pt = targeted_pytest_verifier([str(bad_py)], test_paths=[str(test_py)], runner=_fake_pytest)
    assert not r_pt.passed and r_pt.issues[0].checker == "pytest"

    r_lsp = lsp_diagnostics_verifier(
        [str(bad_py)],
        diagnostics_fn=lambda _p: [{"severity": 1, "line": 1, "message": "undefined var"}],
    )
    assert not r_lsp.passed and r_lsp.issues[0].checker == "lsp"

    dirty: SessionDirtyFiles = get_dirty_files()
    dirty.clear("sess-gate")
    dirty.mark_edited("sess-gate", [str(bad_py)])

    bus = EventBus()
    assert install_pre_finish_verification_gate(bus=bus, enabled=False) is None
    unsub = install_pre_finish_verification_gate(
        bus=bus,
        enabled=True,
        verifier_fn=compose_verifiers(
            lambda p: ruff_check_verifier(p, runner=_fake_ruff),
            lambda p: lsp_diagnostics_verifier(p, diagnostics_fn=lambda _x: [{"severity": 1, "message": "type error"}]),
        ),
    )
    assert unsub is not None
    try:
        verdict = bus.emit_gate(
            Event(id="ev-stop-1", ts=0.0, type="turn.stop", origin="test", payload={"session_id": "sess-gate"})
        )
        assert not verdict.allowed
        assert "F401" in (verdict.reasons[0] if verdict.reasons else "")
        assert "type error" in (verdict.reasons[0] if verdict.reasons else "")
    finally:
        unsub()
        dirty.clear("sess-gate")


def test_eval_harness_over_trajectory_and_counterfactual_routes(tmp_path, monkeypatch):
    import openprogram.runtime.execution as exec_pkg

    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    reset_eval_store()

    store = ExecutionStore(tmp_path / "execution.sqlite")
    rev = store.create_revision(manifest={"entrypoint": "agent"})
    exec_rec = store.create_execution(
        execution_id="exec-eval-1",
        run_id="run-eval-1",
        session_id="sess-eval",
        revision_id=rev.revision_id,
        capabilities=CapabilitySet(),
    )
    attempts = AttemptStore(store)
    leased, reserved = attempts.lease(
        exec_rec.execution_id, expected_version=exec_rec.status_version, owner_id="w1", attempt_id="att-eval-1",
    )
    attempts.activate(leased.attempt_id, generation=leased.generation, expected_execution_version=reserved.status_version)
    effects = EffectStore(store)
    eff = effects.register(
        effect_id="eff-eval-1",
        execution_id=exec_rec.execution_id,
        attempt_id=leased.attempt_id,
        action_id="tool:read_file",
        classification=EffectClassification.IDEMPOTENT,
        idempotency_key="ik-eval-1",
        metadata={"tokens_in": 10, "tokens_out": 5, "cost_usd": 0.01},
    )
    effects.mark_dispatched(eff.effect_id, expected_status=EffectStatus.PLANNED)
    effects.resolve(eff.effect_id, expected_status=EffectStatus.DISPATCHED, outcome=EffectStatus.COMMITTED, receipt={"answer": "baseline_ok"})

    monkeypatch.setattr(exec_pkg, "default_store", lambda: store)
    app = FastAPI()
    eval_routes.register(app)
    auth = owner_authority("owner/install/0123456789abcdef")

    async def _call(method: str, path: str, body: dict | None = None):
        raw = json.dumps(body).encode("utf-8") if body is not None else b""
        sent: list[dict] = []
        calls = 0

        async def _recv():
            nonlocal calls
            calls += 1
            if calls == 1:
                return {"type": "http.request", "body": raw, "more_body": False}
            await asyncio.get_running_loop().create_future()
            return {"type": "http.disconnect"}

        async def _send(msg):
            sent.append(msg)

        await app(
            {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": method,
                "scheme": "http",
                "path": path,
                "raw_path": path.encode("ascii"),
                "query_string": b"",
                "headers": [(b"content-type", b"application/json")] if body is not None else [],
                "state": {"authority": auth},
                "client": ("127.0.0.1", 18100),
                "server": ("127.0.0.1", 18100),
            },
            _recv,
            _send,
        )
        return sent[0]["status"], json.loads(b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body").decode("utf-8"))

    async def _scenario():
        st_c, created = await _call(
            "POST",
            "/api/evals/suites",
            {
                "name": "regression-suite",
                "cases": [
                    {
                        "case_id": "base-case",
                        "execution_id": exec_rec.execution_id,
                        "assertions": [
                            {"kind": "contains", "value": "baseline_ok"},
                            {"kind": "no_tool_errors"},
                            {"kind": "tool_used", "value": "tool:read_file"},
                            {"kind": "cost_under_usd", "value": 0.05},
                        ],
                    },
                    {
                        "case_id": "cf-case",
                        "execution_id": exec_rec.execution_id,
                        "counterfactual": {
                            "fork_at_step": 0,
                            "override_tool_results": {"tool:read_file": {"answer": "cf_patched"}},
                        },
                        "assertions": [
                            {"kind": "contains", "value": "cf_patched"},
                        ],
                    },
                ],
            },
        )
        assert st_c == 201
        suite_id = created["suite"]["suite_id"]

        st_l, listed = await _call("GET", "/api/evals/suites")
        assert st_l == 200 and len(listed["suites"]) == 1

        st_r, ran = await _call("POST", "/api/evals/run", {"suite_id": suite_id})
        assert st_r == 200
        report = ran["report"]
        assert report["total_cases"] == 2
        assert report["passed_cases"] == 2, report
        assert report["pass_rate"] == 1.0
        assert report["mean_score"] == 1.0
        assert report["cases"][1]["counterfactual_diff"]["diverged_at_step"] is not None

        st_g, fetched = await _call("GET", f"/api/evals/runs/{report['run_id']}")
        assert st_g == 200 and fetched["report"]["run_id"] == report["run_id"]

    asyncio.run(_scenario())
    reset_eval_store()
