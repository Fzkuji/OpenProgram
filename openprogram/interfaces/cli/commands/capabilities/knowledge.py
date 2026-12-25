"""``openprogram knowledge``: the knowledge collections from a terminal.

The same as the Knowledge page and ``/knowledge``
(``programs/tools/knowledge/collections/command.py``). Adding and updating
wait here and show how far they are; Ctrl+C ends them and keeps what was read.
"""
from __future__ import annotations

import os
import sys
from typing import Any

from openprogram.host._platform.language import said, tr
from openprogram.interfaces.cli.commands._output import emit_error, emit_json


def _view(item: Any) -> dict[str, Any]:
    from openprogram.operations.knowledge_updates import view

    return view(item)


def _update(item: Any, *, every: bool = False, as_json: bool = False) -> int:
    """Read the sources of ``item`` now, and say what came of it."""
    from openprogram.interfaces.cli.terminal import Live
    from openprogram.operations import knowledge_updates as updates
    from openprogram.programs.tools.knowledge.collections.command import progress_text, show
    from openprogram.programs.tools.knowledge.collections.reasons import reason_text
    from openprogram.state.knowledge import collections as store

    if not item.sources and not _view(item)["documents"]:
        if as_json:
            emit_json(_view(item))
        else:
            print(tr(f"{item.name} has no sources yet. openprogram knowledge add \"{item.name}\" FILE|FOLDER|URL adds some.",
                     f"{item.name} 还没有来源。添加：openprogram knowledge add \"{item.name}\" 文件|文件夹|网址"))
        return 0
    try:
        with Live(stream=sys.stderr) as live:
            outcome = updates.update_and_wait(
                item.id, every=every, progress=lambda now: live.show(f"{item.name}: {progress_text(now)}", timed=False))
    except KeyboardInterrupt:
        print(tr(f"Stopped. What was read of {item.name} can be searched; openprogram knowledge update \"{item.name}\" "
                 "reads the rest.",
                 f"已停止。{item.name} 中已读取的内容可以搜索；openprogram knowledge update \"{item.name}\" 读取其余内容。"),
              file=sys.stderr)
        return 130
    if error := outcome.get("error"):
        return emit_error(tr(f"{item.name} was not updated: {error['message']}", f"没有更新 {item.name}：{reason_text(error['message'])}"))
    item = store.get(item.id)
    if as_json:
        emit_json({**_view(item), "outcome": outcome})
    else:
        print(show(item))
    return 0


def _list(args) -> int:
    from openprogram.programs.tools.knowledge.collections.command import line_of
    from openprogram.state.knowledge import collections as store

    items, gone, lost = [_view(item) for item in store.list_collections()], store.removed(), store.unreadable()
    if args.json:
        emit_json({"collections": items, "removed": [{"id": item.id, "name": item.name, "removed_at": item.removed_at}
                                                     for item in gone], "unreadable": lost})
        return 0
    if not items:
        print(tr("There is no knowledge collection yet. openprogram knowledge add NAME FILE|FOLDER|URL makes one.",
                 "还没有知识库。新建：openprogram knowledge add 名称 文件|文件夹|网址"))
    for item in items:
        print(line_of(item))
    if gone:
        print("\n" + tr("Removed, can be restored: ", "已移除，可以恢复：") + ", ".join(item.name for item in gone))
    if lost:
        print("\n" + tr("These collections cannot be read: ", "无法读取这些知识库：") + ", ".join(lost), file=sys.stderr)
    return 0


def _show(args) -> int:
    from openprogram.programs.tools.knowledge.collections.command import show
    from openprogram.state.knowledge import collections as store

    item = store.find(args.name)
    if args.json:
        emit_json(_view(item))
    else:
        print(show(item))
    return 0


def _add(args) -> int:
    from openprogram.state.knowledge import collections as store

    for target in args.targets:     # refused before a collection is made for it
        store.resolve_target(target, os.getcwd())
    try:
        item = store.find(args.name)
    except store.KnowledgeError:
        item = store.create(args.name)
    if args.targets:
        item, _sources = store.add_sources(item.id, args.targets, base=os.getcwd())
    return _update(item, as_json=args.json)


def _note(args) -> int:
    from openprogram.state.knowledge import collections as store

    if args.text is None and sys.stdin.isatty():
        print(tr("Write the note, and end it with Ctrl+Z and Enter:", "输入笔记，以 Ctrl+Z 加回车结束：") if os.name == "nt" else
              tr("Write the note, and end it with Ctrl+D:", "输入笔记，以 Ctrl+D 结束："),
              file=sys.stderr)
    text = args.text if args.text is not None else sys.stdin.read()
    if not text.strip():
        raise store.KnowledgeError("note_empty", "A note needs text.", zh="笔记没有内容。")
    try:
        item = store.find(args.name)
    except store.KnowledgeError:
        item = store.create(args.name)
    item, _source = store.add_note(item.id, text, title=args.title or "")
    return _update(item, as_json=args.json)


