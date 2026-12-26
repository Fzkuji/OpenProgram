"""Live Control's steps on a Windows computer.

``background`` posts input to the window under a point, or presses the
control through UI Automation, so the pointer and the front window stay the
user's. Many programs (browsers, Electron and Store apps) take real input
only, and a shortcut is read from the real keyboard; for such a step the
window comes forward for a moment and focus and pointer go back, as in
``computer_use``. That waits until the user's hands are off the mouse and
the keyboard. ``drive`` uses the real pointer and keyboard throughout.

Before every step: the desktop can be operated (it is not locked and no
elevation prompt is open), the program under the point or with the keyboard
is neither protected nor elevated, the user allowed it, and no password
field has the keyboard when keys are sent.
"""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
import logging
import time
from typing import Any

from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform import keys as keymap
from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.base import ComputerUseError
from openprogram.programs.tools.computer_use.computer_use.routing import locks

from . import windows_desktop as desktop
from .commands import Command
from .executor import LOCK_WAIT_SECONDS, ExecResult, LiveExecutor, _SCREEN_BUSY_ERROR, _Stopped, _chord_string
from .frames import Frame
from .programs import Program

_log = logging.getLogger(__name__)

# How long the user's mouse and keyboard are at rest before a window comes forward, and how long that is waited for.
QUIET_SECONDS = 0.7
QUIET_WAIT_SECONDS = 5.0
_KEY_VERBS = frozenset({"type", "press", "hold"})
_TEXT_PART = 4000


@dataclass(frozen=True)
class _Aim:
    """The window a step goes to."""

    hwnd: int
    owner: Any
    covered: bool = False   # the bar or a hint lies over the point
    forward: bool = False   # it does not have the keyboard yet


class _Refused(Exception):
    """A step that is not sent, with what the user is told."""

    def __init__(self, error: str, code: str = "", app: str = "", *, needs_drive: bool = False) -> None:
        super().__init__(error)
        self.error, self.code, self.app, self.needs_drive = error, code, app, needs_drive


def _computer():
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows.computer import backend
    return backend()


