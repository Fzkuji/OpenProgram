"""One completion boundary for new and resumed turns after reply persistence.

A turn ends in two parts. Its content (the reply row, the head, the file
snapshots) is stored first. Its *close* then writes the conversation status,
sends the result or error frame and delivers queued messages. The close announces that the run is over, so the turn of a
driver-owned attempt leaves it to the driver, which runs it once the
execution's end is recorded (``TurnClose``). A turn no execution stands for
closes at once.
"""
from __future__ import annotations

import contextvars
import logging
import time
from collections.abc import Callable
from typing import Any

from .turn_writer import beside_conversation, mark_session_finished
from .types import TurnResult

_log = logging.getLogger(__name__)

#: The close a turn has not run, on its result or on the interruption it raises.
_CLOSE = "_deferred_turn_close"


class TurnClose:
    """Where a driver-owned turn leaves its close, whatever carries its outcome.

    The turn runner between the driver and the turn may return another object
    or raise, so the close travels here and not on the result alone.
    """

    def __init__(self) -> None:
        self._close: Callable[..., None] | None = None

    def __bool__(self) -> bool:
        return self._close is not None

    def leave(self, close: Callable[..., None]) -> None:
        self._close = close

    def run(self) -> None:
        """Run the close once; nothing when there is none left."""
        close, self._close = self._close, None
        if close is not None:
            close()


_expected: contextvars.ContextVar[TurnClose | None] = contextvars.ContextVar("expected_turn_close", default=None)


def expect_close() -> TurnClose:
    """Have the next turn started in this context leave its close here."""
    expected = TurnClose()
    _expected.set(expected)
    return expected


def take_expected_close() -> TurnClose | None:
    """The driver's place for this turn's close. Taken once, so a turn that
    starts another one inside itself keeps it."""
    expected = _expected.get()
    if expected is not None:
        _expected.set(None)
    return expected


def deferred_close(run: Callable[..., None]) -> Callable[..., None]:
    """``run`` as a close: once, with the context variables it is made under.
    The bindings of the turn are released by the time the driver runs it."""
    context = contextvars.copy_context()
    closed = False

    def close(**options: Any) -> None:
        nonlocal closed
        if not closed:
            closed = True
            context.run(run, **options)

    return close


def attach_close(carrier: Any, close: Callable[..., None] | None) -> None:
    setattr(carrier, _CLOSE, close)


def detach_close(carrier: Any) -> Callable[..., None] | None:
    close = getattr(carrier, _CLOSE, None)
    if not callable(close):
        return None
    attach_close(carrier, None)
    return close


def hand_over_close(carrier: Any, expected: TurnClose | None) -> None:
    """Leave the close ``carrier`` still holds to the driver, or run it when
    no driver waits for it."""
    close = detach_close(carrier)
    if close is None:
        return
    if expected is not None:
        expected.leave(close)
    else:
        close()


def end_without_reply(result: TurnResult, frame: dict, *, session_id: str, on_event, defer: bool) -> TurnResult:
    """Announce a turn maintenance did not admit: ``frame`` says what became of it."""

    def close(*, continuing: bool = False) -> None:
        on_event({"type": "chat_response", "data": {**frame, "turn_continues": True} if continuing else frame})

    attach_close(result, deferred_close(close))
    if not defer:
        hand_over_close(result, None)
    return result


def end_failed_before_reply(
    result: TurnResult,
    frame: dict,
    *,
    db: Any,
    req: Any,
    user_msg_id: str,
    on_event,
    defer: bool,
) -> TurnResult:
    """Close an admitted turn that ended before the LLM ran (e.g. unactionable
    voice-only transcription failure/privacy block): settles ``status="running"``,
    emits the error frame, and drains the inbox."""
    from openprogram.runtime.conversation import turn_runtime as runtime

    sid = req.session_id

    def close(*, continuing: bool = False) -> None:
        if not continuing and not beside_conversation(req):
            mark_session_finished(db, sid, failed=True, own_msg_id=user_msg_id)
        on_event({"type": "chat_response", "data": frame})
        if not continuing and not getattr(req, "background", False):
            runtime._drain_send_message_inbox(sid)

    attach_close(result, deferred_close(close))
    if not defer:
        hand_over_close(result, None)
    return result


