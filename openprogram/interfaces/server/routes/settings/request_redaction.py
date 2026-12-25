"""Secrets hidden from model providers: what was hidden, what the user allows, entries of their own.

Endpoints, all for the owner alone; none answers with a value:
  GET    /api/request-redaction                     counts, the user's entries, allowed values
  POST   /api/request-redaction/own                 {name, kind: value|pattern, text}; answers with the
                                                    new entry's id in ``added``, "" for one there already
  DELETE /api/request-redaction/own/{id}
  DELETE /api/request-redaction/allowed/{id}
  POST   /api/request-redaction/allowed             {id, scope: always} of a value listed there
  POST   /api/request-redaction/check               {text} → what a request would hide of it
  POST   /api/request-redaction/forget              removes the values kept for sealed reasoning
  GET    /api/session/{sid}/hidden-secrets          the values hidden in a conversation
  POST   /api/session/{sid}/hidden-secrets/{id}     {allow: once|project|always|""}

The work is in :mod:`openprogram.operations.request_redaction`.
"""
from __future__ import annotations

import asyncio
from typing import Any, Callable

from fastapi import Body, Request
from fastapi.responses import JSONResponse

from openprogram.interfaces.server.rbac import require_owner_route

_NO_STORE = {"Cache-Control": "no-store"}
_MOST_TEXT = 1_000_000


def _operations():
    from openprogram.operations import request_redaction
    return request_redaction


async def _answer(request: Request, scope: str, work: Callable[[], Any]) -> JSONResponse:
    _, refused = require_owner_route(request, scope)
    if refused is not None:
        return refused
    operations = await asyncio.to_thread(_operations)
    try:
        return JSONResponse(await asyncio.to_thread(work), headers=_NO_STORE)
    except operations.NotAccepted as error:
        return JSONResponse({"error": str(error), "code": error.code}, status_code=400)
    except operations.NotStored as error:
        return JSONResponse({"error": str(error), "code": "not_stored"}, status_code=500)
    except operations.NotFound as error:
        return JSONResponse({"error": str(error), "code": "not_found"}, status_code=404)


def _text(body: Any, name: str) -> str:
    value = body.get(name) if isinstance(body, dict) else None
    return value if isinstance(value, str) else ""


def register(app):
    @app.get("/api/request-redaction")
    async def api_request_redaction(request: Request):
        return await _answer(request, "system:read", lambda: _operations().overview())

    @app.post("/api/request-redaction/own")
    async def api_request_redaction_add(request: Request, body: Any = Body(default=None)):
        def work():
            known = {entry["id"] for entry in _operations().overview()["own"]}
            entry = _operations().add(_text(body, "name"), _text(body, "kind"), _text(body, "text"))
            return {**_operations().overview(), "added": "" if entry["id"] in known else entry["id"]}
        return await _answer(request, "system:reload", work)

    @app.delete("/api/request-redaction/own/{entry_id}")
    async def api_request_redaction_remove(request: Request, entry_id: str):
        def work():
            _operations().remove(entry_id)
            return _operations().overview()
        return await _answer(request, "system:reload", work)

    @app.post("/api/request-redaction/allowed")
    async def api_request_redaction_allow(request: Request, body: Any = Body(default=None)):
        def work():
            _operations().allow(_text(body, "id"), "always")
            return _operations().overview()
        return await _answer(request, "system:reload", work)

    @app.delete("/api/request-redaction/allowed/{entry_id}")
    async def api_request_redaction_revoke(request: Request, entry_id: str):
        def work():
            _operations().revoke(entry_id)
            return _operations().overview()
        return await _answer(request, "system:reload", work)

    @app.post("/api/request-redaction/check")
    async def api_request_redaction_check(request: Request, body: Any = Body(default=None)):
        return await _answer(request, "system:read",
                             lambda: {"found": _operations().check(_text(body, "text")[:_MOST_TEXT])})

    @app.post("/api/request-redaction/forget")
    async def api_request_redaction_forget(request: Request):
        def work():
            _operations().forget_kept()
            return _operations().overview()
        return await _answer(request, "system:reload", work)

    @app.get("/api/session/{session_id}/hidden-secrets")
    async def api_session_hidden_secrets(request: Request, session_id: str):
        return await _answer(request, "system:read", lambda: _operations().conversation(session_id))

    @app.post("/api/session/{session_id}/hidden-secrets/{placeholder}")
    async def api_session_allow_secret(request: Request, session_id: str, placeholder: str,
                                       body: Any = Body(default=None)):
        def work():
            scope = _text(body, "allow")
            if scope:
                _operations().allow(placeholder, scope, session_id=session_id)
            else:
                _operations().hide_again(placeholder, session_id)
            return _operations().conversation(session_id)
        return await _answer(request, "system:reload", work)
