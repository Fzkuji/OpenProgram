"""Recorded demonstrations on the disk, and which conversations show one.

The application ``workflow_recording`` writes a demonstration into
``recordings/<id>/``: ``session.json``, one line for each step in
``events.jsonl``, and ``images/``. A message it is sent with names it in a
``<recorded-demonstration id="...">`` block, which the web interface draws as a
card. The record of the conversation notes that in the space ``x.recording``
(key ``<id>/<message id>``), so a purge of the message takes the note away and a
fork has it too, and the catalog says without opening a record who shows it.

A demonstration goes with the last conversation that shows it. One that no
conversation shows stays until the owner deletes it, and so does every one while a
conversation of the old form is left: nobody knows what that one shows.
"""
from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable
from pathlib import Path
from typing import Any

#: The element of a message that holds a demonstration.
TAG = "recorded-demonstration"
#: The space of a record that names the demonstrations of its messages.
SPACE = "x.recording"
#: Lines of ``events.jsonl`` that say something about the steps and are none themselves.
NOT_STEPS = frozenset({"say", "note", "landed"})

_ID = re.compile(r"[0-9a-f]{12}")
_NAMED = re.compile(rf'<{TAG}\s[^>]*?\bid="([0-9a-f]{{12}})"')
#: Under this name the catalog has a demonstration among the documents of a conversation.
_DOCUMENT = "recording/"


# -- in the records ----------------------------------------------------------------

def named_in(text: str | None) -> list[str]:
    """The demonstrations a message shows."""
    return list(dict.fromkeys(_NAMED.findall(text))) if text and TAG in text else []


#: What the search index is asked for where a record notes nothing: a message written before records noted it.
ANY_SHOWN = f"<{TAG} id="


def shown_as(id: str) -> str:
    return f'{ANY_SHOWN}"{id}"'


def document(id: str) -> str:
    return _DOCUMENT + id


def documents_of(db: sqlite3.Connection, changed: Iterable[str]) -> dict[str, bool | None]:
    """For the catalog: the demonstrations of these keys of :data:`SPACE`, with None for one no message shows any more."""
    found: dict[str, bool | None] = {}
    for id in {key.partition("/")[0] for key in changed}:
        shown = db.execute("SELECT EXISTS(SELECT 1 FROM item WHERE space=? AND key>? AND key<? AND value IS NOT NULL)",
                           (SPACE, id + "/", id + "0")).fetchone()[0]     # `0` follows `/`
        found[document(id)] = False if shown else None
    return found


# -- on the disk -------------------------------------------------------------------

def folder() -> Path:
    from openprogram.state.paths import get_state_dir

    return Path(get_state_dir()) / "recordings"


def _folder_of(id: str) -> Path | None:
    path = folder() / id
    return path if _ID.fullmatch(id) and path.is_dir() and not path.is_symlink() else None


def one(id: str) -> dict[str, Any] | None:
    """What the demonstration says of itself; None when there is none.

    ``ended`` is False while its end is not written: it goes on, or its program
    ended without a word. Its steps are counted from its lines then.
    """
    from openprogram.host._platform.disk_space import bytes_below
    from openprogram.host._platform.filesystem import read_json_or_none

    path = _folder_of(id)
    if path is None:
        return None
    facts = read_json_or_none(path / "session.json")
    if not isinstance(facts, dict) or "purpose" not in facts:
        return None
    ended = facts.get("ended_at") is not None
    row = {"id": id, "purpose": facts["purpose"], "source": facts.get("source") or "screen", "ended": ended,
           "started_at": float(facts.get("started_at") or 0), "duration_ms": int(facts.get("duration_ms") or 0),
           "steps": int(facts.get("steps") or 0), "images": int(facts.get("images") or 0),
           "max_seconds": int(facts.get("max_seconds") or 600)}
    if not ended:
        row |= _counted(path / "events.jsonl")
    return {**row, "bytes": bytes_below(path)}


def _counted(events: Path) -> dict[str, int]:
    steps = images = last = 0
    try:
        with open(events, encoding="utf-8", errors="replace") as lines:
            for line in lines:
                try:
                    event = json.loads(line)
                    last = max(last, int(event.get("t") or 0))
                except (ValueError, TypeError, AttributeError):
                    continue        # the last line of a program that was killed
                steps += event.get("type") not in NOT_STEPS
                images += bool(event.get("image"))
    except OSError:
        pass
    return {"steps": steps, "images": images, "duration_ms": last}


def listed() -> list[dict[str, Any]]:
    """Every demonstration on the disk, the newest first."""
    try:
        names = [entry.name for entry in folder().iterdir()]
    except OSError:
        return []
    return sorted((row for name in names if (row := one(name)) is not None), key=lambda row: -row["started_at"])


def delete(id: str) -> bool:
    """Delete the files of a demonstration; whether they are gone."""
    from openprogram.host._platform.filesystem import remove_tree

    path = _folder_of(id)
    if path is None:
        return True
    # Without this file it is no demonstration any more, so one that is deleted half way is not listed again.
    (path / "session.json").unlink(missing_ok=True)
    remove_tree(path, ignore_errors=True)
    return not path.exists()


__all__ = ["ANY_SHOWN", "NOT_STEPS", "SPACE", "TAG", "delete", "document", "documents_of", "folder", "listed", "named_in", "one",
           "shown_as"]
