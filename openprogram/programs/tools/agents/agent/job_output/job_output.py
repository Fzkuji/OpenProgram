"""job_output and wait_agents — inspect or event-wait on background agent executions."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from openprogram.models.providers.types import AgentToolResult, TextContent
from openprogram.programs._host.runtime import function

_log = logging.getLogger(__name__)

_MAX_TIMEOUT_MS = 600_000
_DEFAULT_TIMEOUT_MS = 30_000
_DEFAULT_WAIT_AGENTS_TIMEOUT_MS = 60_000


@function(
    name="job_output",
    description=(
        "Get the output of a background task spawned with "
        "agent(run_in_background=true), or the reply to a send_message "
        "delivery. Blocks until terminal or the "
        "timeout expires, and returns the task reply plus its canonical "
        "nested resource view.\n\n"
        "Args:\n"
        "  job_id: execution id returned by the background Agent, or a "
        "send_message delivery_id.\n"
        "  block: whether to wait for completion (default true).\n"
        "  timeout: max wait time in ms (default 30000, max 600000)."
    ),
    toolset=["core"],
    # read_conversation(execution id) took its place for the model;
    # kept registered for programs and old transcripts.
    expose=False,
)
def job_output(
    job_id: str,
    block: bool = True,
    timeout: float = _DEFAULT_TIMEOUT_MS,
) -> str | AgentToolResult:
    """Wait for (or peek at) an async execution and return its reply."""
    return _job_output_impl(job_id, block=block, timeout=timeout)


def _job_output_impl(
    job_id: str,
    block: bool = True,
    timeout: float = _DEFAULT_TIMEOUT_MS,
) -> str | AgentToolResult:
    if not job_id or not isinstance(job_id, str):
        return "[job_output error] execution id required"
    from openprogram.programs.tools.agents.agent._ownership import check_job_ownership
    denied = check_job_ownership(job_id.strip(), "job_output")
    if denied:
        return denied
    from openprogram.runtime.jobs import get_runner
    runner = get_runner()
    wait_s = 0.001 if not block else max(
        0.001, min(_DEFAULT_TIMEOUT_MS if timeout is None else float(timeout), _MAX_TIMEOUT_MS) / 1000.0,
    )
    task = runner.await_job(job_id.strip(), timeout=wait_s)
    if task is None:
        return f"[job_output error] unknown execution_id={job_id!r}"
    status = task.status.value
    if status in ("completed", "cancelled", "errored"):
        # The caller has the result now; the automated "it finished"
        # notice (agent/job/notices.py) would only repeat it.
        try:
            from openprogram.runtime.jobs import notices
            notices.consume(task)
        except Exception:
            # Best-effort: at worst the notice repeats the result.
            _log.debug("job notice not consumed for %s", job_id, exc_info=True)
    # A task whose execution stopped short of finishing (an unknown outcome, or a pause) waits for a
    # person, not for time: report it instead of asking the caller to wait again.
    stopped = None if status in ("completed", "cancelled", "errored") else runner.stopped_execution(task.id)
    if stopped is not None:
        why = ("an operation's outcome is unknown and needs checking"
               if stopped.status.value == "reconciliation_required" else "it was paused")
        status = stopped.status.value
        text = (f"[task {job_id} stopped] the agent stopped before finishing: {why} "
                f"({stopped.reason_code or status}). Check the page or app before repeating its work.")
    elif status == "completed":
        from openprogram.state.memory.policy import consume_node
        consume_node(task.parent_session_id, task.head_id)
        out = task.result_text or "(spawned agent returned no text)"
        text = f"{out}\n\n[task {job_id} status={status}]"
    elif status == "cancelled":
        text = f"[task {job_id} cancelled] {task.error or ''}".rstrip()
    elif status == "errored":
        text = f"[task {job_id} errored] {task.error or 'unknown error'}"
    elif not block:
        text = f"[task {job_id} still {status}]"
    else:
        text = f"[task {job_id} still {status}] timed out; call job_output again."
    view = runner.get_job_resource_view(task.id)
    return AgentToolResult(
        content=[TextContent(text=text)],
        details={
            "job_id": task.id,
            "status": status,
            "resource": view.to_dict() if view is not None else None,
        },
    )


def _normalize_ids(ids: list[str] | str | None) -> list[str] | None:
    if ids is None:
        return None
    if isinstance(ids, str):
        cleaned = ids.strip()
        return [cleaned] if cleaned else []
    out: list[str] = []
    seen: set[str] = set()
    for item in ids:
        text = str(item or "").strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


def _current_wait_context() -> tuple[str | None, str | None]:
    """Read current (session_id, execution_id) from ContextVars."""
    sid: str | None = None
    exec_id: str | None = None
    try:
        from openprogram.runtime.execution.run_control.binding import (
            get_current_execution_id,
            get_current_session_id,
        )

        sid = get_current_session_id()
        exec_id = get_current_execution_id()
    except Exception:
        _log.debug("wait_agents context unavailable", exc_info=True)
    return sid, exec_id


def _prepare_wait_targets(
    runner: Any,
    raw_ids: list[str] | None,
    session_id: str | None,
) -> tuple[Any, list[str], str | None]:
    """Resolve runner, target job IDs, and enforce ownership (runs off-loop)."""
    from openprogram.programs.tools.agents.agent._ownership import check_job_ownership
    from openprogram.runtime.jobs import get_runner
    from openprogram.runtime.jobs.types import JobStatus

    active_runner = runner if runner is not None else get_runner()
    if raw_ids is None:
        if not session_id:
            return (
                active_runner,
                [],
                "[wait_agents error] no active session context; pass explicit execution ids.",
            )
        active_statuses = {JobStatus.PENDING, JobStatus.QUEUED, JobStatus.RUNNING}
        jobs = active_runner.list_jobs(session_id, status_filter=active_statuses) or []
        return active_runner, [j.id for j in jobs], None

    for jid in raw_ids:
        denied = check_job_ownership(jid, "wait_agents")
        if denied:
            return active_runner, [], denied
    return active_runner, raw_ids, None


def _finalize_wait_result(
    outcome: dict[str, Any],
    *,
    wait_all: bool,
    timeout_ms: int,
) -> AgentToolResult:
    """Consume notices/provenance for completed jobs and format structured output."""
    from openprogram.runtime.jobs import agent_result, notices
    from openprogram.runtime.jobs.types import JobStatus

    wake_reason = str(outcome.get("wake_reason") or "timeout")
    completed = list(outcome.get("completed") or [])
    stopped = list(outcome.get("stopped") or [])
    still_running = list(outcome.get("still_running") or [])
    unknown = list(outcome.get("unknown") or [])
    elapsed_ms = int(outcome.get("elapsed_ms") or 0)

    rendered_completed: list[str] = []
    completed_details: list[dict[str, Any]] = []
    for job in completed:
        try:
            notices.consume(job)
        except Exception:
            _log.debug("wait_agents notice consume skipped for %s", job.id, exc_info=True)
        if job.status == JobStatus.COMPLETED:
            try:
                from openprogram.state.memory.policy import consume_node
                consume_node(job.parent_session_id, job.head_id)
            except Exception:
                _log.debug("wait_agents memory consume skipped for %s", job.id, exc_info=True)
        rendered_completed.append(agent_result.render(job))
        completed_details.append({
            "job_id": job.id,
            "status": job.status.value,
            "label": job.label or job.subject or "",
            "head_id": job.head_id,
            "result_text": job.result_text,
            "error": job.error,
            "reason_code": job.reason_code,
        })

    stopped_lines: list[str] = []
    stopped_details: list[dict[str, Any]] = []
    for job, execution in stopped:
        ex_status = getattr(getattr(execution, "status", None), "value", str(execution))
        reason_code = getattr(execution, "reason_code", None) or ex_status
        label = job.label or job.subject or job.id
        stopped_lines.append(
            f"- {job.id} [{ex_status}] {label} ({reason_code}; waiting for user action)"
        )
        stopped_details.append({
            "job_id": job.id,
            "status": ex_status,
            "reason_code": reason_code,
            "label": job.label or job.subject or "",
        })

    running_lines: list[str] = []
    running_details: list[dict[str, Any]] = []
    for job in still_running:
        label = job.label or job.subject or ""
        running_lines.append(f"- {job.id} [{job.status.value}] {label}".rstrip())
        running_details.append({
            "job_id": job.id,
            "status": job.status.value,
            "label": label,
        })

    header = (
        f"[wait_agents wake={wake_reason} completed={len(completed)} "
        f"stopped={len(stopped)} still_running={len(still_running)}"
        + (f" unknown={len(unknown)}" if unknown else "")
        + "]"
    )
    sections: list[str] = [header]
    if wake_reason == "no_active_jobs":
        sections.append("No active background agents to wait for.")
    elif wake_reason == "steer":
        sections.append(
            "Interrupted immediately because a user steer message arrived; "
            "handle the steer first, then call wait_agents again if needed."
        )
    elif wake_reason == "cancelled":
        sections.append("Wait interrupted by cancellation.")
    elif wake_reason == "pause":
        sections.append("Wait interrupted because the turn was paused.")
    elif wake_reason == "timeout":
        sections.append(f"Timed out after {timeout_ms}ms with {len(still_running)} agent(s) still running.")
    elif wake_reason == "unknown":
        sections.append("None of the requested execution_ids exist.")

    if rendered_completed:
        sections.append("\n".join(rendered_completed))
    if stopped_lines:
        sections.append("Stopped (requires user action):\n" + "\n".join(stopped_lines))
    if running_lines:
        sections.append("Still running:\n" + "\n".join(running_lines))
    if unknown:
        sections.append("Unknown execution_ids:\n" + "\n".join(f"- {uid}" for uid in unknown))

    is_error = wake_reason == "unknown" and not completed and not stopped and not still_running
    return AgentToolResult(
        content=[TextContent(text="\n\n".join(sections))],
        details={
            "wake_reason": wake_reason,
            "wait_all": bool(wait_all),
            "elapsed_ms": elapsed_ms,
            "completed": completed_details,
            "stopped": stopped_details,
            "still_running": running_details,
            "unknown": unknown,
        },
        is_error=is_error,
    )


async def _wait_agents_impl(
    ids: list[str] | str | None = None,
    timeout_ms: int = _DEFAULT_WAIT_AGENTS_TIMEOUT_MS,
    wait_all: bool = False,
    *,
    cancel: Any = None,
    steer_event: Any = None,
    runner: Any = None,
    execution_id: str | None = None,
    session_id: str | None = None,
) -> AgentToolResult:
    """Event-driven barrier over background agent executions (zero polling)."""
    clamped_ms = max(
        0,
        min(
            _DEFAULT_WAIT_AGENTS_TIMEOUT_MS if timeout_ms is None else int(timeout_ms),
            _MAX_TIMEOUT_MS,
        ),
    )
    normalized = _normalize_ids(ids)
    cur_sid, cur_exec_id = _current_wait_context()
    eff_sid = session_id if session_id is not None else cur_sid
    eff_exec_id = execution_id if execution_id is not None else cur_exec_id

    active_runner, target_ids, error = await asyncio.to_thread(
        _prepare_wait_targets, runner, normalized, eff_sid,
    )
    if error:
        return AgentToolResult(
            content=[TextContent(text=error)],
            details={
                "wake_reason": "error",
                "wait_all": bool(wait_all),
                "elapsed_ms": 0,
                "completed": [],
                "stopped": [],
                "still_running": [],
                "unknown": [],
            },
            is_error=True,
        )
    if not target_ids:
        return await asyncio.to_thread(
            _finalize_wait_result,
            {
                "wake_reason": "no_active_jobs",
                "completed": [],
                "stopped": [],
                "still_running": [],
                "unknown": [],
                "elapsed_ms": 0,
            },
            wait_all=wait_all,
            timeout_ms=clamped_ms,
        )

    timeout_s = clamped_ms / 1000.0
    async_waiter = getattr(active_runner, "await_jobs_async", None)
    if callable(async_waiter):
        outcome = await async_waiter(
            target_ids,
            timeout=timeout_s,
            wait_all=bool(wait_all),
            cancel_event=cancel,
            steer_event=steer_event,
            execution_id=eff_exec_id,
        )
    else:
        outcome = await asyncio.to_thread(
            active_runner.await_jobs,
            target_ids,
            timeout=timeout_s,
            wait_all=bool(wait_all),
            cancel_event=cancel,
            steer_event=steer_event,
            execution_id=eff_exec_id,
        )
    return await asyncio.to_thread(
        _finalize_wait_result,
        outcome,
        wait_all=bool(wait_all),
        timeout_ms=clamped_ms,
    )


@function(
    name="wait_agents",
    description=(
        "Wait on one or more background agent executions until ANY finishes "
        "(default) or ALL finish (wait_all=true), a user steer/cancel arrives, "
        "or timeout_ms expires. Event-driven with zero polling. Omit ids to "
        "wait on all active background agents of the current session.\n\n"
        "Args:\n"
        "  ids: execution_ids returned by agent(run_in_background=true) or "
        "send_message. Omit to wait on all active jobs of this session.\n"
        "  timeout_ms: max wait time in milliseconds (default 60000, max 600000; "
        "0 checks immediately without blocking).\n"
        "  wait_all: false (default) wakes on the first terminal/stopped agent; "
        "true waits until all target agents finish."
    ),
    toolset=["core", "agents"],
    defer=True,
    expose=True,
)
async def wait_agents(
    ids: list[str] | None = None,
    timeout_ms: int = _DEFAULT_WAIT_AGENTS_TIMEOUT_MS,
    wait_all: bool = False,
    cancel: asyncio.Event | None = None,
) -> AgentToolResult:
    """Event-driven barrier over background agent executions."""
    return await _wait_agents_impl(
        ids=ids,
        timeout_ms=timeout_ms,
        wait_all=wait_all,
        cancel=cancel,
    )
