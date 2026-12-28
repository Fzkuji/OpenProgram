"""Claude Code transcripts that are copies of another conversation.

After yetone/magpie ``internal/sessions/cc_copies.go`` ``ccFamily`` (MIT
License, Copyright (c) yetone). Claude Code copies a conversation into a
new session file when it forks one (``--resume --fork-session``,
``/branch``) or moves it to a background session: every message again,
under the same uuids, with the new session's id. A file whose last message
(its leaf) and first message (its root) another file holds is such a copy:
all it says is in that file too, so it is not a conversation of its own.
A copy made after a compaction holds only the compaction's summary and
what follows it, so files are judged together when they start with the
same message or one holds the other's compaction summary.

A fork that went on with a turn of its own has a leaf no other file holds:
it is a branch, and stays a conversation of its own here.

Only uuids as Claude Code makes them (version 4, random) are compared: a
writer that numbers its messages shares them with every other file.
Transcripts only grow, so each file is read on from where the last read
stopped (by path, inode and size); only a file judged beside another has
its message uuids read and kept.
"""
from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

from . import claude_code

_CHUNK = 256 << 10
_CONVERSATION = re.compile(rb'"type":\s*"(?:user|assistant)"')
_COMPACT = re.compile(rb'"isCompactSummary":\s*true')
_V4 = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-4[0-9a-fA-F]{3}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_CONVERSATION_TYPES = frozenset({"user", "assistant"})


def random_uuid(value: object) -> bool:
    """``value`` is a version 4 uuid, as Claude Code's message uuids are (magpie ``ccRandomUUID``)."""
    return isinstance(value, str) and _V4.fullmatch(value) is not None


@dataclass
class _Uuids:
    inode: int
    offset: int
    held: set[str] = field(default_factory=set)


@dataclass
class _Thread:
    """What one transcript's own conversation is, as far as it was read."""
    inode: int
    offset: int = 0
    size: int = -1
    mtime: float = 0.0
    root: Optional[str] = None
    leaf: Optional[str] = None
    compacts: list[str] = field(default_factory=list)


_threads: dict[str, _Thread] = {}
_uuids: dict[str, _Uuids] = {}
_lock = threading.Lock()


def _record(line: bytes) -> Optional[dict]:
    try:
        record = json.loads(line)
    except (ValueError, UnicodeDecodeError):
        return None
    return record if isinstance(record, dict) else None


def _conversation(record: Optional[dict]) -> Optional[str]:
    """The uuid of a message of the file's own conversation, None for any other line."""
    if (record is None or record.get("type") not in ("user", "assistant")
            or record.get("isSidechain") or not random_uuid(record.get("uuid"))):
        return None
    return record["uuid"]


def _line_at(buf: bytes, at: int, end: int) -> tuple[int, int]:
    start = buf.rfind(b"\n", 0, at) + 1
    stop = buf.find(b"\n", at, end)
    return start, (end if stop < 0 else stop)


def _chunks(path: Path, offset: int) -> Iterable[tuple[bytes, int]]:
    """The file's complete lines from ``offset`` on, a chunk at a time, each with the
    offset after it."""
    with open(path, "rb", buffering=_CHUNK) as fh:
        fh.seek(offset)
        pending = b""
        while chunk := fh.read(_CHUNK):
            buf = pending + chunk if pending else chunk
            end = buf.rfind(b"\n") + 1
            if end == 0:
                if len(buf) >= claude_code._PEEK_BYTES:
                    kind = claude_code._peek_record_type(buf)
                    if kind is not None and kind not in _CONVERSATION_TYPES:
                        tail_len, ended = claude_code._discard_line_tail(fh)
                        if not ended:
                            return
                        offset += len(buf) + tail_len
                        pending = b""
                        yield b"", offset
                        continue
                pending = buf
                continue
            offset += end
            yield buf[:end], offset
            pending = buf[end:]


def _is_candidate_line(buf: bytes, start: int, stop: int, wanted: frozenset[str]) -> bool:
    kind = claude_code._peek_record_type(buf, start=start, limit=min(stop - start, claude_code._PEEK_BYTES))
    return kind is None or kind in wanted


def _read(path: Path) -> Optional[_Thread]:
    """The transcript's root, leaf and compactions, read on from the last read."""
    try:
        st = path.stat()
    except OSError:
        return None
    key = str(path)
    thread = _threads.get(key)
    if thread is None or thread.inode != st.st_ino or thread.offset > st.st_size:
        thread = _threads[key] = _Thread(inode=st.st_ino)
    if thread.size == st.st_size and thread.mtime == st.st_mtime:
        return thread
    try:
        for buf, offset in _chunks(path, thread.offset):
            end = len(buf)
            if thread.root is None:
                for hit in _CONVERSATION.finditer(buf):
                    start, stop = _line_at(buf, hit.start(), end)
                    if not _is_candidate_line(buf, start, stop, _CONVERSATION_TYPES):
                        continue
                    uuid = _conversation(_record(buf[start:stop]))
                    if uuid:
                        thread.root = uuid
                        break
            for hit in _COMPACT.finditer(buf):
                start, stop = _line_at(buf, hit.start(), end)
                if not _is_candidate_line(buf, start, stop, frozenset({"user"})):
                    continue
                record = _record(buf[start:stop])
                uuid = _conversation(record)
                if uuid and record.get("type") == "user" and uuid not in thread.compacts:
                    thread.compacts.append(uuid)
            # The newest message of the chunk: from its end back, the first line that is one.
            starts = sorted({_line_at(buf, h.start(), end) for h in _CONVERSATION.finditer(buf)}, reverse=True)
            for start, stop in starts:
                if not _is_candidate_line(buf, start, stop, _CONVERSATION_TYPES):
                    continue
                uuid = _conversation(_record(buf[start:stop]))
                if uuid:
                    thread.leaf = uuid
                    break
            thread.offset = offset
    except OSError:
        return None
    thread.size, thread.mtime = st.st_size, st.st_mtime
    return thread


