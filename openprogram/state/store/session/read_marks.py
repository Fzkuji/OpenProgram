"""When a conversation became unread, and up to which moment a client has read it.

``unread`` alone says that something arrived. A client that says "read" late (a
phone that was away, a frame that crossed with the end of a turn) would clear
what arrived after it looked. So whoever marks a conversation unread also writes
``unread_at``, the moment of what arrived last, by this computer's clock. The
conversation's row in the list and the frame that shows the dot carry it, and a
read mark that names it as ``read_up_to`` clears the dot only when nothing
arrived since. A mark without a time clears it whatever arrived, as before.
"""
from __future__ import annotations

import math
import threading
import time
from collections.abc import Mapping
from typing import Any

_lock = threading.Lock()
_last = 0.0


def unread_fields(unread: bool = True) -> dict[str, Any]:
    """The fields that mark a conversation unread now, or read.

    No two marks of a process have one moment, also when its clock is set back,
    so of two replies the later one always counts as later.
    """
    if not unread:
        return {"unread": False}
    global _last
    with _lock:
        _last = max(time.time(), math.nextafter(_last, math.inf))
        return {"unread": True, "unread_at": _last}


def valid_time(value: Any) -> bool:
    """Whether a client's ``read_up_to`` is a moment."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def read_by(fields: Mapping[str, Any], up_to: float) -> bool:
    """Whether what made the conversation unread had arrived at ``up_to``."""
    return (fields.get("unread_at") or 0) <= up_to


__all__ = ["read_by", "unread_fields", "valid_time"]
