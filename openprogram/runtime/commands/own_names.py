"""The slash names OpenProgram uses itself, in any of its interfaces.

The Web composer, the terminal and the Rich REPL each run commands of their
own before they ask the registry, and the worker has built-ins for all of
them. A command that comes from somewhere else under one of these names would
be listed and never run. It gets a free name instead: an imported one ends in
the app it is from (``/review-codex``, ``operations.app_import``), a plugin's
begins with the plugin (``/tidy-tools:review``, :func:`plugin_command`).

The clients are written in TypeScript, so the names are repeated here;
``tests/contracts/core/test_own_command_names.py`` compares them with the
clients' own lists.
"""
from __future__ import annotations

OWN_NAMES = frozenset("""
    ? agent agents aliases answer attach attended activation backup bell board branch branches btw c channel clear
    commit-message commit-push-pr compact compare computers config connections conns context continue continue-on copy cost decline
    deep-research delete detach diff doctor e effort exit export fast fetch-models fetch_models fork gateway goal h
    harness harnesses help hide-personal hooks import init jobs keybindings knowledge language login logout m machines mcp memory merge model
    models n new perm permission permissions persistent pr preview private profile programs project projects
    pull-requests q quit r redaction redo references remote-access rename research reset resume retry review rewind routine run running s
    sandbox scheduler search security-review session sessions share simple-view skill skills spawn steer stop storage style t task
    terminal-setup theme tools translate tree trust unattended undo usage vim voice w web welcome worktree worktrees
""".split())


def is_own(name: str) -> bool:
    """Whether ``/name`` runs something of OpenProgram's. The terminal reads a name in any case."""
    from . import registry

    folded = name.casefold()
    return folded in OWN_NAMES or folded in registry.builtin_names()


def plugin_command(plugin: str, name: str) -> str:
    """The name a plugin's command or skill has as a slash command."""
    return f"{plugin}:{name}" if is_own(name) else name


__all__ = ["OWN_NAMES", "is_own", "plugin_command"]
