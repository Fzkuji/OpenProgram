"""A conversation read from its app before it is written here, as plain JSON values.

``app_sync.sync`` and ``codex_sync.sync`` decide and write under the ledger's
lock. The reading they need can be made before, by ``app_sync.read_item`` and
``codex_sync.read_thread``: without the lock, and in another process, since
:func:`encode` makes JSON values of an item and its reading and :func:`decode`
the item ``sync`` takes.

A reading holds what was known before the file was opened (the files' stamp,
how many engine turns had started, what the ledger said) and the turns. Each
turn is either whole, with its secrets removed, or a stub: its fingerprint,
digest, ids and times. A turn that was not cleaned of secrets
(``Turn.redacted``) is always a stub, so its text is in no reading. Where
``sync`` needs text a reading does not carry, it answers ``wanted`` and changes
nothing: the conversation is then read whole.

A long conversation comes in parts (:func:`in_parts`): each reading ends with a
complete turn and says that ``more`` follow, until the last.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Hashable, Iterable, Iterator, Optional, TypeVar

from .codex_threads import Thread
from .model import ExternalSession, ToolBlock, Turn
from .sanitize import remove_secret_values

_T = TypeVar("_T")


class Wanted(Exception):
    """Text is needed that the reading does not carry: the conversation has to be read whole."""


class Unread(Exception):
    """The conversation could not be read; the message says why."""


def entry_state(entry: dict[str, Any]) -> list:
    """What changes in a ledger entry whenever turns are written: a reading made against
    another state may be older than what is here, and is made again."""
    return [entry.get("imported_at"), entry.get("turns"), entry.get("last_digest")]


@dataclass
class Reading:
    """What one conversation's files said, and what was known before they were opened."""
    #: ``app_sync._file_stamp`` or ``codex_sync.file_signature``, taken before reading.
    stamp: Optional[list]
    #: ``engine_turns.started``, taken before reading: a turn started since makes it stale.
    since: int
    #: :func:`entry_state` of the ledger entry it was made against.
    seen: list
    #: The turns and the conversation's own fields; None when nothing was read.
    text: Optional[dict[str, Any]] = None
    #: Why it could not be read.
    error: Optional[str] = None
    #: Later turns follow in another reading. ``sync`` writes these, and the ledger says that
    #: the conversation is not all here.
    more: bool = False

    def carry(self, session: ExternalSession, *, stubs: int = 0) -> None:
        """Take ``session``'s turns: the first ``stubs`` as stubs, the others whole where their
        secrets were removed."""
        self.text = _session_values(session, stubs)
        self.more = session.more

    @property
    def characters(self) -> int:
        """How much text it holds."""
        return self.text["characters"] if self.text else 0

    def session(self, state: Optional[list] = None) -> ExternalSession:
        """The conversation as read, made anew on each call. Raises :class:`Wanted` when nothing
        was read, or it was read against another ``state`` of the ledger entry than this one."""
        if self.error is not None:
            raise Unread(self.error)
        if self.text is None or (state is not None and state != self.seen):
            raise Wanted()
        return _session(self.text)

    def whole(self) -> ExternalSession:
        """The conversation with every turn whole; raises :class:`Wanted` when one is a stub."""
        if self.error is None and self.text is not None and any(t.get("stub") for t in self.text["turns"]):
            raise Wanted()
        return self.session()


@dataclass
class ReadThread(Thread):
    """A Codex thread with its reading, as ``codex_sync.sync`` takes it."""
    reading: Optional[Reading] = None


def in_parts(session: ExternalSession, characters: int) -> Iterator[ExternalSession]:
    """``session`` up to where each ``characters`` or so of its turns end, at last whole; its turns
    are the same objects each time, and those the caller let go of do not count."""
    held = 0
    for count, turn in enumerate(session.turns):
        if held >= characters:
            yield replace(session, turns=session.turns[:count], more=True)
            held = 0
        if not turn.stub:
            held += _Values().measure(turn)
    yield session


def _session_values(session: ExternalSession, stubs: int) -> dict[str, Any]:
    held = _Values()
    return {
        "agent": session.agent, "source_id": session.source_id, "path": str(session.path),
        "cwd": session.cwd, "title": remove_secret_values(session.title), "model": session.model,
        "model_provider": session.model_provider, "rolled_back": session.rolled_back,
        "turns": [held.stub(turn) if index < stubs or turn.stub or not turn.redacted else held.turn(turn)
                  for index, turn in enumerate(session.turns)],
        "characters": held.characters,
    }


