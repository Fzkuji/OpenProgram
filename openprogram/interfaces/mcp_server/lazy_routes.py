"""Mount the Streamable HTTP MCP endpoints without loading the MCP SDK.

``http_transport`` imports the MCP SDK, jsonschema and the MCP service, about
140 modules, while most Workers never receive an MCP request. The routes are
mounted here with the same paths, methods and parameters; the first request
to any of them imports ``http_transport`` and builds its handlers once, on a
worker thread so the event loop keeps answering other requests meanwhile,
and every request is answered by those handlers.
"""
from __future__ import annotations

import asyncio
import threading
from typing import Any, Callable

from fastapi import FastAPI, Request

#: The same as ``http_transport._MCP_HTTP_PATHS``; a test keeps them equal.
MCP_HTTP_PATHS = ("/v1/mcp", "/api/mcp/http")


class _Collect:
    """What ``register_mcp_http_routes`` needs of an app: its state, and the
    ``post``/``get``/``delete`` decorators, which here keep the handlers."""

    def __init__(self, state: Any) -> None:
        self.state = state
        self.handlers: dict[str, Callable[..., Any]] = {}

    def _keep(self, method: str) -> Callable[[str], Callable[[Callable[..., Any]], Callable[..., Any]]]:
        def route(_path: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
            def keep(handler: Callable[..., Any]) -> Callable[..., Any]:
                self.handlers[method] = handler
                return handler
            return keep
        return route

    def post(self, path: str):
        return self._keep("POST")(path)

    def get(self, path: str):
        return self._keep("GET")(path)

    def delete(self, path: str):
        return self._keep("DELETE")(path)


def register(app: FastAPI) -> None:
    """Mount ``/v1/mcp`` and ``/api/mcp/http``; their handlers are built on first use."""
    handlers: dict[str, Callable[..., Any]] = {}
    lock = threading.Lock()

    def build() -> None:
        with lock:
            if handlers:
                return
            from openprogram.interfaces.mcp_server.http_transport import register_mcp_http_routes

            collected = _Collect(app.state)
            register_mcp_http_routes(collected)  # type: ignore[arg-type]
            handlers.update(collected.handlers)

    async def handler(method: str) -> Callable[..., Any]:
        if not handlers:
            # About 175 modules: imported on the loop, they would hold every
            # other request for as long (seconds on Windows).
            await asyncio.to_thread(build)
        return handlers[method]

    async def api_mcp_post(request: Request):
        return await (await handler("POST"))(request)

    async def api_mcp_get(request: Request, once: bool = False):
        return await (await handler("GET"))(request, once=once)

    async def api_mcp_delete(request: Request):
        return await (await handler("DELETE"))(request)

    for mount_path in MCP_HTTP_PATHS:
        app.post(mount_path)(api_mcp_post)
        app.get(mount_path)(api_mcp_get)
        app.delete(mount_path)(api_mcp_delete)


__all__ = ["MCP_HTTP_PATHS", "register"]
