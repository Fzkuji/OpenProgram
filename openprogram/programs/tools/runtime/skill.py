"""The ``skill`` tool implementation."""
from __future__ import annotations

import logging
import os

from openprogram.programs._host.runtime import function

_log = logging.getLogger(__name__)

_DESC = (
    "Load a skill's instructions into this turn. Skills are the named "
    "entries in the <available_skills> block of the system prompt; each is "
    "a SKILL.md holding a worked procedure for one kind of task. Call this "
    "with the skill's name when the task matches its description. The "
    "listing carries only a one-line summary; the full instructions come "
    "from here. Accepts the full hierarchical name "
    "(`anthropic-skills/docx`) or any unambiguous short form (`docx`). "
    "Relative paths inside the returned body resolve against the skill's "
    "own directory, which is reported alongside the body."
)

_MAX_LISTED_FILES = 50


def _running_agent() -> dict | None:
    """The profile of the Agent whose turn calls this tool; None outside one."""
    from openprogram.runtime.agent.turns.request import get_turn_request

    request = get_turn_request()
    if request is None:
        return None
    snapshot = getattr(request, "profile_snapshot", None)
    if snapshot is not None:
        return snapshot
    from openprogram.runtime.conversation.model_tools import load_agent_profile

    return load_agent_profile(request.agent_id) if getattr(request, "agent_id", None) else None


@function(
    name="skill",
    description=_DESC,
    toolset=["core"],
)
def skill(name: str = "") -> str:
    """Return a skill's SKILL.md body.

    Args:
        name: Skill to load, as shown in `<available_skills>`. The full
            hierarchical path or any unambiguous short form (alias, last
            path segment, path suffix, or substring).
    """
    from openprogram.extensions.skills.loader import (
        AmbiguousSkillError, resolve, skill_resource_tree,
    )
    from openprogram.extensions.skills.tool import open_skill
    from openprogram.runtime import extension_link

    query = (name or "").strip()
    if not query:
        return "[skill error] pass a skill name, see <available_skills>."

    try:
        # The list the prompt was built from: this project's skills, less what
        # the person switched off and what the Agent's profile leaves out.
        found = resolve(query, skills=extension_link.offered_skills(_running_agent()))
    except AmbiguousSkillError as e:
        return (
            f"[skill error] {query!r} matches several skills: "
            f"{', '.join(e.candidates)}. Pass the full name."
        )
    if found is None:
        return (
            f"[skill error] no skill named {query!r}. The available names "
            f"are in the <available_skills> block."
        )

    try:
        body = open_skill(found, query=query)
    except Exception as e:  # noqa: BLE001 — tool results report, never raise
        return f"[skill error] {type(e).__name__}: {e}"

    from openprogram.models.usage.context import current_usage_context
    from openprogram.runtime.security.taint import (
        record_skill_taint,
        set_active_skill_allowed_tools,
    )
    from openprogram.runtime.tool_calls.limits import resolve_current_session_id

    uctx = current_usage_context()
    sid = resolve_current_session_id()
    try:
        record_skill_taint(
            sid,
            skill_name=found.name,
            source=found.source,
            content=body,
            workspace_id=uctx.workspace_id,
            org_id=uctx.org_id,
        )
    except Exception as exc:
        _log.warning("failed recording skill taint for %s: %s", found.name, exc)
    try:
        if found.allowed_tools and not sid:
            _log.warning("active skill %s declared allowed_tools without session_id", found.name)
        set_active_skill_allowed_tools(sid, found.name, found.allowed_tools)
    except Exception as exc:
        if found.allowed_tools:
            return f"[skill error] failed to enforce allowed_tools for {found.name!r}: {exc}"
        _log.warning("failed setting active skill allowed_tools for %s: %s", found.name, exc)

    from ._skill_files import directory

    files = skill_resource_tree(found)
    base_dir, note = directory(found.name, os.path.dirname(found.path), files)
    head = f'<skill name="{found.name}" directory="{base_dir}">'
    if note:
        head += f"\n[{note}]"
    tail = "</skill>"
    if files:
        listed = "\n".join(f"  {f}" for f in files[:_MAX_LISTED_FILES])
        extra = (
            f"\n  ... (+{len(files) - _MAX_LISTED_FILES} more)"
            if len(files) > _MAX_LISTED_FILES else ""
        )
        tail = f"<skill_files>\n{listed}{extra}\n</skill_files>\n{tail}"
    return f"{head}\n{body}\n{tail}"
