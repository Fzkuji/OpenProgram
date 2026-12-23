"""One conversation, one append-only log.

A session is the set of records in its directory:

    <session>/main.jsonl          written by the process holding worker.lock
    <session>/agents/<id>.jsonl   one file per other writing process

Every file has exactly one writer, so no record is ever overwritten and no
file needs a lock. A session's state is the fold of its records in timestamp
order; the same fold rebuilds it after a restart. A line is a JSON object
ending in a CRC of everything before it, so a line cut short by a dying
process is recognised and dropped instead of being half-applied.

Record types:

    node.put     {payload}                a node's full content
    node.patch   {id, set, metadata}      changed fields of a node
                 or {batch: [patch, ...]} metadata patches sharing one checksum
    node.delete  {ids}                    nodes removed from the session
    node.stream  {id, from, blocks, text, stream_seq, output, output_tail}
                                          what a streaming reply added since
                                          its last line (``apply_stream_changes``)
    meta.patch   {set, unset}             changed session-level fields
    file.put     {name, content}          a small state file's new content

Unknown types are skipped by the fold, so runtime records can share the file.

A reply's ``metadata.extra`` is folded lazily: a ``node.patch`` that replaced
it (often stored compressed) and the ``node.stream`` lines after it are kept
aside and turned into the one current value when the fold is handed out, so
the versions a later line replaced are never decompressed or parsed. The
text those lines add, to a block and to the reply's ``output``, is kept as
pieces and joined once there, so a reply costs its length to fold however
many lines it streamed in.

A fold that read a lot of log writes a checkpoint (``checkpoint/``): the
nodes without their large values, where in the logs those are
(``node_index``), and the offset it covers in each file. Opening the session
again reads the checkpoint and only the lines after those offsets; the texts
are read from the logs when they are asked for. A cold open costs the number
of nodes, not their size and not how long the log is.
"""
from __future__ import annotations

import base64
import copy
import itertools
import json
import logging
import operator
import os
import re
import threading
import time
import uuid
import zlib
from collections import OrderedDict
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Optional, Sequence

from openprogram.host._platform.filesystem import filesystem_path, remove_tree, replace_file
from openprogram.host._platform.json_codec import dumps as _json_dumps_bytes, loads as _json_loads

from . import node_index
from .node_index import copied

_log = logging.getLogger(__name__)

TURN_RECORD_PREFIX = "turn."
RUN_ROWS_RECORD = "turn.rows"
RUN_ROWS_MARKER = b'"turn.rows"'
STATE_FILE_MARKER = b'"file.put"'
MAIN_LOG = "main.jsonl"
AGENT_LOG_DIRECTORY = "agents"
CHECKPOINT_DIRECTORY = "checkpoint"
#: The nodes and where their texts are (``node_index``).
NODES_CHECKPOINT = "nodes.json"
#: Earlier versions wrote the whole fold, texts included. Read while there is
#: no ``nodes.json``; removed once that is written.
FOLD_CHECKPOINT = "fold.json"
RECORDS_CHECKPOINT = "records.json"
META_CHECKPOINT = "meta.json"
META_PATCH_MARKER = b'"meta.patch"'
#: Every line about a node names a type that starts with this.
NODE_RECORD_MARKER = b'"node.'
#: A fold writes a checkpoint once it read at least this much log past the
#: last one, and at least as much as that checkpoint weighs, so checkpoints
#: never cost more than twice the log they cover. What lies after the last one
#: is read by every cold open.
CHECKPOINT_MIN_BYTES = 1024 * 1024
#: Write a tiny meta checkpoint once a cold meta scan read at least this much log.
META_CHECKPOINT_MIN_BYTES = 16 * 1024
_CHECKPOINT_VERSION = 1
_CHECKPOINT_TAIL = 32

#: How far from the end of a file ``last_put`` looks. A reply that streamed for
#: hours can have hundreds of megabytes of patches after its own line.
LAST_PUT_READ_BYTES = 8 * 1024 * 1024
#: The time and type every line begins with, as ``encode_record`` writes them.
_LINE_START_RE = re.compile(rb'\{"ts":(\d{1,20}),"type":"([^"]*)"')
_NODE_ID_RE = re.compile(rb'"id":"([A-Za-z0-9_.:-]{1,80})"')
_CRC_FIELD = ',"crc":"'
_HEADER_CRC_FIELD = b',"crc":'
_CRC_SUFFIX_LENGTH = len(_CRC_FIELD) + 8 + len('"}')
_APPEND_FLAGS = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0)
_META_CACHE_CAPACITY = 8192


# Records


def encode_record(timestamp: int, record_type: str, data: Any) -> bytes:
    """One log line: the record, then a CRC of the bytes before the CRC field."""
    if record_type == "node.patch":
        metadata = data.get("metadata") or {}
        extra = metadata.get("extra")
        if isinstance(extra, str) and len(extra) >= 8192:
            # It is JSON text, where half a surrogate pair has this escape.
            packed = base64.b64encode(zlib.compress(extra.encode("utf-8", "backslashreplace"), level=1)).decode("ascii")
            if len(packed) < len(extra):
                data = {**data, "metadata": {k: v for k, v in metadata.items() if k != "extra"},
                        "extra_zlib": packed}
    body = _json_dumps_bytes({"ts": timestamp, "type": record_type, "data": data})[:-1]
    checksum = zlib.crc32(body) & 0xFFFFFFFF
    return body + f'{_CRC_FIELD}{checksum:08x}"}}\n'.encode("ascii")


def decode_line(line: bytes) -> Optional[dict]:
    """The record on ``line`` (no newline), or None when it fails its CRC."""
    if len(line) <= _CRC_SUFFIX_LENGTH:
        return None
    body, suffix = line[:-_CRC_SUFFIX_LENGTH], line[-_CRC_SUFFIX_LENGTH:]
    if not suffix.startswith(_CRC_FIELD.encode("ascii")):
        return None
    try:
        expected = int(suffix[len(_CRC_FIELD):len(_CRC_FIELD) + 8], 16)
    except ValueError:
        return None
    if zlib.crc32(body) & 0xFFFFFFFF != expected:
        return None
    try:
        return _json_loads(body + b"}")
    except (ValueError, TypeError):
        return None


def unpack_extra(packed: str) -> str:
    """The ``metadata.extra`` a ``node.patch`` stored as ``extra_zlib``."""
    return zlib.decompress(base64.b64decode(packed, validate=True)).decode("utf-8")


def _without_trace(record: dict) -> dict:
    """A ``node.patch`` record without the reply trace it sets."""
    data = {key: value for key, value in record["data"].items() if key != "extra_zlib"}
    metadata = data.get("metadata")
    if isinstance(metadata, dict) and "extra" in metadata:
        data["metadata"] = {key: value for key, value in metadata.items() if key != "extra"}
    return {**record, "data": data}


def _sets_trace(record: dict) -> bool:
    data = record.get("data")
    if record.get("type") != "node.patch" or not isinstance(data, dict):
        return False
    metadata = data.get("metadata")
    return "extra_zlib" in data or (isinstance(metadata, dict) and "extra" in metadata)


