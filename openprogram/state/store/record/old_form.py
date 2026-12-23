"""Which conversations are still in the form before this one (``operations/convert_records`` converts them).

Until one is converted nobody makes another with its id, and no conversation of
another app is brought in: it may be one of those that wait.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from openprogram.host._platform.filesystem import read_json_or_none

from .database import StoreError

#: Where the conversion works, and the list it keeps there, in the folder of the conversations.
WORK, LIST = ".converting", "list.json"


class StillOld(StoreError):
    """The conversation is there, and is not converted yet."""


def noted(root: str | os.PathLike[str]) -> dict[str, Any]:
    """What the conversion wrote last; ``begun`` is False before its first step."""
    found = read_json_or_none(Path(root) / WORK / LIST)
    found = found if isinstance(found, dict) else {}
    return {"begun": bool(found), **{name: found.get(name) or kind() for name, kind in (
        ("conversations", list), ("refused", dict), ("failed", dict))}}


def any_waits(root: str | os.PathLike[str]) -> bool:
    """Whether there is one the conversion will still come to by itself."""
    told = noted(root)
    if not told["begun"]:
        return _has_old_folders(root)
    return any(about.get("id") not in told["refused"] and about.get("id") not in told["failed"]
               for about in told["conversations"])


def is_old(root: str | os.PathLike[str], session_id: str) -> bool:
    """Whether this conversation is there in the old form only."""
    told = noted(root)
    if not told["begun"]:
        return any(folder.name == session_id for folder in _old_folders(root))
    return any(about.get("id") == session_id for about in told["conversations"])


def _has_old_folders(root: str | os.PathLike[str]) -> bool:
    return next(_old_folders(root), None) is not None


def _old_folders(root: str | os.PathLike[str]):
    """The folders of conversations as the former program placed them: ``projects/<project>/chats/<id>``."""
    for chats in Path(root).parent.glob("projects/*/chats"):
        for folder in chats.iterdir():
            if folder.name[0] != "." and folder.is_dir():
                yield folder


__all__ = ["LIST", "WORK", "StillOld", "any_waits", "is_old", "noted"]
