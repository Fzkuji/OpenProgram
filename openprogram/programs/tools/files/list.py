"""list function — list directory contents."""

from __future__ import annotations

import os

from openprogram.host._platform.filesystem import filesystem_path, past_max_path
from openprogram.programs._host.runtime import function
from openprogram.runtime.permissions import tool_profiles


_DESCRIPTION = (
    "List the contents of a directory. Returns entries one per line, with a "
    "trailing `/` on directories, plus a terse size column for files.\n"
    "\n"
    "- Path MUST be absolute.\n"
    "- Hidden entries (starting with `.`) are omitted unless show_hidden=true.\n"
    "- For content search use `grep`; for pattern-based file discovery use `glob`."
)


def _fmt_size(n: int) -> str:
    for unit in ("B", "K", "M", "G", "T"):
        if n < 1024 or unit == "T":
            return f"{n}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024  # type: ignore[assignment]
    return f"{n}T"


@function(
    name="list",
    accept_edits_safe=True,   # acceptEdits 档下自动放行（只读）
    description=_DESCRIPTION,
    toolset=["core", "research"],
    path_params={"path": "read"},
)
def list_dir(path: str, show_hidden: bool = False) -> str:
    """List the contents of a directory.

    Args:
        path: Absolute path of the directory to list.
        show_hidden: Include dotfiles and dot-directories. Default false.
    """
    from ._remote import is_mesh_uri, mesh_list_dir, remote_target
    _remote_fs = remote_target()
    from . import _remote
    # A folder attached to the conversation is on this computer, wherever the conversation works.
    kept = _remote.kept_here(path) if _remote_fs is not None else None
    if kept is not None:
        path = kept
    elif _remote_fs is not None:
        return _remote.list_dir(_remote_fs, path, show_hidden)
    if is_mesh_uri(path):
        return mesh_list_dir(path, show_hidden)
    from openprogram.state.worktree.path_resolve import resolve_path
    path, _outside = resolve_path(path)
    if not os.path.isabs(path):
        return f"Error: path must be absolute, got {path!r}"
    from openprogram.host.sandbox import validate_read_path
    from ._read_denier import read_denier
    violation = validate_read_path(past_max_path(path))
    if violation:
        from openprogram.runtime.permissions import refusal
        raise refusal.sandbox("list", violation)
    if not os.path.isdir(filesystem_path(path)):
        return f"Error: not a directory: {path}"

    try:
        entries = sorted(os.listdir(filesystem_path(path)))
    except Exception as e:
        return f"Error listing {path}: {type(e).__name__}: {e}"

    # A listing leaks the key filenames even when each file is unreadable.
    denied = read_denier()
    rows: list[str] = []
    for name in entries:
        if not show_hidden and name.startswith("."):
            continue
        full = os.path.join(path, name)
        if denied is not None and denied(past_max_path(full)):
            continue
        full = filesystem_path(full)
        try:
            if os.path.isdir(full):
                rows.append(f"{name}/")
            else:
                size = os.path.getsize(full)
                rows.append(f"{name}  {_fmt_size(size)}")
        except OSError:
            rows.append(f"{name}  [unreadable]")

    if not rows:
        return f"(empty{' — pass show_hidden=true to include dotfiles' if not show_hidden else ''})"
    return "\n".join(rows)


# Only this implementation reads without effect: a replacement under the same
# name is not let through as an inspection (``permissions.recovery``).
tool_profiles.register(list_dir.name, tool_profiles.ToolProfile(
    inspects=lambda tool: getattr(tool, "execute", None) is list_dir.execute,
))
