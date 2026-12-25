# `openprogram/extensions/mcp/`

> MCP (Model Context Protocol) client integration.

## Overview

External MCP servers are listed in ``~/.openprogram/mcp_servers.json``. A
remote one is connected on worker startup; a local one is started then only
if its tools are not known yet, otherwise at its first request. Their
``tools/list`` output is wrapped as :class:`~openprogram.agent.types.AgentTool` and
registered in the shared registry so the LLM sees them alongside
``@function``-decorated local tools.

Design mirrors opencode's MCP client (TypeScript), translated to Python:

  * Started when needed: ``load_mcp_servers()`` lists a local server from
    its kept tool list (``tool_cache.py``) and waits in a managed
    background task for ``initialize`` + ``tools/list`` of the others.
    Core worker readiness does not wait for optional MCP startup.
  * Persistent connections: a supervisor task per server holds the
    ``stdio_client`` + ``ClientSession`` async-context-manager pair
    until the server is stopped or nothing used it for a while. Reduces per-call latency vs. respawn-
    on-every-call, and matches the protocol's intent (servers may
    push notifications, list_resources changes, etc.).
  * Namespaced tool names: ``{server}__{tool}`` (double underscore),
    chosen so the tool names stay valid under OpenAI's tool-name
    regex (no colons). Collisions across servers are still possible
    if two servers expose identically-named tools — last one wins
    in the registry, matching the rest of the framework.

Public surface:

  * :func:`load_mcp_servers` — call from worker startup
  * :func:`shutdown_mcp_servers` — call from worker shutdown
  * :func:`server_status` — diagnostic status dump (for the webui)

The MCP server, through which outside programs talk to OpenProgram, is an
interface: ``openprogram.interfaces.mcp_server``.

## Files in this directory

- **`adapter.py`** — Translate between MCP wire types and our AgentTool framework types
- **`apps.py`** — MCP Apps: a tool's interactive HTML view, shown in the chat
- **`authorization_servers.py`** — Where authorization servers of large makers differ from what the MCP SDK expects
- **`background.py`** — Long MCP tool calls go on in the background of their conversation
- **`client.py`** — Single MCP server client
- **`config.py`** — Config schema + loader for MCP servers
- **`connectors.py`** — Services the MCP page connects with one button
- **`disclosure.py`** — What of a server's address and failures is shown
- **`elicitation.py`** — Client-side MCP 2025-11-25 Elicitation (Form Mode & URL Mode) handler and pending registry
- **`oauth_flow.py`** — Browser-based OAuth 2.1 PKCE flow plumbing for remote MCP servers
- **`pinning.py`** — MCP supply-chain tool-poisoning detection and cryptographic digest pinning integration
- **`progress.py`** — What a running call says of itself (``notifications/progress``), for its row in the chat
- **`registry.py`** — Manager for the set of MCP servers attached to this worker
- **`remote_hub.py`** — Another computer's OpenProgram's MCP hub, as a server of OpenProgram's MCP page
- **`sampling.py`** — Sampling
- **`scope.py`** — Which conversations a server of ``mcp_servers.json`` is there for
- **`standalone.py`** — Standalone MCP client connections for scripts using ``openprogram.mcp``
- **`token_storage.py`** — File-backed ``TokenStorage`` for the MCP SDK's ``OAuthClientProvider``,
- **`tool_cache.py`** — What each local MCP server last listed, kept so that it need not run to be offered

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
