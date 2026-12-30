"""Plan and apply rewinds in three modes: code and conversation, conversation, code."""
from __future__ import annotations

import logging
import hashlib
import os
import uuid
from collections.abc import Iterable
from typing import Any

from openprogram.host._platform.filesystem import filesystem_path
from openprogram.host._platform.language import Both
from openprogram.state.store.session.reading.parts import fact_of
from openprogram.state.store.session.rewind_recovery import recover_session_rewinds
from openprogram.state.store.snapshot.checkpoint.garbage_collection import (
    MAX_TURNS,
    evicted_turns,
    turn_directories,
)
from openprogram.state.store.snapshot.checkpoint.manifest import content_key, contents_after_first_write
from openprogram.state.store.snapshot.checkpoint.paths import (
    first_spelling,
    names_one_file,
    one_row_per_file,
    session_backup_root,
)
from openprogram.state.store.snapshot.checkpoint.prompt_checkpoints import PromptCheckpoints
from openprogram.state.store.snapshot.checkpoint.restore_plan import (
    STATS_MAX_BYTES,
    STATS_MAX_TOTAL,
    build_restore_plan,
    first_writes,
    writes_by_other_prompts,
)
from openprogram.state.store.snapshot.checkpoint.store import (
    folder_root, names_before, one_of, pair_moves, with_provenance,
)
from openprogram.state.store.snapshot.project_snapshots import contents as snapshot_contents

from .history_ownership import unattributed_records
from .rewind_marks import forget_read_baselines, rewind_meta_updates, sync_restored_workspace_files
from .snapshot_facts import snapshot_facts

_log = logging.getLogger(__name__)

CODE_AND_CONVERSATION = "code_and_conversation"
CONVERSATION = "conversation"
CODE = "code"
MODES = (CODE_AND_CONVERSATION, CONVERSATION, CODE)
JOB_RUNNING_MESSAGE = Both("A background task started in this conversation is still running.", "这个对话启动的后台任务仍在运行。")
NO_CODE_RESTORE_MESSAGE = Both("Code can no longer be restored to this message.", "已无法把代码恢复到这条消息时的状态。")
ARCHIVED_MESSAGE = Both("An archived conversation can't be rewound.", "已归档的对话不能回退。")
_WRITE_TOOLS = {"write", "edit", "apply_patch", "lsp_rename", "lsp_code_actions", "notebook_edit", "translate_document"}


def _active_chain(index, down_to: str | None = None) -> list:
    """The messages that lead to the head, newest first; no further than ``down_to``."""
    from openprogram.state.store.session.session_store import _node_conv_predecessor

    chain = []
    seen: set[str] = set()
    node = index.nodes_by_id.get(index.head_id) if index.head_id else None
    while node is not None and node.id not in seen:
        seen.add(node.id)
        chain.append(node)
        predecessor = _node_conv_predecessor(node) if node.id != down_to else None
        node = index.nodes_by_id.get(predecessor) if predecessor else None
    return chain


def _branch_id(session_id: str, head_id: str | None) -> str:
    digest = hashlib.sha256(f"{session_id}\0{head_id or 'ROOT'}".encode()).hexdigest()
    return f"branch_{digest[:16]}"


def _visible_prompt(node) -> bool:
    return node.role == "user" and (node.metadata or {}).get("display") not in {"root", "runtime"}


def _pickable_positions(chain: list) -> set[int]:
    """Prompts the picker lists, as positions in a newest-first chain.

    Before the first reply only the first prompt counts: anything sent while
    that turn ran belongs to it. A prompt with no text has nothing to show.
    """
    prompts = [
        position for position, node in enumerate(chain)
        if _visible_prompt(node) and _node_text(node).strip()
    ]
    if not prompts:
        return set()
    replies = [position for position, node in enumerate(chain) if node.role in {"llm", "assistant"}]
    first_reply = max(replies, default=-1)
    return {position for position in prompts if position < first_reply or position == prompts[-1]}


def _node_text(node) -> str:
    output = node.output or ""
    return str(output) if isinstance(output, dict) else output


def _write_tool_turns(index, turn_ids: list[str]) -> set[str]:
    """Turns with a file-writing tool call, read from the conversation itself."""
    return {node.caller for node in index.calls_named(
        _WRITE_TOOLS, [node.seq for node in index.by_ids(turn_ids).values()])}


def _legacy_gap(journal, index, session_dir, turn_ids: list[str], branched: bool) -> str | None:
    """Why a prompt with no checkpoint cannot have its code restored, if so."""
    if branched:
        return "no_checkpoint"
    evicted = evicted_turns(session_dir)
    if any(turn_id in evicted for turn_id in turn_ids):
        return "evicted"
    root = session_backup_root(session_dir)
    if root.exists() and len(turn_directories(root)) >= MAX_TURNS - 2:
        writers = _write_tool_turns(index, turn_ids)
        if any(not journal.list_backed_paths(turn_id) for turn_id in writers):
            return "evicted"
    return None


