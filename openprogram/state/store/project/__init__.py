"""Project entity layer.

Group ② of ``store/`` (see ``store/README.md`` and
``docs/design/memory/overview.md`` / ``file-management.md``). Treats the user's
working directory as a git-backed *project* and records the agent's
per-turn edits there as attributable commits.

Modules:
  * ``project_store``   — Project + ProjectGit (safe auto-init,
                          agent-attributed commits / Strategy A, and the
                          reset/revert-of-a-commit primitive), and what
                          can be done with a project.
  * ``registry``        — one ``project.json`` for each project.

The turn-end commit of the agent's edits (rules A/B, default-on) is
``openprogram.state.project_commit``: it also asks the worktrees, which sit
above the store.

``from openprogram.state.store.project import ProjectGit, resolve_project`` etc.
"""
from .project_store import (
    Project,
    ProjectGit,
    ProjectStoreError,
    DEFAULT_PROJECT_ID,
    projects_dir,
    list_projects,
    get_project,
    get_default_project,
    resolve_project,
    conversation_ids,
    conversations_by_project,
    relocate_project,
    project_for_session,
    ensure_footprint_ignored,
    set_location_state,
)

__all__ = [
    "Project",
    "ProjectGit",
    "ProjectStoreError",
    "DEFAULT_PROJECT_ID",
    "projects_dir",
    "list_projects",
    "get_project",
    "get_default_project",
    "resolve_project",
    "conversation_ids",
    "conversations_by_project",
    "relocate_project",
    "set_location_state",
    "project_for_session",
    "ensure_footprint_ignored",
]
