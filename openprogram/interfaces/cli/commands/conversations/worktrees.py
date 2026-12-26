"""``openprogram worktrees <verb>`` CLI commands."""
from __future__ import annotations

import os

from openprogram.interfaces.cli.commands._output import emit_error, emit_json, format_table


def _cmd_list(*, session_id: str | None = None, status: str | None = None, as_json: bool = False) -> int:
    from openprogram.state.worktree.manager import get_manager
    from openprogram.state.worktree.types import WorktreeStatus

    mgr = get_manager()
    status_filter = None
    if status is not None:
        try:
            status_filter = {WorktreeStatus(status)}
        except ValueError:
            return emit_error(f"Invalid worktree status {status!r}", as_json=as_json, code=2)
    rows = mgr.list_worktrees(status_filter=status_filter, parent_session=session_id)
    if as_json:
        emit_json({"worktrees": [w.to_dict() for w in rows]})
        return 0
    if not rows:
        print("No worktrees.")
        return 0
    print(format_table(
        ["id", "status", "branch", "session", "path"],
        [
            [w.id, w.status.value, w.branch_name, w.parent_session or "-", w.worktree_path]
            for w in rows
        ],
    ))
    return 0


def _cmd_show(worktree_id: str, *, as_json: bool = False) -> int:
    from openprogram.state.worktree.manager import get_manager

    mgr = get_manager()
    wt = mgr.get_worktree(worktree_id)
    if wt is None:
        return emit_error(f"Worktree {worktree_id!r} not found", as_json=as_json)
    summary = mgr.summarize(wt)
    payload = {**wt.to_dict(), "summary": summary}
    if as_json:
        emit_json(payload)
        return 0
    print(f"ID:       {wt.id}")
    print(f"Status:   {wt.status.value}")
    print(f"Repo:     {wt.source_repo}")
    print(f"Path:     {wt.worktree_path}")
    print(f"Branch:   {wt.branch_name} (base {wt.base_ref})")
    print(f"Session:  {wt.parent_session or '-'}")
    print(f"Commits:  {summary.get('commits', 0)}  Dirty: {summary.get('dirty', False)}  Files: {len(summary.get('files') or [])}")
    return 0


def _cmd_add(
    repo_path: str,
    *,
    branch: str | None = None,
    base_ref: str = "HEAD",
    label: str | None = None,
    session_id: str | None = None,
    as_json: bool = False,
) -> int:
    from openprogram.state.worktree.manager import WorktreeError, get_manager

    mgr = get_manager()
    try:
        wt = mgr.create_worktree(
            repo_path,
            branch_name=branch,
            base_ref=base_ref,
            label=label,
            parent_session=session_id,
        )
    except (WorktreeError, ValueError) as exc:
        return emit_error(str(exc), as_json=as_json)
    from openprogram.host.project_commands import folder_in_worktree
    from openprogram.interfaces.cli.commands.conversations.project_folder import prepare_made_worktree
    folder = folder_in_worktree(wt.worktree_path, wt.source_repo, os.path.abspath(os.path.expanduser(repo_path)))
    if as_json:
        emit_json({**wt.to_dict(), "prepare": prepare_made_worktree(folder, follow_output=False)})
    else:
        print(f"Created worktree {wt.id} on branch {wt.branch_name} ({wt.worktree_path})", flush=True)
        prepare_made_worktree(folder, follow_output=True)
    return 0


def _tell_results(wt) -> None:
    from openprogram.state.worktree.results import told

    if said := told(wt):
        print(said)


def _cmd_merge(
    worktree_id: str,
    *,
    strategy: str = "ff-only",
    delete_branch: bool = False,
    commit_pending: bool = False,
    message: str | None = None,
    as_json: bool = False,
) -> int:
    from openprogram.state.worktree.manager import WorktreeError, get_manager

    mgr = get_manager()
    try:
        wt = mgr.merge_worktree(
            worktree_id,
            strategy=strategy,
            delete_branch=delete_branch,
            commit_pending=commit_pending,
            message=message,
        )
    except (WorktreeError, ValueError) as exc:
        return emit_error(str(exc), as_json=as_json)
    if as_json:
        emit_json(wt.to_dict())
    else:
        print(f"Merged worktree {wt.id} ({wt.status.value}, sha={wt.merge_sha or '-'})")
        _tell_results(wt)
    return 0


def _cmd_discard(
    worktree_id: str,
    *,
    force: bool = False,
    keep_branch: bool = False,
    as_json: bool = False,
) -> int:
    from openprogram.state.worktree.manager import WorktreeError, get_manager

    mgr = get_manager()
    try:
        wt = mgr.discard_worktree(worktree_id, force=force, delete_branch=not keep_branch, keep_results=True)
    except (WorktreeError, ValueError) as exc:
        return emit_error(str(exc), as_json=as_json)
    if as_json:
        emit_json(wt.to_dict())
    else:
        print(f"Discarded worktree {wt.id} ({wt.status.value})")
        _tell_results(wt)
    return 0


def _cmd_keep(worktree_id: str, *, as_json: bool = False) -> int:
    from openprogram.state.worktree.manager import WorktreeError, get_manager

    mgr = get_manager()
    try:
        wt = mgr.keep_worktree(worktree_id)
    except (WorktreeError, ValueError) as exc:
        return emit_error(str(exc), as_json=as_json)
    if as_json:
        emit_json(wt.to_dict())
    else:
        print(f"Kept worktree {wt.id} ({wt.status.value})")
    return 0


def dispatch_worktrees(args, parser) -> int:
    verb = getattr(args, "worktrees_verb", None)
    as_json = bool(getattr(args, "json", False))
    if verb == "list":
        return _cmd_list(
            session_id=getattr(args, "session_id", None),
            status=getattr(args, "status", None),
            as_json=as_json,
        )
    if verb == "show":
        return _cmd_show(args.worktree_id, as_json=as_json)
    if verb == "add":
        return _cmd_add(
            args.repo_path,
            branch=getattr(args, "branch", None),
            base_ref=getattr(args, "base_ref", "HEAD"),
            label=getattr(args, "label", None),
            session_id=getattr(args, "session_id", None),
            as_json=as_json,
        )
    if verb == "merge":
        return _cmd_merge(
            args.worktree_id,
            strategy=getattr(args, "strategy", "ff-only"),
            delete_branch=getattr(args, "delete_branch", False),
            commit_pending=getattr(args, "commit_pending", False),
            message=getattr(args, "message", None),
            as_json=as_json,
        )
    if verb == "discard":
        return _cmd_discard(
            args.worktree_id,
            force=getattr(args, "force", False),
            keep_branch=getattr(args, "keep_branch", False),
            as_json=as_json,
        )
    if verb == "keep":
        return _cmd_keep(args.worktree_id, as_json=as_json)
    parser.print_commands()
    return 2
