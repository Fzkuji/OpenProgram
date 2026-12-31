"""What happens after an execution event is written.

Each lifecycle event updates the assistant message it belongs to and tells
connected clients. A single thread in the worker follows the event table in
memory. An execution's ending has effects that must not be lost with that
memory: it is marked owed in the execution's row by the commit that ends it
(``ExecutionStore._transition_execution``) and ``settle_ending`` applies it and
clears the mark, in the turn's own thread, in the event thread or in the next
Worker. Every effect is repeatable and guarded by the execution's current
version, so running one again is harmless.

What the ending makes of the reply is written in that commit itself
(``write_reply_with_ending``): no process, however it dies, leaves a reply that
is over beside an execution that runs, or the other way round. What follows
from it, such as the status of the conversation, the frames and the engines,
is settled after it.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Mapping

from .model import ExecutionEvent, ExecutionRecord, ExecutionStatus, TERMINAL_EXECUTION_STATUSES


_RUNNING_STATUSES = {"queued", "running", "pausing", "cancelling"}
_LIFECYCLE_KINDS = {"execution.created", "execution.updated"}
_RESTART_SETTLED = "execution.restart.settled"
#: A failed effect is tried again after this long, then twice as long each
#: time, up to the limit. It is never given up: an ending is owed until applied.
_RETRY_DELAY_SECONDS = 1.0
_RETRY_DELAY_LIMIT_SECONDS = 300.0
#: The failure after which an effect is reported once as an error.
_REPORTED_FAILURE = 5
#: How often the thread looks for owed endings no event of this process
#: announced, and how long such an ending is left to whoever wrote it.
_OWED_ENDINGS_INTERVAL_SECONDS = 300.0
_OWED_ENDING_GRACE_SECONDS = 60.0
#: At startup an ending owed for longer than this is dropped: its
#: conversation has moved on.
_OWED_ENDING_EXPIRES_SECONDS = 7 * 24 * 3600.0
_CATCH_UP_WINDOW_SECONDS = 3600.0
_WAIT_FAILURES = {"wait_declined", "wait_timeout"}
#: Statuses of a reply row whose turn has not closed it.
OPEN_ROW_STATUSES = {"pending", "running", "streaming", "paused", "cancelling"}
_ROW_STATUS_AT_END = {
    "completed": "completed", "failed": "error",
    "cancelled": "cancelled", "interrupted": "interrupted",
}
_FAILED_START_TEXT = "The turn could not start."
_FAILED_TEXT = "Agent execution failed."
_workers: dict[str, "EventEffectsWorker"] = {}
_workers_lock = threading.Lock()
_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class RunningExecution:
    execution_id: str
    session_id: str
    status: str
    payload: Mapping[str, Any]
    updated_at: float


class EndingNotSettled(RuntimeError):
    """Part of an ending could not be applied to its conversation; it stays owed."""


class _ReplyNotWritten(RuntimeError):
    """The reply an ending closes is not in the conversation yet."""


class _SettledElsewhere(Exception):
    """Another thread is applying this execution's ending right now."""


@dataclass
class _Claim:
    thread: int
    depth: int = 1
    #: The event thread came by meanwhile and is to be woken at the end.
    awaited: bool = False


_claims: dict[tuple[int, str], _Claim] = {}
_claims_lock = threading.Lock()


@contextmanager
def settling(store, execution_id: str) -> Iterator[bool]:
    """Hold the settling of one execution's ending; yields whether it was free.

    Whoever ends an execution takes it before the commit, so the event thread
    leaves the ending alone until its effects have been applied in order. It
    is never waited for, and a thread that holds it can take it again.
    """
    key = (id(getattr(store, "tables", store)), execution_id)
    me = threading.get_ident()
    with _claims_lock:
        claim = _claims.get(key)
        if claim is None:
            claim = _claims[key] = _Claim(me)
            mine = True
        elif claim.thread == me:
            claim.depth += 1
            mine = True
        else:
            claim.awaited = True
            mine = False
    try:
        yield mine
    finally:
        if mine:
            with _claims_lock:
                claim.depth -= 1
                if claim.depth == 0:
                    del _claims[key]
            if claim.depth == 0 and claim.awaited:
                wake_event_effects(store.path)


#: How the live turn of an execution closes itself in this process. ``None``
#: once it has, until the ending is no longer owed.
_live_closes: dict[str, Callable[[ExecutionRecord], None] | None] = {}


def register_live_close(execution_id: str, close: Callable[[ExecutionRecord], None]) -> None:
    """Have ``close`` run first when this execution's ending is settled here.

    It writes the conversation status and sends the turn's last frame itself.
    It is called once, in the thread that settles the ending; if it raises,
    the ending is applied as for a turn that left nothing behind.
    """
    with _claims_lock:
        _live_closes[execution_id] = close


def discard_live_close(execution_id: str, close: Callable[[ExecutionRecord], None]) -> None:
    """Drop ``close`` if it has not run; another attempt's stays."""
    with _claims_lock:
        if _live_closes.get(execution_id) is close:
            del _live_closes[execution_id]


def _live_close_waits(execution_id: str) -> bool:
    with _claims_lock:
        return _live_closes.get(execution_id) is not None


def _run_live_close(execution: ExecutionRecord) -> bool:
    """Whether the live turn closed itself, now or when the ending was applied before."""
    key = execution.execution_id
    with _claims_lock:
        if key not in _live_closes:
            return False
        close, _live_closes[key] = _live_closes[key], None
    if close is None:
        return True
    try:
        close(execution)
    except Exception:
        _log.exception("turn of execution %s did not close itself", key)
        with _claims_lock:
            _live_closes.pop(key, None)
        return False
    return True


def _forget_live_close(execution_id: str) -> None:
    with _claims_lock:
        if _live_closes.get(execution_id, ...) is None:
            del _live_closes[execution_id]


@dataclass(frozen=True)
class _ReplyStatus:
    """How a reply ends, as its turn found: written with the ending of the execution."""

    row_id: str
    attempt_id: str | None
    fields: dict[str, Any]


