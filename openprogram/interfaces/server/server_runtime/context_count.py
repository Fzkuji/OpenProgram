"""The count of a conversation's context follows the conversation.

Two announcements say that the count on the shown branch may be another one
now, whoever caused it: the store's, that the line of the branch moved
(``LINE_MOVED_TOPIC``), and the one that a turn ended or gave its branch back
(``TURN_ENDED_TOPIC``). A move raises ``_context_rev`` at once, so every reader
knows that the last count was of another line; :func:`count` then makes the new
one beside the conversation, once for announcements that come together.

A change that moves no message (a compaction, another model, the card of a
sub-agent) is counted by who makes it (``refresh_context_stats``).
"""
from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable

from openprogram.host._platform import changes
from openprogram.state.store.session.change_notices import LINE_MOVED_TOPIC
from openprogram.state.store.session.conversation_work import run_beside_conversation

from .. import server as state
from .context_stats import _counted_head, counting, estimate, is_behind, note_change

_log = logging.getLogger(__name__)

#: Announcements within this long are one count: a turn's end releases its
#: token and its claim, a switch writes the head and then the branch's settings.
SETTLE_SECONDS = 0.05

_lock = threading.Lock()
#: The conversations whose count is still to begin, and those being counted.
_due: set[str] = set()
_running: set[str] = set()


def pending(session_id: str) -> bool:
    """Whether a count is on its way: clients are sent it when it is made."""
    with _lock:
        return session_id in _due or session_id in _running


def follow(loop: asyncio.AbstractEventLoop) -> Callable[[], None]:
    """Count when a conversation open here moves or a turn of it ends; returns the unsubscribe."""
    from openprogram.runtime.execution.run_control.tokens import TURN_ENDED_TOPIC

    async def soon(session_id: str) -> None:
        await asyncio.sleep(SETTLE_SECONDS)
        await run_beside_conversation(session_id, count, session_id)

    def due(keys: tuple[str, ...]) -> None:
        for session_id in keys:
            if session_id not in state._sessions:
                continue
            with _lock:
                if session_id in _due:
                    continue
                _due.add(session_id)
            work = soon(session_id)
            try:
                asyncio.run_coroutine_threadsafe(work, loop)
            except RuntimeError:  # the server is stopping
                work.close()
                with _lock:
                    _due.discard(session_id)

    def moved(keys: tuple[str, ...]) -> None:
        for session_id in keys:
            note_change(state._sessions.get(session_id))
        due(keys)

    unsubscribes = (changes.subscribe(LINE_MOVED_TOPIC, moved), changes.subscribe(TURN_ENDED_TOPIC, due))

    def unsubscribe() -> None:
        for each in unsubscribes:
            each()

    return unsubscribe


def count(session_id: str) -> None:
    """Make the count that is due now, if one is."""
    with _lock:
        _due.discard(session_id)
        _running.add(session_id)
    try:
        conv = state._sessions.get(session_id)
        if conv is not None:
            with counting(session_id):
                _count(session_id, conv)
    except Exception:  # noqa: BLE001 - derived; the next announcement counts again
        _log.warning("context of %s not counted", session_id, exc_info=True)
    finally:
        with _lock:
            _running.discard(session_id)


def _count(session_id: str, conv: dict) -> None:
    from openprogram.interfaces.server.websocket_actions.chat.context_usage import record_ended_turn
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.branch_holder import holder

    if holder(default_store(), session_id) is not None:
        # A turn that goes on along the counted line reports its own requests.
        # One on another line (a retry, an edit, a branch switched to) is shown
        # with the count of the line that was left until its first reply.
        if is_behind(conv) and not _goes_on(session_id, conv):
            estimate(session_id)
        return
    # A report of a branch that was left says nothing of the shown one.
    branch_id, msg_id, usage = conv.pop("_turn_usage", None) or (None, "", None)
    counted = (conv.get("_last_context_stats") or {}).get("head_id")
    if usage is not None and not is_behind(conv) and branch_id == (state._selected_branch(session_id) or ""):
        record_ended_turn(session_id, conv, msg_id, usage)
    elif is_behind(conv) or _counted_head(session_id) != counted:
        estimate(session_id)


def _goes_on(session_id: str, conv: dict) -> bool:
    """Whether the shown branch still holds the message the last count ended at."""
    from openprogram.runtime.context.session_database import default_db

    stats = conv.get("_last_context_stats")
    if not stats:
        return True  # nothing counted yet: a new conversation shows its draft's estimate
    counted, head = stats.get("head_id"), _counted_head(session_id)
    return bool(counted and head) and (
        counted == head or default_db().has_persisted_ancestor(session_id, counted, head))
