"""The one shape every agent result comes back in.

A helper's result reaches its caller in two ways: as the ``agent`` tool's
result when the caller waited, and inside the automated notice turn when it
ran in the background or answered a ``send_message``. Both use this block,
so the caller reads one format (Claude Code's ``<task-notification>``
carries status and usage on every result; Grok puts the worktree path in
it)::

    <agent name="Explorer" id="job_…" status="completed">
    final reply (at most 20,000 characters; the rest through read_conversation)
    files: worktree /path, 3 changed (a.py, b.py, c.md)
    usage: 41 s · 12 tool calls · 38k tokens · $0.021
    </agent>

``status`` is one of completed, failed, stopped, stalled. A helper a usage
limit ended says when the limit resets: nothing continues a helper by itself,
so its caller starts it again or goes on without it. A stop carries a
``reason`` (``user``, ``timeout``, ``spend cap``), and so does a message that
was given back (``not delivered``). ``files`` appears only
when the helper worked in its own worktree. ``usage`` is read from the
usage ledger (tokens and cost of the model calls of the Job and of every
helper it started) and from the helper's branch (tool calls); a price the ledger does not know reads
``cost unknown``.

``usage`` is also stored on the attach card, so the interface can show it
later without changing the prompt the caller already sent.
"""
from __future__ import annotations

import logging
import time
from decimal import Decimal
from typing import Any, Iterable, Optional

from openprogram.runtime.jobs.types import Job, JobStatus
from openprogram.state.store.session.nodes import WITHIN_CALL

_log = logging.getLogger(__name__)

REPLY_CHARS = 20_000
_FILES_SHOWN = 8

# Stops that came from a limit rather than from a person; each is told to
# the caller like a finished helper, with the reason.
LIMIT_STOPS = {
    "budget.runtime_exhausted": "timeout",
    "budget.tree_cost_exhausted": "spend cap",
    "budget.idle_exhausted": "idle limit",
    "budget.cost_exhausted": "cost limit",
    "budget.token_exhausted": "token limit",
}

#: Why a queued message was given back to its sender (``peer_agents/inbox.py``),
#: in English and Chinese. The only place that words it.
NOT_DELIVERED: dict[str, tuple[str, str]] = {
    "delivery.branch_deleted": ("the branch it was sent to is no longer there", "目标分支已不存在"),
    "delivery.refused": ("the request was refused", "请求被拒绝"),
    "delivery.not_started": ("its turn could not be started after several tries", "多次尝试后仍无法开始运行"),
    "delivery.inbox_full": ("the target's inbox is full, and it was the oldest one there",
                            "目标对话中等待的消息已达到上限，这是其中最早的一条"),
    "delivery.stopped": ("the conversation it was sent to was stopped", "目标对话已被停止"),
    "delivery.deleted": ("the conversation it was sent to was deleted", "目标对话已被删除"),
}


def not_delivered(name: str, reason_code: str) -> tuple[str, str]:
    """The sentence that says a message to ``name`` was not delivered, in English and Chinese."""
    why, why_zh = NOT_DELIVERED[reason_code]
    return (f"The message to \"{name}\" was not delivered: {why}.", f"发给“{name}”的消息没有送达：{why_zh}。")


def status_of(job: Job, *, stalled: bool = False) -> tuple[str, str]:
    """``(status, reason)`` as the result block names them."""
    if stalled:
        return "stalled", ""
    if job.status == JobStatus.COMPLETED:
        return "completed", ""
    if job.status == JobStatus.CANCELLED:
        if job.reason_code == "cancel.user":
            return "stopped", "user"
        if job.reason_code in LIMIT_STOPS:
            reason = LIMIT_STOPS[job.reason_code]
            return ("failed", reason) if reason == "timeout" else ("stopped", reason)
        return "stopped", ""
    if job.status == JobStatus.ERRORED:
        return "failed", "not delivered" if job.reason_code in NOT_DELIVERED else ""
    return job.status.value, ""


def _tool_calls(job: Job) -> Optional[int]:
    """Tool calls the helper made on its branch since it started."""
    if not job.head_id:
        return None
    try:
        from openprogram.runtime.context.session_database import default_db
        return default_db().read_index(job.parent_session_id, lambda index: _calls_on_branch(index, job))
    except Exception:
        _log.debug("tool calls of job %s not counted", job.id, exc_info=True)
        return None


def _calls_on_branch(index: Any, job: Job) -> int:
    since = float(job.started_at or job.created_at or 0.0)
    calls, seen = 0, set()
    node = index.get(job.head_id)
    # The branch is read from its head up to where the helper started on it.
    while node is not None and node.id not in seen and float(node.created_at or since) >= since:
        seen.add(node.id)
        calls += sum(1 for child in map(index.get, list(index.children_by_caller.get(node.id, ())))
                     if child is not None and child.is_code() and not (child.metadata or {}).get(WITHIN_CALL))
        node = index.get(node.predecessor) if node.predecessor else None
    return calls