#: By execution. Its reply counts as running until then.
_reply_statuses: dict[str, _ReplyStatus] = {}
#: The error a reply became with the ending of its execution, until clients are told.
_errors_written: dict[str, str] = {}


def _one_store(store) -> bool:
    """Whether the runs and the messages of a conversation are written by the same store, so in one transaction."""
    from openprogram.runtime.context.session_database import default_db

    return store.tables.records.sessions is default_db()


def end_reply_with_execution(row_id: str, fields: dict[str, Any], *, sessions: Any) -> bool:
    """Have ``fields``, the final status of a reply, written in the transaction that ends the turn's execution.

    False when no such transaction will come, so the caller writes them: no
    execution runs in this context, it has ended, or it answers with another row.
    """
    from . import default_store
    from .run_control import get_current_execution_id

    execution_id = get_current_execution_id()
    if not execution_id:
        return False
    store = default_store()
    execution = store.get_execution(execution_id)
    if execution is None or execution.current_attempt_id is None or _has_ended(execution):
        return False
    source = store.get_execution_input(execution_id)
    if source is None or source.assistant_message_id != row_id or store.tables.records.sessions is not sessions:
        return False
    if (store.get_agent_turn_input(execution_id) or {}).get("kind") != "chat":
        return False
    with _claims_lock:
        earlier = _reply_statuses.get(execution_id)
        if earlier is None or (earlier.row_id, earlier.attempt_id) != (row_id, execution.current_attempt_id):
            _reply_statuses[execution_id] = _ReplyStatus(row_id, execution.current_attempt_id, fields)
    return True


def write_reply_with_ending(store, execution: ExecutionRecord) -> None:
    """Write how the reply of an execution ends, inside the transaction that ends the execution or its attempt.

    Only when this thread holds the lock of the conversation. Otherwise, and
    when this fails, ``settle_ending`` does it.
    """
    with _claims_lock:
        reply = _reply_statuses.get(execution.execution_id)
    if reply is not None:       # one that is not committed is tried again
        store.tables.after_commit(lambda: _forget_reply(execution.execution_id, reply))
    records = store.tables.records
    try:
        if not _one_store(store) or not records.holds_conversation(execution.session_id):
            if reply is not None:
                _log.warning("the reply of execution %s ends after it", execution.execution_id)
                store.tables.after_commit(lambda: _write_reply_status(records.sessions, execution.session_id, reply))
            return
        if reply is not None:
            _write_reply_status(records.sessions, execution.session_id, reply)
        if _has_ended(execution):
            error_text = EndingProjection(store).write_reply(execution)
            if error_text is not None:
                store.tables.after_commit(lambda: _errors_written.__setitem__(execution.execution_id, error_text))
    except _ReplyNotWritten:
        pass
    except Exception:  # noqa: BLE001 - the ending is recorded all the same
        _log.warning("the reply of execution %s is brought up to date after its ending", execution.execution_id,
                     exc_info=True)


def _forget_reply(execution_id: str, reply: _ReplyStatus) -> None:
    with _claims_lock:
        if _reply_statuses.get(execution_id) is reply:
            del _reply_statuses[execution_id]


def _write_reply_status(sessions, session_id: str, reply: _ReplyStatus) -> None:
    from openprogram.state.store import SessionNodeWriter

    node = sessions.get_node(session_id, reply.row_id)
    if node is not None and (node.metadata or {}).get("status") in {None, "paused", *OPEN_ROW_STATUSES}:
        SessionNodeWriter(sessions, session_id, advance_head=False).update(reply.row_id, metadata=dict(reply.fields))


def wait_until_settled(store, execution_id: str, *, timeout: float = 5.0) -> bool:
    """Wait for the effects of an ended execution on its conversation.

    Whoever sees an execution end and then reads the conversation's status, or
    sends it another message, asks here first. False at ``timeout``: an ending
    that cannot be applied yet stays owed.
    """
    deadline = time.monotonic() + timeout
    while store.ending_owed(execution_id) is not None:
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)
    return True


def settle_ending(store, execution_id: str, *, notify_clients: bool = True,
                  replies_can_arrive: bool = True) -> bool:
    """Apply the owed ending of an execution to its conversation, then clear it.

    In order: the live turn's own close; the reply row; the conversation
    status and the error frame; what the engines settle. Every part can be
    repeated, so a crash or a failure anywhere leaves the ending owed and the
    next call does the rest. Nothing owed is nothing to do, except for a live
    turn that returns after its execution was ended and settled without it (a
    stop it did not answer): its close runs, and the rest once more after it.

    Returns False without doing anything while another thread settles it.
    Raises :class:`EndingNotSettled` when the conversation could not be
    written, or the engine's own error; the other parts have run by then.
    ``replies_can_arrive`` is False when the process that would still write a
    missing reply is gone: it is not waited for.
    """
    with settling(store, execution_id) as mine:
        if not mine:
            return False
        owed = store.ending_owed(execution_id)
        if owed is None and not _live_close_waits(execution_id):
            return True
        execution = store.get_execution(execution_id)
        if execution is None or (owed is None and not _has_ended(execution)):
            return True  # Its conversation was deleted in between, or it goes on.
        if owed not in {None, execution.status_version} or _apply_ending(
                store, execution, notify_clients=notify_clients, replies_can_arrive=replies_can_arrive):
            if owed is not None:
                store.clear_ending_owed(execution_id, owed)
            _forget_live_close(execution_id)
        return True


