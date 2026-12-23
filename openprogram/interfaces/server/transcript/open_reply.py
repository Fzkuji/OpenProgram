"""A reply that is still written, followed by what it gained.

The holders of a view have a running reply as it was last sent. What this keeps
of it is where its parts ended and which of them were unfinished, so the next
step reads the parts behind those and the calls that changed, not the reply:
one more call costs the same after 10 calls and after 1,800. Whatever moves
more than a block of the reply is left to a projection of its turn, and the
following starts again from that.
"""
from __future__ import annotations

import zlib
from bisect import bisect_left
from typing import Any, NamedTuple

from openprogram.host._platform.json_codec import dumps
from openprogram.state.messages.reply_text import opening_separator, passage_separator
from openprogram.state.store.record.packing import whole_pairs
from openprogram.state.store.session.nodes import WITHIN_CALL
from openprogram.state.store.session.reading.growth import TEXTS, UNSHOWN, Layout

from .blocks import AGENTIC_TOOL_NAMES, BlockIds, project_block
from .children import RUNTIME_CHILD_TOOLS, SPAWNING_TOOLS
from .rows import reply_fields

ITEM_LISTS = ("attachCards", "runtimeChildren", "callRoots")
_DRAWN_AS = {"call": "tool", "steer": "steering", "x.steering": "steering"}
_CUT_FIELDS = frozenset({"result", "truncated", "total_bytes", "message_id", "node_id"})


class Mark(NamedTuple):
    """A block as it was sent. ``whole`` differs with anything of it; ``said`` not with how much of its result went."""

    whole: int
    said: int
    size: int | None    # of a result, uncut; None for none
    cut: bool

    def says_the_same(self, other: "Mark") -> bool:
        """Whether a holder of the one needs the other. The limit on the results of one turn cuts older results as
        newer ones come: who has a result keeps it."""
        return self.whole == other.whole or (
            (self.cut or other.cut) and self.size is not None and (self.said, self.size) == (other.said, other.size))


def mark_of(block: dict) -> Mark:
    result = block.get("result")
    said = {key: value for key, value in block.items() if key not in _CUT_FIELDS}
    size = block.get("total_bytes") or (None if result is None else len(dumps(result)))
    return Mark(zlib.crc32(dumps(block)), zlib.crc32(dumps(said)), size, bool(block.get("truncated")))


class SentBlock(NamedTuple):
    """A block to send with its place among the reply's blocks, and for a call its entry of ``tools`` with the place of that."""

    at: int
    block: dict
    tool_at: int
    tool: dict | None


class Said(NamedTuple):
    """A text as holders have it."""

    length: int
    text: int
    citations: int

    def begins(self, block: dict) -> bool:
        """Whether the block goes on from that."""
        return hash(block["text"][:self.length]) == self.text and _citations_mark(block) == self.citations


class Passage(NamedTuple):
    """More text of a block, and what a text frame says of it (``turn_runtime/stream_tap.py``)."""

    at: int
    id: str
    type: str
    offset: int                     # in UTF-16 units, as a browser counts
    text: str
    separator: str                  # from the text before, when it opens a passage
    owner: dict[str, str]           # the task and step of the block
    said: "Said"                    # what holders have of the block then


class Gain(NamedTuple):
    blocks: list[SentBlock]
    texts: list[Passage]
    fields: dict[str, Any]      # of the reply itself, without what the rows around it add


class _Block(NamedTuple):
    says: tuple[str, Any, Any]      # type, tool, call id
    at: int                         # its place among the drawn ones; -1 when it is not drawn
    id: str | None
    tool_at: int
    text: int = 0                   # differs with its text, once that has ended


def placed_blocks(row: dict) -> list[SentBlock]:
    """The blocks of a projected reply that go out as items: all but its text, which has frames of its own."""
    tools = enumerate(row.get("tools") or [])       # the same calls in the same order (``blocks.project_blocks``)
    found = []
    for at, block in enumerate(row.get("blocks") or []):
        if block.get("type") == "tool" and block.get("tool") not in AGENTIC_TOOL_NAMES:
            found.append(SentBlock(at, block, *next(tools, (-1, None))))
        elif block.get("type") not in TEXTS:
            found.append(SentBlock(at, block, -1, None))
    return found


def _citations_mark(block: dict) -> int:
    return hash(repr(block.get("citations")))


def said_of(block: dict) -> Said:
    text = _whole(block["text"])
    return Said(len(text), hash(text), _citations_mark(block))


def said_texts(row: dict) -> dict[int, Said]:
    """The texts of a projected reply, by place, as they are told once the row is."""
    return {at: said_of(block) for at, block in enumerate(row.get("blocks") or []) if block.get("type") in TEXTS}


