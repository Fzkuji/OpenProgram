"""Evaluations: suites, runs, guardrails, test impact, simulations and prompt optimization."""
from __future__ import annotations

from typing import Any

from openprogram.interfaces.sdk.resources._base import Resource, _quote


class AsyncEvalSuites(Resource):
    """Evaluation suites and their versions."""

    async def create(
        self,
        name: str,
        cases: list[dict[str, Any]],
        *,
        description: str = "",
        suite_id: str | None = None,
    ) -> dict:
        """Create an evaluation suite over execution trajectories."""
        connection = await self._connected()
        body: dict[str, Any] = {"name": name, "cases": list(cases), "description": description}
        if suite_id is not None:
            body["suite_id"] = suite_id
        res = await connection.http("POST", "/api/evals/suites", body=body)
        return res if isinstance(res, dict) else {}

    async def list(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """List registered evaluation suites."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/evals/suites?limit={max(1, int(limit))}")
        return list(res.get("suites") or ()) if isinstance(res, dict) else []

    async def update(
        self,
        suite_id: str,
        *,
        cases: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
        name: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        """Publish a new immutable version for evaluation suite ``suite_id``."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(suite_id, safe="")
        body: dict[str, Any] = {}
        if cases is not None:
            body["cases"] = list(cases)
        if name is not None:
            body["name"] = name
        if description is not None:
            body["description"] = description
        res = await connection.http("POST", f"/api/evals/suites/{encoded}/versions", body=body)
        return res if isinstance(res, dict) else {}

    async def run_matrix(
        self,
        suite_id: str,
        variants: list[dict[str, Any]],
        *,
        version: int | None = None,
    ) -> dict[str, Any]:
        """Benchmark multiple counterfactual variants against an evaluation suite."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(suite_id, safe="")
        body: dict[str, Any] = {"variants": list(variants)}
        if version is not None:
            body["version"] = int(version)
        res = await connection.http("POST", f"/api/evals/suites/{encoded}/matrix", body=body)
        return res if isinstance(res, dict) else {}


class AsyncEvalRuns(Resource):
    """Finished evaluation runs."""

    async def get(self, run_id: str) -> dict:
        """Fetch an evaluation run report by ID."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(run_id, safe="")
        res = await connection.http("GET", f"/api/evals/runs/{encoded}")
        return res if isinstance(res, dict) else {}

    async def diff(self, baseline_id: str, candidate_id: str) -> dict[str, Any]:
        """Compare two evaluation run reports and return regressions/improvements."""
        import urllib.parse

        connection = await self._connected()
        b = urllib.parse.quote(baseline_id, safe="")
        c = urllib.parse.quote(candidate_id, safe="")
        res = await connection.http("GET", f"/api/evals/runs/{b}/diff/{c}")
        return res if isinstance(res, dict) else {}


class AsyncGuardrails(Resource):
    """Guardrail checks over text."""

    async def evaluate(
        self,
        text: str,
        *,
        mode: str = "enforce",
        rules: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
        trace_id: str | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Evaluate text against the online guardrail & rubric judge pipeline."""
        body: dict[str, Any] = {"text": text, "mode": mode}
        if rules is not None:
            body["rules"] = rules
        if context is not None:
            body["context"] = context
        if trace_id is not None:
            body["trace_id"] = trace_id
        if workspace_id is not None:
            body["workspace_id"] = workspace_id
        connection = await self._connected()
        res = await connection.http("POST", "/api/evals/guardrails/evaluate", body=body)
        return res if isinstance(res, dict) else {}

    async def get_summary(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        """Return rolling online guardrail evaluation summary metrics."""
        suffix = f"?workspace_id={_quote(workspace_id)}" if workspace_id else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/evals/guardrails/summary{suffix}")
        return res if isinstance(res, dict) else {}


class AsyncTestImpact(Resource):
    """Which tests a change affects, and flaky tests kept out of gates."""

    async def analyze_impact(
        self,
        changed_files: list[str],
        *,
        repo_root: str | None = None,
        depth: int = 3,
        workspace_id: str | None = None,
        exclude_quarantined: bool = True,
    ) -> dict[str, Any]:
        """The tests that ``changed_files`` can affect, found through the import graph up to ``depth``."""
        body: dict[str, Any] = {
            "changed_files": list(changed_files),
            "depth": int(depth),
            "exclude_quarantined": bool(exclude_quarantined),
        }
        if repo_root is not None:
            body["repo_root"] = repo_root
        if workspace_id is not None:
            body["workspace_id"] = workspace_id
        connection = await self._connected()
        res = await connection.http("POST", "/api/evals/tests/impact", body=body)
        return res if isinstance(res, dict) else {}

    async def list_quarantined(
        self,
        *,
        workspace_id: str | None = None,
        quarantined_only: bool = False,
    ) -> dict[str, Any]:
        """Recorded test outcomes; ``quarantined_only`` keeps the tests kept out of gates."""
        params = [f"quarantined_only={'true' if quarantined_only else 'false'}"]
        if workspace_id is not None:
            params.append(f"workspace_id={_quote(workspace_id)}")
        connection = await self._connected()
        res = await connection.http("GET", f"/api/evals/tests/quarantine?{'&'.join(params)}")
        return res if isinstance(res, dict) else {}

    async def quarantine(
        self,
        test_id: str,
        *,
        passed: bool | None = None,
        quarantined: bool | None = None,
        reason: str | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Record an outcome of test ``test_id``, or put it in or out of quarantine."""
        body: dict[str, Any] = {"test_id": test_id}
        if passed is not None:
            body["passed"] = bool(passed)
        if quarantined is not None:
            body["quarantined"] = bool(quarantined)
        if reason is not None:
            body["reason"] = reason
        if workspace_id is not None:
            body["workspace_id"] = workspace_id
        connection = await self._connected()
        res = await connection.http("POST", "/api/evals/tests/quarantine", body=body)
        return res if isinstance(res, dict) else {}


class AsyncEvalSimulations(Resource):
    """Simulated users run against an Agent."""

    async def run(
        self,
        scenario: dict[str, Any],
        *,
        agent_replies: list[str] | None = None,
        agent_template: str = "",
        agent_tools: list[str] | None = None,
        n_trials: int = 1,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        """Run a multi-turn user simulation scenario and persist its metrics."""
        body: dict[str, Any] = {
            "workspace_id": workspace_id,
            "scenario": dict(scenario),
            "n_trials": int(n_trials),
            "agent_template": agent_template,
        }
        if agent_replies is not None:
            body["agent_replies"] = list(agent_replies)
        if agent_tools is not None:
            body["agent_tools"] = list(agent_tools)
        connection = await self._connected()
        res = await connection.http("POST", "/api/evals/simulate", body=body)
        return res if isinstance(res, dict) else {}

    async def list(
        self,
        *,
        workspace_id: str = "default",
        scenario_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List persisted multi-turn simulation runs."""
        import urllib.parse

        params: dict[str, str] = {"workspace_id": workspace_id, "limit": str(int(limit))}
        if scenario_id:
            params["scenario_id"] = scenario_id
        connection = await self._connected()
        res = await connection.http("GET", f"/api/evals/simulations?{urllib.parse.urlencode(params)}")
        return list(res["simulations"]) if isinstance(res, dict) and isinstance(res.get("simulations"), list) else []


class AsyncPromptOptimizations(Resource):
    """Closed-loop prompt optimizations."""

    async def run(
        self,
        prompt_name: str,
        baseline_template: str,
        scenarios: list[dict[str, Any]],
        *,
        baseline_version: int = 1,
        n_trials: int = 2,
        rounds: int = 2,
        min_improvement: float = 0.05,
        auto_start_canary: bool = True,
        canary_percent: int = 10,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        """Run closed-loop prompt optimization and auto-start canary if gate passes."""
        connection = await self._connected()
        res = await connection.http(
            "POST",
            "/api/evals/optimize",
            body={
                "workspace_id": workspace_id,
                "prompt_name": prompt_name,
                "baseline_template": baseline_template,
                "scenarios": list(scenarios),
                "baseline_version": int(baseline_version),
                "n_trials": int(n_trials),
                "rounds": int(rounds),
                "min_improvement": float(min_improvement),
                "auto_start_canary": bool(auto_start_canary),
                "canary_percent": int(canary_percent),
            },
        )
        return res if isinstance(res, dict) else {}

    async def list(
        self,
        *,
        workspace_id: str = "default",
        prompt_name: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List closed-loop prompt optimization runs."""
        import urllib.parse

        params: dict[str, str] = {"workspace_id": workspace_id, "limit": str(int(limit))}
        if prompt_name:
            params["prompt_name"] = prompt_name
        connection = await self._connected()
        res = await connection.http("GET", f"/api/evals/optimizations?{urllib.parse.urlencode(params)}")
        return list(res["optimizations"]) if isinstance(res, dict) and isinstance(res.get("optimizations"), list) else []


class AsyncEvals(Resource):
    """Evaluations over execution trajectories."""

    def __init__(self, client: Any) -> None:
        super().__init__(client)
        self.suites = AsyncEvalSuites(client)
        self.runs = AsyncEvalRuns(client)
        self.guardrails = AsyncGuardrails(client)
        self.tests = AsyncTestImpact(client)
        self.simulations = AsyncEvalSimulations(client)
        self.optimizations = AsyncPromptOptimizations(client)

    async def run(self, suite_id: str, *, version: int | None = None) -> dict:
        """Run evaluation suite ``suite_id`` and return the report envelope."""
        connection = await self._connected()
        body: dict[str, Any] = {"suite_id": suite_id}
        if version is not None:
            body["version"] = int(version)
        res = await connection.http("POST", "/api/evals/run", body=body)
        return res if isinstance(res, dict) else {}

    async def gate(
        self,
        baseline_passed: list[bool],
        candidate_passed: list[bool],
        *,
        baseline_scores: list[float] | None = None,
        candidate_scores: list[float] | None = None,
        k: int = 3,
        min_pass_rate: float | None = None,
        min_pass_power_k: float | None = None,
        require_improvement: bool = False,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        """Run pass@k, pass^k, Bootstrap CI, and McNemar significance gate."""
        body: dict[str, Any] = {
            "workspace_id": workspace_id,
            "baseline_passed": [bool(x) for x in baseline_passed],
            "candidate_passed": [bool(x) for x in candidate_passed],
            "k": int(k),
            "require_improvement": bool(require_improvement),
        }
        if baseline_scores is not None:
            body["baseline_scores"] = [float(x) for x in baseline_scores]
        if candidate_scores is not None:
            body["candidate_scores"] = [float(x) for x in candidate_scores]
        if min_pass_rate is not None:
            body["min_pass_rate"] = float(min_pass_rate)
        if min_pass_power_k is not None:
            body["min_pass_power_k"] = float(min_pass_power_k)
        connection = await self._connected()
        res = await connection.http("POST", "/api/evals/statistics/gate", body=body)
        return res if isinstance(res, dict) else {}

    async def compare(
        self,
        *,
        prompt: str = "",
        output_a: str = "",
        output_b: str = "",
        candidate_a: str = "A",
        candidate_b: str = "B",
        reference: str = "",
        matches: list[dict[str, Any]] | None = None,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        """Run position-swapped pairwise comparison or Elo tournament ranking."""
        body: dict[str, Any] = {
            "workspace_id": workspace_id,
            "prompt": prompt,
            "output_a": output_a,
            "output_b": output_b,
            "candidate_a": candidate_a,
            "candidate_b": candidate_b,
            "reference": reference,
        }
        if matches is not None:
            body["matches"] = list(matches)
        connection = await self._connected()
        res = await connection.http("POST", "/api/evals/arena/compare", body=body)
        return res if isinstance(res, dict) else {}


__all__ = ["AsyncEvalRuns", "AsyncEvalSimulations", "AsyncEvalSuites", "AsyncEvals", "AsyncGuardrails", "AsyncPromptOptimizations", "AsyncTestImpact"]