def read_appended(path: Path, start: int = 0, *, containing: bytes | tuple[bytes, ...] | None = None,
                  replaced_traces: bool = True, end: Optional[int] = None,
                  located_as: Optional[str] = None) -> tuple[list[dict], int, int]:
    """Whole records in ``path`` after byte ``start``, up to where the line at byte ``end`` begins.

    Returns the records, the offset to continue from, and how many damaged
    lines were passed over. Each line has its own CRC, so the lines after a
    damaged one are read as usual. Bytes after the last newline are a write still
    in progress or cut short, and are never a record. ``containing`` skips,
    undecoded, every line without those bytes (any of them, for a tuple).
    A ``node.patch`` keeps a compressed ``extra_zlib`` as it is stored
    (``unpack_extra``). With ``located_as`` each record also has where its
    line is, under ``at``: ``(located_as, first byte, end)``.

    With ``replaced_traces`` false, a ``node.patch`` whose reply trace a
    later line of this read sets again is handed back without it: a patch
    that sets the trace replaces whatever came before, a long reply's log
    holds hundreds of whole copies of one growing trace, and a fold reads
    only the last. Folding the 830 MB log held 1.3 GB of them at once.

    The file is gone through a line at a time: read whole and split, a log
    of 830 MB took 2.5 GB to find its 900 lines of documents, and a Worker
    start that read several at once peaked at 7.5 GB.
    """
    markers = (containing,) if isinstance(containing, bytes) else containing
    records: list[dict] = []
    offset = start
    damaged = 0
    traced: dict[str, int] = {}
    decoded = 0
    try:
        with open(filesystem_path(path), "rb") as handle:
            handle.seek(start)
            for line in handle:
                if not line.endswith(b"\n") or (end is not None and offset >= end):
                    break
                line_start = offset
                offset += len(line)
                if markers is not None and not any(marker in line for marker in markers):
                    continue
                decoded += 1
                if (decoded & 255) == 0:
                    time.sleep(0)
                record = decode_line(line[:-1])
                if record is None:
                    # A lost ``node.stream`` line leaves a hole in that reply's
                    # text until its next whole patch, so the node is named.
                    named = _NODE_ID_RE.search(line)
                    _log.error("session log %s: the %d-byte line at byte %d is damaged and was skipped (node %s)",
                               path, len(line), line_start,
                               named.group(1).decode("ascii") if named else "unknown")
                    damaged += 1
                    continue
                if not replaced_traces and _sets_trace(record):
                    node_id = str(record["data"].get("id"))
                    earlier = traced.get(node_id)
                    if earlier is not None:
                        records[earlier] = _without_trace(records[earlier])
                    traced[node_id] = len(records)
                if located_as is not None:
                    record["at"] = (located_as, line_start, offset)
                records.append(record)
    except OSError:
        return [], start, 0
    return records, offset, damaged


def read_log_file(path: Path, *, containing: bytes | None = None) -> list[dict]:
    """Every whole, undamaged record in ``path``."""
    return read_appended(path, containing=containing)[0]


def _lines_backwards(path: Path, block: int = 64 * 1024) -> Iterator[bytes]:
    """The whole lines of ``path``, last first, without their newline.

    Bytes after the last newline are a write in progress and are left out.
    """
    with open(filesystem_path(path), "rb") as handle:
        position = handle.seek(0, os.SEEK_END)
        pieces: list[bytes] = []  # the line being put together, its end first
        ended = False  # whether that line has its newline
        while position > 0:
            start = max(0, position - block)
            handle.seek(start)
            *before, last = handle.read(position - start).split(b"\n")
            position = start
            pieces.append(last)
            if not before:
                continue
            if ended:
                yield b"".join(reversed(pieces))
            ended = True
            yield from reversed(before[1:])
            pieces = [before[0]]
        if ended:
            yield b"".join(reversed(pieces))


def _holds_bytes(path: Path, wanted: bytes, block: int = 1024 * 1024) -> bool:
    kept = b""
    with open(filesystem_path(path), "rb") as handle:
        while chunk := handle.read(block):
            chunk = kept + chunk
            if wanted in chunk:
                return True
            kept = chunk[1 - len(wanted):]
    return False


# Fold


@dataclass
class _PendingExtra:
    """A node's ``metadata.extra`` not worked out yet: the compressed value
    a patch stored (None: the node's own), then the stream changes after it."""

    packed: Optional[str] = None
    changes: list = field(default_factory=list)


@dataclass
class FoldedSession:
    """What a session's records add up to."""

    nodes: dict[str, dict] = field(default_factory=dict)
    meta: dict = field(default_factory=dict)
    files: dict[str, str] = field(default_factory=dict)
    #: ``[ts, rows]`` of every ``turn.rows`` line, in the order folded.
    run_rows: list = field(default_factory=list)
    pending: dict[str, _PendingExtra] = field(default_factory=dict)
    #: The ``output_tail`` pieces not yet joined onto each node's ``output``.
    tails: dict[str, list[str]] = field(default_factory=dict)

    def copy(self) -> "FoldedSession":
        return FoldedSession(dict(self.nodes), dict(self.meta), dict(self.files),
                             list(self.run_rows), dict(self.pending),
                             {node_id: list(pieces) for node_id, pieces in self.tails.items()})


def apply_stream_changes(extra: dict, changes: Iterable[dict]) -> None:
    """Advance a reply's parsed ``extra`` by its ``node.stream`` changes, in order.

    ``text: [i, s]`` appends ``s`` to block ``i``'s text; ``from: k`` with
    ``blocks`` replaces every block from ``k`` on; ``stream_seq`` is the
    stream frame the content now reflects. A block's added text is joined
    once, after the last change.
    """
    blocks = extra.get("blocks")
    if not isinstance(blocks, list):
        blocks = extra["blocks"] = []
    added: dict[int, list[str]] = {}
    for change in changes:
        text = change.get("text")
        if isinstance(text, list) and len(text) == 2:
            index, piece = text
            if isinstance(index, int) and 0 <= index < len(blocks) and isinstance(blocks[index], dict):
                added.setdefault(index, []).append(str(piece))
        start = change.get("from")
        if isinstance(start, int) and start >= 0:
            for index in [index for index in added if index >= start]:
                del added[index]
            del blocks[start:]
            blocks.extend(change.get("blocks") or [])
        if "stream_seq" in change:
            extra["stream_seq"] = change["stream_seq"]
    for index, pieces in added.items():
        blocks[index] = {**blocks[index], "text": join_text(blocks[index].get("text"), pieces)}


def join_text(current: Any, pieces: list[str]) -> str:
    """``current`` with ``pieces`` after it: the one place streamed text is put together."""
    return "".join((str(current or ""), *pieces))


def _settled_extra(current: Any, pending: _PendingExtra) -> Any:
    value = unpack_extra(pending.packed) if pending.packed is not None else current
    return with_stream_changes(value, pending.changes)


def with_stream_changes(value: Any, changes: list) -> Any:
    """A reply's ``extra``, as it is stored (JSON text or parsed), after its ``node.stream`` changes."""
    if not changes:
        return value
    if isinstance(value, dict):
        extra = copy.deepcopy(value)
    else:
        try:
            extra = json.loads(value) if value else {}
        except (TypeError, ValueError):
            extra = {}
        if not isinstance(extra, dict):
            extra = {}
    apply_stream_changes(extra, changes)
    return extra if isinstance(value, dict) else json.dumps(extra, default=str)


def settle(state: FoldedSession) -> FoldedSession:
    """Work out every pending ``extra`` and ``output``: once per node, whatever the log holds."""
    for node_id, pieces in state.tails.items():
        node = state.nodes.get(node_id)
        if node is not None:
            settled = state.nodes[node_id] = copied(node)
            settled["output"] = join_text(node.get("output"), pieces)
    state.tails = {}
    for node_id, pending in state.pending.items():
        node = state.nodes.get(node_id)
        if node is None:
            continue
        current = node.get("metadata")
        current = current if isinstance(current, dict) else {}
        try:
            extra = _settled_extra(current.get("extra"), pending)
        except (ValueError, TypeError, zlib.error):
            _log.error("a stored reply trace of node %s cannot be read; it keeps its earlier one", node_id)
            continue
        settled = state.nodes[node_id] = copied(node)
        settled["metadata"] = copied(current)
        settled["metadata"]["extra"] = extra
    state.pending = {}
    return state


