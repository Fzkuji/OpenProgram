# `openprogram/operations/app_import/`

> Bring the setup of other agents on this computer over in one step.

## Overview

Claude Code, Codex, Cursor, Antigravity and Hermes keep MCP servers, skills,
commands, instructions, memories and settings in files of their own.
:func:`scan` lists what is there and what of it is here already;
:func:`bring` copies the items the person chose. The files of the other
apps are read and never written.

  * ``found``    — one item, and what is known of it.
  * ``servers``  — an MCP server of another app as an entry of
                   ``mcp_servers.json``, with and without its secrets.
  * ``sources``  — where each app keeps what.
  * ``bringing`` — what is here already, and the writes.

Secrets are named in the listing and copied only for the items the person
names in ``with_secrets``. Conversations have their own import
(``state.store.session.external_import``).

## Files in this directory

- **`bringing.py`** — What is here already, and the copying of what the person chose
- **`found.py`** — One thing another app has that can be brought over
- **`servers.py`** — An MCP server of another app as an entry of ``mcp_servers.json``
- **`sources.py`** — Where each app keeps its setup, read as :class:`~.found.Found` items

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
