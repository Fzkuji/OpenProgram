"""``/knowledge``: the collections from the message box of the Web page, the terminal and a chat channel.

``openprogram knowledge`` (``interfaces/cli/commands/capabilities/knowledge.py``)
prints with the functions of this module, so both say the same. The command
has the update done in the background; the command line does it itself.
"""
from __future__ import annotations

import os
import time
from typing import Any

from openprogram.host._platform.language import said, tr
from openprogram.state.knowledge import collections as store
from openprogram.state.knowledge.collections import NOTE, Collection, KnowledgeError

from .reasons import reason_text

USAGE = """\
/knowledge                              the collections, and which this conversation searches
/knowledge show NAME                    its sources, and what could not be read
/knowledge add NAME FILE|FOLDER|URL …   add sources; a collection that is not there is made
/knowledge note NAME [TEXT]             add a note; without a text, the last reply of this conversation
/knowledge search WORDS                 search the collections of this conversation
/knowledge use NAME … | none | default  what this conversation searches; default: those of its project and Agent
/knowledge update NAME                  read what is new or changed, and fetch its web pages again
/knowledge stop NAME                    end an update
/knowledge remove NAME [SOURCE]         remove a collection, or one of its sources; --yes deletes a note
/knowledge restore NAME                 bring back a removed collection, for 30 days"""

EMPTY = ("There is no knowledge collection yet. /knowledge add NAME FILE|FOLDER|URL makes one: OpenProgram reads the "
         "documents once, and every conversation can search them.")
USAGE_ZH = """\
/knowledge                              知识库列表，以及这个会话搜索哪些
/knowledge show 名称                    它的来源，以及未能读取的内容
/knowledge add 名称 文件|文件夹|网址 …  添加来源；知识库不存在时会新建
/knowledge note 名称 [文字]             添加笔记；不写文字时使用这个会话的最后一条回复
/knowledge search 关键词                搜索这个会话使用的知识库
/knowledge use 名称 … | none | default  这个会话搜索哪些知识库；default：项目和 Agent 设定的那些
/knowledge update 名称                  读取新增或改动的内容，并重新抓取网页
/knowledge stop 名称                    停止更新
/knowledge remove 名称 [来源]           移除知识库，或其中一个来源；--yes 删除笔记
/knowledge restore 名称                 恢复已移除的知识库，30 天内有效"""
EMPTY_ZH = "还没有知识库。/knowledge add 名称 文件|文件夹|网址 可以新建：OpenProgram 读取一次文档，之后每个对话都能搜索。"
_REFUSED = "Only the owner of this computer can use its knowledge collections."
_REFUSED_ZH = "只有这台电脑的所有者可以使用它的知识库。"

_STATUS = {
    "empty": ("no documents yet", "还没有文档"), "updating": ("being read", "正在读取"),
    "interrupted": ("not read completely", "未读取完"), "failed": ("the update failed", "更新失败"),
    "attention": ("some documents were not read", "部分文档未能读取"), "ready": ("ready", "可用"),
}


def amount(size: int) -> str:
    for unit, bytes_ in (("GB", 1 << 30), ("MB", 1 << 20), ("KB", 1 << 10)):
        if size >= bytes_:
            return f"{size / bytes_:.1f} {unit}"
    return f"{size} B"


def count(number: int) -> str:
    return tr(f"{number:,} document" + ("" if number == 1 else "s"), f"{number:,} 个文档")


def progress_text(now: dict[str, Any]) -> str:
    """One line about an update that goes on."""
    phase = now["phase"]
    if phase == "queued":
        return tr("waits for another collection to be read", "正在等待另一个知识库读取完")
    if phase in ("waiting", "elsewhere"):
        return tr("another program is reading it", "另一个程序正在读取")
    if phase == "listing":
        return tr("looking for files", "正在查找文件")
    if phase == "cleaning":
        return tr("finishing", "正在完成")
    page = tr(f", page {now['page']} of {now['pages']}", f"，第 {now['page']} / {now['pages']} 页") if now.get("pages") else ""
    return tr(f"reading {now['done'] + 1} of {now['total']}: {now['file']}{page}",
              f"正在读取 {now['done'] + 1} / {now['total']}：{now['file']}{page}")