def _held(path: Path) -> set[str]:
    """The uuids of every message in the file (magpie ``ccUUIDsOf``), read on from the last read."""
    key = str(path)
    try:
        inode = path.stat().st_ino
    except OSError:
        return set()
    memo = _uuids.get(key)
    if memo is None or memo.inode != inode:
        memo = _uuids[key] = _Uuids(inode=inode, offset=0)
    try:
        for buf, offset in _chunks(path, memo.offset):
            end = len(buf)
            done = -1
            for hit in _CONVERSATION.finditer(buf):
                if hit.start() < done:
                    continue
                start, stop = _line_at(buf, hit.start(), end)
                done = stop
                if not _is_candidate_line(buf, start, stop, _CONVERSATION_TYPES):
                    continue
                record = _record(buf[start:stop])
                if (record is not None and record.get("type") in ("user", "assistant")
                        and isinstance(record.get("uuid"), str)):
                    memo.held.add(record["uuid"])
            memo.offset = offset
    except OSError:
        pass
    return memo.held


@dataclass
class _One:
    path: Path
    thread: _Thread
    listed: bool  # listed by another way (the Claude app): never a copy here


def copies(candidates: Iterable[Path], listed: Iterable[Path] = ()) -> set[Path]:
    """Of ``candidates``, the files that are a copy of another file's conversation.

    ``listed`` are files listed by another way (the Claude app's): judged with
    the candidates as the file a copy is kept in, never left out themselves.
    A copy is left out only when the file holding it is one of these or a
    candidate that is no copy."""
    candidates = list(candidates)
    if not candidates:
        return set()
    with _lock:
        files = [(Path(p), False) for p in candidates] + [(Path(p), True) for p in listed]
        everyone: list[_One] = []
        seen: set[str] = set()
        for path, is_listed in files:
            if str(path) in seen:
                continue
            seen.add(str(path))
            thread = _read(path)
            if thread is not None and thread.root and thread.leaf:
                everyone.append(_One(path, thread, is_listed))
        for key in [k for k in _threads if k not in seen]:
            _threads.pop(key, None)
        groups = _groups(everyone)
        found: set[Path] = set()
        judged: set[str] = set()
        for group in groups:
            if all(one.listed for one in group):
                continue
            judged.update(str(one.path) for one in group)
            found |= _judge(group)
        for key in [k for k in _uuids if k not in judged]:
            _uuids.pop(key, None)
        return found


def _groups(everyone: list[_One]) -> list[list[_One]]:
    """Files that start alike: the same first message, or a compaction's summary one holds."""
    up = list(range(len(everyone)))

    def find(i: int) -> int:
        while up[i] != i:
            up[i] = up[up[i]]
            i = up[i]
        return i

    at: dict[str, int] = {}
    for i, one in enumerate(everyone):
        for uuid in (one.thread.root, *one.thread.compacts):
            if uuid in at:
                up[find(i)] = find(at[uuid])
            else:
                at[uuid] = i
    grouped: dict[int, list[_One]] = {}
    for i, one in enumerate(everyone):
        grouped.setdefault(find(i), []).append(one)
    return [group for group in grouped.values() if len(group) > 1]


def _judge(group: list[_One]) -> set[Path]:
    def holds(b: _One, uuid: Optional[str]) -> bool:
        return uuid is not None and (b.thread.leaf == uuid or uuid in _held(b.path))

    def before(b: _One, a: _One) -> bool:
        """``b`` is kept over ``a``: the one that holds the other's first message too
        (a copy made after a compaction starts with its summary), then the newer
        file, then the later name, so of two files that hold each other one stays."""
        ab, ba = holds(a, b.thread.root), holds(b, a.thread.root)
        if ab != ba:
            return ba
        if b.thread.mtime != a.thread.mtime:
            return b.thread.mtime > a.thread.mtime
        return b.path.stem > a.path.stem

    hidden = [False] * len(group)
    for i, a in enumerate(group):
        for j, b in enumerate(group):
            # a file that holds what came before the other's start (a compaction
            # the fork started after) is not that one's copy
            if i == j or not holds(b, a.thread.leaf) or not holds(b, a.thread.root):
                continue
            if not holds(a, b.thread.leaf) or before(b, a):
                hidden[i] = True
                break
    found: set[Path] = set()
    for i, a in enumerate(group):
        if not hidden[i] or a.listed:
            continue
        # kept in a file that is listed and holds its last message
        if any(j != i and (not hidden[j] or b.listed) and holds(b, a.thread.leaf)
               for j, b in enumerate(group)):
            found.add(a.path)
    return found


def forget() -> None:
    """Let every file read go (tests)."""
    with _lock:
        _threads.clear()
        _uuids.clear()
