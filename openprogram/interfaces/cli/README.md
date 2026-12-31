# `openprogram/interfaces/cli/`

> Python entry package for the OpenProgram CLI application.

## Files in this directory

- **`__main__.py`** — Run the Python CLI application with ``python -m openprogram.interfaces.cli``
- **`application.py`** — OpenProgram CLI
- **`build_info.py`** — Which commit an installed build was made from
- **`chat.py`** — Terminal chat for bare ``openprogram``
- **`help_language.py`** — The help of the command line in Chinese
- **`ink.py`** — Launch the Ink-based TUI front-end
- **`language.py`** — The language of the command line, decided once when a command starts
- **`parser.py`** — Top-level OpenProgram CLI argument grammar
- **`parser_domains.py`** — Argparse declarations for Wave A/B CLI domains
- **`terminal.py`** — How commands write on a terminal: marks, colour, columns and the live line
- **`usage.py`** — What a command line that cannot run as typed gets: a few lines, not the manual
- **`worker_client.py`** — JSON requests from CLI commands to the running worker

## Sub-packages

- **`commands/`** — Internal CLI subcommand handlers for :mod:`openprogram.interfaces.cli.application`
- **`print_mode/`** — Everything of an ``openprogram --print`` run: its input, session, one
- **`repl/`** — Internal Rich REPL implementation for :mod:`openprogram.interfaces.cli.chat`
- **`setup_sections/`** — The ``openprogram setup`` wizard

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
