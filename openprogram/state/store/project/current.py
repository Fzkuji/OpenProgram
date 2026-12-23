"""The project of the conversation this code runs for.

A Worker serves conversations of many projects from one process, whose own
working directory belongs to none of them. What a prompt or a tool reads
from "the project" (its Memory, its Skills) is found here: by the session
that is running, or, for a chat that has no session yet, by the project a
:func:`for_project` block names. The home project stands for "no project".
"""
from __future__ import annotations

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Iterator

from . import project_store

_log = logging.getLogger(__name__)

# The project a chat with no session yet belongs to: a new chat's draft
# context is built before any session exists to name it.
_selected: ContextVar[str | None] = ContextVar("current_project_id", default=None)


@contextmanager
def for_project(project_id: str | None) -> Iterator[None]:
    """Name the project while no session does, as for a new chat whose first
    message is not sent yet."""
    token = _selected.set(project_id or None)
    try:
        yield
    finally:
        _selected.reset(token)


def current_project(session_id: str | None = None) -> project_store.Project | None:
    """The project of ``session_id`` (by default the running session's), or
    None when the conversation belongs to none or the registry cannot be read."""
    if not session_id:
        from openprogram.state.facts.execution import current_session_id

        session_id = current_session_id() or ""
    try:
        if session_id:
            project = project_store.project_for_session(session_id)
        elif _selected.get():
            project = project_store.get_project(_selected.get())
        else:
            return None
    except Exception:  # noqa: BLE001 - an unreadable registry means no project
        _log.debug("project registry unreadable", exc_info=True)
        return None
    return None if project is None or project.is_default else project


def folder_of(project: project_store.Project | None) -> Path | None:
    """The project's folder when it can be read here: not the home project's,
    not one on a machine that keeps its own files, not one that is missing
    or was replaced by another folder."""
    if project is None or project.is_default or not project.path:
        return None
    try:
        from .location import bound_execution_state

        if not project_store.folder_is_here(project) or bound_execution_state(project) is not None:
            return None
        folder = Path(project.path).expanduser().resolve()
        return folder if folder.is_dir() else None
    except Exception:  # noqa: BLE001 - a folder that cannot be read is not offered
        _log.debug("project folder unreadable", exc_info=True)
        return None


def current_folder(session_id: str | None = None) -> Path | None:
    """The folder of :func:`current_project`, or None."""
    return folder_of(current_project(session_id))


__all__ = ["current_folder", "current_project", "folder_of", "for_project"]
