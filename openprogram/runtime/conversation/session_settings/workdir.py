"""Default chat-runtime workdir resolution.

Single seam between the session store (which owns ``workdir/`` inside
each session's directory) and the runtime (which forwards a working
directory to subprocess-spawning providers via ``--cd`` and similar).

Why a tiny helper and not inline in the turn runtime
(``turn_runtime.process_user_turn``): keeps the
fallback chain in one place when the override sites multiply (right
now /api/run sets its own work_dir; future sub-agent dispatch will
want to point a fresh runtime at a sub-agent's worktree).
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional


def session_workdir_for(session_id: str) -> Optional[Path]:
    """Resolve the session's ``workdir/`` directory; ``None`` when the
    session has no directory yet (first-turn race) or the store is
    misconfigured. Callers should treat ``None`` as "leave runtime cwd
    untouched"."""
    if not session_id:
        return None
    try:
        from openprogram.runtime.context.session_database import default_db
        store = default_db()
    except Exception:
        return None
    try:
        return store.session_workdir(session_id)
    except Exception:
        return None


def _local_project_dir_ready(project) -> bool:
    if project is None or not getattr(project, "path", None) or not _folder_is_here(project):
        return False
    if not getattr(project, "is_default", False):
        from openprogram.state.store.project.location import bound_execution_state
        if bound_execution_state(project) is not None:
            return False
    return Path(project.path).expanduser().is_dir()


def project_workdir_for(session_id: str) -> Optional[Path]:
    """The session's main working directory, or ``None``.

    The main directory is the bound project's path; an unbound session
    uses the default project (whose path is the user's home, and what
    the composer chip shows for ad-hoc chats). Returning ``None`` and
    letting the caller fall back to ``os.getcwd()`` would leak the
    SERVER's launch directory into the chat, so the resolution is
    explicit at every step.

    A bound project whose directory is gone resolves to ``None``: the
    turn falls back to the session's own ``workdir/`` (see
    ``apply_default_workdir``) and never silently borrows the default
    project's home directory in its place. ``project_path_missing``
    tells the two apart so the UI can show the repair affordance.

    Resolved fresh on every call (no caching) so a project relocation
    takes effect from the next turn on.

    A project whose folder is on another machine has no folder here:
    :func:`remote_project_folder` names it on that machine."""
    proj = _main_project(session_id)
    if not _local_project_dir_ready(proj):
        return None
    return Path(proj.path).expanduser()


def remote_project_folder(session_id: str) -> Optional[str]:
    """The session's project folder on the machine that keeps it, or ``None``
    when the folder is on this computer's disk. The path is the machine's
    own: it is never looked at here."""
    proj = _main_project(session_id)
    if proj is None or not proj.path or _folder_is_here(proj):
        return None
    return proj.path


def _folder_is_here(project) -> bool:
    from openprogram.state.store.project.project_store import folder_is_here
    return folder_is_here(project)


def _lookup_main_project(session_id: str):
    """The session's main project record (bound, else the default), propagating store errors."""
    if not session_id:
        return None
    from openprogram.state.store.project import project_store as _projects
    return (_projects.project_for_session(session_id)
            or _projects.get_default_project())


def _main_project(session_id: str):
    """The session's main project record (bound, else the default)."""
    if not session_id:
        return None
    try:
        return _lookup_main_project(session_id)
    except Exception:
        return None


_DEFAULT_MAIN_PROJECT = _main_project


def project_path_missing(session_id: str) -> Optional[str]:
    """The main project's path when that directory does not exist, else
    ``None``. The single source of truth for the "project directory is
    missing" warning state shipped to the UI."""
    proj = _main_project(session_id)
    if proj is None or not proj.path or not _folder_is_here(proj):
        return None
    p = Path(proj.path).expanduser()
    return None if p.is_dir() else proj.path


def runtime_location_for(
    session_id: str, *, use_context: bool = True, branch_id: Optional[str] = None,
) -> dict[str, object]:
    """Resolve the exact project/worktree binding used by one turn.

    This is metadata for the continuation contract, not a fallback policy.
    The returned paths remain byte-for-byte strings so a changed project or
    worktree cannot be accepted under the same name.
    """
    from openprogram.state.paths import get_default_workdir
    from openprogram.state.worktree.context import current_worktree_path
    from openprogram.state.worktree.store import find_active_for_session

    project = _main_project(session_id)
    # The branch's own worktree: ``branch_id`` when the caller knows the
    # turn's branch, else the running turn's branch or the selected one.
    worktree = (
        (find_active_for_session(session_id, branch_id) if branch_id
         else find_active_for_session(session_id))
        if session_id else None
    )
    bound_worktree = current_worktree_path() if use_context else None
    if bound_worktree is None:
        if worktree is not None:
            bound_worktree = worktree.worktree_path
        elif project is not None and project.path and not _folder_is_here(project):
            bound_worktree = project.path
        elif _local_project_dir_ready(project):
            bound_worktree = project.path
        elif project is not None and not getattr(project, "is_default", False):
            bound_worktree = None
        else:
            bound_worktree = str(get_default_workdir())
    return {
        "workdir": None if bound_worktree is None else str(bound_worktree),
        "project": None if project is None else {
            "id": project.id,
            "path": project.path,
            "status": project.status,
        },
        "worktree": None if worktree is None else {
            "id": worktree.id,
            "source_repo": worktree.source_repo,
            "worktree_path": worktree.worktree_path,
            "branch_name": worktree.branch_name,
            "base_ref": worktree.base_ref,
            "status": worktree.status.value,
        },
    }


def bound_project_execution_blocked(session_id: str) -> Optional[str]:
    """Reason a new bound-project task must not start, else None."""
    if not session_id:
        return None
    try:
        from openprogram.state.store.project.location import bound_execution_state, refresh_project_location
        from openprogram.state.store.project.project_store import get_project
        from openprogram.state.store.session.files.migration import session_hold_active
        from openprogram.state.paths import get_state_dir
        proj = _lookup_main_project(session_id) if _main_project is _DEFAULT_MAIN_PROJECT else _main_project(session_id)
        if proj is not None and not getattr(proj, "is_default", False):
            if session_hold_active(Path(get_state_dir()) / "projects", session_id):
                return "migrating"
            refresh_project_location(proj.id)
            proj = get_project(proj.id) or proj
        return bound_execution_state(proj)
    except Exception:
        return "error"


def apply_default_workdir(runtime, session_id: str) -> Optional[Path]:
    """Point ``runtime`` at this session's project cwd.

    Bound projects whose folder is missing or replaced do not fall back
    to HOME, the server cwd, or the session ``workdir/``.
    """
    if runtime is None or not session_id:
        return None
    if bound_project_execution_blocked(session_id):
        return None
    wd = project_workdir_for(session_id)
    proj = _main_project(session_id)
    if wd is None and proj is not None and not getattr(proj, "is_default", False):
        return None
    if wd is None:
        wd = session_workdir_for(session_id)
    if wd is None:
        return None
    set_workdir = getattr(runtime, "set_workdir", None)
    if not callable(set_workdir):
        return None
    try:
        set_workdir(str(wd))
    except Exception:
        return None
    return wd
