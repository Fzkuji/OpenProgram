"""OpenProgram's own MCP servers on the gateway, and what they need from above the models.

  GET|POST|DELETE /gateway/mcp/openprogram/{server}[/…]   the server named (models/gateway/mcp_serve.py)
  GET|PUT /api/harnesses/{agent}/mcp-servers              which of them the agent is given (agents/own_mcp.py)

The servers live in ``openprogram/models/gateway`` (``mcp_web_search``,
``mcp_vision``, ``mcp_image``, ``mcp_browser``, ``mcp_tools`` and the
others ``mcp_serve`` finds by name). What they run that sits above the
models layer is handed down here through ``models.gateway.own_mcp_port``:
OpenProgram's web search and web fetch tools, its ``computer_use`` on a
browser and the user's browsers found, and the Runtime tools its MCP
server exposes, under that server's gates (``interfaces/mcp_server``).
Each import happens when the behaviour is called.
"""
from __future__ import annotations

import base64
from typing import Any

from fastapi import Request


def _web_search(query: str, count: int) -> tuple[str, list[dict[str, Any]]]:
    from openprogram.programs.tools.web.web_search.web_search import search
    text, results = search(query, num_results=count)
    return text, [{"title": hit.title, "url": hit.url, "page_age": (hit.extras or {}).get("published") or None}
                  for hit in results]


def _web_fetch(url: str) -> tuple[str, str]:
    from openprogram.programs.tools.web import web_fetch
    try:
        said = web_fetch.execute(url=url, max_chars=10_000_000)
    except Exception as exc:  # noqa: BLE001 - a refused address says why
        raise ValueError(str(exc) or type(exc).__name__) from None
    if said.startswith("Error:"):
        raise ValueError(said[len("Error:"):].strip())
    head, _, rest = said.partition("\n")
    final = head[2:].strip() if head.startswith("# ") else url
    if rest.startswith("(content-type:"):
        rest = rest.partition("\n")[2]
    return final, rest.lstrip("\n")


def _browsers() -> list[dict[str, Any]]:
    from openprogram.programs.applications.browser import extension
    return extension.status()


def _image(value: Any) -> tuple[str, str]:
    if isinstance(value, bytes):
        from openprogram.models.gateway.mcp_vision import sniff
        return sniff(value) or "image/png", base64.b64encode(value).decode("ascii")
    text = str(value)
    if text.startswith("data:"):
        head, _, data = text.partition(",")
        return head[5:].split(";", 1)[0] or "image/png", data
    return "image/png", text


def _browser(call: dict[str, Any], session: str) -> dict[str, Any]:
    from openprogram.programs.tools.computer_use.computer_use.tool import run
    result = run(call, session)
    return {"text": result.text or "", "images": [_image(image) for image in result.images or []],
            "is_error": bool(result.is_error)}


def _service(client: str):
    from openprogram.interfaces.mcp_server.service import MCPService
    from openprogram.runtime.permissions.authority import mcp_client_authority
    from openprogram.interfaces.mcp_server.service import MCPClientContext
    return MCPService(MCPClientContext(client_id=client, authority=mcp_client_authority(client)))


def _runtime_tools(client: str) -> list[dict[str, Any]]:
    service = _service(client)
    try:
        return [{"name": tool.name, "description": tool.description, "inputSchema": tool.parameters}
                for tool in service.exposed_runtime_tools()]
    finally:
        service.close()


