"""Numbered UI element grounding for Live Control (Accessibility + OCR fallback).

Reads the active window's interactive Accessibility controls on a background
thread with a strict 150 ms wait budget so prompts never stall, caches slow
applications on a 30-second cooldown, excludes user-refused applications,
numbers elements stably via ``tree.number()``, falls back to
Vision OCR (``T1``, ``T2``, ...) when fewer than 5 interactive AX controls are
present, and re-verifies every referenced element right before any input event.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import dataclass
import logging
import os
import re
import sys
import threading
import time
from typing import Any, Callable, Literal, Protocol

from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform import ocr, tree
from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.protected_bundles import (
    is_refused,
)

from . import host, own_page
from .frames import Frame
from .macos_capture import read_refused_apps

_log = logging.getLogger(__name__)

MAX_ELEMENTS = 60
OCR_FALLBACK_THRESHOLD = 5
DEFAULT_WAIT_BUDGET_S = 0.15
DEFAULT_COOLDOWN_S = 30.0
DEFAULT_WEAK_AX_TTL_S = 30.0
DEFAULT_WEAK_AX_SLOW_S = 0.03
DEFAULT_WEAK_AX_STRIKES = 2
_WEAK_AX_SIZE_DELTA_PT = 40.0
# UI Automation answers for a whole window in one request that takes 70 to 600 ms. It starts with the picture, so
# most of it has passed when the prompt is written.
WINDOWS_WAIT_BUDGET_S = 0.7
WINDOWS_COOLDOWN_S = 10.0
_LABEL_MAX_CHARS = 60
_BOUNDS_TOLERANCE_PT = 2.0
# How many windows keep their last list, and how far a text may move in its window and still be the same one.
KEPT_WINDOWS = 4
TEXT_MOVES_PT = 24.0

_INTERACTIVE_ROLES = frozenset({
    "AXButton",
    "AXPopUpButton",
    "AXMenuButton",
    "AXCheckBox",
    "AXRadioButton",
    "AXSwitch",
    "AXToggle",
    "AXTextField",
    "AXSecureTextField",
    "AXTextArea",
    "AXSearchField",
    "AXComboBox",
    "AXSlider",
    "AXIncrementor",
    "AXStepper",
    "AXLink",
    "AXMenuItem",
    "AXMenuBarItem",
    "AXTab",
    "AXDisclosureTriangle",
    "AXColorWell",
    "AXDateField",
    # The control types UI Automation names on Windows (desktop/windows/controls.py).
    "button", "check box", "combo box", "edit", "link", "list item", "menu item", "radio button", "slider",
    "spinner", "split button", "tab item", "tree item",
})
_INTERACTIVE_ACTIONS = frozenset({
    "AXPress",
    "AXConfirm",
    "AXPick",
    "AXShowMenu",
    "AXIncrement",
    "AXDecrement",
    "AXOpen",
})
_NON_INTERACTIVE_CONTAINER_ROLES = frozenset({
    "AXWindow",
    "AXApplication",
    "AXScrollBar",
    "AXToolbar",
    "AXSplitGroup",
    "AXWebArea",
})
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class WindowTarget:
    """Identity and screen-point bounds of the window whose elements are read."""

    pid: int
    window_id: int
    app_name: str = ""
    bundle: str = ""
    window_title: str = ""
    bounds: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    # On a Mac: whether a picture of the display does not show it whole; the windows that belong to it on screen, front
    # to back (its menus and sheets, then itself; none on another Space); and the place they take together.
    covered: bool = False
    group: tuple[int, ...] = ()
    area: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)

    @property
    def key(self) -> tuple[int, int]:
        return (int(self.pid), int(self.window_id))

    @property
    def cooldown_key(self) -> str:
        bundle = (self.bundle or "").strip().lower()
        return bundle if bundle else f"pid:{self.pid}"

    @property
    def display_title(self) -> str:
        app = _clean_text(self.app_name, limit=40)
        title = _clean_text(self.window_title, limit=60)
        if app and title:
            if title.lower().startswith(app.lower()):
                return title
            return f"{app} – {title}"
        return title or app or f"pid {self.pid}"


@dataclass(frozen=True)
class ElementEntry:
    """One selectable UI element (AX ``#N`` or OCR ``TN``)."""

    ref: str
    source: Literal["ax", "ocr"]
    index: int
    role: str
    raw_role: str
    subrole: str
    label: str
    screen_frame: tuple[float, float, float, float]
    pixel_center: tuple[int, int]
    pixel_frame: tuple[int, int, int, int]
    ax_element: Any = None


@dataclass(frozen=True)
class ElementSnapshot:
    """Immutable element map for one window at one frame."""

    window: WindowTarget
    frame_seq: int
    captured_at: float
    entries: tuple[ElementEntry, ...]
    by_ref: dict[str, ElementEntry]
    prompt_text: str


@dataclass(frozen=True)
class ResolvedTarget:
    """Result of re-reading and verifying an element ref before executing an action."""

    ok: bool
    ref: str
    error: str | None = None
    screen_point: tuple[float, float] | None = None
    screen_frame: tuple[float, float, float, float] | None = None
    entry: ElementEntry | None = None
    pid: int | None = None
    window_id: int | None = None
    label: str = ""
    role: str = ""
    # The window as it is now, where steps go to a window that need not be in front.
    window: WindowTarget | None = None


def _short_role(raw_role: str) -> str:
    return tree.role_name(str(raw_role or "AXUnknown")).replace(" ", "") or "element"


def _clean_text(raw: str, *, limit: int = _LABEL_MAX_CHARS) -> str:
    collapsed = _WHITESPACE_RE.sub(" ", str(raw or "")).strip()
    collapsed = collapsed.replace('"', "'")
    if len(collapsed) > limit:
        return collapsed[: max(1, limit - 1)].rstrip() + "…"
    return collapsed


def _display_label(node: Any) -> str:
    for attr in ("label", "placeholder", "value"):
        raw = getattr(node, attr, "")
        if isinstance(raw, str) and raw.strip():
            cleaned = _clean_text(raw)
            if cleaned:
                return cleaned
    return ""


def _is_interactive_node(node: Any) -> bool:
    role = str(getattr(node, "role", "") or "")
    flags = getattr(node, "flags", ()) or ()
    if "hidden" in flags or "disabled" in flags:
        return False
    if role in _NON_INTERACTIVE_CONTAINER_ROLES:
        return False
    if role in _INTERACTIVE_ROLES:
        return True
    actions = getattr(node, "actions", ()) or ()
    return any(action in _INTERACTIVE_ACTIONS for action in actions)


def _rect_inside_window(
    rect: tuple[float, float, float, float],
    win_bounds: tuple[float, float, float, float],
) -> bool:
    rx, ry, rw, rh = rect
    if rw <= 0 or rh <= 0:
        return False
    wx, wy, ww, wh = win_bounds
    if ww <= 0 or wh <= 0:
        return True
    cx = rx + rw / 2.0
    cy = ry + rh / 2.0
    tol = _BOUNDS_TOLERANCE_PT
    return (wx - tol) <= cx <= (wx + ww + tol) and (wy - tol) <= cy <= (wy + wh + tol)


def _screen_point_to_frame_pixel(sx: float, sy: float, frame: Frame | None) -> tuple[float, float]:
    if frame is None:
        return sx, sy
    if frame.logical_size is not None and frame.width > 0 and frame.height > 0:
        lw, lh = frame.logical_size
        if lw > 0 and lh > 0:
            return (
                ((sx - frame.origin[0]) / lw) * frame.width,
                ((sy - frame.origin[1]) / lh) * frame.height,
            )
    scale = frame.scale if frame.scale > 0 else 1.0
    return (sx - frame.origin[0]) * scale, (sy - frame.origin[1]) * scale


def _screen_frame_to_pixel_frame(
    rect: tuple[float, float, float, float],
    frame: Frame | None,
) -> tuple[tuple[int, int, int, int], tuple[int, int]]:
    sx, sy, sw, sh = rect
    px1, py1 = _screen_point_to_frame_pixel(sx, sy, frame)
    px2, py2 = _screen_point_to_frame_pixel(sx + sw, sy + sh, frame)
    cx, cy = _screen_point_to_frame_pixel(sx + sw / 2.0, sy + sh / 2.0, frame)
    pframe = (int(round(px1)), int(round(py1)), max(1, int(round(px2 - px1))), max(1, int(round(py2 - py1))))
    return pframe, (int(round(cx)), int(round(cy)))


def _pixel_frame_to_screen_frame(
    left: float,
    top: float,
    width: float,
    height: float,
    frame: Frame | None,
) -> tuple[float, float, float, float]:
    if frame is None:
        return float(left), float(top), float(width), float(height)
    sx1, sy1 = frame.to_screen_point(left, top)
    sx2, sy2 = frame.to_screen_point(left + width, top + height)
    return float(sx1), float(sy1), max(0.0, float(sx2 - sx1)), max(0.0, float(sy2 - sy1))


def _row_bounds(row: dict[str, Any]) -> tuple[float, float, float, float]:
    bounds = row.get("kCGWindowBounds") or {}
    return tuple(float(bounds.get(name, 0) or 0) for name in ("X", "Y", "Width", "Height"))  # type: ignore[return-value]


def mac_window(pid: int, window_id: int) -> WindowTarget | None:
    """One window of a Mac as it is now, on whichever Space; None once it is closed."""
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.computer import backend as mac_backend
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.frameworks import _frameworks
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.screen import backend as screen_backend
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.screen import hit_row

    def is_it(row: dict[str, Any]) -> bool:
        return int(row.get("kCGWindowOwnerPID", -1)) == pid and int(row.get("kCGWindowNumber", 0) or 0) == window_id

    screen = screen_backend()
    owner = screen._owner(pid)
    _, _, cg, _ = _frameworks()
    rows = list(cg.CGWindowListCopyWindowInfo(cg.kCGWindowListOptionOnScreenOnly, cg.kCGNullWindowID) or [])
    place = next((index for index, row in enumerate(rows) if is_it(row)), None)
    if place is None:
        found = next((row for row in mac_backend().windows_elsewhere(pid) if is_it(row)), None)
        if found is None:
            return None
        return WindowTarget(pid, window_id, owner.name, owner.bundle, str(found.get("kCGWindowName") or ""),
                            _row_bounds(found), covered=True, area=_row_bounds(found))
    # OpenProgram's bar and hints lie over everything and are in no picture.
    above = [row for row in rows[:place] if not int(row.get("kCGWindowLayer", 0) or 0)
             or not screen._owner(int(row.get("kCGWindowOwnerPID", -1))).own]
    same = [row for row in above if int(row.get("kCGWindowOwnerPID", -1)) == pid
            and float(row.get("kCGWindowAlpha", 1) or 0) > 0 and min(_row_bounds(row)[2:]) > 0]
    # What the app shows without listing it as a window of its own is a menu, a sheet or a list of suggestions.
    listed = mac_backend().window_ids(pid) if same else set()
    group = [row for row in same if int(row.get("kCGWindowNumber", 0) or 0) not in listed] + [rows[place]]
    x, y, width, height = bounds = _row_bounds(rows[place])

    def covers(row: dict[str, Any]) -> bool:
        left, top, wide, high = _row_bounds(row)
        inside = (max(left, x) + min(left + wide, x + width)) / 2.0, (max(top, y) + min(top + high, y + height)) / 2.0
        return (min(left + wide, x + width) - max(left, x) > 1 and min(top + high, y + height) - max(top, y) > 1
                and hit_row([row], inside) is not None)

    edges = [_row_bounds(row) for row in group]
    left, top = min(edge[0] for edge in edges), min(edge[1] for edge in edges)
    return WindowTarget(
        pid, window_id, owner.name, owner.bundle, str(rows[place].get("kCGWindowName") or ""), bounds,
        covered=any(covers(row) for row in above if not any(row is one for one in group)),
        group=tuple(int(row.get("kCGWindowNumber", 0) or 0) for row in group),
        area=(left, top, max(edge[0] + edge[2] for edge in edges) - left,
              max(edge[1] + edge[3] for edge in edges) - top))


def _default_active_window(frame: Frame | None, target_app: str | None = None) -> WindowTarget | None:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    if host.windows():
        from . import windows_desktop
        return windows_desktop.element_window(target_app, read_refused_apps())
    if sys.platform != "darwin":
        return None
    try:
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos.computer import backend as mac_backend
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos.frameworks import _frameworks
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos.screen import backend as screen_backend

        pid: int | None = None
        allowed_pids: set[int] = set()
        bundle = ""
        app_name = ""
        if target_app:
            comp = mac_backend()
            app = comp.resolve_app(target_app, launch=False)
            if app is None:
                return None
            pid = int(app.processIdentifier())
            assoc = getattr(comp, "associated_pids", None)
            raw_pids = assoc(app) if callable(assoc) else None
            allowed_pids = (
                {int(p) for p in raw_pids}
                if isinstance(raw_pids, (list, tuple, set)) and raw_pids
                else {pid}
            )
            bundle = str(app.bundleIdentifier() or "")
            app_name = str(app.localizedName() or target_app) if hasattr(app, "localizedName") else str(target_app)
        else:
            front = screen_backend().front()
            if front is None:
                return None
            pid = int(front.pid)
            allowed_pids = {pid}
            bundle = str(front.bundle or "")
            app_name = str(front.name or "")

        _, _, cg, _ = _frameworks()
        rows = list(cg.CGWindowListCopyWindowInfo(cg.kCGWindowListOptionOnScreenOnly, cg.kCGNullWindowID) or [])
        chosen = None
        fallback = None
        chosen_owner: tuple[int, str, str] | None = None
        fallback_owner: tuple[int, str, str] | None = None
        # While OpenProgram's page is in front in a browser, the user works in the window below it, as on Windows.
        # While its bar has the keyboard, the window in use is the topmost one, whichever program it is of.
        below_page = not target_app and own_page.mac_page_in_use(front)
        topmost = not target_app and front.own
        for row in rows:
            row_pid = int(row.get("kCGWindowOwnerPID", -1))
            if below_page:
                owner = screen_backend()._owner(row_pid)
                if owner.own or own_page.mac_page_titled(
                        owner.pid, str(row.get("kCGWindowName") or ""), owner.bundle, owner.name):
                    continue
                cur_pid, cur_bundle, cur_name = owner.pid, owner.bundle, owner.name
            elif topmost:
                owner = screen_backend()._owner(row_pid)
                cur_pid, cur_bundle, cur_name = owner.pid, owner.bundle, owner.name
            else:
                if row_pid not in allowed_pids:
                    continue
                if row_pid != pid:
                    owner = screen_backend()._owner(row_pid)
                    cur_pid, cur_bundle, cur_name = owner.pid, owner.bundle or bundle, owner.name or app_name
                else:
                    cur_pid, cur_bundle, cur_name = pid, bundle, app_name
            if int(row.get("kCGWindowLayer", 0) or 0) != 0:
                continue
            if float(row.get("kCGWindowAlpha", 1) or 0) <= 0:
                continue
            bounds = row.get("kCGWindowBounds") or {}
            bw = float(bounds.get("Width", 0) or 0)
            bh = float(bounds.get("Height", 0) or 0)
            if bw <= 1 or bh <= 1:
                continue
            if bw >= 80 and bh >= 60:
                chosen = row
                chosen_owner = (cur_pid, cur_bundle, cur_name)
                break
            if fallback is None:
                fallback = row
                fallback_owner = (cur_pid, cur_bundle, cur_name)
        if chosen is None:
            chosen = fallback
            chosen_owner = fallback_owner
        if chosen is None or chosen_owner is None:
            return None
        pid, bundle, app_name = chosen_owner
        return WindowTarget(
            pid=pid,
            window_id=int(chosen.get("kCGWindowNumber", 0) or 0),
            app_name=app_name,
            bundle=bundle,
            window_title=str(chosen.get("kCGWindowName") or ""),
            bounds=_row_bounds(chosen),
        )
    except Exception:
        _log.debug("failed to resolve active window for element grounding", exc_info=True)
        return None


def _default_read_elements(pid: int, window_id: int) -> list[tuple[Any, tuple[float, float, float, float] | None, Any]]:
    if host.windows():
        from . import windows_desktop
        return windows_desktop.read_elements(pid, window_id)
    if sys.platform != "darwin":
        return []
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.computer import backend as mac_backend

    return mac_backend().read_elements(pid, window_id)


def _default_inspect_element(element: Any) -> tuple[Any, tuple[float, float, float, float] | None] | None:
    if host.windows():
        from . import windows_desktop
        return windows_desktop.inspect_element(element)
    if sys.platform != "darwin" or element is None:
        return None
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.computer import backend as mac_backend

    return mac_backend().inspect_element(element)


def _format_prompt(window: WindowTarget, entries: list[ElementEntry], *, alone: bool = False) -> str:
    lines = [f'The picture shows only the window "{window.display_title}"; it lies behind others or on another Space.'
             ] if alone else []
    if entries:
        lines.append(f'Elements of "{window.display_title}":')
    for entry in entries:
        lines.append(f'{entry.ref} {entry.role} "{entry.label}" {entry.pixel_center[0]},{entry.pixel_center[1]}')
    return "\n".join(lines)


def _overlaps_any(px: int, py: int, entries: list[ElementEntry]) -> bool:
    for entry in entries:
        ex, ey, ew, eh = entry.pixel_frame
        if ex <= px <= ex + ew and ey <= py <= ey + eh:
            return True
    return False


@dataclass
class _WeakAxEntry:
    window_id: int
    bounds: tuple[float, float, float, float]
    title: str
    ax_count: int
    strikes: int
    cached_until: float


@dataclass
class _RefreshJob:
    frame_seq: int
    future: Future[ElementSnapshot | None]
    timed_out: threading.Event
    resolved_window: list[WindowTarget]


class SteppedWindows(Protocol):
    """What the executor knows of the windows its steps go to, which need not be in front."""

    @property
    def follows_windows(self) -> bool: ...

    def target_window(self, frame: Frame | None = None) -> WindowTarget | None: ...

    def window_now(self, window: WindowTarget) -> WindowTarget | None: ...


class ElementTracker:
    """Background UI element reader, stable numberer, OCR fallback, and pre-click verifier."""

    def __init__(
        self,
        *,
        target_app: str | None = None,
        refused: frozenset[str] | None = None,
        wait_budget_s: float | None = None,
        cooldown_s: float | None = None,
        weak_ax_ttl_s: float = DEFAULT_WEAK_AX_TTL_S,
        weak_ax_slow_s: float = DEFAULT_WEAK_AX_SLOW_S,
        weak_ax_strikes: int = DEFAULT_WEAK_AX_STRIKES,
        max_elements: int = MAX_ELEMENTS,
        ocr_threshold: int = OCR_FALLBACK_THRESHOLD,
        active_window_fn: Callable[[Frame | None, str | None], WindowTarget | None] | None = None,
        read_elements_fn: Callable[[int, int], list[tuple[Any, tuple[float, float, float, float] | None, Any]]] | None = None,
        inspect_element_fn: Callable[[Any], tuple[Any, tuple[float, float, float, float] | None] | None] | None = None,
        ocr_fn: Callable[[bytes, int, int], list[Any]] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.target_app = target_app
        self.refused: frozenset[str] = read_refused_apps() if refused is None else frozenset(refused)
        if wait_budget_s is None:
            wait_budget_s = WINDOWS_WAIT_BUDGET_S if host.windows() else DEFAULT_WAIT_BUDGET_S
        if cooldown_s is None:
            cooldown_s = WINDOWS_COOLDOWN_S if host.windows() else DEFAULT_COOLDOWN_S
        self.wait_budget_s = max(0.01, float(wait_budget_s))
        self.cooldown_s = max(0.0, float(cooldown_s))
        self.weak_ax_ttl_s = max(0.0, float(weak_ax_ttl_s))
        self.weak_ax_slow_s = max(0.0, float(weak_ax_slow_s))
        self.weak_ax_strikes = max(1, int(weak_ax_strikes))
        self.max_elements = max(1, int(max_elements))
        self.ocr_threshold = max(0, int(ocr_threshold))
        self._active_window_fn = active_window_fn or _default_active_window
        self._stepped: SteppedWindows | None = None
        self._own_window_fn = active_window_fn is None
        self._read_elements_fn = read_elements_fn or _default_read_elements
        self._inspect_element_fn = inspect_element_fn or _default_inspect_element
        self._ocr_fn = ocr_fn or ocr.recognize
        self._clock = clock or time.monotonic

        self._lock = threading.RLock()
        self._closed = False
        # The last list of each window. A number is given once in a session, so that one the model has read can fail,
        # but never name something else.
        self._snapshots: OrderedDict[tuple[int, int], ElementSnapshot] = OrderedDict()
        self._trees: dict[tuple[int, int], tree.Snapshot] = {}
        self._next_index = 1
        self._next_text = 1
        self._active_window_key: tuple[int, int] | None = None
        self._cooldowns: dict[str, float] = {}
        self._weak_ax: dict[tuple[int, int], _WeakAxEntry] = {}
        self._in_flight: dict[tuple[int, int] | None, _RefreshJob] = {}
        self._executor: ThreadPoolExecutor | None = None

    def follow(self, windows: SteppedWindows) -> None:
        """Read the window the steps go to, and check a control against its own window instead of the one in front."""
        if self._own_window_fn:
            self._stepped = windows

    @property
    def _snapshot(self) -> ElementSnapshot | None:
        return self._snapshots.get(self._active_window_key) if self._active_window_key is not None else None

    def _snapshot_of(self, ref: str) -> ElementSnapshot | None:
        with self._lock:
            return next((snap for snap in reversed(self._snapshots.values()) if ref in snap.by_ref), None)

    @property
    def snapshot(self) -> ElementSnapshot | None:
        with self._lock:
            return self._snapshot

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def close(self) -> None:
        with self._lock:
            self._closed = True
            jobs = list(self._in_flight.values())
            self._in_flight.clear()
            executor = self._executor
            self._executor = None
        for job in jobs:
            job.timed_out.set()
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)

    def _is_protected(self, window: WindowTarget) -> bool:
        if window.pid == os.getpid():
            return True
        return is_refused(window.bundle, window.app_name, refused=self.refused)

    def _is_in_cooldown(self, window: WindowTarget) -> bool:
        now = self._clock()
        with self._lock:
            until = self._cooldowns.get(window.cooldown_key, 0.0)
            if until > now:
                return True
            if until:
                self._cooldowns.pop(window.cooldown_key, None)
            return False

    def _mark_cooldown(self, window: WindowTarget) -> None:
        with self._lock:
            self._cooldowns[window.cooldown_key] = self._clock() + self.cooldown_s

    @staticmethod
    def _weak_ax_matches(entry: _WeakAxEntry, window: WindowTarget) -> bool:
        if entry.window_id != window.window_id:
            return False
        if entry.title != _clean_text(window.window_title):
            return False
        return (
            abs(window.bounds[2] - entry.bounds[2]) <= _WEAK_AX_SIZE_DELTA_PT
            and abs(window.bounds[3] - entry.bounds[3]) <= _WEAK_AX_SIZE_DELTA_PT
        )

    def _is_weak_ax_cached(self, window: WindowTarget) -> bool:
        if self.weak_ax_ttl_s <= 0:
            return False
        now = self._clock()
        win_key = window.key
        with self._lock:
            entry = self._weak_ax.get(win_key)
            if entry is None:
                return False
            if not self._weak_ax_matches(entry, window):
                self._weak_ax.pop(win_key, None)
                return False
            if entry.cached_until <= 0.0:
                return False
            if now >= entry.cached_until:
                self._weak_ax.pop(win_key, None)
                return False
            return True

    def _record_ax_density(self, window: WindowTarget, ax_count: int, elapsed_s: float) -> None:
        if self.weak_ax_ttl_s <= 0:
            return
        now = self._clock()
        win_key = window.key
        title = _clean_text(window.window_title)
        with self._lock:
            if ax_count >= self.ocr_threshold:
                self._weak_ax.pop(win_key, None)
                return
            prev = self._weak_ax.get(win_key)
            strikes = (
                prev.strikes + 1
                if prev is not None and self._weak_ax_matches(prev, window)
                else 1
            )
            activate = (
                elapsed_s >= self.weak_ax_slow_s
                or strikes >= self.weak_ax_strikes
            )
            self._weak_ax[win_key] = _WeakAxEntry(
                window_id=window.window_id,
                bounds=window.bounds,
                title=title,
                ax_count=ax_count,
                strikes=strikes,
                cached_until=(now + self.weak_ax_ttl_s) if activate else 0.0,
            )

    def _build_ocr_only_snapshot(self, window: WindowTarget, frame: Frame | None) -> ElementSnapshot | None:
        with self._lock:
            if self._closed or self._active_window_key != window.key:
                return None
            last = self._snapshots.get(window.key)
        entries: list[ElementEntry] = []
        if frame is not None and frame.jpeg:
            entries.extend(self._collect_ocr_entries(window, frame, existing=[], last=last))
        prompt_text = _format_prompt(window, entries, alone=frame is not None and frame.window is not None)
        snap = ElementSnapshot(
            window=window,
            frame_seq=frame.seq if frame is not None else 0,
            captured_at=self._clock(),
            entries=tuple(entries),
            by_ref={entry.ref: entry for entry in entries},
            prompt_text=prompt_text,
        )
        with self._lock:
            if self._closed or self._active_window_key != window.key:
                return None
            self._snapshots[window.key] = snap
            self._snapshots.move_to_end(window.key)
            while len(self._snapshots) > KEPT_WINDOWS:
                self._trees.pop(self._snapshots.popitem(last=False)[0], None)
        return snap

    def peek_entry(self, ref: str) -> ElementEntry | None:
        """Non-blocking lookup of the last known element entry."""
        norm = _normalize_ref(ref)
        snap = self._snapshot_of(norm)
        return snap.by_ref[norm] if snap is not None else None

    def peek_window(self, ref: str) -> WindowTarget | None:
        """The window ``ref`` was read in."""
        snap = self._snapshot_of(_normalize_ref(ref))
        return snap.window if snap is not None else None

    def _build_snapshot(
        self,
        window: WindowTarget,
        frame: Frame | None,
        *,
        clock_start: float | None = None,
        timed_out: threading.Event | None = None,
    ) -> ElementSnapshot | None:
        started = self._clock() if clock_start is None else clock_start
        try:
            raw_items = self._read_elements_fn(window.pid, window.window_id)
        except Exception:
            _log.debug("element tree read failed", exc_info=True)
            return None
        elapsed = self._clock() - started
        did_timeout = timed_out is not None and timed_out.is_set()
        if did_timeout or elapsed > self.wait_budget_s:
            self._mark_cooldown(window)
        if did_timeout:
            return None

        filtered: list[tuple[tree.Node, tuple[float, float, float, float], Any, str]] = []
        for node, rect, raw_el in raw_items or ():
            if node is None or rect is None:
                continue
            if not _is_interactive_node(node):
                continue
            label = _display_label(node)
            if not label:
                continue
            if not _rect_inside_window(rect, window.bounds):
                continue
            pframe, pcenter = _screen_frame_to_pixel_frame(rect, frame)
            if frame is not None and not (0 <= pcenter[0] <= frame.width and 0 <= pcenter[1] <= frame.height):
                continue
            filtered.append((node, rect, raw_el, label))

        filtered.sort(key=lambda item: (item[1][1], item[1][0]))
        filtered = filtered[: self.max_elements]

        with self._lock:
            if self._closed or self._active_window_key != window.key:
                return None
            before = self._trees.get(window.key)
            known = tree.Snapshot(keys=before.keys if before else [], indices=before.indices if before else [],
                                  next_index=self._next_index)
            last = self._snapshots.get(window.key)
            kept_nodes = [item[0] for item in filtered]
            self._next_index = tree.number(kept_nodes, known)
            for node, _rect, _element, label in filtered:
                # A button that has become another one is not the one the model read.
                was = last.by_ref.get(f"#{node.index}") if last is not None else None
                if was is not None and was.label != label and (node.label or node.placeholder):
                    node.index = self._next_index
                    self._next_index += 1
            new_tree_snapshot = tree.snapshot(kept_nodes, self._next_index)

        entries: list[ElementEntry] = []
        for node, rect, raw_el, label in filtered:
            pframe, pcenter = _screen_frame_to_pixel_frame(rect, frame)
            idx = int(node.index)
            entries.append(
                ElementEntry(
                    ref=f"#{idx}",
                    source="ax",
                    index=idx,
                    role=_short_role(str(getattr(node, "role", "") or "AXUnknown")),
                    raw_role=str(getattr(node, "role", "") or "AXUnknown"),
                    subrole=str(getattr(node, "subrole", "") or ""),
                    label=label,
                    screen_frame=rect,
                    pixel_center=pcenter,
                    pixel_frame=pframe,
                    ax_element=raw_el,
                )
            )

        ax_count = len(entries)
        self._record_ax_density(window, ax_count, elapsed)
        if ax_count < self.ocr_threshold and frame is not None and frame.jpeg:
            ocr_entries = self._collect_ocr_entries(window, frame, existing=entries, last=last)
            entries.extend(ocr_entries)

        prompt_text = _format_prompt(window, entries, alone=frame is not None and frame.window is not None)
        snap = ElementSnapshot(
            window=window,
            frame_seq=frame.seq if frame is not None else 0,
            captured_at=self._clock(),
            entries=tuple(entries),
            by_ref={entry.ref: entry for entry in entries},
            prompt_text=prompt_text,
        )
        with self._lock:
            if self._closed or self._active_window_key != window.key:
                return None
            self._trees[window.key] = new_tree_snapshot
            self._snapshots[window.key] = snap
            self._snapshots.move_to_end(window.key)
            while len(self._snapshots) > KEPT_WINDOWS:
                self._trees.pop(self._snapshots.popitem(last=False)[0], None)
        return snap

    def _collect_ocr_entries(
        self,
        window: WindowTarget,
        frame: Frame,
        *,
        existing: list[ElementEntry],
        last: ElementSnapshot | None = None,
    ) -> list[ElementEntry]:
        remaining = max(0, self.max_elements - len(existing))
        if remaining <= 0:
            return []
        try:
            boxes = list(self._ocr_fn(frame.jpeg, frame.width, frame.height) or [])
        except Exception:
            _log.debug("OCR element fallback failed", exc_info=True)
            return []

        candidates: list[tuple[str, tuple[float, float, float, float], tuple[int, int, int, int], tuple[int, int]]] = []
        for box in boxes:
            text = _clean_text(getattr(box, "text", ""))
            bw = float(getattr(box, "width", 0) or 0)
            bh = float(getattr(box, "height", 0) or 0)
            bl = float(getattr(box, "x", getattr(box, "left", 0)) or 0)
            bt = float(getattr(box, "y", getattr(box, "top", 0)) or 0)
            if not text or bw <= 0 or bh <= 0:
                continue
            srect = _pixel_frame_to_screen_frame(bl, bt, bw, bh, frame)
            if not _rect_inside_window(srect, window.bounds):
                continue
            pcx = int(round(bl + bw / 2.0))
            pcy = int(round(bt + bh / 2.0))
            if not (0 <= pcx <= frame.width and 0 <= pcy <= frame.height):
                continue
            if _overlaps_any(pcx, pcy, existing):
                continue
            pframe = (int(round(bl)), int(round(bt)), max(1, int(round(bw))), max(1, int(round(bh))))
            candidates.append((text, srect, pframe, (pcx, pcy)))

        candidates.sort(key=lambda item: (item[1][1], item[1][0]))
        out: list[ElementEntry] = []
        read = [entry for entry in last.entries if entry.source == "ocr"] if last is not None else []

        def apart(entry: ElementEntry, rect: tuple[float, float, float, float]) -> float:
            assert last is not None
            return max(abs((entry.screen_frame[axis] - last.window.bounds[axis]) - (rect[axis] - window.bounds[axis]))
                       for axis in (0, 1))

        for text, srect, pframe, pcenter in candidates[:remaining]:
            # A text keeps its number while it says the same at about the same place in its window.
            same = min((entry for entry in read if entry.label == text and apart(entry, srect) <= TEXT_MOVES_PT),
                       key=lambda entry: apart(entry, srect), default=None)
            if same is not None:
                read.remove(same)
                idx = same.index
            else:
                with self._lock:
                    idx, self._next_text = self._next_text, self._next_text + 1
            out.append(
                ElementEntry(
                    ref=f"T{idx}",
                    source="ocr",
                    index=idx,
                    role="text",
                    raw_role="OCRText",
                    subrole="",
                    label=text,
                    screen_frame=srect,
                    pixel_center=pcenter,
                    pixel_frame=pframe,
                    ax_element=None,
                )
            )
        return out

    def _run_refresh(self, frame: Frame, job: _RefreshJob) -> ElementSnapshot | None:
        clock_start = self._clock()
        try:
            window = self._stepped.target_window(frame) if self._stepped is not None else None
            if window is None and frame.window is None:
                window = self._active_window_fn(frame, self.target_app)
        except Exception:
            _log.debug("failed to resolve active window for element grounding", exc_info=True)
            window = None
        if window is not None:
            job.resolved_window.append(window)
        if window is None or self._is_protected(window):
            with self._lock:
                self._active_window_key = None
            return None

        if job.timed_out.is_set() or (self._clock() - clock_start) > self.wait_budget_s:
            self._mark_cooldown(window)
            with self._lock:
                self._active_window_key = window.key
            return None

        if self._is_in_cooldown(window):
            with self._lock:
                self._active_window_key = window.key
            return None

        with self._lock:
            if self._closed:
                return None
            self._active_window_key = window.key
            if self._snapshot is not None and self._snapshot.frame_seq == frame.seq:
                return self._snapshot

        if self._is_weak_ax_cached(window):
            return self._build_ocr_only_snapshot(window, frame)

        return self._build_snapshot(
            window,
            frame,
            clock_start=clock_start,
            timed_out=job.timed_out,
        )

    def _start_refresh(self, frame: Frame | None) -> _RefreshJob | None:
        if frame is None:
            return None
        win_key: tuple[int, int] | None = frame.window.key if frame.window is not None else None
        with self._lock:
            if self._closed:
                return None
            existing = self._in_flight.get(win_key)
            if existing is not None and not existing.future.done():
                if existing.frame_seq == frame.seq:
                    return existing
                return None
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=4,
                    thread_name_prefix="live-control-elements",
                )
            fut: Future[ElementSnapshot | None] = Future()
            job = _RefreshJob(
                frame_seq=frame.seq,
                future=fut,
                timed_out=threading.Event(),
                resolved_window=[],
            )
            self._in_flight[win_key] = job
            executor = self._executor

        def _worker() -> None:
            try:
                snap = self._run_refresh(frame, job)
                if not fut.done():
                    fut.set_result(snap)
            except Exception as exc:
                if not fut.done():
                    fut.set_exception(exc)
            finally:
                with self._lock:
                    if self._in_flight.get(win_key) is job:
                        self._in_flight.pop(win_key, None)

        try:
            executor.submit(_worker)
        except RuntimeError:
            with self._lock:
                if self._in_flight.get(win_key) is job:
                    self._in_flight.pop(win_key, None)
            return None
        return job

    def request_refresh(self, frame: Frame | None) -> Future[ElementSnapshot | None] | None:
        """Schedule a background refresh for ``frame`` if allowed and not in cooldown."""
        job = self._start_refresh(frame)
        return job.future if job is not None else None

    def get_prompt_elements(self, frame: Frame | None, *, timeout_s: float | None = None) -> str | None:
        """Return formatted element lines for ``frame`` within the wait budget, else ``None``."""
        if frame is None:
            return None
        budget = self.wait_budget_s if timeout_s is None else max(0.0, float(timeout_s))
        with self._lock:
            if self._closed:
                return None
            if self._snapshot is not None and self._snapshot.frame_seq == frame.seq:
                return self._snapshot.prompt_text or None

        job = self._start_refresh(frame)
        if job is None:
            return None
        try:
            snap = job.future.result(timeout=budget)
        except FutureTimeout:
            job.timed_out.set()
            if job.resolved_window:
                self._mark_cooldown(job.resolved_window[0])
            return None
        except Exception:
            _log.debug("element snapshot failed", exc_info=True)
            return None
        if snap is None or not snap.prompt_text:
            return None
        return snap.prompt_text

    async def aget_prompt_elements(self, frame: Frame | None, *, timeout_s: float | None = None) -> str | None:
        """Async wrapper that waits at most ``timeout_s`` (default 150 ms) off the event loop."""
        return await asyncio.to_thread(self.get_prompt_elements, frame, timeout_s=timeout_s)

    def resolve_ref(self, ref: str, frame: Frame | None = None) -> ResolvedTarget:
        """Re-read and verify ``ref`` right before dispatching an action.

        - Immediately rejects with ``target_changed`` if the ref is unknown, or if
          its window is closed (where steps go to a window that need not be in
          front) or no longer in front (elsewhere).
        - For AX ``#N`` refs, re-reads the element's live position, role, and
          label; returns the updated position if moved, and rejects with
          ``target_changed`` if disappeared/renamed/role-changed.
        - For OCR ``TN`` refs, verifies the window has not changed (and re-runs
          OCR if a newer frame arrived) before returning the live position.
        """
        norm = _normalize_ref(ref)
        if not norm:
            return ResolvedTarget(ok=False, ref=str(ref), error="target_changed")

        snap = self._snapshot_of(norm)
        if snap is None:
            return ResolvedTarget(ok=False, ref=norm, error="target_changed")
        followed = self._stepped is not None and self._stepped.follows_windows
        try:
            current_win = (self._stepped.window_now(snap.window) if followed and self._stepped is not None
                           else self._active_window_fn(frame, self.target_app))
        except Exception:
            _log.debug("window lookup failed during pre-click verification", exc_info=True)
            current_win = None
        if current_win is None:
            return ResolvedTarget(ok=False, ref=norm, error="target_changed")
        if self._is_protected(current_win):
            return ResolvedTarget(ok=False, ref=norm, error="protected_target_window")
        if current_win.key != snap.window.key:
            return ResolvedTarget(ok=False, ref=norm, error="target_changed")
        entry = snap.by_ref[norm]

        if entry.source == "ax":
            try:
                inspected = self._inspect_element_fn(entry.ax_element)
            except Exception:
                _log.debug("element inspection failed during pre-click verification", exc_info=True)
                return ResolvedTarget(ok=False, ref=norm, error="target_changed")
            if inspected is None:
                return ResolvedTarget(ok=False, ref=norm, error="target_changed")
            live_node, live_frame = inspected
            if live_node is None:
                return ResolvedTarget(ok=False, ref=norm, error="target_changed")
            if live_frame is None or live_frame[2] <= 0 or live_frame[3] <= 0:
                return ResolvedTarget(ok=False, ref=norm, error="target_changed")
            if not _rect_inside_window(live_frame, current_win.bounds):
                return ResolvedTarget(ok=False, ref=norm, error="target_changed")
            live_role = _short_role(str(getattr(live_node, "role", "") or "AXUnknown"))
            live_label = _display_label(live_node)
            if live_role != entry.role or live_label != entry.label:
                return ResolvedTarget(ok=False, ref=norm, error="target_changed")
            cx = live_frame[0] + live_frame[2] / 2.0
            cy = live_frame[1] + live_frame[3] / 2.0
            return ResolvedTarget(
                ok=True,
                ref=norm,
                screen_point=(cx, cy),
                screen_frame=live_frame,
                entry=entry,
                pid=current_win.pid,
                window_id=current_win.window_id,
                label=live_label,
                role=live_role,
                window=current_win if followed else None,
            )

        # OCR target (T1, T2, ...)
        if frame is not None and (frame.window.key != current_win.key if frame.window is not None
                                  else followed and current_win.covered):
            # Its text cannot be read on this picture, which does not show it.
            return ResolvedTarget(ok=False, ref=norm, error="target_changed")
        target_frame = entry.screen_frame
        if frame is not None and frame.jpeg and frame.seq != snap.frame_seq:
            try:
                boxes = list(self._ocr_fn(frame.jpeg, frame.width, frame.height) or [])
            except Exception:
                _log.debug("OCR re-read failed during pre-click verification", exc_info=True)
                boxes = []
            prev_cx = entry.screen_frame[0] + entry.screen_frame[2] / 2.0
            prev_cy = entry.screen_frame[1] + entry.screen_frame[3] / 2.0
            best_rect: tuple[float, float, float, float] | None = None
            best_dist = float("inf")
            for box in boxes:
                if _clean_text(getattr(box, "text", "")) != entry.label:
                    continue
                bw = float(getattr(box, "width", 0) or 0)
                bh = float(getattr(box, "height", 0) or 0)
                if bw <= 0 or bh <= 0:
                    continue
                srect = _pixel_frame_to_screen_frame(
                    float(getattr(box, "x", getattr(box, "left", 0)) or 0),
                    float(getattr(box, "y", getattr(box, "top", 0)) or 0),
                    bw,
                    bh,
                    frame,
                )
                if not _rect_inside_window(srect, current_win.bounds):
                    continue
                bcx = srect[0] + srect[2] / 2.0
                bcy = srect[1] + srect[3] / 2.0
                dist = (bcx - prev_cx) ** 2 + (bcy - prev_cy) ** 2
                if dist < best_dist:
                    best_dist = dist
                    best_rect = srect
            if best_rect is None:
                return ResolvedTarget(ok=False, ref=norm, error="target_changed")
            target_frame = best_rect

        cx = target_frame[0] + target_frame[2] / 2.0
        cy = target_frame[1] + target_frame[3] / 2.0
        return ResolvedTarget(
            ok=True,
            ref=norm,
            screen_point=(cx, cy),
            screen_frame=target_frame,
            entry=entry,
            pid=current_win.pid,
            window_id=current_win.window_id,
            label=entry.label,
            role=entry.role,
            window=current_win if followed else None,
        )


def _normalize_ref(ref: str) -> str:
    raw = str(ref or "").strip()
    if re.fullmatch(r"#[0-9]+", raw):
        return raw
    if re.fullmatch(r"[Tt][1-9][0-9]*", raw):
        return "T" + raw[1:]
    return ""


__all__ = [
    "DEFAULT_COOLDOWN_S",
    "DEFAULT_WAIT_BUDGET_S",
    "DEFAULT_WEAK_AX_SLOW_S",
    "DEFAULT_WEAK_AX_STRIKES",
    "DEFAULT_WEAK_AX_TTL_S",
    "MAX_ELEMENTS",
    "OCR_FALLBACK_THRESHOLD",
    "ElementEntry",
    "ElementSnapshot",
    "ElementTracker",
    "ResolvedTarget",
    "WindowTarget",
    "mac_window",
]
