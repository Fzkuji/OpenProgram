"""What the memory part tells the session store: which turns may wait for memory.

Memory reads the session store, so the store never imports it. The values the
store keeps beside a conversation (``session_store/facts.py``) include the turns
memory may still have to write, counted by memory's own rule. The root package
registers that rule before any other module runs, so every process that writes
the values has it.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable

_waiting_groups: Callable[[Iterable[list[dict]]], list[list]] | None = None


def register(*, waiting_groups: Callable[[Iterable[list[dict]]], list[list]]) -> None:
    """Install memory's rule."""
    global _waiting_groups
    _waiting_groups = waiting_groups


def waiting_groups(branches: Iterable[list[dict]]) -> list[list]:
    """The turns of these branches by what decides whether they wait
    (``state.memory.waiting_turns.waiting_groups``)."""
    if _waiting_groups is None:
        raise RuntimeError("memory's rule for waiting turns is not registered")
    return _waiting_groups(branches)


__all__ = ["register", "waiting_groups"]
