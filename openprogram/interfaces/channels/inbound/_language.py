"""The language a chat is answered in: the one the person writes.

A reply of OpenProgram itself, such as the receipt of ``/stop``, comes in the
language of the message it answers. A command tells no language, so the one
last seen in the chat holds; after a restart it is read from what the
conversation is called, and where nothing is known the user's setting counts
(``state/user/language.py``). What the Agent writes is its own affair.

A post that answers no message, such as a question of a running turn, asks
:func:`of_chat`.
"""
from __future__ import annotations

import re
import threading
from collections import OrderedDict

from openprogram.host._platform import language

#: Chats whose language is kept in memory.
MOST = 2000
#: Fewer words than this, such as "ok", do not turn a Chinese chat into an English one.
FEW_WORDS = 3

_lock = threading.Lock()
_known: OrderedDict[tuple[str, str, str], str] = OrderedDict()
_NOT_WORDS = re.compile(r"```.*?```|`[^`]*`|https?://\S+|<[^>\s]*>|@\S+|/\S*", re.DOTALL)


def _told(text: str, before: str, *, command: bool) -> str:
    """The language ``text`` is written in; ``""`` when it does not tell."""
    words = _NOT_WORDS.sub(" ", text or "")
    found = language.of_text(words)
    if found == "en" and (command or before == "zh") and len(words.split()) < FEW_WORDS:
        return ""
    return found


def _keep(chat: tuple[str, str, str], found: str) -> None:
    with _lock:
        _known[chat] = found
        _known.move_to_end(chat)
        while len(_known) > MOST:
            _known.popitem(last=False)


def hear(channel: str, account_id: str, peer_id: str, text: str, *, peer_kind: str = "direct", command: bool = False) -> str:
    """The language to answer ``text`` in, kept for what follows in the chat."""
    chat = (channel, account_id, str(peer_id))
    with _lock:
        before = _known.get(chat, "")
    found = _told(text, before, command=command)
    if found or before:
        _keep(chat, found or before)  # A chat that is in use stays among the ones that are kept.
    return found or before or of_chat(channel, account_id, peer_id, peer_kind=peer_kind)


def of_chat(channel: str, account_id: str, peer_id: str, *, peer_kind: str = "direct", session_id: str = "") -> str:
    """The language of a chat for a post that answers no message there."""
    chat = (channel, account_id, str(peer_id))
    with _lock:
        known = _known.get(chat, "")
    if known:
        return known
    found = _of_conversation(channel, account_id, str(peer_id), peer_kind, session_id)
    if found:
        _keep(chat, found)
        return found
    from openprogram.state.user.language import of_user

    return of_user()


def _of_conversation(channel: str, account_id: str, peer_id: str, peer_kind: str, session_id: str) -> str:
    """From the title and first words of the chat's conversation, which one read of its row gives."""
    try:
        if not session_id:
            from openprogram.interfaces.channels.inbound._conversation import _route

            route = _route(channel, account_id, {"kind": peer_kind or "direct", "id": peer_id}, rotate=False)
            if isinstance(route, str):
                return ""
            session_id = route[1]
        from openprogram.runtime.context.session_database import default_db

        row = default_db().get_session(session_id) or {}
        return _told(f"{row.get('title') or ''} {row.get('preview') or ''}", "", command=True)
    except Exception:  # noqa: BLE001 - the language of a reply never keeps the reply from being sent
        return ""


__all__ = ["hear", "of_chat"]
