"""The desktop Live Control works on: which modules read and operate this computer.

The planner, the safety gate and the session are the same everywhere. What
differs is how a display is read, how a window is found and how input is
sent: ``macos_capture``, ``elements`` and ``executor`` on macOS,
``windows_desktop`` and ``windows_executor`` on Windows. Each is imported
when it is used, so nothing of the other system is loaded.
"""
from __future__ import annotations

import re
import sys
from typing import Any

# What a browser names a window that shows OpenProgram's page: the page's title, with the number of other tabs in
# Edge, then the name of the browser.
_PAGE_TITLE = re.compile(r"OpenProgram(?:\s\D{1,20}\d+\s\D{1,20})?(?:\s+[-\u2013\u2014]\s|$)")


def system() -> str:
    return sys.platform


def windows() -> bool:
    return system() == "win32"


def support() -> dict[str, Any]:
    """Whether this computer can run Live Control, without touching the desktop."""
    if windows():
        from . import windows_desktop
        return windows_desktop.support()
    from . import macos_capture
    return macos_capture.support()


def check_access() -> dict[str, Any]:
    """Whether Live Control can start now, with the reason when it cannot."""
    if windows():
        from . import windows_desktop
        return windows_desktop.check_access()
    from . import macos_capture
    return macos_capture.check_access()


def screen_held() -> str:
    """Why the display can be neither read nor operated now (locked, an elevation prompt), or ""."""
    if not windows():
        return ""
    from . import windows_desktop
    return windows_desktop.screen_held()


def executor(**options: Any):
    """The executor for this computer; the arguments are those of :class:`.executor.LiveExecutor`."""
    if windows():
        from .windows_executor import WindowsExecutor
        return WindowsExecutor(**options)
    from .executor import LiveExecutor
    return LiveExecutor(**options)


def shows_page(title: str, *program: str) -> bool:
    """Whether a window with this title, of this program, is a browser that shows OpenProgram's page."""
    if not _PAGE_TITLE.match(title):
        return False
    from openprogram.programs.tools.computer_use.computer_use.providers.window.provider import _is_browser_app
    return _is_browser_app(*program)


def _mac_owner_shows_openprogram(owner: Any) -> bool:
    if owner is None:
        return False
    if owner.own:
        return True
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.screen import _frameworks
    _, ax, _, _ = _frameworks()
    code, window = ax.AXUIElementCopyAttributeValue(
        ax.AXUIElementCreateApplication(owner.pid), "AXFocusedWindow", None)
    if code != 0 or window is None:
        return False
    code, title = ax.AXUIElementCopyAttributeValue(window, "AXTitle", None)
    return code == 0 and shows_page(str(title or ""), owner.bundle, owner.name)


def own_window_at(point: tuple[float, float]) -> bool:
    """Whether a click at ``point`` lands in a window that shows OpenProgram."""
    if windows():
        from . import windows_desktop
        driver = windows_desktop.screen()
        return windows_desktop.own_window(driver, driver.window_at(point))
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.screen import MacScreen
    return _mac_owner_shows_openprogram(MacScreen().owner_at(point))


def own_window_in_front() -> bool:
    """Whether a window that shows OpenProgram has the keyboard."""
    if windows():
        from . import windows_desktop
        driver = windows_desktop.screen()
        return windows_desktop.own_window(driver, driver.front_window())
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.screen import MacScreen
    return _mac_owner_shows_openprogram(MacScreen().front())


def display_frame(display_id: int | None, target_app: str | None) -> tuple[float, float, float, float] | None:
    """Origin and size of the display in use before the first picture of it; None where the border needs none."""
    if not windows():
        return None
    from . import windows_desktop
    return windows_desktop.display_frame(display_id, target_app)


__all__ = ["check_access", "display_frame", "executor", "own_window_at", "own_window_in_front", "screen_held",
           "shows_page", "support", "system", "windows"]