def _apply_ending(store, execution: ExecutionRecord, *, notify_clients: bool, replies_can_arrive: bool) -> bool:
    """Every effect of the ending; False when it has to be applied again later."""
    from . import hooks
    from .recovery.restart import new_turn_undecided

    closed_live = _run_live_close(execution)
    # While a restart may still continue the turn as a new one, the engines
    # wait for it: a chat Goal goes on with that turn, and would pause here.
    undecided = new_turn_undecided(store, execution)
    deleted = store.tables.records.session_gone(execution.session_id)
    failure: Exception | None = None
    final = not undecided
    if not deleted:
        try:
            EndingProjection(store).apply(
                execution, closed_live=closed_live, notify_clients=notify_clients,
                replies_can_arrive=replies_can_arrive)
        except Exception as error:  # noqa: BLE001 - the engines settle whatever the conversation took
            failure = error
    try:
        try:
            if execution.status in TERMINAL_EXECUTION_STATUSES and not undecided:
                final = hooks.settle_terminal(store, execution) is not False
        finally:
            # The running turn reports every other ending; these can have no
            # turn left (a stop lands on a paused run with no owner).
            if execution.status.value in {"interrupted", "cancelled"} or (
                    execution.status.value == "failed" and execution.reason_code in _WAIT_FAILURES):
                hooks.close_ownerless_run(store, execution)
    except Exception:
        if not deleted:
            raise
        _log.warning("engines did not settle execution %s of a deleted conversation",
                     execution.execution_id, exc_info=True)
    if failure is not None:
        raise EndingNotSettled(f"ending of execution {execution.execution_id}: {failure}") from failure
    return final


def settle_owed_endings(store, *, session_id: str | None = None, older_than: float = 0.0,
                        startup: bool = False) -> int:
    """Settle the endings nobody has settled yet; return how many are.

    ``startup`` is for what a previous Worker left: no client is told, no
    reply can still arrive, and what is older than a week is dropped.
    """
    settled = 0
    for execution in store.list_owed_endings(session_id=session_id):
        age = time.time() - (execution.terminal_at or execution.updated_at)
        if age < older_than:
            continue
        try:
            if startup and age > _OWED_ENDING_EXPIRES_SECONDS:
                _log.warning("ending of execution %s dropped after %.0f days",
                             execution.execution_id, age / 86400)
                store.clear_ending_owed(execution.execution_id, execution.status_version)
                continue
            settled += settle_ending(store, execution.execution_id, notify_clients=not startup,
                                     replies_can_arrive=not startup)
        except Exception:  # noqa: BLE001 - one ending must not hold up the others
            _log.exception("ending of execution %s not settled", execution.execution_id)
    return settled


def _has_ended(execution: ExecutionRecord) -> bool:
    """No turn runs it any more: it is final, or its owner left it for reconciliation."""
    return (execution.status in TERMINAL_EXECUTION_STATUSES
            or execution.status is ExecutionStatus.RECONCILIATION_REQUIRED)


def row_status_of_ended(status: str) -> str | None:
    """What an open reply row becomes once its execution is in ``status``."""
    return "paused" if status == "reconciliation_required" else _ROW_STATUS_AT_END.get(status)


