"""The Preview chip: the commands that serve a conversation's project, and starting one.

A started preview is a managed process of the conversation, so it is stopped
through ``POST /api/process/{id}/stop`` like any other
(``openprogram.host.web_preview`` finds, starts and describes them).
"""
from __future__ import annotations

import logging
from contextvars import copy_context

from fastapi import Request
from fastapi.responses import JSONResponse

from openprogram.host._platform.lean_imports import on_use

from .lifecycle import _actor_and_session

processes = on_use("openprogram.interfaces.server.routes.execution.processes")

_log = logging.getLogger(__name__)
_NO_STORE = {"Cache-Control": "no-store"}


def _folder(session_id: str) -> str:
    """The folder the conversation's turns work in, or ``""`` when it is on another machine."""
    from openprogram.runtime.conversation.session_settings.workdir import remote_project_folder, runtime_location_for

    if remote_project_folder(session_id):
        return ""
    return str(runtime_location_for(session_id, use_context=False)["workdir"] or "")


def register(app):
    @app.get("/api/session/{session_id}/web-preview")
    def session_web_previews(session_id: str, request: Request, find: bool = True):
        """The previews that run and, with ``find``, the commands found in the project."""
        try:
            processes._authorize(request, session_id)
            from openprogram.host import web_preview

            body = {"previews": web_preview.listed(session_id)}
            if find:
                folder = _folder(session_id)
                body["found"] = [item.public() for item in web_preview.detect(folder)] if folder else []
            return JSONResponse(body, headers=_NO_STORE)
        except Exception as exc:
            return processes._error(exc)

    @app.post("/api/session/{session_id}/web-preview")
    def start_web_preview(session_id: str, request: Request, body: dict):
        """Start the found command called ``name``. The command itself never comes from the request."""
        try:
            processes._authorize(request, session_id, stop=True)
            from openprogram.state.authority import SCOPED_SPEAKER_KINDS

            actor, _bound = _actor_and_session(request)
            # It runs a command on this computer, which an API key or another App user may not ask for.
            if (actor or {}).get("speaker_kind") in SCOPED_SPEAKER_KINDS:
                return JSONResponse({"error": "forbidden"}, status_code=403)
            from openprogram.host import web_preview
            from openprogram.runtime.execution.run_control import set_current_session_id

            name = body.get("name")
            folder = _folder(session_id)
            found = web_preview.choose(web_preview.detect(folder), name if isinstance(name, str) else "") \
                if folder else None
            if found is None:
                return JSONResponse({"error": "not_found"}, status_code=404)

            def run():
                set_current_session_id(session_id)
                # The person sees a server that ends on its own in the chip; no turn is started for it.
                return web_preview.start(found, report_exit=False)

            # A context of its own: the conversation is bound for this start only.
            try:
                preview = copy_context().run(run)
            except web_preview.NotStarted as exc:
                return JSONResponse({"error": str(exc), "code": "not_started"}, status_code=409)
            return JSONResponse({"preview": preview}, headers=_NO_STORE)
        except Exception as exc:
            _log.debug("web preview of %s not started", session_id, exc_info=True)
            return processes._error(exc)
