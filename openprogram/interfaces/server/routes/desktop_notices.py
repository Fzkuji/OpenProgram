"""Where the desktop App hears what the owner is to be told, and where local owner tools submit desktop notices.

  POST /api/desktop/notices/next   {id, result, notifications} → {notice}: the next notice for the App, or null after
                                   POLL_SECONDS. ``id`` and ``result`` say what it did with the one before: "shown",
                                   "away" (nobody is at the computer, and the notice said that ``phones`` can take it)
                                   or "off". ``notifications`` is the App's switch
  POST /api/desktop/notices        {title, body, kind, key, session_id, urgent, allow_script_fallback} → {ok, key,
                                   desktop_connected}: submit a local-owner notice through ``owner_notices.tell(...)``
                                   so the running OpenProgram desktop App displays it natively without spawning Script
                                   Editor.

A notice is {id, title, body, session_id, urgent, phones}, its title and body as {en, zh}. The App's main process asks
again at once, so it hears of a notice with every window closed. ``owner_notices.py`` decides what is told and where it
goes when the App does not answer.
"""
from __future__ import annotations

import json
import uuid
from typing import Literal

from fastapi import Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from openprogram.host._platform.language import Both
from openprogram.interfaces.server import owner_notices


class NextNotice(BaseModel):
    id: str = ""
    result: Literal["", "shown", "away", "off"] = ""
    notifications: bool = True


class LocalizedText(BaseModel):
    en: str = ""
    zh: str = ""


class DesktopNotice(BaseModel):
    title: str | LocalizedText = ""
    body: str | LocalizedText
    kind: Literal["attention", "replies", "failures", "report", "reminder"] = "report"
    key: str = ""
    session_id: str = ""
    urgent: bool = True
    allow_script_fallback: bool = False


def _to_notice_text(value: str | LocalizedText) -> str:
    if isinstance(value, LocalizedText):
        en = value.en.strip()
        zh = value.zh.strip()
        return Both(en or zh, zh or en) if (en or zh) else ""
    return value.strip()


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

    @app.post("/api/desktop/notices")
    def api_post_desktop_notice(request: Request, body: DesktopNotice):
        from openprogram.interfaces.server.owner_auth import require_local_owner_request
        from openprogram.operations.self_update.control.projection import ProjectionAccessError
        message = "Only the local owner on this computer may post desktop notices."
        try:
            require_local_owner_request(request, message=message)
        except ProjectionAccessError:
            return JSONResponse({"error": message}, status_code=403)
        text_body = _to_notice_text(body.body)
        if not text_body:
            return JSONResponse({"error": "Notice body is required."}, status_code=400)
        text_title = _to_notice_text(body.title)
        key = body.key.strip() or f"desktop-notice:{uuid.uuid4().hex}"
        owner_notices.tell(
            body.kind,
            key,
            text_body,
            title=text_title,
            session_id=body.session_id.strip(),
            urgent=body.urgent,
            allow_script_fallback=body.allow_script_fallback,
            allow_phones=False,
        )
        return JSONResponse(
            {"ok": True, "key": key, "desktop_connected": owner_notices.desktop.connected},
            headers={"Cache-Control": "no-store"},
        )
