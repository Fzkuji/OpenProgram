"""A conversation read from its app before it is written here, as plain JSON values.

``bring.sync`` decides and writes. The reading it needs can be made before, by
``bring.read_parts``: without the conversation's lock, and in another process,
since :func:`encode` makes JSON values of an item and its reading and
:func:`decode` the item ``sync`` takes.

A reading holds what was known before the file was opened (the files' stamp,
how many engine turns had started, the position here) and what the source has
beside that position (``shown.News``), its secrets removed. When the
conversation is not at that position any more, ``sync`` answers ``wanted`` and
changes nothing: the source is then read whole.

A long conversation comes in parts (``shown.in_parts``): each reading ends with
a complete turn and says that ``more`` follow, until the last.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable, Hashable, Iterable, Iterator, Optional, TypeVar

from .sanitize import remove_secret_values
from .shown import News, NewTurn

_T = TypeVar("_T")


class Wanted(Exception):
    """The reading does not go on from what is here: the conversation has to be read whole."""


class Unread(Exception):
    """The conversation could not be read; the message says why."""


def entry_state(entry: dict[str, Any]) -> list:
    """What changes in an entry (``followed``) whenever something is written: a reading made against
    another state may be older than what is here, and is made again."""
    return [entry.get("imported_at"), entry.get("turns"), entry.get("digest")]


@dataclass
class Reading:
    """What one conversation's files said, and what was known before they were opened."""
    #: ``Item.stamp``, taken before reading.
    stamp: Optional[list]
    #: ``engine_turns.started``, taken before reading: a turn started since makes it stale.
    since: int
    #: :func:`entry_state` of the entry it was made against.
    seen: list
    #: What is new; None when nothing was read.
    news: Optional[News] = None
    #: The conversation here whose running reply got more, when that is all the news.
    grows: Optional[str] = None
    #: Why it could not be read.
    error: Optional[str] = None

    @property
    def more(self) -> bool:
        """Later turns follow in another reading. ``sync`` writes these, and the entry says that the
        conversation is not all here."""
        return self.news is not None and self.news.more

    @property
    def characters(self) -> int:
        """How much text it holds."""
        return self.news.characters if self.news is not None else 0

    def of(self, entry: dict[str, Any]) -> News:
        """What is new beside ``entry``. Raises :class:`Wanted` when nothing was read, or it was read
        against another state of the entry than this one."""
        if self.error is not None:
            raise Unread(self.error)
        if self.news is None or entry_state(entry) != self.seen:
            raise Wanted()
        return self.news


def encode_news(news: News) -> dict[str, Any]:
    return {**vars(news), "turns": [dict(vars(turn)) for turn in news.turns]}


def decode_news(values: dict[str, Any]) -> News:
    return News(**{**values, "turns": [NewTurn(**turn) for turn in values["turns"]]})


#: The fields of an item ``sync`` uses, beside its reading.
_ITEM_FIELDS = (
    "agent", "id", "title", "cwd", "updated_at", "engine", "path", "model", "model_provider", "originator",
    "external_project", "projectless", "thinking_effort", "pinned", "title_is_fallback",
)


_OPTIONAL_ITEM_DEFAULTS: dict[str, Any] = {
    "external_project": None, "projectless": False, "thinking_effort": "", "pinned": None,
    "title_is_fallback": False,
}


def encode(item: Any, reading: Reading) -> dict[str, Any]:
    """``item`` (a ``bring.Item``) and its reading, as JSON values."""
    fields = {
        name: getattr(item, name, _OPTIONAL_ITEM_DEFAULTS[name]) if name in _OPTIONAL_ITEM_DEFAULTS else getattr(item, name)
        for name in _ITEM_FIELDS
    }
    fields["title"] = remove_secret_values(fields["title"])
    if isinstance(fields.get("external_project"), dict):
        ext = dict(fields["external_project"])
        if isinstance(ext.get("name"), str):
            ext["name"] = remove_secret_values(ext["name"])
        fields["external_project"] = ext
    return {"item": fields, "reading": {
        **vars(reading), "news": None if reading.news is None else encode_news(reading.news)}}


def decode(values: dict[str, Any]) -> Any:
    """The item :func:`encode` was given, carrying its reading: what ``sync`` takes."""
    from .bring import Item

    read = values["reading"]
    news = None if read["news"] is None else decode_news(read["news"])
    return Item(**values["item"], reading=Reading(**{**read, "news": news}))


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
