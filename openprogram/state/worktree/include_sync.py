"""``.worktreeinclude`` — copy untracked files a fresh worktree needs.

``git worktree add`` only ever checks out tracked content; local-only
files (``.env``, per-machine certs, ``*.local.json``) never show up in
the new worktree even though the agent's tools immediately need them.

If ``source_repo/.worktreeinclude`` exists, each line is a
gitignore-style pattern (glob, ``**`` recursive glob, directory, ``#``
comment, blank line). After ``git worktree add`` succeeds we resolve
the matching **untracked** paths in ``source_repo`` and copy any that
don't already exist in the new worktree.

No ``.worktreeinclude`` file → :func:`sync_include_files` returns
immediately, zero git calls.

Discovery & tracked-file filtering: instead of running an unpruned
``git ls-files --others`` across ``node_modules/``, ``.venv/``, or
``target/``, we walk ``source_repo`` with directory pruning (skipping
``.git`` always, and heavy artifact directories unless explicitly named
in the manifest, plus pruning subtrees that cannot match anchored
patterns), then filter out tracked files via a targeted index lookup
(``git --literal-pathspecs ls-files -z -- <candidates>``).

Supported pattern syntax (the common subset of gitignore(5) most
``.worktreeinclude`` entries need):

* ``#`` at the start of a line (after stripping whitespace) is a comment.
* Blank lines are ignored.
* ``*``, ``?``, ``[...]`` — standard ``fnmatch`` glob wildcards.
* ``**`` — matches zero or more path segments (e.g. ``**/*.env``,
  ``config/**/*.json``, ``secrets/**``).
* A pattern containing no ``/`` matches the basename anywhere in the
  tree (e.g. ``*.local.json`` matches both ``a.local.json`` and
  ``sub/a.local.json``).
* A pattern containing a ``/`` is anchored to the repo root and
  matched against the full relative path.
* A trailing ``/`` marks a directory pattern — matches everything under
  the matching directory.
* Leading ``/`` is stripped (patterns are always repo-root relative
  here; there's no per-directory ``.gitignore`` nesting to disambiguate).

Not supported: ``!`` negation and character-class edge cases beyond what
``fnmatch`` provides.
"""
from __future__ import annotations

import fnmatch
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from openprogram.host._platform.filesystem import filesystem_path, is_directory_link
from openprogram.host._platform.process_ownership import run_with_deadline

_GIT_TIMEOUT_SECS = 30.0
_GIT_LS_FILES_BATCH = 500
_GIT_LS_FILES_MAX_CHARS = 20_000
_DEFAULT_PRUNE_DIRS = frozenset({
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "target",
    "dist",
    "build",
    ".next",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    ".nox",
    ".gradle",
    ".cargo",
})


@dataclass
class IncludeSyncResult:
    """Outcome of one :func:`sync_include_files` call."""

    copied: list[str] = field(default_factory=list)
    skipped_existing: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)  # (path, reason)

    @property
    def attempted(self) -> bool:
        return bool(self.copied or self.skipped_existing or self.failed)


def _parse_patterns(manifest_text: str) -> list[tuple[str, bool]]:
    """Parse ``.worktreeinclude`` text into ``(pattern, is_dir)``
    pairs, dropping comments and blank lines. See module docstring for
    the supported syntax."""
    patterns: list[tuple[str, bool]] = []
    for raw in manifest_text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        is_dir = line.endswith("/")
        if is_dir:
            line = line.rstrip("/")
        line = line.lstrip("/")
        if line:
            patterns.append((line, is_dir))
    return patterns


def _match_segments(
    path_parts: tuple[str, ...],
    pat_parts: tuple[str, ...],
    *,
    is_dir: bool,
) -> bool:
    """Match POSIX path segments against pattern segments with ``**`` support."""
    n_path = len(path_parts)
    n_pat = len(pat_parts)
    memo: dict[tuple[int, int], bool] = {}

    def _dp(si: int, pi: int) -> bool:
        key = (si, pi)
        cached = memo.get(key)
        if cached is not None:
            return cached
        if pi == n_pat:
            res = si < n_path if is_dir else si == n_path
        elif pat_parts[pi] == "**":
            res = _dp(si, pi + 1) or (si < n_path and _dp(si + 1, pi))
        else:
            res = (
                si < n_path
                and fnmatch.fnmatch(path_parts[si], pat_parts[pi])
                and _dp(si + 1, pi + 1)
            )
        memo[key] = res
        return res

    return _dp(0, 0)


