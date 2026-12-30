"""The project a conversation of another app belongs in: its explicit external project or folder."""
from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Any, Optional

from .sanitize import remove_secret_values

_log = logging.getLogger(__name__)


def _resolved(path: str | Path) -> Optional[Path]:
    try:
        return Path(path).expanduser().resolve()
    except (OSError, RuntimeError):
        return None


def _codex_worktree_roots() -> list[Path]:
    from . import codex

    roots: list[Path] = []
    for candidate in (codex.default_home() / "worktrees", Path.home() / ".codex" / "worktrees"):
        resolved = _resolved(candidate)
        if resolved is not None and resolved not in roots:
            roots.append(resolved)
    return roots


def _codex_worktree_repo(cwd: str) -> Optional[Path]:
    """If ``cwd`` lies inside a Codex git worktree, return its main repository directory."""
    from . import codex, codex_threads

    return codex_threads._worktree_repo(cwd, codex.default_home())


def _chat_folder(cwd: str) -> bool:
    """A folder an app made for one chat, a Codex worktree root, or a temporary one."""
    import tempfile
    try:
        target = Path(cwd).expanduser().resolve()
        home = Path.home().resolve()
        roots = [home / "Documents" / "Codex", home / "Library" / "Application Support" / "Claude",
                 *_codex_worktree_roots(),
                 Path(tempfile.gettempdir()).resolve(), Path("/private/tmp"), Path("/tmp").resolve()]
        if os.name == "nt":     # the Claude app's data, also where it is installed as a package
            local = Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
            roots += [Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming") / "Claude", local / "Claude-3p",
                      *(local / "Packages").glob("*Claude_*")]
    except (OSError, RuntimeError):
        return True
    return any(target == root or root in target.parents for root in roots)


def _elsewhere(project: Any, local_machine_id: str) -> bool:
    return bool(project.hidden) or (project.machine_id or local_machine_id) != local_machine_id


def _has_elsewhere_marker(target: Path, home: Path, registered: list[Any], local_machine_id: str) -> bool:
    from openprogram.state.store.project.identity import read_marker

    for folder in (target, *target.parents):
        if folder == home or folder == folder.parent:
            break
        marker = read_marker(folder)
        owner = next((p for p in registered if p.directory_identity == marker), None) if marker else None
        if owner is not None and _elsewhere(owner, local_machine_id):
            return True
    return False


def _sync_secondary_roots(project: Any, non_home_roots: list[Path], home: Path) -> bool:
    """Merge additional existing local roots of a multi-root external project into ``source_folders``."""
    from openprogram.state.store.project.project_store import update_project

    if len(non_home_roots) <= 1 or not project.path:
        return False
    primary = _resolved(project.path)
    existing_raw = list(getattr(project, "source_folders", None) or [])
    existing_resolved = {r for r in (_resolved(p) for p in existing_raw) if r is not None}
    additions: list[str] = []
    for root in non_home_roots:
        if primary is not None and root == primary:
            continue
        if root == home or not root.is_dir() or _chat_folder(str(root)):
            continue
        if root not in existing_resolved:
            existing_resolved.add(root)
            additions.append(str(root))
    if not additions:
        return False
    merged = [*existing_raw, *additions][:32]
    try:
        update_project(project.id, {"source_folders": merged})
        return True
    except Exception:  # noqa: BLE001 - secondary root sync is best-effort
        _log.debug("could not sync secondary roots for project %s", project.id, exc_info=True)
        return False


def folder_project(cwd: Optional[str]) -> Optional[str]:
    """The project a synced conversation's folder belongs in: the registered one that holds it,
    else a new one, as an import makes. None (the default project) for no folder, the home
    folder, one that is gone, one an app makes for each chat (the Codex app's
    ``~/Documents/Codex/<day>/…``, the Claude app's scratch workspaces), a temporary one, a
    folder whose project the person removed, or one in a project that runs on another machine. Raises when the projects cannot be read or made."""
    if not cwd:
        return None
    repo = _codex_worktree_repo(cwd)
    effective_cwd = str(repo) if repo is not None else cwd
    if _chat_folder(effective_cwd):
        return None
    from openprogram.state.store.project.project_store import (
        LOCAL_MACHINE_ID, folder_is_here, list_projects, resolve_project,
    )
    target = Path(effective_cwd).expanduser().resolve()
    # Projects whose folders are on this computer's disk; one that runs on another machine (a
    # Docker one) keeps its folder's conversations out: a synced one stays in the default project.
    registered = [p for p in list_projects() if not p.is_default and p.path]
    projects = [p for p in registered if folder_is_here(p)]

    best, best_score = None, (-1, -1)
    for project in projects:
        candidates = [(project.path, 1), *((sf, 0) for sf in (project.source_folders or ()) if sf)]
        for raw_root, primary in candidates:
            root = _resolved(raw_root)
            if root is None:
                continue
            if target == root or root in target.parents:
                score = (len(root.parts), primary)
                if score > best_score:
                    best, best_score = project, score
    if best is not None:
        return None if _elsewhere(best, LOCAL_MACHINE_ID) else best.id
    home = Path.home().resolve()
    if target == home or not target.is_dir():
        return None
    # A folder in, or under, one carrying the marker of a removed project or of another
    # machine's (the project moved since) is left to the person to open; a sync files nothing there.
    if _has_elsewhere_marker(target, home, registered, LOCAL_MACHINE_ID):
        return None
    return resolve_project(target).id


