"""An MCP server with a tool that runs only as a task and one that answers after a while."""
import asyncio
import os

import anyio
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

server = Server("tasks")
server.experimental.enable_tasks()


@server.list_tools()
async def list_tools():
    return [
        types.Tool(name="long", title="Long job", inputSchema={"type": "object"},
                   execution=types.ToolExecution(taskSupport="required")),
        types.Tool(name="plain", inputSchema={"type": "object"}),
    ]


@server.call_tool()
async def call_tool(name, arguments):
    if name == "plain":
        await asyncio.sleep(arguments.get("seconds", 0))
        return [types.TextContent(type="text", text=str(os.getpid()))]

    async def work(task):
        for step in range(arguments.get("steps", 1)):
            await task.update_status(f"step {step + 1}")
            await anyio.sleep(0.6)
        return types.CallToolResult(content=[types.TextContent(type="text", text="long done")])

    return await server.request_context.experimental.run_task(work)


async def main():
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


anyio.run(main)
