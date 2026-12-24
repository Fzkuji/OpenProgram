"""The GitLab servers whose merge requests the App shows, and the sign-in at each.

Endpoints, all for the owner alone; none answers with a token:
  GET  /api/git-hosting                the servers, whether each has a sign-in, and where it makes a token
  POST /api/git-hosting/add            {address, ssh_hosts?, certificate?, unchecked?}
  POST /api/git-hosting/remove         {address}: with its token and its certificate
  POST /api/git-hosting/sign-in        {address, token}: tried before it is kept
  POST /api/git-hosting/sign-out       {address}
  POST /api/git-hosting/check          {address} → {"check": {sign_in, user, …}}

Each of the changes answers with the servers as they are then. A refusal has
``error``, ``code`` and ``host`` as in the merge request window. The work is in
:mod:`openprogram.operations.git_hosting`.
"""
from __future__ import annotations

import asyncio
from typing import Any, Callable

from fastapi import Body, Request
from fastapi.responses import JSONResponse

from openprogram.interfaces.server.rbac import require_owner_route

_NO_STORE = {"Cache-Control": "no-store"}


async def _answer(request: Request, scope: str, work: Callable[[Any], Any]) -> JSONResponse:
    _, refused = require_owner_route(request, scope)
    if refused is not None:
        return refused

    def run() -> tuple[Any, int]:
        from openprogram.operations import git_hosting
        from openprogram.state.worktree.folder_git import FolderGitError

        try:
            return work(git_hosting), 200
        except FolderGitError as error:
            return error.as_dict(), 400

    data, status = await asyncio.to_thread(run)
    return JSONResponse(data, status_code=status, headers=_NO_STORE)


def register(app):
    @app.get("/api/git-hosting")
    async def api_git_hosting(request: Request):
        return await _answer(request, "system:read", lambda hosting: hosting.overview())

    @app.post("/api/git-hosting/{action}")
    async def api_git_hosting_change(request: Request, action: str, body: Any = Body(default=None)):
        given = body if isinstance(body, dict) else {}
        address = given.get("address")

        def work(hosting: Any) -> dict[str, Any]:
            if action == "check":
                return {"check": hosting.check(address)}
            if action == "add":
                hosting.add(address, ssh_hosts=given.get("ssh_hosts"), certificate=given.get("certificate"),
                            unchecked=given.get("unchecked") is True)
            elif action == "sign-in":
                hosting.sign_in(address, given.get("token"))
            else:
                {"remove": hosting.remove, "sign-out": hosting.sign_out}[action](address)
            return hosting.overview()

        if action not in {"add", "check", "remove", "sign-in", "sign-out"}:
            return JSONResponse({"error": "not found"}, status_code=404)
        return await _answer(request, "system:reload", work)
