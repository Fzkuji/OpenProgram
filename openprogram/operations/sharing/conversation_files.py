"""Which files a conversation's messages name may leave this computer with it.

A message can name any file the App shows its owner. Of OpenProgram's own
folder only what this conversation keeps, or its channel brought, goes along;
of any other folder nothing hidden or named like a secret. A link copies the
files beside its page (``snapshots.py``); an exported page has its pictures
inside, so it stays one file.
"""
from __future__ import annotations

import base64
from pathlib import Path

from openprogram.operations.sharing import pages
from openprogram.state import attachments

#: The pictures of an exported page: one above the first size, or those above the total, are only named.
MAX_PICTURE_BYTES = 10 * 1024 * 1024
MAX_PICTURES_BYTES = 40 * 1024 * 1024
_PICTURES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp",
             ".bmp": "image/bmp", ".avif": "image/avif"}


class ConversationFiles:
    def __init__(self, session_id: str) -> None:
        self._session = session_id
        self._roots = attachments.readable_roots(session_id)

    def find(self, path: str) -> Path | None:
        """The file a message names with ``path``; ``None`` when it is gone or the App does not show it."""
        return attachments.resolve_session_attachment(path, self._session, self._roots)

    def admitted(self, path: Path, name: str) -> bool:
        """Whether somebody else may have the file. ``name`` is what an attachment is called;
        the conversation keeps it under a name made of its content."""
        if not pages.named_openly(name) or not pages.named_openly(path.name):
            return False
        if attachments.kept_file(path, self._session) is not None:
            return True
        if attachments.resolve_within(path, attachments._channel_attachment_dirs()) is not None:
            return attachments._delivers_to_channel(self._session)
        around = [root if root != path else root.parent for root in map(Path, self._roots) if path.is_relative_to(root)]
        return bool(around) and pages.PageRoot(max(around, key=lambda root: len(root.parts))).admits(path)


class EmbeddedPictures:
    """The ``file_address`` of an exported page: a picture as a ``data:`` address, ``""`` for anything else."""

    def __init__(self, session_id: str) -> None:
        self._session = session_id
        self._files: ConversationFiles | None = None
        self._known: dict[str, str] = {}
        self._left = MAX_PICTURES_BYTES

    def __call__(self, path: str, name: str = "") -> str:
        kind = _PICTURES.get(Path(name or path).suffix.lower())
        if kind is None:
            return ""
        if path not in self._known:
            self._known[path] = self._address(path, name, kind)
        return self._known[path]

    def _address(self, path: str, name: str, kind: str) -> str:
        try:
            self._files = self._files or ConversationFiles(self._session)
            found = self._files.find(path)
            if found is None or not self._files.admitted(found, name or found.name):
                return ""
            size = found.stat().st_size
            if size > min(MAX_PICTURE_BYTES, self._left):
                return ""
            self._left -= size
            return f"data:{kind};base64,{base64.b64encode(found.read_bytes()).decode()}"
        except (OSError, ValueError):
            return ""


__all__ = ["MAX_PICTURES_BYTES", "MAX_PICTURE_BYTES", "ConversationFiles", "EmbeddedPictures"]
