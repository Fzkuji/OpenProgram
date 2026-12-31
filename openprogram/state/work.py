"""Work that waits in a store for the control plane of the Worker.

Each store tells it after the commit that added work (:func:`added`) and
says when its next work is due (``next_due``), so nothing looks into an empty
store every second. Between Workers that share their stores a commit of one
is not heard by the others: those keep looking
(``backend_adapter.distributed_coordination_enabled``).

Bottom of the layers but for ``host._platform.changes``: every store may
announce its work.
"""
from __future__ import annotations

from openprogram.host._platform import changes

BATCHES = "batches"
FORGE = "forge"


def topic(queue: str) -> str:
    """What is signalled when ``queue`` got work."""
    return f"work.{queue}"


def added(queue: str) -> None:
    """``queue`` has work it did not have, or has it at another time. Call it after the commit."""
    changes.signal(topic(queue))


__all__ = ["BATCHES", "FORGE", "added", "topic"]
