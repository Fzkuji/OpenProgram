# `openprogram/operations/app_import/`

> Bring the setup of other agents on this computer over in one step.

## Overview

Claude Code, Claude Desktop, Codex, Cursor, Antigravity and Hermes keep MCP
servers, skills, commands, plugins, hooks, instructions, memories and
settings in files of their own, and projects hold servers and rule files for
them. :func:`scan` lists what is there and what of it is here already,
:func:`preview` shows one item, :func:`bring` copies those the person chose,
and :func:`undo` takes an import back. The files of the other apps are read
and never written.

  * ``found``           — one item, and what is known of it.
  * ``servers``         — an MCP server of another app as an entry of
                          ``mcp_servers.json``, with and without its secrets.
  * ``rules``           — permission rules of Claude Code and Codex.
  * ``hooks``           — their hooks.
  * ``models``          — the model they are set to.
  * ``plugin_packages`` — their plugins.
  * ``desktop_extensions`` — the extensions installed in Claude Desktop.
  * ``project_folders`` — the servers and rule files in the folders of projects.
  * ``sources``         — where each app keeps what.
  * ``writers``         — how each kind is found here, written and taken back.
  * ``journal``         — what was brought over, for updates and undo.
  * ``bringing``        — the listing, the import and its undo.
  * ``previews``        — what an item would bring, as text.
  * ``command``         — ``/import`` in a conversation.

Secrets are named in the listing and copied only for the items the person
names in ``with_secrets``. Conversations have their own import
(``state.store.session.external_import``).

## Files in this directory

- **`bringing.py`** — The listing of what other apps have, the import of what the person chose, and its undo
- **`command.py`** — ``/import`` in a conversation: what other agents on this computer have, brought over from there
- **`desktop_extensions.py`** — The extensions installed in Claude Desktop, as the MCP servers they are
- **`found.py`** — One thing another app has that can be brought over
- **`hooks.py`** — The hooks of Claude Code, Codex and Cursor as entries of the setting ``hooks``
- **`journal.py`** — What was brought over, kept so that it can be updated and undone
- **`models.py`** — The model another agent is set to, when OpenProgram offers it too
- **`plugin_packages.py`** — The plugins installed in Claude Code and Codex, as plugins here
- **`previews.py`** — What an item would bring, as text a person can read before choosing it
- **`project_folders.py`** — What the folders of projects hold for an agent that works there: servers, rule files and permissions
- **`rules.py`** — What another agent may do without a question, as permission rules and modes here
- **`servers.py`** — An MCP server of another app as an entry of ``mcp_servers.json``
- **`sources.py`** — Where each app keeps its setup, read as :class:`~.found.Found` items
- **`writers.py`** — How each kind is found here, written and taken back

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
