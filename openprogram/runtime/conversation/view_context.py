"""What a view shown in a conversation asks the model to know on its next turn.

An MCP App view (``extensions/mcp/apps.py``) may tell the host what it now
shows (``ui/update-model-context``). The text waits on the session record,
one entry per view, each update replacing that view's earlier one, and the
conversation's next turn takes it all onto its user message as the
``view_context`` attachment (``context.prompt_assembly.turn_context``), as a
rewind note is taken (``rewinds.rewind_marks.take_rewind_note``). Nothing new
is drawn for it.
"""
from __future__ import annotations

import logging

#: The session field the waiting entries live in: ``{view key: text}``.
FIELD = "pending_view_context"
#: At most this many views keep an entry; the oldest goes first.
MAX_VIEWS = 8
_log = logging.getLogger(__name__)


def _store():
    from openprogram.state.store.session.session_store import default_store

    return default_store()


def put_view_context(session_id: str, key: str, text: str) -> None:
    """Replace view ``key``'s waiting context with ``text`` ("" removes it)."""

    def update(current: dict) -> dict:
        entries = {k: v for k, v in (current or {}).items() if k != key and isinstance(v, str)}
        if text:
            entries[key] = text
        while len(entries) > MAX_VIEWS:
            entries.pop(next(iter(entries)))
        return entries

    _store().update_session_dict(session_id, FIELD, update)


def take_view_context(session_id: str) -> str:
    """The waiting context of every view, joined, removed from the session."""
    taken: list[str] = []

    def update(current: dict) -> dict | None:
        texts = [v for v in (current or {}).values() if isinstance(v, str) and v]
        if not texts:
            return None
        taken.extend(texts)
        return {}

    try:
        _store().update_session_dict(session_id, FIELD, update)
    except Exception:  # noqa: BLE001 - a turn starts without it rather than failing
        _log.warning("view context of %s not taken", session_id, exc_info=True)
        return ""
    return "\n\n".join(taken)


__all__ = ["FIELD", "MAX_VIEWS", "put_view_context", "take_view_context"]
