"""The link between the runtime and the extensions above it.

Skills, plugins and MCP servers (``openprogram.extensions``) sit above the
runtime: they import it, and it never imports them. What the runtime reads
from them — the skills a prompt lists — arrives through the source the
extensions register here when they load (``extensions.lower_layers``).
Which project's skills count is found from the running conversation
(``state.store.project.current``), never from the Worker's own folder.
Commands go the other way: each extension pushes its commands into the
command registry (``runtime.commands.registry.register_source``).

Until a source is registered, the first read loads the Programs, which load
the extensions, through ``host.runtime_facts.load_programs``. With no
extensions at all a prompt lists no skills, which is what a process without
skills installed shows.
"""
from __future__ import annotations

from collections.abc import Iterable
import logging
from typing import Any, Protocol

from openprogram.host import runtime_facts

_log = logging.getLogger(__name__)


class SkillSource(Protocol):
    """What the skills extension gives the runtime."""

    def list_skills(self, project: Any = None, *, lists: Any = None) -> list[Any]:
        """Every skill that may be offered, from all the sources skills come
        from; those of a project only for its folder ``project``. ``lists``,
        the ``skills`` part of an Agent's profile, leaves out what that Agent
        may not use."""

    def load_skills(self, dirs: Iterable[str]) -> list[Any]:
        """The skills found under ``dirs`` only."""

    def format_skills_for_prompt(self, skills: list[Any]) -> str:
        """The ``<available_skills>`` block listing ``skills``."""


_skills: SkillSource | Any | None = None
_turn_observer: Any | None = None


def register_skills(source: SkillSource | Any) -> None:
    """Install the skills source (the last one wins)."""
    global _skills
    _skills = source


def register_turn_observer(observer: Any) -> None:
    """Install the post-turn extension observer (e.g. opt-in skill evolution)."""
    global _turn_observer
    _turn_observer = observer


def notify_turn_ended(
    *,
    req: Any,
    anchor_id: str | None,
    assistant_msg_id: str | None = None,
    tool_calls: Any = (),
    final_text: str = "",
) -> None:
    """Offer a finished turn to opt-in extension observers without loading them while disabled."""
    try:
        from openprogram.state.settings import setting_value

        if not setting_value("skills.auto_evolve"):
            return
    except Exception:
        return
    observer = _turn_observer
    if observer is None:
        runtime_facts.load_programs()
        observer = _turn_observer
    if observer is None:
        return
    try:
        observer(
            req=req,
            anchor_id=anchor_id,
            assistant_msg_id=assistant_msg_id,
            tool_calls=tool_calls,
            final_text=final_text,
        )
    except Exception:
        _log.debug("post-turn extension observer failed", exc_info=True)


def skills() -> SkillSource | Any | None:
    """The skills source, loading the extensions first if needed; None
    when there is none."""
    if _skills is None:
        runtime_facts.load_programs()
    return _skills


def offered_skills(agent: Any = None) -> list[Any]:
    """The skills the running conversation offers ``agent``: every one of
    its project and of the sources all conversations share, less those the
    Agent's profile leaves out. The prompt lists these and the ``skill``
    tool opens these."""
    from openprogram.state.store.project.current import current_folder

    source = skills()
    if source is None:
        return []
    lists = agent.get("skills") if isinstance(agent, dict) else getattr(agent, "skills", None)
    return source.list_skills(current_folder(), lists=lists)


def ready_skill_tool(tools: Any, agent: Any = None) -> Any:
    """``tools`` with the ``skill`` tool sent in full when at least one skill
    is offered. The prompt's list tells the model to call it, so it must not
    wait behind a ``tool_search`` request; with nothing to open it stays in
    the deferred list. The registered tool is unchanged."""
    if not any(tool.name == "skill" for tool in tools or []):
        return tools
    try:
        if not offered_skills(agent):
            return tools
    except Exception:  # noqa: BLE001 - the prompt lists none either
        _log.warning("skills not listed", exc_info=True)
        return tools
    from openprogram.runtime import program_host

    return [program_host.host().as_resident(tool) if tool.name == "skill" else tool for tool in tools]


__all__ = [
    "SkillSource",
    "notify_turn_ended",
    "offered_skills",
    "ready_skill_tool",
    "register_skills",
    "register_turn_observer",
    "skills",
]
