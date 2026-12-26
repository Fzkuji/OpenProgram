"""Start an owner chat turn in a conversation without a client sending it.

Reminders that wake the agent and messages handed over from another
conversation need a turn the owner sees in the conversation, under that conversation's own permission settings, as if the
owner had typed ``text``. The turn runs on a daemon thread; ``on_done``
receives its result (``None`` when it never ran).
"""
from __future__ import annotations

import uuid
from typing import Any, Callable

# A wake waits this long for a running turn in its conversation.
WAKE_WAIT_S = 600.0


def start_owner_turn_when_free(session_id: str, agent_id: str, text: str, *,
                               wait_s: float = WAKE_WAIT_S,
                               give_up_when: Callable[[], bool] | None = None,
                               **options: Any) -> str | None:
    """:func:`start_owner_turn`, waiting for the turn that has the branch.

    Blocks the calling thread; returns the execution id, or ``None`` when the
    branch or the conversation's lock was not had within ``wait_s``, or as
    soon as ``give_up_when`` says so, before anything is admitted.
    """
    from openprogram.runtime.execution.branch_holder import BranchTaken
    from openprogram.state.store.session.files.session_lock import SessionLockTimeout

    try:
        return start_owner_turn(session_id, agent_id, text, wait_s=wait_s, give_up_when=give_up_when, **options)
    except (BranchTaken, SessionLockTimeout):
        return None


def start_owner_turn(
    session_id: str, agent_id: str, text: str, *,
    tools: list[str] | None = None,
    name: str = "owner-turn",
    on_done: Callable[[Any], None] | None = None,
    msg_id: str | None = None,
    quiet_finish: bool = False,
    automation: str | None = None,
    source: str = "web",
    authority: dict[str, Any] | None = None,
    unattended: bool = False,
    on_event: Callable[[dict], None] | None = None,
    attachments: list[dict[str, Any]] | None = None,
    notify_on_pause: bool = False,
    guide_note: str | None = None,
    application_note: str | None = None,
    wait_s: float = 0.0,
    give_up_when: Callable[[], bool] | None = None,
    **fields: Any,
) -> str:
    """Admit the turn now and run it in the background; return its execution id.

    ``msg_id`` names the turn's user message, so a caller can recognise the
    turn from inside it (``TurnRequest.user_msg_id``); a new id by default.

    ``quiet_finish``: the turn's end does not mark the conversation unread
    (``TurnRequest.quiet_finish``); a failure still does. ``automation`` says
    why a turn nobody typed started (``TurnRequest.automation``).

    ``source`` names the surface the text came from, ``authority`` the
    authority it is admitted under (the local owner's by default) and
    ``unattended`` adds the run note for a turn no one watches
    (``turn_input.build_turn_request``). ``on_event`` receives every frame
    the turn sends, after the frame has gone to the App. ``guide_note`` is
    the tool guide the asked call requires (``TurnRequest.guide_note``),
    ``application_note`` what the agent is told beside the text and the chat
    does not show as part of it. Any other name is a field of the
    ``TurnRequest`` for this one turn (``model_override``,
    ``permission_mode``, ...) in place of what the conversation says.

    The turn takes the selected branch like a typed message does and has it
    until it ends, waiting up to ``wait_s`` for who has it
    (``branch_holder.take``). Raises ``BranchTaken`` when the branch, and
    ``SessionLockTimeout`` when the conversation's lock could not be had;
    nothing is admitted then.
    """
    import contextvars

    from openprogram.models.usage.context import apply_snapshot, snapshot
    from openprogram.runtime.permissions.authority import local_owner_authority
    from openprogram.runtime.conversation.production_driver import CanonicalAgentAdapter
    from openprogram.runtime.conversation.turn_admission.start_turn import start_turn
    from openprogram.runtime.conversation.turn_admission.turn_input import build_turn_request
    from openprogram.runtime.conversation.turn_endings import has_ended
    from openprogram.runtime.events import emit_ws_frame
    from openprogram.runtime.execution.branch_holder import take
    msg_id = msg_id or uuid.uuid4().hex
    claim = take(session_id, owner=msg_id, wait=wait_s, give_up=give_up_when)
    try:
        authority = dict(authority) if authority is not None else local_owner_authority()
        request = build_turn_request(
            session_id, text, agent_id=agent_id, source=source, msg_id=msg_id,
            authority=authority, unattended=unattended,
            run_config=("thinking_effort", "additional_working_dirs"),
            tools_override=tools, quiet_finish=quiet_finish, automation=automation,
            attachments=attachments, guide_note=guide_note, application_note=application_note,
            **fields,
        )

        def sink(frame: dict) -> None:
            emit_ws_frame(frame)
            if on_event is not None:
                on_event(frame)

        adapter = CanonicalAgentAdapter(event_sink=sink)
        admission = adapter.admit(request, trusted_actor=authority, user_message_id=msg_id,
                                  assistant_message_id=f"{msg_id}_reply",
                                  config_snapshot_ref=f"session:{session_id}")
    except BaseException:
        claim.release()
        raise

    def ended(activated: Any) -> None:
        # ``None``: a stop reached the turn before it ran; no result.
        result = activated[1] if activated is not None else None
        execution = None
        store = getattr(adapter, "store", None)
        if store is not None:
            try:
                execution = store.get_execution(admission.execution_id)
            except Exception:
                execution = None
        if notify_on_pause or has_ended(result, execution):
            on_done(result)

    # The turn is accounted to what asked for it, and inherits nothing else.
    context = contextvars.Context()
    context.run(apply_snapshot, snapshot())
    start_turn(adapter, admission, claim, name=name, on_done=ended if on_done is not None else None, context=context)
    return admission.execution_id


__all__ = ["WAKE_WAIT_S", "start_owner_turn", "start_owner_turn_when_free"]
