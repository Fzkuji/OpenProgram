"""Scan command source directories and yield parsed entries.

Phase-1 scope: user (L4) + project (L5) layers. Plugins (L1), MCP
(L2) and skills (L3) plug into the registry through other adapters,
not this scanner.

Path safety: ``realpath`` is resolved and the result must live under
one of the trusted roots (user state dir or the project's folder). Symlinks
pointing outside are dropped. Directory traversal in glob patterns
(``..``) is prevented by anchoring ``Path.rglob`` at the trusted root.

A project's command file is a prompt somebody else wrote. Until the person
trusts its text it is no command (``state.safeguards.project_files``).
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from openprogram.state.files.text_encoding import text_or_none
from openprogram.state.safeguards.project_files import ProjectFile

from .frontmatter import ParsedCommand, parse


@dataclass
class LoadedCommand:
    spec: ParsedCommand
    source: str                # "user" | "project"
    source_label: str          # short tag for the UI ("(user)", "(project)")
    path: str                  # absolute file path (for diagnostics)
    text: str                  # the whole file, front matter included


def user_commands_dir() -> Path:
    """User-level commands live next to plugins under
    ``~/.openprogram/``, not under the profile-specific state dir —
    user-authored prompt templates are tied to the human, not to a
    profile."""
    from openprogram.state.paths import get_state_dir
    root = Path(get_state_dir())
    root.mkdir(parents=True, exist_ok=True)
    return root / "commands"


def project_commands_dir(project: Path) -> Path:
    return Path(project) / ".openprogram" / "commands"


def _safe_iter(root: Path) -> Iterable[Path]:
    """Yield ``.md`` files under ``root`` whose realpath stays inside
    ``root``. Drops anything that resolves outside (symlink attacks)."""
    if not root.is_dir():
        return
    root_real = root.resolve()
    for p in sorted(root.rglob("*.md")):
        try:
            real = p.resolve()
        except OSError:
            continue
        try:
            real.relative_to(root_real)
        except ValueError:
            continue
        yield p


def _load_dir(root: Path, source: str, label: str) -> list[LoadedCommand]:
    out: list[LoadedCommand] = []
    for md in _safe_iter(root):
        # One file that is no text must not take the other commands away.
        text = text_or_none(md)
        if text is None:
            continue
        spec = parse(text, default_name=md.stem)
        out.append(LoadedCommand(
            spec=spec, source=source, source_label=label, path=str(md.resolve()), text=text,
        ))
    return out


def load_user() -> list[LoadedCommand]:
    return _load_dir(user_commands_dir(), "user", "(user)")


def _in_project(project: Path) -> list[LoadedCommand]:
    root = project_commands_dir(project)
    # A repository can hold links: one out of the project is not its folder,
    # and following it could walk any part of this computer.
    if not root.is_dir() or not root.resolve().is_relative_to(Path(project).resolve()):
        return []
    return _load_dir(root, "project", "(project)")


def _project_file(command: LoadedCommand) -> ProjectFile:
    return ProjectFile("command", command.spec.name, command.path, command.text, command.spec.description)


def project_files(project: Path) -> list[ProjectFile]:
    """Every command file of a project, trusted or not."""
    return [_project_file(command) for command in _in_project(project)]


def load_project(project: Path) -> list[LoadedCommand]:
    """The commands of a project whose text the person trusts."""
    return [command for command in _in_project(project) if _project_file(command).refusal is None]


def refusal(name: str, project: Path) -> str | None:
    """Why ``name`` (or an alias) is no command, when a file of the project defines it."""
    name = name.removeprefix("(project)")
    return next((why for command in _in_project(project)
                 if name == command.spec.name or name in command.spec.aliases
                 if (why := _project_file(command).refusal) is not None), None)
