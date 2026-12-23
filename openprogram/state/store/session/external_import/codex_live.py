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

import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from openprogram.state.store.appended_lines import FileMark, read_new

from . import _fast_json
from .followed_files import FollowedFiles
from .model import Activity
from .codex import Fold, _tool_block
from .shown import News, grown
from .timeparse import parse_timestamp

#: An open turn counts as running this long after the rollout's last write: a Codex that
#: exited mid-turn never closes it.
QUIET_SECONDS = 600.0

_CALLS = {"function_call": "function_call_output", "custom_tool_call": "custom_tool_call_output",
          "local_shell_call": None}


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
                tool = _tool_block(payload, None, "")
                if tool.call_id:
                    self.tools[tool.call_id] = tool.name
            elif kind in ("function_call_output", "custom_tool_call_output"):
                self.tools.pop(str(payload.get("call_id") or ""), None)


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
            for i, raw in enumerate(read.lines, 1):
                if (i & 255) == 0:
                    time.sleep(0)
                try:
                    record = _fast_json.loads(raw)
                except (ValueError, UnicodeDecodeError):
                    continue
                if isinstance(record, dict):
                    rollout.feed(record)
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
