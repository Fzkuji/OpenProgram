"""Shared persistent-turn execution for Agent and ChatAgent.

Agent.run_turn and Agent.resume_turn own the public execution contract.
This package implements admission, context binding, streaming, persistence
and finalization through the existing execution driver and agent loop.
``TurnRequest`` is a call-core type: import it from
``openprogram.runtime.agent.turns.request``.
"""
from __future__ import annotations

import contextlib
import logging
import threading
import time
import uuid
from typing import TYPE_CHECKING, Any, Optional

_log = logging.getLogger(__name__)


# ``TurnResult``, the ``EventCallback`` alias and its no-op default live in
# the sibling ``types`` module.
from openprogram.runtime.conversation.turn_runtime.types import (
    EventCallback,
    TurnResult,
    _noop,
)

if TYPE_CHECKING:
    from openprogram.runtime.agent.turns.request import TurnRequest

# Leaf helpers extracted into sibling modules, re-exported so
# ``dispatcher.<name>`` and every external import resolve unchanged:
#   titles.py         — trigger_compaction
#   forced_tool.py    — dispatch_forced_tool_call (webui/routes/chat.py imports it)
#   runtime_attach.py — _wrap_agentic_runtime_block (process_runner.py imports it)
from openprogram.runtime.events import turn_performance
from openprogram.runtime.conversation.turn_runtime.titles import trigger_compaction
from openprogram.runtime.conversation.turn_runtime.forced_tool import dispatch_forced_tool_call
from openprogram.runtime.conversation.turn_runtime.runtime_attach import _wrap_agentic_runtime_block
# Stage modules called by _process_turn_once (internal — not re-exported
# for external callers):
#   preparation.py         — steps 1-2 (session/history/user persist)
#   turn_context.py — step 3 (per-turn ContextVar bindings)
#   stream_tap.py   — the on_event wrap that puts finished tool calls on record
#   call_records.py — the record of a call the model made
#   persistence.py  — phase-5 assistant persistence
#   finalize.py     — phase-6 bookkeeping
#   error_path.py   — the except branch
from openprogram.runtime.conversation.turn_runtime.preparation import prepare_turn
from openprogram.runtime.conversation.turn_runtime.turn_context import TurnBindings
from openprogram.runtime.conversation.turn_runtime.turn_writer import beside_conversation
from openprogram.runtime.conversation.turn_runtime.stream_tap import final_blocks, make_stream_tap, naming_reply_row
from openprogram.runtime.conversation.turn_runtime.error_path import handle_turn_error
from openprogram.runtime.conversation.turn_runtime import finalize
from openprogram.runtime.conversation.turn_runtime.persistence import persist_assistant_message
from openprogram.runtime import maintenance

# The agent-loop run stage. Bound as a package attribute named
# ``_run_loop_blocking`` — the seam tests patch (patch.object(D,
# "_run_loop_blocking", ...)); the orchestrator below reads the module
# global at call time so the patch always wins.
from openprogram.runtime.conversation.turn_runtime.loop_runner import (
    run_loop_blocking as _run_loop_blocking,
)


# ---------------------------------------------------------------------------
# Approval gate — used by the "ask" permission flow
# ---------------------------------------------------------------------------

from openprogram.runtime.conversation.session_settings import plan_mode as _plan_mode


from openprogram.runtime.conversation.turn_runtime.post_turn import SessionJobs, _memory_write
from openprogram.runtime.conversation.turn_runtime.completion import (
    attach_close,
    complete_turn,
    deferred_close,
    detach_close,
    end_failed_before_reply,
    end_without_reply,
    fail_turn,
    hand_over_close,
    take_expected_close,
)

_memory_jobs = SessionJobs()


def _drain_send_message_inbox(session_id: str) -> None:
    """Look at turn end for messages queued for this session
    (send_message, agent-collaboration §5.4), also those another process
    put there. One whose branch is still held by this turn's last work goes
    out in the Worker's sweep, which the end of that work wakes. Best-effort."""
    try:
        from openprogram.runtime.conversation.peer_agents.inbox import drain
        drain(session_id)
    except Exception:
        _log.debug(
            "send_message inbox drain failed for session %s",
            session_id, exc_info=True,
        )


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def finalize_turn(**kwargs) -> None:
    """Dispatch both entry points through the same finalizer."""
    return finalize.finalize_turn(**kwargs)


def _resolve_finalize_context(req: TurnRequest) -> tuple[Any, Optional[int]]:
    """Best-effort resolve ``(agent_profile, context_window)`` for ``finalize_turn``."""
    try:
        from openprogram.runtime.context.token_accounting.tokens import real_context_window as _rcw

        profile = turn_profile(req)
        return profile, _rcw(turn_model(req, profile, finalize.model_that_answered(req)))
    except Exception:
        return None, None


def _release_prepared_update(session_id: str, assistant_msg_id: str) -> None:
    """Hand a self-update this turn prepared to its supervisor; never fail the turn."""
    try:
        maintenance.turn_committed(session_id, assistant_msg_id)
    except Exception:
        _log.warning(
            "self-update turn release failed for %s turn %s",
            session_id,
            assistant_msg_id,
            exc_info=True,
        )


def execute_turn(
    req: TurnRequest,
    *,
    on_event: Optional[EventCallback] = None,
    cancel_event: Optional[threading.Event] = None,
    execution_context: dict | None = None,
) -> TurnResult:
    """Run one full agent turn, then the ordinary ``turn.stop`` gate.

    Chat Goals use canonical ordinary turns. Their terminal notification
    admits subsequent work or a read-only completion verification turn;
    the dispatcher never invokes a nested Goal Workflow.

    The content is stored on return. What announces the end (the
    conversation status, the branch, the result or error frame) is left to
    the driver that ends the turn's execution; without one it has run.
    """
    expected = take_expected_close()
    canonical = bool((execution_context or {}).get("canonical_execution"))
    if expected is not None or canonical:
        execution_context = {**(execution_context or {}), "_defer_turn_close": True}
    try:
        result = _run_gated_turn(req, on_event=on_event, cancel_event=cancel_event,
                                 execution_context=execution_context)
    except BaseException as interruption:
        hand_over_close(interruption, expected)
        raise
    hand_over_close(result, expected)
    return result


