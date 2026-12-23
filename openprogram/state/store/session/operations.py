"""Durable records of a conversation's foreground operations.

Each branch of a conversation has at most one foreground operation at a
time (a reply, /compact, a retry or edit, a rewind, a branch operation or a
function run). The live slot is kept in memory by the process that runs it;
this module keeps the part another process, or the next start, must see:

* which operations were running, so a restart marks them cancelled rather
  than leaving them to look alive (an operation is never resumed);
* whether a conversation-wide operation (a rewind that changes files on
  disk) holds the conversation's working files. While it does, a new
  execution of that conversation (a scheduled run, a queued Job, a turn
  admitted by another process) waits for it to end before it is admitted.

They are in the space ``op`` of the conversation's record, under ``run:<id>``.
An operation of a process that ended meanwhile was cancelled with it: that is
asked when the operations are read, and nothing has to be written at a start.
A conversation without a record has no operation another process could meet.
"""
from __future__ import annotations

import time
from typing import Any

#: What a foreground operation is. ``reply`` is a chat turn.
OPERATION_KINDS = ("reply", "compact", "retry", "edit", "rewind", "branch", "function")

#: Kinds that write a reply row of their own.
REPLY_KINDS = frozenset({"reply", "retry", "edit", "function"})

RUNNING = "run:"


def _store():
    from .session_store import default_store
    return default_store()


def _runs(op: dict[str, Any]) -> bool:
    """Whether the process that began an operation still runs. Its number alone does not say so: another one gets it later."""
    from openprogram.state.store.catalog.catalog import is_process, this_process

    process = op.get("process") or ""
    return process == this_process() or (process.partition(" ")[0].isdigit() and is_process(process))


def record_operation(session_id: str, op: dict[str, Any]) -> None:
    """Record a running operation. A finished one of the same branch is
    dropped, so the record holds what runs now and the last interrupted one."""
    from openprogram.state.store.catalog.catalog import this_process

    def change(w: Any, held: dict[str, dict[str, Any]]) -> None:
        for id, other in held.items():
            if other.get("branch_id") == op.get("branch_id") and not _runs(other):
                w.put("op", f"{RUNNING}{id}", None)
        w.operation(f"{RUNNING}{op['op_id']}", str(op.get("kind")), state="running", branch_id=op.get("branch_id"),
                    scope=op.get("scope") or "branch", process=this_process(), started_at=op.get("started_at") or time.time())
    _store().change_operations(session_id, change)


def finish_operation(session_id: str, op_id: str) -> None:
    """The operation ended (finished, failed or stopped): forget it."""
    store = _store()
    if op_id in store.held_operations(session_id):
        store.change_operations(session_id, lambda w, held: w.put("op", f"{RUNNING}{op_id}", None))


def running_operations(session_id: str) -> list[dict[str, Any]]:
    """The recorded operations of a conversation still running in a live process."""
    return [{**op, "status": "running"} for op in _store().held_operations(session_id).values() if _runs(op)]


def interrupted_operations(session_id: str) -> list[dict[str, Any]]:
    """Operations whose process ended: each counts as cancelled, and is never resumed."""
    return [{**op, "status": "cancelled", "reason_code": "restart"}
            for op in _store().held_operations(session_id).values() if not _runs(op)]


def workspace_hold(session_id: str) -> dict[str, Any] | None:
    """The conversation-wide operation holding the conversation's files, if any."""
    return next((op for op in running_operations(session_id)
                 if op.get("scope") == "conversation"), None)


def wait_for_workspace(session_id: str, *, timeout: float = 30.0) -> bool:
    """Wait until no conversation-wide operation holds the files. False on timeout."""
    deadline = time.monotonic() + timeout
    while workspace_hold(session_id) is not None:
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
    return True


def branch_operation_held(session_id: str, branch_id: str | None, *, selected: str | None = None) -> dict[str, Any] | None:
    """A running operation that holds ``branch_id`` in any live process:
    one recorded on that branch, one recorded on the selected branch when
    ``branch_id`` is it (``selected``), or one that holds the whole
    conversation (a rewind that changes files). ``None`` when the branch is
    free. A process that admits a turn outside the server (a scheduled
    run) reads this, the same record the server's slots write, so a
    ``/compact`` and a scheduled run never both run on one branch."""
    for op in running_operations(session_id):
        recorded = op.get("branch_id")
        if (op.get("scope") == "conversation"
                or (branch_id is not None and (recorded == branch_id
                                               or (recorded is None and branch_id == selected)))):
            return op
    return None
