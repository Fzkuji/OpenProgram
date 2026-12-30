"""Where each app keeps its setup, read as :class:`~.found.Found` items.

Claude Code (``$CLAUDE_CONFIG_DIR``, ``~/.claude`` and ``~/.claude.json``),
Claude Desktop (``claude_desktop_config.json`` and its extensions), Codex (``$CODEX_HOME``,
``~/.codex``), Cursor (``~/.cursor`` and the editor's own store),
Antigravity (``~/.gemini``) and Hermes (``$HERMES_HOME``); then the folders
of projects (``project_folders``). Sign-in files are not opened. Every
reader leaves out what is not there; a file that is there and cannot be read
is named in the scan's ``unreadable``, and what is there and has no
counterpart here is counted in its ``left_out``.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Optional

from openprogram.host._platform.filesystem import walk
from openprogram.state.files.frontmatter import parse_frontmatter
from openprogram.state.files.text_encoding import read_text, text_or_none
from openprogram.state.store.session.external_import import cursor, hermes
from openprogram.state.store.session.external_import.model import ANTIGRAVITY, CLAUDE_CODE, CODEX, CURSOR, HERMES

from . import desktop_extensions, hooks, models, plugin_packages, project_folders
from .found import (
    CLAUDE_DESKTOP, COMMAND, INSTRUCTIONS, MCP, MEMORY, PROJECTS, SETTING, SKILL, Found, without_secrets,
)
from .rules import (
    antigravity_permission_mode,
    antigravity_rules,
    claude_permission_mode,
    codex_permission_mode,
    codex_permission_summary,
    codex_rules,
    cursor_rules,
    hermes_permission_mode,
    translated,
)
from .servers import converted

_log = logging.getLogger(__name__)

#: A skill larger than this is left out: a folder beside its SKILL.md is then no skill of text and scripts.
MAX_SKILL_FILES = 500
MAX_SKILL_BYTES = 32 * 1024 * 1024
MAX_TEXT_BYTES = 1024 * 1024
#: One record of memory holds about this many characters of a longer note.
MEMORY_CHARS = 1500
_IMPORT_LINE = re.compile(r"(?m)^[ \t]*@(\S+)[ \t]*$")
#: Folders of a skill that hold no part of it.
_OWN_WORK = frozenset({".git", "node_modules", ".venv"})
_NOT_COPIED = _OWN_WORK | {"__pycache__", ".DS_Store"}
#: The key Cursor's editor keeps the User Rules under.
_CURSOR_RULES = "aicontext.personalContext"


class Unreadable(list):
    """The files that are there and could not be read: ``{"app", "path"}``."""

    def __init__(self) -> None:
        super().__init__()
        #: What has no counterpart here: ``{"app", "kind", "count", "reason"}``.
        self.left_out: list[dict[str, Any]] = []

    def add(self, app: str, path: Path) -> None:
        if (row := {"app": app, "path": str(path)}) not in self:
            self.append(row)

    def leave_out(self, app: str, kind: str, count: int, reason: str) -> None:
        for row in self.left_out:
            if (row["app"], row["kind"], row["reason"]) == (app, kind, reason):
                row["count"] += count
                return
        self.left_out.append({"app": app, "kind": kind, "count": count, "reason": reason})


def _document(app: str, path: Path, unreadable: Unreadable, parse: Callable[[str], Any] = json.loads) -> dict[str, Any]:
    try:
        value = parse(read_text(path))
    except FileNotFoundError:
        return {}
    except Exception as exc:  # noqa: BLE001 - each parser has errors of its own; the person is told which file
        _log.info("setup import: %s cannot be read (%s)", path, type(exc).__name__)
        unreadable.add(app, path)
        return {}
    return value if isinstance(value, dict) else {}


def _text(path: Path) -> str:
    try:
        if path.stat().st_size > MAX_TEXT_BYTES:
            return ""
    except OSError:
        return ""
    return (text_or_none(path) or "").removeprefix("\ufeff").strip()


def _children(folder: Path) -> list[Path]:
    try:
        return sorted(folder.iterdir())
    except OSError:
        return []


def _markdown_below(folder: Path, suffixes: tuple[str, ...] = (".md",)) -> list[Path]:
    if not folder.is_dir():
        return []
    return sorted(Path(root) / name for root, _dirs, names in walk(folder) for name in names
                  if name.lower().endswith(suffixes))


# --- the kinds ------------------------------------------------------------

def _started_in(cwd: str, folder: str) -> str:
    """The folder a server starts in, "" for one only its app can tell."""
    if not cwd:
        return folder
    path = Path(cwd.replace("${workspaceFolder}", folder or "${workspaceFolder}")).expanduser()
    path = path if path.is_absolute() or not folder else Path(folder) / path
    return str(path) if path.is_absolute() else ""


def _servers(app: str, servers: Any, source: Path, *, folder: str = "", key: str = "") -> Iterator[Found]:
    """``folder`` is the project the servers are for, ``key`` the file there that names them."""
    for name, raw in (servers.items() if isinstance(servers, dict) else ()):
        name = str(name)
        server = converted(name, raw)
        if server is None:
            continue
        entry = server.clean
        notes: list[dict[str, Any]] = []
        if entry["type"] == "local":
            started_in = _started_in(server.cwd, folder)
            if started_in:
                server.entry["cwd"] = entry["cwd"] = started_in
            elif server.cwd:
                notes.append({"code": "cwd", "folder": server.cwd})
        if not server.entry["enabled"] and not server.missing:
            notes.append({"code": "off"})
        if "auth" in entry:
            notes.append({"code": "sign_in"})
        detail = " ".join(entry["command"]) if entry["type"] == "local" else entry["url"]
        place = f"{key}/{name}" if key else name
        yield Found(app, MCP, f"{place}@{folder}" if folder else place, name, str(source), detail=detail[:200],
                    payload=server, secrets=server.secrets, missing=server.missing, notes=notes,
                    suggested=not folder, folder=folder)


def skill_files(folder: Path) -> Optional[dict[str, bytes]]:
    """A skill's files by their path in it; ``None`` when it is too large to be one."""
    files: dict[str, bytes] = {}
    size = 0
    for root, folders, names in walk(folder):
        folders[:] = [d for d in folders if d not in _NOT_COPIED]
        for name in names:
            path = Path(root) / name
            if name in _NOT_COPIED or not path.is_file():
                continue
            size += path.stat().st_size
            if size > MAX_SKILL_BYTES or len(files) >= MAX_SKILL_FILES:
                return None
            files[path.relative_to(folder).as_posix()] = path.read_bytes()
    return files