def subtree_jobs(job: Job) -> list[Job]:
    """``job`` and every helper started under it (``parent_job_id``) across
    the conversations the tree runs in. Tool calls stay the helper's own
    (read from ``job.parent_session_id``); tokens and cost are the subtree's,
    since a helper's helpers spend on its task."""
    from openprogram.runtime.jobs.store import stored_jobs

    found = {job.id: job}
    # Each helper is stored in the conversation it runs in and mirrored at
    # its caller; expand discovered execution and caller conversations so
    # cross-session child helpers are always included once.
    sessions = {s for s in (job.parent_session_id, job.caller_session_id) if s}
    frontier = [job]
    while frontier:
        next_frontier: list[Job] = []
        for session_id in sorted(sessions):
            jobs = stored_jobs(session_id)
            for parent in frontier:
                for child in jobs.started_by.get(parent.id, ()):
                    if child.id not in found:
                        found[child.id] = child
                        next_frontier.append(child)
        for child in next_frontier:
            if child.parent_session_id:
                sessions.add(child.parent_session_id)
            if child.caller_session_id:
                sessions.add(child.caller_session_id)
        frontier = next_frontier
    return list(found.values())


def subtree_usage(jobs: Iterable[Job], ledger: Any = None) -> Optional[dict[str, Any]]:
    """``{"tokens", "cost_usd"}`` of the Jobs together, the cost as USD text
    and None when a price is unknown. Distinguish durable incomplete
    coverage from a failed read so a settled roster entry can be cached."""
    usage = _ledger_usage([job.id for job in jobs], ledger)
    if usage is None:
        return None
    if usage.get("external_usage_unavailable"):
        return {"tokens": None, "cost_usd": None, "external_usage_unavailable": True}
    cost = None
    if not usage.get("unknown_cost_events"):
        total = sum((Decimal(str(v or 0)) for v in usage.get("cost_values") or ()), Decimal(0))
        cost = format(total.quantize(Decimal("0.000001")), "f")
    return {"tokens": int(usage.get("total_tokens") or 0), "cost_usd": cost}


def _ledger_usage(ids: list[str], ledger: Any = None) -> Optional[dict[str, Any]]:
    try:
        if ledger is None:
            # Only the running Worker's ledger: rendering a result never
            # starts a job runner of its own.
            from openprogram.runtime.jobs.runner import shared
            runner = shared._runner  # noqa: SLF001
            if runner is None:
                return None
            ledger = runner._governor.ledger  # noqa: SLF001 — the runner's ledger
        rows = [ledger.job_resource_usage(job_id) for job_id in ids]
        if any(row.get("external_usage_unavailable") for row in rows):
            return {"external_usage_unavailable": True}
    except Exception:
        _log.debug("usage of jobs %s not read", ids, exc_info=True)
        return None
    return {
        "total_tokens": sum(int(r.get("total_tokens") or 0) for r in rows),
        "cost_values": [v for r in rows for v in (r.get("cost_values") or ())],
        "unknown_cost_events": sum(int(r.get("unknown_cost_events") or 0) for r in rows),
    }


def usage_of(job: Job, *, ledger: Any = None, now: Optional[float] = None) -> dict[str, Any]:
    """Duration (s), tool calls, tokens and cost (USD text, or None when a
    price is unknown) of one helper Job. Tokens and cost include the helpers
    it started (``subtree_jobs``). A field that cannot be read is None."""
    end = job.completed_at or (time.time() if now is None else now)
    start = job.started_at or job.queued_at or job.created_at
    duration = max(0.0, float(end) - float(start)) if start else None
    return {
        "duration_s": round(duration, 1) if duration is not None else None,
        "tool_calls": _tool_calls(job),
        **(subtree_usage(subtree_jobs(job), ledger) or {"tokens": None, "cost_usd": None}),
    }


def _tokens_text(tokens: int) -> str:
    if tokens >= 1000:
        return f"{tokens / 1000:.0f}k tokens" if tokens >= 10_000 else f"{tokens / 1000:.1f}k tokens"
    return f"{tokens} tokens"


def _duration_text(seconds: float) -> str:
    if seconds < 90:
        return f"{seconds:.0f} s"
    if seconds < 5400:
        return f"{seconds / 60:.0f} min"
    return f"{seconds / 3600:.1f} h"


def usage_line(usage: dict[str, Any]) -> str:
    parts = []
    if usage.get("duration_s") is not None:
        parts.append(_duration_text(float(usage["duration_s"])))
    if usage.get("tool_calls") is not None:
        n = int(usage["tool_calls"])
        parts.append(f"{n} tool call" + ("" if n == 1 else "s"))
    if usage.get("tokens") is not None:
        parts.append(_tokens_text(int(usage["tokens"])))
    if usage.get("tokens") is not None or usage.get("cost_usd") is not None:
        cost = usage.get("cost_usd")
        if cost is None:
            parts.append("cost unknown")
        else:
            value = Decimal(cost)
            parts.append(f"${value:.3f}" if value >= Decimal("0.001") or value == 0 else f"${value:.6f}")
    return "usage: " + " · ".join(parts) if parts else ""


