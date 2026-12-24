"""Review diff and bounded workspace content implementation."""
from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import stat
import tempfile
import time
from pathlib import Path
from typing import Any

from . import shared as _shared
from .shared import _MAX_DIFF_BYTES
from .shared import _MAX_DIFF_LINE_BYTES
from .shared import _MAX_DIFF_LINES
from .shared import _MAX_DIFF_PAGE_BYTES
from .shared import _setting


def _project_root(session_id: str) -> Path | None:
    return _shared._project_root(session_id)


from .diff_shared import _file_lines
from .diff_shared import _same_state
from .diff_shared import _state_bytes
from .diff_shared import _unified_diff
from .machine_folder import MachineFolder, project_folder
from .scope import _OutputLimitError
from .scope import _ReviewContentBudget
from .scope import _active_nodes
from .scope import _get_review_cursor
from .scope import _get_review_snapshot
from .scope import _manifest_mutations
from .scope import _new_review_cursor
from .scope import _open_session
from .scope import _scope_payload


def _git_output(
    root: Path,
    *args: str,
    timeout: float = 8.0,
    max_bytes: int = 8 * 1024 * 1024,
    input_data: bytes | None = None,
) -> bytes:
    if isinstance(root, MachineFolder):
        output = root.git(*args, timeout=timeout, input_data=input_data)
        if len(output) > max_bytes:
            raise _OutputLimitError("git output exceeds review limit")
        return output
    from openprogram.host._platform.git_locks import READ_WITHOUT_LOCKS, let_git_end, remove_locks_left_by
    from openprogram.host._platform.process_ownership import ProcessTreeOwner
    from openprogram.state.store.project import git_programs
    words, more = git_programs.reading(root, args)
    command = ["git", "-C", str(root), *words]
    started = time.time()
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr, tempfile.TemporaryFile() as stdin:
        if input_data is not None:
            stdin.write(input_data)
            stdin.seek(0)
        tree = ProcessTreeOwner()  # On Windows git.exe is a launcher whose child does the work.
        process = tree.popen(
            command,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            env={**os.environ, **READ_WITHOUT_LOCKS, **more},
        )

        def stop() -> None:
            let_git_end(process)
            if not tree.terminate():
                process.kill()
            process.wait()
            remove_locks_left_by(command, since=started)

        # Most of these end within a few milliseconds, and a review runs a
        # dozen of them one after the other.
        deadline, pause = time.monotonic() + timeout, 0.0005
        while process.poll() is None:
            if os.fstat(stdout.fileno()).st_size > max_bytes:
                stop()
                raise _OutputLimitError("git output exceeds review limit")
            if time.monotonic() >= deadline:
                stop()
                raise TimeoutError("git command timed out")
            time.sleep(pause)
            pause = min(pause * 1.5, 0.01)
        tree.release()
        if process.returncode != 0:
            stderr.seek(0)
            raise OSError(stderr.read(64 * 1024).decode("utf-8", errors="replace").strip())
        if os.fstat(stdout.fileno()).st_size > max_bytes:
            raise _OutputLimitError("git output exceeds review limit")
        stdout.seek(0)
        return stdout.read(max_bytes + 1)


def _checkout_prefix(root: Path) -> str:
    """Where the project's folder is in its Git checkout: "pkg/app/", or ""
    at the top. A status and a patch name files from the top."""
    return _git_output(root, *_PREFIX).decode("utf-8", errors="replace").removesuffix("\n")


# The index and tree entry of a submodule: the id is a commit of that other
# repository, so this one has no object for it.
_SUBMODULE_MODE = b"160000"
# ls-tree and ls-files name every file of the project, changed or not: about
# 100 bytes each.
_MAX_FILE_LIST_BYTES = 64 * 1024 * 1024


def _git_entries(vector: bytes) -> dict[str, tuple[bytes, bytes]]:
    """The mode and the object of each path that ``ls-tree -z`` or ``ls-files --stage -z`` printed."""
    result = {}
    for record in vector.split(b"\0"):
        if not record:
            continue
        header, path = record.split(b"\t", 1)
        fields = header.split()
        # ls-tree: mode kind oid; ls-files: mode oid stage.
        oid = fields[2] if fields[1] in {b"blob", b"tree", b"commit"} else fields[1]
        result.setdefault(path.decode("utf-8", errors="replace"), (fields[0], oid))
    return result