def _run_gated_turn(req: TurnRequest, *, on_event, cancel_event, execution_context) -> TurnResult:
    """The turn and the turns its stop hook adds. The result returned holds
    the close of the whole run if that is deferred."""
    # Same-session spawned turns are components inside another execution,
    # so they do not enter the top-level turn.stop gate.
    if req.source == "agent_spawn":
        return _process_turn_once(
            req, on_event=on_event, cancel_event=cancel_event,
            execution_context=execution_context)
    if req.source not in {"hook_continue"}:
        from openprogram.runtime.conversation.run_control import is_worker_draining

        if is_worker_draining():
            raise RuntimeError("worker_draining")
        with contextlib.suppress(Exception):
            from openprogram.runtime.verification.gates import get_dirty_files

            get_dirty_files().clear(req.session_id)
    install_pre_finish_verification_gate()
    deferring = bool((execution_context or {}).get("_defer_turn_close"))
    if deferring:
        from openprogram.runtime.events import get_event_bus
        if not get_event_bus().has_gates("turn.stop"):
            return _process_turn_once(
                req, on_event=on_event, cancel_event=cancel_event,
                execution_context=execution_context)
    initial_user_msg_id = getattr(req, "user_msg_id", None)
    result = _process_turn_once(
        req, on_event=on_event, cancel_event=cancel_event,
        execution_context=execution_context)
    initial_user_msg_id = initial_user_msg_id or getattr(result, "user_msg_id", None)
    # Hooks may deny the stop and force ordinary continuation turns.
    hook_crashed = False
    try:
        from openprogram.runtime.conversation.turn_runtime.stop_hook import continue_stop_hook_turns
        final = continue_stop_hook_turns(
            req, result, run_turn=_process_turn_once,
            on_event=on_event, cancel_event=cancel_event,
            execution_context=execution_context)
    except Exception:
        _log.warning("turn.stop hook continuation failed for session %s",
                     req.session_id, exc_info=True)
        final = result
        hook_crashed = True
    except BaseException as interruption:
        # Cut off before the hook decided: the turn's close goes with it.
        if (close := detach_close(result)) is not None:
            attach_close(interruption, close)
        raise
    if getattr(final, "_execution_safe_point_handoff", False):
        return final
    close = detach_close(final)
    if close is None and hook_crashed and deferring and not getattr(final, "failed", False):
        # An earlier turn flushed its reply with ``continuing=True`` before
        # the hook continuation crashed; its close is what is left of it.
        def close() -> None:
            _close_after_hook_crash(req, getattr(final, "user_msg_id", None) or initial_user_msg_id)
    if close is not None:
        attach_close(final, deferred_close(close))
    return final


def _close_after_hook_crash(req: TurnRequest, user_msg_id: str | None) -> None:
    """Close a run whose reply was announced before its stop hook's
    continuation crashed: everything but the frame, which was sent."""
    try:
        from openprogram.runtime.context import session_database
        from openprogram.runtime.conversation.turn_runtime.turn_writer import mark_session_finished
        if not beside_conversation(req):
            mark_session_finished(
                session_database.turn_store(req.session_id),
                req.session_id,
                quiet=bool(getattr(req, "quiet_finish", False)),
                own_msg_id=user_msg_id,
            )
    except Exception:
        _log.warning("failed to mark session %s finished after stop-hook crash",
                     req.session_id, exc_info=True)
    if not getattr(req, "background", False):
        _drain_send_message_inbox(req.session_id)


from openprogram.runtime.conversation.memory_execution import scoped_execution as _memory_execution


def _structured_output_fields(req) -> dict:
    """The parsed structured output of a ``response_format`` turn, for the
    result frame. A client that asked for JSON (the CLI's ``--json-schema``)
    reads the value from here instead of re-parsing the reply text."""
    if getattr(req, "structured_output_mode", None) is None:
        return {}
    return {
        "structured_output": req.structured_output,
        "structured_output_mode": req.structured_output_mode,
    }


def _usage_fields(usage) -> dict:
    """The turn's token counts for the result frame: every provider request
    of the turn summed, a paused turn's requests before the pause included
    (``_seed_tally_from_continuation``). A client that drives turns (the
    SDK) reads them here; the in-flight ``context_usage`` reports stay in
    the Worker."""
    if not isinstance(usage, dict):
        return {}
    if usage.get("external_provider"):
        # External engines can report a result without a model request count.
        return {"usage": dict(usage)}
    counts = {key: int(usage.get(key) or 0) for key in (
        "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
        "provider_request_count")}
    return {"usage": counts} if counts["provider_request_count"] else {}


@_memory_execution
def execute_continuation(
    continuation,
    *,
    on_event: Optional[EventCallback] = None,
    cancel_event: Optional[threading.Event] = None,
    execution_context: dict | None = None,
) -> TurnResult:
    """Resume an Agent checkpoint without replaying dispatcher admission.
    Its close is left to the driver as in :func:`execute_turn`."""
    expected = take_expected_close()
    try:
        result = _continue_turn(continuation, on_event=on_event, cancel_event=cancel_event,
                                execution_context=execution_context, defer=expected is not None)
    except BaseException as interruption:
        hand_over_close(interruption, expected)
        raise
    hand_over_close(result, expected)
    return result


