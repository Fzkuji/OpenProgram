"""Pointer input posted to one window's process through SkyLight, in the background."""
from __future__ import annotations

import math
import time
from typing import Any, Callable, Iterator, Protocol

from ..cross_platform import keys as keymap
from ..cross_platform.base import BadArgument, ComputerUseError, NotDispatched, StaleElement, check_cancelled as _check_cancelled
from .skylight import SUBTYPE_DEFAULT, SUBTYPE_TOUCH
from .frameworks import (LINES_PER_TICK, MAX_DRAG_STEPS, PIXELS_PER_EVENT, SCROLL_SETTLE_MAX, TICKS_PER_PAGE,
    WindowState, _BUTTONS)
from .geometry import _intersect, covering_rows, screen_point, window_location
from . import frameworks
from . import skylight


Point = tuple[float, float]


class DragMotion(Protocol):
    """Optional live trajectory for one window. The native driver owns the button."""

    def ready(self) -> None: ...
    def pressed(self) -> None: ...
    def points(self, check: Callable[[], None]) -> Iterator[Point]: ...
    def moved(self, point: Point) -> None: ...
    def released(self) -> None: ...


def _trajectory(start: Point, end: Point, seconds: float) -> Iterator[Point]:
    time.sleep(0.12)
    steps = max(2, min(MAX_DRAG_STEPS, int(math.dist(start, end) / 12) + 1))
    for step in range(1, steps + 1):
        t = step / steps
        yield start[0] + (end[0] - start[0]) * t, start[1] + (end[1] - start[1]) * t
        time.sleep(max(0.016, seconds / steps))
    time.sleep(0.08)