class EndingProjection:
    """Writes what an execution's state means for its conversation: the reply
    row, the selected branch's head and the conversation's status."""

    def __init__(self, store):
        self.store = store

    def apply(self, execution: ExecutionRecord, *, closed_live: bool, notify_clients: bool,
              replies_can_arrive: bool) -> None:
        """The reply row, then the conversation status, then the error frame.

        ``closed_live``: the live turn sent its own last frame. The status is
        settled after it all the same: its write may have failed, and a turn
        that was stopped leaves the conversation ``idle``, not ``done``."""
        status = execution.status.value
        waiting: _ReplyNotWritten | None = None
        error_text = None
        try:
            error_text = self.write_reply(execution)
        except _ReplyNotWritten as missing:
            waiting = missing if replies_can_arrive else None
        # Written with the ending: the text is known to the process that did it. A live turn has told of it.
        written = _errors_written.pop(execution.execution_id, None)
        error_text = error_text or (None if closed_live else written)
        if status in ("interrupted", "cancelled", "failed", "reconciliation_required"):
            self._reconcile_interrupted_audio(execution, status=status, notify_clients=notify_clients)
        if status == "failed":
            self._mark_session_failed(execution, closed_now=error_text is not None)
        self._settle_session_status(execution)
        if error_text is not None and notify_clients and not closed_live:
            self._send_error_frame(execution, error_text)
        if waiting is not None:
            raise waiting

    def _reconcile_interrupted_audio(
        self, execution: ExecutionRecord, *, status: str, notify_clients: bool,
    ) -> None:
        """Settle any orphaned ``pending`` / ``transcribing`` audio attachments on
        the execution's user node when an execution ends abnormally or restarts."""
        try:
            source = self.store.get_execution_input(execution.execution_id)
            user_msg_id = getattr(source, "user_message_id", None)
            session_id = execution.session_id
            if not session_id or not user_msg_id:
                return
            from openprogram.runtime.context.session_database import default_db
            from openprogram.state.audio_attachments import reconcile_interrupted_audio

            db = default_db()
            if status == "cancelled":
                reason = "cancelled"
            elif status == "failed" and execution.reason_code not in (
                "owner_lost",
                "owner_lost_before_activation",
                "owner_lost_before_checkpoint",
                "owner_lost_after_checkpoint",
                "restart_pending",
                "restart_recoverable",
            ):
                reason = "execution_failed"
            else:
                reason = "worker_restarted"
            on_event = None
            if notify_clients:
                from openprogram.runtime.events import emit_ws_frame

                on_event = emit_ws_frame
            reconcile_interrupted_audio(db, session_id, str(user_msg_id), reason_code=reason, on_event=on_event)
        except Exception:  # noqa: BLE001 - best-effort cleanup must never block ending projection
            _log.debug("interrupted audio reconciliation skipped for %s", execution.execution_id, exc_info=True)

    # The reply row

    def write_reply(self, execution: ExecutionRecord) -> str | None:
        """Bring the reply to what the ended execution makes of it. The error text, when this made it an error."""
        status, error_text = execution.status.value, None
        if status == "failed":
            error_text = self._project_failed_assistant(execution)
        elif status == "completed":
            self._project_recovered_assistant(execution)
        elif status == "cancelled":
            try:
                self.project_cancelled_assistant(execution, replace_lost_reply=True)
            except _ReplyNotWritten:
                self._project_row_status(execution)
                raise
        self._project_row_status(execution)
        return error_text

    def _anchor(self, execution: ExecutionRecord):
        """The input naming the reply this execution may write, while the
        given snapshot is still its current version."""
        current = self.store.get_execution(execution.execution_id)
        source = self.store.get_execution_input(execution.execution_id)
        if (current is None or current.status_version != execution.status_version
                or source is None or not source.assistant_message_id):
            return None
        if execution.parent_execution_id:
            parent = self.store.get_execution_input(execution.parent_execution_id)
            if parent is not None and parent.assistant_message_id == source.assistant_message_id:
                return None  # A legacy shared anchor cannot authorize a parent write.
        return source

    def _chat_request(self, execution: ExecutionRecord) -> dict | None:
        """The request of a conversation's own turn; None for any other execution."""
        turn_input = self.store.get_agent_turn_input(execution.execution_id) or {}
        if execution.parent_execution_id or turn_input.get("kind") != "chat":
            return None
        return turn_input.get("request") or {}

    def project_cancelled_assistant(self, execution: ExecutionRecord, *,
                                    replace_lost_reply: bool = False) -> None:
        """Close this turn's display without changing its text or effect receipts.

        Control invokes this immediately; settling the ending covers every
        other path, and alone replaces the reply a started turn has lost.
        """
        from openprogram.runtime.context.session_database import default_db
        from openprogram.state.store import SessionNodeWriter

        source = self._anchor(execution) if execution.status is ExecutionStatus.CANCELLED else None
        if source is None:
            return
        db = default_db()
        writer = SessionNodeWriter(db, execution.session_id, advance_head=False)
        node = db.get_node(execution.session_id, source.assistant_message_id)
        if node is None:
            node = self._stopped_reply(execution, source, writer, db, replace_lost=replace_lost_reply)
        if node is not None:
            self._close_cancelled_reply(execution, source, writer, db, node)

    def _stopped_reply(self, execution: ExecutionRecord, source, writer, db, *, replace_lost: bool):
        """Write the stopped reply of a chat turn that has none; None when it is to have none.

        A chat turn opens its reply when it starts, so one stopped while
        queued, or after its lease but before a driver was bound to run it,
        has none and never will: no attempt can start on a cancelled
        execution. Its message was written before it was admitted, so the
        reply is written here, as stopped, as a turn stopped just after it
        started leaves it. A chat turn that writes its own message when it
        starts showed nothing and leaves nothing to close.

        A turn that did start and left no reply has lost it. The immediate
        projection reports that (raises); the settling (``replace_lost``)
        writes the reply if the turn's message is there to answer. Any other
        anchor is written by whoever admitted the execution and can still
        arrive: that raises too, and is tried again.
        """
        from .attempts import AttemptStore

        waiting = _ReplyNotWritten("Cancelled execution is waiting for its assistant node")
        turn_input = self.store.get_agent_turn_input(execution.execution_id) or {}
        if turn_input.get("kind") != "chat":
            raise waiting
        request = turn_input.get("request") or {}
        answers = bool(source.user_message_id) and db.message_exists(execution.session_id, source.user_message_id)
        # An attempt a stop ended before any driver was bound never ran, even
        # if it was activated.
        if any(attempt.activated_at is not None and attempt.outcome != "cancelled_during_activation"
               for attempt in AttemptStore(self.store).list_for_execution(execution.execution_id)):
            if not replace_lost or execution.parent_execution_id:
                raise waiting
            if not answers:
                return None
        elif not request.get("user_already_persisted"):
            return None
        elif not answers:
            raise waiting
        return self._write_missing_reply(execution, source, writer, db, request, {"status": "cancelled"})

    @staticmethod
    def _write_missing_reply(execution: ExecutionRecord, source, writer, db, request, fields, output=""):
        """Write the reply of a turn that ended without one; appending an id
        the conversation already has leaves that row alone."""
        from openprogram.state.authority import runtime_authority
        from openprogram.state.store.session.nodes import Call, ROLE_LLM

        # Nothing of it was shown: it starts and ends at the turn's end.
        ended_at = execution.terminal_at or execution.updated_at
        metadata = {
            "source": request.get("source") or "",
            "started_at": ended_at,
            "finished_at": ended_at,
            **fields,
            **runtime_authority(request, f"agent/{request.get('agent_id')}"),
        }
        writer.append(Call(
            id=source.assistant_message_id, created_at=ended_at, role=ROLE_LLM, output=output,
            predecessor=source.user_message_id, metadata=metadata,
        ), create_if_missing=False)
        return db.get_node(execution.session_id, source.assistant_message_id)

    def _close_cancelled_reply(self, execution: ExecutionRecord, source, writer, db, node) -> None:
        metadata = node.metadata or {}
        if metadata.get("status") not in {None, "running", "paused", "interrupted", "error", "cancelled"}:
            return
        if metadata.get("status") != "cancelled":
            writer.update(source.assistant_message_id, metadata={
                "status": "cancelled", "finished_at": execution.terminal_at,
                "error": None, "error_type": None,
            })
        # A cancelled owner may not reach TurnWriter.finalize.
        self._advance_head_to_reply(execution, source, db, node)
        from .projections.foreground import another_turn_runs, is_conversation_turn, later_turn_ended

        # Background work does not carry the conversation's status, so a turn's
        # stop does not wait for it.
        busy = (another_turn_runs(self.store, execution.session_id) if is_conversation_turn(self.store, execution)
                else any(item.status.value in _RUNNING_STATUSES
                         for item in self.store.list_nonterminal(session_id=execution.session_id)))
        if not busy and not later_turn_ended(self.store, execution):
            if (db.get_session(execution.session_id) or {}).get("status") != "idle":
                db.update_session(execution.session_id, status="idle")

    def _advance_head_to_reply(self, execution: ExecutionRecord, source, db, node) -> None:
        """Complete only this root turn's head transition; never rewind a later turn or branch."""
        turn_input = self.store.get_agent_turn_input(execution.execution_id)
        request = (turn_input or {}).get("request") or {}
        if (not execution.parent_execution_id and turn_input is not None
                and request.get("advance_head", True)
                and source.user_message_id and not node.caller
                and db.has_persisted_ancestor(execution.session_id, source.user_message_id, node.id)):
            db.compare_and_set_head(
                execution.session_id, source.user_message_id, source.assistant_message_id,
            )

    def _project_row_status(self, execution: ExecutionRecord) -> None:
        """Keep the anchor row's status with the run: settled at its end,
        paused while it waits, and running again when it resumes."""
        status = execution.status.value
        at_end = row_status_of_ended(status)
        if status not in {"running", "paused"} and at_end is None:
            return
        if status == "paused" and execution.reason_code == "continuation_contract_mismatch":
            return
        from openprogram.runtime.context.session_database import default_db
        from openprogram.state.store import SessionNodeWriter

        source = self._anchor(execution)
        if source is None:
            return
        db = default_db()
        node = db.get_node(execution.session_id, source.assistant_message_id)
        if node is None:
            return
        writer = SessionNodeWriter(db, execution.session_id, advance_head=False)
        row_status = (node.metadata or {}).get("status")
        if status == "paused":
            if row_status in {None, "pending", "running", "streaming"}:
                writer.update(source.assistant_message_id, metadata={
                    "status": "paused", "pause_reason": execution.reason_code,
                })
        elif status == "running":
            if row_status == "paused":
                writer.update(source.assistant_message_id, metadata={
                    "status": "running", "pause_reason": None,
                })
        elif row_status in OPEN_ROW_STATUSES and row_status != at_end:
            fields: dict[str, Any] = {"metadata": (
                {"status": "paused", "pause_reason": execution.reason_code} if at_end == "paused" else
                {"status": at_end, "finished_at": execution.terminal_at or execution.updated_at})}
            if status == "failed" and node.is_code():
                # As the call's own process would have ended it.
                fields["metadata"]["reason_code"] = execution.reason_code
                if node.output is None:
                    fields["output"] = {"error": self._failure_text(execution) or execution.reason_code or _FAILED_TEXT}
            writer.update(source.assistant_message_id, **fields)

    def _project_recovered_assistant(self, execution: ExecutionRecord) -> None:
        """Clear a prior continuation error only after canonical recovery."""
        from openprogram.runtime.context.session_database import default_db
        from openprogram.state.store import SessionNodeWriter

        source = self._anchor(execution)
        if source is None:
            return
        db = default_db()
        node = db.get_node(execution.session_id, source.assistant_message_id)
        if node is None or (node.metadata or {}).get("error") != "continuation_contract_mismatch":
            return
        SessionNodeWriter(db, execution.session_id, advance_head=False).update(source.assistant_message_id, metadata={
            "status": execution.status.value, "error": None, "error_type": None,
            "finished_at": execution.terminal_at,
        })

    def _project_failed_assistant(self, execution: ExecutionRecord) -> str | None:
        """Show a failure, or a continuation that cannot resume, on the reply.

        Returns the error text if this call made the reply an error, whether
        it closed the row or wrote a missing one."""
        from openprogram.runtime.context.session_database import default_db
        from openprogram.state.store import SessionNodeWriter

        source = self._anchor(execution)
        if source is None:
            return None
        db = default_db()
        writer = SessionNodeWriter(db, execution.session_id, advance_head=False)
        node = db.get_node(execution.session_id, source.assistant_message_id)
        request = self._chat_request(execution)
        ended = execution.status is ExecutionStatus.FAILED
        if node is None:
            return (self._write_failed_reply(execution, source, writer, db, request)
                    if ended and request is not None else None)
        reason, metadata = execution.reason_code, node.metadata or {}
        row_status = metadata.get("status")
        if not ended or reason in {"agent_runner_error", *_WAIT_FAILURES}:
            writable = {None, "running", "error", "interrupted", "paused"}
        elif request is not None:
            # A turn that got further reported its own failure; what is still
            # open here is a start that failed after the reply was opened.
            writable = {None, *OPEN_ROW_STATUSES}
        else:
            return None  # Only its status is settled (``_project_row_status``).
        error_text = None
        if row_status in writable and not (row_status == "error" and metadata.get("error") == reason):
            error_text = self._write_failure(execution, source, writer, node)
        if ended and request is not None and row_status in {"error", *writable}:
            # Again on a row already closed: the writer may have died between the two.
            self._advance_head_to_reply(execution, source, db, node)
        return None if row_status == "error" else error_text

    def _write_failure(self, execution: ExecutionRecord, source, writer, node) -> str | None:
        reason, metadata = execution.reason_code, node.metadata or {}
        fields = {"metadata": {"status": "error", "error": reason,
                               "finished_at": execution.terminal_at or execution.updated_at}}
        if reason == "continuation_contract_mismatch":
            notice = "Execution could not resume. The pending operation was not run."
            fields["output"] = f"{node.output}\n\n{notice}".strip()
            writer.update(source.assistant_message_id, **fields)
            return None
        if reason in _WAIT_FAILURES:
            notice = ("This operation was declined and was not executed."
                      if reason == "wait_declined" else "This request expired before an answer was received.")
            blocks = self._checkpoint_blocks(execution, source.assistant_message_id)
            if blocks:
                from openprogram.state.messages.reply_text import reply_text
                # The notice is the runtime's, never part of the passage before it.
                fields["output"] = "\n\n".join(part for part in (reply_text(blocks), notice) if part)
                blocks.append({"type": "text", "text": notice})
                fields["metadata"]["extra"] = json.dumps({"blocks": blocks})
            else:
                fields["output"] = node.output if notice in (node.output or "") else f"{node.output or ''}\n\n{notice}".strip()
            if reason == "wait_declined":
                # The person's own answer, shown like a stop and not as a failure.
                fields["metadata"].update(status="cancelled", error=None, error_type=None)
            writer.update(source.assistant_message_id, **fields)
            return None if reason == "wait_declined" else notice
        failure = self._failure_text(execution)
        text = f"[error] {failure or _FAILED_TEXT}"
        if failure and not metadata.get("error_detail"):
            fields["metadata"]["error_detail"] = text
        if not node.output:
            output = ""
            state = self._turn(execution, source.assistant_message_id)
            if state is not None:
                from openprogram.state.messages.reply_text import reply_text
                output = reply_text(item for item in state.last.message.get("content", [])
                                    if isinstance(item, dict))
            fields["output"] = output or text
        writer.update(source.assistant_message_id, **fields)
        return metadata.get("error_detail") or text

    def _write_failed_reply(self, execution: ExecutionRecord, source, writer, db, request) -> str | None:
        """Write the reply of a chat turn that failed before it opened one.

        Only when its user message is stored: a turn that writes its own
        message when it starts left nothing to answer."""
        if not source.user_message_id or not db.message_exists(execution.session_id, source.user_message_id):
            return None
        text = f"[error] {self._failure_text(execution) or _FAILED_START_TEXT}"
        node = self._write_missing_reply(execution, source, writer, db, request, {
            "status": "error", "error": execution.reason_code, "error_detail": text,
        }, output=text)
        if node is None:
            return None
        self._advance_head_to_reply(execution, source, db, node)
        return text

    def _failure_text(self, execution: ExecutionRecord) -> str | None:
        from .attempts import AttemptStore

        attempts = AttemptStore(self.store).list_for_execution(execution.execution_id)
        return attempts[-1].failure_text if attempts else None

    def _send_error_frame(self, execution: ExecutionRecord, text: str) -> None:
        """Tell clients a conversation's own turn is over: its reply has
        just become an error and no live turn is left to say so."""
        source = self.store.get_execution_input(execution.execution_id)
        if self._chat_request(execution) is None or source is None:
            return
        from openprogram.state.messages.failure_text import headline_fields
        from openprogram.runtime.context.session_database import default_db
        from openprogram.runtime.events import emit_ws_frame

        reply = default_db().get_node(execution.session_id, source.assistant_message_id)
        emit_ws_frame({"type": "chat_response", "data": {
            "type": "error", "session_id": execution.session_id, "msg_id": source.user_message_id,
            "row_id": source.assistant_message_id, "content": text, "error_detail": text,
            **headline_fields((reply and reply.metadata) or {}),
        }})

    # The conversation status

    def _mark_session_failed(self, execution: ExecutionRecord, *, closed_now: bool) -> None:
        """Mark the conversation failed and unread for a turn that did not do it itself."""
        request = self._chat_request(execution)
        if request is None:
            return
        from openprogram.runtime.context.session_database import default_db
        from .admission_input.turn_effects import owns_conversation_effects
        from .projections.foreground import mark_failed_session

        source = self._anchor(execution)
        if source is None or not owns_conversation_effects(request):
            return
        db = default_db()
        node = db.get_node(execution.session_id, source.assistant_message_id)
        # Without an error reply nothing failed in the conversation's eyes: a
        # declined approval, or a message that was never stored.
        if node is not None and (node.metadata or {}).get("status") == "error":
            mark_failed_session(db, self.store, execution.session_id, node.id, closed_now=closed_now)

    def _settle_session_status(self, execution: ExecutionRecord) -> None:
        """A chat turn has ended: a conversation it left ``running`` behind
        another turn gets its status once no such turn is left (``settle_session_status``)."""
        if execution.parent_execution_id:
            return
        current = self.store.get_execution(execution.execution_id)
        if current is None or not _has_ended(current):
            return
        if (self.store.get_agent_turn_input(execution.execution_id) or {}).get("kind") != "chat":
            return
        from openprogram.runtime.context.session_database import default_db
        from .projections.foreground import settle_session_status

        settle_session_status(default_db(), self.store, execution.session_id)

    # The turn's record

    def _turn(self, execution: ExecutionRecord, assistant_id: str):
        """The turn as recorded, if it holds a model decision for this reply."""
        from .turn_record import TURN_REF, latest_place, load_turn
        from .recovery.checkpoints import ExecutionCheckpointStore

        if not execution.session_id:
            return None
        try:
            head = execution.checkpoint_head_id or execution.source_checkpoint_id
            checkpoint = ExecutionCheckpointStore(self.store).get(head) if head else None
            base = checkpoint.state_refs.get(TURN_REF) if checkpoint is not None else None
            place = latest_place(execution.session_id, execution.execution_id, base)
            state = load_turn(execution.session_id, place) if place else None
        except Exception:
            _log.warning("Could not read the turn of %s", execution.execution_id, exc_info=True)
            return None
        if state is None or not state.has_decision or state.turn.get("assistant_message_id") != assistant_id:
            return None
        return state

    def _checkpoint_blocks(self, execution: ExecutionRecord, assistant_id: str) -> list[dict]:
        """Recover only the public display blocks from this turn's record."""
        state = self._turn(execution, assistant_id)
        if state is None:
            return []
        blocks = state.display_blocks()
        tools = {
            tool_id: block
            for block in blocks
            if block.get("type") == "tool"
            and isinstance((tool_id := block.get("tool_call_id")), str)
            and tool_id
        }
        for call in state.last.tool_calls[len(state.tool_results()):]:
            tool = tools.get(str(call.get("id")))
            if tool is not None and "result" not in tool:
                tool.update(result="Not executed: request declined." if execution.reason_code == "wait_declined"
                            else "Not executed: request expired.", is_error=True, outcome="not_started")
        return blocks


