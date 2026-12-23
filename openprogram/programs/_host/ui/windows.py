"""Which applications the connected windows show.

A window names every application it shows, again after each change and each
connection, and its connection's end takes them back. The application
service keeps runners ready for these.
"""
from __future__ import annotations

_shown: dict[object, frozenset[str]] = {}


def shown() -> set[str]:
    """The applications at least one connected window shows."""
    return set().union(*_shown.values())


def show(window, applications) -> set[str]:
    """``window`` shows ``applications`` and no others; the ones no window shows any more."""
    before = shown()
    _shown.pop(window, None)
    if applications:
        _shown[window] = frozenset(applications)
    return before - shown()
