"""Project file search + read endpoints — backs the composer's @file mention.

The endpoints:

* ``GET /api/file-search?q=...&root=...&limit=...`` — the files and
  folders under ``root`` (defaults to the running worker's cwd) whose name
  or path holds the needle, case-insensitively. The files are those the
  ``glob`` tool lists (``state.files.search_scope``). The web composer and
  the terminal interface both ask here. With ``session_id`` (and, for a
  chat not created yet, ``project_id``) instead of ``root`` it searches
  the chat's working directory, the folder its agent runs in. A
  ``q`` of ``name/partial`` searches the directory reference ``name``
  instead, and the references whose name matches a plain ``q`` lead
  the results as folders (``state.directory_references``); both are marked
  ``reference``, since their paths do not lead on from ``root``.
  ``incomplete`` names what kept files out of the answer (``_Listing``), and
  ``detail`` says more where a machine did.

* ``GET /api/file-read?path=...&root=...`` — read a single file as text.
  Used by the web composer to expand ``@path`` tokens into the outgoing
  message body, and by the chat's attachment viewer (which passes an
  ABSOLUTE ``path`` instead of a root-relative one). Limits payload size
  + blocks reads outside ``root`` so random users with a webui port open
  can't exfiltrate /etc/passwd.

* ``GET /api/file-page?path=...`` — an HTML file as a sandboxed page
  (scripts on, opaque origin) for the chat card's thumbnail.

* ``POST /api/file-reveal?path=...`` — select that absolute path in the
  worker machine's file manager (same root check as file-raw).

* ``POST /api/folder-open?path=...`` — open an absolute directory path in
  the worker machine's file manager window (same root check as file-raw;
  refuses non-directories).

* ``GET /api/file-paths?path=...&path=...`` — which of a reply's
  path-looking strings name a file or folder the chat can open (stat only).

* ``GET /api/file-raw?path=...`` — the BYTES behind an absolute path, so
  the chat can render an attachment the user or the agent sent. The
  files panel's ``/files/raw`` deliberately refuses absolute paths (it
  is scoped to one project id); rather than weaken that invariant, this
  is a second route with its own contract — an absolute path checked
  against ``attachments.readable_roots()``.

* ``POST /api/files/opened`` — the user opened a file outside every
  project from the Explorer menu: that one file becomes readable.

All others are read-only and scoped. An explicit ``root`` is only accepted when
it falls under an allowed root (the project root or a session workdir) —
see ``_resolve_root`` — so the containment check isn't defeated by simply
asking for ``root=/etc``.
"""
from __future__ import annotations

import asyncio
import heapq
import logging
import mimetypes
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

from fastapi import Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from openprogram.host._platform.filesystem import drive_path, filesystem_path, renamed_by_windows
from openprogram.host._platform.language import tr
from openprogram.state import attachments as _attach

from .limited_callers import folders_within, refuse_outside_projects

_log = logging.getLogger(__name__)


# Hard upper bound on a single file-read so a paste of a giant generated
# file doesn't blow the LLM context (and the WS frame).
_READ_MAX_BYTES = 256_000

# A listing serves the letters typed meanwhile; one that took too long longer.
_LISTING_KEPT_SECONDS = 3.0
_SLOW_LISTING_KEPT_SECONDS = 60.0
_LISTINGS_KEPT = 4
# How long an @-mention waits for the names of a folder.
_LIST_SECONDS = 15.0

# Paths one ``/api/file-paths`` request may ask about: a reply's links and
# code spans, deduplicated by the client.
_PATHS_MAX = 64

# Canonical MIME types for common inline media formats so ``/api/file-raw``
# serves playable ``video/*``, ``audio/*``, and ``image/*`` headers even when
# the host OS MIME registry omits or returns legacy aliases (e.g. audio/mp4a-latm).
_MEDIA_MIME_TYPES: dict[str, str] = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".m4v": "video/mp4",
    ".ogv": "video/ogg",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".aac": "audio/aac",
    ".webp": "image/webp",
    ".avif": "image/avif",
}


def _media_type(target: Path) -> str | None:
    return _MEDIA_MIME_TYPES.get(target.suffix.lower()) or mimetypes.guess_type(str(target))[0]


