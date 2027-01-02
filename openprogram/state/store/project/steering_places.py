"""Where the files are that instruct an agent, or run something, by being in a folder.

Two readers have their own places: OpenProgram, and each outside agent that a
conversation can run in. A place is a file, or a folder with the ending of
its files. ``folder_trust`` asks the person about what is there.
"""
from __future__ import annotations

from dataclasses import dataclass

#: Folders of this name are not what somebody wrote in the project: packages an installer put there, and caches.
INSTALLED = frozenset({
    "node_modules", ".venv", "venv", "site-packages", "__pycache__", ".next", ".tox", ".cache", ".mypy_cache",
    ".pytest_cache",
})
#: Usually copies or output, and in some projects a part of the sources.
COPIED = frozenset({"dist", "build", "out", "target", "vendor"})
INSTRUCTIONS = ("AGENTS.md", "CLAUDE.md")
#: OpenProgram's hooks of a project.
HOOKS = ".openprogram/hooks.json"
#: Read by OpenProgram in the project's folder: ``(folder or file, suffix, kind, also below)``.
OWN_PLACES: tuple[tuple[str, str, str, bool], ...] = (
    (".openprogram/commands", ".md", "command", True),
    (".claude/agents", ".md", "agent", False),
    (".agents/agents", ".md", "agent", False),
    (".openprogram/plugins.json", "", "plugins", False),
    ("skills", "SKILL.md", "skill", True),
    # What other agents run in a new worktree; offered as the command that prepares one (``host.project_commands``).
    (".cursor/worktrees.json", "", "setup", False), ("conductor.json", "", "setup", False),
    (".codex/environments", ".toml", "setup", False),
    (".openprogram/rules", ".md", "instructions", True),
    (HOOKS, "", "settings", False),
)
_CLAUDE = (
    (".claude/settings.json", "", "settings", False), (".claude/settings.local.json", "", "settings", False),
    (".mcp.json", "", "servers", False), (".claude/CLAUDE.md", "", "instructions", False),
    (".claude/AGENTS.md", "", "instructions", False), ("CLAUDE.md", "", "instructions", False),
    ("CLAUDE.local.md", "", "instructions", False),
    (".claude/rules", ".md", "instructions", True), (".claude/commands", ".md", "command", True),
    (".claude/skills", "SKILL.md", "skill", True), (".claude/output-styles", ".md", "instructions", True),
)
_CODEX = (
    (".codex/config.toml", "", "settings", False), (".codex/hooks.json", "", "settings", False),
    (".codex/rules", ".rules", "settings", False), ("AGENTS.override.md", "", "instructions", False),
    (".agents/skills", "SKILL.md", "skill", True), (".codex/skills", "SKILL.md", "skill", True),
    (".codex/agents", ".toml", "agent", True),
)
_CURSOR = (
    (".cursor/cli.json", "", "settings", False), (".cursor/hooks.json", "", "settings", False),
    (".cursor/mcp.json", "", "servers", False), (".cursor/rules", ".mdc", "instructions", True),
    (".cursorrules", "", "instructions", False), (".cursor/commands", ".md", "command", True),
    (".cursor/agents", ".md", "agent", True), (".cursor/skills", "SKILL.md", "skill", True),
    (".agents/skills", "SKILL.md", "skill", True),
)
_GEMINI = (
    (".gemini/settings.json", "", "settings", False), (".gemini/commands", ".toml", "command", True),
    (".gemini/skills", "SKILL.md", "skill", True), ("GEMINI.md", "", "instructions", False),
    (".gemini/GEMINI.md", "", "instructions", False), (".gemini/agents", ".md", "agent", True),
    (".gemini/extensions", "gemini-extension.json", "plugins", True), (".gemini/policies", ".toml", "settings", True),
    (".agents/skills", "SKILL.md", "skill", True),
)
_OPENCODE = (
    ("opencode.json", "", "settings", False), ("opencode.jsonc", "", "settings", False),
    (".opencode/opencode.json", "", "settings", False), (".opencode/opencode.jsonc", "", "settings", False),
    (".opencode/package.json", "", "plugins", False), (".agents/skills", "SKILL.md", "skill", True),
    (".opencode", ".md", "command", True), (".opencode", ".ts", "plugins", True), (".opencode", ".js", "plugins", True),
)
#: What an outside agent reads there by itself, by the harness's provider. Another agent is taken to read
#: the files several of them share.
ENGINE_PLACES: dict[str, tuple[tuple[str, str, str, bool], ...]] = {
    "claude-code-harness": _CLAUDE, "codex-harness": _CODEX, "cursor-harness": _CURSOR,
    "gemini-cli-harness": _GEMINI, "antigravity-harness": _GEMINI, "opencode-harness": (*_OPENCODE, *_CLAUDE),
}
SHARED_PLACES = ((".mcp.json", "", "servers", False), (".agents/skills", "SKILL.md", "skill", True))


