"""Steps that changed nothing: what their result says, and when the same step is no longer sent.

A window or a display is compared whole, since a click on one spot often
changes another. The last picture of each is kept per agent, so a step is
judged against what the agent saw before it.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import threading

from openprogram.runtime.agent.tool_execution import ToolReturn

from ..actions import vocabulary
from ..contract import Steps
from ..desktop.cross_platform.pictures import Picture

TEXT = ("Nothing visible changed. Do not repeat this step or assume that it worked: try another control, a menu or a "
        "shortcut. (Only a step such as a copy shows nothing when it works.)")
JUDGED = frozenset({"click", "press_key", "type_text", "scroll"})
# The same step goes out this often without any change; the next one is not sent.
_TRIES = 2
_KEPT = 16

Key = tuple[str, str]


@dataclass(frozen=True)
class _Seen:
    """What an agent last saw of a window or a display, and the step it repeats there without effect."""
    picture: Picture | None
    window: int
    step: str = ""
    times: int = 0


_lock = threading.Lock()
# (agent, application or display) -> what was seen there, oldest first
_seen: dict[Key, _Seen] = {}


def _written(steps: Steps) -> str:
    return json.dumps(steps, sort_keys=True, default=str)


def picture(key: Key) -> Picture | None:
    """The last picture this agent has of the window or display."""
    with _lock:
        seen = _seen.get(key)
    return seen.picture if seen is not None else None


def refusal(key: Key, steps: Steps) -> ToolReturn | None:
    """The answer to a step that went out twice in a row without any change; None when it may go out."""
    with _lock:
        seen = _seen.get(key)
    if seen is None or seen.times < _TRIES or seen.step != _written(steps):
        return None
    return ToolReturn(text=f"Not sent: the same step changed nothing {_TRIES} times in a row. {TEXT}",
                      json_data={"action_dispatched": False})


def look(key: Key, steps: Steps, now: Picture | None, *, window: int = 0, tree_same: bool | None = None) -> str:
    """Keep what a state shows after ``steps`` (none for a read); what the result says of it, "" for nothing.

    ``tree_same`` is whether the element tree is as it was, None when that is
    not known. Reads and waits are not judged and do not interrupt a row of
    the same step, unless they show a change.
    """
    with _lock:
        before = _seen.get(key)
    judged = any(action in JUDGED for action, _ in steps)
    step, times, said = "", 0, ""
    if before is not None and (judged or before.times):
        changed = (tree_same is False or before.window != window
                   or (now is not None and before.picture is not None and before.picture.differs(now)))
        if judged:
            # Without two pictures nobody can tell.
            if not changed and now is not None and before.picture is not None:
                step, said = _written(steps), TEXT
                times = before.times + 1 if before.step == step else 1
        elif not changed and all(action in vocabulary.READS for action, _ in steps):
            step, times = before.step, before.times
    if now is None and before is not None and before.window == window:
        now = before.picture
    with _lock:
        _seen.pop(key, None)
        _seen[key] = _Seen(now, window, step, times)
        while len(_seen) > _KEPT:
            _seen.pop(next(iter(_seen)))
    return said


def forget(agent: str) -> None:
    """Drop what ``agent`` has seen, when it ends."""
    with _lock:
        for key in [key for key in _seen if key[0] == agent]:
            _seen.pop(key)


__all__ = ["JUDGED", "TEXT", "forget", "look", "picture", "refusal"]
