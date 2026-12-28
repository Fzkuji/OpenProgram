"""Codex threads as they are written: what was appended, and what each is doing now.

Codex marks a turn in its rollout: ``task_started`` opens it, and
``task_complete`` or ``turn_aborted`` closes it; a ``function_call`` or
``custom_tool_call`` with no ``*_output`` yet is a tool running. Each
rollout is read only as it grows (``state.store.appended_lines``). Codex
keeps the rollout open while the thread is loaded, and macOS reports a
write to a file held open only once it is closed, so the live loop also
looks at the size of the rollouts written lately (``live``).
"""
from __future__ import annotations

import hashlib
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Optional

from openprogram.state.store.appended_lines import (
    GUARD_BYTES,
    FileMark,
    Read,
    changed,
    read_new as _base_read_new,
)

from . import _fast_json
from .codex import (
    Fold,
    _DISCARD_CHUNK,
    _FOLD_EVENT_TYPES,
    _FOLD_TOP_TYPES,
    _LIVE_CALL_TYPES,
    _LIVE_OUTPUT_TYPES,
    _ends_with_brace,
    _peek_record_kind,
    _peek_tool_activity,
)
from .followed_files import FollowedFiles
from .model import Activity
from .shown import News, grown
from .timeparse import parse_timestamp

#: An open turn counts as running this long after the rollout's last write: a Codex that
#: exited mid-turn never closes it.
QUIET_SECONDS = 600.0

_CALLS = {"function_call": "function_call_output", "custom_tool_call": "custom_tool_call_output",
          "local_shell_call": None}
_LIVE_EVENT_TYPES = frozenset({"task_started", "task_complete", "turn_aborted"})
_FOLD_LIVE_EVENT_TYPES = _FOLD_EVENT_TYPES | _LIVE_EVENT_TYPES
_LIVE_PEEK_BYTES = 8192


def _guard(fh, offset: int) -> str:
    start = max(0, offset - GUARD_BYTES)
    fh.seek(start)
    return hashlib.blake2b(fh.read(offset - start), digest_size=8).hexdigest()


def _discard_line_tail(fh, *, track_end: bool = False) -> tuple[int, bool, int]:
    """Skip the rest of a line in bounded chunks; returns ``(bytes_read, saw_newline, last_non_ws)``."""
    total = 0
    last_non_ws = 0
    while True:
        chunk = fh.readline(_DISCARD_CHUNK)
        if not chunk:
            return total, False, last_non_ws
        total += len(chunk)
        ended = chunk.endswith(b"\n")
        if track_end:
            idx = len(chunk) - 1
            while idx >= 0 and chunk[idx] in (0x20, 0x09, 0x0A, 0x0D):
                idx -= 1
            if idx >= 0:
                last_non_ws = chunk[idx]
        if ended:
            return total, True, last_non_ws


def _apply_tool_activity(rollout: _Rollout, activity: tuple[str, str, str]) -> None:
    kind, call_id, name = activity
    if kind == "call":
        if call_id:
            rollout.tools[call_id] = name
    else:
        rollout.tools.pop(call_id, None)


@dataclass
class _Rollout:
    mark: Optional[FileMark] = None
    open: bool = False
    since: Optional[float] = None
    tools: dict[str, str] = field(default_factory=dict)
    written: float = 0.0
    #: What was said, once somebody asked for it (``LiveRollouts.read``).
    fold: Optional[Fold] = None

    def feed(self, record: dict[str, Any]) -> None:
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        if self.fold is not None:
            self.fold.feed(record)
        kind = payload.get("type")
        if record.get("type") == "event_msg":
            if kind == "task_started":
                self.open, self.tools = True, {}
                started = payload.get("started_at")
                self.since = (float(started) if isinstance(started, (int, float))
                              else parse_timestamp(record.get("timestamp")))
            elif kind in ("task_complete", "turn_aborted"):
                self.open, self.tools = False, {}
        elif record.get("type") == "response_item":
            if kind in _CALLS:
                call_id = str(payload.get("call_id") or payload.get("id") or "")
                if call_id:
                    name = "shell" if kind == "local_shell_call" else str(payload.get("name") or "tool")
                    self.tools[call_id] = name
            elif kind in ("function_call_output", "custom_tool_call_output"):
                self.tools.pop(str(payload.get("call_id") or ""), None)


