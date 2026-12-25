"""Web addresses that a run nobody watches found itself.

The dataflow firewall asks before an address from outside text goes into a call.
A run that searches the web unattended opens such addresses all the time and has
nobody to ask. The Program that runs it keeps what it found and answers here,
for the length of the run, whether an address is one of those; ``policy`` then
opens it without the question. An address with anything added to it is none.
"""
from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager

_known: dict[str, Callable[[str], bool]] = {}
_lock = threading.Lock()


@contextmanager
def answering(session_id: str, known: Callable[[str], bool]) -> Iterator[None]:
    """``known(address)`` answers for the conversation inside the block."""
    with _lock:
        _known[session_id] = known
    try:
        yield
    finally:
        with _lock:
            if _known.get(session_id) is known:
                del _known[session_id]


def unattended(session_id: str | None) -> bool:
    """Whether such a run goes on in the conversation, in this process."""
    return (session_id or "") in _known


def found(session_id: str | None, address: str) -> bool:
    known = _known.get(session_id or "")
    return known is not None and known(address)


__all__ = ["answering", "found", "unattended"]
