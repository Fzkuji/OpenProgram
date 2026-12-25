"""Which conversations a server of ``mcp_servers.json`` is there for.

An entry with ``"projects": [<project id>, ...]`` serves the conversations of
those projects only, as a ``.mcp.json`` in a project's folder does for Claude
Code. Its tools, resources and prompts are not offered in any other
conversation, nor to other agents through the gateway. Without the key it
serves every conversation.
"""
from __future__ import annotations

from typing import Any, Optional

from .config import MCPServerConfig


def serves(config: MCPServerConfig, project_id: Optional[str]) -> bool:
    return not config.projects or project_id in config.projects


def serves_here(config: MCPServerConfig) -> bool:
    """Whether the running conversation may use the server."""
    if not getattr(config, "projects", None):
        return True
    from openprogram.state.store.project.current import current_project

    project = current_project()
    return project is not None and project.id in config.projects


def folders(config: MCPServerConfig) -> Optional[list[str]]:
    """The folders of the projects the server is limited to, ``None`` for a server of every project."""
    if not config.projects:
        return None
    from openprogram.state.store.project import project_store

    found = (project_store.get_project(ident) for ident in config.projects)
    return [str(project.path) for project in found if project is not None and project.path]


def shown_projects(config: MCPServerConfig) -> list[dict[str, Any]]:
    """The projects by id and name, for a listing of the servers."""
    if not config.projects:
        return []
    from openprogram.state.store.project import project_store

    rows = []
    for ident in config.projects:
        project = project_store.get_project(ident)
        rows.append({"id": ident, "name": project.name if project is not None else "",
                     "path": str(project.path or "") if project is not None else ""})
    return rows
