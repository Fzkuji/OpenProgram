"""What was still at work when the last writer of the old form stopped.

No process continues it in the new form, so a running turn becomes
``interrupted``, as after a restart that did not take it up again. So does one
that waited for a person: a turn goes on from what its reply records in the
form of ``state/store/session/record_turns.py``, which the old journal did not
have. Its text and its finished calls are there; the person asks again.
"""
from __future__ import annotations

from typing import Any

from .old_view import OldView, facts

#: Words for a node that was at work.
AT_WORK = frozenset({"running", "pending", "queued", "streaming", "pausing", "cancelling",
                     "paused", "suspended", "reconciliation_required"})
#: Executions that are not over.
_UNFINISHED = frozenset({"queued", "running", "pausing", "cancelling", "paused", "reconciliation_required"})
_REASON = "restart_not_continued"
#: What a reply becomes when its execution is over.
_REPLY = {"completed": "completed", "failed": "error", "cancelled": "cancelled", "interrupted": "interrupted"}


def settle(view: OldView) -> int:
    """End what nobody continues, in the folded conversation itself; how many nodes and rows that were."""
    settled = _executions(view.old.runs)
    settled += _nodes(view)
    if view.meta.get("status") in ("running", "cancelling", "paused"):
        view.meta["status"] = "cancelled" if view.meta["status"] == "cancelling" else "interrupted"
        settled += 1
    return settled


def _executions(runs: dict[str, list[dict[str, Any]]]) -> int:
    ended: dict[Any, Any] = {}
    for row in runs.get("executions", ()):
        if row.get("status") in _UNFINISHED:
            at = row.get("updated_at")
            row.update(status="cancelled" if row["status"] == "cancelling" else "interrupted", reason_code=_REASON,
                       terminal_at=at, status_version=(row.get("status_version") or 0) + 1, current_attempt_id=None,
                       owner_lease_json="{}")
            ended[row.get("execution_id")] = at
    count = len(ended)
    for table, over, change in (
            ("attempts", ("ended",), {"status": "ended", "outcome": "interrupted"}),
            ("commands", ("applied", "rejected"), {"status": "rejected", "rejection_code": "execution_finished"}),
            ("execution_waits", ("resolved", "declined", "expired", "cancelled"), {"status": "cancelled"})):
        for row in runs.get(table, ()):
            if row.get("execution_id") in ended and row.get("status") not in over:
                row.update(change, **({"ended_at": ended[row["execution_id"]]} if table == "attempts" else {}))
                count += 1
    return count


def _nodes(view: OldView) -> int:
    state = {row.get("execution_id"): row.get("status") for row in view.old.runs.get("executions", ())}
    of_reply = {row.get("assistant_message_id"): _REPLY.get(str(state.get(row.get("execution_id"))))
                for row in view.old.runs.get("execution_inputs", ())}
    count = 0
    for id, node in view.nodes.items():
        about = facts(node)
        if about.get("status") not in AT_WORK:
            continue
        stopped = "cancelled" if about["status"] == "cancelling" else "interrupted"
        if node.get("role") == "code":
            about["status"] = stopped
        else:
            about["status"] = of_reply.get(id) or stopped
        count += 1
    return count


__all__ = ["AT_WORK", "settle"]
