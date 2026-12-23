"""glob function — find files by name pattern."""

from __future__ import annotations

import os
import subprocess

from openprogram.host._platform.filesystem import (
    deep_directory, exceeds_max_path, filesystem_path, is_directory_link, past_max_path, plain_path,
    resolved_path,
)
from openprogram.host._platform.ripgrep import ripgrep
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
    common parent dirs that hold everything)."""
    try:
        rp = os.path.realpath(root)
    except Exception:
        return False
    stripped = rp.rstrip("/\\")
    if not stripped or os.path.dirname(rp) == rp:
        return True
    rp_norm = os.path.normcase(stripped)
    home_raw = os.path.expanduser("~")
    if home_raw and home_raw != "~":
        for candidate in (os.path.abspath(home_raw), os.path.realpath(home_raw)):
            cand_stripped = candidate.rstrip("/\\")
            if cand_stripped and rp_norm == os.path.normcase(cand_stripped):
                return True
    return False


def _normalize_glob_pattern(pattern: str) -> str:
    pat = pattern.replace("\\", "/").strip()
    while pat.startswith("./"):
        pat = pat[2:]
    return pat.strip("/")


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
    program = ripgrep()
    # Windows starts no program in a folder whose path needs the prefix.
    if not program or exceeds_max_path(root):
        return None
    pat_norm = _normalize_glob_pattern(pattern)
    if not pat_norm:
        return []
    cmd = [program, "--files", "--color=never"]
    if include_ignored:
        cmd.extend(["--no-ignore", "--hidden"])
    if "/" in pat_norm and "**" not in pat_norm:
        cmd.extend(["--max-depth", str(pat_norm.count("/") + 1)])
    cmd.extend(["--glob", pat_norm, "--", "."])
    try:
        proc = subprocess.run(
            cmd,
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode not in (0, 1):
        return None
    out: list[str] = []
    for line in proc.stdout.splitlines():
        if not line:
            continue
        if os.path.isabs(line):
            out.append(os.path.normpath(line))
            continue
        rel = line[2:] if line.startswith(("./", ".\\")) else line
        out.append(os.path.normpath(os.path.join(root, rel)))
    return out


def _discover_with_walk(root: str, pattern: str, *, include_ignored: bool) -> list[str]:
    from ._ignore_files import IgnoreFiles
    from ._remote import _glob_regex

    pat_norm = _normalize_glob_pattern(pattern)
    if not pat_norm:
        return []
    pat_parts = set(pat_norm.split("/"))
    regex = _glob_regex(pat_norm)
    unanchored = "/" not in pat_norm and "**" not in pat_norm
    max_depth = (pat_norm.count("/") + 1) if ("/" in pat_norm and "**" not in pat_norm) else None
    matches: list[str] = []
    # The prefix a deep walk needs on Windows is not part of the answer.
    walked = str(deep_directory(root)) if os.name == "nt" else root
    ignore_files = None if include_ignored else IgnoreFiles(walked)
    for cur_root, dirs, files in os.walk(walked):
        if ignore_files is not None:
            dirs[:], files = ignore_files.keep(cur_root, dirs, files)
        rel_dir = os.path.relpath(cur_root, walked)
        cur_depth = 0 if rel_dir == "." else (rel_dir.count(os.sep) + 1)
        # rg follows no links; ``os.walk`` would enter a junction.
        dirs[:] = [
            d for d in dirs
            if (include_ignored or d in pat_parts or d not in _SKIP_DIRS)
            and not is_directory_link(os.path.join(cur_root, d))
        ]
        if max_depth is not None and cur_depth + 1 >= max_depth:
            dirs[:] = []
        for fname in files:
            fp = os.path.join(cur_root, fname)
            rel = fname if rel_dir == "." else f"{rel_dir.replace(os.sep, '/')}/{fname}"
            if regex.match(rel) or (unanchored and regex.match(fname)):
                matches.append(os.path.normpath(plain_path(fp)))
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
    if not os.path.isdir(filesystem_path(root)):
        return f"Error: not a directory: {root}"

    # Hard guard: refuse recursive walks rooted at $HOME or "/". Note that
    # `rg --files` recurses by default even when `pattern` omits `**`
    # (e.g. `*.py` or `*`).
    pat_norm = _normalize_glob_pattern(pattern)
    if _is_recursive_glob(pat_norm) and _is_dangerous_root(root):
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

    matches = _discover_with_rg(root, pattern, include_ignored=include_ignored)
    if matches is None:
        matches = _discover_with_walk(root, pattern, include_ignored=include_ignored)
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
        return f"{lead}No matches for {pattern!r} under {root}"
    if len(matches) > 500:
        return f"{lead}# {len(matches)} matches (showing 500 newest)\n" + "\n".join(matches[:500])
    return f"{lead}# {len(matches)} matches\n" + "\n".join(matches)


# Only this implementation reads without effect: a replacement under the same
# name is not let through as an inspection (``permissions.recovery``).
tool_profiles.register(glob_tool.name, tool_profiles.ToolProfile(
    inspects=lambda tool: getattr(tool, "execute", None) is glob_tool.execute,
))