def _turn_diff_stats(journal, turn_ids: list[str]) -> tuple[list[str], int, int]:
    """Files and ``(+additions, -deletions)`` recorded across ``turn_ids``."""
    files: list[str] = []
    seen: set[str] = set()
    additions = 0
    deletions = 0
    for turn_id in turn_ids:
        try:
            mutations = journal.list_mutations(turn_id)
        except Exception:
            mutations = []
        for row in mutations:
            path = row.get("path")
            if isinstance(path, str) and path and path not in seen:
                seen.add(path)
                files.append(path)
            stats = row.get("stats") if isinstance(row.get("stats"), dict) else None
            if stats:
                added = stats.get("added")
                removed = stats.get("removed")
                if isinstance(added, int) and not isinstance(added, bool) and added > 0:
                    additions += added
                if isinstance(removed, int) and not isinstance(removed, bool) and removed > 0:
                    deletions += removed
        try:
            backed = journal.list_backed_paths(turn_id)
        except Exception:
            backed = []
        for path in backed:
            if isinstance(path, str) and path and path not in seen:
                seen.add(path)
                files.append(path)
    return files, additions, deletions


def list_rewind_points(
    session_id: str, limit: int | None = 10, *, recover: bool = True,
) -> list[dict[str, Any]]:
    """Return user turns on the active predecessor chain, newest first."""
    try:
        from openprogram.state.store.session.session_store import default_store
        from openprogram.state.store.snapshot.checkpoint import CheckpointStore
    except Exception:
        return []

    store = default_store()
    if recover:
        recover_session_rewinds(session_id, store=store)
    pair = store._open(session_id)
    if pair is None:
        return []
    _session_log, index = pair
    session_dir = store._session_dir(session_id)
    journal = CheckpointStore(session_dir)
    checkpoints = PromptCheckpoints(session_dir).ids()
    branched = bool((store.get_session(session_id) or {}).get("branched_from"))
    chain = _active_chain(index)
    pickable = _pickable_positions(chain)
    backed_turns = set(journal.with_history(
        [item.id for item in chain if item.role in {"llm", "assistant"}],
    ))
    points: list[dict[str, Any]] = []
    for position, node in enumerate(chain):
        if position not in pickable:
            continue
        if limit is not None and len(points) >= limit:
            break
        output = _node_text(node)
        summary = output[:80].replace("\n", " ").strip()
        if len(output) > 80:
            summary += "..."
        reply_ids: list[str] = []
        for candidate in reversed(chain[:position]):
            if candidate.role == "user":
                break
            if candidate.role in {"llm", "assistant"}:
                reply_ids.append(candidate.id)
        backed_reply_ids = [rid for rid in reply_ids if rid in backed_turns]
        files, additions, deletions = (
            _turn_diff_stats(journal, backed_reply_ids) if backed_reply_ids else ([], 0, 0)
        )
        has_checkpoint = node.id in checkpoints
        gap = None if has_checkpoint else _legacy_gap(
            journal, index, session_dir,
            [item.id for item in chain[:position + 1] if item.role in {"llm", "assistant"}],
            branched,
        )
        points.append({
            "msg_id": node.id,
            "assistant_msg_id": reply_ids[-1] if reply_ids else None,
            "seq": node.seq,
            "summary": summary,
            "user_text": output,
            "created_at": getattr(node, "created_at", 0) or 0,
            "files_affected": files,
            "file_count": len(files),
            "additions": additions,
            "deletions": deletions,
            "attachments": fact_of(node, "attachments") or [],
            "code_available": gap is None,
            "code_unavailable_reason": gap,
            "checkpoint": "prompt" if has_checkpoint else "legacy",
        })
    return points


def plan_rewind(
    session_id: str,
    target_msg_id: str,
    *,
    mode: str = CODE_AND_CONVERSATION,
    recover: bool = True,
    restore_observed: Iterable[str] = (),
) -> dict[str, Any]:
    """Return a read-only rewind plan. This function never changes HEAD/files.

    ``observed`` lists the files that changed while a command ran. The plan
    leaves them as they are except for the paths in ``restore_observed``.
    """
    if recover:
        from openprogram.runtime.conversation.turn_runtime.finalize import record_left_running

        record_left_running(session_id)
    plan = _build_plan(
        session_id, target_msg_id, mode, recover=recover, capture_current=False,
        restore_observed=restore_observed,
    )
    plan.pop("_actions", None)
    return plan


