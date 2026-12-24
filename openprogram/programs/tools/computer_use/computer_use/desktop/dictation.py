"""Text spoken or rewritten with the App's dictation box, written in the program in front, on every system.

Windows writes through ``windows/dictation.py``, a Mac through
``macos/dictation.py`` and Linux on X11 through ``linux/dictation.py``. Each
offers the same three calls:

``target()``
    ``{window, app, selection, selection_too_long, refused}`` of the window in front, before the box records.
``insert(text, window=, selection=, paste=)``
    ``{inserted, reason}``. Every reason leaves the text to the App, which copies it and says why.
``key_state(key)``
    A reading of whether a key is held down, so that a shortcut can be held while speaking.

Where nothing can be written, as under Wayland, ``target`` gives ``None`` and
``insert`` gives the reason ``unsupported``.
"""
from __future__ import annotations

import platform
from typing import Any, Callable


def _system():
    """This system's module, or ``None`` where text cannot be written into other programs."""
    system = platform.system()
    if system == "Windows":
        from .windows import dictation
        return dictation
    if system == "Darwin":
        from .macos import dictation, frameworks
        return dictation if frameworks.support()["available"] else None
    if system == "Linux":
        from .linux import dictation, x11
        return dictation if x11.support()["available"] else None
    return None


def target() -> dict[str, Any] | None:
    module = _system()
    return module.target() if module is not None else None


def insert(text: str, *, window: int = 0, selection: str = "", paste: bool = False) -> dict[str, Any]:
    module = _system()
    if module is None:
        return {"inserted": False, "reason": "unsupported"}
    return module.insert(text, window=window, selection=selection, paste=paste)


def key_state(key: str) -> Callable[[], bool] | None:
    """Reads whether ``key``, the last part of an Electron accelerator, is down; ``None`` where that cannot be read."""
    module = _system()
    return module.key_state(key) if module is not None else None


__all__ = ["insert", "key_state", "target"]
