"""What the conversations being answered in their own app are doing, told to every client.

``state.store.session.external_import.live`` follows the Claude app, ``claude``
in a terminal and Codex, and hands over, whenever it moves on, every
conversation being answered there by its session id: ``thinking`` or the
``tool`` running, since when, and which ``app``. A client is told of each
change in an ``app_activity`` frame, and the session list carries the
activity of each row, so a client that connects later knows it too. The
sidebar marks such a row as running, as it does a turn of OpenProgram's own.
"""
from __future__ import annotations

import json
from typing import Optional

_current: dict[str, dict] = {}


def publish(activity: dict[str, dict]) -> None:
    """Take the activity as it is now, and tell every client what changed."""
    from openprogram.interfaces.server.server_runtime.broadcasts import _broadcast

    global _current
    previous, _current = _current, dict(activity)
    for session_id in sorted(set(previous) | set(_current)):
        now = _current.get(session_id)
        if previous.get(session_id) != now:
            _broadcast(json.dumps({"type": "app_activity",
                                   "data": {"session_id": session_id, "activity": now}}))


def current(session_id: str) -> Optional[dict]:
    """What ``session_id`` is doing in its app now, None when it is not being answered there."""
    return _current.get(session_id)
