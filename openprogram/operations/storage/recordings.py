"""The recorded tasks on the disk, with the conversations that show them, and deleting one.

A recording that no conversation shows waits here after its App or the Worker
ended, or after its message was never sent. It is used by naming it in a
message, or deleted.
"""
from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from openprogram.host._platform.language import tr
from openprogram.state.store import recordings

#: Titles sent for one recording; ``shown`` counts all.
_NAMED = 3


class InProgress(Exception):
    """The recording goes on, so it is not deleted."""


def _goes_on(row: dict[str, Any], live: Callable[[str], bool] | None) -> bool:
    """``live`` says it in the process that records. Another one goes by the time a recording may last."""
    if row["ended"]:
        return False
    return live(row["id"]) if live is not None else time.time() < row["started_at"] + row["max_seconds"]


def listed(*, unused: bool = False, live: Callable[[str], bool] | None = None) -> dict[str, Any]:
    """The recordings, newest first; with ``unused`` those that no conversation shows. ``bytes`` is what all of them take."""
    from openprogram.runtime.context.session_database import default_db

    db = default_db()
    catalog = db.catalog
    rows, total = [], 0
    for row in recordings.listed():
        total += row["bytes"]
        shown = db.showing_recording(row["id"])
        if unused and shown != []:      # None: it is not known, so it is not offered as unused
            continue
        shown = shown or []
        named = []
        for id in shown[:_NAMED]:
            found = catalog.conversation(id)
            if found is not None and not found.more.get("private") and not found.more.get("private_of"):
                named.append({"id": id, "title": found.title or ""})
        rows.append({**{key: value for key, value in row.items() if key not in ("ended", "max_seconds")},
                     "recording": _goes_on(row, live), "shown": len(shown), "conversations": named})
    return {"rows": rows, "bytes": total}


def delete(id: str, *, live: Callable[[str], bool] | None = None) -> dict[str, Any]:
    """Delete a recording for good: ``freed`` bytes, and whether ``left`` files are in use.

    ``KeyError`` when there is none, :class:`InProgress` while it goes on.
    """
    row = recordings.one(id)
    if row is None:
        raise KeyError(id)
    if _goes_on(row, live):
        raise InProgress(tr("This recording goes on. Stop it first.", "正在录制。请先停止。"))
    gone = recordings.delete(id)
    from . import report
    from .categories import category_of

    report.cleared(category_of("recordings"), row["bytes"], None)
    return {"freed": row["bytes"], "left": not gone}


__all__ = ["InProgress", "delete", "listed"]
