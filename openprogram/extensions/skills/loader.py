"""The skill registry: one loader, one prompt renderer.

Skills are merged from these sources, listed here from lowest to highest
precedence:

    1. Builtin     — ``builtin/<name>/`` beside this file, in every installation
    2. RemoteCache — ``~/.openprogram/cache/skills/<name>/``
    3. Plugin      — registered via :func:`register_plugin_skills`
    4. Another OpenProgram's Library, taken in from a remote OpenProgram
       provider — ``~/.openprogram/cache/openprogram-remotes/<id>/``
       (``remote_library.py``)
    5. User        — ``~/.openprogram/skills/<name>/``
    6. Project     — ``<project>/skills/<name>/``, for a conversation of
    that project only (``state.store.project.current``). The process's own
    working directory is never a source: one Worker serves conversations of
    many projects.

A skill is offered only when its text may be opened: a project's skill has
to be trusted first, and a skill of a pinned source has to be the text that
was pinned (``trust.py``). :func:`all_skills` gives the others too, for the
interface that shows them to the person.

Conflict policy: on a name collision the later source wins, so what the
user wrote beats what a plugin or a registry pull installed, and both
beat what OpenProgram ships. Within that, the more specific location
wins: a project skill overrides the same name in the user's home.

:func:`format_skills_for_prompt` renders the ``<available_skills>``
block. Every path into the model reads this one function, so the chat
system prompt and a ``Runtime(skills=...)`` exec show the same listing.

Credit: the XML layout tracks OpenClaw's ``formatSkillsForPrompt``
(``src/agents/skills/skill-contract.ts`` in openclaw/openclaw) so
transcripts stay comparable. The
250-char description cap is claude-code's ``MAX_LISTING_DESC_CHARS``:
the listing is for discovery, the ``skill`` tool loads the full body.
"""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field, asdict, replace
from pathlib import Path
from typing import Iterable

from openprogram.host._platform.filesystem import (
    deep_directory, filesystem_path, remove_file, remove_tree, resolved_path, write_json_atomic,
)
from openprogram.host._platform.locking import advisory_lock
from openprogram.state.files import frontmatter as _h
from openprogram.state.files.text_encoding import read_text, text_or_none, text_sha256

_log = logging.getLogger(__name__)

SOURCES = ("playbook", "builtin", "remote-cache", "plugin", "user", "project")

# Discovery listings quote at most this much of a description. Long
# SKILL.md descriptions run to several hundred words; the listing only
# has to be enough for the model to decide whether to load the skill.
MAX_LISTING_DESC_CHARS = 250

#: How long the listing may be: it is part of every request. About 2% of a
#: 200,000-token context, the share Codex gives it. One size for every model,
#: so that changing the model does not change the prompt.
MAX_LISTING_CHARS = 16_000
#: Descriptions are not cut below this while there are locations to leave out.
_USEFUL_LISTING_DESC_CHARS = 100
#: A description cut shorter than this says nothing.
_MIN_LISTING_DESC_CHARS = 24


@dataclass
class Skill:
    name: str  # hierarchical path, e.g. "research/literature/survey"
    description: str
    category: str
    optional: bool
    allowed_tools: list[str]
    triggers: dict
    version: str
    source: str
    path: str  # absolute path to SKILL.md
    body: str = ""
    aliases: list[str] = field(default_factory=list)
    sha256: str = ""  # of the SKILL.md text; what a pin names
    trusted: bool = True  # whether the text may be opened (``trust.py``)

    @property
    def path_segments(self) -> list[str]:
        return self.name.split("/") if self.name else []

    @property
    def leaf(self) -> str:
        return self.path_segments[-1] if self.path_segments else ""

    def to_dict(self) -> dict:
        d = asdict(self)
        d["path_segments"] = self.path_segments
        d["leaf"] = self.leaf
        return d


#: The skills OpenProgram ships. They change only with the program, so no watcher follows them.
BUILTIN_DIR = Path(__file__).with_name("builtin")

# Plugin-provided skill dirs, registered by plugin loader.
_PLUGIN_SKILL_DIRS: dict[str, Path] = {}