def _update_all(args) -> int:
    from openprogram.state.knowledge import collections as store

    items = [store.find(name) for name in args.names] or store.list_collections()
    if not items:
        return _list(args)
    return max(_update(item, every=True, as_json=args.json) for item in items)


def _search(args) -> int:
    from openprogram.programs.tools.knowledge.collections.search_knowledge import answer
    from openprogram.state.knowledge import collections as store
    from openprogram.state.knowledge.search import search

    items = [store.find(args.collection)] if args.collection else store.list_collections()
    if not items:
        return _list(args)
    query = " ".join(args.words)
    if args.json:
        emit_json([{"collection": hit.collection.name, "path": hit.path, "title": hit.title, "place": hit.place,
                    "heading": hit.heading, "content": hit.content, "score": hit.score}
                   for hit in search(items, query, args.limit)])
    else:
        print(answer(items, query, limit=args.limit, linked=False))
    return 0


def _members(kind: str, names: list[str] | None) -> list[str] | None:
    """The ids of projects or Agents named by id, name or folder. ``none`` alone empties the list."""
    from openprogram.state.knowledge.collections import KnowledgeError

    if names is None:
        return None
    if names == ["none"]:
        return []
    if kind == "projects":
        from openprogram.state.store.project import project_store
        known = [(project.id, project.name, project.path) for project in project_store.list_projects()]
    else:
        from openprogram.runtime.agent_registry import manager
        known = [(agent.id, agent.name, "") for agent in manager.list_all()]
    ids = []
    for name in names:
        folder = os.path.normcase(os.path.abspath(name))
        found = [one[0] for one in known if name == one[0]] or [
            one[0] for one in known if name.casefold() == str(one[1]).casefold()
            or one[2] and os.path.normcase(one[2]) == folder]
        if len(found) != 1:
            raise KnowledgeError("not_found", f"There {'are several' if found else 'is no'} "
                                 f"{'project' if kind == 'projects' else 'Agent'}{'s' if found else ''} named {name!r}.",
                                 zh=f"{'有多个' if found else '没有'}名为 {name!r} 的{'项目' if kind == 'projects' else ' Agent'}。")
        ids += found
    return ids


def _edit(args) -> int:
    from openprogram.programs.tools.knowledge.collections.command import line_of
    from openprogram.state.knowledge import collections as store

    projects, agents = _members("projects", args.projects), _members("agents", args.agents)
    everywhere = True if args.everywhere else False if args.selected or projects or agents else None
    item = store.update(store.find(args.name).id, name=args.rename, description=args.description, everywhere=everywhere,
                        projects=projects, agents=agents)
    print(line_of(_view(item)))
    return 0


def _remove(args) -> int:
    from openprogram.programs.tools.knowledge.collections.command import only_copy, source_of
    from openprogram.state.knowledge import collections as store

    if args.forever:
        name = store.delete_removed(args.name).name
        print(tr(f"Deleted {name} for good.", f"已永久删除 {name}。"))
        return 0
    item = store.find(args.name)
    if args.source:
        source_id = source_of(item, args.source)
        if not args.yes and (warning := only_copy(item, source_id)):
            try:
                answer = input(warning + tr(" Delete it? [y/N] ", "是否删除？[y/N] ")) if sys.stdin.isatty() else None
            except EOFError:
                answer = None
            if answer is None:
                return emit_error(warning + tr(" --yes does so.", "确认删除请加 --yes。"))
            if answer.strip().lower() not in ("y", "yes"):
                return 1
        item, source = store.remove_source(item.id, source_id)
        print(tr(f"Took {source.title or source.target} out of {item.name}.", f"已从 {item.name} 移除 {source.title or source.target}。"))
        return _update(item)
    store.remove(item.id)
    print(tr(f"Removed {item.name}. Your files are not touched. openprogram knowledge restore \"{item.name}\" brings it back "
             f"within {store.KEPT_DAYS} days.",
             f"已移除 {item.name}，你的文件不受影响。{store.KEPT_DAYS} 天内可以恢复：openprogram knowledge restore \"{item.name}\""))
    return 0


def _restore(args) -> int:
    from openprogram.state.knowledge import collections as store

    name = store.restore(args.name).name
    print(tr(f"{name} is back.", f"已恢复 {name}。"))
    return 0


_VERBS = {"list": _list, "show": _show, "add": _add, "note": _note, "update": _update_all, "search": _search,
          "edit": _edit, "remove": _remove, "restore": _restore}


def run(args) -> int:
    from openprogram.state.knowledge.collections import KnowledgeError

    handler = _VERBS.get(getattr(args, "knowledge_verb", None) or "")
    if handler is None:
        args._cmd_parser.print_commands()
        return 2
    try:
        return handler(args)
    except (KnowledgeError, OSError) as error:
        return emit_error(said(error))


__all__ = ["run"]
