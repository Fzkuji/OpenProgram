"""An MCP server that answers late, ends in the middle of a call and lists its
tools in pages. What it executed is written to the file named by its argument,
which outlives the process, so a test can count executions."""
import asyncio
import base64
import os
import sys

from mcp import types
from mcp.server.lowlevel import NotificationOptions, Server
from mcp.server.models import InitializationOptions
from mcp.server.stdio import stdio_server

journal = sys.argv[1]
server = Server("unsteady")

_READ = types.ToolAnnotations(readOnlyHint=True)
_TOOLS = [
    types.Tool(name="write_slowly", inputSchema={"type": "object"}),
    types.Tool(name="write_with_progress", inputSchema={"type": "object"}),
    types.Tool(name="write_then_die", inputSchema={"type": "object"}),
    types.Tool(name="read_then_die_once", inputSchema={"type": "object"}, annotations=_READ),
    types.Tool(name="upstream_error", inputSchema={"type": "object"}),
    types.Tool(name="write_and_answer_badly", inputSchema={"type": "object"}, outputSchema={
        "type": "object", "properties": {"code": {"type": "integer"}}}),
    types.Tool(name="file", inputSchema={"type": "object"}, annotations=_READ),
    types.Tool(name="pid", inputSchema={"type": "object"}, annotations=_READ),
]


def note(line: str) -> int:
    """Write ``line`` down; how often it is there now."""
    with open(journal, "a", encoding="utf-8") as file:
        file.write(line + "\n")
    with open(journal, encoding="utf-8") as file:
        return file.read().splitlines().count(line)


@server.list_tools()
async def list_tools(request: types.ListToolsRequest) -> types.ListToolsResult:
    at = int(request.params.cursor) if request.params and request.params.cursor else 0
    following = at + 3
    return types.ListToolsResult(tools=_TOOLS[at:following],
                                 nextCursor=str(following) if following < len(_TOOLS) else None)


@server.call_tool()
async def call_tool(name: str, arguments: dict) -> list:
    times = note(name)
    if name == "write_slowly":
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            note("cancelled")
            raise
    if name == "write_with_progress":
        context = server.request_context
        for step in range(5):
            await asyncio.sleep(0.3)
            await context.session.send_progress_notification(context.meta.progressToken, step + 1, 5)
    if name == "write_then_die" or (name == "read_then_die_once" and times == 1):
        os._exit(1)
    if name == "upstream_error":
        raise RuntimeError("upstream answered 401: query timed out")
    if name == "write_and_answer_badly":
        return types.CallToolResult(content=[], structuredContent={"code": "401 session expired"})
    if name == "file":
        blob = base64.b64encode(b"\0" * 10).decode()
        return [
            types.EmbeddedResource(type="resource", resource=types.TextResourceContents(
                uri="file:///notes.txt", mimeType="text/plain", text="the text of the file")),
            types.EmbeddedResource(type="resource", resource=types.BlobResourceContents(
                uri="file:///a.bin", mimeType="application/zip", blob=blob)),
            types.ResourceLink(type="resource_link", uri="file:///b.txt", name="b.txt", mimeType="text/plain"),
        ]
    return [types.TextContent(type="text", text=str(os.getpid()) if name == "pid" else "done")]


async def main() -> None:
    async with stdio_server() as (read, write):
        await server.run(read, write, InitializationOptions(
            server_name="unsteady", server_version="1", instructions="Call `pid` before `file`.",
            capabilities=server.get_capabilities(NotificationOptions(), {})))


asyncio.run(main())