def _continue_turn(
    continuation,
    *,
    on_event: Optional[EventCallback] = None,
    cancel_event: Optional[threading.Event] = None,
    execution_context: dict | None = None,
    defer: bool = False,
) -> TurnResult:
    """Run the attempt of :func:`execute_continuation`.

    A continuation owns an already-persisted user node and assistant
    placeholder.  Re-entering ``_process_turn_once`` would append both again,
    start a second memory write, and run the normal finalizer twice.  This
    path therefore only rebuilds provider context, binds the original
    per-turn identity, executes the durable frontier, and finalizes the
    original assistant id once it really ends.
    """
    import asyncio
    from openprogram.host.cancellation import Cancelled
    from openprogram.models.providers.failures.errors import ExecInterrupt
    from openprogram.models.usage.context import _current as _usage_label
    from openprogram.runtime.conversation.run_control import is_worker_stopping
    from openprogram.runtime.conversation.turn_runtime.persistence import persist_assistant_message
    from openprogram.runtime.conversation.turn_runtime.turn_writer import TurnWriter
    from openprogram.runtime.context.compaction.persistence import rendered_history

    started_at = time.time()
    req = continuation.request
    on_event = on_event or _noop
    from openprogram.runtime.context import session_database
    db = session_database.turn_store(req.session_id)
    session = db.get_session(req.session_id)
    if session is None:
        raise RuntimeError("continuation session is missing")
    user_msg_id = continuation.user_message_id
    assistant_msg_id = continuation.assistant_message_id
    on_event = naming_reply_row(on_event, req.session_id, user_msg_id, assistant_msg_id)
    if not db.message_exists(req.session_id, user_msg_id):
        raise RuntimeError("continuation user anchor is missing")
    if not db.message_exists(req.session_id, assistant_msg_id):
        raise RuntimeError("continuation assistant placeholder is missing")

    _usage_before = _usage_label.get()
    _plan_tok = _plan_mode.current_session_id.set(req.session_id)
    context = execution_context if execution_context is not None else {}
    writer = TurnWriter(db, req)
    _bindings: Optional[TurnBindings] = None
    _bound_reply = None
    _on_event_persist = None
    _agentic_tool_names: dict[str, str] = {}
    _ordered_blocks: list[dict] = []
    history: list[dict] = []
    try:
        try:
            history = rendered_history(db, req.session_id, head_id=user_msg_id) or []
            from openprogram.state.memory.policy import bind_history
            bind_history(req, history)
            _bind_usage_branch(db, req.session_id, getattr(req, "branch_id", None))
            # Resume is not a new admission: keep the original user node, assistant
            # placeholder, and assistant id. Bind the same per-turn identity the
            # first attempt used.
            _bindings = TurnBindings.bind(
                req=req, assistant_msg_id=assistant_msg_id, db=db,
                snapshot_project_baseline=False,
            )
            from openprogram.runtime.conversation import bound_reply as _bound_reply_mod
            _bound_reply = _bound_reply_mod.attach(req, assistant_msg_id, resumed=True)
            _on_event_persist = make_stream_tap(
                on_event=_bound_reply.tap(on_event) if _bound_reply else on_event,
                req=req,
                assistant_msg_id=assistant_msg_id,
                placeholder_inserted=True,
                agentic_tool_names=_agentic_tool_names,
            )
            try:
                final_text, usage, tool_calls = _run_loop_blocking(
                    req=req,
                    history=history,
                    on_event=_on_event_persist,
                    cancel_event=cancel_event,
                    assistant_msg_id=assistant_msg_id,
                    agentic_tool_names_out=_agentic_tool_names,
                    ordered_blocks_out=_ordered_blocks,
                    execution_context=context,
                    continuation=continuation,
                )
            finally:
                turn_performance.finishing(cancel_event)
                _on_event_persist.flush()
        except (asyncio.CancelledError, Cancelled, ExecInterrupt) as _cancel_exc:
            if _bound_reply is not None:
                _bound_reply.abort()
            if str(_cancel_exc) == "worker_stopping" or (
                is_worker_stopping() and not (cancel_event is not None and cancel_event.is_set())
            ):
                raise
            _stopped_ev = (
                cancel_event
                if cancel_event is not None and cancel_event.is_set()
                else threading.Event()
            )
            _stopped_ev.set()
            _cancel_blocks = (
                final_blocks(_on_event_persist, _ordered_blocks, _stopped_ev)
                if _on_event_persist is not None
                else list(_ordered_blocks)
            )
            assistant_msg, _blocks, _tcalls, _usage = persist_assistant_message(
                db=db,
                req=req,
                session=session,
                usage={},
                final_text="",
                history=history,
                tool_calls=[],
                _ordered_blocks=_cancel_blocks,
                _agentic_tool_names=_agentic_tool_names,
                _placeholder_inserted=True,
                cancel_event=_stopped_ev,
                assistant_msg_id=assistant_msg_id,
                user_msg_id=user_msg_id,
            )
            result = complete_turn(
                db=db, req=req, session=session, writer=writer,
                user_msg_id=user_msg_id, assistant_msg_id=assistant_msg_id,
                project_baseline=None, on_event=on_event, started_at=started_at,
                assistant_msg=assistant_msg, blocks=_blocks, usage=_usage, tool_calls=_tcalls,
                tap=_on_event_persist, interruption=_cancel_exc, cancel_event=cancel_event, defer=defer,
            )
            if result is not None:
                return result
            raise
        except Exception as e:
            return fail_turn(
                db=db, req=req, session=session, writer=writer,
                user_msg_id=user_msg_id, assistant_msg_id=assistant_msg_id,
                project_baseline=None, on_event=on_event, started_at=started_at,
                exc=e, bound_reply=_bound_reply, placeholder_inserted=True, defer=defer,
            )
        except BaseException:
            if _bound_reply is not None:
                _bound_reply.abort()
            raise
        finally:
            if _bindings is not None:
                _bindings.release(suspended=bool(context.get("safe_point_committed")))

        if context.get("safe_point_committed"):
            if _bound_reply is not None:
                _bound_reply.pause()
            result = TurnResult(
                final_text="",
                user_msg_id=user_msg_id,
                assistant_msg_id=assistant_msg_id,
            )
            setattr(result, "_execution_safe_point_handoff", True)
            return result

        # The pre-pause trace is part of tool_calls, so files attached
        # before the pause go out too (same step as 4b in _process_turn_once).
        final_text, attached_files = _reply_attachments(
            final_text, tool_calls, req, _turn_started_at(db, req.session_id, user_msg_id))

        _close_task_at_turn_end(req, assistant_msg_id, cancel_event)
        assistant_msg, _blocks, tool_calls, usage = persist_assistant_message(
            db=db,
            req=req,
            session=session,
            usage=usage,
            final_text=final_text,
            history=history,
            tool_calls=tool_calls,
            _ordered_blocks=final_blocks(_on_event_persist, _ordered_blocks, cancel_event),
            _agentic_tool_names=_agentic_tool_names,
            _placeholder_inserted=True,
            cancel_event=cancel_event,
            assistant_msg_id=assistant_msg_id,
            user_msg_id=user_msg_id,
        )
        return complete_turn(
            db=db, req=req, session=session, writer=writer,
            user_msg_id=user_msg_id, assistant_msg_id=assistant_msg_id,
            project_baseline=None, on_event=on_event, started_at=started_at,
            assistant_msg=assistant_msg, blocks=_blocks, usage=usage, tool_calls=tool_calls,
            tap=_on_event_persist, cancel_event=cancel_event,
            final_text=final_text, attached_files=attached_files, bound_reply=_bound_reply,
            defer=defer,
        )
    finally:
        with contextlib.suppress(ValueError):
            _plan_mode.current_session_id.reset(_plan_tok)
        _usage_label.set(_usage_before)


