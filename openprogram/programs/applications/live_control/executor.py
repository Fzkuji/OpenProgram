"""Mode-scoped command executor (dry-run, background, drive) for Live Control."""
from __future__ import annotations

import asyncio
from contextlib import ExitStack, nullcontext
from copy import copy
from dataclasses import dataclass, field
import logging
import os
import subprocess
import threading
import time
from typing import Any, Awaitable, Callable, Literal

from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.base import (
    ComputerUseError,
    NotDispatched,
    own_windows_operable,
)
from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.protected_bundles import (
    is_refused,
)
from openprogram.programs.tools.computer_use.computer_use.desktop.macos.screen import _DOCK_LAYER, MacScreen, Owner
from openprogram.programs.tools.computer_use.computer_use.routing import locks

from . import file_items, host, overlay, own_page
from .commands import MUTATING, Command, CoordinateSpace, to_frame_pixels
from .elements import ElementTracker, ResolvedTarget, WindowTarget, _default_active_window, mac_window
from .frames import Frame, crop_jpeg
from .killswitch import LIVE_CONTROL_EVENT_TAG
from .macos_capture import read_refused_apps
from .pages import Pages
from .programs import Program, ProgramRules

_log = logging.getLogger(__name__)

InputMode = Literal["dry-run", "background", "drive"]
LOCK_WAIT_SECONDS = 3.0
# How long an app that is opened may take to show its window or to come to the front, and one that starts first.
OPEN_SECONDS = 5.0
START_SECONDS = 20.0
# A key or a button that is held stays down between steps. It is let go this long after the last step, and at the
# latest this long after it was pressed: a model that forgot it would change what the user types and clicks.
HOLD_IDLE_SECONDS = 30.0
HOLD_LONGEST_SECONDS = 300.0
# With the real mouse, a step waits until the user's hand has been off the mouse and the keyboard for this long, and
# the user is told of it when that takes longer.
HAND_REST_SECONDS = 1.0
HAND_TOLD_SECONDS = 2.0
_USER_ACTED_ERROR = "user_acted: the user has just used the mouse or the keyboard; nothing was sent. Look at the screen now and go on"
_USER_TOOK_ERROR = ("user_acted: the user took the mouse or the keyboard during this step, so it may be done in part. "
                    "Look at the screen now and go on")
# How long after a step a window that its app opens is taken as opened by it.
OPENED_BY_STEP_SECONDS = 5.0
# How far a window may have moved since the picture the step was read from.
MOVED_PT = 3.0
_SCREEN_BUSY_ERROR = "screen_busy: another agent is operating this; nothing was sent"


class _Stopped(Exception):
    """Pause, stop or a mode change came while the step waited; nothing was sent."""


_MENU_ROLES = frozenset({"AXMenuItem", "AXMenuBarItem"})
_MODIFIER_FLAGS: dict[str, int] = {
    "shift": 0x20000,
    "ctrl": 0x40000,
    "opt": 0x80000,
    "cmd": 0x100000,
}


@dataclass
class ExecResult:
    ok: bool
    via: str
    error: str | None = None
    cursor: tuple[float, float] | None = None
    annotation: dict[str, Any] | None = None
    spoken: str | None = None
    done_summary: str | None = None
    inspect_rect: tuple[int, int, int, int] | None = None
    inspect_jpeg: bytes | None = None
    observed: dict[str, Any] = field(default_factory=dict)
    needs_drive: bool = False


def _norm_key(key: str) -> str:
    return {
        "cmd": "super",
        "ctrl": "control",
        "opt": "alt",
        "return": "Return",
        "escape": "Escape",
        "page_up": "Page_Up",
        "page_down": "Page_Down",
    }.get(key, key)


def _chord_string(keys: list[str]) -> str:
    return "+".join(_norm_key(k) for k in keys)


def _cg_module():
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.frameworks import _Frameworks

    _, _, cg, _ = _Frameworks.get()
    return cg


def _is_protected_bundle(
    bundle: str,
    pid: int | None = None,
    name: str = "",
    *,
    refused: frozenset[str] = frozenset(),
) -> bool:
    if pid is not None and pid == os.getpid():
        return True
    return is_refused(bundle, name, refused=refused)


def _associated_pids_for_app(comp: Any, app: Any, pid: int) -> tuple[int, ...]:
    """Return ``(pid, *helper_pids)`` safely, falling back to ``(pid,)`` when unavailable or mocked."""
    assoc = getattr(comp, "associated_pids", None)
    if callable(assoc):
        raw = assoc(app)
        if isinstance(raw, (list, tuple, set)) and raw:
            return tuple(int(p) for p in raw)
    return (pid,)


def _select_target_window_row(
    rows: list[dict[str, Any]],
    pid: int,
    cursor: tuple[float, float] | None,
    *,
    pids: set[int] | frozenset[int] | tuple[int, ...] | None = None,
    require_onscreen: bool = False,
) -> dict[str, Any] | None:
    """The topmost ordinary window of ``pid`` (or ``pids``) for keys, the one containing ``cursor`` first."""
    target_pids = set(pids) if pids is not None else {pid}
    ordinary: list[dict[str, Any]] = []
    small: list[dict[str, Any]] = []
    for row in rows:
        if int(row.get("kCGWindowOwnerPID", -1)) not in target_pids:
            continue
        if int(row.get("kCGWindowLayer", 0) or 0) != 0:
            continue
        if float(row.get("kCGWindowAlpha", 1) or 0) <= 0:
            continue
        if require_onscreen and "kCGWindowIsOnscreen" in row and not row.get("kCGWindowIsOnscreen"):
            continue
        bounds = row.get("kCGWindowBounds") or {}
        bw = float(bounds.get("Width", 0) or 0)
        bh = float(bounds.get("Height", 0) or 0)
        if bw <= 1 or bh <= 1:
            continue
        if bw >= 80 and bh >= 60:
            ordinary.append(row)
        else:
            small.append(row)
    candidates = ordinary or small
    if not candidates:
        return None
    if cursor is not None:
        cx, cy = cursor
        for row in candidates:
            bounds = row.get("kCGWindowBounds") or {}
            bx, by = float(bounds.get("X", 0) or 0), float(bounds.get("Y", 0) or 0)
            bw, bh = float(bounds.get("Width", 0) or 0), float(bounds.get("Height", 0) or 0)
            if bx <= cx < bx + bw and by <= cy < by + bh:
                return row
    return candidates[0]


def _ordinary_windows(
    rows: list[dict[str, Any]],
    pid: int,
    *,
    pids: set[int] | frozenset[int] | tuple[int, ...] | None = None,
) -> list[dict[str, Any]]:
    """For status and foreground verification, ignore menu strips and small floating hints."""
    return [row for row in rows if _select_target_window_row([row], pid, None, pids=pids) is not None
            and float(row["kCGWindowBounds"]["Width"]) >= 80 and float(row["kCGWindowBounds"]["Height"]) >= 60]


def _row_at(rows: list[dict[str, Any]], pid: int, point: tuple[float, float], among: tuple[int, ...] = (),
            ) -> dict[str, Any] | None:
    """What of ``pid`` lies at ``point``, at any layer: a window, a menu, the Dock; only one of ``among`` if given."""
    for row in rows:
        bounds = row.get("kCGWindowBounds") or {}
        left, top = float(bounds.get("X", 0) or 0), float(bounds.get("Y", 0) or 0)
        if (int(row.get("kCGWindowOwnerPID", -1)) == pid and float(row.get("kCGWindowAlpha", 1) or 0) > 0
                and left <= point[0] < left + float(bounds.get("Width", 0) or 0)
                and top <= point[1] < top + float(bounds.get("Height", 0) or 0)
                and (not among or int(row.get("kCGWindowNumber", 0) or 0) in among)):
            return row
    return None


class _MainWindow(Owner):
    """OpenProgram where the step goes to its main window, which is operated like any program's."""

    own = False


