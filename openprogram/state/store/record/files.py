"""``files/`` beside a record: attachments, pictures, and texts too large for a cell.

A file is named by its SHA-256 and its extension and never changes. It is
written and flushed before the write that names it, takes its final name inside
that write, and goes when a purge takes the last row that names it. One that
is needed before its message is written, such as an upload the text of the
message names, is held (``Write.hold``) until a node names it.

A stored text or attribute says :data:`HOME` where it means the folder of this
conversation, so a record that is moved, restored or copied still finds its
files. Who writes and who reads has the whole path.
"""
from __future__ import annotations

import hashlib
import json
import logging
import mimetypes
import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

import zstandard

from openprogram.host._platform.filesystem import (
    O_BINARY, filesystem_path, plain_path, replace_file, restrict_directory_to_user, sync_directory,
)

from .database import flush_file
from .packing import dumps, frame, loads, pack, unpack

_log = logging.getLogger(__name__)

#: A packed text longer than this is a file: it would fill the journal by itself.
LARGE = 1_000_000
#: The form ``text-file`` or ``json-file`` of a cell: it holds the name of the file with the packed text.
IN_FILE = "-file"
#: The type of such a file, which tells it from an attachment.
PACKED_TEXT = "application/x-openprogram-text+zstd"

#: What a stored text says in the place of the conversation's folder. ``real`` where it was named without
#: symbolic links, ``json`` where it stood in a JSON string and that is spelled differently.
HOME = "{openprogram:conversation"
_HOMES = ("}", ":real}", ":json}", ":real:json}")

_STORED = re.compile(r"[0-9a-f]{64}(\.[a-z0-9]{1,16})?")
#: A file of this conversation in a stored text; the first group is there when it stands in the marker of an attachment.
_NAMED = re.compile(r'(@(?:preview)?json\s*\\*")?\{openprogram:conversation[a-z:]*\}[\\/]+files[\\/]+'
                    r'([0-9a-f]{64}(?:\.[a-z0-9]{1,16})?)')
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
    names: tuple["Named", ...] = ()


class Named(NamedTuple):
    """A file of ``files/`` that a text names."""

    stored: str
    attached: bool              # in the marker of an attachment, or in attributes
    home: str | None = None     # the folder of the other conversation it is taken over from


def is_stored_name(name: Any) -> bool:
    return isinstance(name, str) and _STORED.fullmatch(name) is not None


def stored_name(digest: str, name: str | None = None, type: str | None = None) -> str:
    """What a content is called in ``files/``: its SHA-256 and the extension of its name or its type."""
    return digest + _extension(name, type)


def _extension(name: str | None, type: str | None) -> str:
    for candidate in (os.path.splitext(name or "")[1].lower(), mimetypes.guess_extension(type or "") or ""):
        if _EXTENSION.fullmatch(candidate):
            return candidate
    return ""