def _turn_started_at(db, session_id: str, user_msg_id: str) -> float | None:
    """When a resumed turn started: its user message's time. ``None``
    (nothing produced is attached) when the store has no time for it."""
    try:
        rows = db.get_messages_by_id(session_id, [user_msg_id])
        value = rows[0].get("timestamp") if rows else None
        return float(value) if value else None
    except Exception:
        return None


def _close_task_at_turn_end(req, assistant_msg_id: str, cancel_event) -> None:
    """Tell Programs a reply ended normally (the ``reply_ended`` turn moment:
    the task board closes or carries the open task), unless it was stopped."""
    if cancel_event is not None and cancel_event.is_set():
        return
    from openprogram.runtime.conversation import turn_hooks
    for reply_ended in turn_hooks.handlers("reply_ended"):
        try:
            reply_ended(req, assistant_msg_id)
        except Exception:
            # The reply is whole without it; the task stays open for the next turn.
            _log.debug("task not closed at the end of the turn", exc_info=True)


def _reply_attachments(final_text: str, tool_calls, req, started_at) -> tuple[str, list[str]]:
    """The reply text with the markers of the files the turn hands back, and
    the paths a channel may upload (the ``reply_attachments`` turn moment)."""
    from openprogram.runtime.conversation import turn_hooks
    paths: list[str] = []
    for attach in turn_hooks.handlers("reply_attachments"):
        final_text, attached = attach(final_text, tool_calls, req, started_at)
        paths.extend(attached)
    return final_text, paths


def _bind_usage_branch(db, session_id: str, branch_id: str | None = None) -> None:
    """Name the branch the turn runs on in the usage context, once its user
    message is stored: the prompt-cache check compares a request with the
    last one on its own branch (``models/usage/prefix_fingerprint.py``) and
    the usage tracker files the turn's occupancy under it
    (``context/token_accounting/usage.py``). The branch is the one frozen at admission; the
    selected branch only for a request admitted without one."""
    try:
        from dataclasses import replace as _replace
        from openprogram.models.usage.context import _current as _usage_cur

        branch = branch_id
        if branch is None:
            meta = db.get_session(session_id) or {}
            branch = meta.get("active_branch_id") if isinstance(meta, dict) else None
        current = _usage_cur.get()
        if current.branch_id != branch:
            _usage_cur.set(_replace(current, branch_id=branch))
    except Exception:
        # Observability only: without it the turn is compared across branches.
        _log.debug("usage branch binding failed", exc_info=True)


@_memory_execution
def _process_turn_once(
    req: TurnRequest,
    *,
    on_event: Optional[EventCallback] = None,
    cancel_event: Optional[threading.Event] = None,
    execution_context: dict | None = None,
) -> TurnResult:
    """Run the turn and hand the thread back labelled as it came.

    The turn labels this thread's model calls as its own (``chat``, its
    conversation and branch); a pooled thread that kept the label would
    count whatever it runs next as this conversation's chat.
    """
    from openprogram.models.usage.context import _current as _usage_label
    before = _usage_label.get()
    plan_before = _plan_mode.current_session_id.get()
    try:
        return _run_turn_once(req, on_event=on_event, cancel_event=cancel_event,
                              execution_context=execution_context)
    finally:
        _plan_mode.current_session_id.set(plan_before)
        _usage_label.set(before)


