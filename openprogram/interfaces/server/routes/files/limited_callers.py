"""What a paired computer or a key may read by the routes and actions that take a file's path.

The owner's page opens more than projects: a file outside every project that
was opened from the file manager, the folders of the knowledge collections,
the folder of a conversation without a project, which is the home folder. A
limited caller gets the folders of the projects and the files of the
conversation it names. The home project counts as none of them, since the
person's whole home folder is under it.

Of the keys only one with every scope reaches these routes (``owner_auth``);
a paired computer comes by ``MeshCoordinator.handle_forwarded_http``. The
WebSocket's file actions name a project and a path inside it, and
``rbac.authorize_ws_action`` refuses the home project there.
"""
from __future__ import annotations

import os
from pathlib import Path

from fastapi import HTTPException, Request

from openprogram.host._platform.language import tr
from openprogram.state import attachments
from openprogram.state.authority import is_scoped_principal


def _roots(session_id: str) -> list[Path]:
    from openprogram.state.store.project.project_store import folder_is_here, list_projects

    folders = [Path(os.path.expanduser(project.path)) for project in list_projects()
               if project.path and not project.is_default and folder_is_here(project)]
    return [folder.resolve() for folder in folders if folder.is_dir()] + attachments._session_repo_candidates(session_id)


def _is_limited(request: Request) -> bool:
    state = request.scope.get("state")
    return is_scoped_principal(state.get("authority") if isinstance(state, dict) else None)


def folders_within(request: Request, session_id: str) -> list[Path] | None:
    """The folders whose files a limited caller may learn of, for a route that looks for the file itself.
    None for the owner, whom only the route's own checks bind."""
    return _roots(session_id) if _is_limited(request) else None


def is_home_project(project_id: str) -> bool:
    """Whether the project is the home project; an unknown one is not, and the route or action answers it."""
    from openprogram.state.store.project import project_store

    return bool(getattr(project_store.get_project(project_id), "is_default", False))


def refuse_home_project(request: Request, project_id: object) -> None:
    """403 when a limited caller names the home project."""
    if _is_limited(request) and isinstance(project_id, str) and is_home_project(project_id):
        raise HTTPException(status_code=403, detail=tr("path not allowed", "不允许访问这个路径"))


def refuse_outside_projects(request: Request) -> None:
    """A dependency of a route with the parameters ``path``, ``project_id`` and ``session_id``: 403 when a limited
    caller names a file it may not read. What it may read, the route itself still checks as for the owner."""
    if not _is_limited(request):
        return
    import inspect

    asked = request.query_params
    # Only where the route itself looks for the path in that project: another one does not read the name.
    if asked.get("project_id") and "project_id" in inspect.signature(request.scope["endpoint"]).parameters:
        refuse_home_project(request, asked["project_id"])
        return
    path = asked.get("path") or ""
    if asked.get("root") and not os.path.isabs(os.path.expanduser(path)):
        path = os.path.join(asked["root"], path)
    session_id = asked.get("session_id") or ""
    if attachments.resolve_session_attachment(
            path, session_id or None, _roots(session_id), allow_missing=True) is None:
        raise HTTPException(status_code=403, detail=tr("path not allowed", "不允许访问这个路径"))


__all__ = ["folders_within", "is_home_project", "refuse_home_project", "refuse_outside_projects"]
