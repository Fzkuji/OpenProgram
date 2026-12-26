"""Owner-authenticated document bytes and project-owned manual file history."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from openprogram.host._platform.language import said, tr
from openprogram.host.file_changes import follow
from openprogram.host._platform.filesystem import filesystem_path
from openprogram.state.files.text_encoding import UNKNOWN, as_utf8, fitting, for_powershell, holds_text, shown_text
from openprogram.state.store.document_history import (
    DocumentHistory, DocumentHistoryError, MAX_BYTES, resolve_document,
)

from .limited_callers import refuse_home_project, refuse_outside_projects

_WITHIN = [Depends(refuse_outside_projects)]
#: What the ONLYOFFICE editor tells about its selection: at most 2000 paragraphs and those around them.
MAX_SELECTION_BYTES = 4 * 1024 * 1024


def _error(exc: DocumentHistoryError) -> JSONResponse:
    status = {"CONFLICT": 409, "PAYLOAD_TOO_LARGE": 413, "NOT_FOUND": 404,
              "INVALID_REQUEST": 400, "NOT_STORABLE": 422, "NOT_IN_ENCODING": 422, "HISTORY_CORRUPT": 503,
              "PROJECT_LOCATION_UNAVAILABLE": 409, "RECOVERY_REQUIRED": 503}.get(exc.code, 500)
    return JSONResponse({"error": exc.code, "message": said(exc)}, status_code=status)


def _result(project_id: str, path: str, value: dict) -> JSONResponse:
    """The answer to a save. What shows the file or its folder is told of one that was made."""
    if value.get("ok"):
        from openprogram.interfaces.server.websocket_actions.files.metadata import files_written

        files_written(project_id, [path])
        return JSONResponse(value)
    return JSONResponse(value, status_code=409 if value.get("error_code") == "CONFLICT" else 503)


def _is_scoped(request: Request) -> bool:
    from openprogram.state.authority import SCOPED_SPEAKER_KINDS

    state = request.scope.get("state")
    authority = state.get("authority") if isinstance(state, dict) else None
    return isinstance(authority, dict) and authority.get("speaker_kind") in SCOPED_SPEAKER_KINDS


def _publish_for_person(project_id: str, path: str, content: bytes | str, **how: Any) -> dict:
    """Save what the owner wrote in the editor. A file that instructs the agent stays agreed to with it."""
    from openprogram.state.store.project import folder_trust

    with folder_trust.edited_by_person(resolve_document(project_id, path)[0]):
        return DocumentHistory().publish(project_id, path, content, **how)


def _files_write_refusal(request: Request) -> JSONResponse | None:
    """The 403 for a scoped caller (an API key, an OIDC, SAML or OAuth client, a mesh
    peer) whose scopes lack ``files:write``. Every other caller passes: the owner's
    own requests are not scoped."""
    from openprogram.state.authority import SCOPED_SPEAKER_KINDS, authority_has_scope

    state = request.scope.get("state")
    authority = state.get("authority") if isinstance(state, dict) else None
    if not isinstance(authority, dict) or authority.get("speaker_kind") not in SCOPED_SPEAKER_KINDS:
        return None
    if authority_has_scope(authority, "files:write"):
        return None
    return JSONResponse({"error": "FORBIDDEN", "message": tr("the files:write scope is required", "需要 files:write 权限")}, status_code=403)


def _baseline(value) -> str:
    if not isinstance(value, str) or (value != "absent" and not re.fullmatch(r"[a-f0-9]{64}", value)):
        raise DocumentHistoryError(tr("a valid baseline revision is required", "需要有效的基准版本"), "INVALID_REQUEST")
    return value


def _key(value) -> str:
    if not isinstance(value, str) or not value or len(value) > 128:
        raise DocumentHistoryError(tr("idempotency key is required", "需要幂等键"), "INVALID_REQUEST")
    return value


async def _raw_body(request: Request, maximum: int = MAX_BYTES) -> bytes:
    length = request.headers.get("content-length")
    if length and (not length.isdigit() or int(length) > maximum):
        raise DocumentHistoryError(tr("request body exceeds size limit", "请求内容超出大小限制"), "PAYLOAD_TOO_LARGE")
    chunks, total = [], 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > maximum:
            raise DocumentHistoryError(tr("request body exceeds size limit", "请求内容超出大小限制"), "PAYLOAD_TOO_LARGE")
        chunks.append(chunk)
    return b"".join(chunks)


def disk_version(target: Path) -> str:
    info = os.stat(filesystem_path(target))
    return f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}"


def _document(project_id: str, path: str) -> tuple[Path, str]:
    """The document's file, returned first to its place when an unfinished save left it moved aside."""
    target, relative = resolve_document(project_id, path)
    if not os.path.lexists(filesystem_path(target)):
        DocumentHistory().put_back(project_id, relative)
    return target, relative