def register(app) -> None:
    @app.get("/api/file-search")
    async def file_search(
        request: Request,
        q: str = "",
        root: str | None = None,
        limit: int = 12,
        max_scan: int = 200_000,
        session_id: str = "",
        project_id: str = "",
    ):
        """Return up to ``limit`` paths matching ``q`` under ``root``, or
        under the chat's working directory. A limited caller searches the
        folder of a project or of the chat, and no reference."""
        within = await asyncio.to_thread(folders_within, request, session_id)
        # A chat whose project folder is on another machine searches there.
        if not root:
            remote = await asyncio.to_thread(_remote_project, session_id, project_id)
            if remote is not None:
                return JSONResponse(content=await asyncio.to_thread(
                    _remote_matches, remote, q, int(limit), int(max_scan)))
        # Only finding the folder needs the conversation's lane; the walk
        # itself runs outside it, so typing an @-mention never queues a
        # Send or Stop of this chat behind a slow folder.
        # ``name/partial`` searches inside the reference ``name``.
        inside = None if root or within is not None else await asyncio.to_thread(_reference_matches, q, int(limit), int(max_scan))
        if inside is not None:
            return JSONResponse(content=inside)
        cwd = await _off_loop(session_id, lambda: _resolve_root(root, session_id, project_id, within))
        found = await asyncio.to_thread(_matches, cwd, q, int(limit), int(max_scan))
        if not root and within is None:
            # The references whose name matches come first, as folders.
            found["matches"] = (_reference_names(q) + found["matches"])[:int(limit)]
        return JSONResponse(content=found)

    @app.get("/api/file-read", dependencies=[Depends(refuse_outside_projects)])
    def file_read(path: str, root: str | None = None,
                        session_id: str = ""):
        """Read a single file as text.

        Two calling conventions: root-relative (the composer's ``@``
        expansion — refuses paths that escape ``root`` via ``..`` or
        symlinks resolving outside), or an absolute path checked against
        the attachment roots (the chat's attachment viewer).
        """
        if os.path.isabs(os.path.expanduser(path)):  # noqa: ASYNC240 - path arithmetic, no I/O
            target = _attach.resolve_session_attachment(
                path, session_id or None,
                _attach.readable_roots(session_id or None),
                allow_missing=True,
            )
            if target is None:
                raise HTTPException(status_code=403, detail=tr("path not allowed", "不允许访问这个路径"))
            rel = str(target)
        else:
            cwd = _resolve_root(root)
            _refuse_changed_name(path)
            target = (cwd / path).resolve()
            try:
                # Path.is_relative_to is 3.9+; we're on 3.12. Catch typing
                # quirks where ``target`` is on a different drive on Win32.
                if not target.is_relative_to(cwd):
                    raise HTTPException(status_code=400,
                                        detail=tr("path escapes root", "路径超出了根目录"))
            except ValueError:
                raise HTTPException(status_code=400, detail=tr("path escapes root", "路径超出了根目录"))
            rel = target.relative_to(cwd).as_posix()
        if not target.is_file():
            raise HTTPException(status_code=404, detail=tr("not a file", "不是文件"))
        try:
            size = target.stat().st_size
        except OSError as e:
            raise HTTPException(status_code=500, detail=str(e))
        truncated = False
        try:
            with target.open("rb") as f:
                raw = f.read(_READ_MAX_BYTES + 1)
        except OSError as e:
            raise HTTPException(status_code=500, detail=str(e))
        if len(raw) > _READ_MAX_BYTES:
            raw = raw[:_READ_MAX_BYTES]
            truncated = True
        # The viewer needs to tell "text with odd bytes" from "not text at
        # all", so report it rather than showing a wall of U+FFFD.
        from openprogram.state.files.text_encoding import holds_text, shown_text

        binary = not holds_text(raw)
        text = raw.decode("utf-8", errors="replace") if binary else shown_text(raw)[0]
        return JSONResponse(content={
            "path": rel,
            "size": size,
            "truncated": truncated,
            "binary": binary,
            "content": text,
        })

    @app.get("/api/file-raw", dependencies=[Depends(refuse_outside_projects)])
    def file_raw(request: Request, path: str, session_id: str = "", text: bool = False):
        """Raw bytes of an absolute path inside the attachment roots.

        Response headers mirror ``/files/raw``: untrusted bytes, so
        nosniff + a CSP sandbox everywhere, with the same PDF carve-out
        (a sandboxed response blocks the browser's built-in PDF viewer,
        and that viewer renders in its own process, not the page DOM).

        With ``text`` a file that holds text comes in UTF-8, and
        ``X-Document-Encoding`` names the encoding it has.
        """
        target = _attach.resolve_session_attachment(
            path, session_id or None,
            _attach.readable_roots(session_id or None),
            allow_missing=True,
        )
        if target is None:
            raise HTTPException(status_code=403, detail=tr("path not allowed", "不允许访问这个路径"))
        if not target.is_file():
            raise HTTPException(status_code=404, detail=tr("not a file", "不是文件"))
        from .documents import _etag_matches, disk_version
        version = disk_version(target)
        etag = f'"{version}:t"' if (version and text) else (f'"{version}"' if version else "")
        headers = {"X-Content-Type-Options": "nosniff",
                   "Content-Security-Policy": "sandbox",
                   "Cache-Control": "no-store", "X-Document-Version": version,
                   "Accept-Ranges": "bytes"}
        if etag:
            headers["ETag"] = etag
            if _etag_matches(request.headers.get("if-none-match", ""), etag):
                return Response(status_code=304, headers=headers)
        from openprogram.state.store.document_history import MAX_BYTES
        if text and target.stat().st_size <= MAX_BYTES:
            from .documents import shown
            body, encoding = shown(target.read_bytes(), text)
            return Response(body, media_type="application/octet-stream", headers={**headers, **encoding})
        guessed = _media_type(target)
        # Images, video and audio are shown inline in chat replies; their
        # real type lets <video>/<audio> play them, and Range requests let
        # the player seek without reading the whole file.
        if guessed and guessed.split("/")[0] in {"image", "video", "audio"}:
            return FileResponse(target, media_type=guessed, headers=headers)
        if guessed == "application/pdf":
            return FileResponse(target, media_type=guessed,
                                headers={key: value for key, value in headers.items() if key != "Content-Security-Policy"})
        return FileResponse(target, media_type="application/octet-stream",
                            filename=target.name, headers=headers)

    @app.get("/api/file-page", dependencies=[Depends(refuse_outside_projects)])
    def file_page(path: str, session_id: str = "", project_id: str = ""):
        """An HTML file as a page for the chat card's thumbnail frame or web preview.

        ``/api/file-raw`` serves HTML as an inert download, and a
        ``srcdoc`` frame inherits the app's ``script-src 'self'``, so a
        page drawn by its own scripts would show blank. Here the response
        carries ``sandbox allow-scripts`` without ``allow-same-origin``:
        the page runs with an opaque origin, so it cannot read the app's
        storage, and the owner check refuses its ``Origin: null``
        requests. Only .html / .htm files are served this way.
        """
        headers = {
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox allow-scripts",
            "Referrer-Policy": "no-referrer",
            "Cache-Control": "no-store",
        }
        remote = _remote_project("", project_id) if project_id else None
        if remote is not None and path.lower().endswith((".html", ".htm")):
            from openprogram.interfaces.server.websocket_actions.files.remote import content
            try:
                return Response(content(remote, path)[0], media_type="text/html", headers=headers)
            except (OSError, ConnectionError) as e:
                raise HTTPException(status_code=404, detail=str(e) or tr("not a file", "不是文件"))
        if project_id:
            from openprogram.interfaces.server.websocket_actions.files import _resolve
            resolved, error = _resolve(project_id, path)
            if resolved is None:
                raise HTTPException(
                    status_code=403 if error.code == "INVALID_REQUEST" else 404,
                    detail=error or "not found",
                )
            target = Path(filesystem_path(resolved))
        else:
            target = _attach.resolve_session_attachment(
                path, session_id or None,
                _attach.readable_roots(session_id or None),
                allow_missing=True,
            )
            if target is None:
                raise HTTPException(status_code=403, detail=tr("path not allowed", "不允许访问这个路径"))
        if not target.is_file():
            raise HTTPException(status_code=404, detail=tr("not a file", "不是文件"))
        if target.suffix.lower() not in {".html", ".htm"}:
            raise HTTPException(status_code=415, detail=tr("not an HTML file", "不是 HTML 文件"))
        return FileResponse(target, media_type="text/html", headers=headers)

    @app.post("/api/file-reveal", dependencies=[Depends(refuse_outside_projects)])
    def file_reveal(path: str, session_id: str = ""):
        """Select an absolute path inside the attachment roots in the
        worker machine's file manager — the chat file card's "Reveal in
        Finder". Same root check as ``/api/file-raw``; it only shows the
        file, never opens or runs it."""
        target = _attach.resolve_session_attachment(
            path, session_id or None,
            _attach.readable_roots(session_id or None),
            allow_missing=True,
        )
        if target is None:
            raise HTTPException(status_code=403, detail=tr("path not allowed", "不允许访问这个路径"))
        if not target.exists():
            raise HTTPException(status_code=404, detail="not found")
        from openprogram.interfaces.server.websocket_actions.files.mutations import reveal_in_file_manager
        from openprogram.interfaces.server.websocket_actions.files.reasons import in_reader_language
        result = reveal_in_file_manager(str(target))
        if result.get("error"):
            raise HTTPException(status_code=500, detail=in_reader_language(result["error"]))
        return JSONResponse(content={"ok": True})

    @app.post("/api/folder-open", dependencies=[Depends(refuse_outside_projects)])
    def folder_open(path: str, session_id: str = ""):
        """Open an absolute directory inside the attachment roots in a
        window of the worker machine's file manager. Same root check as
        ``/api/file-raw``; refuses regular files and missing paths."""
        target = _attach.resolve_session_attachment(
            path, session_id or None,
            _attach.readable_roots(session_id or None),
            allow_missing=True,
        )
        if target is None:
            raise HTTPException(status_code=403, detail=tr("path not allowed", "不允许访问这个路径"))
        if not target.is_dir():
            raise HTTPException(status_code=404, detail=tr("not a folder", "不是文件夹"))
        from openprogram.interfaces.server.websocket_actions.files.mutations import open_folder_in_file_manager
        from openprogram.interfaces.server.websocket_actions.files.reasons import in_reader_language
        result = open_folder_in_file_manager(str(target))
        if result.get("error"):
            raise HTTPException(status_code=500, detail=in_reader_language(result["error"]))
        return JSONResponse(content={"ok": True})

    @app.get("/api/file-paths")
    async def file_paths(request: Request, path: list[str] = Query(default=[]), session_id: str = ""):
        """Which of these paths name a file or folder the chat can open, and where.

        Backs the clickable file and folder paths in a reply: the client
        sends every path-looking string of a reply in one request and links
        only the ones that come back. An absolute or ``~`` path is checked
        against the same roots as ``/api/file-raw``; a relative one is
        first joined to the chat's working directory. Stat only, never
        reads bytes; ``files`` maps regular files and ``folders`` maps
        directories, answering ``null`` in both for a path that is missing
        or outside every root, so the response never says which of those it
        was. For a limited caller that is also so for one outside the
        projects and the chat it names.
        """
        asked = list(dict.fromkeys(p for p in path if p))[:_PATHS_MAX]
        files, folders = await _off_loop(session_id, lambda: _existing_paths(
            asked, session_id, folders_within(request, session_id)))
        return JSONResponse(content={"files": files, "folders": folders},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/files/opened")
    def file_opened(request: Request, body: dict):
        """Let the App show a file the user opened from outside every project.

        Only that file becomes readable (``state.opened_files``); its folder
        does not become a project.
        """
        from openprogram.interfaces.server.routes.execution.lifecycle import _actor_and_session
        from openprogram.state import opened_files
        from openprogram.state.authority import SCOPED_SPEAKER_KINDS

        actor, bound = _actor_and_session(request)
        # It widens what this computer shows, which only its owner decides.
        if bound is not None or (actor or {}).get("speaker_kind") in SCOPED_SPEAKER_KINDS:
            raise HTTPException(status_code=403, detail="forbidden")
        path = body.get("path")
        kept = opened_files.remember(path) if isinstance(path, str) else None
        if kept is None:
            raise HTTPException(status_code=404, detail=tr("not a file", "不是文件"))
        return JSONResponse(content={"path": str(kept)})

    @app.get("/api/file-resolve")
    async def file_resolve(request: Request, path: str, root: str | None = None,
                           session_id: str = "", project_id: str = ""):
        """Resolve a (possibly root-relative) path to an ABSOLUTE path +
        size, WITHOUT reading the content.

        Backs the composer's ``@``-mention path-reference: an attachment
        is delivered to the agent as a path it reads on demand (never
        inlined into the prompt). The agent's cwd is the session
        workdir, not the search root, so the mention must carry an
        absolute path. Escape-checked exactly like ``/api/file-read`` so
        a webui port can't be used to stat arbitrary files outside root.
        A ``session_id`` / ``project_id`` resolves the path in that chat's
        working directory, as ``/api/file-search`` found it. A limited
        caller gets 403 for a path outside the projects and that chat,
        whether something is there or not.
        """
        def resolve() -> dict:
            from openprogram.state import opened_files

            _refuse_changed_name(path)
            within = folders_within(request, session_id)
            referenced = None if root or within is not None else _reference_file(path)
            if referenced is not None:
                return referenced
            remote = None if root else _remote_project(session_id, project_id)
            if remote is not None:
                return _remote_file(remote, path)
            cwd = _resolve_root(root, session_id, project_id, within)
            target = (cwd / drive_path(path)).resolve()
            _refuse_beyond(target, within)
            try:
                if not target.is_relative_to(cwd) and target not in opened_files.readable():
                    raise HTTPException(status_code=400,
                                        detail=tr("path escapes root", "路径超出了根目录"))
            except ValueError:
                raise HTTPException(status_code=400, detail=tr("path escapes root", "路径超出了根目录"))
            if not target.is_file():
                raise HTTPException(status_code=404, detail=tr("not a file", "不是文件"))
            try:
                size = target.stat().st_size
            except OSError as e:
                raise HTTPException(status_code=500, detail=str(e))
            return {"path": str(target), "size": size}

        return JSONResponse(content=await _off_loop(session_id, resolve))

    @app.get("/api/symbol-search")
    async def symbol_search(
        request: Request,
        q: str = "",
        root: str | None = None,
        kind: str | None = None,
        limit: int = 12,
        session_id: str = "",
        project_id: str = "",
    ):
        """Read-only symbol autocomplete for ``@symbol:`` mentions.

        Runs off the event loop, enforces workspace root containment and sandbox
        read policy, and never blocks on cold repositories (schedules warmup
        and returns empty gracefully).
        """
        within = await asyncio.to_thread(folders_within, request, session_id)
        if not root:
            remote = await asyncio.to_thread(_remote_project, session_id, project_id)
            if remote is not None:
                return JSONResponse(content={
                    "root": remote.root,
                    "symbols": [],
                    "warm": False,
                    "warming": False,
                })
        cwd = await _off_loop(session_id, lambda: _resolve_root(root, session_id, project_id, within))

        def _search() -> dict[str, Any]:
            from openprogram.runtime.conversation.rich_mentions import search_symbol_mentions

            return search_symbol_mentions(
                cwd,
                q,
                kind=(kind or "").strip() or None,
                limit=int(limit),
            )

        return JSONResponse(content=await asyncio.to_thread(_search))

    @app.get("/api/git-mentions")
    async def git_mentions(
        request: Request,
        q: str = "",
        root: str | None = None,
        limit: int = 12,
        session_id: str = "",
        project_id: str = "",
    ):
        """Read-only git context autocomplete for ``@diff`` / ``@staged`` / ``@git:`` mentions."""
        within = await asyncio.to_thread(folders_within, request, session_id)
        if not root:
            remote = await asyncio.to_thread(_remote_project, session_id, project_id)
            if remote is not None:
                return JSONResponse(content={"root": remote.root, "is_git": False, "items": []})
        cwd = await _off_loop(session_id, lambda: _resolve_root(root, session_id, project_id, within))

        def _list_git() -> dict[str, Any]:
            from openprogram.runtime.conversation.rich_mentions import list_git_mentions

            return list_git_mentions(cwd, q, limit=int(limit))

        return JSONResponse(content=await asyncio.to_thread(_list_git))

    @app.get("/api/agent-mentions")
    async def agent_mentions(
        q: str = "",
        limit: int = 12,
    ):
        """Read-only autocomplete of built-in (``explorer``, ``verifier``) and user agents."""
        def _list_agents() -> dict[str, Any]:
            from openprogram.runtime.conversation.rich_mentions import list_agent_mentions

            return {"agents": list_agent_mentions(q, limit=int(limit))}

        return JSONResponse(content=await asyncio.to_thread(_list_agents))


def _refuse_changed_name(path: str) -> None:
    """Refuse a name that Windows opens as another file."""
    if renamed := renamed_by_windows(path):
        raise HTTPException(status_code=400, detail=renamed)


def _named_reference(text: str):
    """The reference the first segment of ``text`` names, or ``None``."""
    from openprogram.state.directory_references import get_reference
    head = text.replace("\\", "/").split("/", 1)[0]
    return get_reference(head) if head else None


def _reference_names(needle: str) -> list[dict[str, Any]]:
    """References whose name holds ``needle``, as folder matches (``@name/``)."""
    if "/" in needle or "\\" in needle:
        return []
    from openprogram.state.directory_references import list_references
    lowered = needle.lower()
    return [{"path": item.name, "is_dir": True, "reference": True} for item in list_references()
            if lowered in item.name.lower()]


def _reference_matches(needle: str, limit: int, max_scan: int) -> dict[str, Any] | None:
    """``/api/file-search`` inside a reference when ``needle`` is ``name/partial``.

    A registered name wins over a same-named folder of the working
    directory, which ``@./name/...`` still reaches."""
    if "/" not in needle.replace("\\", "/"):
        return None
    found = _named_reference(needle)
    if found is None:
        return None
    root = Path(found.path)
    if not root.is_dir():
        return {"root": str(root), "matches": [], "incomplete": "NOT_FOUND"}
    rest = needle.replace("\\", "/").split("/", 1)[1]
    answer = _matches(root, rest, limit, max_scan)
    return {**answer, "matches": [
        {"path": f"{found.name}/{match['path']}", "is_dir": match["is_dir"], "reference": True}
        for match in answer["matches"]]}


def _reference_file(path: str) -> dict | None:
    """``/api/file-resolve`` of ``name/sub/file`` inside a reference, or
    ``None`` when the first segment names none."""
    if _named_reference(path) is None:
        return None
    from openprogram.state.directory_references import resolve_mention
    resolved = resolve_mention(path)
    if resolved is None:
        raise HTTPException(status_code=400, detail=tr("path escapes the reference", "路径超出了所引用的目录"))
    target = resolved[1]
    if not target.is_file():
        raise HTTPException(status_code=404, detail=tr("not a file", "不是文件"))
    try:
        size = target.stat().st_size
    except OSError as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"path": str(target), "size": size}


