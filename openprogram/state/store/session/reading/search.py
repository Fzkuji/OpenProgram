"""Cross-session message search over the index in ``search_index.py``.

A search asks for what changed to be indexed (``index_refresh``), waits for that a moment
and answers from the index as it is. It opens no conversation. ``unindexed_count`` tells how
many conversations the answer cannot include yet.
"""
from __future__ import annotations

import json
from typing import Any, Collection, Optional, TYPE_CHECKING

from .search_index import Cancelled, session_filter

if TYPE_CHECKING:
    from ..session_store import SessionStore

# ``openprogram.runtime.permissions.identity.CHECK_IN_SPEAKER``; state does not import runtime.
_CHECK_IN_SPEAKER = "runtime/always_on"


def _visible_searchable_rows(store: "SessionStore", session_id: str) -> list[dict[str, Any]]:
    """Return user-visible messages for ``session_id`` with pre-extracted text."""
    rows = store.get_messages(session_id)
    if not rows:
        return []
    hidden = _hidden_branch_nodes(store, session_id, rows)
    out: list[dict[str, Any]] = []
    for row in rows:
        if row.get("display") == "runtime" or row.get("id") in hidden:
            continue
        txt = _text_of(row)
        if not txt:
            continue
        item = dict(row)
        item["_search_text"] = txt
        out.append(item)
    return out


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
    merged branches are left out. ``refresh`` false reads the index as it is.
    """
    q = (query or "").strip()
    if not q or limit <= 0:
        return []
    if refresh:
        _bring_up_to_date(store, session_id)
    start = max(0, int(offset or 0))
    hits = store.get_search_index().query_index(
        store,
        q,
        session_id=session_id,
        agent_id=agent_id,
        session_ids=session_ids,
        include_archived=include_archived,
        limit=start + limit,
        cancelled=cancelled,
    )
    return hits[start:]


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
    q = (query or "").strip()
    if not q:
        return []
    _bring_up_to_date(store)
    accept = session_filter(
        store, agent_id=agent_id, session_ids=session_ids, include_archived=include_archived)
    return store.get_search_index().query_sessions(q, accept, cancelled=cancelled)


def unindexed_count(
    store: "SessionStore",
    *,
    agent_id: Optional[str] = None,
    session_ids: Optional[Collection[str]] = None,
    include_archived: bool = True,
) -> int:
    """How many of the sessions searched have no messages in the index yet."""
    listed = store.list_sessions(agent_id=agent_id, limit=None, include_archived=include_archived)
    return sum(session_ids is None or sid in session_ids
               for sid in store.get_search_index().unindexed(listed))


def _bring_up_to_date(store: "SessionStore", session_id: Optional[str] = None) -> None:
    from .index_refresh import bring_up_to_date

    bring_up_to_date(store, session_id)


def _text_of(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    return "" if content is None else json.dumps(content, ensure_ascii=False, default=str)


def _automatic_prompt(row: dict[str, Any]) -> bool:
    """The prompt of a scheduled run or an always-on check-in."""
    return row.get("source") == "scheduler" or row.get("speaker_id") == _CHECK_IN_SPEAKER


def _typed_message(row: dict[str, Any]) -> bool:
    return row.get("role") == "user" and row.get("display") != "runtime" and row.get("speaker_kind") != "runtime"


def _hidden_branch_nodes(store: "SessionStore", session_id: str, rows: list[dict[str, Any]]) -> set[Any]:
    """Nodes of automatic runs, and nodes only on a merged branch.

    A check-in or scheduled run is hidden from its own prompt on, finished or
    not, so it says nothing about the line it left. Where a person replied on
    such a branch, that reply and what follows are an ordinary chat.
    """
    by_id = {row.get("id"): row for row in rows}

    def ancestors(tips: Any) -> set[Any]:
        seen: set[Any] = set()
        stack = list(tips)
        while stack:
            node_id = stack.pop()
            if node_id in by_id and node_id not in seen:
                seen.add(node_id)
                stack.append(by_id[node_id].get("predecessor"))
        return seen

    def spread(nodes: set[Any]) -> set[Any]:
        for row in rows:  # The log is in write order: a parent comes before its children.
            if (_automatic_prompt(row) or row.get("caller") in nodes
                    or (row.get("predecessor") in nodes and not _typed_message(row))):
                nodes.add(row.get("id"))
        return nodes

    hidden = spread(set())
    merged = store.merged_heads(session_id) - hidden
    if not merged:
        return hidden
    # The line the conversation is on counts even when a merged branch is its tip.
    head = (store.get_session(session_id) or {}).get("head_id")
    tips = {branch["head_msg_id"] for branch in store.list_branches(session_id)} | {head}
    return spread(hidden | (ancestors(merged) - ancestors(tips - hidden)))
