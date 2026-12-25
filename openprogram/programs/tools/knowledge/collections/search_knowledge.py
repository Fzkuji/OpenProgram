"""The ``search_knowledge`` tool: passages from the collections of the conversation, each with its place.

The link of a passage is a Markdown link to the file and the place in it
(``report.pdf#page=12``); the App's file viewer opens at that place
(``apps/web/lib/files/prose-file-paths.ts`` reads the same forms).
"""
from __future__ import annotations

import os
import re
from typing import Any
from urllib.parse import quote

from openprogram.host._platform.language import tr
from openprogram.programs._host.runtime import function
from openprogram.state.knowledge.collections import NOTE, PAGE, Collection, KnowledgeError, any_collections, folder_of

from .reasons import reason_text

NAME = "search_knowledge"
MOST_RESULTS, RESULTS = 20, 8
#: Documents one page of a listing names.
_LISTED = 200
_IN_A_LINK = re.compile(r"[\s%#?()<>\[\]\\]")

DESCRIPTION = (
    "Search the person's knowledge collections: files, folders, web pages and notes they added for conversations "
    "like this one. Answers with the passages that match best, each with its document, its place (page, sheet and "
    "row, slide, line) and a link to it. Matches words, not meanings: use the words the document would use, in its "
    "language, and try other words when little is found. Without a query it lists the documents of a collection."
)


def _place_text(place: dict[str, Any]) -> str:
    """``page 12``, ``sheet Costs, rows 5-20`` or ``line 40``; "" where a document has no places."""
    parts = []
    for key, zh in (("page", "第 {} 页"), ("slide", "第 {} 张幻灯片"), ("sheet", "工作表 {}"), ("chapter", "第 {} 章"),
                    ("cell", "单元格 {}")):
        if key in place:
            parts.append(tr(f"{key} {place[key]}", zh.format(place[key])))
    for key in ("row", "line"):
        if key in place:
            end = place.get(f"end_{key}", place[key])
            one = end <= place[key]
            parts.append(tr(f"{key} {place[key]}" if one else f"{key}s {place[key]}-{end}",
                            f"第 {place[key] if one else f'{place[key]}-{end}'} 行"))
    return tr(", ", "，").join(parts)


def _fragment(place: dict[str, Any]) -> str:
    if "line" in place:
        return f"#L{place['line']}"
    if "sheet" in place:
        return f"#sheet={quote(str(place['sheet']), safe='')}&row={place.get('row', 1)}"
    for key in ("page", "slide", "chapter", "cell"):
        if key in place:
            return f"#{key}={place[key]}"
    return ""


def link_of(path: str, title: str, place: dict[str, Any]) -> str:
    """The Markdown link to a place in a file."""
    label = title.replace("[", "(").replace("]", ")")
    shown = _place_text(place)
    # Only what would end the link or be read as a part of an address: a name in another script stays readable.
    if os.name == "nt" and path.startswith("\\\\"):
        # A network folder keeps its two backslashes: a link that begins with // is a web address without its scheme.
        path = path[:2] + path[2:].replace(os.sep, "/")
    else:
        path = path.replace(os.sep, "/")
    target = _IN_A_LINK.sub(lambda found: quote(found[0]), path)
    return f"[{label}{', ' + shown if shown else ''}]({target}{_fragment(place)})"


def _passage(number: int, hit: Any, several: bool, linked: bool) -> str:
    from openprogram.runtime.security.taint import KNOWLEDGE_WEB_PAGE
    from openprogram.state.knowledge import collections as store
    from openprogram.state.knowledge.search import file_state

    source = hit.collection.source(hit.source)
    kind = source.kind if source is not None else ""
    lines = []
    if kind == PAGE:
        kept = store.page_path(hit.collection.id, hit.source)
        label = hit.title.replace("[", "(").replace("]", ")")
        # Said so also for ``runtime/security/taint.py``: others wrote this text.
        lines.append(f"[{number}] [{label}]({hit.path.replace(')', '%29')}) {KNOWLEDGE_WEB_PAGE}" if linked
                     else f"[{number}] {hit.title}  {hit.path}")
        read_on = tr("text: ", "正文：") + f"{kept}, {_place_text(hit.place)}"
    else:
        shown = _place_text(hit.place)
        lines.append(f"[{number}] " + (link_of(hit.path, hit.title, hit.place) if linked else
                                       f"{hit.title}{', ' + shown if shown else ''}") + (tr(" (note)", "（笔记）") if kind == NOTE else ""))
        read_on = "" if kind == NOTE else tr("file: ", "文件：") + hit.path
        state = file_state(hit.path, hit.stamp)
        if state == "changed":
            read_on += tr("; it has changed since it was read, so check it before you rely on this",
                          "；读取之后文件已被修改，使用前请核对")
        elif state == "gone":
            read_on += tr("; it cannot be reached now, so this is its text as it was last read",
                          "；现在无法访问，这是上次读取时的内容")
    details = [part for part in (tr("collection: ", "知识库：") + hit.collection.name if several else "",
                                 tr("section: ", "章节：") + hit.heading if hit.heading else "", read_on) if part]
    if details:
        lines.append(tr("; ", "；").join(details))
    lines.append(hit.content)
    return "\n".join(lines)