async def _off_loop(session_id: str, fn):
    """Run ``fn`` in a worker thread: a chat's working directory is read
    under its conversation lock, which a turn may hold, and a folder walk
    is slow on its own, so neither may stall the event loop. A named chat
    waits in that conversation's lane, as every conversation read does."""
    if session_id:
        from openprogram.state.store.session.conversation_work import run_for_conversation
        return await run_for_conversation(session_id, fn)
    return await asyncio.to_thread(fn)


def _is_within(target: Path, within: list[Path] | None) -> bool:
    return within is None or any(target.is_relative_to(folder) for folder in within)


def _refuse_beyond(target: Path, within: list[Path] | None) -> None:
    """Refuse a path outside the folders of a limited caller (``folders_within``)."""
    if not _is_within(target, within):
        raise HTTPException(status_code=403, detail="path not allowed")


def _existing_paths(
    paths: list[str],
    session_id: str,
    within: list[Path] | None = None,
) -> tuple[dict[str, str | None], dict[str, str | None]]:
    """``/api/file-paths``: each asked path mapped to the absolute file or
    folder it names inside the readable roots, or ``None``."""
    session = session_id or None
    roots = _attach.readable_roots(session)
    chat_root = _chat_root(session_id, "") if session_id else None
    files: dict[str, str | None] = {}
    folders: dict[str, str | None] = {}
    for asked in paths:
        files[asked] = None
        folders[asked] = None
        if "\0" in asked or len(asked) > 1024:
            continue
        if asked.startswith("~") or os.path.isabs(asked):
            candidate = asked
        elif chat_root is not None:
            candidate = str(chat_root / asked)
        else:
            continue
        try:
            target = _attach.resolve_session_attachment(candidate, session, roots, allow_missing=True)
            if target is None or not _is_within(target, within):
                continue
            if not asked.endswith(("/", "\\")) and target.is_file():
                files[asked] = str(target)
            elif target.is_dir():
                folders[asked] = str(target)
        except (OSError, ValueError):
            continue
    return files, folders