def _patched(state: FoldedSession, node_id: str, fields: dict, metadata: Any) -> Optional[dict]:
    """A new copy of the node with ``fields`` and ``metadata`` merged; earlier
    folds handed the old payload out to readers."""
    node = state.nodes.get(node_id)
    if node is None:
        return None
    node = copied(node)
    node.update(fields)
    if metadata:
        current = node.get("metadata")
        node["metadata"] = copied(current) if isinstance(current, dict) else {}
        node["metadata"].update(metadata)
    state.nodes[node_id] = node
    return node


def apply_record(state: FoldedSession, record: dict) -> None:
    """Advance ``state`` by one record; ``settle`` before reading it."""
    record_type = record.get("type")
    data = record.get("data") or {}
    if record_type == "node.put":
        payload = data.get("payload") or {}
        node_id = payload.get("id")
        if node_id:
            state.nodes[node_id] = payload
            state.pending.pop(node_id, None)
            state.tails.pop(node_id, None)
    elif record_type == "node.patch":
        if "batch" in data:
            for patch in data["batch"]:
                apply_record(state, {"type": "node.patch", "data": patch})
            return
        node_id = data.get("id")
        metadata = data.get("metadata")
        fields = data.get("set") or {}
        if _patched(state, node_id, fields, metadata) is None:
            return
        if "output" in fields:
            state.tails.pop(node_id, None)
        if "extra_zlib" in data:
            state.pending[node_id] = _PendingExtra(packed=data["extra_zlib"])
        elif isinstance(metadata, dict) and "extra" in metadata:
            state.pending.pop(node_id, None)
    elif record_type == "node.stream":
        node_id = data.get("id")
        fields = {"output": data["output"]} if "output" in data else {}
        if _patched(state, node_id, fields, data.get("metadata")) is None:
            return
        if "output" in data:
            state.tails.pop(node_id, None)
        elif "output_tail" in data:
            state.tails.setdefault(node_id, []).append(str(data["output_tail"]))
        state.pending.setdefault(node_id, _PendingExtra()).changes.append(data)
    elif record_type == "node.delete":
        for node_id in data.get("ids") or []:
            state.nodes.pop(node_id, None)
            state.pending.pop(node_id, None)
            state.tails.pop(node_id, None)
    elif record_type == "meta.patch":
        state.meta.update(data.get("set") or {})
        for key in data.get("unset") or []:
            state.meta.pop(key, None)
    elif record_type == "file.put":
        name = data.get("name")
        if not name:
            return
        if data.get("content") is None:
            state.files.pop(name, None)
        else:
            state.files[name] = data["content"]
    elif record_type == RUN_ROWS_RECORD:
        state.run_rows.append([record.get("ts", 0), data.get("rows") or []])


@dataclass
class _LogPosition:
    offset: int = 0
    inode: int = 0


@dataclass
class _FoldProgress:
    """How far a session's files have been folded, and what that added up to."""

    positions: dict[str, _LogPosition] = field(default_factory=dict)
    folded: FoldedSession = field(default_factory=FoldedSession)
    newest: int = 0
    #: Log bytes folded since the last checkpoint, and that checkpoint's size.
    uncovered: int = 0
    checkpoint_size: int = 0
    #: Damaged lines among those folded.
    skipped_lines: int = 0
    #: Which lines each node's fields come from; None when the fold started
    #: from an earlier version's checkpoint, which does not tell.
    tracked: Optional[node_index.Tracked] = field(default_factory=node_index.Tracked)
    #: Whether ``files`` and ``run_rows`` are the session's: ``nodes.json`` has
    #: none, the reader of the state files keeps its own checkpoint of them.
    documents: bool = True


#: What an index of the messages is made of.
_INDEX_MARKERS = (NODE_RECORD_MARKER, META_PATCH_MARKER)


@dataclass
class _Indexed:
    """How far the log is in this process's index, so that only what others appended since is read.

    A file is named within the session's folder: the folder may move.
    """

    positions: dict[str, _LogPosition]
    #: The time of the last line there was when the whole log was read.
    newest: int
    #: Bytes this object wrote after a position, not next to it: they are in the index too.
    own: dict[str, list[tuple[int, int]]] = field(default_factory=dict)
    #: When each node changed since ``newest``.
    changed_at: dict[str, int] = field(default_factory=dict)

    def wrote(self, name: str, start: int, end: int, inode: int) -> None:
        position = self.positions.get(name)
        if position is None:
            position = self.positions[name] = _LogPosition(inode=inode)
        if position.offset == start:
            position.offset = end
            return
        ranges = self.own.setdefault(name, [])
        if ranges and ranges[-1][1] == start:
            ranges[-1] = (ranges[-1][0], end)
        else:
            ranges.append((start, end))


def changed_nodes(record_type: str, data: dict) -> list[str]:
    """The nodes a ``node.*`` line is about."""
    if record_type == "node.delete":
        return [str(node_id) for node_id in data.get("ids") or []]
    if "batch" in data:
        return [str(patch.get("id")) for patch in data["batch"]]
    return [str(((data.get("payload") or {}) if record_type == "node.put" else data).get("id"))]


def fold_records(records: Iterable[dict]) -> FoldedSession:
    state = FoldedSession()
    for record in records:
        apply_record(state, record)
    return settle(state)


# Checkpoints


def _log_name(directory: Path, path: Path) -> str:
    return path.relative_to(directory).as_posix()


def _tail_of(path: Path, offset: int) -> Optional[str]:
    """The bytes just before ``offset``: a rewrite of the file does not end
    its covered part the same way, and a copy of it does."""
    if offset <= 0:
        return ""
    try:
        with open(filesystem_path(path), "rb") as handle:
            handle.seek(max(0, offset - _CHECKPOINT_TAIL))
            return handle.read(min(offset, _CHECKPOINT_TAIL)).hex()
    except OSError:
        return None


def _checkpoint_positions(directory: Path, positions: dict[str, _LogPosition]) -> Optional[dict]:
    stored = {}
    for key, position in positions.items():
        tail = _tail_of(Path(key), position.offset)
        if tail is None:
            return None
        # The third field is the ``damaged`` flag of folds that stopped at a
        # damaged line; it is never set now.
        stored[_log_name(directory, Path(key))] = [position.offset, position.inode, False, tail]
    return stored


def _restored_positions(directory: Path, stored: Any) -> Optional[dict[str, _LogPosition]]:
    """The positions a checkpoint covers, or None when its files changed."""
    if not isinstance(stored, dict):
        return None
    positions: dict[str, _LogPosition] = {}
    for name, entry in stored.items():
        path = directory / name
        try:
            offset, inode, damaged, tail = entry
            info = os.stat(filesystem_path(path))
        except (OSError, TypeError, ValueError):
            return None
        if damaged:
            return None  # What was folded ends at the damaged line.
        # The bytes decide, not the file id: a profile copied, restored or
        # synced gives every log a new one, and refolding them all is what
        # a start then did (14 s for a copied profile, before it answered).
        del inode
        if info.st_size < offset or _tail_of(path, offset) != tail:
            return None
        positions[str(path)] = _LogPosition(offset=offset, inode=info.st_ino)
    return positions


