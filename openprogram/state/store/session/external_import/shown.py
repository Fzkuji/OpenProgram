"""A turn of another agent as it is written here, and how far a conversation is written.

Credentials are taken out of a turn, its calls get the names of OpenProgram's
own tools, and what a call was given is kept as JSON text. :class:`Shown` does
that for each block once and is kept with the turn, so a turn that is read as
it grows costs only what was added to it.

What a conversation of another agent is followed by is its position, a few
values in its record (space ``source``), written in the transaction that writes
what they stand for:

* ``turns``: how many turns of the source were taken in,
* ``before``: what tells the turns before the last of them from any others,
* ``turn``: the fingerprint of the last one,
* ``blocks``, ``waiting``: how many blocks of its reply are written, and which
  of them are calls whose result has not come,
* ``digest``: what tells its message and those blocks from any others.

:func:`since` answers from a position what a source has beside it. The digest
is a sum over the blocks, so it is known for any earlier state of a reply
without reading the reply again.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, Optional

from openprogram.state.authority import unwrap_owner_input

from .model import CODEX, ExternalSession, ToolBlock, Turn
from .sanitize import ENVELOPE_TITLE, remove_secret_values
from .timeparse import fallback_title
from .tool_names import named_call

#: Raised when a turn is shown in another way than before (``sanitize``, ``tool_names``): each
#: conversation that is read again after that is compared turn by turn, and corrected.
RULES = 1

_SIZE = 16
_WHOLE = 1 << (8 * _SIZE)


def _hash(*values: Any) -> bytes:
    said = hashlib.blake2b(digest_size=_SIZE)
    for value in values:
        piece = value if isinstance(value, bytes) else str(value).encode("utf-8", "surrogatepass")
        said.update(b"%d:" % len(piece))
        said.update(piece)
    return said.digest()


def _number(*values: Any) -> int:
    return int.from_bytes(_hash(*values), "big")


def json_text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)


class Shown:
    """The blocks of a turn as they are written here: plain JSON values, with what was given to a
    call as JSON text."""

    __slots__ = ("agent", "turn", "text", "blocks", "waiting", "total", "_marks", "_results")

    def __init__(self, agent: str, turn: Turn) -> None:
        self.agent, self.turn = agent, turn
        # A message OpenProgram once sent in its speaker envelope shows as typed.
        self.text: str = remove_secret_values(unwrap_owner_input(turn.user_text))
        self.blocks: list[dict[str, Any]] = []
        self.waiting: set[int] = set()
        self.total = _number("message", turn.fingerprint(), turn.message_id, self.text, *(
            _hash(data, mime, place) for data, mime, place in turn.images))
        self._marks: list[int] = []
        self._results: dict[int, int] = {}
        self.follow()

    def follow(self) -> None:
        """Take in what was added to the turn since."""
        read = self.turn.blocks
        for at in sorted(self.waiting):
            if read[at].result is not None:
                shown = self._call(read[at])
                self.blocks[at].update(result=shown["result"], is_error=shown["is_error"])
                self._answered(at)
        for at in range(len(self.blocks), len(read)):
            block = read[at]
            if isinstance(block, ToolBlock):
                shown = self._call(block)
                mark = _number(at, "call", shown["call_id"], shown["name"], shown["input"])
                self.blocks.append(shown)
                self.waiting.add(at)
            else:
                text = str(remove_secret_values(str(block.get("text") or "")))
                if at and block["type"] == "text" == self.blocks[at - 1]["type"]:
                    text = "\n\n" + text        # two passages, which stay apart
                shown = {"type": block["type"], "text": text}
                mark = _number(at, shown["type"], text)
                self.blocks.append(shown)
            self._marks.append(mark)
            self.total = (self.total + mark) % _WHOLE
            if shown.get("result") is not None:
                self._answered(at)

    def _call(self, block: ToolBlock) -> dict[str, Any]:
        name, given, result = named_call(self.agent, block.name, remove_secret_values(_plain(block.arguments)),
                                         None if block.result is None else remove_secret_values(json_text(block.result)))
        return {"type": "tool", "call_id": block.call_id, "name": name, "input": json_text(given), "result": result,
                "is_error": bool(block.is_error), "timestamp": block.timestamp}

    def _answered(self, at: int) -> None:
        self.waiting.discard(at)
        block = self.blocks[at]
        mark = self._results[at] = _number(at, "result", block["is_error"], block["result"])
        self.total = (self.total + mark) % _WHOLE

    def digest(self) -> str:
        return f"{self.total:032x}"

    def beside(self, blocks: int, waiting: list[int], digest: str) -> Optional[list[int]]:
        """The calls among ``waiting`` that have their result now, when the first ``blocks`` of this
        turn were ``digest`` while the calls ``waiting`` had none; else None."""
        if blocks > len(self.blocks):
            return None
        late = [at for at in waiting if at in self._results]
        added = sum(self._marks[blocks:]) + sum(self._results[at] for at in late) + sum(
            self._results[at] for at in range(blocks, len(self.blocks)) if at in self._results)
        return late if f"{(self.total - added) % _WHOLE:032x}" == digest else None


def shown(agent: str, turn: Turn) -> Shown:
    """``turn`` as it is written here, up to date with what was read of it."""
    if turn.shown is None:
        turn.shown = Shown(agent, turn)
    else:
        turn.shown.follow()
    return turn.shown


def _plain(value: Any) -> Any:
    """``value`` as JSON has it: ``remove_secret_values`` looks into strings, dicts and lists only."""
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value if value is None or isinstance(value, (str, bool, int, float)) else str(value)


def mark_of(turn: Turn) -> bytes:
    """What tells a turn as it was read from any other. Known once; a parser that changes an
    earlier turn puts it back to None."""
    if turn.mark is None:
        turn.mark = _hash(turn.fingerprint(), turn.user_text, turn.message_id, len(turn.images), *(
            piece for data, mime, place in turn.images for piece in (data, mime, place)), *(
            _hash(block.call_id, block.name, json.dumps(block.arguments, ensure_ascii=False, default=str),
                  block.result, block.is_error) if isinstance(block, ToolBlock)
            else _hash(block.get("type"), block.get("text")) for block in turn.blocks))
    return turn.mark


def before(session: ExternalSession, at: int) -> bytes:
    """What tells the turns before ``session.turns[at]`` from any others, those that were let go too."""
    chain = session.chain
    if not chain:
        chain.append(_hash("rules", RULES))
    while len(chain) <= at:
        chain.append(_hash(chain[-1], mark_of(session.turns[len(chain) - 1])))
    return chain[at]


@dataclass
class NewTurn:
    """A turn to write, or what is new in one that is here in part: plain JSON values."""
    fingerprint: str
    message_id: Optional[str]
    turn_id: Optional[str]
    text: str
    images: list
    timestamp: Optional[float]
    ended_at: Optional[float]
    model: str
    #: Its blocks from the one numbered ``skip`` on (``Shown.blocks``).
    blocks: list[dict[str, Any]]
    #: ``Shown.digest`` of the whole turn.
    digest: str
    skip: int = 0
    #: The results that came for calls before ``skip``: place, result, whether it is an error.
    late: list[list] = field(default_factory=list)

    @property
    def answered(self) -> bool:
        return bool(self.blocks or self.skip)


@dataclass
class News:
    """What a source has that is not here, and the position once it is."""
    agent: str
    source_id: str
    path: str
    cwd: Optional[str]
    title: str
    model: str
    model_provider: str
    rolled_back: bool
    #: How many turns come before ``turns``; the first of ``turns`` may be here already.
    first: int
    turns: list[NewTurn]
    position: dict[str, Any]
    #: Every turn of the source, to be compared with what is here: it says something else than
    #: the position, or there is none yet.
    whole: bool = False
    more: bool = False
    #: A last message was left out that has no answer yet.
    waiting: bool = False
    #: Paginated continuation segment (e.g. Codex rollout rollover with non-null ``history_base``).
    continuation: bool = False
    #: The thinking/reasoning effort the source last used, where recorded.
    thinking_effort: str = ""
    #: True when ``title`` came from a first-message fallback instead of an explicit source title.
    title_is_fallback: bool = False

    @property
    def started_at(self) -> Optional[float]:
        return next((turn.timestamp for turn in self.turns if turn.timestamp), None)

    @property
    def updated_at(self) -> Optional[float]:
        return next((at for turn in reversed(self.turns) if (at := turn.ended_at or turn.timestamp)), None)

    @property
    def characters(self) -> int:
        """How much text it holds."""
        return sum(_characters(turn) for turn in self.turns)


def _characters(turn: NewTurn) -> int:
    return len(turn.text) + sum(len(data) for data, _mime, _place in turn.images) + sum(
        len(block.get("text") or "") + len(block.get("input") or "") + len(block.get("result") or "")
        for block in turn.blocks) + sum(len(result or "") for _at, result, _error in turn.late)


def everything(session: ExternalSession, *, waiting: bool = False) -> News:
    """All of ``session``."""
    if session.first:
        raise ValueError("its first turns were let go")
    return _news(session, 0, [_new(session, turn) for turn in session.turns], whole=True, waiting=waiting)


def since(session: ExternalSession, position: dict[str, Any], *, waiting: bool = False) -> Optional[News]:
    """What ``session`` has beside ``position``: the rest of the last turn, or all of it where it
    says something else now, and the turns after it. None when an earlier turn is not what it was."""
    done = int(position.get("turns") or 0)
    at = done - 1 - session.first
    if "digest" not in position or not 0 <= at < len(session.turns):
        return None
    last = session.turns[at]
    if before(session, at).hex() != position["before"] or last.fingerprint() != position["turn"]:
        return None
    # Older positions lack the ID. Compare with the actual stored messages
    # once before treating the last turn as a continuation.
    if session.agent == CODEX and last.message_id and last.message_id != position.get("message_id"):
        return None
    skip = int(position["blocks"])
    late = shown(session.agent, last).beside(skip, position["waiting"], position["digest"])
    turn = _new(session, last, skip, late) if late is not None else _new(session, last)
    return _news(session, done - 1, [turn, *(_new(session, turn) for turn in session.turns[at + 1:])], waiting=waiting)


def grown(session: ExternalSession, kept: ExternalSession, position: dict[str, Any]) -> Optional[News]:
    """:func:`since` for a source that is read as it grows, ``kept`` between two readings: its turns
    before the last one written here are let go. All of it when ``position`` is of something else;
    None when that is needed and turns were let go."""
    news = since(session, position) if session.first >= 0 else None
    if news is not None:
        let_go(kept, news.first)
    elif not session.first:
        return everything(session)
    return news


def _new(session: ExternalSession, turn: Turn, skip: int = 0, late: Optional[list[int]] = None) -> NewTurn:
    said = shown(session.agent, turn)
    return NewTurn(
        turn.fingerprint(), turn.message_id, turn.turn_id, said.text, [] if skip else [list(image) for image in turn.images],
        turn.timestamp, turn.ended_at, turn.model, said.blocks[skip:], said.digest(), skip,
        [[at, said.blocks[at]["result"], said.blocks[at]["is_error"]] for at in late or ()])


def _news(session: ExternalSession, first: int, turns: list[NewTurn], *, whole: bool = False, waiting: bool = False) -> News:
    position: dict[str, Any] = {"turns": first + len(turns)}
    if session.turns:
        last = shown(session.agent, session.turns[-1])
        position |= {"before": before(session, len(session.turns) - 1).hex(), "turn": session.turns[-1].fingerprint(),
                     "blocks": len(last.blocks), "waiting": sorted(last.waiting), "digest": last.digest()}
        if session.agent == CODEX:
            position["message_id"] = session.turns[-1].message_id
    title, title_is_fallback = _title_info(session)
    return News(session.agent, session.source_id, str(session.path), session.cwd, title, session.model,
                session.model_provider, session.rolled_back, first, turns, position, whole, session.more, waiting,
                session.continuation, thinking_effort=session.thinking_effort,
                title_is_fallback=title_is_fallback)


def _title_info(session: ExternalSession) -> tuple[str, bool]:
    title = session.title or ""
    fallback = bool(session.title_is_fallback)
    if title.lstrip().startswith(ENVELOPE_TITLE) and session.turns:
        title = fallback_title(unwrap_owner_input(session.turns[0].user_text))      # named after an envelope
        fallback = True
    return remove_secret_values(title), fallback


def _title(session: ExternalSession) -> str:
    return _title_info(session)[0]


def in_parts(session: ExternalSession, characters: int) -> Iterator[ExternalSession]:
    """``session`` up to where each ``characters`` or so of its turns end, at last whole. What the
    caller let go of (:func:`let_go`) is not given again."""
    turns, held, session.turns = session.turns, 0, []
    for turn in turns:
        if held >= characters and session.turns:
            session.more, held = True, 0
            yield session
        session.turns.append(turn)
        held += len(turn.user_text) + sum(len(data) for data, _mime, _place in turn.images) + sum(
            len(json_text(block.arguments)) + len(json_text(block.result or "")) if isinstance(block, ToolBlock)
            else len(block.get("text") or "") for block in turn.blocks)
    session.more = False
    yield session


def let_go(session: ExternalSession, first: int) -> None:
    """Keep the turns from number ``first`` on, and of those before only what tells them from others."""
    count = min(first - session.first, len(session.turns) - 1)
    if count > 0:
        session.chain = [before(session, count)]
        del session.turns[:count]
        session.first += count


__all__ = ["NewTurn", "News", "RULES", "Shown", "before", "everything", "grown", "in_parts", "json_text", "let_go", "mark_of", "shown",
           "since"]
