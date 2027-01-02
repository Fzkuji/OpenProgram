"""``openprogram projects <verb>`` CLI commands."""
from __future__ import annotations

import json
import sys
from typing import Any

from openprogram.host._platform.language import said, tr
from openprogram.interfaces.cli import terminal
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
        print(tr("No projects.", "没有项目。"))
        return 0
    rows = [
        [
            p.id,
            p.name + (" *" if p.is_default else ""),
            str(len(owned.get(p.id, ()))),
            p.location_state if not p.hidden else tr(f"hidden ({p.location_state})", f"已隐藏（{p.location_state}）"),
            p.path,
        ]
        for p in projects
    ]
    print(format_table(["id", tr("name", "名称"), tr("sessions", "对话"), tr("state", "状态"), tr("path", "路径")], rows))
    return 0


def _cmd_show(project_id: str, *, as_json: bool = False) -> int:
    from openprogram.state.store.project import project_store as ps

    proj = ps.get_project(project_id)
    if proj is None:
        return emit_error(tr(f"Project {project_id!r} not found", f"没有项目 {project_id!r}"), as_json=as_json)
    settings = ps.load_project_settings(project_id)
    if as_json:
        emit_json({**proj.to_dict(), "session_ids": ps.conversation_ids(proj.id), "settings": settings})
        return 0
    facts: list[tuple[str, Any]] = [
        ("ID:", proj.id), (tr("Name:", "名称："), proj.name + (tr(" (default)", "（默认）") if proj.is_default else "")),
        (tr("Path:", "路径："), proj.path or "-"), (tr("Machine:", "机器："), proj.machine_id),
        (tr("State:", "状态："), proj.location_state + (tr(" (hidden)", "（已隐藏）") if proj.hidden else "")),
        (tr("Sessions:", "对话："), len(ps.conversation_ids(proj.id))),
    ]
    if proj.description:
        facts.append((tr("Description:", "说明："), proj.description))
    if proj.source_folders:
        facts.append((tr("Sources:", "源文件夹："), ", ".join(proj.source_folders)))
    if settings:
        facts.append((tr("Settings:", "设置："), json.dumps(settings, ensure_ascii=False)))
    for label, value in facts:
        print(f"{terminal.fit(label, 12)} {value}")
    return 0


def _cmd_add(path: str, *, name: str | None = None, machine_id: str | None = None, as_json: bool = False) -> int:
    from openprogram.state.store.project import project_store as ps

    try:
        proj = ps.resolve_project(path, name=name, machine_id=machine_id)
    except Exception as exc:
        return emit_error(said(exc), as_json=as_json)
    if as_json:
        emit_json(proj.to_dict())
    else:
        print(tr(f"Registered project {proj.id!r}: {proj.name} ({proj.path})", f"已登记项目 {proj.id!r}：{proj.name}（{proj.path}）"))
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
        return emit_error(tr("Pass at least one of --name, --description, or --icon",
                             "请至少指定 --name、--description 和 --icon 中的一项"), as_json=as_json, code=2)
    try:
        proj = ps.update_project(project_id, patch)
    except Exception as exc:
        return emit_error(said(exc), as_json=as_json)
    if as_json:
        emit_json(proj.to_dict())
    else:
        print(tr(f"Updated project {proj.id!r}: {proj.name}", f"已更新项目 {proj.id!r}：{proj.name}"))
    return 0


def _cmd_hidden(project_id: str, *, hidden: bool, as_json: bool = False) -> int:
    from openprogram.state.store.project import project_store as ps

    try:
        proj = ps.set_project_hidden(project_id, hidden)
    except Exception as exc:
        return emit_error(said(exc), as_json=as_json)
    if as_json:
        emit_json(proj.to_dict())
    else:
        print(tr(f"{'Hidden' if hidden else 'Restored'} project {proj.id!r}: {proj.name}",
                 f"已{'隐藏' if hidden else '恢复'}项目 {proj.id!r}：{proj.name}"))
    return 0


def _cmd_relocate(project_id: str, new_path: str, *, as_json: bool = False) -> int:
    from openprogram.state.store.project import project_store as ps

    try:
        proj = ps.relocate_project(project_id, new_path)
    except Exception as exc:
        return emit_error(said(exc), as_json=as_json)
    if as_json:
        emit_json(proj.to_dict())
    else:
        print(tr(f"Relocated project {proj.id!r} -> {proj.path}", f"已更改项目 {proj.id!r} 的位置 -> {proj.path}"))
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
        return emit_error(tr(f"Project {project_id!r} not found", f"没有项目 {project_id!r}"), as_json=as_json)
    current = ps.load_project_settings(project_id)
    if set_pairs:
        updated = dict(current)
        for item in set_pairs:
            if "=" not in item:
                return emit_error(tr(f"Expected KEY=VALUE, got {item!r}", f"格式应为 KEY=VALUE，给出的是 {item!r}"), as_json=as_json, code=2)
            key, val = item.split("=", 1)
            key = key.strip()
            if not key:
                return emit_error(tr(f"Empty setting key in {item!r}", f"{item!r} 中的设置名为空"), as_json=as_json, code=2)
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
        print(tr(f"No project settings for {project_id!r}.", f"项目 {project_id!r} 没有设置。"))
    else:
        for k, v in sorted(current.items()):
            print(f"{k} = {json.dumps(v, ensure_ascii=False)}")
    return 0