def holds_own_work(folder: Path) -> bool:
    """Whether a copied skill has something in it that was added here and that :func:`skill_files` leaves out: a
    repository, an environment, installed packages. What the system or Python writes by itself does not count."""
    return any(not _OWN_WORK.isdisjoint((*folders, *names)) for _root, folders, names in walk(folder))


def clean_skill(files: dict[str, bytes]) -> tuple[dict[str, bytes], list[str]]:
    """The files without credentials, and the names of those that held one."""
    clean, held = {}, []
    for path, data in files.items():
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            clean[path] = data
            continue
        cleaned, names = without_secrets(text)
        if names:
            held.append(path)
        clean[path] = cleaned.encode("utf-8") if names else data
    return clean, held


def _skills(app: str, root: Path, *, leave_out: Iterable[str] = (), depth: int = 1) -> Iterator[Found]:
    """The folders with a SKILL.md at most ``depth`` levels below ``root``."""
    for folder in _children(root):
        if folder.name.startswith(".") or folder.name in leave_out or not folder.is_dir():
            continue
        if not (folder / "SKILL.md").is_file():
            if depth > 1:
                yield from _skills(app, folder, leave_out=leave_out, depth=depth - 1)
            continue
        try:
            files = skill_files(folder)
        except OSError:
            _log.warning("setup import: the skill %s cannot be read", folder, exc_info=True)
            continue
        if files is None:
            continue
        clean, held = clean_skill(files)
        about, _body = parse_frontmatter(_text(folder / "SKILL.md"))
        detail = about.get("description") or ""
        yield Found(app, SKILL, folder.name, folder.name, str(folder), detail=str(detail)[:200],
                    payload=(files, clean), secrets=held)


def _commands(app: str, root: Path) -> Iterator[Found]:
    for path in _markdown_below(root):
        text = _text(path)
        if not text:
            continue
        relative = path.relative_to(root).as_posix()
        clean, held = without_secrets(text)
        about, _body = parse_frontmatter(text)
        yield Found(app, COMMAND, relative, relative.removesuffix(".md"), str(path),
                    detail=str(about.get("description") or "")[:200],
                    payload=(text, clean), secrets=held)


