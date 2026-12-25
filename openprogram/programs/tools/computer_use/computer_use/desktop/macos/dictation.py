"""Text spoken or rewritten with the App's dictation box, written at the cursor of the application in front.

The focused element is read through Accessibility. One line of ordinary
length is typed and anything else is pasted, both with the whole-screen
driver (:mod:`.screen`), whose keys go to the application in front. After a
paste the field is read again: a field that says it is unchanged took
nothing, and the answer says so.

Chrome, and programs made with Electron such as Slack and VS Code, tell
nothing about what is in their windows until a program that assists the user
asks for it. They are asked, and read again for a short time.

``window`` is the process id of the application, since macOS gives the
keyboard to an application. Without the Accessibility permission nothing is
written and the reason is ``no-access``.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable

from ..cross_platform import keys as keymap
from ..cross_platform.base import ComputerUseError
from . import frameworks, screen

MAX_SELECTION_CHARS = 20_000
MAX_TEXT_CHARS = 100_000
#: A longer line is pasted: typing takes 4 ms a character, and the user's own keys could fall between them.
MAX_TYPED_CHARS = 200
#: How long an application may take to answer one Accessibility request.
ANSWER_SECONDS = 0.7
#: How long a Chromium program may take to build what its page tells, before recording and before the text is written.
TARGET_SECONDS = 0.7
FOCUS_SECONDS = 1.5
#: How long the keys of the shortcut may stay down: typed text would combine with them.
RELEASE_SECONDS = 3.0
#: How long the application the text belongs to may take to come to the front.
FORWARD_SECONDS = 1.0

_TEXT_ROLES = frozenset({"AXTextField", "AXTextArea", "AXComboBox"})
_MODIFIERS = keymap.SHIFT | keymap.CONTROL | keymap.OPTION | keymap.COMMAND
_ANY_SOURCE = 0  # kCGEventSourceStateCombinedSessionState


def _attribute(ax, element, name: str) -> Any:
    code, value = ax.AXUIElementCopyAttributeValue(element, name, None)
    return value if code == 0 else None


def _settable(ax, element, name: str) -> bool:
    code, value = ax.AXUIElementIsAttributeSettable(element, name, None)
    return code == 0 and bool(value)


def _focused(ax) -> Any:
    system = ax.AXUIElementCreateSystemWide()
    ax.AXUIElementSetMessagingTimeout(system, ANSWER_SECONDS)
    element = _attribute(ax, system, "AXFocusedUIElement")
    if element is not None:
        ax.AXUIElementSetMessagingTimeout(element, ANSWER_SECONDS)
    return element


def _ask_for_page(ax, pid: int) -> bool:
    """Have a Chromium program build the accessibility tree of its pages; ``False`` for any other program.

    Electron has a request of its own for this. A browser builds it on the one
    that VoiceOver makes, which is made to no other program: one with AppKit
    windows then moves them slowly.
    """
    framework = next(iter(Path(screen.bundle_path(pid) or "/nowhere").glob(
        "Contents/Frameworks/*Framework.framework/Resources/icudtl.dat")), None)
    if framework is None:
        return False
    electron = framework.parts[-3] == "Electron Framework.framework"
    application = ax.AXUIElementCreateApplication(pid)
    ax.AXUIElementSetMessagingTimeout(application, ANSWER_SECONDS)
    # Electron can answer that it does not know the attribute and yet do it, so the answer says nothing.
    ax.AXUIElementSetAttributeValue(application, "AXManualAccessibility" if electron else "AXEnhancedUserInterface", True)
    return True


def _focused_in(ax, owner, seconds: float) -> Any:
    """The focused element of ``owner``, the application in front. A Chromium program that only gives its window
    is asked for more, for ``seconds``; ``None`` when it goes on giving no more."""
    def bare(element) -> bool:
        return element is None or str(_attribute(ax, element, "AXRole") or "") in ("AXWindow", "AXApplication")

    element = _focused(ax)
    if not bare(element) or not _ask_for_page(ax, owner.pid):
        return element
    until = time.monotonic() + seconds
    while bare(element):
        if time.monotonic() >= until:
            return None
        time.sleep(0.1)
        element = _focused(ax)
    return element


def _refusal(ax, owner, element) -> str:
    """Why nothing may be typed into ``element`` of ``owner``; "" when it may."""
    if element is None:
        return "unreadable"
    role = str(_attribute(ax, element, "AXRole") or "")
    if frameworks._SECURE in (role, str(_attribute(ax, element, "AXSubrole") or "")):
        return "password"
    if screen.backend().secure_input():
        return "password"
    if _settable(ax, element, "AXSelectedText"):
        return ""
    if role not in _TEXT_ROLES:
        return "not-text"
    # A terminal's text cannot be set, yet it takes typing. Any other such field is read-only.
    terminal = owner.bundle.lower() in frameworks._SHELL_BUNDLES
    return "" if terminal or _settable(ax, element, "AXValue") else "not-text"


def _selected(ax, element) -> str:
    text = str(_attribute(ax, element, "AXSelectedText") or "") if element is not None else ""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _access() -> Any:
    """The Accessibility framework, or ``None`` without the permission to use it."""
    _, ax, _, _ = screen._frameworks()
    return ax if ax.AXIsProcessTrusted() else None


def target() -> dict[str, Any]:
    """``{window, app, selection, selection_too_long, refused}`` of the application in front."""
    owner = screen.backend().front()
    found = {"window": owner.pid if owner else 0, "app": owner.label if owner else "", "selection": "",
             "selection_too_long": False, "refused": ""}
    ax = _access()
    if ax is None:
        return {**found, "refused": "no-access"}
    if owner is None:
        return {**found, "refused": "no-window"}
    element = _focused_in(ax, owner, TARGET_SECONDS)
    refused = _refusal(ax, owner, element)
    if refused == "password":
        return {**found, "refused": refused}
    selected = _selected(ax, element)
    too_long = len(selected) > MAX_SELECTION_CHARS
    return {**found, "selection": "" if too_long else selected, "selection_too_long": too_long, "refused": refused}


def selection_boxes() -> list[tuple[float, ...]]:
    """Where the selection is on the screen, as one ``(x, y, width, height)``; empty when the application does not say."""
    ax = _access()
    element = _focused(ax) if ax is not None else None
    chosen = _attribute(ax, element, "AXSelectedTextRange") if element is not None else None
    if chosen is None:
        return []
    code, value = ax.AXUIElementCopyParameterizedAttributeValue(element, "AXBoundsForRange", chosen, None)
    if code != 0 or value is None:
        return []
    found, box = ax.AXValueGetValue(value, ax.kAXValueCGRectType, None)
    return [(box.origin.x, box.origin.y, box.size.width, box.size.height)] if found else []


def key_state(key: str) -> Callable[[], bool] | None:
    """A reading of whether ``key``, the last part of an Electron accelerator, is held down; None for another key."""
    from .keyboard import UNMAPPED_KEYCODE, character_key
    name = key.strip().lower()
    if len(name) == 1:
        code, _ = character_key(name)
    else:
        try:
            code = keymap.parse_chord(name).keycode
        except keymap.KeyNameError:
            return None
    if code == UNMAPPED_KEYCODE:
        return None
    _, _, cg, _ = screen._frameworks()
    return lambda: bool(cg.CGEventSourceKeyState(_ANY_SOURCE, code))


def _keys_released(seconds: float) -> bool:
    _, _, cg, _ = screen._frameworks()
    until = time.monotonic() + seconds
    while int(cg.CGEventSourceFlagsState(_ANY_SOURCE)) & _MODIFIERS:
        if time.monotonic() >= until:
            return False
        time.sleep(0.03)
    return True


def _content(ax, element) -> tuple[Any, ...] | None:
    """What tells a changed field from an unchanged one; ``None`` when the field does not say."""
    length, place = _attribute(ax, element, "AXNumberOfCharacters"), _attribute(ax, element, "AXSelectedTextRange")
    if length is None or place is None:
        return None
    return int(length), str(place), _attribute(ax, element, "AXValue")


def _bring_forward(pid: int) -> bool:
    from openprogram.host._platform import front
    desktop = front.desktop()
    if desktop is None or not desktop.activate(pid):
        return False
    until = time.monotonic() + FORWARD_SECONDS
    while time.monotonic() < until:
        owner = screen.backend().front()
        if owner is not None and owner.pid == pid:
            return True
        time.sleep(0.05)
    return False


def insert(text: str, *, window: int = 0, selection: str = "", paste: bool = False) -> dict[str, Any]:
    """Write ``text`` at the cursor: ``{inserted, reason}``. ``window`` and ``selection`` are those of :func:`target`."""
    from openprogram.host._platform import front

    text = text.replace("\r\n", "\n").replace("\r", "\n")

    def refused(reason: str) -> dict[str, Any]:
        return {"inserted": False, "reason": reason}

    if not text or len(text) > MAX_TEXT_CHARS:
        return refused("length")
    ax = _access()
    if ax is None:
        return refused("no-access")
    if not _keys_released(RELEASE_SECONDS):
        return refused("keys-held")
    driver = screen.backend()
    with front.forward():
        owner = driver.front()
        if window and (owner is None or owner.pid != window):
            if not _bring_forward(window):
                return refused("no-window")
            owner = driver.front()
        if owner is None:
            return refused("no-window")
        element = _focused_in(ax, owner, FOCUS_SECONDS)
        if reason := _refusal(ax, owner, element):
            return refused(reason)
        if selection and _selected(ax, element) != selection:
            return refused("selection-changed")
        if selection and "\n" in text and owner.bundle.lower() in frameworks._SHELL_BUNDLES:
            # It would go to the prompt, where a line break runs it.
            return refused("not-pasted")
        try:
            if not paste and "\n" not in text and len(text) <= MAX_TYPED_CHARS:
                driver.type(text)
            else:
                before = _content(ax, element)
                driver.paste(text)
                if before is not None and _content(ax, element) == before:
                    return refused("not-pasted")
        except ComputerUseError:
            return refused("blocked")
    return {"inserted": True, "reason": ""}


__all__ = ["insert", "key_state", "selection_boxes", "target"]
