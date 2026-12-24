"""The copy a link serves, made when the link is made and again when the owner updates it.

A conversation is one page (``export.shared_page``) with the files its messages
name beside it, when the owner chose files: those the conversation keeps, and
those of the project that are neither hidden nor named like a secret. A page is
its files as they lie in the project. Known secrets are removed from every text on the way: what has a
secret's format, what a text names as one, the values the user added to their
own list, and the keys OpenProgram itself holds for providers.
"""
from __future__ import annotations

import codecs
import html
import logging
import os
import re
import shutil
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import quote

from openprogram.host._platform.filesystem import renamed_by_windows
from openprogram.operations.sharing import pages, records
from openprogram.operations.sharing.records import CONVERSATION, Share, ShareError
from openprogram.state.secrets.removal import (
    PLACEHOLDER, active_secret_redaction_scope, found_removed, is_secret_field_name, remove_active_secrets)

_log = logging.getLogger(__name__)

#: One file of a conversation above this, or files above the total, are named and not copied.
MAX_FILE_BYTES = 100 * 1024 * 1024
MAX_TOTAL_BYTES = 500 * 1024 * 1024
#: A text of a conversation above this is not copied: every text is searched for secrets, in memory.
MAX_TEXT_BYTES = 32 * 1024 * 1024
_TEXT = frozenset(
    ".bat .c .cfg .cjs .conf .cpp .cs .css .csv .go .h .htm .html .ini .ipynb .java .js .json .jsonl .jsx .kt .log .lua "
    ".map .md .mjs .php .ps1 .py .r .rb .rs .rst .sh .sql .srt .svg .swift .tex .toml .ts .tsv .tsx .txt .vue .xml "
    ".yaml .yml".split())

#: What a copy says of itself; the rest of a link is the owner's choices and its visitors.
_OF_THE_COPY = ("title", "copy", "entry", "copied_at", "size", "files", "names", "secrets_removed", "left_out", "missing", "messages")
_updating = threading.Lock()

#: A shared page runs without an origin of its own, where a browser refuses it storage. It gets one that
#: lasts until the page is closed, so a page that keeps something there works.
_STORAGE = """<script>(()=>{for(const n of["localStorage","sessionStorage"]){try{window[n].length}catch{
const m=new Map(),s={getItem:k=>m.has(String(k))?m.get(String(k)):null,setItem(k,v){m.set(String(k),String(v))},
removeItem(k){m.delete(String(k))},clear(){m.clear()},key:i=>[...m.keys()][i]??null,get length(){return m.size}};
Object.defineProperty(window,n,{configurable:true,value:new Proxy(s,{get:(t,k)=>k in t?t[k]:m.get(k),
set:(t,k,v)=>(m.set(String(k),String(v)),true),deleteProperty:(t,k)=>(m.delete(k),true),
has:(t,k)=>k in t||m.has(k),ownKeys:()=>[...m.keys()],
getOwnPropertyDescriptor:(t,k)=>m.has(k)?{value:m.get(k),writable:true,enumerable:true,configurable:true}:undefined})})}}})()</script>"""


def _strings(value: Any, name: str = "") -> Iterator[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _strings(item, str(key))
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item, name)
    elif isinstance(value, str) and len(value) >= 12 and is_secret_field_name(name):
        yield value


def _held_keys() -> set[str]:
    """The keys and tokens this OpenProgram has for providers, and those of its environment."""
    held = set(_strings(dict(os.environ)))
    try:
        from openprogram.models.auth.store import get_store

        for pool in get_store().list_pools():
            for credential in pool.credentials:
                held.update(_strings(getattr(credential.payload, "__dict__", None) or {}))
    except Exception:  # noqa: BLE001 — formats and names still find a key
        _log.warning("the keys kept for providers could not be read; a shared copy is cleaned without them", exc_info=True)
    return held


def _clean(text: str) -> tuple[str, int]:
    """``text`` without secrets, and how many were in it."""
    before = text.count(PLACEHOLDER)
    text = found_removed(remove_active_secrets(text))
    return text, text.count(PLACEHOLDER) - before


def _is_text(path: Path) -> bool:
    if path.suffix.lower() in _TEXT:
        return True
    with path.open("rb") as handle:
        start = handle.read(65536)
    if start.startswith(pages.UTF16_MARKS):
        return True
    try:
        # What the last bytes begin may go on after them.
        codecs.getincrementaldecoder("utf-8")().decode(start)
    except UnicodeDecodeError:
        return False
    return b"\0" not in start


class _Files:
    """The files a conversation's messages name, copied once each under ``files/<n>/<name>``."""

    def __init__(self, share: Share, folder: Path) -> None:
        from openprogram.operations.sharing.conversation_files import ConversationFiles

        self._share, self._folder = share, folder
        self._files = ConversationFiles(str(share.source.get("session_id") or ""))
        self._known: dict[Path, str] = {}

    def address(self, path: str, name: str = "") -> str:
        """Where the page finds the file, or ``""`` when it has none: the page names it then.
        ``name`` is what an attachment is called; the conversation keeps it under another one."""
        try:
            target = self._files.find(path)
            if target is None:
                return ""
            if target not in self._known:
                self._known[target] = self._copy(target, _plain_name(name or target.name))
            return self._known[target]
        except (OSError, ValueError):
            return ""

    def _copy(self, path: Path, name: str) -> str:
        share, size = self._share, path.stat().st_size
        if not self._files.admitted(path, name):
            share.left_out += 1
            return ""
        text = _is_text(path)
        if size > (MAX_TEXT_BYTES if text else MAX_FILE_BYTES) or share.size + size > MAX_TOTAL_BYTES:
            share.left_out += 1
            return ""
        number = len(self._known) + 1
        target = self._folder / "files" / str(number) / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if text:
            written, encoding = pages.read_text(path)
            cleaned, removed = _clean(written)
            share.secrets_removed += removed
            target.write_bytes(cleaned.encode(encoding, "replace"))
        else:
            shutil.copyfile(path, target)
        share.files += 1
        share.size += size
        share.names.append(name)
        return f"files/{number}/{quote(name)}"


