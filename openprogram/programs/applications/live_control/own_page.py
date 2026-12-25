"""Whether a browser window shows OpenProgram's own page.

Without the App the page is where Live Control is watched, answered and
stopped, so no step goes into it, and a click in it answers a question.

The window's title comes first, because it costs nothing to read. A page of
another site can have a title that starts the same way, so a window whose
title fits is asked for the address of its page: from the web page in its
accessibility tree, or else from the browser's address bar. The title
decides alone only when the system tells neither.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit

_log = logging.getLogger(__name__)

# What a browser names a window that shows OpenProgram's page: the page's title, with the number of other tabs in
# Edge, then the name of the browser.
_TITLE = re.compile(r"OpenProgram(?:\s\D{1,20}\d+\s\D{1,20})?(?:\s+[-\u2013\u2014]\s|$)")
# What an address bar shows for a page: browsers leave http:// out. A single word in it is a search being typed.
_BAR = re.compile(r"(?:localhost|\[[0-9a-f:.]+\]|[^\s/:?#@]+\.[^\s/:?#@]+)(?::\d+)?(?:[/?#]\S*)?", re.IGNORECASE)

# How long an answer holds: a step and every picture ask several times about the same window. The page of another
# site can give way to OpenProgram's under the same title, so that answer holds only for the questions of one step.
_KEEP_SECONDS = {True: 10.0, False: 1.0}
_KEEP_ADDRESSES_SECONDS = 300.0
# How long a browser may take to tell the address, and how many elements are looked at for it on macOS.
ADDRESS_SECONDS = 0.5
_MAX_ELEMENTS = 400

_lock = threading.Lock()
_kept: dict[tuple, tuple[float, bool]] = {}
_own_addresses: tuple[float, set[str]] = (float("-inf"), set())


def is_own_address(text: str) -> bool | None:
    """Whether an address is one this computer's OpenProgram answers at; None when the text is no address."""
    text = text.strip()
    if "://" not in text:
        if not _BAR.fullmatch(text):
            return None
        text = f"http://{text}"
    try:
        parts = urlsplit(text)
        host = parts.hostname or ""
    except ValueError:
        return None
    if parts.scheme not in ("http", "https"):
        return False
    from openprogram.host.machines import here
    # Live Control is served to this computer alone. Any port, so that the page of a second instance counts too.
    return (here.is_loopback(host) or host in here.own_names() or host in _published_hosts()
            or host.replace(".", "").isdigit() and host in _network_addresses())


def _network_addresses() -> set[str]:
    """This computer's addresses on its networks. The resolver can take seconds to give them, so they are kept."""
    global _own_addresses
    from openprogram.host.machines import here
    at, found = _own_addresses
    if time.monotonic() - at > _KEEP_ADDRESSES_SECONDS:
        found = here.own_addresses()
        _own_addresses = (time.monotonic(), found)
    return found


def _published_hosts() -> set[str]:
    """The other host names this Worker answers at: its configured origins and its remote access."""
    from openprogram.host.security import remote_access
    from openprogram.host.security.backend_endpoint import OwnerAuthError, read_active_web_access
    try:
        origins = set(read_active_web_access().effective_origins)
    except OwnerAuthError:
        origins = set()  # no Web server runs in this process
    origins.add(remote_access.anywhere.address())
    return {urlsplit(origin).hostname or "" for origin in origins} - {""}


def _is_browser(*program: str) -> bool:
    from openprogram.programs.tools.computer_use.computer_use.providers.window.provider import _is_browser_app
    return _is_browser_app(*program)


def shows(key: Any, title: str, program: tuple[str, ...], addresses: Callable[[], Iterable[str]]) -> bool:
    """Whether the window ``key`` with this title, of this program, is a browser that shows OpenProgram's page.

    ``addresses`` reads the addresses the window tells, and is asked only for a title that fits.
    """
    if not _TITLE.match(title) or not _is_browser(*program):
        return False
    now = time.monotonic()
    with _lock:
        for old in [known for known, (at, shown) in _kept.items() if now - at > _KEEP_SECONDS[shown]]:
            del _kept[old]
        if (key, title) in _kept:
            return _kept[key, title][1]
    try:
        told = [own for own in map(is_own_address, addresses()) if own is not None]
    except Exception:  # noqa: BLE001 - the browser closed the window, or does not answer
        _log.debug("the address of the page could not be read", exc_info=True)
        told = []
    shown = any(told) or not told
    with _lock:
        _kept[key, title] = (now, shown)
    return shown


