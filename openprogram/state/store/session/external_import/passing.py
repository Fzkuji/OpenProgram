"""The conversations an import writes and does not leave in memory.

An import goes through conversations nobody here has open; kept, each stays in
memory whole until half an hour after it was last asked for. Two are kept
longer than one write: one that comes in parts (``Reading.more``), which every
part would read anew, until its last part is written, and one its app is writing
or wrote lately, which gets its next turn soon.
"""
from __future__ import annotations

import time
from typing import Any, Callable, ContextManager, Iterable, Iterator, TypeVar

from openprogram.host._platform import stopping

_T = TypeVar("_T")

#: How long ago its app wrote a conversation that stays.
STAYS_SECONDS = 600.0


class Passing:
    """For one writer at a time: the ledger's lock is held around it."""

    def __init__(self) -> None:
        #: Those that came in part, by id (``SessionStore.passing_through``).
        self._held: dict[str, ContextManager] = {}
        #: The items whose conversation was read into memory for its turn, and stays there.
        self.opened: list[Any] = []

    def through(self, store: Any, items: Iterable[_T], session_of: Callable[[_T], str],
                live: Callable[[_T], bool]) -> Iterator[_T]:
        """``items``, the conversation of each (``session_of``) let go of after its turn, or not
        when it is ``live`` or was written lately. Ends at the next one once the Worker is
        stopping."""
        for item in items:
            if stopping.requested():
                return
            session_id = session_of(item)
            if session_id not in self._held:
                if (live(item) or item.updated_at > time.time() - STAYS_SECONDS
                        or not hasattr(store, "passing_through")):
                    held = self._in_memory(store, session_id)
                    yield item
                    if not held and self._in_memory(store, session_id):
                        self.opened.append(item)
                    continue
                self._held[session_id] = store.passing_through(session_id)
                self._held[session_id].__enter__()
            try:
                yield item
            finally:
                if not getattr(getattr(item, "reading", None), "more", False):
                    self._let_go(session_id)

    def clear(self) -> None:
        """No part is on its way: let go of those whose last one never came."""
        for session_id in list(self._held):
            self._let_go(session_id)

    @staticmethod
    def _in_memory(store: Any, session_id: str) -> bool:
        return hasattr(store, "in_memory") and session_id in store.in_memory()

    def _let_go(self, session_id: str) -> None:
        self._held.pop(session_id).__exit__(None, None, None)


__all__ = ["Passing"]
