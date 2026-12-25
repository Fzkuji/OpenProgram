"""Transcript notices — system rows (``local_command`` envelope) for
goal events."""
from __future__ import annotations

import logging
from typing import Callable, Optional

_log = logging.getLogger(__name__)


def _emit_goal_notice(session_id: str, content: str, content_zh: str = "",
                      on_event: Optional[Callable] = None) -> None:
    """One system row in the transcript (``local_command`` envelope,
    webui broadcast; best-effort — absent server is a no-op). Callers
    inside a turn pass ``on_event`` so the row reaches that turn's own
    event stream as well as the broadcast. It goes to every client, so it
    carries the Chinese text beside the English one."""
    payload = {
        "type": "local_command",
        "session_id": session_id,
        "content": content,
        **({"content_zh": content_zh} if content_zh else {}),
    }
    if on_event is not None:
        try:
            on_event({"type": "chat_response", "data": dict(payload)})
        except Exception:
            _log.debug("goal notice emit failed", exc_info=True)
    try:
        from openprogram.runtime import interface_link
        interface_link.broadcast({"type": "chat_response", "data": payload})
    except Exception:
        # No interface may be running (CLI, tests).
        _log.debug("goal notice broadcast failed session=%s", session_id, exc_info=True)