def _feed_raw(rollout: _Rollout, raw: bytes) -> None:
    peeked = _peek_record_kind(raw)
    if peeked is not None:
        top_type, payload_type, payload_pos = peeked
        if rollout.fold is None:
            if top_type == "event_msg":
                if payload_type is not None and payload_type not in _LIVE_EVENT_TYPES:
                    return
            elif top_type == "response_item":
                if payload_type in _LIVE_CALL_TYPES or payload_type in _LIVE_OUTPUT_TYPES:
                    activity = _peek_tool_activity(raw, payload_type, payload_pos)
                    if activity is not None:
                        _apply_tool_activity(rollout, activity)
                        return
                elif payload_type is not None:
                    return
            else:
                return
        else:
            if top_type not in _FOLD_TOP_TYPES:
                return
            if top_type == "event_msg" and payload_type is not None and payload_type not in _FOLD_LIVE_EVENT_TYPES:
                return
    try:
        record = _fast_json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return
    if isinstance(record, dict):
        rollout.feed(record)


class _RolloutRead(Read):
    """Appended rollout lines read in bounded prefix chunks so multi-MB skipped lines are never buffered."""

    def __init__(self, path: str, start: int, restarted: bool, mark: FileMark) -> None:
        super().__init__(lines=self._iter_lines(), restarted=restarted, mark=mark)
        self._path = path
        self._start = start

    def _iter_lines(self) -> Iterator[bytes]:
        offset = self._start
        try:
            with open(self._path, "rb", buffering=_DISCARD_CHUNK) as fh:
                fh.seek(self._start)
                for line in fh:
                    if not line.endswith(b"\n"):
                        break
                    offset += len(line)
                    yield line
                self.mark.offset = offset
                self.mark.guard = _guard(fh, offset) if offset else ""
        except OSError:
            self.mark.size = -1
            self.mark.offset = offset
            self.mark.guard = ""

    def consume(self, rollout: _Rollout) -> None:
        offset = self._start
        seen = 0
        try:
            with open(self._path, "rb", buffering=_DISCARD_CHUNK) as fh:
                fh.seek(self._start)
                while True:
                    head = fh.readline(_LIVE_PEEK_BYTES)
                    if not head:
                        break
                    seen += 1
                    if (seen & 255) == 0:
                        time.sleep(0)
                    if head.endswith(b"\n"):
                        offset += len(head)
                        _feed_raw(rollout, head)
                        continue
                    if len(head) < _LIVE_PEEK_BYTES:
                        break  # incomplete last line: wait for the trailing newline
                    peeked = _peek_record_kind(head, limit=_LIVE_PEEK_BYTES)
                    if peeked is not None:
                        top_type, payload_type, payload_pos = peeked
                        if rollout.fold is None:
                            if top_type == "event_msg":
                                if payload_type is not None and payload_type not in _LIVE_EVENT_TYPES:
                                    tail_len, ended, _ = _discard_line_tail(fh)
                                    if not ended:
                                        break
                                    offset += len(head) + tail_len
                                    continue
                            elif top_type == "response_item":
                                if payload_type in _LIVE_CALL_TYPES or payload_type in _LIVE_OUTPUT_TYPES:
                                    activity = _peek_tool_activity(head, payload_type, payload_pos, complete=False)
                                    if activity is not None:
                                        tail_len, ended, last_non_ws = _discard_line_tail(fh, track_end=True)
                                        if not ended:
                                            break
                                        offset += len(head) + tail_len
                                        if last_non_ws == 0x7D or (last_non_ws == 0 and _ends_with_brace(head)):
                                            _apply_tool_activity(rollout, activity)
                                        continue
                                elif payload_type is not None:
                                    tail_len, ended, _ = _discard_line_tail(fh)
                                    if not ended:
                                        break
                                    offset += len(head) + tail_len
                                    continue
                            else:
                                tail_len, ended, _ = _discard_line_tail(fh)
                                if not ended:
                                    break
                                offset += len(head) + tail_len
                                continue
                        elif (top_type not in _FOLD_TOP_TYPES
                              or (top_type == "event_msg"
                                  and payload_type is not None
                                  and payload_type not in _FOLD_LIVE_EVENT_TYPES)):
                            tail_len, ended, _ = _discard_line_tail(fh)
                            if not ended:
                                break
                            offset += len(head) + tail_len
                            continue
                    rest = fh.readline()
                    if not rest.endswith(b"\n"):
                        break
                    raw = head + rest
                    offset += len(raw)
                    _feed_raw(rollout, raw)
                self.mark.offset = offset
                self.mark.guard = _guard(fh, offset) if offset else ""
        except OSError:
            self.mark.size = -1
            self.mark.offset = offset
            self.mark.guard = ""


