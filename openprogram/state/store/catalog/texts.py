"""What of a conversation a search finds: the texts of a node, and which nodes a person gets to see.

Read from a record, inside one read. The index is filled with it, and each
candidate of a search is judged with it again, so what was withdrawn, merged
or purged since is not found.
"""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Container, Iterator
from typing import Any

from openprogram.state.store.record import reading
from openprogram.state.store.record.files import Files
from openprogram.state.store.record.nodes import Node
from openprogram.state.store.record.schema import OUTPUT, SEEN_OUTPUT, SIDES

# ``openprogram.runtime.permissions.identity.CHECK_IN_SPEAKER``; state does not import runtime.
CHECK_IN_SPEAKER = "runtime/always_on"
#: Of one call, this many characters are indexed.
LONGEST = 4_000_000

_UP = ("WITH RECURSIVE up(n) AS (SELECT value FROM json_each(?) UNION "
       "SELECT node.predecessor FROM up JOIN node ON node.n=up.n WHERE node.predecessor IS NOT NULL) SELECT n FROM up")


# -- which nodes ---------------------------------------------------------------


def is_drawn(node: Node) -> bool:
    """Whether a view of the conversation shows the node itself: not a prompt or a note of the runtime."""
    name = node.name or ""
    return (node.attrs.get("display") not in ("runtime", "root") and not node.attrs.get("structural")
            and (not name.startswith("context/") or name == "context/summary"))


def is_typed(node: Node) -> bool:
    """Whether a person wrote it, so that what follows is their line of the conversation."""
    return (node.role == "user" and node.attrs.get("display") != "runtime"
            and node.attrs.get("speaker_kind") != "runtime")


def is_automatic(node: Node) -> bool:
    """The prompt of a scheduled run or of an always-on check-in."""
    return node.attrs.get("source") == "scheduler" or node.attrs.get("speaker_id") == CHECK_IN_SPEAKER


class Lines:
    """Which nodes stand on a line of the conversation that a person sees.

    Left out are automatic runs from their prompt on, finished or not, and
    what is only on a merged branch. Where a person wrote on such a line, that
    message and what follows are an ordinary conversation.
    """

    def __init__(self, db: sqlite3.Connection) -> None:
        self._db = db
        self._automatic: dict[int, bool] = {}
        self._left_out: dict[int, bool] = {}
        self._merged: set[int] | None = None

    def shows(self, node: Node) -> bool:
        if node.hidden is not None or node.status == "purged" or not is_drawn(node):
            return False
        if self._merged is None:
            self._merged = self._only_merged()
        return not self._leads_to(node.n, self._merged, self._left_out)

    def is_automatic(self, n: int) -> bool:
        """Whether it belongs to an automatic run. This never changes, so such a node is not indexed at all."""
        return self._leads_to(n, frozenset(), self._automatic)

    def _leads_to(self, n: int, left_out: Container[int], known: dict[int, bool]) -> bool:
        """Whether the calls and messages above ``n``, up to one a person wrote, hold one that is left out."""
        if n in known:
            return known[n]
        seen: set[int] = set()
        todo = [n]
        while todo:
            at = todo.pop()
            if at in seen or known.get(at) is False:
                continue
            seen.add(at)
            node = reading.node_by_n(self._db, at)
            if node is None:
                continue
            if at in left_out or known.get(at) or is_automatic(node):
                known[n] = True
                return True
            todo += [edge for edge in (node.caller, None if is_typed(node) else node.predecessor) if edge is not None]
        known.update(dict.fromkeys(seen, False))
        return False

    def _only_merged(self) -> set[int]:
        branches = reading.items(self._db, "branch")
        merged = [facts["head"] for facts in branches.values() if facts.get("merged_into") and facts.get("head")]
        merged = [head for head in merged if not self.is_automatic(head)]
        if not merged:
            return set()
        # The branch the conversation is on counts even when it was merged.
        on = reading.item(self._db, "field", "branch") or "main"
        others = [facts["head"] for name, facts in branches.items()
                  if facts.get("head") and (name == on or not facts.get("merged_into"))]
        others = [head for head in others if not self.is_automatic(head)]
        return self._up_from(merged) - self._up_from(others)

    def _up_from(self, heads: list[int]) -> set[int]:
        return {n for n, in self._db.execute(_UP, (json.dumps(heads),))}


# -- which texts ---------------------------------------------------------------


def said(db: sqlite3.Connection, files: Files, n: int, after: int = -1) -> tuple[list[tuple[int, str]], int]:
    """What a message says behind part ``after``, by part, and up to which part that is.

    A part that is still written is read once it is finished, and so is
    everything behind it.
    """
    found: list[tuple[int, str]] = []
    for idx, type, form, text in db.execute(
            "SELECT idx, type, form, text FROM part WHERE node=? AND idx>? ORDER BY idx", (n, after)):
        if form == "open":
            break
        after = idx
        # The text of a part an extension made is shown where the extension is not installed.
        if form is not None and (type == "text" or type.startswith("x.")):
            found.append((idx, files.value(form, text)))
    return found, after


def sides(db: sqlite3.Connection, n: int, *, message: bool = False) -> int:
    """Which bodies :func:`bodies` reads, one bit for each side."""
    return sum(1 << side for side, in db.execute(
        "SELECT id - ?1 FROM body WHERE id BETWEEN ?1 AND ?1 + ?2", (n * SIDES, SEEN_OUTPUT))
        if not message or side in (OUTPUT, SEEN_OUTPUT))


def bodies(db: sqlite3.Connection, files: Files, n: int, *, message: bool = False, as_json: bool = False
           ) -> Iterator[str]:
    """What went into a call and came out of it, as the program and as the model saw it; each text once.

    Of a ``message`` only what came out: the text of a reply that is not the sum of its parts.

    A result that is more than text is given by its texts, and ``as_json`` also in the form a view shows.
    """
    seen: set[str] = set()
    for side, form, data in db.execute(
            "SELECT id - ?1, form, data FROM body WHERE id BETWEEN ?1 AND ?1 + ?2", (n * SIDES, SEEN_OUTPUT)):
        value = files.value(form, data)
        keys = side in (OUTPUT, SEEN_OUTPUT)    # those of an input are the parameters of its tool
        if message and not keys:
            continue
        for text in [value] if isinstance(value, str) else [told(value, keys), *(
                [json.dumps(value, ensure_ascii=False)] if as_json and keys else [])]:
            if text not in seen:
                seen.add(text)
                yield text


def told(value: Any, keys: bool = True) -> str:
    """The texts in a value, one to a line, so that a word after an escaped line break is a word of its own."""
    lines: list[str] = []

    def add(value: Any, name: str) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                add(item, f"{key}: " if keys else "")
        elif isinstance(value, list):
            for item in value:
                add(item, name)
        else:
            lines.append(name + (value if isinstance(value, str) else json.dumps(value)))
    add(value, "")
    return "\n".join(lines)


def said_whole(db: sqlite3.Connection, files: Files, n: int) -> Iterator[str]:
    """What a message says: each part by itself, and then all of them, for a pattern that spans several."""
    texts = [text for _idx, text in said(db, files, n)[0]]
    texts += bodies(db, files, n, message=True, as_json=True)
    yield from texts
    if len(texts) > 1:
        yield "\n\n".join(texts)


__all__ = ["LONGEST", "Lines", "bodies", "is_drawn", "is_typed", "said", "said_whole", "sides"]
