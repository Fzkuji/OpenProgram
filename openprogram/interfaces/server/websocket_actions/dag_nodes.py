"""DAG node deletion WS actions — delete selected nodes, undo a delete.

Wire format::

    in:  {"action": "delete_nodes", "session_id": "...", "node_ids": [...], "idempotency_key"?: "..."}
    out: {"type": "nodes_deleted",
          "data": {"session_id", "ok", "op_id", "deleted", "copies", "error"}}

``copies`` are the other conversations that still hold one of the messages, as
``{"session_id", "title"}``: each fork has its own, and the owner decides there.
The same ``idempotency_key`` again deletes nothing more and gets the first answer.

    in:  {"action": "restore_deleted_nodes", "session_id": "...", "op_id": "..."}
    out: {"type": "nodes_restored",
          "data": {"session_id", "ok", "op_id", "error"}}

The store does the splice and keeps what undoes it for a day
(``session_store/node_deletion.py``); this layer only refuses while a
turn runs. The transcript publisher tells
every open view its window went stale, so transcript and graph both redraw.
"""
from __future__ import annotations

import json
import uuid

from openprogram.host._platform.language import said
from openprogram.interfaces.server.websocket_actions.replies import request_reference
from openprogram.state.store.session.conversation_work import run_for_conversation


def _apply(session_id: str, op) -> dict:
    """Run ``op`` and name the other conversations that hold a copy."""
    from openprogram.runtime.context.session_database import default_db

    db = default_db()
    journal = op(session_id)
    copies = [{"session_id": other, "title": (db.get_session_meta(other) or {}).get("title") or ""}
              for other in journal.get("copies") or ()]
    return {**journal, "copies": [copy for copy in copies if db.is_created(copy["session_id"])]}


async def _run(ws, cmd: dict, reply_type: str, op, node_ids=None) -> None:
    """Run a node operation. ``node_ids`` names the nodes it removes: only
    the branches whose line holds one of them have to be free (each held
    for the operation), so a turn on any other branch keeps running.
    Without ids (a restore) every branch has to be free."""
    from openprogram.interfaces.server import server as _s
    from openprogram.state.store.session.session_store.node_deletion import NodeDeletionError

    session_id = cmd.get("session_id")
    data = {"session_id": session_id, "ok": False, "error": None}
    held: list = []
    refusal = None
    # Every step below takes the conversation's lock: each runs in the
    # conversation's lane, off the event loop.
    if session_id and node_ids is not None:
        touched = await run_for_conversation(session_id, _s.branches_through, session_id, node_ids)
        refusal, held = await run_for_conversation(
            session_id, _s.reserve_branches_operation, session_id, touched, "branch",
            f"delete-{uuid.uuid4().hex}")
    if not session_id:
        data["error"] = "session_id required"
    elif refusal is not None:
        # The turn on that branch may be writing under the nodes we'd remove.
        data.update(error=said(refusal["error"]), code=refusal.get("code"),
                    blocking=refusal.get("blocking"))
    elif node_ids is None and await run_for_conversation(session_id, _s._is_run_active, session_id):
        data["error"] = said(_s.RUN_ACTIVE_ERROR)
    else:
        try:
            journal = await run_for_conversation(session_id, _apply, session_id, op)
            data.update(ok=True, op_id=journal.get("op_id"),
                        deleted=len(journal.get("deleted") or []), copies=journal["copies"])
        except NodeDeletionError as e:
            data["error"] = said(e)
        except Exception as e:  # noqa: BLE001
            data["error"] = f"{type(e).__name__}: {e}"
    if held:
        await run_for_conversation(session_id, _s.release_branches_operation, held)
    await ws.send_text(json.dumps({"type": reply_type, "data": data}, default=str))


async def handle_delete_nodes(ws, cmd: dict) -> None:
    from openprogram.runtime.context.session_database import default_db

    ids = [str(x) for x in (cmd.get("node_ids") or []) if x]
    key = str(cmd.get("idempotency_key") or "") or None
    await _run(ws, cmd, "nodes_deleted",
               lambda sid: default_db().delete_nodes(sid, ids, idempotency_key=key), node_ids=ids)


async def handle_restore_deleted_nodes(ws, cmd: dict) -> None:
    from openprogram.runtime.context.session_database import default_db

    op_id = str(cmd.get("op_id") or "")
    await _run(ws, cmd, "nodes_restored",
               lambda sid: default_db().restore_deleted_nodes(sid, op_id))


async def handle_get_run_dag(ws, cmd: dict) -> None:
    """Read-only projection of a session or single program run DAG with node I/O."""
    from openprogram.runtime.execution.projections.dag import build_run_dag_payload

    session_id = str(cmd.get("session_id") or "").strip()
    root_node_id = str(cmd.get("root_node_id") or "").strip() or None
    head_id = str(cmd.get("head_id") or "").strip() or None
    ref = request_reference(cmd, "get_run_dag")
    if not session_id:
        data = {
            "ok": False,
            "session_id": "",
            "root_node_id": root_node_id,
            "mode": "run" if root_node_id else "session",
            "tree": None,
            "graph": [],
            "runs": [],
            "summary": {"total": 0, "running": 0, "completed": 0, "error": 0, "interrupted": 0, "paused": 0, "duration_ms": 0},
            "truncated": False,
            "error": "session_id required",
            **ref,
        }
    else:
        payload = await run_for_conversation(
            session_id,
            build_run_dag_payload,
            session_id,
            root_node_id,
            head_id=head_id,
        )
        data = {**payload, **ref}
    await ws.send_text(json.dumps({"type": "run_dag", "data": data}, default=str))


ACTIONS = {
    "delete_nodes": handle_delete_nodes,
    "get_run_dag": handle_get_run_dag,
    "restore_deleted_nodes": handle_restore_deleted_nodes,
}