def _with_imports(path: Path, within: Path, seen: set[Path]) -> str:
    """A CLAUDE.md with the files its ``@path`` lines name in the same folder put in their place."""
    real = path.resolve()
    if real in seen or len(seen) > 20:
        return ""
    seen.add(real)

    def put_in(match: re.Match[str]) -> str:
        named = Path(match.group(1)).expanduser()
        target = named if named.is_absolute() else path.parent / named
        try:
            inside = target.is_file() and target.resolve().is_relative_to(within.resolve())
        except OSError:
            inside = False
        return _with_imports(target, within, seen) if inside else match.group()

    return _IMPORT_LINE.sub(put_in, _text(path))


def _instructions(app: str, key: str, text: str, source: Path, *, suggested: bool = True) -> Iterator[Found]:
    if not text.strip():
        return
    clean, held = without_secrets(text.strip())
    first = next((line.strip("# \t") for line in clean.splitlines() if line.strip("#- \t")), "")
    yield Found(app, INSTRUCTIONS, key, key, str(source), detail=first[:200], payload=(text.strip(), clean),
                secrets=held, suggested=suggested)


def _rule_text(path: Path) -> str:
    """A rule file as it reads among instructions for every project: its files named, no front matter."""
    about, body = parse_frontmatter(_text(path))
    files = about.get("paths") or about.get("globs") or ""
    files = ", ".join(files) if isinstance(files, list) else str(files).strip()
    return (f"For files matching {files}:\n\n" if files else "") + body.strip()


def _records(text: str, title: str = "") -> list[str]:
    """A note as records of memory: one paragraph each, about ``MEMORY_CHARS`` at most."""
    parts, current, heading = [], "", title
    for block in re.split(r"\n\s*\n|\n(?=#{1,6} )", text):
        line, _, rest = block.strip().partition("\n")
        if line.startswith("#"):
            if current:
                parts.append(current)
            heading, block, current = line.strip("# \t") or heading, rest, ""
        words = " ".join(block.split())
        if not words:
            continue
        if not current:
            current = f"{heading}: {words}" if heading else words
        elif len(current) + len(words) > MEMORY_CHARS:
            parts.append(current)
            current = f"{heading}: {words}" if heading else words
        else:
            current += " " + words
    return parts + [current] if current else parts


def _memory(app: str, key: str, name: str, source: Path, records: list[str], *, folder: str = "",
            about_user: bool = False) -> Iterator[Found]:
    kept, held = [], []
    for record in records:
        clean, names = without_secrets(record)
        kept.append(clean)
        held += [n for n in names if n not in held]
    if kept:
        yield Found(app, MEMORY, key, name, str(source), detail=str(len(kept)),
                    payload={"records": list(zip(records, kept)), "folder": folder, "about_user": about_user},
                    secrets=held)


# --- the apps -------------------------------------------------------------

def _claude_folders(document: dict[str, Any]) -> dict[str, str]:
    """The folders Claude Code worked in, by the name it gives each one's records."""
    projects = document.get("projects")
    return {re.sub(r"[^A-Za-z0-9]", "-", os.path.normpath(folder)): folder
            for folder in (projects if isinstance(projects, dict) else {})}


def claude_document(unreadable: Unreadable) -> tuple[Path, dict[str, Any]]:
    """Claude Code's own file, with its servers and the folders it worked in."""
    from openprogram.models.gateway.agents.claude_code import claude_global, home

    main = claude_global(home(), own=not os.environ.get("CLAUDE_CONFIG_DIR"))
    return main, _document(CLAUDE_CODE, main, unreadable)


def codex_config(unreadable: Unreadable) -> tuple[Path, dict[str, Any]]:
    """Codex's folder and its ``config.toml``."""
    import tomllib

    root = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    return root, _document(CODEX, root / "config.toml", unreadable, tomllib.loads)


def claude_desktop(unreadable: Unreadable) -> Iterator[Found]:
    from openprogram.models.gateway.agents import desktop_dirs

    data = desktop_dirs.find().data
    path = data / "claude_desktop_config.json"
    if path.is_file():
        yield from _servers(CLAUDE_DESKTOP, _document(CLAUDE_DESKTOP, path, unreadable).get("mcpServers"), path)
    for name, server, folder in desktop_extensions.read(data, lambda p: _document(CLAUDE_DESKTOP, p, unreadable)):
        for item in _servers(CLAUDE_DESKTOP, {name: server}, folder / "manifest.json", key="extensions"):
            item.notes.append({"code": "extension"})
            yield item