class ExecutionEventEffects(EndingProjection):
    """Applies the effects of events, in order, following an in-memory cursor."""

    def __init__(self, store, *, after: int | None = None):
        super().__init__(store)
        self._cursor = store.latest_global_event_sequence() if after is None else after
        self._retries: dict[int, tuple[int, float]] = {}
        #: Events whose ending another thread was settling, with their failures so far.
        self._postponed: dict[int, int] = {}
        #: Per run that goes on, the state its conversations were last told of.
        self._announced: dict[str, tuple] = {}
        self._lock = threading.Lock()

    def drain(self, *, limit: int = 500) -> int:
        """Apply every event written since the last call; return how many."""
        with self._lock:
            applied = self._retry_due()
            while True:
                events = self.store.list_events_after(self._cursor, limit=limit)
                for event in events:
                    self._cursor = event.sequence
                    self._attempt(event)
                    applied += 1
                if len(events) < limit:
                    return applied

    def _attempt(self, event: ExecutionEvent, *, failures: int = 0) -> None:
        self._retries.pop(event.sequence, None)
        try:
            self.apply(event)
        except _SettledElsewhere:
            # Not a failure: that thread wakes this one when it is done.
            self._postponed[event.sequence] = failures
        except Exception:
            failures += 1
            _log.log(logging.ERROR if failures == _REPORTED_FAILURE else logging.DEBUG,
                     "effect of execution event %s failed %d times and will retry",
                     event.sequence, failures, exc_info=True)
            delay = min(_RETRY_DELAY_LIMIT_SECONDS, _RETRY_DELAY_SECONDS * 2 ** min(failures - 1, 16))
            self._retries[event.sequence] = (failures, time.monotonic() + delay)

    def seconds_to_next_retry(self) -> float | None:
        """How long until the earliest failed effect is tried again."""
        with self._lock:
            if not self._retries:
                return None
            ready = min(ready_at for _failures, ready_at in self._retries.values())
        return max(0.0, ready - time.monotonic())

    def _retry_due(self) -> int:
        now = time.monotonic()
        due = list(self._postponed.items())
        self._postponed.clear()
        due += [(sequence, failures) for sequence, (failures, ready_at) in self._retries.items() if ready_at <= now]
        for sequence, failures in due:
            event = self.store.get_event_by_sequence(sequence)
            if event is None:
                # Trimmed from memory; an ending still owed is found in the table.
                self._retries.pop(sequence, None)
            else:
                self._attempt(event, failures=failures)
        return len(due)

    def apply(self, event: ExecutionEvent, *, notify_clients: bool = True) -> None:
        if event.kind == _RESTART_SETTLED:
            # An ending that waited for the restart's decision is final now.
            if not settle_ending(self.store, event.execution_id, notify_clients=notify_clients):
                raise _SettledElsewhere
            return
        if event.kind not in _LIFECYCLE_KINDS and event.kind not in {"command.applied", "command.rejected"}:
            return
        if notify_clients:
            self._publish_steer_outcome(event)
        if event.kind not in _LIFECYCLE_KINDS:
            return
        execution = self.store.execution_snapshot_at(event.execution_id, event.sequence)
        if execution is None:
            return
        if _has_ended(execution):
            if not settle_ending(self.store, execution.execution_id, notify_clients=notify_clients):
                raise _SettledElsewhere
        else:
            if execution.status.value == "paused" and execution.reason_code == "continuation_contract_mismatch":
                self._project_failed_assistant(execution)
            if (
                execution.status.value == "paused"
                and execution.current_attempt_id is None
                and execution.reason_code in (
                    "restart_pending",
                    "restart_recoverable",
                    "owner_lost_after_checkpoint",
                    "owner_lost_before_activation",
                )
            ):
                self._reconcile_interrupted_audio(execution, status="paused", notify_clients=notify_clients)
            if execution.status.value == "running":
                self._project_recovered_assistant(execution)
            self._project_row_status(execution)
        if notify_clients:
            from openprogram.runtime.events import emit_ws_frame
            from openprogram.runtime.execution.projections.public import execution_update_frame

            sessions = self._announce_owned_state(execution, created=event.kind == "execution.created")
            payload = self._payload(event, execution)
            if sessions:
                payload.update(self._shown_state(execution, sessions))
            emit_ws_frame(execution_update_frame(
                payload["execution"], payload["event_cursor"], data=payload,
            ))

    def catch_up(self, *, window_seconds: float = _CATCH_UP_WINDOW_SECONDS) -> int:
        """Finish what a previous worker wrote but did not get to apply: the
        endings it still owes, and the pauses startup recovery has just written."""
        count = 0
        for event in self.store.latest_lifecycle_events(since=time.time() - window_seconds):
            try:
                execution = self.store.get_execution(event.execution_id)
                if execution is not None and not _has_ended(execution):
                    self.apply(event, notify_clients=False)
                    count += 1
            except Exception:
                _log.exception("startup effect of execution %s failed", event.execution_id)
        return count + settle_owed_endings(self.store, startup=True)

    def list_running(self, *, session_id: str | None = None) -> list[RunningExecution]:
        running = []
        for execution in self.store.list_nonterminal(session_id=session_id):
            if execution.status.value not in _RUNNING_STATUSES:
                continue
            event = self.store.latest_lifecycle_event(execution.execution_id)
            if event is None:
                continue
            running.append(RunningExecution(
                execution_id=execution.execution_id, session_id=execution.session_id,
                status=execution.status.value, payload=self._payload(event, execution),
                updated_at=execution.updated_at,
            ))
        running.sort(key=lambda item: (-item.updated_at, item.execution_id))
        return running

    def _payload(self, event: ExecutionEvent, execution: ExecutionRecord) -> dict[str, Any]:
        from .projections.foreground import foreground_task_snapshot

        source = self.store.get_execution_input(execution.execution_id)
        entrypoint = source.entrypoint if source is not None else None
        return {
            "event_sequence": event.execution_sequence,
            "event_cursor": {
                "execution_id": execution.execution_id,
                "next_sequence": event.execution_sequence + 1,
                "snapshot_status_version": execution.status_version,
            },
            "event": {
                "sequence": event.execution_sequence,
                "kind": event.kind,
                "execution_version": event.execution_version,
                "command_id": event.command_id,
                "created_at": event.created_at,
            },
            "execution": execution.to_dict(),
            "input": {
                "entrypoint": entrypoint,
                "user_message_id": source.user_message_id if source else None,
                "assistant_message_id": source.assistant_message_id if source else None,
            },
            "foreground_task": foreground_task_snapshot(self.store, execution),
            "ui": {
                "is_running": execution.status.value in _RUNNING_STATUSES,
                "label": entrypoint or "execution",
            },
        }

    def _shown_state(self, execution: ExecutionRecord, sessions: list[str]) -> dict[str, Any]:
        """Which conversations show the run, and the ids of its tool calls
        that have not returned: a window reads again only what a move
        changed in the conversation it shows."""
        from .projections.activity_calls import active_tool_calls

        shown: dict[str, Any] = {"conversations": sessions}
        try:
            shown["open_calls"] = [call["id"] for call in active_tool_calls(self.store, [execution])]
        except Exception:  # noqa: BLE001 - the window reads the calls instead
            _log.debug("open calls of %s unreadable", execution.execution_id, exc_info=True)
        return shown

    def _announce_owned_state(self, execution: ExecutionRecord, *, created: bool) -> list[str]:
        """What a run's state decides changed with it: the resources list of
        the conversations above it (a page's control, a run's membership)
        and their open system-access waits. A step of a run that keeps running,
        or the lease of a queued one, moves only its version, which neither list
        holds, and is not told; the waits of a paused run name its version. Every
        run's lifecycle passes here, also one written by an agentic subprocess.
        Returns those conversations, the run's own first; none when they cannot
        be read."""
        try:
            from openprogram.host._platform import changes
            from openprogram.host.resources import conversation_changes
            from .conversation_scope import sessions_above_execution
            from .waits import SYSTEM_ACCESS_WAITS_TOPIC

            sessions = sessions_above_execution(self.store, execution)
            state = (execution.status, execution.reason_code,
                     None if execution.status.value in {"queued", "running"} else execution.status_version)
            previous = self._announced.get(execution.execution_id)
            if previous != state:
                conversation_changes.changed(*sessions, stored=False)
                # Only a paused run can hold a system-access wait. On the first
                # update after a restart the previous status might have been paused.
                was_paused = previous[0] is ExecutionStatus.PAUSED if previous else not created
                if execution.status is ExecutionStatus.PAUSED or was_paused:
                    changes.signal(SYSTEM_ACCESS_WAITS_TOPIC, *sessions)
                self._announced[execution.execution_id] = state
            if _has_ended(execution):
                self._announced.pop(execution.execution_id, None)
            return sessions
        except Exception:  # noqa: BLE001 - windows read again when next shown
            _log.debug("run change not announced", exc_info=True)
            return []

    @staticmethod
    def _publish_steer_outcome(event: ExecutionEvent) -> None:
        """Tell clients when a steer is applied or closed unapplied.

        A safe point applies a steer when its message is written into the
        turn; a turn that ends first rejects it. Either way the submitting
        client learns the outcome by command id from this frame. The
        command's payload (message, attachments) is left out.
        """
        if event.kind not in {"command.applied", "command.rejected"}:
            return
        command = (event.payload or {}).get("command")
        if not isinstance(command, dict) or command.get("kind") != "execution.steer":
            return
        from openprogram.runtime.events import emit_ws_frame

        public = {key: value for key, value in command.items()
                  if key not in {"payload", "actor"}}
        emit_ws_frame({
            "type": "execution.command.updated", "command": public,
            "data": {"command": public},
        })


