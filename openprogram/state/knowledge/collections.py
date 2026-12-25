"""The collections and their sources, one ``collection.json`` for each.

::

    <state dir>/knowledge/<id>/collection.json        name, description, sources, use
    <state dir>/knowledge/<id>/notes/<source>.md      a note: text a person or a reply added
    <state dir>/knowledge/<id>/files/<source>/<name>  a file sent from a browser, which has no path here
    <state dir>/knowledge/<id>/pages/<source>.md      the text of a web page as it was last fetched
    <state dir>/knowledge/<id>/knowledge-index.sqlite made from the sources again when it is deleted

A removed collection keeps its folder and has ``removed_at`` in its record, so
that it can be brought back for ``KEPT_DAYS``. Nothing is moved: another process
may have its index open.

Every change reads the file, changes it and replaces it under a lock that other
processes take too, so the command line and the App can work side by side.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import tempfile
import time
import uuid
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, TypeVar

from openprogram.host._platform import changes
from openprogram.host._platform.filesystem import (
    name_kept_by_windows, plain_path, read_json_or_none, remove_file, remove_tree, replace_file, restrict_directory_to_user, write_json_atomic)
from openprogram.host._platform.locking import advisory_lock

_log = logging.getLogger(__name__)
T = TypeVar("T")

#: Signalled when a collection changed; the key is its id.
TOPIC = "knowledge"
#: A removed collection can be brought back for this long.
KEPT_DAYS = 30
MOST_NAME, MOST_DESCRIPTION, MOST_NOTE = 80, 500, 400_000
MOST_SOURCES = 1000

FILE, FOLDER, PAGE, NOTE = "file", "folder", "page", "note"

_ID = re.compile(r"[a-z0-9]{12}")
_RECORD = "collection.json"
_UPLOAD = ".upload-"


class KnowledgeError(ValueError):
    """A request that cannot be done; the message says why, ``code`` is stable and ``zh`` is the message in Chinese."""

    def __init__(self, code: str, message: str, *, zh: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.zh = zh or message


@dataclass(frozen=True)
class Source:
    """``target`` is an absolute path, a web address, or empty for a note."""

    id: str
    kind: str
    target: str = ""
    title: str = ""
    added_at: float = 0.0


@dataclass(frozen=True)
class Collection:
    id: str
    name: str
    description: str = ""
    #: Every conversation uses it. Otherwise those of ``projects`` and ``agents``, and those it is chosen in.
    everywhere: bool = True
    projects: tuple[str, ...] = ()
    agents: tuple[str, ...] = ()
    sources: tuple[Source, ...] = field(default=())
    created_at: float = 0.0
    updated_at: float = 0.0
    removed_at: float = 0.0

    def source(self, source_id: str) -> Source | None:
        return next((source for source in self.sources if source.id == source_id), None)

    def to_view(self) -> dict[str, Any]:
        return {**asdict(self), "projects": list(self.projects), "agents": list(self.agents),
                "sources": [asdict(source) for source in self.sources]}


# -- where -----------------------------------------------------------------


def root() -> Path:
    from openprogram.state.paths import get_state_dir
    return get_state_dir() / "knowledge"


def folder_of(collection_id: str) -> Path:
    if not isinstance(collection_id, str) or not _ID.fullmatch(collection_id):
        raise KnowledgeError("not_found", "There is no such knowledge collection.",
                             zh="没有这个知识库。")
    return root() / collection_id


def note_path(collection_id: str, source_id: str) -> Path:
    return folder_of(collection_id) / "notes" / f"{source_id}.md"


def page_path(collection_id: str, source_id: str) -> Path:
    return folder_of(collection_id) / "pages" / f"{source_id}.md"


# -- reading ---------------------------------------------------------------


def _ids() -> list[str]:
    try:
        with os.scandir(root()) as entries:
            return [entry.name for entry in entries if _ID.fullmatch(entry.name)]
    except OSError:
        return []


def any_collections() -> bool:
    """Whether there is a collection at all: one listing of a folder that holds nothing else."""
    from openprogram.state.standalone import is_standalone_run
    return not is_standalone_run() and bool(_ids())


def list_collections() -> list[Collection]:
    """Every collection, by name. A script's run has none: they belong to the profile's owner."""
    from openprogram.state.standalone import is_standalone_run
    if is_standalone_run():
        return []
    found = [_read(collection_id) for collection_id in _ids()]
    return sorted((item for item in found if item is not None and not item.removed_at),
                  key=lambda item: (item.name.casefold(), item.id))


def unreadable() -> list[str]:
    """The folders of collections whose record cannot be read."""
    return [str(root() / collection_id) for collection_id in _ids() if _read(collection_id) is None]


def get(collection_id: str) -> Collection:
    found = _read(collection_id) if isinstance(collection_id, str) and _ID.fullmatch(collection_id) else None
    if found is None or found.removed_at:
        raise KnowledgeError("not_found", "There is no such knowledge collection.",
                             zh="没有这个知识库。")
    return found


def find(name: str) -> Collection:
    """The collection with this id or name."""
    wanted = " ".join((name or "").split())
    for item in list_collections():
        if wanted == item.id or wanted.casefold() == item.name.casefold():
            return item
    known = ", ".join(item.name for item in list_collections())
    raise KnowledgeError("not_found", f"There is no knowledge collection {wanted!r}."
                         + (f" There are: {known}." if known else ""),
                         zh=f"没有名为 {wanted!r} 的知识库。" + (f"现有：{known}。" if known else ""))


def _read(collection_id: str) -> Collection | None:
    data = read_json_or_none(root() / collection_id / _RECORD)
    if not isinstance(data, dict) or not isinstance(data.get("name"), str):
        return None
    sources = []
    for entry in data.get("sources") or ():
        if isinstance(entry, dict) and entry.get("id") and entry.get("kind") in (FILE, FOLDER, PAGE, NOTE):
            sources.append(Source(str(entry["id"]), entry["kind"], str(entry.get("target") or ""),
                                  str(entry.get("title") or ""), float(entry.get("added_at") or 0)))
    return Collection(
        collection_id, data["name"], str(data.get("description") or ""), data.get("everywhere") is not False,
        _strings(data.get("projects")), _strings(data.get("agents")), tuple(sources),
        float(data.get("created_at") or 0), float(data.get("updated_at") or 0), float(data.get("removed_at") or 0))


def _strings(value: Any) -> tuple[str, ...]:
    return tuple(dict.fromkeys(item for item in value if isinstance(item, str) and item)) if isinstance(
        value, (list, tuple)) else ()


# -- changing --------------------------------------------------------------


def _names_lock():
    if not root().is_dir():
        root().mkdir(parents=True, exist_ok=True)
        restrict_directory_to_user(root())
    return advisory_lock(root() / "collections.lock")


def _save(collection: Collection) -> Collection:
    collection = replace(collection, updated_at=time.time())
    data = collection.to_view()
    del data["id"]
    write_json_atomic(root() / collection.id / _RECORD, data)
    changes.signal(TOPIC, collection.id)
    return collection


def _change(collection_id: str, fn: Callable[[Collection], tuple[Collection, T]]) -> tuple[Collection, T]:
    with _names_lock():
        before = get(collection_id)
        after, answer = fn(before)
        return (before if after == before else _save(after)), answer


def _checked_name(name: Any, own_id: str = "") -> str:
    text = " ".join(str(name or "").split())
    if not text:
        raise KnowledgeError("name_missing", "A knowledge collection needs a name.",
                             zh="请填写知识库名称。")
    if len(text) > MOST_NAME:
        raise KnowledgeError("name_long", f"A name has at most {MOST_NAME} characters.",
                             zh=f"名称最多 {MOST_NAME} 个字符。")
    if any(item.name.casefold() == text.casefold() and item.id != own_id for item in list_collections()):
        raise KnowledgeError("name_taken", f"There is already a knowledge collection named {text!r}.",
                             zh=f"已有名为“{text}”的知识库。")
    return text


def _checked_description(description: Any) -> str:
    return " ".join(str(description or "").split())[:MOST_DESCRIPTION]


def create(name: str, *, description: str = "", everywhere: bool = True,
           projects: Iterable[str] = (), agents: Iterable[str] = ()) -> Collection:
    with _names_lock():
        _delete_old()
        now = time.time()
        return _save(Collection(uuid.uuid4().hex[:12], _checked_name(name), _checked_description(description),
                                bool(everywhere), _strings(list(projects)), _strings(list(agents)), (), now, now))


def update(collection_id: str, *, name: str | None = None, description: str | None = None,
           everywhere: bool | None = None, projects: Iterable[str] | None = None,
           agents: Iterable[str] | None = None) -> Collection:
    """Change what is given; ``None`` leaves a field as it is."""
    def fn(item: Collection) -> tuple[Collection, None]:
        fields: dict[str, Any] = {}
        if name is not None:
            fields["name"] = _checked_name(name, item.id)
        if description is not None:
            fields["description"] = _checked_description(description)
        if everywhere is not None:
            fields["everywhere"] = bool(everywhere)
        if projects is not None:
            fields["projects"] = _strings(list(projects))
        if agents is not None:
            fields["agents"] = _strings(list(agents))
        return replace(item, **fields), None
    return _change(collection_id, fn)[0]


def set_member(collection_id: str, kind: str, member: str, used: bool) -> Collection:
    """Whether the project or Agent ``member`` uses the collection. ``kind`` is ``projects`` or ``agents``."""
    if kind not in ("projects", "agents") or not member:
        raise KnowledgeError("invalid", "Name a project or an Agent.",
                             zh="请指定一个项目或 Agent。")

    def fn(item: Collection) -> tuple[Collection, None]:
        others = [one for one in getattr(item, kind) if one != member]
        return replace(item, **{kind: tuple([*others, member] if used else others)}), None
    return _change(collection_id, fn)[0]


def resolve_target(target: str, base: str | None = None) -> tuple[str, str]:
    """``(kind, absolute path or address)`` of what a person names. Raises :class:`KnowledgeError`."""
    text = (target or "").strip().strip('"')
    if not text:
        raise KnowledgeError("target_missing", "Name a file, a folder or a web address.",
                             zh="请指定文件、文件夹或网址。")
    if re.match(r"https?://", text, re.IGNORECASE):
        from urllib.parse import urldefrag, urlsplit
        address = urldefrag(text)[0]
        try:
            parts = urlsplit(address)
            host = parts.hostname
        except ValueError:
            host = None
        if not host or " " in address:
            raise KnowledgeError("address", f"This is not a web address: {text}",
                             zh=f"这不是网址：{text}")
        if parts.username or parts.password:
            raise KnowledgeError("address", "A web address with a name or a password in it is not kept.",
                             zh="不保存带有用户名或密码的网址。")
        return PAGE, address
    if text.lower().startswith("file:"):
        from openprogram.host._platform.filesystem import file_uri_path
        text = file_uri_path(text)
    path = os.path.expanduser(text)
    if not os.path.isabs(path):
        if base is None:
            raise KnowledgeError("relative", f"Give the whole path, not {text!r}.",
                             zh=f"请给出完整路径，而不是 {text!r}。")
        path = os.path.join(base, path)
    path = plain_path(os.path.abspath(path))
    from openprogram.state.files.search_scope import is_home_or_drive_root
    from openprogram.state.paths import get_state_dir
    if os.path.isdir(path):
        if is_home_or_drive_root(path):
            raise KnowledgeError("too_wide", "The home folder and the root of a drive hold the data of programs. "
                                 "Add the folders you need instead.", zh="主文件夹和磁盘根目录包含程序数据，请改为添加需要的文件夹。")
        state = os.path.realpath(get_state_dir())
        try:
            shared = os.path.commonpath([os.path.realpath(path), state])
        except ValueError:      # another drive
            shared = ""
        if shared and os.path.normcase(shared) in (os.path.normcase(state), os.path.normcase(os.path.realpath(path))):
            raise KnowledgeError("own_data", "This folder holds OpenProgram's own data.",
                             zh="此文件夹包含 OpenProgram 自身的数据。")
        return FOLDER, path
    if os.path.isfile(path):
        return FILE, path
    if os.path.exists(path):
        raise KnowledgeError("not_a_file", f"This is neither a file nor a folder: {path}",
                             zh=f"这既不是文件也不是文件夹：{path}")
    raise KnowledgeError("no_such_path", f"There is no file or folder at {path}",
                             zh=f"{path} 处没有文件或文件夹。")


def add_sources(collection_id: str, targets: Iterable[str], *, base: str | None = None) -> tuple[Collection, list[Source]]:
    """Add files, folders and web addresses, all or none; one that is there already is returned as it is."""
    found = [resolve_target(target, base) for target in targets]
    if not found:
        raise KnowledgeError("target_missing", "Name a file, a folder or a web address.",
                             zh="请指定文件、文件夹或网址。")

    def fn(item: Collection) -> tuple[Collection, list[Source]]:
        sources = list(item.sources)
        answer = []
        for kind, target in found:
            same = next((one for one in sources if one.kind == kind and _key(one) == _key_of(kind, target)), None)
            if same is None:
                same = Source(uuid.uuid4().hex[:12], kind, target, "", time.time())
                sources.append(same)
            answer.append(same)
        if len(sources) > MOST_SOURCES:
            raise KnowledgeError("too_many", f"A collection has at most {MOST_SOURCES} sources. Add a folder instead.",
                             zh=f"一个知识库最多 {MOST_SOURCES} 个来源，请改为添加文件夹。")
        return replace(item, sources=tuple(sources)), answer
    return _change(collection_id, fn)


def _key_of(kind: str, target: str) -> str:
    return target if kind == PAGE else os.path.normcase(target)


def _key(source: Source) -> str:
    return _key_of(source.kind, source.target)


def add_note(collection_id: str, text: str, *, title: str = "") -> tuple[Collection, Source]:
    """Keep ``text`` in the collection itself."""
    body = (text or "").strip()
    if not body:
        raise KnowledgeError("note_empty", "A note needs text.",
                             zh="笔记没有内容。")
    if len(body) > MOST_NOTE:
        raise KnowledgeError("note_long", f"A note has at most {MOST_NOTE:,} characters. Add it as a file instead.",
                             zh=f"笔记最多 {MOST_NOTE:,} 个字符，请改为以文件添加。")

    def fn(item: Collection) -> tuple[Collection, Source]:
        source = Source(uuid.uuid4().hex[:12], NOTE, "", _note_title(title, body), time.time())
        _write_text(note_path(item.id, source.id), body + "\n")
        return replace(item, sources=(*item.sources, source)), source
    return _change(collection_id, fn)


def _note_of(item: Collection, source_id: str) -> Source:
    source = item.source(source_id)
    if source is None or source.kind != NOTE:
        raise KnowledgeError("source_not_found", "There is no such note in this collection.",
                             zh="知识库中没有这条笔记。")
    return source


def _note_version(title: str, text: str) -> str:
    return hashlib.sha256(f"{title}\0{text.strip()}".encode("utf-8", "replace")).hexdigest()[:16]


def read_note(collection_id: str, source_id: str) -> dict[str, str]:
    """``id``, ``title`` and ``text`` of a note, and the ``version`` that :func:`change_note` compares."""
    source = _note_of(get(collection_id), source_id)
    text = note_path(collection_id, source_id).read_text(encoding="utf-8")
    return {"id": source.id, "title": source.title, "text": text, "version": _note_version(source.title, text)}


def change_note(collection_id: str, source_id: str, text: str, *, title: str | None = None,
                version: str | None = None) -> tuple[Collection, Source]:
    """Replace a note. ``version`` names the one the change was made from
    (:func:`read_note`): when the note has changed since, it is not replaced
    (``note_changed``), unless it already says the same."""
    body = (text or "").strip()
    if not body:
        raise KnowledgeError("note_empty", "A note needs text. Remove the note instead.",
                             zh="笔记没有内容。如果不需要，请移除它。")
    if len(body) > MOST_NOTE:
        raise KnowledgeError("note_long", f"A note has at most {MOST_NOTE:,} characters. Add it as a file instead.",
                             zh=f"笔记最多 {MOST_NOTE:,} 个字符，请改为以文件添加。")

    def fn(item: Collection) -> tuple[Collection, Source]:
        source = _note_of(item, source_id)
        changed = replace(source, title=source.title if title is None else _note_title(title, body))
        path = note_path(item.id, source.id)
        if version is not None and path.exists():
            now = _note_version(source.title, path.read_text(encoding="utf-8"))
            if now not in (version, _note_version(changed.title, body)):
                raise KnowledgeError("note_changed", "This note was changed since it was opened. Your text is not saved.")
        _write_text(path, body + "\n")
        return replace(item, sources=tuple(changed if one.id == source_id else one for one in item.sources),
                       updated_at=time.time()), changed
    return _change(collection_id, fn)


def _note_title(title: str, body: str) -> str:
    text = " ".join((title or "").split())
    if not text:
        first = next((line.strip().lstrip("#").strip() for line in body.splitlines() if line.strip()), "")
        text = " ".join(first.split())
    return text if len(text) <= MOST_NAME else text[:MOST_NAME - 1].rstrip() + "…"


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(text.encode("utf-8", "replace"))
            handle.flush()
            os.fsync(handle.fileno())
        replace_file(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def write_page(collection_id: str, source_id: str, text: str) -> Path:
    """Keep the text of a web page, so that it can be searched after the page has gone."""
    path = page_path(collection_id, source_id)
    _write_text(path, text)
    return path


def add_kept_file(collection_id: str, name: str, temporary: Path) -> tuple[Collection, Source]:
    """Keep a file that was sent from a browser in the collection itself; ``temporary`` is moved there.

    It is in the folder of the collections. One of the same name that was sent before is replaced.
    """
    plain = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "_", os.path.basename(name.replace("\\", "/"))).strip()[-150:]
    plain = name_kept_by_windows(plain, True) or ""
    if not plain:
        raise KnowledgeError("target_missing", "The file has no name.",
                             zh="文件没有名称。")
    folder = folder_of(collection_id) / "files"

    def fn(item: Collection) -> tuple[Collection, Source]:
        inside = os.path.normcase(str(folder)) + os.sep
        source = next((one for one in item.sources if one.kind == FILE and os.path.basename(one.target) == plain
                       and os.path.normcase(one.target).startswith(inside)), None)
        added = source is None
        if source is None:
            source_id = uuid.uuid4().hex[:12]
            source = Source(source_id, FILE, str(folder / source_id / plain), "", time.time())
        if added and len(item.sources) >= MOST_SOURCES:
            raise KnowledgeError("too_many", f"A collection has at most {MOST_SOURCES} sources. Add a folder instead.",
                             zh=f"一个知识库最多 {MOST_SOURCES} 个来源，请改为添加文件夹。")
        os.makedirs(os.path.dirname(source.target), exist_ok=True)
        replace_file(temporary, source.target)
        return replace(item, sources=(*item.sources, source)) if added else replace(item, updated_at=time.time()), source
    return _change(collection_id, fn)


def is_kept(collection_id: str, source: Source) -> bool:
    """Whether the collection itself holds the text of ``source``, so that taking it out deletes it."""
    inside = os.path.normcase(str(folder_of(collection_id) / "files")) + os.sep
    return source.kind == NOTE or source.kind == FILE and os.path.normcase(source.target).startswith(inside)


def set_source_title(collection_id: str, source_id: str, title: str) -> None:
    """The title a web page gives itself, noted when it is fetched."""
    def fn(item: Collection) -> tuple[Collection, None]:
        return replace(item, sources=tuple(
            replace(one, title=title) if one.id == source_id and one.title != title else one
            for one in item.sources)), None
    _change(collection_id, fn)


def remove_source(collection_id: str, source_id: str) -> tuple[Collection, Source]:
    """Take a source out. Files, folders and pages stay where they are; what the collection keeps itself, a note
    or a file sent from a browser, is deleted."""
    def fn(item: Collection) -> tuple[Collection, Source]:
        source = item.source(source_id)
        if source is None:
            raise KnowledgeError("source_not_found", "This source is not in the collection.",
                             zh="知识库中没有此来源。")
        return replace(item, sources=tuple(one for one in item.sources if one.id != source_id)), source
    collection, source = _change(collection_id, fn)
    for path in (note_path(collection_id, source_id), page_path(collection_id, source_id)):
        if path.exists():
            remove_file(path)
    if source.kind == FILE and is_kept(collection_id, source):
        remove_tree(folder_of(collection_id) / "files" / source_id)
    return collection, source


def viewer_paths() -> list[Path]:
    """The files and folders of the collections, for the file viewer: a link in a reply leads to them."""
    found = []
    for item in list_collections():
        found += [Path(source.target) for source in item.sources if source.kind in (FILE, FOLDER)]
        found += [folder_of(item.id) / name for name in ("notes", "pages")]
    return found


# -- removing and bringing back --------------------------------------------


def remove(collection_id: str) -> Collection:
    """Take the collection away. :func:`restore` brings it back for ``KEPT_DAYS``; its sources are not touched."""
    with _names_lock():
        _delete_old()
        return _save(replace(get(collection_id), removed_at=time.time()))


def removed() -> list[Collection]:
    """The collections that can be brought back, the last removed first."""
    since = time.time() - KEPT_DAYS * 86_400
    return sorted((item for item in _all_removed() if item.removed_at >= since), key=lambda item: item.removed_at, reverse=True)


def _all_removed() -> list[Collection]:
    found = [_read(collection_id) for collection_id in _ids()]
    return [item for item in found if item is not None and item.removed_at]


def _removed(name: str) -> Collection:
    wanted = " ".join((name or "").split())
    for item in removed():
        if wanted == item.id or wanted.casefold() == item.name.casefold():
            return item
    raise KnowledgeError("not_found", f"No removed knowledge collection is named {wanted!r}.",
                             zh=f"没有名为 {wanted!r} 的已移除知识库。")


def restore(name: str) -> Collection:
    """Bring back a removed collection, by its id or name. A name taken meanwhile gets a number."""
    with _names_lock():
        item = _removed(name)
        taken = {other.name.casefold() for other in list_collections()}
        named, number = item.name, 2
        while named.casefold() in taken:
            named, number = f"{item.name} ({number})", number + 1
        return _save(replace(item, name=named, removed_at=0.0))


def delete_removed(name: str) -> Collection:
    """Delete a removed collection for good, with its notes and the text kept of its web pages."""
    with _names_lock():
        item = _removed(name)
        _delete(item.id)
    changes.signal(TOPIC, item.id)
    return item


def _delete(collection_id: str) -> None:
    from openprogram.state.store.record.database import close_below
    folder = folder_of(collection_id)
    close_below(folder)
    remove_tree(folder)


def new_upload() -> tuple[int, Path]:
    """An open file for what a browser sends, beside the collections, so that it is renamed and not copied into one."""
    root().mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=_UPLOAD, suffix=".part", dir=root())
    return descriptor, Path(name)


def clean_up() -> None:
    """Delete the collections removed longer than ``KEPT_DAYS`` ago and what an interrupted upload left.

    Done when a collection is made or removed and after each update.
    """
    if any_collections():
        with _names_lock():
            _delete_old()


def _delete_old() -> None:
    now = time.time()
    with os.scandir(root()) as entries:
        for entry in entries:
            if entry.name.startswith(_UPLOAD) and now - entry.stat().st_mtime > 86_400:
                with suppress(OSError):
                    os.unlink(entry.path)
    for item in _all_removed():
        if item.removed_at < now - KEPT_DAYS * 86_400:
            try:
                _delete(item.id)
            except OSError:     # another process has the index open; the next removal tries again
                _log.debug("removed collection %s is not deleted yet", item.id, exc_info=True)


__all__ = [
    "Collection", "FILE", "FOLDER", "KEPT_DAYS", "KnowledgeError", "NOTE", "PAGE", "Source", "TOPIC", "add_kept_file", "add_note",
    "add_sources", "any_collections", "change_note", "clean_up", "create", "delete_removed", "find", "folder_of", "get", "is_kept", "list_collections", "new_upload",
    "note_path", "page_path", "read_note", "remove", "remove_source", "removed", "resolve_target", "restore", "root",
    "set_member", "set_source_title", "unreadable", "update", "viewer_paths", "write_page",
]