def claude_code(unreadable: Unreadable) -> Iterator[Found]:
    from openprogram.models.gateway.agents.claude_code import home

    root = home()
    main, document = claude_document(unreadable)
    settings = _document(CLAUDE_CODE, root / "settings.json", unreadable)
    local_settings = _document(CLAUDE_CODE, root / "settings.local.json", unreadable)
    yield from _servers(CLAUDE_CODE, document.get("mcpServers"), main)
    projects = document.get("projects")
    for folder, project in (projects.items() if isinstance(projects, dict) else ()):
        if isinstance(project, dict):
            yield from _servers(CLAUDE_CODE, project.get("mcpServers"), main, folder=str(folder))
    yield from _skills(CLAUDE_CODE, root / "skills")
    yield from _commands(CLAUDE_CODE, root / "commands")
    yield from _instructions(CLAUDE_CODE, "CLAUDE.md", _with_imports(root / "CLAUDE.md", root, set()),
                             root / "CLAUDE.md")
    for path in _markdown_below(root / "rules"):
        yield from _instructions(CLAUDE_CODE, path.relative_to(root).as_posix(), _rule_text(path), path)
    folders = _claude_folders(document)
    for project in _children(root / "projects"):
        yield from _claude_memory(project, folders.get(project.name, ""))
    yield from plugin_packages.claude_code(CLAUDE_CODE, root, settings, unreadable.leave_out)
    if settings.get("disableAllHooks") is not True:
        yield from hooks.read(CLAUDE_CODE, settings.get("hooks"), root / "settings.json", unreadable.leave_out)
    yield from _claude_settings(root, settings, document, local_settings=local_settings, unreadable=unreadable)
    yield from models.read(CLAUDE_CODE, local_settings.get("model") or settings.get("model"),
                           root / ("settings.local.json" if local_settings.get("model") else "settings.json"))


def _claude_memory(project: Path, folder: str) -> Iterator[Found]:
    notes = _markdown_below(project / "memory")
    # MEMORY.md is the list of the notes beside it; alone it holds the notes itself.
    notes = [n for n in notes if n.name != "MEMORY.md"] or notes
    records: list[str] = []
    for note in notes:
        about, body = parse_frontmatter(_text(note))
        title = about.get("description") or about.get("name") or ("" if note.name == "MEMORY.md" else note.stem)
        records += _records(body, str(title))
    yield from _memory(CLAUDE_CODE, project.name, folder or project.name, project / "memory", records, folder=folder)


def _permission_mode(
    app: str,
    key: str,
    mode: Optional[str],
    source: Path,
    *,
    folder: str = "",
    source_summary: str = "",
) -> Iterator[Found]:
    if not mode:
        return
    payload: dict[str, Any] = {
        "key": "permission_mode" if folder else "tools.default_permission_mode",
        "value": mode,
    }
    if source_summary:
        payload["source_summary"] = source_summary
    yield Found(
        app, SETTING, f"{key}@{folder}" if folder else key, mode, str(source),
        detail="permission_mode", payload=payload, folder=folder, suggested=False,
    )


