"""The knowledge collections a conversation uses, and what its turns say about them.

A branch may choose its collections: the ids under ``knowledge`` in its
settings, where an empty list is none. Without a choice it uses the collections
for every conversation, those of its project and those of its Agent
(``state/knowledge/scope.py``), so a collection added later is used as well.

The turn offers ``search_knowledge`` while there is a collection at all. Its
``knowledge`` section, sent beside the message, names the ones this
conversation uses; with none the tool stays listed and its calls are refused.
"""
from __future__ import annotations

import logging
from typing import Any

from openprogram.state.knowledge.collections import Collection, any_collections

_log = logging.getLogger(__name__)

TOOL = "search_knowledge"
FIELD = "knowledge"
#: What a write sends to go back to the collections of the project and the Agent.
DEFAULT = "default"
NONE_USED = "this conversation uses no knowledge collection"
#: Collections the section describes; the others are named only.
_DESCRIBED = 20


def as_choice(value: Any) -> list[str] | None:
    """A stored or sent choice: ids without repetition, or ``None`` for no choice."""
    if not isinstance(value, (list, tuple)):
        return None
    return list(dict.fromkeys(item for item in value if isinstance(item, str) and item))


def _row(session_id: str, branch_id: str | None) -> dict[str, Any]:
    from openprogram.runtime.conversation.session_settings.session_config import _branch_record
    from openprogram.state.store.session.branch_config import BranchConfigConflict

    try:
        return _branch_record(session_id, branch_id, None)[1]
    except BranchConfigConflict:    # a branch that is not recorded yet has the settings of the conversation
        return _branch_record(session_id, None, None)[1]


def choice(session_id: str, branch_id: str | None = None) -> list[str] | None:
    """The collections the branch chose itself, or ``None``."""
    return as_choice(_row(session_id, branch_id).get(FIELD))


def agent_of(session_id: str, branch_id: str | None = None) -> str:
    """The Agent the branch runs, or ""."""
    return str(_row(session_id, branch_id).get("agent_id") or "")


def _project_of(session_id: str, project_id: str) -> str:
    from openprogram.state.store.project import project_store

    if project_id:
        return project_id
    project = (project_store.project_for_session(session_id) if session_id else None) or project_store.get_default_project()
    return project.id if project is not None else ""


def default_ones(session_id: str, *, agent_id: str = "", project_id: str = "") -> list[Collection]:
    """What a conversation without a choice uses."""
    from openprogram.state.knowledge.scope import default_collections

    return default_collections(_project_of(session_id, project_id), agent_id)


def used(session_id: str, branch_id: str | None = None, *, agent_id: str = "") -> list[Collection]:
    """The collections the conversation searches now, by name."""
    from openprogram.state.knowledge.scope import chosen_collections

    if not any_collections():
        return []
    row = _row(session_id, branch_id) if session_id else {}
    chosen = as_choice(row.get(FIELD))
    if chosen is not None:
        return chosen_collections(chosen)
    return default_ones(session_id, agent_id=agent_id or str(row.get("agent_id") or ""))


def used_by(req: Any) -> list[Collection]:
    """The same for a turn: that of its own branch and Agent."""
    return used(getattr(req, "session_id", None) or "", getattr(req, "branch_id", None),
                agent_id=getattr(req, "agent_id", None) or "")


def with_tool(tools: list | None, req: Any, profile: dict, host: Any) -> list | None:
    """Add the tool for an Agent whose list of tools does not name it, when the conversation uses a collection.

    Not for an Agent without tools or with the tool turned off, nor for a turn that names its tools.
    """
    if not tools or any(tool.name == TOOL for tool in tools) or not any_collections():
        return tools
    override = getattr(req, "tools_override", None)
    policy = profile.get("tools")
    if isinstance(override, list) or isinstance(policy, list) or isinstance(policy, dict) and policy.get("mode") == "none":
        return tools
    from openprogram.runtime.agent_registry.gating import match_any

    if isinstance(policy, dict) and match_any(TOOL, list(policy.get("disabled") or [])) or not used_by(req):
        return tools
    found = host.agent_tools(names=[TOOL], source=getattr(req, "source", None), only_available=True) or []
    return [*tools, *found]


def section(collections: list[Collection]) -> str:
    """What the turn says about the collections it can search, "" without one."""
    if not collections:
        return ""
    lines = [
        "The person keeps these knowledge collections, and search_knowledge searches them. Search them before you answer "
        "a question their documents may cover, with the words such a document would use, in its language. Give the link "
        "that comes with a passage where you use it, and say when the collections hold no answer.",
    ]
    for item in collections[:_DESCRIBED]:
        lines.append(f"- {item.name}" + (f": {item.description}" if item.description else ""))
    if len(collections) > _DESCRIBED:
        lines.append("- " + ", ".join(item.name for item in collections[_DESCRIBED:]))
    return "\n".join(lines)


__all__ = ["DEFAULT", "FIELD", "NONE_USED", "TOOL", "as_choice", "choice", "default_ones", "section", "used", "used_by",
           "with_tool"]
