"""The continuation of a reply a usage limit ended: read it, cancel it, ask for it."""
from __future__ import annotations

from fastapi import Request
from fastapi.responses import JSONResponse

from openprogram.interfaces.server.rbac import authorize_session_request


def register(app):
    # Plain functions: FastAPI runs them in its thread pool, off the event loop.
    @app.get("/api/sessions/{session_id}/limit-continuation")
    def get_limit_continuation(session_id: str, request: Request, reply_id: str):
        _, auth_err = authorize_session_request(request, session_id, "chat:read")
        if auth_err is not None:
            return auth_err
        from openprogram.runtime.conversation import limit_continuation
        return JSONResponse(content={"continuation": limit_continuation.view(session_id, reply_id)})

    @app.post("/api/sessions/{session_id}/limit-continuation")
    def change_limit_continuation(session_id: str, request: Request, body: dict = None):
        # The turn goes on as whoever began it, with that one's tools and at the owner's cost.
        _, auth_err = authorize_session_request(request, session_id, "chat:write", owner_only=True)
        if auth_err is not None:
            return auth_err
        from openprogram.runtime.conversation import limit_continuation
        payload = body or {}
        change = {"cancel": limit_continuation.cancel, "continue": limit_continuation.ask}.get(str(payload.get("action")))
        reply_id = payload.get("reply_id")
        if change is None or not isinstance(reply_id, str) or not reply_id:
            return JSONResponse(content={"error": "action must be cancel or continue, with a reply_id"}, status_code=400)
        continuation = change(session_id, reply_id)
        if continuation is None:
            return JSONResponse(content={"error": "LimitContinuationNotFound"}, status_code=404)
        return JSONResponse(content={"continuation": continuation})
