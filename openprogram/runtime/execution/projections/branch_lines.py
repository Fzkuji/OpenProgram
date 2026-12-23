"""The messages of a branch in order, kept as the branch grows.

Activity asks on every event which runs are on a branch, which messages lead
to its head, and for one page of them. A line is walked whole once; a reply
appended after its last message adds that message. A branch checked out
further back on a line is a view of the line's first part, so switching
between branches walks only what they do not share with a line already known.

A line keeps the stamp it was read at and asks what changed since. It is walked
again when one of its messages stands elsewhere or is gone, when a withdrawn
message is back, and when a compaction summary joins it: what a summary covers
belongs to the branch, in the place the summary has.
"""
from __future__ import annotations

import threading
from bisect import insort
from collections import OrderedDict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from itertools import islice
from typing import Any, Protocol

from openprogram.state.store.session.nodes import ROLE_LLM, ROLE_USER, read_texts

LINES_KEPT = 32


def metadata_of(node: Any) -> Mapping[str, Any]:
    value = getattr(node, "metadata", None)
    return value if isinstance(value, Mapping) else {}


def number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def is_run_node(node: Any) -> bool:
    """A model's reply: one run of the branch."""
    if node.role != ROLE_LLM:
        return False
    metadata = metadata_of(node)
    return not (metadata.get("covers_ids") or metadata.get("structural")
                or metadata.get("function") == "attach")


def asked_for(index: Any, reply: Any) -> Any:
    """The user message a reply answers."""
    node = index.get(reply.predecessor) if reply.predecessor else None
    return node if node is not None and node.role == ROLE_USER else None


def text_of(value: Any) -> str:
    """The words of a message's content."""
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        return text_of(value.get("text") or value.get("content"))
    if isinstance(value, list):
        return "\n".join(part for part in map(text_of, value) if part)
    return ""


def asked_by(user: Any, reply: Any) -> str:
    """Who a run's message came from: ``you``, the ``schedule``, a ``check-in`` or ``none``."""
    if user is None:
        return "none"
    if "scheduler" in (metadata_of(user).get("source"), metadata_of(reply).get("source")):
        return "schedule"
    return "check-in" if text_of(user.output).startswith("Always-on") else "you"


class Anchors(Protocol):
    """Which executions each message of the conversation asked for."""

    def asked_for_by(self, message_id: str) -> Iterable[tuple[str, str | None]]:
        """Each execution the message asked for and the reply it writes."""

    def anchored_since(self, mark: Any) -> tuple[Any, Iterable[str] | None]:
        """A new mark, and the messages that asked for something since ``mark``;
        None when every message has to be asked about again."""


@dataclass(frozen=True, order=True)
class LineRun:
    """One reply of the line, in the order runs are listed."""

    when: float
    seq: int
    run_id: str = field(compare=False)
    at: int = field(compare=False)


class _Line:
    def __init__(self, index: Any, head: str | None):
        self.token = index.token
        #: The line is right for what was written up to this stamp; the newest node had the number ``last`` then.
        self.stamp, self.last, _changed, _gone = index.changed_since(_NOTHING_LATER)
        self.ids: list[str] = []
        self.position: dict[str, int] = {}
        self.runs: list[LineRun] = []
        #: How many runs the line has up to each message.
        self.runs_up_to: list[int] = []
        #: The user's own messages that were answered, with where the answer is.
        self.asks: list[tuple[int, str]] = []
        #: The first message from which the line is its messages one after another, with no summary among them.
        self.plain_from = 0
        self._when = 0.0
        # Executions a message of the line asked for whose reply is not on it.
        self._asked_up_to = 0
        self._mark: Any = None
        self._beside: dict[str, tuple[int, str | None]] = {}
        walked = _walk(index, head)[::-1] if head else []
        read_texts(node for node in walked if node.role == ROLE_USER)
        for node in walked:
            self.add(index, node)

    def follow(self, index: Any, stamp: int) -> bool:
        """Bring the line to ``stamp``, the conversation's; False when a message of it stands elsewhere now."""
        if self.token != index.token or stamp < self.stamp:
            return False
        if stamp == self.stamp:
            return True
        now, last, changed, gone = index.changed_since(self.stamp)
        if any(node_id in self.position for node_id in gone) or not all(self._still_there(index, node) for node in changed):
            return False
        self.stamp, self.last = now, last
        return True

    def _still_there(self, index: Any, node: Any) -> bool:
        at = self.position.get(node.id)
        if at is None:
            # A message that was withdrawn and is back may belong below one of the line, or into its summary.
            return node.role not in (ROLE_USER, ROLE_LLM) or node.seq > self.last
        if at < self.plain_from or metadata_of(node).get("covers_ids"):
            return False
        if at:
            return node.predecessor == self.ids[at - 1]
        return not node.predecessor or index.get(node.predecessor) is None

    def add(self, index: Any, node: Any) -> None:
        at = len(self.ids)
        self.ids.append(node.id)
        self.position[node.id] = at
        if metadata_of(node).get("covers_ids"):
            self.plain_from = at + 1
        run = is_run_node(node)
        if run:
            user = asked_for(index, node)
            self._when = ((number(user.created_at) if user is not None else None) or number(node.created_at)
                          or self._when)
            insort(self.runs, LineRun(self._when, node.seq, node.id, at))
            if asked_by(user, node) == "you":
                self.asks.append((at, user.id))
        self.runs_up_to.append((self.runs_up_to[-1] if at else 0) + run)

    def beside(self, anchors: Anchors, length: int) -> list[str]:
        """What the first ``length`` messages asked for whose reply is not one of them."""
        self._mark, again = anchors.anchored_since(self._mark)
        if again is None:
            self._beside.clear()
            self._asked_up_to, again = 0, ()
        position = self.position
        for message_id in (*again, *islice(self.ids, self._asked_up_to, None)):
            if message_id in position:
                for execution_id, reply_id in anchors.asked_for_by(message_id):
                    self._beside[execution_id] = (position[message_id], reply_id)
        self._asked_up_to = len(self.ids)
        # A reply right after its message, as nearly all are, is missing only from a branch that ends at the message.
        for key in [key for key, (at, reply) in self._beside.items() if position.get(reply, at + 2) <= at + 1]:
            del self._beside[key]
        found = [key for key, (at, reply) in self._beside.items() if at < length <= position.get(reply, length)]
        if length < len(self.ids):
            last = self.ids[length - 1]
            found.extend(key for key, reply in anchors.asked_for_by(last)
                         if key not in found and position.get(reply, length) >= length)
        return found