def register_plugin_skills(name: str, directory: str | os.PathLike) -> None:
    """Register a plugin's skill root. Plugin loader calls this when a
    plugin with ``entrypoints.skills`` is enabled."""
    _PLUGIN_SKILL_DIRS[name] = Path(directory)
    _roots_changed()


def unregister_plugin_skills(name: str) -> None:
    _PLUGIN_SKILL_DIRS.pop(name, None)
    _roots_changed()


def _roots_changed() -> None:
    """The skills watcher watches the new set of roots and looks again."""
    from openprogram.host._platform import changes
    from .watcher import TOPIC
    changes.signal(TOPIC)


# --- source directories ---------------------------------------------------

def user_dir() -> Path:
    from openprogram.state.paths import get_state_dir
    return get_state_dir() / "skills"


def project_dir(project: str | os.PathLike) -> Path:
    return Path(project).expanduser().resolve() / "skills"


def remote_cache_dir() -> Path:
    from openprogram.state.paths import get_state_dir
    return get_state_dir() / "cache" / "skills"


def _source_dirs(project: str | os.PathLike | None = None) -> list[tuple[str, Path]]:
    """Source roots in precedence order, lowest first; a project's only when
    ``project`` names its folder. See module docstring."""
    out: list[tuple[str, Path]] = [("builtin", BUILTIN_DIR), ("remote-cache", remote_cache_dir())]
    for plugin_name, d in _PLUGIN_SKILL_DIRS.items():
        out.append((f"plugin:{plugin_name}", d))
    from .remote_library import taken_dirs
    for provider_id, d in taken_dirs():
        out.append((f"openprogram:{provider_id}", d))
    out.append(("user", user_dir()))
    if project is not None:
        out.append(("project", project_dir(project)))
    return out


from openprogram.state.worktree.path_resolve import (  # noqa: E402
    register_allowed_root_provider as _register_allowed_root_provider,
)

_register_allowed_root_provider("skills", lambda: [root for _source, root in _source_dirs()])


# --- parsing --------------------------------------------------------------

def _bool(v) -> bool:
    if isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    return s in ("true", "yes", "1", "on")


def skill_text(path: str | os.PathLike) -> str:
    """The whole ``SKILL.md`` as the model reads it.

    A skill's pin is computed from this text, so a file that is valid UTF-8
    keeps its byte order mark in it.
    """
    try:
        return Path(filesystem_path(path)).read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return read_text(path)


def _parse_skill_md(path: Path, source: str, root: Path) -> Skill | None:
    # One file that is no text must not take the other skills away.
    text = text_or_none(path, read=skill_text)
    if text is None:
        return None
    fm, body = _h.parse_frontmatter(text.removeprefix("\ufeff"))
    # Hierarchical name from directory layout relative to the source root.
    rel_dir = path.parent.relative_to(root)
    name = rel_dir.as_posix() if str(rel_dir) != "." else (fm.get("name") or path.parent.name)
    description = fm.get("description", "") or ""
    if isinstance(description, list):
        description = ", ".join(description)
    category = fm.get("category", "") or ""
    if isinstance(category, list):
        category = category[0] if category else ""
    optional = _bool(fm.get("optional", False))
    raw_allowed = fm.get("allowed-tools")
    if raw_allowed in (None, "", []):
        raw_allowed = fm.get("allowed_tools", [])
    if raw_allowed:
        from openprogram.runtime.permissions.claude_rules import normalize_skill_allowed_tools

        allowed_tools = normalize_skill_allowed_tools(raw_allowed)
    else:
        allowed_tools = []
    # triggers may be a nested map — our flat parser stores it as a string list.
    # Accept either shape; if not a dict, fall back to {}.
    triggers_raw = fm.get("triggers", {})
    if isinstance(triggers_raw, dict):
        triggers = triggers_raw
    else:
        triggers = {}
    version = fm.get("version", "") or ""
    if isinstance(version, list):
        version = version[0] if version else ""
    aliases_raw = fm.get("aliases", []) or []
    if isinstance(aliases_raw, str):
        aliases_raw = [aliases_raw]
    aliases = [str(a).strip() for a in aliases_raw if str(a).strip()]
    return Skill(
        name=str(name),
        description=str(description),
        category=str(category),
        optional=optional,
        allowed_tools=list(allowed_tools),
        triggers=dict(triggers),
        version=str(version),
        source=source,
        path=str(path),
        body=body,
        aliases=aliases,
        sha256=text_sha256(text),
    )


