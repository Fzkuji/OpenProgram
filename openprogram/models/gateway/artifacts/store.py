"""Artifacts: pages an agent publishes for the user, kept with every version.

After yetone/magpie ``internal/artifact/store.go`` (``PublishPage``,
``Get``, ``List``, ``Delete``, ``File``, ``CleanPath``, ``newID``,
``ValidID``, ``MaxPage``, ``MaxFile``, ``MaxVersion``, ``MaxFiles``),
``internal/artifact/caps.go`` (``ParseCapabilities``) and
``internal/artifact/db.go`` (``CheckPath``, ``Get``, ``Run``,
``matches``, ``compare``, ``merge``, ``Set``, ``Update``, ``Delete``,
``Batch``, ``Acquire``, ``checkBody``, ``maxDocBytes``, ``maxDocs``,
``Watch``, ``notify``), ``internal/artifact/caps.go`` (``FilesDir``),
``internal/artifact/comments.go`` (``ShellToken``) and ``store.go``
(``FileSHA``, ``FileConflict``, ``PageAgent``) (MIT License, Copyright
(c) yetone).

An artifact is a folder under ``<state>/artifacts/<id>/``: ``meta.json``
(its title, description and versions), ``v<n>/`` for each version (the
page as ``index.html`` and the files beside it by their published paths)
and ``db.json``, the documents its page keeps when it declares the ``db``
capability. An id is 128 random bits in lowercase base32, which is what
opens the page. A publish with an id makes a new version: the page and
files left out are kept from the one before, a file given as ``None`` is
removed, and one built on an older version than the newest is refused
(:class:`Conflict`).
"""
from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import os
import json
import re
import secrets
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Optional

from openprogram.host._platform.filesystem import remove_tree, replace_file

PAGE = "index.html"
MAX_PAGE = 16 << 20
MAX_FILE = 16 << 20
MAX_VERSION = 64 << 20
MAX_FILES = 255
MAX_TITLE, MAX_DESCRIPTION, MAX_LABEL = 200, 1000, 60
#: A document's most bytes and depth, and how many an artifact holds (magpie
#: ``maxDocBytes``, ``maxDocDepth``, ``maxDocs``).
MAX_DOC_BYTES = 256 << 10
MAX_DOC_DEPTH = 32
MAX_DOCS = 25000
#: The most writes of one batch and filters of one query.
MAX_BATCH = 500
MAX_WHERE = 10
#: The capabilities a page may declare (magpie ``capabilityNames``);
#: ``permissions`` is built in, never declared, and ``self`` is
#: ``artifact``'s former name.
CAPABILITIES = ("db", "user", "artifact", "self", "assets", "sample", "comments", "downloads", "tts", "dictation",
                "mcp", "files", "room")
#: The agent a version the page published itself is by (magpie ``PageAgent``).
PAGE_AGENT = "page"
#: A lease's shortest, longest and usual time, in seconds (magpie ``minLease``…).
LEASE_LEAST, LEASE_MOST, LEASE_USUAL = 1.0, 600.0, 30.0
_ID = re.compile(r"^[a-z2-7]{26}$")
_TITLE = re.compile(r"<title[^>]*>(.*?)</title\s*>", re.IGNORECASE | re.DOTALL)
_SEGMENT = re.compile(r"^[^/\x00-\x1f]{1,200}$")
_lock = threading.RLock()


class NotFound(Exception):
    """No such artifact, version or file."""


class Conflict(Exception):
    """The artifact has a newer version than the one the publish was built on."""


class Refused(Exception):
    """A publish or a write refused for what it holds or its size."""


class Quota(Refused):
    """A write past what the artifact's data may hold (``quota_exceeded``)."""


class FileConflict(Conflict):
    """A files publish whose ``ifMatch`` no longer held: ``paths`` are
    ``{path, expected, actual}``, ``newest`` the version they changed in."""

    def __init__(self, newest: int, paths: list[dict[str, Any]]) -> None:
        super().__init__(f"conflict: {', '.join(p['path'] for p in paths)} changed in version {newest}")
        self.newest = newest
        self.paths = paths


def root() -> Path:
    from openprogram.state.paths import get_state_dir
    return Path(get_state_dir()) / "artifacts"


