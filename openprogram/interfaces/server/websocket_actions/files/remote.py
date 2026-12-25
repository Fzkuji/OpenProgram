"""Project files on a machine that keeps its own files (an SSH host), through its shell.

A project is a folder on one machine. When that machine's shell keeps
files there (``Shell.remote_files`` in ``host.backend``), the Files panel reads and changes the
folder on the machine: every operation here is one shell command through
the machine's backend (``host.machines.remote.RemoteFS``), never a look at
this computer's disk. The same answers come back as for a local folder, so
the panel does not tell the two apart.

Paths stay inside the project folder: a relative path is checked before it
is joined to the folder (no absolute path, no ``..``, no NUL).
"""
from __future__ import annotations

import hashlib
import posixpath
import shlex
import time
from collections.abc import AsyncIterator, Iterator
from typing import Optional

from openprogram.host.machines.remote import ChangedThere, Incoming, Outgoing
from openprogram.state.files.text_encoding import UndecodableText, UnwritableText, decoded, file_text, wide_encoding

from . import shared as _shared
from .reasons import OUTSIDE, Refusal, failed


class Remote:
    """One remote project's folder and the machine it is on."""

    def __init__(self, project, fs) -> None:
        self.project = project
        self.fs = fs
        self.root = project.path.rstrip("/") or "/"

    def full(self, relative: str) -> str:
        return self.root if not relative else f"{self.root.rstrip('/')}/{relative}"

    def shell(self, command: str, timeout: float = 60.0) -> tuple[int, str, str]:
        return self.fs.shell(command, timeout=timeout)


def target(project_id: object) -> Optional[Remote]:
    """The remote project for ``project_id``, or None when its folder is on this computer's disk.

    A project whose machine was removed or switched off still answers here:
    every operation on it then reports why, and nothing touches this computer.
    """
    if not isinstance(project_id, str) or not project_id:
        return None
    from openprogram.state.store.project import project_store as projects
    project = projects.get_project(project_id)
    if project is None or not project.path or projects.folder_is_here(project):
        return None
    from openprogram.host.machines import MachineError, resolve_for_project
    from openprogram.host.machines.remote import RefusedFS, RemoteFS
    try:
        fs = RemoteFS(resolve_for_project(project))
    except MachineError as exc:
        fs = RefusedFS(str(exc))
    return Remote(project, fs)


def relative(path: object) -> tuple[Optional[str], Optional[Refusal]]:
    """A canonical project-relative path, or an error."""
    if not isinstance(path, str) or "\x00" in path or path.startswith(("/", "\\")):
        return None, OUTSIDE
    normalized = posixpath.normpath(path.replace("\\", "/") or "")
    if normalized in ("", "."):
        return "", None
    if normalized == ".." or normalized.startswith("../"):
        return None, OUTSIDE
    return normalized, None


def _q(path: str) -> str:
    return shlex.quote(path)


# ---- listing ------------------------------------------------------------------

# GNU find prints the type, size, time and name of each entry in one pass; a
# machine without it (BSD) is listed with ``ls`` and types read from the
# trailing slash, without sizes or times.
_LIST = ("if find . -maxdepth 0 -printf '' 2>/dev/null; then "
         "find . -mindepth 1 -maxdepth 1 -printf '%y\\t%s\\t%T@\\t%P\\n' 2>/dev/null; "
         "else echo '#ls'; ls -1Ap; fi")


def _rows(text: str) -> list[tuple[str, int, float, str]]:
    """``(kind, size, mtime, name)`` from a listing's output."""
    lines = text.splitlines()
    rows: list[tuple[str, int, float, str]] = []
    if lines and lines[0] == "#ls":
        for line in lines[1:]:
            if not line or line in ("./", "../"):
                continue
            is_dir = line.endswith("/")
            rows.append(("dir" if is_dir else "file", 0, 0.0, line.rstrip("/")))
        return rows
    for line in lines:
        parts = line.split("\t", 3)
        if len(parts) != 4 or not parts[3]:
            continue
        kind = "dir" if parts[0] == "d" else "file"
        try:
            size, mtime = int(parts[1]), float(parts[2])
        except ValueError:
            size, mtime = 0, 0.0
        rows.append((kind, size, mtime, parts[3]))
    return rows


