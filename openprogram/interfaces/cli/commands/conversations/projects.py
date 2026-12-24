"""``openprogram projects <verb>`` CLI commands."""
from __future__ import annotations

import json
import sys
from typing import Any

from openprogram.interfaces.cli.commands._output import emit_error, emit_json, format_table


def _parse_setting_value(raw: str) -> Any:
    text = raw.strip()
    if text.lower() == "true":
        return True
    if text.lower() == "false":
        return False
    if text.lower() == "null":
        return None
    try:
        return json.loads(text)
    except Exception:
        return text


def _cmd_list(*, include_all: bool = False, as_json: bool = False) -> int:
    from openprogram.state.store.project import project_store as ps

    projects = ps.list_projects()
    if not include_all:
        projects = [p for p in projects if not p.hidden]
    owned = ps.conversations_by_project()
    if as_json:
        emit_json({"projects": [{**p.to_dict(), "session_ids": owned.get(p.id, [])} for p in projects]})
        return 0
    if not projects:
        print("No projects.")
        return 0
    rows = [
        [
            p.id,
            p.name + (" *" if p.is_default else ""),
            str(len(owned.get(p.id, ()))),
            p.location_state if not p.hidden else f"hidden ({p.location_state})",
            p.path,
        ]
        for p in projects
    ]
    print(format_table(["id", "name", "sessions", "state", "path"], rows))
    return 0


def _cmd_show(project_id: str, *, as_json: bool = False) -> int:
    from openprogram.state.store.project import project_store as ps

    proj = ps.get_project(project_id)
    if proj is None:
        return emit_error(f"Project {project_id!r} not found", as_json=as_json)
    settings = ps.load_project_settings(project_id)
    if as_json:
        emit_json({**proj.to_dict(), "session_ids": ps.conversation_ids(proj.id), "settings": settings})
        return 0
    print(f"ID:          {proj.id}")
    print(f"Name:        {proj.name}{' (default)' if proj.is_default else ''}")
    print(f"Path:        {proj.path or '-'}")
    print(f"Machine:     {proj.machine_id}")
    print(f"State:       {proj.location_state}{' (hidden)' if proj.hidden else ''}")
    print(f"Sessions:    {len(ps.conversation_ids(proj.id))}")
    if proj.description:
        print(f"Description: {proj.description}")
    if proj.source_folders:
        print(f"Sources:     {', '.join(proj.source_folders)}")
    if settings:
        print(f"Settings:    {json.dumps(settings, ensure_ascii=False)}")
    return 0


def _cmd_add(path: str, *, name: str | None = None, machine_id: str | None = None, as_json: bool = False) -> int:
    from openprogram.state.store.project import project_store as ps

    try:
        proj = ps.resolve_project(path, name=name, machine_id=machine_id)
    except Exception as exc:
        return emit_error(str(exc), as_json=as_json)
    if as_json:
        emit_json(proj.to_dict())
    else:
        print(f"Registered project {proj.id!r}: {proj.name} ({proj.path})")
    return 0


def _cmd_update(
    project_id: str,
    *,
    name: str | None = None,
    description: str | None = None,
    icon: str | None = None,
    as_json: bool = False,
) -> int:
    from openprogram.state.store.project import project_store as ps

    patch: dict[str, Any] = {}
    if name is not None:
        patch["name"] = name
    if description is not None:
        patch["description"] = description
    if icon is not None:
        patch["icon"] = icon
    if not patch:
        return emit_error("Pass at least one of --name, --description, or --icon", as_json=as_json, code=2)
    try:
        proj = ps.update_project(project_id, patch)
    except Exception as exc:
        return emit_error(str(exc), as_json=as_json)
    if as_json:
        emit_json(proj.to_dict())
    else:
        print(f"Updated project {proj.id!r}: {proj.name}")
    return 0


def _cmd_hidden(project_id: str, *, hidden: bool, as_json: bool = False) -> int:
    from openprogram.state.store.project import project_store as ps

    try:
        proj = ps.set_project_hidden(project_id, hidden)
    except Exception as exc:
        return emit_error(str(exc), as_json=as_json)
    if as_json:
        emit_json(proj.to_dict())
    else:
        verb = "Hidden" if hidden else "Restored"
        print(f"{verb} project {proj.id!r}: {proj.name}")
    return 0


def _cmd_relocate(project_id: str, new_path: str, *, as_json: bool = False) -> int:
    from openprogram.state.store.project import project_store as ps

    try:
        proj = ps.relocate_project(project_id, new_path)
    except Exception as exc:
        return emit_error(str(exc), as_json=as_json)
    if as_json:
        emit_json(proj.to_dict())
    else:
        print(f"Relocated project {proj.id!r} -> {proj.path}")
    return 0


def _cmd_settings(
    project_id: str,
    *,
    get_key: str | None = None,
    set_pairs: list[str] | None = None,
    as_json: bool = False,
) -> int:
    from openprogram.state.store.project import project_store as ps

    if ps.get_project(project_id) is None:
        return emit_error(f"Project {project_id!r} not found", as_json=as_json)
    current = ps.load_project_settings(project_id)
    if set_pairs:
        updated = dict(current)
        for item in set_pairs:
            if "=" not in item:
                return emit_error(f"Expected KEY=VALUE, got {item!r}", as_json=as_json, code=2)
            key, val = item.split("=", 1)
            key = key.strip()
            if not key:
                return emit_error(f"Empty setting key in {item!r}", as_json=as_json, code=2)
            updated[key] = _parse_setting_value(val)
        ps.save_project_settings(project_id, updated)
        current = ps.load_project_settings(project_id)
    if get_key is not None:
        val = current.get(get_key)
        if as_json:
            emit_json({"project_id": project_id, "key": get_key, "value": val})
        else:
            print(json.dumps(val, ensure_ascii=False) if isinstance(val, (dict, list)) else ("" if val is None else str(val)))
        return 0
    if as_json:
        emit_json({"project_id": project_id, "settings": current})
    elif not current:
        print(f"No project settings for {project_id!r}.")
    else:
        for k, v in sorted(current.items()):
            print(f"{k} = {json.dumps(v, ensure_ascii=False)}")
    return 0


def dispatch_projects(args, parser) -> int:
    """Run ``openprogram projects <verb>`` and return process exit code."""
    verb = getattr(args, "projects_verb", None)
    as_json = bool(getattr(args, "json", False))
    if verb == "list":
        return _cmd_list(include_all=bool(getattr(args, "all", False)), as_json=as_json)
    if verb == "show":
        return _cmd_show(args.id, as_json=as_json)
    if verb == "add":
        return _cmd_add(args.path, name=getattr(args, "name", None), machine_id=getattr(args, "machine", None), as_json=as_json)
    if verb == "update":
        return _cmd_update(
            args.id,
            name=getattr(args, "name", None),
            description=getattr(args, "description", None),
            icon=getattr(args, "icon", None),
            as_json=as_json,
        )
    if verb == "hide":
        return _cmd_hidden(args.id, hidden=True, as_json=as_json)
    if verb == "restore":
        return _cmd_hidden(args.id, hidden=False, as_json=as_json)
    if verb == "relocate":
        return _cmd_relocate(args.id, args.new_path, as_json=as_json)
    if verb == "settings":
        return _cmd_settings(
            args.id,
            get_key=getattr(args, "get_key", None),
            set_pairs=list(getattr(args, "set_pairs", None) or []),
            as_json=as_json,
        )
    if verb in ("commands", "run", "prepare", "trust"):
        from openprogram.interfaces.cli.commands.conversations.project_folder import dispatch

        return dispatch(verb, args)
    parser.print_commands()
    return 2
