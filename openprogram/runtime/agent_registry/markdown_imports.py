"""Agents defined as Markdown files by other tools, read as read-only Agents.

Claude Code keeps sub-agents in ``.claude/agents/<name>.md`` (in a project
and in the home folder), and the cross-tool convention puts them in
``.agents/agents/<name>.md``. Each file is YAML frontmatter (``name``,
``description``, ``tools``, ``model``, ``isolation``) followed by the
system prompt. Kimi CLI reads its peers' agent files the same way, so a
project's agents work in every tool that opens it.

Such a file becomes an Agent other agents may start with
``agent(agent="<name>")``, listed in the agent tool's roster. One in a
project is instructions somebody else wrote: it is an Agent only once the
person trusts its text (``state.safeguards.project_files``). Its id is
``md:<file stem>``. It is never written: the registry's writes read the
saved records only (``manager._read_agent``), so update, delete and
set-default report it as not found, and the person keeps editing the file
itself. To change it inside OpenProgram, duplicate it into a saved Agent.

What maps: ``tools`` (Claude Code names such as ``Read`` or ``Bash`` become
the matching tools; names with no match are dropped, and no field means
every tool), ``model`` only as ``provider/model`` (``sonnet`` and
``inherit`` leave the conversation's model), and ``isolation``. A file
without frontmatter, a name or a description is skipped.

Design: docs/reference/design/runtime/collaboration/agent-collaboration.html.
"""
from __future__ import annotations

import itertools
import logging
import os
import re
from pathlib import Path
from typing import Iterator, Optional

from openprogram.runtime.agent_registry import manager
from openprogram.state.files.text_encoding import text_or_none
from openprogram.state.safeguards.project_files import ProjectFile

_log = logging.getLogger(__name__)

ID_PREFIX = "md:"
#: Folders searched under the project root and the home folder.
AGENT_DIRS = (".claude/agents", ".agents/agents")
#: Files read in a project and Agents found in all: a repository can hold any
#: number, and each one read is parsed and hashed whether it is trusted or not.
MAX_FILES = 50
MAX_BYTES = 64_000

_FRONTMATTER = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?(.*)\Z", re.DOTALL)
_STEM = re.compile(r"[^a-z0-9_-]+")

# Claude Code's tool names, and the shared lowercase ones, to OpenProgram's.
_TOOL_NAMES = {
    "read": ["read"], "write": ["write"], "edit": ["edit"], "multiedit": ["edit"],
    "glob": ["glob"], "grep": ["grep"], "ls": ["list"], "list": ["list"],
    "bash": ["bash"], "webfetch": ["web_fetch"], "web_fetch": ["web_fetch"],
    "websearch": ["web_search"], "web_search": ["web_search"],
    "notebookedit": ["notebook_edit"], "todowrite": ["task_start", "task_step"],
    "task": ["agent"], "agent": ["agent"],
}


def is_import(agent_id: str) -> bool:
    return isinstance(agent_id, str) and agent_id.startswith(ID_PREFIX)


def _home() -> Path:
    return Path(os.path.expanduser("~"))


def _folder_of_turn() -> Optional[str]:
    """The folder this turn works in."""
    try:
        from openprogram.state.worktree.context import current_worktree_path
        base = current_worktree_path()
    except Exception:  # noqa: BLE001
        base = None
    if not base:
        try:
            from openprogram.state.paths import get_default_workdir
            base = get_default_workdir()
        except Exception:  # noqa: BLE001
            base = None
    return base or None


def _project_folders(base: str | os.PathLike) -> list[Path]:
    """``base`` and the folders above it, up to its git root; the home
    folder and what is above it are no project's."""
    folders: list[Path] = []
    here, home = Path(base).expanduser(), _home()
    for folder in (here, *here.parents):
        if folder == home:
            break
        folders.append(folder)
        if (folder / ".git").exists():
            break
    return folders


