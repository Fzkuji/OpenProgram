"""What a client asks of a conversation of the form before this one waits until the conversation has a record.

A command or a request is looked at once, before anything handles it, so no
handler has to know that form. The wait is in a thread: the event loop goes on.
One that cannot be converted answers with why, never as if it were not there.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from typing import Any
from urllib.parse import unquote

from openprogram.host._platform.language import Both, said
from openprogram.state.store.record import old_form
from openprogram.state.store.record.record import RECORD, conversations_root, folder_name

#: These work on the old form as it is, or name a conversation without reading it.
_AS_IT_IS = frozenset({"delete_session"})
_AS_IT_IS_PATHS = frozenset({"/api/sessions/delete"})
_IN_PATH = re.compile(r"/(?:sessions?|conversations|ws/live-control)/([^/]+)")
#: A request body longer than this is not looked at.
_BODY = 1_000_000


async def have_record(session_id: Any) -> None:
    """Wait until this conversation has a record, if it is of the old form. :class:`old_form.StillOld` when it stays there."""
    if isinstance(session_id, str) and _has_none(session_id):
        await asyncio.to_thread(old_form.bring, conversations_root(), session_id)


def _has_none(session_id: str) -> bool:
    return bool(session_id) and os.path.basename(session_id) == session_id and not os.path.exists(
        conversations_root() / folder_name(session_id) / RECORD)


async def before_command(cmd: dict[str, Any]) -> None:
    if cmd.get("action") not in _AS_IT_IS:
        await have_record(cmd.get("session_id"))


def explanation(error: old_form.StillOld) -> dict[str, Any]:
    """``code``, ``message`` and ``retryable`` of the answer."""
    if error.reason:
        return {"code": "conversation_not_converted", "retryable": False, "message":
                Both(f"This conversation could not be brought into the new form ({error.reason[:120]}). It is kept unchanged.",
                     f"这个对话无法转换为新的格式（{error.reason[:120]}）。它保持不变。")}
    return {"code": "conversation_converting", "retryable": True, "message":
            Both("This conversation is being brought into the new form. Try again in a moment.",
                 "这个对话正在转换为新的格式。请稍后重试。")}


async def still_old(_request: Any, error: old_form.StillOld) -> Any:
    from starlette.responses import JSONResponse

    about = explanation(error)
    message = said(about["message"])
    return JSONResponse({"error": message, **about, "message": message}, status_code=409)


class OldConversationMiddleware:
    """:func:`have_record` for the conversation in the path of a request, and while some wait for the one in its body."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self._some_wait = True

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        path = scope.get("path") or ""
        if scope["type"] not in ("http", "websocket") or "/api/" not in path and not path.startswith("/ws/") or path in _AS_IT_IS_PATHS:
            await self.app(scope, receive, send)
            return
        try:
            if (named := _IN_PATH.search(path)) is not None:
                await have_record(unquote(named[1]))
            elif self._some_wait and scope["type"] == "http" and _is_short_json(scope):
                self._some_wait = await asyncio.to_thread(old_form.any_left, conversations_root())
                if self._some_wait:
                    receive, body = await _read(receive)
                    await have_record(body.get("session_id") or body.get("_session_id"))
        except old_form.StillOld as error:
            if scope["type"] == "http":
                await (await still_old(None, error))(scope, receive, send)
                return
        await self.app(scope, receive, send)


def _is_short_json(scope: dict[str, Any]) -> bool:
    headers = dict(scope.get("headers") or ())
    length = headers.get(b"content-length", b"")
    return b"json" in headers.get(b"content-type", b"") and length.isdigit() and 0 < int(length) <= _BODY


async def _read(receive: Any) -> tuple[Any, dict[str, Any]]:
    """The body as an object, and what hands the same messages on to the route."""
    messages = [await receive()]
    while messages[-1]["type"] == "http.request" and messages[-1].get("more_body"):
        messages.append(await receive())
    left = list(messages)

    async def again() -> Any:
        return left.pop(0) if left else await receive()
    try:
        body = json.loads(b"".join(message.get("body") or b"" for message in messages))
    except ValueError:
        body = None
    return again, body if isinstance(body, dict) else {}


__all__ = ["OldConversationMiddleware", "before_command", "explanation", "have_record", "still_old"]
