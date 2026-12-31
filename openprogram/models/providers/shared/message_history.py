"""The messages of the conversations being sent, and what is known of each.

One :class:`~.list_values.KeptLists` for every reader of a request's
messages: their token counts and sizes (``runtime.context.request_history``),
the tools they loaded (``tool_loads``), the instruction files they carry
(``tool_attachments``) and their wire form (``wire_history``).
"""
from __future__ import annotations

from typing import Any

from ..types import AssistantMessage, ToolResultMessage, UserMessage
from .list_values import MESSAGE_BYTES, KeptLists, ListView

_TEXTS = ("text", "thinking", "thinking_signature", "data", "content")


def message_bytes(message: Any) -> int:
    """About what a message's text and media hold in memory."""
    content = message.get("content") if isinstance(message, dict) else getattr(message, "content", None)
    if isinstance(content, str):
        return len(content)
    total = 0
    for block in content or ():
        fields = block if isinstance(block, dict) else getattr(block, "__dict__", None) or {}
        for name in _TEXTS:
            value = fields.get(name)
            if isinstance(value, str):
                total += len(value)
        arguments = fields.get("arguments")
        if arguments:
            total += len(str(arguments))
    return total


MESSAGES = KeptLists(message_bytes, item_bytes=MESSAGE_BYTES)


def history(messages: Any) -> ListView:
    """What is known of a request's ``messages``, a list or what this
    returned for it. They are finished: a reply still being streamed is not
    one of them (``list_values``)."""
    if isinstance(messages, ListView):
        return messages
    return MESSAGES.view(messages if type(messages) is list else list(messages or ()))


def _same(one: Any, other: Any) -> bool:
    """Whether two messages are the same to every reader: equal, and equal as
    text where a value may be anything (``1 == True``)."""
    return type(one) is type(other) and one == other and _open_values(one) == _open_values(other)


def _open_values(message: Any) -> str:
    values = [arguments for block in message.content if (arguments := getattr(block, "arguments", None))] \
        if isinstance(message, AssistantMessage) else getattr(message, "details", None)
    return repr(values) if values else ""


def known_messages(messages: list[Any]) -> list[Any]:
    """A history rendered from the store, with the messages an earlier request
    already sent in place of their equals: a new turn keeps what was worked
    out for the turns before it."""
    return MESSAGES.known(messages, _same)


def is_user(message: Any) -> bool:
    return (message.get("role") if isinstance(message, dict) else getattr(message, "role", None)) == "user"


def is_from_someone(message: Any) -> bool:
    """A user-role message that is not a runtime note."""
    return is_user(message) and not getattr(message, "synthetic_note", False)


def needs_validation(message: Any) -> bool:
    """Whether a message is not one of the request's own types yet."""
    return not isinstance(message, (UserMessage, AssistantMessage, ToolResultMessage))


__all__ = ["MESSAGES", "history", "is_from_someone", "is_user", "known_messages", "message_bytes", "needs_validation"]