def _build_plan(
    session_id: str,
    target_msg_id: str,
    mode: str,
    *,
    recover: bool,
    capture_current: bool,
    restore_observed: Iterable[str] = (),
) -> dict[str, Any]:
    if mode not in MODES:
        return _err(session_id, target_msg_id, Both(f"unsupported rewind mode {mode!r}", f"不支持回退方式 {mode!r}"))
    try:
        from openprogram.state.store.session.session_store import (
            _node_conv_predecessor,
            default_store,
        )
        from openprogram.state.store.snapshot.checkpoint import CheckpointStore
    except Exception as exc:
        return _err(session_id, target_msg_id, f"import failed: {exc}")

    store = default_store()
    if recover:
        recover_session_rewinds(session_id, store=store)
    pair = store._open(session_id)
    if pair is None:
        return _err(session_id, target_msg_id, f"unknown session {session_id!r}")
    _session_log, index = pair
    target = index.nodes_by_id.get(target_msg_id)
    if target is None:
        return _err(session_id, target_msg_id, f"node {target_msg_id!r} not found")
    if target.role != "user" or (target.metadata or {}).get("display") == "root":
        return _err(session_id, target_msg_id, Both("target must be a non-root user turn", "只能回退到你发送的一条消息"))
    chain = _active_chain(index, target_msg_id)
    target_position = next(
        (position for position, node in enumerate(chain) if node.id == target_msg_id),
        None,
    )
    if target_position is None:
        return _err(
            session_id, target_msg_id,
            Both(f"node {target_msg_id!r} is not on the active branch", f"消息 {target_msg_id!r} 不在当前分支上"),
        )
    suffix = chain[:target_position + 1]
    turn_ids = [node.id for node in suffix if node.role == "llm"]
    from openprogram.runtime.conversation.rewinds.history_ownership import owned_change_set_closure

    ownership = owned_change_set_closure(session_id, turn_ids)
    if ownership["status"] != "ready":
        return {
            **_err(session_id, target_msg_id, JOB_RUNNING_MESSAGE),
            "status": "blocked",
            "error_code": "job_running",
            "blockers": ownership["blockers"],
            "linked_impacts": ownership["linked"],
        }
    turn_ids = ownership["owned_turn_ids"] + turn_ids
    turn_ids.sort(
        key=lambda turn_id: (
            index.nodes_by_id[turn_id].seq
            if turn_id in index.nodes_by_id else -1
        ),
        reverse=True,
    )
    if (store.get_session(session_id) or {}).get("archived"):
        return {
            **_err(session_id, target_msg_id, ARCHIVED_MESSAGE),
            "status": "blocked",
            "error_code": "archived",
        }
    source_head = index.head_id
    target_head = _node_conv_predecessor(target)
    if target_head is None:
        return _err(
            session_id, target_msg_id,
            Both("rewind target has no persistent predecessor", "回退目标之前没有已保存的消息"),
        )
    session_dir = store._session_dir(session_id)
    journal = CheckpointStore(session_dir)
    session = store.get_session(session_id) or {}
    journal.unattributed = unattributed_records(index, journal, turn_ids)
    targets, by_path, gap, kind = _restore_targets(
        journal, index, session_dir, suffix, turn_ids, bool(session.get("branched_from")),
    )
    seen_changed = {
        path: target for path, target in (targets or {}).items() if target.pop("observed", False)
    }
    moved = {path: target.pop("moved_from") for path, target in (targets or {}).items() if "moved_from" in target}
    last_copies = {path for path, target in (targets or {}).items() if target.pop("only_copy", False)}
    # An edit tool's copy of a file that a command then overwrote: that file is not put back
    # unasked, so until then the copy is not taken away unasked either.
    waiting: set[str] = set()
    while more := {path for path, source in moved.items() if path not in seen_changed and source in seen_changed
                   and (source in waiting or _stands_changed(journal, source, targets[source]))}:
        waiting |= more
        seen_changed |= {path: targets[path] for path in more}
    selected = set(restore_observed) & set(seen_changed)
    # A file goes away under its new path only together with the return of the one it was,
    # and that one may take the place of a third.
    going = selected | (set(targets or {}) - set(seen_changed))
    while more := ({source for path, source in moved.items() if path in going and source in seen_changed}
                   | {path for path in waiting if moved[path] in going}) - selected:
        selected |= more
        going |= more
    left_alone = {path: target for path, target in seen_changed.items() if path not in selected}
    contents = _snapshot_contents(
        session_dir, targets or {}, left_alone, copy=capture_current, read=not capture_current)
    targets = targets if targets is None else {
        path: target for path, target in targets.items() if path not in left_alone
    }
    if targets is None:
        actions: list[dict] = []
        rows: list[dict] = []
    else:
        actions, rows = build_restore_plan(
            journal, targets,
            capture_current=capture_current,
            with_stats=not capture_current,
            turn_ids_by_path=by_path,
            contents=contents,
        )
    source_branch_id = index.meta.get("active_branch_id") or _branch_id(session_id, source_head)
    hashes = {
        CODE_AND_CONVERSATION: journal.rewind_plan_hash(turn_ids, source_head, target_head, actions, source_branch_id),
        CONVERSATION: journal.rewind_plan_hash(turn_ids, source_head, target_head, [], source_branch_id),
        CODE: journal.rewind_plan_hash(turn_ids, source_head, source_head, actions, source_branch_id),
    }
    _, observed = build_restore_plan(
        journal, left_alone, capture_current=False,
        with_stats=not capture_current, turn_ids_by_path=by_path, contents=contents,
    )
    gap_reasons, unsaved = PromptCheckpoints(session_dir).shell_gaps(
        [node.id for node in suffix if node.role == "user"],
    )
    facts = snapshot_facts(
        store, session_dir, (row for turn_id in turn_ids for row in journal.list_file_history(turn_id)),
        user_ids=[node.id for node in suffix if node.role == "user"],
    ) if not capture_current else {}
    known = set(targets or {}) | set(seen_changed)
    spelled = first_spelling(known)
    unsaved = sorted({spelled(path) for path in unsaved})
    for row in rows + observed:
        if row["path"] in last_copies and row["action"] != "skip":
            _keep_only_copy(row)
    _link_moved(rows + observed, moved, journal, known=known)
    # Records made before a command's record named the earlier path can hold the
    # new names of a large renamed folder, and the old ones only as not saved.
    lost = {os.path.basename(path) for path in unsaved
            if path not in known and not os.path.lexists(filesystem_path(path))}
    for row in rows + observed:
        path = row["path"]
        if (row["action"] == "delete" and path in seen_changed and path not in moved
                and os.path.basename(path) in lost):
            _keep_only_copy(row)
    observed += [
        {"path": path, "action": "skip", "reason": "no_backup",
         "additions": 0, "deletions": 0, "turn_ids": []}
        for path in unsaved if path not in (targets or {}) and path not in seen_changed
    ] + [{**row, "selected": True} for row in rows if row["path"] in selected]
    observed.sort(key=lambda row: row["path"])
    unavailable = gap is not None and mode != CONVERSATION
    changing = [row for row in rows if row["action"] != "skip"]
    skipped = [row for row in rows if row["action"] == "skip"]
    conflicts = [row["path"] for row in skipped] if mode != CONVERSATION else []
    error = NO_CODE_RESTORE_MESSAGE if unavailable else (
        Both("Some files cannot be safely restored; no changes were made.", "有些文件无法安全恢复，没有进行任何更改。") if conflicts else None)
    return {
        "status": "unavailable" if unavailable else "blocked" if conflicts else "ready",
        "phase": "plan",
        "mode": mode,
        "session_id": session_id,
        "target_msg_id": target_msg_id,
        "source_head_id": source_head,
        "target_head_id": source_head if mode == CODE else target_head,
        "source_branch_id": source_branch_id,
        "expected_active_branch_id": index.meta.get("active_branch_id"),
        "turn_ids": turn_ids,
        "owned_turn_ids": ownership["owned_turn_ids"],
        "linked_impacts": ownership["linked"],
        "turns_reverted": len(turn_ids),
        "nodes_rewound": len(suffix),
        "user_text": _node_text(target),
        "attachments": fact_of(target, "attachments") or [],
        "plan_hash": hashes[mode],
        "plan_hashes": hashes,
        "idempotency_key": uuid.uuid4().hex,
        "files": rows,
        "summary": {
            "files": len(changing),
            "additions": sum(row["additions"] for row in changing),
            "deletions": sum(row["deletions"] for row in changing),
            "skipped": len(skipped),
        },
        "has_changes": bool(changing),
        "skipped": skipped,
        "observed": observed,
        "shell_gaps": gap_reasons,
        **facts,
        "code_available": gap is None and not skipped,
        "code_unavailable_reason": gap or ("conflict" if skipped else None),
        "error_code": "file_conflict" if conflicts else None,
        "checkpoint": kind,
        "conflicts": conflicts,
        "unavailable": [row["path"] for row in skipped if row["reason"] == "no_backup"],
        "error": error,
        "errors": [error] if error else [],
        "new_head_id": None,
        "head_changed": False,
        "_actions": actions,
    }


