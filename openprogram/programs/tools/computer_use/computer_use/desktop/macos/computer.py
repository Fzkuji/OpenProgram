"""macOS backend for the ``computer_use`` tool.

It reads one application window as a screenshot plus an indexed
Accessibility tree, and acts on it in the background, the way Codex's
macOS computer use does: the user's frontmost app, key window and cursor
are left alone.

* Element actions (press, focus, set value, select text, secondary
  actions, page scrolling) go through the Accessibility API.
* Keyboard input is posted to the application's process.
* Pointer input at a coordinate (clicks, drags, wheel scrolling) is posted
  to the process through SkyLight with the stamps a real gesture carries,
  so the window takes it without being raised. See :mod:`.skylight`.

Coordinates the model gives are pixels of the last screenshot of that
window. They are kept relative to the window: a step converts them to
screen points against where the window is at that moment
(:func:`screen_point`), and each posted pointer event carries the point
both on screen and inside the window (:func:`window_location`), which is
where the receiving app hit-tests it.
"""
from __future__ import annotations

import threading
from typing import Any

from ..cross_platform import audio
from . import window_watch
from .frameworks import WindowState
from .accessibility import Accessibility
from .apps import Apps
from .app_windows import AppWindows
from .state import WindowReading, _report_control
from .pointer import Pointer
from .keyboard import Keyboard
from .clipboard import Clipboard
from .menus import Menus
from .actions import Actions


