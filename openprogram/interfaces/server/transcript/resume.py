"""The read of a client that comes back: what changed in the turns it holds.

Every read and every update names a stamp: which record it is of, and up to
which change of it. A client that lost its connection sends the last one with
``load_session`` (``since``), the first and the last turn it holds, and how much
it has of each reply that was still written. It gets the turns from the first
changed one on, in the form of a first read. A row that is as the client has it
is named with ``same``; a reply that went on comes with ``kept`` and what
follows that. When this cannot be told, or would be more, it is a first read.

The rows of a turn are all named, so the client sees whether it has every one.
"""
from __future__ import annotations

from typing import Any, NamedTuple

from openprogram.state.store.session.reading.growth import TEXTS, changed_blocks, lost_any

from .open_reply import placed_blocks
from .reader import INITIAL_PAGE_BYTES, INITIAL_PAGE_TURNS, PAGE_TURNS, first_read, size_of, window_of
from .schema import Row, Turn, Window
from .status import is_open_status
from .turn_index import TranscriptView, _fold_parent, record_of
from .turns import TurnReader
from .view_extension import is_call

#: Stamps are milliseconds. A change is sent a moment after it is written, and what a client missed can have been
#: written shortly before the last one it got; asking for a change twice is harmless.
OVERLAP_MS = 5_000
#: What the rows around a row say of it. It can change without a write of the row.
AROUND = ("order", "steeringReplyId", "continuedBy", "continues", "coveredBy",
          "siblingIndex", "siblingTotal", "prevSiblingId", "nextSiblingId")


class Held(NamedTuple):
    """How much a client has of a reply that was still written. Lengths are in UTF-16 units, as a browser counts."""

    blocks: int         # how many blocks
    last: str           # the id of the last one
    text: int           # how much of its text, for text and thinking
    content: int        # and of the texts of the whole reply
    thinking: int


class Position(NamedTuple):
    """Where a client that comes back stands."""

    record: str
    stamp: int
    first: str                  # the first and the last turn it holds
    last: str
    replies: dict[str, Held]


def position_of(since: Any) -> Position:
    """``since`` of a ``load_session``; ``ValueError`` for anything else."""
    try:
        record, _, stamp = since["stamp"].partition(":")
        replies = {}
        for row_id, held in (since.get("replies") or {}).items():
            replies[row_id] = Held(*(held.get(name, "" if name == "last" else 0) for name in Held._fields))
            if not isinstance(held["last"], str) or any(type(count) is not int or count < 0
                                                        for count in replies[row_id]._replace(last=0)):
                raise ValueError("a held reply has a count that is none")
        found = Position(record, int(stamp), since["first"], since["last"], replies)
    except (AttributeError, KeyError, TypeError) as error:
        raise ValueError("this is no position") from error
    if not isinstance(found.first, str) or not isinstance(found.last, str):
        raise ValueError("a turn is named by its id")
    return found


def read_since(db: Any, view: TranscriptView, position: Position) -> tuple[list[Turn], Window, list[Turn]]:
    """The turns as they are, their window, and the turns as they are sent to a client that stands there."""
    with view.lock:
        found = _changed_turns(db, view, position)
        if found is None or (size := size_of(found[2])) > INITIAL_PAGE_BYTES:
            turns, window = first_read(db, view)
            if found is None or size_of(turns) <= size:
                return turns, window, turns
        return found


def _changed_turns(db: Any, view: TranscriptView, position: Position) -> tuple[list[Turn], Window, list[Turn]] | None:
    """None when the client does not hold a part of this branch, or too much is new."""
    first, last = view.positions.get(position.first), view.positions.get(position.last)
    total = len(view.turns)
    if (position.record != record_of(view) or position.stamp > view.stamp or first is None or last is None
            or last < first or total - 1 - last > INITIAL_PAGE_TURNS):
        return None
    after = position.stamp - OVERLAP_MS
    since = db.transcript_since(view.session_id, after)
    if since is None or db.read_index(view.session_id, lambda conversation: lost_any(conversation, after)) or any(row.get("covers_ids") is not None for row in since.rows):
        return None     # rows left the conversation, or a summary stands for some
    placed = _placed(db, view, since.rows)
    start = min([last, *placed.values()])
    if view.navigation and any(row["id"] not in view.positions and not is_call(row) for row in since.rows):
        # A message on another branch: the arrows that lead there may lead further.
        start = min([start, *(view.positions[row_id] for row_id in view.navigation if row_id in view.positions)])
    start = max(start, first)
    if total - start > PAGE_TURNS:
        return None
    entries = view.turns[start:]
    reader = TurnReader(db, view, entries)
    turns = [reader.project(entry) for entry in entries]
    sent: list[Turn] = []
    for at, turn in enumerate(turns, start):
        if at > last:
            sent.append(turn)
            continue
        changed = _changed_rows([row for row in since.rows if placed.get(row["id"]) == at], turn["rows"])
        rows = [_as_sent(db, view, row, changed, position, after) for row in turn["rows"]]
        sent.append({"id": turn["id"], "rows": rows})
    return turns, {**window_of(view, turns, start), "joins": True}, sent


