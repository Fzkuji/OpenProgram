"""Safe single-turn Undo/Revert and Redo/Reapply, of all its files or of one."""
from __future__ import annotations

import time
import uuid
from pathlib import PurePath
from typing import Any


def _result_base(session_id: str, assistant_msg_id: str) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "assistant_msg_id": assistant_msg_id,
        "restored_paths": [],
        "metadata_stamped": False,
    }


def _named(paths: set[str], name: str) -> str | None:
    """The one of a turn's files that ``name`` means: its path, or its path from the folder the turn worked in.

    ``README.md`` ends ``docs/README.md`` as well: the file in the folder itself has the shorter path.
    """
    if name in paths:
        return name
    wanted = PurePath(name).parts
    found = sorted((len(PurePath(path).parts), path) for path in paths
                   if wanted and PurePath(path).parts[-len(wanted):] == wanted)
    return found[0][1] if found and (len(found) == 1 or found[0][0] < found[1][0]) else None


def _undone_together(rows: list[dict], path: str) -> set[str] | None:
    """The file and, when the turn moved it there, the one it was; None when the turn made it and removed
    files, and it is not known whether one of those is this one: undoing it alone could lose the content."""
    from openprogram.state.store.snapshot.checkpoint.store import names_before

    rows = sorted((row for row in rows if row.get("path") and row.get("recoverability") != "observed"),
                  key=lambda row: row.get("mutation_sequence") or 0)
    before: dict[str, bool] = {}
    after: dict[str, bool] = {}
    for row in rows:
        before.setdefault(row["path"], str((row.get("before") or {}).get("kind")).endswith("absent"))
        after[row["path"]] = str((row.get("after") or {}).get("kind")).endswith("absent")
    removed = {each for each in after if after[each] and not before[each]}
    if not before.get(path) or not removed:
        return {path}
    moved = names_before(rows)(path) & removed
    return {path, *moved} if moved else None


def _marked_files(summary: Any, reverted: bool, paths: set[str] | None) -> dict[str, Any] | None:
    """The reply's list of files with the mark of those undone by themselves, or without any mark."""
    if not isinstance(summary, dict) or not isinstance(summary.get("files"), list):
        return None
    files = [{**{key: value for key, value in row.items() if key != "reverted" or (paths and row.get("path") not in paths)},
              **({"reverted": True} if paths and reverted and row.get("path") in paths else {})}
             for row in summary["files"]]
    return None if files == summary["files"] else {**summary, "files": files}


def _persist_status(store, session_id: str, assistant_msg_id: str, *, reverted: bool, result: dict,
                    paths: set[str] | None = None) -> bool:
    """Put the outcome on the reply, beside what others wrote on it while the files were restored."""
    stamp = {
        "reverted": reverted,
        "reverted_at": time.time() if reverted else None,
        "reapplied_at": None if reverted else time.time(),
        "reverted_paths": list(result.get("restored_paths") or []),
        "history_transaction_id": result.get("transaction_id"),
    } if paths is None else {}

    def change(node) -> dict[str, Any] | None:
        files = _marked_files((node.metadata or {}).get("turn_files"), reverted, paths)
        changed = {**stamp, **({"turn_files": files} if files else {})}
        return {"metadata": changed} if changed else None
    try:
        return store.merge_node(session_id, assistant_msg_id, change)
    except Exception:
        return False


