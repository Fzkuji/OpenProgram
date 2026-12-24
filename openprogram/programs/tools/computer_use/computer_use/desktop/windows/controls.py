"""The controls of one window in one UI Automation request, for Live Control's numbered elements.

:mod:`.automation` walks a window's tree element by element and asks each
for its properties, which is right for a step that may take a second. Live
Control reads the controls again for every picture it sends to the model, so
one ``FindAllBuildCache`` brings all of them, with their properties, across
the process border at once. Only what a user can operate is asked for:
enabled, on screen, and of a control type a click or typing means something
to.
"""
from __future__ import annotations

from typing import Any

from ..cross_platform.tree import Node
from . import win32
from .win32 import CONTROL_TYPES

# Property ids of UIAutomationClient.h.
_VALUE = 30045  # ValueValue
_PAGE = ("http://", "https://", "file://")
_BOUNDS, _CONTROL_TYPE, _NAME, _ENABLED, _HELP, _PASSWORD, _OFFSCREEN = 30001, 30003, 30005, 30010, 30013, 30019, 30022
_CACHED = (_BOUNDS, _CONTROL_TYPE, _NAME, _ENABLED, _HELP, _PASSWORD, _OFFSCREEN)
_DESCENDANTS = 0x4
MAX_CONTROLS = 400

INTERACTIVE = frozenset({"button", "check box", "combo box", "edit", "link", "list item", "menu item", "radio button",
                         "slider", "spinner", "split button", "tab item", "tree item"})
_TYPE_IDS = tuple(number for number, name in CONTROL_TYPES.items() if name in INTERACTIVE)

Reading = tuple[Node, "tuple[float, float, float, float] | None", Any]


def _condition(automation: Any) -> Any:
    """Enabled and on screen, and one of the interactive control types."""
    kinds = None
    for number in _TYPE_IDS:
        one = automation.CreatePropertyCondition(_CONTROL_TYPE, number)
        kinds = one if kinds is None else automation.CreateOrCondition(kinds, one)
    usable = automation.CreateAndCondition(automation.CreatePropertyCondition(_ENABLED, True),
                                           automation.CreatePropertyCondition(_OFFSCREEN, False))
    return automation.CreateAndCondition(usable, kinds)


def _request(automation: Any) -> Any:
    request = automation.CreateCacheRequest()
    for number in _CACHED:
        request.AddProperty(number)
    return request


def _reading(element: Any) -> Reading:
    """One cached element as the node, the frame in physical pixels and the element itself."""
    flags = []
    if element.CachedIsPassword:
        flags.append("secure")
    if not element.CachedIsEnabled:
        flags.append("disabled")
    if element.CachedIsOffscreen:
        flags.append("hidden")
    node = Node(role=CONTROL_TYPES.get(int(element.CachedControlType), "custom"), depth=1,
                label=str(element.CachedName or ""), placeholder=str(element.CachedHelpText or ""), flags=flags)
    rect = element.CachedBoundingRectangle
    frame = (float(rect.left), float(rect.top), float(rect.right - rect.left), float(rect.bottom - rect.top))
    return node, frame if frame[2] > 0 and frame[3] > 0 else None, element


def read_controls(hwnd: int) -> list[Reading]:
    """The controls of a window a user can operate now, at most ``MAX_CONTROLS``."""
    automation, _ = win32._uia()
    root = automation.ElementFromHandle(hwnd)
    if not root:
        return []
    found = root.FindAllBuildCache(_DESCENDANTS, _condition(automation), _request(automation))
    if not found:
        return []
    out = []
    for index in range(min(int(found.Length), MAX_CONTROLS)):
        try:
            out.append(_reading(found.GetElement(index)))
        except Exception:  # noqa: BLE001 - a control that closed while it was read
            continue
    return out


def read_again(element: Any) -> Reading | None:
    """A control as it is now; None when it is gone."""
    if element is None:
        return None
    automation, _ = win32._uia()
    try:
        return _reading(element.BuildUpdatedCache(_request(automation)))
    except Exception:  # noqa: BLE001 - UI Automation answers with an error for a control that closed
        return None


def page_addresses(hwnd: int) -> list[str]:
    """The addresses of the web pages a browser window shows, or else what its text fields hold, the address bar among them."""
    automation, _ = win32._uia()
    root = automation.ElementFromHandle(hwnd)
    if not root:
        return []
    request = automation.CreateCacheRequest()
    request.AddProperty(_VALUE)
    shown = automation.CreatePropertyCondition(_OFFSCREEN, False)

    def of_kind(kind: str) -> Any:
        number = next(number for number, name in CONTROL_TYPES.items() if name == kind)
        return automation.CreateAndCondition(automation.CreatePropertyCondition(_CONTROL_TYPE, number), shown)

    def value(element: Any) -> str:
        return str(element.GetCachedPropertyValue(_VALUE) or "")

    def values(kind: str) -> list[str]:
        found = root.FindAllBuildCache(_DESCENDANTS, of_kind(kind), request)
        return [value(found.GetElement(index)) for index in range(min(int(found.Length), MAX_CONTROLS))] if found else []

    # A page is a document whose value is its address. The first one is found without reading what the page contains;
    # the browser's own panels are documents too, with addresses of their own scheme.
    first = root.FindFirstBuildCache(_DESCENDANTS, of_kind("document"), request)
    if first and value(first).startswith(_PAGE):
        return [value(first)]
    # Without any page, the browser has not opened its tree to others.
    return (first and [page for page in values("document") if page.startswith(_PAGE)]) or values("edit")


def name_at(point: tuple[float, float]) -> str:
    """The name of the control a click at a point of the screen reaches, or "".

    The element under the point is often a text or an icon inside the button
    that takes the click, so its ancestors are looked at up to that button.
    """
    from ctypes import wintypes
    automation, _ = win32._uia()
    element = automation.ElementFromPoint(wintypes.POINT(int(round(point[0])), int(round(point[1]))))
    first = ""
    for _ in range(6):
        if not element:
            break
        name = str(element.CurrentName or "").strip()
        if CONTROL_TYPES.get(int(element.CurrentControlType)) in INTERACTIVE:
            return name or first
        first = first or name
        element = win32._THREAD.walker.GetParentElement(element)
    return first


__all__ = ["INTERACTIVE", "MAX_CONTROLS", "name_at", "page_addresses", "read_again", "read_controls"]