def _claude_settings(
    root: Path,
    settings: dict[str, Any],
    document: dict[str, Any],
    *,
    local_settings: Optional[dict[str, Any]] = None,
    unreadable: Optional[Unreadable] = None,
) -> Iterator[Found]:
    local = local_settings if isinstance(local_settings, dict) else {}
    styles = root / "output-styles"
    for path in _markdown_below(styles):
        text = _text(path)
        if path.parent == styles and text:
            clean, held = without_secrets(text)
            yield Found(CLAUDE_CODE, SETTING, f"output-styles/{path.name}", path.stem, str(path),
                        detail="output_style", payload={"style": (text, clean)}, secrets=held)
    active = local.get("outputStyle") or settings.get("outputStyle")
    if isinstance(active, str) and active and active.lower() != "default":
        source = root / ("settings.local.json" if local.get("outputStyle") else "settings.json")
        yield Found(CLAUDE_CODE, SETTING, "outputStyle", active, str(source),
                    detail="active_output_style", payload={"key": "agent.output_style", "value": active})
    if "vim" in (local.get("editorMode"), settings.get("editorMode"), document.get("editorMode")):
        source = root / ("settings.local.json" if local.get("editorMode") == "vim" else "settings.json")
        yield Found(CLAUDE_CODE, SETTING, "editorMode", "Vim", str(source), detail="vim_mode",
                    payload={"key": "editor.vim_mode", "value": True})
    permissions = settings.get("permissions") if isinstance(settings.get("permissions"), dict) else {}
    local_permissions = local.get("permissions") if isinstance(local.get("permissions"), dict) else {}
    for behavior in ("deny", "ask", "allow"):
        combined: list[Any] = []
        rule_source = root / "settings.json"
        for src_path, perms in ((root / "settings.json", permissions), (root / "settings.local.json", local_permissions)):
            rules = perms.get(behavior)
            if isinstance(rules, list) and rules:
                if not combined:
                    rule_source = src_path
                combined.extend(rules)
        if combined:
            kept, left = translated(combined, behavior, root)
            yield from _permission_rules(CLAUDE_CODE, behavior, kept, left, rule_source, unreadable=unreadable)
    raw_mode = local_permissions.get("defaultMode") or permissions.get("defaultMode")
    mode_source = root / ("settings.local.json" if local_permissions.get("defaultMode") else "settings.json")
    mode = claude_permission_mode(raw_mode, allow_accept_edits=False)
    yield from _permission_mode(
        CLAUDE_CODE, "defaultMode", mode, mode_source,
        source_summary=f"defaultMode = {raw_mode}" if isinstance(raw_mode, str) and raw_mode else "",
    )


def _permission_rules(
    app: str,
    behavior: str,
    rules: list[str],
    left: int,
    source: Path,
    *,
    folder: str = "",
    prefix: str = "",
    suggested: Optional[bool] = None,
    unreadable: Optional[Unreadable] = None,
) -> Iterator[Found]:
    clean = [rule for rule in rules if not without_secrets(rule)[1]]
    left += len(rules) - len(clean)
    if clean:
        key_base = f"{prefix}/permissions.{behavior}" if prefix else f"permissions.{behavior}"
        yield Found(
            app, SETTING, f"{key_base}@{folder}" if folder else key_base, behavior, str(source),
            detail=f"permission_{behavior}", payload={"rules": clean, "behavior": behavior},
            notes=[{"code": "rules", "rules": clean, "left_out": left}],
            # What may run without a question is the person's to say again.
            suggested=(behavior != "allow" and not folder) if suggested is None else suggested,
            folder=folder,
        )
    elif left and unreadable is not None:
        unreadable.leave_out(app, SETTING, left, "rule")


def _codex_rules(
    root: Path,
    unreadable: Unreadable,
    *,
    app: str = CODEX,
    folder: str = "",
    prefix: str = "",
    suggested: Optional[bool] = None,
) -> Iterator[Found]:
    found: dict[str, list[str]] = {"deny": [], "ask": [], "allow": []}
    left = 0
    for path in _children(root / "rules"):
        if path.suffix != ".rules" or not (text := _text(path)):
            continue
        try:
            rules, count = codex_rules(text)
        except (SyntaxError, ValueError):
            unreadable.add(app, path)
            continue
        left += count
        for behavior, here in rules.items():
            found[behavior] += [rule for rule in here if rule not in found[behavior]]
    for behavior, rules in found.items():
        yield from _permission_rules(
            app, behavior, rules, 0, root / "rules",
            folder=folder, prefix=prefix, suggested=suggested,
        )
    if left:
        unreadable.leave_out(app, SETTING, left, "rule")


def codex(unreadable: Unreadable) -> Iterator[Found]:
    root, config = codex_config(unreadable)
    yield from _servers(CODEX, config.get("mcp_servers"), root / "config.toml")
    yield from _skills(CODEX, root / "skills")
    if root.is_dir():
        # The folder several agents share; it is listed under the app that reads it first.
        yield from _skills(CODEX, Path.home() / ".agents" / "skills")
    yield from _commands(CODEX, root / "prompts")
    for name in ("AGENTS.override.md", "AGENTS.md"):  # Codex reads the first one that has text.
        text = _text(root / name)
        if text:
            yield from _instructions(CODEX, name, text, root / name)
            break
    memories = root / "memories"
    path = next((p for p in (memories / "MEMORY.md", memories / "memory_summary.md") if _text(p)), None)
    if path is not None:
        yield from _memory(CODEX, "memories", path.name, path, _records(_text(path)))
    yield from plugin_packages.codex(CODEX, root, config, unreadable.leave_out)
    features = config.get("features") if isinstance(config.get("features"), dict) else {}
    if features.get("hooks") is not False:
        # Both files count for Codex.
        for source, value in ((root / "hooks.json", _document(CODEX, root / "hooks.json", unreadable).get("hooks")),
                              (root / "config.toml", config.get("hooks"))):
            yield from hooks.read(CODEX, value, source, unreadable.leave_out)
    yield from _codex_rules(root, unreadable)
    yield from _permission_mode(
        CODEX, "permission_mode", codex_permission_mode(config, allow_accept_edits=False),
        root / "config.toml", source_summary=codex_permission_summary(config),
    )
    yield from models.read(CODEX, config.get("model"), root / "config.toml")


