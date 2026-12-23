"""A project a test's conversation belongs to, without the registry of projects."""
from __future__ import annotations

from types import SimpleNamespace


def bind_project(monkeypatch, folder, *, id: str = "p") -> SimpleNamespace:
    """Make ``folder`` the project of every conversation."""
    from openprogram.state.store import project as projects
    from openprogram.state.store.project import location

    project = SimpleNamespace(id=id, path=str(folder), is_default=False, machine_id="",
                              directory_identity="", location_revision=0)
    monkeypatch.setattr(projects, "project_for_session", lambda _session_id: project)
    monkeypatch.setattr(location, "bound_execution_state", lambda _project: None)
    return project
