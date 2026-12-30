"""Rule files other agents keep in a project, used here for that project when the person says so.

Claude Code reads ``.claude/rules/*.md``, ``.claude/CLAUDE.md`` and
``CLAUDE.local.md``; Cursor ``.cursor/rules/*.mdc`` and ``.cursorrules``;
GitHub Copilot, Windsurf and Gemini CLI have files of their own
(:data:`PLACES`). :func:`available` lists what a folder has. The ones chosen
are named in the project's settings (:data:`SETTING`) by their path in the
folder and read where they are, so a change in them applies on the next turn
and nothing is written into the repository.

A rule applies as its front matter says: always; to the files its
``paths``, ``globs`` or ``applyTo`` match, attached when a file tool first
touches one; or when its ``description`` fits, for which the prompt names the
file to read (``agents_md`` puts all three in place).
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

from openprogram.host._platform.filesystem import walk
from openprogram.host._platform.language import Both
from openprogram.state.files.frontmatter import parse_frontmatter
from openprogram.state.files.text_encoding import text_or_none
from openprogram.state.store.project import folder_trust

_log = logging.getLogger(__name__)

SETTING = "rule_files"
#: Whose file it is, and where it is: a file, or a folder with the suffix of its rules.
PLACES: tuple[tuple[str, str, str], ...] = (
    ("openprogram", ".openprogram/rules", ".md"),
    ("claude-code", "CLAUDE.md", ""),
    ("claude-code", ".claude/CLAUDE.md", ""),
    ("claude-code", "CLAUDE.local.md", ""),
    ("claude-code", ".claude/rules", ".md"),
    ("cursor", ".cursorrules", ""),
    ("cursor", ".cursor/rules", ".mdc"),
    ("copilot", ".github/copilot-instructions.md", ""),
    ("copilot", ".github/instructions", ".instructions.md"),
    ("windsurf", ".windsurfrules", ""),
    ("windsurf", ".windsurf/rules", ".md"),
    ("gemini", "GEMINI.md", ""),
)
OWNERS = {"openprogram": "OpenProgram", "claude-code": "Claude Code", "cursor": "Cursor",
          "copilot": "GitHub Copilot", "windsurf": "Windsurf", "gemini": "Gemini CLI"}
MAX_FILES = 100
MAX_RULE_BYTES = 256 * 1024
#: A file that only points at AGENTS.md, which is read already.
_POINTS_AT_AGENTS_MD = re.compile(r"\s*(?:#[^\n]*\n\s*)?@(?:\./)?AGENTS\.md\s*")


@dataclass(frozen=True)
class RuleFile:
    #: The path in the project's folder, with forward slashes.
    path: str
    owner: str
    text: str
    #: The files it is for; none for a rule that is for all of them.
    globs: tuple[str, ...] = field(default=())
    about: str = ""
    #: ``always``, ``files`` (when a file of ``globs`` is touched) or ``described`` (when ``about`` fits).
    applies: str = "always"


def _globs(value: Any) -> tuple[str, ...]:
    items = value if isinstance(value, list) else re.split(r",(?![^{]*\})", str(value or ""))
    return tuple(text for text in (str(item).strip().strip("\"'") for item in items) if text)


def read(folder: Path, relative: str) -> Optional[RuleFile]:
    """The rule file at ``relative``, ``None`` when it is gone, empty or leads out of the folder."""
    owner = next((owner for owner, place, suffix in PLACES
                  if relative == place or suffix and relative.startswith(f"{place}/") and relative.endswith(suffix)), "")
    path = folder / relative
    try:
        if not owner or not path.is_file() or not path.resolve().is_relative_to(folder.resolve()) \
                or path.stat().st_size > MAX_RULE_BYTES:
            return None
    except OSError:
        return None
    about, body = parse_frontmatter((text_or_none(path) or "").removeprefix("\ufeff"))
    if not body.strip() or _POINTS_AT_AGENTS_MD.fullmatch(body):
        return None
    globs = _globs(about.get("paths") or about.get("globs") or about.get("applyTo"))
    trigger = str(about.get("trigger") or "")
    # Windsurf reads a manual rule only when the person names it, whatever its description says.
    described = "" if trigger == "manual" else str(about.get("description") or "").strip()
    if str(about.get("alwaysApply")).lower() == "true" or trigger == "always_on":
        applies = "always"
    elif globs and trigger not in ("model_decision", "manual"):
        applies = "always" if set(globs) <= {"**", "**/*", "*"} else "files"
    else:
        # Cursor, Copilot and Windsurf's other triggers leave a rule without
        # files to the agent, by its description, or to the person who names it.
        applies = "described" if trigger or relative.endswith((".mdc", ".instructions.md")) else "always"
    return RuleFile(relative, owner, body.strip(), globs if applies == "files" else (), described, applies)


def available(folder: Path) -> list[RuleFile]:
    """The rule files of the project in ``folder`` that are not read anyway."""
    paths: list[str] = []
    for owner, place, suffix in PLACES:
        if owner == "openprogram":
            # Native `.openprogram/rules/*.md` are auto-discovered when trusted.
            continue
        here = folder / place
        if not suffix:
            # Without an AGENTS.md beside it a CLAUDE.md is read as one (``agents_md.FALLBACK``).
            if here.is_file() and (place != "CLAUDE.md" or (folder / "AGENTS.md").is_file()):
                paths.append(place)
        elif here.is_dir():
            found = sorted(Path(root) / name for root, _dirs, names in walk(here) for name in names
                           if name.endswith(suffix))
            paths += [path.relative_to(folder).as_posix() for path in found]
    return [rule for rule in (read(folder, path) for path in paths[:MAX_FILES]) if rule is not None]


def native_rules(folder: Path) -> list[RuleFile]:
    """Auto-discovered trusted native ``.openprogram/rules/*.md`` files under ``folder``."""
    here = folder / ".openprogram/rules"
    if not here.is_dir():
        return []
    found = sorted(
        Path(root) / name
        for root, _dirs, names in walk(here)
        for name in names
        if name.endswith(".md")
    )
    out: list[RuleFile] = []
    for path in found[:MAX_FILES]:
        rel = path.relative_to(folder).as_posix()
        if not folder_trust.allows(folder / rel, note=True):
            continue
        rule = read(folder, rel)
        if rule is not None:
            out.append(rule)
    return out


# --- what the person chose ----------------------------------------------------

def chosen_paths(project_id: str) -> list[str]:
    from openprogram.state.store.project import project_store

    kept = project_store.load_project_settings(project_id).get(SETTING)
    return [path for path in kept if isinstance(path, str)] if isinstance(kept, list) else []


def choose(project_id: str, paths: Iterable[str], used: bool) -> list[str]:
    """Use the rule files ``paths`` in the project, or no longer; what it uses then."""
    from openprogram.state.store.project import project_store

    settings = project_store.load_project_settings(project_id)
    wanted = list(paths)
    kept = [path for path in chosen_paths(project_id) if path not in wanted]
    settings[SETTING] = kept + list(dict.fromkeys(wanted)) if used else kept
    if not settings[SETTING]:
        del settings[SETTING]
    project_store.save_project_settings(project_id, settings)
    if chosen_paths(project_id) != settings.get(SETTING, []):
        raise OSError(Both("the project's settings could not be saved", "无法保存项目的设置"))
    if used:
        from openprogram.state.store.project.current import folder_of

        folder = folder_of(project_store.get_project(project_id))
        for path in wanted if folder is not None else ():
            folder_trust.agree_to(folder / path)
    return settings.get(SETTING, [])


def _checkout_root(directory: Path) -> Path:
    resolved = directory.expanduser().resolve()
    for candidate in (resolved, *resolved.parents):
        if (candidate / ".git").exists():
            return candidate
    return resolved


def _is_worktree_of(candidate: Path, main_folder: Path) -> bool:
    try:
        if candidate.resolve() == main_folder.resolve():
            return True
        return folder_trust.root_of(candidate) == folder_trust.root_of(main_folder)
    except OSError:
        return False


def _read_trusted_rule(primary: Path, fallback: Optional[Path], rel: str) -> Optional[RuleFile]:
    for base in (primary, fallback):
        if base is None:
            continue
        candidate = base / rel
        if candidate.is_file():
            if folder_trust.allows(candidate, note=True):
                return read(base, rel)
            return None
    return None


def in_use(cwd: Optional[Path] = None) -> tuple[Optional[Path], list[RuleFile]]:
    """The folder of the running conversation's project (or active checkout), and the rule files it uses.

    Includes both explicitly chosen third-party rule files for the registered
    project and auto-discovered trusted native ``.openprogram/rules/*.md`` files
    (which also load outside a registered project record, such as ``-p`` runs).
    """
    from openprogram.state.store.project.current import current_project, folder_of
    from openprogram.state.worktree.context import current_worktree_path

    active_root: Optional[Path] = None
    if cwd is not None:
        active_root = _checkout_root(cwd)
    else:
        wt_ctx = current_worktree_path()
        if wt_ctx:
            active_root = _checkout_root(Path(wt_ctx))

    project = current_project()
    if project is not None:
        proj_folder = folder_of(project)
        paths = chosen_paths(project.id)
        if proj_folder is None and active_root is None:
            return None, []
        # Prefer the active worktree checkout when it belongs to this project so
        # branch-local rule edits and worktree-relative paths resolve cleanly.
        if active_root is not None and (proj_folder is None or _is_worktree_of(active_root, proj_folder)):
            primary = active_root
            fallback = proj_folder if (proj_folder is not None and proj_folder.resolve() != active_root.resolve()) else None
        else:
            primary = proj_folder
            fallback = None
        assert primary is not None
        rules: list[RuleFile] = []
        seen_paths: set[str] = set()
        for rule in native_rules(primary):
            seen_paths.add(rule.path)
            rules.append(rule)
        if fallback is not None:
            for rule in native_rules(fallback):
                if rule.path not in seen_paths:
                    seen_paths.add(rule.path)
                    rules.append(rule)
        for path in paths:
            if path in seen_paths:
                continue
            rule = _read_trusted_rule(primary, fallback, path)
            if rule is not None:
                seen_paths.add(rule.path)
                rules.append(rule)
        if not rules:
            return None, []
        return primary, rules

    # Outside a registered project record (for example CLI `-p`): auto-discover
    # trusted `.openprogram/rules/*.md` from the active checkout or working dir.
    if active_root is None:
        from openprogram.state.paths import get_default_workdir

        active_root = _checkout_root(Path(get_default_workdir()))
    if not active_root.is_dir():
        return None, []
    found_native = native_rules(active_root)
    if not found_native:
        return None, []
    return active_root, found_native


# --- which files a rule is for --------------------------------------------------

def _alternatives(pattern: str) -> list[str]:
    """``a.{ts,tsx}`` as ``a.ts`` and ``a.tsx``."""
    match = re.search(r"\{([^{}]*)\}", pattern)
    if match is None:
        return [pattern]
    return [text for option in match[1].split(",")
            for text in _alternatives(pattern[:match.start()] + option + pattern[match.end():])][:64]


def _expression(pattern: str) -> str:
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pattern[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return out


def matches(rule: RuleFile, relative: str) -> bool:
    """Whether ``rule`` is for the file ``relative``, a path in the project's folder.
    A pattern without a folder names files at any depth."""
    for written in rule.globs:
        for pattern in _alternatives(written.removeprefix("./").lstrip("/")):
            if "/" not in pattern:
                pattern = f"**/{pattern}"
            if re.fullmatch(_expression(pattern) + ("(?:/.*)?" if not pattern.endswith("*") else ""), relative):
                return True
    return False


__all__ = ["OWNERS", "PLACES", "RuleFile", "SETTING", "available", "choose", "chosen_paths", "in_use", "matches", "native_rules", "read"]
