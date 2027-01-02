"""The files of a project that give instructions, and the person's trust in each.

``GET /api/project-files`` lists the project's skills, commands, Agents and
output styles with the text of those not trusted; ``POST
/api/project-files/trust`` is the person's word on one.
"""
from __future__ import annotations

import asyncio
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from openprogram.host._platform.language import said

from .project_scope import refuse_limited, requested_project


def _files(project: Any) -> list:
    from openprogram.interfaces.project_files import project_files
    from openprogram.state.store.project.current import folder_of

    folder = folder_of(project)
    return [] if folder is None else project_files(folder)


def _trust(request: Request, body: dict[str, Any]) -> JSONResponse:
    """``sha256`` is of the text they were shown: when the file has changed
    since, nothing is trusted (409). ``{"trusted": false}`` takes the trust back."""
    from openprogram.state.safeguards import project_files as trusted_files

    project, error = requested_project(request, str(body.get("project_id") or ""), scope="projects:write")
    if error is not None:
        return error
    file = next((f for f in _files(project) if f.path == body.get("path")), None)
    if file is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    want = body.get("trusted") is not False
    if want and body.get("sha256") != file.sha256:
        return JSONResponse({"error": "The file changed since you read it.", "code": "file_changed"}, status_code=409)
    try:
        (trusted_files.trust if want else trusted_files.withdraw)(file.kind, file.path, file.sha256)
    except OSError as exc:
        return JSONResponse({"error": said(exc)}, status_code=503)
    return JSONResponse({"path": file.path, "trusted": file.refusal is None})


def register(app):
    @app.get("/api/project-files")
    def list_project_files(request: Request, project_id: str = "", session_id: str = ""):
        project, error = requested_project(request, project_id, session_id)
        if error is not None:
            return error
        files = []
        for file in _files(project):
            trusted = file.refusal is None
            files.append({"kind": file.kind, "name": file.name, "description": file.description, "path": file.path,
                          "sha256": file.sha256, "trusted": trusted, **({} if trusted else {"text": file.text})})
        return JSONResponse({"files": files})

    @app.post("/api/project-files/trust")
    async def trust_project_file(body: dict[str, Any], request: Request):
        return refuse_limited(request) or await asyncio.to_thread(_trust, request, body)
