"""Claude Code sessions as they are written: what was appended, and what each is doing now.

A transcript is read whole once; after that only the lines appended since
are read (``state.store.appended_lines``: the offset after the last whole
line, checked by the bytes before it) and folded onto what was read
(``claude_code._Fold``). The chain is followed by each record's parent: new
records that hang off the last one read are fed on; a record that hangs off
an earlier one (a rewind, a fork) or a file rewritten or cut short reads the
file whole again. Of the turns read and given, all but the last two keep only
what tells them apart, so a long session stays small in memory.

What a session is doing comes first from Claude Code's own registry,
``<config folder>/sessions/<pid>.json`` (``status`` ``busy`` or ``idle``, its
process alive), then from the transcript's last records: a prompt, a tool
result or an ``api-request`` means the model is working, an assistant
record waiting on its ``tool_use`` means that tool runs, ``end_turn``, a
stop-hook summary or an interruption means the turn is over. Claude Code
writes a message's blocks when the model's response is complete, so text
arrives a block at a time, never as tokens.
"""
from __future__ import annotations

import copy
import json
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from openprogram.state.store.appended_lines import FileMark, read_new

from . import _fast_json
from . import claude_code
from .claude_code import (
    INTERRUPTED, Transcript, _Fold, _is_user_turn_record, _title_from, _user_message, is_conversation, parent_of, tool_name,
)
from .followed_files import FollowedFiles
from .model import Activity, ExternalSession, Turn
from .sanitize import identity_text

#: Turns kept whole at the end of a session, with those no reading gave yet; the earlier ones
#: are kept as stubs.
WHOLE_TURNS = 2
#: With no registry entry, a turn the transcript leaves open counts as running this long
#: after the file's last write (a ``claude`` that exited mid-turn leaves it open for good).
UNREGISTERED_RUNNING_SECONDS = 300.0

_STUB_BLOCK = {"type": "stub"}