class Pointer:
    """Where a point lands in the window, and clicks, drags and scrolls posted there."""

    def _point(self, state: WindowState, x, y) -> tuple[float, float]:
        if x is None or y is None:
            raise BadArgument("x and y are required when no element is given")
        if not state.has_screenshot:
            raise BadArgument("This window has no screenshot to take coordinates from; use element.")
        live = state.live_size
        if live is not None and (abs(live[0] - state.size[0]) > 1 or abs(live[1] - state.size[1]) > 1):
            # The page has laid itself out again: the pixel no longer shows what the model aimed at.
            raise StaleElement(f"The window was resized since its screenshot ({int(state.size[0])}x"
                               f"{int(state.size[1])} -> {int(live[0])}x{int(live[1])} points), so ({x}, {y}) "
                               "no longer points at the same thing. Call get_state for a fresh screenshot.")
        try:
            px, py = float(x), float(y)
        except (TypeError, ValueError) as exc:
            raise BadArgument("x and y must be numbers") from exc
        width, height = state.size[0] * state.scale, state.size[1] * state.scale
        if not (math.isfinite(px) and math.isfinite(py) and 0 <= px <= width and 0 <= py <= height):
            raise BadArgument(f"({x}, {y}) is outside the {int(width)}x{int(height)} screenshot")
        return screen_point(px, py, origin=state.origin, scale=state.scale)

    def _visible_rect(self, state: WindowState, element) -> tuple[float, float, float, float] | None:
        """The part of the window where ``element`` can show: the window cut by its scroll areas and web area.

        An element scrolled above a web page sits under the browser's toolbar,
        still inside the window; only its scrolling ancestors know it is hidden.
        """
        rect = (state.origin[0], state.origin[1], state.size[0], state.size[1]) if state.size[0] > 0 else None
        node, depth = self._attr(element, "AXParent"), 0
        while node is not None and depth < 40:
            if self._attr(node, "AXRole") in ("AXScrollArea", "AXWebArea"):
                frame = self._frame(node)
                if frame is not None and frame[2] > 0 and frame[3] > 0:
                    rect = frame if rect is None else _intersect(rect, frame)
            node, depth = self._attr(node, "AXParent"), depth + 1
        return rect

    def _shown(self, rect, frame) -> bool:
        """Whether the centre of ``frame`` lies inside ``rect`` (no rect: nothing to check)."""
        if frame is None or frame[2] <= 0 or frame[3] <= 0:
            return False
        if rect is None:
            return True
        x, y = frame[0] + frame[2] / 2, frame[1] + frame[3] / 2
        return rect[0] <= x <= rect[0] + rect[2] and rect[1] <= y <= rect[1] + rect[3]

    def _reachable_center(self, state: WindowState, element) -> tuple[float, float]:
        """Where the pointer can reach ``element``: its centre, scrolled into view first.

        A long page or list keeps the elements scrolled out of view in its
        tree, with no frame or with one outside what is shown, where a pointer
        event lands on nothing or on the toolbar. Those that offer
        AXScrollToVisible are scrolled into view, and the centre is read again
        once it stops moving.
        """
        frame = self._frame(element)
        if self._shown(self._visible_rect(state, element), frame):
            return frame[0] + frame[2] / 2, frame[1] + frame[3] / 2
        if "AXScrollToVisible" in self._actions(element) and self._perform(element, "AXScrollToVisible") == 0:
            frame = self._settled_frame(state, element)
        if (frame is not None and frame[2] > 0 and frame[3] > 0
                and not self._shown(self._visible_rect(state, element), frame)
                and self._scroll_areas_to(element, frame)):
            # Native lists and tables often lack AXScrollToVisible; their scroll bars move them.
            frame = self._settled_frame(state, element)
        if frame is None or frame[2] <= 0 or frame[3] <= 0:
            raise NotDispatched(
                "This element has no on-screen frame to point at: it is hidden, such as an option of a menu or "
                "dropdown that is closed now. Open what holds it (click the dropdown or field), then use the "
                "indices the result shows.")
        if not self._shown(self._visible_rect(state, element), frame):
            raise NotDispatched(
                "This element is outside the visible part of the window and could not be scrolled into view; "
                "scroll toward it first, or act on it with set_value or perform_secondary_action.")
        return frame[0] + frame[2] / 2, frame[1] + frame[3] / 2

    def _settled_frame(self, state: WindowState, element):
        """The element's frame once a scroll has stopped: pages scroll smoothly, so two reads must agree."""
        deadline = time.monotonic() + SCROLL_SETTLE_MAX
        frame = previous = None
        while time.monotonic() < deadline:
            time.sleep(0.05)
            frame = self._frame(element)
            if frame is not None and frame == previous:
                break
            previous = frame
        self._follow_window(state)
        return frame

    def _scroll_areas_to(self, element, frame) -> bool:
        """Centre ``element`` in each scroll area that holds it by setting the area's scroll bars.

        The position inside an area's contents is the element's frame less the
        contents' frame; a scroll bar's value is the share of the scrollable
        length scrolled past. Returns whether any bar moved.
        """
        moved, node, depth = False, self._attr(element, "AXParent"), 0
        while node is not None and depth < 40:
            if self._attr(node, "AXRole") == "AXScrollArea":
                area = self._frame(node)
                contents = self._attr(node, "AXContents") or []
                inner = self._frame(contents[0]) if contents else None
                if area and inner:
                    for axis, bar_name in ((1, "AXVerticalScrollBar"), (0, "AXHorizontalScrollBar")):
                        shown, total = area[axis + 2], inner[axis + 2]
                        bar = self._attr(node, bar_name)
                        if total <= shown or bar is None or not self._settable(bar, "AXValue"):
                            continue
                        middle = frame[axis] + frame[axis + 2] / 2 - inner[axis]
                        value = max(0.0, min(1.0, (middle - shown / 2) / (total - shown)))
                        moved = self._set(bar, "AXValue", value) == 0 or moved
            node, depth = self._attr(node, "AXParent"), depth + 1
        return moved

    def _route(self, state: WindowState):
        """The SkyLight route for this window, or an explanation of why not."""
        sky = skylight.skylight()
        if not sky.available:
            raise ComputerUseError("Background pointer input is unavailable on this macOS; use element actions.")
        if not state.window_id:
            raise ComputerUseError("The window has no window-server id to route pointer input to; use element actions.")
        return sky

    def _covering(self, state: WindowState) -> list[Any]:
        """Other windows stacked over the operated one, deepest first, as Accessibility windows.

        An app orders its window to the front when it handles a mouse-down,
        even one delivered in the background. Raising these again after the
        gesture puts the stack back as the user left it. The front app's
        windows stay above the operated one anyway and are left alone.
        """
        try:
            from openprogram.host._platform import front as _front
            _, ax, cg, _ = frameworks._frameworks()
            desk = _front.desktop()
            front_pid = desk.front() if desk is not None else None
            rows = cg.CGWindowListCopyWindowInfo(cg.kCGWindowListOptionOnScreenOnly, cg.kCGNullWindowID) or []
            above = covering_rows(rows, state.window_id, int(front_pid) if front_pid is not None else -1)
            sky, windows, found = skylight.skylight(), {}, []
            for row in above:
                pid = int(row["kCGWindowOwnerPID"])
                if pid not in windows:
                    windows[pid] = list(self._attr(ax.AXUIElementCreateApplication(pid), "AXWindows") or [])
                bounds = row.get("kCGWindowBounds") or {}
                small = float(bounds.get("Width", 80)) < 80 or float(bounds.get("Height", 60)) < 60
                wid = int(row["kCGWindowNumber"])
                # Never raise ScreenCaptureKit's non-modal 52x20 indicator badge
                # (AXDialog WindowSharingSessionButton): raising it on the operated
                # app steals key focus from the real window and drops subsequent scrolls.
                found.extend(
                    w for w in windows[pid]
                    if sky.window_id(w) == wid and not (small and self._is_system_overlay_chrome(w))
                )
            return found
        except Exception:
            # The order is a courtesy; a step never fails because of it.
            return []

    def _restore_order(self, covering: list[Any]) -> None:
        for window in covering:
            self._perform(window, "AXRaise")

    def _mouse_event(self, cg, kind, point, button_code, flags=0):
        source = cg.CGEventSourceCreate(cg.kCGEventSourceStateHIDSystemState)
        event = cg.CGEventCreateMouseEvent(source, kind, point, button_code)
        if flags:
            cg.CGEventSetFlags(event, flags)
        return event

    def _post_mouse(self, sky, cg, state, pid, event, point, *, click_state, button, subtype, group):
        sky.stamp_mouse(event, pid=pid, window_id=state.window_id, click_state=click_state, button=button,
                        subtype=subtype, group=group, location=window_location(point, state.origin))
        sky.post(pid, event)

    def _primer(self, sky, cg, state, pid, point, group) -> None:
        """A mouseMoved at the point first: AppKit hit-tests against the last tracked position."""
        move = self._mouse_event(cg, cg.kCGEventMouseMoved, point, cg.kCGMouseButtonLeft)
        self._post_mouse(sky, cg, state, pid, move, point, click_state=0, button=0, subtype=SUBTYPE_TOUCH, group=group)
        time.sleep(0.012)

    def _with_modifiers(self, pid: int, flags: int, body) -> None:
        """Hold modifier keys in the target process around a pointer gesture."""
        held = []
        try:
            for flag, code in keymap.MODIFIER_KEYCODES.items():
                if flags & flag:
                    self._post_key_event(pid, code, True, flags)
                    held.append(code)
                    time.sleep(0.008)
            body()
        finally:
            for code in reversed(held):
                self._post_key_event(pid, code, False, 0)
                time.sleep(0.008)

    def _background_click(self, state: WindowState, pid: int, point, button: str, count: int, flags: int,
                          hold: float = 0.0, *, in_place: bool = False) -> None:
        sky = self._route(state)
        _, _, cg, _ = frameworks._frameworks()
        kinds = {
            "left": (cg.kCGEventLeftMouseDown, cg.kCGEventLeftMouseUp, cg.kCGMouseButtonLeft),
            "right": (cg.kCGEventRightMouseDown, cg.kCGEventRightMouseUp, cg.kCGMouseButtonRight),
            "middle": (cg.kCGEventOtherMouseDown, cg.kCGEventOtherMouseUp, cg.kCGMouseButtonCenter),
        }
        down, up, code = kinds[button]
        number = _BUTTONS[button]
        if not in_place:
            focus_key = (pid, state.window_id)
            last_focus = self.__dict__.get("_last_pointer_focus")
            now = time.monotonic()
            sky.focus_without_raise(pid, state.window_id)
            # First background focus of an inactive Chromium/Electron window needs
            # ~150ms for NSWindowDidBecomeKeyNotification -> renderer SetFocus IPC
            # before mouseDown, otherwise the first click is silently dropped.
            if last_focus is not None and last_focus[0] == focus_key and (now - last_focus[1]) <= 1.5:
                time.sleep(0.05)
            else:
                time.sleep(0.15)
            self.__dict__["_last_pointer_focus"] = (focus_key, time.monotonic())
        group = sky.next_group()

        def gesture():
            self._primer(sky, cg, state, pid, point, group)
            for click in range(1, count + 1):
                event = self._mouse_event(cg, down, point, code, flags)
                self._post_mouse(sky, cg, state, pid, event, point, click_state=click, button=number,
                                 subtype=SUBTYPE_TOUCH, group=group)
                # An NSButton's mouseDown enters a tracking loop that polls for
                # the mouseUp; too tight a gap and the click is dropped.
                time.sleep(max(0.028, hold))
                event = self._mouse_event(cg, up, point, code, flags)
                self._post_mouse(sky, cg, state, pid, event, point, click_state=click, button=number,
                                 subtype=SUBTYPE_TOUCH, group=group)
                if count > 1:
                    time.sleep(0.08)

        if in_place:
            self._with_modifiers(pid, flags, gesture)
            return
        covering = self._covering(state)
        try:
            self._with_modifiers(pid, flags, gesture)
        finally:
            self._restore_order(covering)

    def _background_drag(self, state: WindowState, pid: int, start, end, seconds: float = 0.0,
                         *, check: Callable[[], None] = _check_cancelled, motion: DragMotion | None = None) -> None:
        """One PID, window and event group from down through up. No focus or window-order operations."""
        sky = self._route(state)
        _, _, cg, _ = frameworks._frameworks()
        group = sky.next_group()

        def send(kind, point):
            event = self._mouse_event(cg, kind, point, cg.kCGMouseButtonLeft)
            self._post_mouse(sky, cg, state, pid, event, point, click_state=1, button=0,
                             subtype=SUBTYPE_DEFAULT, group=group)

        check()
        self._primer(sky, cg, state, pid, start, group)
        check()
        if motion:
            motion.ready()
            check()
            # Commit the group only after every window passed its final geometry check.
            motion.ready()
        last = start
        send(cg.kCGEventLeftMouseDown, start)
        try:
            if motion:
                motion.pressed()
            for point in motion.points(check) if motion else _trajectory(start, end, seconds):
                check()
                send(cg.kCGEventLeftMouseDragged, point)
                last = point
                if motion:
                    motion.moved(point)
            check()
        finally:
            # Never jump to a cancelled destination or retry a partially delivered gesture.
            send(cg.kCGEventLeftMouseUp, last)
            if motion:
                motion.released()

    def _background_scroll(self, state: WindowState, pid: int, point, direction: str, pages: float,
                           pixels: float = 0.0) -> None:
        from .screen import scroll_ticks

        sky = self._route(state)
        _, _, cg, _ = frameworks._frameworks()
        ticks, dy, dx, in_pixels = scroll_ticks(direction, pages, pixels, scale=getattr(state, "scale", 1.0))
        unit = cg.kCGScrollEventUnitPixel if in_pixels else cg.kCGScrollEventUnitLine
        group = sky.next_group()
        self._primer(sky, cg, state, pid, point, group)
        for _ in range(ticks):
            _check_cancelled()
            source = cg.CGEventSourceCreate(cg.kCGEventSourceStateHIDSystemState)
            event = cg.CGEventCreateScrollWheelEvent(source, unit, 2, dy, dx)
            cg.CGEventSetLocation(event, point)
            self._post_mouse(sky, cg, state, pid, event, point, click_state=0, button=0, subtype=SUBTYPE_DEFAULT, group=group)
            time.sleep(0.03)

    def _drag_end(self, state: WindowState, args, element: str, x: str, y: str) -> tuple[tuple[float, float], str]:
        """One end of a drag, by element or by x,y of the last screenshot, and how the result names it."""
        if args.get(element) is not None:
            index = args[element]
            return self._reachable_center(state, self._element(state, index)), self._node_at(state, index).body()
        return self._point(state, args.get(x), args.get(y)), f"({args.get(x)}, {args.get(y)})"

    def _page_fraction(self, area, direction) -> float:
        frame = self._frame(area)
        contents = self._attr(area, "AXContents") or self._attr(area, "AXChildren") or []
        inner = self._frame(contents[0]) if contents else None
        if frame and inner:
            visible = frame[3] if direction in ("up", "down") else frame[2]
            total = inner[3] if direction in ("up", "down") else inner[2]
            if total > visible > 0:
                return 0.9 * visible / (total - visible)
        return 0.25