#: What a listing asks Git whatever has changed. On another machine one command answers all of it.
_PREFIX = ("rev-parse", "--show-prefix")
_STATUS = ("status", "--porcelain=v1", "-z", "--untracked-files=all", "--", ".")
_HEAD = ("rev-parse", "--revs-only", "HEAD", "HEAD^{tree}")
_INDEX = ("ls-files", "--stage", "-z")
_TREE_THERE = ("ls-tree", "-r", "-z", "HEAD")
_AUTOCRLF = ("config", "--default", "false", "--get", "core.autocrlf")


def _line_counts(segment: str) -> tuple[str, ...]:
    # Without a commit named, --cached is against HEAD, or against nothing
    # before the first commit.
    return "diff", "--relative", "--numstat", "-z", *(("--cached",) if segment == "staged" else ()), "--"


def _workspace_git_states(root, head, index_vector, files, budget):
    """Read immutable Git objects in batches, not processes per changed file."""
    # There the tree was read together with the commit itself.
    tree_args = _TREE_THERE if isinstance(root, MachineFolder) else (*_TREE_THERE[:-1], head)
    tree_vector = _git_output(root, *tree_args, max_bytes=_MAX_FILE_LIST_BYTES) if head else b""
    tree, index = _git_entries(tree_vector), _git_entries(index_vector)
    pairs = [(tree.get(row.get("old_rel") or row["rel"]), index.get(row["rel"]))
             for row in files]
    ids = sorted({entry[1] for pair in pairs for entry in pair if entry and entry[0] != _SUBMODULE_MODE})
    sizes = {}
    if ids:
        metadata = _git_output(root, "cat-file", "--batch-check", input_data=b"\n".join(ids) + b"\n")
        for line in metadata.splitlines():
            # "<oid> <kind> <size>", or "<oid> missing": then this file has no
            # diff, and the others still do.
            oid, kind, *size = line.split()
            sizes[oid] = (kind, int(size[0]) if size else 0)
    wanted = set()
    for pair in pairs:
        for entry in pair:
            if entry and entry[1] in sizes:
                kind, size = sizes[entry[1]]
                if kind == b"blob" and size <= _MAX_DIFF_BYTES:
                    budget.reserve(size)
                    wanted.add(entry[1])
    contents = {}
    if wanted:
        ordered = sorted(wanted)
        limit = sum(sizes[oid][1] + len(oid) + 64 for oid in ordered)
        raw = _git_output(root, "cat-file", "--batch", max_bytes=limit,
                          input_data=b"\n".join(ordered) + b"\n")
        position = 0
        for expected in ordered:
            end = raw.index(b"\n", position)
            oid, kind, size_text = raw[position:end].split()
            size = int(size_text)
            if oid != expected or kind != b"blob" or size != sizes[oid][1]:
                raise OSError("git batch response changed")
            position = end + 1
            content = raw[position:position + size]
            if len(content) != size or raw[position + size:position + size + 1] != b"\n":
                raise OSError("truncated git batch response")
            contents[oid] = content
            position += size + 1

    def state(entry, is_index):
        if entry is None:
            return {"kind": "absent"}, None
        mode, oid = entry
        if mode == _SUBMODULE_MODE:
            return {"kind": "submodule", "commit": oid.decode()}, None
        kind, size = sizes[oid]
        if kind != b"blob":
            return {"kind": "unavailable"}, None
        content = contents.get(oid)
        digest = ("git:" + oid.decode() if is_index or content is None else
                  "sha256:" + hashlib.sha256(content).hexdigest())
        return {"kind": "blob", "digest": digest, "mode": mode.decode(), "size": size}, content

    return [(state(base, False), state(index_entry, True)) for base, index_entry in pairs]


def _eol_actions(root: Path, rels: list[str]) -> dict[str, str]:
    """How Git cleans each path's line endings: "text", "auto" or "".

    Follows Git's rules: a ``text``/``-text``/``eol`` attribute decides,
    otherwise ``core.autocrlf`` true or input means "auto".
    """
    if not rels:
        return {}
    try:
        autocrlf = _git_output(root, *_AUTOCRLF).decode().strip().lower()
        raw = _git_output(
            root, "check-attr", "-z", "--stdin", "text", "eol",
            input_data=b"\0".join(rel.encode() for rel in rels) + b"\0",
        )
    except (OSError, ValueError):
        return {}
    attributes: dict[str, dict[str, str]] = {}
    fields = raw.split(b"\0")
    for at in range(0, len(fields) - 2, 3):
        path, name, value = (field.decode("utf-8", errors="replace") for field in fields[at:at + 3])
        attributes.setdefault(path, {})[name] = value
    default = "auto" if autocrlf in {"true", "input"} else ""
    actions = {}
    for rel in rels:
        text = attributes.get(rel, {}).get("text", "unspecified")
        eol = attributes.get(rel, {}).get("eol", "unspecified")
        actions[rel] = (
            "" if text == "unset"
            else "text" if text == "set"
            else "auto" if text == "auto"
            else "text" if eol != "unspecified"
            else default
        )
    return actions


