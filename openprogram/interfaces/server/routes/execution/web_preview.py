"""The Preview chip: the commands that serve a conversation's project, and starting one.

A started preview is a managed process of the conversation, so it is stopped
through ``POST /api/process/{id}/stop`` like any other
(``openprogram.host.web_preview`` finds, starts and describes them).

A chat that was not sent yet has an id and no record: its project comes with
the request as ``project_id``. The previews started for it belong to the
conversation once it is sent; ``DELETE`` stops those of a chat that is
discarded instead.
"""
from __future__ import annotations

import logging
from contextvars import copy_context

from fastapi import Request
from fastapi.responses import JSONResponse

from openprogram.host._platform.language import said
from openprogram.host._platform.lean_imports import on_use

from .lifecycle import _actor_and_session

processes = on_use("openprogram.interfaces.server.routes.execution.processes")

_log = logging.getLogger(__name__)
_NO_STORE = {"Cache-Control": "no-store"}


def _folder(session_id: str, project_id: str = "") -> str:
    """The folder the conversation's turns work in, or ``""`` when it is on another machine."""
    from openprogram.runtime.conversation.session_settings.workdir import remote_project_folder, runtime_location_for

    if project_id:
        from openprogram.state.store.project.project_store import folder_is_here, get_project

        project = get_project(project_id)
        return str(project.path or "") if project is not None and folder_is_here(project) else ""
    if remote_project_folder(session_id):
        return ""
    return str(runtime_location_for(session_id, use_context=False)["workdir"] or "")


def _unsent_project(request: Request, session_id: str, project_id: str, action: str) -> str:
    """``project_id`` for a chat that was not sent yet, when the caller may see that project; else ``""``.

    A conversation that exists names its project itself."""
    if not project_id:
        return ""
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.execution.authorization import authorize_session_action

    if default_db().is_created(session_id):
        return ""
    actor, _bound = _actor_and_session(request)
    authorize_session_action(actor or {}, action, {"session_id": session_id, "project_id": project_id})
    return project_id


def _view(request: Request, session_id: str, project_id: str, find: bool) -> dict:
    processes._authorize(request, session_id)
    from openprogram.host import web_preview

    body = {"previews": web_preview.listed(session_id)}
    if find:
        folder = _folder(session_id, _unsent_project(request, session_id, project_id, "execution.snapshot"))
        body["found"] = [item.public() for item in web_preview.detect(folder)] if folder else []
    return body


def shown(request: Request, session_id: str, project_id: str = "") -> dict | None:
    """The previews and the commands found, for an answer that holds more than them; ``None`` when refused."""
    try:
        return _view(request, session_id, project_id, True)
    except Exception:  # noqa: BLE001 - the chip's own address says why
        _log.debug("previews of %s not read", session_id, exc_info=True)
        return None


def register(app):
    @app.get("/api/session/{session_id}/web-preview")
    def session_web_previews(session_id: str, request: Request, find: bool = True, project_id: str = ""):
        """The previews that run and, with ``find``, the commands found in the project."""
        try:
            body = _view(request, session_id, project_id, find)
            return JSONResponse(body, headers=_NO_STORE)
        except Exception as exc:
            return processes._error(exc)

    @app.post("/api/session/{session_id}/web-preview")
    def start_web_preview(session_id: str, request: Request, body: dict):
        """Start the found command called ``name``, with ``install`` after the command that installs what is
        missing. The commands themselves never come from the request."""
        try:
            processes._authorize(request, session_id, stop=True)
            from openprogram.state.authority import SCOPED_SPEAKER_KINDS

            actor, _bound = _actor_and_session(request)
            # It runs a command on this computer, which an API key or another App user may not ask for.
            if (actor or {}).get("speaker_kind") in SCOPED_SPEAKER_KINDS:
                return JSONResponse({"error": "forbidden"}, status_code=403)
            from openprogram.host import web_preview
            from openprogram.runtime.execution.run_control import set_current_session_id

            name, given = body.get("name"), body.get("project_id")
            folder = _folder(session_id, _unsent_project(
                request, session_id, given if isinstance(given, str) else "", "execution.cancel"))
            found = web_preview.choose(web_preview.detect(folder), name if isinstance(name, str) else "") \
                if folder else None
            if found is None:
                return JSONResponse({"error": "not_found"}, status_code=404)

            def run():
                set_current_session_id(session_id)
                # The person sees a server that ends on its own in the chip; no turn is started for it.
                return web_preview.start(found, report_exit=False, install=body.get("install") is True)

            # A context of its own: the conversation is bound for this start only.
            try:
                preview = copy_context().run(run)
            except web_preview.NotStarted as exc:
                return JSONResponse({"error": said(exc), "code": exc.code, "detail": exc.detail}, status_code=409)
            return JSONResponse({"preview": preview}, headers=_NO_STORE)
        except Exception as exc:
            _log.debug("web preview of %s not started", session_id, exc_info=True)
            return processes._error(exc)

    @app.delete("/api/session/{session_id}/web-preview")
    def stop_web_previews(session_id: str, request: Request, unsent: bool = False):
        """Stop every preview of the conversation; with ``unsent`` only when it is a chat that was never sent."""
        try:
            processes._authorize(request, session_id, stop=True)
            from openprogram.host import web_preview
            from openprogram.runtime.context.session_database import default_db

            if unsent and default_db().is_created(session_id):
                return JSONResponse({"stopped": []}, headers=_NO_STORE)

            return JSONResponse({"stopped": web_preview.stop(session_id)}, headers=_NO_STORE)
        except Exception as exc:
            return processes._error(exc)
