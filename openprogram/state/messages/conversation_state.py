"""The state a conversation is in: the one rule for it, and its words.

The rule stands here for Python and once in ``conversation-state.ts`` for the
web page and the terminal interface, because only a client knows what runs in
its window. The states, their order and their words stand here alone:
``scripts/generators/wire_types.py`` writes them for the clients.

docs/reference/design/ui/sidebar/session-status.html
"""
from __future__ import annotations

from typing import Any, Mapping

#: Each state in English and Chinese, the one that speaks for a group first.
WORDS: dict[str, tuple[str, str]] = {
    "needs_input": ("Waiting for you", "等待你处理"),
    "failed": ("Failed", "失败"),
    "working": ("Running", "运行中"),
    "unread": ("Unread", "未读"),
    "idle": ("Idle", "空闲"),
}
#: The states that need the user.
NEEDS_USER = ("needs_input", "failed")


def state_of_row(row: Mapping[str, Any], running: bool) -> str:
    """The state of a row of the list, of which the caller says whether something runs in it: waiting for the
    user outranks running, and running a result that nobody has read."""
    if row.get("archived"):
        return "idle"
    if row.get("status") == "needs_input":
        return "needs_input"
    if running:
        return "working"
    if row.get("unread"):
        return "failed" if row.get("status") == "failed" else "unread"
    return "idle"


__all__ = ["NEEDS_USER", "WORDS", "state_of_row"]
