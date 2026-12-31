"""Where the desktop App hears what the owner is to be told.

  POST /api/desktop/notices/next   {id, result, notifications} → {notice}: the next notice for the App, or null after
                                   POLL_SECONDS. ``id`` and ``result`` say what it did with the one before: "shown",
                                   "away" (nobody is at the computer, and the notice said that ``phones`` can take it)
                                   or "off". ``notifications`` is the App's switch

A notice is {id, title, body, session_id, urgent, phones}, its title and body as {en, zh}. The App's main process asks
again at once, so it hears of a notice with every window closed. ``owner_notices.py`` decides what is told and where it
goes when the App does not answer.
"""
from __future__ import annotations

import json
from typing import Literal

from fastapi import Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from openprogram.interfaces.server import owner_notices


class NextNotice(BaseModel):
    id: str = ""
    result: Literal["", "shown", "away", "off"] = ""
    notifications: bool = True


def register(app):
    # A plain function: FastAPI runs it in its thread pool, so the files it reads never hold the event loop.
    @app.post("/api/desktop/notices/next")
    def api_next_desktop_notice(request: Request, body: NextNotice):
        from openprogram.interfaces.server.owner_auth import require_local_owner_request
        from openprogram.operations.self_update.control.projection import ProjectionAccessError
        message = "Only the App of the local owner on this computer is told."
        try:
            require_local_owner_request(request, message=message)
        except ProjectionAccessError:
            return JSONResponse({"error": message}, status_code=403)
        owner_notices.desktop_switch(body.notifications)

        async def answer():
            yield b" "  # The headers go out now: waiting is no slow reply.
            notice = await owner_notices.desktop.next(body.id, body.result)
            # A Worker that stops answers null, and the App waits before it asks again.
            yield json.dumps(None if owner_notices.desktop.closed else {"notice": notice}, ensure_ascii=False).encode()

        return StreamingResponse(answer(), media_type="application/json")