def _existing_files(paths: list[str], session_id: str, within: list[Path] | None = None) -> dict[str, str | None]:
    """Regular-file view of :func:`_existing_paths`."""
    return _existing_paths(paths, session_id, within)[0]


def _remote_project(session_id: str, project_id: str):
    """The chat's project when its folder is on a machine that keeps its own files, else None."""
    try:
        from openprogram.interfaces.server.websocket_actions.files import remote as _remote
        from openprogram.state.store.project.project_store import project_for_session
        if not project_id and session_id:
            project = project_for_session(session_id)
            project_id = project.id if project is not None else ""
        return _remote.target(project_id) if project_id else None
    except Exception:  # noqa: BLE001 - an unknown project searches this computer as before
        _log.debug("remote project lookup failed", exc_info=True)
        return None


def _remote_matches(remote, needle: str, limit: int, max_scan: int) -> dict[str, Any]:
    """``_matches`` on the project's machine: one listing there, matched here."""
    from openprogram.interfaces.server.websocket_actions.files import remote as _remote
    from openprogram.interfaces.server.websocket_actions.files.query import _QueryLimitError

    def read() -> _Listing:
        try:
            found, _basis = _remote.search(remote, "", max(limit, max_scan))
        except _QueryLimitError:
            return _Listing([], "LIMIT_EXCEEDED")
        except ConnectionError as exc:
            return _Listing([], "UNREACHABLE", str(exc))
        except OSError as exc:
            return _Listing([], "IO_ERROR", str(exc))
        return _Listing([(rel, kind == "dir") for kind, _size, _mtime, rel in found])

    machine = getattr(getattr(remote.fs, "machine", None), "id", "")
    listing = _kept_listing((machine, remote.root, max(limit, max_scan)), read)
    return _answer(remote.root, listing, needle, limit)


