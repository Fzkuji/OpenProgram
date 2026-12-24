"""What Live Control reads of a Windows desktop: whether it can start, the picture of a display, and the window in use.

Every coordinate is a physical pixel of the virtual desktop, so displays of
different scaling and displays left of or above the primary one need no
special case here; the App converts to its own units when it draws.
"""
from __future__ import annotations

import importlib.util
import logging
import sys
from typing import Any

from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.protected_bundles import (
    hidden_on_windows,
)

from . import own_page
from .macos_capture import MAX_CAPTURE_LONG_EDGE, read_refused_apps

_log = logging.getLogger(__name__)

# The desktop, the taskbar and the Start menu: in front while no application is.
_SHELL_CLASSES = frozenset({"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd",
                            "XamlExplorerHostIslandWindow", "Windows.UI.Core.CoreWindow"})
_NAME_SECONDS = 0.5


def screen():
    """The driver ``computer_use`` reads this computer's displays with."""
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows.screen import backend
    return backend()


def support(build: int | None = None) -> dict[str, Any]:
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows.screen import MIN_BUILD
    build = int(sys.getwindowsversion().build) if build is None else build
    if build < MIN_BUILD:
        return {"available": False, "reason": f"Live Control needs Windows 10 version 2004 (build {MIN_BUILD}) or "
                                              f"later; this computer runs build {build}."}
    if importlib.util.find_spec("comtypes") is None:
        return {"available": False, "reason": "Live Control needs the comtypes package, which is missing."}
    return {"available": True, "reason": ""}


def screen_held() -> str:
    """Why nothing can be read or operated now, or ""."""
    try:
        driver = screen()
        if driver.locked():
            return "The screen is locked. Unlock it, then try again."
        if driver.busy():
            return ("A User Account Control prompt is open. Windows shows it where no program can read or operate; "
                    "answer it, then try again.")
    except Exception:
        _log.debug("the state of the desktop could not be read", exc_info=True)
    return ""


def check_access() -> dict[str, Any]:
    known = support()
    if known["available"]:
        known = screen().support()
    held = screen_held() if known["available"] else ""
    reason = held or known["reason"]
    return {"available": not reason, "reason": reason, "capability": None,
            "code": "screen_held" if held else "unsupported" if reason else None}


def hidden(owner: Any, refused: frozenset[str] = frozenset()) -> bool:
    """Whether an application is left out of every picture and never operated."""
    return bool(owner.own or owner.credential
                or hidden_on_windows(owner.bundle, owner.name, owner.app_id, owner.dll, refused=refused))


def own_window(driver: Any, hwnd: int) -> bool:
    """Whether a window shows OpenProgram: the App's own, or a browser with its page in front."""
    if not hwnd:
        return False
    owner = driver.owner_of(hwnd)
    return owner.own or own_page.shows(hwnd, driver.described(hwnd)[1], (owner.bundle, owner.name),
                                       lambda: page_addresses(hwnd))


def page_addresses(hwnd: int) -> list[str]:
    """The addresses a browser window tells; none when it does not answer in time."""
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows import controls
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows.front_window import within
    return within(own_page.ADDRESS_SECONDS, lambda: controls.page_addresses(hwnd)) or []


def _usable(driver: Any, hwnd: int) -> bool:
    """A window of an application, not of OpenProgram, the shell or a program's small tool windows."""
    if not hwnd or own_window(driver, hwnd):
        return False
    window_class, title, tool = driver.described(hwnd)
    return window_class not in _SHELL_CLASSES and bool(title) and not tool


def active_window(target_app: str | None = None) -> int:
    """The window the user works in; 0 for none.

    It is the front window. While OpenProgram's own bar has the keyboard,
    because the user typed an instruction there, it is the window that was
    in front before: the next one down that belongs to an application.
    """
    driver = screen()
    if target_app:
        from openprogram.programs.tools.computer_use.computer_use.desktop.windows.computer import backend
        computer = backend()
        window = computer._pick(computer.resolve_app(target_app, launch=False))
        return window.hwnd if window is not None else 0
    front = driver.front_window()
    if _usable(driver, front):
        return front
    return next((window.hwnd for window in driver.shown_windows() if _usable(driver, window.hwnd)), 0)


def window_below(point: tuple[float, float]) -> int:
    """The window at ``point`` with OpenProgram's own windows passed over; 0 for none."""
    driver = screen()
    for window in driver.shown_windows():
        left, top, width, height = window.rect
        if left <= point[0] < left + width and top <= point[1] < top + height and not own_window(driver, window.hwnd):
            return window.hwnd
    return 0


def window_frame(hwnd: int) -> tuple[float, float, float, float]:
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows.win32 import _rect
    return tuple(float(part) for part in _rect(hwnd))  # type: ignore[return-value]


def element_window(target_app: str | None, refused: frozenset[str]):
    """The active window as the element tracker reads it; None while a protected one is in front."""
    from .elements import WindowTarget
    driver = screen()
    hwnd = active_window(target_app)
    if not hwnd:
        return None
    owner = driver.owner_of(hwnd)
    if hidden(owner, refused):
        return None
    return WindowTarget(pid=owner.pid, window_id=hwnd, app_name=owner.label, bundle=owner.bundle,
                        window_title=driver.described(hwnd)[1], bounds=window_frame(hwnd))


def read_elements(_pid: int, window_id: int) -> list[Any]:
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows import controls
    return controls.read_controls(window_id)


def inspect_element(element: Any):
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows import controls
    found = controls.read_again(element)
    return None if found is None else found[:2]


def control_name_at(point: tuple[float, float]) -> str:
    """The name of the control under a point, or "" when there is none or its program does not answer in time."""
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows import controls
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows.front_window import within
    return within(_NAME_SECONDS, lambda: controls.name_at(point)) or ""


def display(display_id: int | None = None, target_app: str | None = None):
    """The display asked for, else the one the active window is on, else the main one."""
    displays = screen().displays()
    found = next((one for one in displays if one.id == display_id), None) if display_id is not None else None
    if found is None:
        try:
            hwnd = active_window(target_app)
        except Exception:
            _log.debug("the active window could not be found", exc_info=True)
            hwnd = 0
        if hwnd:
            left, top, width, height = window_frame(hwnd)
            centre = (left + width / 2, top + height / 2)
            found = next((one for one in displays if one.contains(centre)), None)
    return found or displays[0]


def display_frame(display_id: int | None, target_app: str | None) -> tuple[float, float, float, float] | None:
    try:
        shown = display(display_id, target_app)
    except Exception:
        _log.debug("the displays could not be read", exc_info=True)
        return None
    return (*shown.origin, *shown.size)


def capture(display_id: int | None = None, target_app: str | None = None, refused: frozenset[str] | None = None,
            ) -> tuple[bytes, int, int, int, tuple[float, float], float]:
    """``(jpeg, width, height, display id, origin, picture pixels for one screen pixel)`` of the display in use."""
    left_out = read_refused_apps() if refused is None else refused
    shown = display(display_id, target_app)
    scale = min(1.0, MAX_CAPTURE_LONG_EDGE / max(1.0, *shown.size))
    picture = screen().picture(shown, scale, hidden=lambda owner: hidden(owner, left_out), overlays=True)
    return picture.jpeg(), picture.width, picture.height, shown.id, shown.origin, picture.width / shown.size[0]


__all__ = ["active_window", "capture", "check_access", "control_name_at", "display", "display_frame",
           "element_window", "hidden", "inspect_element", "own_window", "page_addresses", "read_elements", "screen", "screen_held", "support",
           "window_below", "window_frame"]
