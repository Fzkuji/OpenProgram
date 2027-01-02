"""One OpenProgram as another's provider: what it tells, and the remote's settings here.

After yetone/magpie's gateway routes for another magpie (its model list with
``X-Magpie-Prices``, ``/v1/magpie/agent-models``, ``/v1/magpie/library``,
``/v1/magpie/quotas/cards``, ``/v1/magpie/quotas/refresh``; MIT License,
Copyright (c) yetone).

  GET  /gateway/openprogram/models          the enabled models, each with its API, price and via;
                                            with X-OpenProgram-List-Wait: held until it differs
                                            from If-None-Match (magpie models_wait.go)
  GET  /gateway/openprogram/agent-models    the model each connected agent's fields are on
  GET  /gateway/openprogram/library         the user's own skills (ETag, 304 when unchanged)
  GET  /gateway/openprogram/quotas          the quota cards as last read; no vendor asked
  POST /gateway/openprogram/quotas/refresh  ?provider=: a card read again (every key's with none)

They take the gateway key, the owner token or a paired device's credential
(``owner_auth.py``), never an agent's own key, which is told none of them
(magpie: only to the computer itself and a key of full access).

  GET  /api/providers/{id}/remote                a remote OpenProgram provider as its settings read it,
                                                 its quota cards included
  PUT  /api/providers/{id}/remote                {"keep_self"?, "library"?, "connect_agents"?, "mcp"?,
                                                  "addresses"?}
  POST /api/providers/{id}/remote/library        take its Library in now
  POST /api/providers/{id}/remote/quotas/refresh {"provider"?}: have it read a card again

See ``openprogram/models/gateway/remote_openprogram.py`` and ``remote_share.py``.
"""
from __future__ import annotations

import asyncio
from typing import Any

from fastapi import Body, Request
from fastapi.responses import JSONResponse, Response


def _held(request: Request) -> bool:
    """The request came with an agent's own key alone."""
    from openprogram.models.gateway.attribution import PATH_KEY_STATE
    from openprogram.models.gateway.keys import agent_of_key
    if (request.scope.get("state") or {}).get(PATH_KEY_STATE):
        return True
    presented = []
    auth = request.headers.get("authorization") or ""
    if auth[:7].lower() == "bearer ":
        presented.append(auth[7:].strip())
    if request.headers.get("x-api-key"):
        presented.append(request.headers["x-api-key"].strip())
    return bool(presented) and all(agent_of_key(value) for value in presented)


def _refused() -> JSONResponse:
    return JSONResponse({"error": {"code": "gateway_key_held", "type": "permission_error",
                                   "message": "an agent's own key is told none of this computer's models, "
                                              "quotas, Library or agents; use the gateway key"}},
                        status_code=403)


def _tagged(request: Request, body: bytes) -> Response:
    from openprogram.models.gateway.remote_openprogram import tag_named
    from openprogram.models.gateway.remote_share import etag
    tag = etag(body)
    headers = {"ETag": tag, "Cache-Control": "no-store"}
    if tag_named(request.headers.get("if-none-match") or "", tag):
        return Response(status_code=304, headers=headers)
    return Response(body, media_type="application/json", headers=headers)


async def _once_changed(request: Request, wait: float) -> Response:
    """The list once it differs from the asker's, or 304 at the end of the
    wait; either says how long it held, which a plain answer doesn't, so a
    proxy that drops the header is told apart (magpie ``modelsOnceChanged``)."""
    from openprogram.models.gateway.remote_openprogram import LIST_WAIT_HEADER
    from openprogram.models.gateway.remote_share import models_once_changed
    status, body, tag = await models_once_changed(request.headers.get("if-none-match") or "", wait,
                                                  request.is_disconnected)
    headers = {"ETag": tag, LIST_WAIT_HEADER: str(int(wait)), "Cache-Control": "no-store"}
    if status == 200:
        return Response(body, media_type="application/json", headers=headers)
    return Response(status_code=304, headers=headers if status else {})


def _worker_loop():
    from openprogram.interfaces.server import server
    return server._loop