async def _call_runtime_tool(client: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    import asyncio
    import uuid

    from mcp.shared.exceptions import McpError
    import mcp.types as mcp_types

    from openprogram.interfaces.mcp_server.tools import to_mcp_content
    service = _service(client)
    try:
        if name not in {tool.name for tool in service.exposed_runtime_tools()}:
            raise LookupError(name)
        try:
            result = await service.tool_call(name, arguments, call_id=uuid.uuid4().hex,
                                             cancel_event=asyncio.Event(), on_progress=None)
        except McpError as error:
            if error.error.code == mcp_types.INVALID_PARAMS:
                raise ValueError(error.error.message) from None
            raise LookupError(name) from None
        content = [block.model_dump(exclude_none=True) for block in to_mcp_content(result)]
        return {"content": content, "isError": bool(result.is_error)}
    finally:
        await service.aclose()


def register_ports() -> None:
    """Hands the servers what they run from above the models layer."""
    from openprogram.models.gateway import own_mcp_port
    own_mcp_port.register(web_search=_web_search, web_fetch=_web_fetch, browsers=_browsers, browser=_browser,
                          runtime_tools=_runtime_tools, call_runtime_tool=_call_runtime_tool)


def _rewire(agent_id: str) -> bool:
    """A connected agent written again, so the servers it is given now go in."""
    from openprogram.models.gateway import stash
    from openprogram.models.gateway.agents import engine
    from openprogram.models.gateway.agents.lifecycle import options_for
    record = stash.entry(agent_id)
    if record is None:
        return False
    engine.connect(agent_id, dict(record.get("values") or {}), options=options_for(agent_id))
    return True


def register(app) -> None:
    register_ports()

    @app.get("/api/harnesses/builtin-mcp")
    def builtin_mcp():
        from openprogram.models.gateway.agents import all_agents, own_mcp
        agents = [a for a in all_agents() if a.id in {"claude_code", "codex", "codex_cli", "claude_desktop"}
                  or a.id.startswith(("claude_code#", "claude_code@wsl:"))]
        return {"agents": [{"id": a.id, "label": a.name, "servers": own_mcp.rows(a.id)} for a in agents]}

    @app.get("/api/harnesses/{agent_id}/mcp-servers")
    def harness_mcp_servers(agent_id: str):
        """The gateway's own MCP servers, and which ``agent_id`` is given (own_mcp.py)."""
        from openprogram.models.gateway.agents import own_mcp
        return {"agent": agent_id, "servers": own_mcp.rows(agent_id)}

    @app.patch("/api/harnesses/{agent_id}/mcp-servers")
    @app.put("/api/harnesses/{agent_id}/mcp-servers")
    async def harness_mcp_servers_put(agent_id: str, request: Request):
        """Picks the gateway's own MCP servers ``agent_id`` is given
        (``{"servers": [name, …]}``, or ``null`` for the default) and writes
        a connected agent again."""
        import asyncio

        from fastapi.responses import JSONResponse

        from openprogram.models.gateway.agents import find, own_mcp
        if find(agent_id) is None:
            return JSONResponse({"error": f"no agent {agent_id}"}, status_code=404)
        try:
            body = await request.json()
        except ValueError:
            body = None
        names = body.get("servers") if isinstance(body, dict) else None
        if request.method == "PATCH":
            server = body.get("server") if isinstance(body, dict) else None
            if not own_mcp.offer(server) or not isinstance(body.get("given"), bool):
                return JSONResponse({"error": "send a server name and a boolean given"}, status_code=400)
            own_mcp.set_given(agent_id, server, body["given"])
        elif names is None:
            own_mcp.unpick(agent_id)
        elif isinstance(names, list) and all(isinstance(n, str) for n in names):
            own_mcp.pick(agent_id, names)
        else:
            return JSONResponse({"error": "servers is a list of server names, or null"}, status_code=400)
        try:
            rewired = await asyncio.to_thread(_rewire, agent_id)
        except Exception as exc:  # noqa: BLE001 - the picks stand; the agent is written on its next connect
            return JSONResponse({"agent": agent_id, "servers": own_mcp.rows(agent_id), "rewired": False,
                                 "error": str(exc)})
        return {"agent": agent_id, "servers": own_mcp.rows(agent_id), "rewired": rewired}

    @app.api_route("/gateway/mcp/openprogram/{rest:path}", methods=["GET", "POST", "DELETE"])
    async def gateway_mcp_own(request: Request, rest: str):
        from openprogram.models.gateway import mcp_serve
        return await mcp_serve.dispatch(request, rest)


__all__ = ["register", "register_ports"]
