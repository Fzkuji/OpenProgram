"""Bring the setup of other agents on this computer over in one step.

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
"""
from __future__ import annotations

from .bringing import bring, history, scan, undo
from .found import APPS, KINDS, Found
from .previews import preview

__all__ = ["APPS", "KINDS", "Found", "bring", "history", "preview", "scan", "undo"]