def cursor_app(unreadable: Unreadable) -> Iterator[Found]:
    editor, _cli = cursor.default_homes()
    root = Path.home() / ".cursor"
    yield from _servers(CURSOR, _document(CURSOR, root / "mcp.json", unreadable).get("mcpServers"), root / "mcp.json")
    yield from _skills(CURSOR, root / "skills")
    yield from _commands(CURSOR, root / "commands")
    store = editor / cursor.EDITOR_DB
    yield from _instructions(CURSOR, "User Rules", _cursor_rules(store), store)
    for path in _markdown_below(root / "rules", (".md", ".mdc")):
        yield from _instructions(CURSOR, path.relative_to(root).as_posix(), _rule_text(path), path)
    yield from hooks.read_cursor(CURSOR, _document(CURSOR, root / "hooks.json", unreadable).get("hooks"),
                                 root / "hooks.json", unreadable.leave_out)
    cli_config = _cli / "cli-config.json"
    if not cli_config.is_file() and _cli != root and (root / "cli-config.json").is_file():
        cli_config = root / "cli-config.json"
    settings = _document(CURSOR, cli_config, unreadable)
    if isinstance(settings.get("editor"), dict) and settings["editor"].get("vimMode") is True:
        yield Found(CURSOR, SETTING, "editor.vimMode", "Vim", str(cli_config), detail="vim_mode",
                    payload={"key": "editor.vim_mode", "value": True})
    permissions = settings.get("permissions") if isinstance(settings.get("permissions"), dict) else {}
    for behavior in ("deny", "ask", "allow"):
        rules = permissions.get(behavior)
        if isinstance(rules, list) and rules:
            kept, left = cursor_rules(rules, behavior, cli_config.parent)
            yield from _permission_rules(CURSOR, behavior, kept, left, cli_config, unreadable=unreadable)


def _cursor_rules(store: Path) -> str:
    if not store.is_file():
        return ""
    try:
        with closing(cursor._connect(store, untouched=True)) as db:
            row = db.execute("SELECT value FROM ItemTable WHERE key = ?", (_CURSOR_RULES,)).fetchone()
    except sqlite3.Error:
        _log.debug("setup import: Cursor's User Rules not read", exc_info=True)
        return ""
    value = row[0] if row else ""
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value or "")


