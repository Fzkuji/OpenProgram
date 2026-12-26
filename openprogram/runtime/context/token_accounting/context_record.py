"""A conversation's context count, stored for the head it was counted at.

Counting a conversation's context renders its branch and tokenizes it: the
cost grows with the conversation. The writer counts when it changes the
graph (a turn ends, a compaction lands, a branch moves) and stores the result
here, keyed by the head it describes; a reader opening the conversation
reads it and counts nothing (``docs/reference/design/runtime/operations/worker-processes.html``).

When the head has moved on since, along the same chain, a reader counts
only the messages after the stored head (``SessionStore.get_branch_since``,
bounded by :data:`SINCE_LIMIT`). Anything else (no record, another branch, a
longer gap) is not counted on a read: the writer's next count, or a backfill
(:func:`backfill`), stores the record.

It is ``context-count.json`` beside the conversation's record:
``context_head_id``, ``context_tokens``, ``context_window``, and the breakdown
the ``/context`` panel shows, without ``_context_rev``, which counts graph
changes in one server process. It is derived and replaced whole.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Optional

_log = logging.getLogger(__name__)

FILE_NAME = "context-count.json"
VERSION = 1
#: The most messages a reader counts past the stored head.
SINCE_LIMIT = 64


def _session_dir(session_id: str, db=None) -> Optional[Path]:
    from openprogram.runtime.context.session_dag.render import resolve_session_directory

    if db is None:
        from openprogram.runtime.context.session_database import default_db
        db = default_db()
    found = resolve_session_directory(db, session_id)
    return Path(found) if found else None


def write(session_id: str, head_id: Optional[str], breakdown: dict, *, db=None) -> None:
    """Store ``breakdown``, counted at ``head_id``, as the conversation's context count."""
    if not session_id or not head_id or not isinstance(breakdown, dict):
        return
    folder = _session_dir(session_id, db)
    if folder is None or not folder.is_dir():
        return
    record = {
        "version": VERSION,
        "context_head_id": head_id,
        "context_tokens": int(breakdown.get("input_used") or 0),
        "context_window": breakdown.get("context_window"),
        "breakdown": {key: value for key, value in breakdown.items() if key != "_context_rev"},
    }
    from openprogram.host._platform.atomic_file import atomic_write_text

    try:
        atomic_write_text(folder / FILE_NAME, json.dumps(record, ensure_ascii=False, default=str))
    except OSError:
        _log.debug("context count of %s not stored", session_id, exc_info=True)


def forget(session_id: str, *, db=None) -> None:
    """Drop the stored count: the graph changes under the head it is keyed by."""
    folder = _session_dir(session_id, db)
    if folder is None:
        return
    try:
        (folder / FILE_NAME).unlink(missing_ok=True)
    except OSError:
        _log.debug("context count of %s not dropped", session_id, exc_info=True)


def read(session_id: str, *, db=None) -> Optional[dict]:
    """The stored context count of ``session_id``, or None."""
    folder = _session_dir(session_id, db)
    if folder is None:
        return None
    from openprogram.host._platform.atomic_file import read_text_with_retry

    try:
        record = json.loads(read_text_with_retry(folder / FILE_NAME))
    except (OSError, ValueError):
        return None
    if (not isinstance(record, dict) or record.get("version") != VERSION
            or not isinstance(record.get("breakdown"), dict) or not record.get("context_head_id")):
        return None
    return record


def at_head(session_id: str, head_id: Optional[str], *, db=None) -> Optional[dict]:
    """The breakdown at ``head_id`` without counting the conversation, or None.

    The stored one when it was counted at ``head_id``; when ``head_id``
    continues the stored head's chain by at most :data:`SINCE_LIMIT`
    messages, the stored one with those messages added (``"estimated"``
    over them, ``"counted_since"`` naming how many).
    """
    if not head_id:
        return None
    if db is None:
        from openprogram.runtime.context.session_database import default_db
        db = default_db()
    record = read(session_id, db=db)
    if record is None:
        return None
    breakdown = dict(record["breakdown"])
    breakdown.pop("_context_rev", None)  # files written before it was left out
    stored_head = record["context_head_id"]
    if stored_head == head_id:
        breakdown["head_id"] = head_id
        return breakdown
    since = getattr(db, "get_branch_since", None)
    if since is None:
        return None
    try:
        added = since(session_id, stored_head, head_id, limit=SINCE_LIMIT)
    except Exception:  # noqa: BLE001 - an unreadable chain is counted by the writer
        _log.debug("messages since the stored count of %s not read", session_id, exc_info=True)
        return None
    if added is None:
        return None
    from openprogram.runtime.context.token_accounting.tokens import HistoryCosts, estimate_history_tokens

    roles, turns = breakdown.get("history_by_role"), breakdown.get("history_by_turn")
    costs = None
    if isinstance(roles, dict) and isinstance(turns, dict):
        costs = HistoryCosts()
        costs.by_role.update(roles)
        costs.by_turn.update(turns)
    tokens = estimate_history_tokens(added, costs=costs)
    if costs is not None:
        breakdown["history_by_role"] = costs.by_role
        breakdown["history_by_turn"] = costs.by_turn
    window = int(breakdown.get("context_window") or 0)
    used = int(breakdown.get("input_used") or 0) + tokens
    if breakdown.get("total_used"):  # what was shown for the stored head
        breakdown["total_used"] = int(breakdown["total_used"]) + tokens
    breakdown.update({
        "messages": int(breakdown.get("messages") or 0) + tokens,
        "input_used": used,
        "input_used_pct": round(used / window, 4) if window else None,
        "free_space": max(0, window - used) if window else None,
        "head_id": head_id,
        "counted_since": len(added),
    })
    return breakdown


def backfill(session_id: str) -> bool:
    """Count ``session_id`` at its head and store it, when no count is stored for that head.

    The utility host's backfill job runs this over conversations without a
    count; until it exists, the first open of such a conversation does.
    """
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.context.token_accounting.session_stats import compute_breakdown

    db = default_db()
    head = (db.get_session(session_id) or {}).get("head_id")
    if not head:
        return False
    record = read(session_id, db=db)
    if record is not None and record["context_head_id"] == head:
        return False
    write(session_id, head, compute_breakdown(session_id, head), db=db)
    return True


__all__ = ["FILE_NAME", "SINCE_LIMIT", "at_head", "backfill", "read", "write"]
