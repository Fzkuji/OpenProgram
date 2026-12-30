"""What the model was sent for each round of a conversation, read from its record.

A round is one request and what the model answered to it. A reply without calls
has one, a reply that called tools has one more after each set of results. The
record holds the messages, the summaries and each change of how an earlier
result is read (``view``), so every past request can be put together again;
nothing is kept for it. What ``compaction.request`` shortened or left out of
one request to fit the window is not recorded, and is whole here.

The Context tab shows these. The request the provider gets next is built by
``session_dag.render``.
"""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator
from typing import Any, Optional

from openprogram.runtime.context.token_accounting.tokens import _text_tokens
from openprogram.state.store.record import Message
from openprogram.state.store.record.reading import json_cell
from openprogram.state.store.session.conversation import Conversation

#: Between the id of a reply and the part its round begins at.
_AT = "@"
#: What stands in a reply beside the answers of the model.
_NOT_SAID = frozenset({"view", "file", "steer", "note"})


def round_starts(db: sqlite3.Connection, n: int) -> list[int]:
    """The number of the first part of each round of a reply. A round that failed and was asked again is none."""
    starts: list[int] = []
    begins = True
    for idx, kind, attrs in db.execute("SELECT idx, type, attrs FROM part WHERE node=? ORDER BY idx", (n,)):
        if kind == "round":
            if not begins and (json_cell(attrs) or {}).get("failed"):
                starts.pop()
            begins = True
        elif kind not in _NOT_SAID and (begins or (json_cell(attrs) or {}).get("round_start")):
            starts.append(idx)
            begins = False
    return starts or [0]


def past_requests(conversation: Conversation, limit: int = 50) -> list[dict[str, Any]]:
    """The newest requests of a conversation on all its branches, the newest first, without what they held."""
    withdrawn = conversation.hidden

    def read(db: sqlite3.Connection) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        for n, id, model, created, attrs in db.execute(
                "SELECT n, id, name, created, attrs FROM node WHERE role='llm' AND kind IS NULL AND caller IS NULL "
                "AND hidden IS NULL AND status<>'purged' ORDER BY n DESC"):
            if id in withdrawn or (json_cell(attrs) or {}).get("function"):
                continue        # a card, not an answer of the model
            starts = round_starts(db, n)
            for place in range(len(starts), 0, -1):
                sent = db.execute(      # with the results of the calls before it
                    "SELECT max(c.ended) FROM part p JOIN node c ON c.n=p.ref WHERE p.node=? AND p.type='call' AND p.idx<?",
                    (n, starts[place - 1])).fetchone()[0]
                found.append({"id": f"{id}{_AT}{starts[place - 1]}", "head_node_id": id, "model": model or "",
                              "round": place, "rounds": len(starts), "created_at": (sent or created) / 1000})
                if len(found) == limit:
                    return found
        return found
    return conversation.ask(read)


def fork_groups(conversation: Conversation, replies: Iterable[str]) -> dict[str, str]:
    """Which of these replies lie behind the same fork of the conversation: a name they share.

    The fork is the nearest message above a reply with more than one next
    message. A reply with none above it has a name of its own.
    """
    def read(db: sqlite3.Connection) -> dict[str, str]:
        ids: dict[Optional[int], str] = {None: "ROOT"}
        before: dict[int, Optional[int]] = {}
        gone: set[int] = set()
        for n, id, predecessor, hidden in db.execute(
                "SELECT n, id, predecessor, hidden FROM node WHERE caller IS NULL AND kind IS NULL ORDER BY n"):
            ids[n], before[n] = id, predecessor
            if hidden is not None:
                gone.add(n)
        after: dict[Optional[int], list[int]] = {}
        for n in before.keys() - gone:
            while before[n] in gone:        # what follows a deleted message follows the one before it
                before[n] = before[before[n]]
            after.setdefault(before[n], []).append(n)
        forks = {at for at, next in after.items() if len(next) > 1 and sum(not _is_card(db, n) for n in next) > 1}
        number = {id: n for n, id in ids.items()}
        found: dict[Optional[int], Optional[str]] = {}
        groups: dict[str, str] = {}
        for reply in replies:
            walked: list[Optional[int]] = []
            at = number.get(reply)
            while at not in found and at is not None and before.get(at) not in forks:
                walked.append(at)
                at = before.get(at)
            if at not in found:
                found[at] = f"fork:{ids[before.get(at)]}" if at is not None else None
            found.update(dict.fromkeys(walked, found[at]))
            groups[reply] = found[at] or f"single:{reply}"
        return groups
    return conversation.ask(read)


def _is_card(db: sqlite3.Connection, n: int) -> bool:
    """Whether a node hangs beside the messages: the card of a sub-agent, not a next message."""
    return bool((json_cell(db.execute("SELECT attrs FROM node WHERE n=?", (n,)).fetchone()[0]) or {}).get("function"))


def request_items(conversation: Conversation, request_id: str) -> Optional[list[dict[str, Any]]]:
    """What a past request held, first to last: each message, each call with its result as the model read it then.
    None when there is no such request."""
    reply, at, start = request_id.rpartition(_AT)
    node = conversation.record.node(reply, bodies=False) if at and start.isdigit() else None
    if node is None or node.hidden is not None or reply in conversation.hidden:
        return None
    return [item for message in conversation.record.request(reply, until=int(start))
            for item in _items(message, asked=message.node.id == reply)]


def _items(message: Message, *, asked: bool) -> Iterator[dict[str, Any]]:
    """The items of a message; of the reply ``asked`` for only the parts there were."""
    node = message.node
    role = "summary" if node.kind == "summary" else "user" if node.role == "user" else "assistant"
    said: list[str] = []

    def item(source: str, role: str, state: str, text: str) -> dict[str, Any]:
        return {"source_node_id": source, "role": role, "state": state, "rendered": text, "tokens": _text_tokens(text)}

    def so_far() -> Iterator[dict[str, Any]]:
        if said:
            yield item(node.id, role, "summary" if role == "summary" else "full", "".join(said))
            said.clear()

    for part in message.parts:
        if part.type == "call" and part.node is not None:
            yield from so_far()
            state = part.view[0] if part.view is not None else "full"
            sent = _text(part.node.seen_input)
            yield item(part.node.id, "tool", state, f"{part.node.name or ''} {sent}\n{_text(part.seen)}".strip())
        elif part.type == "steer" and part.node is not None:
            yield from so_far()
            yield item(part.node.id, "user", "full", part.text or "")
        elif part.type == "text" and part.text:
            said.append(part.text)
    if not message.parts and not asked and node.output is not None:
        said.append(_text(node.output))
    yield from so_far()


def _text(value: Any) -> str:
    return "" if value is None else value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)


__all__ = ["fork_groups", "past_requests", "request_items", "round_starts"]
