"""What the folders of projects hold for an agent that works there: servers and rule files.

A server of ``.mcp.json`` (Claude Code), ``.cursor/mcp.json`` or
``.codex/config.toml`` is brought over for that project alone
(``extensions.mcp.scope``), and a rule file is used where it is
(``prompt_assembly.project_rules``). Someone else may have written both into
the repository, so neither is ticked before the person chooses.

The folders are the projects OpenProgram has and those Claude Code and Codex
worked in, as far as they are on this computer.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Iterator

from openprogram.runtime.context.prompt_assembly import project_rules

from .found import PROJECTS, RULE_FILE, Found

MAX_FOLDERS = 200
#: The files with a project's servers, and the key they are under.
_SERVER_FILES = ((".mcp.json", "mcpServers"), (".cursor/mcp.json", "mcpServers"), (".codex/config.toml", "mcp_servers"))


def _folders(unreadable: Any) -> Iterator[Path]:
    from openprogram.state.store.project import project_store

    from .sources import claude_document, codex_config

    named = [project.path for project in project_store.list_projects()
             if project.path and not project.is_default and not project.hidden]
    for document in (claude_document(unreadable)[1], codex_config(unreadable)[1]):
        projects = document.get("projects")
        named += [str(folder) for folder in projects] if isinstance(projects, dict) else []
    seen: set[Path] = set()
    home = Path.home().resolve()
    for name in named:
        # A share or another system's folder is not looked for: that can take minutes.
        if os.name == "nt" and str(name).startswith(("\\\\", "//")) or not os.path.isabs(name):
            continue
        try:
            folder = Path(name).resolve()
            here = folder.is_dir()
        except OSError:
            continue
        if here and folder != home and folder not in seen and len(seen) < MAX_FOLDERS:
            seen.add(folder)
            yield folder


def read(unreadable: Any) -> Iterator[Found]:
    import json
    import tomllib

    from .sources import _document, _servers

    for folder in _folders(unreadable):
        for place, key in _SERVER_FILES:
            parse: Any = tomllib.loads if place.endswith(".toml") else json.loads
            path = folder / place
            if path.is_file():
                yield from _servers(PROJECTS, _document(PROJECTS, path, unreadable, parse).get(key), path,
                                    folder=str(folder), key=place)
        for rule in project_rules.available(folder):
            files = ", ".join(rule.globs)
            yield Found(PROJECTS, RULE_FILE, f"{rule.path}@{folder}", rule.path, str(folder / rule.path),
                        detail=" · ".join(filter(None, (project_rules.OWNERS[rule.owner], files, rule.about)))[:200],
                        payload=rule, folder=str(folder), suggested=False,
                        notes=[{"code": f"rule_{rule.applies}"}] if rule.applies != "always" else [])
