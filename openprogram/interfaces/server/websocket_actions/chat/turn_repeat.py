"""Recognise a repeated send, and refuse one to a deleted conversation.

A client that lost its connection before the ``chat_ack`` cannot tell
whether its send was accepted, so it repeats the send with the same
``client_request_id``. The execution store keeps that id with the execution
the send admitted, so a repeat is answered ``request_admitted`` with that
execution while the turn runs, after it ended and after a Worker restart;
it never starts a second turn. A repeat that arrives while its first
attempt is still being admitted waits for the outcome
(:func:`one_attempt_at_a_time`): the first attempt may yet be refused, and
the repeat is then the send that counts.

Function runs, retries and edits that carry a ``client_request_id`` are
answered the same way.
"""
from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from .turn_request import _send_chat_error
from .turn_request import client_request_id_of

SESSION_DELETED = "session_deleted"
SESSION_DELETED_ERROR = "This conversation was deleted, so the message was not sent."

#: How long a repeat waits for the first attempt to be admitted or refused.
FIRST_ATTEMPT_WAIT_SECONDS = 60.0

_in_admission: set[tuple[str, str]] = set()
_in_admission_lock = threading.Lock()


class SessionDeleted(RuntimeError):
    """The conversation was deleted while the send was being admitted."""


@asynccontextmanager
async def one_attempt_at_a_time(session_id: str | None, request_id: str | None) -> AsyncIterator[None]:
    """Admit one send at a time per ``client_request_id``.

    The wait holds no thread and no lock. After ``FIRST_ATTEMPT_WAIT_SECONDS``
    the repeat goes on; the run slot and the store's unique index still keep
    it from starting a second turn."""
    if not session_id or not request_id:
        yield
        return
    key = (session_id, request_id)
    deadline = time.monotonic() + FIRST_ATTEMPT_WAIT_SECONDS
    while True:
        with _in_admission_lock:
            entered = key not in _in_admission
            if entered:
                _in_admission.add(key)
        if entered or time.monotonic() >= deadline:
            break
        await asyncio.sleep(0.02)
    try:
        yield
    finally:
        if entered:
            with _in_admission_lock:
                _in_admission.discard(key)


def admitted_send(session_id: str, request_id: str) -> dict:
    """The refusal of a send ``request_id`` already admitted, else ``{}``.

    ``send_not_saved``: the execution ended and its message never reached the
    conversation (its write failed, or it was stopped before a restarted
    Worker wrote it), so the client keeps the text and sends it again under a
    new id. While the execution can still run it is ``request_admitted``: the
    turn writes a missing message itself, and a new send would run it twice.
    A message that was stored and deleted since (a retry replaces a turn that
    only failed) was sent: it is ``request_admitted`` too."""
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.model import TERMINAL_EXECUTION_STATUSES, ExecutionStatus

    store = default_store()
    execution_id = store.execution_for_request(session_id, request_id)
    if execution_id is None:
        return {}
    # Read before the messages: whatever an ended turn stored is there now.
    execution = store.get_execution(execution_id)
    ended_early = (execution is not None and execution.status in TERMINAL_EXECUTION_STATUSES
                   and execution.status is not ExecutionStatus.COMPLETED)
    saved = store.get_execution_input(execution_id) if ended_early else None
    anchors = [node_id for node_id in (saved.user_message_id, saved.assistant_message_id)
               if node_id] if saved is not None else []
    if anchors and not default_db().message_was_written(session_id, anchors):
        return {"code": "send_not_saved",
                "error": "The first attempt to send this message was not saved. Send it again."}
    return {"code": "request_admitted", "execution_id": execution_id,
            "error": "This message was already sent; it is not started twice."}


def repeated_send(session_id: str | None, request_id: str | None) -> dict:
    """The answer to a send whose ``request_id`` was used before, else ``{}``."""
    from openprogram.interfaces.server import server as _s

    if not session_id or not request_id:
        return {}
    return (admitted_send(session_id, request_id)
            or _s.repeated_request_refusal(session_id, f"send:{request_id}") or {})


def refusal_before_open(session_id: str | None, cmd: dict) -> dict:
    """``session_deleted`` or the answer to a repeated send, else ``{}``.

    Asked before the conversation is opened: opening one that was deleted
    would put it back in memory, and a repeated ``/goal`` would run again."""
    from openprogram.interfaces.server import server as _s

    if not session_id:
        return {}
    if _s._session_deleted(session_id):
        return {"code": SESSION_DELETED, "error": SESSION_DELETED_ERROR}
    return repeated_send(session_id, client_request_id_of(cmd))


async def send_refusal(ws, session_id: str | None, refusal: dict) -> None:
    """Send a refusal; it carries no ``retry_query``, so no client queues it."""
    await _send_chat_error(
        ws, session_id, refusal["code"], refusal["error"], display="chat",
        **{name: refusal[name] for name in ("execution_id", "branch_id", "op_id") if refusal.get(name)},
    )
