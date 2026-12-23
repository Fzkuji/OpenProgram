"""The old form of a conversation: a folder of append-only logs, read and never written.

::

    <session>/main.jsonl              one line per change, by the process that held worker.lock
    <session>/agents/<id>.jsonl       the same, by every other process
    <session>/functions/<id>.jsonl    what one durable function did

A conversation is the fold of all its lines in the order of their time. The
checkpoints beside them only repeat that, so they are not read. Lines are taken
one at a time: a log of 2.3 GB holds a few hundred megabytes of conversation.

This is the reading side of what ``state/store/session/files/session_log.py``,
``runtime/execution/store/run_tables.py``, ``runtime/execution/agent_journal.py``
and ``runtime/execution/function_log.py`` wrote. The form is over, so nothing
here follows a change of the product.
"""
from __future__ import annotations

import base64
import heapq
import json
import os
import re
import zlib
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from openprogram.host._platform.filesystem import filesystem_path
from openprogram.host._platform.json_codec import loads

MAIN_LOG = "main.jsonl"
AGENT_LOGS = "agents"
FUNCTION_LOGS = "functions"

_CRC_FIELD = b',"crc":"'
_CRC_SUFFIX = len(_CRC_FIELD) + 8 + len(b'"}')
_TIME = re.compile(rb'\{"ts":(\d{1,20}),')

#: Of the run tables: the key of a row, and the columns no two rows may share.
#: Workflow revisions and budget scopes are not here: they are in ``revisions.jsonl``.
RUN_TABLES: dict[str, tuple[tuple[str, ...], tuple[tuple[str, ...], ...]]] = {
    "runs": (("run_id",), ()),
    "executions": (("execution_id",), ()),
    "commands": (("command_id",), ()),
    "attempts": (("attempt_id",), (("execution_id", "generation"),)),
    "effects": (("effect_id",), ()),
    "checkpoints": (("checkpoint_id",), (("content_hash",),)),
    "execution_inputs": (("execution_id",), (("session_id", "client_request_id"),)),
    "execution_agent_turn_inputs": (("execution_id",), ()),
    "execution_waits": (("wait_id",), ()),
    "execution_stop_marks": (("session_id", "client_request_id"), ()),
    "execution_resource_intents": (("intent_id",), (("execution_id", "idempotency_key"),)),
    "execution_audit_events": (("execution_id", "sequence"), (("audit_id",),)),
    "execution_events": (("sequence",), (("execution_id", "execution_sequence"),)),
    "execution_state_blobs": (("execution_id", "ref"), (("execution_id", "sha256"),)),
    "execution_state_blob_refs": (("execution_id", "ref", "reference_kind", "reference_id"), ()),
    "job_admissions": (("admission_id",), (("job_id",),)),
    "job_finalizations": (("job_id",), ()),
    "usage_reservations": (("reservation_id",), ()),
}
#: Lines of older versions name a removed row by these columns.
_OLDER_KEYS = {"execution_state_blob_refs": ("execution_id", "ref", "name")}


class NotSorted(Exception):
    """The lines of one file are not in the order of their time: its writer's clock went back."""


def decode_line(line: bytes) -> dict[str, Any] | None:
    """The record on a line without its newline, or ``None`` when its checksum is wrong."""
    body, suffix = line[:-_CRC_SUFFIX], line[-_CRC_SUFFIX:]
    if not body or not suffix.startswith(_CRC_FIELD):
        return None
    try:
        if zlib.crc32(body) != int(suffix[len(_CRC_FIELD):-2], 16):
            return None
        record = loads(body + b"}")
    except (ValueError, RecursionError):
        return None
    return record if isinstance(record, dict) else None


@dataclass
class Step:
    """A tool the journal of a turn saw start or end."""

    started: dict[str, Any] | None = None
    ended: dict[str, Any] | None = None     # without the result, which its node has
    suspended: bool = False


@dataclass
class Response:
    """One response of the model in the journal of a turn, without its text."""

    action_id: str
    facts: dict[str, Any]                   # model, usage, stop reason, ...
    calls: list[str]                        # ids of the calls it made
    cards: int                              # how many pieces of it a chat shows
    loaded: list[str]                       # tools loaded so far
    steps: dict[str, Step] = field(default_factory=dict)

    @property
    def failed(self) -> bool:
        return self.facts.get("stop_reason") == "error"


@dataclass
class Journal:
    """What a turn did, by its execution."""

    turn: dict[str, Any] = field(default_factory=dict)
    snapshot: dict[str, Any] = field(default_factory=dict)
    responses: list[Response] = field(default_factory=list)
    steers: list[dict[str, Any]] = field(default_factory=list)      # {"message_id", "command_id", "after": responses before it}
    repeat_failures: dict[str, Any] = field(default_factory=dict)
    failure_results: dict[str, Any] = field(default_factory=dict)