def _tools(raw: object) -> dict:
    if raw is None:
        return {"mode": "automatic"}
    names = raw.split(",") if isinstance(raw, str) else raw if isinstance(raw, list) else []
    allowed: list[str] = []
    for name in names:
        key = str(name).strip().split("(", 1)[0].strip().lower()
        for tool in _TOOL_NAMES.get(key, ()):
            if tool not in allowed:
                allowed.append(tool)
    return {"mode": "selected", "allowed": allowed} if allowed else {"mode": "none"}


def _read(path: Path) -> Optional[tuple[str, manager.AgentSpec]]:
    """The text of ``path`` and the read-only Agent it defines, or None when
    it defines none."""
    try:
        if path.stat().st_size > MAX_BYTES:
            return None
    except OSError:
        return None
    text = text_or_none(path)
    if text is None:
        return None
    match = _FRONTMATTER.match(text)
    if not match:
        return None
    try:
        import yaml
        meta = yaml.safe_load(match.group(1))
    except Exception:  # noqa: BLE001 - not an agent file
        return None
    if not isinstance(meta, dict):
        return None
    name = str(meta.get("name") or "").strip()
    description = " ".join(str(meta.get("description") or "").split())
    stem = _STEM.sub("-", path.stem.lower()).strip("-")
    if not name or not description or not stem:
        return None
    model = str(meta.get("model") or "").strip()
    provider, _, model_id = model.partition("/") if "/" in model else ("", "", "")
    isolation = str(meta.get("isolation") or "").strip().lower()
    return text, manager.AgentSpec(
        id=f"{ID_PREFIX}{stem}", name=name, description=description,
        system_prompt=match.group(2).strip(), tools=_tools(meta.get("tools")),
        model=manager.AgentModelRef(provider=provider, id=model_id),
        thinking_effort="", delegation="on",
        isolation=isolation if isolation in ("worktree", "none") else "",
        memory=manager.validate_memory_config({"mode": "off"}),
        skills={"disabled": [], "allowed": [], "categories": []},
    )


def _agent_files(root: Path) -> Iterator[Path]:
    for folder in AGENT_DIRS:
        directory = root / folder
        try:
            yield from sorted(directory.glob("*.md")) if directory.is_dir() else []
        except OSError:
            continue


def _in_project(base: str | os.PathLike) -> Iterator[tuple[ProjectFile, manager.AgentSpec]]:
    """The Agents of the project ``base`` lies in, the nearest folder first,
    whether trusted or not, in its first ``MAX_FILES`` files. A repository can
    hold links: one that leads out of it is left out."""
    folders = _project_folders(base)
    paths = itertools.chain.from_iterable(map(_agent_files, folders))
    for path in itertools.islice(paths, MAX_FILES):
        try:
            file = path.resolve()
            if not file.is_relative_to(folders[-1].resolve()):
                continue
        except (OSError, RuntimeError):
            continue
        if (read := _read(path)) is not None:
            text, spec = read
            yield ProjectFile("agent", spec.name, str(file), text, spec.description), spec


def project_files(project: str | os.PathLike) -> list[ProjectFile]:
    """Every Agent file of a project, trusted or not."""
    return [file for file, _spec in _in_project(project)]


def list_imports() -> list[manager.AgentSpec]:
    """Every Markdown Agent found: the trusted ones of the project this turn
    works in, the nearest folder first, then those of the home folder. A
    later file with an id already found is ignored (a project's own wins
    over home)."""
    base = _folder_of_turn()
    found: dict[str, manager.AgentSpec] = {}
    in_project = (spec for file, spec in _in_project(base) if file.refusal is None) if base else ()
    at_home = (read[1] for path in _agent_files(_home()) if (read := _read(path)) is not None)
    for spec in itertools.chain(in_project, at_home):
        if len(found) >= MAX_FILES:
            break
        found.setdefault(spec.id, spec)
    return list(found.values())


def get(agent_id: str) -> Optional[manager.AgentSpec]:
    if not is_import(agent_id):
        return None
    return next((spec for spec in list_imports() if spec.id == agent_id), None)


__all__ = ["AGENT_DIRS", "ID_PREFIX", "get", "is_import", "list_imports", "project_files"]
