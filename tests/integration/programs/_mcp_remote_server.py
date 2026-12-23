"""An MCP server over HTTP: the port, then how it answers ("json", "stream" or "sse").
With the last one it uses the older SSE transport."""
import asyncio
import sys

from mcp.server.fastmcp import FastMCP

server = FastMCP("remote", host="127.0.0.1", port=int(sys.argv[1]), json_response=sys.argv[2] == "json",
                 log_level="ERROR")


@server.tool()
async def work(seconds: float) -> str:
    await asyncio.sleep(seconds)
    return "done"


server.run("sse" if sys.argv[2] == "sse" else "streamable-http")
