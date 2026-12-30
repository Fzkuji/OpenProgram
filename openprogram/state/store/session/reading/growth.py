"""What a conversation and a running reply gained since a stamp, for who shows them.

A view of the transcript keeps a stamp and asks for the nodes changed after it.
Of a reply that is still written it keeps where its parts ended and asks for
those behind, those that were not finished, and the calls that changed: one more
call costs the same in a reply of 10 calls and of 1,800.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any, NamedTuple

from openprogram.state.store.record import reading

from .._message_adapter import _node_to_outline
from ..nodes import ROLE_LLM
from ..record_form import block_from, facts_beside, state_of_part
from ..unread import UNREAD

if TYPE_CHECKING:
    from ..conversation import Conversation

#: Parts no client shows. A block is numbered without them.
UNSHOWN = frozenset({"round", "view", "file", "note"})
TEXTS = frozenset({"text", "thinking"})


class Since(NamedTuple):
    """The rows of a conversation changed after a stamp, in their order, with their texts unread."""

    token: str                      # which record the stamp is of
    stamp: int                      # ask from here the next time
    head_id: str | None
    last: int                       # the number of the newest node
    rows: list[dict[str, Any]]
    numbers: dict[str, int]         # of these rows
    gone: list[str]                 # changed nodes that are no part of the conversation, or no longer


class Layout(NamedTuple):
    """The parts of a running reply without their content."""

    stamp: int
    parts: list[tuple[int, str, int | None, bool]]      # number, type, the node it stands for, whether it is open


class Piece(NamedTuple):
    """A part of a running reply."""

    idx: int
    type: str
    ref: int | None
    open: bool
    block: dict[str, Any]           # with the state of its call


class Growth(NamedTuple):
    stamp: int
    row: dict[str, Any]             # the reply without its texts and blocks
    count: int                      # how many parts it has
    pieces: list[Piece]
    beside: list[str]               # changed nodes under the reply that no part of it stands for
    frame: int                      # the last piece of its streamed text, or -1


def layouts(conversation: "Conversation", ids: Iterable[str]) -> dict[str, Layout]:
    """The parts of those of these nodes that are replies still being written in parts."""
    wanted = [id for id in ids if isinstance(id, str)]

    def read(db: Any) -> dict[str, Layout]:
        found = {}
        for piece in reading.in_pieces(wanted, 500):        # type: ignore[arg-type]
            for n, id, attrs in db.execute(
                    f"SELECT n, id, attrs FROM node WHERE id IN ({','.join('?' * len(piece))}) "
                    f"AND role='{ROLE_LLM}' AND ended IS NULL AND hidden IS NULL", piece).fetchall():
                if "plain" in ((reading.json_cell(attrs) or {}).get("form") or {}):
                    continue
                parts = [(idx, type, ref, form == "open") for idx, type, ref, form in db.execute(
                    "SELECT idx, type, ref, form FROM part WHERE node=? ORDER BY idx", (n,))]
                found[id] = Layout(conversation._newest_stamp(db), parts)
        return found
    return conversation.ask(read) if wanted else {}


def growth(conversation: "Conversation", id: str, stamp: int, start: int, places: Mapping[int, int]) -> Growth | None:
    """A running reply since ``stamp``: its parts from number ``start`` on, and the earlier ones that are others now.

    ``places`` says which part stands for which call, for the calls that changed.
    None when the reply is over, gone, or not written in parts.
    """
    def read(db: Any) -> tuple[Any, ...] | None:
        node = reading.node_by_id(db, id)
        if node is None or not node.open or node.role != ROLE_LLM or node.hidden is not None \
                or "plain" in (node.attrs.get("form") or {}):
            return None
        replaced = reading.replaced_since(node.attrs, stamp)
        first = start if replaced is None else min(start, replaced)
        called = db.execute("SELECT n, id, name FROM node INDEXED BY node_changed WHERE changed>? AND caller=?",
                            (stamp, node.n)).fetchall()
        files = conversation.record.files
        parts = reading.parts(db, files, node, after=first - 1, with_bodies=True)
        stand = {part.node.n for part in parts if part.node is not None}
        for idx in sorted({places[n] for n, _id, _name in called if n in places and n not in stand and places[n] < first}):
            parts += reading.parts(db, files, node, after=idx - 1, before=idx + 1, with_bodies=True)
        count = db.execute("SELECT coalesce(max(idx) + 1, 0) FROM part WHERE node=?", (node.n,)).fetchone()[0]
        beside = [id for n, id, name in called if n not in places and n not in stand and not (name or "").startswith("context/")]
        frame = db.execute("SELECT coalesce(max(frame), -1) FROM stream WHERE node=? AND idx>=0", (node.n,)).fetchone()[0]
        return conversation._newest_stamp(db), node.attrs, count, parts, beside, frame
    found = conversation.ask(read)
    node = conversation.get(id) if found is not None else None
    if found is None or node is None:
        return None
    now, attrs, count, parts, beside, frame = found
    row = {key: value for key, value in dict.items(_node_to_outline(node, conversation.session_id, askable=False))
           if value is not UNREAD and key != "blocks"}
    pieces = [Piece(part.idx, part.type, part.node.n if part.node is not None else None, part.open,
                    {} if part.type in UNSHOWN else {**block_from(part), **(state_of_part(part) or {})})
              for part in sorted(parts, key=lambda part: part.idx)]
    return Growth(now, {**row, **facts_beside(attrs, parts)}, count, pieces, beside, frame)


def changed_blocks(conversation: "Conversation", id: str, stamp: int) -> tuple[int | None, set[int]]:
    """Since ``stamp``: the first block of a reply that is another one, None for none; and those of calls that changed."""
    def read(db: Any) -> tuple[int | None, set[int]]:
        node = reading.node_by_id(db, id)
        if node is None:
            return 0, set()
        replaced = reading.replaced_since(node.attrs, stamp)
        parts = [(idx, changed) for idx, type, changed in db.execute(
            "SELECT p.idx, p.type, c.changed FROM part p LEFT JOIN node c ON p.type='call' AND c.n=p.ref WHERE p.node=? ORDER BY p.idx",
            (node.n,)) if type not in UNSHOWN]
        return (None if replaced is None else sum(idx < replaced for idx, _changed in parts),
                {at for at, (_idx, changed) in enumerate(parts) if changed is not None and changed > stamp})
    return conversation.ask(read)


def lost_any(conversation: "Conversation", stamp: int) -> bool:
    """Whether nodes were withdrawn or deleted after ``stamp``."""
    return conversation.ask(lambda db: db.execute(
        "SELECT 1 FROM node INDEXED BY node_changed WHERE changed>? AND hidden IS NOT NULL LIMIT 1", (stamp,)).fetchone()) is not None


def live_text(conversation: "Conversation", id: str, after: int) -> tuple[int, dict[int, tuple[str, int]]]:
    """The stamp of the conversation, and the text that arrived at a running reply behind piece ``after``, by part,
    each with the number of its last piece."""
    def read(db: Any) -> tuple[int, dict[int, tuple[str, int]]]:
        n = db.execute("SELECT n FROM node WHERE id=?", (id,)).fetchone()
        return conversation._newest_stamp(db), {
            idx: text for idx, text in (reading.streamed(db, n[0], after) if n is not None else {}).items() if idx >= 0}
    return conversation.ask(read)
