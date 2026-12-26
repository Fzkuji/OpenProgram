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
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from typing import Any, TypeVar

from openprogram.host._platform.language import Both
from openprogram.state.store.session.conversation_work import run_for_conversation

from .turn_request import _send_chat_error
from .turn_request import client_request_id_of, request_receipt_fields

SESSION_DELETED = "session_deleted"
SESSION_DELETED_ERROR = Both("This conversation was deleted, so the message was not sent.", "这个对话已删除，消息没有发送。")

#: How long a repeat waits for the first attempt to be admitted or refused.
FIRST_ATTEMPT_WAIT_SECONDS = 1.0

# Each duplicate gets its own loop-local notification. Disconnecting or
# timing out one waiter must not cancel the owner or another waiter.
_in_admission: dict[tuple[str, str], set[asyncio.Future[None]]] = {}
_in_admission_lock = threading.Lock()
_T = TypeVar("_T")


class SessionDeleted(RuntimeError):
    """The conversation was deleted while the send was being admitted."""


def _wake(waiter: asyncio.Future[None]) -> None:
    if not waiter.done():
        waiter.set_result(None)


@asynccontextmanager
async def one_attempt_at_a_time(session_id: str | None, request_id: str | None) -> AsyncIterator[bool]:
    """Yield permission to admit, or only to read the durable receipt.

    The first attempt may still be writing, or it may have been refused.
    Wait without occupying a conversation thread. After the deadline a
    duplicate must not open a session, change a goal or start a second run.
    """
    if not isinstance(session_id, str) or not session_id or not request_id:
        yield True
        return
    key = (session_id, request_id)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + FIRST_ATTEMPT_WAIT_SECONDS
    while True:
        with _in_admission_lock:
            if key not in _in_admission:
                _in_admission[key] = set()
                break
            waiters = _in_admission[key]
            waiter = loop.create_future()
            waiters.add(waiter)
        expired = False
        try:
            async with asyncio.timeout_at(deadline):
                await waiter
        except TimeoutError:
            expired = True
        finally:
            with _in_admission_lock:
                waiters.discard(waiter)
        if expired:
            yield False
            return
    try:
        yield True
    finally:
        with _in_admission_lock:
            waiting = tuple(_in_admission.pop(key))
        for waiter in waiting:
            target = waiter.get_loop()
            try:
                target.call_soon_threadsafe(_wake, waiter)
            except RuntimeError:
                if not target.is_closed():
                    raise


async def settle_transition(work: Coroutine[Any, Any, _T]) -> tuple[_T, asyncio.CancelledError | None]:
    """Finish an ownership transition before propagating socket cancellation."""
    task = asyncio.create_task(work)
    interrupted = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            interrupted = exc
    return task.result(), interrupted


async def run_admission(session_id: str | None, run: Callable[..., _T], /, *args, **options) -> _T:
    """A disconnected caller must not release its key while the thread can still write."""
    result, interrupted = await settle_transition(run_for_conversation(session_id, run, *args, **options))
    if interrupted is not None:
        raise interrupted
    return result


async def run_one_attempt(session_id: str | None, request_id: str | None,
                          run: Callable[..., _T], /, *args, **options) -> _T:
    """Share keyed admission across HTTP functions, retries and edits."""
    async with one_attempt_at_a_time(session_id, request_id) as owner:
        if not owner:
            options["lookup_only"] = True
        return await run_admission(session_id, run, *args, **options)


def pending_send() -> dict:
    return {"code": "request_pending", "retry_after_ms": 1000,
            "error": Both("This request is still being admitted.", "这次请求仍在接受中。")}


def admitted_send(session_id: str, request_id: str, fingerprint: str | None = None) -> dict:
    """The refusal of a send ``request_id`` already admitted, else ``{}``.

    A send's message is stored in the transaction that admits it, so an
    admitted send is ``request_admitted``. ``send_not_saved`` is for an
    execution that ended without its message in the conversation, as an
    earlier version could leave one: the client keeps the text and sends it
    again under a new id.
    A message that was stored and deleted since (a retry replaces a turn that
    only failed) was sent: it is ``request_admitted`` too."""
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.model import TERMINAL_EXECUTION_STATUSES, ExecutionStatus

    store = default_store()
    # The receipt and its status come from one read. Only a committed
    # command with matching input may stand in for a new send. Recovery can
    # query the identity alone without claiming an admitted branch.
    receipt = store.request_receipt(session_id, request_id, fingerprint)
    if receipt is None:
        return {}
    matches = receipt.pop("matches")
    if fingerprint is not None and not matches:
        return {"code": "request_conflict", **receipt,
                "error": Both("This request ID is already in use. Check the original message before sending again.",
                              "这个请求 ID 已被使用。再次发送之前，请先检查原来的消息。")}
    if not receipt.get("execution_id"):
        return pending_send()
    status = receipt["status"]
    ended_early = status in TERMINAL_EXECUTION_STATUSES and status != ExecutionStatus.COMPLETED
    saved = store.get_execution_input(receipt["execution_id"]) if ended_early else None
    anchors = [node_id for node_id in (saved.user_message_id, saved.assistant_message_id)
               if node_id] if saved is not None else []
    if anchors and not default_db().message_was_written(session_id, anchors):
        return {"code": "send_not_saved", **receipt,
                "error": Both("The first attempt to send this message was not saved. Send it again.",
                              "第一次发送的这条消息没有保存。请重新发送。")}
    return {"code": "request_admitted", **receipt,
            "error": Both("This message was already sent; it is not started twice.", "这条消息已经发送过，不会再次开始。")}


def repeated_send(session_id: str | None, request_id: str | None, fingerprint: str | None,
                  lookup_only: bool = False) -> dict:
    """The answer to a send whose ``request_id`` was used before, else ``{}``."""
    from openprogram.interfaces.server import server as _s

    if session_id and request_id:
        refusal = _s.repeated_request_refusal(session_id, f"send:{request_id}", fingerprint=fingerprint)
        if refusal:
            return refusal
    return pending_send() if lookup_only else {}


def refusal_before_open(session_id: str | None, cmd: dict, fingerprint: str | None,
                        lookup_only: bool = False) -> dict:
    """``session_deleted`` or the answer to a repeated send, else ``{}``.

    Asked before the conversation is opened: opening one that was deleted
    would put it back in memory, and a repeated ``/goal`` would run again."""
    from openprogram.interfaces.server import server as _s

    if not session_id:
        return {}
    if _s._session_deleted(session_id):
        return {"code": SESSION_DELETED, "error": SESSION_DELETED_ERROR}
    return repeated_send(session_id, client_request_id_of(cmd), fingerprint, lookup_only)


async def send_refusal(ws, session_id: str | None, refusal: dict) -> None:
    """Send a refusal; it carries no ``retry_query``, so no client queues it."""
    await _send_chat_error(
        ws, session_id, refusal["code"], refusal["error"], display="chat",
        **request_receipt_fields(refusal),
        **{name: refusal[name] for name in ("branch_id", "op_id") if refusal.get(name)},
    )