def register(app) -> None:
    from openprogram.extensions.mcp import remote_hub
    from openprogram.extensions.skills import remote_library
    from openprogram.models.gateway import remote_openprogram, remote_share
    # the models layer takes a remote's Library in through the skills, and
    # gives its MCP hub a server through the MCP client, on the Worker's loop
    remote_library.install()
    remote_hub.install(_worker_loop)

    @app.get("/gateway/openprogram/models")
    async def gateway_share_models(request: Request):
        if _held(request):
            return _refused()
        wait = remote_share.list_wait_of(request.headers.get(remote_openprogram.LIST_WAIT_HEADER))
        if wait > 0:
            return await _once_changed(request, wait)
        body = await asyncio.to_thread(lambda: remote_share.dumps(remote_share.models()))
        return _tagged(request, body)

    @app.get("/gateway/openprogram/agent-models")
    def gateway_share_agent_models(request: Request):
        if _held(request):
            return _refused()
        return JSONResponse(remote_share.agent_models(), headers={"Cache-Control": "no-store"})

    @app.get("/gateway/openprogram/library")
    def gateway_share_library(request: Request):
        if _held(request):
            return _refused()
        return _tagged(request, remote_share.dumps(remote_library.shared()))

    @app.get("/gateway/openprogram/quotas")
    def gateway_share_quotas(request: Request):
        if _held(request):
            return _refused()
        return JSONResponse(remote_share.cards(), headers={"Cache-Control": "no-store"})

    @app.post("/gateway/openprogram/quotas/refresh")
    def gateway_share_quotas_refresh(request: Request, provider: str = ""):
        if _held(request):
            return _refused()
        remote_share.refresh(provider)
        return JSONResponse(remote_share.cards(), headers={"Cache-Control": "no-store"})

    @app.get("/api/providers/{name}/remote")
    def api_remote_status(name: str):
        found = remote_openprogram.status(name)
        return JSONResponse(found, status_code=200 if found.get("ok") else 404)

    @app.put("/api/providers/{name}/remote")
    def api_remote_set(name: str, body: Any = Body(default=None)):
        if not isinstance(body, dict) or set(body) - {"keep_self", "library", "connect_agents", "mcp", "addresses", "model_scope"}:
            return JSONResponse({"error": "body takes keep_self, library, connect_agents, mcp, addresses and model_scope"},
                                status_code=400)
        switches = {key: body[key] for key in ("keep_self", "library", "connect_agents", "mcp") if key in body}
        if any(not isinstance(value, bool) for value in switches.values()):
            return JSONResponse({"error": "keep_self, library, connect_agents and mcp are true or false"},
                                status_code=400)
        other = body.get("addresses")
        if other is not None and (not isinstance(other, list) or not all(isinstance(a, str) for a in other)):
            return JSONResponse({"error": "addresses is a list of addresses"}, status_code=400)
        scope = body.get("model_scope")
        if scope is not None and not isinstance(scope, str):
            return JSONResponse({"error": "model_scope must be local, smart, or all"}, status_code=400)
        result = remote_openprogram.set_options(name, other=other, model_scope=scope, **switches)
        if not result.get("ok"):
            return JSONResponse(result, status_code=400)
        if switches.get("keep_self") is not None or switches.get("mcp") or scope is not None:
            # read again now: kept or left out, scope changed, or asked whether its hub has servers
            from openprogram.models.listing.fetchers import fetch_models_remote
            fetch_models_remote(name)
        return JSONResponse(remote_openprogram.status(name))

    @app.post("/api/providers/{name}/remote/library")
    def api_remote_library(name: str):
        result = remote_openprogram.use_library(name)
        return JSONResponse(result, status_code=200 if result.get("ok") else 409)

    @app.post("/api/providers/{name}/remote/quotas/refresh")
    def api_remote_quotas_refresh(name: str, body: Any = Body(default=None)):
        provider = body.get("provider", "") if isinstance(body, dict) else ""
        if not isinstance(provider, str):
            return JSONResponse({"error": "provider names a card"}, status_code=400)
        if name not in remote_openprogram.remotes():
            return JSONResponse({"error": f"{name} is no remote OpenProgram"}, status_code=404)
        return JSONResponse({"quotas": remote_openprogram.refresh_cards(name, provider)})