def valid_id(ident: str) -> bool:
    return bool(_ID.match(ident or ""))


def new_id() -> str:
    """128 random bits in lowercase base32 (magpie ``newID``)."""
    return base64.b32encode(secrets.token_bytes(16)).decode().rstrip("=").lower()


def _folder(ident: str) -> Path:
    if not valid_id(ident):
        raise NotFound(f"{ident!r} isn't an artifact's id")
    return root() / ident


def clean_path(name: str) -> str:
    """A published path, relative and inside the artifact (magpie ``CleanPath``)."""
    raw = str(name or "").strip().replace("\\", "/")
    if not raw or raw.startswith("/") or ":" in raw.split("/", 1)[0]:
        raise Refused(f"{name!r} isn't a relative path")
    parts = [p for p in PurePosixPath(raw).parts if p != "."]
    if not parts or any(p == ".." or not _SEGMENT.match(p) for p in parts):
        raise Refused(f"{name!r} isn't a path inside the artifact")
    out = "/".join(parts)
    if out == PAGE or out.startswith("_api/") or out == "_api":
        raise Refused(f"{out} is the artifact's own; give the page as the page")
    return out


@dataclass
class Version:
    n: int
    at: float
    label: str = ""
    agent: str = ""
    cwd: str = ""
    files: list[str] = field(default_factory=list)
    size: int = 0
    capabilities: Optional[dict[str, Any]] = None
    #: the folder the ``files`` capability reads, settled when it was published
    files_dir: str = ""


@dataclass
class Artifact:
    id: str
    title: str
    description: str = ""
    created: float = 0.0
    updated: float = 0.0
    versions: list[Version] = field(default_factory=list)

    def latest(self) -> Version:
        return self.versions[-1]

    def version(self, n: int) -> Optional[Version]:
        if n == 0:
            return self.latest()
        return next((v for v in self.versions if v.n == n), None)