def antigravity(unreadable: Unreadable) -> Iterator[Found]:
    gemini = Path.home() / ".gemini"
    homes = [h for h in (gemini / "antigravity", gemini / "antigravity-cli", gemini / "config") if h.is_dir()]
    if not homes:
        return  # ``~/.gemini`` alone is Gemini CLI's.
    mode: Optional[str] = None
    mode_source: Optional[Path] = None
    mode_summary = ""
    ag_rules: dict[str, list[str]] = {"deny": [], "ask": [], "allow": []}
    ag_left: dict[str, int] = {"deny": 0, "ask": 0, "allow": 0}
    ag_rule_source: dict[str, Path] = {}
    config_json = gemini / "config" / "config.json"
    if config_json.is_file():
        cfg = _document(ANTIGRAVITY, config_json, unreadable)
        user_settings = cfg.get("userSettings") if isinstance(cfg.get("userSettings"), dict) else {}
        raw_preset = user_settings.get("permissionPreset")
        if mapped := antigravity_permission_mode(raw_preset):
            mode, mode_source, mode_summary = mapped, config_json, f"permissionPreset = {raw_preset}"
    for home in homes:
        path = home / "mcp_config.json"
        yield from _servers(ANTIGRAVITY, _document(ANTIGRAVITY, path, unreadable).get("mcpServers"), path)
        yield from _skills(ANTIGRAVITY, home / "skills")
        for name in ("global_workflows", "workflows"):
            yield from _commands(ANTIGRAVITY, home / name)
        for item in _children(home / "knowledge"):
            about = _document(ANTIGRAVITY, item / "metadata.json", unreadable)
            title = str(about.get("title") or item.name)
            yield from _memory(ANTIGRAVITY, item.name, title, item, _records(str(about.get("summary") or ""), title))
        settings_path = home / "settings.json"
        if settings_path.is_file():
            settings = _document(ANTIGRAVITY, settings_path, unreadable)
            if mode is None:
                raw_preset = settings.get("permissionPreset") or settings.get("globalPreset")
                if mapped := antigravity_permission_mode(raw_preset):
                    mode, mode_source, mode_summary = mapped, settings_path, f"permissionPreset = {raw_preset}"
            permissions = settings.get("permissions") if isinstance(settings.get("permissions"), dict) else {}
            if mode is None and permissions.get("defaultMode"):
                raw_default = permissions.get("defaultMode")
                if mapped := claude_permission_mode(raw_default, allow_accept_edits=False):
                    mode, mode_source, mode_summary = mapped, settings_path, f"defaultMode = {raw_default}"
            for behavior in ("deny", "ask", "allow"):
                rules = permissions.get(behavior)
                if isinstance(rules, list) and rules:
                    kept, left = antigravity_rules(rules, behavior, home)
                    ag_rule_source.setdefault(behavior, settings_path)
                    ag_rules[behavior] += [rule for rule in kept if rule not in ag_rules[behavior]]
                    ag_left[behavior] += left
    if mode is not None and mode_source is not None:
        yield from _permission_mode(ANTIGRAVITY, "permission_mode", mode, mode_source, source_summary=mode_summary)
    for behavior in ("deny", "ask", "allow"):
        if ag_rules[behavior] or ag_left[behavior]:
            yield from _permission_rules(
                ANTIGRAVITY, behavior, ag_rules[behavior], ag_left[behavior],
                ag_rule_source.get(behavior, homes[0] / "settings.json"), unreadable=unreadable,
            )
    yield from _instructions(ANTIGRAVITY, "GEMINI.md", _with_imports(gemini / "GEMINI.md", gemini, set()),
                             gemini / "GEMINI.md")


def hermes_agent(unreadable: Unreadable) -> Iterator[Found]:
    import yaml

    root = hermes.home()
    config = _document(HERMES, root / "config.yaml", unreadable, yaml.safe_load)
    yield from _servers(HERMES, config.get("mcp_servers"), root / "config.yaml")
    # Its own skills, copied there by its installer, are listed in this file as ``name:hash``.
    own = {line.partition(":")[0].strip() for line in _text(root / "skills" / ".bundled_manifest").splitlines()}
    yield from _skills(HERMES, root / "skills", leave_out=own, depth=3)
    # The voice Hermes speaks in, for whoever wants it here too.
    yield from _instructions(HERMES, "SOUL.md", _text(root / "SOUL.md"), root / "SOUL.md", suggested=False)
    for name in ("MEMORY.md", "USER.md"):
        path = root / "memories" / name
        entries = [" ".join(entry.split()) for entry in re.split(r"(?m)^\s*§\s*$", _text(path))]
        yield from _memory(HERMES, name, name, path, [e for e in entries if e], about_user=name == "USER.md")
    approvals = config.get("approvals") if isinstance(config.get("approvals"), dict) else {}
    if mode := hermes_permission_mode(config):
        raw_mode = approvals.get("mode")
        shown = "off" if raw_mode is False else str(raw_mode)
        yield from _permission_mode(
            HERMES, "permission_mode", mode, root / "config.yaml", source_summary=f"approvals.mode = {shown}",
        )
    allowlist = config.get("command_allowlist")
    if isinstance(allowlist, list) and allowlist:
        unreadable.leave_out(HERMES, SETTING, len(allowlist), "rule")


READERS: dict[str, Callable[[Unreadable], Iterator[Found]]] = {
    CLAUDE_CODE: claude_code, CLAUDE_DESKTOP: claude_desktop, CODEX: codex, CURSOR: cursor_app,
    ANTIGRAVITY: antigravity, HERMES: hermes_agent, PROJECTS: project_folders.read,
}


def fingerprint(value: Any) -> str:
    if isinstance(value, dict):
        value = sorted(value.items())  # A folder's files come in another order on another disk.
    return hashlib.sha256(repr(value).encode("utf-8", "replace")).hexdigest()
