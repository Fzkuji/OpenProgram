"""Window placement for Live Control cues. Positions use global screen points."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import logging
from typing import Any, Callable

from . import host

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Placement:
    window_id: int
    app: str
    frame: list[int] | None
    occluders: list[list[int]]


def locate(point: tuple[float, float], window_id: int | None = None,
           rows: list[dict] | None = None) -> Placement | None:
    """Use the actual input target. Hit-test only real pointer input, never a covered window."""
    if window_id == 0 or host.system() != "darwin":
        return None
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import screen, window_watch

    try:
        if rows is None:
            rows = window_watch.screen_rows()
        if window_id is None:
            row = screen.hit_row(rows, point)
            if not row or not 0 <= int(row.get("kCGWindowLayer", 0)) < screen._DOCK_LAYER:
                return None
            window_id = int(row.get("kCGWindowNumber", 0))
        if not window_id:
            return None
        place = window_watch.window_place(window_id, rows)
        if place:
            app = next((r.get("kCGWindowOwnerName") for r in rows if r.get("kCGWindowNumber") == window_id), "")
            return Placement(window_id, str(app or ""), place["frame"], place["occluders"])
    except Exception:
        _log.debug("window placement unavailable", exc_info=True)
    # Retain the binding on another Space. No display fallback for this window.
    return Placement(window_id, "", None, []) if window_id else None


def translated(ann: dict, origin: tuple[int, float, float], frame: Sequence[float]) -> dict:
    """Move both ends of an annotation by the window displacement."""
    result = dict(ann)
    for key in ("x", "y", "x2", "y2"):
        if key in result:
            result[key] += frame[0] - origin[1] if key[0] == "x" else frame[1] - origin[2]
    return result


class WindowOverlay:
    """One current target per live session. The session lock serializes cues and position updates."""

    def __init__(self, session_id: str, changed: Callable[[dict, dict], None]) -> None:
        self.session_id = session_id
        self._changed = changed
        self._watch: Any = None
        self._generation = 0
        self.place: Placement | None = None

    def follow(self, place: Placement | None) -> None:
        old, self.place = self.place, place
        if old and place and old.window_id == place.window_id:
            return
        self._generation += 1
        if not place:
            if self._watch:
                self._watch.release(self.session_id)
            return
        if self._watch is None:
            from openprogram.programs.tools.computer_use.computer_use.desktop.macos.window_watch import WindowWatch

            self._watch = WindowWatch(report=self._changed, geometry_only=True)
        self._watch.touch(self.session_id, place.window_id, {"generation": self._generation})

    def update(self, info: dict, data: dict) -> bool:
        old = self.place
        if (not old or not data["active"] or data["window_id"] != old.window_id
                or info["generation"] != self._generation):
            return False
        self.place = Placement(old.window_id, old.app, data["frame"], data["occluders"])
        return self.place != old
