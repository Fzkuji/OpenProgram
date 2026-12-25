"""Shared links, for the owner: what a client makes, lists and ends them with.

  GET    /api/shares              {shares: […], reach: {…}}; ?session_id= lists those of one conversation
  POST   /api/shares              {kind: "conversation", session_id, head_id?, files, tools, thinking, language}
                                  or {kind: "page", path, session_id? | project_id?, folder} (without either,
                                  path is absolute), with
                                  {ways: ["lan", "tailnet"], hours: number | null, password?}
  PATCH  /api/shares/{id}         {ways?, hours?, password?}: who can open it, how long from now, and the
                                  password ("" takes it away)
  POST   /api/shares/{id}/update  makes the copy again, from the conversation or the page as it is now
  DELETE /api/shares/{id}         ends one link
  DELETE /api/shares              ends every link

A refusal is ``{error, message_zh, code}``; the codes are those of ``ShareError``. All of it
is for the owner alone, in person: not for an API key nor for a client bound to
one conversation, and no agent has a tool for it.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from openprogram.interfaces.server.rbac import require_owner_route
from openprogram.host._platform.lean_imports import on_use

records = on_use("openprogram.operations.sharing.records")
reach = on_use("openprogram.operations.sharing.reach")
snapshots = on_use("openprogram.operations.sharing.snapshots")
share_listener = on_use("openprogram.interfaces.server.share_listener")

_HEADERS = {"Cache-Control": "no-store"}
#: The refusals in Chinese, by code, for a client that shows the Worker's sentence.
_CHINESE = {
    "bad_kind": "链接只能打开对话或页面。",
    "bad_time": "链接的有效期最长为 8760 小时（一年），或直到你手动结束。",
    "bad_ways": "请选择谁可以打开链接：当前网络（lan）、你的 Tailscale 网络（tailnet），或两者。",
    "copy_failed": "无法生成副本，请检查磁盘空间后重试。",
    "empty": "这个对话还没有可以分享的消息。",
    "long_password": "密码最多 200 个字符。",
    "no_conversation": "这个对话不在这台电脑上，请在它所在电脑的 OpenProgram 中分享。",
    "no_message": "这条消息已不在对话中。",
    "no_network": "这台电脑当前没有连接可以打开链接的网络。",
    "no_page": "这个页面已不存在。",
    "not_a_page": "只有 HTML 页面可以用链接分享。",
    "not_found": "没有这个链接，它可能已经结束。",
    "not_shareable": "隐藏文件、名称表明含有凭据的文件，或 App 无法打开的文件不能分享。",
    "other_computer": "这个页面在另一台电脑上，请在那台电脑的 OpenProgram 中分享。",
    "private": "私密对话不能分享。",
    "short_password": "密码至少需要 4 个字符。",
    "too_large": "这个页面的文件过多或过大，请只保留页面需要的文件后再分享。",
}


class NewShare(BaseModel):
    kind: str = "conversation"
    session_id: str = ""
    head_id: str = ""
    files: bool = False
    tools: bool = False
    thinking: bool = False
    language: str = "en"
    path: str = ""
    project_id: str = ""
    folder: bool = False
    ways: list[str] = ["lan"]
    hours: float | None = 24
    password: str = ""


class ChangedShare(BaseModel):
    ways: list[str] | None = None
    hours: float | None = None
    password: str | None = None


def _ready() -> tuple[Any, Any]:
    """What a change needs, imported off the event loop."""
    return records.ShareError, share_listener.apply


def _refusal(exc: Any) -> JSONResponse:
    return JSONResponse({"error": str(exc), "message_zh": _CHINESE.get(exc.code, ""), "code": exc.code}, status_code=exc.status, headers=_HEADERS)


def _shown(share: Any, origins: dict[str, str]) -> dict[str, Any]:
    source = share.source
    chosen = {key: source.get(key) for key in ("head_id", "files", "tools", "thinking", "language", "folder") if key in source}
    return {
        "id": share.id, "kind": share.kind, "title": share.title, "session_id": source.get("session_id") or "",
        "path": source.get("path") or "", "chosen": chosen, "ways": share.ways,
        "links": [{"way": way, "url": origins[way] + share.path() if way in origins else ""} for way in share.ways],
        "created_at": share.created_at, "copied_at": share.copied_at, "expires_at": share.expires_at,
        "password": share.password is not None, "messages": share.messages, "files": share.files, "size": share.size,
        "secrets_removed": share.secrets_removed, "left_out": share.left_out, "missing": share.missing, "names": share.names,
        "views": share.views, "last_viewed_at": share.last_viewed_at,
    }


def _reach(warn: bool) -> dict[str, Any]:
    """Which ways this computer has now, and what may keep others from the local one."""
    from openprogram.host.security import remote_access

    now = reach.here()
    anywhere = remote_access.anywhere
    port = share_listener.port()
    warning = (remote_access.lan_firewall_warning(port) or "") if warn and port and now.lan and sys.platform == "win32" else ""
    return {
        "lan": bool(now.lan), "tailnet": bool(now.tailnet or now.builtin),
        # Anywhere is on, by a sidecar that cannot tell the tailnet from the internet: an update brings the other one.
        "tailnet_outdated": bool(anywhere.address() and not now.builtin and not now.tailnet),
        "problem": share_listener.problem(),
        "warning": warning,
        # What lets the port through, for a client that says the warning in its own words.
        "firewall_command": remote_access.lan_firewall_command(port) if warning else "",
    }


def _listing(session_id: str = "") -> dict[str, Any]:
    origins = share_listener.origins()
    links = records.active()
    if session_id:
        links = [link for link in links if link.source.get("session_id") == session_id]
    return {"shares": [_shown(link, origins) for link in links],
            "reach": _reach(any(reach.LAN in link.ways for link in links))}


def _page_source(body: NewShare) -> dict[str, Any]:
    """The page's path and the folder its files may come from: the project's, or the page's own."""
    from openprogram.state import attachments
    from openprogram.state.store.project import project_store

    ShareError = records.ShareError
    project = project_store.get_project(body.project_id) if body.project_id else None
    if body.project_id:
        if project is None or not project_store.folder_is_here(project):
            raise ShareError("other_computer", "This page is on another computer. Share it from the OpenProgram there.", 409)
        roots = [Path(project.path).expanduser().resolve()]
        target = attachments.resolve_within(roots[0] / body.path, roots)
    elif body.session_id:
        roots = attachments.readable_roots(body.session_id)
        target = attachments.resolve_session_attachment(body.path, body.session_id, roots, allow_missing=True)
    else:
        # The command line names any page of this computer.
        try:
            named = Path(body.path).expanduser()
            target = named.resolve() if named.is_absolute() else None
        except (OSError, RuntimeError, ValueError):
            target = None
        roots = [Path(row.path).expanduser().resolve() for row in project_store.list_projects()
                 if not row.is_default and row.path and project_store.folder_is_here(row)]
    if target is None:
        raise ShareError("not_shareable", "This file is not one the App can open.", 403)
    # The innermost folder the page is in; for a page of the home folder or of no project, its own.
    around = [] if project is not None and project.is_default else roots
    inside = [root for root in around
              if not isinstance(root, attachments.WorkdirRoot) and target.is_relative_to(root) and root != target]
    root = max(inside, key=lambda item: len(item.parts), default=target.parent)
    return {"path": str(target), "root": str(root), "folder": body.folder,
            **({"session_id": body.session_id} if body.session_id else {})}