def _on_its_machine(project_id: str, call: Callable[[Any], Any]) -> Any:
    """``call`` with the project whose folder is on another machine, or None when the folder is on this computer."""
    from openprogram.interfaces.server.websocket_actions.files import remote

    project = remote.target(project_id)
    if project is None:
        return None
    with remote.document_errors():
        return call(project)


def shown(raw: bytes, text: bool) -> tuple[bytes, dict[str, str]]:
    """The body of an answer and its headers. With ``text`` a file that holds text comes in UTF-8, and
    ``X-Document-Encoding`` names the encoding it has."""
    if not text or not holds_text(raw):
        return raw, {}
    content, encoding = shown_text(raw)
    return content.encode("utf-8", "replace"), {"X-Document-Encoding": encoding}


def _remote_content(remote, path: str, text: bool, read_as: str) -> Response:
    from openprogram.interfaces.server.websocket_actions.files.remote import content

    raw, version = content(remote, path)
    return _bytes_response(raw, path, version, text=text, read_as=read_as)


def _remote_save(project_id: str, path: str, content: bytes | str, baseline: str) -> dict | None:
    from openprogram.interfaces.server.websocket_actions.files.remote import replace

    return _on_its_machine(project_id, lambda remote: replace(remote, path, content, baseline))


def _in_utf8(project_id: str, path: str, text: str) -> bytes:
    """The file with ``text`` in UTF-8 (:func:`as_utf8`), made from the one that is there."""
    from openprogram.interfaces.server.websocket_actions.files.remote import content

    try:
        there = _on_its_machine(project_id, lambda remote: content(remote, path)[0])
        if there is not None:
            return as_utf8(text, there).encode("utf-8")
        target, _ = _document(project_id, path)
        return for_powershell(target, as_utf8(text, DocumentHistory._read_bounded(target)[0])).encode("utf-8")
    except DocumentHistoryError as exc:
        if exc.code != "NOT_FOUND":
            raise
        return text.encode("utf-8")  # The save compares the baseline, and says that the file changed.


def _bytes_response(raw: bytes, relative: str, version: str, *, text: bool = False, read_as: str = "",
                    **headers: str) -> Response:
    body, encoding = shown(raw, text)
    if encoding.get("X-Document-Encoding") == UNKNOWN:
        fits = fitting(raw)
        encoding["X-Document-Fits"] = ",".join(fits)
        body = fits[read_as].encode("utf-8") if read_as in fits else body
    return Response(body, media_type="application/octet-stream", headers={
        "X-Document-Path": quote(relative, safe="/"), "X-Document-Version": version,
        "X-Document-Revision": hashlib.sha256(raw).hexdigest(), **headers, **encoding,
        "Content-Disposition": "inline; filename*=UTF-8''" + quote(relative.rsplit("/", 1)[-1], safe=""),
        "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox",
        "Cache-Control": "no-store",
    })


def _current_content(project_id: str, path: str, text: bool, read_as: str) -> Response:
    there = _on_its_machine(project_id, lambda remote: _remote_content(remote, path, text, read_as))
    if there is not None:
        return there
    target, relative = _document(project_id, path)
    before = disk_version(target)
    raw, mode = DocumentHistory._read_bounded(target)
    version = before if before == disk_version(target) else ""
    return _bytes_response(raw, relative, version, text=text, read_as=read_as, **{"X-Document-Mode": str(mode)})


