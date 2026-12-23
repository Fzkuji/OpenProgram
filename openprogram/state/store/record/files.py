"""``files/`` beside a record: attachments, pictures, and texts too large for a cell.

A file is named by its SHA-256 and its extension and never changes. It is
written and flushed before the write that names it, takes its final name inside
that write, and goes when a purge takes the last row that names it.
"""
from __future__ import annotations

import hashlib
import logging
import mimetypes
import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import zstandard

from openprogram.host._platform.filesystem import O_BINARY, replace_file, restrict_directory_to_user, sync_directory

from .database import flush_file
from .packing import dumps, frame, loads, pack, unpack

_log = logging.getLogger(__name__)

#: A packed text longer than this is a file: it would fill the journal by itself.
LARGE = 1_000_000
#: The form ``text-file`` or ``json-file`` of a cell: it holds the name of the file with the packed text.
IN_FILE = "-file"
#: The type of such a file, which tells it from an attachment.
PACKED_TEXT = "application/x-openprogram-text+zstd"

_STORED = re.compile(r"[0-9a-f]{64}(\.[a-z0-9]{1,16})?")
_EXTENSION = re.compile(r"\.[a-z0-9]{1,16}")
_BLOCK = 1 << 20


@dataclass(frozen=True, slots=True)
class Kept:
    """A file that is on the disk and that no node names yet."""

    stored: str
    size: int
    name: str | None
    type: str | None
    temporary: str


@dataclass(frozen=True, slots=True)
class Packed:
    """A value ready for a cell, made before the write so that packing holds up nobody."""

    form: str
    size: int
    data: str | bytes
    kept: Kept | None = None


def is_stored_name(name: Any) -> bool:
    return isinstance(name, str) and _STORED.fullmatch(name) is not None


def _extension(name: str | None, type: str | None) -> str:
    for candidate in (os.path.splitext(name or "")[1].lower(), mimetypes.guess_extension(type or "") or ""):
        if _EXTENSION.fullmatch(candidate):
            return candidate
    return ""


class Files:
    """The folder ``files/`` of one record."""

    def __init__(self, folder: str) -> None:
        self.folder = os.path.join(folder, "files")
        self._entries_changed = False

    def path(self, stored: str) -> Path:
        if not is_stored_name(stored):
            raise ValueError(f"not the name of a stored file: {stored!r}")
        return Path(self.folder, stored)

    def keep(self, content: bytes | str | os.PathLike[str], *, name: str | None = None,
             type: str | None = None) -> Kept:
        """Bring ``content``, bytes or the path of a file, to the disk. Done outside the write."""
        if not os.path.isdir(self.folder):
            os.makedirs(self.folder, exist_ok=True)
            restrict_directory_to_user(self.folder)
            sync_directory(os.path.dirname(self.folder))
        temporary = os.path.join(self.folder, f".{uuid.uuid4().hex}.tmp")
        digest, size = hashlib.sha256(), 0
        try:
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | O_BINARY, 0o600)
            with os.fdopen(descriptor, "wb") as target:
                if isinstance(content, bytes):
                    blocks = iter((content,))
                    source = None
                else:
                    source = open(content, "rb")
                    blocks = iter(lambda: source.read(_BLOCK), b"")
                try:
                    for block in blocks:
                        digest.update(block)
                        size += len(block)
                        target.write(block)
                finally:
                    if source is not None:
                        source.close()
                target.flush()
                flush_file(target.fileno())
        except BaseException:
            self.discard(temporary)
            raise
        return Kept(digest.hexdigest() + _extension(name, type), size, name, type, temporary)

    def publish(self, kept: Kept) -> None:
        """Give a kept file its name, inside the write that adds its row: a purge of the same content cannot run now."""
        target = self.path(kept.stored)
        if not os.path.exists(kept.temporary):
            if target.exists():
                return  # the same one was named before
            raise FileNotFoundError(kept.temporary)
        replace_file(kept.temporary, target)
        self._entries_changed = True

    def share(self, stored: str, other: "Files") -> None:
        """Take over a file of another record. Its content never changes, so one copy on the disk serves both.

        One that is missing there is missing here too: its text is lost, and nothing else.
        """
        source, target = other.path(stored), self.path(stored)
        if not source.exists():
            _log.warning("%s is missing", source)
            return
        target.parent.mkdir(exist_ok=True)
        restrict_directory_to_user(target.parent)
        if not target.exists():
            try:
                os.link(source, target)
            except OSError:     # a file system without links
                self.publish(self.keep(source, name=stored))
        self._entries_changed = True

    def flush(self) -> None:
        """Bring the names of new files to the disk, before the journal that mentions them."""
        if self._entries_changed:
            self._entries_changed = False
            sync_directory(self.folder)

    def read(self, stored: str) -> bytes:
        return self.path(stored).read_bytes()

    @staticmethod
    def discard(path: str) -> bool:
        """Remove a file. ``False`` when Windows refuses because somebody has it open."""
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        except OSError:
            return False
        return True

    # -- values ----------------------------------------------------------------

    def packed(self, value: Any) -> Packed:
        """``value`` as a body or a part takes it: a text as itself, anything else as JSON."""
        form = "text" if isinstance(value, str) else "json"
        text = value if isinstance(value, str) else dumps(value)
        cell = pack(text)
        if len(cell) <= LARGE:
            return Packed(form, len(text), cell)
        kept = self.keep(cell if isinstance(cell, bytes) else frame(text), name="text.zst", type=PACKED_TEXT)
        return Packed(form + IN_FILE, len(text), kept.stored, kept)

    def value(self, form: str | None, data: Any) -> Any:
        """What a cell of this form holds.

        A file that is missing or damaged is named in the place of its text:
        one lost file does not make the rest of the conversation unreadable.
        """
        if form is not None and form.endswith(IN_FILE):
            try:
                text = unpack(self.read(data))
            except (FileNotFoundError, zstandard.ZstdError) as error:
                _log.warning("a text of %s cannot be read: %r", self.folder, error)
                return f"[missing: files/{data}]"
        else:
            text = unpack(data)
        return loads(text) if form is not None and form.startswith("json") else text


__all__ = ["Files", "IN_FILE", "Kept", "LARGE", "PACKED_TEXT", "Packed", "is_stored_name"]