@dataclass(frozen=True)
class Below:
    """What an outside agent reads in a folder below the one it works in, once it opens a file there."""

    names: tuple[str, ...] = ()
    places: tuple[tuple[str, str, str, bool], ...] = ()


_BELOW = {
    "claude-code-harness": Below(("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md"), (
        (".claude/CLAUDE.md", "", "instructions", False), (".claude/AGENTS.md", "", "instructions", False),
        (".claude/rules", ".md", "instructions", True), (".claude/skills", "SKILL.md", "skill", True))),
    # Codex reads from the top of the checkout down to its own folder, and no further.
    "codex-harness": Below(),
    "cursor-harness": Below(INSTRUCTIONS, ((".cursor/rules", ".mdc", "instructions", True),)),
    "gemini-cli-harness": Below(("GEMINI.md",)), "antigravity-harness": Below(("GEMINI.md",)),
}
_BELOW_OTHERS = Below(INSTRUCTIONS)


def engine_places(engine: str) -> tuple[tuple[str, str, str, bool], ...]:
    """What the agent of the harness ``engine`` reads in a folder by itself; empty for OpenProgram's own loop."""
    return ENGINE_PLACES.get(engine, SHARED_PLACES) if engine else ()


def engine_below(engine: str) -> Below:
    """What it reads in the folders below."""
    return _BELOW.get(engine, _BELOW_OTHERS) if engine else Below()


def named(name: str, suffix: str) -> bool:
    """Whether ``name`` has ``suffix``, or is it when it is no ending. In any case: two systems open a file by
    a name written otherwise."""
    name, suffix = name.lower(), suffix.lower()
    return name.endswith(suffix) if suffix.startswith(".") else name == suffix


def _in(place: tuple[str, str, str, bool], path: str) -> bool:
    where, suffix, _kind, _deep = place
    return f"/{where}/" in f"/{path}" and named(path.rsplit("/", 1)[-1], suffix) if suffix else f"/{path}".endswith(f"/{where}")


def takes_effect(path: str) -> bool:
    """Whether a file of this name in this place is one of those a review lists."""
    return path.rsplit("/", 1)[-1] in INSTRUCTIONS or any(
        _in(place, path) for some in (OWN_PLACES, SHARED_PLACES, *ENGINE_PLACES.values()) for place in some)


def own_kind(path: str) -> str:
    """The kind of the file at ``path`` as OpenProgram reads it, ``""`` for another file."""
    return next((place[2] for place in OWN_PLACES if _in(place, path)), "")


def only_ours(path: str) -> bool:
    """Whether only OpenProgram reads the file, or offers what it holds: an outside agent starts without it."""
    kind = own_kind(path)
    return kind == "setup" or "/.openprogram/" in f"/{path}" or (
        kind == "skill" and not any(part.startswith(".") for part in path.split("/")))    # ``skills/`` of the project


def holding_folder(path: str) -> str:
    """The folder a steering file is for: the one that holds its ``.claude``, as a path like ``path``."""
    whole = f"/{path}"
    held = [(whole.rindex(f"/{place[0]}"), len(place[0]))
            for some in (OWN_PLACES, SHARED_PLACES, *ENGINE_PLACES.values()) for place in some if _in(place, path)]
    # The last place on the way to the file, by its whole name: ``.claude/skills`` is in the place ``skills`` too.
    return whole[:min(held, key=lambda found: (-sum(found), found[0]))[0]].strip("/") if held else path.rpartition("/")[0]


__all__ = [
    "Below", "COPIED", "ENGINE_PLACES", "INSTALLED", "INSTRUCTIONS", "OWN_PLACES", "SHARED_PLACES", "engine_below",
    "engine_places", "holding_folder", "named", "only_ours", "own_kind", "takes_effect",
]
