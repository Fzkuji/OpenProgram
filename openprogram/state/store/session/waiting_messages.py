"""The messages of a person that wait for their turn, in the conversation's record.

A message sent while its branch is busy is kept here (the document
``waiting.json``) until its turn starts, whatever becomes of the client that
sent it. ``interfaces/server/websocket_actions/chat/waiting.py`` takes, shows and
starts them; this module holds what the layers below have to ask too: whether
somebody waits for a branch (:func:`in_line`), and the end of the wait by a stop
(:func:`hold`). The messages between agents have a document of their own
(``runtime/conversation/peer_agents/inbox.py``).

An entry has the ``id`` its client gave the send, the ``branch_id`` it goes to,
its ``text`` and kept ``files``, the rest of the ``chat`` command (``frame``) and
a ``state``: ``waiting``, ``starting`` (its turn is being admitted: nobody edits,
moves or withdraws it) or ``held`` (it goes nowhere until the person says so).
``until`` and ``not_before`` name the time before which it does not start.
``gone`` keeps what became of the last ids that left the list, so that a repeat
of such a send starts nothing.

Every change is one transaction of the record; a document that cannot be read
raises, and is not replaced by an empty one.
"""
from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from typing import Any, TypeVar

from openprogram.host._platform import changes
from openprogram.state.store.record.documents import WAITING_MESSAGES

#: Signalled with the conversation's id after its list changed.
TOPIC = "waiting_messages"
#: How many messages of a person wait in one conversation at most.
MAX_WAITING = 50
#: How many ids that left the list are remembered.
GONE_KEPT = 50

#: A start that is tried again within so many seconds still goes before other turns.
NEXT_TRY_SOON = 5.0

WAITING, STARTING, HELD = "waiting", "starting", "held"

T = TypeVar("T")

#: The entries somebody edits now, with the connection that does; an edit ends with it.
_editing: dict[tuple[str, str], int] = {}
_editing_lock = threading.Lock()


class WaitingFull(RuntimeError):
    """The conversation has ``MAX_WAITING`` messages waiting."""


def _store():
    from .session_store import default_store
    return default_store()


def _parsed(text: str | None) -> dict[str, Any]:
    content = json.loads(text) if text else {}
    return {"entries": list(content.get("entries") or ()), "gone": list(content.get("gone") or ())}


def read(session_id: str) -> dict[str, Any]:
    """``{"entries", "gone"}`` of a conversation; both empty when nothing ever waited there."""
    store = _store()
    if not session_id or not store._session_dir(session_id).exists():  # noqa: SLF001 - as the Job store asks
        return _parsed(None)
    file = store.state_file(session_id, WAITING_MESSAGES)
    try:
        return _parsed(file.read_text(encoding="utf-8") if file.exists() else None)
    except FileNotFoundError:
        return _parsed(None)


def change(session_id: str, fn: Callable[[dict[str, Any]], T]) -> T:
    """``fn(content)`` changes the list in place, in one transaction; what it returns.
    It is quick and asks no other conversation."""
    results: list[T] = []
    differs = False

    def rewrite(text: str | None) -> str | None:
        nonlocal differs
        content = _parsed(text)
        results[:] = [fn(content)]
        content["gone"] = content["gone"][-GONE_KEPT:]
        written = json.dumps({"version": 1, **content}, ensure_ascii=False)
        if text is None and not content["entries"] and not content["gone"]:
            return None
        differs = written != text
        return written

    _store().state_file(session_id, WAITING_MESSAGES).change(rewrite)
    if differs:
        changed(session_id)
    return results[0]


def changed(session_id: str) -> None:
    """Tell whoever shows the list, and what waits for the branch, to look again."""
    changes.signal(TOPIC, session_id)


def find(content: dict[str, Any], entry_id: str) -> dict[str, Any] | None:
    return next((entry for entry in content["entries"] if entry["id"] == entry_id), None)


