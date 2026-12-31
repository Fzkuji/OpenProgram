"""Read Claude Code transcripts (``~/.claude/projects/<slug>/<id>.jsonl``).

Each line is one record. Conversation records (``user`` / ``assistant``)
carry ``uuid`` and ``parentUuid``; a rewind leaves the abandoned records
in the file and starts a new chain from an earlier parent, and a
compaction restarts the chain with ``logicalParentUuid`` pointing back
across the boundary. The conversation the user last saw is therefore the
chain walked back from the newest record, not the file in order.

Assistant records hold one content block each (text, thinking or
tool_use); tool results come back as ``tool_result`` blocks inside the
next user record. Subagent transcripts live in their own files and are
marked ``isSidechain``; their outcome already reaches the main chain as
the Task tool's result, so they are not imported separately.

A session's identity is its file name. ``sessionId`` inside the records
is not: a forked session starts with copies of its parent's records,
parent ``sessionId`` included.

Claude Code run with ``CLAUDE_CONFIG_DIR`` keeps its sessions in that
folder, so a person with more than one Claude account has more than one
(``~/.claude-work`` beside ``~/.claude``); every such folder is read
(:func:`default_homes`). A session moved to another folder with ``/cd``
is that folder's: Claude Code writes ``{"type":"relocated",
"relocatedCwd":…}`` and the lines before keep the old ``cwd``
(:func:`cwd_after`).
"""
from __future__ import annotations

import glob
import json
import os
import re
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Iterator, Optional

from . import _fast_json
from ._media_guard import document_label as _shared_document_label

from .model import CLAUDE_CODE, Candidate, ExternalSession, ToolBlock, Turn, changed, is_control, text_fingerprint
from .sanitize import clean_user_text, identity_text, is_command, shown_user_text
from .timeparse import fallback_title, last_message_time, parse_timestamp

_TITLE_MARKER = re.compile(rb'"type"[ \t\r\n]*:[ \t\r\n]*"(?:custom-title|ai-title|summary|relocated)"')
_CHUNK = 256 << 10
_PEEK_BYTES = 4096
_ENTRYPOINT_DIRECT_LIMIT = 16384
#: Raised when what a message shows changes (``sanitize.clean_user_text``): a scan kept
#: from before holds a first message read the old way, and is made again.
_CLEANER = 2

_WS_OPEN = re.compile(rb"[ \t\r\n]*\{[ \t\r\n]*")
_COLON = re.compile(rb"[ \t\r\n]*:[ \t\r\n]*")
_NEXT_MEMBER = re.compile(rb"[ \t\r\n]*([,}])[ \t\r\n]*")
_JSON_STRING = re.compile(rb'"[^"\\\x00-\x1f]*(?:\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})[^"\\\x00-\x1f]*)*"')
_JSON_SCALAR = re.compile(rb"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?|true|false|null")
_JSON_STRUCT = re.compile(rb'"[^"\\\x00-\x1f]*(?:\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})[^"\\\x00-\x1f]*)*"|[{}[\]]')
_FAST_TYPE_FIRST = re.compile(rb'[ \t\r\n]*\{[ \t\r\n]*"type"[ \t\r\n]*:[ \t\r\n]*"([^"\\\x00-\x1f]*)"[ \t\r\n]*[,}]')
_TITLE_TYPES = frozenset({"custom-title", "ai-title", "summary", "relocated"})
#: Claude Code bookkeeping records that never carry conversation messages, ``uuid`` links,
#: ``cwd``, titles, or live-tail state (``api-request`` is kept out because ``claude_live`` uses it).
_IGNORED_TYPES = frozenset({
    "api-request-blob",
    "api-request-shape",
    "api-request-route",
    "prompt_snapshot",
    "deferred_tools_record",
    "file-history-snapshot",
    "file-history-delta",
    "data-flow-records",
    "data-flow-incomplete",
    "last-prompt",
    "queue-operation",
    "agent-name",
    "atis-latch",
    "mode",
    "call-started",
    "pr-link",
    "frame-link",
    "worktree-state",
    "artifact-autoreact-ledger",
    "artifact-comment-monitor",
    "cost-state",
    "tools-used",
    "derived-from",
    "session-owner",
    "isolation-latch",
})
_IGNORED_PARSE_TYPES = _IGNORED_TYPES | frozenset({"api-request"})