def files_line(job: Job) -> str:
    """Where an isolated helper's changes are, or empty when it shared the folder."""
    if not job.worktree_id:
        return ""
    try:
        from openprogram.state.worktree.manager import get_manager
        manager = get_manager()
        worktree = manager.get_worktree(job.worktree_id)
        if worktree is None:
            return "files: none changed (its worktree was removed)"
        summary = manager.summarize(worktree)
    except Exception:
        _log.debug("worktree of job %s not summarized", job.id, exc_info=True)
        return ""
    names = [str(f.get("path") if isinstance(f, dict) else f) for f in summary.get("files") or ()]
    shown = ", ".join(names[:_FILES_SHOWN]) + (", …" if len(names) > _FILES_SHOWN else "")
    pending = ", uncommitted" if summary.get("dirty") else ""
    return (f"files: worktree {worktree.worktree_path}, {len(names)} changed{pending}"
            + (f" ({shown})" if names else ""))


def files_of(job: Job) -> Optional[dict[str, Any]]:
    """What an isolated helper changed, for its card: ``{"count", "branch",
    "dirty"}``. None when it shared the folder or changed nothing."""
    if not job.worktree_id:
        return None
    try:
        from openprogram.state.worktree.manager import get_manager
        manager = get_manager()
        worktree = manager.get_worktree(job.worktree_id)
        if worktree is None:
            return None
        summary = manager.summarize(worktree)
    except Exception:
        _log.debug("worktree of job %s not summarized", job.id, exc_info=True)
        return None
    count = len(summary.get("files") or ())
    if not count:
        return None
    return {"count": count, "branch": worktree.branch_name, "dirty": bool(summary.get("dirty"))}


def clip_reply(text: str, job_id: str) -> str:
    text = (text or "").strip()
    if len(text) <= REPLY_CHARS:
        return text
    return (text[:REPLY_CHARS] + f"\n… ({len(text) - REPLY_CHARS} more characters: "
            f"read_conversation(\"{job_id}\") reads the whole reply)")


def _attr(value: str) -> str:
    return str(value).replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")


def agent_name(job: Job) -> str:
    if job.label:
        return job.label
    try:
        from openprogram.runtime.agent_registry import manager
        spec = manager.get(job.agent_id) if job.agent_id else None
        if spec is not None and spec.name:
            return spec.name
    except Exception:
        _log.debug("agent name of job %s not read", job.id, exc_info=True)
    return job.subject or job.id[:8]


def limit_note(job: Job) -> str:
    """When the usage limit that ended this helper resets, and what the caller can do."""
    if job.status != JobStatus.ERRORED or not job.head_id:
        return ""
    try:
        from openprogram.models.providers.failures.limit_reset import reset_time
        from openprogram.runtime.context.session_database import default_db

        rows = default_db().get_messages_by_id(job.parent_session_id, [job.head_id]) or []
        found = reset_time(rows[0], time.time()) if rows else None
    except Exception:
        _log.debug("usage limit of job %s not read", job.id, exc_info=True)
        return ""
    if found is None:
        return ""
    at = time.strftime("%Y-%m-%d %H:%M %z", time.localtime(found[0]))
    return (f"A usage limit ended this agent; it resets at {at}. It is not continued by itself: after the reset "
            "send_message to it continues its work, or start it now with another model.")


def render(
    job: Job,
    *,
    reply: Optional[str] = None,
    body: Optional[str] = None,
    stalled: bool = False,
    usage: Optional[dict[str, Any]] = None,
    note: str = "",
) -> str:
    """The result block for ``job``. ``reply`` overrides the Job's own
    text (the synchronous path has it before the Job file is final);
    ``body`` replaces the reply line entirely (a report attached elsewhere,
    a stalled helper that has not answered)."""
    status, reason = status_of(job, stalled=stalled)
    attrs = f'name="{_attr(agent_name(job))}" id="{_attr(job.id)}" status="{status}"'
    if reason:
        attrs += f' reason="{reason}"'
    lines = [f"<agent {attrs}>"]
    if body is not None:
        lines.append(body)
    else:
        text = reply if reply is not None else (job.result_text or job.error or "")
        lines.append(clip_reply(text, job.id) or "(no reply)")
    if note:
        lines.append(note)
    limit = limit_note(job) if body is None else ""
    if limit:
        lines.append(limit)
    files = files_line(job)
    if files:
        lines.append(files)
    line = usage_line(usage if usage is not None else usage_of(job))
    if line:
        lines.append(line)
    lines.append("</agent>")
    return "\n".join(lines)
