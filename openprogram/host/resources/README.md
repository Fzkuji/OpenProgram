# `openprogram/host/resources/`

> Shared resource contracts and provider dispatch.

## Overview

``registry`` is built, with the built-in providers, on first use: registering
checks each action's JSON Schema, which loads jsonschema, and the server
imports modules of this package for routes before it binds its port.

## Files in this directory

- **`background_browser.py`** — The browser the runtime starts itself, with no window, when no App window can open a page
- **`browser_pages.py`** — The browser pages' rows in the session resource database when the Worker that held them is gone
- **`conversation_changes.py`** — Telling a conversation's windows that its resources list changed
- **`desktop_link.py`** — The link between the core and the desktop windows a client keeps open
- **`native_window.py`** — The native app window an Agent operates, for the conversation's preview
- **`page_pdf.py`** — An HTML page printed to a PDF, by a browser that shows no window
- **`pinned.py`** — Resources a person added to a conversation by hand
- **`registry.py`** — Capability validation and dispatch; providers retain execution authority
- **`session.py`** — Session-attributed resource uses reported by integrations, not host discovery
- **`terminal.py`** — Single-use invocation tickets for the existing native Desktop terminals
- **`workbench_files.py`** — The workbenches (JSON Canvas ``.canvas`` files) in a project folder

## Sub-packages

- **`providers/`** — Built-in resource adapters; an application adds its own provider when it loads

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
