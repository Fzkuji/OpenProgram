"""Bring the setup of other agents on this computer over in one step.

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
"""
from __future__ import annotations

from .bringing import bring, scan
from .found import APPS, KINDS, Found

__all__ = ["APPS", "KINDS", "Found", "bring", "scan"]
