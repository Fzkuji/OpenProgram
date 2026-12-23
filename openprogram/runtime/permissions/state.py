"""Versioned owner session permission state and atomic updates.

SessionStore is the settings authority; canonical execution waits remain the
only approval authority. Admission identity and runtime contracts are immutable.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Iterator

from openprogram.runtime.permissions.modes import VALID_PERMISSION, normalize_permission, resolve_mode


class PermissionUpdateError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


#: What was read inside ``one_reading``: each session's settings, and what ``read_once`` made. None outside of it.
_rows: ContextVar[dict[Any, Any] | None] = ContextVar("openprogram_permission_rows", default=None)


@contextmanager
def one_reading() -> Iterator[None]:
    """Inside, a session's settings are read once, so its mode and its rules are of one moment.

    Only around code that decides at once: a change made meanwhile counts
    from the next reading, so nothing in the block may wait or keep it. A
    reading inside another one is part of it.
    """
    if _rows.get() is not None:
        yield
        return
    token = _rows.set({})
    try:
        yield
    finally:
        _rows.reset(token)


def read_once(key: Any, make: Callable[[], Any]) -> Any:
    """``make()``, or inside ``one_reading`` what it gave for this ``key`` before."""
    rows = _rows.get()
    if rows is None:
        return make()
    if key not in rows:
        rows[key] = make()
    return rows[key]


def session_row(session_id: str) -> dict[str, Any]:
    """The session's settings as they are now, empty for no session."""
    rows = _rows.get()
    if rows is not None and session_id in rows:
        return rows[session_id]
    from openprogram.runtime.context.session_database import default_db
    row = default_db().get_session(session_id) or {}
    if rows is not None:
        rows[session_id] = row
    return row


def permission_state(session_id: str, *, db=None, branch_id: str | None = None) -> dict[str, Any]:
    row = session_row(session_id) if db is None else (db.get_session(session_id) or {})
    if branch_id:
        from openprogram.state.store.session.branch_config import config_for_branch
        row = config_for_branch(row, branch_id)
    return permission_state_from_row(session_id, row)


def permission_state_from_row(session_id: str, row: dict[str, Any]) -> dict[str, Any]:
    """Resolve permissions from one captured settings row."""
    state = (row.get("extra_meta") or {}).get("permission_state") or row.get("permission_state")
    if state is not None:
        if not isinstance(state, dict) or state.get("mode") not in VALID_PERMISSION or type(state.get("version")) is not int:
            raise PermissionUpdateError("invalid_permission_state")
        return dict(state)
    from openprogram.runtime.permissions.session_facts import facts
    own = normalize_permission(row.get("permission_mode"))
    return {"mode": own or resolve_mode(None, facts().project_defaults(session_id).get("permission_mode")),
            "version": 0}


_BRANCH_UNSET = object()


def update_permission(session_id: str, mode: str, expected_version: int, actor: dict, *, db=None,
                      expected_branch_id=_BRANCH_UNSET, branch_id: str | None = None) -> dict:
    """Set one branch's permission mode: ``branch_id`` names it, whatever is
    selected; omitted is the selected branch (guarded by ``expected_branch_id``)."""
    from openprogram.state.authority import normalize_authority
    authority = normalize_authority(actor)
    if not authority or authority["authority_tier"] != "owner" or authority["interaction"] != "interactive":
        raise PermissionUpdateError("permission_owner_required")
    if not isinstance(mode, str) or mode not in VALID_PERMISSION or type(expected_version) is not int or expected_version < 0:
        raise PermissionUpdateError("invalid_permission_update")
    if db is None:
        from openprogram.runtime.context.session_database import default_db
        db = default_db()
    if db.get_session(session_id) is None:
        raise PermissionUpdateError("session_not_found")

    # A conversation with no stored state is in its inherited mode.
    from openprogram.state.store.session.branch_config import BranchConfigConflict
    branch_args = {"branch_id": branch_id} if branch_id else {}
    try:
        inherited = permission_state(session_id, db=db, **branch_args)["mode"] if mode == "plan" else None
    except BranchConfigConflict as exc:
        raise PermissionUpdateError("branch_config_conflict") from exc

    def update(current):
        if current.get("principal_id", authority["principal_id"]) != authority["principal_id"]:
            raise PermissionUpdateError("permission_owner_mismatch")
        if current.get("version", 0) != expected_version:
            raise PermissionUpdateError("permission_version_conflict")
        updated = {"mode": mode, "version": expected_version + 1, "principal_id": authority["principal_id"]}
        if mode == "plan":
            # exit_plan_mode returns to this.
            was = current.get("mode", inherited)
            before = current.get("before_plan") if was == "plan" else was
            if before in VALID_PERMISSION:
                updated["before_plan"] = before
        return updated

    guard = {} if expected_branch_id is _BRANCH_UNSET else {"expected_branch_id": expected_branch_id}
    try:
        result = db.update_session_dict(session_id, "permission_state", update, **guard, **branch_args)
    except BranchConfigConflict as exc:
        raise PermissionUpdateError("branch_config_conflict") from exc
    if result is None:
        raise PermissionUpdateError("permission_update_failed")
    return result


def leave_plan(session_id: str, actor: dict, *, branch_id: str | None = None) -> str | None:
    """Put a branch's mode back to what it was before Plan, once its plan is approved.

    ``branch_id`` is the branch the turn runs on, which need not be the
    selected one. The mode now set, or ``None`` where the branch is not in Plan.
    """
    from openprogram.runtime.events import emit_ws_frame
    from openprogram.runtime.permissions.modes import global_default_permission

    state = permission_state(session_id, branch_id=branch_id)
    if state["mode"] != "plan":
        return None
    updated = update_permission(session_id, state.get("before_plan") or global_default_permission(), state["version"],
                                actor, branch_id=branch_id)
    # Every open window that shows the branch follows, as when the owner picks a mode.
    active = session_row(session_id).get("active_branch_id")
    emit_ws_frame({"type": "permission_changed", "data": {
        "session_id": session_id, "action": "set_permission", "mode": updated["mode"],
        "version": updated["version"], "branch_id": branch_id or active, "active_branch_id": active}})
    return str(updated["mode"])