#: Directories that hold no skill of their own: a project's ``skills`` folder
#: can carry installed packages, and each directory costs a ``stat`` per listing.
_SKIPPED_DIRS = frozenset({".git", "node_modules", "__pycache__", ".venv", "venv", ".drafts", ".archived"})


def walk_skill_files(root: str | os.PathLike) -> Iterable[tuple[str, bool]]:
    """``(directory, whether it holds a SKILL.md)`` for ``root`` and below,
    past MAX_PATH on Windows too: the directories open as they are spelled."""
    for folder, names, files in os.walk(deep_directory(root)):
        names[:] = [name for name in names if name not in _SKIPPED_DIRS]
        yield folder, "SKILL.md" in files


#: What a walk of one source found, with what it saw: every directory's and
#: every ``SKILL.md``'s change time. A listing is asked for by each turn, each
#: context breakdown and each skills request, and a source can hold hundreds
#: of directories for a handful of skills.
_walked: dict[tuple[str, str], tuple[dict[str, int], dict[str, tuple[int, int]], list[Skill]]] = {}


#: The coarsest step of a file system's change times (FAT; NTFS and ext4 step
#: by the system clock's tick). Two changes within one step leave one time.
_TIME_STEP_NS = 2_000_000_000


def change_time(info: os.stat_result) -> int:
    """The change time a later look is compared with.

    A time within one step of now can also be that of a change still to come,
    so it is recorded as ``-1``, which no later look equals: the walk is
    repeated until the time is old enough to tell.
    """
    changed = info.st_mtime_ns
    return changed if abs(time.time_ns() - changed) > _TIME_STEP_NS else -1


def _unchanged(directories: dict[str, int], files: dict[str, tuple[int, int]]) -> bool:
    """Whether a walk would find the same files with the same content.

    A ``SKILL.md`` that appears, disappears or is replaced changes its
    directory's time; one edited in place changes its own.
    """
    try:
        for path, changed in directories.items():
            if os.stat(path).st_mtime_ns != changed:
                return False
        for path, (changed, size) in files.items():
            found = os.stat(path)
            if (found.st_mtime_ns, found.st_size) != (changed, size):
                return False
    except OSError:
        return False
    return True


def _inside(path: Path, folder: Path) -> bool:
    """Whether ``path`` is in ``folder`` once its links are followed."""
    try:
        return Path(resolved_path(path)).is_relative_to(resolved_path(folder))
    except (OSError, RuntimeError):
        return False


def _iter_source_skills(source: str, root: Path) -> Iterable[Skill]:
    """Yield every ``SKILL.md`` found anywhere under ``root``.

    The skill's hierarchical name is its containing directory's path
    relative to ``root``, joined by ``/``. Example: ``root/research/lit/survey/SKILL.md``
    becomes name ``research/lit/survey``.

    The source is walked again only when a directory or a ``SKILL.md`` in it
    has changed since the last walk.
    """
    # Skills lie at any depth, past MAX_PATH on Windows too; each keeps the
    # ordinary path the user and the model see.
    top = deep_directory(root)
    if not top.is_dir():
        return
    # A repository can hold links. One that leads out of the project would have
    # a turn walk any folder of this computer, or show any file as a skill.
    project = root.parent if source == "project" else None
    if project is not None and not _inside(root, project):
        return
    key = (source, str(root))
    known = _walked.get(key)
    if known is None or not _unchanged(known[0], known[1]):
        directories: dict[str, int] = {}
        files: dict[str, tuple[int, int]] = {}
        found: list[Path] = []
        for folder, holds_skill in walk_skill_files(top):
            try:
                directories[folder] = change_time(os.stat(folder))
            except OSError:
                continue
            if holds_skill:
                found.append(Path(folder) / "SKILL.md")
        skills: list[Skill] = []
        for md in sorted(found):
            if not md.is_file() or (project is not None and not _inside(md, project)):
                continue
            try:
                seen = md.stat()
            except OSError:
                continue
            files[str(md)] = (change_time(seen), seen.st_size)
            skill = _parse_skill_md(root / md.relative_to(top), source, root)
            if skill is not None:
                skills.append(skill)
        known = _walked[key] = (directories, files, skills)
    for skill in known[2]:
        # Each caller gets its own: a skill's lists are filtered in place.
        yield replace(skill, allowed_tools=list(skill.allowed_tools),
                      triggers=dict(skill.triggers), aliases=list(skill.aliases))