def _snapshot_contents(session_dir, targets: dict, left_alone: dict, *, copy: bool, read: bool) -> dict[str, bytes]:
    """Make the contents a rewind restores from snapshots ready, and return those the plan counts lines of.

    A content that is no longer stored makes its target ``unavailable``. With
    ``copy`` the contents of ``targets`` are written beside those of the
    checkpoints, where the restore reads them; without it nothing is written.
    """
    stored = [target for target in (*targets.values(), *left_alone.values()) if snapshot_contents.is_stored(target)]
    if not stored:
        return {}
    there = snapshot_contents.available(stored)
    if copy:
        wanted = [target for target in targets.values() if snapshot_contents.is_stored(target)]
        there -= {target["digest"] for target in wanted} - snapshot_contents.copy(
            wanted, PromptCheckpoints(session_dir).blobs)
    for listed in (targets, left_alone):
        for path, target in listed.items():
            if snapshot_contents.is_stored(target) and target["digest"] not in there:
                listed[path] = {**target, "kind": "unavailable", "reason": "backup_missing"}
    return snapshot_contents.read(stored, max_bytes=STATS_MAX_TOTAL, each=STATS_MAX_BYTES) if read else {}


def _stands_changed(journal, path: str, target: dict) -> bool:
    """Whether a file is there and is not what a rewind brings back at its path."""
    now = journal._inspect_state(path)
    return now.get("kind") != "absent" and not journal._state_matches(now, target)


