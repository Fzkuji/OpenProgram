"""Shared helpers for the send_message tool family.

Session/branch enumeration used by the discovery tool
(``list_agents``).
"""
from __future__ import annotations
from openprogram.state.store.session.reading.text_clip import shorten


def _db():
    from openprogram.runtime.context.session_database import default_db
    return default_db()


def _last_text(session_id: str, *, head_id: str | None = None) -> str:
    """Short preview = the latest message's text on a session/branch.

    With ``head_id`` the preview comes from that branch's own chain only:
    a branch whose tip has no text yet (a helper stopped mid-turn) shows
    its latest text before the tip, never another branch's message."""
    try:
        if head_id:
            msgs = _db().get_branch(session_id, head_id) or []
        else:
            msgs = _db().get_messages(session_id, limit=8) or []
    except Exception:
        return ""
    for m in reversed(msgs):
        c = m.get("content")
        if c:
            return shorten(c, 70)
    return ""

