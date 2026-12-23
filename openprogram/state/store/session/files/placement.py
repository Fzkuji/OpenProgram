"""Where the conversations are: each in its own folder, whatever its project.

``<state>/conversations/<name of the id>/`` holds ``record.sqlite`` and the
files beside it. The project is a field of the record, so a conversation that
changes its project moves nowhere.
"""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Iterator

from openprogram.state.store.record.record import RECORD, id_of, record_at
from openprogram.state.store.record.record import is_deleted as record_is_deleted


# Asked at every read and write of a conversation, so it builds no ``Path``:
# that costs more than the ``stat`` it is for.
def session_looks_present(path: Path) -> bool:
    return os.path.exists(os.path.join(path, RECORD))


@lru_cache(maxsize=64)     # asked several times in every read and write
def conversations_of(root: str | os.PathLike[str]) -> Path:
    """The folder of the records of the store whose files are at ``root``.

    ``<state>/conversations`` for ``<state>/projects``, wherever a state directory
    is, and a folder inside for any other root, so that two stores share no catalog.
    """
    root = Path(root)
    return (root.parent if root.name == "projects" else root) / "conversations"


def is_deleted(root: Path, session_id: str) -> bool:
    """Whether the owner removed this conversation: its record left a mark."""
    return record_is_deleted(conversations_of(root), session_id)


def iter_session_dirs(root: Path) -> Iterator[tuple[str, Path]]:
    """Every conversation of the store at ``root`` with its folder, in the order of the folders' names."""
    folder = conversations_of(root)
    try:
        with os.scandir(folder) as entries:
            names = sorted(entry.name for entry in entries if not entry.name.startswith(".") and entry.is_dir())
    except OSError:
        return
    for name in names:
        if session_looks_present(folder / name):
            # The name of a very long id holds only its beginning.
            yield (record_at(folder / name).session_id if "%%" in name else id_of(name)), folder / name
