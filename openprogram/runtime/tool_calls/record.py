"""What the record of a call keeps of its result, for every later request to send again."""
from __future__ import annotations

import json
import logging
from typing import Any, Callable

_log = logging.getLogger(__name__)

#: The text of a result that was media alone, when no file of it could be written.
MEDIA_NOT_KEPT = "[the media this call returned could not be kept]"


def text_to_keep(result: Any) -> str:
    """The text of ``result`` exactly as the model read it.

    It is never a preview: a cut text would hide the rest from the model and
    change the request bytes after the turn that ran the tool, which the
    provider then reads again uncached. Size is bounded once, where the
    result is made (``agent.loop.tool_dispatch._as_stored``), and only
    compaction replaces an old result. A result of media alone has no text.
    """
    if result is None or isinstance(result, str):
        return result or ""
    content = getattr(result, "content", None)
    if isinstance(content, (list, tuple)):
        return "\n".join(text for text in (getattr(block, "text", None) for block in content) if text)
    try:
        return json.dumps(result, default=str)
    except (TypeError, ValueError, RecursionError):
        return str(result)


def status_at_end(is_error: bool, outcome: str | None) -> str:
    """The ``status`` of a call's record once the model has its result. Whether
    the tool ran at all is what ``outcome`` says."""
    if outcome == "cancelled":
        return "cancelled"
    return "error" if is_error or outcome == "failed" else "completed"


def to_keep(result: Any, session_directory: Callable[[], Any]) -> tuple[str, list[dict]]:
    """``(text, media)`` of ``result``: its text, and where its images, audio
    and video now are in the conversation's folder (``metadata.media``).
    ``session_directory`` gives that folder, or None; it is asked for media only."""
    text = text_to_keep(result)
    content = getattr(result, "content", None)
    if not isinstance(content, (list, tuple)) or not any(getattr(block, "data", None) for block in content):
        return text, []
    media: list[dict] = []
    try:
        from openprogram.state.store.session.files.media import records_for_blocks

        directory = session_directory()
        media = records_for_blocks(directory, content) if directory else []
    except Exception:  # noqa: BLE001 - the turn goes on without the copy
        _log.warning("tool result media not kept", exc_info=True)
    return text or ("" if media else MEDIA_NOT_KEPT), media