def directory(remote: Remote, path: str) -> tuple[list[dict], tuple]:
    """``(entries, basis)`` of one folder, as ``query._directory_snapshot_fd`` gives them.

    Raises FileNotFoundError when the folder is not there and
    ConnectionError when the machine cannot be reached.
    """
    code, out, err = remote.shell(f"cd -- {_q(remote.full(path))} && {{ {_LIST}; }}")
    if code != 0:
        raise FileNotFoundError(err.strip() or f"not a folder: {path!r}")
    rows = _rows(out)
    entries = [{"name": name, "type": kind, "size": size, "mtime": mtime} for kind, size, mtime, name in rows]
    entries.sort(key=lambda row: (0 if row["type"] == "dir" else 1, row["name"].casefold(), row["name"]))
    basis = tuple(sorted(((name, kind, size, mtime) for kind, size, mtime, name in rows),
                         key=lambda row: (row[0].casefold(), row[0])))
    return entries, basis


def ignored(remote: Remote, paths: list[str]) -> set[str]:
    """The paths git ignores in the project folder, asked on the machine."""
    if not paths:
        return set()
    data = ("\0".join(paths) + "\0").encode()
    code, out, err = remote.fs._run(f"git -C {_q(remote.root)} check-ignore -z --stdin", data=data, timeout=20)
    if code not in (0, 1, 128):
        raise OSError(err.decode("utf-8", "replace").strip() or "Git ignore query failed")
    return set(out.decode("utf-8", "replace").split("\0"))


def search(remote: Remote, path: str, limit: int, *,
           include_ignored: bool = False) -> tuple[list[tuple[str, int, float, str]], tuple]:
    """The files a search under ``path`` covers and their folders, as ``(kind, size, mtime, relative)``."""
    from openprogram.host.machines import search as machine_search
    found = machine_search.files(remote.fs, remote.full(path), include_ignored=include_ignored, limit=limit + 1)
    if len(found) > limit:
        from .query import _QueryLimitError
        raise _QueryLimitError
    rows = [("file", file.size, file.mtime, file.path) for file in found]
    folders = {parent for file in found for parent in _parents(file.path)}
    rows += [("dir", 0, 0.0, folder) for folder in sorted(folders)]
    rel = [(kind, size, mtime, f"{path}/{name}" if path else name) for kind, size, mtime, name in rows]
    return rel, tuple(sorted((name, kind, size, mtime) for kind, size, mtime, name in rel))


def _parents(path: str) -> Iterator[str]:
    while path := path.rpartition("/")[0]:
        yield path


# ---- files ----------------------------------------------------------------------


def read_file(remote: Remote, path: str) -> dict:
    rel, error = relative(path)
    if error:
        return {"error": error}
    full = remote.full(rel)
    try:
        info = remote.fs.stat(full)
        if not info.exists or info.is_dir:
            return {"error": Refusal(f"not a file: {path!r}", "NOT_FOUND")}
        result: dict = {"size": info.size, "mtime": _mtime(remote, full)}
        if info.size > _shared._READ_MAX_BYTES:
            code, head, _ = remote.fs._run(f"head -c {_shared._BINARY_SNIFF_BYTES} -- {_q(full)}")
            if b"\x00" in head and wide_encoding(head) is None:
                result["binary"] = True
            else:
                result["too_large"] = True
            return result
        raw = remote.fs.read_bytes(full)
    except (OSError, ConnectionError) as exc:
        return {"error": failed(exc)}
    head = raw[:_shared._BINARY_SNIFF_BYTES]
    if b"\x00" in head and wide_encoding(head) is None:
        result["binary"] = True
        return result
    try:
        result["content"] = file_text(raw).text
    except UndecodableText:
        result["content"] = decoded(raw)  # To look at; a save of it is refused.
    result["revision"] = hashlib.sha256(raw).hexdigest()
    return result


def content(remote: Remote, path: str) -> tuple[bytes, str]:
    """A file's bytes and its version, taken before them.

    Raises FileNotFoundError, another OSError for what is no readable file,
    and ConnectionError when the machine cannot be reached.
    """
    before = version(remote, path)
    return remote.fs.read_bytes(remote.full(relative(path)[0] or "")), before


