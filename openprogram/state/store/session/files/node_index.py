"""The nodes of a conversation without their texts, and where the texts are in its logs.

Opening a conversation needs its tree: which node follows which, who wrote it,
how it ended. The texts (a tool's result, a reply's trace) are over 95 % of the
log and only the shown ones are read. ``checkpoint/nodes.json`` therefore holds
every node's small fields and, for each large one, the byte ranges of the log
lines it is made from. The values are read from the logs when something asks.

* ``Tracked`` follows the records of a fold and notes the lines each field comes from.
* ``encode`` and ``decode`` turn a fold into the file's content and back. A decoded
  node is an ``UnreadDict``: a dict that has all its keys and reads a large value
  from the logs on first access.
* ``NodeSource`` reads one node's large values, ``read_together`` those of many nodes
  in one pass over the files.

The file is derived: it can be deleted, and it is not used once the logs no longer
hold the bytes it covers (``session_log._restored_positions``). Every line read
through it is checked again by its CRC and its node id.

docs/reference/design/runtime/session/storage.html
"""
from __future__ import annotations

import copy
import logging
import os
from collections.abc import Callable, Iterable, Iterator
from typing import TYPE_CHECKING, Any, Optional

from openprogram.host._platform.filesystem import filesystem_path

if TYPE_CHECKING:
    from pathlib import Path

    from .session_log import SessionLog

_log = logging.getLogger(__name__)

#: Another value that takes more than this many characters stays in the log.
INLINE_CHARS = 160
#: Fields that decide the shape of the tree or of a turn: always in the index.
INLINE_METADATA = frozenset({"covers_ids", "attach"})
#: ``metadata`` fields are named with this prefix beside the node's own.
_METADATA = "metadata."
_EXTRA = _METADATA + "extra"
#: What was said, asked and answered: in the log unless empty, so that the index
#: weighs the same per node however long or short the texts are.
_TEXTS = frozenset({"input", "output", _EXTRA})

#: ``(log name, first byte, end)`` of one line or of neighbouring lines.
Span = tuple[str, int, int]
#: What a field is made from, oldest first: the line that set it whole, or
#: ``{"value": ...}`` for a value kept in the index, then the lines that added to it.
Origin = list
#: Field name → its origin. ``""`` is the ``node.put`` line every other field is from.
Origins = dict[str, Origin]


class NodeUnreadable(OSError):
    """A node's text is no longer in the conversation's logs."""