def _remote_file(remote, path: str) -> dict:
    """``/api/file-resolve`` in a project folder on another machine: the file's path there."""
    from openprogram.interfaces.server.websocket_actions.files.remote import relative
    rel, error = relative(path)
    if error or not rel:
        raise HTTPException(status_code=400, detail=tr("path escapes root", "路径超出了根目录"))
    target = remote.full(rel)
    try:
        info = remote.fs.stat(target)
    except ConnectionError as e:
        raise HTTPException(status_code=502, detail=str(e))
    if not info.exists or info.is_dir:
        raise HTTPException(status_code=404, detail=tr("not a file", "不是文件"))
    return {"path": target, "size": info.size}


def _resolve_root(root: str | None, session_id: str = "",
                  project_id: str = "", within: list[Path] | None = None) -> Path:
    """Return an absolute, existing directory.

    Empty / None ``root`` → the chat's working directory
    (:func:`_chat_root`) when a chat is named, else :func:`_default_root`.

    An explicit ``root`` is NOT honoured as-is — it must resolve to (or
    inside) one of the allowed roots from :func:`_allowed_roots`.
    Otherwise the containment check in the routes below would be
    vacuous: an attacker passing ``?root=/etc&path=passwd`` would get a
    root they fully control, and every path is "inside" it. For a limited
    caller it also has to lie in one of the folders ``within``.
    """
    if root:
        p = Path(os.path.expanduser(root)).resolve()
        _refuse_beyond(p, within)
        allowed = _allowed_roots()
        if not any(p == a or p.is_relative_to(a) for a in allowed):
            raise HTTPException(status_code=400,
                                detail=tr(f"root not allowed: {root}", f"不允许访问根目录：{root}"))
        if not p.is_dir():
            raise HTTPException(status_code=400,
                                detail=tr(f"root not a directory: {root}", f"根目录不是目录：{root}"))
        return p
    folder = _chat_root(session_id, project_id) or _default_root()
    _refuse_beyond(folder, within)
    return folder


