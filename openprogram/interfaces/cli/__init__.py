"""Python entry package for the OpenProgram CLI application."""

from openprogram.host._platform import lean_imports as _lean_imports, process_launcher as _process_launcher

# Before anything imports httpx: every command and the Worker start here.
_lean_imports.install()
# Before anything starts a command.
_process_launcher.install()

from openprogram.interfaces.cli.application import build_parser, main  # noqa: E402

__all__ = ["build_parser", "main"]
