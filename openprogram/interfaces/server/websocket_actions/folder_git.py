"""Folder Git WS actions — the composer's per-folder git pills.

Wire format (every reply echoes ``path`` so concurrent pills each
pick up their own answer)::

    in   {"action": "git_folder_status", "path": "/abs",
          "include_branches"?: bool, "include_pr"?: bool}
    out  {"type": "git_folder_status", "data": {"path", "status"}}

    in   {"action": "git_switch_branch", "path": "/abs",
          "branch": "name", "create"?: bool, "carry"?: bool}
    out  {"type": "git_switch_branch_result",
          "data": {"path", "ok", "status"?, "error"?, "code"?, "files"?, "detail"?}}

``code`` / ``files`` / ``detail`` come from ``FolderGitError`` (see there);
every refusal frame may carry them.

    in   {"action": "git_create_worktree", "path": "/abs", "branch": "name"}
    out  {"type": "git_worktree_created",
          "data": {"path", "ok", "worktree"?: <status of the folder to open in it>, "error"?}}

    in   {"action": "git_create_pr", "path": "/abs", "base"?: "main"}
    out  {"type": "git_pr_created",
          "data": {"path", "ok", "url"?, "number"?, "existing"?, "error"?}}

The logic lives in :mod:`openprogram.state.worktree.folder_git`; this module
only moves it off the event loop and frames the replies.
"""
from __future__ import annotations

import asyncio
import json
import os
from typing import Any


async def _reply(ws, frame_type: str, data: dict[str, Any]) -> None:
    await ws.send_text(json.dumps({"type": frame_type, "data": data}, default=str))


async def handle_git_folder_status(ws, cmd: dict) -> None:
    from openprogram.state.worktree import folder_git

    path = cmd.get("path")
    status = await asyncio.to_thread(
        folder_git.folder_status,
        path,
        include_branches=bool(cmd.get("include_branches")),
        include_pr=bool(cmd.get("include_pr")),
    )
    await _reply(ws, "git_folder_status", {"path": path, "status": status})


async def _mutation(ws, cmd: dict, frame_type: str, call) -> None:
    from openprogram.state.worktree.folder_git import FolderGitError

    path = cmd.get("path")
    try:
        result = await asyncio.to_thread(call)
    except FolderGitError as exc:
        await _reply(ws, frame_type, {"path": path, "ok": False, **exc.as_dict()})
        return
    await _reply(ws, frame_type, {"path": path, "ok": True, **result})


async def handle_git_switch_branch(ws, cmd: dict) -> None:
    from openprogram.state.worktree import folder_git

    await _mutation(ws, cmd, "git_switch_branch_result", lambda: {
        "status": folder_git.switch_branch(
            cmd.get("path"), cmd.get("branch"),
            create=bool(cmd.get("create")), carry=bool(cmd.get("carry")),
        ),
    })


async def handle_git_create_worktree(ws, cmd: dict) -> None:
    from openprogram.state.worktree import folder_git

    await _mutation(ws, cmd, "git_worktree_created", lambda: {
        "worktree": folder_git.create_worktree(cmd.get("path"), cmd.get("branch")),
    })


def _ws_authority(ws: Any) -> dict[str, Any] | None:
    scope = getattr(ws, "scope", None)
    if not isinstance(scope, dict):
        return None
    req_state = scope.get("state")
    if not isinstance(req_state, dict):
        return None
    auth = req_state.get("authority")
    return auth if isinstance(auth, dict) else None


def _worktree_allowed_for_authority(wt: Any, auth: dict[str, Any] | None) -> bool:
    if not auth:
        return True
    bound_session = auth.get("session_id")
    if isinstance(bound_session, str) and bound_session:
        wt_session = getattr(wt, "parent_session", None)
        if wt_session != bound_session:
            return False
    from openprogram.state.authority import SCOPED_SPEAKER_KINDS

    if auth.get("speaker_kind") in SCOPED_SPEAKER_KINDS:
        wt_session = getattr(wt, "parent_session", None)
        if not wt_session:
            return False
    return True


async def handle_git_create_pr(ws, cmd: dict) -> None:
    from openprogram.runtime.verification.gates import (
        open_verified_worktree_pr,
        verify_repo_for_pr,
    )
    from openprogram.state.worktree import folder_git
    from openprogram.state.worktree.folder_git import FolderGitError
    from openprogram.state.worktree.manager import get_manager

    path = cmd.get("path")
    verified = (
        bool(cmd.get("verified"))
        or os.environ.get("OPENPROGRAM_VERIFIED_PR_GATE", "").strip().lower()
        in {"1", "true", "yes", "on"}
    )
    if verified:
        worktree_id = cmd.get("worktree_id")
        if isinstance(worktree_id, str) and worktree_id.strip():
            mgr = get_manager()
            wt = await asyncio.to_thread(mgr.get_worktree, worktree_id.strip())
            if wt is not None and not _worktree_allowed_for_authority(wt, _ws_authority(ws)):
                await _reply(
                    ws,
                    "git_pr_created",
                    {
                        "path": path,
                        "ok": False,
                        "code": "forbidden",
                        "error": "worktree does not belong to caller",
                    },
                )
                return
            try:
                res = await asyncio.to_thread(
                    open_verified_worktree_pr,
                    mgr,
                    worktree_id.strip(),
                    title=str(cmd.get("title") or "Verified PR"),
                    body=str(cmd.get("body") or ""),
                    base_branch=cmd.get("base"),
                    draft=bool(cmd.get("draft")),
                )
            except Exception as exc:
                await _reply(
                    ws,
                    "git_pr_created",
                    {
                        "path": path,
                        "ok": False,
                        "code": "verification_failed",
                        "error": str(exc),
                    },
                )
                return
            if not res.get("opened"):
                await _reply(
                    ws,
                    "git_pr_created",
                    {
                        "path": path,
                        "ok": False,
                        "code": "verification_failed",
                        "error": "PR verification gates failed",
                        "verification": res.get("gate") or {},
                    },
                )
                return
            await _reply(
                ws,
                "git_pr_created",
                {
                    "path": path,
                    "ok": True,
                    "url": res.get("pr_url"),
                    "verification": res.get("gate") or {"passed": True},
                    **res,
                },
            )
            return

        if isinstance(path, str) and path.strip():
            try:
                repo_root = await asyncio.to_thread(folder_git._require_repo, path)
            except FolderGitError as exc:
                await _reply(ws, "git_pr_created", {"path": path, "ok": False, **exc.as_dict()})
                return
            preflight = await asyncio.to_thread(
                verify_repo_for_pr,
                repo_root,
                base_branch=cmd.get("base") if isinstance(cmd.get("base"), str) else None,
            )
            if not preflight.get("passed"):
                await _reply(
                    ws,
                    "git_pr_created",
                    {
                        "path": path,
                        "ok": False,
                        "code": "verification_failed",
                        "error": "PR verification gates failed",
                        "verification": preflight,
                    },
                )
                return
            await _mutation(ws, cmd, "git_pr_created", lambda: {
                **folder_git.create_pull_request(cmd.get("path"), base=cmd.get("base")),
                "verification": preflight,
            })
            return

    await _mutation(ws, cmd, "git_pr_created", lambda: folder_git.create_pull_request(
        cmd.get("path"), base=cmd.get("base"),
    ))


ACTIONS = {
    "git_folder_status": handle_git_folder_status,
    "git_switch_branch": handle_git_switch_branch,
    "git_create_worktree": handle_git_create_worktree,
    "git_create_pr": handle_git_create_pr,
}
