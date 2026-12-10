"""glob function — find files by name pattern."""

from __future__ import annotations

import os
import shutil
import subprocess

from openprogram.programs._host.runtime import function
from openprogram.runtime.permissions import tool_profiles

_SKIP_DIRS = frozenset({
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "dist",
    "build",
    "target",
    ".next",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
})


_DESCRIPTION = (
    "Find files matching a glob pattern (like `**/*.py`), sorted by "
    "modification time (newest first).\n"
    "\n"
    "- Use this instead of `find` or `ls` for file discovery.\n"
    "- Supports recursive `**` and standard glob syntax.\n"
    "- Respects `.gitignore` and skips build/vendor dirs (`node_modules`, `.venv`, `.git`) "
    "by default; pass `include_ignored=true` to include ignored/hidden files.\n"
    "- `path` defaults to cwd.\n"
    "- ALWAYS scope `path` to the smallest known project / target "
    "root. Do not glob `$HOME` or `/` — recursive `**` over a home "
    "directory walks tens of thousands of files and stalls the turn."
)


def _is_dangerous_root(root: str) -> bool:
    """Return True if `root` is a directory whose recursive walk is
    almost never what the caller wanted (home, filesystem root,
    common parent dirs that hold everything). Cheap pre-check we run
    before invoking `_glob.glob` with a `**` pattern."""
    try:
        rp = os.path.realpath(root).rstrip("/")
    except Exception:
        return False
    if rp in ("", "/"):
        return True
    home = os.path.expanduser("~").rstrip("/")
    if home and rp == home:
        return True
    return False


def _safe_mtime(path: str) -> float:
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def _discover_with_rg(root: str, pattern: str, *, include_ignored: bool) -> list[str] | None:
    if not shutil.which("rg"):
        return None
    cmd = ["rg", "--files", "--color=never"]
    if include_ignored:
        cmd.extend(["--no-ignore", "--hidden"])
    cmd.extend(["--glob", pattern, "--", root])
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode not in (0, 1):
        return None
    out: list[str] = []
    for line in proc.stdout.splitlines():
        if not line:
            continue
        out.append(line if os.path.isabs(line) else os.path.join(root, line))
    return out


def _discover_with_walk(root: str, pattern: str, *, include_ignored: bool) -> list[str]:
    from ._remote import _glob_regex

    pat_norm = pattern.replace("\\", "/")
    pat_parts = set(pat_norm.split("/"))
    regex = _glob_regex(pat_norm)
    matches: list[str] = []
    for cur_root, dirs, files in os.walk(root):
        if not include_ignored:
            dirs[:] = [
                d for d in dirs
                if d in pat_parts or d not in _SKIP_DIRS
            ]
        for fname in files:
            fp = os.path.join(cur_root, fname)
            rel = os.path.relpath(fp, root).replace(os.sep, "/")
            if regex.match(rel):
                matches.append(fp)
    return matches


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
        include_ignored: Include gitignored and hidden files. Default false.
    """
    from ._remote import is_mesh_uri, mesh_glob, remote_target
    _remote_fs = remote_target()
    if _remote_fs is not None:
        from . import _remote
        return _remote.glob(_remote_fs, pattern, path, include_ignored=include_ignored)
    if is_mesh_uri(path):
        assert path is not None
        return mesh_glob(pattern, path, include_ignored=include_ignored)
    from openprogram.state.worktree.path_resolve import resolve_root
    root, outside_warning = resolve_root(path)
    if not os.path.isabs(root):
        return f"Error: path must be absolute, got {root!r}"
    if not os.path.isdir(root):
        return f"Error: not a directory: {root}"

    # Hard guard: refuse `**`-style recursive walks rooted at $HOME or
    # "/". The LLM occasionally targets these when it has no project
    # root in context; the walk takes minutes, blocks the turn, and
    # produces useless 50k-entry result lists. Force the caller to
    # pick a narrower root instead of silently doing the slow thing.
    if "**" in pattern and _is_dangerous_root(root):
        return (
            f"Error: refusing recursive glob over {root!r}. "
            "Scope `path` to the specific project / directory you "
            "want to search (e.g. the repository root) instead of "
            "$HOME or `/`."
        )

    from openprogram.host.sandbox import validate_read_path
    from ._read_denier import read_denier
    violation = validate_read_path(root)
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

    matches = _discover_with_rg(root, pattern, include_ignored=include_ignored)
    if matches is None:
        matches = _discover_with_walk(root, pattern, include_ignored=include_ignored)
    root_real = os.path.realpath(root)
    inside = []
    for m in matches:
        if not os.path.isfile(m):
            continue
        real = os.path.realpath(m)
        try:
            if os.path.commonpath([root_real, real]) == root_real:
                inside.append(m)
        except ValueError:
            continue
    matches = inside
    # A filename list is itself the leak for `~/.ssh/**` and friends.
    denied = read_denier()
    if denied is not None:
        matches = [m for m in matches if not denied(m)]
    matches.sort(key=_safe_mtime, reverse=True)

    lead = f"{outside_warning}\n" if outside_warning else ""
    if not matches:
        return f"{lead}No matches for {pattern!r} under {root}"
    if len(matches) > 500:
        return f"{lead}# {len(matches)} matches (showing 500 newest)\n" + "\n".join(matches[:500])
    return f"{lead}# {len(matches)} matches\n" + "\n".join(matches)


# Only this implementation reads without effect: a replacement under the same
# name is not let through as an inspection (``permissions.recovery``).
tool_profiles.register(glob_tool.name, tool_profiles.ToolProfile(
    inspects=lambda tool: getattr(tool, "execute", None) is glob_tool.execute,
))
