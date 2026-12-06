# `openprogram/interfaces/sdk/`

> Client SDK — drive a running OpenProgram Worker from Python.

## Overview

Where ``from openprogram import Agent`` runs an agent inside this process,
this package talks to the Worker, the one the App, the Web UI and the TUI
use: a conversation started here shows in their sidebars, uses their
models, permissions and memory, and can be continued there.

```python
from openprogram.interfaces.sdk import OpenProgram

with OpenProgram() as op:
    result = op.session().run("Summarize README.md")
    print(result.text)
```

``AsyncOpenProgram`` is the same client for ``asyncio``. It wraps only the
Worker's public protocol (the WebSocket ``chat`` command and its frames,
``execution.command``, ``question.asked``, and the HTTP routes).

User page: docs/interfaces/sdk.html.
Design: docs/reference/design/integrations/client-sdk.html.

## Files in this directory

- **`app.py`** — unified CLI and stdio MCP application wrapper for Python functions (`App`)
- **`client.py`** — the asynchronous client: conversations, turns, approvals, Program runs
- **`connection.py`** — one authenticated connection to a Worker: its WebSocket and its HTTP routes
- **`errors.py`** — what a client call raises
- **`events.py`** — the typed events a turn or a Program run yields, and the results they end with
- **`sync.py`** — the blocking client: the asynchronous one on an event loop of its own

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
