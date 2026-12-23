"""Search over the messages of all conversations, in the index beside them (``catalog/search.py``).

A search asks for what changed to be indexed (``index_refresh``), waits for that a moment
and answers from the index as it is; the records then say of each candidate whether it
still matches. ``unindexed_count`` tells how many conversations the answer cannot include yet.
"""
from __future__ import annotations

from typing import Any, Callable, Collection, Iterable, Optional, TYPE_CHECKING

from openprogram.state.store.catalog.search import Hit

if TYPE_CHECKING:
    from ..session_store import SessionStore

Cancelled = Callable[[], bool]
_ROLES = {"llm": "assistant", "code": "tool"}


def search_messages(
    store: "SessionStore",
    query: str,
    *,
    session_id: Optional[str] = None,
    agent_id: Optional[str] = None,
    session_ids: Optional[Collection[str]] = None,
    include_archived: bool = True,
    limit: int = 50,
    offset: int = 0,
    cancelled: Optional[Cancelled] = None,
    refresh: bool = True,
) -> list[dict[str, Any]]:
    """Return the newest matching messages across sessions (or one session).

    Prompts the chat does not draw, scheduled runs, always-on check-ins and
    merged branches are left out. ``content`` is the text around the match.
    ``refresh`` false reads the index as it is.
    """
    if not (query or "").strip() or limit <= 0:
        return []
    if refresh:
        _bring_up_to_date(store, session_id)
    listed = _Listed(store, agent_id, session_ids, include_archived)
    found = store.get_search_index().find(
        query.strip(), conversation=session_id, accept=listed.accepts, limit=limit,
        offset=max(0, int(offset or 0)), cancelled=cancelled)
    return listed.rows(found.hits)


def search_sessions(
    store: "SessionStore",
    query: str,
    *,
    agent_id: Optional[str] = None,
    session_ids: Optional[Collection[str]] = None,
    include_archived: bool = True,
    cancelled: Optional[Cancelled] = None,
) -> list[dict[str, Any]]:
    """The best matching message of every matching session, newest first.

    What a person or the assistant said stands for the session before tool
    output does. All sessions are returned, so a caller can page over them.
    """
    if not (query or "").strip():
        return []
    _bring_up_to_date(store)
    listed = _Listed(store, agent_id, session_ids, include_archived)
    found = store.get_search_index().find_conversations(query.strip(), accept=listed.accepts, cancelled=cancelled)
    return listed.rows(found.hits)


def unindexed_count(
    store: "SessionStore",
    *,
    agent_id: Optional[str] = None,
    session_ids: Optional[Collection[str]] = None,
    include_archived: bool = True,
) -> int:
    """How many of the sessions searched have no messages in the index yet."""
    listed = store.list_sessions(agent_id=agent_id, limit=None, include_archived=include_archived)
    ids = [row["id"] for row in listed if session_ids is None or row["id"] in session_ids]
    return len(store.get_search_index().unindexed(ids))


class _Listed:
    """The conversations a search is about, each looked up in the list when a message of it is found.

    A deleted one has no row there, so its messages are not found while the index still holds them.
    """

    def __init__(self, store: "SessionStore", agent_id: Optional[str],
                 session_ids: Optional[Collection[str]], include_archived: bool) -> None:
        self._store = store
        self._agent = agent_id
        self._allowed = None if session_ids is None else frozenset(session_ids)
        self._archived = include_archived
        self._known: dict[str, Optional[dict[str, Any]]] = {}

    def _row(self, session_id: str) -> Optional[dict[str, Any]]:
        if self._allowed is not None and session_id not in self._allowed:
            return None
        row = self._store.listed_session(session_id)
        if row is None or (self._agent is not None and row.get("agent_id") != self._agent) or (
                row.get("archived") and not self._archived):
            return None
        return row

    def accepts(self, session_id: str) -> bool:
        if session_id not in self._known:
            self._known[session_id] = self._row(session_id)
        return self._known[session_id] is not None

    def rows(self, hits: Iterable[Hit]) -> list[dict[str, Any]]:
        found = []
        for hit in hits:
            row = self._known[hit.conversation] or {}
            found.append({
                "id": hit.id, "session_id": hit.conversation, "role": _ROLES.get(hit.role, hit.role),
                "content": hit.text, "match": [hit.start, hit.end], "timestamp": hit.created / 1000,
                "session_title": row.get("title") or "", "session_source": row.get("source") or "",
                "session_agent_id": row.get("agent_id") or "",
            })
        return found


def _bring_up_to_date(store: "SessionStore", session_id: Optional[str] = None) -> None:
    from .index_refresh import bring_up_to_date

    bring_up_to_date(store, session_id)
