"""One completion boundary for new and resumed turns after reply persistence."""
from __future__ import annotations

import logging
import time

from .turn_writer import beside_conversation, mark_session_finished
from .types import TurnResult

_log = logging.getLogger(__name__)


def complete_turn(
    *, db, req, session, writer, user_msg_id, assistant_msg_id, project_baseline,
    on_event, started_at, assistant_msg, blocks, usage, tool_calls, tap, cancel_event,
    final_text="", attached_files=None, bound_reply=None, defer=False, cancelled=False,
) -> TurnResult | None:
    """Commit first, then admit side work and publish exactly one result.

    An internal interrupt still closes the persisted partial turn but returns
    None so the caller can re-raise the original interruption. A stop hook can
    defer delivery until it knows whether to keep the conversation reserved.
    """
    from openprogram.runtime.conversation import turn_runtime as runtime
    from openprogram.runtime.events import emit_safe

    sid = req.session_id
    profile, window = runtime._resolve_finalize_context(req)
    runtime.finalize_turn(
        db=db, req=req, session=session, usage=usage, assistant_msg=assistant_msg,
        assistant_msg_id=assistant_msg_id, _project_baseline=project_baseline,
        agent_profile=profile, ctx_win=window, on_event=on_event,
        head_id=writer.head_for_finalize(assistant_msg_id),
    )
    stopped = bool(cancel_event and cancel_event.is_set())
    # Capture the original policy before a deferred close leaves its scope.
    # A stream may return a committed partial reply with stopped=True.
    # Only the exception path lacks a completed stream to offer.
    if not cancelled:
        runtime._memory_jobs.submit(sid, runtime._memory_write)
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
    closed = False

    def close(*, continuing: bool = False) -> None:
        nonlocal closed
        if closed:
            return
        closed = True
        marked = True
        if not continuing and not beside_conversation(req):
            try:
                mark_session_finished(db, sid, quiet=bool(getattr(req, "quiet_finish", False)),
                                      own_msg_id=user_msg_id)
            except Exception:
                marked = False
                _log.warning("failed to mark session %s finished", sid, exc_info=True)
        if marked and not cancelled:
            runtime._release_prepared_update(sid, assistant_msg_id)
        if not continuing:
            runtime._run_slot.finishing(sid, user_msg_id)
            if not getattr(req, "background", False):
                runtime._drain_send_message_inbox(sid)
        if cancelled and not stopped:
            return
        on_event({"type": "chat_response", "data": {
            "type": "result", "session_id": sid, "msg_id": user_msg_id,
            "assistant_msg_id": assistant_msg_id, "content": final_text,
            "blocks": blocks or (list(tap.blocks) if tap is not None else []),
            **runtime._structured_output_fields(req), **runtime._usage_fields(usage),
        }})
        if bound_reply is not None:
            bound_reply.finish(final_text, attached_files=attached_files)

    if defer:
        setattr(result, "_deferred_turn_close", close)
    else:
        close()
    return None if cancelled and not stopped else result


def fail_turn(*, req, exc, bound_reply, user_msg_id, assistant_msg_id, **state) -> TurnResult:
    """Persist the failure and release the slot before dispatching queued input."""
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
    if not getattr(req, "background", False):
        runtime._drain_send_message_inbox(req.session_id)
    return result