def _iter_distilled_playbook_skills(workspace_id: str = "default") -> Iterable[Skill]:
    """Yield promoted distilled playbooks as lowest-precedence skills without touching uninitialized DBs."""
    from openprogram.state.playbook_store import (
        get_playbook_store,
        has_initialized_playbook_store,
        render_skill_markdown,
    )

    if not has_initialized_playbook_store():
        return
    try:
        rows = get_playbook_store().list_playbooks(
            workspace_id=workspace_id, status="promoted", limit=100
        )
    except Exception:
        return
    for pb in rows:
        slug = str(pb.get("slug") or pb.get("playbook_id") or "").strip()
        if not slug:
            continue
        desc = str(pb.get("description") or pb.get("title") or "").strip()
        yield Skill(
            name=f"playbook/{slug}",
            description=desc,
            category="playbook",
            optional=False,
            allowed_tools=list(pb.get("allowed_tools") or ()),
            triggers={"keywords": list(pb.get("trigger_keywords") or ())},
            version=str(pb.get("version") or "1"),
            source="playbook",
            path=f"playbook://{workspace_id}/{pb['playbook_id']}",
            body=render_skill_markdown(pb),
            aliases=[slug],
        )


def all_skills(
    project: str | os.PathLike | None = None,
    *,
    workspace_id: str | None = None,
) -> list[Skill]:
    """Every skill of every source, lowest precedence first, with
    ``trusted`` telling which of them may be opened."""
    from .trust import may_open

    eff_ws = str(workspace_id or "default").strip() or "default"
    found = list(_iter_distilled_playbook_skills(workspace_id=eff_ws))
    for source, root in _source_dirs(project):
        for skill in _iter_source_skills(source, root):
            skill.trusted = may_open(skill)
            found.append(skill)
    return found


def merged(skills: Iterable[Skill]) -> list[Skill]:
    """One skill per name, the last of each, in listing order."""
    by_name = {skill.name: skill for skill in skills}
    # Stable order: category then name.
    return sorted(by_name.values(), key=lambda s: (s.category or "~", s.name))


def list_skills(
    project: str | os.PathLike | None = None,
    *,
    workspace_id: str | None = None,
) -> list[Skill]:
    """The skills that may be opened, merged from all sources; with
    ``project`` (a folder) that project's too.

    Later sources override earlier ones on name conflict. A skill that may
    not be opened takes no part: it hides no other of its name.
    """
    return merged(s for s in all_skills(project, workspace_id=workspace_id) if s.trusted)


def offered_skills(
    project: str | os.PathLike | None = None,
    *,
    workspace_id: str | None = None,
) -> list[Skill]:
    """:func:`list_skills` without the ones switched off on the Skills page:
    what a prompt, the ``skill`` tool and the slash commands offer."""
    disabled = disabled_names()
    return [s for s in list_skills(project, workspace_id=workspace_id) if s.name not in disabled]


def _switches_path() -> Path:
    from openprogram.state.paths import get_state_dir
    return get_state_dir() / "skills.json"


# ``skills.json`` as last read, with the file it was read from: every listing asks for it.
_read_switches: tuple[tuple[str, int, int, int], frozenset[str]] | None = None


def disabled_names() -> set[str]:
    """The names switched off for every Agent (``skills.json``)."""
    global _read_switches
    path = _switches_path()
    try:
        found = path.stat()
        seen = (str(path), found.st_ino, found.st_mtime_ns, found.st_size)
        held = _read_switches
        if held is not None and held[0] == seen:
            return set(held[1])
        data = json.loads(path.read_text(encoding="utf-8"))
        names = frozenset(str(name) for name in data.get("disabled", []))
        _read_switches = (seen, names)
        return set(names)
    except (OSError, ValueError, AttributeError, TypeError):
        return set()


def set_disabled_names(disabled: Iterable[str]) -> None:
    write_json_atomic(_switches_path(), {"disabled": sorted(disabled)})


