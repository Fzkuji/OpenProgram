"""The project a conversation of another app belongs in: that of the folder it works in."""
from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Optional

_log = logging.getLogger(__name__)


def _chat_folder(cwd: str) -> bool:
    """A folder an app made for one chat, or a temporary one."""
    import tempfile
    try:
        target = Path(cwd).expanduser().resolve()
        home = Path.home().resolve()
        roots = [home / "Documents" / "Codex", home / "Library" / "Application Support" / "Claude",
                 Path(tempfile.gettempdir()).resolve(), Path("/private/tmp"), Path("/tmp").resolve()]
        if os.name == "nt":     # the Claude app's data, also where it is installed as a package
            local = Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
            roots += [Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming") / "Claude", local / "Claude-3p",
                      *(local / "Packages").glob("*Claude_*")]
    except (OSError, RuntimeError):
        return True
    return any(target == root or root in target.parents for root in roots)


def folder_project(cwd: Optional[str]) -> Optional[str]:
    """The project a synced conversation's folder belongs in: the registered one that holds it,
    else a new one, as an import makes. None (the default project) for no folder, the home
    folder, one that is gone, one an app makes for each chat (the Codex app's
    ``~/Documents/Codex/<day>/…``, the Claude app's scratch workspaces), a temporary one, a
    folder whose project the person removed, or one in a project that runs on another machine. Raises when the projects cannot be read or made."""
    if not cwd or _chat_folder(cwd):
        return None
    from openprogram.state.store.project.identity import read_marker
    from openprogram.state.store.project.project_store import (
        LOCAL_MACHINE_ID, folder_is_here, list_projects, resolve_project,
    )
    target = Path(cwd).expanduser().resolve()
    # Projects whose folders are on this computer's disk; one that runs on another machine (a
    # Docker one) keeps its folder's conversations out: a synced one stays in the default project.
    registered = [p for p in list_projects() if not p.is_default and p.path]
    projects = [p for p in registered if folder_is_here(p)]

    def elsewhere(project) -> bool:
        return project.hidden or (project.machine_id or LOCAL_MACHINE_ID) != LOCAL_MACHINE_ID
    best, depth = None, -1
    for project in projects:
        root = Path(project.path).expanduser().resolve()
        if (target == root or root in target.parents) and len(root.parts) > depth:
            best, depth = project, len(root.parts)
    if best is not None:
        return None if elsewhere(best) else best.id
    home = Path.home().resolve()
    if target == home or not target.is_dir():
        return None
    # A folder in, or under, one carrying the marker of a removed project or of another
    # machine's (the project moved since) is left to the person to open; a sync files nothing there.
    for folder in (target, *target.parents):
        if folder == home or folder == folder.parent:
            break
        marker = read_marker(folder)
        owner = next((p for p in registered if p.directory_identity == marker), None) if marker else None
        if owner is not None and elsewhere(owner):
            return None
    return resolve_project(target).id


#: How many times a conversation whose placement failed is tried, and the first wait before another try.
_PLACE_TRIES = 5
_PLACE_RETRY_SECONDS = 60.0


def project_of(cwd: Optional[str]) -> tuple[Optional[str], bool]:
    """A new synced conversation's project, and whether that is settled (not a failed read
    or an external app that has not written a workspace folder yet)."""
    if not cwd:
        return None, False
    try:
        return folder_project(cwd), True
    except Exception:  # noqa: BLE001 - the default project for now; placed on a later sync
        _log.warning("project lookup failed for %s", cwd, exc_info=True)
        return None, False


def place_once(store, session_id: str, row: dict, cwd: Optional[str]) -> bool:
    """Move a conversation synced before its folder got a project into that project, once.
    One the person put in a project stays; one without a workspace folder yet, with a turn
    running, or whose move failed, is tried again on a later sync. Returns True when moved."""
    imported = row.get("imported_from")
    if not cwd or not isinstance(imported, dict):
        return False
    if imported.get("placed") and (imported.get("cwd") or int(imported.get("place_tries") or 0) >= _PLACE_TRIES):
        return False
    moved = False
    try:
        if float(imported.get("place_after") or 0) > time.time():
            return False  # it failed lately: tried again after a while, not on every poll
        from openprogram.state.facts.execution import turn_running
        from openprogram.state.store.project import project_store as _projects
        from openprogram.state.store.project.relocate_node import record_move
        current = _projects.project_for_session(session_id)
        if current is None or current.is_default:
            project_id = folder_project(cwd)
            target = _projects.get_project(project_id) if project_id else None
            if target is not None:
                if turn_running(session_id):
                    return False  # tried again once the turn ends
                if not store.move_session(session_id, project_id).get("moved"):
                    raise RuntimeError(f"not moved to {project_id}")
                moved = True
                record_move(store, session_id, old_project_id=current.id if current else "",
                            new_project_id=project_id, old_name=current.name if current else "",
                            new_name=target.name)
        updated_imported = {**imported, "placed": True}
        if not updated_imported.get("cwd"):
            updated_imported["cwd"] = cwd
        store.update_session(session_id, imported_from=updated_imported)
        return moved
    except Exception:  # noqa: BLE001 - tried again later, and given up after a few tries
        tries = int(imported.get("place_tries") or 0) + 1
        _log.warning("synced conversation %s not placed in its folder's project (try %d)", session_id, tries,
                     exc_info=True)
        try:
            store.update_session(session_id, imported_from={
                **imported, "place_tries": tries, "place_after": time.time() + _PLACE_RETRY_SECONDS * 2 ** (tries - 1),
                **({"placed": True} if tries >= _PLACE_TRIES else {})})
        except Exception:  # noqa: BLE001
            _log.debug("placement retry not recorded for %s", session_id, exc_info=True)
        return False


__all__ = ["folder_project", "place_once", "project_of"]