def _run_turn_once(
    req: TurnRequest,
    *,
    on_event: Optional[EventCallback] = None,
    cancel_event: Optional[threading.Event] = None,
    execution_context: dict | None = None,
) -> TurnResult:
    """Synchronous wrapper that runs one full agent turn.

    Why sync: callable from channel worker threads without async
    coloring leaking everywhere. Internally we spin up a fresh asyncio
    loop and run the agent_loop EventStream to completion.

    Pipeline:
      1. Load/create session in SessionDB
      2. Persist the user message (so the turn is recorded even if
         agent_loop crashes mid-stream)
      3. Build AgentContext (system prompt + history + tools)
      4. Run agent_loop, forwarding each event via ``on_event``
         (transformed into ``chat_response`` envelopes that match
         what the webui chat path used to emit, so TUI/web handlers
         work without changes)
      5. Persist the assistant message + any tool_result rows
      6. Update sessions.head_id, last_prompt_tokens, updated_at
      7. Return TurnResult with the final text + usage
    """
    started_at = time.time()
    on_event = on_event or _noop
    defer = bool((execution_context or {}).get("_defer_turn_close"))
    user_msg_id = req.user_msg_id or uuid.uuid4().hex[:12]
    req.user_msg_id = user_msg_id
    from openprogram.runtime.conversation import turn_hooks
    for wrap_events in turn_hooks.handlers("turn_events"):
        on_event = wrap_events(on_event, req)
    on_event = naming_reply_row(on_event, req.session_id, user_msg_id, user_msg_id + "_reply")
    # User slash actions are still durable Agent turns. Keep their existing
    # DAG-specific behavior behind the same dispatcher/driver lifecycle so
    # public transports do not start a separate slash-action thread.
    from openprogram.runtime.agent.turns.request import slash_action_of

    slash_action = slash_action_of(req)
    if slash_action is not None:
        try:
            from openprogram.runtime.conversation.turn_runtime.slash_actions import (
                run_merge as _run_merge,
                run_spawn as _run_spawn,
            )

            action_payload = dict(req.structured_output or {})
            if slash_action == "spawn":
                action_ok = _run_spawn(
                    session_id=req.session_id,
                    msg_id=user_msg_id,
                    kwargs=action_payload,
                    agent_id=req.agent_id,
                )
            else:
                action_ok = _run_merge(
                    session_id=req.session_id,
                    msg_id=user_msg_id,
                    kwargs=action_payload,
                    agent_id=req.agent_id,
                    branch_id=getattr(req, "branch_id", None),
                )
            return TurnResult(
                final_text="",
                user_msg_id=user_msg_id,
                assistant_msg_id="",
                failed=action_ok is False,
                error=(f"{req.interaction} failed" if action_ok is False else ""),
            )
        except Exception as exc:
            return TurnResult(
                final_text="",
                user_msg_id=user_msg_id,
                assistant_msg_id="",
                failed=True,
                error=f"{req.interaction} failed: {type(exc).__name__}: {exc}",
            )

    # Usage metering: label every LLM call in this turn with its source.
    # Default to "chat", but DON'T clobber a source an outer scope already
    # set (an Agent method runtime / subagent wraps the turn in
    # ``usage_scope(call_kind="exec"|"subagent")`` before calling us). Set
    # the contextvar directly (not a ``with``) so it spans the whole sync
    # turn, mirroring the plan-mode contextvar set just below.
    try:
        from dataclasses import replace as _replace
        from openprogram.models.usage.context import (
            current_usage_context, _current as _usage_cur,
        )
        _cur = current_usage_context()
        # A turn that runs with other instructions than the conversation's
        # own is compared for prompt-cache breaks with its own kind only.
        _lane = "goal_verification" if req.goal_verification else (
            req.source if (req.source or "").startswith("self_update_") else None)
        _turn_ws = (
            execution_context.get("workspace_id")
            if isinstance(execution_context, dict) and isinstance(execution_context.get("workspace_id"), str)
            else (
                req.authority.get("workspace_id")
                if isinstance(getattr(req, "authority", None), dict)
                and isinstance(req.authority.get("workspace_id"), str)
                else None
            )
        )
        _auth = req.authority if isinstance(getattr(req, "authority", None), dict) else {}
        _org = _cur.org_id or (
            _auth.get("org_id") if isinstance(_auth.get("org_id"), str) and _auth.get("org_id") else None
        )
        _ws = _cur.workspace_id or (
            _auth.get("workspace_id") if isinstance(_auth.get("workspace_id"), str) and _auth.get("workspace_id") else _turn_ws
        )
        _tenant = _cur.tenant_id or (
            _auth.get("tenant_id") if isinstance(_auth.get("tenant_id"), str) and _auth.get("tenant_id") else None
        )
        _principal = _cur.principal_id or (
            _auth.get("principal_id") if isinstance(_auth.get("principal_id"), str) and _auth.get("principal_id") else None
        )
        _proj = _cur.project_id or (
            getattr(req, "project_id", None)
            or (_auth.get("project_id") if isinstance(_auth.get("project_id"), str) and _auth.get("project_id") else None)
        )
        if _proj is None and getattr(req, "session_id", None):
            try:
                from openprogram.runtime.execution.projections.public import project_id_for_session

                _cand_proj = project_id_for_session(req.session_id)
                if _cand_proj and _cand_proj != "default":
                    _proj = _cand_proj
            except Exception:
                _proj = None
        if _cur.call_kind is None:
            _usage_cur.set(_replace(_cur,
                call_kind="chat", agent_id=req.agent_id, session_id=req.session_id,
                prefix_lane=_lane, org_id=_org, workspace_id=_ws,
                tenant_id=_tenant, principal_id=_principal, project_id=_proj))
        else:
            # Keep the outer source (exec/subagent) but fill in this turn's
            # session/agent so nested compaction/summary calls attribute right.
            _usage_cur.set(_replace(
                _cur,
                agent_id=_cur.agent_id or req.agent_id,
                session_id=_cur.session_id or req.session_id,
                prefix_lane=_lane,
                org_id=_org,
                workspace_id=_ws,
                tenant_id=_tenant,
                principal_id=_principal,
                project_id=_proj,
            ))
    except Exception:
        # Usage metering is observability, never a reason to fail a turn;
        # a miss only mis-attributes this turn's token counts.
        _log.debug("usage context binding failed", exc_info=True)

    # Plan-mode session context: expose ``req.session_id`` so the
    # enter_plan_mode / exit_plan_mode tool bodies can flip the
    # per-session flag without args plumbing. ContextVars propagate
    # through asyncio tasks, so any coroutine the agent loop spawns
    # from this turn (including tool executes) sees the same value.
    _plan_mode.current_session_id.set(req.session_id)

    # Suffix matches the `/run` path (server.py) and the webui React
    # client's `replyId()` — all three mint the assistant reply id as
    # ``<user_msg_id>_reply`` so the live streaming bubble's
    # ``data-msg-id`` matches the persisted DAG node id without a
    # reload. (Was ``_a``, which only the post-refresh view resolved.)
    assistant_msg_id = user_msg_id + "_reply"

    # Lazy imports — dispatcher is imported by webui at startup; the
    # agent_loop chain pulls in providers + httpx + many heavy deps
    # we don't want to load until first use.
    from openprogram.runtime.context import session_database
    db = session_database.turn_store(req.session_id)
    from openprogram.runtime.conversation.turn_runtime.turn_writer import TurnWriter
    _writer = TurnWriter(db, req)

    # 1-2. Session ensure + history resolution + user-message persist
    #      (preparation.py). Head movement stays inside the TurnWriter.
    with maintenance.turn_admission(req.source) as admitted:
        if not admitted:
            if maintenance.hold_turn(req):
                return end_without_reply(TurnResult(
                    final_text=maintenance.HELD_MESSAGE,
                    user_msg_id=user_msg_id,
                    assistant_msg_id=assistant_msg_id,
                    error_reason=maintenance.HELD_REASON,
                ), {
                    "type": "result", "session_id": req.session_id, "msg_id": user_msg_id,
                    "assistant_msg_id": assistant_msg_id, "content": maintenance.HELD_MESSAGE, "blocks": [],
                }, session_id=req.session_id, on_event=on_event, defer=defer)
            message = "This turn did not run: OpenProgram is switching to an update. Send it again once the update has finished."
            return end_without_reply(TurnResult(
                final_text="",
                user_msg_id=user_msg_id,
                assistant_msg_id=assistant_msg_id,
                failed=True,
                error=message,
                error_reason="SELF_UPDATE_MAINTENANCE",
                error_retryable=True,
            ), {
                "type": "error",
                "session_id": req.session_id,
                "msg_id": user_msg_id,
                "content": message,
                "reason_code": "SELF_UPDATE_MAINTENANCE",
            }, session_id=req.session_id, on_event=on_event, defer=defer)
        restart_existing = bool(
            execution_context and execution_context.get("restart_initial")
            and db.message_exists(req.session_id, user_msg_id)
        )
        if restart_existing:
            from openprogram.runtime.context.compaction.persistence import rendered_history
            session = db.get_session(req.session_id)
            history = rendered_history(db, req.session_id, head_id=user_msg_id) or []
            req.user_already_persisted = True
            from openprogram.state.memory.policy import bind_history
            bind_history(req, history)
        else:
            session, history = prepare_turn(
                db=db, req=req, writer=_writer,
                user_msg_id=user_msg_id, on_event=on_event,
                assistant_msg_id=assistant_msg_id,
            )
        # The admission lock is released only after quiescence can observe us.
        # A background turn runs beside the conversation and leaves its
        # status to the turns the owner sees.
        if not beside_conversation(req):
            db.update_session(req.session_id, status="running")
    turn_performance.prepared("message_ms")

    import asyncio
    from openprogram.host.cancellation import Cancelled
    from openprogram.models.providers.failures.errors import ExecInterrupt
    from openprogram.runtime.conversation.run_control import is_worker_stopping
    from openprogram.runtime.events import emit_safe as _emit_safe

    _bindings: Optional[TurnBindings] = None
    _project_baseline = None
    _placeholder_inserted = False
    _bound_reply = None
    _on_event_persist = None
    _agentic_tool_names: dict[str, str] = {}
    _ordered_blocks: list[dict] = []

    # 3-4. Everything after ``status="running"`` lives under one try/finally so
    #      any failure during TurnBindings.bind, message_exists,
    #      open_placeholder, or the agent loop always releases ContextVars
    #      and converges session status + error frame via handle_turn_error.
    try:
        _bind_usage_branch(db, req.session_id, getattr(req, "branch_id", None))

        # 事件层：用户轮已落盘，agent loop 即将启动。
        _start_payload: dict[str, Any] = {
            "session_id": req.session_id,
            "user_msg_id": user_msg_id,
            "assistant_msg_id": assistant_msg_id,
        }
        if _turn_ws:
            _start_payload["workspace_id"] = _turn_ws
        _emit_safe("turn.start", "system", _start_payload, {"session": req.session_id})

        # 3. Per-turn ContextVar bindings (turn_context.py): GraphStore +
        #    DAG runtime + turn id + worktree cwd + deferred-tool set,
        #    plus the project auto-commit baseline snapshot.
        _bindings = TurnBindings.bind(
            req=req, assistant_msg_id=assistant_msg_id, db=db,
        )
        _project_baseline = _bindings.project_baseline

        # 3a. Asynchronous audio attachment transcription stage: runs after
        #     durable admission and ``chat_ack`` so slow local/cloud STT never
        #     blocks message acknowledgement or pre-admission branch locks.
        #     Skip importing and DB-reading on plain text turns with no
        #     attachments so normal sends stay zero-overhead.
        _raw_user_text = req.user_text if isinstance(req.user_text, str) else ""
        _may_have_audio = bool(
            restart_existing
            or getattr(req, "has_audio_attachments", False)
            or req.attachments
            or not _raw_user_text.strip()
            or "[attachment:" in _raw_user_text
        )
        if _may_have_audio:
            from openprogram.runtime.conversation.turn_runtime.audio_prepare import prepare_turn_audio
            _audio_outcome = prepare_turn_audio(
                db=db,
                req=req,
                user_msg_id=user_msg_id,
                on_event=on_event,
                cancel_event=cancel_event,
                restarted=restart_existing,
            )
            if _audio_outcome.worker_stopping:
                raise ExecInterrupt("worker_stopping")
            if _audio_outcome.cancelled:
                raise Cancelled("audio transcription cancelled")
            if not _audio_outcome.proceed_to_llm:
                return end_failed_before_reply(
                    TurnResult(
                        final_text="",
                        user_msg_id=user_msg_id,
                        assistant_msg_id=assistant_msg_id,
                        failed=True,
                        error=_audio_outcome.message,
                        error_reason=_audio_outcome.reason_code or "transcription_failed",
                        error_retryable=True,
                    ),
                    {
                        "type": "error",
                        "session_id": req.session_id,
                        "msg_id": user_msg_id,
                        "content": _audio_outcome.message,
                        "reason_code": _audio_outcome.reason_code or "transcription_failed",
                        "retryable": True,
                    },
                    db=db,
                    req=req,
                    user_msg_id=user_msg_id,
                    on_event=on_event,
                    defer=defer,
                )

        # 3b. Persist an assistant *placeholder* row so the row exists in
        #     the DB before tool_execution_end events start firing. This
        #     lets the in-flight tool rows (added by the stream tap) hang
        #     off ``caller = assistant_msg_id`` — and lets a mid-turn page
        #     refresh actually find them via the parent aggregation in
        #     webui/persistence._aggregate_tool_messages. We update this
        #     row's content + tool_calls/blocks at turn end (step 5) once
        #     the LLM's final text is known.
        _placeholder_inserted = (
            restart_existing and db.message_exists(req.session_id, assistant_msg_id)
        ) or _writer.open_placeholder(assistant_msg_id, user_msg_id)

        # 4. Run the agent loop. Errors below get caught and reported as
        #    a system message so the conversation isn't left in a stuck
        #    "agent is thinking…" state.
        # In both paths we pass history WITHOUT the new user message:
        # * user_already_persisted=False: history was loaded before the
        #   DB append, so it doesn't include user_msg. agent_loop will
        #   add UserMessage prompt to context.messages itself.
        # * user_already_persisted=True: history was reloaded post-append
        #   and DOES include user_msg — but we trim it back off, and
        #   call agent_loop (not _continue) so the prompt mechanism
        #   adds it exactly once. Previously this branch passed history
        #   as-is (with user_msg) to agent_loop_continue which left
        #   the new user msg duplicated at the tail of every request
        #   prefix and broke OpenAI prompt caching.
        if req.user_already_persisted and history and history[-1].get("id") == user_msg_id:
            loop_history = history[:-1]
        else:
            loop_history = history
        # _agentic_tool_names is filled by _run_loop_blocking once it
        # resolves the tool list: the turn's Programs, with the ``expose``
        # of each. Step 5 below filters their calls out of the assistant
        # message's tool_calls (they render as their own runtime-block row
        # instead of as collapsed tool cards under the assistant bubble).
        # A Program records its call itself, so the stream tap, which
        # shares the dict, adds to that record (``call_records``).
        # Wrap on_event so we can sniff tool_execution_end envelopes
        # and write each completed tool row to the DB incrementally —
        # without changing _run_loop_blocking's signature (test
        # mocks wrap it positionally and would break on a new kwarg).
        # A chat bound to a channel account sends this reply there too
        # (bound_reply.py); None when the chat is unbound or the turn's
        # source is answered by the channel's inbound path.
        from openprogram.runtime.conversation import bound_reply as _bound_reply_mod
        _bound_reply = _bound_reply_mod.attach(
            req, assistant_msg_id, resumed=bool((execution_context or {}).get("held_replay")))
        _on_event_persist = make_stream_tap(
            on_event=_bound_reply.tap(on_event) if _bound_reply else on_event, req=req,
            assistant_msg_id=assistant_msg_id,
            placeholder_inserted=_placeholder_inserted,
            agentic_tool_names=_agentic_tool_names,
        )
        try:
            final_text, usage, tool_calls = _run_loop_blocking(
                req=req,
                history=loop_history,
                on_event=_on_event_persist,
                cancel_event=cancel_event,
                assistant_msg_id=assistant_msg_id,
                agentic_tool_names_out=_agentic_tool_names,
                ordered_blocks_out=_ordered_blocks,
                execution_context=execution_context,
            )
        finally:
            turn_performance.finishing(cancel_event)
            _on_event_persist.flush()
    except (asyncio.CancelledError, Cancelled, ExecInterrupt) as _cancel_exc:
        if _bound_reply is not None:
            _bound_reply.abort()
        if str(_cancel_exc) == "worker_stopping" or (
            is_worker_stopping() and not (cancel_event is not None and cancel_event.is_set())
        ):
            raise
        _stopped_ev = (
            cancel_event
            if cancel_event is not None and cancel_event.is_set()
            else threading.Event()
        )
        _stopped_ev.set()
        _cancel_blocks = (
            final_blocks(_on_event_persist, _ordered_blocks, _stopped_ev)
            if _on_event_persist is not None
            else list(_ordered_blocks)
        )
        assistant_msg, _blocks, _tcalls, _usage = persist_assistant_message(
            db=db,
            req=req,
            session=session,
            usage={},
            final_text="",
            history=history,
            tool_calls=[],
            _ordered_blocks=_cancel_blocks,
            _agentic_tool_names=_agentic_tool_names,
            _placeholder_inserted=_placeholder_inserted,
            cancel_event=_stopped_ev,
            assistant_msg_id=assistant_msg_id,
            user_msg_id=user_msg_id,
        )
        result = complete_turn(
            db=db, req=req, session=session, writer=_writer,
            user_msg_id=user_msg_id, assistant_msg_id=assistant_msg_id,
            project_baseline=_project_baseline, on_event=on_event, started_at=started_at,
            assistant_msg=assistant_msg, blocks=_blocks, usage=_usage, tool_calls=_tcalls,
            tap=_on_event_persist if _placeholder_inserted else None, interruption=_cancel_exc,
            cancel_event=cancel_event, defer=defer,
        )
        if result is not None:
            return result
        raise
    except Exception as e:
        return fail_turn(
            db=db, req=req, session=session, writer=_writer,
            user_msg_id=user_msg_id, assistant_msg_id=assistant_msg_id,
            project_baseline=_project_baseline, on_event=on_event, started_at=started_at,
            exc=e, bound_reply=_bound_reply, placeholder_inserted=_placeholder_inserted, defer=defer,
        )
    except BaseException:
        if _bound_reply is not None:
            _bound_reply.abort()
        raise
    finally:
        # Release the Agent method runtime hook. Runs on success,
        # exception, AND inside the early-return above (finally fires
        # before return is actually executed).
        if _bindings is not None:
            _bindings.release(suspended=bool(
                execution_context is not None
                and execution_context.get("safe_point_committed")
            ))

    if execution_context is not None and execution_context.get("safe_point_committed"):
        if _bound_reply is not None:
            _bound_reply.pause()
        result = TurnResult(
            final_text="",
            user_msg_id=user_msg_id,
            assistant_msg_id=assistant_msg_id,
        )
        setattr(result, "_execution_safe_point_handoff", True)
        return result

    # 4b. Files the turn handed back via ``send_file`` become attachment
    #     markers on the end of the reply text. Doing it here — on the
    #     one local every consumer reads — puts them in the stored
    #     message (so web chat renders a file card), in the streamed
    #     result, and in the TurnResult the channel layer uploads from,
    #     in one move. Same lexicon as an inbound attachment, deliberately.
    #     A resumed turn does the same in execute_continuation.
    #     Deliverables the turn produced (a deck a script built, named in
    #     the reply) are attached the same way without a send_file call.
    final_text, attached_files = _reply_attachments(final_text, tool_calls, req, started_at)

    # 4c. A reply that ended normally closes the task it worked on. A
    #     stopped, paused or failed one leaves the task as it stood.
    _close_task_at_turn_end(req, assistant_msg_id, cancel_event)

    # 5. Persist the assistant message (phase 5) — extracted to
    #    persistence.py (dispatcher-split step 5). Returns the
    #    possibly-rewritten usage + filtered tool_calls + ordered
    #    blocks, which finalize (6) and the TurnResult (7) consume.
    assistant_msg, blocks, tool_calls, usage = persist_assistant_message(
        db=db,
        req=req,
        session=session,
        usage=usage,
        final_text=final_text,
        history=history,
        tool_calls=tool_calls,
        _ordered_blocks=final_blocks(_on_event_persist, _ordered_blocks, cancel_event),
        _agentic_tool_names=_agentic_tool_names,
        _placeholder_inserted=_placeholder_inserted,
        cancel_event=cancel_event,
        assistant_msg_id=assistant_msg_id,
        user_msg_id=user_msg_id,
    )

    return complete_turn(
        db=db, req=req, session=session, writer=_writer,
        user_msg_id=user_msg_id, assistant_msg_id=assistant_msg_id,
        project_baseline=_project_baseline, on_event=on_event, started_at=started_at,
        assistant_msg=assistant_msg, blocks=blocks, usage=usage, tool_calls=tool_calls,
        tap=_on_event_persist if _placeholder_inserted else None, cancel_event=cancel_event,
        final_text=final_text, attached_files=attached_files, bound_reply=_bound_reply,
        defer=defer,
    )


