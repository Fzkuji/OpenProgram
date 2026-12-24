"""Turn a set of target file states into restore actions and report rows."""
from __future__ import annotations

import os
import stat
import time
from pathlib import Path

from openprogram.host._platform.filesystem import filesystem_path, is_link_metadata

from .paths import is_elsewhere, one_row_per_file, path_key
from .prompt_checkpoints import PromptCheckpoints, writers_after
from .store import text_lines

STATS_BUDGET_SECONDS = 3.0
STATS_MAX_BYTES = 1024 * 1024
#: Contents of snapshots a plan reads to count lines.
STATS_MAX_TOTAL = 16 * STATS_MAX_BYTES
# Facts a target carries for planning; a restore does not act on them.
_PLANNING_KEYS = {"captured_sequence", "changed_since_edit", "folder_modes", "permissions", "root"}


def written_by_another_session(path: str, session: str, origin: dict, since: int) -> bool:
    """Whether another session wrote the path after its target state was read.

    A session this one was forked from counts only for writes after the fork.
    """
    for writer, sequence in writers_after(path, since):
        if writer == session:
            continue
        if writer == origin.get("source_session_id") and sequence <= int(origin.get("through_sequence") or 0):
            continue
        return True
    return False


def writes_by_other_prompts(
    journal, user_ids: list[str], turn_ids: list[str], withdrawn: set[str],
) -> dict[str, int]:
    """Each path's newest write by a turn of a prompt outside a rewind's range.

    Two branches of a conversation run turns at once and a scheduled run has
    its own branch, so turns outside the range may have written the same
    files. Only turns a checkpoint names count, and not those a rewind
    withdrew. A write a committed rewind already took back is not in the file
    any more and does not count either. Values are workspace mutation
    sequences.
    """
    inside = set(user_ids)
    skipped = set(turn_ids) | withdrawn
    restored = journal.restored_writes()
    newest: dict[str, int] = {}
    for row in PromptCheckpoints(journal.session_dir).all():
        prompt = str(row.get("user_msg_id"))
        if prompt in inside or prompt in withdrawn:
            continue
        for turn in row.get("turn_ids") or []:
            if turn in skipped:
                continue
            for record in one_row_per_file(journal.list_file_history(turn)):
                path = record.get("path")
                sequence = int(record.get("mutation_sequence") or 0)
                if not path or sequence <= restored.get((turn, path_key(path)), 0):
                    continue
                if sequence > newest.get(path, 0):
                    newest[path] = sequence
    return newest


def first_writes(records: list[dict]) -> dict[str, int]:
    """Where a rewind's own turns first wrote each path, as a workspace sequence.

    A path with a record that does not say where its first write started is
    left out: nothing can then be placed before it.
    """
    first: dict[str, int] = {}
    unknown: set[str] = set()
    for record in records:
        path = record.get("path")
        if not path:
            continue
        sequence = int(record.get("first_sequence") or 0)
        if not sequence:
            unknown.add(path)
        else:
            first[path] = min(first.get(path, sequence), sequence)
    return {path: sequence for path, sequence in first.items() if path not in unknown}


def _line_counts(current: dict, target: dict, path: str, contents: dict[str, bytes]) -> tuple[int, int] | None:
    import difflib

    def read(state: dict, source: str | None) -> list[str] | None:
        if state.get("kind") in {"absent", "mesh_absent"}:
            return []
        if state is target and target.get("snapshot"):
            data = contents.get(str(target.get("digest")))
            return None if data is None or b"\0" in data else text_lines(data)
        if not source or is_elsewhere(source):
            return None
        source = filesystem_path(source)
        if int(state.get("size") or os.path.getsize(source)) > STATS_MAX_BYTES:
            return None
        data = Path(source).read_bytes()
        if b"\0" in data:
            return None
        return text_lines(data)

    try:
        now = read(current, path)
        then = read(target, target.get("blob_path"))
    except OSError:
        return None
    if now is None or then is None:
        return None
    additions = deletions = 0
    # Counted in the direction of the restore; the first two lines are headers.
    for line in list(difflib.unified_diff(now, then, lineterm="", n=0))[2:]:
        if line.startswith("+"):
            additions += 1
        elif line.startswith("-"):
            deletions += 1
    return additions, deletions


def _in_the_way(path: str) -> dict | None:
    """What has the place of the file at ``path`` or of one of its folders: ``{"blocker", "blocker_kind"}``.

    A restore does not follow a link, and it removes nothing that it has no
    record of, so only the user can move that away.
    """
    target = Path(path)
    for place in (*reversed(target.parents), target):
        try:
            info = os.lstat(filesystem_path(place))
        except OSError:
            return None
        folder = stat.S_ISDIR(info.st_mode)
        if is_link_metadata(info):
            return {"blocker": str(place), "blocker_kind": "link"}
        if folder == (place == target):
            return {"blocker": str(place), "blocker_kind": "folder" if folder else "file"}
    return None


