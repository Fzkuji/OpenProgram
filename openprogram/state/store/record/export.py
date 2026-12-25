"""A record as files anybody can read: ``record.jsonl``, one JSON object in a line, and ``files/``.

The first line names the format. Then comes each node with its parts and
bodies, each file row and each named value. Edges and references are numbers
``n``, and an import keeps them.
"""
from __future__ import annotations

import hashlib
import logging
import shutil
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from . import reading
from .database import NeedsNewer
from .files import PACKED_TEXT, is_stored_name
from .packing import dumps, loads, pack
from .record import Record, open_record
from .removal import discard_new, without_name
from .schema import COLUMNS, ENDED, FEATURES, OPEN, OUTPUT, PRINTED, ROLES, SIDES
from .write import Write, now

_log = logging.getLogger(__name__)

FORMAT = 1
LINES = "record.jsonl"
#: What only this installation can use: its processes, its operations, the transcripts it follows.
_LOCAL = {"clean", "fork", "held", "op", "source"}
_LOCAL_PREFIXES = ("run.", "step.")
_LOCAL_FIELDS = {"id", "forked_from", "removed"}
#: What stays of a message that was withdrawn.
_KEPT = ("n", "id", "role", "kind", "predecessor", "caller", "depth", "created", "ended", "hidden")


def export(record: Record, folder: str | Path, *, withdrawn: bool = False) -> Path:
    """Write a record to a new folder; the path of its ``record.jsonl``.

    An export is made to be passed on, so a message that was deleted or
    rewound is an empty row in it, with what it called, what was made from it
    and the summaries that cover it, unless ``withdrawn`` is set.
    """
    folder = Path(folder)
    folder.mkdir(parents=True)
    path = folder / LINES
    stored = set()
    try:
        with open(path, "w", encoding="utf-8", newline="\n") as out:
            for line in lines(record, withdrawn=withdrawn):
                out.write(dumps(line) + "\n")
                if "file" in line:
                    stored.add(line["file"]["stored"])
        for name in sorted(stored):
            (folder / "files").mkdir(exist_ok=True)
            shutil.copyfile(record.files.path(name), folder / "files" / name)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)   # half of an export looks like a whole one
        raise
    return path


def lines(record: Record, *, withdrawn: bool = False) -> Iterator[dict[str, Any]]:
    """The objects of an export, one after the other."""
    yield {"openprogram_record": FORMAT, "id": record.session_id}
    after = 0
    left_out: set[int] = set() if withdrawn else record.read(_left_out)
    while True:
        found = record.read(lambda db, after=after: _nodes(db, record, after))
        if not found:
            break
        for node in found:
            if node["n"] in left_out or ("hidden" in node and not withdrawn):
                left_out.add(node["n"])
                node = {**{key: value for key, value in node.items() if key in _KEPT}, "status": "purged"}
            for part in node.get("parts", ()) if left_out else ():
                if part["type"] == "view":      # a shortened result is a piece of the result
                    part["text"] = dumps([entry for entry in loads(part["text"]) if entry[0] not in left_out])
            yield {"node": node}
        after = found[-1]["n"]
    for name in ("file", "item"):
        statement = f"SELECT {','.join(COLUMNS[name])} FROM {name}"
        for row in record.read(lambda db, statement=statement: db.execute(statement).fetchall()):
            values = dict(zip(COLUMNS[name], row))
            if values["node"] in left_out or values.get("type") == PACKED_TEXT:
                continue    # a packed text is in its node
            if name == "file" and not record.files.path(values["stored"]).exists():
                _log.warning("%s has lost the file %s", record.path, values["stored"])
                continue
            if name == "item":
                if values["value"] is None or _is_local(values["space"], values["key"]):
                    continue
                values["value"] = reading.json_cell(values["value"])
                if values["space"] == "branch":
                    values["value"] = without_name(values["value"], left_out)
                del values["changed"]
            yield {name: {key: value for key, value in values.items() if value is not None}}


def _left_out(db: sqlite3.Connection) -> set[int]:
    gone = reading.withdrawn(db)
    return gone | reading.summaries_of(db, gone)


def _is_local(space: str, key: str) -> bool:
    return space in _LOCAL or space.startswith(_LOCAL_PREFIXES) or (space == "field" and key in _LOCAL_FIELDS)