class _Values:
    """Makes the JSON values of turns, and counts the characters of text in them."""

    def __init__(self) -> None:
        self.characters = 0

    def stub(self, turn: Turn) -> dict[str, Any]:
        # The digest is taken after secrets are removed: one that was not cleaned has none.
        digest = turn.source_digest if turn.stub else turn.digest() if turn.redacted else None
        return {"stub": True, "fingerprint": turn.fingerprint(), "digest": digest, "turn_id": turn.turn_id,
                "timestamp": turn.timestamp, "ended_at": turn.ended_at, "answered": bool(turn.blocks)}

    def turn(self, turn: Turn) -> dict[str, Any]:
        return {"text": self._text(turn.user_text), "fingerprint": turn.fingerprint(), "turn_id": turn.turn_id,
                "timestamp": turn.timestamp, "ended_at": turn.ended_at, "model": turn.model,
                "command": turn.command, "images": [[self._text(data), mime, place] for data, mime, place in turn.images],
                "blocks": [self._block(block) for block in turn.blocks]}

    def measure(self, turn: Turn) -> int:
        """The characters of text in ``turn``."""
        self.turn(turn)
        return self.characters

    def _block(self, block: Any) -> dict[str, Any]:
        if not isinstance(block, ToolBlock):
            return self._plain(block)
        return {"type": "tool", "call_id": block.call_id, "name": block.name,
                "arguments": self._plain(block.arguments), "result": self._plain(block.result),
                "is_error": block.is_error, "timestamp": block.timestamp}

    def _text(self, text: str) -> str:
        self.characters += len(text)
        return text

    def _plain(self, value: Any) -> Any:
        """``value`` as JSON has it; what JSON has no form for as its text, as the writer keeps it.
        ``remove_secrets`` looks into strings, dicts and lists only, so anything else is cleaned here."""
        if isinstance(value, str):
            return self._text(value)
        if value is None or isinstance(value, (bool, int, float)):
            return value
        if isinstance(value, dict):
            return {str(key): self._plain(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self._plain(item) for item in value]
        if isinstance(value, tuple):
            return self._plain(remove_secret_values(list(value)))
        return self._text(remove_secret_values(str(value)))


def _session(values: dict[str, Any]) -> ExternalSession:
    return ExternalSession(
        agent=values["agent"], source_id=values["source_id"], path=Path(values["path"]), cwd=values["cwd"],
        title=values["title"], turns=[_turn(turn) for turn in values["turns"]], model=values["model"],
        model_provider=values["model_provider"], rolled_back=values["rolled_back"])


def _turn(values: dict[str, Any]) -> Turn:
    if values.get("stub"):
        return Turn(user_text="", timestamp=values["timestamp"], ended_at=values["ended_at"],
                    blocks=[{"type": "stub"}] if values["answered"] else [], turn_id=values["turn_id"],
                    source_fingerprint=values["fingerprint"], source_digest=values["digest"], stub=True)
    return Turn(user_text=values["text"], timestamp=values["timestamp"], ended_at=values["ended_at"],
                blocks=[_block(block) for block in values["blocks"]], model=values["model"],
                command=values["command"], source_fingerprint=values["fingerprint"], turn_id=values["turn_id"],
                images=[tuple(image) for image in values["images"]], redacted=True)


def _block(values: dict[str, Any]) -> Any:
    if values.get("type") != "tool":
        return dict(values)
    return ToolBlock(**{key: value for key, value in values.items() if key != "type"})


def encode_session(session: ExternalSession) -> dict[str, Any]:
    """A conversation read whole and cleaned of secrets, as JSON values."""
    return _session_values(session, 0)


def decode_session(values: dict[str, Any]) -> ExternalSession:
    return _session(values)


#: The fields of an item ``sync`` uses, beside its reading.
_ITEM_FIELDS = ("agent", "id", "title", "cwd", "updated_at", "engine")
_THREAD_FIELDS = ("id", "path", "cwd", "title", "model", "provider", "updated_at", "originator")


def encode(item: Any, reading: Reading) -> dict[str, Any]:
    """``item`` (an ``app_sync.Item`` or a ``codex_threads.Thread``) and its reading, as JSON values."""
    thread = isinstance(item, Thread)
    fields = {name: getattr(item, name) for name in (_THREAD_FIELDS if thread else _ITEM_FIELDS)}
    fields["title"] = remove_secret_values(fields["title"])
    if thread:
        fields["path"] = str(fields["path"])
    return {"thread" if thread else "item": fields, "reading": dict(vars(reading))}


def decode(values: dict[str, Any]) -> Any:
    """The item :func:`encode` was given, carrying its reading: what ``sync`` takes."""
    reading = Reading(**values["reading"])
    if "thread" in values:
        fields = values["thread"]
        return ReadThread(**{**fields, "path": Path(fields["path"])}, reading=reading)
    from .app_sync import Item
    return Item(**values["item"], read=reading.whole, reading=reading)


def timed(items: Iterable[_T], took: Optional[dict[Any, float]], key: Callable[[_T], Hashable]) -> Iterator[_T]:
    """``items``, the CPU time of each one's turn in the loop over them added to ``took``."""
    for item in items:
        began = time.thread_time()
        try:
            yield item
        finally:
            if took is not None:
                name = key(item)
                took[name] = took.get(name, 0.0) + time.thread_time() - began
