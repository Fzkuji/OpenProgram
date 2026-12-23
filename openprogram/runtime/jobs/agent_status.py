"""What Activity shows for one agent: its status and what its work cost.

One status set for every agent row (the conversation's own run, a helper,
a message sent to another conversation), the one Claude Code's footer
badges and Oh My Pi's Agent Hub use:

- ``running``: working.
- ``needs approval``: stopped at a permission card.
- ``needs input``: stopped at a question it asked.
- ``stalled``: still running but quiet past ``agent.stall_minutes``; its
  caller was told once (``delegation_watch``).
- ``idle``: finished, or stopped by the person; it can take more work.
- ``failed``: ended in an error, or a limit (runtime, spend) stopped it.

Cost and tokens are the agent's subtree: its own model calls and those of
every helper it started (``agent_result.subtree_jobs``), the same total
the result block reports.

Design: docs/reference/design/runtime/collaboration/agent-collaboration.html, "Activity".
"""
from __future__ import annotations

import logging
import threading
from collections import OrderedDict
from decimal import Decimal
from typing import Any, Iterable, Optional

from openprogram.runtime.jobs.types import Job, JobStatus, is_terminal

_log = logging.getLogger(__name__)

STATUSES = ("running", "needs approval", "needs input", "stalled", "idle", "failed")

# A helper that ended, with every helper under it ended too, never changes:
# its usage is read once.
_SETTLED_ENTRIES = 8192
_settled: "OrderedDict[tuple[str, Optional[float]], dict[str, Any]]" = OrderedDict()
_settled_lock = threading.Lock()


def _open_wait_kind(job_id: str) -> Optional[str]:
    try:
        from openprogram.runtime.execution import default_store
        from openprogram.runtime.execution.waits import DurableWaitStore
        waits = DurableWaitStore(default_store()).list_open(execution_id=job_id)
    except Exception:  # noqa: BLE001 - no execution store: nothing is asked
        return None
    kinds = [wait.kind for wait in waits]
    if "approval" in kinds:
        return "approval"
    return kinds[0] if kinds else None


def _was_stalled(job: Job) -> bool:
    try:
        from openprogram.runtime.jobs import notices
        return notices.stalled_told(job)
    except Exception:  # noqa: BLE001
        return False


def agent_status(job: Job, *, wait_kind: Any = ..., stalled: Optional[bool] = None) -> str:
    """The status of ``job`` in :data:`STATUSES`. ``wait_kind`` and
    ``stalled`` are read from the stores unless given."""
    if job.status == JobStatus.COMPLETED:
        return "idle"
    if job.status == JobStatus.CANCELLED:
        from openprogram.runtime.jobs.agent_result import LIMIT_STOPS
        return "failed" if job.reason_code in LIMIT_STOPS else "idle"
    if job.status == JobStatus.ERRORED:
        return "failed"
    kind = _open_wait_kind(job.id) if wait_kind is ... else wait_kind
    if kind == "approval":
        return "needs approval"
    if kind:
        return "needs input"
    if stalled if stalled is not None else (job.status == JobStatus.RUNNING and _was_stalled(job)):
        return "stalled"
    return "running"


def _target_session_title(session_id: str) -> Optional[str]:
    """Human title of ``session_id`` when set, else None."""
    if not session_id:
        return None
    try:
        from openprogram.runtime.context.session_database import default_db
        db = default_db()
        get_meta = getattr(db, "get_session_meta", None)
        meta = (get_meta(session_id) if callable(get_meta) else None) or db.get_session(session_id) or {}
        title = str(meta.get("title") or meta.get("label") or "").strip()
        return title or None
    except Exception:  # noqa: BLE001
        return None


def _relaying_job_ids(session_id: str) -> set[str]:
    """Completed outgoing jobs in ``session_id`` whose reply is held on a relay chain."""
    try:
        from openprogram.runtime.jobs import notices
        path = notices._path(session_id)  # noqa: SLF001
        if path is None or not path.exists():
            return set()
        with notices._lock:  # noqa: SLF001
            entries = notices._undelivered(path)  # noqa: SLF001
        return {
            str(entry.get("job_id"))
            for entry in entries
            if entry.get("kind") == "relay" and entry.get("job_id")
        }
    except Exception:  # noqa: BLE001
        return set()


def outgoing_sends(session_id: str, jobs: Iterable[Job]) -> list[dict[str, Any]]:
    """The messages this conversation sent to other conversations that
    have not been answered yet, oldest first: Activity's "→ Butler" rows."""
    relaying = _relaying_job_ids(session_id)
    rows = []
    for job in sorted(jobs, key=lambda j: j.created_at or 0.0):
        if (job.message_origin != "agent_delivery" or job.caller_session_id != session_id
                or job.parent_session_id == session_id):
            continue
        is_relaying = job.status == JobStatus.COMPLETED and job.id in relaying
        if not is_relaying and job.status not in (JobStatus.PENDING, JobStatus.QUEUED, JobStatus.RUNNING):
            continue
        rows.append({
            "kind": "outgoing",
            "job_id": job.id,
            "sender": session_id,
            "to_session": job.parent_session_id,
            "to_head": job.head_id or job.parent_msg_id or None,
            "to": job.label or _target_session_title(job.parent_session_id) or job.parent_session_id,
            "status": (
                "relaying" if is_relaying
                else ("waiting" if job.status != JobStatus.RUNNING else agent_status(job))
            ),
            "sent_at": job.created_at,
        })
    return rows


class RosterFacts:
    """The ``agent_roster_facts`` execution hook (Activity)."""

    def facts(self, job: Job) -> dict[str, Any]:
        """The helper's status, whether it still waits for a free slot, and
        what its subtree used (tokens, cost, and its own tool calls)."""
        from openprogram.runtime.jobs.agent_result import _tool_calls, subtree_jobs, subtree_usage
        key = (job.id, job.completed_at)
        with _settled_lock:
            found = _settled.get(key)
            if found is not None:
                _settled.move_to_end(key)
                return found
        jobs = subtree_jobs(job)
        usage = subtree_usage(jobs)
        row = {
            "agent_status": agent_status(job),
            "queued": job.status in (JobStatus.PENDING, JobStatus.QUEUED),
            "usage": {**(usage or {"tokens": None, "cost_usd": None}), "tool_calls": _tool_calls(job)},
        }
        if usage is not None and all(is_terminal(below.status) for below in jobs):
            with _settled_lock:
                _settled[key] = row
                while len(_settled) > _SETTLED_ENTRIES:
                    _settled.popitem(last=False)
        return row

    def cost_of(self, jobs: Iterable[Job]) -> Optional[str]:
        """Sum known prices only where all helpers have host accounting."""
        usage = [self.facts(job)["usage"] for job in jobs]
        if any(row.get("external_usage_unavailable") for row in usage):
            return None
        known = [row["cost_usd"] for row in usage if row["cost_usd"] is not None]
        return format(sum(map(Decimal, known), Decimal(0)), "f") if known else None

    def outgoing(self, session_id: str, jobs: Iterable[Job]) -> list[dict[str, Any]]:
        return outgoing_sends(session_id, jobs)


__all__ = ["STATUSES", "RosterFacts", "agent_status", "outgoing_sends"]
