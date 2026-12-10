"""What each Codex thread is doing now, from the end of its rollout.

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
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from openprogram.state.store.appended_lines import FileMark, read_new

from . import _fast_json
from .model import Activity
from .codex import _tool_block
from .timeparse import parse_timestamp

#: How many rollouts are followed at once; the one read longest ago is let go first.
FOLLOWED = 12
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

    def feed(self, record: dict[str, Any]) -> None:
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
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
        self._followed: OrderedDict[str, _Rollout] = OrderedDict()
        self._lock = threading.Lock()

    def activity(self, path: Path) -> Optional[Activity]:
        """What the thread at ``path`` is doing now, None when no turn is open."""
        if path.suffix == ".zst":
            return None  # an archived rollout is never written again
        key = str(path)
        with self._lock:
            rollout = self._followed.pop(key, None) or _Rollout()
            read = read_new(key, rollout.mark)
            if read is not None:
                if read.restarted:
                    rollout = _Rollout()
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
            self._followed[key] = rollout
            while len(self._followed) > FOLLOWED:
                self._followed.popitem(last=False)
        if not rollout.open or time.time() - rollout.written > QUIET_SECONDS:
            return None
        if rollout.tools:
            return Activity("tool", next(reversed(rollout.tools.values())), rollout.since)
        return Activity("thinking", None, rollout.since)


#: The rollouts followed by this Worker.
rollouts = LiveRollouts()
