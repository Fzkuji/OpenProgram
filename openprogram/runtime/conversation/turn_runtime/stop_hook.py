"""turn.stop gate — hook-driven continuation after a finished turn.

``process_user_turn`` calls :func:`continue_stop_hook_turns` after a normal
turn. The gate receives a ``turn.stop`` event;
a deny reason launches one more continuation turn (built like a goal
continuation: ``dataclasses.replace`` with ``source="hook_continue"`` and
``INHERIT_PARENT``), then the gate runs again on the new result. Head
movement stays with the normal TurnWriter path inside
``run_turn`` — this module never touches session heads.

Runaway protection is the ``stop_hook_active`` flag protocol (same as
Claude Code / Codex stop hooks — no numeric cap): the payload carries
``stop_hook_active=True`` on every ask after the first, so a hook knows
it already forced a continuation and is expected to allow the stop
instead of looping forever. Failed or cancelled turns return without
asking the gate, and the user's interrupt reaches every continuation.
Goal Workflow rounds do not enter this top-level gate.
"""
from __future__ import annotations

from dataclasses import replace
from typing import Any, Callable, Optional

from openprogram.runtime.agent.turns.request import INHERIT_PARENT

LAST_TEXT_MAX_CHARS = 4000


def _is_cancelled(session_id: str, cancel_event) -> bool:
    if cancel_event is not None and getattr(cancel_event, "is_set",
                                            lambda: False)():
        return True
    try:
        from openprogram.runtime.conversation.run_control import is_cancelled
        return is_cancelled(session_id)
    except Exception:
        return False


def continue_stop_hook_turns(
    req: Any,
    result: Any,
    *,
    run_turn: Callable,
    on_event: Optional[Callable] = None,
    cancel_event: Any = None,
    execution_context: dict | None = None,
    max_continuations: int | None = None,
) -> Any:
    """Ask the ``turn.stop`` gate; while denied, run one more turn via
    ``run_turn`` (the dispatcher's single-turn primitive) and ask again.
    No numeric cap — the
    ``stop_hook_active`` flag tells the hook it already forced a
    continuation. Returns the LAST turn's result."""
    from openprogram.runtime.conversation.turn_runtime import install_pre_finish_verification_gate
    from openprogram.runtime.events import get_event_bus, make_event
    from openprogram.runtime.verification.gates import get_dirty_files

    install_pre_finish_verification_gate()

    prev_req = req
    used = 0
    while True:
        if (
            getattr(result, "failed", False)
            or getattr(result, "stopped", False)
            or getattr(result, "_execution_safe_point_handoff", False)
        ):
            get_dirty_files().clear(prev_req.session_id)
            return result
        if max_continuations is not None and used >= max_continuations:
            get_dirty_files().clear(prev_req.session_id)
            return result
        if _is_cancelled(prev_req.session_id, cancel_event):
            get_dirty_files().clear(prev_req.session_id)
            return result
        outcome = get_event_bus().emit_gate(
            make_event(
                "turn.stop",
                "system",
                payload={
                    "session_id": prev_req.session_id,
                    "user_msg_id": getattr(result, "user_msg_id", None),
                    "assistant_msg_id": getattr(result, "assistant_msg_id", None),
                    "last_text": (getattr(result, "final_text", "") or "")[:LAST_TEXT_MAX_CHARS],
                    "stop_hook_active": used > 0,
                    "continuations": used,
                },
                metadata={"session": prev_req.session_id},
            ),
            timeout_s=15.0,
        )
        if outcome.allowed:
            return result

        deferred_close = getattr(result, "_deferred_turn_close", None)
        if callable(deferred_close):
            setattr(result, "_deferred_turn_close", None)
            try:
                deferred_close(continuing=True)
            except TypeError:
                deferred_close()

        reason = "; ".join(outcome.reasons) or "hook denied the stop"
        from openprogram.state.authority import runtime_authority
        from openprogram.runtime.permissions.identity import detached_from_window
        next_req = replace(
            prev_req,
            user_text=f"[hook] {reason}。继续。",
            source="hook_continue",
            user_msg_id=None,
            user_already_persisted=False,
            branch_from=INHERIT_PARENT,
            history_override=None,
            attachments=None,
            spawn_caller=None,
            detached=detached_from_window(prev_req),
            **runtime_authority(prev_req, "hook_continue"),
        )
        # Not a field, so ``replace`` leaves it out. Without it the contract the
        # turn records is invalid and no restart can continue the turn.
        revision_id = getattr(prev_req, "_execution_revision_id", None)
        if revision_id is not None:
            setattr(next_req, "_execution_revision_id", revision_id)
        turn_kwargs: dict[str, Any] = {
            "on_event": on_event,
            "cancel_event": cancel_event,
        }
        if execution_context is not None:
            hook = execution_context.get("safe_point_hook")
            if hook is not None:
                if callable(getattr(hook, "reset_turn", None)):
                    hook.reset_turn()
                if hasattr(hook, "request"):
                    hook.request = next_req
            turn_kwargs["execution_context"] = execution_context
        result = run_turn(next_req, **turn_kwargs)
        used += 1
        prev_req = next_req