def _matches(rel_path: str, patterns: list[tuple[str, bool]]) -> bool:
    """True if ``rel_path`` (posix-style, relative to repo root)
    matches any manifest pattern."""
    parts = PurePosixPath(rel_path).parts
    if not parts:
        return False
    for pattern, is_dir in patterns:
        if "/" in pattern:
            pat_parts = tuple(p for p in pattern.split("/") if p)
            if pat_parts and _match_segments(parts, pat_parts, is_dir=is_dir):
                return True
        else:
            if pattern == "**":
                if not is_dir or len(parts) > 1:
                    return True
                continue
            if is_dir:
                if any(fnmatch.fnmatch(part, pattern) for part in parts[:-1]):
                    return True
            elif fnmatch.fnmatch(parts[-1], pattern):
                return True
    return False


def _explicitly_named_prune_dirs(patterns: list[tuple[str, bool]]) -> frozenset[str]:
    """Heavy artifact directories explicitly named in the manifest (never ``.git``)."""
    allowed: set[str] = set()
    for pattern, _is_dir in patterns:
        for seg in pattern.split("/"):
            if seg and seg != ".git" and seg in _DEFAULT_PRUNE_DIRS:
                allowed.add(seg)
    return frozenset(allowed)


def _dir_may_match_pattern(
    dir_parts: tuple[str, ...],
    pat_parts: tuple[str, ...],
    *,
    is_dir: bool,
) -> bool:
    """Whether any descendant under ``dir_parts`` could match one anchored pattern."""
    n_dir = len(dir_parts)
    n_pat = len(pat_parts)
    memo: dict[tuple[int, int], bool] = {}

    def _can_prefix(di: int, pi: int) -> bool:
        key = (di, pi)
        cached = memo.get(key)
        if cached is not None:
            return cached
        if pi < n_pat and pat_parts[pi] == "**":
            res = True
        elif di == n_dir:
            res = True if is_dir else pi < n_pat
        elif pi == n_pat:
            res = is_dir
        else:
            res = fnmatch.fnmatch(dir_parts[di], pat_parts[pi]) and _can_prefix(di + 1, pi + 1)
        memo[key] = res
        return res

    return _can_prefix(0, 0)


def _dir_may_match(dir_parts: tuple[str, ...], patterns: list[tuple[str, bool]]) -> bool:
    """Whether any descendant path under ``dir_parts`` could match at least one pattern."""
    for pattern, is_dir in patterns:
        if "/" not in pattern:
            return True
        pat_parts = tuple(p for p in pattern.split("/") if p)
        if pat_parts and _dir_may_match_pattern(dir_parts, pat_parts, is_dir=is_dir):
            return True
    return False


def _walk_matching_candidates(
    source_repo: Path,
    patterns: list[tuple[str, bool]],
) -> list[str]:
    """Walk ``source_repo`` with directory pruning, returning matching POSIX relative paths."""
    allowed_prune = _explicitly_named_prune_dirs(patterns)
    prune_dirs = (_DEFAULT_PRUNE_DIRS - allowed_prune) | {".git"}
    candidates: list[str] = []
    root_str = os.fspath(source_repo)

    for dirpath, dirnames, filenames in os.walk(root_str, followlinks=False):
        rel_dir = os.path.relpath(dirpath, root_str)
        prefix_parts = () if rel_dir == "." else tuple(rel_dir.replace(os.sep, "/").split("/"))

        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            full_dir = os.path.join(dirpath, d)
            child_parts = (*prefix_parts, d)
            child_rel = "/".join(child_parts)
            # Symlinks to directories and Windows NTFS junctions are leaf
            # entries (never traversed); check them directly against the
            # manifest just like git ls-files.
            if os.path.islink(full_dir) or is_directory_link(full_dir):
                if _matches(child_rel, patterns):
                    candidates.append(child_rel)
                continue
            if d in prune_dirs:
                continue
            if not _dir_may_match(child_parts, patterns):
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            rel = "/".join((*prefix_parts, fname))
            if _matches(rel, patterns):
                candidates.append(rel)

    return candidates


