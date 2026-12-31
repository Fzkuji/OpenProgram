# `openprogram/runtime/commands/`

> Unified slash-command system.

## Overview

Sources merged into one registry (low → high priority; later wins):

  L0 builtin   — hardcoded in code (registered via ``register_builtin``)
  L1 plugin    — plugin.json ``entrypoints.commands``
  L2 mcp       — MCP server ``list_prompts()`` (auto-injected)
  L3 skill     — skills/<name>/SKILL.md     (auto-injected)
  L4 user      — ~/.openprogram/commands/**/*.md
  L5 project   — <project>/.openprogram/commands/**/*.md

``<project>`` is the folder of the conversation's project, which every read
takes as ``project=``: its trusted command files and its trusted skills are added for
that call. The Worker's own folder is never read.

Every front-end reads this one table — there is no second command
list anywhere:

* Web composer — ``GET /api/commands`` for the menu, ``POST
  /api/commands/invoke`` to render; the rendered body lands in the
  textarea.
* Ink TUI — same two endpoints against the worker; TUI-local actions
  (theme, pickers, ...) stay in ``apps/cli/src/commands/``, everything
  else expands into the chat turn.
* Rich REPL — registers its local actions into the builtin layer
  (``openprogram/interfaces/cli/repl/handlers.py:register_repl_builtins``) and
  dispatches every ``/slash`` through ``dispatch.invoke``; ``/help``
  is rendered from ``list_all()``.

See ``docs/reference/design/cli/slash-commands.html`` for the full design.

## Files in this directory

- **`commit_message.py`** — Read-only commit-message generation (``/commit-message``)
- **`directory_references.py`** — ``/references``: list, add, remove and refresh directory references
- **`dispatch.py`** — Resolve + render a slash-command invocation into the next action
- **`frontmatter.py`** — Frontmatter parsing for command files
- **`hooks.py`** — ``/hooks``: the commands that run at an event (the setting ``hooks``), listed, switched, removed and dry-run tested
- **`interface_view.py`** — ``/simple-view [on|off]`` and ``/hide-personal [on|off]``
- **`keybindings.py`** — ``/keybindings``: show or change keyboard shortcuts
- **`loader.py`** — Scan command source directories and yield parsed entries
- **`own_names.py`** — The slash names OpenProgram uses itself, in any of its interfaces
- **`permissions.py`** — ``/permissions`` built-in slash command: interactive 10-layer permission decision inspector
- **`registry.py`** — Process-wide merge of every command source
- **`template.py`** — Render a command body with user-supplied arguments and env
- **`terminal_setup.py`** — ``/terminal-setup [apply] [TERMINAL]``: Shift+Enter for the terminal OpenProgram runs in
- **`usage_report.py`** — ``/usage [DAYS]``: where the tokens went, from the usage ledger
- **`vim_mode.py`** — ``/vim [on|off]``: Vim keybindings for the prompt input
- **`workflow_prompts.py`** — Built-ins that become a model turn: ``/review``, ``/security-review``, ``/commit-push-pr`` and ``/translate``

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