class _Unread:
    """Stands in an ``UnreadDict`` for a value that is still in the log."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "<unread>"

    def __str__(self) -> str:
        # orjson walks a dict subclass past its methods and hands this to
        # ``str``; failing sends the caller to ``json``, which asks for items.
        raise TypeError("a value still in the log is not text")

    def __deepcopy__(self, _memo: dict) -> "_Unread":
        return self

    def __reduce__(self) -> str:
        return "UNREAD"


UNREAD = _Unread()
#: Marks a column a node does not have.
_ABSENT = object()
_raw_get = dict.__getitem__
_raw_items = dict.items
_raw_update = dict.update
_new_dict = dict.__new__


class UnreadDict(dict):
    """A dict with all its keys whose unread values are fetched when asked for.

    ``source.value(name)`` gives one value; ``name`` is the key after ``prefix``.
    The dict itself keeps no fetched value, so a reader never puts an old one
    over what a writer has set meanwhile.
    Everything that hands the values on (``dict(d)``, ``{**d}``, ``items``,
    ``==``, copying, JSON) gives the whole content as a plain dict would.
    """

    __slots__ = ("source", "prefix", "_fields")

    def __new__(cls, content: Iterable = (), source: Any = None, prefix: str = "") -> Any:
        # ``dataclasses.asdict`` makes a dict of the same type from the values.
        return dict(content) if source is None else dict.__new__(cls)

    def __init__(self, content: Iterable, source: Any, prefix: str = ""):
        dict.__init__(self, content)
        self.source = source
        self.prefix = prefix
        self._fields: Optional[dict] = None

    def take_node_fields(self) -> Optional[dict]:
        """What ``decode`` left for the node made from this row: every field that is
        read, none of them missing or None where a node has a value. Once, as the
        caller's own; None for a row that is not as ``decode`` made it."""
        fields, self._fields = self._fields, None
        return fields

    def raw_fields(self) -> dict:
        """The content with ``UNREAD`` where a value is unread, as a plain dict."""
        return dict(_raw_items(self))

    def _fetch(self, key: str) -> Any:
        return self.source.value(self.prefix + key)

    def unread(self, key: str) -> bool:
        return dict.get(self, key) is UNREAD

    def copy_unread(self) -> "UnreadDict":
        """A copy that fetches as this one does, without fetching now."""
        return UnreadDict(_raw_items(self), self.source, self.prefix)

    # A Python ``__iter__`` keeps ``dict(d)`` and ``{**d}`` from copying the
    # stored values directly: they ask for each key instead.
    def __iter__(self) -> Iterator:
        return dict.__iter__(self)

    def __getitem__(self, key: Any) -> Any:
        value = _raw_get(self, key)
        return self._fetch(key) if value is UNREAD else value

    def get(self, key: Any, default: Any = None) -> Any:
        value = dict.get(self, key, default)
        return self._fetch(key) if value is UNREAD else value

    def items(self):  # type: ignore[override]
        return self.copy().items()

    def values(self):  # type: ignore[override]
        return self.copy().values()

    def copy(self) -> dict:
        return {key: self._fetch(key) if value is UNREAD else value for key, value in list(_raw_items(self))}

    def pop(self, key: Any, *default: Any) -> Any:
        value = dict.pop(self, key, *default)
        return self._fetch(key) if value is UNREAD else value

    def popitem(self) -> tuple:
        key, value = dict.popitem(self)
        return key, self._fetch(key) if value is UNREAD else value

    def setdefault(self, key: Any, default: Any = None) -> Any:
        value = dict.setdefault(self, key, default)
        return self._fetch(key) if value is UNREAD else value

    def __eq__(self, other: Any) -> bool:
        if not isinstance(other, dict):
            return NotImplemented  # ``None in (metadata, ...)`` reads nothing.
        return self.copy() == (other.copy() if isinstance(other, UnreadDict) else other)

    def __ne__(self, other: Any) -> bool:
        return not self == other

    __hash__ = None  # type: ignore[assignment]

    def __or__(self, other: Any) -> dict:
        return self.copy() | other

    def __ror__(self, other: Any) -> dict:
        return other | self.copy()

    def __copy__(self) -> dict:
        return self.copy()

    def __deepcopy__(self, memo: dict) -> "UnreadDict":
        # Unread values stay unread: a copy of a conversation reads no log. Each
        # copy fetches for itself, so it shares no value with this one.
        return UnreadDict(((key, value if value is UNREAD else copy.deepcopy(value, memo))
                           for key, value in list(_raw_items(self))), copy.deepcopy(self.source, memo), self.prefix)

    def __reduce__(self):  # type: ignore[override]
        return dict, (self.copy(),)

    def __reduce_ex__(self, _protocol: Any):  # type: ignore[override]
        return self.__reduce__()


def copied(row: dict) -> dict:
    """A shallow copy of ``row`` that leaves its unread values unread."""
    return row.copy_unread() if isinstance(row, UnreadDict) else dict(row)


# Which lines a field comes from


def _joined(origin: Origin, span: Span) -> None:
    """Add a line; one that follows the last directly extends its range."""
    last = origin[-1] if origin else None
    if isinstance(last, tuple) and last[0] == span[0] and last[2] == span[1]:
        origin[-1] = (last[0], last[1], span[2])
    else:
        origin.append(span)


