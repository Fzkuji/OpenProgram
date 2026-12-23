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
    from openprogram.interfaces.server.server_runtime.run_slots import (
        _cluster_slot_sync_enabled,
        get_remote_run_slot,
        list_cluster_run_slots,
    )

    run_seq = _s._next_run_seq()
    # Before the run: a turn continued between the two is then reported
    # running, never as neither undecided nor running.
    undecided = restart_undecided_field(session_id)
    # ``run_active`` is the selected branch's turn, as it has always been;
    # ``running_branches`` lists every running turn with its branch.
    run_active = bool(session_id and _s._is_selected_run_active(session_id))
    run_task = _s._run_identity(session_id) if run_active else None
    running_branches = list(_s._running_branches(session_id)) if session_id else []
    if session_id and _cluster_slot_sync_enabled():
        if not run_active:
            remote = get_remote_run_slot(session_id, "")
            if remote is not None:
                run_active = True
                run_task = {
                    "msg_id": remote.get("msg_id"),
                    "execution_id": remote.get("execution_id"),
                    "op_kind": remote.get("op_kind") or "reply",
                    "worker_id": remote.get("worker_id"),
                }
        known_branches = {str(b.get("branch_id") or "") for b in running_branches if isinstance(b, dict)}
        for rec in list_cluster_run_slots(include_local=False):
            if rec.get("session_id") != session_id:
                continue
            bid = rec.get("branch_id")
            if isinstance(bid, str) and bid and bid not in known_branches:
                known_branches.add(bid)
                running_branches.append({
                    "branch_id": bid,
                    "msg_id": rec.get("msg_id"),
                    "execution_id": rec.get("execution_id"),
                    "op_kind": rec.get("op_kind") or "reply",
                    "worker_id": rec.get("worker_id"),
                })
    return {
        "session_id": session_id,
        "run_active": run_active,
        "run_task": run_task,
        "running_branches": running_branches,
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
    from openprogram.runtime.execution.recovery.restart import conversation_settling

    return {"restart_undecided": True} if conversation_settling(default_store(), session_id) else {}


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
    session_ids = await asyncio.to_thread(running_session_ids, _s)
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


def running_session_ids(_s) -> list[str]:
    """Conversations with a held run slot or an unfinished foreground turn."""
    from openprogram.interfaces.server.server_runtime.run_slots import (
        _cluster_slot_sync_enabled,
        list_cluster_run_slots,
    )
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.projections.foreground import foreground_task_snapshot

    with _s._running_tasks_lock:
        found = set(_s._running_tasks) | {key[0] for key in _s._branch_running_tasks}
    if _cluster_slot_sync_enabled():
        for rec in list_cluster_run_slots(include_local=False):
            rsid = rec.get("session_id")
            if isinstance(rsid, str) and rsid:
                found.add(rsid)
    try:
        store = default_store()
        for execution in store.list_nonterminal():
            if (execution.session_id not in found and not execution.parent_execution_id
                    and foreground_task_snapshot(store, execution) is not None):
                found.add(execution.session_id)
    except Exception:
        import logging
        logging.getLogger(__name__).debug("running executions not listed", exc_info=True)
    return sorted(found)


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