def raw_response(remote: Remote, path: str, asked_range: str = ""):
    """``/files/raw`` for a file on the machine, with the headers of a local one.

    The bytes go on to the page as they arrive, whatever their number, and ``asked_range`` (the ``Range``
    header) names a part of them: a video is played from its middle by it.
    """
    import mimetypes
    import re
    from urllib.parse import quote

    from fastapi.responses import Response, StreamingResponse

    rel, error = relative(path)
    if error or not rel:
        return Response(error or "not a file", status_code=403 if error else 404, media_type="text/plain")
    # Of several parts the whole file is sent, which a server may do.
    part = re.fullmatch(r"bytes=(\d*)-(\d*)", asked_range.replace(" ", ""))
    first, last = (int(value) if value else None for value in part.groups()) if part else (None, None)
    if first is not None and last is not None and last < first:
        first = last = None
    try:
        file = remote.fs.get(remote.full(rel), first, last)
    except ConnectionError as exc:
        return Response(str(exc), status_code=503, media_type="text/plain")
    except (FileNotFoundError, IsADirectoryError) as exc:
        return Response(str(exc) or "not found", status_code=404, media_type="text/plain")
    except OSError as exc:
        return Response(str(exc), status_code=500, media_type="text/plain")
    headers = {"X-Content-Type-Options": "nosniff", "Accept-Ranges": "bytes"}
    ranged = first is not None or last is not None
    if ranged and file.first > file.last:
        file.close()
        return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{file.size}"})
    if ranged:
        headers["Content-Range"] = f"bytes {file.first}-{file.last}/{file.size}"
    headers["Content-Length"] = str(file.last - file.first + 1)
    media = mimetypes.guess_type(path)[0] or ""
    if media != "application/pdf":
        headers["Content-Security-Policy"] = "sandbox"
        if media.split("/")[0] not in {"image", "video", "audio"}:
            media = "application/octet-stream"
            headers["Content-Disposition"] = "attachment; filename*=UTF-8''" + quote(posixpath.basename(path), safe="")
    return StreamingResponse(_sent(file), status_code=206 if ranged else 200, media_type=media, headers=headers)


async def _sent(file: Outgoing) -> AsyncIterator[bytes]:
    """The bytes of ``file``; the command on the machine ends with the last one, or when the page leaves."""
    import asyncio

    try:
        while chunk := await asyncio.to_thread(file.read):
            yield chunk
    finally:
        # Not waited for: a page that left cancels what is awaited here.
        asyncio.get_running_loop().run_in_executor(None, file.close)


def version(remote: Remote, path: str) -> str:
    """The size and time of a file: another value means that it changed. Raises as :func:`content` does."""
    rel, error = relative(path)
    if error or not rel:
        raise IsADirectoryError(error or path)
    full = remote.full(rel)
    info = remote.fs.stat(full)
    if not info.exists:
        raise FileNotFoundError(path)
    if info.is_dir:
        raise IsADirectoryError(path)
    return f"{info.size}:{_mtime(remote, full)}"


def replace(remote: Remote, path: str, raw: bytes, baseline: str) -> dict:
    """Write a file whose content still is ``baseline`` (a SHA-256, or ``absent``), as document history answers a save.

    A file that already holds ``raw`` counts as written: a save whose answer was lost is sent again.
    """
    rel, error = relative(path)
    if error or not rel:
        raise IsADirectoryError(error or path)
    full = remote.full(rel)
    revision = hashlib.sha256(raw).hexdigest()
    try:
        remote.fs.write_bytes(full, raw, expected=baseline or "-")
    except ChangedThere:
        try:
            current = hashlib.sha256(remote.fs.read_bytes(full)).hexdigest()
        except FileNotFoundError:
            current = ""
        if current != revision:
            return {"ok": False, "status": "conflict", "error_code": "CONFLICT", "error": "document changed on disk"}
    return {"ok": True, "status": "committed", "revision": revision, "mtime": _mtime(remote, full)}


def _mtime(remote: Remote, full: str) -> Optional[float]:
    code, out, _ = remote.shell(f"stat -c %Y -- {_q(full)} 2>/dev/null || stat -f %m -- {_q(full)}", timeout=20)
    try:
        return float(out.strip().splitlines()[-1]) if code == 0 and out.strip() else None
    except ValueError:
        return None


def write_file(remote: Remote, path: str, content: str, expected_revision: Optional[str]) -> dict:
    """Replace a file's content when it still is what the editor read (``expected_revision``).

    The machine compares it once more in the command that writes, so a change made there meanwhile is a conflict.
    """
    rel, error = relative(path)
    if error or not rel:
        return {"error": error or _NO_PATH}
    full = remote.full(rel)
    try:
        info = remote.fs.stat(full)
        if info.is_dir:
            return {"error": Refusal(f"not a file: {path!r}", "NOT_FOUND")}
        # One too large to have been opened as text here is replaced by UTF-8.
        kept = remote.fs.read_bytes(full) if info.exists and (
            expected_revision is not None or info.size <= _shared._READ_MAX_BYTES) else b""
        if expected_revision is not None:
            current = hashlib.sha256(kept).hexdigest() if info.exists else None
            if current != expected_revision:
                return {"conflict": True, "error_code": "CONFLICT"}
        before = file_text(kept if len(kept) <= _shared._READ_MAX_BYTES else b"")
        encoded = before.encoded(content.removeprefix("\ufeff") if before.mark else content)
        raw = encoded.encode("utf-8") if isinstance(encoded, str) else encoded
        if len(raw) > _shared._WRITE_MAX_BYTES:
            return {"error": Refusal("content exceeds 5 MB", "PAYLOAD_TOO_LARGE")}
        remote.fs.write_bytes(full, raw, expected=expected_revision)
    except ChangedThere:
        return {"conflict": True, "error_code": "CONFLICT"}
    except (UndecodableText, UnwritableText) as exc:
        return {"error": Refusal(f"{posixpath.basename(full)} {exc}", "INVALID_REQUEST")}
    except (OSError, ConnectionError) as exc:
        return {"error": failed(exc)}
    revision = hashlib.sha256(raw).hexdigest()
    return {"ok": True, "status": "ready", "revision": revision, "after_revision": revision}