def _clean_worktree(content: bytes | None, action: str, index: bytes | None) -> bytes | None:
    """The working file as Git compares it with the index (CRLF cleaned to LF)."""
    if not content or not action or b"\0" in content or b"\r\n" not in content:
        return content
    # Like Git, "auto" leaves a file alone whose indexed form has CRs.
    if action == "auto" and index and b"\r" in index:
        return content
    return content.replace(b"\r\n", b"\n")


def _untracked_stats(path: Path) -> tuple[int | None, int | None, bool, str]:
    try:
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode):
            return None, None, False, "symlink"
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_DIFF_BYTES:
            return None, 0, False, "large"
        return _new_file_stats(path.read_bytes())
    except OSError:
        return None, None, False, "unavailable"


def _new_file_stats(raw: bytes) -> tuple[int | None, int | None, bool, str]:
    if b"\0" in raw:
        return None, None, True, "binary"
    return len(_file_lines(raw)), 0, False, "available"


def _new_file_stats_there(state: dict, raw: bytes | None) -> tuple[int | None, int | None, bool, str]:
    """:func:`_untracked_stats` for a file read on its machine."""
    if raw is not None:
        return _new_file_stats(raw)
    if state.get("kind") == "regular":
        return None, 0, False, "large"
    return None, None, False, "symlink" if state.get("kind") == "symlink" else "unavailable"


def _workspace_identity(path: Path) -> dict:
    try:
        info = os.lstat(path)
        kind = (
            "regular" if stat.S_ISREG(info.st_mode)
            else "symlink" if stat.S_ISLNK(info.st_mode)
            else "other"
        )
        return {
            "kind": kind,
            "dev": info.st_dev,
            "ino": info.st_ino,
            "size": info.st_size,
            "mtime_ns": info.st_mtime_ns,
        }
    except FileNotFoundError:
        return {"kind": "absent"}
    except OSError:
        return {"kind": "unavailable"}


def _workspace_content_state(
    root: Path, rel: str, budget: _ReviewContentBudget | None = None,
) -> tuple[dict, bytes | None]:
    from openprogram.host._platform.filesystem import (
        directory_handle,
        directory_child,
        directory_close,
        directory_read_file,
    )

    try:
        relative = Path(rel)
        if relative.is_absolute() or ".." in relative.parts or not relative.name:
            raise OSError("unsafe workspace path")
        descriptor = directory_handle(root)
        try:
            for component in relative.parts[:-1]:
                child = directory_child(descriptor, component)
                directory_close(descriptor)
                descriptor = child
            file_descriptor = directory_read_file(descriptor, relative.name)
            try:
                info = os.fstat(file_descriptor)
                identity = {
                    "kind": (
                        "regular" if stat.S_ISREG(info.st_mode)
                        else "symlink" if stat.S_ISLNK(info.st_mode) else "other"
                    ),
                    "dev": info.st_dev, "ino": info.st_ino,
                    "size": info.st_size, "mtime_ns": info.st_mtime_ns,
                }
                if identity["kind"] != "regular":
                    return identity, None
                reserved = info.st_size <= _MAX_DIFF_BYTES
                reserved_size = info.st_size if reserved and budget is not None else 0
                if reserved and budget is not None:
                    budget.reserve(info.st_size)
                chunks: list[bytes] = []
                digest = hashlib.sha256()
                total = 0
                try:
                    while True:
                        chunk = os.read(file_descriptor, 64 * 1024)
                        if not chunk:
                            break
                        digest.update(chunk)
                        total += len(chunk)
                        if reserved and total <= info.st_size:
                            chunks.append(chunk)
                        elif reserved:
                            chunks.clear()
                            reserved = False
                except Exception:
                    if reserved_size:
                        budget.release(reserved_size)
                    raise
                state = {
                    **identity,
                    "digest": "sha256:" + digest.hexdigest(),
                    "mode": format(stat.S_IMODE(info.st_mode), "04o"),
                }
                if total != info.st_size:
                    if reserved_size:
                        budget.release(reserved_size)
                    return state, None
                return state, b"".join(chunks) if reserved else None
            finally:
                os.close(file_descriptor)
        finally:
            directory_close(descriptor)
    except _OutputLimitError:
        raise
    except FileNotFoundError:
        return {"kind": "absent"}, None
    except OSError:
        return {"kind": "unavailable"}, None


