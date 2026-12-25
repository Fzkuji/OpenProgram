"""Shared helpers for the send_message tool family.

Session/branch enumeration used by the discovery tool
(``list_agents``).
"""
from __future__ import annotations


def _db():
    from openprogram.runtime.context.session_database import default_db
    return default_db()


def _last_text(session_id: str, *, head_id: str | None = None) -> tuple[str, str]:
    """Short preview = the latest message's text on a session/branch, in
    English and Chinese (``facts.last_text``).

    With ``head_id`` the preview comes from that branch's own chain only:
    a branch whose tip has no text yet (a helper stopped mid-turn) shows
    its latest text before the tip, never another branch's message."""
    from openprogram.state.store.session.session_store.facts import last_text

    try:
        if head_id:
            msgs = _db().get_branch(session_id, head_id) or []
        else:
            msgs = _db().get_messages(session_id, limit=8) or []
    except Exception:
        return "", ""
    return last_text(msgs)