#: A stamp no write has: what changed since then is nothing, and only where the conversation stands is read.
_NOTHING_LATER = 1 << 62


def _walk(index: Any, head: str) -> list[Any]:
    """Head to root along the conversation edge, with what summaries covered."""
    walked: list[Any] = []
    seen: set[str] = set()
    cursor: str | None = head
    while cursor and cursor not in seen:
        node = index.get(cursor)
        if node is None:
            break
        seen.add(cursor)
        walked.append(node)
        covered = metadata_of(node).get("covers_ids")
        for covered_id in reversed(covered) if isinstance(covered, list) else ():
            covered_node = index.get(covered_id)
            if covered_node is not None and covered_id not in seen:
                seen.add(covered_id)
                walked.append(covered_node)
        cursor = node.predecessor
    return walked


class BranchView:
    """The branch ending at ``head``: the first ``length`` messages of a line."""

    def __init__(self, line: _Line, length: int):
        self._line = line
        self._length = length

    def __contains__(self, message_id: object) -> bool:
        at = self._line.position.get(message_id)  # type: ignore[call-overload]
        return at is not None and at < self._length

    @property
    def total(self) -> int:
        """How many runs it has."""
        return self._line.runs_up_to[self._length - 1] if self._length else 0

    @property
    def key(self) -> tuple:
        """Differs for two branches with different messages."""
        return id(self._line), self._length

    def newest_runs(self, count: int) -> list[LineRun]:
        with _lock:
            return list(islice((run for run in reversed(self._line.runs) if run.at < self._length), count))

    def last_messages(self, count: int) -> list[str]:
        return self._line.ids[max(0, self._length - count):self._length]

    def asks(self) -> list[str]:
        """The user's own messages on it that were answered, oldest first."""
        with _lock:
            return [message_id for at, message_id in self._line.asks if at < self._length]

    def beside(self, anchors: Anchors) -> list[str]:
        """The executions its messages asked for whose reply is not on it."""
        with _lock:
            return self._line.beside(anchors, self._length) if self._length else []


_lines: "OrderedDict[tuple[str, str], _Line]" = OrderedDict()
_lock = threading.RLock()


def branch_view(index: Any, session_id: str, head: str | None) -> BranchView:
    """The branch of ``session_id`` ending at ``head``; one with no messages for no head."""
    with _lock:
        return BranchView(*(_line_with(index, session_id, head) if head else (_Line(index, None), 0)))


def _line_with(index: Any, session_id: str, head: str) -> tuple[_Line, int]:
    known, stamp = [], index.stamp()
    for key, line in list(_lines.items()):
        if key[0] != session_id:
            continue
        if line.follow(index, stamp):
            known.append((key, line))
        else:
            del _lines[key]
    # Up from the head to the first message a known line goes through.
    added: list[Any] = []
    cursor: str | None = head
    while known and cursor and (node := index.get(cursor)) is not None and len(added) < _WALKED_APART:
        through = [(key, line) for key, line in known if cursor in line.position]
        if through and added and metadata_of(added[-1]).get("covers_ids"):
            break
        for key, line in through:
            length = line.position[cursor] + 1
            if length <= line.plain_from and length != len(line.ids):
                continue
            if not added:
                _lines.move_to_end(key)
                return line, length
            if length == len(line.ids):
                for later in reversed(added):
                    line.add(index, later)
                _lines[(session_id, head)] = _lines.pop(key)
                return line, len(line.ids)
        if through:
            break
        if metadata_of(node).get("covers_ids"):
            break
        added.append(node)
        cursor = node.predecessor
    line = _lines[(session_id, head)] = _Line(index, head)
    while len(_lines) > LINES_KEPT:
        _lines.popitem(last=False)
    return line, len(line.ids)


#: A head further than this from every known line gets a line of its own.
_WALKED_APART = 512
