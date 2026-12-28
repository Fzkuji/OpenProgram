"""OpenProgram's own bundle prefix and matching against user-configured ``computer_use.refused_apps``.

Pure standard library: safe to import on any platform and before any macOS
frameworks are loaded.
"""
from __future__ import annotations

OWN_PREFIX = "ai.openprogram."


def is_refused(bundle: str, name: str = "", *, refused: frozenset[str] = frozenset()) -> bool:
    """Whether an application matches the owner's explicit ``computer_use.refused_apps`` list."""
    if not refused:
        return False
    names = {candidate for candidate in ((bundle or "").strip().lower(), (name or "").strip().lower()) if candidate}
    return bool(names & refused)


def hidden_from_capture(bundle: str, name: str = "", *, refused: frozenset[str] = frozenset()) -> bool:
    """Whether an application's windows stay out of a capture: OpenProgram itself or user-refused apps."""
    return (bundle or "").strip().lower().startswith(OWN_PREFIX) or is_refused(bundle, name, refused=refused)


def hidden_on_windows(*names: str, refused: frozenset[str] = frozenset()) -> bool:
    """Whether a Windows application matches the owner's explicit ``computer_use.refused_apps`` list."""
    if not refused:
        return False
    found = {name.strip().lower() for name in names if name and name.strip()}
    return bool(found & refused)


__all__ = ["OWN_PREFIX", "hidden_from_capture", "hidden_on_windows", "is_refused"]
