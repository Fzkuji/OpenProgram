"""How a client reads the answer to a ``chat`` command that was not admitted.

The Worker answers a send that never reached the ``chat`` handler in one of
three frames, and none of them is a ``chat_response``:

* ``{"type": "error", "error": "forbidden", "action": "chat", ...}``: the
  connection's access does not cover the command. The identifiers are at the
  top of the frame and there is no ``data``.
* ``action_error``: the Worker takes no commands now. Sent before dispatch.
* ``operation_error``: the command failed. Its ``code`` says whether the
  handler had started; once it had, the turn may be running.

An answer belongs to one transmission: it names the action, the conversation
and the ``request_id`` of that transmission, and a ``client_request_id``, when
it carries one, is the send's. Anything else says nothing about the send. A
send that was acknowledged is past refusal, so callers ask only before it.
Refusing a repeat does not say that the transmission before it ran nothing.

:data:`SEND_REFUSALS` is the one list of codes that prove that nothing ran,
with the sentence for each in both languages.
``scripts/generators/wire_types.py`` writes it for the other clients;
``tests/fixtures/sending/refusal_frames.json`` holds the frames every client
is tested with.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, TypedDict


class SendRefusal(TypedDict):
    #: What the client shows. The Worker's own detail names scopes and other
    #: conversations, so it is never shown.
    message: str
    message_zh: str
    #: Whether the same send can succeed later without a change.
    retryable: bool


SEND_REFUSALS: dict[str, SendRefusal] = {
    "forbidden": {
        "message": "The message was not sent: your access does not allow sending in this conversation.",
        "message_zh": "消息未发送：你的访问权限不允许在这个对话中发送消息。",
        "retryable": False,
    },
    "invalid_request": {
        "message": "The message was not sent: the Worker could not read the request.",
        "message_zh": "消息未发送：Worker 无法读取这次请求。",
        "retryable": False,
    },
    "machine_unreachable": {
        "message": "The message was not sent: the computer that holds this conversation is not connected.",
        "message_zh": "消息未发送：保存这个对话的电脑没有连接。",
        "retryable": True,
    },
    "ui_verification_active": {
        "message": "The message was not sent: OpenProgram is checking an update. Send it again when the check has ended.",
        "message_zh": "消息未发送：OpenProgram 正在检查更新，检查结束后可以重新发送。",
        "retryable": True,
    },
    "unknown_action": {
        "message": "The message was not sent: this Worker does not take messages.",
        "message_zh": "消息未发送：这个 Worker 不接收消息。",
        "retryable": False,
    },
    "worker_stopping": {
        "message": "The message was not sent: OpenProgram is restarting. Send it again once it is connected.",
        "message_zh": "消息未发送：OpenProgram 正在重启，重新连接后可以重新发送。",
        "retryable": True,
    },
}


@dataclass(frozen=True)
class SendAnswer:
    """``refused``: nothing ran. Otherwise the outcome is unknown."""

    code: str
    refused: bool
    message: str = ""
    message_zh: str = ""
    retryable: bool = False


def send_answer(frame: dict, *, session_id: str, request_id: str, client_request_id: str = "",
                action: str = "chat", repeated: bool = False) -> SendAnswer | None:
    """What ``frame`` says about this transmission; ``None`` when it is about something else.

    ``repeated``: an earlier transmission of the send had no definite answer
    and may have been taken, so a refusal of this one leaves the outcome open.

    The same frames answer any other ``action``; only the messages speak of a send."""
    kind = frame.get("type")
    if kind == "error":
        # The connection of a computer in the mesh reports its stream errors
        # under the same type, with the turn's payload in ``data``.
        if frame.get("error") != "forbidden" or "data" in frame:
            return None
        source: Any = frame
        code: Any = "forbidden"
    elif kind in ("action_error", "operation_error"):
        source = frame.get("data")
        if not isinstance(source, dict):
            return None
        code = source.get("code")
    else:
        return None
    if (source.get("action") != action or not session_id or source.get("session_id") != session_id
            or not request_id or source.get("request_id") != request_id
            or source.get("client_request_id", client_request_id) != client_request_id):
        return None
    refusal = SEND_REFUSALS.get(code) if isinstance(code, str) else None
    if refusal is None or repeated:
        return SendAnswer(code=code if isinstance(code, str) else "", refused=False)
    return SendAnswer(code=code, refused=True, **refusal)


__all__ = ["SEND_REFUSALS", "SendAnswer", "SendRefusal", "send_answer"]