class Tracked:
    """The origins of every node's fields, advanced record by record with the fold.

    ``stored`` are the sources of the nodes a node index gave."""

    def __init__(self, stored: Optional[dict[str, "NodeSource"]] = None):
        self._stored = stored or {}
        self._changed: dict[str, Origins] = {}

    def of(self, node_id: str) -> Optional[Origins]:
        found = self._changed.get(node_id)
        if found is None and (stored := self._stored.get(node_id)) is not None:
            return stored.origins
        return found

    def _to_change(self, node_id: str) -> Optional[Origins]:
        found = self._changed.get(node_id)
        if found is None and (stored := self._stored.get(node_id)) is not None:
            found = self._changed[node_id] = {name: list(origin) for name, origin in stored.origins.items()}
        return found

    def _add(self, origins: Origins, name: str, span: Span, value: Callable[[], Any]) -> None:
        """A line that adds to ``name``; ``value()`` is what a field kept in the index holds before it."""
        origin = origins.get(name)
        if origin is None:
            # What set the field: a patch of the whole metadata, or the node's own line.
            base = (origins.get("metadata") if name.startswith(_METADATA) else None) or origins.get("")
            origin = origins[name] = list(base) if base else [{"value": value()}]
        _joined(origin, span)

    def record(self, nodes: dict[str, dict], record: dict) -> None:
        """Follow one record. Called before the fold applies it to ``nodes``."""
        kind, data, span = record.get("type"), record.get("data") or {}, record["at"]
        if kind == "node.put":
            node_id = (data.get("payload") or {}).get("id")
            if node_id:
                self._changed[node_id] = {"": [span]}
        elif kind in ("node.patch", "node.stream"):
            node_id = data.get("id")
            node = nodes.get(node_id)
            origins = None if node is None else self._to_change(node_id)
            if origins is None:
                return
            for name in data.get("metadata") or ():
                origins[_METADATA + name] = [span]
            if kind == "node.patch":
                for name in data.get("set") or ():
                    if name == "metadata":
                        for held in [held for held in origins if held.startswith(_METADATA)]:
                            del origins[held]
                    origins[name] = [span]
                if "extra_zlib" in data:
                    origins[_EXTRA] = [span]
                return
            if "output" in data:
                origins["output"] = [span]
            elif "output_tail" in data:
                self._add(origins, "output", span, lambda: node.get("output"))
            self._add(origins, _EXTRA, span, lambda: (node.get("metadata") or {}).get("extra"))
        elif kind == "node.delete":
            for node_id in data.get("ids") or ():
                self._changed.pop(node_id, None)
                self._stored.pop(node_id, None)


# The file's content


def _is_large(name: str, value: Any) -> bool:
    if name in _TEXTS:
        return bool(value)
    if isinstance(value, str):
        return len(value) > INLINE_CHARS
    if isinstance(value, (dict, list)) and value:
        from .session_log import _json_dumps_bytes
        return len(_json_dumps_bytes(value)) > INLINE_CHARS
    return False


def _small_fields(fields: dict, prefix: str, origins: Origins, large: dict[str, Origin]) -> dict:
    """``fields`` without the large ones, whose origins go to ``large``."""
    small = {}
    for key, value in _raw_items(fields):
        name = prefix + key
        if value is not UNREAD and (name in ("id", "metadata") or (prefix and key in INLINE_METADATA)
                                    or not _is_large(name, value)):
            small[key] = value
            continue
        origin = origins.get(name)
        if origin is None and prefix:
            origin = origins.get("metadata")  # A patch that set the metadata whole.
        if origin is None:
            origin = origins.get("")
        if origin is None:
            small[key] = fields[key]  # No line is known to hold it.
        else:
            large[name] = origin
    return small


#: The fields every node has, in the order of a row. What else it holds goes in a dict after them.
_COLUMNS = ("id", "created_at", "seq", "role", "name", "caller", "predecessor", "metadata")
#: The fields of a node that are named beside its row when they are in the log,
#: and are the value given here when they are not.
_EMPTY = (("input", None), ("output", None), ("reads", []))


def encode(nodes: list[dict], tracked: Tracked) -> dict[str, Any]:
    """What ``decode`` makes the nodes from: ``{"logs": [name], "fields": [[name, ...]], "nodes": [row]}``.

    A row is ``[id, created_at, seq, role, name, caller, predecessor, metadata,
    other fields or None, [fields, range, ...], ...]``. ``fields`` is a place in
    ``fields``, a list of names: most nodes have one line for all their large
    values. A range is ``[log, first byte, end]`` with the log's place in ``logs``.
    """
    logs: dict[str, int] = {}
    fields: dict[tuple, int] = {}
    rows = []
    for node in nodes:
        origins = tracked.of(node["id"]) or {}
        large: dict[str, Origin] = {}
        small = _small_fields(node, "", origins, large)
        metadata = small.get("metadata")
        if isinstance(metadata, dict):
            small["metadata"] = _small_fields(metadata, _METADATA, origins, large)
        groups: dict[Any, tuple[list, Origin]] = {}
        for name, origin in large.items():
            # A kept value is no key; a field that has one is a group of its own.
            shared_key: Any = name if isinstance(origin[0], dict) else tuple(origin)
            groups.setdefault(shared_key, ([], origin))[0].append(name)
        row = [small.pop(name, _ABSENT) for name in _COLUMNS]
        if _ABSENT in row:
            small.update((name, value) for name, value in zip(_COLUMNS, row) if value is not _ABSENT)
            row = [node["id"], *[None] * (len(_COLUMNS) - 1)]
            small["whole"] = True
        for name, empty in _EMPTY:
            if name in small and small[name] == empty:
                del small[name]
            elif name not in small and name not in large:
                small.setdefault("without", []).append(name)
        row.append(small or None)
        for names, origin in groups.values():
            row.append([fields.setdefault(tuple(names), len(fields)), *(
                part if isinstance(part, dict) else [logs.setdefault(part[0], len(logs)), part[1], part[2]]
                for part in origin)])
        rows.append(row)
    return {"logs": list(logs), "fields": list(fields), "nodes": rows}


