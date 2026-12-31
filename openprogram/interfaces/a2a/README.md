# `openprogram/interfaces/a2a/`

> Agent2Agent (A2A v0.3/v1.0) server, streaming executor, client & discovery routes.

## Files in this directory

- **`client.py`** — Outbound SSRF-safe A2A v0.3/v1.0 agent card discovery & RPC/SSE client
- **`executor.py`** — A2A JSON-RPC executor, SSE event bus, DLP filtering & SSRF-safe push delivery
- **`protocol.py`** — A2A v0.3/v1.0 AgentCard, Message, Artifact & SSE event schemas/helpers
- **`routes.py`** — FastAPI HTTP & SSE routes for A2A v0.3/v1.0 & MCP Elicitation management
- **`runtime_adapter.py`** — Production A2A runtime adapter binding A2A tasks to canonical OpenProgram agent turns

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