def _staging_allowed(session_id: str, root: Path | MachineFolder) -> bool:
    """Staging edits the Git index of the checkout the conversation works in:
    the one of ``root`` on its machine, or for a folder on this computer the
    one here, which a conversation that runs elsewhere does not see."""
    if isinstance(root, MachineFolder):
        return True
    from openprogram.host.machines import MachineError, resolve_for_session

    try:
        return resolve_for_session(session_id).is_local
    except MachineError:
        # Its machine was removed, is switched off or runs no commands: the
        # project is on a machine, so it is not a local one.
        return False


def _workspace_changes(root: Path | MachineFolder, segment: str) -> tuple[list[dict], dict, dict]:
    """The changed files of one side, what pins their snapshot, and the
    contents it keeps for diffs and staging."""
    there = isinstance(root, MachineFolder)
    prefix = _checkout_prefix(root)
    raw_status = _git_output(root, *_STATUS)
    raw_stats = _git_output(root, *_line_counts(segment))
    stats: dict[str, tuple[int | None, int | None, str | None]] = {}
    stat_chunks = raw_stats.decode("utf-8", errors="replace").split("\0")
    stat_position = 0
    while stat_position < len(stat_chunks):
        header = stat_chunks[stat_position]
        stat_position += 1
        if not header:
            continue
        parts = header.split("\t", 2)
        if len(parts) != 3:
            continue
        added = int(parts[0]) if parts[0].isdigit() else None
        removed = int(parts[1]) if parts[1].isdigit() else None
        if parts[2]:
            stats[parts[2]] = (added, removed, None)
            continue
        if stat_position + 1 >= len(stat_chunks):
            break
        old_rel = stat_chunks[stat_position]
        new_rel = stat_chunks[stat_position + 1]
        stat_position += 2
        stats[new_rel] = (added, removed, old_rel)
    chunks = raw_status.decode("utf-8", errors="replace").split("\0")
    files = []
    position = 0
    while position < len(chunks):
        chunk = chunks[position]
        position += 1
        if len(chunk) < 4:
            continue
        code, rel = chunk[:2], chunk[3:].removeprefix(prefix)
        old_rel = None
        if "R" in code or "C" in code:
            old_rel = chunks[position].removeprefix(prefix) if position < len(chunks) else None
            position += 1
        # X is the index against HEAD, Y the working tree against the index.
        side = code[0] if segment == "staged" else code[1]
        if code == "??":
            side = "?" if segment == "unstaged" else " "
        if side in {" ", "!"} or (segment == "staged" and side == "?"):
            continue
        if side not in {"R", "C"}:
            old_rel = None
        added, removed, stat_old_rel = stats.get(rel, (0, 0, old_rel))
        old_rel = (stat_old_rel or old_rel) if side in {"R", "C"} else None
        binary = added is None or removed is None
        diff_state = "binary" if binary else "available"
        if code == "??" and not there:
            added, removed, binary, diff_state = _untracked_stats(root / rel)
        op = (
            "rename" if side == "R"
            else "add" if side in {"?", "A", "C"}
            else "delete" if side == "D"
            else "modify"
        )
        files.append({
            "path": str(root / rel), "rel": rel, "op": op,
            "added": added, "removed": removed, "binary": binary,
            "diff_state": diff_state, "recoverability": "unavailable",
            "unavailable_reason": "workspace_scope", "turn_ids": [],
            "status_code": code,
            "old_rel": old_rel,
            "workspace_identity": {} if there else _workspace_identity(root / rel),
        })
    if len(files) > _setting("_MAX_REVIEW_SNAPSHOT_ITEMS"):
        raise _OutputLimitError("too many changed files")
    # The commit checked out and its tree; a new repository has neither yet.
    head_identity, head_tree_identity = _git_output(root, *_HEAD).decode().split() or ("", "")
    index_vector = _git_output(root, *_INDEX, max_bytes=_MAX_FILE_LIST_BYTES)
    index_identity = "sha256:" + hashlib.sha256(index_vector).hexdigest()
    candidate_states: dict[str, dict] = {}
    snapshot_basis = []
    content_budget = _ReviewContentBudget(_setting("_MAX_REVIEW_SNAPSHOT_BYTES"))
    read_there: dict[str, tuple[dict, bytes | None]] = {}
    if there:
        read_there = root.contents([row["rel"] for row in files], largest=_MAX_DIFF_BYTES,
                                   most=_setting("_MAX_REVIEW_SNAPSHOT_BYTES"))
        for row in files:
            state, content = read_there[row["rel"]]
            content_budget.reserve(len(content or b""))
            if row["status_code"] == "??":
                row["added"], row["removed"], row["binary"], row["diff_state"] = _new_file_stats_there(state, content)
    git_states = _workspace_git_states(root, head_identity, index_vector, files, content_budget)
    eol_actions = _eol_actions(root, [row["rel"] for row in files])
    for row, (base_pair, index_pair) in zip(files, git_states):
        base, base_content = base_pair
        index, index_content = index_pair
        worktree, worktree_content = read_there[row["rel"]] if there else _workspace_content_state(
            root, row["rel"], content_budget,
        )
        row.update({"base": base, "index": index, "worktree": worktree})
        before, after = (base, index) if segment == "staged" else (index, worktree)
        if "submodule" in {before.get("kind"), after.get("kind")}:
            row["diff_state"] = "submodule"
        elif (
            (base.get("kind") == "blob" and base_content is None)
            or (index.get("kind") == "blob" and index_content is None)
            or (worktree.get("kind") == "regular" and worktree_content is None)
        ):
            row["diff_state"] = "large"
            row["binary"] = False
        # Preserve the old field used by the workspace diff boundary.
        row["workspace_identity"] = {
            key: value for key, value in worktree.items()
            if key in {"kind", "dev", "ino", "size", "mtime_ns"}
        }
        candidate_states[row["path"]] = {
            "base": b"" if base.get("kind") == "absent" else base_content,
            "index": b"" if index.get("kind") == "absent" else index_content,
            # Compared the way Git does, so a CRLF checkout of an LF
            # blob is not a change on every line.
            "worktree": b"" if worktree.get("kind") == "absent" else _clean_worktree(
                worktree_content, eol_actions.get(row["rel"], ""), index_content,
            ),
        }
        snapshot_basis.append({
            key: row.get(key)
            for key in ("path", "rel", "old_rel", "status_code", "base", "index", "worktree")
        })
    # What a submodule has checked out shows in no file of this checkout.
    submodules = [row["rel"] for row in files if row["diff_state"] == "submodule"]
    checked_out = _git_output(
        root, "--literal-pathspecs", "diff", "--submodule=short", "--no-ext-diff", "--", *submodules,
    ) if submodules and segment == "unstaged" else b""
    identity = {
        "head_identity": head_identity,
        "head_tree_identity": head_tree_identity,
        "index_identity": index_identity,
    }
    basis = {**identity, "submodules": hashlib.sha256(checked_out).hexdigest(), "candidates": snapshot_basis}
    return files, basis, {"workspace": {"root": str(root), **identity, "candidates": candidate_states}}


