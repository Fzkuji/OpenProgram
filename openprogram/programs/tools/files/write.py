"""write function — create a new file or overwrite an existing one."""

from __future__ import annotations

import functools
import os
import stat

from openprogram.programs._host.runtime import function
from openprogram.host._platform.filesystem import filesystem_path, past_max_path, renamed_by_windows
from openprogram.state.files.text_encoding import UnwritableText, rewritten
from openprogram.state.worktree.path_resolve import resolve_path


_DESCRIPTION = (
    "Write content or publish a staged local file to a file on disk, creating it (and any missing "
    "parent directories) if it doesn't exist, or overwriting it if it does.\n"
    "\n"
    "- Paths MUST be absolute.\n"
    "- Prefer the `edit` tool for modifying existing files — it sends only the diff "
    "and is safer for concurrent edits. Use `write` for new files or full rewrites.\n"
    "- A new file is UTF-8. A file written anew keeps its line ends and its byte order mark, and a legacy encoding that the result names."
    "\n- For binary documents, stage the completed ordinary local file and pass `source_path`; "
    "`content` and `source_path` are mutually exclusive. Sources are limited to 64 MiB."
)

_MAX_SOURCE_BYTES = 64 * 1024 * 1024


def _read_staged_source(source_path: str, target_path: str) -> tuple[bytes, dict]:
    from openprogram.host._platform.filesystem import is_link_metadata
    from openprogram.runtime.permissions.approvals.file_state import check_current, fingerprint
    from openprogram.host.sandbox import validate_read_path

    violation = validate_read_path(past_max_path(source_path))
    if violation:
        from openprogram.runtime.permissions import refusal
        raise refusal.sandbox("write", violation)
    check_current(source_path)
    info = os.lstat(filesystem_path(source_path))
    if not stat.S_ISREG(info.st_mode) or is_link_metadata(info) or info.st_nlink != 1:
        raise ValueError("source_path must be an ordinary non-linked file")
    if os.path.realpath(source_path) == os.path.realpath(target_path):
        raise ValueError("source_path and file_path must be different files")
    if info.st_size > _MAX_SOURCE_BYTES:
        raise ValueError("source_path exceeds the 64 MiB limit")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(filesystem_path(source_path), flags)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if (before.st_dev, before.st_ino) != (info.st_dev, info.st_ino):
            raise ValueError("source_path changed before reading")
        payload = stream.read(_MAX_SOURCE_BYTES + 1)
        after = os.fstat(stream.fileno())
    if len(payload) > _MAX_SOURCE_BYTES:
        raise ValueError("source_path exceeds the 64 MiB limit")
    if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
        after.st_size, after.st_mtime_ns, after.st_ctime_ns,
    ) or len(payload) != after.st_size:
        raise ValueError("source_path changed while reading")
    state = fingerprint(source_path)
    import hashlib
    if (state.get("device"), state.get("inode"), state.get("sha256")) != (
        info.st_dev, info.st_ino, hashlib.sha256(payload).hexdigest(),
    ):
        raise ValueError("source_path changed while reading")
    check_current(source_path)
    return payload, state


def execute(file_path: str, content: str | None = None,
            source_path: str | None = None) -> str:
    """Write `content` to `file_path`, creating parents if needed.

    Args:
        file_path: Absolute path of the file to write.
        content: Full text of the file to write.
        source_path: Existing ordinary local file to publish byte-for-byte.
    """
    if (content is None) == (source_path is None):
        return "Error: provide exactly one of content or source_path"
    # An SSH conversation writes the remote disk; source_path is a file
    # there, or one attached to the conversation.
    from ._remote import is_mesh_uri, mesh_write, remote_target
    _remote_fs = remote_target()
    if _remote_fs is not None:
        from . import _remote
        if source_path is not None:
            return _remote.publish(_remote_fs, file_path, source_path)
        return _remote.write(_remote_fs, file_path, content or "")
    if is_mesh_uri(file_path):
        if source_path is not None:
            return "Error: source_path is not available for mesh:// URIs; pass text content directly"
        return mesh_write(file_path, content or "")
    # Worktree-aware resolution: relative paths bind to the active
    # worktree root when one is set; absolute paths outside the
    # worktree get a soft warning but still proceed (D6).
    resolved_path, outside_warning = resolve_path(file_path)
    file_path = resolved_path
    if not os.path.isabs(file_path):
        return f"Error: file_path must be absolute, got {file_path!r}"
    from openprogram.host.sandbox import validate_write_path
    violation = validate_write_path(past_max_path(file_path))
    if violation:
        from openprogram.runtime.permissions import refusal
        raise refusal.sandbox("write", violation)
    renamed = renamed_by_windows(file_path)
    if renamed:
        return f"Error: {renamed}"

    from openprogram.runtime.permissions.approvals.file_state import fingerprint, write_checked_atomic
    from .changing import Change, Refused, as_bytes, carry_out, read_seen
    publish = None
    encoding_note = ""
    try:
        if source_path is not None:
            source_path, _source_warning = resolve_path(source_path)
            if not os.path.isabs(source_path):
                return f"Error: source_path must be absolute, got {source_path!r}"
            try:
                target_state = fingerprint(file_path)
                payload, source_state = _read_staged_source(source_path, file_path)
            except (OSError, ValueError) as exc:
                return f"Error reading staged file: {exc}"
            publish = functools.partial(write_checked_atomic, file_path, payload, expected_state=target_state,
                                        source_state={source_path: source_state})
            before = read_seen(file_path)
        else:
            assert content is not None
            before = read_seen(file_path)
            text, encoding_note = (content, "") if before is None else rewritten(file_path, before, content)
            payload = as_bytes(file_path, text)
        diag_note = carry_out([Change(file_path, before, payload, "write", content, publish=publish)])
    except UnwritableText as exc:
        return f"Error: {file_path} {exc}"
    except Refused as exc:
        return str(exc)

    msg = f"Wrote {len(payload)} bytes to {file_path}{encoding_note}"
    if outside_warning:
        msg = f"{outside_warning}\n{msg}"
    if diag_note:
        msg = f"{msg}\n{diag_note}"
    return msg


# Keep the Python-callable implementation separate from the registered tool.
# Workflows import ``execute`` directly; model tool dispatch uses ``write``.
write = function(
    name="write",
    accept_edits_safe=True,
    description=_DESCRIPTION,
    toolset=["core"],
    unsafe_in=["plan"],
    path_params={"file_path": "write", "source_path": "read"},
)(execute)


__all__ = ["execute", "write"]