def replace_disabled_names(disabled: Iterable[str]) -> None:
    """Make these the names switched off, in one step with every :func:`switch`."""
    path = _switches_path()
    with advisory_lock(path.with_name(f"{path.name}.lock")):
        set_disabled_names(set(disabled))


def switch(name: str, enabled: bool | None = None) -> bool:
    """Switch one skill on or off (without ``enabled``, the other way) and
    return which. Read and write are one step: two switches at once, from
    two requests or two processes, must both count."""
    path = _switches_path()
    with advisory_lock(path.with_name(f"{path.name}.lock")):
        disabled = disabled_names()
        want = name in disabled if enabled is None else enabled
        set_disabled_names(disabled - {name} if want else disabled | {name})
    return want


def load_skills(dirs: Iterable[str | os.PathLike]) -> list[Skill]:
    """Return skills found under an explicit list of roots.

    Same parser and same conflict rule as :func:`list_skills` (later root
    wins), for the callers that name their own directories instead of the
    standard external sources: ``Runtime(skills=[...])`` and
    ``openprogram skills list --dir``. Missing directories are skipped so a
    caller can pass candidate locations without checking each one.
    """
    return merged(skill for d in dirs for skill in _iter_source_skills("explicit", Path(d)))


def get_skill(name: str, project: str | os.PathLike | None = None) -> Skill | None:
    """Exact name lookup (full hierarchical path)."""
    for skill in list_skills(project):
        if skill.name == name:
            return skill
    return None


class AmbiguousSkillError(LookupError):
    """Raised when a short name matches multiple skills."""

    def __init__(self, query: str, candidates: list[str]):
        super().__init__(
            f"ambiguous skill name {query!r}; candidates: {', '.join(candidates)}"
        )
        self.query = query
        self.candidates = candidates


def resolve(
    query: str,
    project: str | os.PathLike | None = None,
    skills: list[Skill] | None = None,
) -> Skill | None:
    """Resolve a short / fuzzy ``query`` to a single :class:`Skill`.

    Match priority (highest first):

    1. Exact full path (``research/literature/survey``)
    2. Exact alias
    3. Exact leaf-name (last segment) — unique only
    4. Exact suffix of the path (``literature/survey``) — unique only
    5. Substring of the full path — unique only

    Returns ``None`` if nothing matches. Raises
    :class:`AmbiguousSkillError` when a non-exact rule yields multiple
    candidates so the caller can surface options.
    """
    q = (query or "").strip().strip("/")
    if not q:
        return None
    pool = skills if skills is not None else list_skills(project)

    # 1. exact full path
    for s in pool:
        if s.name == q:
            return s
    # 2. exact alias
    alias_matches = [s for s in pool if q in s.aliases]
    if len(alias_matches) == 1:
        return alias_matches[0]
    if len(alias_matches) > 1:
        raise AmbiguousSkillError(q, [s.name for s in alias_matches])
    # 3. exact leaf
    leaf_matches = [s for s in pool if s.leaf == q]
    if len(leaf_matches) == 1:
        return leaf_matches[0]
    if len(leaf_matches) > 1:
        raise AmbiguousSkillError(q, [s.name for s in leaf_matches])
    # 4. exact suffix of full path
    suffix_matches = [
        s for s in pool
        if s.name.endswith("/" + q) or s.name == q
    ]
    if len(suffix_matches) == 1:
        return suffix_matches[0]
    if len(suffix_matches) > 1:
        raise AmbiguousSkillError(q, [s.name for s in suffix_matches])
    # 5. substring fuzzy on full path
    sub_matches = [s for s in pool if q.lower() in s.name.lower()]
    if len(sub_matches) == 1:
        return sub_matches[0]
    if len(sub_matches) > 1:
        raise AmbiguousSkillError(q, [s.name for s in sub_matches])
    return None


def untrusted_match(query: str, project: str | os.PathLike | None = None) -> Skill | None:
    """The skill ``query`` names among those that may not be opened, for a
    reply that tells the person why."""
    try:
        return resolve(query, skills=[s for s in all_skills(project) if not s.trusted])
    except AmbiguousSkillError:
        return None


def _escape_xml(s: str) -> str:
    return (
        s.replace("&", "&amp;")
         .replace("<", "&lt;")
         .replace(">", "&gt;")
         .replace('"', "&quot;")
         .replace("'", "&apos;")
    )