@dataclass
class OldConversation:
    """Everything the logs of a conversation add up to."""

    folder: Path
    nodes: list[dict[str, Any]] = field(default_factory=list)       # in the store's order
    meta: dict[str, Any] = field(default_factory=dict)
    documents: dict[str, str] = field(default_factory=dict)         # small files by name, as text
    runs: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    journals: dict[str, Journal] = field(default_factory=dict)      # by execution
    functions: dict[str, dict[str, Any]] = field(default_factory=dict)
    damaged: int = 0                                                # lines that could not be read


def log_files(folder: Path) -> list[Path]:
    agents = folder / AGENT_LOGS
    try:
        names = sorted(name for name in os.listdir(filesystem_path(agents)) if name.endswith(".jsonl"))
    except OSError:
        names = []
    return [path for path in (folder / MAIN_LOG, *(agents / name for name in names))
            if os.path.exists(filesystem_path(path))]


def is_old_conversation(folder: Path) -> bool:
    return bool(log_files(folder))


def read(folder: str | Path) -> OldConversation:
    """Fold a conversation. It opens files to read and nothing else."""
    folder = Path(folder)
    files = log_files(folder)
    for lines in (_by_file, _by_time):      # the second reads each line where the first pass found it
        fold = _Fold(folder)
        try:
            for record in lines(files, fold):
                fold.apply(record)
        except NotSorted:
            continue
        break
    found = fold.finish()
    directory = folder / FUNCTION_LOGS
    if directory.is_dir():
        for path in sorted(directory.glob("*.jsonl")):
            found.functions[unquote(path.stem)] = _function(path, fold)
    return found


def _lines(path: Path) -> Iterator[tuple[int, bytes]]:
    """The whole lines of a file and where each begins. What follows the last newline was cut short."""
    at = 0
    with open(filesystem_path(path), "rb") as handle:
        for line in handle:
            if line.endswith(b"\n"):
                yield at, line[:-1]
            at += len(line)


def _records(path: Path, fold: "_Fold") -> Iterator[dict[str, Any]]:
    before = 0
    for _at, line in _lines(path):
        record = decode_line(line)
        if record is None:
            fold.found.damaged += 1
            continue
        time = record.get("ts", 0)
        if time < before:
            raise NotSorted
        before = time
        yield record


def _by_file(files: list[Path], fold: "_Fold") -> Iterator[dict[str, Any]]:
    return heapq.merge(*(_records(path, fold) for path in files), key=lambda record: record.get("ts", 0))


def _by_time(files: list[Path], fold: "_Fold") -> Iterator[dict[str, Any]]:
    places = []
    for number, path in enumerate(files):
        for at, line in _lines(path):
            found = _TIME.match(line)
            places.append((int(found.group(1)) if found else 0, number, at))
    places.sort()
    handles = [open(filesystem_path(path), "rb") for path in files]
    try:
        for _time, number, at in places:
            handles[number].seek(at)
            record = decode_line(handles[number].readline()[:-1])
            if record is None:
                fold.found.damaged += 1
            else:
                yield record
    finally:
        for handle in handles:
            handle.close()