def _make(body: NewShare) -> str:
    ShareError = records.ShareError
    if body.kind == records.CONVERSATION:
        if not body.session_id:
            raise ShareError("no_conversation", "Name the conversation to share.")
        source = {"session_id": body.session_id, "head_id": body.head_id, "files": body.files, "tools": body.tools,
                  "thinking": body.thinking, "language": body.language}
    elif body.kind == records.PAGE:
        source = _page_source(body)
    else:
        raise ShareError("bad_kind", "A link opens a conversation or a page.")
    share = records.new(body.kind, "", source, body.ways, body.hours, body.password)
    now = reach.here()
    if not any(getattr(now, way) or (way == reach.TAILNET and now.builtin) for way in share.ways):
        raise ShareError("no_network", "This computer is not on a network the link could be opened from.", 409)
    snapshots.create(share)
    return share.id


def _changed(share_id: str, given: dict[str, Any]) -> None:
    def change(share: Any) -> None:
        if given.get("ways") is not None:
            share.ways = records.checked_ways(given["ways"])
        if "hours" in given:
            share.expires_at = records.expiry(given["hours"])
        if given.get("password") is not None:
            share.password = records.hashed(given["password"]) if given["password"] else None

    records.change(share_id, change)


def register(app) -> None:
    async def answer(request: Request, work: Any, *, one: str = "") -> JSONResponse:
        """Do ``work``, bring the listeners in line with it, and give the list, or the link ``one`` or of its id."""
        _, refused = require_owner_route(request)
        if refused is not None:
            return refused
        ShareError, apply = await asyncio.to_thread(_ready)
        try:
            made = await asyncio.to_thread(work)
            auth = getattr(request.app.state, "owner_auth", None)
            await apply(getattr(auth, "port", 0) or 0)
            listing = await asyncio.to_thread(_listing)
        except ShareError as exc:
            return _refusal(exc)
        wanted = one or made
        if wanted:
            share = next((row for row in listing["shares"] if row["id"] == wanted), None)
            if share is None:
                return _refusal(ShareError("not_found", "There is no such link.", 404))
            return JSONResponse({"share": share, "reach": listing["reach"]}, headers=_HEADERS)
        return JSONResponse(listing, headers=_HEADERS)

    @app.get("/api/shares")
    async def shares(request: Request, session_id: str = ""):
        _, refused = require_owner_route(request)
        if refused is not None:
            return refused
        return JSONResponse(await asyncio.to_thread(_listing, session_id), headers=_HEADERS)

    @app.post("/api/shares")
    async def share_new(request: Request, body: NewShare):
        return await answer(request, lambda: _make(body))

    @app.patch("/api/shares/{share_id}")
    async def share_changed(request: Request, share_id: str, body: ChangedShare):
        given = body.model_dump(exclude_unset=True)
        return await answer(request, lambda: _changed(share_id, given), one=share_id)

    @app.post("/api/shares/{share_id}/update")
    async def share_updated(request: Request, share_id: str):
        return await answer(request, lambda: snapshots.update(share_id), one=share_id)

    @app.delete("/api/shares/{share_id}")
    async def share_ended(request: Request, share_id: str):
        def end() -> None:
            if not records.end(lambda share: share.id == share_id):
                raise records.ShareError("not_found", "There is no such link.", 404)

        return await answer(request, end)

    @app.delete("/api/shares")
    async def shares_ended(request: Request):
        return await answer(request, lambda: records.end(lambda _share: True) and None)


__all__ = ["register"]