def _chat_root(session_id: str, project_id: str) -> Path | None:
    """The directory a chat's agent works in, where its ``@`` mentions
    resolve: the picked project's folder for a chat not created yet,
    else the session's worktree or project folder (the default project's
    for an unbound chat), else its own ``workdir/``. ``None`` when the
    request names no chat or nothing resolves."""
    candidates: list[Path] = []
    if project_id:
        try:
            from openprogram.state.store.project.project_store import folder_is_here, get_project
            proj = get_project(project_id)
            if proj is not None and proj.path and folder_is_here(proj):
                candidates.append(Path(proj.path).expanduser())
        except Exception:  # noqa: BLE001
            # Unresolvable project: fall through to the session's own roots.
            _log.debug("project %s path unresolved", project_id, exc_info=True)
    if session_id and "/" not in session_id and "\\" not in session_id:
        try:
            from openprogram.runtime.conversation.session_settings.workdir import (
                remote_project_folder, runtime_location_for, session_workdir_for,
            )
            workdir = runtime_location_for(session_id, use_context=False).get("workdir")
            # A folder on another machine is not looked for here.
            if isinstance(workdir, str) and workdir and not remote_project_folder(session_id):
                candidates.append(Path(workdir).expanduser())
            own = session_workdir_for(session_id)
            if own is not None:
                candidates.append(Path(own))
        except Exception:  # noqa: BLE001
            # Unresolvable workdir: the search falls back to other candidates.
            _log.debug("workdir unresolved for session %s", session_id, exc_info=True)
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved.is_dir():
            return resolved
    return None


