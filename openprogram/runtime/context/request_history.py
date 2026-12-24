"""What a request's history costs, kept between the requests of a branch.

The budget, the window's occupancy, the compaction check, the correction by
the provider's own count and the memory bound of the remembered requests all
ask how large the messages are. They read one count per message and its
running sum from here, so a step of a turn counts the messages it added.

The values are kept by the messages themselves
(``models.providers.shared.message_history``): a history whose start did not
change keeps its counts, whoever asks and in whatever list it is held. A
message that was shortened, lost its media, was summarised or belongs to
another branch is another object, so its count is made anew from there on.
No caller announces a change.

Only the messages of a request belong here: finished message objects that
are not altered any more. The reply being streamed is counted apart
(:func:`~openprogram.runtime.context.token_accounting.tokens.estimate_message_tokens`),
as are the rows a page or the Context panel renders for display.
"""
from __future__ import annotations

from typing import Any, Optional

from openprogram.models.providers.shared import message_history, refused_images, wire_history
from openprogram.models.providers.shared.message_history import history, is_user, message_bytes
from openprogram.runtime.context.token_accounting import tokens as _tokens


def message_tokens(message: Any) -> int:
    return _tokens.estimate_message_tokens(message)


def history_tokens(messages: Any) -> int:
    """The estimate of a request's ``messages``:
    ``tokens.estimate_history_tokens`` with the counts already made."""
    return history(messages).total(message_tokens)


def running_tokens(messages: Any) -> list[int]:
    """The estimate of the messages up to and including each one."""
    return history(messages).running(message_tokens)


def history_bytes(messages: Any) -> int:
    """About what the messages' text and media hold in memory."""
    return history(messages).total(message_bytes)


def user_positions(messages: Any) -> list[int]:
    """Where the user messages are, the runtime's notes among them."""
    return history(messages).where(is_user)[0]


def drop_unused() -> int:
    """Drop what no request read for ``list_values.MAX_AGE_S``."""
    return message_history.MESSAGES.drop_unused() + wire_history.drop_unused() + refused_images.drop_unused()


def forget(messages: Optional[list[Any]] = None) -> None:
    """Drop everything kept, or what is kept of the conversation whose
    history starts as ``messages`` do."""
    if messages is None:
        message_history.MESSAGES.clear()
        wire_history.forget()
        refused_images.forget()
    elif messages:
        for first in (messages[0], *refused_images.sent_for(messages[0])):
            message_history.MESSAGES.forget(first)
            wire_history.forget(first)


__all__ = ["drop_unused", "forget", "history", "history_bytes", "history_tokens", "message_tokens",
           "running_tokens", "user_positions"]