def _decode_json_string(raw: bytes, start: int, end: int) -> Optional[str]:
    if end - start > _PEEK_BYTES:
        return None
    token = raw[start:end]
    if b"\\" not in token:
        try:
            return token[1:-1].decode("utf-8")
        except UnicodeDecodeError:
            return None
    try:
        value = _fast_json.loads(token)
    except (ValueError, UnicodeDecodeError):
        return None
    return value if isinstance(value, str) else None


def _skip_json_scalar(raw: bytes, pos: int, end: int) -> int:
    if pos >= end:
        return -1
    match = _JSON_STRING.match(raw, pos, end) if raw[pos] == 0x22 else _JSON_SCALAR.match(raw, pos, end)
    return match.end() if match is not None else -1


def _skip_json_value(raw: bytes, pos: int, end: int) -> int:
    if pos >= end:
        return -1
    byte = raw[pos]
    if byte in (0x7B, 0x5B):  # '{' or '['
        stack: list[int] = []
        for match in _JSON_STRUCT.finditer(raw, pos, end):
            ch = raw[match.start()]
            if ch == 0x7B:
                stack.append(0x7D)
            elif ch == 0x5B:
                stack.append(0x5D)
            elif ch in (0x7D, 0x5D):
                if not stack or stack.pop() != ch:
                    return -1
                if not stack:
                    return match.end()
        return -1
    return _skip_json_scalar(raw, pos, end)


def _peek_record_type(raw: bytes, *, start: int = 0, limit: int = _PEEK_BYTES) -> Optional[str]:
    """Read top-level ``type`` from a JSONL line prefix using exact RFC 8259 grammar.

    Returns ``None`` on unusual key order (non-scalar before ``type``), missing ``type``,
    or syntax ambiguity so callers fall back safely to ``_fast_json.loads``.
    """
    end = min(len(raw), start + limit)
    fast = _FAST_TYPE_FIRST.match(raw, start, end)
    if fast is not None:
        try:
            return fast.group(1).decode("utf-8")
        except UnicodeDecodeError:
            return None
    om = _WS_OPEN.match(raw, start, end)
    if om is None:
        return None
    pos = om.end()
    while pos < end:
        if raw[pos] == 0x7D:
            return None
        km = _JSON_STRING.match(raw, pos, end)
        if km is None:
            return None
        key = _decode_json_string(raw, km.start(), km.end())
        if key is None:
            return None
        cm = _COLON.match(raw, km.end(), end)
        if cm is None:
            return None
        pos = cm.end()
        if key == "type":
            vm = _JSON_STRING.match(raw, pos, end)
            if vm is None or _NEXT_MEMBER.match(raw, vm.end(), end) is None:
                return None
            return _decode_json_string(raw, vm.start(), vm.end())
        pos = _skip_json_scalar(raw, pos, end)
        if pos < 0:
            return None
        nm = _NEXT_MEMBER.match(raw, pos, end)
        if nm is None or nm.group(1) == b"}":
            return None
        pos = nm.end()
    return None


def _discard_line_tail(fh) -> tuple[int, bool]:
    """Skip the rest of a line in bounded ``_CHUNK`` slices; returns ``(bytes_read, saw_newline)``."""
    total = 0
    while True:
        chunk = fh.readline(_CHUNK)
        if not chunk:
            return total, False
        total += len(chunk)
        if chunk.endswith(b"\n"):
            return total, True