def _allowed_roots() -> list[Path]:
    """Roots a caller may legitimately select via ``?root=``.

    The default project root plus the per-session workdirs (the
    composer passes a session workdir when expanding ``@`` mentions).
    """
    roots = [_default_root()]
    try:
        from openprogram.state.paths import get_state_dir
        roots.extend(_attach._chats_roots(Path(get_state_dir()).resolve()))
    except Exception:  # noqa: BLE001
        # Session workdirs only widen the allowed set; the default root stays.
        _log.debug("session workdir roots not listed", exc_info=True)
    return roots


def _default_root() -> Path:
    """The project root — ``attachments.project_root()``. Shared with the
    attachment path policy so the two never drift apart."""
    return _attach.project_root()


class _Listing(NamedTuple):
    """The files and folders of one folder, and what kept others out of it: ``TIMEOUT``,
    ``LIMIT_EXCEEDED``, ``UNREACHABLE`` or ``IO_ERROR``, with the ``detail`` a machine gave.
    A reference whose folder is gone answers ``NOT_FOUND``."""

    entries: list[tuple[str, bool]]  # The path and whether it is a folder.
    incomplete: str = ""
    detail: str = ""


_listings: dict[tuple, tuple[float, _Listing]] = {}  # With the time each is kept until, oldest first.
_listing_locks: dict[tuple, threading.Lock] = {}
_listings_lock = threading.Lock()