def _write_checkpoint(directory: Path, name: str, content: dict, *, header: Optional[dict] = None) -> int:
    """Replace one checkpoint file whole; its size, or 0 when it was not written.
    ``header`` goes on a line of its own before ``content``, with the CRC of both."""
    target = directory / CHECKPOINT_DIRECTORY / name
    temporary = target.with_name(f".{name}.{os.getpid()}.{threading.get_ident()}.tmp")
    body = _json_dumps_bytes(content)
    if header is not None:
        line = _json_dumps_bytes(header)[:-1]
        body = b'%s%s%d}\n%s' % (line, _HEADER_CRC_FIELD, zlib.crc32(body, zlib.crc32(line)), body)
    try:
        target.parent.mkdir(exist_ok=True)
        with open(filesystem_path(temporary), "wb") as handle:
            handle.write(body)
        replace_file(temporary, target)
    except OSError:
        _log.debug("checkpoint %s not written", target, exc_info=True)
        try:
            os.unlink(filesystem_path(temporary))
        except OSError:
            pass
        return 0
    return len(body)


def _read_checkpoint(directory: Path, name: str) -> Optional[tuple[dict, dict[str, _LogPosition], int]]:
    """A checkpoint whose files still hold what it covers: its content, positions and size."""
    try:
        with open(filesystem_path(directory / CHECKPOINT_DIRECTORY / name), "rb") as handle:
            body = handle.read()
        content = _json_loads(body)
    except (OSError, ValueError):
        return None
    if not isinstance(content, dict) or content.get("version") != _CHECKPOINT_VERSION:
        return None
    positions = _restored_positions(directory, content.get("positions"))
    if positions is None:
        return None
    return content, positions, len(body)


def read_records_checkpoint(directory: Path) -> Optional[tuple[dict, dict[str, _LogPosition]]]:
    """The state files and run rows a fold recorded, and the offsets they cover."""
    found = _read_checkpoint(directory, RECORDS_CHECKPOINT)
    return None if found is None else (found[0], found[1])


def write_records_checkpoint(directory: Path, offsets: dict[str, int], inodes: dict[str, int],
                             files: dict, run_rows: list) -> bool:
    """Record the state files and run rows read up to ``offsets``.

    A fold writes this beside its own checkpoint, but only once a session
    has megabytes of new lines; a reader of the documents alone writes it
    after a long first read, so the next process starts where this one ended.
    """
    positions = _checkpoint_positions(directory, {
        key: _LogPosition(offset=offset, inode=inodes.get(key, 0))
        for key, offset in offsets.items()})
    if positions is None:
        return False
    return bool(_write_checkpoint(directory, RECORDS_CHECKPOINT, {
        "version": _CHECKPOINT_VERSION, "positions": positions, "files": files, "run_rows": run_rows}))


def node_sort_key(payload: dict) -> tuple:
    # None of the three is ever left unread, so the plain read serves an ``UnreadDict`` too.
    read = dict.get
    return (int(read(payload, "seq", -1)), str(read(payload, "role") or "x")[:1],
            str(read(payload, "id") or ""))


def in_order(nodes: dict[str, dict]) -> list[dict]:
    """The nodes sorted by ``node_sort_key``. Most logs hold them in that order already."""
    found = list(nodes.values())
    seqs = [dict.get(payload, "seq") for payload in found]
    if set(map(type, seqs)) <= {int} and all(map(operator.lt, seqs, seqs[1:])):
        return found
    return sorted(found, key=node_sort_key)


# Process identity and clock


_main_writer_pid: Optional[int] = None
_agent_log_name: tuple[int, str] | None = None
_clock_lock = threading.Lock()
_last_timestamp = 0
# Serialises appends to one file from threads in this process.
_append_locks = tuple(threading.Lock() for _ in range(64))
# Files whose tail this process has already checked.
_prepared_files: set[str] = set()
# Staging applies only to this synchronous batch on its own log. A
# concurrent append (including a quiet stream) still writes normally.
_metadata_batch: ContextVar[tuple[SessionLog, list[dict]] | None] = ContextVar(
    "session_metadata_batch", default=None,
)
_meta_cache: "OrderedDict[str, tuple[tuple, bytes]]" = OrderedDict()
_meta_cache_lock = threading.Lock()
# Told of each durable conversation write by this process, and nothing else.
_record_observer: Optional[Any] = None
#: A conversation's nodes or meta were written in this process, keyed by the
#: session (``host/_platform/changes.py``).
RECORDS_TOPIC = "session.records"
_record_observer_pid: Optional[int] = None
_foreign_change_observer: Optional[Any] = None
_OBSERVED_RECORDS = {"node.put", "node.patch", "node.stream", "node.delete", "meta.patch"}


def set_record_observer(observer: Optional[Any]) -> None:
    """``observer(session_id, record_type, node_ids, changed_keys)`` after each conversation write."""
    global _record_observer, _record_observer_pid
    _record_observer = observer
    _record_observer_pid = os.getpid()


def set_foreign_change_observer(observer: Optional[Any]) -> None:
    """``observer(session_id)`` when this process finds another process's writes."""
    global _foreign_change_observer
    _foreign_change_observer = observer


def report_foreign_change(session_id: str) -> None:
    observer = _foreign_change_observer
    if observer is not None:
        observer(session_id)


def _observed_change(record_type: str, data: dict) -> tuple[tuple[str, ...], frozenset[str]]:
    """The ids a record touches and the keys it changed."""
    if record_type == "node.put":
        payload = data.get("payload") or {}
        return ((payload["id"],) if payload.get("id") else ()), frozenset(payload)
    if record_type == "node.patch":
        patches = data.get("batch") or [data]
        ids = tuple(str(patch.get("id") or "") for patch in patches)
        keys = frozenset(
            key for patch in patches for field in ("set", "metadata")
            for key in (patch.get(field) or {})
        )
        return ids, keys
    if record_type == "node.stream":
        changed = {"extra", *(data.get("metadata") or {})}
        if "output" in data or "output_tail" in data:
            changed.add("output")
        return (str(data.get("id") or ""),), frozenset(changed)
    if record_type == "node.delete":
        return tuple(data.get("ids") or ()), frozenset()
    return (), frozenset((data.get("set") or {})) | frozenset(data.get("unset") or ())


def claim_main_writer() -> None:
    """This process now holds worker.lock and writes ``main.jsonl``."""
    global _main_writer_pid
    _main_writer_pid = os.getpid()


def release_main_writer() -> None:
    global _main_writer_pid
    _main_writer_pid = None


class ConversationWriteForbidden(RuntimeError):
    """A conversation log was written in a process that only reads them."""


_writes_forbidden = False


def forbid_writes() -> None:
    """From here on this process, and what it forks, writes no conversation log.

    For a process that reads conversations to derive something from them.
    What it derives stays writable: fold checkpoints and the files beside
    them are not logs.
    """
    global _writes_forbidden
    _writes_forbidden = True


def is_main_writer() -> bool:
    return _main_writer_pid == os.getpid()


def _next_timestamp() -> int:
    global _last_timestamp
    with _clock_lock:
        _last_timestamp = max(_last_timestamp + 1, time.time_ns())
        return _last_timestamp


def _this_process_agent_log() -> str:
    global _agent_log_name
    pid = os.getpid()
    if _agent_log_name is None or _agent_log_name[0] != pid:
        _agent_log_name = (pid, f"{pid}-{uuid.uuid4().hex[:8]}.jsonl")
    return _agent_log_name[1]