def _scan_entrypoint(raw: bytes, stem: str) -> tuple[Optional[bool], Optional[str]]:
    """Extract top-level ``entrypoint`` matching ``sessionId == stem`` (or absent ``sessionId``)
    without decoding large nested ``message`` or ``attachment`` values.

    Returns ``(True, entrypoint)``, ``(False, None)`` when definitely absent/mismatched, or
    ``(None, None)`` to fall back to ``_fast_json.loads``.
    """
    end = len(raw)
    om = _WS_OPEN.match(raw, 0, end)
    if om is None:
        return None, None
    pos = om.end()
    entrypoint: Optional[str] = None
    session_id: Optional[str] = None
    saw_session_id = False
    while pos < end:
        if raw[pos] == 0x7D:
            pos += 1
            break
        km = _JSON_STRING.match(raw, pos, end)
        if km is None:
            return None, None
        key = _decode_json_string(raw, km.start(), km.end())
        if key is None:
            return None, None
        cm = _COLON.match(raw, km.end(), end)
        if cm is None:
            return None, None
        pos = cm.end()
        if key == "entrypoint":
            vm = _JSON_STRING.match(raw, pos, end)
            if vm is None:
                return None, None
            val = _decode_json_string(raw, vm.start(), vm.end())
            if val is None:
                return None, None
            entrypoint = val
            pos = vm.end()
        elif key == "sessionId":
            vm = _JSON_STRING.match(raw, pos, end)
            if vm is None:
                return None, None
            val = _decode_json_string(raw, vm.start(), vm.end())
            if val is None:
                return None, None
            session_id = val
            saw_session_id = True
            pos = vm.end()
        else:
            pos = _skip_json_value(raw, pos, end)
            if pos < 0:
                return None, None
        nm = _NEXT_MEMBER.match(raw, pos, end)
        if nm is None:
            return None, None
        pos = nm.end()
        if nm.group(1) == b"}":
            break
    else:
        return None, None
    while pos < end and raw[pos] in (0x20, 0x09, 0x0A, 0x0D):
        pos += 1
    if pos != end:
        return None, None
    if entrypoint and (not saw_session_id or session_id == stem):
        return True, entrypoint
    return False, None


def _extract_entrypoint(raw: bytes, stem: str) -> Optional[str]:
    """Top-level ``entrypoint`` of ``raw`` when it belongs to ``stem``, else None."""
    if b'"entrypoint"' not in raw and b"\\u" not in raw:
        return None
    if len(raw) > _ENTRYPOINT_DIRECT_LIMIT:
        ok, found = _scan_entrypoint(raw, stem)
        if ok is True:
            return found
        if ok is False:
            return None
    try:
        record = _fast_json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None
    if (isinstance(record, dict) and record.get("entrypoint")
            and record.get("sessionId", stem) == stem):
        return str(record["entrypoint"])
    return None


def default_home() -> Path:
    """The folder a plain ``claude`` keeps its sessions in: ``$CLAUDE_CONFIG_DIR``, else ``~/.claude``."""
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def _holds_sessions(folder: Path) -> bool:
    return (folder / "projects").is_dir()


def _same_key(folder: Path) -> str:
    try:
        return os.path.realpath(folder)
    except OSError:
        return str(folder)