# -- macOS --------------------------------------------------------------------


def _ax() -> Any:
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import screen
    return screen._frameworks()[1]


def _value(ax: Any, element: Any, name: str) -> Any:
    code, value = ax.AXUIElementCopyAttributeValue(element, name, None)
    return value if code == 0 else None


def _mac_addresses(ax: Any, window: Any) -> list[str]:
    """The address of the page in a window: the window's document, else its web page, else its address bar."""
    document = str(_value(ax, window, "AXDocument") or "")
    if document:
        return [document]
    deadline = time.monotonic() + ADDRESS_SECONDS
    bar: list[str] = []
    level, seen = [window], 0
    while level and seen < _MAX_ELEMENTS and time.monotonic() < deadline:
        below = []
        for element in level:
            seen += 1
            role = str(_value(ax, element, "AXRole") or "")
            if role == "AXWebArea":
                page = _value(ax, element, "AXURL")
                if page is not None:
                    return [str(page)]
            elif role in ("AXTextField", "AXComboBox"):
                bar.append(str(_value(ax, element, "AXValue") or ""))
            below.extend(_value(ax, element, "AXChildren") or ())
        level = below
    return bar


def _mac_shows(pid: int, program: tuple[str, ...], find: Callable[[Any], Any]) -> bool:
    """Whether the window ``find`` gives, of a program, shows OpenProgram's page."""
    if not _is_browser(*program):
        return False
    try:
        ax = _ax()
        window = find(ax)
        if window is None:
            return False
        title = str(_value(ax, window, "AXTitle") or "")
        return shows((pid, window), title, program, lambda: _mac_addresses(ax, window))
    except Exception:  # noqa: BLE001 - without Accessibility nothing can be operated either
        _log.debug("the window of a browser could not be read", exc_info=True)
        return False


def _program(ax: Any, pid: int) -> Any:
    program = ax.AXUIElementCreateApplication(pid)
    ax.AXUIElementSetMessagingTimeout(program, ADDRESS_SECONDS)
    return program


def _window_at(ax: Any, point: tuple[float, float]) -> Any:
    system = ax.AXUIElementCreateSystemWide()
    ax.AXUIElementSetMessagingTimeout(system, ADDRESS_SECONDS)
    code, element = ax.AXUIElementCopyElementAtPosition(system, float(point[0]), float(point[1]), None)
    if code != 0 or element is None:
        return None
    if str(_value(ax, element, "AXRole") or "") == "AXWindow":
        return element
    return _value(ax, element, "AXWindow")


def mac_page_at(point: tuple[float, float], owner: Any) -> bool:
    """Whether the window under a point, which belongs to ``owner``, shows OpenProgram's page."""
    return _mac_shows(owner.pid, (owner.bundle, owner.name), lambda ax: _window_at(ax, point))


def mac_page_in_use(owner: Any) -> bool:
    """Whether the window of ``owner``'s program that has or would get the keyboard shows OpenProgram's page."""
    return _mac_shows(owner.pid, (owner.bundle, owner.name),
                      lambda ax: _value(ax, _program(ax, owner.pid), "AXFocusedWindow"))


def mac_page_titled(pid: int, title: str, *program: str) -> bool:
    """Whether the window of a program that the system's window list names ``title`` shows OpenProgram's page."""
    if not _TITLE.match(title):
        return False
    return _mac_shows(pid, program, lambda ax: next(
        (window for window in _value(ax, _program(ax, pid), "AXWindows") or ()
         if str(_value(ax, window, "AXTitle") or "") == title), None))


__all__ = ["ADDRESS_SECONDS", "is_own_address", "mac_page_at", "mac_page_in_use", "mac_page_titled", "shows"]