@dataclass
class _Tail:
    """What the transcript's newest records say of its turn."""
    done: bool = True
    since: Optional[float] = None
    tools: dict[str, str] = field(default_factory=dict)  # tool_use id → name, still unanswered

    def feed(self, record: dict[str, Any]) -> None:
        kind = record.get("type")
        if record.get("isSidechain"):
            return
        ts = claude_code.parse_timestamp(record.get("timestamp"))
        if kind == "user":
            content = (record.get("message") or {}).get("content")
            answered = False
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        self.tools.pop(str(block.get("tool_use_id") or ""), None)
                        answered = True
            if not _is_user_turn_record(record):
                return
            # By the text a turn is known by, as the parser decides it (``_Fold``): a message
            # that was the host's alone still starts a turn.
            text = _user_message(content, identity_text)[0]
            if text.startswith(INTERRUPTED):
                self.done, self.tools = True, {}
            elif text and not answered:
                self.done, self.since, self.tools = False, ts, {}
            elif answered:
                self.done = False
        elif kind == "api-request":
            self.done = False
        elif kind == "assistant":
            message = record.get("message") or {}
            for block in message.get("content") if isinstance(message.get("content"), list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    self.tools[str(block.get("id") or "")] = tool_name(str(block.get("name") or "tool"))
            if message.get("stop_reason") in ("end_turn", "stop_sequence", "max_tokens") and not self.tools:
                self.done = True
            elif not record.get("isApiErrorMessage"):
                self.done = False
        elif kind == "system" and record.get("subtype") == "stop_hook_summary":
            self.done, self.tools = True, {}

    def activity(self) -> Activity:
        if self.tools:
            return Activity("tool", next(reversed(self.tools.values())), self.since)
        return Activity("thinking", None, self.since)


@dataclass
class _Followed:
    mark: Optional[FileMark]
    fold: _Fold
    parents: dict[str, Optional[str]]
    leaf: Optional[str]
    titles: dict[str, str]
    cwd: Optional[str]
    tail: _Tail
    mtime: float
    #: How many turns the last reading gave (``LiveTranscripts.read``).
    given: int = 0


def _lines(read) -> list[dict[str, Any]]:
    records = []
    for i, raw in enumerate(read.lines, 1):
        if (i & 255) == 0:
            time.sleep(0)
        try:
            record = _fast_json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _stub(turn: Turn) -> Turn:
    """``turn`` by what tells it apart; its reply and pictures let go."""
    if turn.stub or not turn.blocks:
        return turn
    fingerprint = turn.fingerprint()
    return Turn(user_text=turn.user_text, timestamp=turn.timestamp, blocks=[_STUB_BLOCK],
                model=turn.model, ended_at=turn.ended_at, command=turn.command,
                source_fingerprint=fingerprint, turn_id=turn.turn_id, stub=True)


class LiveTranscripts:
    """The Claude Code sessions being followed, each read only as it grows."""

    def __init__(self) -> None:
        self._followed: FollowedFiles[_Followed] = FollowedFiles()
        self._lock = threading.Lock()

    def _whole(self, path: Path) -> Optional[_Followed]:
        read = read_new(str(path), None)
        if read is None:
            return None
        transcript, tail = Transcript(), _Tail()
        for count, raw in enumerate(read.lines, 1):
            if (count & 255) == 0:
                time.sleep(0)
            record = transcript.feed(raw)
            if record is not None:
                tail.feed(record)
        fold = _Fold(path)
        turns = fold.session.turns
        try:
            for record, _length in transcript.records(path, transcript.chain()):
                fold.feed(record)
                if len(turns) > WHOLE_TURNS and not turns[-1 - WHOLE_TURNS].stub:
                    turns[-1 - WHOLE_TURNS] = _stub(turns[-1 - WHOLE_TURNS])
        except OSError:
            return None  # written over meanwhile: the next look reads it anew
        return _Followed(read.mark, fold, transcript.parents, transcript.leaf, transcript.titles,
                         transcript.cwd, tail, _mtime(path))

    def _grow(self, path: Path, followed: _Followed) -> Optional[_Followed]:
        """``followed`` with the records appended since; None when the file must be read whole."""
        read = read_new(str(path), followed.mark)
        if read is None:
            return followed
        if read.restarted:
            return None
        records = _lines(read)
        followed.mark = read.mark
        followed.mtime = _mtime(path)
        batch: dict[str, dict[str, Any]] = {}
        newest = None
        for record in records:
            _title_from(record, followed.titles)
            followed.cwd = claude_code.cwd_after(record, followed.cwd)
            followed.tail.feed(record)
            uuid = record.get("uuid")
            if isinstance(uuid, str):
                followed.parents[uuid] = parent_of(record)
                batch[uuid] = record
                if is_conversation(record):
                    newest = uuid
        if newest is None or newest == followed.leaf:
            return followed
        # From the newest record back to the last one fed: every conversation record on the
        # way must be one just read, else the chain moved somewhere earlier (a rewind).
        path_back: list[str] = []
        current: Optional[str] = newest
        seen: set[str] = set()
        while current is not None and current != followed.leaf:
            if current in seen:
                return None
            seen.add(current)
            path_back.append(current)
            current = followed.parents.get(current)
        if current != followed.leaf:
            return None
        for uuid in reversed(path_back):
            record = batch.get(uuid)
            if record is None:
                if uuid in followed.parents:
                    continue  # a record read earlier off the chain, not a conversation one
                return None
            followed.fold.feed(record)
        followed.leaf = newest
        return followed

    def _follow(self, path: Path) -> Optional[_Followed]:
        key = str(path)
        followed = self._followed.take(key)
        if followed is not None:
            followed = self._grow(path, followed)
        if followed is None:
            followed = self._whole(path)
            if followed is None:
                return None
        self._followed.keep(key, followed)
        return followed

    def read(self, path: Path) -> Optional[ExternalSession]:
        """The session as written so far; its earlier turns are stubs (``Turn.stub``): those
        the reading before gave, all but the last of them.

        The last turns are copies, so cleaning them of secrets leaves what is
        followed as read."""
        with self._lock:
            followed = self._follow(path)
            if followed is None:
                return None
            # Several turns may have come since the last reading: stubs of them would have the
            # whole transcript read for their text.
            turns = followed.fold.session.turns
            for index in range(max(0, min(len(turns) - WHOLE_TURNS, followed.given - 1))):
                turns[index] = _stub(turns[index])
            followed.given = len(turns)
            session = followed.fold.view(followed.titles, followed.cwd)
            session.turns = [t if t.stub else _copied(t) for t in session.turns]
            return session

    def activity(self, path: Path, registry: dict[str, dict]) -> Optional[Activity]:
        """What the session at ``path`` is doing now, None when it is not running."""
        with self._lock:
            followed = self._follow(path)
            if followed is None:
                return None
            entry = registry.get(path.stem)
            if entry is not None:
                if entry.get("status") != "busy":
                    return None
            elif followed.tail.done or time.time() - followed.mtime > UNREGISTERED_RUNNING_SECONDS:
                return None
            activity = followed.tail.activity()
            if activity.since is None and entry is not None:
                activity.since = float(entry.get("statusUpdatedAt") or 0) / 1000 or None
            return activity

    def forget(self, path: Path) -> None:
        with self._lock:
            self._followed.take(str(path))


def _copied(turn: Turn) -> Turn:
    """``turn`` with blocks of its own to set: what a block holds is replaced, never changed in place."""
    copied = copy.copy(turn)
    copied.blocks = [dict(block) if isinstance(block, dict) else copy.copy(block) for block in turn.blocks]
    return copied


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def registry_dir(claude_home: Optional[Path] = None) -> Path:
    return Path(claude_home or claude_code.default_home()) / "sessions"


def _alive(pid: Any) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    from openprogram.host._platform.processes import process_alive
    return process_alive(pid)


def registry(claude_homes: Optional[list[Path]] = None) -> dict[str, dict]:
    """Claude Code's running sessions by session id: ``status`` and its times, over every
    config folder (``claude_code.default_homes``).

    Each running ``claude`` writes ``<pid>.json`` in its folder's ``sessions/``; one whose
    process is gone is left out. Only the ``.json`` files are read, never the ``.key`` beside them."""
    found: dict[str, dict] = {}
    for home in claude_code.default_homes() if claude_homes is None else claude_homes:
        _registered(registry_dir(home), found)
    return found


def _registered(folder: Path, found: dict[str, dict]) -> None:
    try:
        names = os.listdir(folder)
    except OSError:
        return
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            entry = json.loads((folder / name).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            continue
        if not isinstance(entry, dict) or not isinstance(entry.get("sessionId"), str):
            continue
        if not _alive(entry.get("pid")):
            continue
        known = found.get(entry["sessionId"])
        # One session open in two processes: the busy one says what it does.
        if known is None or (entry.get("status") == "busy" and known.get("status") != "busy"):
            found[entry["sessionId"]] = {key: entry.get(key) for key in
                                         ("status", "statusUpdatedAt", "pid", "entrypoint")}


#: The sessions this process follows.
transcripts = LiveTranscripts()