def add(session_id: str, entry: dict[str, Any]) -> None:
    def put(content: dict[str, Any]) -> None:
        if len(content["entries"]) >= MAX_WAITING:
            raise WaitingFull(session_id)
        content["entries"].append(entry)
    change(session_id, put)


def take_off(content: dict[str, Any], entry_id: str, code: str, **facts: Any) -> None:
    """Take an entry off the list. ``code`` and ``facts`` answer a repeat of its send."""
    content["entries"] = [entry for entry in content["entries"] if entry["id"] != entry_id]
    content["gone"] = [*(item for item in content["gone"] if item["id"] != entry_id),
                       {"id": entry_id, "code": code, **facts}]


def remove(session_id: str, entry_id: str, code: str, **facts: Any) -> None:
    """:func:`take_off` as one change."""
    end_edit(session_id, entry_id)
    change(session_id, lambda content: take_off(content, entry_id, code, **facts))


def held(entry: dict[str, Any], code: str, note: str = "") -> None:
    """Make a changed entry wait for the person."""
    for name in ("now", "steer", "until", "not_before", "attempts", "note"):
        entry.pop(name, None)
    entry.update(state=HELD, code=code, **({"note": note} if note else {}))


def hold(session_id: str, code: str, entry_id: str | None = None) -> bool:
    """Hold one message, or all of the conversation; whether there was one.
    One whose turn is being admitted is past it."""
    if not read(session_id)["entries"]:
        return False

    def put(content: dict[str, Any]) -> bool:
        found = [entry for entry in content["entries"]
                 if entry_id in (None, entry["id"]) and entry["state"] != STARTING]
        for entry in found:
            if entry["state"] != HELD:
                held(entry, code)
        return bool(found)
    return change(session_id, put)


# -- an edit --------------------------------------------------------------------


def begin_edit(session_id: str, entry_id: str, connection: Any) -> None:
    with _editing_lock:
        _editing[session_id, entry_id] = id(connection)


def end_edit(session_id: str, entry_id: str) -> None:
    with _editing_lock:
        _editing.pop((session_id, entry_id), None)


def end_edits_of(connection: Any) -> None:
    """The connection ended, and with it the edits it had open."""
    with _editing_lock:
        ended = [key for key, owner in _editing.items() if owner == id(connection)]
        for key in ended:
            del _editing[key]
    for session_id in {session_id for session_id, _ in ended}:
        changed(session_id)


def is_edited(session_id: str, entry_id: str) -> bool:
    with _editing_lock:
        return (session_id, entry_id) in _editing


# -- who waits for a branch -----------------------------------------------------


def startable(session_id: str, entry: dict[str, Any], now: float) -> bool:
    """Whether the entry waits for nothing but its branch: not for the person, a time or the end of an edit.
    A pause of a few seconds before the next try does not lose it its place."""
    return (entry["state"] != HELD and not is_edited(session_id, entry["id"])
            and max(entry.get("until") or 0, (entry.get("not_before") or 0) - NEXT_TRY_SOON) <= now)


def in_line(session_id: str, branch_id: str | None = None) -> bool:
    """Whether a message of a person starts as soon as ``branch_id`` (``None``: the selected branch) is
    free. What nobody typed lets it go first."""
    entries = read(session_id)["entries"]
    if not entries:
        return False
    row = _store().get_session(session_id) or {}
    if row.get("archived"):
        return False
    wanted, now = branch_id or row.get("active_branch_id") or "", time.time()
    return any(entry["branch_id"] == wanted and startable(session_id, entry, now) for entry in entries)


__all__ = ["GONE_KEPT", "HELD", "MAX_WAITING", "STARTING", "TOPIC", "WAITING", "WaitingFull", "add", "begin_edit",
           "change", "changed", "end_edit", "end_edits_of", "find", "held", "hold", "in_line", "is_edited", "read",
           "remove", "startable", "take_off"]