class _Fold:
    """The state while the lines come in.

    A reply was written again with its whole trace many times. The trace is
    therefore kept as it was stored until the end, with what was streamed after it.
    """

    def __init__(self, folder: Path) -> None:
        self.found = OldConversation(folder)
        self._nodes: dict[str, dict[str, Any]] = {}
        self._packed: dict[str, str] = {}
        self._streamed: dict[str, list[dict[str, Any]]] = {}
        self._tails: dict[str, list[str]] = {}
        self._rows: dict[str, dict[tuple[Any, ...], dict[str, Any]]] = {name: {} for name in RUN_TABLES}
        self._holders: dict[tuple[str, tuple[str, ...]], dict[tuple[Any, ...], tuple[Any, ...]]] = {}

    def apply(self, record: dict[str, Any]) -> None:
        kind, data = record.get("type"), record.get("data") or {}
        todo = _APPLY.get(kind)     # type: ignore[arg-type]
        if todo is not None:
            todo(self, data)
        elif isinstance(kind, str) and kind.startswith("turn."):
            _journal(self.found.journals.setdefault(str(data.get("execution_id") or ""), Journal()), kind, data)

    # -- messages ----------------------------------------------------------------

    def _put(self, data: dict[str, Any]) -> None:
        payload = data.get("payload") or {}
        id = payload.get("id")
        if id:
            self._drop(id)
            self._nodes[id] = payload

    def _drop(self, id: str) -> None:
        for kept in (self._packed, self._streamed, self._tails):
            kept.pop(id, None)

    def _patch(self, data: dict[str, Any]) -> None:
        for patch in data["batch"] if "batch" in data else (data,):
            self._patch_one(patch)

    def _patch_one(self, data: dict[str, Any]) -> None:
        id = str(data.get("id"))
        node = self._nodes.get(id)
        if node is None:
            return
        fields, metadata = data.get("set") or {}, data.get("metadata")
        self._merge(node, fields, metadata)
        if "output" in fields:
            self._tails.pop(id, None)
        if "extra_zlib" in data:
            self._packed[id] = data["extra_zlib"]
            self._streamed.pop(id, None)
        elif isinstance(metadata, dict) and "extra" in metadata:
            self._packed.pop(id, None)
            self._streamed.pop(id, None)

    @staticmethod
    def _merge(node: dict[str, Any], fields: dict[str, Any], metadata: Any) -> None:
        node.update(fields)
        if metadata:
            if not isinstance(node.get("metadata"), dict):
                node["metadata"] = {}
            node["metadata"].update(metadata)

    def _stream(self, data: dict[str, Any]) -> None:
        id = str(data.get("id"))
        node = self._nodes.get(id)
        if node is None:
            return
        self._merge(node, {"output": data["output"]} if "output" in data else {}, data.get("metadata"))
        if "output" in data:
            self._tails.pop(id, None)
        elif "output_tail" in data:
            self._tails.setdefault(id, []).append(str(data["output_tail"]))
        self._streamed.setdefault(id, []).append(
            {key: data[key] for key in ("from", "blocks", "text", "stream_seq") if key in data})

    def _delete(self, data: dict[str, Any]) -> None:
        for id in data.get("ids") or ():
            self._nodes.pop(id, None)
            self._drop(id)

    # -- the conversation --------------------------------------------------------

    def _meta(self, data: dict[str, Any]) -> None:
        self.found.meta.update(data.get("set") or {})
        for key in data.get("unset") or ():
            self.found.meta.pop(key, None)

    def _file(self, data: dict[str, Any]) -> None:
        name = data.get("name")
        if name and data.get("content") is None:
            self.found.documents.pop(name, None)
        elif name:
            self.found.documents[name] = data["content"]

    # -- run rows ----------------------------------------------------------------

    def _run_rows(self, data: dict[str, Any]) -> None:
        for line in data.get("rows") or ():
            table = line.get("t")
            if table in RUN_TABLES:
                self._run_row(table, line)

    def _run_row(self, table: str, line: dict[str, Any]) -> None:
        rows, (key, unique) = self._rows[table], RUN_TABLES[table]
        gone = line.get("gone")
        if gone is not None and len(gone) == len(key):
            self._unlink(table, tuple(gone))
            return
        if gone is not None:
            named = dict(zip(_OLDER_KEYS.get(table, key), gone))
            for found in [at for at, row in rows.items() if all(row.get(name) == value for name, value in named.items())]:
                self._unlink(table, found)
            return
        row = line.get("r") or {}
        at = tuple(row.get(name) for name in key)
        self._unlink(table, at)
        for columns in unique:
            value = tuple(row.get(name) for name in columns)
            if None not in value:
                holders = self._holders.setdefault((table, columns), {})
                if value in holders:
                    self._unlink(table, holders[value])
                holders[value] = at
        rows[at] = row

    def _unlink(self, table: str, at: tuple[Any, ...]) -> None:
        row = self._rows[table].pop(at, None)
        if row is None:
            return
        for columns in RUN_TABLES[table][1]:
            holders = self._holders.get((table, columns), {})
            value = tuple(row.get(name) for name in columns)
            if holders.get(value) == at:
                del holders[value]

    # -- the end -----------------------------------------------------------------

    def finish(self) -> OldConversation:
        for id, pieces in self._tails.items():
            node = self._nodes[id]
            node["output"] = "".join((str(node.get("output") or ""), *pieces))
        for id in {**self._packed, **self._streamed}:
            node = self._nodes[id]
            metadata = node["metadata"] = node.get("metadata") if isinstance(node.get("metadata"), dict) else {}
            metadata["extra"] = self._extra(id, metadata.get("extra"))
        self.found.nodes = sorted(self._nodes.values(), key=_place)
        self.found.runs = {name: list(rows.values()) for name, rows in self._rows.items() if rows}
        return self.found

    def _extra(self, id: str, current: Any) -> Any:
        """The trace of a reply: what was stored last, and what was streamed since."""
        if id in self._packed:
            try:
                current = zlib.decompress(base64.b64decode(self._packed[id], validate=True)).decode("utf-8")
            except (ValueError, zlib.error):
                self.found.damaged += 1
        changes = self._streamed.get(id)
        if not changes:
            return current
        extra = current
        if not isinstance(extra, dict):
            try:
                extra = json.loads(extra) if extra else {}
            except (TypeError, ValueError):
                extra = {}
            if not isinstance(extra, dict):
                extra = {}
        _stream_into(extra, changes)
        return extra


