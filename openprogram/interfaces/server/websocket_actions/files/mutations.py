"""Filesystem mutation primitives for canonical project-file actions."""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess

from openprogram.host._platform.filesystem import (
    copy_junction, copy_tree, filesystem_path, is_directory_link, remove_file, remove_tree, resolved_path,
)

from openprogram.state.files.text_encoding import UndecodableText, decoded, file_text, wide_encoding

from .reasons import Refusal, failed, system_code
from .shared import _BINARY_SNIFF_BYTES
from .shared import _READ_MAX_BYTES
from .shared import _WRITE_MAX_BYTES
from .shared import _inside
from .shared import _open
from .shared import _resolve_entry
from .shared import _resolve
from . import remote as _remote

def _read_file(project_id: str, path: str) -> dict:
    remote = _remote.target(project_id)
    if remote is not None:
        return _remote.read_file(remote, path)
    target, error = _resolve(project_id, path)
    if error:
        return {"error": error}
    if not os.path.isfile(filesystem_path(target)):
        return {"error": Refusal(f"not a file: {path!r}", "NOT_FOUND")}
    try:
        stat = os.stat(filesystem_path(target))
        result: dict = {"size": stat.st_size, "mtime": stat.st_mtime}
        with _open(target, "rb") as f:
            head = f.read(_BINARY_SNIFF_BYTES)
            wide = wide_encoding(head)
            if b"\x00" in head and wide is None:
                result["binary"] = True
                return result
            if stat.st_size > _READ_MAX_BYTES:
                result["too_large"] = True
                return result
            # Read at most limit+1 bytes after the initial stat. The file can
            # grow between stat() and read(); an unbounded read would turn
            # that TOCTOU window into an allocation proportional to growth.
            remaining = _READ_MAX_BYTES + 1 - len(head)
            raw = head + f.read(max(0, remaining))
            if len(raw) > _READ_MAX_BYTES:
                result["too_large"] = True
                return result
    except OSError as e:
        return {"error": failed(e)}
    try:
        result["content"] = file_text(raw).text
    except UndecodableText:
        result["content"] = decoded(raw)  # To look at; _encoded_like refuses to save it.
    result["revision"] = hashlib.sha256(raw).hexdigest()
    return result


def _encoded_like(target: str, content: str) -> bytes:
    """``content`` in the encoding of the file it replaces; UTF-8 for a new file.

    ``ValueError`` when the encoding of that file is unknown or cannot hold ``content``.
    """
    try:
        with _open(target, "rb") as stream:
            raw = stream.read(_READ_MAX_BYTES + 1)
    except FileNotFoundError:
        raw = b""
    if len(raw) > _READ_MAX_BYTES:  # Too large to have been opened as text here.
        return content.encode("utf-8")
    before = file_text(raw)
    encoded = before.encoded(content.removeprefix("\ufeff") if before.mark else content)
    return encoded.encode("utf-8") if isinstance(encoded, str) else encoded


def _write_file(project_id: str, path: str, content: str,
                expected_mtime: float | None,
                expected_revision: str | None = None,
                idempotency_key: str | None = None,
                editor_id: str = "manual") -> dict:
    remote = _remote.target(project_id)
    if remote is not None:
        return _remote.write_file(remote, path, content, expected_revision)
    target, error = _resolve(project_id, path)
    if error:
        return {"error": error}
    try:
        raw = _encoded_like(target, content)
    except ValueError as exc:
        return {"error": Refusal(f"{os.path.basename(target)} {exc}", "INVALID_REQUEST")}
    except OSError as exc:
        return {"error": failed(exc)}
    if len(raw) > _WRITE_MAX_BYTES:
        return {"error": Refusal("content exceeds 5 MB", "PAYLOAD_TOO_LARGE")}
    from openprogram.state.store.document_history import DocumentHistory, DocumentHistoryError
    try:
        result = DocumentHistory().publish(
            project_id, path, raw, baseline_revision=expected_revision,
            expected_mtime=expected_mtime, idempotency_key=idempotency_key,
            editor_id=editor_id,
        )
        if result.get("status") == "committed":
            return {**result, "ok": True, "status": "ready"}
        return result
    except DocumentHistoryError as exc:
        if exc.code == "CONFLICT":
            return {"conflict": True, "error_code": "CONFLICT"}
        return {"error": str(exc), "error_code": exc.code}
    except (OSError, RuntimeError, ValueError):
        return {"status": "recovery_required", "error_code": "RECOVERY_REQUIRED",
                "error": "document publication could not be confirmed"}


def _create_entry(project_id: str, path: str, kind: str) -> dict:
    if kind not in ("file", "dir"):
        return {"error": Refusal("kind must be 'file' or 'dir'", "INVALID_REQUEST")}
    remote = _remote.target(project_id)
    if remote is not None:
        return _remote.create_entry(remote, path, kind)
    target, error = _resolve_entry(project_id, path)
    if error:
        return {"error": error}
    if not os.path.isdir(filesystem_path(os.path.dirname(target))):
        return {"error": Refusal(f"parent directory does not exist for {path!r}", "NOT_FOUND")}
    try:
        if kind == "dir":
            os.makedirs(filesystem_path(target), exist_ok=False)
        else:
            with _open(target, "x"):
                pass
    except FileExistsError:
        return {"error": Refusal(f"already exists: {path!r}", "CONFLICT")}
    except OSError as e:
        return {"error": failed(e)}
    return {"ok": True}


