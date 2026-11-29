"""The co-author trailer OpenProgram asks for on a commit the agent writes.

The environment block tells the model to end its commit messages with it,
and ``/commit-message`` appends it to the candidate it generates. The
``git.co_author`` setting turns both off.
"""
from __future__ import annotations

import logging

_log = logging.getLogger(__name__)


#: The identity on the trailer. One fixed name, not the model's: the
#: environment block carries it, and a name that changed with the model
#: would rebuild the prompt whenever the conversation switches model.
CO_AUTHOR_NAME = "OpenProgram"
CO_AUTHOR_EMAIL = "noreply@openprogram.dev"


def co_author_trailer(*, enabled: bool | None = None) -> str | None:
    """`Co-Authored-By: OpenProgram <noreply@openprogram.dev>`, or None when off.

    ``enabled`` defaults to the ``git.co_author`` setting.
    """
    if enabled is None:
        enabled = _co_author_enabled()
    if not enabled:
        return None
    return f"Co-Authored-By: {CO_AUTHOR_NAME} <{CO_AUTHOR_EMAIL}>"


def _co_author_enabled() -> bool:
    try:
        from openprogram.state import config as user_config

        return bool((user_config.read_config().get("git", {}) or {}).get("co_author", True))
    except Exception:
        _log.debug("git.co_author unreadable; attribution stays on", exc_info=True)
        return True
