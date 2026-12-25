"""The language of this computer's user, for whatever no client asks for.

``OPENPROGRAM_LANG`` for one start, else the setting ``interface.language``,
else the computer's. The command line and the terminal interface show it; a
chat channel uses it for a person whose messages do not tell theirs. The web
page and the phone App name their own with every request
(``interfaces/server/client_language.py``).
"""
from __future__ import annotations

import json

from openprogram.host._platform import language


def setting() -> str:
    """``auto``, ``en`` or ``zh``; what an earlier version kept for the terminal interface alone counts
    until the setting is written."""
    from openprogram.state.user.config import read_config

    interface = read_config().get("interface")
    chosen = interface.get("language") if isinstance(interface, dict) else None
    if chosen is None:
        from openprogram.state.paths import get_state_dir

        try:
            chosen = json.loads((get_state_dir() / "cli-config.json").read_text(encoding="utf-8")).get("language")
        except (OSError, ValueError, AttributeError):
            chosen = None
    return language.code_of(chosen) or "auto"


def of_user() -> str:
    """``en`` or ``zh``."""
    once = language.from_environment()
    if once:
        return once
    try:
        return language.chosen(setting())
    except Exception:  # noqa: BLE001 - a config that cannot be read is told by what needs it
        return language.chosen()


__all__ = ["of_user", "setting"]
