"""``/knowledge``: the collections from the message box of the Web page, the terminal and a chat channel.

``openprogram knowledge`` (``interfaces/cli/commands/capabilities/knowledge.py``)
prints with the functions of this module, so both say the same. The command
has the update done in the background; the command line does it itself.
"""
from __future__ import annotations

import os
import time
from typing import Any

from openprogram.state.knowledge import collections as store
from openprogram.state.knowledge.collections import NOTE, Collection, KnowledgeError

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
_REFUSED = "Only the owner of this computer can use its knowledge collections."

_STATUS = {
    "empty": "no documents yet", "updating": "being read", "interrupted": "not read completely",
    "failed": "the update failed", "attention": "some documents were not read", "ready": "ready",
}


def amount(size: int) -> str:
    for unit, bytes_ in (("GB", 1 << 30), ("MB", 1 << 20), ("KB", 1 << 10)):
        if size >= bytes_:
            return f"{size / bytes_:.1f} {unit}"
    return f"{size} B"


def count(number: int) -> str:
    return f"{number:,} document" + ("" if number == 1 else "s")


def progress_text(now: dict[str, Any]) -> str:
    """One line about an update that goes on."""
    phase = now["phase"]
    if phase == "queued":
        return "waits for another collection to be read"
    if phase in ("waiting", "elsewhere"):
        return "another program is reading it"
    if phase == "listing":
        return "looking for files"
    if phase == "cleaning":
        return "finishing"
    page = f", page {now['page']} of {now['pages']}" if now.get("pages") else ""
    return f"reading {now['done'] + 1} of {now['total']}: {now['file']}{page}"


def _scope_text(view: dict[str, Any]) -> str:
    if view["everywhere"]:
        return "every conversation"
    parts = []
    if view["projects"]:
        from openprogram.state.store.project import project_store
        names = [project.name for one in view["projects"] if (project := project_store.get_project(one)) is not None]
        parts.append(f"projects: {', '.join(names)}" if names else "")
    if view["agents"]:
        from openprogram.runtime.agent_registry import manager
        names = [agent.name for one in view["agents"] if (agent := manager.get(one)) is not None]
        parts.append(f"Agents: {', '.join(names)}" if names else "")
    return "; ".join(part for part in parts if part) or "only where it is chosen"


def line_of(view: dict[str, Any]) -> str:
    """A collection in one line of the list."""
    status = progress_text(view["running"]) if view["running"] else (
        _STATUS[view["status"]] + (f" ({view['error']['message']})" if view["error"] else ""))
    return f"{view['name']}  {count(view['documents'])}, {amount(view['size'])}  {status}  [{_scope_text(view)}]"


def details(view: dict[str, Any], problems: list[dict[str, Any]], more: int = 0) -> str:
    """A collection with its sources and the documents that were not read."""
    lines = [line_of(view)]
    if view["description"]:
        lines.append(view["description"])
    if view["sources"]:
        lines += ["", "Sources:"]
    for source in view["sources"]:
        state = "" if source["state"] == "ready" else f"  {source['reason'] or 'not read yet'}"
        name = source["title"] if source["kind"] == NOTE else source["target"]
        held = f"  {count(source['documents'])}" if source["kind"] == "folder" and source["documents"] else ""
        left = f", {source['left_out']} of other kinds left out" if source["left_out"] else ""
        checked = time.strftime("  %Y-%m-%d %H:%M", time.localtime(source["checked_at"])) if source["checked_at"] else ""
        lines.append(f"  {source['id']}  {source['kind']}  {name}{held}{left}{state}{checked}")
    if problems:
        lines += ["", "Not read, or not completely:"]
        lines += [f"  {document['path']}: {document['reason']}" for document in problems]
        if more:
            lines.append(f"  and {more} others")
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
                         f"named {wanted!r}. Name it by the id that 'show' prints.")


def only_copy(collection: Collection, source_id: str) -> str:
    """What to say before a source is deleted that the collection itself holds, "" for one that is elsewhere."""
    source = collection.source(source_id)
    if source is None or not store.is_kept(collection.id, source):
        return ""
    return (f"{collection.name} holds the only copy of “{source.title or os.path.basename(source.target)}”. "
            "Removing it deletes it, and it cannot be brought back.")


def _last_reply(session_id: str) -> str:
    from openprogram.runtime.context.session_database import default_db

    if session_id:
        for message in reversed(default_db().get_branch(session_id) or []):
            if message.get("role") == "assistant" and str(message.get("content") or "").strip():
                return str(message["content"])
    raise KnowledgeError("note_empty", "This conversation has no reply yet. Write the text of the note after the name.")