# ---------------------------------------------------------------------------
# The Agent profile and model live in ``model_tools``. ``loop_runner`` reads
# ``_load_agent_profile`` / ``_resolve_model`` through this package at call
# time, so they are the seams tests patch.
# ---------------------------------------------------------------------------
from openprogram.runtime.conversation.model_tools import (
    load_agent_profile as _load_agent_profile,
    resolve_model as _resolve_model,
)


def turn_profile(req: TurnRequest) -> dict:
    """The Agent profile of the turn, the caller's own copy. Between ``TurnBindings.bind`` and the end
    of the turn it is read once, so a profile saved meanwhile takes effect with the next turn."""
    from copy import deepcopy

    if req.profile_snapshot is not None:
        return deepcopy(req.profile_snapshot)
    resolved = getattr(req, "_resolved", None)
    if resolved is None:
        return _load_agent_profile(req.agent_id)
    key = "profile", req.agent_id
    if key not in resolved:
        resolved[key] = _load_agent_profile(req.agent_id)
    return deepcopy(resolved[key])


def turn_model(req: TurnRequest, profile: dict, override: Optional[str]):
    """The model ``override`` names, or the profile's own, looked up once as in ``turn_profile``."""
    resolved = getattr(req, "_resolved", None)
    if resolved is None or not override:
        return _resolve_model(profile, override)
    key = "model", override
    if key not in resolved:
        resolved[key] = _resolve_model(profile, override)
    return resolved[key]