def _one_file_now(first: str, second: str) -> bool:
    try:
        return os.path.samefile(filesystem_path(first), filesystem_path(second))
    except OSError:
        return False


def _link_moved(rows: list[dict], moved: dict[str, str], journal, *, known: set[str]) -> None:
    """Say on the row that deletes or overwrites a moved file which path it goes back to.

    ``restores`` names that path. When the file cannot come back there, the row
    becomes ``only_copy``: without it the content would be nowhere. Then a file
    that was to go back to the path of that row cannot either, and so on.
    """
    by_path = {row["path"]: row for row in rows}
    settled = False
    while not settled:
        settled = True
        for path, source in moved.items():
            row, back = by_path.get(path), by_path.get(source)
            if row is None or row["action"] == "skip":
                continue
            if back is not None and back["action"] == "restore":
                row["restores"] = source
            elif back is not None or _one_file_now(source, path) or (
                source not in known
                and journal._inspect_state(source).get("digest") != journal._inspect_state(path).get("digest")
            ):
                _keep_only_copy(row)
                settled = False


def _keep_only_copy(row: dict) -> None:
    row.pop("restores", None)
    row.update(action="skip", reason="only_copy", additions=0, deletions=0)


def _mark_moved(rows: list[dict], targets: dict[str, dict], *,
                foreign: set[str], unsaved: set[str], last_copies: set[str]) -> None:
    """Note on each target that is a moved or copied earlier file, or may be one, what the plan has to know.

    ``moved_from`` is the path the file has at the prompt. The record of a
    command says which file it moved. Older records do not, and an edit tool
    can write what a command deletes elsewhere, so equal contents count too,
    also when the file was changed since it had them. A file that was made
    after the prompt and then moved is new.

    What is known of a file's earlier paths holds for it too: somebody else
    wrote there (``foreign``), or its content came from a place that is not
    known (``moved_in``) or was not saved (``unsaved``). One that had the
    content a command took off the disk unsaved (``last_copies``) stays,
    whoever wrote it, and is named.
    """
    recorded: dict[str, str] = {}
    contents: dict[str, list[str | None]] = {}
    last: dict[str, dict] = {}
    for row in rows:
        path = row.get("path")
        if not path:
            continue
        if row.get("moved_from"):
            recorded[path] = row["moved_from"]
        contents.setdefault(path, []).extend(map(content_key, contents_after_first_write(row)))
        last[path] = row
    absent = lambda path: (targets.get(path) or {}).get("kind") == "absent"
    returns = {path: content_key(targets.get(path)) for path in last}
    held = {path: content_key(row.get("after")) for path, row in last.items()}
    leaving = [path for path, row in last.items()
               if (row.get("after") or {}).get("kind") == "regular" and (absent(path) or held[path] != returns[path])]
    gone = {path: content_key(row.get("before")) for path, row in last.items()
            if (row.get("after") or {}).get("kind") == "absent" and not absent(path)}
    # The path that gets this very content back is the right one; the one it left last may get another.
    changed = {path: key for path, key in returns.items() if held[path] != key}
    same = pair_moves({path: held[path] for path in leaving}, gone) | pair_moves(
        {path: held[path] for path in leaving}, changed)
    contents = {path: contents[path] for path in leaving}
    moves = (pair_moves(one_of(changed.values(), contents, targets), changed) | same
             | pair_moves(one_of(gone.values(), contents, targets), gone) | recorded)
    names = names_before(rows)
    nowhere_else = {path for path in unsaved if absent(path)} | {
        row["path"] for row in rows if row.get("path") and row.get("moved_in")}
    for path in leaving:
        origins = names(path)
        if foreign.intersection(origins):
            targets[path]["changed_since_edit"] = True
        if nowhere_else.intersection(origins):
            targets[path]["only_copy"] = True
        if (last_copies.intersection(origins) and not targets[path]["changed_since_edit"]
                and targets[path].get("kind") in {"regular", "absent"}):
            targets[path].update(observed=True, only_copy=True)
        source, passed = moves.get(path), {path}
        while source is not None and absent(source) and source not in passed:
            passed.add(source)
            source = moves.get(source)
        if source in passed:
            source = None
        if source is None or returns.get(source) != held[path]:
            source = same.get(path, source)  # Another file has since passed through the recorded path.
        if source is not None:
            targets[path]["moved_from"] = source