def _listing(session_id: str) -> str:
    from openprogram.operations.knowledge_updates import view
    from openprogram.runtime.conversation.session_settings import knowledge

    items = store.list_collections()
    lost = store.unreadable()
    lines = [line_of(view(item)) for item in items] or [EMPTY]
    if items and session_id:
        using = knowledge.used(session_id)
        chosen = knowledge.choice(session_id) is not None
        lines += ["", "This conversation searches: " + (", ".join(item.name for item in using) or "none")
                  + (" (chosen here)" if chosen else "")]
    if lost:
        lines += ["", "These collections cannot be read: " + ", ".join(lost)]
    if gone := store.removed():
        lines += ["", "Removed, can be restored: " + ", ".join(item.name for item in gone)]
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
        return "Send a message first, or choose the collections in the + menu of the message box."
    only = words[0].casefold() if len(words) == 1 else ""
    value = None if only == knowledge.DEFAULT else [] if only == "none" else [store.find(word).id for word in words]
    default_db().update_branch_config(session_id, None, {knowledge.FIELD: value})
    changes.signal(store.TOPIC, session_id)
    using = ", ".join(item.name for item in knowledge.used(session_id)) or "no collection"
    return f"This conversation searches {using}."


def run(raw_args: str, *, session_id: str = "", base: str | None = None) -> str:
    """The reply to ``/knowledge <raw_args>``."""
    from openprogram.operations import knowledge_updates as updates
    from openprogram.runtime.commands.template import split_words

    try:
        words = split_words(raw_args or "")
    except ValueError as error:
        return f"{error}\n\n{USAGE}"
    verb, rest = (words[0].lower(), words[1:]) if words else ("list", [])
    try:
        if verb == "list" and not rest:
            return _listing(session_id)
        if verb == "search" and rest:
            from openprogram.runtime.conversation.session_settings import knowledge

            from .search_knowledge import answer
            using = knowledge.used(session_id) if session_id else store.list_collections()
            return answer(using, " ".join(rest), linked=False) if using else (EMPTY if not store.list_collections() else
                                                                "This conversation searches no collection. /knowledge use NAME")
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
            return (f"{'Made' if made else 'Added to'} {collection.name}. Its documents are read in the background; "
                    f"/knowledge show \"{collection.name}\" says how far that is.")
        if verb == "note" and rest:
            text = " ".join(rest[1:]) or _last_reply(session_id)
            collection, _made = _find_or_create(rest[0])
            _collection, source = store.add_note(collection.id, text)
            updates.update_soon([collection.id])
            return f"Added the note “{source.title}” to {collection.name}. /knowledge remove \"{collection.name}\" {source.id} takes it out."
        if verb == "update" and len(rest) == 1:
            collection = store.find(rest[0])
            updates.update_soon([collection.id], every=True)
            return f"{collection.name} is updated in the background."
        if verb == "stop" and len(rest) == 1:
            collection = store.find(rest[0])
            return (f"The update of {collection.name} ends; what it has read stays." if updates.cancel(collection.id)
                    else f"{collection.name} is not being updated.")
        if verb == "remove" and (len(rest) in (1, 2) or len(rest) == 3 and rest[2] == "--yes"):
            collection = store.find(rest[0])
            if len(rest) > 1:
                source_id = source_of(collection, rest[1])
                if len(rest) == 2 and (warning := only_copy(collection, source_id)):
                    return f"{warning} /knowledge remove \"{collection.name}\" {source_id} --yes does so."
                _collection, source = store.remove_source(collection.id, source_id)
                updates.update_soon([collection.id])
                return f"Took {source.title or source.target} out of {collection.name}."
            updates.cancel(collection.id)
            store.remove(collection.id)
            return (f"Removed {collection.name}. Your files are not touched. /knowledge restore \"{collection.name}\" brings it "
                    f"back within {store.KEPT_DAYS} days.")
        if verb == "restore" and len(rest) == 1:
            collection = store.restore(rest[0])
            updates.update_soon([collection.id])
            return f"{collection.name} is back."
    except (KnowledgeError, OSError) as error:
        return f"/knowledge: {error}"
    return USAGE


def knowledge_handler(session_ctx: dict[str, Any], raw_args: str) -> dict[str, str]:
    context = session_ctx or {}
    if context.get("scoped"):
        return {"text": _REFUSED}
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