def _unlisted_scope(segment: str, reason: str | None, error: str) -> dict:
    return {
        "status": "unavailable", "scope": segment, "source": "git",
        "files": [], "file_count": 0, "reason": reason, "error": error,
    }


def _no_checkout(root: Path | MachineFolder | None, segment: str) -> tuple[str | None, str] | None:
    """Why ``root`` has no uncommitted changes to list, or None when Git can be asked."""
    if isinstance(root, MachineFolder):
        return root.problem((_PREFIX, _STATUS, _line_counts(segment), _HEAD, _INDEX, _TREE_THERE, _AUTOCRLF))
    if root is None or not root.is_dir():
        return "no_folder", "the folder is not on this computer"
    if not any((place / ".git").exists() for place in (root, *root.parents)):
        return "no_repository", "workspace is not a Git repository"
    return None


def _workspace_scope(
    session_id: str, *, segment: str = "unstaged", folder: Path | MachineFolder | None = None,
    category: str = "All", query: str = "", sort: str = "path",
) -> dict:
    """Uncommitted changes in one folder, the project's or the conversation's
    other ``folder``, one side at a time.

    ``segment`` "unstaged" lists the working tree against the index (with
    untracked files); "staged" lists the index against HEAD. The folder can
    be inside a larger checkout; names are then relative to the folder, and
    changes outside it are left out.

    A scope that cannot be listed names the ``reason`` the pane gives:
    "no_folder", "no_repository", "unreachable" (its machine), "too_many_changes" or "git_refused".
    A listing that ran out of time has none, and the pane asks again.
    """
    if segment not in {"unstaged", "staged"}:
        raise ValueError(f"unknown workspace segment {segment!r}")
    root = folder or _project_root(session_id) or project_folder(session_id)
    try:
        problem = _no_checkout(root, segment)
    except ConnectionError as exc:
        problem = "unreachable", str(exc)
    if problem:
        reason, error = problem
    else:
        try:
            files, basis, contents = _workspace_changes(root, segment)
        except _OutputLimitError:
            reason, error = "too_many_changes", "REVIEW_SNAPSHOT_LIMIT"
        except ConnectionError as exc:
            reason, error = "unreachable", str(exc)
        except TimeoutError as exc:
            reason, error = None, str(exc)
        except (OSError, ValueError) as exc:
            reason, error = "git_refused", str(exc)
        else:
            return _scope_payload(
                segment, "git", files,
                root=str(root), ignored_policy="exclude_standard",
                staging=_staging_allowed(session_id, root),
                category=category,
                query=query,
                sort=sort,
                _snapshot_owner={"session_id": session_id, "root": str(root)},
                _snapshot_basis=basis,
                _snapshot_store=contents,
            )
    return _unlisted_scope(segment, reason, error)


