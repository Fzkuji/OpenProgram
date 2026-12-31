"""The repair of a pull request whose checks fail."""
from __future__ import annotations

from pathlib import Path

import pytest

from openprogram.operations.pr_watchdog import (
    CICheckResult,
    PRWatchdogService,
)


def test_pr_watchdog_self_healing_and_escalation(tmp_path: Path):
    now_box = [20_000.0]
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    (repo_dir / "mod.py").write_text("x = 1\n", encoding="utf-8")

    svc = PRWatchdogService(db_path=tmp_path / "prw.sqlite", clock=lambda: now_box[0])
    try:
        # 1) Failing check fixed cleanly within 1 self-healing iteration
        run1 = svc.create_run(
            repo_path=str(repo_dir),
            branch="feat/demo",
            base_branch="main",
            pr_number=42,
            workspace_id="ws-a",
            max_repair_attempts=3,
            max_cost_usd=2.0,
        )
        fixed_flag = {"fixed": False}

        def _ci_fetch(_run):
            if fixed_flag["fixed"]:
                return [CICheckResult(name="pytest", status="completed", conclusion="success")]
            return [
                CICheckResult(
                    name="pytest",
                    status="completed",
                    conclusion="failure",
                    summary="1 failed",
                    log_excerpt="AssertionError",
                )
            ]

        def _repair(_run, report):
            assert len(report.failed_checks) == 1
            fixed_flag["fixed"] = True
            return {"cost_usd": 0.25, "summary": "Fixed failing assertion"}

        healed = svc.evaluate_and_heal(
            run1["run_id"],
            ci_fetcher=_ci_fetch,
            verifier_fn=lambda _r: {"passed": True, "checks": 1, "failures": []},
            repair_callback=_repair,
            workspace_id="ws-a",
        )
        assert healed["status"] == "passed"
        assert healed["ready_to_merge"] is True
        assert healed["repair_attempts"] == 1
        assert healed["cost_usd"] == pytest.approx(0.25)

        # 2) Persistent failure hits max_repair_attempts -> escalates cleanly
        run2 = svc.create_run(
            repo_path=str(repo_dir),
            branch="feat/broken",
            workspace_id="ws-a",
            max_repair_attempts=2,
            max_cost_usd=5.0,
        )
        escalated = svc.evaluate_and_heal(
            run2["run_id"],
            verifier_fn=lambda _r: {
                "passed": False,
                "checks": 1,
                "failures": [{"checker": "ruff", "issues": ["unused import"]}],
            },
            repair_callback=lambda _r, _rep: {"cost_usd": 0.1, "summary": "Retried"},
            workspace_id="ws-a",
        )
        assert escalated["status"] == "escalated"
        assert escalated["ready_to_merge"] is False
        assert escalated["repair_attempts"] == 2
        assert escalated["last_report"]["pr_issues"][0]["checker"] == "ruff"
    finally:
        svc.close()