def build_restore_plan(
    journal,
    targets: dict[str, dict],
    *,
    capture_current: bool,
    with_stats: bool = True,
    turn_ids_by_path: dict[str, list[str]] | None = None,
    contents: dict[str, bytes] | None = None,
) -> tuple[list[dict], list[dict]]:
    """Return ``(actions, rows)``.

    Rows name what a rewind does to each file: ``restore``, ``delete`` or
    ``skip`` with a reason; for ``in_the_way`` also ``blocker``, the path of a
    link, file or folder that has the place, and ``blocker_kind``. A target's ``captured_sequence`` says when it was
    read, so writes by other sessions after that point are left alone; its
    ``changed_since_edit`` flag marks a file that no longer matches the journal,
    ``permissions`` one whose permission bits the turns changed;
    ``root`` is the folder below which folders that are gone are made again, with
    the access rights in ``folder_modes``.
    Actions are the transaction's input, one for every
    non-skipped row. With ``capture_current`` the present content is saved so
    the transaction can roll back; without it this function writes nothing.
    ``contents`` are those of targets stored in snapshots, by digest, for the line counts.
    """
    checkpoints = PromptCheckpoints(journal.session_dir)
    session = journal.session_dir.name
    origin = checkpoints.read_origin()
    deadline = time.monotonic() + STATS_BUDGET_SECONDS
    actions: list[dict] = []
    rows: list[dict] = []
    paths_turns = turn_ids_by_path or {}

    def skip(path: str, reason: str) -> None:
        blocker = _in_the_way(path) if reason == "unsafe_path" and not is_elsewhere(path) else None
        rows.append({
            "path": path, "action": "skip", "reason": "in_the_way" if blocker else reason,
            "additions": 0, "deletions": 0, "turn_ids": paths_turns.get(path, []), **(blocker or {}),
        })

    for path in sorted(targets):
        target = targets[path]
        is_mesh = is_elsewhere(path) or target.get("kind") in {"mesh_file", "mesh_absent"}
        current = journal._inspect_state(path)
        kind = current.get("kind")
        target_kind = target.get("kind")
        if target_kind == "unavailable":
            if kind in {"regular", "absent", "mesh_file", "mesh_absent"}:
                skip(path, "no_backup")
            else:
                skip(path, "unsafe_path")
            continue
        if kind not in {"regular", "absent", "mesh_file", "mesh_absent"}:
            skip(path, "unsafe_path")
            continue
        if journal._state_matches(current, target) and not (
                target.get("permissions") and current.get("mode") != target.get("mode")):
            continue
        if written_by_another_session(path, session, origin, int(target.get("captured_sequence") or 0)):
            skip(path, "other_session")
            continue
        if target.get("changed_since_edit"):
            skip(path, "changed_since_edit")
            continue
        if is_mesh:
            chain = None
            expected = {"kind": kind}
            rollback = dict(expected)
            if kind == "mesh_file":
                expected.update(digest=current["digest"], size=current.get("size", 0))
                rollback = {
                    **expected,
                    "blob_path": str(checkpoints.blob_path(current["digest"])),
                }
                if capture_current and isinstance(current.get("raw_bytes"), (bytes, bytearray)):
                    stored = checkpoints.store_bytes_blob(bytes(current["raw_bytes"]))
                    rollback["blob_path"] = str(checkpoints.blob_path(stored))
        else:
            try:
                chain = journal._capture_parent_chain(path, make_below=target.get("root"), modes=target.get("folder_modes"))
            except FileNotFoundError:
                skip(path, "parent_missing")
                continue
            except OSError:
                skip(path, "unsafe_path")
                continue
            expected = {"kind": kind, "parent_chain": chain}
            rollback = dict(expected)
            if kind == "regular":
                expected.update(digest=current["digest"], mode=current["mode"], size=current["size"])
                rollback = {
                    **expected,
                    "blob_path": str(checkpoints.blob_path(current["digest"])),
                }
                if capture_current:
                    try:
                        stored = checkpoints.store_blob(path)
                    except OSError:
                        skip(path, "changed_while_reading")
                        continue
                    if f"sha256:{stored}" != current["digest"]:
                        skip(path, "changed_while_reading")
                        continue
        target_state = {
            **{key: value for key, value in target.items() if key not in _PLANNING_KEYS},
            **({"parent_chain": chain} if chain is not None else {}),
        }
        actions.append({
            "path": path,
            "expected_current": expected,
            "target": target_state,
            "rollback": rollback,
            "turn_ids": paths_turns.get(path, []),
            "state": "pending",
            "error": None,
        })
        counts = None
        if with_stats and not is_mesh and time.monotonic() < deadline:
            counts = _line_counts(current, target, path, contents or {})
        rows.append({
            "path": path,
            "action": "delete" if target_kind in {"absent", "mesh_absent"} else "restore",
            "reason": None,
            "additions": counts[0] if counts else 0,
            "deletions": counts[1] if counts else 0,
            "turn_ids": paths_turns.get(path, []),
        })
    return actions, rows