def names_taken(remote: Remote, paths: list[str]) -> set[str]:
    """Those of ``paths`` (checked by :func:`relative`) that are there. Raises ConnectionError when the machine is not reached."""
    if not paths:
        return set()
    each = 'for f do { [ -e "$f" ] || [ -L "$f" ]; } && printf "%s\\0" "$f"; done; :'
    code, out, err = remote.fs.run(f"cd -- {_q(remote.root)} && xargs -0 sh -c {_q(each)} sh",
                                   b"".join(b"./" + path.encode("utf-8") + b"\0" for path in paths), 60.0)
    if code != 0:
        raise OSError(err.decode("utf-8", "replace").strip() or f"exited {code}")
    return {name.removeprefix("./") for name in out.decode("utf-8", "replace").split("\0") if name}


def incoming(remote: Remote, path: str, size: int, *, replace: bool = False) -> Incoming:
    """A new file of ``size`` bytes at ``path`` (checked by :func:`relative`), sent in pieces; its folders are made.

    With ``replace`` a file that is there goes to the machine's trash, as a deleted one does.
    """
    full = remote.full(path)
    return remote.fs.put(full, size, replace=f'{_trash_prelude(remote)}rm -- "$p"' if replace else None)


_NO_PATH = Refusal("path is required", "INVALID_REQUEST")
#: What the commands of :func:`_change` exit with when they refuse.
_REFUSED_THERE = {3: "NOT_FOUND", 4: "CONFLICT", 5: "INVALID_REQUEST"}


def create_entry(remote: Remote, path: str, kind: str) -> dict:
    if kind not in ("file", "dir"):
        return {"error": Refusal("kind must be 'file' or 'dir'", "INVALID_REQUEST")}
    rel, error = relative(path)
    if error or not rel:
        return {"error": error or _NO_PATH}
    full = remote.full(rel)
    parent = posixpath.dirname(full)
    make = f"mkdir -- {_q(full)}" if kind == "dir" else f"( set -C; : > {_q(full)} )"
    return _change(remote, f"[ -d {_q(parent)} ] || {{ echo {_q('parent directory does not exist for ' + rel)} >&2; exit 3; }}; "
                           f"[ ! -e {_q(full)} ] || {{ echo {_q('already exists: ' + rel)} >&2; exit 4; }}; {make}")


def rename_entry(remote: Remote, path: str, new_path: str) -> dict:
    return _move(remote, path, new_path, "mv")


def copy_entry(remote: Remote, path: str, new_path: str) -> dict:
    return _move(remote, path, new_path, "cp -RP")


def _move(remote: Remote, path: str, new_path: str, verb: str) -> dict:
    src, error = relative(path)
    if error or not src:
        return {"error": error or _NO_PATH}
    dst, error = relative(new_path)
    if error or not dst:
        return {"error": error or Refusal("new_path is required", "INVALID_REQUEST")}
    a, b = remote.full(src), remote.full(dst)
    # Some versions of cp copy a folder into itself until a path is too long.
    outside = (f"if [ -d {_q(a)} ] && [ ! -L {_q(a)} ]; then "
               f"p=$(cd -P -- {_q(posixpath.dirname(b))} 2>/dev/null && pwd -P); "
               f"while [ -n \"$p\" ]; do [ \"$p\" -ef {_q(a)} ] && "
               "{ echo 'invalid destination: a folder cannot go into itself' >&2; exit 5; }; p=${p%/*}; done; fi; ")
    return _change(remote, f"[ -e {_q(a)} ] || [ -L {_q(a)} ] || {{ echo {_q('source does not exist: ' + src)} >&2; exit 3; }}; "
                           f"[ ! -e {_q(b)} ] || {{ echo {_q('destination already exists: ' + dst)} >&2; exit 4; }}; "
                           f"{outside}{verb} -- {_q(a)} {_q(b)}")


