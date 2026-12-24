"""Files a conversation keeps in its ``files/``, before the message that names them is written.

An upload, a picture or the whole of a long result has its place first and is
named afterwards, in the text or the metadata of a node. Until then its record
holds it (``Write.hold``); that node takes it over, and a purge of the last node
that names it removes it.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any

from openprogram.host._platform.filesystem import plain_path
from openprogram.state.store.record.files import Kept, stored_name
from openprogram.state.store.record.packing import dumps, loads
from openprogram.state.store.record.record import RECORD, Record, folder_name, id_of, open_record, record_at
from openprogram.state.store.record.schema import HELD

from ..conversation import Conversation, being_written


def _record(folder: Path) -> Record:
    """The record in the folder of a conversation. One begun before its first message is a draft no list shows."""
    if not os.path.exists(folder / RECORD):
        session_id = id_of(folder.name)
        if folder_name(session_id) != folder.name:
            raise FileNotFoundError(folder / RECORD)    # a very long id is not in the name
        return open_record(session_id, create=True, root=folder.parent)
    record = record_at(folder)
    return open_record(record.session_id, root=folder.parent) if folder_name(record.session_id) == folder.name else record


def _name_of(record: Record, stored: str) -> Path:
    """The path of a file as a text says it. With the prefix Windows opens a long one by, the text would not name a file of here."""
    return Path(plain_path(record.files.path(stored)))


def hold(session_dir: str | os.PathLike[str], content: bytes | str | os.PathLike[str], *, name: str | None = None,
         type: str | None = None, attached: bool = False) -> Path:
    """Keep ``content``, bytes or the path of a file, in the conversation's folder; the path to name it by.

    ``attached``: the node will have it as an attachment (a marker, or its
    metadata), which keeps it also when nobody holds it any more. The same
    content is then held once, and looking at a message again writes nothing.
    """
    record = _record(Path(session_dir))
    if attached and isinstance(content, bytes):
        stored = stored_name(hashlib.sha256(content).hexdigest(), name, type)
        if record.item(HELD, stored) is not None and record.files.path(stored).is_file():
            return _name_of(record, stored)
        if (writing := being_written(record.path)) is not None:
            # Inside a write no purge comes between: the node takes over a file another one names, or is that one itself.
            with writing.writing() as w:
                named = w.sql("SELECT 1 FROM file WHERE stored=?", (stored,)).fetchone()
            if named is not None and record.files.path(stored).is_file():
                return _name_of(record, stored)
    kept: Kept = record.keep(content, name=name, type=type)
    with Conversation(record, record.session_id).writing(durable=False) as w:
        return _name_of(record, w.hold(kept))


def carry(source: str | os.PathLike[str], target: str | os.PathLike[str], value: Any) -> Any:
    """``value``, part of a node of the conversation in ``source``, for its copy in the one in ``target``: the files
    it names are held there under the paths the copy names them by."""
    source, target = Path(source), Path(target)
    text = value if isinstance(value, str) else dumps(value)
    if source.name not in text or "files" not in text:
        return value
    theirs, ours = _record(source), _record(target)
    text, names = theirs.files.portable(text)
    if names:
        kept = theirs.read(lambda db: {stored for stored, in db.execute("SELECT DISTINCT stored FROM file")})
        with Conversation(ours, ours.session_id).writing(durable=False) as w:
            for named in names:
                if named.stored in kept:
                    w.hold_from(theirs.files, named.stored)
    text = ours.files.placed(text, json_text=not isinstance(value, str))
    return text if isinstance(value, str) else loads(text)


__all__ = ["carry", "hold"]
