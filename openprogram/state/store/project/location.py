"""Shared portable location resolution. No native APIs or idle scans."""
from __future__ import annotations

import logging
from pathlib import Path

from . import identity
from . import project_store as projects

_log = logging.getLogger(__name__)

AVAILABLE = "available"
MISSING = "missing"
REPLACED = "replaced"
PENDING = "pending"


def evaluate_project_location(project) -> str:
    """Return location_state without rewriting identity.

    A folder on another machine is never looked for here: it is available,
    and a turn that finds it gone says so from that machine."""
    if project is None or getattr(project, "is_default", False) or not projects.folder_is_here(project):
        return AVAILABLE
    if (getattr(project, "location_state", "") or "") == PENDING:
        return PENDING
    path = Path(project.path).expanduser() if project.path else None
    if path is not None and path.is_dir():
        if not getattr(project, "directory_identity", "") and not (
                getattr(project, "native_bookmark", "") or ""):
            return PENDING
        if identity.path_is_replacement(project, path):
            return REPLACED
        return AVAILABLE
    return MISSING


def refresh_project_location(project_id: str, *, roots=None, max_directories: int | None = None,
                             scan=None) -> str:
    """Reconcile on startup/access, with bounded portable marker lookup.

    ``scan`` is the walk a pass over many projects shares (``MarkerScan``), and
    ``max_directories`` the entries it reads under each root (``MAX_ENTRIES``).
    """
    project = projects.get_project(project_id)
    if project is None or getattr(project, "is_default", False) or not projects.folder_is_here(project):
        return AVAILABLE
    recorded = getattr(project, "location_state", "") or ""
    if recorded == PENDING:
        # Without the identity of its directory only an explicit Locate can say that this is the folder.
        if not getattr(project, "directory_identity", "") and not (
                getattr(project, "native_bookmark", "") or ""):
            _set_state(project, PENDING)
            return recorded
    path = Path(project.path).expanduser() if project.path else None
    if path is not None and path.is_dir() and identity.captured_identity_matches(project, path):
        if not identity.is_portable(project):
            try:
                projects.upgrade_project_identity(project.id, expected_path=project.path)
            except projects.ProjectStoreError as exc:
                _set_state(project, PENDING)
                return PENDING
        if recorded != AVAILABLE:
            _set_state(project, AVAILABLE)
        return AVAILABLE
    if identity.is_portable(project):
        from .discovery import MarkerScan, find_project_folder
        resolved = find_project_folder(project, scan=scan or MarkerScan(roots, max_directories))
        if resolved is not None:
            try:
                projects.relocate_project(project.id, resolved, expected_path=project.path,
                                          require_identity=True)
                return AVAILABLE
            except projects.ProjectStoreError as exc:
                _log.info("portable relocate refused for %s: %s", project.id, exc)
    state = REPLACED if path is not None and path.is_dir() else MISSING
    if not getattr(project, "directory_identity", "") and state == REPLACED:
        state = PENDING
    _set_state(project, state)
    return state


def reconcile_registered_projects(*, roots=None, max_directories: int | None = None) -> list[str]:
    """Resolve portable markers for registered projects only.

    Runs behind a reply or at start-up, never on a path somebody waits on.
    A project whose folder is where the registry says costs one folder
    check and one marker read; every missing one shares a single bounded
    walk, so a registry full of deleted folders walks once, not once each,
    and the next pass not at all while nothing changed.
    It holds the registry only for the moment a changed state is written.
    """
    from .discovery import MarkerScan
    scan = MarkerScan(roots, max_directories)
    moved = []
    for project in projects.list_projects():
        if getattr(project, "is_default", False) or not project.path or not projects.folder_is_here(project):
            continue
        before = project.path
        state = refresh_project_location(project.id, roots=roots,
                                         max_directories=max_directories, scan=scan)
        current = projects.get_project(project.id)
        if current and current.path != before and state == AVAILABLE:
            moved.append(project.id)
    return moved


def bound_execution_state(project) -> str | None:
    """None when new bound-project tasks may start; otherwise a block reason."""
    if project is None or getattr(project, "is_default", False) or not projects.folder_is_here(project):
        return None
    state = evaluate_project_location(project)
    if state == AVAILABLE:
        path = Path(project.path).expanduser() if project.path else None
        if path is None or not path.is_dir() or identity.path_is_replacement(project, path):
            return REPLACED if path is not None and path.is_dir() else MISSING
        return None
    return state


def _set_state(project, state: str) -> None:
    if getattr(project, "location_state", "") == state:
        return
    try:
        projects.set_location_state(project.id, state)
    except Exception:
        _log.debug("location state not persisted for %s", project.id, exc_info=True)