def _discard_torn_tail(path: Path) -> None:
    """Cut bytes after the last newline left by a writer that died mid-line."""
    native = filesystem_path(path)
    try:
        with open(native, "r+b") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            if size == 0:
                return
            handle.seek(size - 1)
            if handle.read(1) == b"\n":
                return
            position = size
            keep = 0
            while position > 0 and keep == 0:
                start = max(0, position - 65536)
                handle.seek(start)
                found = handle.read(position - start).rfind(b"\n")
                if found >= 0:
                    keep = start + found + 1
                position = start
            handle.truncate(keep)
            handle.flush()
            os.fsync(handle.fileno())
            _log.warning("dropped an unfinished record at the end of %s", path)
    except FileNotFoundError:
        return


# The log


class SessionLog:
    """Reads and appends one session's records."""

    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self._synced_fingerprint: Optional[tuple] = None
        self._folded: Optional[tuple[tuple, FoldedSession]] = None
        self._fold_progress = _FoldProgress()
        self._fold_lock = threading.Lock()
        self._indexed: Optional[_Indexed] = None
        self._initialized = False
        #: Damaged lines the last fold passed over: nodes may be missing.
        self.skipped_lines = 0
        #: Looks the session's folder up again, for a text read after a move.
        self.find_path: Optional[Callable[[], Path]] = None

    # Layout

    @property
    def main_path(self) -> Path:
        return self.path / MAIN_LOG

    @property
    def agent_directory(self) -> Path:
        return self.path / AGENT_LOG_DIRECTORY

    @property
    def workdir_path(self) -> Path:
        """Per-session scratch workspace for agents with no project directory."""
        return self.path / "workdir"

    def _native(self, name: str) -> str:
        """A file of the session as text. Every read of a listed session asks for
        these, and building a ``Path`` costs more than the ``stat`` it is for."""
        return os.path.join(str(self.path), name)

    def _agent_files(self) -> list[Path]:
        try:
            names = os.listdir(filesystem_path(self._native(AGENT_LOG_DIRECTORY)))
        except OSError:
            return []
        return [self.agent_directory / name for name in sorted(names)
                if name.endswith(".jsonl")]

    def _writer_path(self) -> Path:
        """The one log file this process appends to; every log write asks for it first."""
        if _writes_forbidden:
            raise ConversationWriteForbidden(
                f"this process reads conversations and must not write {self.path.name}")
        if is_main_writer():
            return self.main_path
        return self.agent_directory / _this_process_agent_log()

    def exists(self, fingerprint: Optional[tuple] = None) -> bool:
        """Whether there is a log. ``fingerprint``: ``stat_fingerprint``, when just taken."""
        if fingerprint is not None:
            return fingerprint[0] >= 0 or fingerprint[1] > 0
        return os.path.exists(filesystem_path(self._native(MAIN_LOG))) or bool(self._agent_files())

    def _ensure_init(self, target: Optional[Path] = None) -> None:
        """Create the session directory and this process's log file."""
        target = self._writer_path() if target is None else target
        target.parent.mkdir(parents=True, exist_ok=True)
        (self.path / "context").mkdir(exist_ok=True)
        self.workdir_path.mkdir(exist_ok=True)
        os.close(os.open(filesystem_path(target), _APPEND_FLAGS, 0o600))

    # Freshness. Files only grow, so total size changes exactly when
    # anything was appended.

    def stat_fingerprint(self) -> tuple:
        try:
            main_size = os.stat(filesystem_path(self._native(MAIN_LOG))).st_size
        except OSError:
            main_size = -1
        agent_count = agent_size = 0
        try:
            with os.scandir(filesystem_path(self._native(AGENT_LOG_DIRECTORY))) as entries:
                for entry in entries:
                    if entry.name.endswith(".jsonl"):
                        agent_count += 1
                        agent_size += entry.stat().st_size
        except OSError:
            pass
        return (main_size, agent_count, agent_size)

    def mark_synced(self, fingerprint: tuple, *, from_fold: bool = False) -> None:
        """The process has loaded what the files held at ``fingerprint``, taken before it read them.

        ``from_fold``: the index was just made from ``list_history``."""
        self._synced_fingerprint = fingerprint
        if from_fold:
            progress = self._fold_progress
            self._indexed = _Indexed(
                positions={_log_name(self.path, Path(path)): _LogPosition(position.offset, position.inode)
                           for path, position in progress.positions.items()},
                newest=progress.newest)
        self._folded = None

    def read_added(self) -> Optional[list[dict]]:
        """The lines about messages and fields that others appended since the index was
        last brought up to date, in time order.

        None when the index has to be made from the whole log again: a file
        was replaced, a line is damaged, a message was deleted, or a line is
        older than one the same message already has. The caller works the
        lines into the index at once, under the conversation's lock.
        """
        # Only a read that gets to the end vouches for the index again.
        indexed, self._indexed = self._indexed, None
        if indexed is None:
            return None
        records: list[dict] = []
        seen = 0
        for path in (self.main_path, *self._agent_files()):
            try:
                info = os.stat(filesystem_path(path))
            except OSError:
                continue
            name = _log_name(self.path, path)
            position = indexed.positions.get(name)
            if position is None:
                position = indexed.positions[name] = _LogPosition(inode=info.st_ino)
            elif position.inode != info.st_ino or info.st_size < position.offset:
                return None
            seen += 1
            for start, end in (*indexed.own.pop(name, ()), (None, None)):
                if position.offset != (info.st_size if start is None else start):
                    found, position.offset, damaged = read_appended(
                        path, position.offset, containing=_INDEX_MARKERS, end=start)
                    if damaged or (start is not None and position.offset != start):
                        return None
                    records.extend(found)
                if end is not None:
                    position.offset = end
        if seen < len(indexed.positions):
            return None
        records = [record for record in records if str(record.get("type")).startswith(("node.", "meta.patch"))]
        records.sort(key=lambda record: record.get("ts", 0))
        for record in records:
            if record.get("type") == "meta.patch":
                continue
            stamp = record.get("ts", 0)
            if record["type"] == "node.delete":
                return None
            for node_id in changed_nodes(record["type"], record.get("data") or {}):
                if stamp <= indexed.changed_at.get(node_id, indexed.newest):
                    return None
                indexed.changed_at[node_id] = stamp
        self._indexed = indexed
        return records

    def forget_indexed(self) -> None:
        """The index does not hold what ``read_added`` returned: read the whole log next time."""
        self._indexed = None

    def forget_synced(self) -> None:
        """The files do not hold what the index was made from: the next open reads them again."""
        self._synced_fingerprint = self._indexed = None

    def stale(self, fingerprint: Optional[tuple] = None) -> bool:
        """True when records appeared that this process has not loaded.
        ``fingerprint``: ``stat_fingerprint``, when just taken."""
        return self._synced_fingerprint != (self.stat_fingerprint() if fingerprint is None else fingerprint)

    def _count_own_write(self, target: Path, size: int, *, first: bool) -> None:
        """Move the synced stamp by what this process itself wrote, and by no more.

        Measuring the files again instead would take in a record another
        process wrote in the same moment, and this one would never load it.
        """
        synced = self._synced_fingerprint
        if synced is None:
            return
        main_size, agent_count, agent_size = synced
        if target == self.main_path:
            synced = (max(main_size, 0) + size, agent_count, agent_size)
        else:
            synced = (main_size, agent_count + first, agent_size + size)
        self._synced_fingerprint = synced

    def _count_as_indexed(self, target: Path, records: Sequence[tuple[str, Any]], stamps: list[int],
                          written: Optional[tuple[int, int]], inode: int) -> None:
        """What this object writes is in the index already; ``read_added`` passes over it."""
        indexed = self._indexed
        if indexed is None:
            return
        if written is None:
            self._indexed = None  # Written in pieces: another line may be between them.
            return
        indexed.wrote(_log_name(self.path, target), *written, inode)
        for stamp, (record_type, data) in zip(stamps, records):
            if record_type.startswith("node."):
                for node_id in changed_nodes(record_type, data):
                    indexed.changed_at[node_id] = stamp

    # Appending

    def _append(self, record_type: str, data: Any, *, durable: bool) -> None:
        self.append_records([(record_type, data)], durable=durable)

    def append_records(self, records: Sequence[tuple[str, Any]], *, durable: bool = True) -> None:
        """Append one line per ``(type, data)``, in order, with one write and one fsync.

        The lines are the ones separate appends would make. A process that
        dies meanwhile leaves the whole lines before the cut; after a power
        failure any of them can be missing or damaged, and each stands alone.
        """
        if not records:
            return
        # One choice per append: the writer role can change while it runs.
        target = self._writer_path()
        if not self._initialized:
            self._ensure_init(target)
            self._initialized = True
        key = str(target)
        with _append_locks[hash(key) % len(_append_locks)]:
            if key not in _prepared_files:
                _discard_torn_tail(target)
                if len(_prepared_files) > 8192:
                    _prepared_files.clear()
                _prepared_files.add(key)
            stamps = [_next_timestamp() for _record in records]
            lines = b"".join(encode_record(stamp, *record) for stamp, record in zip(stamps, records))
            durable_patches = durable and all(kind == "node.patch" for kind, _ in records)
            start = None
            try:
                descriptor = os.open(filesystem_path(target), _APPEND_FLAGS, 0o600)
            except FileNotFoundError:
                # The directory was moved or removed since.
                target.parent.mkdir(parents=True, exist_ok=True)
                descriptor = os.open(filesystem_path(target), _APPEND_FLAGS, 0o600)
            try:
                found = os.fstat(descriptor)
                start = found.st_size
                first = start == 0
                written = writes = 0
                while written < len(lines):
                    count = os.write(descriptor, lines[written:])
                    if not count:
                        raise OSError("session log write made no progress")
                    written += count
                    writes += 1
                end = os.lseek(descriptor, 0, os.SEEK_CUR)
                if durable:
                    os.fsync(descriptor)
            except BaseException as error:
                _prepared_files.discard(key)
                self._indexed = None
                if start is not None and durable_patches:
                    # A failed flush can leave even a *complete* receipt on
                    # disk. Only this process writes this file, and its other
                    # threads cannot append until this lock is released.
                    try:
                        os.ftruncate(descriptor, start)
                        os.fsync(descriptor)
                    except OSError as rollback:
                        error.add_note(f"session patch rollback failed: {rollback}")
                raise
            finally:
                try:
                    os.close(descriptor)
                except OSError:
                    if not durable_patches:
                        raise
                    # fsync is the commit point. A close failure must not
                    # roll back a topic whose source marks are durable, or
                    # mask an earlier write failure. Never retry close.
                    _log.warning("could not close session patch log", exc_info=True)
            self._count_own_write(target, len(lines), first=first)
            self._count_as_indexed(target, records, stamps, (end - len(lines), end) if writes == 1 else None,
                                   found.st_ino)
        self._notify_observer(records, durable)
        if any(record_type in _OBSERVED_RECORDS and (durable or record_type not in ("node.patch", "node.stream"))
               for record_type, _data in records):
            # What waits on this conversation's nodes (a run's live
            # Execution DAG) reads again; a reply's quiet streaming text is
            # not announced.
            from openprogram.host._platform import changes
            changes.signal(RECORDS_TOPIC, self.path.name)

    def _notify_observer(self, records: Sequence[tuple[str, Any]], durable: bool) -> None:
        """Only enqueues, on the writer's thread. A forked child never reaches it.

        Neighbouring records of one type are one call that names every node."""
        observer = _record_observer
        if observer is None or os.getpid() != _record_observer_pid:
            return
        for record_type, group in itertools.groupby(records, key=lambda record: record[0]):
            if record_type not in _OBSERVED_RECORDS:
                continue
            if record_type in ("node.patch", "node.stream") and not durable:
                continue  # the quiet path: a reply's streaming text
            try:
                observed = [_observed_change(record_type, data) for _type, data in group]
                # A stream line changes a node's fields as a patch does.
                observer(self.path.name, "node.patch" if record_type == "node.stream" else record_type,
                         tuple(node_id for node_ids, _keys in observed for node_id in node_ids),
                         frozenset().union(*(keys for _node_ids, keys in observed)))
            except Exception:  # noqa: BLE001 - the append is already durable
                _log.exception("session record observer failed")

    def write_history(self, seq: int, role: str, node_id: str, payload: dict) -> None:
        """Record a node's full content, new or replacing an earlier version."""
        self._append("node.put", {"payload": payload}, durable=True)

    def patch_node(
        self, node_id: str, fields: dict, metadata: Optional[dict] = None, *, quiet: bool = False,
    ) -> None:
        """Record changed top-level fields and merged metadata of one node.

        ``quiet`` is for a reply's streaming text: no fsync, so a process
        crash loses nothing written and a power loss can lose only the tail.
        """
        data: dict[str, Any] = {"id": node_id, "set": fields}
        if metadata:
            data["metadata"] = metadata
        batch = _metadata_batch.get()
        if batch is not None and batch[0] is self and not fields and not quiet:
            batch[1].append(data)
            return
        self._append("node.patch", data, durable=not quiet)

    def patch_metadata_batch(self, patches: dict[str, dict]) -> None:
        """Stage every metadata change, then append one durable CRC-protected line."""
        if not patches:
            return
        staged: list[dict] = []
        token = _metadata_batch.set((self, staged))
        try:
            for node_id, metadata in patches.items():
                self.patch_node(node_id, {}, metadata)
        finally:
            _metadata_batch.reset(token)
        if len(staged) != len(patches):
            raise OSError("incomplete session metadata batch")
        data = staged[0] if len(staged) == 1 else {"batch": staged}
        self._append("node.patch", data, durable=True)

    def stream_node(self, node_id: str, change: dict, *, quiet: bool = False) -> None:
        """Record what a streaming reply added since its last line
        (``apply_stream_change``), instead of its whole trace again."""
        self._append("node.stream", {**change, "id": node_id}, durable=not quiet)

    def delete_nodes(self, node_ids: list[str]) -> None:
        self._append("node.delete", {"ids": list(node_ids)}, durable=True)

    def write_meta(self, meta: dict) -> None:
        """Record what changed between the stored meta and ``meta``."""
        new = json.loads(json.dumps(meta, ensure_ascii=False, default=str))
        old = self.read_meta()
        changed = {key: value for key, value in new.items()
                   if key not in old or old[key] != value}
        removed = [key for key in old if key not in new]
        if not changed and not removed:
            return
        data: dict[str, Any] = {"set": changed}
        if removed:
            data["unset"] = removed
        self._append("meta.patch", data, durable="head_id" in changed)
        self._remember_meta(self.stat_fingerprint(), new)

    # Reading

    def append_turn_record(self, record_type: str, data: dict) -> None:
        """Append a turn's progress line; folding sessions skips these."""
        self._append(record_type, data, durable=False)

    def append_state_file(self, name: str, content: str | None) -> None:
        """Replace one small state document; ``None`` removes it."""
        self._append("file.put", {"name": name, "content": content}, durable=False)

    def read_turn_records(self, execution_id: str | None,
                          record_type: str | None = None) -> list[dict]:
        """The turn progress lines of one execution (``None``: of every
        execution), in written order; ``record_type`` keeps one kind."""
        records: list[dict] = []
        containing = f'"type":"{record_type}"'.encode() if record_type else None
        for path in (self.main_path, *self._agent_files()):
            if not path.exists():
                continue
            for record in read_log_file(path, containing=containing):
                kind = str(record.get("type", ""))
                if (kind.startswith(TURN_RECORD_PREFIX)
                        and (record_type is None or kind == record_type)
                        and (execution_id is None
                             or (record.get("data") or {}).get("execution_id") == execution_id)):
                    records.append(record)
        records.sort(key=lambda record: record["ts"])
        return records

    def wrote_node(self, node_ids: list[str]) -> bool:
        """Whether one of these nodes was ever written, also when it was deleted since."""
        markers = [node_id.encode() for node_id in node_ids]
        for path in (self.main_path, *self._agent_files()):
            try:
                with open(filesystem_path(path), "rb") as handle:
                    for line in handle:
                        # Only the few lines that can match are decoded.
                        if b'"type":"node.put"' not in line or not any(marker in line for marker in markers):
                            continue
                        record = decode_line(line.rstrip(b"\n")) or {}
                        payload = (record.get("data") or {}).get("payload") or {}
                        if record.get("type") == "node.put" and payload.get("id") in node_ids:
                            return True
            except FileNotFoundError:
                continue
        return False

    def read_run_rows(self) -> list[list[dict]]:
        """The run-state rows of every committed change, in written order."""
        from .session_state_file import read_run_rows
        return read_run_rows(self.path)

    def _fold(self) -> tuple[tuple, FoldedSession]:
        with self._fold_lock:
            fingerprint = self.stat_fingerprint()
            if self._folded is None or self._folded[0] != fingerprint:
                self._indexed = None  # Until an index is made from this fold (``mark_synced``).
                self._folded = (fingerprint, self._catch_up())
                self.skipped_lines = self._fold_progress.skipped_lines
            return self._folded

    def _catch_up(self, *, from_checkpoint: bool = True) -> FoldedSession:
        """Apply what was appended since the last fold; start over only when
        a file was replaced or a new line sorts before one already applied.
        A first fold starts from the checkpoint when its files still hold
        what it covers."""
        progress = self._fold_progress
        if not progress.positions and from_checkpoint:
            progress = self._fold_progress = self._from_nodes() or self._from_checkpoint() or progress
        before = sum(position.offset for position in progress.positions.values())
        records = self._read_new(progress)
        if records is None or (records and records[0].get("ts", 0) <= progress.newest):
            progress = self._fold_progress = _FoldProgress()
            before = 0
            records = self._read_new(progress) or []
        if not records:
            return progress.folded
        folded = progress.folded.copy()
        tracked = progress.tracked
        for record in records:
            if tracked is not None:
                tracked.record(folded.nodes, record)
            apply_record(folded, record)
        progress.folded = settle(folded)
        progress.newest = records[-1].get("ts", 0)
        progress.uncovered += sum(position.offset for position in progress.positions.values()) - before
        if progress.uncovered >= max(CHECKPOINT_MIN_BYTES, progress.checkpoint_size):
            if tracked is None:
                # Only the whole log tells where each text is.
                self._fold_progress = _FoldProgress()
                return self._catch_up(from_checkpoint=False)
            self._checkpoint(progress)
        return progress.folded

    def fold_whole(self) -> FoldedSession:
        """The session as its logs alone give it, whatever checkpoint there is."""
        with self._fold_lock:
            self._folded = None
            self._fold_progress = _FoldProgress()
            return self._catch_up(from_checkpoint=False)

    def current_path(self) -> Path:
        """The session's folder now: another process can have moved it."""
        return self.path if self.find_path is None else self.find_path()

    def _from_nodes(self) -> Optional[_FoldProgress]:
        """The fold as ``nodes.json`` has it, its large values unread."""
        try:
            with open(filesystem_path(self.path / CHECKPOINT_DIRECTORY / NODES_CHECKPOINT), "rb") as handle:
                line = handle.readline()
                header = _json_loads(line)
                positions = (_restored_positions(self.path, header.get("positions"))
                             if header.get("version") == _CHECKPOINT_VERSION else None)
                if positions is None:
                    return None
                body = handle.read()
            if zlib.crc32(body, zlib.crc32(line.rpartition(_HEADER_CRC_FIELD)[0])) != header["crc"]:
                raise ValueError("CRC")
            nodes, sources = node_index.decode(_json_loads(body), self)
            return _FoldProgress(
                positions=positions, folded=FoldedSession(nodes=nodes, meta=header.get("meta") or {}),
                newest=int(header["newest"]), checkpoint_size=len(body), skipped_lines=int(header["skipped_lines"]),
                tracked=node_index.Tracked(sources), documents=False)
        except OSError:
            return None
        except (ValueError, TypeError, KeyError, AttributeError, IndexError):
            _log.warning("the node index of %s is damaged and is made again", self.path.name)
            return None

    def nodes_due(self) -> bool:
        """Whether a cold open reads more of the logs than it needs to: there is
        no ``nodes.json``, or much was appended since."""
        main_size, _agents, agent_size = self.stat_fingerprint()
        size = max(main_size, 0) + agent_size
        if size < CHECKPOINT_MIN_BYTES:
            return False
        target = self.path / CHECKPOINT_DIRECTORY / NODES_CHECKPOINT
        try:
            with open(filesystem_path(target), "rb") as handle:
                header = _json_loads(handle.readline())
                weight = os.fstat(handle.fileno()).st_size
            if header.get("version") != _CHECKPOINT_VERSION:
                return True
            covered = sum(entry[0] for entry in header["positions"].values())
        except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError):
            return True
        return size < covered or size - covered >= max(CHECKPOINT_MIN_BYTES, weight)

    def from_old_checkpoint(self) -> bool:
        """Whether the fold just read came from an earlier version's checkpoint."""
        return self._fold_progress.tracked is None

    def write_nodes(self) -> None:
        """Bring ``nodes.json`` up to date from the logs (``nodes_due``)."""
        with self._fold_lock:
            self._folded = None
            self._fold_progress = self._from_nodes() or _FoldProgress()
            self._catch_up(from_checkpoint=False)
        self.release_fold_cache()

    def _from_checkpoint(self) -> Optional[_FoldProgress]:
        found = _read_checkpoint(self.path, FOLD_CHECKPOINT)
        if found is None:
            return None
        content, positions, size = found
        folded = FoldedSession(nodes=content.get("nodes") or {}, meta=content.get("meta") or {},
                               files=content.get("files") or {}, run_rows=content.get("run_rows") or [])
        return _FoldProgress(positions=positions, folded=folded, newest=int(content.get("newest") or 0),
                             checkpoint_size=size, skipped_lines=int(content.get("skipped_lines") or 0),
                             tracked=None)

    def _checkpoint(self, progress: _FoldProgress) -> None:
        """Record the fold so the next cold open reads it and the lines after it."""
        positions = _checkpoint_positions(self.path, progress.positions)
        if positions is None:
            return
        folded = progress.folded
        common = {"version": _CHECKPOINT_VERSION, "positions": positions, "newest": progress.newest}
        size = _write_checkpoint(self.path, NODES_CHECKPOINT, node_index.encode(in_order(folded.nodes), progress.tracked),
                                 header={**common, "skipped_lines": progress.skipped_lines, "meta": folded.meta})
        if size:
            try:
                os.unlink(filesystem_path(self.path / CHECKPOINT_DIRECTORY / FOLD_CHECKPOINT))
            except OSError:
                pass  # None there, or another process has it open: it is not read any more.
            if progress.documents:
                _write_checkpoint(self.path, RECORDS_CHECKPOINT, {
                    **common, "files": folded.files, "run_rows": folded.run_rows,
                })
            _write_checkpoint(self.path, META_CHECKPOINT, {
                **common, "meta": folded.meta,
            })
            progress.uncovered = 0
            progress.checkpoint_size = size

    def _read_new(self, progress: _FoldProgress) -> Optional[list[dict]]:
        """New records in time order, or None when a known file was replaced."""
        records: list[dict] = []
        seen = 0
        for path in (self.main_path, *self._agent_files()):
            try:
                info = os.stat(filesystem_path(path))
            except OSError:
                continue
            position = progress.positions.get(str(path))
            if position is None:
                position = progress.positions[str(path)] = _LogPosition(inode=info.st_ino)
            elif position.inode != info.st_ino or info.st_size < position.offset:
                return None
            seen += 1
            if info.st_size == position.offset:
                continue
            found, position.offset, skipped = read_appended(
                path, position.offset, replaced_traces=False, located_as=_log_name(self.path, path))
            progress.skipped_lines += skipped
            records.extend(found)
        if seen < len(progress.positions):
            return None
        records.sort(key=lambda record: record.get("ts", 0))
        return records

    def _remember_meta(self, fingerprint: tuple, meta: dict) -> None:
        serialized = _json_dumps_bytes(meta)
        with _meta_cache_lock:
            _meta_cache[str(self.path)] = (fingerprint, serialized)
            _meta_cache.move_to_end(str(self.path))
            while len(_meta_cache) > _META_CACHE_CAPACITY:
                _meta_cache.popitem(last=False)

    def _read_meta_fast(self, fingerprint: tuple) -> dict:
        """The fields, at least as new as ``fingerprint``.

        That is taken before the read: a record appended meanwhile changes the
        size, so the next read looks again. Taken afterwards it would vouch
        for a record the read missed, and every later reader, a writer under
        the session lock too, would be handed the old fields as the current
        ones.
        """
        with self._fold_lock:
            folded = self._folded
            if folded is not None and folded[0] == fingerprint:
                return _json_loads(_json_dumps_bytes(folded[1].meta))

        main_size, agent_count, agent_size = fingerprint
        # A log shorter than what makes a checkpoint worth writing is read as fast as one.
        found = (_read_checkpoint(self.path, META_CHECKPOINT)
                 if max(main_size, 0) + agent_size >= META_CHECKPOINT_MIN_BYTES else None)
        if found is not None:
            content, positions, _size = found
            meta: dict = dict(content.get("meta") or {})
            newest = int(content.get("newest") or 0)
            covered = sum(pos.offset for pos in positions.values())
        else:
            meta = {}
            positions = {}
            newest = 0
            covered = 0

        def _scan(scan_positions: dict[str, _LogPosition]) -> Optional[list[dict]]:
            records: list[dict] = []
            seen = 0
            for path in (self.main_path, *(self._agent_files() if agent_count else ())):
                try:
                    info = os.stat(filesystem_path(path))
                except OSError:
                    continue
                position = scan_positions.get(str(path))
                if position is None:
                    position = scan_positions[str(path)] = _LogPosition(inode=info.st_ino)
                elif position.inode != info.st_ino or info.st_size < position.offset:
                    return None
                seen += 1
                if info.st_size == position.offset:
                    continue
                found_records, position.offset, _skipped = read_appended(
                    path, position.offset, containing=META_PATCH_MARKER,
                )
                for rec in found_records:
                    if rec.get("type") == "meta.patch":
                        records.append(rec)
            if seen < len(scan_positions):
                return None
            records.sort(key=lambda record: record.get("ts", 0))
            return records

        records = _scan(positions)
        if records is None or (records and records[0].get("ts", 0) <= newest):
            meta = {}
            positions = {}
            newest = 0
            covered = 0
            records = _scan(positions) or []

        for record in records:
            data = record.get("data") or {}
            meta.update(data.get("set") or {})
            for key in data.get("unset") or []:
                meta.pop(key, None)
        if records:
            newest = records[-1].get("ts", 0)

        total_bytes = sum(pos.offset for pos in positions.values())
        if positions and total_bytes - covered >= META_CHECKPOINT_MIN_BYTES:
            cp_positions = _checkpoint_positions(self.path, positions)
            if cp_positions is not None:
                _write_checkpoint(self.path, META_CHECKPOINT, {
                    "version": _CHECKPOINT_VERSION,
                    "positions": cp_positions,
                    "newest": newest,
                    "meta": meta,
                })
        return meta

    def read_meta(self) -> dict:
        fingerprint = self.stat_fingerprint()
        with _meta_cache_lock:
            cached = _meta_cache.get(str(self.path))
        if cached is not None and cached[0] == fingerprint:
            return _json_loads(cached[1])
        meta = self._read_meta_fast(fingerprint)
        # A folder moved meanwhile gave nothing, and it may come back unchanged.
        if meta or self.exists():
            self._remember_meta(fingerprint, meta)
        return meta

    def list_history(self) -> list[dict]:
        """Current node payloads in seq order."""
        _fingerprint, folded = self._fold()
        return in_order(folded.nodes)

    def has_nodes(self) -> bool:
        """Whether the session holds a message.

        A log in which no line names a node record holds none, and is not
        folded. A match is confirmed by the fold: the node may have been
        deleted, or a state document may hold the same bytes.
        """
        for path in (self.main_path, *self._agent_files()):
            try:
                if _holds_bytes(path, NODE_RECORD_MARKER):
                    return bool(self.list_history())
            except OSError:
                continue
        return False

    def last_put(self, node_id: str) -> Optional[dict]:
        """The payload of the last ``node.put`` of ``node_id``, or None when
        there is none, the node was deleted after it, or it is not within
        ``LAST_PUT_READ_BYTES`` of the end of a file.

        Read backwards from the end of each file, the one written last
        first: a HEAD's line is usually near the end of its log. Fields
        patched since are not applied.
        """
        def written_at(path: Path) -> int:
            try:
                return os.stat(filesystem_path(path)).st_mtime_ns
            except OSError:
                return 0

        paths = [self.main_path, *self._agent_files()]
        if len(paths) > 1:
            paths.sort(key=written_at, reverse=True)
        quoted = _json_dumps_bytes(node_id)
        payload: Optional[dict] = None
        found_at = 0
        for path in paths:
            read = 0
            try:
                for line in _lines_backwards(path):
                    if read > LAST_PUT_READ_BYTES:
                        return None
                    read += len(line)
                    start = _LINE_START_RE.match(line)
                    if start is None:
                        continue
                    if int(start[1]) <= found_at:
                        break  # A file is in time order: another one had a later line.
                    if start[2] not in (b"node.put", b"node.delete") or quoted not in line:
                        continue
                    data = (decode_line(line) or {}).get("data") or {}
                    put = data.get("payload") or {}
                    if put.get("id") == node_id:
                        payload, found_at = put, int(start[1])
                        break
                    if node_id in (data.get("ids") or ()):
                        payload, found_at = None, int(start[1])
                        break
            except OSError:
                continue
        return payload

    def read_context_file(self, name: str) -> Optional[Any]:
        target = self.path / "context" / name
        try:
            return json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    # Cleanup

    def release_fold_cache(self) -> None:
        """Drop retained fold dicts once SessionMemoryIndex holds the nodes."""
        with self._fold_lock:
            self._folded = None
            self._fold_progress = _FoldProgress()

    def destroy(self) -> None:
        """Delete the session directory."""
        with _meta_cache_lock:
            _meta_cache.pop(str(self.path), None)
        if self.path.exists():
            remove_tree(self.path, ignore_errors=True)
        self._folded = None
        self._fold_progress = _FoldProgress()
        self._initialized = False
        from .session_state_file import forget_directory
        forget_directory(self.path)
