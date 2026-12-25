"""Turn error path — the dispatcher's except branch (dispatcher-split).

Two paths, both delegated to _turn_lifecycle:
  * placeholder present → fold the error into the same row so the chat
    UI shows a red assistant bubble (not an orphan system message next
    to an empty bubble).
  * placeholder missing → standalone system error node.

Head movement stays with the TurnWriter (``record_failure``) — the one
object allowed to move this turn's head. The failed turn is finalized
(git commit, snapshot eviction) so the git timeline has
no hole where something went wrong, the failure is classified into the
structured error taxonomy, and the error ``TurnResult`` is built. The
conversation status and the error frame are the turn's close, which the
result carries (``completion.TurnClose``).
"""
from __future__ import annotations

import logging
import time
from typing import Optional, TYPE_CHECKING

from openprogram.state.messages.failure_text import headline_fields
from openprogram.runtime.conversation.turn_runtime.completion import attach_close, deferred_close
from openprogram.runtime.conversation.turn_runtime.types import TurnResult
from openprogram.runtime.conversation.turn_runtime.finalize import finalize_error_turn
from openprogram.runtime.conversation.turn_admission.turn_lifecycle import (
    fold_error_into_placeholder as _fold_error_into_placeholder,
    write_standalone_error_node as _write_standalone_error_node,
)

if TYPE_CHECKING:
    from openprogram.runtime.conversation.turn_runtime.types import EventCallback
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.runtime.conversation.turn_runtime.turn_writer import TurnWriter

_log = logging.getLogger(__name__)


def _models_tried(req: "TurnRequest", exc: BaseException) -> dict:
    """What a failed reply says of its model: the last one asked, why Auto
    chose it, and every model that failed when there was more than one."""
    chain, seen = exc, []
    while chain is not None and chain not in seen:
        seen.append(chain)
        chain = chain.__cause__ or chain.__context__
    tried = next((e.failover for e in seen if getattr(e, "failover", None)), [])
    asked = next((e.error_model for e in seen if getattr(e, "error_model", None)), None)
    choice = getattr(req, "auto_choice", None)
    before = (getattr(req, "model_switch", None) or {}).get("tried") or []
    now = [{"model": f"{item.get('provider')}/{item.get('model')}", "reason": str(item.get("reason") or "")}
           for item in tried]
    failed = [*before, *(item for item in now if item not in before)]
    if not choice and len(failed) < 2:
        return {}
    ref = asked or getattr(req, "model_override", None)
    if not isinstance(ref, str) or "/" not in ref:
        return {}
    provider, model = ref.split("/", 1)
    fields: dict = {"provider": provider, "model": model}
    if choice:
        from openprogram.models.listing.auto_model import answered_choice
        fields["auto_choice"] = answered_choice(choice, ref if ref != req.model_override else None)
    if len(failed) > 1:
        fields["model_switch"] = failed
    return fields


