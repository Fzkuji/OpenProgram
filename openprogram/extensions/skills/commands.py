"""Project every loaded skill into the slash-command registry.

A skill's SKILL.md body becomes the command body; the typical
invocation pattern is ``context: fork`` (run as a subagent) because
skills tend to be longer-running tasks. Until Phase 6 wires fork
mode into the dispatcher we register them as ``context: inline`` —
the rendered SKILL body lands in the textarea and the user reviews
before sending, same as user-authored commands.

Hierarchical skill names (``research/literature/survey``) are kept
verbatim; a user types ``/research/literature/survey``. Leaf-only
aliases would collide too easily across categories. A plugin's skill whose
name OpenProgram uses itself is ``<plugin>:<name>`` as a command
(``runtime.commands.own_names``); the skill keeps its name.
"""
from __future__ import annotations

from openprogram.runtime.commands import registry as _reg
from openprogram.runtime.commands.frontmatter import ParsedCommand
from openprogram.runtime.commands.own_names import plugin_command


def _spec(sk) -> _reg.CommandSpec | None:
    name = (sk.name or "").strip()
    if not name:
        return None
    owner, _, plugin = (sk.source or "").partition(":")
    if owner == "plugin":
        # A plugin with several skill folders numbers their sources: ``plugin:name/2``.
        name = plugin_command(plugin.partition("/")[0], name)
    raw = ParsedCommand(
        name=name,
        description=sk.description or "",
        when_to_use="",
        body=sk.body or sk.description or "",
        allowed_tools=list(sk.allowed_tools or []),
        version=sk.version or "",
        # Skills are typically multi-step tasks; default the
        # subagent_type so a future ``context: fork`` flip lands
        # on the right pool.
        agent="general-purpose",
    )
    return _reg.CommandSpec(
        name=name, source="skill",
        source_label=f"(skill:{sk.source})" if sk.source else "(skill)",
        raw=raw, path=sk.path or "",
    )


def sync_into_registry() -> None:
    """Re-snapshot the skills every conversation has into the ``skill``
    bucket. Safe to call repeatedly — the registry handles override."""
    from openprogram.extensions.skills.loader import offered_skills

    for sk in offered_skills():
        spec = _spec(sk)
        if spec is not None:
            _reg.register_external(
                spec.name, source="skill", source_label=spec.source_label,
                raw=spec.raw, path=spec.path,
            )


def project_commands(project) -> list[_reg.CommandSpec]:
    """The commands of the skills a conversation of ``project`` (a folder)
    has besides: read on each listing, never kept for another project."""
    from openprogram.extensions.skills.loader import offered_skills

    specs = (_spec(sk) for sk in offered_skills(project) if sk.source == "project")
    return [spec for spec in specs if spec is not None]
