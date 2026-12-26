"""Run-state probe and follow-up answers for a running function."""
from __future__ import annotations

import json

from openprogram.state.store.session.conversation_work import run_for_conversation


async def handle_get_run_state(ws, cmd: dict):
    """Report run state without changing this socket's focused session."""
    from openprogram.interfaces.server import server as _s
    session_id = cmd.get("session_id")
    # The durable run records are read under the conversation's lock: off
    # the event loop, so a held conversation delays only this answer.
    data = await run_for_conversation(session_id, run_state_data, _s, session_id)
    if isinstance(cmd.get("request_id"), str):
        data = {**data, "request_id": cmd["request_id"]}
    await ws.send_text(json.dumps({"type": "run_state", "data": data}))


def run_state_data(_s, session_id) -> dict:
    run_seq = _s._next_run_seq()
    # Before the run: a turn continued between the two is then reported
    # running, never as neither undecided nor running.
    undecided = restart_undecided_field(session_id)
    # ``run_active`` is the selected branch's turn, as it has always been;
    # ``running_branches`` lists every running turn with its branch.
    run_task = _s._run_identity(session_id) if session_id else None
    return {
        "session_id": session_id,
        "run_active": run_task is not None,
        "run_task": run_task,
        "running_branches": list(_s._running_branches(session_id)) if session_id else [],
        "run_seq": run_seq,
        **undecided,
    }


def restart_undecided_field(session_id) -> dict:
    """``restart_undecided``, only while a restart has still to decide whether
    an interrupted turn of the conversation goes on.

    No turn is reported running then, but a message would supersede the
    interrupted one, so a client keeps what it has queued. The decision is
    followed by a ``run_state`` frame without the field.
    """
    if not session_id:
        return {}
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.recovery.restart import conversation_settling, recovery_to_come

    # In the order of a restart: recovery writes what is then to be decided.
    store = default_store()
    return {"restart_undecided": True} if (
        recovery_to_come(store, session_id) or conversation_settling(store, session_id)) else {}


async def handle_get_running_sessions(ws, cmd: dict):
    """Report every conversation that has a turn running, on any branch.

    A client that connects mid-turn hears no ``running_task`` for turns
    already going, so it asks once per connection. The answer holds one
    run state per running conversation, each as ``get_run_state`` gives
    it; a conversation the client still shows as running and that is not
    listed has ended meanwhile.
    """
    import asyncio
    from openprogram.interfaces.server import server as _s
    from openprogram.interfaces.server.rbac import authorize_session_tenant
    from openprogram.state.authority import SCOPED_SPEAKER_KINDS

    scope = getattr(ws, "scope", None)
    auth = ((scope.get("state") or {}).get("authority") or {}) if isinstance(scope, dict) else {}
    scoped_actor = (
        auth.get("speaker_kind") in SCOPED_SPEAKER_KINDS
        or auth.get("authority_tier") == "paired"
    )
    session_ids = sorted(await asyncio.to_thread(_s.running_session_ids))
    states = []
    for session_id in session_ids:
        if scoped_actor:
            allowed, _ = await asyncio.to_thread(
                authorize_session_tenant, auth, session_id, "chat:read", bound_session=scope["state"].get("session_id"))
            if not allowed:
                continue
        try:
            state = await run_for_conversation(session_id, run_state_data, _s, session_id)
        except Exception:
            # A conversation whose lock is held answers at its own load.
            continue
        if state["run_active"] or state["running_branches"]:
            states.append(state)
    await ws.send_text(json.dumps({"type": "running_sessions", "data": {"sessions": states}}))


async def handle_follow_up_answer(ws, cmd: dict):
    """User answered a follow-up question from a running function."""
    import asyncio
    from openprogram.interfaces.server import server as _s
    from openprogram.interfaces.server.server_runtime.run_slots import (
        _cluster_slot_sync_enabled,
        publish_cluster_follow_up,
    )

    fq_session_id = cmd.get("session_id", "")
    answer = cmd.get("answer", "")
    with _s._follow_up_lock:
        fq = _s._follow_up_queues.get(fq_session_id)
    if fq is not None:
        fq.put(answer)
    elif fq_session_id and _cluster_slot_sync_enabled():
        await asyncio.to_thread(publish_cluster_follow_up, str(fq_session_id), {"answer": answer})
