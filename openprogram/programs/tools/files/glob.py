"""glob function — find files by name pattern."""

from __future__ import annotations

import os

from openprogram.host._platform.filesystem import (
    filesystem_path, past_max_path, resolved_path,
)
from openprogram.host._platform.ripgrep import ripgrep
from openprogram.host.cancellation import check_cancelled
from openprogram.programs._host.runtime import function
from openprogram.runtime.permissions import tool_profiles
from openprogram.state.files.search_scope import (
    SearchScope, SearchTimeout, is_home_or_drive_root, normalized_glob,
)

_DESCRIPTION = (
    "Find files matching a glob pattern (like `**/*.py`), sorted by "
    "modification time (newest first).\n"
    "\n"
    "- Use this instead of `find` or `ls` for file discovery.\n"
    "- Supports `**`, `*`, `?`, `[ab]` and `{a,b}`. A pattern without `/` matches names at any depth.\n"
    "- Leaves out ignored files (`.gitignore`), `node_modules`, `.venv` and caches unless "
    "`include_ignored=true`. Lists hidden files such as `.github/`, but not `.git`.\n"
    "- `path` defaults to cwd.\n"
    "- ALWAYS scope `path` to the smallest known project / target "
    "root. Do not glob `$HOME` or `/` — recursive `**` over a home "
    "directory walks tens of thousands of files and stalls the turn."
)


def _is_recursive_glob(pat_norm: str) -> bool:
    """True when a glob pattern walks recursively or fans out across top-level entries."""
    if not pat_norm or "**" in pat_norm or "/" not in pat_norm:
        return True
    first_segment = pat_norm.split("/", 1)[0]
    return any(ch in first_segment for ch in "*?[")


def _safe_mtime(path: str) -> float:
    try:
        return os.path.getmtime(filesystem_path(path))
    except OSError:
        return 0.0


def _discover_with_rg(root: str, pattern: str, *, include_ignored: bool) -> list[str] | None:
    scope = SearchScope(root, pattern, include_ignored=include_ignored)
    found = scope.rg_files(ripgrep())
    return None if found is None else [scope.absolute(name) for name in found]


def _discover_with_walk(root: str, pattern: str, *, include_ignored: bool) -> list[str]:
    scope = SearchScope(root, pattern, include_ignored=include_ignored)
    return [scope.absolute(name) for name in scope.walk(check=check_cancelled)]


@function(
    name="glob",
    accept_edits_safe=True,   # acceptEdits 档下自动放行（只读）
    description=_DESCRIPTION,
    toolset=["core", "research"],
    path_params={"path": "read"},
)
def glob_tool(
    pattern: str,
    path: str | None = None,
    include_ignored: bool = False,
) -> str:
    """Find files matching a glob pattern.

    Args:
        pattern: Glob pattern, e.g. "**/*.py" or "src/*.ts".
        path: Directory to search in. Absolute path. Defaults to cwd.
        include_ignored: Include ignored files, installed packages and caches. Default false.
    """
    from ._remote import is_mesh_uri, mesh_glob, remote_target
    _remote_fs = remote_target()
    from . import _remote
    # A folder attached to the conversation is on this computer, wherever the conversation works.
    kept = _remote.kept_here(path) if _remote_fs is not None else None
    if kept is not None:
        path = kept
    elif _remote_fs is not None:
        return _remote.glob(_remote_fs, pattern, path, include_ignored=include_ignored)
    if is_mesh_uri(path):
        assert path is not None
        return mesh_glob(pattern, path, include_ignored=include_ignored)
    from openprogram.state.worktree.path_resolve import resolve_root
    root, outside_warning = resolve_root(path)
    if not os.path.isabs(root):
        return f"Error: path must be absolute, got {root!r}"
    if not os.path.isdir(filesystem_path(root)):
        return f"Error: not a directory: {root}"

    # Hard guard: refuse recursive walks rooted at $HOME or "/". Note that
    # `rg --files` recurses by default even when `pattern` omits `**`
    # (e.g. `*.py` or `*`).
    pat_norm = normalized_glob(pattern)
    if _is_recursive_glob(pat_norm) and is_home_or_drive_root(root):
        return (
            f"Error: refusing recursive glob over {root!r}. "
            "Scope `path` to the specific project / directory you "
            "want to search (e.g. the repository root) instead of "
            "$HOME or `/`."
        )

    from openprogram.host.sandbox import validate_read_path
    from ._read_denier import read_denier
    violation = validate_read_path(past_max_path(root))
    if violation:
        from openprogram.runtime.permissions import refusal
        raise refusal.sandbox("glob", violation)
    # os.path.join discards root when pattern is absolute; `..` walks out.
    if os.path.isabs(pattern) or any(
        part == ".." for part in pattern.replace("\\", "/").split("/")
    ):
        return (
            f"Error: pattern must be relative to `path` and must not "
            f"escape it, got {pattern!r}"
        )

    if not SearchScope(root, pattern).valid:
        return f"Error: invalid glob pattern {pattern!r}: a `[` or `{{` is not closed"
    try:
        matches = _discover_with_rg(root, pattern, include_ignored=include_ignored)
        if matches is None:
            matches = _discover_with_walk(root, pattern, include_ignored=include_ignored)
    except SearchTimeout:
        return f"Error: listing {root} took too long. Scope `path` to a smaller directory."
    root_real = resolved_path(root)
    inside = []
    for m in matches:
        if not os.path.isfile(filesystem_path(m)):
            continue
        real = resolved_path(m)
        try:
            if os.path.commonpath([root_real, real]) == root_real:
                inside.append(m)
        except ValueError:
            continue
    matches = inside
    # A filename list is itself the leak for `~/.ssh/**` and friends.
    denied = read_denier()
    if denied is not None:
        matches = [m for m in matches if not denied(past_max_path(m))]
    matches.sort(key=_safe_mtime, reverse=True)

    lead = f"{outside_warning}\n" if outside_warning else ""
    if not matches:
        hint = "" if include_ignored else " (ignored files are left out; `include_ignored=true` lists them)"
        return f"{lead}No matches for {pattern!r} under {root}{hint}"
    if len(matches) > 500:
        return f"{lead}# {len(matches)} matches (showing 500 newest)\n" + "\n".join(matches[:500])
    return f"{lead}# {len(matches)} matches\n" + "\n".join(matches)


# Only this implementation reads without effect: a replacement under the same
# name is not let through as an inspection (``permissions.recovery``).
tool_profiles.register(glob_tool.name, tool_profiles.ToolProfile(
    inspects=lambda tool: getattr(tool, "execute", None) is glob_tool.execute,
))
