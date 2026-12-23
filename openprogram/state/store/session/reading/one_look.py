"""Several questions of one computation to a conversation, answered from one look at it."""
from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any


class Looked(threading.local):
    """The conversations this thread has open inside ``one_reading``, by store and id; None outside."""

    held: dict[tuple[object, str], Any] | None = None


LOOKED = Looked()


@contextmanager
def one_reading() -> Iterator[None]:
    """What this thread asks inside is answered from one look at each conversation: it is not asked before each
    question whether another process wrote. For a computation that only reads and asks many questions; what this
    thread writes itself is seen."""
    if LOOKED.held is not None:
        yield
        return
    LOOKED.held = {}
    try:
        yield
    finally:
        LOOKED.held = None


__all__ = ["LOOKED", "one_reading"]
