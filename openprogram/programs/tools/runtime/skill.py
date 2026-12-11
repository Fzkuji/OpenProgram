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
        AmbiguousSkillError, get_skill, resolve, skill_resource_tree,
    )
    from openprogram.extensions.skills.tool import invoke

    query = (name or "").strip()
    if not query:
        return "[skill error] pass a skill name, see <available_skills>."

    try:
        found = get_skill(query) or resolve(query)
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
        body = invoke(found.name)
    except Exception as e:  # noqa: BLE001 — tool results report, never raise
        return f"[skill error] {type(e).__name__}: {e}"

    from openprogram.models.usage.context import current_usage_context
    from openprogram.runtime.agent.loop.tool_dispatch import resolve_current_session_id
    from openprogram.runtime.context.prompt_assembly.taint import (
        record_skill_taint,
        set_active_skill_allowed_tools,
    )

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

    base_dir = os.path.dirname(found.path)
    files = skill_resource_tree(found)
    head = f'<skill name="{found.name}" directory="{base_dir}">'
    tail = "</skill>"
    if files:
        listed = "\n".join(f"  {f}" for f in files[:_MAX_LISTED_FILES])
        extra = (
            f"\n  ... (+{len(files) - _MAX_LISTED_FILES} more)"
            if len(files) > _MAX_LISTED_FILES else ""
        )
        tail = f"<skill_files>\n{listed}{extra}\n</skill_files>\n{tail}"
    return f"{head}\n{body}\n{tail}"