class Files:
    """The folder ``files/`` of one record."""

    def __init__(self, folder: str, *, scratch: bool = False) -> None:
        self.home = plain_path(folder)
        # In a record nobody can see yet, the flush of the whole of it also empties the cache of the drive.
        self._scratch = scratch
        self.folder = os.path.join(self.home, "files")
        self._entries_changed = False
        self._spelled: list[tuple[str, str]] | None = None
        self._elsewhere: tuple[str, re.Pattern[str]] | None = None

    def path(self, stored: str) -> Path:
        if not is_stored_name(stored):
            raise ValueError(f"not the name of a stored file: {stored!r}")
        return Path(filesystem_path(os.path.join(self.folder, stored)))

    def keep(self, content: bytes | str | os.PathLike[str], *, name: str | None = None,
             type: str | None = None) -> Kept:
        """Bring ``content``, bytes or the path of a file, to the disk. Done outside the write."""
        self._make_folder()
        temporary = filesystem_path(os.path.join(self.folder, f".{uuid.uuid4().hex}.tmp"))
        digest, size = hashlib.sha256(), 0
        try:
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | O_BINARY, 0o600)
            with os.fdopen(descriptor, "wb") as target:
                if isinstance(content, bytes):
                    blocks = iter((content,))
                    source = None
                else:
                    source = open(filesystem_path(content), "rb")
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
                (os.fsync if self._scratch else flush_file)(target.fileno())
        except BaseException:
            self.discard(temporary)
            raise
        return Kept(stored_name(digest.hexdigest(), name, type), size, name, type, temporary)

    def _make_folder(self) -> None:
        folder = filesystem_path(self.folder)
        if not os.path.isdir(folder):
            os.makedirs(folder, exist_ok=True)
            restrict_directory_to_user(folder)
            sync_directory(self.home)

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
        self._make_folder()
        if not target.exists():
            try:
                os.link(source, target)
            except FileNotFoundError:   # a purge took it since
                _log.warning("%s is missing", source)
                return
            except OSError:     # a file system without links
                try:
                    kept = self.keep(source, name=stored)
                except FileNotFoundError:
                    _log.warning("%s is missing", source)
                    return
                self.publish(kept)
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
            os.unlink(filesystem_path(path))
        except FileNotFoundError:
            pass
        except OSError:
            return False
        return True

    # -- the folder in a text --------------------------------------------------

    def _spellings(self) -> list[tuple[str, str]]:
        """How a text may name the folder, longest first: ``/tmp/x`` is a piece of ``/private/tmp/x``."""
        if self._spelled is None:
            real = os.path.realpath(self.home)
            forms = [self.home, real, *(json.dumps(path, ensure_ascii=False)[1:-1] for path in (self.home, real))]
            self._spelled = sorted(((HOME + mark, form) for mark, form in zip(_HOMES, forms)), key=lambda pair: -len(pair[1]))
        return self._spelled

    def portable(self, text: str, *, attached: bool = False) -> tuple[str, tuple[Named, ...]]:
        """``text`` as it is stored, and the files it names. ``attached``: it is attributes, not something written.

        An attachment that lies with another conversation, because its message
        was sent on, is named as one of this conversation, which takes it over.
        """
        homes: dict[str, str] = {}
        if self._elsewhere is None:
            root = os.path.dirname(self.home)
            forms = {form for path in (root, os.path.realpath(root)) for form in (path, json.dumps(path, ensure_ascii=False)[1:-1])}
            self._elsewhere = os.path.basename(root), re.compile(
                r'(@(?:preview)?json\s*\\*")?(%s)([\\/]+)([^\\/"]+)([\\/]+files[\\/]+)([0-9a-f]{64}(?:\.[a-z0-9]{1,16})?)' % "|".join(
                    re.escape(form) for form in sorted(forms, key=len, reverse=True)))
        near, pattern = self._elsewhere
        if near in text and "files" in text:
            def take(match: re.Match[str]) -> str:
                marker, form, slash, name, rest, stored = match.groups()
                if name == os.path.basename(self.home) or not (attached or marker):
                    return match[0]
                homes[stored] = os.path.join(os.path.dirname(self.home), name)
                return f"{marker or ''}{form}{slash}{os.path.basename(self.home)}{rest}{stored}"
            text = pattern.sub(take, text)
        if os.path.basename(self.home) in text:
            for mark, form in self._spellings():
                for separator in {os.sep, json.dumps(os.sep)[1:-1]}:
                    text = text.replace(form + separator, mark + separator)
        if HOME not in text:
            return text, ()
        found: dict[str, bool] = {}
        for marker, stored in _NAMED.findall(text):
            found[stored] = attached or bool(marker) or found.get(stored, False)
        return text, tuple(Named(stored, on, homes.get(stored)) for stored, on in found.items())

    @staticmethod
    def named_in(text: str) -> set[str]:
        """The files of this conversation a stored text names."""
        return {stored for _marker, stored in _NAMED.findall(text)} if HOME in text else set()

    def placed(self, text: Any, *, json_text: bool = False) -> Any:
        """A stored text with the folder as it is now. ``json_text``: it is JSON, and stays so in a folder whose
        name JSON spells differently (Windows), also when it was stored where that was not so."""
        if isinstance(text, str) and HOME in text:
            for mark, form in self._spellings():
                text = text.replace(mark, json.dumps(form, ensure_ascii=False)[1:-1] if json_text and "json" not in mark else form)
        return text

    def facts(self, cell: Any) -> Any:
        """The value of a cell with attributes."""
        return None if cell is None else loads(self.placed(unpack(cell), json_text=True))

    # -- values ----------------------------------------------------------------

    def packed(self, value: Any) -> Packed:
        """``value`` as a body or a part takes it: a text as itself, anything else as JSON."""
        form = "text" if isinstance(value, str) else "json"
        text = value if isinstance(value, str) else dumps(value)
        size = len(text)
        text, names = self.portable(text)
        cell = pack(text)
        if len(cell) <= LARGE:
            return Packed(form, size, cell, None, names)
        kept = self.keep(cell if isinstance(cell, bytes) else frame(text), name="text.zst", type=PACKED_TEXT)
        return Packed(form + IN_FILE, size, kept.stored, kept, names)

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
        as_json = form is not None and form.startswith("json")
        text = self.placed(text, json_text=as_json)
        return loads(text) if as_json else text


__all__ = ["Files", "HOME", "IN_FILE", "Kept", "LARGE", "Named", "PACKED_TEXT", "Packed", "is_stored_name", "stored_name"]