def default_homes(user_home: Optional[Path] = None) -> list[Path]:
    """Every Claude Code config folder of the person's, :func:`default_home` first.

    After yetone/magpie ``appdir/claude_homes.go`` ``ClaudeHomesIn`` (MIT
    License, Copyright (c) yetone): nothing records the folders a
    ``CLAUDE_CONFIG_DIR`` named, so they are looked for in the home folder,
    and beside the main folder: an entry whose name, lowercased and without
    a leading ``.``, starts with ``claude`` and holds ``projects/``, or a
    folder one level down in such an entry (``~/.claude-profiles/work``).
    Each folder is listed once by where its links lead."""
    user_home = Path(user_home) if user_home is not None else Path.home()
    main = Path(os.environ.get("CLAUDE_CONFIG_DIR") or user_home / ".claude")
    found = [main]
    seen = {_same_key(main)}

    def add(folder: Path) -> None:
        key = _same_key(folder)
        if key not in seen:
            seen.add(key)
            found.append(folder)

    roots = [user_home]
    if _same_key(main.parent) != _same_key(user_home):
        roots.append(main.parent)
    for root in roots:
        try:
            entries = sorted(os.scandir(root), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            if not entry.name.lower().removeprefix(".").startswith("claude"):
                continue
            folder = Path(root) / entry.name
            if not folder.is_dir():
                continue
            if _holds_sessions(folder):
                add(folder)
                continue
            try:
                subs = sorted(os.scandir(folder), key=lambda e: e.name)
            except OSError:
                continue
            for sub in subs:
                if _holds_sessions(folder / sub.name):
                    add(folder / sub.name)
    return found


def discover(home: Optional[Path] = None) -> list[Path]:
    root = (home or default_home()) / "projects"
    if not root.is_dir():
        return []
    return sorted(p for p in root.glob("*/*.jsonl") if p.is_file())


def transcripts(homes: Optional[list[Path]] = None) -> dict[str, Path]:
    """Every main transcript by session id, over ``homes`` (default: :func:`default_homes`).

    A session id found more than once (in two project folders, or in two
    config folders) is one session: the newest file is kept."""
    found: dict[str, tuple[float, Path]] = {}
    for home in default_homes() if homes is None else homes:
        for path in (Path(home) / "projects").glob("*/*.jsonl"):
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if path.stem not in found or mtime > found[path.stem][0]:
                found[path.stem] = (mtime, path)
    return {stem: path for stem, (_, path) in found.items()}


def home_of(session_id: str, homes: Optional[list[Path]] = None) -> Optional[Path]:
    """The config folder whose ``projects/`` holds the session's transcript, newest
    first when more than one does; None when none does."""
    best: Optional[tuple[float, Path]] = None
    for home in default_homes() if homes is None else homes:
        for path in (Path(home) / "projects").glob(f"*/{glob.escape(session_id)}.jsonl"):
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if best is None or mtime > best[0]:
                best = (mtime, Path(home))
    return best[1] if best else None


def folders(path: Path) -> Iterator[str]:
    """The folder each record of the transcript names, in order. Read a line at
    a time, so a caller that finds its folder reads no further."""
    with open(path, "rb") as fh:
        for line in fh:
            if b'"cwd"' not in line:
                continue
            try:
                record = _fast_json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            folder = record.get("cwd") if isinstance(record, dict) else None
            if isinstance(folder, str) and folder:
                yield folder


def cwd_after(record: dict[str, Any], cwd: Optional[str]) -> Optional[str]:
    """The session's folder once ``record`` is read, ``cwd`` the folder before it.

    The first record's ``cwd`` is the session's; ``/cd`` moves it, and Claude
    Code writes ``{"type":"relocated","relocatedCwd":…}``: the last move's
    folder is the session's (magpie ``sessions/claude.go`` ``ccRelocated``)."""
    if record.get("type") == "relocated":
        moved = record.get("relocatedCwd")
        return moved if isinstance(moved, str) and moved else cwd
    return cwd or record.get("cwd")


def _title_from(record: dict[str, Any], titles: dict[str, str]) -> None:
    kind = record.get("type")
    if kind == "custom-title" and str(record.get("customTitle") or "").strip():
        titles["custom"] = record["customTitle"].strip()
    elif kind == "ai-title" and str(record.get("aiTitle") or "").strip():
        titles["ai"] = record["aiTitle"].strip()
    elif kind == "summary" and str(record.get("summary") or "").strip():
        titles["summary"] = record["summary"].strip()


def _absorb(raw: bytes, scan: dict[str, Any]) -> None:
    """Take title, cwd and the first user message from one record line."""
    try:
        record = _fast_json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return
    if not isinstance(record, dict):
        return
    _title_from(record, scan["titles"])
    scan["cwd"] = cwd_after(record, scan["cwd"])
    if not scan["first_user"] and _is_user_turn_record(record):
        scan["first_user"] = _user_text(record.get("message", {}).get("content"))


def _pick_title(titles: dict[str, str], first_user: str) -> str:
    return (titles.get("custom") or titles.get("ai") or titles.get("summary")
            or fallback_title(first_user))


def summarize(path: Path, scan: Optional[dict[str, Any]] = None) -> Optional[Candidate]:
    """Title, cwd and recency without parsing every record.

    Only lines that can hold a title or a ``/cd`` move, plus the leading records up to the
    first real user message, are decoded; a long transcript is mostly
    tool output and does not need to be.

    ``scan`` carries what an earlier call found and where it stopped.
    Transcripts only grow, so a later call reads just the bytes appended
    since — listing gigabytes of history stays cheap. The dict is
    updated in place; a file that shrank or was replaced is rescanned.
    """
    if scan is None:
        scan = {}
    try:
        stat = path.stat()
        if (scan.get("inode") != stat.st_ino
                or int(scan.get("offset") or 0) > stat.st_size
                or scan.get("cleaner") != _CLEANER):
            scan.clear()
            scan.update(inode=stat.st_ino, offset=0, titles={}, cwd=None, first_user="",
                        cleaner=_CLEANER)
        offset = int(scan["offset"])
        with open(path, "rb", buffering=_CHUNK) as fh:
            fh.seek(offset)
            # Until the first user message and cwd are known, every record.
            while not scan["first_user"] or scan["cwd"] is None:
                head = fh.readline(_PEEK_BYTES)
                if not head:
                    break
                if head.endswith(b"\n"):
                    offset += len(head)
                    if _peek_record_type(head) not in _IGNORED_PARSE_TYPES:
                        _absorb(head, scan)
                    continue
                if len(head) < _PEEK_BYTES:
                    break  # end of file, or a record still being written
                if _peek_record_type(head) in _IGNORED_PARSE_TYPES:
                    tail_len, ended = _discard_line_tail(fh)
                    if not ended:
                        break
                    offset += len(head) + tail_len
                    continue
                rest = fh.readline()
                if not rest.endswith(b"\n"):
                    break
                raw = head + rest
                offset += len(raw)
                _absorb(raw, scan)
            else:
                # After that only title and relocation records matter: search bounded chunks
                # for their markers rather than splitting every line.
                pending = b""
                while chunk := fh.read(_CHUNK):
                    buf = pending + chunk if pending else chunk
                    end = buf.rfind(b"\n") + 1  # complete lines only
                    if end == 0:
                        if len(buf) >= _PEEK_BYTES:
                            kind = _peek_record_type(buf)
                            if kind is not None and kind not in _TITLE_TYPES:
                                tail_len, ended = _discard_line_tail(fh)
                                if not ended:
                                    break
                                offset += len(buf) + tail_len
                                pending = b""
                                continue
                        pending = buf
                        continue
                    done = 0
                    for hit in _TITLE_MARKER.finditer(buf, 0, end):
                        if hit.start() < done:
                            continue
                        start = buf.rfind(b"\n", 0, hit.start()) + 1
                        done = buf.index(b"\n", hit.end()) + 1
                        kind = _peek_record_type(buf, start=start, limit=min(done - start, _PEEK_BYTES))
                        if kind is not None and kind not in _TITLE_TYPES:
                            continue
                        _absorb(buf[start:done], scan)
                    offset += end
                    pending = buf[end:]
        scan["offset"] = offset
    except OSError:
        return None
    cwd, first_user = scan["cwd"], scan["first_user"]
    if not first_user:
        return None
    return Candidate(
        agent=CLAUDE_CODE, source_id=path.stem, path=path,
        cwd=cwd, title=_pick_title(scan["titles"], first_user),
        updated_at=last_message_time(path, ("user", "assistant")) or stat.st_mtime,
        size=stat.st_size,
    )


def _is_user_turn_record(record: dict[str, Any]) -> bool:
    return (record.get("type") == "user"
            and not record.get("isMeta")
            and not record.get("isSidechain")
            and not record.get("isCompactSummary"))


def _user_text(content: Any) -> str:
    """The typed text of a user record; tool results are not text."""
    return _user_message(content)[0]


def _user_message(content: Any, clean=clean_user_text) -> tuple[str, list[tuple[str, str, Optional[str]]]]:
    """(The typed text of a user record, with ``[image]`` where a picture sat;
    the pictures: base64 bytes, mime type and that placeholder). ``clean`` takes
    the host's additions out of each piece of text."""
    if isinstance(content, str):
        return clean(content), []
    if not isinstance(content, list):
        return "", []
    parts: list[str] = []
    images: list[tuple[str, str, Optional[str]]] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            cleaned = clean(block.get("text") or "")
            if cleaned:
                parts.append(cleaned)
        elif block.get("type") == "image":
            parts.append("[image]")
            source = block.get("source") if isinstance(block.get("source"), dict) else {}
            if source.get("type") == "base64" and isinstance(source.get("data"), str):
                images.append((source["data"], str(source.get("media_type") or "image/png"), "[image]"))
            else:
                images.append(("", "", "[image]"))  # a picture whose bytes the transcript does not hold
        elif block.get("type") == "document":
            parts.append(_document_label(block))
    # An image or document alone (with no text) is still something the user sent.
    return "\n\n".join(parts).strip(), images


def _document_label(block: dict[str, Any]) -> str:
    return _shared_document_label(block)


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                kind = block.get("type")
                if kind == "text":
                    parts.append(block.get("text") or "")
                elif kind == "image":
                    parts.append("[image]")
                elif kind == "document":
                    parts.append(_document_label(block))
                elif kind == "tool_reference":
                    name = str(block.get("tool_name") or "").strip()
                    if name:
                        parts.append(f"[tool: {name}]")
        return "\n".join(parts)
    return "" if content is None else json.dumps(content, ensure_ascii=False)


class Transcript:
    """Where each record of a transcript stands, and which follows which.

    Every line is parsed once, for the title, the folder and the chain that ends at the
    newest conversation record; then only the chain's records are read, one at a time
    (:meth:`records`). Kept parsed, a transcript's records take several times its size."""

    def __init__(self, *, skip_api_request: bool = False) -> None:
        self.titles: dict[str, str] = {}
        self.cwd: Optional[str] = None
        #: The record each one follows, by ``uuid``.
        self.parents: dict[str, Optional[str]] = {}
        #: The newest conversation record.
        self.leaf: Optional[str] = None
        self._places: dict[str, tuple[int, int]] = {}
        self._models: dict[str, str] = {}
        self._end = 0
        self._ignored = _IGNORED_PARSE_TYPES if skip_api_request else _IGNORED_TYPES

    def skip(self, length: int) -> None:
        """Advance the byte offset past an ignored line without reading it into memory."""
        self._end += length

    def feed(self, raw: bytes) -> Optional[dict[str, Any]]:
        """Take the file's next line; its record, None when it holds none."""
        at, self._end = self._end, self._end + len(raw)
        if _peek_record_type(raw) in self._ignored:
            return None
        try:
            record = _fast_json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            return None
        if not isinstance(record, dict):
            return None
        _title_from(record, self.titles)
        self.cwd = cwd_after(record, self.cwd)
        uuid = record.get("uuid")
        if isinstance(uuid, str):
            self.parents[uuid] = parent_of(record)
            self._places[uuid] = (at, len(raw))
            if is_conversation(record):
                self.leaf = uuid
                if model := _model_of(record):
                    self._models[uuid] = sys.intern(model)
        return record

    def chain(self) -> list[str]:
        """The records on the chain that ends at the newest conversation record."""
        chain: list[str] = []
        seen: set[str] = set()
        current = self.leaf
        while current is not None and current in self.parents and current not in seen:
            seen.add(current)
            chain.append(current)
            current = self.parents[current]
        chain.reverse()
        return chain

    def model(self, chain: list[str]) -> str:
        """The model of the chain's last answer."""
        return next((self._models[uuid] for uuid in reversed(chain) if uuid in self._models), "")

    def records(self, path: Path, chain: list[str]) -> Iterator[tuple[dict[str, Any], int]]:
        """The records of ``chain`` and the length of each. Raises ``OSError`` when the file was
        written over since it was fed."""
        with open(path, "rb") as fh:
            for count, uuid in enumerate(chain, 1):
                if (count & 255) == 0:
                    time.sleep(0)
                at, length = self._places[uuid]
                fh.seek(at)
                try:
                    record = _fast_json.loads(fh.read(length))
                except (ValueError, UnicodeDecodeError):
                    record = None
                if not isinstance(record, dict) or record.get("uuid") != uuid:
                    raise OSError(f"{path} was written over while it was read")
                yield record, length


def parent_of(record: dict[str, Any]) -> Optional[str]:
    parent = record.get("parentUuid") or record.get("logicalParentUuid")
    return parent if isinstance(parent, str) else None


def is_conversation(record: dict[str, Any]) -> bool:
    return (record.get("type") in ("user", "assistant") and not record.get("isSidechain")
            and isinstance(record.get("uuid"), str) and bool(record["uuid"]))


def _model_of(record: dict[str, Any]) -> str:
    """The model an assistant record names; none for a note Claude Code wrote itself."""
    if record.get("type") != "assistant" or record.get("isApiErrorMessage"):
        return ""
    model = (record.get("message") or {}).get("model") or ""
    return "" if model.startswith("<") else model


#: What Claude Code writes as a user record when a Stop interrupts it.
#: Claude Code's tools by the names OpenProgram's own take the same arguments under,
#: so a card reads as OpenProgram's would (a command, an edit, a checklist).
TOOL_NAMES = {
    "Bash": "bash", "Read": "read", "Write": "write", "Edit": "edit", "MultiEdit": "edit",
    "NotebookEdit": "edit", "Grep": "grep", "Glob": "glob", "LS": "list", "TodoWrite": "todo_write",
    "Task": "task", "Agent": "agent", "WebFetch": "web_fetch", "WebSearch": "web_search",
    "AskUserQuestion": "ask_user_question", "ExitPlanMode": "exit_plan_mode",
    "EnterPlanMode": "enter_plan_mode", "Skill": "skill",
}


def tool_name(name: str) -> str:
    """A Claude Code tool by OpenProgram's name for it, else its own."""
    return TOOL_NAMES.get(name, name)


INTERRUPTED = "[Request interrupted by user"


class _Fold:
    """The parse of one transcript as a fold over its active chain, a record at a time.

    ``parse`` feeds it the whole chain; ``LiveTranscripts`` feeds it the
    records appended since, so a session being written is never read again
    whole."""

    def __init__(self, path: Path) -> None:
        self.session = ExternalSession(agent=CLAUDE_CODE, source_id=path.stem, path=path)
        self.turn: Optional[Turn] = None
        #: The calls whose result has not come, each with its turn.
        self.pending: dict[str, tuple[Turn, ToolBlock]] = {}
        #: The text of the first message, which names a conversation that has no other title.
        self.opening = ""

    def feed(self, record: dict[str, Any]) -> None:
        session, turn = self.session, self.turn
        ts = parse_timestamp(record.get("timestamp"))
        message = record.get("message") or {}
        content = message.get("content")
        if record.get("type") == "user":
            if not _is_user_turn_record(record):
                return
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        found = self.pending.pop(str(block.get("tool_use_id") or ""), None)
                        if found is not None:
                            answered, tool = found
                            tool.result = _result_text(block.get("content"))
                            tool.is_error = bool(block.get("is_error"))
                            if answered is not turn:
                                changed(session, answered)
            # Whether the record is a turn, and which, goes by the text the first cleaner
            # left (``identity_text``): a turn synced before is found again by it, however
            # much more of the host's additions is taken out of what the message shows.
            known, images = _user_message(content, identity_text)
            if known.startswith(INTERRUPTED):
                # Claude Code's note that a Stop ended the turn: not a message of the person's.
                if turn is not None and ts:
                    turn.ended_at = ts
                return
            if known:
                raw = content if isinstance(content, str) else ""
                # A message that was the host's alone began the reply after it: it keeps
                # its place, shown as a short note of what it was.
                text = _user_message(content)[0] or shown_user_text(known) or known
                turn = Turn(user_text=text, timestamp=ts, ended_at=ts,
                            command=is_command(raw), images=images,
                            source_fingerprint=None if text == known else text_fingerprint(ts, known))
                # Known by its message until an answer comes (an engine sends that uuid itself).
                turn.message_id = turn.turn_id = str(record.get("uuid") or "") or None
                if session.turns and is_control(session.turns[-1]):
                    session.turns.pop()
                session.turns.append(turn)
                self.turn = turn
            elif turn is not None and ts:
                turn.ended_at = ts
            return
        if record.get("type") != "assistant" or turn is None:
            return
        if record.get("isApiErrorMessage") or record.get("isSidechain"):
            return
        if record.get("uuid"):
            turn.turn_id = str(record["uuid"])  # the turn's last assistant record: the engine knows it
        if model := _model_of(record):
            turn.model = session.model = model
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "text" and (block.get("text") or "").strip():
                turn.blocks.append({"type": "text", "text": block["text"]})
            elif kind == "image":
                turn.blocks.append({"type": "text", "text": "[image]"})
            elif kind == "document":
                turn.blocks.append({"type": "text", "text": _document_label(block)})
            elif kind == "thinking" and (block.get("thinking") or "").strip():
                turn.blocks.append({"type": "thinking", "text": block["thinking"]})
            elif kind == "tool_use":
                tool = ToolBlock(
                    call_id=str(block.get("id") or f"tool{len(turn.blocks)}"),
                    name=tool_name(str(block.get("name") or "tool")),
                    arguments=block.get("input") if block.get("input") is not None else {},
                    timestamp=ts,
                )
                self.pending[tool.call_id] = turn, tool
                turn.blocks.append(tool)
        if ts:
            turn.ended_at = ts

    def view(self, titles: dict[str, str], cwd: Optional[str]) -> ExternalSession:
        """The session as read so far."""
        session = self.session
        session.cwd = cwd
        if not session.first:
            first = next((turn for turn in session.turns if not is_control(turn)), None)
            self.opening = first.user_text if first is not None else ""
        explicit = titles.get("custom") or titles.get("ai") or titles.get("summary") or ""
        session.title = _pick_title(titles, self.opening)
        session.title_is_fallback = not explicit
        if session.turns and is_control(session.turns[-1]):
            return replace(session, turns=session.turns[:-1])
        return session


def parse(path: Path) -> ExternalSession:
    """The whole transcript, read from the start."""
    [session] = parse_parts(path, None)
    return session


def parse_parts(path: Path, characters: Optional[int]) -> Iterator[ExternalSession]:
    """The transcript as :func:`parse` reads it, after each ``characters`` or so of it: the
    session with the turns that are complete by then (``more``), at last with all of them.

    It is the same session each time. The caller lets go of the turns it no longer needs
    (``shown.let_go``), so a long transcript is never held whole."""
    transcript = Transcript(skip_api_request=True)
    with open(path, "rb", buffering=_CHUNK) as fh:
        count = 0
        while True:
            head = fh.readline(_PEEK_BYTES)
            if not head:
                break
            count += 1
            if (count & 255) == 0:
                time.sleep(0)
            if _peek_record_type(head) in transcript._ignored:
                if head.endswith(b"\n"):
                    transcript.skip(len(head))
                else:
                    tail_len, ended = _discard_line_tail(fh)
                    transcript.skip(len(head) + tail_len)
                    if not ended:
                        break
                continue
            raw = head if head.endswith(b"\n") else head + fh.readline()
            transcript.feed(raw)
    fold = _Fold(path)
    chain = transcript.chain()
    model, read = transcript.model(chain), 0
    session = fold.session
    for record, length in transcript.records(path, chain):
        last = fold.turn
        fold.feed(record)
        if characters is not None and read >= characters and fold.turn is not last and len(session.turns) > 1:
            begun, read = session.turns.pop(), 0
            fold.view(transcript.titles, transcript.cwd)
            session.model, session.more = model, True
            yield session
            session.turns.append(begun)
        read += length
    session.more = False
    yield fold.view(transcript.titles, transcript.cwd)
