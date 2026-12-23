"""The :class:`App`: Python functions defined once, run as a command line for
people and as a stdio MCP server for agents."""
from __future__ import annotations

import threading
from types import MappingProxyType
from typing import Any, Callable, Mapping, Sequence, TextIO

from openprogram.host.cancellation import Cancelled
from openprogram.interfaces.app.commands import CommandEntry, build_entry


class App:
    """Define commands once and expose them as both a CLI and a stdio MCP server.

    ::

        app = App("research", "Search and summarize papers.")

        @app.command
        def search(query: str, limit: int = 5) -> list[dict]:
            \"\"\"Search papers.\"\"\"
            ...

        app.run()   # research search --query rag | research serve-mcp

    A command's parameters become its flags and its MCP tool's input schema.
    A parameter annotated ``threading.Event`` receives the cancel event, which
    Ctrl-C and an MCP client's cancellation set; ``check_cancelled()`` reads
    it too. (An unannotated parameter named ``signal`` or ``cancel`` receives
    it as well; annotated with a data type, as in ``signal: str``, it is an
    argument like any other.)
    """

    def __init__(self, name: str, description: str = "", *, version: str = "0.1.0") -> None:
        if not name or not isinstance(name, str):
            raise ValueError("App name must be a non-empty string.")
        self.name = name
        self.description = description
        self.version = version
        self._commands: dict[str, CommandEntry] = {}

    @property
    def commands(self) -> Mapping[str, CommandEntry]:
        """Read-only mapping of registered commands by name."""
        return MappingProxyType(self._commands)

    def add_command(
        self,
        fn: Callable[..., Any],
        *,
        name: str | None = None,
        description: str | None = None,
        search_hint: str | None = None,
        always_load: bool = False,
        render: Callable[[Any], str] | None = None,
        meta: Mapping[str, Any] | None = None,
    ) -> Callable[..., Any]:
        """Register a Python function as both a CLI subcommand and an MCP tool.

        ``render`` turns the result into text for people (``--json`` and MCP
        are unaffected). ``search_hint`` and ``always_load`` become the tool's
        ``anthropic/searchHint`` and ``anthropic/alwaysLoad`` ``_meta`` entries,
        which Claude's tool search reads; ``meta`` adds any other ``_meta``.

        A parameter whose annotation no flag or MCP argument can carry, a
        parameter named ``json`` or ``help``, and a name already taken raise here.
        """
        entry = build_entry(
            fn,
            name=name,
            description=description,
            search_hint=search_hint,
            always_load=always_load,
            render=render,
            meta=meta,
        )
        if entry.name in self._commands:
            raise ValueError(f"Command {entry.name!r} is already registered.")
        self._commands[entry.name] = entry
        return fn

    def command(
        self,
        fn: Callable[..., Any] | None = None,
        *,
        name: str | None = None,
        description: str | None = None,
        search_hint: str | None = None,
        always_load: bool = False,
        render: Callable[[Any], str] | None = None,
        meta: Mapping[str, Any] | None = None,
    ) -> Callable[..., Any]:
        """Decorator registering a function on this :class:`App`."""
        options = dict(
            name=name,
            description=description,
            search_hint=search_hint,
            always_load=always_load,
            render=render,
            meta=meta,
        )
        if fn is not None:
            return self.add_command(fn, **options)

        def _decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            return self.add_command(func, **options)

        return _decorator

    def schema(self, command_name: str | None = None) -> dict[str, Any]:
        """Return the JSON Schema descriptor for all commands (or one command)."""
        if command_name is not None:
            return self._entry(command_name).schema_dict()
        return {
            "name": self.name,
            "description": self.description,
            "commands": [entry.schema_dict() for entry in self._commands.values()],
        }

    def _entry(self, name: str) -> CommandEntry:
        entry = self._commands.get(name)
        if entry is None:
            raise KeyError(f"Unknown command: {name!r}")
        return entry

    def call(self, name: str, arguments: Mapping[str, Any] | None = None) -> Any:
        """Run a command by name and return its result.

        ``arguments`` are checked as the command line and MCP check them
        (:class:`~openprogram.interfaces.app.CommandArgumentError` when they do
        not fit). An ``async`` command runs to completion here as well, also
        from code that runs an event loop; there ``await acall(...)`` avoids
        blocking it.
        """
        entry = self._entry(name)
        kwargs = entry.validate(arguments)
        return entry.invoke(kwargs, threading.Event())

    async def acall(self, name: str, arguments: Mapping[str, Any] | None = None) -> Any:
        """Run a command by name from async code and return its result.

        An ``async`` command is awaited; a plain one runs in a worker thread.
        Cancelling the awaiting task sets the command's cancel event.
        """
        entry = self._entry(name)
        kwargs = entry.validate(arguments)
        return await entry.ainvoke(kwargs, threading.Event())

    def build_parser(self):
        """Construct the stdlib ``argparse`` parser from registered command schemas."""
        from openprogram.interfaces.app.cli import build_parser

        return build_parser(self)

    def main(
        self,
        argv: Sequence[str] | None = None,
        *,
        stdout: TextIO | None = None,
        stderr: TextIO | None = None,
    ) -> int:
        """Parse CLI arguments, execute the selected subcommand, and return an exit code."""
        from openprogram.interfaces.app.cli import main

        return main(self, argv, stdout=stdout, stderr=stderr)

    def run(self, argv: Sequence[str] | None = None) -> None:
        """Execute the CLI and exit with its status code."""
        raise SystemExit(self.main(argv))

    def build_mcp_server(self):
        """Construct an ``mcp.server.Server`` exposing all registered commands."""
        from openprogram.interfaces.app.mcp_server import build_server

        return build_server(self)

    async def serve_mcp_stdio(self) -> None:
        """Run the MCP stdio loop for this :class:`App`."""
        import io

        import anyio
        from mcp.server.stdio import stdio_server

        from openprogram.host._platform.environment import private_stdin

        server = self.build_mcp_server()
        # The programs a command starts must not inherit the pipe the protocol arrives on.
        reader = io.TextIOWrapper(private_stdin(), encoding="utf-8", errors="replace")
        async with stdio_server(stdin=anyio.wrap_file(reader)) as (read_stream, write_stream):
            await server.run(
                read_stream,
                write_stream,
                server.create_initialization_options(),
            )

    def serve_mcp(self) -> int:
        """Run the stdio MCP server synchronously until EOF or cancellation."""
        import anyio

        try:
            anyio.run(self.serve_mcp_stdio)
        except (Cancelled, KeyboardInterrupt):
            return 130
        return 0


__all__ = ["App"]
