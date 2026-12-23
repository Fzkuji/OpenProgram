"""Durable executions, speculative searches and workflows."""
from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any, AsyncIterator, Sequence

from openprogram.interfaces.sdk.connection import DEFAULT_MAX_FRAME_BYTES
from openprogram.interfaces.sdk.resources._base import Resource, _quote

#: Statuses an execution ends in; :meth:`AsyncExecutions.wait` returns on one.
TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled", "timed_out", "aborted"})


def _status(record: dict[str, Any]) -> str:
    """The status an execution record names, wherever the route puts it."""
    for key in ("snapshot", "data", "run"):
        inner = record.get(key)
        if isinstance(inner, dict) and isinstance(inner.get("status"), str):
            return inner["status"].strip().lower()
    status = record.get("status")
    return status.strip().lower() if isinstance(status, str) else ""


class AsyncSpeculativeSearches(Resource):
    """Speculative searches: several branches of one task, the best one promoted."""

    async def run(
        self,
        prompt: str,
        *,
        strategy: str = "best_of_n",
        n_branches: int = 3,
        candidate_models: list[str] | tuple[str, ...] = (),
        max_budget_usd: float | None = None,
        first_verified_wins: bool = False,
        auto_apply_winner: bool = False,
        base_sandbox_id: str | None = None,
        placement: dict[str, Any] | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        """Run a speculative Best-of-N / early-prune race / beam tree-search rollout."""
        body: dict[str, Any] = {
            "prompt": prompt,
            "strategy": strategy,
            "n_branches": int(n_branches),
            "candidate_models": list(candidate_models),
            "first_verified_wins": bool(first_verified_wins),
            "auto_apply_winner": bool(auto_apply_winner),
            **extra,
        }
        if max_budget_usd is not None:
            body["max_budget_usd"] = float(max_budget_usd)
        if base_sandbox_id is not None:
            body["base_sandbox_id"] = base_sandbox_id
        if placement is not None:
            body["placement"] = dict(placement)
        connection = await self._connected()
        res = await connection.http("POST", "/api/executions/speculative", body=body)
        return res if isinstance(res, dict) else {}

    async def list(
        self,
        *,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List speculative search runs visible to the caller."""
        import urllib.parse

        qs = f"?limit={max(1, int(limit))}"
        if status:
            qs += f"&status={urllib.parse.quote(status, safe='')}"
        connection = await self._connected()
        res = await connection.http("GET", f"/api/executions/speculative{qs}")
        return list(res["runs"]) if isinstance(res, dict) and isinstance(res.get("runs"), list) else []

    async def get(self, search_id: str) -> dict[str, Any]:
        """Get a speculative search run, its branches & selection report."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http("GET", f"/api/executions/speculative/{urllib.parse.quote(search_id, safe='')}")
        return res if isinstance(res, dict) else {}

    async def promote(self, search_id: str, branch_id: str) -> dict[str, Any]:
        """Promote a clean surviving branch from a speculative search."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/executions/speculative/{urllib.parse.quote(search_id, safe='')}/promote/{urllib.parse.quote(branch_id, safe='')}",
            body={},
        )
        return res if isinstance(res, dict) else {}

    async def cancel(self, search_id: str) -> dict[str, Any]:
        """Cancel an active speculative search run."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/executions/speculative/{urllib.parse.quote(search_id, safe='')}/cancel",
            body={},
        )
        return res if isinstance(res, dict) else {}

    async def run_agent(
        self,
        prompt: str,
        *,
        strategy: str = "best_of_n",
        n_branches: int = 3,
        candidate_models: list[str] | tuple[str, ...] = (),
        max_budget_usd: float | None = None,
        base_sandbox_id: str | None = None,
        test_command: str | None = None,
        verify_paths: list[str] | tuple[str, ...] = (),
        execution_mode: str = "live",
        auto_apply_winner: bool = False,
        distill_playbook: bool = False,
        placement: dict[str, Any] | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        """Run a live sandbox/model speculative search rollout with verifier gates & optional playbook distillation."""
        payload = {
            **extra,
            "execution_mode": execution_mode,
            "distill_playbook": bool(distill_playbook),
        }
        if test_command is not None:
            payload["test_command"] = test_command
        if verify_paths:
            payload["verify_paths"] = list(verify_paths)
        return await self.run(
            prompt,
            strategy=strategy,
            n_branches=n_branches,
            candidate_models=candidate_models,
            max_budget_usd=max_budget_usd,
            auto_apply_winner=auto_apply_winner,
            base_sandbox_id=base_sandbox_id,
            placement=placement,
            **payload,
        )


class AsyncWorkflowDeadLetters(Resource):
    """Workflow runs that failed for good, kept for replay."""

    async def list(self, *, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """List dead-lettered workflow failures."""
        import urllib.parse

        connection = await self._connected()
        qs = f"?limit={max(1, int(limit))}"
        if status is not None:
            qs += f"&status={urllib.parse.quote(status, safe='')}"
        res = await connection.http("GET", f"/api/workflows/dlq{qs}")
        return list(res.get("dlq") or ()) if isinstance(res, dict) else []

    async def replay(
        self,
        dlq_id: str,
        *,
        override_input: dict[str, Any] | None = None,
    ) -> dict:
        """Replay one dead-lettered workflow record with optional input overrides."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(dlq_id, safe="")
        res = await connection.http(
            "POST",
            f"/api/workflows/dlq/{encoded}/replay",
            body={"override_input": dict(override_input or {})},
        )
        return res if isinstance(res, dict) else {}


class AsyncWorkflowRuns(Resource):
    """Workflow runs: cancel, signal, query and fork one."""

    async def fork(
        self,
        execution_id: str,
        *,
        from_step: str,
        override_input: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Start a new run of the same workflow from step ``from_step`` of this one."""
        body: dict[str, Any] = {"from_step": from_step}
        if override_input is not None:
            body["override_input"] = dict(override_input)
        connection = await self._connected()
        res = await connection.http("POST", f"/api/workflows/runs/{_quote(execution_id)}/fork", body=body)
        return res if isinstance(res, dict) else {}

    async def cancel(
        self,
        execution_id: str,
        *,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Stop the workflow run."""
        body: dict[str, Any] = {}
        if reason is not None:
            body["reason"] = reason
        connection = await self._connected()
        res = await connection.http("POST", f"/api/workflows/runs/{_quote(execution_id)}/cancel", body=body)
        return res if isinstance(res, dict) else {}

    async def signal(
        self,
        execution_id: str,
        signal_key: str,
        *,
        payload: Any = None,
    ) -> dict[str, Any]:
        """Deliver signal ``signal_key`` to a workflow run waiting for it."""
        body: dict[str, Any] = {"signal_key": signal_key, "payload": payload}
        connection = await self._connected()
        res = await connection.http("POST", f"/api/workflows/runs/{_quote(execution_id)}/signal", body=body)
        return res if isinstance(res, dict) else {}

    async def query(
        self,
        execution_id: str,
        query_name: str,
        *,
        args: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Ask a workflow run query ``query_name``; the run answers without changing."""
        body: dict[str, Any] = {"query_name": query_name, "args": dict(args or {})}
        connection = await self._connected()
        res = await connection.http("POST", f"/api/workflows/runs/{_quote(execution_id)}/query", body=body)
        return res if isinstance(res, dict) else {}

    async def stream(
        self,
        execution_id: str,
        *,
        after_seq: int = 0,
        last_event_id: str | int | None = None,
        timeout_s: float | None = 300.0,
        max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
    ) -> AsyncIterator[dict[str, Any]]:
        """The workflow run's events as they happen, each ``{"id", "event", "data"}``."""
        params = [("after_seq", str(int(after_seq)))] if after_seq > 0 else []
        connection = await self._connected()
        async for frame in connection.stream(f"/api/workflows/runs/{_quote(execution_id)}/stream",
                                             params=params, last_event_id=last_event_id,
                                             timeout_s=timeout_s, max_frame_bytes=max_frame_bytes):
            yield frame


class AsyncExecutions(Resource):
    """Durable executions: their events, trajectories, signals and forks."""

    def __init__(self, client: Any) -> None:
        super().__init__(client)
        self.speculative = AsyncSpeculativeSearches(client)

    async def start(
        self,
        function: str,
        arguments: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        project_id: str | None = None,
        response_format: Any = None,
        client_request_id: str | None = None,
    ) -> dict[str, Any]:
        """Start Program entry ``function`` (an Agent method) with ``arguments``; returns at once.

        It runs in the conversation ``session_id`` (a new one when omitted),
        bound to ``project_id`` when that names a Project. The record
        returned names the execution: follow it with :meth:`get`,
        :meth:`wait` or :meth:`list_events`. ``AsyncOpenProgram.run_program``
        starts the same run and streams it.
        """
        from openprogram.interfaces.sdk.middleware import response_format_payload

        body: dict[str, Any] = {"kwargs": dict(arguments or {})}
        if session_id is not None:
            body["session_id"] = session_id
        if project_id is not None:
            body["project_id"] = project_id
        if response_format is not None:
            body["response_format"] = response_format_payload(response_format)[0]
        if client_request_id is not None:
            body["client_request_id"] = client_request_id
        connection = await self._connected()
        res = await connection.http("POST", f"/api/function/{_quote(function)}", body=body)
        return res if isinstance(res, dict) else {"data": res}

    async def get(self, execution_id: str, *, conversation_session_id: str | None = None) -> dict[str, Any]:
        """The execution's record: its status and snapshot."""
        suffix = f"?conversation_session_id={_quote(conversation_session_id)}" if conversation_session_id else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/execution/{_quote(execution_id)}{suffix}")
        return res if isinstance(res, dict) else {"data": res}

    async def wait(
        self,
        execution_id: str,
        *,
        timeout_s: float = 300.0,
        poll_interval_s: float = 0.5,
        conversation_session_id: str | None = None,
    ) -> dict[str, Any]:
        """Wait until the execution ends and return its record; past ``timeout_s`` raises :class:`TimeoutError`."""
        deadline = time.monotonic() + max(0.1, float(timeout_s))
        interval = max(0.05, float(poll_interval_s))
        while True:
            record = await self.get(execution_id, conversation_session_id=conversation_session_id)
            if _status(record) in TERMINAL_STATUSES:
                return record
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"execution {execution_id} did not end within {timeout_s:.1f}s")
            await asyncio.sleep(min(interval, remaining))

    async def cancel(
        self,
        execution_id: str,
        *,
        expected_version: int = 0,
        command_id: str | None = None,
    ) -> dict[str, Any]:
        """Stop the execution. A workflow run stops with ``op.workflows.runs.cancel``."""
        from openprogram.runtime.execution.control.command_schema import CancelCommand, command_frame

        body = command_frame(
            CancelCommand, command_id=command_id or f"sdk_cancel_{uuid.uuid4().hex}", execution_id=execution_id,
            expected_version=max(0, int(expected_version)), payload={},
        )
        connection = await self._connected()
        res = await connection.http("POST", "/api/execution/cancel", body=body)
        return res if isinstance(res, dict) else {"data": res}

    async def list_events(self, execution_id: str, *, after_sequence: int = 0,
                          conversation_session_id: str | None = None) -> dict:
        """The execution's events after ``after_sequence``, and its snapshot."""
        options: dict[str, Any] = {"after_sequence": after_sequence}
        if conversation_session_id:
            options["conversation_session_id"] = conversation_session_id
        connection = await self._connected()
        return await connection.replay_execution(execution_id, **options)

    async def export_trajectory(
        self,
        execution_id: str,
        *,
        format: str = "json",
        include_audit: bool = False,
    ) -> Any:
        """Export redacted durable execution trajectory in ``json``, ``jsonl``, or ``openai_eval`` format."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(execution_id, safe="")
        fmt = urllib.parse.quote(format, safe="")
        inc = "true" if include_audit else "false"
        return await connection.http("GET", f"/api/execution/{encoded}/trajectory?format={fmt}&include_audit={inc}")

    async def replay_counterfactual(
        self,
        execution_id: str,
        *,
        fork_at_step: int = 0,
        override_model: str | None = None,
        override_prompt: str | None = None,
        override_tool_results: dict[Any, Any] | None = None,
        override_params: dict[str, Any] | None = None,
    ) -> dict:
        """Run counterfactual replay from ``fork_at_step`` over a prior execution trajectory."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(execution_id, safe="")
        res = await connection.http(
            "POST",
            f"/api/execution/{encoded}/counterfactual",
            body={
                "fork_at_step": int(fork_at_step),
                "override_model": override_model,
                "override_prompt": override_prompt,
                "override_tool_results": dict(override_tool_results or {}),
                "override_params": dict(override_params or {}),
            },
        )
        return res if isinstance(res, dict) else {}

    async def signal(
        self,
        execution_id: str,
        signal_key: str,
        payload: Any = None,
    ) -> dict:
        """Deliver signal ``signal_key`` to a durable execution waiting for it.

        A workflow run takes its signals through ``op.workflows.runs.signal``,
        which also checks the run's workspace and records it in the audit log.
        """
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(execution_id, safe="")
        res = await connection.http(
            "POST",
            f"/api/execution/{encoded}/signal",
            body={"signal_key": signal_key, "payload": payload},
        )
        return res if isinstance(res, dict) else {}

    async def fork_live(
        self,
        execution_id: str,
        *,
        fork_at_step: int = 0,
        override_model: str | None = None,
        override_prompt: str | None = None,
        override_tool_results: dict[str, Any] | None = None,
        override_params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Fork an execution at a checkpoint/step and run live counterfactual replay."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(execution_id, safe="")
        res = await connection.http(
            "POST",
            f"/api/executions/{encoded}/fork-live",
            body={
                "fork_at_step": int(fork_at_step),
                "override_model": override_model,
                "override_prompt": override_prompt,
                "override_tool_results": dict(override_tool_results or {}),
                "override_params": dict(override_params or {}),
            },
        )
        return res if isinstance(res, dict) else {}

    async def get_envelope(self, execution_id: str) -> dict[str, Any]:
        """Retrieve budget envelope status and hierarchical usage counters for *execution_id*."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/executions/{_quote(execution_id)}/envelope")
        return res if isinstance(res, dict) else {}


class AsyncWorkflows(Resource):
    """Registered durable workflows."""

    def __init__(self, client: Any) -> None:
        super().__init__(client)
        self.dlq = AsyncWorkflowDeadLetters(client)
        self.runs = AsyncWorkflowRuns(client)

    async def list(self) -> list[dict[str, Any]]:
        """List registered durable workflows."""
        connection = await self._connected()
        res = await connection.http("GET", "/api/workflows")
        return list(res.get("workflows") or ()) if isinstance(res, dict) else []

    async def run(
        self,
        name: str,
        *,
        input_data: dict[str, Any] | None = None,
        execution_id: str | None = None,
        session_id: str | None = None,
        max_concurrency: int | None = None,
        workspace_id: str | None = None,
    ) -> dict:
        """Start registered workflow ``name`` with ``input_data``; returns the run's record at once.

        Follow the run with ``op.workflows.runs.stream`` or ``op.executions.wait``.
        """
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(name, safe="")
        body: dict[str, Any] = {"input_data": dict(input_data or {})}
        if execution_id is not None:
            body["execution_id"] = execution_id
        if session_id is not None:
            body["session_id"] = session_id
        if max_concurrency is not None:
            body["max_concurrency"] = int(max_concurrency)
        if workspace_id is not None:
            body["workspace_id"] = workspace_id
        res = await connection.http("POST", f"/api/workflows/{encoded}/run", body=body)
        return res if isinstance(res, dict) else {}

    async def get_diagram(self, workflow_name: str, *, run_id: str | None = None) -> dict[str, Any]:
        """The workflow's steps as a diagram, with ``run_id``'s progress on it when given."""
        suffix = f"?run_id={_quote(run_id)}" if run_id else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/workflows/{_quote(workflow_name)}/diagram{suffix}")
        return res if isinstance(res, dict) else {}

    async def invalidate_cache(
        self,
        workflow_name: str,
        *,
        step_name: str | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Forget the cached step results of workflow ``workflow_name`` (one step's with ``step_name``)."""
        params: list[str] = []
        if step_name is not None:
            params.append(f"step_name={_quote(step_name)}")
        if workspace_id is not None:
            params.append(f"workspace_id={_quote(workspace_id)}")
        qs = f"?{'&'.join(params)}" if params else ""
        connection = await self._connected()
        res = await connection.http("DELETE", f"/api/workflows/{_quote(workflow_name)}/cache{qs}")
        return res if isinstance(res, dict) else {}


class AsyncEvents(Resource):
    """The Worker's event stream: what happens in conversations, as server-sent events."""

    async def stream(
        self,
        *,
        session_ids: Sequence[str] = (),
        after_seq: int = 0,
        last_event_id: str | int | None = None,
        once: bool = False,
        timeout_s: float | None = 300.0,
        max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
    ) -> AsyncIterator[dict[str, Any]]:
        """Events as they happen, each ``{"id", "event", "data"}``.

        ``session_ids`` keeps those conversations' events; ``after_seq`` or
        ``last_event_id`` resumes after an event already seen; ``once``
        sends what is buffered and ends.
        """
        params = [("session_id", str(sid)) for sid in session_ids if sid]
        if after_seq > 0:
            params.append(("after_seq", str(int(after_seq))))
        if once:
            params.append(("once", "true"))
        connection = await self._connected()
        async for frame in connection.stream("/api/events/stream", params=params,
                                             last_event_id=last_event_id, timeout_s=timeout_s,
                                             max_frame_bytes=max_frame_bytes):
            yield frame


__all__ = ["AsyncEvents", "TERMINAL_STATUSES", "AsyncExecutions", "AsyncSpeculativeSearches", "AsyncWorkflowDeadLetters", "AsyncWorkflowRuns", "AsyncWorkflows"]