def _render_diff(
    session_dir: Path,
    before_turn: str,
    before: dict,
    after_turn: str,
    after: dict,
    path: str,
    cursor: int = 0,
) -> dict:
    try:
        before_raw, before_state = _state_bytes(session_dir, before_turn, before)
        after_raw, after_state = _state_bytes(session_dir, after_turn, after)
    except OSError as exc:
        return {"diff": "", "diff_state": "unavailable", "error": str(exc)}
    state = before_state if before_state != "available" else after_state
    if state != "available":
        return {"diff": "", "diff_state": state}
    name = os.path.basename(path)
    page = _page_diff_lines(_unified_diff(before_raw, after_raw, f"a/{name}", f"b/{name}"), cursor)
    # A command can change only the permission bits, and the diff has no line then.
    modes = [before.get("mode"), after.get("mode")]
    return {**page, "modes": modes} if all(modes) and modes[0] != modes[1] else page


_HUNK_HEADER = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _rest_of_side(start: int, count: int, skipped: int) -> str:
    """One side of a hunk in a header for the lines after ``skipped``. A side
    without lines is named by the line before it (unified diff rule)."""
    left = count - skipped
    return f"{start + skipped - (count > 0 and left == 0)},{left}"


def _page_diff_lines(lines, cursor: int = 0) -> dict:
    """One page of one file's diff, from line ``cursor`` on. A page that
    begins inside a hunk is ``continued``: it opens with a header for what
    is left of that hunk."""
    start = max(0, cursor)
    page: list[str] = []
    byte_count = 0
    has_more = False
    consumed = 0
    continued = False
    # The hunk the page begins in, if any: its header's numbers, and how many
    # lines of each side are on earlier pages. Only the header's counts tell
    # where it ends: a removed "-- note" begins like a file header.
    old_start = old_count = new_start = new_count = old_skipped = new_skipped = 0
    for index, line in enumerate(lines):
        if index < start:
            header = _HUNK_HEADER.match(line)
            if header:
                old_start, old_count, new_start, new_count = (int(value or 1) for value in header.groups())
                old_skipped = new_skipped = 0
            else:
                old_skipped += not line.startswith("+")
                new_skipped += not line.startswith("-")
            continue
        if index == start and (old_skipped < old_count or new_skipped < new_count):
            continued = True
            old = _rest_of_side(old_start, old_count, old_skipped)
            new = _rest_of_side(new_start, new_count, new_skipped)
            page.append(f"@@ -{old} +{new} @@\n")
            byte_count += len(page[0])
        encoded_size = len(line.encode("utf-8", errors="replace"))
        if encoded_size > _MAX_DIFF_LINE_BYTES:
            return {"diff": "", "diff_state": "large_line", "cursor": start}
        if len(page) >= _MAX_DIFF_LINES or byte_count + encoded_size > _MAX_DIFF_PAGE_BYTES:
            has_more = True
            break
        page.append(line)
        byte_count += encoded_size
        consumed += 1
    return {
        "diff": "".join(page),
        "diff_state": "available",
        "cursor": start,
        "next_cursor": start + consumed if has_more else None,
        "prev_cursor": None,
        "line_count": len(page),
        "continued": continued,
    }