def decode(content: dict, log: "SessionLog") -> tuple[dict[str, dict], dict[str, "NodeSource"]]:
    """The nodes as ``encode`` was given them, the large values unread, and the
    source of each. Runs over every node of a conversation at each cold open."""
    index = _Index(log, content["logs"], content["fields"])
    unread = [({name: UNREAD for name in names if not name.startswith(_METADATA)},
               {name[len(_METADATA):]: UNREAD for name in names if name.startswith(_METADATA)})
              for names in index.fields]
    nodes: dict[str, dict] = {}
    stored: dict[str, NodeSource] = {}
    for row in content["nodes"]:
        node_id, created_at, seq, role, name, caller, predecessor, metadata, other = row[:9]
        small = {
            "id": node_id, "created_at": created_at, "seq": seq, "role": role, "name": name, "input": None,
            "output": None, "caller": caller, "predecessor": predecessor, "reads": None, "metadata": metadata,
        }
        source = stored[node_id] = NodeSource(index, node_id, row)
        in_metadata = None
        for group in row[9:]:
            own, of_metadata = unread[group[0]]
            small.update(own)
            if of_metadata:
                in_metadata = {**in_metadata, **of_metadata} if in_metadata else of_metadata
        if small["reads"] is None:
            small["reads"] = []
        if other:
            small = _with_other(small, other)
        if len(row) == 9:
            nodes[node_id] = small
            continue
        if in_metadata:
            small["metadata"] = UnreadDict({**(small["metadata"] or {}), **in_metadata}, source, _METADATA)
        # ``UnreadDict(small, source)`` without its two calls, a tenth of a cold open.
        node = nodes[node_id] = _new_dict(UnreadDict)
        _raw_update(node, small)
        node.source, node.prefix, node._fields = source, "", None
        if not other and None not in (created_at, role, name, caller, metadata):
            for group in row[9:]:
                for name in unread[group[0]][0]:
                    del small[name]
            node._fields = small
    return nodes, stored


def _with_other(small: dict, other: dict) -> dict:
    """``small`` with what its row holds beside the columns."""
    other = dict(other)
    if other.pop("whole", False):  # A node without some column: the fields it has are all in ``other``.
        kept = {name for name, _empty in _EMPTY}
        small = {name: value for name, value in small.items() if name in kept or name in other or value is UNREAD}
    for name in other.pop("without", ()):
        del small[name]
    small.update(other)
    return small


# Reading the values


def _records_at(handle: Any, span: Span) -> list[dict]:
    from .session_log import decode_line

    handle.seek(span[1])
    body = handle.read(span[2] - span[1])
    if len(body) != span[2] - span[1] or not body.endswith(b"\n"):
        raise NodeUnreadable(f"{span[0]} ends before byte {span[2]}")
    records = []
    for line in body[:-1].split(b"\n"):
        record = decode_line(line)
        if record is None:
            raise NodeUnreadable(f"{span[0]} has another line at byte {span[1]}")
        records.append(record)
    return records


class _Index:
    """What the rows of one node index refer to."""

    __slots__ = ("log", "logs", "fields")

    def __init__(self, log: "SessionLog", logs: list[str], fields: list[list[str]]):
        self.log = log
        self.logs = logs
        self.fields = fields


