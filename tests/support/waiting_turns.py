"""The turns waiting for memory, counted as the writer reads them.

What the Memory status counted before it read stored facts: every conversation
is opened, and each of its eligible branches goes through the writer's own rule.
"""
from __future__ import annotations

from openprogram.state.memory import writing


def counted_from_the_messages(store, workspace_id: str | None) -> dict[str, int]:
    """How many turns of each conversation this workspace has not written."""
    counts = {}
    for session in store.list_sessions(limit=10**9, include_archived=True):
        session_id = session["id"]
        messages = store.get_messages(session_id) or []
        marked = {str(row.get("id")) for row in messages
                  if workspace_id and row.get(writing.WRITTEN_NODE_MARKER) == workspace_id}
        counts[session_id] = len({
            record.message_id
            for _head, branch in writing._eligible_session_branches(store, session_id, messages)
            for record in writing._records(session_id, branch) if record.message_id not in marked})
    return counts