def _condition(collections: list[Collection], *, updates_only: bool = False) -> list[str]:
    """What keeps an answer from being complete: an update that goes on or was stopped and, without
    ``updates_only``, sources and documents that were not read."""
    from openprogram.operations import knowledge_updates

    notes = []
    for item in collections:
        view = knowledge_updates.view(item)
        name = item.name
        now = view["running"]
        if now is not None and view["status"] != "empty":
            done = tr(f" ({now['done']} of {now['total']})", f"（{now['done']} / {now['total']}）") if now["total"] else ""
            notes.append(tr(f"{name} is being read now{done}; search again in a moment for what is missing.",
                            f"正在读取 {name}{done}，稍后再搜索可以找到其余内容。"))
        elif view["status"] == "interrupted":
            notes.append(tr(f"Not all documents of {name} have been read.", f"{name} 的文档还没有全部读取。"))
        if updates_only:
            continue
        if view["status"] == "empty":
            notes.append(tr(f"{name} has no documents yet.", f"{name} 还没有文档。"))
        elif now is not None or view["status"] == "interrupted":
            pass
        elif view["status"] == "failed":
            notes.append(tr(f"The last update of {name} failed: {view['error']['message']}",
                            f"{name} 的上次更新失败：{reason_text(view['error']['message'])}"))
        elif view["not_read"]:
            notes.append(tr(f"{view['not_read']} of {view['documents']} documents of {name} have no text that can be searched "
                            "or could not be read completely.",
                            f"{name} 的 {view['documents']} 个文档中有 {view['not_read']} 个没有可搜索的文字，或未能完整读取。"))
        missing = [source["title"] for source in view["sources"] if source["state"] in ("missing", "failed")]
        if missing:
            notes.append(tr(f"{name}: not reachable now: {', '.join(missing[:5])}{' and others' if len(missing) > 5 else ''}.",
                            f"{name}：现在无法访问：{'、'.join(missing[:5])}{' 等' if len(missing) > 5 else ''}。"))
    return notes


def _listing(collections: list[Collection], offset: int) -> str:
    from openprogram.state.knowledge.index import KnowledgeIndex

    parts = []
    for item in collections:
        index = KnowledgeIndex.existing(folder_of(item.id))
        found = index.documents(offset=offset, limit=_LISTED) if index is not None else {"total": 0, "documents": []}
        head = tr(f"{item.name}: {found['total']} {'document' if found['total'] == 1 else 'documents'}",
                  f"{item.name}：{found['total']} 个文档") + (tr(". ", "。") + item.description if item.description else "")
        lines = [f"- {document['title']}  ({document['path']})"
                 + (tr("  not searched: ", "  未纳入搜索：") + reason_text(document["reason"]) if not document["passages"] else "")
                 for document in found["documents"]]
        if found["total"] > offset + len(found["documents"]):
            lines.append(tr("(more: ", "（更多：") + f"offset={offset + len(found['documents'])}" + tr(")", "）"))
        parts.append("\n".join([head, *lines]))
    return "\n\n".join([*parts, *_condition(collections)])


def _scope() -> list[Collection]:
    from openprogram.programs._authoring.helpers import current_session_id
    from openprogram.runtime.agent.turns.request import get_turn_request
    from openprogram.runtime.conversation.session_settings import knowledge

    session, request = current_session_id() or "", get_turn_request()
    if request is not None and (not session or getattr(request, "session_id", None) == session):
        return knowledge.used_by(request)
    return knowledge.used(session)


def answer(collections: list[Collection], query: str, *, limit: int = RESULTS, offset: int = 0, linked: bool = True) -> str:
    """The text of the tool, for collections already chosen. Without ``linked`` it is for a person who reads it."""
    from openprogram.operations import knowledge_updates
    from openprogram.state.knowledge.search import search

    if not query.strip():
        return _listing(collections, max(0, offset))
    hits = search(collections, query, min(max(1, limit), MOST_RESULTS))
    # Looked at after the search: the answer does not wait for the update, the next one has it.
    knowledge_updates.update_if_due(collections)
    names = ", ".join(item.name for item in collections)
    if not hits:
        return "\n".join([tr(f"No passage in {names} holds these words. Try other words, or fewer.",
                            f"{names} 中没有包含这些词的段落。请换用其他词，或减少词数。"), *_condition(collections)])
    several = len(collections) > 1
    parts = [_passage(number, hit, several, linked) for number, hit in enumerate(hits, 1)]
    unfinished = _condition(collections, updates_only=True)
    use = ("Give the link of a passage, as it stands above, where you use it. To read on around a passage, open its file "
           "with read: offset is the line, page or slide.")
    return "\n\n".join([*parts, *unfinished, *([use] if linked else [])])


@function(
    name=NAME,
    description=DESCRIPTION,
    toolset=["core"],
    check_fn=any_collections,
)
def search_knowledge(query: str = "", collection: str = "", limit: int = RESULTS, offset: int = 0) -> str:
    """Search the knowledge collections of this conversation.

    Args:
        query: Words to look for. Empty lists the documents instead.
        collection: Name of one collection to search. Empty searches all of this conversation.
        limit: Passages to answer with, at most 20.
        offset: Without a query: the first document to list.
    """
    from openprogram.runtime.conversation.session_settings.knowledge import NONE_USED

    in_use = _scope()
    if not in_use:
        return f"[search_knowledge error] {NONE_USED}"
    wanted = " ".join(collection.split()).casefold()
    if wanted:
        named = [item for item in in_use if wanted in (item.name.casefold(), item.id)]
        if not named:
            return (f"[search_knowledge error] this conversation uses no collection named {collection!r}; it uses: "
                    + ", ".join(item.name for item in in_use))
        in_use = named
    try:
        return answer(in_use, query, limit=limit, offset=offset)
    except KnowledgeError as error:     # removed meanwhile
        return f"[search_knowledge error] {error}"


__all__ = ["DESCRIPTION", "NAME", "answer", "link_of", "search_knowledge"]