def register(app):
    router = APIRouter()

    @router.get("/api/documents/content", dependencies=_WITHIN)
    async def get_content(project_id: str, path: str, text: bool = False, encoding: str = ""):
        """The bytes of the file, or with ``text`` its text (:func:`shown`). The revision is always that of the file.

        When the encoding of a text is not known, ``X-Document-Fits`` lists those it may be read in, and
        ``encoding`` names the one of them to read it in."""
        try:
            return await asyncio.to_thread(_current_content, project_id, path, text, encoding)
        except DocumentHistoryError as exc:
            return _error(exc)
        except FileNotFoundError:
            return _error(DocumentHistoryError(tr("document not found", "没有这个文档"), "NOT_FOUND"))

    @router.get("/api/documents/stat", dependencies=_WITHIN)
    async def get_stat(path: str, project_id: str = "", session_id: str = ""):
        def metadata():
            if project_id:
                from openprogram.interfaces.server.websocket_actions.files.remote import relative, version

                there = _on_its_machine(project_id, lambda remote: {
                    "version": version(remote, path), "watch": remote.key(relative(path)[0])})
                if there is not None:
                    return there
                target, _ = _document(project_id, path)
            else:
                from openprogram.state import attachments
                target = attachments.resolve_session_attachment(
                    path, session_id or None, attachments.readable_roots(session_id or None),
                    allow_missing=True,
                )
                if target is None:
                    raise HTTPException(status_code=403, detail=tr("path not allowed", "不允许访问这个路径"))
            if not os.path.isfile(filesystem_path(target)):
                raise HTTPException(status_code=404, detail=tr("not a file", "不是文件"))
            # From now on a change to the file is told under this key, instead of the window asking again.
            watch = follow(target)
            return {"version": disk_version(target), "watch": watch}
        try:
            return JSONResponse(await asyncio.to_thread(metadata), headers={"Cache-Control": "no-store"})
        except DocumentHistoryError as exc:
            return _error(exc)
        except OSError:
            raise HTTPException(status_code=404, detail=tr("file metadata unavailable", "无法读取文件的元数据"))

    @router.put("/api/documents/content", dependencies=_WITHIN)
    async def put_content(request: Request, project_id: str, path: str):
        if (refusal := _files_write_refusal(request)) is not None:
            return refusal
        try:
            baseline = _baseline(request.headers.get("x-baseline-revision"))
            key = _key(request.headers.get("idempotency-key"))
            content: bytes | str = await _raw_body(request)
            text_form = request.headers.get("x-document-text")
            if text_form in ("true", "utf-8"):
                # A whole new text from an editor of the page: the file keeps its own form, or goes into UTF-8.
                try:
                    content = content.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise DocumentHistoryError(tr("the text is not UTF-8", "文本不是 UTF-8 编码"), "INVALID_REQUEST") from exc
                if text_form == "utf-8":
                    content = await asyncio.to_thread(_in_utf8, project_id, path, content)
            there = await asyncio.to_thread(_remote_save, project_id, path, content, baseline)
            if there is not None:
                return await asyncio.to_thread(_result, project_id, path, there)
            publish = DocumentHistory().publish if _is_scoped(request) else _publish_for_person
            result = await asyncio.to_thread(publish, project_id, path, content,
                editor_id=request.headers.get("x-editor-id", "manual"),
                baseline_revision=baseline, idempotency_key=key,
                close=request.headers.get("x-history-close") == "true")
            return await asyncio.to_thread(_result, project_id, path, result)
        except DocumentHistoryError as exc:
            return _error(exc)
        except (OSError, RuntimeError, ValueError):
            return _error(DocumentHistoryError(tr("document publication could not be confirmed", "无法确认文档是否已写入"), "RECOVERY_REQUIRED"))

    @router.get("/api/documents/history", dependencies=_WITHIN)
    async def get_history(project_id: str, path: str, limit: int = 50, cursor: str = "0"):
        try:
            # Versions are kept of the files on this computer only.
            if await asyncio.to_thread(_on_its_machine, project_id, lambda _remote: True):
                return JSONResponse({"entries": [], "next_cursor": None})
            return JSONResponse(await asyncio.to_thread(DocumentHistory().list, project_id, path, limit=limit, cursor=cursor))
        except DocumentHistoryError as exc:
            return _error(exc)

    @router.get("/api/documents/history/content", dependencies=_WITHIN)
    async def get_history_content(project_id: str, path: str, version: str, side: str = "after", text: bool = False):
        try:
            raw = await asyncio.to_thread(DocumentHistory().content, project_id, path, version, side)
            body, encoding = await asyncio.to_thread(shown, raw, text)
            return Response(body, media_type="application/octet-stream", headers={
                "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox",
                "Cache-Control": "no-store", "X-Document-Revision": hashlib.sha256(raw).hexdigest(), **encoding})
        except DocumentHistoryError as exc:
            return _error(exc)

    @router.post("/api/documents/history/restore")
    async def restore(request: Request):
        if (refusal := _files_write_refusal(request)) is not None:
            return refusal
        try:
            import json
            payload = json.loads(await _raw_body(request, 16 * 1024))
            if not isinstance(payload, dict):
                raise ValueError("object required")
            await asyncio.to_thread(refuse_home_project, request, payload.get("project_id"))
            result = await asyncio.to_thread(DocumentHistory().restore,
                payload.get("project_id"), payload.get("path"), payload.get("version"),
                side=payload.get("side", "after"), baseline_revision=_baseline(payload.get("baseline_revision")),
                idempotency_key=_key(payload.get("idempotency_key")), editor_id=payload.get("editor_id", "manual"))
            return await asyncio.to_thread(_result, payload["project_id"], payload["path"], result)
        except DocumentHistoryError as exc:
            return _error(exc)
        except (ValueError, TypeError, AttributeError):
            return _error(DocumentHistoryError(tr("invalid restore request", "恢复请求无效"), "INVALID_REQUEST"))
        except (OSError, RuntimeError):
            return _error(DocumentHistoryError(tr("document restore could not be confirmed", "无法确认文档是否已恢复"), "RECOVERY_REQUIRED"))

    @router.get("/api/documents/office-preview", dependencies=_WITHIN)
    async def get_office_preview(path: str, project_id: str = "", session_id: str = "", looks: bool = False):
        def load_preview():
            from .office_fallback import extract_office_preview
            return extract_office_preview(_office_source(project_id, path, session_id), path, looks=looks)
        return await _office_preview(load_preview)

    def _office_source(project_id: str, path: str, session_id: str) -> Path | bytes:
        """The file of a document, or its bytes when it is on another machine."""
        if project_id:
            from openprogram.interfaces.server.websocket_actions.files.remote import content
            there = _on_its_machine(project_id, lambda remote: content(remote, path)[0])
            return there if there is not None else resolve_document(project_id, path)[0]
        from openprogram.state import attachments
        target = attachments.resolve_session_attachment(
            path, session_id or None, attachments.readable_roots(session_id or None),
            allow_missing=True,
        )
        if target is None:
            raise HTTPException(status_code=403, detail=tr("path not allowed", "不允许访问这个路径"))
        return target

    @router.post("/api/documents/office-place", dependencies=_WITHIN)
    async def post_office_place(request: Request, path: str, project_id: str = "", session_id: str = ""):
        """The places of the file that the selection sent, one of the ONLYOFFICE editor, may be. Changes nothing."""
        try:
            selection = json.loads(await _raw_body(request, MAX_SELECTION_BYTES))
            if not isinstance(selection, dict):
                raise ValueError("a selection is an object")
        except DocumentHistoryError as exc:
            return _error(exc)
        except ValueError:
            return _error(DocumentHistoryError(tr("invalid selection", "选区无效"), "INVALID_REQUEST"))

        def look_up():
            from .office_fallback import find_office_place
            return find_office_place(_office_source(project_id, path, session_id), path, selection)
        return await _office_preview(look_up)

    @router.post("/api/documents/office-preview")
    async def post_office_preview(request: Request, path: str, looks: bool = False):
        """The preview of the bytes sent: an earlier version of a file, which no path names."""
        try:
            raw = await _raw_body(request)
        except DocumentHistoryError as exc:
            return _error(exc)

        def load_preview():
            from .office_fallback import extract_office_preview
            return extract_office_preview(raw, path, looks=looks)
        return await _office_preview(load_preview)

    async def _office_preview(load_preview: Callable[[], dict]):
        try:
            return JSONResponse(await asyncio.to_thread(load_preview), headers={"Cache-Control": "no-store"})
        except DocumentHistoryError as exc:
            return _error(exc)
        except Exception as exc:
            from .office_fallback import OfficeFallbackError
            if isinstance(exc, OfficeFallbackError):
                return JSONResponse({"error": said(exc), "code": exc.code}, status_code=exc.status_code)
            raise

    app.include_router(router)