def _restore_targets(journal, index, session_dir, suffix, turn_ids, branched):
    """Target states for a suffix: ``(states, turn ids by path, gap, kind)``."""
    user_ids = [node.id for node in reversed(suffix) if node.role == "user"]
    states = PromptCheckpoints(session_dir).targets(user_ids)
    if states is not None:
        provenance = PromptCheckpoints(session_dir).read_origin()
        if branched and states and "turn_mutations" not in provenance:
            return None, {}, "journal_gap", "prompt"
        origin = provenance.get("turn_mutations") or {}
        recorded = set(journal.with_history(turn_ids))
        records = [(turn, row) for turn in reversed(turn_ids)
                   for row in one_row_per_file([with_provenance(row) for row in (
                       (journal.list_file_history(turn) if turn in recorded else None) or origin.get(turn, []))])]
        records.sort(key=lambda item: item[1].get("mutation_sequence") or 0)
        # A file whose name changed only in case between turns has one path here.
        spelled = first_spelling(row["path"] for _, row in records if row.get("path"))
        records = [(turn, {**row, **{key: spelled(row[key]) for key in ("path", "moved_from") if row.get(key)}})
                   for turn, row in records]
        states = {spelled(path): state for path, state in states.items()}
        latest, by_path, changed, observed = {}, {}, set(), set()
        folder_modes: dict[str, dict[str, str]] = {}
        first_before: dict[str, tuple[str, dict]] = {}
        # Files a snapshot recorded are not in the checkpoints of the prompts: their state
        # before the first command that changed them is in the record of that command.
        read_at: dict[str, int] = {}
        roots: dict[str, str] = {}
        for turn, row in records:
            path = row.get("path")
            if not path:
                continue
            by_path.setdefault(path, []).append(turn)
            if root := folder_root(row):
                roots[path] = root
            folder_modes[path] = {**(row.get("folder_modes") or {}), **folder_modes.get(path, {})}
            before, after = row.get("before") or {}, row.get("after") or {}
            if path not in first_before and isinstance(row.get("read_sequence"), int):
                read_at[path] = row["read_sequence"]
            first_before.setdefault(path, (turn, before))
            if row.get("recoverability") == "observed":
                observed.add(path)
            if path in latest and not journal._same_recorded_state(latest[path], before):
                changed.add(path)
            if after.get("kind") not in {"regular", "absent", "mesh_file", "mesh_absent"}:
                changed.add(path)
            latest[path] = after
        foreign, permissions = set(changed), set()
        for path, after in latest.items():
            now, (_, before) = journal._inspect_state(path), first_before[path]
            if not journal._state_matches(now, after):
                changed.add(path)
            # Only a snapshot holds the bits of a file whose content stayed; those the user set since then stay.
            elif before.get("snapshot") and after.get("mode") not in (None, before.get("mode")):
                if now.get("mode") == after["mode"]:
                    permissions.add(path)
        # Another branch's turns, or a scheduled run's, may have written the
        # same files: go back only as far as their work, and leave a file
        # alone when their write sits on top of this range's own edits.
        others: dict[str, int] = {}
        for path, sequence in writes_by_other_prompts(
            journal, user_ids, turn_ids, index.hidden,
        ).items():
            path = spelled(path)
            if path in latest:
                others[path] = max(others.get(path, 0), sequence)
        if others:
            beside, overwritten = PromptCheckpoints(session_dir).beside_other_prompts(
                user_ids, first_writes([row for _, row in records]), others,
                recorded={path: {**journal._state_with_blob(*first_before[path]), "captured_sequence": moment}
                          for path, moment in read_at.items()},
            )
            states.update(beside)
            changed |= overwritten
            foreign |= overwritten
            # Between this range's own edits that write is a known conflict.
            observed -= overwritten & {row.get("path") for _, row in records if row.get("recorded_by") == "tool"}
        for path, moment in read_at.items():
            known = states.get(path)
            if known is None or int(known.get("captured_sequence") or 0) > moment:
                states[path] = {**journal._state_with_blob(*first_before[path]), "captured_sequence": moment}
        for path, (turn, before) in first_before.items():
            if (path in observed or before.get("kind") not in {"regular", "absent"}
                    or (states.get(path) or {}).get("kind") not in {"regular", "absent"}
                    or journal._same_recorded_state(states[path], before)):
                continue
            # Something else changed the file between the prompt and this
            # range's first write: go back to that write, not past the change.
            exact = journal._state_with_blob(turn, before)
            if journal._blob_is_exact(exact):
                states[path] = {**exact, "captured_sequence": states[path].get("captured_sequence")}
            else:
                observed.add(path)
        # Prompt snapshots include paths untouched by this suffix. Only its
        # recorded writes authorize restoring a path, including copied turns.
        targets = {path: {**states.get(path, {"kind": "unavailable"}),
                          "changed_since_edit": path in changed,
                          "observed": path in observed,
                          "permissions": path in permissions,
                          "root": roots.get(path),
                          "folder_modes": folder_modes[path]}
                   for path in latest}
        checkpoints = PromptCheckpoints(session_dir)
        _, unsaved = checkpoints.shell_gaps(user_ids)
        rows = [row for _, row in records]
        _mark_moved(rows, targets, foreign=foreign, unsaved=set(map(spelled, unsaved)),
                    last_copies=journal.holding_lost_content(rows, targets, checkpoints.began_at(user_ids)))
        if _write_tool_turns(index, turn_ids) - {turn for turn, _ in records}:
            return None, {}, "journal_gap", "prompt"
        return targets, by_path, None, "prompt"
    gap = _legacy_gap(journal, index, session_dir, turn_ids, branched)
    if gap:
        return None, {}, gap, "legacy"
    folded = journal.plan_rewind_operation(turn_ids)
    observed = folded.get("observed") or []
    if folded.get("status") == "unavailable" and not (observed and not folded["actions"]):
        return None, {}, "journal_gap", "legacy"
    changed = set(folded.get("conflicts") or [])
    return (
        {
            action["path"]: {
                **action["target"],
                "captured_sequence": _before_first_write(journal, action),
                "changed_since_edit": action["path"] in changed,
                "root": _recorded_root(journal, action),
            }
            for action in folded.get("actions", [])
        } | {
            path: {"kind": "unavailable", "observed": True} for path in observed
        },
        {action["path"]: action.get("turn_ids", []) for action in folded.get("actions", [])},
        None,
        "legacy",
    )