def _rename_entry(project_id: str, path: str, new_path: str) -> dict:
    remote = _remote.target(project_id)
    if remote is not None:
        return _remote.rename_entry(remote, path, new_path)
    src, error = _resolve_entry(project_id, path)
    if error:
        return {"error": error}
    dst, error = _resolve_entry(project_id, new_path)
    if error:
        return {"error": error}
    src, dst = filesystem_path(src), filesystem_path(dst)
    if not os.path.lexists(src):
        return {"error": Refusal(f"source does not exist: {path!r}", "NOT_FOUND")}
    # Case-only rename (apple.txt → Apple.txt) on a case-insensitive
    # filesystem (macOS default): the destination "exists" because it
    # IS the source. Detect via samefile + case-only basename diff and
    # rename through a temporary sibling name — a direct rename is a
    # no-op on some such filesystems.
    src_base = os.path.basename(src)
    requested_base = os.path.basename(new_path.replace("/", os.sep))
    try:
        case_only = (
            src_base != requested_base
            and src_base.lower() == requested_base.lower()
            and os.path.lexists(dst)
            and os.path.samefile(os.path.dirname(src), os.path.dirname(dst))
            and os.path.samestat(os.lstat(src), os.lstat(dst))
        )
    except OSError as error:
        return {"error": failed(error)}
    if os.path.lexists(dst) and not case_only:
        return {"error": Refusal(f"destination already exists: {new_path!r}", "CONFLICT")}
    try:
        if case_only:
            dst = os.path.join(os.path.dirname(dst), requested_base)
            tmp = filesystem_path(f"{src}.casetmp.{os.getpid()}")
            os.rename(src, tmp)
            try:
                os.rename(tmp, dst)
            except OSError:
                os.rename(tmp, src)  # roll back — never strand the file
                raise
        else:
            os.rename(src, dst)
    except OSError as e:
        return {"error": failed(e)}
    return {"ok": True}


def _copy_entry(project_id: str, path: str, new_path: str) -> dict:
    remote = _remote.target(project_id)
    if remote is not None:
        return _remote.copy_entry(remote, path, new_path)
    src, error = _resolve_entry(project_id, path)
    if error:
        return {"error": error}
    dst, error = _resolve_entry(project_id, new_path)
    if error:
        return {"error": error}
    src, dst = filesystem_path(src), filesystem_path(dst)
    if not os.path.lexists(src):
        return {"error": Refusal(f"source does not exist: {path!r}", "NOT_FOUND")}
    if os.path.lexists(dst):
        return {"error": Refusal(f"destination already exists: {new_path!r}", "CONFLICT")}
    try:
        if os.path.islink(src):
            os.symlink(os.readlink(src), dst, target_is_directory=os.path.isdir(src))
        elif is_directory_link(src):
            copy_junction(src, dst)
        elif os.path.isdir(src):
            # Each folder of such a copy would hold another copy, without an end.
            if _inside(os.path.normcase(resolved_path(os.path.dirname(dst))), os.path.normcase(resolved_path(src))):
                return {"error": Refusal("invalid destination: a folder cannot be copied into itself", "INVALID_REQUEST")}
            copy_tree(src, dst)
        else:
            shutil.copy2(src, dst)
    except FileExistsError as e:
        return {"error": failed(e)}  # Made by another program meanwhile.
    except (OSError, RecursionError) as e:
        _remove_partial_copy(dst)
        return {"error": failed(e)}
    return {"ok": True}


def _remove_partial_copy(target: str) -> None:
    """Remove what a failed copy made, so that the same copy can be tried again."""
    try:
        if os.path.isdir(target) and not is_directory_link(target):
            remove_tree(target, ignore_errors=True)
        else:
            remove_file(target)
    except OSError:
        pass  # The error of the copy is the one to report.


def _delete_entry(project_id: str, path: str) -> dict:
    remote = _remote.target(project_id)
    if remote is not None:
        return _remote.delete_entry(remote, path)
    target, error = _resolve_entry(project_id, path)
    if error:
        return {"error": error}
    # ``""``, ``"."``, ``"src/.."`` all resolve to the root — compare
    # resolved paths, not the raw string.
    root, _ = _resolve_entry(project_id, "")
    if target == root:
        return {"error": Refusal("refusing to delete project root", "INVALID_REQUEST")}
    if not os.path.lexists(filesystem_path(target)):
        return {"error": Refusal(f"does not exist: {path!r}", "NOT_FOUND")}
    try:
        from openprogram.state.paths import get_state_dir
        from openprogram.host.sandbox.recoverable_delete import move_to_trash
        project_key = hashlib.sha256(project_id.encode("utf-8")).hexdigest()[:24]
        entry = move_to_trash(target, trash_root=get_state_dir() / "trash" / "files" / project_key)
    except OSError as e:
        return {"error": failed(e)}
    return {"ok": True, "trash_entry_id": entry["id"]}


def _reveal_entry(project_id: str, path: str) -> dict:
    if _remote.target(project_id) is not None:
        return {"error": Refusal("the folder is on another machine; this computer's file manager cannot show it",
                                 "PROJECT_LOCATION_UNAVAILABLE")}
    target, error = _resolve(project_id, path)
    if error:
        return {"error": error}
    if not os.path.exists(filesystem_path(target)):
        return {"error": Refusal(f"does not exist: {path!r}", "NOT_FOUND")}
    return reveal_in_file_manager(target)


def reveal_in_file_manager(target: str) -> dict:
    """Select ``target`` in the worker machine's file manager. The caller
    has already checked that the path is one it may show."""
    from openprogram.host._platform import file_manager
    try:
        # Popen (never run/call): the file manager must not block the
        # executor thread. No shell.
        subprocess.Popen(file_manager.reveal_command(target))
    except file_manager.NoFileManager as e:
        return {"error": Refusal(str(e), system_code(e))}
    except OSError as e:
        return {"error": failed(e)}
    return {"ok": True}
