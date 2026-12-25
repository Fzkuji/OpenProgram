"""Resolve owned child change sets for file-history operations."""
from __future__ import annotations

import logging
import os
from typing import Any

from openprogram.runtime.permissions import tool_profiles

_log = logging.getLogger(__name__)


def owned_change_set_closure(
    session_id: str,
    origin_turn_ids: list[str],
) -> dict[str, Any]:
    from openprogram.runtime.jobs.store import list_jobs
    from openprogram.runtime.jobs.types import JobStatus, is_terminal

    origins = set(origin_turn_ids)
    included: list[str] = []
    blockers: list[dict] = []
    linked: list[dict] = []
    jobs = list_jobs(session_id)
    changed = True
    while changed:
        changed = False
        for job in jobs:
            origin = job.origin_turn_id or job.caller_msg_id or job.parent_msg_id
            if not origin or origin not in origins:
                continue
            # Ownership is an authority grant for destructive history
            # operations. Legacy jobs without the explicit origin field are
            # ambiguous and must never inherit the old `creates_agent=True`
            # default as permission to restore their files.
            relation = (
                job.relation
                if job.origin_turn_id
                else "worktree" if job.worktree_id
                else "linked"
            )
            impact = {
                "job_id": job.id,
                "relation": relation,
                "origin_turn_id": origin,
                "head_id": job.head_id,
                "status": job.status.value,
                "worktree_id": job.worktree_id,
            }
            if relation != "owned" or job.worktree_id:
                if impact not in linked:
                    linked.append(impact)
                if relation == "linked" and not job.worktree_id \
                        and not is_terminal(job.status) and impact not in blockers:
                    blockers.append(impact)
                continue
            if not is_terminal(job.status):
                if impact not in blockers:
                    blockers.append(impact)
                continue
            if job.head_id:
                if job.head_id not in origins:
                    origins.add(job.head_id)
                    included.append(job.head_id)
                    changed = True
                continue
            if job.status != JobStatus.COMPLETED and job.started_at:
                # A terminal job that started but has no durable result head
                # may still have committed trusted mutations. Without the
                # producer id the causal closure cannot prove its file set.
                if impact not in blockers:
                    blockers.append({**impact, "error": "terminal_actor_has_no_head"})
            elif impact not in linked:
                linked.append(impact)
    try:
        from openprogram.state.store.session.session_store import default_store

        pair = default_store()._open(session_id)
        index = pair[1] if pair else None
        included.sort(
            key=lambda turn_id: (
                index.nodes_by_id[turn_id].seq
                if index and turn_id in index.nodes_by_id
                else -1
            ),
            reverse=True,
        )
    except Exception:
        # Unknown legacy nodes stay included but keep their discovery order;
        # preflight will reject a discontinuous journal before any write.
        _log.debug("history ownership: no seq order for session %s", session_id, exc_info=True)
    return {
        "status": "blocked" if blockers else "ready",
        "owned_turn_ids": included,
        "blockers": blockers,
        "linked": linked,
    }


_SHELL_TOOLS = {"bash", "write_stdin"}
_EDIT_TOOLS = {"write", "edit", "apply_patch", "notebook_edit"}


def _file_name(path: str) -> str:
    """The base name of a path, without its case on Windows, where another case is the same file."""
    return os.path.normcase(os.path.basename(path))


def _named_files(node) -> set[str]:
    """The base names of the files an edit call names, not of any its text mentions."""
    args = node.input if isinstance(node.input, dict) else {}
    paths = [args.get(key) for key in ("file_path", "path", "notebook_path")]
    for change in tool_profiles.file_changes(node.name, args) or ():
        paths += [change.path, change.moved_to]
    return {_file_name(path.strip()) for path in paths if isinstance(path, str)}


def unattributed_records(index, journal, turn_ids: list[str]) -> set[tuple[str, str]]:
    """Older ``(turn id, path)`` records that a shell command's scan may have made.

    Records written before ``recorded_by`` existed call a file that appeared or
    disappeared around a command an exact ``create`` or ``delete``, the same as
    an edit tool's. One counts here when its turn ran a command and none of its
    edit calls names the file.
    """
    from openprogram.state.store.snapshot.checkpoint.paths import is_elsewhere
    unclear = [
        (turn_id, str(row["path"])) for turn_id in journal.with_history(turn_ids)
        for row in journal.list_mutations(turn_id)
        if row.get("operation") in {"create", "delete"} and not row.get("recorded_by")
        and row.get("recoverability", "exact") == "exact"
        and not is_elsewhere(row["path"])
    ]
    if not unclear:
        return set()
    turns = {turn_id for turn_id, _path in unclear}
    shell: set[str] = set()
    edits: dict[str, set[str]] = {}
    for node in index.calls_named(_SHELL_TOOLS | _EDIT_TOOLS):
        owner, seen = node, set()
        while owner is not None and owner.id not in turns and owner.id not in seen:
            seen.add(owner.id)
            owner = index.nodes_by_id.get(owner.caller)
        if owner is None or owner.id not in turns:
            continue
        if node.name in _SHELL_TOOLS:
            shell.add(owner.id)
        else:
            edits.setdefault(owner.id, set()).update(_named_files(node))
    return {
        (turn_id, path) for turn_id, path in unclear
        if turn_id in shell and _file_name(path) not in edits.get(turn_id, ())
    }
