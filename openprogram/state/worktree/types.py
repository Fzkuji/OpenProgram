"""Worktree entity + state machine.

State transitions per ``docs/design/runtime/agent-worktree.md`` D3:

    create
       |
       v
    active --merge--> merged
       |
       +--discard--> discarded
       |
       +--keep--> kept
       |
       +--(merge fails)--> errored (back to active visually, but stamped
                                    error message — caller can retry or
                                    discard)

Terminal states are ``merged`` / ``discarded`` / ``kept`` / ``errored``
— absorbing. ``committing`` is a brief in-flight state used while a
``git merge`` is running, gating concurrent ops. The entity is plain
data; subprocess invocation lives in the manager.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field, asdict
from enum import Enum
from typing import Any, Optional


class WorktreeStatus(str, Enum):
    ACTIVE = "active"
    COMMITTING = "committing"
    MERGED = "merged"
    DISCARDED = "discarded"
    KEPT = "kept"
    ERRORED = "errored"


TERMINAL_STATUSES: frozenset[WorktreeStatus] = frozenset({
    WorktreeStatus.MERGED,
    WorktreeStatus.DISCARDED,
    WorktreeStatus.KEPT,
})


# (from, to) pairs that are legal. Anything else raises ValueError in
# the manager so an LLM-driven state machine can't smuggle illegal
# transitions through the WS API.
_VALID_TRANSITIONS: frozenset[tuple[WorktreeStatus, WorktreeStatus]] = frozenset({
    (WorktreeStatus.ACTIVE, WorktreeStatus.COMMITTING),
    (WorktreeStatus.ACTIVE, WorktreeStatus.DISCARDED),
    (WorktreeStatus.ACTIVE, WorktreeStatus.KEPT),
    (WorktreeStatus.ACTIVE, WorktreeStatus.ERRORED),
    # If merge fails midway we step back to active so the caller can
    # retry / inspect. Important: don't auto-discard on conflict.
    (WorktreeStatus.COMMITTING, WorktreeStatus.MERGED),
    (WorktreeStatus.COMMITTING, WorktreeStatus.ACTIVE),
    (WorktreeStatus.COMMITTING, WorktreeStatus.ERRORED),
    (WorktreeStatus.ERRORED, WorktreeStatus.ACTIVE),  # caller cleared
    (WorktreeStatus.ERRORED, WorktreeStatus.DISCARDED),
    (WorktreeStatus.ERRORED, WorktreeStatus.KEPT),
})


def is_terminal(status: WorktreeStatus) -> bool:
    return status in TERMINAL_STATUSES


def can_transition(from_status: WorktreeStatus, to_status: WorktreeStatus) -> bool:
    return (from_status, to_status) in _VALID_TRANSITIONS


def mint_worktree_id() -> str:
    """Short-id with ``wt_`` prefix so the UI can disambiguate at a
    glance against task ids (``t_...``) and commit ids (plain hex)."""
    return "wt_" + uuid.uuid4().hex[:12]


@dataclass
class Worktree:
    """One ``git worktree`` instance the agent is using.

    Persisted to ``~/.openprogram/worktrees.json`` (see ``store.py``);
    serialises through ``to_dict`` / ``from_dict``.
    """

    id: str
    source_repo: str       # absolute path to user's real git repo
    worktree_path: str     # absolute path of the worktree on disk
    branch_name: str       # branch the worktree is checked out on
    base_ref: str = "HEAD"
    status: WorktreeStatus = WorktreeStatus.ACTIVE
    # Bookkeeping
    created_at: float = field(default_factory=time.time)
    completed_at: Optional[float] = None
    # Optional linkage — both nullable. ``parent_session`` is the
    # OpenProgram session that owns this worktree; ``parent_job`` is
    # the async job (if any) currently bound to it. Multiple
    # worktrees may share a parent_session (plan-mode case); each
    # job is bound to at most one worktree.
    parent_session: Optional[str] = None
    parent_job: Optional[str] = None
    # The conversation branch this worktree belongs to. A branch-scoped
    # worktree is where that branch's turns run; other branches of the
    # same conversation keep running in the checkout. ``None`` is a
    # conversation-wide worktree (older records, and turns that have no
    # branch). A sub-agent's worktree carries the branch that spawned it
    # together with ``parent_job``.
    parent_branch: Optional[str] = None
    # The commit the worktree started from, resolved at create time, so
    # "what changed" stays measured from the same point after the
    # source repository's HEAD moves.
    base_sha: Optional[str] = None
    # Created for one sub-agent run (``agent(isolation="worktree")``):
    # removed when that run ends with nothing changed in it.
    ephemeral: bool = False
    # Default merge mode the agent will use if it doesn't override.
    merge_strategy: str = "ff-only"
    # Outcome / audit
    merge_sha: Optional[str] = None
    files_changed: int = 0
    error: Optional[str] = None
    # Set when this worktree was opened from a PR (worktree_create's
    # ``pr`` argument) — lets a later worktree_create(pr=same_number)
    # find the existing one instead of creating a duplicate.
    pr_number: Optional[int] = None
    # .worktreeinclude sync at create time (see worktree/include_sync.py):
    # relative paths copied in, and "path: reason" for ones that failed.
    # Both empty when no .worktreeinclude exists in source_repo.
    include_synced: list[str] = field(default_factory=list)
    include_failed: list[str] = field(default_factory=list)
    # .worktreeinit setup script outcome at create time (see worktree/init_script.py):
    # None when no .worktreeinit exists; else "ok", "skipped", "failed", or "timed_out".
    init_script_status: Optional[str] = None
    init_script_error: Optional[str] = None
    # The files and folders Git ignores that were in it when it was removed, and
    # where they are now: ``trash``, or the folder of the worktree, which then stayed.
    results: list[str] = field(default_factory=list)
    results_at: Optional[str] = None
    # Those of ``results`` that are in the trash although the folder stayed: moving the next one failed.
    results_in_trash: list[str] = field(default_factory=list)
    # The last commits that were merged nowhere when it was discarded, the newest first. They stay
    # reachable for 30 days (``manager.DISCARDED_REFS``); then this is empty again.
    discarded_commits: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["status"] = self.status.value
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Worktree":
        valid = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        known = {k: v for k, v in (d or {}).items() if k in valid}
        if "status" in known and not isinstance(known["status"], WorktreeStatus):
            try:
                known["status"] = WorktreeStatus(known["status"])
            except ValueError:
                known["status"] = WorktreeStatus.ACTIVE
        return cls(**known)


__all__ = [
    "Worktree",
    "WorktreeStatus",
    "TERMINAL_STATUSES",
    "is_terminal",
    "can_transition",
    "mint_worktree_id",
]