def _kept_listing(key: tuple, read: Callable[[], _Listing]) -> _Listing:
    """The listing of one folder. The letters typed while it is read wait for it instead of reading again."""
    with _listings_lock:
        reading = _listing_locks.setdefault(key, threading.Lock())
    with reading:
        with _listings_lock:
            until, listing = _listings.get(key, (0.0, None))
        if listing is not None and time.monotonic() < until:
            return listing
        listing = read()
        kept = _SLOW_LISTING_KEPT_SECONDS if listing.incomplete == "TIMEOUT" else _LISTING_KEPT_SECONDS
        with _listings_lock:
            _listings.pop(key, None)
            _listings[key] = (time.monotonic() + kept, listing)
            while len(_listings) > _LISTINGS_KEPT:
                del _listings[next(iter(_listings))]
        # A listing of a large project takes tens of MB: it goes when it is no longer used, not with the next one.
        forget = threading.Timer(kept + 0.1, _forget_listings)
        forget.daemon = True
        forget.start()
        return listing


def _forget_listings() -> None:
    """Drop the listings whose time is over, and the locks of folders that are neither listed nor read."""
    with _listings_lock:
        now = time.monotonic()
        for key in [key for key, (until, _listing) in _listings.items() if until <= now]:
            del _listings[key]
        for key in [key for key, reading in _listing_locks.items() if key not in _listings and not reading.locked()]:
            del _listing_locks[key]


def _list_folder(folder: Path, max_scan: int) -> _Listing:
    """The files that ``state.files.search_scope`` covers in ``folder``, at most ``max_scan``, and their folders."""
    from openprogram.host._platform.ripgrep import ripgrep
    from openprogram.state.files.search_scope import SearchScope, SearchTimeout

    scope = SearchScope(str(folder))
    files: list[str] = []
    incomplete = ""
    try:
        listed = scope.rg_files(ripgrep(), _LIST_SECONDS)
        for path in scope.walk(_LIST_SECONDS) if listed is None else listed:
            if len(files) >= max_scan:
                incomplete = "LIMIT_EXCEEDED"
                break
            files.append(path)
    except SearchTimeout as late:
        incomplete = "TIMEOUT"
        files = (late.found or files)[:max_scan]
    folders: set[str] = set()
    for path in files:
        while (path := path.rpartition("/")[0]) and path not in folders:
            folders.add(path)
    return _Listing([*((path, True) for path in folders), *((path, False) for path in files)], incomplete)


def _matches(cwd: Path, needle: str, limit: int, max_scan: int) -> dict[str, Any]:
    """The answer of ``/api/file-search`` for the folder ``cwd``."""
    listing = _kept_listing(("", str(cwd), max_scan), lambda: _list_folder(cwd, max_scan))
    return _answer(str(cwd), listing, needle, limit)


def _answer(root: str, listing: _Listing, needle: str, limit: int) -> dict[str, Any]:
    # ``.\src\ma`` names ``src/main.py`` too.
    needle = needle.replace("\\", "/")
    while needle.startswith("./"):
        needle = needle[2:]
    return {"root": root, "matches": _best(listing.entries, needle, limit),
            **({"incomplete": listing.incomplete} if listing.incomplete else {}),
            **({"detail": listing.detail} if listing.detail else {})}


def _best(entries: list[tuple[str, bool]], needle: str, limit: int) -> list[dict[str, Any]]:
    """The ``(path, is folder)`` entries that hold ``needle``: in the name before in
    the path, at its start before inside it, and of equal ones the one nearest to the top."""
    lowered = needle.lower()
    found: list[tuple[int, int, str, bool]] = []
    for path, is_dir in entries:
        name = path.rpartition("/")[2].lower()
        if lowered in name:
            rank = 0 if name.startswith(lowered) else 1
        elif lowered in path.lower():
            rank = 2
        else:
            continue
        found.append((rank, path.count("/"), path, is_dir))
    return [{"path": path, "is_dir": is_dir} for _rank, _depth, path, is_dir in heapq.nsmallest(limit, found)]