class LiveExecutor:
    """Executes parsed Live Control commands in ``dry-run``, ``background``, or ``drive`` mode."""

    def __init__(
        self,
        *,
        mode: InputMode = "dry-run",
        target_app: str | None = None,
        drive_consent: bool = False,
        space: CoordinateSpace = "pixels",
        on_cue: Callable[[str, tuple[float, float], str, overlay.Placement | None], None] | None = None,
        on_annotation: Callable[[dict[str, Any]], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        refused: frozenset[str] | None = None,
        elements: ElementTracker | None = None,
    ) -> None:
        if mode == "drive" and not drive_consent:
            raise ValueError("drive mode requires explicit drive_consent=True")
        self.mode: InputMode = mode
        self.target_app = target_app
        self.drive_consent = drive_consent
        self.space: CoordinateSpace = space
        self.on_cue = on_cue
        self.on_annotation = on_annotation
        self._should_stop: Callable[[], bool] = should_stop or (lambda: False)
        self.refused: frozenset[str] = read_refused_apps() if refused is None else frozenset(refused)
        self.elements: ElementTracker | None = elements
        self.held: set[str] = set()
        self._held_lock_guard = threading.Lock()
        self._held_stack: ExitStack | None = None
        self._epoch: int = 0
        self.app_available: Callable[[frozenset[str]], bool] | None = None
        self.take_over: Callable[[frozenset[str]], list[str]] | None = None
        self._paused_tasks: set[str] = set()
        self._paused_guard = threading.Lock()
        # The hold limit: when the first of ``held`` went down, when the last step ended, how many steps are being
        # sent, the pending check, and what the limit let go of, until the model has been told.
        self._held_since = 0.0
        self._last_step = 0.0
        self._sending = 0
        self._hold_check: asyncio.TimerHandle | None = None
        self.let_go = ""
        # Set by the session: which programs may not be operated, what the user is told, and for how
        # long the mouse and the keyboard have not been used.
        self.programs: ProgramRules | None = None
        # The pages of OpenProgram's own browser; None where the session has none.
        self.pages: Pages | None = None
        self.on_notice: Callable[[str, str], None] | None = None
        self.quiet_seconds: Callable[[], float] = lambda: float("inf")
        self.acted_seconds: Callable[[], float] = lambda: float("inf")
        # The real mouse is shared with the user: whether a step waits for their hand, and whether one was cut short
        # by it.
        self.yielding = False
        self._gave_way = False
        # Returns while a window shows the session; a step is not sent before.
        self.watched: Callable[[], Awaitable[Any]] | None = None
        self._open_screen()
        # The window the steps go to, with the windows its app had when it was chosen; the capture and the list of
        # controls ask for it from their own threads.
        self._target: tuple[int, int, frozenset[int]] | None = None
        self._target_guard = threading.RLock()
        if elements is not None:
            elements.follow(self)
        self._last_pid: int | None = None
        # Capture can follow a replacement window. Direct keys only follow an explicit selection.
        self._key_window: tuple[int, int] | None = None
        self._last_window_id: int | None = None
        self._last_cursor: tuple[float, float] | None = None
        # The app the user worked in at the last step, and whether a new instruction has come since.
        self._used_pid: int | None = None
        self._new_task = False

    def _open_screen(self) -> None:
        self._screen = MacScreen(event_tag=LIVE_CONTROL_EVENT_TAG)
        self._screen._cg_provider = lambda: _cg_module()

    def _notice(self, code: str, app: str = "") -> None:
        if self.on_notice is not None:
            self.on_notice(code, app)

    def _program_for(self, cmd: Command, frame: Frame | None, cursor: tuple[float, float] | None) -> Program | None:
        """The program a step would operate, for the rules of the user; None to let the step
        itself say why it is refused."""
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos.screen import backend as screen_backend

        if cmd.verb == "open":
            return self._program_named(str(cmd.args["app"]))
        screen = screen_backend()
        if self.target_app:
            return Program(0, self.target_app, self.target_app)
        owner = None
        if "ref" in cmd.args:
            window = self.elements.peek_window(str(cmd.args["ref"])) if self.elements is not None else None
            if window is None or self._is_protected(window.bundle, window.pid, window.app_name):
                return None
            return Program(window.pid, window.app_name or window.bundle, f"pid:{window.pid}", (window.bundle,))
        if cursor is not None and frame is not None and frame.window is not None:
            owner = self._owner_of(screen, frame.window.pid)
        elif cursor is not None:
            owner = self._owner_at(screen, cursor)
        elif self.mode != "drive" and (last := self._app_before(screen)) is not None and hasattr(screen, "_owner"):
            owner = screen._owner(last)
        elif self.mode != "drive" and (found := self._window_in_use(screen)) is not None:
            owner = found[0]
        else:
            owner = screen.front()
        if owner is None or self._is_protected(owner.bundle, owner.pid, owner.name):
            return None
        if owner.own and (cursor is not None or self.mode == "drive" and not self._keys_go_to_main_window(owner)):
            return None
        return Program(owner.pid, owner.name or owner.bundle, f"pid:{owner.pid}", (owner.bundle,))

    def _program_named(self, name: str) -> Program | None:
        """The app ``open`` names, running or not; None when there is none or it must not be operated."""
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos.computer import backend as mac_backend

        info = mac_backend().app_info(name)
        if not info["installed"] or info["refused"] or self._is_protected(info["bundle_id"], None, info["name"]):
            return None
        return Program(0, info["name"], name, (info["bundle_id"],))

    def task_over(self) -> None:
        """The work is done: the next keys go to the app of the last step only while the user has not left it."""
        self._new_task = True

    def give_way(self) -> bool:
        """The user has taken the mouse or the keyboard: end the step that is being sent and let go of what is held.
        The steps after it wait for the hand to rest. Called for each movement, so it does this once."""
        if self.mode != "drive" or self._gave_way or not (self.held or self._sending):
            return False
        self._gave_way = True
        self.release_all()
        return True

    async def _hand_rests(self) -> bool:
        """Wait until the user's hand is off the mouse and the keyboard. False: the session or the step has ended."""
        if self.quiet_seconds() >= HAND_REST_SECONDS:
            return True
        epoch, begun, told = self._epoch, time.monotonic(), False
        self.yielding = True
        try:
            while self.mode == "drive" and (left := HAND_REST_SECONDS - self.quiet_seconds()) > 0:
                if self._should_stop() or self._epoch != epoch:
                    return False
                if not told and time.monotonic() - begun >= HAND_TOLD_SECONDS:
                    told = True
                    self._notice("user_active")
                await asyncio.sleep(min(0.1, left))
            return not self._should_stop() and self._epoch == epoch
        finally:
            self.yielding = False
            if told:
                self._notice("")

    def bind_direct_keys(self, cmd: Command) -> bool:
        """Bind this parsed voice command before asynchronous permission and app lock waits."""
        if not self.programs:
            return False
        if self.mode == "drive":
            return True
        if self.mode != "background":
            return False
        with self._target_guard:
            if self._key_window is None:
                return bool(self.target_app)
            if self._new_task or not self._target or self._target[:2] != self._key_window:
                return False
            cmd.args["_key_window"] = self._key_window
            return True

    def bind_visible_keys(self, cmd: Command, frame: Frame) -> bool:
        """Bind the first shortcut of a request to the visible foreground window before waiting for input."""
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos.screen import backend

        if not self.programs or self.mode != "background" or frame.window or self.target_app:
            return False
        if not self.follows_windows:  # Windows resolves its active window and checks it again at dispatch.
            return True
        screen = backend()
        with self._target_guard:
            if self._key_window is not None and not self._new_task:
                return False  # the previous selected window closed
            found, front = self._window_in_use(screen), screen.front()
            if not found or not front or front.pid != found[0].pid:
                return False
            owner, wid = found
            if not wid or self._is_protected(owner.bundle, owner.pid, owner.name):
                return False
            self._note_app(screen, owner.pid, wid)
            cmd.args["_key_window"] = owner.pid, wid
            cmd.args["_front_key"] = True
            return True

    def _app_before(self, screen: Any) -> int | None:
        """The app of the last step, which keys go on to; None once it has ended or the user has gone to another."""
        with self._target_guard:
            if self._last_pid is not None and hasattr(screen, "_owner"):
                owner = screen._owner(self._last_pid)
                ended = not owner.bundle and not owner.name
                if ended or self._new_task and (
                        found := self._window_in_use(screen)) is not None and found[0].pid != self._used_pid:
                    self._last_pid = self._last_cursor = self._target = None
            self._new_task = False
            return self._last_pid

    def _keys_unclear(self, screen: Any, frame: Frame | None) -> str:
        """Why the first keys of an instruction are not sent: the picture is of what the user looks at, and the work
        before was in another app behind it. Either can be meant, and the model knows which."""
        with self._target_guard:
            if not self._new_task or self._last_pid is None or frame is None or frame.window is not None:
                return ""
            found, before = self._window_in_use(screen), screen._owner(self._last_pid)
            if found is None or found[0].pid in (self._last_pid, None) or found[0].pid != self._used_pid or not (
                    before.name or before.bundle):
                return ""
            return (f"target_unclear: the picture shows {found[0].name}, and the last step was in {before.name}; "
                    "open or click the one that is meant, then send the keys")

    def _note_app(self, screen: Any, pid: int, window_id: int = 0) -> None:
        """A step goes to ``pid``: to its window ``window_id``, or to no window of its own."""
        with self._target_guard:
            self._last_pid, self._new_task = pid, False
            self._key_window = (pid, window_id) if window_id and self.follows_windows else None
            found = self._window_in_use(screen) if hasattr(screen, "_owner") else None
            self._used_pid = found[0].pid if found is not None else None
            if window_id and self.follows_windows:
                if self._target is None or self._target[:2] != (pid, window_id):
                    self._target = pid, window_id, self._known_windows(pid)
            elif self._target is not None and self._target[0] != pid:
                self._target = None

    def _note_step(self, screen: Any, comp: Any, pid: int, window_id: int) -> None:
        """A background step goes to ``window_id`` of ``pid``, or with 0 to a menu, the Dock or an icon of it."""
        with self._target_guard:
            before = self._target[1] if self._target is not None and self._target[0] == pid else 0
            if not window_id or window_id != before:
                shown = self._windows_of(pid)
                if window_id and (listed := comp.window_ids(pid)) and window_id not in listed:
                    # A sheet belongs to the window it lies on.
                    window_id = next((one for one in shown if one in listed), window_id)
                window_id = window_id or before or next(iter(shown), 0)
            if window_id:
                self._note_app(screen, pid, window_id)
            else:
                # The Dock or an icon in the menu bar takes no keys: they go to the window in use.
                self._last_pid = self._last_cursor = self._target = None
                self._new_task = False

    @staticmethod
    def _windows_of(pid: int, *, all_spaces: bool = False) -> list[int]:
        """The ordinary windows of ``pid`` (and its helper processes) in stacking order, without small hints."""
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos import processes as mac_procs
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos.frameworks import _frameworks

        _, _, cg, _ = _frameworks()
        option = cg.kCGWindowListOptionAll if all_spaces else cg.kCGWindowListOptionOnScreenOnly
        rows = cg.CGWindowListCopyWindowInfo(option, cg.kCGNullWindowID) or []
        pids = set(mac_procs.associated_pids_for_pid(pid)) or {pid}
        return [int(row.get("kCGWindowNumber", 0) or 0) for row in _ordinary_windows(rows, pid, pids=pids)]

    @classmethod
    def _known_windows(cls, pid: int) -> frozenset[int]:
        """The windows ``pid`` has now, on every Space: none of them was opened by the steps that follow."""
        # The window server already has the IDs. Resolving offscreen Accessibility
        # elements here could hold both the application lock and the capture guard.
        return frozenset(cls._windows_of(pid, all_spaces=True))

    @property
    def follows_windows(self) -> bool:
        """Whether steps go to a window that need not be in front."""
        return self.mode == "background"

    def target_window(self, frame: Frame | None = None) -> WindowTarget | None:
        """The window the steps go to, for the picture and the list of controls; None: the one in front, which is what
        the user looks at when a new instruction comes. For a ``frame`` of one window it is that window."""
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos.computer import backend as mac_backend

        if not self.follows_windows:
            return None
        if frame is not None and frame.window is not None:
            return self.window_now(frame.window)
        with self._target_guard:
            if self._new_task or self._target is None:
                chosen = _default_active_window(frame, self.target_app) if self.target_app else None
                if chosen is None:
                    return None
                self._target = *chosen.key, self._known_windows(chosen.pid)
            pid, window_id, known = self._target
            if new := [one for one in self._windows_of(pid) if one not in known]:
                # A menu or a sheet belongs to the window it was opened in; a window of its own takes the work over.
                listed = mac_backend().window_ids(pid)
                if opened := [one for one in new if one in listed]:
                    if self._sending or time.monotonic() - self._last_step < OPENED_BY_STEP_SECONDS:
                        window_id = opened[0]
                    self._target = pid, window_id, known | set(opened)
            window = mac_window(pid, window_id)
            if window is None and (left := self._windows_of(pid)):
                # It was closed: the work goes on in the app's next one.
                self._target = pid, left[0], self._known_windows(pid)
                window = mac_window(pid, left[0])
            if window is None or self._is_protected(window.bundle, pid, window.app_name):
                self._target = None
                return None
            return window

    def window_now(self, window: WindowTarget) -> WindowTarget | None:
        """A window that was seen before, as it is now; None once it is closed."""
        return mac_window(window.pid, window.window_id)

    def _shown_window(self, frame: Frame | None) -> WindowTarget | None:
        """The window ``frame`` shows alone, as it is now; None for a picture of the display."""
        if frame is None or frame.window is None:
            return None
        now, then = self.window_now(frame.window), frame.window
        if now is None or max(abs(now.bounds[axis] - then.bounds[axis]) for axis in range(4)) > MOVED_PT:
            raise NotDispatched("target_changed: this window was moved or closed after the picture; look again")
        return now

    @staticmethod
    def _owner_of(screen: Any, pid: int) -> Any:
        """The program of a window; OpenProgram's main window is one like any other."""
        owner = screen._owner(pid)
        return _MainWindow(owner.pid, owner.bundle, owner.name) if owner.own else owner

    def _owner_at(self, screen: Any, point: tuple[float, float]) -> Any:
        """The app a step at ``point`` reaches. OpenProgram's main window is an app's like any other. Its bar is
        not: a background step is sent to an app, so it reaches what the pictures show below the bar; the real
        mouse stops at the bar."""
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos.frameworks import _frameworks
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos.screen import hit_row

        owner = screen.owner_at(point)
        if owner is None or not owner.own or not hasattr(screen, "_owner"):
            return owner

        def own(pid: int) -> bool:
            return screen._owner(pid).own

        def over_the_screen(row: dict[str, Any]) -> bool:
            return int(row.get("kCGWindowLayer", 0) or 0) != 0 and own(int(row.get("kCGWindowOwnerPID", -1)))

        _, _, cg, _ = _frameworks()
        rows = cg.CGWindowListCopyWindowInfo(cg.kCGWindowListOptionOnScreenOnly, cg.kCGNullWindowID) or []
        row = hit_row((row for row in rows if self.mode == "drive" or not over_the_screen(row)), point, own=own)
        if row is None or over_the_screen(row):
            return owner
        return self._owner_of(screen, int(row.get("kCGWindowOwnerPID", -1)))

    def _window_in_use(self, screen: Any) -> tuple[Any, int] | None:
        """``(owner, window id)`` of the window the user works in: the first one below OpenProgram's own."""
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos.frameworks import _frameworks

        _, _, cg, _ = _frameworks()
        for row in cg.CGWindowListCopyWindowInfo(cg.kCGWindowListOptionOnScreenOnly, cg.kCGNullWindowID) or []:
            pid = int(row.get("kCGWindowOwnerPID", -1))
            if _select_target_window_row([row], pid, None) is None:
                continue
            owner = screen._owner(pid)
            if not owner.own and not own_page.mac_page_titled(
                    pid, str(row.get("kCGWindowName") or ""), owner.bundle, owner.name):
                return owner, int(row.get("kCGWindowNumber", 0) or 0)
        return None

    def _occupied(self, program: Program) -> bool:
        return self.app_available is not None and not self.app_available(program.aliases)

    def claim_input(self, program: Program) -> None:
        """Only a resolved, allowed input target can displace a task. Observations never call this."""
        if self.take_over is not None:  # Even a previously paused task can have a pending action.
            paused = self.take_over(program.aliases)
            with self._paused_guard:
                self._paused_tasks.update(paused)

    def take_paused_tasks(self) -> list[str]:
        with self._paused_guard:
            taken = sorted(self._paused_tasks)
            self._paused_tasks.clear()
            return taken

    async def _program_refused(self, cmd: Command, frame: Frame | None, epoch: int,
                               cursor: tuple[float, float] | None) -> ExecResult | None:
        """The refusal of a step in a program that a rule of the user does not allow."""
        if self.programs is None or cmd.verb not in MUTATING or cmd.verb == "release":
            return None
        places = [cursor]
        if cmd.verb == "drag":
            # What is dragged can be let go in another program.
            places.append(self._map_point(cmd.args["x2"], cmd.args["y2"], frame))
        for place in places:
            refused = await self._place_refused(cmd, frame, place, epoch)
            if refused is not None:
                return refused
        return None

    async def _place_refused(self, cmd: Command, frame: Frame | None,
                             cursor: tuple[float, float] | None, epoch: int) -> ExecResult | None:

        try:
            program = await asyncio.to_thread(self._program_for, cmd, frame, cursor)
        except ComputerUseError:
            return None  # the step meets the same obstacle and says so
        if program is None or self.programs is None:
            return None
        if await asyncio.to_thread(self.programs.allowed, program):
            if self._epoch != epoch or self._should_stop():
                return ExecResult(ok=False, via="none", error="interrupted before dispatch")
            self.claim_input(program)
            if self._occupied(program):
                return ExecResult(ok=False, via="busy", cursor=cursor, error="application in use by another task")
            return None
        self._notice("not_allowed", program.name)
        return ExecResult(ok=False, via="permission", cursor=cursor, error=(
            f"refused: a permission rule of the user does not allow operating {program.name}"))

    def _drive_screen(self, probe: Any) -> MacScreen:
        screen = self._screen
        if not isinstance(probe, MacScreen):
            lock = getattr(probe, "_lock", None)
            if lock is not None:
                screen._lock = lock
            ptr = getattr(probe, "pointer", None)
            screen._pointer_provider = ptr if callable(ptr) else None
        else:
            screen._pointer_provider = None
        screen._cg_provider = lambda: _cg_module()
        return screen

    def _hold(
        self,
        wanted: locks.Locks,
        *,
        epoch: int | None = None,
        mode: InputMode | None = None,
    ):
        def cancelled() -> None:
            if self._should_stop():
                raise _Stopped()
            if epoch is not None and self._epoch != epoch:
                raise _Stopped()
            if mode is not None and self.mode != mode:
                raise _Stopped()

        return locks.held(wanted, cancelled=cancelled, seconds=LOCK_WAIT_SECONDS)

    @staticmethod
    def _app_lock_key(comp: Any, pid: int) -> str:
        resolve = getattr(comp, "app_key", None)
        if callable(resolve):
            try:
                key = str(resolve(f"pid:{pid}") or "").strip().lower()
                if key:
                    return key
            except Exception as exc:
                _log.debug("app_key lookup failed (%s); falling back to pid", type(exc).__name__)
        return f"pid:{pid}"

    @staticmethod
    def _uses_clipboard(cmd: Command, held: set[str]) -> bool:
        if cmd.verb != "press":
            return False
        raw_keys = [str(k).strip().lower() for k in (cmd.args.get("keys") or ())]
        all_keys = {
            "cmd" if k in ("cmd", "command", "super") else k
            for k in (*raw_keys, *(h.lower() for h in held if h != "mouse"))
        }
        return "cmd" in all_keys and bool(all_keys & {"c", "x", "v"})

    def _drop_held_lock_if_idle(self) -> None:
        stack: ExitStack | None = None
        with self._held_lock_guard:
            if not self.held:
                stack = self._held_stack
                self._held_stack = None
        if stack is not None:
            stack.close()

    def set_mode(self, mode: InputMode, *, drive_consent: bool | None = None) -> None:
        if drive_consent is not None:
            self.drive_consent = drive_consent
        if mode == "drive" and not self.drive_consent:
            raise ValueError("drive mode requires explicit drive_consent=True")
        self.release_all()
        self.mode = mode

    def _held_modifier_flags(self) -> int:
        flags = 0
        for key in self.held:
            flags |= _MODIFIER_FLAGS.get(key, 0)
        return flags

    def _map_point(self, x: float, y: float, frame: Frame | None) -> tuple[float, float]:
        if frame is None:
            return float(x), float(y)
        px, py = to_frame_pixels(x, y, frame.width, frame.height, self.space)
        return frame.to_screen_point(px, py)

    def _scroll_deltas(self, cmd: Command, frame: Frame | None) -> tuple[float, float]:
        dx, dy = float(cmd.args["dx"]), float(cmd.args["dy"])
        if frame is not None:
            return to_frame_pixels(dx, dy, frame.width, frame.height, self.space)
        return dx, dy

    def _emit_cue(self, app_name: str, point: tuple[float, float], action: str,
                  window_id: int | None = None, rows: list[dict] | None = None) -> None:
        if self.on_cue is not None:
            self.on_cue(app_name, point, action, overlay.locate(point, window_id, rows))

    def _resolve_ref_target(self, ref: str, frame: Frame | None) -> ResolvedTarget:
        if self.elements is None:
            return ResolvedTarget(ok=False, ref=str(ref), error="target_changed")
        return self.elements.resolve_ref(ref, frame)

    def _publish_annotation(self, ann: dict[str, Any], frame: Frame | None = None,
                            resolved: ResolvedTarget | None = None) -> None:
        if self.on_annotation is None:
            return
        window = resolved.window if resolved else frame.window if frame else None
        if window:
            # Coordinates came from this picture or the freshly resolved
            # control, even if the window moved before the overlay was drawn.
            ann = {**ann, "window_id": window.window_id, "window_origin": window.bounds[:2]}
        elif resolved and resolved.window_id:
            ann = {**ann, "window_id": resolved.window_id}
        self.on_annotation(ann)

    def _make_ref_annotation(self, cmd: Command, resolved: ResolvedTarget) -> dict[str, Any]:
        assert resolved.screen_point is not None
        if resolved.screen_frame is not None and resolved.screen_frame[2] > 0 and resolved.screen_frame[3] > 0:
            x, y, w, h = resolved.screen_frame
        else:
            x, y = resolved.screen_point
            w, h = 0.0, 0.0
        ann = {
            "x": x,
            "y": y,
            "width": w,
            "height": h,
            "label": str(cmd.args.get("label") or "")[:160],
            "kind": "box" if w > 0 and h > 0 else "pin",
            "at": time.time(),
            "ref": resolved.ref,
        }
        self._publish_annotation(ann, resolved=resolved)
        return ann

    def _scale_dims(self, w: float, h: float, frame: Frame | None) -> tuple[float, float]:
        if frame is not None and (w or h):
            px_w, px_h = to_frame_pixels(w, h, frame.width, frame.height, self.space)
            scale = frame.scale if frame.scale > 0 else 1.0
            return px_w / scale, px_h / scale
        return w, h

    def _frame_center(self, frame: Frame | None) -> tuple[float, float]:
        if frame is not None:
            return frame.to_screen_point(frame.width / 2.0, frame.height / 2.0)
        return 640.0, 400.0

    def _make_overlay(self, cmd: Command, frame: Frame | None, resolved: ResolvedTarget | None = None) -> dict[str, Any]:
        args = cmd.args
        op = str(args.get("op") or "upsert")
        payload: dict[str, Any] = {"op": op, "persistent": True, "at": time.time()}
        if "id" in args:
            payload["id"] = str(args["id"])
        if op in ("clear", "remove"):
            if self.on_annotation is not None:
                self.on_annotation(payload)
            return payload

        if "kind" in args:
            payload["kind"] = str(args["kind"])
        if resolved is not None and resolved.screen_point is not None:
            if resolved.screen_frame is not None and resolved.screen_frame[2] > 0 and resolved.screen_frame[3] > 0:
                rx, ry, rw, rh = resolved.screen_frame
                if payload.get("kind") == "circle":
                    rad = max(16.0, max(rw, rh) / 2.0 + 8.0)
                    payload.update({"x": rx + rw / 2.0, "y": ry + rh / 2.0, "width": rad * 2.0, "height": rad * 2.0})
                else:
                    payload.update({"x": rx, "y": ry, "width": rw, "height": rh})
            else:
                payload.update({"x": resolved.screen_point[0], "y": resolved.screen_point[1]})
            payload["ref"] = resolved.ref
        else:
            if args.get("center"):
                cx, cy = self._frame_center(frame)
                payload["x"] = cx
                payload["y"] = cy
                payload["anchor"] = "center"
            elif "x" in args and "y" in args:
                px, py = self._map_point(float(args["x"]), float(args["y"]), frame)
                payload["x"] = px
                payload["y"] = py
            elif "x" in args:
                px, _ = self._map_point(float(args["x"]), 0.0, frame)
                payload["x"] = px
            elif "y" in args:
                _, py = self._map_point(0.0, float(args["y"]), frame)
                payload["y"] = py

            if "x2" in args and "y2" in args:
                px2, py2 = self._map_point(float(args["x2"]), float(args["y2"]), frame)
                payload["x2"] = px2
                payload["y2"] = py2

            if "r" in args:
                rw, _ = self._scale_dims(float(args["r"]) * 2.0, 0.0, frame)
                payload["width"] = max(16.0, rw)
                payload["height"] = max(16.0, rw)
            else:
                if "w" in args or "h" in args:
                    sw, sh = self._scale_dims(float(args.get("w") or 0.0), float(args.get("h") or 0.0), frame)
                    if "w" in args:
                        payload["width"] = max(0.0, sw)
                    if "h" in args:
                        payload["height"] = max(0.0, sh)

        for key in ("text", "label", "title", "color", "bg", "fontSize", "weight", "opacity", "scale"):
            if key in args and args[key] is not None:
                payload[key] = args[key]

        self._publish_annotation(payload, frame, resolved)
        return payload

    def _make_annotation(self, cmd: Command, frame: Frame | None) -> dict[str, Any]:
        pt = self._map_point(float(cmd.args["x"]), float(cmd.args["y"]), frame)
        w = float(cmd.args.get("w") or 0)
        h = float(cmd.args.get("h") or 0)
        if frame is not None and (w or h):
            px_w, px_h = to_frame_pixels(w, h, frame.width, frame.height, self.space)
            scale = frame.scale if frame.scale > 0 else 1.0
            w, h = px_w / scale, px_h / scale
        ann = {
            "x": pt[0],
            "y": pt[1],
            "width": w,
            "height": h,
            "label": str(cmd.args.get("label") or "")[:160],
            "kind": "box" if w > 0 and h > 0 else "pin",
            "at": time.time(),
        }
        self._publish_annotation(ann, frame)
        return ann

    def interrupt_pending(self) -> None:
        """Invalidate unsent input. A step already being dispatched keeps its locks."""
        with self._held_lock_guard:
            self._epoch += 1

    def release_all(self) -> None:
        """Abort active HID loops, release all depressed inputs, and drop held locks without blocking."""
        self.let_go = ""
        with self._held_lock_guard:
            self._epoch += 1
            self.held.clear()
            held_stack = self._held_stack
            self._held_stack = None

        try:
            self._screen.release_all()
        finally:
            if held_stack is not None:
                held_stack.close()

    def _check_holds(self) -> None:
        """Let go of what is held once its time is over; otherwise look again when it will be."""
        if self._hold_check is not None:
            self._hold_check.cancel()
            self._hold_check = None
        if not self.held:
            return
        wait = min(self._last_step + HOLD_IDLE_SECONDS, self._held_since + HOLD_LONGEST_SECONDS) - time.monotonic()
        if self._sending or wait > 0:
            # A step that is being sent ends first.
            self._hold_check = asyncio.get_running_loop().call_later(max(wait, 0.5), self._check_holds)
            return
        held = ", ".join(sorted(self.held))
        self.release_all()
        self.let_go = held
        if self.mode != "dry-run":
            self._notice("hold_ended", held)

    def _hold_ended(self) -> ExecResult:
        """Tell the model once that the keys it means to use with a step are up."""
        let_go, self.let_go = self.let_go, ""
        return ExecResult(ok=False, via="hold", error=(
            f"hold_ended: {let_go} was held for too long and has been let go; nothing was sent. Hold it again if this "
            "step needs it"))

    async def execute(self, cmd: Command, frame: Frame | None) -> ExecResult:
        """Carry out one command; a key or a button it leaves held is let go after a time."""
        if cmd.verb in ("hold", "release"):
            self.let_go = ""
        elif cmd.verb in MUTATING and self.let_go:
            return self._hold_ended()
        shared = self.mode == "drive" and cmd.verb in MUTATING and cmd.verb not in ("page", "release")
        if shared:
            begun = time.monotonic()
            if not await self._hand_rests():
                return ExecResult(ok=False, via="hid", error="stopped")
            # A press or a key of theirs may have changed what this step was meant for; a movement has not.
            changed = self.acted_seconds() < HAND_REST_SECONDS + (time.monotonic() - begun)
            if self._gave_way or changed:
                self._gave_way = False
                return ExecResult(ok=False, via="hid", error=_USER_ACTED_ERROR)
        held_before = bool(self.held)
        try:
            with own_windows_operable():
                res = await self._execute(cmd, frame)
            if shared and self._gave_way and not self._should_stop():
                self._gave_way = False
                return ExecResult(ok=False, via=res.via, error=_USER_TOOK_ERROR, cursor=res.cursor)
            return res
        finally:
            self._last_step = time.monotonic()
            if not held_before:
                self._held_since = self._last_step
            self._check_holds()

    async def _execute(self, cmd: Command, frame: Frame | None) -> ExecResult:
        pending = self._epoch
        verb = cmd.verb
        if verb == "wait":
            await asyncio.sleep(cmd.args["ms"] / 1000.0)
            return ExecResult(ok=True, via="wait")
        if verb == "say":
            return ExecResult(ok=True, via="say", spoken=cmd.args["text"])
        if verb == "note":
            return ExecResult(ok=True, via="note", observed={"note": cmd.args["text"]})
        if verb == "done":
            return ExecResult(ok=True, via="done", done_summary=cmd.args["text"])
        if verb == "annotate":
            if "ref" in cmd.args:
                resolved = await asyncio.to_thread(self._resolve_ref_target, str(cmd.args["ref"]), frame)
                if not resolved.ok or resolved.screen_point is None:
                    return ExecResult(ok=False, via="annotate", error=resolved.error or "target_changed")
                ann = self._make_ref_annotation(cmd, resolved)
                return ExecResult(ok=True, via="annotate", cursor=resolved.screen_point, annotation=ann)
            ann = self._make_annotation(cmd, frame)
            return ExecResult(ok=True, via="annotate", cursor=(ann["x"], ann["y"]), annotation=ann)
        if verb == "overlay":
            resolved = None
            if "ref" in cmd.args:
                resolved = await asyncio.to_thread(self._resolve_ref_target, str(cmd.args["ref"]), frame)
                if not resolved.ok or resolved.screen_point is None:
                    return ExecResult(ok=False, via="overlay", error=resolved.error or "target_changed")
            ann = self._make_overlay(cmd, frame, resolved=resolved)
            pt = (float(ann["x"]), float(ann["y"])) if "x" in ann and "y" in ann else None
            return ExecResult(ok=True, via="overlay", cursor=pt, annotation=ann)
        if verb == "inspect":
            if frame is None:
                return ExecResult(ok=False, via="none", error="no_frame")
            x, y = to_frame_pixels(cmd.args["x"], cmd.args["y"], frame.width, frame.height, self.space)
            w, h = to_frame_pixels(cmd.args["w"], cmd.args["h"], frame.width, frame.height, self.space)
            ix = max(0, min(max(0, frame.width - 1), int(round(x))))
            iy = max(0, min(max(0, frame.height - 1), int(round(y))))
            iw = max(1, min(max(1, frame.width - ix), int(round(w))))
            ih = max(1, min(max(1, frame.height - iy), int(round(h))))
            rect = (ix, iy, iw, ih)
            cropped = crop_jpeg(frame.jpeg, rect) or frame.jpeg
            return ExecResult(ok=True, via="inspect", inspect_rect=rect, inspect_jpeg=cropped)

        if verb == "page":
            return await self._page(cmd)

        cursor: tuple[float, float] | None = None
        if "x" in cmd.args and "y" in cmd.args:
            cursor = self._map_point(cmd.args["x"], cmd.args["y"], frame)
        elif "x1" in cmd.args and "y1" in cmd.args:
            cursor = self._map_point(cmd.args["x1"], cmd.args["y1"], frame)

        if cursor is not None:
            self._last_cursor = cursor
            if self.mode == "dry-run" or host.windows():
                self._emit_cue(self.target_app or "Desktop", cursor, verb,
                               frame.window.window_id if frame and frame.window else 0)

        if self.mode == "dry-run":
            if "ref" in cmd.args:
                resolved = await asyncio.to_thread(self._resolve_ref_target, str(cmd.args["ref"]), frame)
                if not resolved.ok or resolved.screen_point is None:
                    return ExecResult(ok=False, via="dry-run", error=resolved.error or "target_changed")
                cursor = resolved.screen_point
                self._last_cursor = cursor
                self._emit_cue(self.target_app or "Desktop", cursor, verb, resolved.window_id)
                return ExecResult(
                    ok=True,
                    via="dry-run",
                    cursor=cursor,
                    observed={"ref": resolved.ref, "label": resolved.label},
                )
            if verb == "hold":
                self.held.add(str(cmd.args["key"]))
            elif verb == "release":
                if cmd.args["key"] == "all":
                    self.held.clear()
                else:
                    self.held.discard(str(cmd.args["key"]))
            return ExecResult(ok=True, via="dry-run", cursor=cursor)

        if self.watched is not None:
            await self.watched()
        if self.mode == "drive" and verb == "hold" and cmd.args["key"] == "mouse" and cursor is None:
            # The button goes down where the pointer is, so that place is the one to check.
            cursor = await asyncio.to_thread(self._pointer)
        refused = await self._program_refused(cmd, frame, pending, cursor)
        if refused is not None:
            return refused
        if self.let_go:
            return self._hold_ended()
        self._sending += 1
        try:
            run = self._exec_open if verb == "open" else (
                self._exec_drive if self.mode == "drive" else self._exec_background)
            def dispatch():
                if self._should_stop() or self._epoch != pending:
                    return ExecResult(ok=False, via="none", error="interrupted before dispatch")
                return run(cmd, frame, cursor, pending)

            return await asyncio.to_thread(dispatch)
        finally:
            self._sending -= 1

    async def _page(self, cmd: Command) -> ExecResult:
        """A step in a page of OpenProgram's own browser, which needs neither the screen nor the mouse."""
        if self.mode == "dry-run":
            return ExecResult(ok=True, via="dry-run")
        if self.pages is None:
            return ExecResult(ok=False, via="page", error="the built-in browser is not available here")
        pending, original = self._epoch, self.pages
        if self.watched is not None:
            await self.watched()
        # Pages holds only scalar cursor state. Never publish the tab or pagination of a discarded result.
        pages = copy(original)

        def interrupted():
            return (self._should_stop() or self._epoch != pending or original is not self.pages
                    or pages.conversation != original.conversation)

        def dispatch():
            return None if interrupted() else pages.run(cmd)

        done = await asyncio.to_thread(dispatch)
        if done is None or interrupted():
            return ExecResult(ok=False, via="page", error="stopped")
        self.pages = pages
        # An error can carry the page as it is now; its first line says what went wrong.
        return ExecResult(ok=done.ok, via="page", error=None if done.ok else done.text.split("\n", 1)[0][:500],
                          observed={"page": done.text})

    def _pointer(self) -> tuple[float, float]:
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos.screen import backend as screen_backend
        return self._drive_screen(screen_backend()).pointer()

    def _is_protected(self, bundle: str, pid: int | None = None, name: str = "") -> bool:
        return _is_protected_bundle(bundle, pid, name, refused=self.refused)

    def _check_safe_target(self, screen: Any, point: tuple[float, float] | None, *,
                           keys: bool = False, key_pid: int | None = None) -> str | None:
        """Why a step at ``point`` must not be sent, or None."""
        del keys, key_pid
        if point is not None:
            owner = self._owner_at(screen, point)
            if owner is not None and not owner.own and self._is_protected(owner.bundle, owner.pid, owner.name):
                self._notice("protected", owner.label)
                return f"refused: target application {owner.label} is protected"
            if owner is not None and owner.own:
                self._notice("covered", owner.label)
                return ("covered: the Live Control bar lies over this point; use another place or the keyboard, or "
                        "ask the user to move it aside")
        return None

    def _refuse_front(self, probe: Any) -> str | None:
        """Why keys must not go to the window in front, or None."""
        front = probe.front()
        if front is None:
            return None
        if front.own:
            return None if self._keys_go_to_main_window(front) else "protected_target_window"
        if self._is_protected(front.bundle, front.pid, front.name):
            return self._protected(front.label)
        return None

    @staticmethod
    def _keys_go_to_main_window(front: Any) -> bool:
        """Whether OpenProgram's main window has the keyboard, and not its bar, where the user types."""
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos.frameworks import _frameworks

        _, ax, _, _ = _frameworks()
        program = ax.AXUIElementCreateApplication(front.pid)
        ax.AXUIElementSetMessagingTimeout(program, own_page.ADDRESS_SECONDS)
        code, window = ax.AXUIElementCopyAttributeValue(program, "AXFocusedWindow", None)
        if code != 0 or window is None:
            return False
        # Only a window with a title bar has this button; the bar and the hints have none.
        code, button = ax.AXUIElementCopyAttributeValue(window, "AXCloseButton", None)
        return code == 0 and button is not None

    def _protected(self, app: str) -> str:
        """The error of a step for a protected app, which the user is told of too."""
        self._notice("protected", app)
        return "protected_target_window"

    def _exec_open(self, cmd: Command, _frame: Frame | None, cursor: tuple[float, float] | None,
                   epoch: int | None = None) -> ExecResult:
        """Open an app. Only Drive mode or explicit show_app changes focus."""
        from openprogram.host._platform import front
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos.computer import backend as mac_backend
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos.frameworks import _frameworks, _screen_locked
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos.screen import backend as screen_backend
        from openprogram.runtime.permissions.refusal import Refused

        mode, name = self.mode, str(cmd.args["app"])
        show = bool(cmd.args.get("foreground"))
        foreground = mode == "drive" or show
        expected = cmd.args.get("expected_pid")
        if epoch is None:
            epoch = self._epoch
        via, screen = "hid" if mode == "drive" else "ax+pid", screen_backend()
        machine = locks.machine_key("local")
        with self._held_lock_guard:
            already_held = self._held_stack is not None

        def locate_window(pid: int, pids: tuple[int, ...]) -> tuple[int, int, bool]:
            """``(window_id, owner_pid, on_current_desktop)`` across ``pid`` and its helper processes."""
            _, _, cg, _ = _frameworks()
            rows = list(cg.CGWindowListCopyWindowInfo(cg.kCGWindowListOptionOnScreenOnly, cg.kCGNullWindowID) or [])
            ordinary = _ordinary_windows(rows, pid, pids=pids)
            if show:
                for row in ordinary:
                    bounds = row["kCGWindowBounds"]
                    rect = ((bounds["X"], bounds["Y"]), (bounds["Width"], bounds["Height"]))
                    error, _, count = cg.CGGetDisplaysWithRect(rect, 1, None, None)
                    if not error and count:
                        return int(row.get("kCGWindowNumber", 0) or 0), int(row.get("kCGWindowOwnerPID", pid)), True
                return 0, pid, False
            row = _select_target_window_row(rows, pid, None, pids=pids, require_onscreen=True)
            if row is not None:
                return int(row.get("kCGWindowNumber", 0) or 0), int(row.get("kCGWindowOwnerPID", pid)), bool(ordinary)
            for candidate_pid in pids:
                elsewhere = next(iter(comp.windows_elsewhere(candidate_pid)), None)
                if elsewhere is not None:
                    return (
                        int(elsewhere.get("kCGWindowNumber", 0) or 0),
                        int(elsewhere.get("kCGWindowOwnerPID", candidate_pid)),
                        False,
                    )
            return 0, pid, False

        def active(pids: tuple[int, ...]) -> bool:
            owner = screen.front()
            return owner is not None and owner.pid in pids

        def ready(pid: int, pids: tuple[int, ...]) -> bool:
            if foreground:
                return active(pids) and (not show or locate_window(pid, pids)[0] > 0)
            return locate_window(pid, pids)[0] > 0

        def go_on() -> None:
            if self._should_stop() or self._epoch != epoch or self.mode != mode:
                raise _Stopped()
            if show and _screen_locked():
                raise NotDispatched("cannot show an app on a locked screen")

        def bring(*app: str) -> None:
            go_on()
            subprocess.run(["/usr/bin/open", *([] if foreground else ["-g"]), *app],
                           check=False, capture_output=True, timeout=20)

        def wait(reached: Callable[[], Any], seconds: float) -> bool:
            deadline = time.monotonic() + seconds
            while not reached():
                go_on()
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.025)
            return True

        try:
            comp = mac_backend()
            if show and (self.target_app or self.programs is None or already_held):
                raise NotDispatched("foreground app control unavailable")
            wanted = locks.Locks(exclusive=(machine,)) if foreground else locks.Locks(
                shared=(machine,), exclusive=(locks.application_key("local", comp.app_key(name) or name.lower()),))
            with nullcontext() if already_held else self._hold(wanted, epoch=epoch, mode=mode):
                info = comp.app_info(name)
                if info["refused"] or self._is_protected(info["bundle_id"], None, info["name"]):
                    return ExecResult(ok=False, via=via, error=self._protected(info["name"]), cursor=cursor)
                self._check_named(name, info)
                go_on()
                # What the app driver starts is kept out of the front for a while, so for the front it is started here.
                if show and (not info["installed"] or expected and not info["running"]):
                    raise NotDispatched("application unavailable or changed")
                starts = foreground and info["installed"] and not info["running"]
                if starts:
                    bring("-b", info["bundle_id"])
                    if not wait(lambda: comp.app_key(info["bundle_id"]), START_SECONDS):
                        return ExecResult(ok=False, via=via, error=f"open_failed: {info['name']} did not start",
                                          cursor=cursor)
                app = comp.resolve_app(info["bundle_id"] if starts else name, launch=not starts and not show)
                pid, bundle = int(app.processIdentifier()), str(app.bundleIdentifier() or "")
                pids = _associated_pids_for_app(comp, app, pid)
                label = str(app.localizedName() or "") or name
                if show:
                    if (expected and expected != pid) or bundle != info["bundle_id"]:
                        raise NotDispatched("application process changed")
                    if self._is_protected(bundle, pid, label):
                        raise NotDispatched(self._protected(label))
                    program = Program(pid, label, f"pid:{pid}", (bundle,))
                    if self._occupied(program) or not self.programs.allowed(program):
                        raise NotDispatched("application unavailable or refused")
                    go_on()
                    if not starts and not ready(pid, pids):
                        # Activate the existing window by PID. Reopen a hidden or minimized app by bundle.
                        desktop = front.desktop()
                        found_wid, found_owner, _ = locate_window(pid, pids)
                        if found_wid and desktop is not None:
                            go_on()
                            desktop.activate(pid)
                            if found_owner != pid and callable(getattr(desktop, "raise_window", None)):
                                try:
                                    desktop.raise_window(found_owner, found_wid)
                                except Exception:
                                    _log.debug("raise_window failed owner=%s wid=%s", found_owner, found_wid, exc_info=True)
                            if found_owner != pid and not active(pids):
                                try:
                                    desktop.activate(found_owner)
                                except Exception:
                                    _log.debug("activate failed owner=%s", found_owner, exc_info=True)
                        elif bundle:
                            bring("-b", bundle)
                elif not starts and (mode == "drive" or not ready(pid, pids)):
                    # A running app without a window opens one when it is opened again.
                    bring(*(["-b", bundle] if bundle else ["-a", label]))
                if not wait(lambda: ready(pid, _associated_pids_for_app(comp, app, pid)), START_SECONDS if starts else OPEN_SECONDS):
                    if show:
                        return ExecResult(ok=False, via=via, error=f"could not verify a visible foreground window for {label}")
                    error = (f"open_failed: {label} did not come to the front" if mode == "drive"
                             else f"no_target_window: {label} is open but shows no window here")
                    return ExecResult(ok=False, via=via, error=error, cursor=cursor, needs_drive=mode != "drive")
                go_on()
                pids = _associated_pids_for_app(comp, app, pid)
                window, owner_pid, here = locate_window(pid, pids) if show or mode != "drive" else (0, pid, None)
                observed = {"pid": owner_pid if window else pid, "app": label, "active": active(pids)}
                if here is not None:
                    observed["current_desktop_window"] = here
                if show:
                    if not window or not observed["active"]:
                        raise NotDispatched("foreground window changed")
                    observed["visible"] = True
                target_pid = owner_pid if window else pid
                if not show and mode == "background" and window and here and not observed["active"]:
                    self._maybe_unocclude_blank(comp, pid, target_pid, window, pids, go_on, observed)
                self._note_app(screen, target_pid, window if mode != "drive" else 0)
                self._last_cursor = None
                return ExecResult(ok=True, via=via, cursor=cursor, observed=observed)
        except locks.Busy:
            return ExecResult(ok=False, via=via, error=_SCREEN_BUSY_ERROR, cursor=cursor)
        except _Stopped:
            return ExecResult(ok=False, via=via, error="stopped", cursor=cursor)
        except (ComputerUseError, Refused, OSError, subprocess.SubprocessError) as exc:
            return ExecResult(ok=False, via=via, error=str(exc), cursor=cursor)

    def _maybe_unocclude_blank(
        self,
        comp: Any,
        app_pid: int,
        owner_pid: int,
        window_id: int,
        pids: tuple[int, ...],
        go_on: Callable[[], None],
        observed: dict[str, Any],
    ) -> None:
        """If an occluded background window captures solid black/blank, raise/activate it so it repaints."""
        capture_fn = getattr(comp, "capture_window", None)
        if not callable(capture_fn):
            return
        try:
            from openprogram.programs.tools.computer_use.computer_use.desktop.macos.frameworks import _frameworks

            from .macos_capture import BlankCaptureError, is_blank_frame, unocclude_blank_window, window_is_occluded

            _, _, cg, _ = _frameworks()
            rows = list(cg.CGWindowListCopyWindowInfo(cg.kCGWindowListOptionOnScreenOnly, cg.kCGNullWindowID) or [])
            row = next((r for r in rows if int(r.get("kCGWindowNumber", 0) or 0) == window_id), None)
            raw = (row or {}).get("kCGWindowBounds") or {}
            bounds = (
                float(raw.get("X", 0) or 0),
                float(raw.get("Y", 0) or 0),
                float(raw.get("Width", 0) or 0),
                float(raw.get("Height", 0) or 0),
            )
            if bounds[2] < 1 or bounds[3] < 1 or not window_is_occluded(window_id, bounds, rows=rows):
                return
            png, _scale = capture_fn(owner_pid, bounds, window_id=window_id)
            if not png or not is_blank_frame(png):
                return
            launcher = tuple(dict.fromkeys(p for p in (app_pid, *pids) if p > 0 and p != owner_pid))
            try:
                _png, _s, activated = unocclude_blank_window(
                    capture=lambda: capture_fn(owner_pid, bounds, window_id=window_id),
                    window_id=window_id,
                    pid=owner_pid,
                    bounds=bounds,
                    comp=comp,
                    launcher_pids=launcher,
                    check=go_on,
                )
                observed["unoccluded_for_paint"] = True
                if activated:
                    observed["active"] = True
            except BlankCaptureError as exc:
                observed["blank_capture"] = str(exc)
        except (_Stopped, NotDispatched):
            raise
        except Exception:
            _log.debug("blank-occluded check skipped for window %s", window_id, exc_info=True)

    def _check_named(self, name: str, info: dict[str, Any]) -> None:
        """Nothing is started that was not asked about, whatever kept the question from being put."""
        program = Program(0, info["name"], name, (info["bundle_id"],))
        if self._occupied(program):
            raise NotDispatched("another live task owns this app")
        if self.programs is not None and not self.programs.allowed(program):
            raise NotDispatched(f"refused: a permission rule of the user does not allow operating {info['name']}")

    def _exec_drive(self, cmd: Command, frame: Frame | None, cursor: tuple[float, float] | None,
                    start_epoch: int) -> ExecResult:
        from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform import keys as keymap
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos.screen import backend as screen_backend

        verb = cmd.verb
        if verb == "release" and str(cmd.args["key"]) == "all":
            self.release_all()
            return ExecResult(ok=True, via="hid", cursor=cursor)

        with self._held_lock_guard:
            already_held = self._held_stack is not None
        wanted = locks.Locks(exclusive=(locks.machine_key("local"),))

        try:
            if verb == "hold":
                new_stack: ExitStack | None = None
                transferred = False
                if not already_held:
                    new_stack = ExitStack()
                    new_stack.enter_context(self._hold(wanted, epoch=start_epoch, mode="drive"))
                try:
                    if self._should_stop() or self._epoch != start_epoch or self.mode != "drive":
                        raise _Stopped()
                    probe = screen_backend()
                    if cursor is None and (err := self._refuse_front(probe)):
                        return ExecResult(ok=False, via="hid", error=err, cursor=cursor)
                    key = str(cmd.args["key"])
                    if err := self._check_safe_target(probe, cursor, keys=key != "mouse"):
                        return ExecResult(ok=False, via="hid", error=err, cursor=cursor)

                    driver = self._drive_screen(probe)
                    if key == "mouse":
                        btn = str(cmd.args.get("button") or "left")
                        pt = cursor or driver.pointer()
                        driver.mouse_down(pt, btn)
                    else:
                        driver.hold(key)
                    with self._held_lock_guard:
                        aborted = self._epoch != start_epoch or self._should_stop()
                        if not aborted:
                            self.held.add(key)
                            if new_stack is not None:
                                self._held_stack = new_stack
                                transferred = True
                    if aborted:
                        driver.release_all()
                        return ExecResult(ok=False, via="hid", error="stopped", cursor=cursor)
                    return ExecResult(ok=True, via="hid", cursor=cursor)
                finally:
                    if new_stack is not None and not transferred:
                        new_stack.close()

            lock_ctx = nullcontext() if already_held else self._hold(wanted, epoch=start_epoch, mode="drive")
            with lock_ctx:
                if self._should_stop() or self._epoch != start_epoch or self.mode != "drive":
                    raise _Stopped()
                if "ref" in cmd.args:
                    resolved = self._resolve_ref_target(str(cmd.args["ref"]), frame)
                    if not resolved.ok or resolved.screen_point is None:
                        return ExecResult(ok=False, via="hid", error=resolved.error or "target_changed")
                    cursor = resolved.screen_point
                    self._last_cursor = cursor
                elif cursor is not None and (shown := self._shown_window(frame)) is not None and shown.covered:
                    # A picture from before the real mouse: what it shows is not what lies there.
                    return ExecResult(ok=False, via="hid", error="target_changed", cursor=cursor)
                probe = screen_backend()
                if cursor is None and verb != "release" and frame is not None and frame.window is not None and (
                        (front := self._window_in_use(probe)) is None or front[0].pid != frame.window.pid):
                    # The same for keys: they go to the program in front, and the picture shows another.
                    return ExecResult(ok=False, via="hid", error="target_changed", cursor=cursor)
                # A key or a button that is down goes up whatever is in front now.
                if verb != "release":
                    if cursor is None and (err := self._refuse_front(probe)):
                        return ExecResult(ok=False, via="hid", error=err, cursor=cursor)
                    if err := self._check_safe_target(probe, cursor, keys=verb in ("type", "press")):
                        return ExecResult(ok=False, via="hid", error=err, cursor=cursor)

                driver = self._drive_screen(probe)
                if verb != "release" and (self._should_stop() or self._epoch != start_epoch or self.mode != "drive"):
                    raise _Stopped()
                if cursor is not None and verb in ("click", "double", "move", "scroll", "drag"):
                    self._emit_cue(self.target_app or "Desktop", cursor, verb)
                if verb == "move":
                    assert cursor is not None
                    driver.move(cursor)
                elif verb in ("click", "double"):
                    assert cursor is not None
                    button = "left" if verb == "double" else str(cmd.args["button"])
                    count = 2 if verb == "double" else int(cmd.args["count"])
                    driver.click(cursor, button, count)
                elif verb == "drag":
                    start = self._map_point(cmd.args["x1"], cmd.args["y1"], frame)
                    end = self._map_point(cmd.args["x2"], cmd.args["y2"], frame)
                    if err := self._check_safe_target(probe, end):
                        return ExecResult(ok=False, via="hid", error=err, cursor=start)
                    driver.drag(start, end, 0.25)
                    cursor = self._last_cursor = end
                    self._emit_cue(self.target_app or "Desktop", end, verb)
                elif verb == "scroll":
                    assert cursor is not None
                    dx_val, dy_val = self._scroll_deltas(cmd, frame)
                    direction, pixels = "", 0.0
                    if abs(dy_val) >= abs(dx_val) and dy_val != 0:
                        direction, pixels = ("down" if dy_val > 0 else "up"), abs(dy_val)
                    elif dx_val != 0:
                        direction, pixels = ("right" if dx_val > 0 else "left"), abs(dx_val)
                    if direction and pixels > 0:
                        scale = frame.scale if (frame is not None and frame.scale > 0) else 1.0
                        driver.scroll(cursor, direction, 0.0, pixels, scale=scale)
                elif verb == "type":
                    driver.type(str(cmd.args["text"]))
                elif verb == "press":
                    driver.press(_chord_string(cmd.args["keys"]))
                elif verb == "release":
                    key = str(cmd.args["key"])
                    if key == "mouse":
                        btn = str(cmd.args.get("button") or "") or None
                        if "mouse" in self.held or driver._held_mouse is not None:
                            driver.mouse_up(cursor, btn)
                        with self._held_lock_guard:
                            self.held.discard("mouse")
                    else:
                        driver.release(key)
                        with self._held_lock_guard:
                            self.held.discard(key)
                    self._drop_held_lock_if_idle()
                return ExecResult(ok=True, via="hid", cursor=cursor)
        except locks.Busy:
            return ExecResult(ok=False, via="hid", error=_SCREEN_BUSY_ERROR, cursor=cursor)
        except _Stopped:
            return ExecResult(ok=False, via="hid", error="stopped", cursor=cursor)
        except (ComputerUseError, keymap.KeyNameError) as exc:
            return ExecResult(ok=False, via="hid", error=str(exc), cursor=cursor)

    def _exec_background(self, cmd: Command, frame: Frame | None, cursor: tuple[float, float] | None,
                         start_epoch: int) -> ExecResult:
        from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform import keys as keymap
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos.computer import backend as mac_backend
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos.frameworks import _frameworks
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos.screen import backend as screen_backend

        try:
            screen = screen_backend()
            verb = cmd.verb
            keys = verb in ("type", "press")
            # A point of a picture of one window is in that window, whatever covers it.
            shown = frame.window if frame is not None and cursor is not None else None
            if err := self._check_safe_target(screen, None if shown else cursor):
                return ExecResult(ok=False, via="ax+pid", error=err, cursor=cursor)

            if verb == "hold":
                self.held.add(str(cmd.args["key"]))
                return ExecResult(ok=True, via="ax+pid", cursor=cursor)
            if verb == "release":
                key = str(cmd.args["key"])
                if key == "all":
                    self.held.clear()
                else:
                    self.held.discard(key)
                return ExecResult(ok=True, via="ax+pid", cursor=cursor)

            comp = mac_backend()
            has_ref = "ref" in cmd.args
            ref_str = str(cmd.args["ref"]) if has_ref else ""
            ref_entry = self.elements.peek_entry(ref_str) if (has_ref and self.elements is not None) else None
            ref_window = self.elements.peek_window(ref_str) if (has_ref and self.elements is not None) else None
            if has_ref and (ref_entry is None or ref_window is None):
                return ExecResult(ok=False, via="ax+pid", error="target_changed", cursor=cursor)

            pid: int | None = None
            allowed_target_pids: set[int] | None = None
            target_bundle = ""
            target_name = ""
            keys_window = 0
            owner_before_pid: int | None = None
            if cursor is not None and shown is None:
                owner_before = self._owner_at(screen, cursor)
                if owner_before is not None:
                    owner_before_pid = owner_before.pid
            if self.target_app:
                app = comp.resolve_app(self.target_app, launch=False)
                app_pid = int(app.processIdentifier())
                allowed_target_pids = set(_associated_pids_for_app(comp, app, app_pid))
                if has_ref and ref_window is not None and ref_window.pid in allowed_target_pids:
                    pid = ref_window.pid
                    target_bundle = ref_window.bundle
                    target_name = ref_window.app_name
                elif shown is not None and shown.pid in allowed_target_pids:
                    pid = shown.pid
                elif owner_before_pid is not None and owner_before_pid in allowed_target_pids:
                    pid = owner_before_pid
                elif self._target is not None and self._target[0] in allowed_target_pids:
                    pid = self._target[0]
                else:
                    pid = app_pid
                if not target_bundle:
                    target_bundle = str(app.bundleIdentifier() or "")
                if not target_name:
                    target_name = (
                        str(app.localizedName() or "") if hasattr(app, "localizedName") else str(self.target_app or "")
                    )
            elif has_ref and ref_window is not None:
                pid = ref_window.pid
                target_bundle = ref_window.bundle
                target_name = ref_window.app_name
            elif shown is not None:
                pid = shown.pid
            elif cursor is not None:
                owner = self._owner_at(screen, cursor)
                if owner is not None:
                    pid = owner.pid
                    owner_before_pid = owner.pid
                    target_bundle = owner.bundle
                    target_name = owner.name
            if pid is None and (unclear := self._keys_unclear(screen, frame)):
                return ExecResult(ok=False, via="ax+pid", error=unclear, cursor=cursor)
            if pid is None:
                pid = self._app_before(screen)
            bound = cmd.args.get("_key_window")
            if bound and pid != bound[0]:
                return ExecResult(ok=False, via="ax+pid", error="target_changed")
            if pid is None and (found := self._window_in_use(screen)) is not None:
                owner, keys_window = found
                pid, target_bundle, target_name = owner.pid, owner.bundle, owner.name
                if self.programs is not None and not self._is_protected(target_bundle, pid, target_name) and (
                        not self.programs.allowed(Program(pid, target_name or target_bundle, f"pid:{pid}",
                                                          (target_bundle,)))):
                    # Another window came to the front after the rules were asked about the one before.
                    return ExecResult(ok=False, via="ax+pid", error="target_changed", cursor=cursor)
            if pid is None:
                return ExecResult(ok=False, via="ax+pid", cursor=cursor,
                                  error="no_target_process: open the app or click its window first")

            if (not target_bundle or not target_name) and hasattr(screen, "_owner"):
                owner_info = screen._owner(pid)
                target_bundle = target_bundle or (getattr(owner_info, "bundle", "") or "")
                target_name = target_name or (getattr(owner_info, "name", "") or "")
            if self._is_protected(target_bundle, pid, target_name):
                return ExecResult(ok=False, via="ax+pid", error=self._protected(target_name), cursor=cursor)

            app_key = self._app_lock_key(comp, pid)
            exclusive = [locks.application_key("local", app_key)]
            if self._uses_clipboard(cmd, self.held):
                exclusive.append("local:clipboard")
            wanted = locks.Locks(shared=(locks.machine_key("local"),), exclusive=tuple(exclusive))

            with self._hold(wanted, epoch=start_epoch, mode="background"):
                if self._should_stop() or self._epoch != start_epoch or self.mode != "background":
                    raise _Stopped()
                if self._occupied(Program(pid, target_name, f"pid:{pid}", (target_bundle,))):
                    return ExecResult(ok=False, via="ax+pid", error="another live task owns this app")
                resolved_ref: ResolvedTarget | None = None
                shown = self._shown_window(frame) if shown is not None else None
                if shown is not None and shown.pid != pid:
                    return ExecResult(ok=False, via="ax+pid", error="target_changed", cursor=cursor)
                if has_ref:
                    resolved_ref = self._resolve_ref_target(ref_str, frame)
                    if not resolved_ref.ok or resolved_ref.screen_point is None:
                        return ExecResult(ok=False, via="ax+pid", error=resolved_ref.error or "target_changed")
                    if resolved_ref.pid is not None and resolved_ref.pid != pid:
                        return ExecResult(ok=False, via="ax+pid", error="target_changed")
                    cursor = resolved_ref.screen_point
                    self._last_cursor = cursor
                    shown = resolved_ref.window
                if err := self._check_safe_target(screen, None if shown else cursor):
                    return ExecResult(ok=False, via="ax+pid", error=err, cursor=cursor)
                if self.target_app:
                    app_after = comp.resolve_app(self.target_app, launch=False)
                    after_pid = int(app_after.processIdentifier())
                    after_allowed = set(_associated_pids_for_app(comp, app_after, after_pid))
                    if pid not in after_allowed:
                        return ExecResult(ok=False, via="ax+pid", error="target_changed", cursor=cursor)
                    bundle_after = str(app_after.bundleIdentifier() or "")
                    name_after = (
                        str(app_after.localizedName() or "")
                        if hasattr(app_after, "localizedName")
                        else str(self.target_app or "")
                    )
                    if self._is_protected(bundle_after, pid, name_after):
                        return ExecResult(ok=False, via="ax+pid", error=self._protected(name_after), cursor=cursor)
                    if cursor is not None and owner_before_pid is not None:
                        owner_after = self._owner_at(screen, cursor)
                        if owner_after is None or owner_after.pid != owner_before_pid:
                            return ExecResult(ok=False, via="ax+pid", error="target_changed", cursor=cursor)
                elif cursor is not None and not has_ref and shown is None:
                    owner_after = self._owner_at(screen, cursor)
                    if owner_after is None:
                        if owner_before_pid is not None:
                            return ExecResult(ok=False, via="ax+pid", error="target_changed", cursor=cursor)
                    elif owner_after.pid != pid:
                        return ExecResult(ok=False, via="ax+pid", error="target_changed", cursor=cursor)
                    elif self._is_protected(owner_after.bundle, owner_after.pid, owner_after.name):
                        return ExecResult(ok=False, via="ax+pid", error=self._protected(owner_after.label), cursor=cursor)

                _, _, cg, _ = _frameworks()
                rows = list(cg.CGWindowListCopyWindowInfo(cg.kCGWindowListOptionOnScreenOnly, cg.kCGNullWindowID) or [])
                if keys:
                    target = self._target
                    wid = target[1] if target is not None and target[0] == pid and self.window_now(
                        WindowTarget(pid, target[1])) is not None else 0
                    win_row = None if wid else _select_target_window_row(
                        [row for row in rows if not keys_window or row.get("kCGWindowNumber") == keys_window],
                        pid, self._last_cursor, pids=allowed_target_pids, require_onscreen=True)
                else:
                    assert cursor is not None
                    # The bar lies over everything, and steps pass it.
                    # A window on another Space has no row here, and what lies at that place is another one.
                    win_row = None if shown is not None and not shown.group else _row_at(
                        [row for row in rows if not int(row.get("kCGWindowLayer", 0) or 0)
                         or not hasattr(screen, "_owner") or not screen._owner(pid).own],
                        pid, cursor, shown.group if shown is not None else ())
                    wid = shown.window_id if shown is not None else 0
                    if shown is None and resolved_ref is not None and resolved_ref.window_id:
                        wid, win_row = resolved_ref.window_id, None
                if win_row is not None:
                    wid = int(win_row.get("kCGWindowNumber", 0) or 0)
                    row_owner_pid = int(win_row.get("kCGWindowOwnerPID", pid) or pid)
                    if keys and allowed_target_pids and row_owner_pid in allowed_target_pids and row_owner_pid != pid:
                        owner_info = screen._owner(row_owner_pid) if hasattr(screen, "_owner") else None
                        owner_bundle = (getattr(owner_info, "bundle", "") or "") or target_bundle
                        owner_name = (getattr(owner_info, "name", "") or "") or target_name
                        if self._is_protected(owner_bundle, row_owner_pid, owner_name):
                            return ExecResult(
                                ok=False, via="ax+pid", error=self._protected(owner_name), cursor=cursor
                            )
                        helper_program = Program(row_owner_pid, owner_name, f"pid:{row_owner_pid}", (owner_bundle,))
                        if self._occupied(helper_program):
                            return ExecResult(ok=False, via="ax+pid", error="another live task owns this app")
                        if self.programs is not None and not self.programs.allowed(helper_program):
                            return ExecResult(ok=False, via="ax+pid", error="target_changed", cursor=cursor)
                        pid = row_owner_pid
                        target_bundle, target_name = owner_bundle, owner_name
                if bound and bound != (pid, wid):
                    return ExecResult(ok=False, via="ax+pid", error="target_changed")
                held_flags = self._held_modifier_flags()
                layer = int(win_row.get("kCGWindowLayer", 0) or 0) if win_row is not None else 0
                def before_send() -> None:
                    if self._should_stop() or self._epoch != start_epoch or self.mode != "background":
                        raise _Stopped()

                before_send()
                self._note_step(screen, comp, pid, wid if win_row is None or 0 <= layer < _DOCK_LAYER else 0)

                blocker_fn = getattr(comp, "background_blocker", None)
                if verb in ("type", "press"):
                    blocker = (
                        blocker_fn(pid, window_id=wid, needs_keyboard=True)
                        if callable(blocker_fn)
                        else None
                    )
                    if blocker == "system_file_dialog":
                        return ExecResult(
                            ok=False,
                            via="ax+pid",
                            error="system_file_dialog: a system file dialog is open; background keys cannot reach it",
                            cursor=cursor,
                            needs_drive=True,
                        )
                    if blocker == "background_keys_unreachable":
                        return ExecResult(
                            ok=False,
                            via="ax+pid",
                            error="background_keys_unreachable: this window cannot receive background keys",
                            cursor=cursor,
                            needs_drive=True,
                        )
                    if wid <= 0:
                        return ExecResult(
                            ok=False,
                            via="ax+pid",
                            error="no_target_window",
                            cursor=cursor,
                            needs_drive=True,
                        )
                    if cmd.args.get("_front_key"):
                        front, found = screen.front(), self._window_in_use(screen)
                        if not front or front.pid != pid or not found or (found[0].pid, found[1]) != bound:
                            return ExecResult(ok=False, via="ax+pid", error="target_changed")
                    if bound and (self._key_window != bound or self.window_now(WindowTarget(pid, wid)) is None):
                        return ExecResult(ok=False, via="ax+pid", error="target_changed")
                    before_send()
                    if verb == "type":
                        comp.type_into(pid, str(cmd.args["text"]), window_id=wid)
                    else:
                        comp.press_in(pid, _chord_string(cmd.args["keys"]), window_id=wid, flags=held_flags)
                    return ExecResult(ok=True, via="ax+pid", cursor=cursor, observed={"pid": pid})

                simple = verb == "click" and int(cmd.args["count"]) == 1 and not held_flags
                button = str(cmd.args["button"]) if verb == "click" else ""
                element = ref_entry.ax_element if ref_entry is not None and ref_entry.raw_role in _MENU_ROLES else None
                if simple and button != "middle" and (
                        element is not None or wid <= 0 or not 0 <= layer < _DOCK_LAYER):
                    # A menu, the menu bar, the Dock, an icon: no window takes a click for it, but it can be pressed.
                    menu = button == "right"
                    before_send()
                    pressed = (comp.press(element, menu=menu) if element is not None
                               else comp.press_at(pid, cursor, menu=menu))
                    if pressed and cursor is not None:
                        self._emit_cue(target_name or "Desktop", cursor, verb, 0)
                    return ExecResult(
                        ok=pressed, via="ax+pid", cursor=cursor, needs_drive=not pressed,
                        observed={"pid": pid} if pressed else {},
                        error=None if pressed else f"not_pressed: nothing of {target_name or 'the app'} at this point "
                                                   "can be pressed in the background")
                if wid <= 0:
                    return ExecResult(
                        ok=False,
                        via="ax+pid",
                        error="no_target_window",
                        cursor=cursor,
                        needs_drive=True,
                    )
                if callable(blocker_fn) and blocker_fn(pid, window_id=wid, needs_keyboard=False) == "system_file_dialog":
                    return ExecResult(
                        ok=False,
                        via="ax+pid",
                        error="system_file_dialog: a system file dialog is open; background clicks cannot reach it",
                        cursor=cursor,
                        needs_drive=True,
                    )
                before_send()
                self._last_window_id = wid
                assert cursor is not None
                if verb != "drag":
                    self._emit_cue(target_name or "Desktop", cursor, verb, wid, rows)
                if verb == "move":
                    assert cursor is not None
                    comp.move_point(pid, wid, cursor)
                    return ExecResult(ok=True, via="ax+pid", cursor=cursor, observed={"pid": pid, "window_id": wid})
                if verb == "click":
                    assert cursor is not None
                    comp.click_point(
                        pid,
                        wid,
                        cursor,
                        button=str(cmd.args["button"]),
                        count=int(cmd.args["count"]),
                        flags=held_flags,
                    )
                elif verb == "double":
                    assert cursor is not None
                    comp.click_point(pid, wid, cursor, button="left", count=2, flags=held_flags)
                elif verb == "drag":
                    start = self._map_point(cmd.args["x1"], cmd.args["y1"], frame)
                    end = self._map_point(cmd.args["x2"], cmd.args["y2"], frame)
                    if err := self._check_safe_target(screen, None if shown else end):
                        return ExecResult(ok=False, via="ax+pid", error=err, cursor=start)

                    program = Program(pid, target_name, f"pid:{pid}", (target_bundle,))

                    def check_drag() -> None:
                        before_send()
                        if self.programs and not self.programs.allowed(program):
                            raise NotDispatched("Target application is no longer allowed.")
                        if shown:
                            self._shown_window(frame)

                    check_drag()
                    self._emit_cue(target_name or "Desktop", start, verb, wid, rows)
                    drop = file_items.observe_drag(comp, pid, wid, start, end)
                    check_drag()
                    comp.drag_points(pid, wid, start, end, check=check_drag)
                    before_send()
                    cursor = self._last_cursor = end
                    self._emit_cue(target_name or "Desktop", end, verb, wid, rows)
                    return ExecResult(ok=True, via="ax+pid", cursor=cursor,
                                      observed={"pid": pid, "window_id": wid,
                                                "destination_state": drop.observed() if drop else None})
                elif verb == "scroll":
                    assert cursor is not None
                    dx, dy = self._scroll_deltas(cmd, frame)
                    scale = frame.scale if (frame is not None and frame.scale > 0) else 1.0
                    if abs(dy) >= abs(dx) and dy != 0:
                        comp.scroll_point(pid, wid, cursor, "down" if dy > 0 else "up", abs(dy), scale=scale)
                    elif dx != 0:
                        comp.scroll_point(pid, wid, cursor, "right" if dx > 0 else "left", abs(dx), scale=scale)
                return ExecResult(ok=True, via="ax+pid", cursor=cursor, observed={"pid": pid, "window_id": wid})
        except locks.Busy:
            return ExecResult(ok=False, via="ax+pid", error=_SCREEN_BUSY_ERROR, cursor=cursor)
        except _Stopped:
            return ExecResult(ok=False, via="ax+pid", error="stopped", cursor=cursor)
        except (ComputerUseError, keymap.KeyNameError) as exc:
            return ExecResult(ok=False, via="ax+pid", error=str(exc), cursor=cursor)