def _first_line(skill: Skill) -> str:
    lines = (skill.description or "").strip().splitlines()
    return lines[0].strip() if lines else ""


def _cut(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit - 1].rstrip() + "…" if limit >= _MIN_LISTING_DESC_CHARS else ""


def _entry(skill: Skill, limit: int, *, location: bool = True) -> str:
    lines = ["  <skill>", f"    <name>{_escape_xml(skill.name)}</name>"]
    if description := _cut(_first_line(skill), limit):
        lines.append(f"    <description>{_escape_xml(description)}</description>")
    if location:
        lines.append(f"    <location>{_escape_xml(skill.path)}</location>")
    return "\n".join([*lines, "  </skill>"])


def _entries(skills: list[Skill]) -> list[str]:
    """The entries within ``MAX_LISTING_CHARS``.

    Long descriptions are cut first, all to one length, so that short ones
    stay whole. When they would get shorter than says what a skill is for,
    the locations go instead: the ``skill`` tool finds a skill by its name,
    and a description is all the model chooses by. A skill is never left out.
    """
    def fitting(shortest: int, **options: bool) -> list[str] | None:
        """The entries with the longest descriptions that fit, or none."""
        def entries(limit: int) -> list[str]:
            return [_entry(skill, limit, **options) for skill in skills]

        def fits(listed: list[str]) -> bool:
            return sum(map(len, listed)) + len(listed) <= MAX_LISTING_CHARS

        low, high = shortest, MAX_LISTING_DESC_CHARS
        if fits(whole := entries(high)):
            return whole
        if not fits(entries(low)):
            return None
        while high - low > 1:
            middle = (low + high) // 2
            low, high = (middle, high) if fits(entries(middle)) else (low, middle)
        return entries(low)

    return (fitting(_USEFUL_LISTING_DESC_CHARS) or fitting(_MIN_LISTING_DESC_CHARS, location=False)
            or [_entry(skill, 0, location=False) for skill in skills])


def format_skills_for_prompt(skills: list[Skill]) -> str:
    """Render the ``<available_skills>`` block for the system prompt.

    One skill per entry: hierarchical name, first line of the description
    capped at :data:`MAX_LISTING_DESC_CHARS`, or shorter when the whole
    listing would pass :data:`MAX_LISTING_CHARS`, and the absolute SKILL.md
    path. The name is what the ``skill`` tool takes; the path is what
    ``read`` takes, and it is also the base directory for the relative
    paths a skill body refers to.

    Every skill the caller passes is listed. Leaving one out is the
    user's call through ``skills.disabled``, not a silent cutoff here — a
    skill the model never sees is a skill the user cannot reach.

    Empty input returns ``""`` so callers can concatenate unconditionally.
    """
    if not skills:
        return ""
    lines = [
        "",
        "",
        "The following skills provide specialized instructions for specific tasks.",
        "Call the skill tool with a skill's name to load its instructions when the "
        "task matches its description, or read the file at its location.",
        "When a skill file references a relative path, resolve it against the skill "
        "directory (parent of SKILL.md) and use that absolute path in tool commands.",
        "",
        "<available_skills>",
    ]
    lines += _entries(skills)
    lines.append("</available_skills>")
    return "\n".join(lines)


def delete_files(skill: Skill) -> None:
    """Remove ``skill`` from disk: its folder, or only its SKILL.md when that
    folder is a source's root or holds other skills, which stay."""
    md = Path(skill.path)
    folder = deep_directory(md.parent)
    at_root = not folder.as_posix().endswith("/" + skill.name)
    if at_root or any(holds and Path(path) != folder for path, holds in walk_skill_files(folder)):
        remove_file(md, read_only=True)
    else:
        remove_tree(folder, ignore_errors=True)


def skill_resource_tree(skill: Skill) -> list[str]:
    """Return relative file paths under the skill dir, excluding SKILL.md itself."""
    root = deep_directory(Path(skill.path).parent)
    if not root.exists():
        return []
    out: list[str] = []
    for p in sorted(root.rglob("*")):
        if p.is_dir() or p.name == "SKILL.md" or p.parent.name == "__pycache__":
            continue
        out.append(p.relative_to(root).as_posix())
    return out