def _trash_prelude(remote: Remote) -> str:
    """Shell after which ``rm`` moves entries into the machine's own OpenProgram trash.

    The same trash and record agent commands on the machine use
    (``host.sandbox.remote_delete``), under ``files/<project>``, which
    ``openprogram trash list --machine <id>`` lists and restores.
    """
    from openprogram.host.sandbox.recoverable_delete import TrashScope
    from openprogram.host.sandbox.remote_delete import SSH_TRASH_BASE, prelude

    project_key = hashlib.sha256(remote.project.id.encode("utf-8")).hexdigest()[:24]
    return prelude(SSH_TRASH_BASE, TrashScope("files", project_key, {
        "kind": "file panel", "project_id": remote.project.id}))


def delete_entry(remote: Remote, path: str) -> dict:
    """Move an entry into the machine's trash (:func:`_trash_prelude`), so it can be got back there."""
    rel, error = relative(path)
    if error:
        return {"error": error}
    if not rel:
        return {"error": Refusal("refusing to delete project root", "INVALID_REQUEST")}
    full = remote.full(rel)
    return _change(remote, _trash_prelude(remote)
                   + f"[ -e {_q(full)} ] || [ -L {_q(full)} ] || {{ echo {_q('does not exist: ' + rel)} >&2; exit 3; }}; "
                   f"rm -r -- {_q(full)}")


def _change(remote: Remote, command: str) -> dict:
    try:
        code, _, err = remote.shell(command)
    except ConnectionError as exc:
        return {"error": failed(exc)}
    return {"ok": True} if code == 0 else {
        "error": Refusal(err.strip() or f"exited {code}", _REFUSED_THERE.get(code, "IO_ERROR"))}


# ---- metadata ---------------------------------------------------------------------


def file_info(remote: Remote, path: str) -> dict:
    rel, error = relative(path)
    if error:
        return {"error_code": "INVALID_REQUEST", "error": error, "status": "error"}
    full = remote.full(rel)
    try:
        code, out, err = remote.shell(
            f"if [ -L {_q(full)} ]; then echo l; elif [ -d {_q(full)} ]; then echo d; "
            f"elif [ -e {_q(full)} ]; then echo f; else echo n; fi; "
            f"stat -c '%s %Y %A' -- {_q(full)} 2>/dev/null || stat -f '%z %m %Sp' -- {_q(full)} 2>/dev/null",
            timeout=20)
    except ConnectionError as exc:
        return {"error_code": "UNREACHABLE", "error": str(exc), "status": "error"}
    lines = out.split("\n")
    kind = {"l": "symlink", "d": "dir", "f": "file"}.get(lines[0].strip() if lines else "n")
    if kind is None:
        return {"error_code": "NOT_FOUND", "error": f"does not exist: {path!r}", "status": "error"}
    parts = lines[1].split() if len(lines) > 1 else []
    size = int(parts[0]) if parts and parts[0].isdigit() else None
    mtime = float(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
    return {"status": "ready", "type": kind, "name": posixpath.basename(full) or full,
            "absolute_path": full, "size": size if kind != "dir" else None, "mtime": mtime,
            "created_at": None, "permissions": parts[2] if len(parts) > 2 else None,
            "revision": [0, 0, int((mtime or 0) * 1_000_000_000)]}


def folder_size(remote: Remote, path: str, operation: str) -> dict:
    """A folder's size in one ``du`` on the machine; ``peek`` answers from nothing kept."""
    if operation == "peek":
        return {"state": "unknown", "bytes": None}
    if operation in ("continue", "cancel"):
        return {"state": "cancelled", "bytes": None, "entries": 0, "skipped": 0}
    rel, error = relative(path)
    if error:
        return {"error_code": "INVALID_REQUEST", "error": error, "status": "error"}
    try:
        code, out, err = remote.shell(f"du -sk -- {_q(remote.full(rel))} 2>/dev/null", timeout=60)
    except ConnectionError as exc:
        return {"error_code": "UNREACHABLE", "error": str(exc), "status": "error"}
    first = out.split()[0] if out.split() else ""
    if not first.isdigit():
        return {"error_code": "IO_ERROR", "error": err.strip() or "size unavailable", "status": "error"}
    return {"state": "complete", "bytes": int(first) * 1024, "entries": 0, "skipped": 0, "complete": True,
            "token": None, "updated_at": time.time(), "revision": [0, 0, 0]}


__all__ = ["Remote", "copy_entry", "create_entry", "delete_entry", "directory", "file_info", "folder_size",
           "ignored", "incoming", "names_taken", "read_file", "relative", "rename_entry", "search", "target", "write_file"]