class NodeSource:
    """Reads the large values of one node, all of them on the first access."""

    __slots__ = ("index", "node_id", "row", "_values")

    def __init__(self, index: _Index, node_id: str, row: list):
        self.index = index
        self.node_id = node_id
        self.row = row  # As the file has it: most nodes are never read.
        self._values: Optional[dict[str, Any]] = None

    @property
    def log(self) -> "SessionLog":
        return self.index.log

    @property
    def origins(self) -> Origins:
        found: Origins = {}
        logs = self.index.logs
        for names, *parts in self.row[len(_COLUMNS) + 1:]:
            found.update(dict.fromkeys(self.index.fields[names], [
                part if type(part) is dict else (logs[part[0]], part[1], part[2]) for part in parts]))
        return found

    def value(self, name: str) -> Any:
        values = self._values
        if values is None:
            read_together([self])
            values = self._values
            if values is None:
                raise NodeUnreadable(f"node {self.node_id} of {self.log.path.name} was not read")
        return values[name]

    def is_read(self) -> bool:
        return self._values is not None

    def spans(self) -> set[Span]:
        return {part for origin in self.origins.values() for part in origin if type(part) is tuple}

    def take(self, records: dict[Span, list[dict]]) -> None:
        """Work the values out from the lines they are made from."""
        values: dict[str, Any] = {}
        folded: dict[int, dict] = {}  # Fields set by the same lines are worked out together.
        for name, origin in self.origins.items():
            if not name:
                continue
            node = folded.get(id(origin))
            if node is None:
                node = folded[id(origin)] = self._folded(name, origin, records)
            fields, key = (node.get("metadata") or {}, name[len(_METADATA):]) if name.startswith(_METADATA) else (
                node, name)
            if key not in fields:
                raise NodeUnreadable(f"{name} of node {self.node_id} is not where it was")
            values[name] = fields[key]
        self._values = values

    def _folded(self, name: str, origin: Origin, records: dict[Span, list[dict]]) -> dict:
        from .session_log import FoldedSession, apply_record, settle

        payload: dict[str, Any] = {"id": self.node_id}
        if type(origin[0]) is dict:
            value = origin[0]["value"]
            payload.update({"metadata": {name[len(_METADATA):]: value}} if name.startswith(_METADATA)
                           else {name: value})
        state = FoldedSession(nodes={self.node_id: payload})
        for span in origin:
            for record in records[span] if type(span) is tuple else ():
                data = record.get("data") or {}
                if (data.get("payload") or data).get("id") == self.node_id:
                    apply_record(state, record)
        return settle(state).nodes[self.node_id]

    def __deepcopy__(self, memo: dict) -> "NodeSource":
        return memo.setdefault(id(self), NodeSource(self.index, self.node_id, self.row))

    def __reduce__(self):  # type: ignore[override]
        return _source_of, (str(self.log.path), self.index.logs, self.index.fields, self.node_id, self.row)


def _source_of(path: str, logs: list[str], fields: list[list[str]], node_id: str, row: list) -> NodeSource:
    from .session_log import SessionLog

    return NodeSource(_Index(SessionLog(path), logs, fields), node_id, row)


def read_together(sources: Iterable[NodeSource]) -> None:
    """Read what is unread of these nodes, each log once from front to back."""
    by_log: dict[int, list[NodeSource]] = {}
    for source in sources:
        if not source.is_read():
            by_log.setdefault(id(source.log), []).append(source)
    for group in by_log.values():
        log = group[0].log
        try:
            try:
                _read_group(log.path, group)
            except OSError:
                # Another process can have moved the folder; its lines are the same there.
                if (moved := log.current_path()) == log.path:
                    raise
                _read_group(moved, group)
        except (OSError, KeyError, ValueError, TypeError) as error:
            _read_from_whole_log(log, group, error)


def _read_group(directory: "Path", group: list[NodeSource]) -> None:
    wanted: dict[str, set[Span]] = {}
    for source in group:
        for span in source.spans():
            wanted.setdefault(span[0], set()).add(span)
    records: dict[Span, list[dict]] = {}
    for name, spans in wanted.items():
        with open(filesystem_path(os.path.join(directory, name)), "rb") as handle:
            for span in sorted(spans):
                records[span] = _records_at(handle, span)
    for source in group:
        source.take(records)


def _read_from_whole_log(log: "SessionLog", group: list[NodeSource], error: Exception) -> None:
    """The lines are not where the index says: a disk fault damaged one, or the
    logs were replaced since. The conversation's own logs, read whole, still
    decide, for these nodes now and for the others when it is next opened."""
    from .session_log import SessionLog

    directory = log.current_path()
    _log.warning("the texts of %d nodes of %s are not where its node index says (%s); its logs are read whole",
                 len(group), directory.name, error)
    log.forget_synced()
    nodes = SessionLog(directory).fold_whole().nodes
    gone = []
    for source in group:
        node = nodes.get(source.node_id)
        if node is None:
            gone.append(source.node_id)
            continue
        metadata = node.get("metadata") or {}
        source._values = {name: metadata.get(name[len(_METADATA):]) if name.startswith(_METADATA) else node.get(name)
                          for name in source.origins if name}
    if gone:
        raise NodeUnreadable(f"{', '.join(gone)} no longer in {directory}") from error


__all__ = ["NodeSource", "NodeUnreadable", "Tracked", "UNREAD", "UnreadDict", "copied", "decode", "encode",
           "read_together"]