def _batch_paths(
    paths: list[str],
    *,
    max_items: int = _GIT_LS_FILES_BATCH,
    max_chars: int = _GIT_LS_FILES_MAX_CHARS,
) -> list[list[str]]:
    """Split ``paths`` into argv-safe batches bounded by item count and command-line length."""
    batches: list[list[str]] = []
    cur: list[str] = []
    cur_chars = 0
    for path in paths:
        cost = len(path) + 1
        if cur and (len(cur) >= max_items or cur_chars + cost > max_chars):
            batches.append(cur)
            cur = []
            cur_chars = 0
        cur.append(path)
        cur_chars += cost
    if cur:
        batches.append(cur)
    return batches


def _filter_out_tracked(
    source_repo: str,
    candidates: list[str],
) -> tuple[list[str], str | None]:
    """Remove git-tracked paths from ``candidates`` via targeted ``git ls-files`` queries."""
    if not candidates:
        return [], None
    from openprogram.state.files.git_long_paths import LONG_PATH_OPTIONS

    tracked: set[str] = set()
    git_env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
    for batch in _batch_paths(candidates):
        try:
            proc = run_with_deadline(
                ["git", *LONG_PATH_OPTIONS, "--literal-pathspecs", "ls-files", "-z", "--", *batch],
                cwd=source_repo,
                timeout=_GIT_TIMEOUT_SECS,
                stdin=subprocess.DEVNULL,
                env=git_env,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            return [], f"git ls-files failed: {e}"
        if proc.returncode != 0:
            return [], (
                f"git ls-files failed (rc={proc.returncode}): "
                f"{proc.stderr.decode(errors='replace').strip()}"
            )
        for raw in proc.stdout.split(b"\x00"):
            if raw:
                tracked.add(raw.decode(errors="replace"))
    return [p for p in candidates if p not in tracked], None


def sync_include_files(source_repo: str, worktree_path: str) -> IncludeSyncResult:
    """Copy files named by ``source_repo/.worktreeinclude`` into
    ``worktree_path``.

    * Only **untracked** paths in ``source_repo`` are ever candidates
      (pruned walk + targeted ``git ls-files`` tracked check) — tracked
      files are already checked out by ``git worktree add`` itself.
    * A destination path that already exists is left alone.
    * Symlinks are copied as links, not followed.
    * File permissions are preserved (``shutil.copy2``).
    * One file's failure is recorded and does not stop the rest.
    """
    result = IncludeSyncResult()
    src_root = Path(source_repo)
    manifest = src_root / ".worktreeinclude"
    if not manifest.is_file():
        return result

    try:
        patterns = _parse_patterns(manifest.read_text(errors="replace", encoding="utf-8"))
    except OSError as e:
        result.failed.append((".worktreeinclude", f"could not read manifest: {e}"))
        return result
    if not patterns:
        return result

    candidates = _walk_matching_candidates(src_root, patterns)
    if not candidates:
        return result

    rel_paths, git_err = _filter_out_tracked(source_repo, candidates)
    if git_err is not None:
        result.failed.append((".worktreeinclude", git_err))
        return result

    dst_root = Path(worktree_path)
    for rel in rel_paths:
        src = Path(filesystem_path(src_root / rel))
        dst = Path(filesystem_path(dst_root / rel))
        try:
            if dst.exists() or dst.is_symlink():
                result.skipped_existing.append(rel)
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.is_symlink():
                link_target = os.readlink(src)
                # Windows makes a file link unless told the target is a
                # directory, and a file link to a directory cannot be opened.
                os.symlink(link_target, dst, target_is_directory=src.is_dir())
            else:
                shutil.copy2(src, dst, follow_symlinks=False)
            result.copied.append(rel)
        except OSError as e:
            result.failed.append((rel, str(e)))

    return result


__all__ = ["IncludeSyncResult", "sync_include_files"]
