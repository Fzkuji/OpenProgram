"""Which collections a conversation uses when it chooses none itself.

The collections for every conversation, those of its project and those of its
Agent together. A conversation may choose for itself: the ids it stores on its
branch (``knowledge`` in ``runtime/conversation/session_settings``) then hold alone.
"""
from __future__ import annotations

from collections.abc import Iterable

from .collections import Collection, list_collections


def default_collections(project_id: str = "", agent_id: str = "") -> list[Collection]:
    """What a conversation of this project with this Agent uses, by name."""
    return [item for item in list_collections()
            if item.everywhere or project_id and project_id in item.projects or agent_id and agent_id in item.agents]


def chosen_collections(ids: Iterable[str]) -> list[Collection]:
    """The collections with these ids that are still there."""
    wanted = set(ids)
    return [item for item in list_collections() if item.id in wanted]


__all__ = ["chosen_collections", "default_collections"]
