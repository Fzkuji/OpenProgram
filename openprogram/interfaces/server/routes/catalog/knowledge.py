"""The knowledge collections: the Knowledge page, the message box's choice and the settings of projects and Agents.

Endpoints, all for the owner alone:
  GET    /api/knowledge                               every collection, and the removed ones
  POST   /api/knowledge                               {name, description, everywhere, projects, agents, targets} → a new one
  GET    /api/knowledge/use                           ?session_id&branch_id&agent_id&project_id: what a conversation searches
  PUT    /api/knowledge/use                           {session_id, branch_id, choice}: ids, or null for the default
  GET    /api/knowledge/search                        ?q&collection: the passages the agent would get
  GET    /api/knowledge/{id}                          one, with its sources
  PATCH  /api/knowledge/{id}                          {name, description, everywhere, projects, agents}
  DELETE /api/knowledge/{id}                          removes it; ?forever=true deletes a removed one
  POST   /api/knowledge/{id}/restore                  brings a removed one back
  PUT    /api/knowledge/{id}/members                  {kind, member, used}: whether one project or Agent uses it
  POST   /api/knowledge/{id}/sources                  {targets}: files, folders and web addresses
  DELETE /api/knowledge/{id}/sources/{source}
  POST   /api/knowledge/{id}/files                    ?name, body = a file of the browser, kept in the collection
  POST   /api/knowledge/{id}/notes                    {text, title}
  GET    /api/knowledge/{id}/notes/{source}
  PUT    /api/knowledge/{id}/notes/{source}           {text, title, version}: ``note_changed`` when the note is
                                                      no longer the ``version`` that was read
  GET    /api/knowledge/{id}/documents                ?source&problems&text&offset: what was read
  GET    /api/knowledge/{id}/documents/{document}     its passages
  POST   /api/knowledge/{id}/update                   reads what is new; DELETE ends that

What is refused answers ``error`` and a stable ``code``. Whatever adds a source
starts the update of its collection. Every window hears of a change by the
``knowledge`` topic.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any, Callable

from fastapi import Request
from fastapi.responses import JSONResponse

from openprogram.host._platform import changes
from openprogram.host._platform.lean_imports import on_use

from .project_scope import refuse_limited
from .skills import _json_object

store = on_use("openprogram.state.knowledge.collections")
updates = on_use("openprogram.operations.knowledge_updates")
reasons = on_use("openprogram.programs.tools.knowledge.collections.reasons")

_HEADERS = {"Cache-Control": "no-store"}
_STATUS = {"not_found": 404, "source_not_found": 404, "document_not_found": 404, "conversation_not_found": 404,
           "branch_not_found": 409, "name_taken": 409, "note_changed": 409, "disk_full": 507}
#: The largest file taken from a browser: what the reader takes at most.
MOST_UPLOAD = 200 * 1024 * 1024
_PAGE = 100

changes.publish("knowledge")


def _answer(work: Callable[[], Any]) -> JSONResponse:
    from openprogram.host._platform.disk_space import is_disk_full
    from openprogram.state.knowledge.collections import KnowledgeError

    try:
        return JSONResponse(work(), headers=_HEADERS)
    except KnowledgeError as error:
        code, message = error.code, str(error)
    except OSError as error:
        code = "disk_full" if is_disk_full(error) else "failed"
        message = "The disk is full." if code == "disk_full" else f"{type(error).__name__}: {error}"
    return JSONResponse({"error": message, "code": code}, status_code=_STATUS.get(code, 500 if code == "failed" else 400),
                        headers=_HEADERS)


def _index(collection_id: str):
    from openprogram.state.knowledge.index import KnowledgeIndex

    return KnowledgeIndex.existing(store.folder_of(store.get(collection_id).id))


def _worded(row: dict[str, Any]) -> dict[str, Any]:
    """A source or a document, with why it was not read in Chinese too."""
    return {**row, "reason_zh": reasons.in_chinese(row["reason"])}


def _view(collection: Any) -> dict[str, Any]:
    kept = {source.id for source in collection.sources if store.is_kept(collection.id, source)}
    view = updates.view(collection)
    error = view["error"]
    return {**view, "sources": [{**_worded(source), "kept": source["id"] in kept} for source in view["sources"]],
            "error": error and {**error, "message_zh": reasons.in_chinese(error["message"])}}


def _list() -> dict[str, Any]:
    return {
        "collections": [_view(item) for item in store.list_collections()],
        "removed": [{"id": item.id, "name": item.name, "removed_at": item.removed_at, "sources": len(item.sources)}
                    for item in store.removed()],
        "unreadable": store.unreadable(), "kept_days": store.KEPT_DAYS,
    }


def _texts(value: Any) -> list[str]:
    return [item for item in value if isinstance(item, str) and item.strip()] if isinstance(value, list) else []


def _fields(body: dict[str, Any]) -> dict[str, Any]:
    fields: dict[str, Any] = {key: str(body[key]) for key in ("name", "description") if isinstance(body.get(key), str)}
    if isinstance(body.get("everywhere"), bool):
        fields["everywhere"] = body["everywhere"]
    fields.update({key: _texts(body[key]) for key in ("projects", "agents") if isinstance(body.get(key), list)})
    return fields


def _create(body: dict[str, Any]) -> dict[str, Any]:
    targets = _texts(body.get("targets"))
    for target in targets:      # refused before a collection is made for it
        store.resolve_target(target)
    item = store.create(**{"name": "", **_fields(body)})
    return _add(item.id, {"targets": targets}) if targets else _view(item)


def _add(collection_id: str, body: dict[str, Any]) -> dict[str, Any]:
    item, _sources = store.add_sources(collection_id, _texts(body.get("targets")))
    updates.update_soon([item.id])
    return _view(item)


def _note(collection_id: str, body: dict[str, Any], source_id: str = "") -> dict[str, Any]:
    text, title = str(body.get("text") or ""), body.get("title")
    title = title if isinstance(title, str) else None
    if source_id:
        version = body.get("version")
        item, source = store.change_note(collection_id, source_id, text, title=title,
                                         version=version if isinstance(version, str) else None)
    else:
        item, source = store.add_note(collection_id, text, title=title or "")
    updates.update_soon([item.id])
    return {**_view(item), "source": source.id}


def _remove_source(collection_id: str, source_id: str) -> dict[str, Any]:
    item, _source = store.remove_source(collection_id, source_id)
    # Its passages go with it; a folder that holds the same file gets it.
    updates.update_soon([item.id])
    return _view(item)


def _remove(collection_id: str, forever: bool) -> dict[str, Any]:
    if forever:
        store.delete_removed(collection_id)
        return {"deleted": True}
    updates.cancel(collection_id)
    item = store.remove(collection_id)
    return {"removed": {"id": item.id, "name": item.name, "removed_at": item.removed_at}}


def _restore(collection_id: str) -> dict[str, Any]:
    item = store.restore(collection_id)
    # Its sources may have changed since, and its removal ended an update.
    updates.update_soon([item.id])
    return _view(item)


def _member(collection_id: str, body: dict[str, Any]) -> dict[str, Any]:
    return _view(store.set_member(collection_id, str(body.get("kind") or ""), str(body.get("member") or ""),
                                  body.get("used") is True))


def _documents(collection_id: str, source: str, problems: bool, text: str, offset: int) -> dict[str, Any]:
    index = _index(collection_id)
    if index is None:
        return {"total": 0, "documents": []}
    found = index.documents(source, problems=problems, text=text.strip(), offset=max(0, offset), limit=_PAGE)
    return {**found, "documents": [_worded(document) for document in found["documents"]]}


def _passages(collection_id: str, document: int, offset: int) -> dict[str, Any]:
    from openprogram.state.knowledge.collections import KnowledgeError

    index = _index(collection_id)
    found = index.passages(document, offset=max(0, offset)) if index is not None else None
    if found is None:
        raise KnowledgeError("document_not_found", "This document is no longer in the collection, or was read again.")
    return {**found, "document": _worded(found["document"])}


def _search(query: str, collection_id: str) -> dict[str, Any]:
    from openprogram.state.knowledge.search import file_state, search

    items = [store.get(collection_id)] if collection_id else store.list_collections()
    hits = []
    for hit in search(items, query, 20):
        source = hit.collection.source(hit.source)
        kind = source.kind if source is not None else "file"
        hits.append({
            "collection": hit.collection.id, "collection_name": hit.collection.name, "kind": kind, "source": hit.source,
            "path": hit.path, "title": hit.title, "place": hit.place, "heading": hit.heading, "content": hit.content,
            "state": "same" if kind == store.PAGE else file_state(hit.path, hit.stamp),
        })
    updates.update_if_due(items)
    return {"hits": hits}


def _use(session_id: str, branch_id: str, agent_id: str, project_id: str) -> dict[str, Any]:
    from openprogram.runtime.conversation.session_settings import knowledge

    choice = knowledge.choice(session_id, branch_id or None) if session_id else None
    agent_id = agent_id or (knowledge.agent_of(session_id, branch_id or None) if session_id else "")
    items = store.list_collections()
    return {
        "choice": choice,
        "default": [item.id for item in knowledge.default_ones(session_id, agent_id=agent_id, project_id=project_id)],
        "collections": [{key: view[key] for key in ("id", "name", "description", "status", "documents", "everywhere")}
                        for view in map(updates.view, items)],
    }


def _choose(body: dict[str, Any]) -> dict[str, Any]:
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.conversation.session_settings import knowledge
    from openprogram.state.knowledge.collections import KnowledgeError
    from openprogram.state.store.session.branch_config import BranchConfigConflict

    session_id, branch_id = str(body.get("session_id") or ""), str(body.get("branch_id") or "")
    if not session_id or default_db().get_session(session_id) is None:
        raise KnowledgeError("conversation_not_found", "This conversation is not stored yet.")
    try:
        default_db().update_branch_config(session_id, branch_id or None, {knowledge.FIELD: knowledge.as_choice(body.get("choice"))})
    except BranchConfigConflict as error:
        raise KnowledgeError("branch_not_found", "This branch is no longer there.") from error
    changes.signal("knowledge", session_id)
    return {"choice": knowledge.choice(session_id, branch_id or None)}


def _update(collection_id: str) -> dict[str, Any]:
    item = store.get(collection_id)
    updates.update_soon([item.id], every=True)
    return _view(item)


def _keep_upload(collection_id: str, name: str, temporary: Path) -> dict[str, Any]:
    item, _source = store.add_kept_file(collection_id, name, temporary)
    updates.update_soon([item.id])
    return _view(item)


def register(app) -> None:
    async def write(request: Request, work: Callable[..., Any], *args: Any) -> JSONResponse:
        if (refused := refuse_limited(request)) is not None:
            return refused
        body = await _json_object(request)
        return await asyncio.to_thread(_answer, lambda: work(*args, body))

    @app.get("/api/knowledge")
    def list_collections(request: Request):
        return refuse_limited(request) or _answer(_list)

    @app.post("/api/knowledge")
    async def create_collection(request: Request):
        return await write(request, _create)

    @app.get("/api/knowledge/use")
    def collections_in_use(request: Request, session_id: str = "", branch_id: str = "", agent_id: str = "",
                           project_id: str = ""):
        return refuse_limited(request) or _answer(lambda: _use(session_id, branch_id, agent_id, project_id))

    @app.put("/api/knowledge/use")
    async def choose_collections(request: Request):
        return await write(request, _choose)

    @app.get("/api/knowledge/search")
    def search_collections(request: Request, q: str = "", collection: str = ""):
        return refuse_limited(request) or _answer(lambda: _search(q, collection))

    @app.get("/api/knowledge/{collection}")
    def get_collection(collection: str, request: Request):
        return refuse_limited(request) or _answer(lambda: _view(store.get(collection)))

    @app.patch("/api/knowledge/{collection}")
    async def change_collection(collection: str, request: Request):
        return await write(request, lambda body: _view(store.update(collection, **_fields(body))))

    @app.delete("/api/knowledge/{collection}")
    def remove_collection(collection: str, request: Request, forever: bool = False):
        return refuse_limited(request) or _answer(lambda: _remove(collection, forever))

    @app.post("/api/knowledge/{collection}/restore")
    def restore_collection(collection: str, request: Request):
        return refuse_limited(request) or _answer(lambda: _restore(collection))

    @app.put("/api/knowledge/{collection}/members")
    async def set_member(collection: str, request: Request):
        return await write(request, _member, collection)

    @app.post("/api/knowledge/{collection}/sources")
    async def add_sources(collection: str, request: Request):
        return await write(request, _add, collection)

    @app.delete("/api/knowledge/{collection}/sources/{source}")
    def remove_source(collection: str, source: str, request: Request):
        return refuse_limited(request) or _answer(lambda: _remove_source(collection, source))

    @app.post("/api/knowledge/{collection}/files")
    async def add_file(collection: str, request: Request, name: str = ""):
        if (refused := refuse_limited(request)) is not None:
            return refused
        found = await asyncio.to_thread(_answer, lambda: {"id": store.get(collection).id})
        if found.status_code != 200:
            return found
        descriptor, temporary = await asyncio.to_thread(lambda: store.new_upload())
        try:
            size = 0
            target = await asyncio.to_thread(os.fdopen, descriptor, "wb")
            try:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > MOST_UPLOAD:
                        return JSONResponse({"error": f"A file has at most {MOST_UPLOAD // 1024 // 1024} MB.",
                                             "code": "too_large"}, status_code=413, headers=_HEADERS)
                    await asyncio.to_thread(target.write, chunk)
            finally:
                await asyncio.to_thread(target.close)
            return await asyncio.to_thread(_answer, lambda: _keep_upload(collection, name, temporary))
        finally:
            await asyncio.to_thread(temporary.unlink, missing_ok=True)

    @app.post("/api/knowledge/{collection}/notes")
    async def add_note(collection: str, request: Request):
        return await write(request, _note, collection)

    @app.get("/api/knowledge/{collection}/notes/{source}")
    def read_note(collection: str, source: str, request: Request):
        return refuse_limited(request) or _answer(lambda: store.read_note(collection, source))

    @app.put("/api/knowledge/{collection}/notes/{source}")
    async def change_note(collection: str, source: str, request: Request):
        return await write(request, lambda body: _note(collection, body, source))

    @app.get("/api/knowledge/{collection}/documents")
    def list_documents(collection: str, request: Request, source: str = "", problems: bool = False, text: str = "",
                       offset: int = 0):
        return refuse_limited(request) or _answer(lambda: _documents(collection, source, problems, text, offset))

    @app.get("/api/knowledge/{collection}/documents/{document}")
    def read_document(collection: str, document: int, request: Request, offset: int = 0):
        return refuse_limited(request) or _answer(lambda: _passages(collection, document, offset))

    @app.post("/api/knowledge/{collection}/update")
    def update_collection(collection: str, request: Request):
        return refuse_limited(request) or _answer(lambda: _update(collection))

    @app.delete("/api/knowledge/{collection}/update")
    def cancel_update(collection: str, request: Request):
        return refuse_limited(request) or _answer(lambda: {"cancelled": updates.cancel(collection)})


__all__ = ["register"]
