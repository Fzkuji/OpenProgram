# `openprogram/interfaces/app/`

> Software as tools: Python functions as a command line for people and an MCP server for agents.

## Overview

Each function is defined once and registered on an ``App``:

    from openprogram import App

This package is the local half of the SDK beside ``Agent``; it imports no
client for a running Worker (that is :mod:`openprogram.interfaces.sdk`) and
loads ``argparse`` and ``mcp`` only when the command line or the MCP server
is built.

## Files in this directory

- **`app.py`** — The :class:`App`: Python functions defined once, run as a command line for
- **`cli.py`** — The command line of an :class:`~openprogram.interfaces.app.App`: one
- **`commands.py`** — What a command of an :class:`~openprogram.interfaces.app.App` takes, how its
- **`mcp_server.py`** — The stdio MCP server of an :class:`~openprogram.interfaces.app.App`: one tool

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