def _file_of_a_project(file: str):
    """The one ``file`` names, looked for from its folder upwards, to the
    home folder at most."""
    from pathlib import Path

    from openprogram.interfaces.project_files import project_files

    path = Path(file).expanduser().resolve()
    for folder in path.parents:
        if folder == Path.home().resolve():
            break
        if (found := next((f for f in project_files(folder) if Path(f.path).resolve() == path), None)) is not None:
            return found
    return None


#: The kinds of such files in Chinese; in English a kind is its own word.
_KINDS_ZH = {"skill": "技能", "command": "命令", "agent": "Agent", "output-style": "输出风格"}


def _list_trust(folder: str) -> int:
    """The files of the project of ``folder`` that give instructions, and which of them are trusted."""
    import os

    from openprogram.interfaces.project_files import project_files

    def shown(path: str) -> str:
        try:
            return os.path.relpath(path)
        except ValueError:  # another drive on Windows
            return path

    found = list(project_files(folder))
    if not found:
        print(tr("This folder has no skill, command, Agent or output style of a project.",
                 "这个文件夹没有项目的技能、命令、Agent 或输出风格。"))
        return 0
    rows = [[tr(f.kind, _KINDS_ZH.get(f.kind, f.kind)), f.name,
             tr("not trusted", "未信任") if f.refusal else tr("trusted", "已信任"), shown(f.path)] for f in found]
    print(format_table([tr("kind", "类型"), tr("name", "名称"), tr("trust", "信任"), tr("file", "文件")], rows))
    if any(f.refusal for f in found):
        print(tr("One that is not trusted gives no instructions until you read and trust it: "
                 "openprogram projects trust <file>",
                 "未信任的文件在你阅读并信任之前不会提供指令：openprogram projects trust <文件>"))
    return 0


def _cmd_trust(file: str | None, *, withdraw: bool = False) -> int:
    """List the files of this folder's project that give instructions, or
    show one and trust it when the person at the terminal says so."""
    import os

    from openprogram.interfaces.cli.commands._trust import person_trusts
    from openprogram.state.safeguards import project_files as trusted_files

    if file is None:
        if withdraw:
            return emit_error(tr("name the file whose trust to take back", "请指定要撤回信任的文件"), code=2)
        return _list_trust(os.getcwd())
    found = _file_of_a_project(file)
    if found is None:
        return emit_error(tr(f"{file!r} is no skill, command, Agent or output style of a project",
                             f"{file!r} 不是项目的技能、命令、Agent 或输出风格"))
    if withdraw:
        try:
            taken = trusted_files.withdraw(found.kind, found.path, found.sha256)
        except OSError as exc:
            return emit_error(said(exc))
        if found.refusal is None:
            print(tr(f"Still trusted: {found.name}. You trust every file of this folder; "
                     "to be asked again: openprogram projects trust --reset <folder>",
                     f"仍受信任：{found.name}。你信任这个文件夹中的所有文件；"
                     "要重新询问：openprogram projects trust --reset <文件夹>"))
            return 0
        print(tr(f"{'No longer trusted' if taken else 'Not trusted'}: {found.name}", f"{'已撤回信任' if taken else '未信任'}：{found.name}"))
        for other in taken:
            if other != found.path:
                print(tr(f"Nor in the main checkout: {other}", f"主检出中的也已撤回：{other}"))
        return 0
    if found.refusal is None:
        print(tr(f"Already trusted: {found.name}", f"已经受信任：{found.name}"))
        return 0
    if refused := person_trusts(found.name, found.path, found.text):
        return refused
    try:
        trusted_files.trust(found.kind, found.path, found.sha256)
    except OSError as exc:
        return emit_error(said(exc))
    print(tr(f"Trusted: {found.name}", f"已信任：{found.name}"))
    return 0


def _dispatch_trust(args) -> int:
    """One file is shown and trusted by itself. For a folder the review of its
    files is followed by the skills, commands, Agents and output styles of the
    project, each trusted or not."""
    import os

    from openprogram.interfaces.cli.commands.conversations.project_folder import dispatch

    on_machine = bool(args.machine)
    if args.withdraw or (args.path and not on_machine and os.path.isfile(os.path.expanduser(args.path))):
        if args.answer or args.only:
            return emit_error(tr("--yes, --always, --never, --reset and --only take a folder; "
                                 "one file is trusted after you read it",
                                 "--yes、--always、--never、--reset 和 --only 用于文件夹；单个文件需要你阅读之后再信任"), code=2)
        return _cmd_trust(args.path, withdraw=args.withdraw)
    ended = dispatch("trust", args)
    if ended == 0 and not args.json and not on_machine:
        print()
        _list_trust(os.path.expanduser(args.path) if args.path else os.getcwd())
    return ended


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
    if verb == "trust":
        return _dispatch_trust(args)
    if verb == "settings":
        return _cmd_settings(
            args.id,
            get_key=getattr(args, "get_key", None),
            set_pairs=list(getattr(args, "set_pairs", None) or []),
            as_json=as_json,
        )
    if verb in ("commands", "run", "prepare"):
        from openprogram.interfaces.cli.commands.conversations.project_folder import dispatch

        return dispatch(verb, args)
    parser.print_commands()
    return 2