def _plain_name(name: str) -> str:
    """A file's name as every system can store it."""
    stem, suffix = os.path.splitext(re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).rstrip(". "))
    plain = f"{stem[:80]}{suffix[:20]}"
    return plain if plain and renamed_by_windows(plain) is None else f"file{suffix[:20]}"


def _conversation(share: Share, folder: Path) -> None:
    from openprogram.state.store.current import current_store
    from openprogram.state.store.session.reading.export import shared_page

    source, store = share.source, current_store()
    session = store.get_session(source["session_id"])
    if session is None:
        raise ShareError("no_conversation", "This conversation is not kept on this computer.", 404)
    if session.get("private"):
        raise ShareError("private", "A private chat is not shared.", 409)
    head = source.get("head_id") or None
    if head and not any(message.get("id") == head for message in store.get_messages(source["session_id"])):
        raise ShareError("no_message", "That message is not in the conversation any more.", 404)
    files = _Files(share, folder) if source.get("files") else None
    title, page, turns = shared_page(
        source["session_id"], head_id=head, tools=bool(source.get("tools")), thinking=bool(source.get("thinking")),
        file_address=files.address if files else None, language=str(source.get("language") or "en"), store=store)
    if not turns:
        raise ShareError("empty", "This conversation has no messages to share yet.", 409)
    (folder / "index.html").write_text(page, encoding="utf-8")
    share.title, share.entry = title, "index.html"
    share.messages = len(turns)
    share.secrets_removed += page.count(PLACEHOLDER)


def _page(share: Share, folder: Path) -> None:
    from openprogram.state.attachments import kept_file

    source = share.source
    page = Path(source["path"]).resolve()
    # An HTML file that was attached lies among the conversation's other files, under a name made of its content.
    attached = kept_file(page, source.get("session_id")) is not None
    found = pages.find(page, Path(source["root"]), whole_folder=bool(source.get("folder")) and not attached, alone=attached)
    copied = set(found.files)
    for path in found.files:
        target = folder / path.relative_to(found.base)
        target.parent.mkdir(parents=True, exist_ok=True)
        size = path.stat().st_size
        if _is_text(path):
            written, encoding = pages.read_text(path)
            text, removed = _clean(written)
            share.secrets_removed += removed
            text = pages.rooted_names(text, path, page, copied)
            if path.suffix.lower() in pages.PAGE_TYPES:
                text = _with_storage(text)
            target.write_bytes(text.encode(encoding, "replace"))
        else:
            shutil.copyfile(path, target)
        share.files += 1
        share.size += size
        share.names.append(target.relative_to(folder).as_posix())
    share.entry = page.relative_to(found.base).as_posix()
    share.missing = found.missing[:20]
    # What names the page: its file, and the folder of an index page. An attached one names itself.
    if attached:
        said = re.search(r"(?is)<title[^>]*>(.*?)</title>", pages.read_text(page)[0])
        share.title = share.title or _clean(" ".join(html.unescape(said[1]).split())[:200] if said else "")[0]
    share.title = share.title or (page.parent.name if page.stem.lower() == "index" else "" if attached else page.stem)


def _with_storage(text: str) -> str:
    """The storage script before the page's own first script, after what decides how the page is read."""
    at = re.search(r"(?i)<head[^>]*>", text) or re.search(r"(?i)<html[^>]*>", text) or re.search(r"(?i)<!doctype[^>]*>", text)
    end = at.end() if at else 0
    return text[:end] + _STORAGE + text[end:]


def make(share: Share) -> Share:
    """Make the copy of ``share`` and point it there. ``share`` is one nobody else has yet; when this fails,
    nothing of the copy is left and the one before stays."""
    from openprogram.host._platform.filesystem import remove_tree
    from openprogram.state.files.private import _make_private_dirs

    name = f"{time.time_ns():x}"
    own = records.folder() / share.id
    folder = own / name
    share.size = share.files = share.secrets_removed = share.left_out = share.messages = 0
    share.missing, share.names = [], []
    _make_private_dirs(folder)
    try:
        with active_secret_redaction_scope(_held_keys()):
            (_conversation if share.kind == CONVERSATION else _page)(share, folder)
    except BaseException as exc:
        remove_tree(folder if share.copy else own, ignore_errors=True)
        if isinstance(exc, OSError):
            raise ShareError("copy_failed", f"The copy could not be made: {exc.strerror or exc}", 507) from exc
        raise
    del share.names[records.MAX_NAMES:]
    share.copy, share.copied_at = name, time.time()
    return share


def create(share: Share) -> Share:
    """Make the copy of a new link and keep the link."""
    with records.making(share.id):
        return records.keep(make(share))


def update(share_id: str) -> None:
    """Make the copy of a link again. Visitors read the one before until the new one is whole."""
    from openprogram.host._platform.filesystem import remove_tree

    with _updating, records.making(share_id):
        fresh = make(replace(records.get(share_id)))

        def take(share: Share) -> None:
            for name in _OF_THE_COPY:
                setattr(share, name, getattr(fresh, name))

        try:
            records.change(share_id, take)
        except ShareError:
            remove_tree(records.folder() / share_id, ignore_errors=True)  # the link ended meanwhile
            raise
        for old in (records.folder() / share_id).iterdir():
            if old.name != fresh.copy:
                remove_tree(old, ignore_errors=True)


__all__ = ["create", "make", "update"]