def _placed(db: Any, view: TranscriptView, rows: list[dict]) -> dict[str, int]:
    """The turn each of these rows is shown in. A step of a function run is shown with what called it; the index has only the run."""
    callers = {row["id"]: _fold_parent(row) for row in rows}
    placed: dict[str, int] = {}
    for row in rows:
        at, seen = row["id"], set()
        while at and at not in view.positions and at not in seen:
            seen.add(at)
            if at not in callers:
                callers[at] = next((_fold_parent(found) for found in db.transcript_rows(view.session_id, [at], texts=False)), None)
            at = callers[at]
        if at in view.positions:
            placed[row["id"]] = view.positions[at]
    return placed


def _changed_rows(changed: list[dict], drawn: list[Row]) -> set[str]:
    """The drawn rows that some of these stored ones belong to: all, when it cannot be told."""
    ids = {row["id"] for row in drawn}
    found: set[str] = set()
    for row in changed:
        edges = {row.get("predecessor"), row.get("caller")} & ids
        if row["id"] in ids:
            found.add(row["id"])
        elif edges and (is_call(row) or row.get("function") == "attach"):
            found |= edges
        else:
            return ids
    return found


def _as_sent(db: Any, view: TranscriptView, row: Row, changed: set[str], position: Position, after: int) -> Row:
    row_id = row["id"]
    held = position.replies.get(row_id)
    if row_id not in changed and not is_open_status(row.get("status")) and held is None:
        return {"id": row_id, "same": True, **{name: row[name] for name in AROUND if name in row}}  # type: ignore[typeddict-item]
    if held is None:
        return row
    return _behind(row, held, *db.read_index(view.session_id, lambda conversation: changed_blocks(conversation, row_id, after))) or row


def _behind(row: Row, held: Held, replaced: int | None, calls: set[int]) -> Row | None:
    """A reply without what the client has of it. None when it does not go on from that. From its block ``replaced``
    on it is another one, and ``calls`` are the blocks of calls that changed."""
    blocks: list[Any] = row.get("blocks") or []
    if not 0 < held.blocks <= len(blocks):
        return None
    first = held.blocks - 1     # the last block the client has may have grown
    is_steer = held.last.startswith("steering:")
    if replaced is not None:
        first = min(first, sum(block["index"] < replaced for block in blocks))
        held = held._replace(text=0, content=0, thinking=0)
    if first == held.blocks - 1 and blocks[first]["id"] != held.last or is_steer and replaced is not None:
        return None
    if is_steer:                # it stands behind the text that still grows until the reply takes it
        first = max((at for at in range(first) if blocks[at]["type"] != "steering"), default=0)
    if first == 0 and not held.text:
        return None
    placed = placed_blocks(row)  # type: ignore[arg-type]
    rest = list(blocks[first:])
    kept: dict[str, Any] = {
        "blocks": first, "tools": sum(sent.tool is not None and sent.at < first for sent in placed),
        "changed": [{"index": sent.at, "block": sent.block, **({} if sent.tool is None else {"toolIndex": sent.tool_at, "tool": sent.tool})}
                    for sent in placed if sent.at < first and sent.block["index"] in calls],
    }
    if rest[0]["type"] in TEXTS and held.text:
        if (text := _from(rest[0]["text"], held.text)) is None:
            return None
        kept["text"] = held.text
        rest[0] = {**rest[0], "text": text}
    behind: dict[str, Any] = {**row, "blocks": rest, "kept": kept}
    if "tools" in row:
        behind["tools"] = row["tools"][kept["tools"]:]  # type: ignore[typeddict-item]
    if is_open_status(row.get("status")):       # a finished reply says its text anew
        for name, length in (("content", held.content), ("thinking", held.thinking)):
            if length:
                if (text := _from(behind.get(name) or "", length)) is None:
                    return None
                kept[name] = length
                behind[name] = text
    return behind  # type: ignore[return-value]


def _from(text: str, units: int) -> str | None:
    """``text`` without its first ``units``; None when it is shorter."""
    encoded = text.encode("utf-16-le", "surrogatepass")
    return encoded[2 * units:].decode("utf-16-le", "surrogatepass") if 2 * units <= len(encoded) else None