def _scope_text(view: dict[str, Any]) -> str:
    if view["everywhere"]:
        return tr("every conversation", "所有对话")
    parts = []
    if view["projects"]:
        from openprogram.state.store.project import project_store
        names = [project.name for one in view["projects"] if (project := project_store.get_project(one)) is not None]
        parts.append(tr(f"projects: {', '.join(names)}", f"项目：{'、'.join(names)}") if names else "")
    if view["agents"]:
        from openprogram.runtime.agent_registry import manager
        names = [agent.name for one in view["agents"] if (agent := manager.get(one)) is not None]
        parts.append(tr(f"Agents: {', '.join(names)}", f"Agent：{'、'.join(names)}") if names else "")
    return tr("; ", "；").join(part for part in parts if part) or tr("only where it is chosen", "仅在选用它的对话中")


def line_of(view: dict[str, Any]) -> str:
    """A collection in one line of the list."""
    status = progress_text(view["running"]) if view["running"] else (
        tr(*_STATUS[view["status"]]) + (f" ({reason_text(view['error']['message'])})" if view["error"] else ""))
    return f"{view['name']}  {count(view['documents'])}, {amount(view['size'])}  {status}  [{_scope_text(view)}]"


def _kind(kind: str) -> str:
    return tr(kind, {"file": "文件", "folder": "文件夹", "page": "网页", "note": "笔记"}.get(kind, kind))


def details(view: dict[str, Any], problems: list[dict[str, Any]], more: int = 0) -> str:
    """A collection with its sources and the documents that were not read."""
    lines = [line_of(view)]
    if view["description"]:
        lines.append(view["description"])
    if view["sources"]:
        lines += ["", tr("Sources:", "来源：")]
    for source in view["sources"]:
        state = "" if source["state"] == "ready" else f"  {reason_text(source['reason']) or tr('not read yet', '尚未读取')}"
        name = source["title"] if source["kind"] == NOTE else source["target"]
        held = f"  {count(source['documents'])}" if source["kind"] == "folder" and source["documents"] else ""
        left = tr(f", {source['left_out']} of other kinds left out", f"，另有 {source['left_out']} 个其他类型的文件未纳入") if source["left_out"] else ""
        checked = time.strftime("  %Y-%m-%d %H:%M", time.localtime(source["checked_at"])) if source["checked_at"] else ""
        lines.append(f"  {source['id']}  {_kind(source['kind'])}  {name}{held}{left}{state}{checked}")
    if problems:
        lines += ["", tr("Not read, or not completely:", "未读取，或未能完整读取：")]
        lines += [f"  {document['path']}: {reason_text(document['reason'])}" for document in problems]
        if more:
            lines.append(tr(f"  and {more} others", f"  以及另外 {more} 个"))
    return "\n".join(lines)


def show(collection: Collection) -> str:
    from openprogram.operations.knowledge_updates import view
    from openprogram.state.knowledge.index import KnowledgeIndex

    index = KnowledgeIndex.existing(store.folder_of(collection.id))
    found = index.documents(problems=True, limit=30) if index is not None else {"total": 0, "documents": []}
    return details(view(collection), found["documents"], found["total"] - len(found["documents"]))


def source_of(collection: Collection, wanted: str) -> str:
    """The id of the source a person names by its id, address, path or title. Raises :class:`KnowledgeError`."""
    text = wanted.strip()
    paths = {os.path.normcase(os.path.abspath(os.path.expanduser(text)))} if text else set()
    found = [source.id for source in collection.sources
             if text in (source.id, source.target, source.title, os.path.basename(source.target)) or source.target and os.path.normcase(source.target) in paths]
    if len(found) == 1:
        return found[0]
    raise KnowledgeError("source_not_found", f"{collection.name} has {'several sources' if found else 'no source'} "
                         f"named {wanted!r}. Name it by the id that 'show' prints.",
                         zh=f"{collection.name} 中{'有多个' if found else '没有'}名为 {wanted!r} 的来源。请使用 show 显示的编号。")