def handle_turn_error(
    *,
    db,
    req: "TurnRequest",
    session: dict,
    exc: BaseException,
    writer: "TurnWriter",
    user_msg_id: str,
    assistant_msg_id: str,
    placeholder_inserted: bool,
    project_baseline,
    on_event: "EventCallback",
    started_at: float,
) -> TurnResult:
    """Fold/record the error, finalize the failed turn, build the result with its close."""
    from openprogram.runtime.conversation.run_control import raise_if_worker_stopping
    raise_if_worker_stopping()
    from openprogram.state.disk_room import in_words
    e = in_words(exc)
    from openprogram.models.providers.structured_output import (
        StructuredOutputError,
        StructuredOutputGenerationError,
        StructuredOutputUnsupportedError,
    )
    structured_error = e if isinstance(e, StructuredOutputError) else None
    structured_attempts = None
    if structured_error is not None:
        if isinstance(structured_error, StructuredOutputUnsupportedError):
            structured_attempts = 0
        elif isinstance(structured_error, StructuredOutputGenerationError):
            structured_attempts = 1
        else:
            structured_attempts = (
                getattr(req.response_format, "max_validation_retries", 0) + 1
            )
    # Classify the failure into the structured taxonomy (an LLMError
    # carries its own reason; anything else is classified) so the webui can
    # render a retryable rate-limit differently from a fatal auth/context
    # failure. See docs/design/providers/reliability/error-taxonomy-propagation.md.
    try:
        from openprogram.models.providers.failures.errors import error_kind, failure_cause, taxonomy_fields
        # The reason is always an ``ErrorReason`` value; what failed beyond
        # it (``memory_unavailable``, ``stream_idle``) is the kind; which
        # limit or refusal it was (a spent quota and its reset) is the cause.
        _e_reason, _e_retryable, _e_retry_after = taxonomy_fields(e)
        _e_kind = error_kind(e)
        _e_cause = failure_cause(e)
    except Exception:
        _log.debug("error taxonomy classification failed", exc_info=True)
        _e_reason = _e_retryable = _e_retry_after = _e_kind = _e_cause = None
    failure = {"error_reason": _e_reason, "error_retryable": _e_retryable,
               "error_retry_after_s": _e_retry_after, "error_cause": _e_cause}
    head_for_next: Optional[str] = None
    err_text: Optional[str] = None
    if placeholder_inserted:
        err_text = _fold_error_into_placeholder(
            req.session_id, assistant_msg_id, e,
            error_metadata={**failure, **_models_tried(req, e)},
        )
        if err_text is not None:
            head_for_next = assistant_msg_id
    if err_text is None:
        err_id = _write_standalone_error_node(
            db, req.session_id, user_msg_id, req.source, e,
        )
        err_text = f"[error] {type(e).__name__}: {e}"
        head_for_next = err_id
    # Move head to the failed turn so the next user message
    # chains off it, not off the user message that triggered it —
    # on an advancing turn only (turn_writer.py).
    writer.record_failure(head_for_next)
    # An error is a terminal state, not a missing one: finalize the turn
    # so the error node gets the same bookkeeping (git
    # commit, snapshot eviction) a successful turn gets. Without this the
    # git timeline has a hole exactly where something went wrong, and a
    # retry forks from a predecessor whose commit was never written.
    finalize_error_turn(
        db=db,
        req=req,
        session=session,
        assistant_msg_id=head_for_next or assistant_msg_id,
        _project_baseline=project_baseline,
        on_event=on_event,
        error_text=err_text,
    )
    # A structured-output failure also names its code and issues, so a
    # client that asked for JSON can tell an invalid schema from a reply
    # that never validated (the CLI's exit codes follow this split).
    structured_fields = (
        {"code": structured_error.code, "issues": structured_error.issues}
        if structured_error is not None else {}
    )

    def close() -> None:
        from openprogram.runtime.conversation import turn_runtime as runtime

        writer.mark_failed()
        runtime._run_slot.finishing(req.session_id, user_msg_id)
        on_event({"type": "chat_response",
                  "data": {"type": "error", "session_id": req.session_id,
                           "msg_id": user_msg_id,
                           "content": err_text, "error_detail": err_text, "reason": _e_reason,
                           **headline_fields({**failure, "error_detail": err_text}),
                           "retryable": _e_retryable,
                           "retry_after_s": _e_retry_after, "kind": _e_kind, "cause": _e_cause,
                           **structured_fields}})
        if not getattr(req, "background", False):
            runtime._drain_send_message_inbox(req.session_id)

    result = TurnResult(
        final_text="",
        user_msg_id=user_msg_id,
        assistant_msg_id=(
            assistant_msg_id if placeholder_inserted else ""),
        failed=True,
        error=str(e),
        error_kind=_e_kind,
        **failure,
        duration_ms=int((time.time() - started_at) * 1000),
        structured_error_code=(structured_error.code if structured_error else None),
        structured_output_attempts=structured_attempts,
        structured_output_issues=(structured_error.issues if structured_error else []),
    )
    attach_close(result, deferred_close(close))
    return result