def external_project_key(external_project: Optional[dict[str, Any]], projectless: bool = False) -> Optional[str]:
    """Stable fingerprint of an external app's project assignment for a conversation."""
    if isinstance(external_project, dict):
        pid = str(external_project.get("id") or "").strip()
        name = remove_secret_values(str(external_project.get("name") or "").strip())
        roots = [str(r).strip() for r in (external_project.get("roots") or ()) if isinstance(r, str) and r.strip()]
        if pid or roots:
            return f"project:{pid}:{name}:{'|'.join(roots)}"
    if projectless:
        return "projectless"
    return None


def _resolve_external_project(
    external_project: dict[str, Any],
    *,
    allow_name_fallback: bool = True,
) -> tuple[Optional[str], bool]:
    """Resolve an external project dict to an OpenProgram project id and whether registry metadata changed."""
    from openprogram.state.store.project.project_store import (
        LOCAL_MACHINE_ID, folder_is_here, list_projects, resolve_project,
    )

    name = remove_secret_values(str(external_project.get("name") or "").strip())
    raw_roots = [str(r).strip() for r in (external_project.get("roots") or ()) if isinstance(r, str) and r.strip()]
    roots: list[Path] = []
    for raw in raw_roots:
        resolved = _resolved(raw)
        if resolved is not None and resolved not in roots:
            roots.append(resolved)

    home = Path.home().resolve()
    non_home_roots = [r for r in roots if r != home]
    if roots and not non_home_roots:
        # A home-folder project (e.g. Codex's home project) maps to OpenProgram's default project.
        return None, False

    registered = [p for p in list_projects() if not p.is_default and p.path]
    local_projects = [p for p in registered if folder_is_here(p)]

    # 1. Exact path match against an existing local OpenProgram project (primary root first).
    for root in non_home_roots:
        match = next((p for p in local_projects if _resolved(p.path) == root), None)
        if match is not None:
            if _elsewhere(match, LOCAL_MACHINE_ID):
                return None, False
            changed = _sync_secondary_roots(match, non_home_roots, home)
            return match.id, changed

    # 2. Register the first existing local non-scratch root as a new OpenProgram project.
    for root in non_home_roots:
        if not root.is_dir() or _chat_folder(str(root)):
            continue
        if _has_elsewhere_marker(root, home, registered, LOCAL_MACHINE_ID):
            return None, False
        created = resolve_project(root, name=name or None)
        _sync_secondary_roots(created, non_home_roots, home)
        return created.id, True

    # 3. All declared roots are missing on disk (moved folder): reconnect only if one active local project shares the name.
    if allow_name_fallback and name:
        matches = [p for p in local_projects
                   if not _elsewhere(p, LOCAL_MACHINE_ID) and (p.name or "").strip().casefold() == name.casefold()]
        if len(matches) == 1:
            return matches[0].id, False

    return None, False


def sync_external_projects(projects: list[dict[str, Any]]) -> bool:
    """Ensure local external app projects (and their secondary roots) are registered in OpenProgram.

    Hidden, remote, home-folder, temporary/scratch, and missing-folder projects are never created or reopened.
    Returns True when any OpenProgram project was created or updated.
    """
    changed = False
    for project in projects or ():
        if not isinstance(project, dict):
            continue
        try:
            _pid, did_change = _resolve_external_project(project, allow_name_fallback=False)
            changed = changed or did_change
        except Exception:  # noqa: BLE001 - one bad project must not stop syncing the rest
            _log.warning("external project sync failed for %s", project.get("name") or project.get("id"), exc_info=True)
    return changed


