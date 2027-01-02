"""Shared session/worktree binding helpers for the worktree tool family.

Each tool wraps :class:`openprogram.state.worktree.manager.WorktreeManager`
and returns a human-readable string so the LLM can act on the result
without parsing structured JSON. Errors surface as
``[worktree_<op> error] <code>: <detail>``.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Optional


def _current_session_id() -> Optional[str]:
    """Pull the session id from the dispatcher's ContextVar — same
    source the agent tool uses."""
    try:
        from openprogram.runtime.execution.run_control.binding import (
            _current_session_id as _sid,
        )
        return _sid.get(None)
    except Exception:
        return None


def check_worktree_ownership(worktree_id: str, tool: str) -> Optional[str]:
    """Return an error when the calling conversation may not act on the worktree.

    It may on its own, on those of agents it started, and as the owner's
    orchestrator on any. ``worktree_merge`` also serves a project board whose
    finished tasks an agent accepts. An id nobody knows is left to the
    manager, which says so."""
    from openprogram.programs.tools.agents.agent._ownership import check_session_ownership
    from openprogram.state.worktree.manager import get_manager
    wt = get_manager().get_worktree(worktree_id)
    if wt is None or check_session_ownership(wt.parent_session, tool) is None:
        return None
    if tool == "worktree_merge":
        from openprogram.programs.tools.planning.work_board.runs import agent_may_merge
        if agent_may_merge(_current_session_id(), wt.id):
            return None
    return (f"[{tool} error] not_yours: worktree {wt.id} was not made by this conversation or an "
            "agent it started. Leave it to the conversation it belongs to or to the user.")


def leave_worktree(wt, sid: Optional[str]) -> None:
    """After merge / discard / keep of the worktree this turn works in, the rest
    of the turn works where the branch's next turn does. Ending another one,
    such as a sub-agent's, moves nothing."""
    from openprogram.runtime.conversation.session_settings.workdir import project_workdir_for
    from openprogram.runtime.conversation.turn_runtime.turn_context import worktree_for_turn
    from openprogram.state.worktree.context import current_worktree_path, move_worktree
    if not sid or current_worktree_path() != wt.worktree_path:
        return
    tree = worktree_for_turn(SimpleNamespace(session_id=sid))
    folder = tree.worktree_path if tree is not None else project_workdir_for(sid)
    move_worktree(str(folder) if folder is not None else None)