def read_new(path: str, prev: Optional[FileMark]) -> Optional[Read]:
    """Read appended lines from a rollout without buffering multi-MB skipped lines."""
    if path.endswith(".zst"):
        return _base_read_new(path, prev)
    try:
        st = os.stat(path)
    except OSError:
        return None
    if prev is not None and not changed(st, prev):
        return None
    mark = FileMark(size=st.st_size, mtime_ns=st.st_mtime_ns, offset=0, guard="")
    start = 0
    try:
        with open(path, "rb") as fh:
            if prev is not None and 0 < prev.offset <= st.st_size:
                if _guard(fh, prev.offset) == prev.guard:
                    start = prev.offset
    except OSError:
        return None
    restarted = prev is not None and start == 0
    return _RolloutRead(path, start, restarted, mark)


class LiveRollouts:
    def __init__(self) -> None:
        self._followed: FollowedFiles[_Rollout] = FollowedFiles()
        self._lock = threading.Lock()

    def _follow(self, path: Path, *, said: bool) -> _Rollout:
        """What the rollout says by now; ``said``: with its turns."""
        key = str(path)
        rollout = self._followed.take(key) or _Rollout()
        if said and rollout.fold is None:
            rollout = _Rollout(fold=Fold(path))
        read = read_new(key, rollout.mark)
        if read is not None:
            if read.restarted:
                rollout = _Rollout(fold=Fold(path) if rollout.fold is not None else None)
            if isinstance(read, _RolloutRead):
                read.consume(rollout)
            else:
                for i, raw in enumerate(read.lines, 1):
                    if (i & 255) == 0:
                        time.sleep(0)
                    _feed_raw(rollout, raw)
            rollout.mark = read.mark
            try:
                rollout.written = path.stat().st_mtime
            except OSError:
                pass
        self._followed.keep(key, rollout)
        return rollout

    def read(self, path: Path, position: dict[str, Any], *, title: str = "", cwd: Optional[str] = None) -> Optional[News]:
        """What the thread has beside ``position`` (``shown.since``); None when it has to be read whole."""
        if path.suffix == ".zst":
            return None
        with self._lock:
            fold = self._follow(path, said=True).fold
            assert fold is not None
            session = fold.view({fold.session.source_id: title} if title else None)
            session.cwd = session.cwd or cwd
            news = grown(session, fold.session, position)
            if news is None:
                self._followed.take(str(path))
            return news

    def activity(self, path: Path) -> Optional[Activity]:
        """What the thread at ``path`` is doing now, None when no turn is open."""
        if path.suffix == ".zst":
            return None  # an archived rollout is never written again
        with self._lock:
            rollout = self._follow(path, said=False)
        if not rollout.open or time.time() - rollout.written > QUIET_SECONDS:
            return None
        if rollout.tools:
            return Activity("tool", next(reversed(rollout.tools.values())), rollout.since)
        return Activity("thinking", None, rollout.since)


#: The rollouts this process follows.
rollouts = LiveRollouts()