def _nodes(db: sqlite3.Connection, record: Record, after: int) -> list[dict[str, Any]]:
    found = []
    size = 0
    for row in db.execute(f"SELECT {','.join(COLUMNS['node'])} FROM node WHERE n>? ORDER BY n", (after,)):
        node = {key: value for key, value in zip(COLUMNS["node"], row) if value is not None and key != "changed"}
        if "attrs" in node:
            node["attrs"] = reading.json_cell(node["attrs"])
        live = reading.streamed(db, node["n"]) if row[COLUMNS["node"].index("ended")] is None else {}
        parts = []
        for idx, type, form, ref, text, attrs in db.execute(
                "SELECT idx, type, form, ref, text, attrs FROM part WHERE node=? ORDER BY idx", (node["n"],)):
            part = {"idx": idx, "type": type, "ref": ref, "attrs": reading.json_cell(attrs)}
            if form == "open":
                part["open"], part["text"] = True, live.get(idx, ("", 0))[0]
            elif form is not None:
                part["text"] = record.files.value(form, text)
            parts.append({key: value for key, value in part.items() if value is not None})
        if parts:
            node["parts"] = parts
        bodies = db.execute("SELECT id, form, data FROM body WHERE id BETWEEN ?1 AND ?1 + 15", (node["n"] * SIDES,)).fetchall()
        if bodies:
            node["bodies"] = {str(id % SIDES): record.files.value(form, data) for id, form, data in bodies}
        if PRINTED in live:
            node.setdefault("bodies", {}).setdefault(str(OUTPUT), live[PRINTED][0])
        size += 200 + sum(len(part.get("text", "")) for part in parts) + sum(len(cell or "") for *_, cell in bodies)
        found.append(node)
        if size > 4_000_000:
            break
    return found


#: What a line raises that is JSON but not what an export writes.
_WRONG = (LookupError, TypeError, AttributeError, OverflowError, RecursionError,
          sqlite3.IntegrityError, sqlite3.InterfaceError, sqlite3.ProgrammingError)


def import_record(folder: str | Path, session_id: str | None = None, *, root: str | Path | None = None) -> Record:
    """Make a conversation of an exported folder, under its own id or another one.

    A reply that was running becomes ``interrupted``. Every file is checked
    against its name. ``ValueError`` when a line is wrong; nothing is left then.
    """
    folder = Path(folder)
    with open(folder / LINES, encoding="utf-8") as source:
        head = loads(source.readline())
        if not isinstance(head, dict) or head.get("openprogram_record") != FORMAT:
            raise ValueError(f"{folder / LINES} is not a record this version can read")
        session_id = session_id or head.get("id")
        if not isinstance(session_id, str):
            raise ValueError(f"{folder / LINES} names no conversation")
        record = open_record(session_id, create=True, root=root)
        if record.read(reading.is_begun):
            raise FileExistsError(session_id)
        try:
            with record.write() as w:
                if reading.is_begun(w._db):
                    raise FileExistsError(session_id)
                for number, line in enumerate(source, 2):
                    try:
                        _add(w, record, folder, loads(line))
                    except _WRONG as error:
                        raise ValueError(f"line {number} of {folder / LINES} is wrong: {error!r}") from error
                if w.get("field", "created") is None:
                    w.put("field", "created", now())
                w.put("field", "id", session_id)
        except BaseException:
            discard_new(record)
            raise
    return record


def _add(w: Write, record: Record, folder: Path, line: dict[str, Any]) -> None:
    (kind, values), = line.items()
    if kind == "node":
        _add_node(w, values)
    elif kind == "file":
        stored = values["stored"]
        if not is_stored_name(stored):
            raise ValueError(f"not the name of a stored file: {stored!r}")
        path = folder / "files" / stored
        with open(path, "rb") as handle:
            if hashlib.file_digest(handle, "sha256").hexdigest() != stored[:64]:
                raise ValueError(f"{path} is not the file it was")
        record.files.publish(record.files.keep(path, name=stored))
        # A text that names the file may have added its row already, without the name and the type.
        w.sql("DELETE FROM file WHERE stored=? AND node=?", (stored, values["node"]))
        w.rows("file", [tuple(values.get(column) for column in COLUMNS["file"])])
    elif kind == "item":
        if values["space"] == "format" and values["key"] not in FEATURES:
            raise NeedsNewer(f"{folder} uses {values['key']}, which version {values['value'].get('since')} understands")
        if not _is_local(values["space"], values["key"]):
            w.put(values["space"], values["key"], values["value"], node=values.get("node"))


def _add_node(w: Write, values: dict[str, Any]) -> None:
    n = values["n"]
    if values["role"] not in ROLES or values["status"] not in OPEN | ENDED or values.get("kind") not in (None, "summary"):
        raise ValueError(f"not a message this version can read: {values.get('id')!r}")
    before = values.get("predecessor")
    if before is not None and not before < n:
        raise ValueError(f"message {values.get('id')!r} does not follow {before}")      # a circle has no end
    values["depth"] = 1 if before is None else w._depth_of(before) + 1
    if values["status"] in OPEN:
        values["status"], values["ended"] = "interrupted", w.stamp
    attrs = values.get("attrs")
    w.rows("node", [tuple(
        w.stamp if column == "changed" else pack(dumps(attrs)) if column == "attrs" and attrs else values.get(column)
        for column in COLUMNS["node"])])
    for part in values.get("parts", ()):
        attrs = {**part.get("attrs", {}), **({"cut": True} if part.get("open") else {})}
        packed = w._packed(n, part["text"]) if "text" in part else None
        w.rows("part", [(n, part["idx"], part["type"], packed and packed.form, part.get("ref"), packed and packed.data,
                         pack(dumps(attrs)) if attrs else None)])
    for side, value in values.get("bodies", {}).items():
        w.body(n, int(side), value)


__all__ = ["LINES", "export", "import_record", "lines"]
