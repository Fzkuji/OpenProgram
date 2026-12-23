"""Messages the person sends while an outside agent's turn runs"""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any, Callable, Iterator, NamedTuple

_log = logging.getLogger(__name__)


class Steer(NamedTuple):
    #: The message's node in the conversation.
    message_id: str
    text: str
    #: Its pictures, each ``{"path", "media_type"}``.
    images: list[dict]


def taken(req: Any, execution_context: dict, *, assistant_msg_id: str, blocks: list[dict],
          on_event: Callable[[dict], None], images: bool = True) -> Iterator[Steer]:
    """Take what the person sent since the last look, each recorded and shown in the
    reply just before it is yielded for the engine to pass on.

    An outside agent has no safe points of OpenProgram's own, so its engine
    looks here while it waits. ``images`` says the engine passes pictures on.
    """
    hook = execution_context.get("safe_point_hook")
    waiting = execution_context.get("steer_inputs")
    if hook is None or not hasattr(hook, "take_open_steers") or not isinstance(waiting, list):
        return
    try:
        hook.take_open_steers()
    except Exception:  # noqa: BLE001 - steering waits for the next look
        _log.debug("steering not read", exc_info=True)
        return
    if not waiting:
        return
    pictures: dict[str, list[dict]] = {}
    for entry in waiting:
        payload = entry.get("payload") if isinstance(entry, dict) else None
        if isinstance(payload, dict) and isinstance(entry.get("command_id"), str):
            pictures[entry["command_id"]] = [
                image for image in payload.get("images") or [] if isinstance(image, dict) and image.get("path")
            ]
    from openprogram.runtime.context import session_database
    from openprogram.runtime.conversation.turn_runtime.loop_runner import _steering_source

    take, delivered = _steering_source(
        req, model=SimpleNamespace(input=["text", "image"] if images else ["text"]),
        db=session_database.turn_store(req.session_id), assistant_msg_id=assistant_msg_id,
        execution_context=execution_context,
    )
    for message in asyncio.run(take()):
        frame = delivered.pop(message.recorded_as, None)
        if frame is None:
            continue
        blocks.append({"type": "steering", "message_id": frame["msg_id"],
                       "text": frame["content"], "timestamp": frame["timestamp"]})
        on_event({"type": "chat_response", "data": frame})
        yield Steer(str(frame["msg_id"]), str(frame["content"]),
                    pictures.get(str(frame.get("command_id")), []))


__all__ = ["Steer", "taken"]