def _review_turn_file_diff(
    session_id: str, member: dict, path: str, cursor: int = 0,
) -> dict:
    first_turn = str(member.get("first_turn_id") or "")
    last_turn = str(member.get("last_turn_id") or "")
    if not first_turn or not last_turn:
        return {"diff": "", "diff_state": "unavailable", "error": "turn lineage is unavailable"}
    opened = _open_session(session_id)
    if opened is None:
        return {"diff": "", "diff_state": "unavailable", "error": "unknown session"}
    _store, _git, _index, session_dir = opened
    first = next(
        (row for row in _manifest_mutations(session_dir, first_turn) if row.get("path") == path),
        None,
    )
    last = next(
        (row for row in _manifest_mutations(session_dir, last_turn) if row.get("path") == path),
        None,
    )
    if first is None or last is None:
        return {"diff": "", "diff_state": "unavailable", "error": "turn lineage is unavailable"}
    return _render_diff(
        session_dir,
        first_turn,
        first.get("before") or {},
        last_turn,
        last.get("after") or {},
        path,
        cursor,
    )


def _branch_file_diff(session_id: str, path: str, cursor: int = 0) -> dict:
    opened = _open_session(session_id)
    if opened is None:
        return {"diff": "", "diff_state": "unavailable", "error": "unknown session"}
    _store, _git, index, session_dir = opened
    states = []
    active_llm = [
        node for node in reversed(_active_nodes(index))
        if node.role == "llm" and not (node.metadata or {}).get("reverted")
    ]
    from openprogram.runtime.conversation.rewinds.history_ownership import owned_change_set_closure

    ownership = owned_change_set_closure(
        session_id, [node.id for node in active_llm],
    )
    producer_nodes = active_llm + [
        index.nodes_by_id[turn_id]
        for turn_id in ownership["owned_turn_ids"]
        if turn_id in index.nodes_by_id
    ]
    producer_nodes.sort(key=lambda node: node.seq)
    states = [
        (node.id, mutation)
        for node in producer_nodes
        if node.role == "llm"
        for mutation in _manifest_mutations(session_dir, node.id)
        if mutation.get("path") == path
    ]
    if states and all(
        isinstance(mutation.get("mutation_sequence"), int)
        for _turn_id, mutation in states
    ):
        states.sort(key=lambda item: item[1]["mutation_sequence"])
    if not states:
        return {"diff": "", "diff_state": "unavailable", "error": f"{path!r} not on current branch"}
    for (_prior_turn, prior), (_next_turn, following) in zip(states, states[1:]):
        if not _same_state(prior.get("after") or {}, following.get("before") or {}):
            return {"diff": "", "diff_state": "unavailable", "error": "branch mutation journal is discontinuous"}
    first_turn, first = states[0]
    last_turn, last = states[-1]
    return _render_diff(
        session_dir, first_turn, first.get("before") or {},
        last_turn, last.get("after") or {}, path, cursor,
    )


def _workspace_sides(content: dict, segment: str) -> tuple[bytes | None, bytes | None]:
    """A file before and after one side of the uncommitted change: the
    staged side (base→index) or the unstaged side (index→worktree)."""
    before, after = ("base", "index") if segment == "staged" else ("index", "worktree")
    return content.get(before), content.get(after)


def _render_workspace_content_diff(
    content: dict, path: str, cursor: int = 0, segment: str = "unstaged",
) -> dict:
    """Render one side of the uncommitted change."""
    left_side, right_side = _workspace_sides(content, segment)
    if left_side is None or right_side is None:
        return {"diff": "", "diff_state": "large"}
    if any(b"\0" in value for value in (left_side, right_side)):
        return {"diff": "", "diff_state": "binary"}

    name = os.path.basename(path)
    label = "base-to-index" if segment == "staged" else "index-to-worktree"
    return _page_diff_lines(
        _unified_diff(left_side, right_side, f"a/{name} [{label}]", f"b/{name} [{label}]"), cursor,
    )


def _diff_blob_pair(member: dict) -> str:
    return hashlib.sha256(json.dumps({
        key: member.get(key)
        for key in (
            "path", "first_turn_id", "last_turn_id", "before", "after",
            "base", "index", "worktree", "diff_state",
        )
    }, sort_keys=True, default=str).encode()).hexdigest()


