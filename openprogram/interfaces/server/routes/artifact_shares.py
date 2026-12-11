"""A page the user shares on this computer's public address, and the owner's calls for it.

After yetone/magpie ``internal/gui/artifacts.go`` (``/api/artifacts/share``,
``/api/artifacts/owner-link``, ``/api/artifacts/unshare``) and the share
routes of ``site/shares.js`` and ``site/live.js`` (MIT License, Copyright (c)
yetone).

Anyone with the link, no key (``owner_auth.py`` lets these alone in):

  GET  /gateway/shared/{share}/[{path}]          the link's page over a frame of the page
  GET  /gateway/shared/{share}/_page/{path}      the page and its files, in their sandbox
  POST /gateway/shared/_visitors                 {name}: a visitor, {id, key, name}
  GET|PATCH /gateway/shared/_visitors/me         the visitor its Bearer key is; PATCH {name} renames
  POST /gateway/shared/{share}/_api/session      {visitor?, owner?, code?}: {api, token, exp, viewer, caps}
  POST /gateway/shared/{share}/_api/rt/db        the page's store calls, as its viewer
  POST /gateway/shared/{share}/_api/rt/profiles  the names of ids
  WS   /gateway/shared/{share}/_api/rt/live      the room, and which documents changed

The owner (owner authentication, as every ``/api/`` route). There is no
control for them in the web UI; these are the calls one would make:

  GET  /api/artifacts/shares                     {address, shares: [{artifact, title, id, url, version, at}]}
  POST /api/artifacts/share                      {id}: {url, version}; 409 while Anywhere is off
  POST /api/artifacts/owner-link                 {id}: {url}, which opens the shared page as its owner, once
  POST /api/artifacts/unshare                    {id}: {unshared}

See ``openprogram/models/gateway/artifacts/share.py``.
"""
from __future__ import annotations

import asyncio
from typing import Any

from fastapi import Body, Request, WebSocket
from fastapi.responses import JSONResponse


def _ident(body: Any) -> str:
    return str((body or {}).get("id") or "") if isinstance(body, dict) else ""


def register(app) -> None:
    from openprogram.models.gateway.artifacts import share as artifact_share
    from openprogram.models.gateway.artifacts import store

    @app.websocket("/gateway/shared/{sid}/_api/rt/live")
    async def gateway_shared_live(websocket: WebSocket, sid: str):
        await artifact_share.live_socket(websocket, sid)

    @app.api_route("/gateway/shared/{rest:path}", methods=["GET", "HEAD", "POST", "PATCH"])
    async def gateway_shared(request: Request, rest: str):
        return await artifact_share.serve(request, rest)

    def refused(status: int, message: str) -> JSONResponse:
        return JSONResponse({"error": message}, status_code=status)

    @app.get("/api/artifacts/shares")
    async def artifact_shares():
        return JSONResponse(await asyncio.to_thread(artifact_share.listing), headers={"Cache-Control": "no-store"})

    @app.post("/api/artifacts/share")
    async def artifact_share_one(body: Any = Body(default=None)):
        try:
            out = await asyncio.to_thread(artifact_share.share, _ident(body))
        except store.NotFound:
            return refused(404, "no such artifact")
        except artifact_share.Unreachable as exc:
            return refused(409, str(exc))
        return {"url": out["url"], "version": out["version"]}

    @app.post("/api/artifacts/owner-link")
    async def artifact_owner_link(body: Any = Body(default=None)):
        try:
            url = await asyncio.to_thread(artifact_share.owner_link, _ident(body))
        except artifact_share.NotShared as exc:
            return refused(404, str(exc))
        except artifact_share.Unreachable as exc:
            return refused(409, str(exc))
        return {"url": url}

    @app.post("/api/artifacts/unshare")
    async def artifact_unshare(body: Any = Body(default=None)):
        await asyncio.to_thread(artifact_share.unshare, _ident(body))
        return {"unshared": True}


__all__ = ["register"]
