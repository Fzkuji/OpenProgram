"""Software as tools: Python functions as a command line for people and an MCP server for agents.

Each function is defined once and registered on an ``App``:

    from openprogram import App

This package is the local half of the SDK beside ``Agent``; it imports no
client for a running Worker (that is :mod:`openprogram.interfaces.sdk`) and
loads ``argparse`` and ``mcp`` only when the command line or the MCP server
is built.
"""
from __future__ import annotations

from openprogram.interfaces.app.app import App
from openprogram.interfaces.app.commands import CommandArgumentError, CommandEntry

__all__ = ["App", "CommandArgumentError", "CommandEntry"]
