"""worktree_merge — merge a worktree's branch back into its source repo."""
from __future__ import annotations

from openprogram.programs._host.runtime import function
from openprogram.programs.tools.files.worktree.shared import (
    _current_session_id,
    check_worktree_ownership,
    leave_worktree,
)
from openprogram.state.worktree import results
from openprogram.state.worktree.manager import WorktreeError, get_manager


@function(
    name="worktree_merge",
    description=(
        "Merge a worktree's branch back into its source repo and "
        "remove the worktree directory; files Git ignores in it are not "
        "merged and go to the trash. The worktree must be clean "
        "(no uncommitted / untracked changes) — if dirty, use bash "
        "to commit / stash first.\n"
        "\n"
        "Args:\n"
        "  worktree_id: id from worktree_create / worktree_list; a "
        "worktree of this conversation or of an agent it started.\n"
        "  strategy: 'ff-only' (default; fails when not "
        "fast-forward), 'squash' (squash all worktree commits into "
        "one), 'no-ff' (always create a merge commit), or 'auto' "
        "(fast-forward when possible, else a merge commit).\n"
        "  delete_branch: if true, delete the worktree's branch after "
        "merging. Default false — branch is preserved for later "
        "auditability."
    ),
    toolset=["core"],
    # Merging adds commits to the source repository and deletes nothing
    # the user has; only discard asks first.
)
def worktree_merge(
    worktree_id: str,
    strategy: str = "ff-only",
    delete_branch: bool = False,
) -> str:
    """Merge a worktree's branch back into source_repo."""
    sid = _current_session_id()
    mgr = get_manager()
    if not worktree_id or not isinstance(worktree_id, str):
        return "[worktree_merge error] worktree_id required"
    if (refused := check_worktree_ownership(worktree_id.strip(), "worktree_merge")) is not None:
        return refused
    try:
        wt = mgr.merge_worktree(
            worktree_id.strip(),
            strategy=(strategy or "ff-only").strip() or "ff-only",
            delete_branch=bool(delete_branch),
        )
    except WorktreeError as e:
        return f"[worktree_merge error] {e}"
    except Exception as e:  # noqa: BLE001
        return f"[worktree_merge error] unexpected: {type(e).__name__}: {e}"

    leave_worktree(wt, sid)

    return (
        f"[worktree_merge] id={wt.id} merged_into={wt.source_repo} "
        f"strategy={strategy} files_changed={wt.files_changed} "
        f"merge_sha={wt.merge_sha or 'n/a'}"
        + (f"\n{said}" if (said := results.told(wt)) else "")
    )
