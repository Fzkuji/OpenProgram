"""The project a skills or commands request is about, and who may ask.

Both lists differ from project to project, so a request names one: by
``project_id``, or by the ``session_id`` of the conversation it is for.
Without either it gets what every conversation has.
"""
from __future__ import annotations

from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse


def _limited(request: Request) -> bool:
    from openprogram.state.authority import is_scoped_principal

    state = request.scope.get("state")
    return is_scoped_principal(state.get("authority") if isinstance(state, dict) else None)


def requested_project(
    request: Request, project_id: str = "", session_id: str = "", *, scope: str = "projects:read",
) -> tuple[Any, JSONResponse | None]:
    """``(project, error)``; the project is None for the home project and
    when none is named."""
    from openprogram.interfaces.server.rbac import (
        authorize_session_request, require_route_scope, resolve_project_workspace_id,
    )
    from openprogram.state.store.project import project_store
    from openprogram.state.store.project.current import current_project

    if project_id:
        _, _, error = require_route_scope(
            request, scope, workspace_id=resolve_project_workspace_id(project_id),
        )
        if error is not None:
            return None, error
        project = project_store.get_project(project_id)
        if project is None:
            return None, JSONResponse({"error": "project not found"}, status_code=404)
        return (None if project.is_default else project), None
    if session_id:
        if _limited(request):
            _, error = authorize_session_request(request, session_id, "chat:read")
            if error is not None:
                return None, error
        return current_project(session_id), None
    return None, None


def refuse_limited(request: Request) -> JSONResponse | None:
    """An API key and the other scoped identities change no skill: skills
    are instructions every conversation of this instance can open."""
    return JSONResponse({"error": "forbidden"}, status_code=403) if _limited(request) else None


__all__ = ["refuse_limited", "requested_project"]