def _target_project(
    cwd: Optional[str],
    external_project: Optional[dict[str, Any]] = None,
    projectless: bool = False,
) -> Optional[str]:
    if isinstance(external_project, dict):
        pid, _changed = _resolve_external_project(external_project)
        if pid is not None:
            return pid
        # Home-folder projects and projects with roots that resolved to hidden/remote stay in default.
        roots = [r for r in (external_project.get("roots") or ()) if isinstance(r, str) and r.strip()]
        if roots:
            return None
    if projectless:
        return None
    return folder_project(cwd)


#: How many times a conversation whose placement failed is tried, and the first wait before another try.
_PLACE_TRIES = 5
_PLACE_RETRY_SECONDS = 60.0


def project_of(
    cwd: Optional[str],
    *,
    external_project: Optional[dict[str, Any]] = None,
    projectless: bool = False,
) -> tuple[Optional[str], bool]:
    """A new synced conversation's project, and whether that is settled (not a failed read
    or an external app that has not written a workspace folder yet)."""
    if not cwd and external_project is None and not projectless:
        return None, False
    try:
        return _target_project(cwd, external_project=external_project, projectless=projectless), True
    except Exception:  # noqa: BLE001 - the default project for now; placed on a later sync
        _log.warning("project lookup failed for %s", cwd or external_project, exc_info=True)
        return None, False


def place_once(
    store,
    session_id: str,
    row: dict,
    cwd: Optional[str],
    *,
    external_project: Optional[dict[str, Any]] = None,
    projectless: bool = False,
) -> bool:
    """Place or reconcile a synced conversation's project, respecting manual moves in OpenProgram.

    - Legacy or deferred conversations in the default project move once their folder or external
      project resolves to a local project.
    - When an external app reassigns a conversation to a different project (or changes its project
      roots), the conversation follows only if it is still in the project sync last placed it into
      (never overriding a manual move the user made in OpenProgram).
    - Returns True when the conversation moved to a different project.
    """
    imported = row.get("imported_from")
    if not isinstance(imported, dict):
        return False
    ext_key = external_project_key(external_project, projectless)
    if not cwd and ext_key is None:
        return False
    old_ext_key = imported.get("external_project")
    ext_changed = ext_key is not None and ext_key != old_ext_key
    already_settled = bool(imported.get("placed")) and (
        bool(imported.get("cwd")) or not cwd or int(imported.get("place_tries") or 0) >= _PLACE_TRIES
    )
    if already_settled and not ext_changed:
        return False

    moved = False
    try:
        if float(imported.get("place_after") or 0) > time.time():
            return False  # it failed lately: tried again after a while, not on every poll
        from openprogram.state.facts.execution import turn_running
        from openprogram.state.store.project import project_store as _projects
        from openprogram.state.store.project.relocate_node import record_move

        current = _projects.project_for_session(session_id)
        current_id = current.id if current is not None else _projects.DEFAULT_PROJECT_ID
        target_id = _target_project(cwd, external_project=external_project, projectless=projectless)
        effective_target_id = target_id or _projects.DEFAULT_PROJECT_ID

        was_placed_in = imported.get("placed_project_id")
        if was_placed_in is not None:
            can_move = current_id == was_placed_in and effective_target_id != current_id
        else:
            # Legacy session with no placed_project_id recorded: only move out of default into a real project;
            # never pull a session out of a non-default project the user may have chosen manually.
            can_move = (current is None or current.is_default) and target_id is not None

        if can_move:
            target = (_projects.get_default_project() if effective_target_id == _projects.DEFAULT_PROJECT_ID
                      else _projects.get_project(effective_target_id))
            if target is not None:
                if turn_running(session_id):
                    return False  # tried again once the turn ends
                if not store.move_session(session_id, target.id).get("moved"):
                    raise RuntimeError(f"not moved to {target.id}")
                moved = True
                record_move(store, session_id, old_project_id=current.id if current else "",
                            new_project_id=target.id, old_name=current.name if current else "",
                            new_name=target.name)

        updated_imported = {**imported, "placed": True}
        if cwd and not updated_imported.get("cwd"):
            updated_imported["cwd"] = cwd
        if ext_key is not None:
            updated_imported["external_project"] = ext_key
            if moved or was_placed_in is None:
                updated_imported["placed_project_id"] = effective_target_id
        if updated_imported != imported:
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


__all__ = ["external_project_key", "folder_project", "place_once", "project_of", "sync_external_projects"]