def complete_turn(
    *, db, req, session, writer, user_msg_id, assistant_msg_id, project_baseline,
    on_event, started_at, assistant_msg, blocks, usage, tool_calls, tap, cancel_event,
    final_text="", attached_files=None, bound_reply=None, defer=False,
    interruption: BaseException | None = None,
) -> TurnResult | None:
    """Commit first, then admit side work and publish exactly one result.

    ``interruption`` is what cut the turn off. One nobody asked for still
    closes the persisted partial turn but returns None so the caller can
    re-raise it; the close then travels on it. ``defer`` leaves the close to
    whoever ends the turn: a stop hook that may continue the turn,
    then the driver.
    """
    from openprogram.runtime.conversation import turn_runtime as runtime
    from openprogram.runtime.events import emit_safe

    sid = req.session_id
    cancelled = interruption is not None
    profile, window = runtime._resolve_finalize_context(req)
    runtime.finalize_turn(
        db=db, req=req, session=session, usage=usage, assistant_msg=assistant_msg,
        assistant_msg_id=assistant_msg_id, _project_baseline=project_baseline,
        agent_profile=profile, ctx_win=window, on_event=on_event,
        head_id=writer.head_for_finalize(assistant_msg_id),
    )
    stopped = bool(cancel_event and cancel_event.is_set())
    # Submitted here, under the policy the turn ran with.
    # A stream may return a committed partial reply with stopped=True.
    # Only the exception path lacks a completed stream to offer.
    if not cancelled:
        runtime._memory_jobs.submit(sid, runtime._memory_write)
        from openprogram.runtime.conversation import cache_refresh  # it loads the token counter
        cache_refresh.turn_ended(req, user_msg_id)
    emit_safe("turn.end", "system", {
        "session_id": sid, "user_msg_id": user_msg_id, "assistant_msg_id": assistant_msg_id,
        "usage": {} if cancelled else {
            k: v for k, v in (usage or {}).items() if isinstance(v, (int, float))
        },
    }, {"session": sid})

    result = TurnResult(
        final_text=final_text, user_msg_id=user_msg_id, assistant_msg_id=assistant_msg_id,
        tool_calls=tool_calls, attached_files=attached_files or [],
        last_round_text=getattr(req, "last_round_text", ""), usage=usage,
        duration_ms=int((time.time() - started_at) * 1000), stopped=stopped, blocks=blocks,
        structured_output=getattr(req, "structured_output", None),
        structured_output_mode=getattr(req, "structured_output_mode", None),
        structured_output_attempt=getattr(req, "structured_output_attempt", None),
    )

    def close(*, continuing: bool = False) -> None:
        marked = True
        if not continuing and not beside_conversation(req):
            try:
                mark_session_finished(db, sid, stopped=assistant_msg.get("status") == "cancelled",
                                      quiet=bool(getattr(req, "quiet_finish", False)), own_msg_id=user_msg_id)
            except Exception:
                marked = False
                _log.warning("failed to mark session %s finished", sid, exc_info=True)
        if marked and not cancelled:
            runtime._release_prepared_update(sid, assistant_msg_id)
        if not cancelled or stopped:
            on_event({"type": "chat_response", "data": {
                "type": "result", "session_id": sid, "msg_id": user_msg_id,
                "assistant_msg_id": assistant_msg_id, "content": final_text,
                "blocks": blocks or (list(tap.blocks) if tap is not None else []),
                **runtime._structured_output_fields(req), **runtime._usage_fields(usage),
                # A stop hook goes on in another turn: the run is not over.
                **({"turn_continues": True} if continuing else {}),
            }})
            if bound_reply is not None:
                bound_reply.finish(final_text, attached_files=attached_files)
        if not continuing and not getattr(req, "background", False):
            # Last: a delivered message starts a turn, which shows after this one's end.
            runtime._drain_send_message_inbox(sid)

    returned = result if not cancelled or stopped else None
    carrier = interruption if returned is None else returned
    attach_close(carrier, deferred_close(close))
    if not defer:
        hand_over_close(carrier, None)
    return returned


def fail_turn(*, req, exc, bound_reply, user_msg_id, assistant_msg_id, defer=False, **state) -> TurnResult:
    """Persist the failure; its close announces it before queued input is dispatched."""
    from openprogram.runtime.conversation import turn_runtime as runtime
    from openprogram.runtime.events import emit_safe

    if bound_reply is not None:
        bound_reply.abort()
    emit_safe("turn.failed", "system", {
        "session_id": req.session_id, "user_msg_id": user_msg_id,
        "assistant_msg_id": assistant_msg_id, "error_type": type(exc).__name__,
    }, {"session": req.session_id})
    result = runtime.handle_turn_error(
        req=req, exc=exc, user_msg_id=user_msg_id, assistant_msg_id=assistant_msg_id, **state,
    )
    if not defer:
        hand_over_close(result, None)
    return result