def _apply(
    session_id: str,
    assistant_msg_id: str,
    direction: str,
    idempotency_key: str | None,
    path: str | None = None,
) -> dict[str, Any]:
    base = _result_base(session_id or "", assistant_msg_id or "")
    if not session_id or not assistant_msg_id:
        return {**base, "status": "error", "error": (
            "session_id and assistant_msg_id are required"
        )}
    try:
        from openprogram.state.store.session.session_store import default_store
        from openprogram.state.store.snapshot.checkpoint import CheckpointStore
    except Exception as exc:
        return {**base, "status": "error", "error": (
            f"import failed: {type(exc).__name__}: {exc}"
        )}

    store = default_store()
    if store.get_session(session_id) is None:
        return {**base, "status": "error", "error": f"unknown session {session_id!r}"}
    if store.get_node(session_id, assistant_msg_id) is None:
        return {**base, "status": "error", "error": (
            f"unknown assistant turn {assistant_msg_id!r}"
        )}
    journal = CheckpointStore(store._session_dir(session_id))
    owned_turn_ids: list[str] = []
    ownership = {"status": "ready", "blockers": [], "linked": []}
    from openprogram.runtime.conversation.rewinds.history_ownership import (
        owned_change_set_closure,
        unattributed_records,
    )

    ownership = owned_change_set_closure(session_id, [assistant_msg_id])
    if ownership["status"] != "ready":
        return {
            **base,
            "status": "blocked",
            "error": "owned_actor_running",
            "blockers": ownership["blockers"],
            "linked_impacts": ownership["linked"],
        }
    owned_turn_ids = ownership["owned_turn_ids"]
    journal.unattributed = unattributed_records(
        store._open(session_id)[1], journal, owned_turn_ids + [assistant_msg_id],
    )
    paths: set[str] | None = None
    if path is not None:
        rows = [row for turn_id in owned_turn_ids + [assistant_msg_id] for row in journal.list_mutations(turn_id)]
        named = _named({row["path"] for row in rows if row.get("path")}, path)
        if named is None:
            return {**base, "status": "error", "error": f"file not recorded in this turn: {path}"}
        paths = _undone_together(rows, named)
        if paths is None:
            return {**base, "status": "unavailable", "unavailable": [named], "error": "made_beside_removed_files"}
    # One critical section from the plan to the outcome: a second request
    # with the same key waits for the first and then gets its result,
    # instead of planning against the files the first one restored. The
    # recovery scope keeps the opens inside from taking back this very
    # operation: they would wait for the lock of the workspace it holds.
    with store._conversation_write_lock(session_id), store._rewind_recovery_scope(session_id):
        if owned_turn_ids or paths is not None:
            result = _apply_owned_closure(
                store, journal, session_id, assistant_msg_id, direction,
                idempotency_key, owned_turn_ids, paths,
            )
        else:
            result = journal.apply_history_operation(
                assistant_msg_id,
                direction,
                idempotency_key=idempotency_key,
            )
    result["owned_turn_ids"] = owned_turn_ids
    result["linked_impacts"] = ownership["linked"]
    payload = {**base, **result}
    if result.get("status") != "committed":
        return payload
    if not result.get("replayed"):
        from .rewind_marks import forget_read_baselines, sync_restored_workspace_files

        forget_read_baselines(session_id)
        sync_restored_workspace_files(result.get("restored_paths") or ())
    # Files left as they are, which the user is told about.
    payload["observed"] = sorted({
        row["path"] for turn_id in owned_turn_ids + [assistant_msg_id]
        for row in journal.list_mutations(turn_id)
        if row.get("recoverability") == "observed" and (paths is None or row["path"] in paths)
    })
    payload["metadata_stamped"] = _persist_status(
        store, session_id, assistant_msg_id, reverted=direction == "revert", result=result, paths=paths,
    )
    return payload


def _apply_owned_closure(
    store, journal, session_id, assistant_msg_id, direction, idempotency_key, owned_turn_ids, paths=None,
) -> dict[str, Any]:
    """Plan and apply a turn's file closure, or the files ``paths`` of it; the caller holds the write lock."""
    key = journal.turn_operation(assistant_msg_id, direction, idempotency_key or (
        assistant_msg_id if paths is None else uuid.uuid4().hex))
    target_msg_id = f"{direction}:{assistant_msg_id}" + ("" if paths is None else ":" + ":".join(sorted(paths)))
    turn_ids = owned_turn_ids + [assistant_msg_id]
    head_id = (store.get_session(session_id) or {}).get("head_id")
    existing = journal.operations.read(key)
    if existing is None:
        plan = journal.plan_rewind_operation(turn_ids, direction=direction, only=paths)
        if plan.get("status") != "ready":
            return {
                **plan,
                "transaction_id": None,
                "restored_paths": [],
                "new_head_id": None,
                "head_changed": False,
            }
        actions = plan["actions"]
    else:
        # The first result is the answer.
        actions = []

    def commit(end) -> bool:
        with store._opened_for_write(session_id) as pair:
            if pair is None or (store.get_session(session_id) or {}).get("head_id") != head_id:
                return False
            end()
        return True

    result = journal.apply_rewind_operation(
        turn_ids,
        expected_head_id=head_id,
        target_head_id=head_id,
        get_head=lambda: (
            (store.get_session(session_id) or {}).get("head_id")
        ),
        commit=commit,
        idempotency_key=key,
        target_msg_id=target_msg_id,
        custom_actions=actions,
    )
    result["head_changed"] = False
    result["new_head_id"] = None
    return result


def revert_turn(
    session_id: str,
    assistant_msg_id: str,
    *,
    idempotency_key: str | None = None,
    path: str | None = None,
) -> dict[str, Any]:
    """Undo what the turn did to its files, or to the one named ``path``."""
    return _apply(session_id, assistant_msg_id, "revert", idempotency_key, path)


def reapply_turn(
    session_id: str,
    assistant_msg_id: str,
    *,
    idempotency_key: str | None = None,
    path: str | None = None,
) -> dict[str, Any]:
    return _apply(session_id, assistant_msg_id, "reapply", idempotency_key, path)