def _read(ident: str) -> Artifact:
    try:
        raw = json.loads((_folder(ident) / "meta.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise NotFound(f"no artifact {ident}") from None
    return Artifact(id=raw["id"], title=raw.get("title") or "", description=raw.get("description") or "",
                    created=float(raw.get("created") or 0), updated=float(raw.get("updated") or 0),
                    versions=[Version(**{k: x for k, x in v.items() if k in _VERSION_FIELDS})
                              for v in raw.get("versions") or []])


_VERSION_FIELDS = frozenset(Version.__dataclass_fields__)


def _write(a: Artifact) -> None:
    folder = _folder(a.id)
    folder.mkdir(parents=True, exist_ok=True)
    body = {"id": a.id, "title": a.title, "description": a.description, "created": a.created, "updated": a.updated,
            "versions": [v.__dict__ for v in a.versions]}
    tmp = folder / ".meta.json.tmp"
    tmp.write_text(json.dumps(body, ensure_ascii=False, indent=1), encoding="utf-8")
    replace_file(tmp, folder / "meta.json")


def get(ident: str) -> Artifact:
    with _lock:
        return _read(ident)


def all_artifacts() -> list[Artifact]:
    """Every artifact, the most recently updated first."""
    out = []
    base = root()
    if not base.is_dir():
        return out
    for folder in base.iterdir():
        if valid_id(folder.name) and (folder / "meta.json").is_file():
            try:
                out.append(_read(folder.name))
            except (OSError, ValueError, KeyError, TypeError):
                continue
    return sorted(out, key=lambda a: a.updated, reverse=True)


def delete(ident: str) -> Artifact:
    with _lock:
        a = _read(ident)
        remove_tree(_folder(ident), ignore_errors=True)
    tell(ident, {})
    return a


def _one_line(text: str, most: int) -> str:
    return " ".join(str(text or "").split())[:most]


def title_of(page: bytes) -> str:
    found = _TITLE.search(page.decode("utf-8", "replace"))
    return _one_line(re.sub(r"<[^>]+>", "", found.group(1)), MAX_TITLE) if found else ""


def parse_capabilities(raw: Any) -> Optional[dict[str, Any]]:
    """The capabilities a publish declares: ``None`` left out (an update keeps
    the version before's), ``{}`` cleared (magpie ``ParseCapabilities``)."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise Refused("capabilities is an object, e.g. {\"db\": {}, \"user\": {}}")
    out: dict[str, Any] = {}
    for name in sorted(raw):
        if name == "permissions":
            raise Refused("permissions is built in: call it on the page, never declare it")
        if name not in CAPABILITIES:
            raise Refused(f"{name!r} isn't a capability; they are {', '.join(sorted(CAPABILITIES))}")
        value = raw[name]
        # downloads is declared as true; the rest as an object
        value = {} if value is None or value is True else value
        if not isinstance(value, dict):
            raise Refused(f"capability {name} is declared as an object, e.g. {{\"{name}\": {{}}}}")
        out[name] = value
    manifest = out.get("mcp")
    if manifest is not None:
        servers = manifest.get("servers")
        if not isinstance(servers, list) or not all(
                isinstance(e, dict) and isinstance(e.get("server"), str) and e["server"]
                and isinstance(e.get("tools"), list) and all(isinstance(t, str) and t for t in e["tools"])
                for e in servers):
            raise Refused('capability mcp: {"servers": [{"server": "<name>", "tools": ["<tool>", ...]}]}')
    return out


def files_dir(capabilities: Optional[dict[str, Any]], cwd: str) -> str:
    """The folder a version's ``files`` reads: the declared ``project``, else
    the folder it was published from; ``""`` without ``files``. Never a
    disk's root, the home folder or one that holds it (magpie ``FilesDir``)."""
    if not capabilities or "files" not in capabilities:
        return ""
    decl = capabilities.get("files")
    project = decl.get("project") if isinstance(decl, dict) else None
    if project is not None and not isinstance(project, str):
        raise Refused('files is {} or {"project": "<absolute folder>"}')
    folder = project if project and os.path.isabs(project) else cwd
    if not folder or not os.path.isabs(folder):
        raise Refused('files reads the folder the agent works in, and OpenProgram wasn\'t told yours: declare '
                      '{"files": {"project": "<absolute folder>"}}')
    folder = os.path.normpath(folder)
    if not os.path.isdir(folder):
        raise Refused(f"{folder} isn't a folder on this computer")
    if _too_wide(folder):
        raise Refused(f"files reads one project's folder, not {folder}: name the project's own folder")
    return folder


def _too_wide(folder: str) -> bool:
    """A disk's root, the home folder or one holding it: more than one
    project's files (magpie ``filesTooWide``)."""
    home = os.path.expanduser("~")
    if not home or home == "~":
        return True
    at = os.path.normpath(home)
    while True:
        try:
            if os.path.samefile(folder, at):
                return True
        except OSError:
            pass
        up = os.path.dirname(at)
        if up == at:
            return False
        at = up


def file_sha(ident: str, n: int, name: str) -> Optional[str]:
    """The sha256 of version ``n``'s (0: the newest) file ``name`` (the page
    for ``""`` or :data:`PAGE`), ``None`` when it has none (magpie ``FileSHA``)."""
    try:
        where, _ = file(ident, n, name)
        body = where.read_bytes()
    except (NotFound, FileNotFoundError):
        return None
    return hashlib.sha256(body).hexdigest()


def publish(*, ident: str = "", page: Optional[bytes] = None, files: Optional[dict[str, Optional[bytes]]] = None,
            title: str = "", description: str = "", label: str = "", agent: str = "", cwd: str = "", base: int = 0,
            capabilities: Optional[dict[str, Any]] = None,
            if_match: Optional[dict[str, Optional[str]]] = None) -> Artifact:
    """Writes a new artifact, or a new version of one (magpie ``PublishPage``).
    ``if_match`` holds files to the sha256 the publisher last read (``None``:
    not there), else :class:`FileConflict`."""
    if not ident and page is None:
        raise Refused("a new artifact needs its page")
    if page is not None:
        if len(page) > MAX_PAGE:
            raise Refused(f"the page is {len(page)} bytes; the most is {MAX_PAGE}")
        try:
            page.decode("utf-8")
        except UnicodeDecodeError:
            raise Refused("the page isn't UTF-8 text") from None
    given: dict[str, bytes] = {}
    removed: set[str] = set()
    for name, body in (files or {}).items():
        path = clean_path(name)
        if body is None:
            removed.add(path)
        elif len(body) > MAX_FILE:
            raise Refused(f"{path} is {len(body)} bytes; the most a file may be is {MAX_FILE}")
        else:
            given[path] = body
    with _lock:
        now = time.time()
        prev: Optional[Version] = None
        if ident:
            a = _read(ident)
            prev = a.latest()
            if base > 0 and base != prev.n:
                raise Conflict(f"the artifact has a newer version than the one read: version {prev.n} is the newest, "
                               f"and the publish was built on {base}")
            bad = []
            for name in sorted(if_match or {}):
                want, sha = (if_match or {})[name], file_sha(ident, prev.n, name)
                if sha != want:
                    bad.append({"path": name, "expected": want, "actual": sha})
            if bad:
                raise FileConflict(prev.n, bad)
        else:
            a = Artifact(id=new_id(), title="", created=now)
        n = prev.n + 1 if prev else 1
        caps = capabilities if capabilities is not None else (prev.capabilities if prev else None)
        where = cwd or (prev.cwd if prev else "")
        folder_read = files_dir(caps, where)
        keep = [f for f in (prev.files if prev else []) if f not in given and f not in removed]
        names = sorted(set(keep) | set(given))
        if len(names) > MAX_FILES:
            raise Refused(f"a version holds at most {MAX_FILES} files besides its page, and this one would hold "
                          f"{len(names)}")
        for before, after in zip(names, names[1:]):
            if after.startswith(before + "/"):
                raise Refused(f"{before} is a file, so {after} can't be inside it")
        folder = _folder(a.id)
        tmp = folder / f".v{n}-{secrets.token_hex(4)}"
        tmp.mkdir(parents=True)
        try:
            size = 0
            old = folder / f"v{prev.n}" if prev else None
            if page is None:
                shutil.copyfile(old / PAGE, tmp / PAGE)
            else:
                (tmp / PAGE).write_bytes(page)
            size += (tmp / PAGE).stat().st_size
            for name in names:
                target = tmp / name
                target.parent.mkdir(parents=True, exist_ok=True)
                if name in given:
                    target.write_bytes(given[name])
                else:
                    shutil.copyfile(old / name, target)
                size += target.stat().st_size
            if size > MAX_VERSION:
                raise Refused(f"the version is {size} bytes; the most is {MAX_VERSION}")
            replace_file(tmp, folder / f"v{n}")
        except BaseException:
            remove_tree(tmp, ignore_errors=True)
            raise
        a.versions.append(Version(n=n, at=now, label=_one_line(label, MAX_LABEL), agent=agent,
                                  cwd=where, files=names, size=size,
                                  capabilities=caps or None, files_dir=folder_read))
        named = title_of(page) if page is not None else ""
        a.title = named or _one_line(title, MAX_TITLE) or a.title or "Untitled"
        if description:
            a.description = _one_line(description, MAX_DESCRIPTION)
        a.updated = now
        _write(a)
    tell(a.id, {"version": n})
    return a


def file(ident: str, n: int, name: str) -> tuple[Path, Artifact]:
    """Where a version's page (``name`` empty) or file is (magpie ``File``)."""
    a = get(ident)
    v = a.version(n)
    if v is None:
        raise NotFound(f"artifact {ident} has versions 1 to {a.latest().n}, not {n}")
    if not name or name == PAGE:
        return _folder(ident) / f"v{v.n}" / PAGE, a
    try:
        path = clean_path(name)
    except Refused:
        raise NotFound(f"{name} isn't one of its files") from None
    if path not in v.files:
        raise NotFound(f"{name} isn't one of its files")
    return _folder(ident) / f"v{v.n}" / path, a


# The page's documents (magpie db.go)

def check_path(path: str, doc: bool) -> list[str]:
    """A document's path (an even number of segments) or a collection's (odd)."""
    parts = [p for p in str(path or "").strip().strip("/").split("/")]
    if not parts or any(not p or p in (".", "..") or len(p) > 200 for p in parts):
        raise Refused(f"{path!r} isn't a path: segments of a collection and a document, apart by /")
    if doc and len(parts) % 2:
        raise Refused(f"{path} is a collection; a document's path has an even number of segments")
    if not doc and not len(parts) % 2:
        raise Refused(f"{path} is a document; a collection's path has an odd number of segments")
    return parts


def _db_path(ident: str) -> Path:
    return _folder(ident) / "db.json"


def _db(ident: str) -> dict[str, Any]:
    get(ident)
    try:
        return json.loads(_db_path(ident).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def _save_db(ident: str, docs: dict[str, Any]) -> None:
    tmp = _folder(ident) / ".db.json.tmp"
    tmp.write_text(json.dumps(docs, ensure_ascii=False), encoding="utf-8")
    replace_file(tmp, _db_path(ident))


def _depth(value: Any) -> int:
    if isinstance(value, dict):
        return 1 + max((_depth(v) for v in value.values()), default=0)
    if isinstance(value, list):
        return 1 + max((_depth(v) for v in value), default=0)
    return 0


def _check_body(data: Any) -> None:
    if not isinstance(data, dict):
        raise Refused("a document's body is a JSON object")
    if _depth(data) > MAX_DOC_DEPTH:
        raise Refused(f"a document is at most {MAX_DOC_DEPTH} levels deep")
    size = len(json.dumps(data, ensure_ascii=False).encode())
    if size > MAX_DOC_BYTES:
        raise Refused(f"the document is {size} bytes; the most is {MAX_DOC_BYTES} (256 KiB)")


def merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Nested objects merge, anything else is replaced (magpie ``merge``)."""
    out = copy.deepcopy(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def stats(ident: str) -> tuple[int, int]:
    """How many documents the artifact keeps, and their bytes."""
    try:
        docs = _db(ident)
    except NotFound:
        return 0, 0
    return len(docs), len(json.dumps(docs).encode()) if docs else 0


def doc(ident: str, path: str) -> Optional[dict[str, Any]]:
    """The document at ``path``: ``{path, data, version, updated}``, ``None`` for none."""
    check_path(path, True)
    key = path.strip("/")
    found = _db(ident).get(key)
    return _doc_out(key, found) if found else None


def _doc_out(key: str, body: dict[str, Any]) -> dict[str, Any]:
    """A document as the page reads it (magpie ``Doc``): its lease is the store's."""
    return {"path": key, "id": key.rsplit("/", 1)[-1], "data": body.get("data"), "version": body.get("version"),
            "updated": body.get("updated")}


def collections(ident: str, path: str = "") -> list[str]:
    """The collections at the top, or under the document at ``path``."""
    docs = _db(ident)
    depth = len(check_path(path, True)) if path else 0
    prefix = path.strip("/") + "/" if path else ""
    out = set()
    for key in docs:
        if key.startswith(prefix):
            parts = key.split("/")
            if len(parts) > depth + 1:
                out.add(parts[depth])
    return sorted(out)


_OPS = {"==", "!=", "<", "<=", ">", ">=", "in", "not-in", "array-contains"}


def _compare(a: Any, b: Any) -> int:
    rank = lambda v: (0 if v is None else 1 if isinstance(v, bool) else 2 if isinstance(v, (int, float))  # noqa: E731
                      else 3 if isinstance(v, str) else 4)
    if rank(a) != rank(b):
        return rank(a) - rank(b)
    if a == b:
        return 0
    try:
        return -1 if a < b else 1
    except TypeError:
        return 0


def _value(data: dict[str, Any], field_path: str) -> Any:
    value: Any = data
    for part in field_path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def _test(v: Any, op: str, want: Any) -> bool:
    """Whether a field's value ``v`` passes one filter (magpie ``matches``)."""
    if op == "==":
        return v == want
    if op == "!=":
        return v != want
    if op in ("in", "not-in"):
        return isinstance(want, list) and (v in want) == (op == "in")
    if op == "array-contains":
        return isinstance(v, list) and want in v
    if v is None:
        return False
    order = _compare(v, want)
    return {"<": order < 0, "<=": order <= 0, ">": order > 0, ">=": order >= 0}[op]


def _matches(data: dict[str, Any], where: list[dict[str, Any]]) -> bool:
    return all(_test(_value(data, str(f.get("field") or "")), f.get("op"), f.get("value")) for f in where)


def query(ident: str, path: str, *, where: Optional[list[dict[str, Any]]] = None, order_by: str = "",
          desc: bool = False, limit: int = 0) -> list[dict[str, Any]]:
    """The documents of the collection at ``path`` (magpie ``Run``)."""
    depth = len(check_path(path, False))
    where = list(where or [])
    if len(where) > MAX_WHERE:
        raise Refused(f"a query takes at most {MAX_WHERE} filters")
    for f in where:
        if not isinstance(f, dict) or not f.get("field") or f.get("op") not in _OPS:
            raise Refused("each filter is {field, op, value}, op one of " + " ".join(sorted(_OPS)))
    prefix = path.strip("/") + "/"
    out = [_doc_out(key, body) for key, body in _db(ident).items()
           if key.startswith(prefix) and len(key.split("/")) == depth + 1
           and _matches(body.get("data") or {}, where)]
    if order_by:
        from functools import cmp_to_key
        out.sort(key=cmp_to_key(lambda a, b: _compare(_value(a.get("data") or {}, order_by),
                                                      _value(b.get("data") or {}, order_by))), reverse=desc)
    else:
        out.sort(key=lambda d: d["id"], reverse=desc)
    return out[:limit] if limit > 0 else out


def batch(ident: str, ops: list[dict[str, Any]]) -> list[str]:
    """Writes ``ops`` together or not at all: each ``{op: set|update|delete,
    path, data}`` (magpie ``Batch``). The paths written."""
    if len(ops) > MAX_BATCH:
        raise Refused(f"a batch is at most {MAX_BATCH} writes")
    with _lock:
        docs = _db(ident)
        now = time.time()
        written = []
        for op in ops:
            kind, path = op.get("op"), str(op.get("path") or "")
            check_path(path, True)
            key = path.strip("/")
            if kind == "delete":
                docs.pop(key, None)
            elif kind in ("set", "update"):
                data = op.get("data")
                _check_body(data)
                old = docs.get(key)
                if kind == "update":
                    if old is None:
                        raise Refused(f"update needs {key} to exist; set makes it")
                    data = merge(old.get("data") or {}, data)
                    _check_body(data)
                if old is None and len(docs) >= MAX_DOCS:
                    raise Quota(f"the artifact's data holds {len(docs)} documents, the most it may")
                docs[key] = {**(old or {}), "data": data, "version": int((old or {}).get("version") or 0) + 1,
                             "updated": now}
            else:
                raise Refused(f"{kind!r} isn't set, update or delete")
            written.append(key)
        _save_db(ident, docs)
    tell(ident, {"paths": written})
    return written


def acquire(ident: str, path: str, holder: str, ttl: float, data: Optional[dict[str, Any]]) -> dict[str, Any]:
    """A short lease on the document at ``path`` for ``holder`` when no one
    else holds it, merging ``data`` into it then (magpie ``Acquire``):
    ``{acquired, version, expiresAt, holder}``, ``expiresAt`` in ms."""
    check_path(path, True)
    if not holder or len(holder.encode()) > 200:
        raise Refused("acquire names its holder, at most 200 bytes")
    ttl = min(max(ttl if ttl > 0 else LEASE_USUAL, LEASE_LEAST), LEASE_MOST)
    key = path.strip("/")
    with _lock:
        docs = _db(ident)
        now = time.time()
        old = docs.get(key)
        held = (old or {}).get("lease") or {}
        if held.get("holder") and held["holder"] != holder and float(held.get("until") or 0) > now:
            return {"acquired": False, "expiresAt": int(float(held["until"]) * 1000)}
        body = merge((old or {}).get("data") or {}, data or {})
        _check_body(body)
        if old is None and len(docs) >= MAX_DOCS:
            raise Quota(f"the artifact's data holds {len(docs)} documents, the most it may")
        until = now + ttl
        version = int((old or {}).get("version") or 0) + 1
        docs[key] = {"data": body, "version": version, "updated": now, "lease": {"holder": holder, "until": until}}
        _save_db(ident, docs)
    tell(ident, {"paths": [key]})
    return {"acquired": True, "version": version, "expiresAt": int(until * 1000), "holder": holder}


def db_stamp(ident: str) -> int:
    """When the artifact's documents last changed (0 for none), for a page
    watching them to read them again."""
    try:
        return _db_path(ident).stat().st_mtime_ns
    except (OSError, NotFound):
        return 0


# What opens a page's store (magpie runtime.go ``pageSecret``, ``PageToken``,
# ``viewerID``)

def _secret() -> bytes:
    """This computer's key for the pages' tokens, made the first time."""
    import os
    path = root() / ".secret"
    with _lock:
        try:
            key = path.read_bytes()
            if len(key) >= 32:
                return key
        except OSError:
            pass
        path.parent.mkdir(parents=True, exist_ok=True)
        key = secrets.token_bytes(32)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as out:
            out.write(key)
        return key


def _mac(what: str) -> str:
    import hashlib
    import hmac
    return hmac.new(_secret(), what.encode(), hashlib.sha256).hexdigest()


def page_token(ident: str) -> str:
    """The token artifact ``ident``'s own page calls its store with: in the
    page served to a browser's navigation alone, never in one a script fetches."""
    return _mac("artifact-page:" + ident)[:40]


def page_token_ok(ident: str, token: str) -> bool:
    import hmac
    return bool(token) and valid_id(ident) and hmac.compare_digest(page_token(ident), str(token))


def shell_token(ident: str) -> str:
    """The token of the viewer's shell that frames artifact ``ident``'s page
    in a tab (magpie ``ShellToken``): in the shell alone, out of the page's
    reach; it opens the comments, speech, MCP and files calls."""
    return _mac("artifact-shell\x00" + ident)


def shell_token_ok(ident: str, token: str) -> bool:
    import hmac
    return bool(token) and valid_id(ident) and hmac.compare_digest(shell_token(ident), str(token))


# What changed, told to the pages and shells watching (magpie ``Watch``)

_watchers: dict[str, set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]]] = {}
_watch_lock = threading.Lock()


def watch(ident: str) -> tuple[asyncio.Queue, Any]:
    """A queue of artifact ``ident``'s changes for the running event loop:
    ``{"paths": [...]}`` (documents written), ``{"version": n}`` (a new
    version), ``{"comments": True}``, ``{}`` (anything, or gone); and the
    function that stops it."""
    loop, queue = asyncio.get_running_loop(), asyncio.Queue(maxsize=256)
    entry = (loop, queue)
    with _watch_lock:
        _watchers.setdefault(ident, set()).add(entry)

    def stop() -> None:
        with _watch_lock:
            found = _watchers.get(ident)
            if found is not None:
                found.discard(entry)
                if not found:
                    _watchers.pop(ident, None)
    return queue, stop


def _put(queue: asyncio.Queue, change: dict[str, Any]) -> None:
    try:
        queue.put_nowait(change)
    except asyncio.QueueFull:
        pass  # a watcher this far behind reads everything again on its poll


def tell(ident: str, change: dict[str, Any]) -> None:
    """Tells everyone watching artifact ``ident`` of ``change`` (magpie ``tell``)."""
    with _watch_lock:
        entries = list(_watchers.get(ident) or ())
    for loop, queue in entries:
        try:
            loop.call_soon_threadsafe(_put, queue, dict(change))
        except RuntimeError:
            continue  # its loop closed


def viewer_id() -> str:
    """The user's id on every artifact here: the page's ``user.id()``."""
    return "u_" + _mac("artifact-viewer")[:24]


__all__ = ["Artifact", "CAPABILITIES", "Conflict", "FileConflict", "LEASE_LEAST", "LEASE_MOST", "LEASE_USUAL",
           "NotFound", "PAGE", "PAGE_AGENT", "Quota", "Refused", "Version", "acquire", "all_artifacts",
           "batch", "check_path", "clean_path", "collections", "db_stamp", "delete", "doc", "file", "file_sha",
           "files_dir", "get", "merge", "new_id", "page_token", "page_token_ok", "parse_capabilities", "publish",
           "query", "root", "shell_token", "shell_token_ok", "stats", "tell", "title_of", "valid_id", "viewer_id",
           "watch"]
