"""worktree_discard — ``git worktree remove --force`` + branch -D."""
from __future__ import annotations

from openprogram.programs._host.runtime import function
from openprogram.programs.tools.files.worktree.shared import (
    _current_session_id,
    check_worktree_ownership,
    leave_worktree,
)
from openprogram.runtime.permissions import tool_profiles
from openprogram.state.worktree import results
from openprogram.state.worktree.manager import WorktreeError, get_manager


@function(
    name="worktree_discard",
    description=(
        "Throw away a worktree without merging. By default refuses to "
        "drop uncommitted work and commits that are merged nowhere — "
        "pass force=True to discard anyway; the last such commit is then "
        "reported and stays reachable for 30 days. "
        "Files Git ignores in the worktree go to the trash.\n"
        "\n"
        "Args:\n"
        "  worktree_id: id from worktree_create / worktree_list; a "
        "worktree of this conversation or of an agent it started.\n"
        "  force: drop uncommitted / untracked changes and unmerged "
        "commits too. Default false.\n"
        "  delete_branch: delete the branch after removing the "
        "worktree dir. Default true — discard semantics is 'I don't "
        "want this work anywhere'."
    ),
    toolset=["core"],
    requires_approval=True,
)
def worktree_discard(
    worktree_id: str,
    force: bool = False,
    delete_branch: bool = True,
) -> str:
    """Discard a worktree."""
    sid = _current_session_id()
    mgr = get_manager()
    if not worktree_id or not isinstance(worktree_id, str):
        return "[worktree_discard error] worktree_id required"
    if (refused := check_worktree_ownership(worktree_id.strip(), "worktree_discard")) is not None:
        return refused
    try:
        wt = mgr.discard_worktree(
            worktree_id.strip(),
            force=bool(force),
            delete_branch=bool(delete_branch),
            keep_results=True,
        )
    except WorktreeError as e:
        return f"[worktree_discard error] {e}"
    except Exception as e:  # noqa: BLE001
        return f"[worktree_discard error] unexpected: {type(e).__name__}: {e}"

    leave_worktree(wt, sid)

    return f"[worktree_discard] id={wt.id} status={wt.status.value}" + (
        f"\n{said}" if (said := results.told(wt)) else "")


tool_profiles.register("worktree_discard", tool_profiles.ToolProfile(
    danger=lambda _args: "deletes a worktree and its branch without merging",
))