def _resolve_diff_cursor(
    cursor: Any, snapshot_id: str, snapshot_epoch: int | None,
    path: str, member: dict, limit: int,
) -> tuple[bool, int]:
    if not cursor:
        return True, 0
    token = _get_review_cursor(cursor, "diff")
    if token is None or any((
        token.get("snapshot_id") != snapshot_id,
        token.get("epoch") != snapshot_epoch,
        token.get("path") != path,
        token.get("blob_pair") != _diff_blob_pair(member),
        token.get("limit") != limit,
    )):
        return False, 0
    return True, token.get("offset", 0)


def _bind_diff_page(
    result: dict, cursor: Any, snapshot_id: str, path: str, member: dict,
    limit: int, snapshot_epoch: int | None,
) -> dict:
    if result.get("diff_state") != "available":
        return result
    result = {**result, "cursor": cursor or None}
    pair = _diff_blob_pair(member)
    if isinstance(result.get("next_cursor"), int):
        result["next_cursor"] = _new_review_cursor({
            "kind": "diff", "snapshot_id": snapshot_id, "epoch": snapshot_epoch,
            "path": path,
            "blob_pair": pair, "limit": limit,
            "offset": result["next_cursor"],
        })
    return result


def _workspace_file_diff(
    session_id: str,
    path: str,
    snapshot_id: str,
    cursor: int = 0,
) -> dict:
    snapshot = _get_review_snapshot(snapshot_id)
    if snapshot is None:
        return {"diff": "", "diff_state": "unavailable", "error": "workspace unavailable"}
    segment, owner = snapshot.get("scope"), snapshot.get("owner", {})
    if segment not in {"unstaged", "staged"} or owner.get("session_id") != session_id:
        return {"diff": "", "diff_state": "unavailable", "error": "STALE_SNAPSHOT"}
    root = project_folder(session_id, owner["root"]) or Path(owner["root"])
    there = isinstance(root, MachineFolder)

    def absolute(name: str) -> Path | MachineFolder:
        return MachineFolder(posixpath.normpath(name)) if there else Path(os.path.abspath(name))

    candidate = absolute(path)
    try:
        rel = candidate.relative_to(root).as_posix()
    except (OSError, ValueError):
        return {"diff": "", "diff_state": "unavailable", "error": "path is outside workspace"}
    if not there:
        scope = _workspace_scope(
            session_id,
            segment=segment,
            folder=root,
            category=snapshot.get("category", "All"),
            query=snapshot.get("query", ""),
            sort=snapshot.get("sort", "path"),
        )
        if scope.get("status") != "ready" or scope.get("snapshot_id") != snapshot_id:
            return {"diff": "", "diff_state": "unavailable", "error": "STALE_SNAPSHOT"}
    member = next(
        (row for row in snapshot.get("files", []) if absolute(row["path"]) == candidate),
        None,
    )
    if member is None:
        return {"diff": "", "diff_state": "unavailable", "error": "path is not in workspace scope"}
    if member.get("diff_state") == "submodule":
        return {"diff": "", "diff_state": "submodule"}
    if (member.get("worktree") or {}).get("kind") not in {"regular", "absent"}:
        return {
            "diff": "", "diff_state": "unavailable",
            "error": "workspace path is not a regular file",
        }
    content = snapshot.get("workspace", {}).get("candidates", {}).get(member["path"])
    if content is None or (
            there and None not in _workspace_sides(content, segment)
            and not _as_listed_there(root, member, snapshot["workspace"]["head_identity"], segment)):
        return {"diff": "", "diff_state": "unavailable", "error": "STALE_SNAPSHOT"}
    return _render_workspace_content_diff(content, rel, cursor, segment)


def _as_listed_there(root: MachineFolder, member: dict, head: str, segment: str) -> bool:
    """Whether both sides of a file's diff still are what the listing found, asked for this file alone: a
    listing of the whole folder takes several connections."""
    now, index, worktree = root.now(member["rel"], largest=_MAX_DIFF_BYTES)
    mode, oid = _git_entries(index).get(member["rel"], (b"", b""))
    listed = member["index"]
    if (listed.get("mode", ""), listed.get("digest", "git:")) != (mode.decode(), f"git:{oid.decode()}"):
        return False
    if segment == "staged":
        return now == head
    return all(worktree.get(key) == member["worktree"].get(key) for key in ("kind", "mode", "digest"))


__all__ = [
    name for name in globals()
    if name.startswith("_") and not name.startswith("__")
]