def process_user_turn(req, *, on_event=None, cancel_event=None, execution_context=None):
    """Compatibility entry; production conversations use the ChatAgent type."""
    from openprogram.runtime.conversation.chat import ChatAgent
    return ChatAgent().run_turn(req, on_event=on_event, cancel_event=cancel_event,
                                execution_context=execution_context)


def process_agent_continuation(continuation, *, on_event=None, cancel_event=None,
                               execution_context=None):
    """Resume through the same Agent contract without repeating admission."""
    from openprogram.runtime.conversation.chat import ChatAgent
    return ChatAgent().resume_turn(continuation, on_event=on_event,
                                   cancel_event=cancel_event,
                                   execution_context=execution_context)


_PRE_FINISH_GATE_LOCK = threading.Lock()
_PRE_FINISH_GATE_UNSUB = None


def uninstall_pre_finish_verification_gate() -> None:
    """Remove the registered pre-finish ``turn.stop`` verification gate, if active."""
    global _PRE_FINISH_GATE_UNSUB
    with _PRE_FINISH_GATE_LOCK:
        unsub, _PRE_FINISH_GATE_UNSUB = _PRE_FINISH_GATE_UNSUB, None
    if callable(unsub):
        unsub()


def install_pre_finish_verification_gate(
    *,
    bus=None,
    verifier_fn=None,
    max_repairs: int = 2,
    enabled: bool | None = None,
):
    """Idempotently install the pre-finish ``turn.stop`` verification gate when enabled or requested.

    Returns the unregister callable when installed, or ``None`` when disabled.
    """
    global _PRE_FINISH_GATE_UNSUB
    import os

    off_values = {"0", "false", "no", "off"}
    env_disabled = any(
        os.environ.get(var, "").strip().lower() in off_values
        for var in (
            "OPENPROGRAM_PRE_FINISH_VERIFY",
            "OPENPROGRAM_PRE_FINISH_GATE",
            "OPENPROGRAM_AUTO_VERIFY",
        )
    )
    is_enabled = bool(enabled) if enabled is not None else (not env_disabled)
    if not is_enabled:
        return None
    if bus is None and verifier_fn is None and max_repairs == 2:
        with _PRE_FINISH_GATE_LOCK:
            if _PRE_FINISH_GATE_UNSUB is not None:
                return _PRE_FINISH_GATE_UNSUB

    from openprogram.runtime.events import get_event_bus
    from openprogram.runtime.verification.gates import (
        default_pre_finish_verifier,
        make_pre_finish_verification_gate,
    )

    target_bus = bus or get_event_bus()
    fn = verifier_fn or default_pre_finish_verifier
    gate = make_pre_finish_verification_gate(fn, max_repairs=max_repairs)
    unsub = target_bus.subscribe_gate(
        "turn.stop",
        gate,
        name="pre_finish_verification",
        priority=50,
    )
    if bus is None and verifier_fn is None and max_repairs == 2:
        with _PRE_FINISH_GATE_LOCK:
            if _PRE_FINISH_GATE_UNSUB is not None:
                unsub()
                return _PRE_FINISH_GATE_UNSUB
            _PRE_FINISH_GATE_UNSUB = unsub
    return unsub


__all__ = [
    "_wrap_agentic_runtime_block",
    "dispatch_forced_tool_call",
    "execute_continuation",
    "execute_turn",
    "install_pre_finish_verification_gate",
    "process_agent_continuation",
    "process_user_turn",
    "trigger_compaction",
    "uninstall_pre_finish_verification_gate",
]