class EventEffectsWorker:
    """The one thread applying event effects for one execution store."""

    def __init__(self, store, *, idle_wait_seconds: float = 300.0):
        self.effects = ExecutionEventEffects(store)
        self.idle_wait_seconds = idle_wait_seconds
        # Startup has just settled what the previous Worker left.
        self._next_owed_look = time.monotonic() + _OWED_ENDINGS_INTERVAL_SECONDS
        self._wake = threading.Event()
        self._stopped = threading.Event()
        self._thread = threading.Thread(target=self._run, name="openprogram-event-effects", daemon=True)

    @property
    def is_alive(self) -> bool:
        return self._thread.is_alive()

    def start(self) -> None:
        self._thread.start()

    def wake(self) -> None:
        self._wake.set()

    def stop(self, *, timeout: float = 1.0) -> bool:
        self._stopped.set()
        self._wake.set()
        if threading.current_thread() is not self._thread:
            self._thread.join(timeout=timeout)
        return not self.is_alive

    def _run(self) -> None:
        while not self._stopped.is_set():
            try:
                self.effects.drain()
                self._settle_unannounced_endings()
            except Exception:
                _log.exception("execution event effects failed")
            # Every commit that writes an event wakes this thread
            # (wake_event_effects), and only this process writes them: the
            # wait ends at the next retry of a failed effect, or is a
            # safety net.
            retry = self.effects.seconds_to_next_retry()
            self._wake.wait(self.idle_wait_seconds if retry is None
                            else min(self.idle_wait_seconds, retry))
            self._wake.clear()


    def _settle_unannounced_endings(self) -> None:
        """Settle owed endings no event led to: a turn that ended in its own
        process and was cut off there, an ending startup could not apply, or
        one whose event was trimmed from memory."""
        if time.monotonic() < self._next_owed_look:
            return
        self._next_owed_look = time.monotonic() + _OWED_ENDINGS_INTERVAL_SECONDS
        settle_owed_endings(self.effects.store, older_than=_OWED_ENDING_GRACE_SECONDS)


def _worker_key(store) -> str:
    return str(store.path.resolve())


def start_event_effects(store) -> EventEffectsWorker:
    """Start the one effects thread for this execution store."""
    key = _worker_key(store)
    with _workers_lock:
        existing = _workers.get(key)
        if existing is not None and existing.is_alive:
            return existing
        worker = EventEffectsWorker(store)
        _workers[key] = worker
        worker.start()
        return worker


def wake_event_effects(path) -> None:
    """Have the effects thread look now, after a commit in this process."""
    with _workers_lock:
        worker = _workers.get(str(path.resolve()))
    if worker is not None:
        worker.wake()


def stop_event_effects(store=None) -> bool:
    """Stop the selected effects threads; return whether all of them ended."""
    with _workers_lock:
        if store is None:
            entries = list(_workers.items())
        else:
            key = _worker_key(store)
            entries = [(key, _workers[key])] if key in _workers else []
        stopped = True
        for key, worker in entries:
            if worker.stop():
                _workers.pop(key, None)
            else:
                stopped = False
        return stopped


def list_running_executions() -> list[RunningExecution]:
    """The executions the Running surface shows, newest change first."""
    from .store import default_store

    return ExecutionEventEffects(default_store()).list_running()
