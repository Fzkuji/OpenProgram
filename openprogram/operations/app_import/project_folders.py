"""What the folders of projects hold for an agent that works there: servers, rule files and permissions.

A server of ``.mcp.json`` (Claude Code), ``.cursor/mcp.json`` or
``.codex/config.toml`` is brought over for that project alone
(``extensions.mcp.scope``), a rule file is used where it is
(``prompt_assembly.project_rules``), and project-level permission modes and
rules (``.claude/settings.json``, ``.claude/settings.local.json``,
``.codex/config.toml``, ``.codex/rules/*.rules``, ``.cursor/cli.json``,
``.cursor/cli-config.json``) are written to that project's settings alone.
Someone else may have written them into the repository, so none is ticked
before the person chooses.

The folders are the projects OpenProgram has and those Claude Code and Codex
worked in, as far as they are on this computer.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Iterator

from openprogram.runtime.context.prompt_assembly import project_rules

from .found import PROJECTS, RULE_FILE, Found
from .rules import (
    claude_permission_mode,
    codex_permission_mode,
    codex_permission_summary,
    cursor_rules,
    translated,
)

MAX_FOLDERS = 200
#: The files with a project's servers, and the key they are under.
_SERVER_FILES = ((".mcp.json", "mcpServers"), (".cursor/mcp.json", "mcpServers"))


def _project_map(document: dict[str, Any]) -> dict[Path, dict[str, Any]]:
    projects = document.get("projects")
    if not isinstance(projects, dict):
        return {}
    mapped: dict[Path, dict[str, Any]] = {}
    for name, entry in projects.items():
        if not isinstance(entry, dict) or not os.path.isabs(str(name)):
            continue
        if os.name == "nt" and str(name).startswith(("\\\\", "//")):
            continue
        try:
            mapped[Path(str(name)).resolve()] = entry
        except OSError:
            continue
    return mapped


def _folder_context(unreadable: Any) -> tuple[list[Path], Path, dict[Path, dict[str, Any]], Path, dict[Path, dict[str, Any]]]:
    from openprogram.state.store.project import project_store

    from .sources import claude_document, codex_config

    claude_path, claude_doc = claude_document(unreadable)
    codex_root, codex_doc = codex_config(unreadable)
    named = [project.path for project in project_store.list_projects()
             if project.path and not project.is_default and not project.hidden]
    for document in (claude_doc, codex_doc):
        projects = document.get("projects")
        named += [str(folder) for folder in projects] if isinstance(projects, dict) else []
    seen: set[Path] = set()
    folders: list[Path] = []
    home = Path.home().resolve()
    for name in named:
        # A share or another system's folder is not looked for: that can take minutes.
        if os.name == "nt" and str(name).startswith(("\\\\", "//")) or not os.path.isabs(name):
            continue
        try:
            folder = Path(name).resolve()
            here = folder.is_dir()
        except OSError:
            continue
        if here and folder != home and folder not in seen and len(seen) < MAX_FOLDERS:
            seen.add(folder)
            folders.append(folder)
    return folders, claude_path, _project_map(claude_doc), codex_root / "config.toml", _project_map(codex_doc)


def _folders(unreadable: Any) -> Iterator[Path]:
    yield from _folder_context(unreadable)[0]


def _claude_project_permissions(
    folder: Path,
    claude_path: Path,
    claude_entry: dict[str, Any],
    unreadable: Any,
) -> Iterator[Found]:
    from .sources import _document, _permission_mode, _permission_rules

    settings_path = folder / ".claude" / "settings.json"
    local_path = folder / ".claude" / "settings.local.json"
    settings = _document(PROJECTS, settings_path, unreadable) if settings_path.is_file() else {}
    local = _document(PROJECTS, local_path, unreadable) if local_path.is_file() else {}
    perms = settings.get("permissions") if isinstance(settings.get("permissions"), dict) else {}
    local_perms = local.get("permissions") if isinstance(local.get("permissions"), dict) else {}

    for behavior in ("deny", "ask", "allow"):
        combined: list[Any] = []
        rule_source = settings_path
        for src_path, table in ((settings_path, perms), (local_path, local_perms)):
            rules = table.get(behavior)
            if isinstance(rules, list) and rules:
                if not combined:
                    rule_source = src_path
                combined.extend(rules)
        if behavior == "allow":
            legacy_allow = claude_entry.get("allowedTools")
            if isinstance(legacy_allow, list) and legacy_allow:
                if not combined:
                    rule_source = claude_path
                combined.extend(legacy_allow)
        if combined:
            kept, left = translated(combined, behavior, folder / ".claude", folder=folder)
            yield from _permission_rules(
                PROJECTS, behavior, kept, left, rule_source,
                folder=str(folder), prefix=".claude", suggested=False, unreadable=unreadable,
            )

    raw_mode = local_perms.get("defaultMode") or perms.get("defaultMode")
    mode_source = local_path if local_perms.get("defaultMode") else settings_path
    mode = claude_permission_mode(raw_mode, allow_accept_edits=True)
    yield from _permission_mode(
        PROJECTS, ".claude/permission_mode", mode, mode_source,
        folder=str(folder), source_summary=f"defaultMode = {raw_mode}" if isinstance(raw_mode, str) and raw_mode else "",
    )


def _codex_project_permissions(
    folder: Path,
    codex_path: Path,
    codex_project_doc: dict[str, Any],
    global_codex_path: Path,
    codex_entry: dict[str, Any],
    unreadable: Any,
) -> Iterator[Found]:
    from .sources import _codex_rules, _permission_mode

    trust_level = str(codex_entry.get("trust_level") or "").strip().lower()
    if trust_level == "untrusted":
        # Codex restricts untrusted folders to read-only/ask and ignores project .codex/config.toml.
        yield from _permission_mode(
            PROJECTS, ".codex/permission_mode", "ask", global_codex_path,
            folder=str(folder), source_summary="trust_level = untrusted",
        )
        return

    mode = codex_permission_mode(codex_project_doc, allow_accept_edits=True)
    mode_source = codex_path
    summary = codex_permission_summary(codex_project_doc)
    if mode is None and codex_entry:
        mode = codex_permission_mode(codex_entry, allow_accept_edits=True)
        mode_source = global_codex_path
        summary = codex_permission_summary(codex_entry)
    yield from _permission_mode(
        PROJECTS, ".codex/permission_mode", mode, mode_source,
        folder=str(folder), source_summary=summary,
    )
    if (folder / ".codex" / "rules").is_dir():
        yield from _codex_rules(
            folder / ".codex", unreadable,
            app=PROJECTS, folder=str(folder), prefix=".codex", suggested=False,
        )


def _cursor_project_permissions(folder: Path, unreadable: Any) -> Iterator[Found]:
    from .sources import _document, _permission_rules

    cursor_dir = folder / ".cursor"
    docs: list[tuple[Path, dict[str, Any]]] = []
    for name in ("cli.json", "cli-config.json"):
        path = cursor_dir / name
        if path.is_file():
            docs.append((path, _document(PROJECTS, path, unreadable)))
    if not docs:
        return
    for behavior in ("deny", "ask", "allow"):
        combined: list[Any] = []
        rule_source = docs[0][0]
        for src_path, doc in docs:
            perms = doc.get("permissions") if isinstance(doc.get("permissions"), dict) else {}
            rules = perms.get(behavior)
            if isinstance(rules, list) and rules:
                if not combined:
                    rule_source = src_path
                combined.extend(rules)
        if combined:
            kept, left = cursor_rules(combined, behavior, cursor_dir, folder=folder)
            yield from _permission_rules(
                PROJECTS, behavior, kept, left, rule_source,
                folder=str(folder), prefix=".cursor", suggested=False, unreadable=unreadable,
            )


def read(unreadable: Any) -> Iterator[Found]:
    import json
    import tomllib

    from .sources import _document, _servers

    folders, claude_path, claude_projects, global_codex_path, codex_projects = _folder_context(unreadable)
    for folder in folders:
        for place, key in _SERVER_FILES:
            path = folder / place
            if path.is_file():
                yield from _servers(PROJECTS, _document(PROJECTS, path, unreadable, json.loads).get(key), path,
                                    folder=str(folder), key=place)
        codex_path = folder / ".codex" / "config.toml"
        codex_doc = _document(PROJECTS, codex_path, unreadable, tomllib.loads) if codex_path.is_file() else {}
        if codex_doc:
            yield from _servers(PROJECTS, codex_doc.get("mcp_servers"), codex_path,
                                folder=str(folder), key=".codex/config.toml")
        for rule in project_rules.available(folder):
            files = ", ".join(rule.globs)
            yield Found(PROJECTS, RULE_FILE, f"{rule.path}@{folder}", rule.path, str(folder / rule.path),
                        detail=" · ".join(filter(None, (project_rules.OWNERS[rule.owner], files, rule.about)))[:200],
                        payload=rule, folder=str(folder), suggested=False,
                        notes=[{"code": f"rule_{rule.applies}"}] if rule.applies != "always" else [])
        yield from _claude_project_permissions(folder, claude_path, claude_projects.get(folder, {}), unreadable)
        yield from _codex_project_permissions(
            folder, codex_path, codex_doc, global_codex_path, codex_projects.get(folder, {}), unreadable,
        )
        yield from _cursor_project_permissions(folder, unreadable)
