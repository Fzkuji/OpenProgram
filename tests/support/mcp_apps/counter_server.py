"""A demo MCP server with one MCP Apps view: a counter.

``show_counter`` names the view ``ui://counter/app.html``; the view shows the
count the call returned, a +1 button that calls ``increment`` back through
the host, and a button that sends the count to the conversation; it reads its
label from ``counter://label`` and keeps the count as the model's context. ``increment`` is for the view only (``visibility: ["app"]``), so the
model never sees it. ``client_ui_support`` reports what the client advertised
for ``io.modelcontextprotocol/ui`` in ``initialize``.

Run it as a stdio server::

    python tests/support/mcp_apps/counter_server.py

Add it to OpenProgram as a local MCP server with that command, then ask the
agent to "show a counter starting at 3".
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import Context, FastMCP

VIEW_URI = "ui://counter/app.html"
MIME = "text/html;profile=mcp-app"
HERE = Path(__file__).resolve().parent

mcp = FastMCP("counter")


@mcp.tool(
    title="Show counter",
    description="Show an interactive counter starting at `start`.",
    meta={"ui": {"resourceUri": VIEW_URI}},
    structured_output=True,
)
async def show_counter(start: int = 0, delay: float = 0.0) -> dict[str, Any]:
    # ``delay`` keeps the call running, so a host can show the view with its
    # input before the result lands.
    if delay > 0:
        await asyncio.sleep(min(delay, 30.0))
    return {"count": start}


@mcp.tool(
    description="Add `by` to `count` (called by the counter view).",
    meta={"ui": {"visibility": ["app"]}},
    structured_output=True,
)
def increment(count: int, by: int = 1) -> dict[str, Any]:
    return {"count": count + by}


@mcp.tool(
    description="What the client advertised for MCP Apps in initialize.",
    meta={"ui": {"visibility": ["app"]}},
    structured_output=True,
)
def client_ui_support(ctx: Context) -> dict[str, Any]:
    params = ctx.session.client_params
    capabilities = params.capabilities if params else None
    extensions = getattr(capabilities, "extensions", None) or {}
    return {"ui": extensions.get("io.modelcontextprotocol/ui")}


# Which page the view serves: the counter, or (``--hostile``) a page that
# tries what a view must not be able to do.
_PAGE = "hostile.html" if "--hostile" in sys.argv else "counter.html"


@mcp.resource(VIEW_URI, mime_type=MIME, meta={"ui": {"prefersBorder": True}})
def counter_view() -> str:
    return (HERE / _PAGE).read_text(encoding="utf-8")


@mcp.resource("counter://label", mime_type="text/plain")
def counter_label() -> str:
    """The word the view shows beside the count (read by the view itself)."""
    return "count"


if __name__ == "__main__":
    mcp.run(transport="stdio")