class WindowsExecutor(LiveExecutor):
    """:class:`LiveExecutor` for Windows; the commands, modes and results are the same."""

    # The list and the pictures are of the window in front, and posted steps go to it.
    follows_windows = False

    def _open_screen(self) -> None:
        from .windows_input import HeldScreen
        self._screen = HeldScreen()
        # The window clicked last, and the window that was active then.
        self._clicked: tuple[int, int] = (0, 0)

    def _pointer(self) -> tuple[float, float]:
        return self._screen.pointer()

    @staticmethod
    def _app_lock_key(comp: Any, pid: int) -> str:
        key = str(comp.app_key(str(pid)) or "").strip().lower()
        return key or f"pid:{pid}"

    # -- where a step goes ------------------------------------------------------

    def _aim(self, cmd: Command, cursor: tuple[float, float] | None, window: int = 0) -> _Aim:
        """The window for a step at ``cursor``, or for keys; ``window`` is the one a numbered element is in."""
        driver = desktop.screen()
        if window and cursor is not None:
            above = driver.window_at(cursor)
            return _Aim(window, driver.owner_of(window), covered=desktop.own_panel(driver, above),
                        forward=above != window)
        if cursor is not None:
            hwnd = driver.window_at(cursor)
            covered = desktop.own_panel(driver, hwnd)
            if covered:
                hwnd = desktop.window_below(cursor)
            if not hwnd:
                raise _Refused("no_target_window")
            return _Aim(hwnd, driver.owner_of(hwnd), covered=covered)
        active = desktop.active_window(self.target_app)
        front = driver.front_window()
        hwnd = active
        if self.mode != "drive" and self._clicked[0] and self._clicked[1] == active:
            # A posted click leaves the window where it is; text typed next belongs to it.
            if any(window.hwnd == self._clicked[0] for window in driver.shown_windows()):
                hwnd = self._clicked[0]
        if not hwnd:
            raise _Refused("no_target_window")
        return _Aim(hwnd, driver.owner_of(hwnd), forward=hwnd != front)

    def _check(self, cmd: Command, aim: _Aim) -> None:
        """Refuse a step in a program that must not or cannot be operated."""
        driver, owner = desktop.screen(), aim.owner
        if desktop.hidden(owner, self.refused):
            raise _Refused("protected_target_window", "protected", owner.label)
        if driver.elevated(owner):
            raise _Refused(f"refused: {owner.label} runs as administrator, and Windows drops input sent to it. "
                           "The user has to do this step.", "elevated", owner.label)
        if cmd.verb in _KEY_VERBS and (driver.focus_is_password() and not aim.forward
                                       or _computer().focus_is_password(aim.hwnd)):
            raise _Refused("refused: a password field has the keyboard", "password", owner.label)
        if self.programs is not None and not self.programs.allowed(self._program(owner)):
            raise _Refused(f"refused: a permission rule of the user does not allow operating {owner.label}", "", owner.label)

    @staticmethod
    def _refuse_covered(aim: _Aim) -> None:
        if aim.covered:
            raise _Refused("covered: the Live Control bar lies over this point; scroll, use the keyboard, or ask the user to "
                           "move it aside", "covered", aim.owner.label)

    @staticmethod
    def _refuse_password(aim: _Aim) -> None:
        """Which control has the keyboard is known only once the window is in front."""
        if desktop.screen().focus_is_password():
            raise _Refused("refused: a password field has the keyboard", "password", aim.owner.label)

    @staticmethod
    def _program(owner: Any) -> Program:
        names = tuple(name for name in (owner.bundle, owner.app_id, owner.dll) if name)
        return Program(owner.pid, owner.label, str(owner.pid), names)

    def _program_for(self, cmd: Command, frame: Frame | None, cursor: tuple[float, float] | None) -> Program | None:
        """The program a step would operate, for the rules of the user; None to let the step
        itself say why it is refused."""
        try:
            if cmd.verb == "open":
                info = _computer().app_info(str(cmd.args["app"]))
                if not (info["installed"] or info["running"]) or info["refused"] or desktop.hidden_on_windows(
                        info["name"], info["bundle_id"], refused=self.refused):
                    return None
                return Program(0, info["name"], str(cmd.args["app"]), (info["bundle_id"],))
            if "ref" in cmd.args:
                window = self.elements.peek_window(str(cmd.args["ref"])) if self.elements is not None else None
                if window is None:
                    return None
                owner = desktop.screen().owner_of(window.window_id)
            else:
                owner = self._aim(cmd, cursor).owner
            if desktop.hidden(owner, self.refused) or desktop.screen().elevated(owner):
                return None
            return self._program(owner)
        except (_Refused, ComputerUseError):
            return None

    # -- one step ---------------------------------------------------------------

    def _run(self, cmd: Command, frame: Frame | None, cursor: tuple[float, float] | None, via: str, send) -> ExecResult:
        """Send one step through ``send``, or say why it was not sent."""
        try:
            held = desktop.screen_held()
            if held:
                raise _Refused(f"refused: {held}", "held")
            return send()
        except _Refused as exc:
            if exc.code:
                self._notice(exc.code, exc.app)
            return ExecResult(ok=False, via=via, error=exc.error, cursor=cursor, needs_drive=exc.needs_drive)
        except locks.Busy:
            return ExecResult(ok=False, via=via, error=_SCREEN_BUSY_ERROR, cursor=cursor)
        except _Stopped:
            return ExecResult(ok=False, via=via, error="stopped", cursor=cursor)
        except (ComputerUseError, keymap.KeyNameError) as exc:
            return ExecResult(ok=False, via=via, error=str(exc), cursor=cursor)

    def _resolved(self, cmd: Command, frame: Frame | None, cursor: tuple[float, float] | None):
        """``(point, resolved element)`` after a numbered element was read again."""
        if "ref" not in cmd.args:
            return cursor, None
        found = self._resolve_ref_target(str(cmd.args["ref"]), frame)
        if not found.ok or found.screen_point is None:
            raise _Refused(found.error or "target_changed")
        self._last_cursor = found.screen_point
        self._emit_cue(self.target_app or "Desktop", found.screen_point, cmd.verb)
        return found.screen_point, found

    def _exec_open(self, cmd: Command, frame: Frame | None, cursor: tuple[float, float] | None,
                   epoch: int | None = None) -> ExecResult:
        epoch, mode = self._epoch if epoch is None else epoch, self.mode
        return self._run(cmd, frame, cursor, "input" if mode == "drive" else "window",
                         lambda: self._open(str(cmd.args["app"]), epoch, mode))

    def _open(self, name: str, epoch: int, mode: Any) -> ExecResult:
        """Open an app, or its window; the keys that follow go to it."""
        from openprogram.runtime.permissions.refusal import Refused
        computer, machine = _computer(), locks.machine_key("local")
        with self._held_lock_guard:
            already_held = self._held_stack is not None
        own = ExitStack()
        if not already_held:
            own.enter_context(self._hold(locks.Locks(exclusive=(machine,)) if mode == "drive" else locks.Locks(
                shared=(machine,), exclusive=(locks.application_key("local", computer.app_key(name) or name.lower()),)),
                epoch=epoch, mode=mode))
        with own:
            info = computer.app_info(name)
            if info["refused"] or desktop.hidden_on_windows(info["name"], info["bundle_id"], refused=self.refused):
                raise _Refused("protected_target_window", "protected", info["name"])
            self._check_named(name, info)
            try:
                app = computer.resolve_app(name, launch=True)
            except Refused as exc:
                raise _Refused(exc.text, "protected", info["name"]) from exc
            computer._do_show_window(app, None, {})
            hwnd = computer._pick(app).hwnd
            aim = _Aim(hwnd, desktop.screen().owner_of(hwnd))
            self._check(Command("open", {}, name), aim)
            if self._should_stop() or self._epoch != epoch or self.mode != mode:
                raise _Stopped()
            if mode == "drive":
                desktop.screen().bring_forward(hwnd)
            self._clicked = (hwnd, desktop.active_window(self.target_app))
            return ExecResult(ok=True, via="input" if mode == "drive" else "window", observed={"pid": aim.owner.pid})

    def _exec_drive(self, cmd: Command, frame: Frame | None, cursor: tuple[float, float] | None,
                    epoch: int) -> ExecResult:
        if cmd.verb == "release" and str(cmd.args["key"]) == "all":
            self.release_all()
            return ExecResult(ok=True, via="input", cursor=cursor)
        token = self._screen.token()
        return self._run(cmd, frame, cursor, "input", lambda: self._drive(cmd, frame, cursor, token, epoch))

    def _drive(self, cmd: Command, frame: Frame | None, cursor, token: int, epoch: int) -> ExecResult:
        verb, driver = cmd.verb, self._screen
        with self._held_lock_guard:
            already_held = self._held_stack is not None
        wanted = locks.Locks(exclusive=(locks.machine_key("local"),))
        own = ExitStack()
        if not already_held:
            own.enter_context(self._hold(wanted, epoch=epoch, mode="drive"))
        with own, driver.step(token):
            if self._should_stop() or self._epoch != epoch or self.mode != "drive":
                raise _Stopped()
            if verb == "release":
                key = str(cmd.args["key"])
                if key == "mouse":
                    driver.mouse_up(cursor)
                else:
                    driver.release(key)
                with self._held_lock_guard:
                    self.held.discard(key)
                self._drop_held_lock_if_idle()
                return ExecResult(ok=True, via="input", cursor=cursor)
            cursor, found = self._resolved(cmd, frame, cursor)
            aim = self._aim(cmd, cursor, found.window_id if found is not None else 0)
            self._refuse_covered(aim)
            self._check(cmd, aim)
            if aim.forward:
                desktop.screen().bring_forward(aim.hwnd)
                time.sleep(0.08)
                if verb in _KEY_VERBS:
                    self._refuse_password(aim)
            if verb == "move":
                driver.move(cursor)
            elif verb in ("click", "double"):
                driver.click(cursor, "left" if verb == "double" else str(cmd.args["button"]),
                             2 if verb == "double" else min(3, int(cmd.args["count"])))
            elif verb == "drag":
                end = self._map_point(cmd.args["x2"], cmd.args["y2"], frame)
                there = self._aim(cmd, end)
                self._refuse_covered(there)
                self._check(cmd, there)
                driver.drag(cursor, end, 0.25)
                cursor = end
            elif verb == "scroll":
                direction, pixels, scale = self._scroll_step(cmd, frame)
                if pixels:
                    driver.scroll(cursor, direction, 0.0, pixels, scale=scale)
            elif verb == "type":
                driver.type(str(cmd.args["text"]))
            elif verb == "press":
                driver.press(_chord_string(cmd.args["keys"]))
            elif verb == "hold":
                key = str(cmd.args["key"])
                if key == "mouse":
                    driver.mouse_down(cursor, str(cmd.args.get("button") or "left"))
                else:
                    driver.hold(key)
                with self._held_lock_guard:
                    if self._epoch != epoch:
                        raise _Stopped()
                    self.held.add(key)
                    if not already_held:
                        # The machine stays Live Control's until the key is let go.
                        self._held_stack = own.pop_all()
            return ExecResult(ok=True, via="input", cursor=cursor)

    def _scroll_step(self, cmd: Command, frame: Frame | None) -> tuple[str, float, float]:
        """``(direction, picture pixels, picture pixels for one screen pixel)`` along the longer axis."""
        dx, dy = self._scroll_deltas(cmd, frame)
        scale = frame.scale if frame is not None and frame.scale > 0 else 1.0
        if abs(dy) >= abs(dx):
            return ("down" if dy > 0 else "up"), min(20_000.0, abs(dy)), scale
        return ("right" if dx > 0 else "left"), min(20_000.0, abs(dx)), scale

    def _exec_background(self, cmd: Command, frame: Frame | None, cursor: tuple[float, float] | None,
                         epoch: int) -> ExecResult:
        if cmd.verb == "hold" or cmd.verb == "release":
            # Kept for the steps that follow; a posted click or key names its modifiers itself.
            key = str(cmd.args["key"])
            if cmd.verb == "hold":
                self.held.add(key)
            elif key == "all":
                self.held.clear()
            else:
                self.held.discard(key)
            return ExecResult(ok=True, via="window", cursor=cursor)
        return self._run(cmd, frame, cursor, "window", lambda: self._post(cmd, frame, cursor, epoch))

    def _wait_for_quiet(self, ended) -> None:
        """Wait until the user's hands are off the mouse and the keyboard, which the step needs for a moment."""
        deadline = time.monotonic() + QUIET_WAIT_SECONDS
        while self.quiet_seconds() < QUIET_SECONDS:
            if ended():
                raise _Stopped()
            if time.monotonic() >= deadline:
                # A session that meets this again uses the real pointer and keyboard, which give way to the user.
                raise _Refused("refused: the user is using the mouse or the keyboard, which this window needs for "
                               "the step; nothing was sent", needs_drive=True)
            time.sleep(0.05)

    def _post(self, cmd: Command, frame: Frame | None, cursor, epoch: int) -> ExecResult:
        from openprogram.programs.tools.computer_use.computer_use.desktop.windows import delivery
        verb, computer = cmd.verb, _computer()

        def ended() -> bool:
            return self._should_stop() or self._epoch != epoch or self.mode != "background"

        unread = [verb in _KEY_VERBS]

        def stopped() -> bool:
            # Asked before each press, so before the first one the window has come forward.
            if ended():
                return True
            if front and unread[0]:
                unread[0] = False
                self._refuse_password(aim)
            return False

        modifiers = [key for key in ("shift", "ctrl", "opt", "cmd") if key in self.held]
        chord = ""
        if verb == "press":
            keys = list(cmd.args["keys"])
            chord = _chord_string([key for key in modifiers if key not in keys] + keys)
        cursor, found = self._resolved(cmd, frame, cursor)
        window = found.window_id if found is not None else 0
        aim = self._aim(cmd, cursor, window)
        self._check(cmd, aim)
        plain = verb == "click" and str(cmd.args["button"]) == "left" and int(cmd.args["count"]) == 1 and not modifiers
        element = found.entry.ax_element if found is not None and found.entry is not None else None
        machine = locks.machine_key("local")
        app = locks.application_key("local", self._app_lock_key(computer, aim.owner.pid))
        if plain and element is not None:
            with self._hold(locks.Locks(shared=(machine,), exclusive=(app,)), epoch=epoch, mode="background"):
                if computer.press_element(element):
                    self._clicked = (aim.hwnd, desktop.active_window(self.target_app))
                    return ExecResult(ok=True, via="uia", cursor=cursor, observed={"pid": aim.owner.pid})
        front = computer.needs_front(aim.hwnd, verb, chord)
        if front:
            self._refuse_covered(aim)
            self._wait_for_quiet(ended)
        wanted = (locks.Locks(exclusive=(machine,)) if front
                  else locks.Locks(shared=(machine,), exclusive=(app,)))
        with self._hold(wanted, epoch=epoch, mode="background"), delivery.until(stopped):
            # The window under the point can have changed while the step waited.
            if self._aim(cmd, cursor, window).hwnd != aim.hwnd:
                raise _Refused("target_changed")
            if ended():
                raise _Stopped()
            if verb == "move":
                computer.move_point(aim.hwnd, cursor)
            elif verb in ("click", "double"):
                computer.click_point(aim.hwnd, cursor, "left" if verb == "double" else str(cmd.args["button"]),
                                     2 if verb == "double" else min(3, int(cmd.args["count"])), "+".join(modifiers))
                self._clicked = (aim.hwnd, desktop.active_window(self.target_app))
            elif verb == "drag":
                end = self._map_point(cmd.args["x2"], cmd.args["y2"], frame)
                there = self._aim(cmd, end)
                if front:
                    self._refuse_covered(there)
                self._check(cmd, there)
                computer.drag_points(aim.hwnd, cursor, end)
                cursor = end
            elif verb == "scroll":
                direction, pixels, scale = self._scroll_step(cmd, frame)
                if pixels:
                    computer.scroll_point(aim.hwnd, cursor, direction, min(20_000.0, pixels / scale))
            elif verb == "type":
                text = str(cmd.args["text"])
                for start in range(0, len(text), _TEXT_PART):
                    computer.type_into(aim.hwnd, text[start:start + _TEXT_PART])
            elif verb == "press":
                computer.press_in(aim.hwnd, chord)
        return ExecResult(ok=True, via="window", cursor=cursor, observed={"pid": aim.owner.pid})


__all__ = ["LOCK_WAIT_SECONDS", "QUIET_SECONDS", "QUIET_WAIT_SECONDS", "WindowsExecutor"]