def _before_first_write(journal, action: dict) -> int:
    """The workspace sequence just before a folded action's first edit."""
    sequences = [
        mutation["mutation_sequence"]
        for turn_id in action.get("turn_ids", [])
        for mutation in journal.list_mutations(turn_id)
        if names_one_file(str(mutation.get("path") or ""), action["path"])
        and isinstance(mutation.get("mutation_sequence"), int)
    ]
    return min(sequences, default=1) - 1


def _recorded_root(journal, action: dict) -> str | None:
    """The folder below which the folders of a folded action's file may be made again."""
    return next((
        root for turn_id in reversed(action.get("turn_ids", [])) for mutation in journal.list_mutations(turn_id)
        if names_one_file(str(mutation.get("path") or ""), action["path"]) and (root := folder_root(mutation))
    ), None)


def _operation_response(
    store,
    session_id: str,
    target_msg_id: str,
    result: dict,
    *,
    nodes_rewound: int,
) -> dict[str, Any]:
    committed = result.get("status") == "committed"
    error = result.get("error")
    turn_ids = result.get("turn_ids") or []
    # Read from the message, which stays until it is purged: a copy of its text would outlive that.
    target = store.get_node(session_id, target_msg_id)
    return {
        "session_id": session_id,
        "target_msg_id": target_msg_id,
        "user_text": _node_text(target) if target is not None else "",
        "source_head_id": result.get("source_head_id"),
        "turns_reverted": len(turn_ids) if committed else 0,
        "nodes_rewound": nodes_rewound if committed else 0,
        "total_restored_paths": result.get("restored_paths", []),
        "errors": [error] if error else [],
        **result,
    }


def rewind_to(
    session_id: str,
    target_msg_id: str,
    *,
    idempotency_key: str | None = None,
    expected_plan_hash: str | None = None,
    mode: str = CODE_AND_CONVERSATION,
    restore_observed: Iterable[str] = (),
) -> dict[str, Any]:
    """Apply a confirmed plan; files and withdrawal commit on the current branch."""
    try:
        from openprogram.state.store.session.session_store import default_store
        from openprogram.state.store.snapshot.checkpoint import CheckpointStore
    except Exception as exc:
        return _err(session_id, target_msg_id, f"import failed: {exc}")

    store = default_store()
    if store._open(session_id) is None:
        return _err(session_id, target_msg_id, f"unknown session {session_id!r}")
    journal = CheckpointStore(store._session_dir(session_id))
    # One critical section from the key lookup to the outcome: a second
    # request with the same key waits here for the first, then finds its
    # intent and replays the outcome instead of planning against the state
    # the first one left.
    with store._conversation_write_lock(session_id):
        result, response = _rewind_to_locked(
            store, journal, session_id, target_msg_id,
            idempotency_key=idempotency_key,
            expected_plan_hash=expected_plan_hash,
            mode=mode,
            restore_observed=frozenset(restore_observed),
        )
    if result is not None and result.get("status") == "committed" and not result.get("replayed"):
        forget_read_baselines(session_id)
        sync_restored_workspace_files(result.get("restored_paths") or ())
        if result.get("head_changed"):
            from openprogram.runtime.conversation import turn_hooks
            turn_hooks.conversation_moved(session_id)
    return response


