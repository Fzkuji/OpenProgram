"""Session export download endpoint.

``GET /api/sessions/{session_id}/export?format=md|html|pdf`` returns the
rendered session as an attachment; ``language=zh`` gives the page Chinese
labels. The rendering (DAG walk, tool-call grouping, secret scrubbing) all
lives in ``openprogram.state.store.session.reading.export`` — this module only
maps it onto a download response. A PDF is the HTML page printed by an
installed browser (``openprogram.host.resources.page_pdf``); without one the
answer is 409 ``no_browser``, and ``opened=1`` gives the page with everything
unfolded for the client to print.

Auth needs nothing here: ``OwnerAuthMiddleware`` guards every route that
is not on the public allowlist in ``owner_auth.py``.
"""
from __future__ import annotations

import asyncio
import re
from urllib.parse import quote

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response

from openprogram.host._platform.language import tr
from openprogram.interfaces.server.rbac import authorize_session_request, limited_access

_MEDIA_TYPES = {
    "md": "text/markdown; charset=utf-8",
    "html": "text/html; charset=utf-8",
    "pdf": "application/pdf",
}

# Session ids are generated (``local_abc123def0``), but the value arrives
# from the client and lands in a Content-Disposition filename, so keep it
# to the generated shape rather than trusting it.
_SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def _printed(page: str) -> tuple[bytes, JSONResponse | None]:
    from openprogram.host.resources import page_pdf

    try:
        return page_pdf.print_pdf(page), None
    except page_pdf.NoBrowser as exc:
        return b"", JSONResponse({
            "error": str(exc), "code": "no_browser",
            "message_zh": "生成 PDF 需要 Chrome、Edge 或 Chromium，这台电脑上都没有安装。请导出 HTML，用浏览器打开后选择“打印”，再另存为 PDF。"}, status_code=409)
    except (OSError, RuntimeError) as exc:
        return b"", JSONResponse({
            "error": str(exc), "code": "pdf_failed",
            "message_zh": "浏览器未能生成 PDF。请导出 HTML，用浏览器打开后选择“打印”，再另存为 PDF。"}, status_code=500)


def register(app):
    @app.get("/api/sessions/{session_id}/export")
    async def export_session_file(session_id: str, request: Request, format: str = "md", language: str = "en",
                                  opened: bool = False):
        _, auth_err = await asyncio.to_thread(authorize_session_request, request, session_id, "chat:read")
        if auth_err is not None:
            return auth_err
        from openprogram.runtime.context.session_database import default_db
        from openprogram.state.store.session.reading.export import export_name, export_session, no_files

        if not _SAFE_ID.match(session_id):
            raise HTTPException(status_code=400, detail=tr("invalid session id", "对话 ID 无效"))
        if format not in _MEDIA_TYPES:
            raise HTTPException(
                status_code=400,
                detail=f"format must be one of {', '.join(_MEDIA_TYPES)}")

        from openprogram.state.store.session.conversation_work import run_for_conversation

        def render() -> tuple[str, str] | None:
            from openprogram.operations.sharing.conversation_files import EmbeddedPictures

            # Read under the conversation's lock: in its lane, off the loop.
            db = default_db()
            row = db.get_session(session_id)
            if row is None or row.get("private"):
                return None
            # A message can name any picture of this computer: only its owner gets them.
            pictures = no_files if limited_access(request.scope) else EmbeddedPictures(session_id)
            return export_name(session_id, store=db), export_session(
                session_id, "html" if format == "pdf" else format, store=db, language=language,
                opened=opened or format == "pdf", file_address=pictures)

        rendered = await run_for_conversation(session_id, render)
        if rendered is None:
            raise HTTPException(status_code=404, detail=tr("session not found", "没有这个对话"))
        name, document = rendered
        if format == "pdf":
            document, refused = await asyncio.to_thread(_printed, document)
            if refused is not None:
                return refused
        filename, titled = f"{session_id}.{format}", quote(f"{name}.{format}", safe="")
        return Response(
            content=document,
            media_type=_MEDIA_TYPES[format],
            headers={
                "Content-Disposition": f"attachment; filename=\"{filename}\"; filename*=UTF-8''{titled}",
                "X-Content-Type-Options": "nosniff",
            },
        )