def passages_beyond(said: dict[int, Said], row: dict) -> list[Passage] | None:
    """What a projected reply says beyond what holders have of it. None when it does not go on from that."""
    blocks = row.get("blocks") or []
    texts = {at: block for at, block in enumerate(blocks) if block.get("type") in TEXTS}
    if said.keys() - texts.keys():
        return None
    found = []
    for at, block in texts.items():
        had = said.get(at)
        if block.get("citations") if had is None else not had.begins(block):
            return None
        whole, length = _whole(block["text"]), had.length if had is not None else 0
        if len(whole) > length:
            opens = not length and block["type"] == "text"
            found.append(Passage(at, block["id"], block["type"], _units(whole[:length]), whole[length:],
                                 opening_separator(blocks, at, whole) if opens else "", _owner(block), said_of(block)))
    return found


def _owner(block: dict) -> dict[str, str]:
    return {key: block[key] for key in ("task", "step") if key in block}


def _units(text: str) -> int:
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _text_mark(block: dict) -> int:
    return hash((block.get("text"), _citations_mark(block)))


def _whole(text: str) -> str:
    """``text`` without the half of a character that is still to come."""
    return text[:-1] if text and "\ud800" <= text[-1] <= "\udbff" else text


class OpenReply:
    """Where a running reply stood when its holders were last told of it."""

    def __init__(self, row: dict, layout: Layout) -> None:
        """Start from the row as it was sent; ``ValueError`` for one that is not simply its stored parts."""
        self.id: str = row["id"]
        self.stamp = layout.stamp
        self._ids = BlockIds()
        self._unshown = [idx for idx, type, _ref, _open in layout.parts if type in UNSHOWN]
        self._places = {ref: idx for idx, type, ref, _open in layout.parts if type == "call" and ref is not None}
        self._blocks: list[_Block] = []
        self._drawn = self._tools = 0
        self._texts: dict[int, str] = {}        # what holders have of the texts that were open, by part
        self._frame: int | None = None          # up to which piece of the stream that is; None for unknown
        self._last_text, self._last_text_at, self._interrupted = "", -1, False
        self.asked_by: str = row.get("calledBy") or self.id
        self._watched = {*SPAWNING_TOOLS, *RUNTIME_CHILD_TOOLS} | {root.get("name") for root in row.get("callRoots") or []}
        self._has_children = any(row.get(name) for name in ITEM_LISTS)
        self._end([(idx, open) for idx, _type, _ref, open in layout.parts])
        drawn = {block["index"]: block for block in row.get("blocks") or []}
        tools = {sent.block["index"]: sent.tool is not None for sent in placed_blocks(row)}
        shown = [type for _idx, type, _ref, _open in layout.parts if type not in UNSHOWN]
        if any(index not in range(len(shown)) for index in drawn):
            raise ValueError("the row has blocks its parts do not")
        parts = [idx for idx, type, _ref, _open in layout.parts if type not in UNSHOWN]
        still_open = {idx for idx, _type, _ref, open in layout.parts if open}
        for index, type in enumerate(shown):
            block = drawn.get(index)
            if block is None:
                if type in ("call", "steer"):
                    raise ValueError("a part of the reply is not drawn")
                self._blocks.append(_Block((type, None, None), -1, None, -1))
                continue
            if block["type"] != _DRAWN_AS.get(type, type) or (type != "call" and block["type"] == "tool"):
                raise ValueError("a block stands for another part")
            self._blocks.append(self._place(type, dict(block), tools.get(index, False)))
            if parts[index] in still_open:
                self._texts[parts[index]] = block["text"]

    def _end(self, parts: list[tuple[int, bool]]) -> None:
        self._count = parts[-1][0] + 1 if parts else 0
        self._from = next((idx for idx, open in parts if open), self._count)

    def _passage(self, idx: int, placed: _Block, text: str, owner: dict[str, str]) -> Passage | None:
        """What part ``idx`` has beyond what holders have of it; ``ValueError`` when it does not go on from that."""
        had, now = _whole(self._texts.get(idx, "")), _whole(text)
        if not now.startswith(had):
            raise ValueError("the text is another now")
        self._texts[idx] = text
        if placed.at == self._last_text_at:
            self._last_text = now[-1:]
        if len(now) == len(had):
            return None
        assert placed.id is not None
        opens = not had and placed.says[0] == "text"
        return Passage(placed.at, placed.id, placed.says[0], _units(had), now[len(had):], self._separator if opens else "", owner,
                       said_of({"text": text}))

    def more_text(self, db: Any, session_id: str) -> list[Passage] | None:
        """The text that arrived since at the parts that are open. None when more than that may have changed."""
        if self._frame is None:
            return None
        stamp, arrived = db.reply_live_text(session_id, self.id, self._frame)
        if stamp != self.stamp:
            return None
        texts: list[Passage] = []
        blocks = {idx: self._blocks[idx - bisect_left(self._unshown, idx)] for idx in arrived if idx in self._texts}
        if len(blocks) < len(arrived) or any(placed.at < 0 for placed in blocks.values()):
            return None         # the first text of a block, which that draws
        for idx, (text, frame) in arrived.items():
            placed = blocks[idx]
            if (passage := self._passage(idx, placed, whole_pairs(self._texts[idx] + text), {})) is not None:
                texts.append(passage)
            self._frame = max(self._frame, frame)
        return texts

    def _place(self, type: str, block: dict, in_tools: bool) -> _Block:
        block.pop("id", None)
        self._ids.name(block)
        placed = _Block((type, block.get("tool"), block.get("tool_call_id")), self._drawn, block["id"],
                        self._tools if in_tools else -1, _text_mark(block))
        # What goes between the text before and a passage that opens here (``state/messages/reply_text.py``).
        if type == "text":
            self._separator = passage_separator(self._last_text, block["text"]) if self._interrupted else ""
            self._last_text, self._last_text_at, self._interrupted = block["text"][-1:], self._drawn, False
        else:
            self._interrupted = True
        self._drawn += 1
        self._tools += in_tools
        return placed

    def concerns(self, row: dict) -> bool:
        """Whether a changed row is this reply, or a call of it that is drawn as a block and nothing else."""
        return row["id"] == self.id or (
            row.get("role") == "tool" and row.get("caller") == self.id and not row.get(WITHIN_CALL) and not self._is_watched(row.get("function")))

    def _is_watched(self, tool: Any) -> bool:
        return self._has_children and tool in self._watched

    def gain(self, db: Any, session_id: str, *, streamed: bool) -> Gain | None:
        """What it gained since. None when its turn has to be projected; the reply cannot be followed further then.
        Of one ``streamed`` by its own turn, holders have the texts from there."""
        from openprogram.interfaces.server.websocket_actions.session.tool_output import bounded_block

        found = db.reply_growth(session_id, self.id, self.stamp, self._from, self._places)
        if found is None or found.beside or found.count < self._count:
            return None
        sent: list[SentBlock] = []
        texts: list[Passage] = []
        for piece in found.pieces:
            if piece.type in UNSHOWN:
                if piece.idx >= self._count:
                    self._unshown.append(piece.idx)
                elif piece.idx not in self._unshown:
                    return None
                continue
            index = piece.idx - bisect_left(self._unshown, piece.idx)
            before = self._blocks[index] if index < len(self._blocks) else None
            if piece.type in ("steer", "x.steering"):
                if before is None or before.says[0] != piece.type:
                    return None     # the message it stands for is a row of the turn
                continue
            block, tool = project_block(self.id, index, bounded_block(piece.block, self.id))
            says = (piece.type, *((block.get("tool"), block.get("tool_call_id")) if block is not None else (None, None)))
            if block is None:
                if before is None:
                    self._blocks.append(_Block(says, -1, None, -1))
                elif before.at >= 0 or before.says != says:
                    return None
                continue
            if block["type"] == "tool" and (piece.type != "call" or self._is_watched(block["tool"])):
                return None
            if before is not None and before.at >= 0:
                if before.says != says or (before.tool_at >= 0) != (tool is not None):
                    return None
                placed = before
            elif before is not None and (before.says[0] != piece.type or any(later.at >= 0 for later in self._blocks[index:])):
                return None
            else:
                placed = self._place(piece.type, dict(block), tool is not None)
                self._blocks[index:index + 1] = [placed]
            if block["type"] == "tool":
                sent.append(SentBlock(placed.at, {**block, "id": placed.id}, placed.tool_at, tool))
            elif placed is before and piece.idx not in self._texts:
                if placed.text != _text_mark(block):
                    return None
            elif piece.type in TEXTS:
                if not streamed and block.get("citations"):
                    return None     # no text frame carries them
                try:
                    passage = self._passage(piece.idx, placed, block["text"], _owner(block))
                except ValueError:
                    return None
                if passage is not None:
                    texts.append(passage)
                self._blocks[index] = placed._replace(text=_text_mark(block))
        self._places.update((piece.ref, piece.idx) for piece in found.pieces if piece.type == "call" and piece.ref is not None)
        self._end([*((piece.idx, piece.open) for piece in found.pieces), (found.count - 1, False)])
        self._texts = {piece.idx: self._texts.get(piece.idx, "") for piece in found.pieces if piece.open}
        self._frame, self.stamp = found.frame, found.stamp
        return Gain(sent, texts, reply_fields(found.row))