def only_copy(collection: Collection, source_id: str) -> str:
    """What to say before a source is deleted that the collection itself holds, "" for one that is elsewhere."""
    source = collection.source(source_id)
    if source is None or not store.is_kept(collection.id, source):
        return ""
    title = source.title or os.path.basename(source.target)
    return tr(f"{collection.name} holds the only copy of “{title}”. "
              "Removing it deletes it, and it cannot be brought back.",
              f"“{title}”只保存在 {collection.name} 中。移除会将它删除，无法恢复。")


def _last_reply(session_id: str) -> str:
    from openprogram.runtime.context.session_database import default_db

    if session_id:
        for message in reversed(default_db().get_branch(session_id) or []):
            if message.get("role") == "assistant" and str(message.get("content") or "").strip():
                return str(message["content"])
    raise KnowledgeError("note_empty", "This conversation has no reply yet. Write the text of the note after the name.",
                         zh="这个对话还没有回复。请在名称后面写出笔记的内容。")


def _listing(session_id: str) -> str:
    from openprogram.operations.knowledge_updates import view
    from openprogram.runtime.conversation.session_settings import knowledge

    items = store.list_collections()
    lost = store.unreadable()
    lines = [line_of(view(item)) for item in items] or [tr(EMPTY, EMPTY_ZH)]
    if items and session_id:
        using = knowledge.used(session_id)
        chosen = knowledge.choice(session_id) is not None
        lines += ["", tr("This conversation searches: ", "这个对话搜索：")
                  + (tr(", ", "、").join(item.name for item in using) or tr("none", "无"))
                  + (tr(" (chosen here)", "（在这里选择）") if chosen else "")]
    if lost:
        lines += ["", tr("These collections cannot be read: ", "无法读取这些知识库：") + ", ".join(lost)]
    if gone := store.removed():
        lines += ["", tr("Removed, can be restored: ", "已移除，可以恢复：") + ", ".join(item.name for item in gone)]
    return "\n".join(lines)


def _find_or_create(name: str) -> tuple[Collection, bool]:
    try:
        return store.find(name), False
    except KnowledgeError:
        return store.create(name), True


def _use(session_id: str, words: list[str]) -> str:
    from openprogram.host._platform import changes
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.conversation.session_settings import knowledge

    if not session_id or default_db().get_session(session_id) is None:
        return tr("Send a message first, or choose the collections in the + menu of the message box.",
                  "请先发送一条消息，或在输入框的 + 菜单中选择知识库。")
    only = words[0].casefold() if len(words) == 1 else ""
    value = None if only == knowledge.DEFAULT else [] if only == "none" else [store.find(word).id for word in words]
    default_db().update_branch_config(session_id, None, {knowledge.FIELD: value})
    changes.signal(store.TOPIC, session_id)
    names = [item.name for item in knowledge.used(session_id)]
    return tr(f"This conversation searches {', '.join(names) or 'no collection'}.",
              f"这个对话搜索 {'、'.join(names)}。" if names else "这个对话不搜索知识库。")


