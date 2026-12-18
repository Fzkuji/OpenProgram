# `openprogram/interfaces/mcp_server/`

> The authenticated MCP server: how outside programs (an editor, another agent) talk to OpenProgram over MCP.

## Overview

The MCP SDK is loaded when one of these is first used, not when the package
is: the Worker imports ``lazy_routes`` while it builds its app, and an
outside client may never connect (docs/reference/design/runtime/operations/startup-latency.html).

## Files in this directory

- **`auth.py`** — Independent file credential for the local stdio MCP server
- **`contracts.py`** — Public v1 MCP wrapper-tool contracts and local argument validation
- **`http_transport.py`** — Streamable HTTP MCP server transport (JSON-RPC + SSE over /v1/mcp and /api/mcp/http)
- **`lazy_routes.py`** — Mount the Streamable HTTP MCP endpoints without loading the MCP SDK
- **`oauth21.py`** — RFC 9728 / RFC 8414 / RFC 7591 / RFC 8707 / OAuth 2.1 PKCE HTTP endpoints for MCP & A2A
- **`server.py`** — Authenticated local MCP stdio server
- **`service.py`**
- **`tools.py`**

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
