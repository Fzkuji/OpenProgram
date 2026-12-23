"""The files beside an old conversation, and which message each belongs to.

::

    media/<sha256>.<ext>    pictures of a message or a result, named in its metadata
    large_nodes/<key>.txt   the whole of a text a request shows shortened, named in its metadata
    tool_results/<name>     the whole of a result, named in the text the model read
    workdir/attachments/    what the owner attached, named in the text of the message

Texts name these files by their old path. The new part keeps it, so that a
reader of such a text can find the content.
"""
from __future__ import annotations

import os
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from openprogram.host._platform.filesystem import deep_directory, filesystem_path, plain_path, walk
from openprogram.state.store.record.old_form import there

from .old_view import Node, extra_of, facts

RESULTS = "tool_results"
ATTACHMENTS = os.path.join("workdir", "attachments")
_SAVED = re.compile(r"Full text saved to (.+?[/\\]tool_results[/\\][A-Za-z0-9._-]+) \(")


class OldFiles:
    """Answers for one conversation. ``unread`` counts the files a message names and that are not there."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder = deep_directory(folder)
        self._media = {path.stem: path for path in _inside(folder / "media")}
        self._large = {path.name: path for path in _inside(folder / "large_nodes")}
        #: Named inside a text only.
        self._mentioned = {path.name: (path, use) for part, use in ((RESULTS, "result"), (ATTACHMENTS, "attachment"))
                           for path in _inside(folder / part, of_a_person=use == "attachment")}
        self.missing = 0

    def of(self, node: Node) -> Iterator[tuple[Path, str, dict[str, Any]]]:
        """The files of a message: where each is, its name, and the attributes of its part."""
        about = facts(node)
        for record in about.get("media") or ():
            if isinstance(record, dict) and record.get("sha"):
                path = self._media.get(str(record["sha"])) or _elsewhere(record.get("path"))
                if path is not None:
                    yield path, path.name, {"use": "media", "path": record.get("path") or plain_path(path)}
                else:
                    self.missing += 1
        spilled = about.get("spilled")
        if isinstance(spilled, dict) and spilled.get("path"):
            path = self._large.get(os.path.basename(spilled["path"])) or _elsewhere(spilled["path"])
            if path is not None:
                yield path, path.name, {"use": "whole", "path": spilled["path"]}
            else:
                self.missing += 1
        if self._mentioned:
            texts = "\n".join(_texts(node))
            for name, (path, use) in self._mentioned.items():
                if name in texts:
                    yield path, name, {"use": use, "path": plain_path(path)}
        # Results made before a conversation kept its own lie in the folder the profile shares.
        for text in _texts(node):
            for named in dict.fromkeys(_SAVED.findall(text)) if RESULTS in text else ():
                path = None if os.path.basename(named) in self._mentioned else _elsewhere(named)
                if path is not None:
                    yield path, path.name, {"use": "result", "path": named}


def _texts(node: Node) -> Iterator[str]:
    for value in (node.get("output"), (facts(node).get("model_call") or {}).get("result")):
        if isinstance(value, str):
            yield value
    if node.get("role") != "code":
        for attachment in extra_of(node).get("attachments") or ():
            yield str(attachment)


def _inside(folder: Path, *, of_a_person: bool = False) -> list[Path]:
    """The files in a folder of the conversation. What cannot be listed or read raises ``OSError``.

    Except in the working folder: what a person put there and took the permission from is not there for the conversation.
    """
    def raised(error: OSError) -> None:
        if not (of_a_person and isinstance(error, PermissionError)):
            raise error
    found = []
    try:
        if there(folder) is None:
            return []
        for directory, _folders, names in walk(folder, onerror=raised):
            for path in (Path(directory, name) for name in names if name[0] != "."):
                if path.is_file() and not path.is_symlink() and (not of_a_person or _can_be_read(path)):
                    found.append(path)
    except PermissionError as error:
        raised(error)
    return sorted(found)


def _can_be_read(path: Path) -> bool:
    try:
        open(path, "rb").close()
    except PermissionError:
        return False
    return True


def _elsewhere(path: Any) -> Path | None:
    """A file the metadata names outside this folder: the conversation was moved since."""
    found = Path(filesystem_path(path)) if isinstance(path, str) and path else None
    return found if found is not None and found.is_file() else None


__all__ = ["OldFiles"]