class MacComputer(Accessibility, Apps, AppWindows, WindowReading, Pointer, Keyboard, Clipboard, Menus, Actions):
    """One backend per worker; state is kept per (session, pid)."""

    def __init__(self) -> None:
        self._states: dict[tuple[str, int], WindowState] = {}
        self._lock = threading.RLock()
        self._icons: dict[str, str] = {}
        # The installed applications and the folder times they were read at: rebuilt only when a folder changes.
        self._installed_rows: tuple[tuple, list[dict[str, str]]] = ((), [])
        self._recordings: dict[str, audio.Recording] = {}
        # Keeps the operated window under a live capture so macOS marks it,
        # and tells the App where it is for the control overlay.
        self._watch = window_watch.WindowWatch(report=_report_control)
        # pid -> (window ids searched for, the elements found for them, retry time)
        self._remote: dict[int, tuple[frozenset[int], dict[int, Any], float]] = {}
        # Out-of-process file dialogs: pid -> whether it is the panel service;
        # the service's window id -> the app window that shows it; app pid ->
        # the file dialogs on screen for it now, as (host window id, bounds).
        self._services: dict[int, bool] = {}
        self._panel_ids: dict[int, int] = {}
        self._live_panels: dict[int, list[tuple[int, tuple[float, float, float, float]]]] = {}

    def release_turn(self, session: str) -> None:
        """Stop the live window capture marker, overlay, and any unstopped audio recording at turn end,
        preserving ``self._states`` across turns of the same conversation."""
        self._watch.release(session)
        with self._lock:
            recording = self._recordings.pop(session, None)
        if recording is not None:
            if hasattr(recording, "lock"):
                audio.halt(recording)
            elif callable(getattr(recording, "stop", None)):
                recording.stop()

    def release_watch(self, session: str) -> None:
        """Stop the live window capture marker, overlay, and any unstopped audio recording for ``session``."""
        self.release_turn(session)

    def release_agent(self, agent: str) -> None:
        """Drop states, stop any active audio recording, and release the watched window for ``agent``."""
        self._watch.release(agent)
        with self._lock:
            recording = self._recordings.pop(agent, None)
            for key in [k for k in list(self._states) if isinstance(k, tuple) and k and k[0] == agent]:
                self._states.pop(key, None)
        if recording is not None:
            if hasattr(recording, "lock"):
                audio.halt(recording)
            elif callable(getattr(recording, "stop", None)):
                recording.stop()

    # -- public single-window input API (shared with Live Control) ------------

    def _window_state_for_id(self, pid: int, window_id: int, *, scale: float = 1.0) -> WindowState:
        from ..cross_platform.base import ComputerUseError
        from . import frameworks

        _, _, cg, _ = frameworks._frameworks()
        rows = list(cg.CGWindowListCopyWindowInfo(cg.kCGWindowListOptionOnScreenOnly, cg.kCGNullWindowID) or [])
        row = next(
            (
                r
                for r in rows
                if int(r.get("kCGWindowOwnerPID", -1)) == int(pid)
                and int(r.get("kCGWindowNumber", 0) or 0) == int(window_id)
            ),
            None,
        ) or next((r for r in self.windows_elsewhere(pid) if int(r.get("kCGWindowNumber", 0)) == int(window_id)), None)
        if row is None:
            raise ComputerUseError(f"window {window_id} for process {pid} is no longer on screen")
        bounds = row.get("kCGWindowBounds") or {}
        eff_scale = float(scale) if scale and float(scale) > 0 else 1.0
        return WindowState(
            pid=int(pid),
            window_title=str(row.get("kCGWindowName") or ""),
            window_id=int(window_id),
            origin=(float(bounds.get("X", 0)), float(bounds.get("Y", 0))),
            size=(float(bounds.get("Width", 0)), float(bounds.get("Height", 0))),
            scale=eff_scale,
            has_screenshot=True,
        )

    def window_ids(self, pid: int) -> set[int]:
        """The windows ``pid`` lists itself, on every Space: not its menus, sheets, suggestions and hints."""
        from . import frameworks

        _, ax, _, _ = frameworks._frameworks()
        root = ax.AXUIElementCreateApplication(int(pid))
        ax.AXUIElementSetMessagingTimeout(root, 0.5)
        return {self._ax_window_id(window) for window in self._windows(root)} - {0}

    def windows_elsewhere(self, pid: int) -> list[dict]:
        """The window server's rows of the windows of ``pid`` on Spaces that are not shown now, front to back."""
        from . import frameworks

        _, ax, _, _ = frameworks._frameworks()
        root = ax.AXUIElementCreateApplication(int(pid))
        ax.AXUIElementSetMessagingTimeout(root, 0.5)
        listed = [window for window in self._attr(root, "AXWindows") or [] if window != root]
        found = {self._ax_window_id(window) for window in self._other_space_windows(root, listed)}
        return [row for row in self._window_rows() if int(row.get("kCGWindowNumber", 0)) in found] if found else []

    def press(self, element: Any, *, menu: bool = False) -> bool:
        """Press a control, or open its context menu, through Accessibility; False when it takes neither."""
        with self._lock:
            offered = self._actions(element)
            return any(action in offered and self._perform(element, action) == 0
                       for action in (("AXShowMenu",) if menu else ("AXPress", "AXPick")))

    def press_at(self, pid: int, point: tuple[float, float], *, menu: bool = False) -> bool:
        """The same for what ``pid`` shows at a screen ``point`` outside its windows: a menu, the Dock, an icon."""
        from . import frameworks

        _, ax, _, _ = frameworks._frameworks()
        root = ax.AXUIElementCreateApplication(int(pid))
        ax.AXUIElementSetMessagingTimeout(root, 1.0)
        code, element = ax.AXUIElementCopyElementAtPosition(root, float(point[0]), float(point[1]), None)
        # What is hit can be the text or the picture inside the control.
        for _ in range(4):
            if code != 0 or element is None or self._attr(element, "AXRole") in ("AXWindow", "AXApplication"):
                return False
            if self.press(element, menu=menu):
                return True
            element = self._attr(element, "AXParent")
        return False

    def _refuse_focused_secure_field(self, pid: int) -> None:
        from ..cross_platform.base import ComputerUseError

        self._refuse_secure_input()
        focused_el = self._focused_element(pid)
        if focused_el is not None:
            role = str(self._attr(focused_el, "AXRole") or "")
            subrole = str(self._attr(focused_el, "AXSubrole") or "")
            if "AXSecureTextField" in (role, subrole):
                raise ComputerUseError("refused: target focused field is AXSecureTextField")

    def background_blocker(
        self,
        pid: int,
        *,
        window_id: int = 0,
        needs_keyboard: bool = False,
    ) -> str | None:
        """Return a blocker code if ``pid`` cannot accept background input cleanly, else ``None``.

        Checks focused password fields and secure input first when ``needs_keyboard`` is true
        (raising ``ComputerUseError`` so protected fields are refused rather than prompting for
        drive mode). Then returns ``"system_file_dialog"`` when a system file dialog is open, or
        ``"background_keys_unreachable"`` when keyboard input will not reach ``window_id``.
        """
        from . import frameworks

        _, ax, _, _ = frameworks._frameworks()
        with self._lock:
            if needs_keyboard:
                self._refuse_focused_secure_field(pid)
            if ax is not None or type(self)._has_file_panel is not MacComputer._has_file_panel:
                if self._has_file_panel(pid):
                    return "system_file_dialog"
            if needs_keyboard and (ax is not None or type(self)._keys_reach is not MacComputer._keys_reach):
                state = (
                    WindowState(pid=int(pid), window_title="", window_id=int(window_id))
                    if window_id > 0
                    else None
                )
                if not self._keys_reach(pid, state):
                    return "background_keys_unreachable"
        return None

    def move_point(self, pid: int, window_id: int, point: tuple[float, float]) -> None:
        """Send a mouse-moved event to one window without moving the hardware pointer."""
        from openprogram.host._platform import front
        from . import frameworks

        with self._lock, front.kept(lambda p: p == pid):
            state = self._window_state_for_id(pid, window_id)
            sky = self._route(state)
            _, _, cg, _ = frameworks._frameworks()
            self._primer(sky, cg, state, pid, point, sky.next_group())

    def click_point(
        self,
        pid: int,
        window_id: int,
        point: tuple[float, float],
        *,
        button: str = "left",
        count: int = 1,
        flags: int = 0,
    ) -> None:
        """Deliver a background click at screen ``point`` to ``window_id`` of ``pid``."""
        from openprogram.host._platform import front

        with self._lock, front.kept(lambda p: p == pid):
            state = self._window_state_for_id(pid, window_id)
            self._background_click(state, pid, point, button, count, flags)

    def drag_points(
        self,
        pid: int,
        window_id: int,
        start: tuple[float, float],
        end: tuple[float, float],
    ) -> None:
        """Deliver a background drag from ``start`` to ``end`` to ``window_id`` of ``pid``."""
        from openprogram.host._platform import front

        with self._lock, front.kept(lambda p: p == pid):
            state = self._window_state_for_id(pid, window_id)
            self._background_drag(state, pid, start, end)

    def scroll_point(
        self,
        pid: int,
        window_id: int,
        point: tuple[float, float],
        direction: str,
        points: float,
        *,
        scale: float = 1.0,
    ) -> None:
        """Deliver a background wheel scroll at screen ``point`` to ``window_id`` of ``pid``."""
        from openprogram.host._platform import front

        with self._lock, front.kept(lambda p: p == pid):
            state = self._window_state_for_id(pid, window_id, scale=scale)
            self._background_scroll(state, pid, point, direction, 0.0, float(points))

    def type_into(self, pid: int, text: str, *, window_id: int = 0) -> None:
        """Type ``text`` into ``pid`` in the background, refusing secure input and password fields."""
        from openprogram.host._platform import front
        from . import skylight as sky_mod

        with self._lock, front.kept(lambda p: p == pid):
            self._refuse_focused_secure_field(pid)
            if window_id > 0:
                sky = sky_mod.skylight()
                if sky.available:
                    sky.focus_without_raise(pid, window_id)
            if not self._insert(pid, text):
                self._post_text(pid, text)

    def press_in(self, pid: int, chord: str | Any, *, window_id: int = 0, flags: int = 0) -> None:
        """Send a key ``chord`` to ``pid`` in the background, refusing secure input and password fields."""
        from openprogram.host._platform import front
        from ..cross_platform import keys as keymap
        from . import skylight as sky_mod

        parsed = chord if isinstance(chord, keymap.Chord) else keymap.parse_chord(str(chord))
        if flags:
            parsed = keymap.Chord(parsed.keycode, parsed.flags | int(flags), parsed.text)
        with self._lock, front.kept(lambda p: p == pid):
            self._refuse_focused_secure_field(pid)
            if window_id > 0:
                sky = sky_mod.skylight()
                if sky.available:
                    sky.focus_without_raise(pid, window_id)
            self._post_chord(pid, parsed)

    def read_elements(
        self,
        pid: int,
        window_id: int = 0,
    ) -> list[tuple[Any, tuple[float, float, float, float] | None, Any]]:
        """Read Accessibility nodes, their screen-point frames, and raw AX elements for one window."""
        from . import frameworks

        _, ax, _, _ = frameworks._frameworks()
        root = ax.AXUIElementCreateApplication(int(pid))
        ax.AXUIElementSetMessagingTimeout(root, 0.5)
        windows = self._windows(root)
        window = None
        if window_id:
            wanted = int(window_id)
            for candidate in windows:
                if self._ax_window_id(candidate) == wanted:
                    window = candidate
                    break
            if window is None and len(windows) == 1 and self._ax_window_id(windows[0]) == 0:
                window = windows[0]
        elif windows:
            try:
                window = self._pick_window(root, None)
            except Exception:
                window = windows[0]
        if window is None:
            return []
        nodes, elements, _ = self._read_tree(root, window)
        return [(node, self._frame(element), element) for node, element in zip(nodes, elements)]

    def inspect_element(self, element: Any) -> tuple[Any, tuple[float, float, float, float] | None] | None:
        """Re-read a single AX element's live node attributes and screen-point frame, or None if invalid."""
        from . import frameworks

        _, ax, _, _ = frameworks._frameworks()
        code, role = ax.AXUIElementCopyAttributeValue(element, "AXRole", None)
        if code != 0 or not role:
            return None
        node, _ = self._node(element, 0)
        frame = self._frame(element)
        return node, frame


_BACKEND: MacComputer | None = None
_BACKEND_LOCK = threading.Lock()


def backend() -> MacComputer:
    global _BACKEND
    with _BACKEND_LOCK:
        if _BACKEND is None:
            _BACKEND = MacComputer()
        return _BACKEND


__all__ = ["MacComputer", "backend"]