def run(raw_args: str, *, session_id: str = "", base: str | None = None) -> str:
    """The reply to ``/knowledge <raw_args>``."""
    from openprogram.operations import knowledge_updates as updates
    from openprogram.runtime.commands.template import split_words

    try:
        words = split_words(raw_args or "")
    except ValueError as error:
        return f"{error}\n\n{tr(USAGE, USAGE_ZH)}"
    verb, rest = (words[0].lower(), words[1:]) if words else ("list", [])
    try:
        if verb == "list" and not rest:
            return _listing(session_id)
        if verb == "search" and rest:
            from openprogram.runtime.conversation.session_settings import knowledge

            from .search_knowledge import answer
            using = knowledge.used(session_id) if session_id else store.list_collections()
            return answer(using, " ".join(rest), linked=False) if using else (
                tr(EMPTY, EMPTY_ZH) if not store.list_collections() else
                tr("This conversation searches no collection. /knowledge use NAME", "这个对话不搜索知识库。/knowledge use 名称"))
        if verb == "use" and rest:
            return _use(session_id, rest)
        if verb == "show" and len(rest) == 1:
            return show(store.find(rest[0]))
        if verb == "add" and len(rest) >= 2:
            for target in rest[1:]:     # refused before a collection is made for it
                store.resolve_target(target, base)
            collection, made = _find_or_create(rest[0])
            store.add_sources(collection.id, rest[1:], base=base)
            updates.update_soon([collection.id])
            return tr(f"{'Made' if made else 'Added to'} {collection.name}. Its documents are read in the background; "
                      f"/knowledge show \"{collection.name}\" says how far that is.",
                      f"{'已新建' if made else '已添加到'} {collection.name}。文档在后台读取，"
                      f"/knowledge show \"{collection.name}\" 显示进度。")
        if verb == "note" and rest:
            text = " ".join(rest[1:]) or _last_reply(session_id)
            collection, _made = _find_or_create(rest[0])
            _collection, source = store.add_note(collection.id, text)
            updates.update_soon([collection.id])
            return tr(f"Added the note “{source.title}” to {collection.name}. /knowledge remove \"{collection.name}\" {source.id} takes it out.",
                      f"已将笔记“{source.title}”添加到 {collection.name}。/knowledge remove \"{collection.name}\" {source.id} 可以移除它。")
        if verb == "update" and len(rest) == 1:
            collection = store.find(rest[0])
            updates.update_soon([collection.id], every=True)
            return tr(f"{collection.name} is updated in the background.", f"正在后台更新 {collection.name}。")
        if verb == "stop" and len(rest) == 1:
            collection = store.find(rest[0])
            return (tr(f"The update of {collection.name} ends; what it has read stays.", f"正在停止更新 {collection.name}，已读取的内容会保留。")
                    if updates.cancel(collection.id)
                    else tr(f"{collection.name} is not being updated.", f"{collection.name} 没有在更新。"))
        if verb == "remove" and (len(rest) in (1, 2) or len(rest) == 3 and rest[2] == "--yes"):
            collection = store.find(rest[0])
            if len(rest) > 1:
                source_id = source_of(collection, rest[1])
                if len(rest) == 2 and (warning := only_copy(collection, source_id)):
                    command = f"/knowledge remove \"{collection.name}\" {source_id} --yes"
                    return tr(f"{warning} {command} does so.", f"{warning}确认删除：{command}")
                _collection, source = store.remove_source(collection.id, source_id)
                updates.update_soon([collection.id])
                return tr(f"Took {source.title or source.target} out of {collection.name}.", f"已从 {collection.name} 移除 {source.title or source.target}。")
            updates.cancel(collection.id)
            store.remove(collection.id)
            return tr(f"Removed {collection.name}. Your files are not touched. /knowledge restore \"{collection.name}\" brings it "
                      f"back within {store.KEPT_DAYS} days.",
                      f"已移除 {collection.name}，你的文件不受影响。{store.KEPT_DAYS} 天内可以用 /knowledge restore \"{collection.name}\" 恢复。")
        if verb == "restore" and len(rest) == 1:
            collection = store.restore(rest[0])
            updates.update_soon([collection.id])
            return tr(f"{collection.name} is back.", f"已恢复 {collection.name}。")
    except (KnowledgeError, OSError) as error:
        return f"/knowledge: {said(error)}"
    return tr(USAGE, USAGE_ZH)


def knowledge_handler(session_ctx: dict[str, Any], raw_args: str) -> dict[str, str]:
    context = session_ctx or {}
    if context.get("scoped"):
        return {"text": tr(_REFUSED, _REFUSED_ZH)}
    session_id = str(context.get("session_id") or "")
    base = str(context.get("cwd") or "") or None
    if base is None and session_id:
        from openprogram.host import runtime_facts
        try:
            base = runtime_facts.session_workdir(session_id) or None
        except Exception:  # noqa: BLE001 - then only whole paths are taken
            base = None
    return {"text": run(raw_args, session_id=session_id, base=base)}


__all__ = ["EMPTY", "USAGE", "amount", "count", "details", "knowledge_handler", "line_of", "progress_text", "run", "show", "source_of"]