def _rewind_to_locked(
    store,
    journal,
    session_id: str,
    target_msg_id: str,
    *,
    idempotency_key: str | None,
    expected_plan_hash: str | None,
    mode: str,
    restore_observed: frozenset[str],
) -> tuple[dict | None, dict[str, Any]]:
    """Body of :func:`rewind_to`; the caller holds the conversation write lock.

    Returns the journal result (``None`` when nothing was applied) and the
    response.
    """
    if idempotency_key and (first := journal.operations.read(idempotency_key)) is not None:
        with store._rewind_recovery_scope(session_id):
            result = journal._answer_again(idempotency_key, first, target_msg_id, expected_plan_hash)
        return result, _operation_response(
            store, session_id, target_msg_id, result, nodes_rewound=int(first.get("nodes_rewound") or 0))

    plan = _build_plan(
        session_id, target_msg_id, mode, recover=True, capture_current=True,
        restore_observed=restore_observed,
    )
    if expected_plan_hash and plan.get("plan_hash") and expected_plan_hash != plan.get("plan_hash"):
        plan.pop("_actions", None)
        return None, {
            **plan,
            "status": "aborted",
            "phase": "apply",
            "error": "stale_plan",
            "errors": ["stale_plan"],
        }

    if plan.get("status") != "ready":
        plan.pop("_actions", None)
        return None, plan

    def current_actions():
        fresh = _build_plan(
            session_id, target_msg_id, mode, recover=False, capture_current=True,
            restore_observed=restore_observed,
        )
        actions = fresh.pop("_actions", [])
        if fresh.get("plan_hash") != plan["plan_hash"]:
            return {"status": "aborted", "error": "stale_plan"}
        return fresh if fresh.get("status") != "ready" else actions

    key = idempotency_key or uuid.uuid4().hex
    moves_head = mode != CODE
    target_branch_id = plan["source_branch_id"] if moves_head else None
    source_branch_id = plan["source_branch_id"]
    forward = rewind_meta_updates(
        store.get_session(session_id) or {},
        plan,
        mode=mode,
        target_branch_id=target_branch_id,
    )
    skipped = plan["skipped"] if mode != CONVERSATION else []

    def commit(end) -> bool:
        """The head, what is withdrawn, the branch, the mark and the note, and that the rewind is done: one write."""
        with store._opened_for_write(session_id) as pair:
            if pair is None or not store.compare_and_set_head(
                session_id, plan["source_head_id"], plan["target_head_id"],
                expected_meta={"active_branch_id": plan["expected_active_branch_id"]},
                branch_update={
                    "source_branch_id": source_branch_id,
                    "target_branch_id": target_branch_id,
                    "active_branch_id": target_branch_id,
                    "target_status": "active",
                } if target_branch_id else None,
                meta_update=forward,
                withdraw=moves_head,
            ):
                return False
            end()
        return True

    # The caller's conversation write lock covers the operation from its beginning to its end,
    # taken before the lock of the workspace (one order: conversation, then workspace), so nobody
    # takes back a live rewind.
    with store._rewind_recovery_scope(session_id):
        result = journal.apply_rewind_operation(
            plan["turn_ids"],
            expected_head_id=plan["source_head_id"],
            target_head_id=plan["target_head_id"],
            get_head=lambda: (store.get_session(session_id) or {}).get("head_id"),
            commit=commit,
            idempotency_key=key,
            target_msg_id=target_msg_id,
            source_branch_id=source_branch_id,
            target_branch_id=target_branch_id,
            expected_plan_hash=plan["plan_hash"],
            custom_actions=plan["_actions"] if mode != CONVERSATION else [],
            action_planner=current_actions,
            intent_extra={"mode": mode, "skipped": skipped, "observed": plan["observed"],
                          "empty_folders": journal.empty_folders(plan["turn_ids"]) if mode != CONVERSATION else [],
                          "empty_folder_modes": journal.empty_folder_modes(plan["turn_ids"]) if mode != CONVERSATION else {},
                          "nodes_rewound": plan["nodes_rewound"] if moves_head else 0},
        )
    if result.get("status") == "blocked" and result.get("conflicts"):
        result = {**result, "status": "aborted", "error": "stale_plan"}
    return result, _operation_response(
        store, session_id, target_msg_id, result,
        nodes_rewound=plan["nodes_rewound"] if moves_head else 0,
    )


def _err(session_id: str, target: str, message: str) -> dict[str, Any]:
    return {
        "status": "error",
        "phase": "plan",
        "session_id": session_id,
        "target_msg_id": target,
        "user_text": "",
        "turns_reverted": 0,
        "nodes_rewound": 0,
        "total_restored_paths": [],
        "new_head_id": None,
        "head_changed": False,
        "error": message,
        "errors": [message],
    }
