# `openprogram/interfaces/sdk/`

> Client SDK — drive a running OpenProgram Worker from Python.

## Overview

Where ``from openprogram import Agent`` runs an agent inside this process,
this package talks to the Worker, the one the App, the Web UI and the TUI
use: a conversation started here shows in their sidebars, uses their
models, permissions and memory, and can be continued there.

    from openprogram.interfaces.sdk import OpenProgram

    with OpenProgram() as op:
        result = op.session().run("Summarize README.md")
        print(result.text)

``AsyncOpenProgram`` is the same client for ``asyncio``. It wraps only the
Worker's public protocol (the WebSocket ``chat`` command and its frames,
``execution.command``, ``question.asked``, and the HTTP routes); see
docs/interfaces/sdk.html and
docs/reference/design/integrations/client-sdk.html.

Conversations are methods of the client; everything else the Worker keeps
is a namespace of it, one per kind of resource::

    op.sandboxes.create(image="python:3.12")
    op.workflows.runs.signal(run_id, "approved")
    for event in op.events.stream(session_ids=[sid]):
        ...

``resources/`` holds the asynchronous namespaces and ``sync_resources`` their
blocking twins, generated from them. The flat names of earlier releases
(``op.create_sandbox``) still work and warn.

The package imports no server code, so it works against a Worker of
another installation or another computer (``url=`` and ``token=``).

## Files in this directory

- **`_flat_names.py`** — The flat method names the clients had before the resource namespaces, kept as deprecated aliases
- **`_loop.py`** — The private event loop the blocking client runs the asynchronous one on
- **`app.py`** — Moved to :mod:`openprogram.interfaces.app`; this module keeps older imports working
- **`client.py`** — The asynchronous client: conversations, turns and Program runs on a Worker
- **`connection.py`** — One authenticated connection to a Worker: its WebSocket and its HTTP routes
- **`errors.py`** — What the client SDK raises
- **`events.py`** — The typed events a turn or a Program run yields, and the results they end with
- **`middleware.py`** — Client middleware and structured-output helpers
- **`run_client.py`** — Deprecated: the headless run client, now part of :class:`AsyncOpenProgram`
- **`sync.py`** — The blocking client: the asynchronous one on an event loop of its own
- **`sync_resources.py`** — The blocking resource namespaces of :class:`OpenProgram`
- **`turn_admission.py`** — One chat request's ownership, acknowledgement deadline and permitted retransmission

## Sub-packages

- **`resources/`** — The Worker's resources as namespaces of a client: ``op.sandboxes.create()``, ``op.mesh.tunnels.open()``

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