_APPLY: dict[str, Callable[[_Fold, dict[str, Any]], None]] = {
    "node.put": _Fold._put, "node.patch": _Fold._patch, "node.stream": _Fold._stream, "node.delete": _Fold._delete,
    "meta.patch": _Fold._meta, "file.put": _Fold._file, "turn.rows": _Fold._run_rows,
}


def _place(node: dict[str, Any]) -> tuple[int, str, str]:
    return int(node.get("seq", -1)), str(node.get("role") or "x")[:1], str(node.get("id") or "")


def _stream_into(extra: dict[str, Any], changes: Iterable[dict[str, Any]]) -> None:
    """Advance the blocks of a reply: ``text: [i, s]`` adds to block ``i``, ``from: k`` replaces all from ``k`` on."""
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
        blocks[index] = {**blocks[index], "text": "".join((str(blocks[index].get("text") or ""), *pieces))}


# The journal of a turn


def _journal(journal: Journal, kind: str, data: dict[str, Any]) -> None:
    responses = journal.responses
    if kind == "turn.snapshot":
        journal.snapshot = data.get("snapshot") or {}
    elif kind == "turn.decision":
        message = data.get("message") or {}
        content = [item for item in message.get("content") or () if isinstance(item, dict)]
        responses.append(Response(
            str(data.get("action_id") or ""), {key: value for key, value in message.items() if key not in ("content", "role")},
            [str(item.get("id")) for item in content if item.get("type") == "toolCall"], sum(map(_is_shown, content)),
            list(data.get("loaded_deferred_tools") or ())))
        journal.turn = data.get("turn") or journal.turn
    elif kind == "turn.steer":
        if not any(steer.get("command_id") == data.get("command_id") for steer in journal.steers):
            journal.steers.append({"message_id": data.get("message_id"), "command_id": data.get("command_id"),
                                   "after": len(responses)})
    elif responses and "tool_call_id" in data:
        step = responses[-1].steps.setdefault(str(data["tool_call_id"]), Step())
        if kind == "turn.tool_started":
            step.started, step.suspended = data, False
        elif kind == "turn.tool_suspended":
            step.started, step.suspended = None, True
        elif kind == "turn.tool_result":
            step.ended = {"outcome": data.get("outcome"), "is_error": bool(data.get("is_error"))}
            journal.repeat_failures = data.get("repeat_failures") or {}
            journal.failure_results = data.get("failure_results") or {}
            responses[-1].loaded = list(data.get("loaded_deferred_tools") or ())


def _is_shown(item: dict[str, Any]) -> bool:
    kind = item.get("type")
    return bool(kind == "toolCall" or (kind == "text" and item.get("text"))
                or (kind == "thinking" and (item.get("thinking") or item.get("thinking_signature"))))


# The log of a durable function


def _function(path: Path, fold: _Fold) -> dict[str, Any]:
    """What one durable function did, by the names its own file uses."""
    saved: list[dict[str, Any]] = []
    nodes: dict[str, list[Any]] = {}
    steps: dict[str, dict[str, Any]] = {}
    requests: list[dict[str, Any]] = []
    for record in _records(path, fold):
        kind, data = str(record.get("type")), record.get("data") or {}
        if kind == "function.save":
            saved = [row for row in saved if (row["kind"], row["key"]) != (data["kind"], data["key"])]
            saved.append(data)
        elif kind == "function.node":
            nodes.setdefault(data["key"], []).append(data["node"])
        elif kind == "function.step.started":
            steps[data["action_id"]] = {
                **{key: data[key] for key in ("identity", "input_hash", "code_hash", "attempt_id")},
                "started_at": data["at"], "status": "dispatched"}
        elif kind in ("function.step.committed", "function.step.resolved") and data["action_id"] in steps:
            settled = kind == "function.step.committed"
            receipt = None if settled else data["receipt"]
            steps[data["action_id"]].update(
                status="committed" if settled else data["outcome"], receipt=receipt, settled_at=data["at"],
                result=data["result"] if settled else receipt.get("result"))
        elif kind == "function.request" and data not in requests:
            requests.append(data)
    return {"saved": saved, "nodes": nodes, "steps": steps, "requests": requests}


__all__ = ["Journal", "OldConversation", "RUN_TABLES", "Response", "Step", "decode_line", "is_old_conversation", "log_files",
           "read"]
